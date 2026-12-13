"""Casos compartidos de la evaluacion empirica (dev-only).

- ``find_local_app_dir``: localiza la copia de ``01_AUTOCARTA_APP`` (nunca se
  modifica; las dimensiones trabajan sobre copias aisladas temporales).
- ``build_synthetic_card_fixture``: carta sintetica determinista compatible a
  la vez con ``preview_engine.render_page_preview`` y con
  ``standalone_exporter.export_from_manifest`` / ``export_manifest``.
- ``resolve_real_app_targets``: descubre (template, marca, variante, pagina)
  de una copia aislada leyendo su SQLite en solo lectura, sin IDs fijos.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

import numpy as np
from PIL import Image

from .schema import REPO_ROOT, atomic_write_json

CARD_W, CARD_H = 1200, 800
PAGE_SLUG = "pag_1"
PAGE_NAME = "Pag 1"
MENU_TYPE = "comidas"
BRAND_CODE = "EVAL"
VARIANT_CODE = "General"

# (producto, precio en la carta->$original, precio final en DB)
_SYNTH_PRODUCTS = [
    ("Capuchino clasico", "95", "105"),
    ("Latte vainilla", "110", "125"),
    ("Tarta de queso", "85", "95"),
]
_LAYER_INDICES = [10, 11, 12]
_BASELINES = [260.0, 430.0, 600.0]
_PRICE_LEFT, _PRICE_RIGHT = 760.0, 950.0
_DISH_LEFT, _DISH_RIGHT = 90, 430


def find_local_app_dir(explicit: Path | None = None) -> Path | None:
    """Directorio de la app local instalada; ``None`` si no existe."""
    if explicit is not None:
        candidate = Path(explicit)
        if candidate.is_dir():
            return candidate
    default = REPO_ROOT.parent / "01_AUTOCARTA_APP"
    return default if default.is_dir() else None


def _ensure_repo_on_path() -> None:
    root = str(REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)


def _synthetic_background_rgb() -> np.ndarray:
    """Fondo RGB determinista: papel claro, bandas suaves y barras de platillo."""
    height, width = CARD_H, CARD_W
    yy, xx = np.mgrid[0:height, 0:width]
    shade = ((xx // 150 + yy // 200) % 2) * 10
    arr = np.stack(
        [
            np.clip(240 - shade, 0, 255),
            np.clip(234 - shade, 0, 255),
            np.clip(222 - shade, 0, 255),
        ],
        axis=2,
    ).astype(np.uint8)
    for baseline in _BASELINES:
        bottom = int(round(baseline))
        arr[bottom - 16:bottom + 1, _DISH_LEFT:_DISH_RIGHT] = (45, 38, 32)
    return arr


def _style_runs(text: str) -> list[dict]:
    return [{
        "start": 0, "end": len(text), "font_name": "ArialMT", "font_size": 10.0,
        "index": 0, "tracking": 0, "leading": 14.0, "auto_leading": True,
        "fill_color": {"Type": 2, "Values": [0, 0.0, 0.0, 0.0, 1.0], "space": "CMYK"},
    }]


def _paragraph_runs(text: str) -> list[dict]:
    return [{
        "index": 0, "start": 0, "end": len(text),
        "justification": "left", "justification_code": 0,
    }]


def build_synthetic_card_fixture(work_dir: Path, slug: str = "eval_synth_card") -> dict:
    """Construye en ``work_dir`` una carta sintetica reproducible.

    Estructura creada: ``<work_dir>/compiled/manifest.json`` (+ fondo PNG y
    copia TIFF CMYK) y ``<work_dir>/data/autocarta.sqlite`` con el esquema
    real, marca/variante/template, 3 productos con ``final_price`` distinto
    al precio impreso y sus ``blueprint_slots`` (status ``auto_matched``).
    El manifest es v1 (``price_layers`` + ``slots``) con espejo plano en
    ``pages[].layers[]`` para ``export_manifest`` directo.
    """
    _ensure_repo_on_path()
    from autocarta.db.repository import CatalogRepository

    work_dir = Path(work_dir)
    comp_dir = work_dir / "compiled"
    data_dir = work_dir / "data"
    comp_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "autocarta.sqlite"
    bg_png = comp_dir / "background.png"
    bg_tif = comp_dir / "background_cmyk.tif"
    manifest_rel = "compiled/manifest.json"

    rgb = _synthetic_background_rgb()
    Image.fromarray(rgb, mode="RGB").save(bg_png, dpi=(300, 300))
    Image.fromarray(rgb, mode="RGB").convert("CMYK").save(
        bg_tif, format="TIFF", dpi=(300, 300))

    layer_texts = ["$" + original for _name, original, _final in _SYNTH_PRODUCTS]
    sha_by_layer = {
        idx: hashlib.sha256(text.encode("utf-8")).hexdigest()
        for idx, text in zip(_LAYER_INDICES, layer_texts)
    }

    repo = CatalogRepository(str(db_path))
    try:
        brand_id = repo.ensure_brand(BRAND_CODE, "Marca Evaluacion")
        variant_id = repo.ensure_variant(brand_id, VARIANT_CODE, VARIANT_CODE)
        products: list[dict] = []
        for (name, original, final), layer_index in zip(_SYNTH_PRODUCTS, _LAYER_INDICES):
            row, _created = repo.get_or_create_product(
                brand_id, MENU_TYPE, "Evaluacion", name, name)
            product_id = int(row["id"])
            price_id = repo.insert_price(
                product_id, variant_id, "default", active=1,
                current_price=final, raw_excel_price=original, final_price=final)
            products.append({
                "product_id": product_id,
                "price_id": int(price_id),
                "name": name,
                "canonical_name": name,
                "display_name": name,
                "price_label": "default",
                "original_price": original,
                "final_price": final,
                "original_token": "$" + original,
                "layer_index": layer_index,
            })
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path,"
            " rel_path, metadata_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (brand_id, variant_id, MENU_TYPE, "Carta Sintetica Evaluacion",
             manifest_rel, manifest_rel, "{}", "2026-01-01T00:00:00Z"),
        )
        template_id = int(cur.lastrowid)

        price_layers: list[dict] = []
        flat_layers: list[dict] = []
        for product, baseline in zip(products, _BASELINES):
            layer_index = int(product["layer_index"])
            text = str(product["original_token"])
            bbox = {
                "top": float(baseline - 45.0), "bottom": float(baseline + 15.0),
                "left": _PRICE_LEFT, "right": _PRICE_RIGHT,
            }
            slot_key = "%s:%d:0" % (slug, layer_index)
            slot = {
                "id": 0, "slot_key": slot_key, "status": "auto_matched",
                "layer_index": layer_index,
                "layer_path": "%s / precios eval %d" % (PAGE_NAME, layer_index),
                "layer_name": "PL EV %d" % layer_index,
                "line_index": 0,
                "token_start": 0, "token_end": len(text),
                "amount_start": 1, "amount_end": len(text),
                "original_token": text, "original_amount": str(product["original_price"]),
                "prefix": "$", "suffix": "",
                "expected_line_context": text,
                "layer_text_sha256": sha_by_layer[layer_index],
                "matched_dish_text": str(product["name"]),
                "dish_layer_path": "%s / platillos eval" % PAGE_NAME,
                "product_id": int(product["product_id"]),
                "price_label": "default",
                "visible": True,
            }
            repo.conn.execute(
                "INSERT INTO blueprint_slots(template_id, slot_key, page_name,"
                " layer_index, layer_path, layer_name, layer_visible, is_inline,"
                " line_index, token_start, token_end, amount_start, amount_end,"
                " prefix, original_token, original_amount, expected_line_context,"
                " layer_text_sha256, matched_dish_text, dish_layer_path, product_id,"
                " price_label, confidence, status, candidates_json, bbox_json,"
                " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    template_id, slot_key, PAGE_NAME, layer_index,
                    slot["layer_path"], slot["layer_name"], 1, 0, 0,
                    slot["token_start"], slot["token_end"],
                    slot["amount_start"], slot["amount_end"], "$",
                    text, str(product["original_price"]), text,
                    sha_by_layer[layer_index], str(product["name"]),
                    slot["dish_layer_path"], int(product["product_id"]),
                    "default", 1.0, "auto_matched", "[]",
                    json.dumps(bbox, ensure_ascii=False), "2026-01-01T00:00:00Z",
                ),
            )
            price_layers.append({
                "layer_index": layer_index,
                "layer_path": slot["layer_path"],
                "layer_name": slot["layer_name"],
                "text": text,
                "original_text": text,
                "visible": True,
                "bbox": bbox,
                "size_ratio": 3.0,
                "transform": [1.0, 0.0, 0.0, 1.0, _PRICE_LEFT, float(bbox["top"])],
                "calibration": {
                    "first_baseline_dy": float(baseline),
                    "baseline_deltas": [],
                },
                "style_runs": _style_runs(text),
                "paragraph_runs": _paragraph_runs(text),
                "effects": None,
                "composite_inpaint": False,
                "slots": [slot],
            })
            flat_layers.append({
                "id": slot["layer_path"],
                "index": layer_index,
                "bbox": bbox,
                "transform": [1.0, 0.0, 0.0, 1.0, _PRICE_LEFT, float(bbox["top"])],
                "match_text": text,
                "new_text": "$%s\r" % product["final_price"],
                "replacements": [{
                    "start": slot["amount_start"], "end": slot["amount_end"],
                    "old": str(product["original_price"]),
                    "new": str(product["final_price"]),
                    "prefix": "$", "suffix": "", "slot_key": slot_key,
                }],
                "style_runs": _style_runs(text),
                "paragraph_runs": _paragraph_runs(text + "\r"),
                "effects": None,
            })
            product["slot_key"] = slot_key
        repo.conn.commit()
    finally:
        repo.close()

    manifest = {
        "manifest_version": 1,
        "slug": slug,
        "dpi": 300.0,
        "width": CARD_W,
        "height": CARD_H,
        "size_ratio": 1.0,
        "source": "synthetic_master.tif",
        "template": {
            "id": template_id, "name": "Carta Sintetica Evaluacion",
            "variant_id": variant_id,
        },
        "pages": [{
            "template_id": template_id,
            "name": PAGE_NAME,
            "slug": PAGE_SLUG,
            "background": "background.png",
            "width": CARD_W,
            "height": CARD_H,
            "dpi": 300.0,
            "size_ratio": 1.0,
            "background_info": {
                "width": CARD_W, "height": CARD_H, "dpi": 300, "size_ratio": 1.0,
            },
            "price_layers": price_layers,
            "layers": flat_layers,
        }],
    }
    manifest_path = comp_dir / "manifest.json"
    atomic_write_json(manifest_path, manifest)

    return {
        "slug": slug,
        "work_dir": str(work_dir),
        "workspace_dir": str(work_dir),
        "manifest_path": str(manifest_path),
        "db_path": str(db_path),
        "background_path": str(bg_png),
        "background_cmyk_path": str(bg_tif),
        "template_id": template_id,
        "brand_id": brand_id,
        "brand_code": BRAND_CODE,
        "variant_id": variant_id,
        "variant_code": VARIANT_CODE,
        "menu_type": MENU_TYPE,
        "category_code": MENU_TYPE,
        "page_slug": PAGE_SLUG,
        "page_name": PAGE_NAME,
        "width": CARD_W,
        "height": CARD_H,
        "dpi": 300.0,
        "products": products,
        "price_layers": price_layers,
        "layers": flat_layers,
        "manifest": manifest,
    }


def _find_db(ws_dir: Path) -> tuple[Path, Path] | None:
    """(raiz_workspace, ruta_db) desde una copia aislada o una ruta a la DB."""
    if ws_dir.is_file():
        root = ws_dir.parent.parent if ws_dir.parent.name == "data" else ws_dir.parent
        return root, ws_dir
    candidates = [ws_dir / "data" / "autocarta.sqlite", ws_dir / "autocarta.sqlite"]
    candidates.extend(sorted(ws_dir.glob("data/*.sqlite")))
    for candidate in candidates:
        if candidate.is_file():
            return ws_dir, candidate
    return None


def _manifest_index(ws_dir: Path) -> dict[int, Path]:
    """template_id -> manifest.json, escaneando ``compiled/`` de la copia."""
    index: dict[int, Path] = {}
    compiled = ws_dir / "compiled"
    if not compiled.is_dir():
        return index
    for path in sorted(compiled.rglob("manifest.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        tid = (data.get("template") or {}).get("id")
        if tid is not None:
            index.setdefault(int(tid), path)
    return index


def _first_page_slug(manifest_path: Path | None) -> str | None:
    if manifest_path is None or not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    pages = data.get("pages") or []
    chosen = next((p for p in pages if p.get("price_layers")), None)
    if chosen is None and pages:
        chosen = pages[0]
    if chosen is None:
        return None
    return str(chosen.get("slug") or chosen.get("name") or "") or None


def resolve_real_app_targets(ws_dir: Path) -> list[dict]:
    """Descubre targets reales de una copia aislada (SQLite solo lectura).

    Devuelve por template: ``template_id``, ``brand_id``, ``brand_code``,
    ``variant_id``, ``category_code``, ``page_slug``, ``manifest_path`` y
    ``sample_price_ids`` (precios ligados por slots, o activos de la variante).
    Sin ningun ID fijo: todo sale de las tablas y del manifest compilado.
    """
    ws_dir = Path(ws_dir)
    found = _find_db(ws_dir)
    if found is None:
        return []
    root, db_path = found
    conn = sqlite3.connect("file:%s?mode=ro" % db_path.resolve().as_posix(), uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "templates" not in tables:
            return []
        rows = conn.execute(
            "SELECT t.id AS template_id, t.brand_id AS brand_id,"
            " b.code AS brand_code, t.variant_id AS variant_id,"
            " t.menu_type AS menu_type, t.file_path AS file_path,"
            " t.rel_path AS rel_path, t.metadata_json AS metadata_json"
            " FROM templates t"
            " LEFT JOIN brands b ON b.id = t.brand_id"
            " ORDER BY t.id"
        ).fetchall()
        has_slots = "blueprint_slots" in tables
        has_prices = "product_prices" in tables
        manifest_index = _manifest_index(root)
        targets: list[dict] = []
        for row in rows:
            template_id = int(row["template_id"])
            manifest_path: Path | None = None
            for raw in (row["rel_path"], row["file_path"]):
                if not raw:
                    continue
                candidate = Path(str(raw))
                if not candidate.is_absolute():
                    candidate = root / candidate
                if candidate.is_file():
                    manifest_path = candidate
                    break
            if manifest_path is None:
                manifest_path = manifest_index.get(template_id)

            category_code = row["menu_type"]
            if not category_code:
                try:
                    meta = json.loads(row["metadata_json"] or "{}")
                except (TypeError, ValueError):
                    meta = {}
                if isinstance(meta, dict):
                    category_code = (
                        meta.get("category_code") or meta.get("menu_type")
                        or meta.get("category"))

            sample_price_ids: list[int] = []
            if has_prices and row["variant_id"] is not None:
                variant_id = int(row["variant_id"])
                if has_slots:
                    sample_price_ids = [
                        int(r[0]) for r in conn.execute(
                            "SELECT pp.id FROM product_prices pp"
                            " JOIN blueprint_slots bs ON bs.product_id = pp.product_id"
                            " WHERE bs.template_id = ? AND pp.variant_id = ?"
                            " AND pp.active_in_variant = 1"
                            " ORDER BY pp.id LIMIT 5",
                            (template_id, variant_id),
                        )
                    ]
                if not sample_price_ids:
                    sample_price_ids = [
                        int(r[0]) for r in conn.execute(
                            "SELECT id FROM product_prices WHERE variant_id = ?"
                            " AND active_in_variant = 1 ORDER BY id LIMIT 5",
                            (variant_id,),
                        )
                    ]

            targets.append({
                "template_id": template_id,
                "brand_id": int(row["brand_id"]) if row["brand_id"] is not None else None,
                "brand_code": row["brand_code"],
                "variant_id": int(row["variant_id"]) if row["variant_id"] is not None else None,
                "category_code": category_code,
                "page_slug": _first_page_slug(manifest_path),
                "manifest_path": str(manifest_path) if manifest_path else None,
                "sample_price_ids": sample_price_ids,
            })
        return targets
    finally:
        conn.close()


__all__ = [
    "find_local_app_dir",
    "build_synthetic_card_fixture",
    "resolve_real_app_targets",
]
