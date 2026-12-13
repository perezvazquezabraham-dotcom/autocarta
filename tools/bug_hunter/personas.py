"""Siete perfiles de diseñador humano reproducibles (dev-only).

Cada perfil simula un modo real de trabajar sobre **copias desechables**
(``tempfile.TemporaryDirectory`` / ``IsolatedWorkspace``): jamás se modifica
``01_AUTOCARTA_APP``, ``02_CARTAS`` ni el repositorio. Los hallazgos se crean
siempre con ``make_bug_finding`` y su ``reproducer`` (``persona``, ``check_id``,
``params``) es 100 % re-ejecutable con :func:`rerun_finding`.

Sin dependencias nuevas: stdlib + numpy/Pillow/openpyxl ya presentes;
Playwright solo es opcional (skip limpio si no está disponible).
"""
from __future__ import annotations

import base64
import io
import json
import re
import shutil
import sqlite3
import tempfile
import time
import unicodedata
from contextlib import ExitStack, contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

import numpy as np
from PIL import Image

try:
    from tools.bug_hunter.schema import REPO_ROOT, make_bug_finding, rel_path
except ImportError:  # ejecución como módulo suelto dentro del paquete
    from .schema import REPO_ROOT, make_bug_finding, rel_path  # type: ignore

try:
    from tools.bug_hunter.synthetic_corpus import CORPUS_CHECKS as _CORPUS_CHECKS
except Exception:  # pragma: no cover
    try:
        from .synthetic_corpus import CORPUS_CHECKS as _CORPUS_CHECKS  # type: ignore
    except Exception:
        _CORPUS_CHECKS = {}  # type: ignore

try:
    from tools.empirical_eval.cases import (
        build_synthetic_card_fixture,
        find_local_app_dir,
        resolve_real_app_targets,
    )
except Exception:  # pragma: no cover
    build_synthetic_card_fixture = None  # type: ignore
    find_local_app_dir = None  # type: ignore
    resolve_real_app_targets = None  # type: ignore

try:
    from tools.qa_harness.bridge_harness import (
        BridgeHarnessServer,
        EdgeSession,
        IsolatedWorkspace,
        MockWindow,
    )
except Exception:  # pragma: no cover
    BridgeHarnessServer = EdgeSession = IsolatedWorkspace = MockWindow = None  # type: ignore

PERSONAS: dict[str, dict] = {
    "prisas": {
        "id": "prisas",
        "label": "El de las prisas",
        "description": (
            "Edita a toda velocidad: ajuste masivo, retoque individual, deshacer/rehacer "
            "y cambio rápido de página. Atrapa precios pegados, corruptos o que no "
            "coinciden entre la base de datos y la vista previa."
        ),
        "checks": ["rapid_edit_undo_redo", "whitespace_and_weird_price_input"],
    },
    "excel_sucio": {
        "id": "excel_sucio",
        "label": "El del Excel sucio",
        "description": (
            "Entrega un Excel caótico (espacios dobles, mayúsculas, signos repetidos, "
            "filas vacías, duplicados y errores de dedo) y también revisa el Excel "
            "maestro que la app genera: orden natural de páginas y productos por orden "
            "visual, sin filas que desaparezcan en silencio."
        ),
        "checks": ["dirty_excel_roundtrip", "auto_excel_categories_and_order"],
    },
    "cartas_nuevas": {
        "id": "cartas_nuevas",
        "label": "El de cartas nuevas",
        "description": (
            "Detecta secciones en español (títulos partidos en dos capas, grupo Título "
            "con acento) sin inventar platillos fantasma, respeta el orden de dos "
            "columnas y audita la carta real de Hospitales completa."
        ),
        "checks": ["spanish_sections_and_no_ghosts", "real_card_order_audit"],
    },
    "agresivo": {
        "id": "agresivo",
        "label": "El de cambios agresivos",
        "description": (
            "Sube los precios +100 % y +59 % y fuerza saltos de 2→3 y 3→4 dígitos: "
            "el cálculo debe ser exacto, la letra jamás se achica (shrink_to_fit=False) "
            "y nada se sale de la zona editada."
        ),
        "checks": ["stress_plus_100_and_59_font_invariance", "four_digit_jump"],
    },
    "ui_pantalla_chica": {
        "id": "ui_pantalla_chica",
        "label": "El de pantalla chica / UI",
        "description": (
            "Abre la app en una laptop de 1280×720 con Edge headless: cero errores de "
            "consola, cero desborde horizontal y navegación sana entre pestañas."
        ),
        "checks": ["edge_laptop_1280x720"],
    },
    "imprenta": {
        "id": "imprenta",
        "label": "El de imprenta",
        "description": (
            "Exporta una página y el lote completo a JPG + PDF de imprenta: archivos "
            "válidos, tamaño razonable y la página suelta idéntica a la del lote."
        ),
        "checks": ["export_single_and_batch_consistency"],
    },
    "corpus_auditoria": {
        "id": "corpus_auditoria",
        "label": "Corpus de auditoría (cartas A-D)",
        "description": (
            "Cuatro cartas sintéticas deterministas de la Auditoría (A sencilla, "
            "B tramposa, C dos sucursales y D imprenta/recuperación) en temporales "
            "desechables, con resultado esperado exacto y reproducer re-ejecutable."
        ),
        "checks": [
            "check_carta_a_sencilla",
            "check_carta_b_tramposa",
            "check_carta_c_dos_sucursales",
            "check_carta_d_imprenta_y_recuperacion",
        ],
    },
}

_AREAS = {
    "rapid_edit_undo_redo": "precios",
    "whitespace_and_weird_price_input": "precios",
    "dirty_excel_roundtrip": "excel",
    "auto_excel_categories_and_order": "excel",
    "spanish_sections_and_no_ghosts": "cartas",
    "real_card_order_audit": "cartas",
    "stress_plus_100_and_59_font_invariance": "exportacion",
    "four_digit_jump": "exportacion",
    "edge_laptop_1280x720": "ui",
    "export_single_and_batch_consistency": "exportacion",
    "check_carta_a_sencilla": "cartas",
    "check_carta_b_tramposa": "cartas",
    "check_carta_c_dos_sucursales": "excel",
    "check_carta_d_imprenta_y_recuperacion": "exportacion",
}

_DRIVE_RE = re.compile(r"[A-Za-z]:\\[^\s\"']+|\\\\[^\s\"']+")


# --------------------------------------------------------------------------- #
# Utilidades                                                                 #
# --------------------------------------------------------------------------- #
def _clean(text, *roots) -> str:
    """Texto sin rutas absolutas de la máquina (para findings/artifacts)."""
    msg = str(text or "")
    for root in roots:
        if root:
            msg = msg.replace(str(root), ".")
    msg = msg.replace(str(REPO_ROOT), ".")
    msg = _DRIVE_RE.sub("<ruta>", msg)
    return " ".join(msg.split())[:600]


def _rel_out(path, out_dir: Path) -> str:
    try:
        rel = rel_path(path, Path(out_dir))
    except Exception:
        try:
            rel = rel_path(path)
        except Exception:
            rel = Path(path).name
    rel = str(rel).replace("\\", "/")
    if rel.startswith("..") or Path(rel).is_absolute():
        return Path(path).name
    return rel


def _norm_name(name) -> str:
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(text.casefold().split()).strip()


def _dec(value) -> Decimal | None:
    try:
        return Decimal(str(value).strip().replace("$", "").replace(",", ""))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _finding(persona_id, check_id, title, severity, steps, expected, actual,
             params, artifacts=None, metrics=None, roots=()) -> dict:
    label = PERSONAS[persona_id]["label"]
    clean_steps = [_clean(s, *roots) for s in steps]
    return make_bug_finding(
        bug_id="BH-%s-%s" % (persona_id.upper(), check_id.upper()),
        persona=persona_id,
        persona_label=label,
        title=_clean(title, *roots),
        severity=severity,
        area=_AREAS.get(check_id, "general"),
        summary=_clean(actual, *roots)[:300],
        steps_to_reproduce=clean_steps,
        expected=_clean(expected, *roots),
        actual=_clean(actual, *roots),
        reproducer={
            "persona": persona_id,
            "check_id": check_id,
            "params": {k: (list(v) if isinstance(v, (tuple, set)) else v)
                       for k, v in dict(params or {}).items()},
        },
        artifacts=[str(a) for a in (artifacts or [])],
        metrics=dict(metrics or {}),
    )


def _outcome(findings=None, artifacts=None, skipped_reason=None) -> dict:
    return {
        "findings": list(findings or []),
        "artifacts": list(dict.fromkeys(str(a) for a in (artifacts or []))),
        "skipped_reason": skipped_reason,
    }


@contextmanager
def _workspace(tmp: Path, app_dir: Path | None, *, prefer_real: bool,
               with_compiled: bool):
    """Copia desechable: real aislada si se pide y usable; si no, sintética."""
    stack = ExitStack()
    prepared = None
    source = None
    if find_local_app_dir is not None:
        try:
            source = find_local_app_dir(app_dir) if app_dir is not None else find_local_app_dir()
        except Exception:
            source = None
    if prefer_real and source is not None and IsolatedWorkspace is not None:
        try:
            slugs: list[str] = []
            if with_compiled and resolve_real_app_targets is not None:
                for target in resolve_real_app_targets(Path(source)) or []:
                    mp = target.get("manifest_path")
                    if mp:
                        slugs.append(Path(mp).parent.name)
                slugs = sorted(set(slugs))[:1]
            ws = stack.enter_context(IsolatedWorkspace(
                str(source), compiled_slugs=slugs, worker_name="bug_hunter"))
            ws_path = Path(ws)
            db_path = ws_path / "data" / "autocarta.sqlite"
            targets = (resolve_real_app_targets(ws_path)
                       if resolve_real_app_targets is not None else [])
            usable = bool(targets) and db_path.is_file()
            if usable and with_compiled:
                usable = any(t.get("manifest_path") and Path(t["manifest_path"]).is_file()
                             for t in targets)
            if usable:
                prepared = {"mode": "real", "ws_dir": ws_path, "db_path": db_path,
                            "targets": targets, "fixture": None}
            else:
                stack.close()
                stack = ExitStack()
        except Exception:
            stack.close()
            stack = ExitStack()
            prepared = None
    if prepared is None:
        if build_synthetic_card_fixture is None:
            stack.close()
            raise RuntimeError("sin fixture sintético ni app local utilizable")
        fx = build_synthetic_card_fixture(tmp / "synth")
        target = {
            "template_id": fx["template_id"], "brand_id": fx["brand_id"],
            "brand_code": fx["brand_code"], "variant_id": fx["variant_id"],
            "category_code": fx["menu_type"], "page_slug": fx["page_slug"],
            "manifest_path": fx["manifest_path"],
            "sample_price_ids": [p["price_id"] for p in fx["products"]],
        }
        prepared = {"mode": "synthetic", "ws_dir": Path(fx["work_dir"]),
                    "db_path": Path(fx["db_path"]), "targets": [target],
                    "fixture": fx}
    try:
        yield prepared
    finally:
        stack.close()


@contextmanager
def _bridge(ws_dir: Path):
    from autocarta.webview_bridge import AutoCartaBridge

    bridge = AutoCartaBridge(workspace_dir=str(ws_dir))
    if MockWindow is not None:
        try:
            bridge._window = MockWindow()
        except Exception:
            pass
    try:
        yield bridge
    finally:
        try:
            bridge.close()
        except Exception:
            pass


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect("file:%s?mode=ro" % Path(db_path).resolve().as_posix(), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _variant_code(db_path: Path, variant_id) -> str | None:
    conn = _connect_ro(db_path)
    try:
        row = conn.execute("SELECT code FROM variants WHERE id=?", (variant_id,)).fetchone()
        return str(row[0]) if row else None
    finally:
        conn.close()


def _brand_code(db_path: Path, brand_id=None) -> str | None:
    conn = _connect_ro(db_path)
    try:
        if brand_id is not None:
            row = conn.execute("SELECT code FROM brands WHERE id=?", (brand_id,)).fetchone()
            if row:
                return str(row[0])
        row = conn.execute("SELECT code FROM brands ORDER BY id LIMIT 1").fetchone()
        return str(row[0]) if row else None
    finally:
        conn.close()


def _price_rows(db_path: Path, variant_id) -> list[dict]:
    conn = _connect_ro(db_path)
    try:
        rows = conn.execute(
            "SELECT pp.id AS price_id, pp.product_id, pp.final_price, pp.current_price,"
            " p.display_name FROM product_prices pp JOIN products p ON p.id=pp.product_id"
            " WHERE pp.variant_id=? AND pp.active_in_variant=1 ORDER BY pp.id",
            (variant_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _price_map(db_path: Path, variant_id) -> dict[int, Decimal]:
    out: dict[int, Decimal] = {}
    for row in _price_rows(db_path, variant_id):
        value = _dec(row.get("final_price"))
        if value is None:
            value = _dec(row.get("current_price"))
        if value is not None:
            out[int(row["price_id"])] = value
    return out


def _integrity_ok(db_path: Path) -> bool:
    try:
        conn = _connect_ro(db_path)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return bool(row and str(row[0]).casefold() == "ok")
        finally:
            conn.close()
    except Exception:
        return False


def _target_for(ws: dict, *, need_manifest: bool = False) -> dict:
    targets = ws.get("targets") or []
    if need_manifest:
        for target in targets:
            if target.get("manifest_path") and Path(target["manifest_path"]).is_file():
                return target
    return targets[0] if targets else {}


def _decode_render(res: dict) -> np.ndarray | None:
    uri = res.get("image_data_uri") or ""
    if "," not in uri:
        return None
    raw = base64.b64decode(uri.split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as im:
        return np.asarray(im.convert("RGB")).astype(np.int16)


def _render(manifest_path, db_path, variant_id, page_slug, overrides=None,
            shrink_to_fit: bool = False, max_height: int = 1000):
    from autocarta import preview_engine as preview_engine

    res = preview_engine.render_page_preview(
        str(manifest_path), str(db_path), int(variant_id), str(page_slug),
        price_overrides=overrides, use_dirty_rects=False, prewarm=False,
        shrink_to_fit=bool(shrink_to_fit), max_height=int(max_height))
    arr = _decode_render(res) if res.get("ok") else None
    return res, arr


def _manifest_bboxes(manifest_path: Path) -> list[dict]:
    data = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    boxes: list[dict] = []
    for page in data.get("pages") or []:
        for layer in page.get("price_layers") or []:
            bbox = layer.get("bbox") or {}
            if bbox:
                boxes.append({"top": float(bbox.get("top") or 0),
                              "left": float(bbox.get("left") or 0),
                              "bottom": float(bbox.get("bottom") or 0),
                              "right": float(bbox.get("right") or 0),
                              "page_width": float(page.get("width") or data.get("width") or 0),
                              "page_height": float(page.get("height") or data.get("height") or 0)})
    return boxes


def _scale_box(box: dict, arr: np.ndarray) -> tuple[int, int, int, int]:
    pw = box.get("page_width") or 0
    ph = box.get("page_height") or 0
    sx = (arr.shape[1] / pw) if pw else 1.0
    sy = (arr.shape[0] / ph) if ph else 1.0
    top = max(0, int(round(float(box["top"]) * sy)))
    left = max(0, int(round(float(box["left"]) * sx)))
    bottom = min(arr.shape[0], int(round(float(box["bottom"]) * sy)))
    right = min(arr.shape[1], int(round(float(box["right"]) * sx)))
    return top, left, bottom, right


def _diff_outside(base: np.ndarray, edited: np.ndarray, boxes: list[dict],
                  manifest_path: Path, margin: float = 40.0) -> int:
    if base.shape != edited.shape or base.size == 0:
        return int(max(base.size, edited.size))
    changed = np.abs(base - edited).max(axis=2) > 0
    allowed = np.zeros(changed.shape, dtype=bool)
    h, w = changed.shape
    for box in boxes:
        top, left, bottom, right = _scale_box(box, edited)
        t = max(0, int(top - margin)); l = max(0, int(left - margin))
        b = min(h, int(bottom + margin)); r = min(w, int(right + margin))
        if b > t and r > l:
            allowed[t:b, l:r] = True
    return int((changed & ~allowed).sum())


def _ink_box(arr: np.ndarray, box: dict) -> tuple[int, int, int, int] | None:
    """(ancho, alto, right, abajo) de la tinta dentro de la caja de precio."""
    top, left, bottom, right = _scale_box(box, arr)
    if bottom <= top or right <= left:
        return None
    crop = arr[top:bottom, left:right]
    if crop.size == 0:
        return None
    corner = crop[0, 0].astype(np.int16)
    ink = np.abs(crop - corner).max(axis=2) > 40
    if not ink.any():
        return None
    ys, xs = np.nonzero(ink)
    return (int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1),
            int(left + xs.max()), int(top + ys.max()))


def _export(manifest_path, db_path, out_dir: Path) -> object:
    from autocarta.exporter.standalone_exporter import ExportOptions, export_from_manifest

    opts = ExportOptions(export_review_jpg=True, highlight_changes=False,
                         export_print_pdf=True, export_flat_tiff=False,
                         write_report_json=False, shrink_to_fit=False)
    return export_from_manifest(str(manifest_path), str(db_path), str(out_dir), opts)


def _find_export_file(report, out_dir: Path, suffix: str) -> Path | None:
    try:
        files = report.to_dict().get("files") or []
    except Exception:
        files = getattr(report, "files", []) or []
    for item in files:
        if isinstance(item, dict) and str(item.get("path") or "").lower().endswith(suffix):
            path = Path(item["path"])
            if path.is_file():
                return path
    hits = sorted(Path(out_dir).glob("*%s" % suffix))
    return hits[0] if hits else None


def _load_rgb(path: Path) -> np.ndarray:
    with Image.open(path) as im:
        return np.asarray(im.convert("RGB")).astype(np.int16)


def _slot_xy(slot: dict) -> tuple[float | None, float | None]:
    bj = slot.get("bbox_json")
    if isinstance(bj, str):
        try:
            bj = json.loads(bj or "{}")
        except (TypeError, ValueError):
            bj = {}
    if not isinstance(bj, dict):
        bj = {}
    box = bj.get("layer_bbox") or bj.get("bbox") or slot.get("bbox") or {}
    if not isinstance(box, dict):
        box = {}
    left = box.get("left"); right = box.get("right")
    line_left = bj.get("line_left", slot.get("line_left"))
    if line_left is not None:
        x = float(line_left)
    elif left is not None and right is not None:
        x = (float(left) + float(right)) / 2.0
    elif left is not None:
        x = float(left)
    else:
        x = None
    y = bj.get("line_y", slot.get("line_y"))
    if y is None:
        y = bj.get("line_top", slot.get("line_top", box.get("top")))
    return x, (float(y) if y is not None else None)


def _inversions(ranks: list[float]) -> int:
    total = 0
    for i in range(len(ranks)):
        for j in range(i + 1, len(ranks)):
            if ranks[i] > ranks[j]:
                total += 1
    return total


# --------------------------------------------------------------------------- #
# 1. prisas                                                                    #
# --------------------------------------------------------------------------- #
def _check_rapid_edit_undo_redo(out_dir: Path, app_dir, params: dict) -> dict:
    persona, check_id = "prisas", "rapid_edit_undo_redo"
    percent = params.get("percent", 15)
    single_price = str(params.get("single_price", "177"))
    prefer_real = bool(params.get("prefer_real", True))
    steps = [
        "Abre una copia desechable de la carta (01_AUTOCARTA_APP si existe; si no, fixture sintético).",
        "Aplica un ajuste masivo de +%s%% a toda la variante y luego cambia un precio individual a $%s." % (percent, single_price),
        "Deshaz el último cambio, deshaz el ajuste masivo, rehace ambos y cambia de página rápido (list_sheet_rows).",
        "Compara los precios de la base de datos con los esperados tras cada paso y con la vista previa renderizada.",
    ]
    failures: list[str] = []
    artifacts: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_prisas_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp, str(app_dir or ""))
        with _workspace(tmp_path, app_dir, prefer_real=prefer_real, with_compiled=True) as ws:
            target = _target_for(ws, need_manifest=True)
            db_path = ws["db_path"]
            variant_id = int(target.get("variant_id") or 0)
            brand_code = _brand_code(db_path, target.get("brand_id")) or target.get("brand_code") or ""
            variant_code = _variant_code(db_path, variant_id) or str(target.get("category_code") or "")
            rows0 = _price_rows(db_path, variant_id)
            if not rows0:
                return _outcome(findings=[_finding(
                    persona, check_id, "Sin precios activos para probar prisas", "high",
                    steps, "Al menos un precio activo en la copia desechable",
                    "La copia no devolvió precios activos.", params, roots=roots)])
            before = _price_map(db_path, variant_id)
            single_id = int(rows0[0]["price_id"])
            with _bridge(ws["ws_dir"]) as bridge:
                dry = bridge.bulk_adjust(brand_code, variant_code, "all", "percent", percent, dry_run=True)
                if not dry.get("ok"):
                    failures.append("el ajuste masivo (simulacro) falló: %s" % dry.get("error", ""))
                expected_bulk = {
                    int(c["product_price_id"]): _dec(c.get("new_price"))
                    for c in (dry.get("changes") or []) if c.get("product_price_id") is not None}
                applied = bridge.bulk_adjust(brand_code, variant_code, "all", "percent", percent, dry_run=False)
                if not applied.get("ok") and not failures:
                    failures.append("el ajuste masivo falló: %s" % applied.get("error", ""))
                after_bulk = _price_map(db_path, variant_id)
                for pid, expected in expected_bulk.items():
                    if expected is not None and after_bulk.get(pid) != expected:
                        failures.append("tras +%.0f%% el precio %s quedó en %s y se esperaba %s"
                                        % (float(percent), pid, after_bulk.get(pid), expected))
                        break
                edit = bridge.edit_cell(single_id, single_price)
                db_single = _price_map(db_path, variant_id).get(single_id)
                if not edit.get("ok") or db_single != _dec(single_price):
                    failures.append("el retoque individual a $%s no quedó en BD (res=%s, bd=%s)"
                                    % (single_price, edit.get("ok"), db_single))
                undo1 = bridge.undo_last_batch()
                if not undo1.get("ok") or undo1.get("rolled_back") is None:
                    failures.append("deshacer el retoque no revirtió nada: %s" % undo1.get("error", undo1.get("message", "")))
                elif _price_map(db_path, variant_id).get(single_id) != after_bulk.get(single_id):
                    failures.append("tras deshacer, el precio individual no volvió al valor del ajuste masivo")
                undo2 = bridge.undo_last_batch()
                if not undo2.get("ok") or undo2.get("rolled_back") is None:
                    failures.append("deshacer el ajuste masivo no revirtió nada: %s" % undo2.get("error", undo2.get("message", "")))
                elif _price_map(db_path, variant_id) != before:
                    failures.append("tras deshacer todo, la BD no volvió a los precios originales")
                redo1 = bridge.redo_last_batch()
                if not redo1.get("ok") or redo1.get("redone") is None:
                    failures.append("rehacer el ajuste masivo no reaplicó nada: %s" % redo1.get("error", redo1.get("message", "")))
                elif _price_map(db_path, variant_id) != after_bulk:
                    failures.append("tras rehacer, el ajuste masivo no quedó idéntico en BD")
                redo2 = bridge.redo_last_batch()
                if not redo2.get("ok") or redo2.get("redone") is None:
                    failures.append("rehacer el retoque individual no reaplicó nada: %s" % redo2.get("error", redo2.get("message", "")))
                elif _price_map(db_path, variant_id).get(single_id) != _dec(single_price):
                    failures.append("tras rehacer todo, el precio individual no quedó en $%s" % single_price)
                sheet = bridge.list_sheet_rows(brand_code, variant_code)
                if not sheet.get("ok"):
                    failures.append("cambiar de página rápido (list_sheet_rows) falló: %s" % sheet.get("error", ""))
            manifest_path = target.get("manifest_path")
            page_slug = target.get("page_slug")
            if manifest_path and page_slug:
                overrides = {}
                conn = _connect_ro(db_path)
                try:
                    finals = _price_map(db_path, variant_id)
                    id_map = conn.execute(
                        "SELECT pp.id AS price_id, pp.product_id FROM product_prices pp"
                        " WHERE pp.variant_id=? AND pp.active_in_variant=1", (variant_id,)).fetchall()
                    for row in id_map:
                        value = finals.get(int(row["price_id"]))
                        if value is not None:
                            overrides[int(row["product_id"])] = str(value)
                finally:
                    conn.close()
                res_a, arr_a = _render(manifest_path, db_path, variant_id, page_slug)
                res_b, arr_b = (None, None)
                if res_a.get("ok") and arr_a is not None:
                    res_b, arr_b = _render(manifest_path, db_path, variant_id, page_slug,
                                           overrides=overrides)
                if not res_a.get("ok") or arr_a is None:
                    failures.append("la vista previa tras rehacer no renderizó: %s" % res_a.get("error", ""))
                elif arr_b is None or arr_a.shape != arr_b.shape or int(np.abs(arr_a - arr_b).max(initial=0)) != 0:
                    failures.append("la vista previa no coincide pixel a pixel con los precios de la BD")
            if not _integrity_ok(db_path):
                failures.append("la copia quedó corrupta (integrity_check no ok) tras undo/redo")
            if failures:
                return _outcome(findings=[_finding(
                    persona, check_id,
                    "Deshacer/rehacer rápido deja precios distintos en BD y vista previa",
                    "high", steps,
                    "Tras +%.0f%%, retoque, undo ×2 y redo ×2, BD y vista previa coinciden al centavo" % float(percent),
                    "; ".join(failures[:5]), params, artifacts=artifacts, roots=roots)],
                    artifacts=artifacts)
    return _outcome(artifacts=artifacts)


def _check_whitespace_and_weird_price_input(out_dir: Path, app_dir, params: dict) -> dict:
    persona, check_id = "prisas", "whitespace_and_weird_price_input"
    # kind: "valid" (absoluto limpio), "invalid" (rechazo sin tocar BD),
    # "relative" ("-50" es atajo relativo de la hoja: resta $50 por diseño;
    # spreadsheet.evaluate_formula lo documenta así y rechaza negativos).
    cases = [
        ("  $ 125.00 ", Decimal("125.00"), "valid"),
        ("125", Decimal("125"), "valid"),
        ("", None, "invalid"),
        ("=-50", None, "invalid"),
        ("abc", None, "invalid"),
        ("-50", Decimal("-50"), "relative"),
    ]
    steps = [
        "En una copia desechable, toma un precio activo y escribe: \"  $ 125.00 \", \"125\", \"\", \"=-50\", \"abc\" y \"-50\".",
        "Intenta guardarlos uno por uno con edit_cell de AutoCartaBridge.",
        "Verifica que los válidos queden limpios en $125, que vacíos/negativos absolutos/texto se rechacen sin tocar la BD, y que \"-50\" solo actúe como atajo relativo (-$50, nunca un precio absoluto negativo). La base debe seguir íntegra.",
    ]
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_prisas_ws_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp, str(app_dir or ""))
        with _workspace(tmp_path, app_dir, prefer_real=False, with_compiled=False) as ws:
            db_path = ws["db_path"]
            target = _target_for(ws)
            variant_id = int(target.get("variant_id") or 0)
            rows0 = _price_rows(db_path, variant_id)
            if not rows0:
                return _outcome(findings=[_finding(
                    persona, check_id, "Sin precios para probar entradas raras", "high",
                    steps, "Al menos un precio activo", "La copia no devolvió precios.",
                    params, roots=roots)])
            price_id = int(rows0[0]["price_id"])
            with _bridge(ws["ws_dir"]) as bridge:
                for raw, expected_price, kind in cases:
                    before = _price_map(db_path, variant_id).get(price_id)
                    try:
                        res = bridge.edit_cell(price_id, raw)
                    except Exception as exc:  # el guard ya debería atraparlo
                        res = {"ok": False, "error": _clean(exc, *roots)}
                    after = _price_map(db_path, variant_id).get(price_id)
                    accepted = bool(res.get("ok"))
                    if kind == "valid":
                        if not accepted:
                            failures.append("el valor válido %r fue rechazado: %s" % (raw, res.get("error", "")))
                        elif after != expected_price:
                            failures.append("el valor %r quedó en %s y se esperaba %s" % (raw, after, expected_price))
                    elif kind == "relative":
                        want = (before + expected_price) if (before is not None and expected_price is not None) else None
                        if accepted and after != want:
                            failures.append("el atajo relativo %r quedó en %s y se esperaba %s (antes %s)" % (raw, after, want, before))
                        if not accepted and after != before:
                            failures.append("el atajo relativo %r se rechazó pero sí mutó la BD (%s -> %s)" % (raw, before, after))
                        if after is not None and after < 0:
                            failures.append("el atajo relativo %r produjo un precio negativo (%s)" % (raw, after))
                    else:
                        if accepted:
                            failures.append("el valor inválido %r fue ACEPTADO y quedó en %s (antes %s)" % (raw, after, before))
                        elif after != before:
                            failures.append("el valor inválido %r se rechazó pero sí mutó la BD (%s -> %s)" % (raw, before, after))
            if not _integrity_ok(db_path):
                failures.append("la BD quedó corrupta tras las entradas raras")
            if len(_price_rows(db_path, variant_id)) != len(rows0):
                failures.append("el número de precios cambió tras entradas inválidas")
            if failures:
                return _outcome(findings=[_finding(
                    persona, check_id,
                    "Precios con espacios o basura se guardan mal o se aceptan",
                    "high", steps,
                    "\"  $ 125.00 \" y \"125\" limpios a 125; \"\", \"=-50\" y \"abc\" rechazados sin tocar la BD; \"-50\" solo como relativo",
                    "; ".join(failures[:5]), params, roots=roots)])
    return _outcome()


# --------------------------------------------------------------------------- #
# 2. excel_sucio                                                               #
# --------------------------------------------------------------------------- #
def _build_dirty_corpus(root: Path):
    from autocarta.db.repository import CatalogRepository
    from autocarta.excel.importer import canonical_name
    from openpyxl import Workbook

    now = "2026-11-24T00:00:00+00:00"
    menu = "desayunos"
    catalog = [
        ("Chilaquiles", 150), ("Huevos rancheros", 120), ("Sopa de tortilla", 95),
        ("Enchiladas suizas", 160), ("Tamales de la casa", 80), ("Flan napolitano", 60),
    ]
    db_path = root / "catalogo_sucio.sqlite"
    repo = CatalogRepository(str(db_path))
    conn = repo.conn
    try:
        brand_id = int(conn.execute(
            "INSERT INTO brands (code, name, created_at) VALUES ('MVC','Mi Viejo Café',?)",
            (now,)).lastrowid)
        variant_id = int(conn.execute(
            "INSERT INTO variants (brand_id, code, name) VALUES (?,'puebla','Puebla')",
            (brand_id,)).lastrowid)
        product_ids = {}
        for name, price in catalog:
            pid = int(conn.execute(
                "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
                " display_name, portion, is_active, created_at, updated_at)"
                " VALUES (?,?,'',?,?,NULL,1,?,?)",
                (brand_id, menu, canonical_name(name), name, now, now)).lastrowid)
            product_ids[name] = pid
            conn.execute(
                "INSERT INTO product_prices (product_id, variant_id, price_label,"
                " current_price, final_price, active_in_variant, updated_at)"
                " VALUES (?,?,'default',?,?,1,?)", (pid, variant_id, str(price), str(price), now))
        # Slots de carta enlazados (como una carta real ya vinculada al catálogo):
        # sin ellos el diff no puede emparejar contra la carta.
        template_id = int(conn.execute(
            "INSERT INTO templates (brand_id, variant_id, menu_type, name, created_at)"
            " VALUES (?,?,?,?,?)", (brand_id, variant_id, menu, "Sucio Pag 1", now)).lastrowid)
        for idx, (name, price) in enumerate(catalog):
            conn.execute(
                "INSERT INTO blueprint_slots(template_id,slot_key,page_name,"
                "layer_index,layer_path,layer_name,layer_visible,token_start,"
                "token_end,amount_start,amount_end,original_token,original_amount,"
                "matched_dish_text,product_id,confidence,status,updated_at) "
                "VALUES(?,?,?,?,?,?,?,0,0,0,0,?,?,?,?,?,?,'t')",
                (template_id, "s%d" % idx, "Pag 1", idx, "Pag 1 / %d" % idx,
                 name.split()[0], 1, "$%s" % price, str(price), name,
                 product_ids[name], 0.95, "confirmed"))
        conn.commit()
    finally:
        repo.close()

    header = ["Cantidad", "Producto", "Precio actual", "% costo", "$ costo", "% util",
              "$ util", "Incremento %", "$ incremento", "Precio final", "Notas"]
    # (nombre crudo en Excel, precio crudo) — sucio a propósito.
    rows = [
        ("  Chilaqiles  ", "$$165.00"),          # typo + $ repetido + espacios
        ("", None),                              # fila vacía en medio
        ("Huevos rrancheros", 135),              # typo 2 + cambio
        ("Sopa   de  tortilla", 95),             # espacios dobles, sin cambio
        ("Enchiladas suizas", "$175.00"),        # cambio real
        ("tamales DE LA casa", 80),              # mayúsculas mezcladas
        ("Tamales de la casa", 80),              # duplicado exacto
        ("Flan napolitano", 60),
        ("Tarta de limón", 110),                 # alta real 1
        ("Chiles en nogada", 230),               # alta real 2
    ]
    xlsx_path = root / "precios_sucios.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = menu
    ws.append(header)
    ws.append(["", "ANTOJITOS"])
    dish_names: list[str] = []
    for name, price in rows:
        if name:
            ws.append(["1", name, price, None, None, None, None, None, None, price, ""])
            dish_names.append(name)
        else:
            ws.append(["", None, None, None, None, None, None, None, None, None, None])
    wb.save(str(xlsx_path))
    wb.close()
    return db_path, xlsx_path, brand_id, variant_id, menu, dish_names


def _check_dirty_excel_roundtrip(out_dir: Path, app_dir, params: dict) -> dict:
    persona, check_id = "excel_sucio", "dirty_excel_roundtrip"
    steps = [
        "Crea en una carpeta temporal una BD con 6 platillos y un Excel sucio: \"  Chilaqiles  \" a \"$$165.00\", fila vacía en medio, \"Huevos rrancheros\" a 135, espacios dobles, duplicado de tamales y 2 altas (Tarta de limón, Chiles en nogada).",
        "Cruza el Excel contra el catálogo con diff_excel_vs_catalog y pasa los nombres por check_dish_batch.",
        "Verifica que no haya crashes, que los precios se parseen exactos, que se detecten las 2 altas y los 2 errores de dedo, y que no se inventen altas por typos, espacios o duplicados.",
    ]
    try:
        import openpyxl  # noqa: F401
    except Exception:
        return _outcome(skipped_reason="openpyxl no disponible: cruce Excel omitido sin falsos bugs")
    expected_changes = {"Chilaquiles": 165.0, "Huevos rancheros": 135.0, "Enchiladas suizas": 175.0}
    expected_additions = {_norm_name("Tarta de limón"), _norm_name("Chiles en nogada")}
    # BH-001: flagged se construye con los nombres CRUDOS del Excel, asi que la
    # expectativa debe ser la grafia cruda con el error ("rrancheros"), no la
    # corregida ("rancheros"): con la corregida el check jamas pasaba aunque
    # spellcheck marcara bien el typo.
    expected_typos = {_norm_name("Chilaqiles"), _norm_name("Huevos rrancheros")}
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_excel_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp,)
        db_path, xlsx_path, brand_id, variant_id, menu, dish_names = _build_dirty_corpus(tmp_path)
        from autocarta.excel_sync import diff_excel_vs_catalog
        from autocarta.spellcheck import check_dish_batch

        try:
            diff = diff_excel_vs_catalog(
                str(xlsx_path), str(db_path), int(brand_id), int(variant_id),
                selected_sheets=[{"sheet_name": menu, "menu_type": menu}])
        except Exception as exc:
            return _outcome(findings=[_finding(
                persona, check_id, "El Excel sucio truena el cruce contra el catálogo", "critical",
                steps, "diff_excel_vs_catalog termina sin crash con el Excel sucio",
                "Excepción al cruzar: %s" % _clean(exc, *roots), params, roots=roots)])
        if not diff.get("ok"):
            failures.append("diff_excel_vs_catalog no ok: %s" % diff.get("error", ""))
            diff = {**diff, "matched": [], "to_add_candidates": []}
        changed = {}
        for matched in diff.get("matched") or []:
            if matched.get("price_differs"):
                changed[str(matched.get("display_name") or "")] = _dec(matched.get("excel_price"))
        for name, expected in expected_changes.items():
            got = changed.get(name)
            if got is None or float(got) != expected:
                failures.append("cambio de precio de %s no detectado exacto (esperado %s, llegó %s)"
                                % (name, expected, got))
        detected_add = {_norm_name(c.get("excel_name") or c.get("display_name") or "")
                        for c in diff.get("to_add_candidates") or []}
        missing_add = expected_additions - detected_add
        if missing_add:
            failures.append("altas reales no detectadas: %s" % sorted(missing_add))
        false_add = detected_add - expected_additions
        if false_add:
            failures.append("altas inventadas por typos/espacios/duplicados: %s" % sorted(false_add))
        try:
            spell = check_dish_batch([{"display_name": n} for n in dish_names])
        except Exception as exc:
            failures.append("check_dish_batch tronó: %s" % _clean(exc, *roots))
            spell = {"by_index": {}}
        flagged = set()
        by_index = spell.get("by_index") or {}
        for idx, raw_name in enumerate(dish_names):
            res = by_index.get(idx) or by_index.get(str(idx)) or {}
            if res.get("has_issues"):
                flagged.add(_norm_name(raw_name))
        missing_typos = expected_typos - flagged
        if missing_typos:
            failures.append("errores de dedo no marcados: %s" % sorted(missing_typos))
        if failures:
            return _outcome(findings=[_finding(
                persona, check_id,
                "El Excel sucio pierde precios, inventa altas o no marca errores de dedo",
                "high", steps,
                "Precios exactos (165/135/175), altas = Tarta de limón y Chiles en nogada, typos marcados, sin crash",
                "; ".join(failures[:5]), params, roots=roots,
                metrics={"excel_rows": len(dish_names)})])
    return _outcome()


def _exported_product_order(xlsx_path: Path) -> list[dict]:
    from openpyxl import load_workbook

    wb = load_workbook(str(xlsx_path), read_only=True, data_only=True)
    try:
        rows: list[dict] = []
        for ws in wb.worksheets:
            section = ""
            for row in ws.iter_rows(min_row=2, values_only=True):
                name = str(row[0] or "").strip() if row else ""
                if not name:
                    continue
                rest_empty = all(v is None for v in row[1:])
                has_price = any(isinstance(v, (int, float)) for v in row[2:])
                if rest_empty and not has_price:
                    section = name
                    continue
                rows.append({"sheet": ws.title, "section": section, "name": name,
                             "portion": str(row[1] or "").strip() if len(row) > 1 else ""})
        return rows
    finally:
        wb.close()


def _check_auto_excel_categories_and_order(out_dir: Path, app_dir, params: dict) -> dict:
    persona, check_id = "excel_sucio", "auto_excel_categories_and_order"
    steps = [
        "En una copia desechable de la app (o fixture sintético si no hay), ejecuta export_excel_from_catalog.",
        "Lee el Excel maestro generado y verifica el orden natural de páginas/secciones (Pag 1, 3, 5… nunca Pag 1, 11, 13, 3).",
        "Comprueba que los productos sigan el orden visual de sus slots (0 inversiones) y que excluded_no_price_count coincida con la BD: nadie desaparece en silencio.",
    ]
    try:
        import openpyxl  # noqa: F401
    except Exception:
        return _outcome(skipped_reason="openpyxl no disponible: Excel maestro omitido sin falsos bugs")
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_excel_out_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp, str(app_dir or ""))
        with _workspace(tmp_path, app_dir, prefer_real=True, with_compiled=False) as ws:
            db_path = ws["db_path"]
            brand_code = _brand_code(db_path, (_target_for(ws).get("brand_id"))) or ""
            from autocarta import onboarding

            out_xlsx = tmp_path / "excel_maestro.xlsx"
            res = onboarding.export_excel_from_catalog(str(db_path), brand_code, str(out_xlsx))
            if not res.get("ok") or not out_xlsx.is_file():
                return _outcome(findings=[_finding(
                    persona, check_id, "La exportación del Excel maestro no se generó", "high",
                    steps, "Excel maestro .xlsx válido en la copia desechable",
                    "export_excel_from_catalog no ok: %s" % res.get("error", ""), params, roots=roots)])
            conn = _connect_ro(db_path)
            try:
                brand_row = conn.execute("SELECT id FROM brands WHERE code=?", (brand_code,)).fetchone()
                brand_id = int(brand_row[0]) if brand_row else None
                expected_excluded = 0
                product_by_key: dict[tuple[str, str], int] = {}
                if brand_id is not None:
                    expected_excluded = int(conn.execute(
                        "SELECT COUNT(*) FROM products p WHERE p.brand_id=? AND p.is_active=1"
                        " AND NOT EXISTS (SELECT 1 FROM product_prices pp"
                        " WHERE pp.product_id=p.id AND pp.active_in_variant=1)",
                        (brand_id,)).fetchone()[0])
                    for row in conn.execute(
                            "SELECT id, display_name, portion FROM products WHERE brand_id=?",
                            (brand_id,)):
                        product_by_key[(_norm_name(row["display_name"]),
                                        str(row["portion"] or "").strip())] = int(row["id"])
                slot_rows = [dict(r) for r in conn.execute(
                    "SELECT bs.id, bs.product_id, bs.page_name, bs.bbox_json, bs.line_index,"
                    " bs.token_start FROM blueprint_slots bs"
                    " JOIN templates t ON t.id=bs.template_id JOIN brands b ON b.id=t.brand_id"
                    " WHERE b.code=? AND bs.product_id IS NOT NULL", (brand_code,))]
            finally:
                conn.close()
            reported = int(res.get("excluded_no_price_count") or 0)
            if reported != expected_excluded:
                failures.append("excluded_no_price_count=%d pero la BD tiene %d activos sin precio"
                                % (reported, expected_excluded))
            if len(res.get("excluded_no_price_names") or []) != reported:
                failures.append("la lista de excluidos sin precio no cuadra con su conteo (%d nombres)"
                                % len(res.get("excluded_no_price_names") or []))
            exported = _exported_product_order(out_xlsx)
            if not exported:
                failures.append("el Excel maestro salió sin productos")
            last_by_sheet: dict[str, int] = {}
            for row in exported:
                m = re.search(r"(?:pag|p[aá]gina)\s*[-_]*\s*0*(\d+)", row["section"], re.IGNORECASE)
                if m:
                    num = int(m.group(1))
                    prev = last_by_sheet.get(row["sheet"])
                    if prev is not None and num < prev:
                        failures.append("orden de páginas no natural en hoja %s: Pag %d después de Pag %d"
                                        % (row["sheet"], num, prev))
                        break
                    last_by_sheet[row["sheet"]] = num
            if slot_rows:
                from autocarta.blueprint.spatial_order import assign_visual_orders

                ranks = assign_visual_orders(slot_rows)
                best_rank: dict[int, float] = {}
                for slot in slot_rows:
                    rank = ranks.get(slot["id"])
                    pid = int(slot["product_id"])
                    if rank is not None and (pid not in best_rank or rank < best_rank[pid]):
                        best_rank[pid] = rank
                exported_ranks = []
                for row in exported:
                    pid = product_by_key.get((_norm_name(row["name"]), row["portion"]))
                    if pid is not None and pid in best_rank:
                        exported_ranks.append(best_rank[pid])
                inv = _inversions(exported_ranks)
                if inv:
                    failures.append("%d inversiones contra el orden visual real de los slots" % inv)
            if failures:
                return _outcome(findings=[_finding(
                    persona, check_id,
                    "El Excel maestro desordena páginas/productos o pierde filas en silencio",
                    "high", steps,
                    "Páginas en orden natural, productos por orden visual (0 inversiones) y excluidos sin precio reportados exactos",
                    "; ".join(failures[:5]), params, roots=roots,
                    metrics={"rows_written": int(res.get("rows_written") or 0),
                             "excluded_no_price_count": reported})])
    return _outcome()


# --------------------------------------------------------------------------- #
# 3. cartas_nuevas                                                             #
# --------------------------------------------------------------------------- #
def _check_spanish_sections_and_no_ghosts(out_dir: Path, app_dir, params: dict) -> dict:
    persona, check_id = "cartas_nuevas", "spanish_sections_and_no_ghosts"
    steps = [
        "Pregunta al detector de secciones (is_section_heading_text) por títulos en español: \"Bebidas calientes\" en grupo Título con acento, \"Jugos de fruta\" en grupo Sección, \"Bebidas\" a secas y platillos reales como \"Capuchino clasico\".",
        "Fusiona un título partido en dos capas (\"Bebidas\" + \"calientes\") con _merge_heading_entries.",
        "Ordena 6 renglones de dos columnas con _order_page_slots y verifica izquierda ↑↓ y luego derecha ↑↓, sin intercalar ni crear platillos fantasma.",
    ]
    failures: list[str] = []
    from autocarta.blueprint.matcher import is_section_heading_text

    heading_cases = [
        ("Bebidas calientes", "Pag 1 / Título / Bebidas calientes", True),
        ("Bebidas frías", "Pag 1 / Título / Bebidas frías", True),
        ("Jugos de fruta", "Pag 1 / Sección / Jugos de fruta", True),
        ("Desayunos para empezar", "Pag 1 / Encabezados / Desayunos para empezar", True),
        ("Lo que sea", "Pag 1 / Título / Lo que sea", True),
        ("Bebidas", "Pag 1 / Platillos / Bebidas", True),
        ("Capuchino clasico", "Pag 1 / Platillos / Capuchino", False),
        ("Lasaña a la boloñesa", "Pag 1 / Platillos / Lasaña", False),
    ]
    for text, path, expected in heading_cases:
        got = bool(is_section_heading_text(text, path))
        if got != expected:
            failures.append("%r en %r se clasificó sección=%s y se esperaba %s (fantasma o sección perdida)"
                            % (text, path, got, expected))
    try:
        from autocarta.blueprint.matcher import _merge_heading_entries

        entries = [
            {"text": "Bebidas", "page": "Pag 1", "size": 40.0,
             "bbox": {"top": 0.0, "left": 0.0, "bottom": 40.0, "right": 200.0}},
            {"text": "calientes", "page": "Pag 1", "size": 40.0,
             "bbox": {"top": 50.0, "left": 0.0, "bottom": 90.0, "right": 180.0}},
        ]
        merged = _merge_heading_entries(entries)
        merged_texts = [_norm_name(e.get("text") or "") for e in merged]
        if "bebidas calientes" not in merged_texts:
            failures.append("el título partido Bebidas+calientes no se fusionó en una sección (quedó %s)"
                            % merged_texts)
    except Exception as exc:
        failures.append("no se pudo probar la fusión de título partido: %s" % exc)

    def slot(idx, x, y):
        return {"id": idx, "token_start": 0,
                "bbox": {"left": float(x), "top": float(y),
                         "right": float(x + 200), "bottom": float(y + 40)}}

    shuffled = [slot(5, 2100, 550), slot(1, 900, 100), slot(4, 2100, 350),
                slot(2, 900, 300), slot(6, 2100, 150), slot(3, 900, 500)]
    expected_order = [1, 2, 3, 6, 4, 5]
    try:
        from autocarta.webview_bridge import _order_page_slots

        ordered = [int(s["id"]) for s in _order_page_slots(list(shuffled))]
    except Exception:
        from autocarta.blueprint.spatial_order import compute_page_visual_order

        ordered = [int(s["id"]) for s in compute_page_visual_order(list(shuffled), 2600)]
    if ordered != expected_order:
        failures.append("orden de dos columnas incorrecto: llegó %s y se esperaba %s (izq ↑↓, luego der ↑↓)"
                        % (ordered, expected_order))
    if failures:
        return _outcome(findings=[_finding(
            persona, check_id,
            "Secciones en español no se detectan o el orden de columnas intercala",
            "high", steps,
            "Títulos en español (partidos y en grupo Título) = sección; platillos reales ≠ sección; columnas sin intercalar",
            "; ".join(failures[:5]), params)])
    return _outcome()


def _oracle_order(slots: list[dict]) -> list[int]:
    """Oráculo independiente: parte por el hueco mayor en x y ordena y ↑ dentro de cada columna."""
    points = []
    for slot in slots:
        x, y = _slot_xy(slot)
        points.append((int(slot["id"]), x, y))
    xs = sorted({x for _i, x, _y in points if x is not None})
    cut = None
    if len(xs) > 1:
        gaps = [(xs[i + 1] - xs[i], xs[i]) for i in range(len(xs) - 1)]
        cut = max(gaps)[1]

    def key(point):
        _i, x, y = point
        col = 0 if (cut is None or x is None or x <= cut) else 1
        return (col, y if y is not None else float("inf"), x if x is not None else float("inf"), point[0])

    return [pid for pid, _x, _y in sorted(points, key=key)]


def _check_real_card_order_audit(out_dir: Path, app_dir, params: dict) -> dict:
    persona, check_id = "cartas_nuevas", "real_card_order_audit"
    expected_count = int(params.get("expected_count", 77))
    steps = [
        "Sin app local real (01_AUTOCARTA_APP) el check se omite limpiamente; con ella, trabaja sobre copia aislada.",
        "Cuenta los slots de la plantilla real y compara _order_page_slots contra un orden de columnas calculado aparte.",
        "Revisa con list_sheet_rows que visual_order nunca baje dentro de una página y con export_excel_from_catalog que el Excel respete el mismo orden (0 inversiones en las tres salidas).",
    ]
    source = None
    if find_local_app_dir is not None:
        try:
            source = find_local_app_dir(app_dir) if app_dir is not None else find_local_app_dir()
        except Exception:
            source = None
    if source is None:
        return _outcome(skipped_reason="sin 01_AUTOCARTA_APP local: auditoría de carta real omitida")
    try:
        import openpyxl  # noqa: F401
    except Exception:
        return _outcome(skipped_reason="openpyxl no disponible: auditoría Excel real omitida")
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_hospitales_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp, str(source))
        with _workspace(tmp_path, app_dir, prefer_real=True, with_compiled=False) as ws:
            if ws["mode"] != "real":
                return _outcome(skipped_reason="la copia real no pudo aislarse: auditoría omitida")
            db_path = ws["db_path"]
            conn = _connect_ro(db_path)
            try:
                row = conn.execute(
                    "SELECT bs.template_id, COUNT(*) AS n FROM blueprint_slots bs"
                    " GROUP BY bs.template_id ORDER BY n DESC LIMIT 1").fetchone()
                if not row:
                    return _outcome(skipped_reason="la copia real no tiene slots: auditoría omitida")
                template_id = int(row[0])
                slot_count = int(row[1])
                tpl = conn.execute(
                    "SELECT t.brand_id, t.variant_id, b.code FROM templates t"
                    " JOIN brands b ON b.id=t.brand_id WHERE t.id=?", (template_id,)).fetchone()
                brand_code = str(tpl[2]) if tpl else ""
                variant_id = int(tpl[1]) if tpl and tpl[1] is not None else 0
                slot_rows = [dict(r) for r in conn.execute(
                    "SELECT id, product_id, page_name, bbox_json, line_index, token_start"
                    " FROM blueprint_slots WHERE template_id=? AND product_id IS NOT NULL"
                    " ORDER BY id", (template_id,))]
                product_by_key: dict[tuple[str, str], int] = {}
                if tpl:
                    for r in conn.execute(
                            "SELECT id, display_name, portion FROM products WHERE brand_id=?",
                            (int(tpl[0]),)):
                        product_by_key[(_norm_name(r["display_name"]),
                                        str(r["portion"] or "").strip())] = int(r["id"])
            finally:
                conn.close()
            if slot_count != expected_count:
                failures.append("la plantilla real tiene %d slots y se esperaban %d productos"
                                % (slot_count, expected_count))
            from autocarta.webview_bridge import _order_page_slots

            by_page: dict[str, list[dict]] = {}
            for slot in slot_rows:
                by_page.setdefault(str(slot.get("page_name") or ""), []).append(slot)
            mismatches = 0
            for page_slots in by_page.values():
                expected = _oracle_order(page_slots)
                got = [int(s["id"]) for s in _order_page_slots(list(page_slots))]
                mismatches += sum(1 for a, b in zip(got, expected) if a != b)
                mismatches += abs(len(got) - len(expected))
            if mismatches:
                failures.append("_order_page_slots difiere del orden de columnas esperado en %d posiciones"
                                % mismatches)
            variant_code = _variant_code(db_path, variant_id) or ""
            sheet_inversions = 0
            with _bridge(ws["ws_dir"]) as bridge:
                sheet = bridge.list_sheet_rows(brand_code, variant_code)
                if not sheet.get("ok"):
                    failures.append("list_sheet_rows falló sobre la copia real: %s" % sheet.get("error", ""))
                else:
                    last: dict[str, float] = {}
                    for item in sheet.get("items") or []:
                        page = str(item.get("page_name") or "")
                        vo = item.get("visual_order")
                        if page and vo is not None:
                            if page in last and float(vo) < last[page]:
                                sheet_inversions += 1
                            last[page] = float(vo)
            if sheet_inversions:
                failures.append("list_sheet_rows baja visual_order %d veces dentro de una página"
                                % sheet_inversions)
            from autocarta import onboarding

            out_xlsx = tmp_path / "hospitales.xlsx"
            res = onboarding.export_excel_from_catalog(str(db_path), brand_code, str(out_xlsx))
            if not res.get("ok"):
                failures.append("export_excel_from_catalog falló sobre la copia real: %s" % res.get("error", ""))
            elif slot_rows:
                from autocarta.blueprint.spatial_order import assign_visual_orders

                ranks = assign_visual_orders(slot_rows)
                best_rank: dict[int, float] = {}
                for slot in slot_rows:
                    rank = ranks.get(int(slot["id"]))
                    pid = int(slot["product_id"])
                    if rank is not None and (pid not in best_rank or rank < best_rank[pid]):
                        best_rank[pid] = rank
                exported_ranks = []
                for row in _exported_product_order(out_xlsx):
                    pid = product_by_key.get((_norm_name(row["name"]), row["portion"]))
                    if pid is not None and pid in best_rank:
                        exported_ranks.append(best_rank[pid])
                inv = _inversions(exported_ranks)
                if inv:
                    failures.append("el Excel maestro tiene %d inversiones contra el orden visual real" % inv)
            if failures:
                return _outcome(findings=[_finding(
                    persona, check_id,
                    "La carta real de Hospitales sale desordenada en alguna salida",
                    "high", steps,
                    "%d productos con 0 inversiones en _order_page_slots, list_sheet_rows y Excel maestro" % expected_count,
                    "; ".join(failures[:5]), params, roots=roots,
                    metrics={"slot_count": slot_count})])
    return _outcome()


# --------------------------------------------------------------------------- #
# 4. agresivo                                                                   #
# --------------------------------------------------------------------------- #
def _check_stress_plus_100_and_59(out_dir: Path, app_dir, params: dict) -> dict:
    persona, check_id = "agresivo", "stress_plus_100_and_59_font_invariance"
    percents = [float(p) for p in params.get("percents", [100, 59])]
    prefer_real = bool(params.get("prefer_real", False))
    steps = [
        "En copia desechable (app real si prefer_real=true y existe; si no, fixture sintético), aplica +%s%% y +%s%% con ajuste masivo." % (percents[0], percents[1] if len(percents) > 1 else percents[0]),
        "Compara cada precio de BD contra el cálculo exacto preview_adjustment.",
        "Exporta a 300 DPI con shrink_to_fit=False (JPG+PDF), verifica que la fuente no se achique ni se corten dígitos y que haya 0 píxeles fuera de las zonas de precio + margen; guarda un JPG de muestra.",
    ]
    failures: list[str] = []
    artifacts: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_agresivo_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp, str(app_dir or ""))
        if prefer_real:
            source = find_local_app_dir(app_dir) if (find_local_app_dir and app_dir) else (
                find_local_app_dir() if find_local_app_dir else None)
            if source is not None:
                from autocarta.pricing.bulk import preview_adjustment

                with _workspace(tmp_path / "real", app_dir, prefer_real=True,
                                with_compiled=False) as ws_real:
                    if ws_real["mode"] == "real":
                        target_r = _target_for(ws_real)
                        db_r = ws_real["db_path"]
                        vid_r = int(target_r.get("variant_id") or 0)
                        brand_r = _brand_code(db_r, target_r.get("brand_id")) or ""
                        code_r = _variant_code(db_r, vid_r) or ""
                        base_r = _price_map(db_r, vid_r)
                        with _bridge(ws_real["ws_dir"]) as bridge_r:
                            for pct in percents:
                                bridge_r.bulk_adjust(brand_r, code_r, "all", "percent", pct, dry_run=False)
                                got_r = _price_map(db_r, vid_r)
                                for pid, old in base_r.items():
                                    expected = preview_adjustment(old, percent=pct)["new_price"]
                                    if got_r.get(pid) != expected:
                                        failures.append("+%.0f%% real: precio %s quedó %s y la fórmula da %s"
                                                        % (pct, pid, got_r.get(pid), expected))
                                        break
                                from autocarta.db.repository import CatalogRepository

                                repo = CatalogRepository(str(db_r))
                                try:
                                    for pid_r, old_r in base_r.items():
                                        repo.update_price(pid_r, final_price=old_r)
                                    repo.conn.commit()
                                finally:
                                    repo.close()
        with _workspace(tmp_path, app_dir, prefer_real=False, with_compiled=False) as ws:
            if ws["fixture"] is None:
                return _outcome(findings=[_finding(
                    persona, check_id, "Sin fixture para la prueba agresiva", "high", steps,
                    "Fixture sintético reproducibe", "No se pudo crear el fixture.", params, roots=roots)])
            fx = ws["fixture"]
            db_path = ws["db_path"]
            manifest_path = Path(fx["manifest_path"])
            variant_id = int(fx["variant_id"])
            page_slug = fx["page_slug"]
            brand_code = fx["brand_code"]
            variant_code = fx["variant_code"]
            boxes = _manifest_bboxes(manifest_path)
            layers = (fx.get("manifest") or {}).get("pages", [{}])[0].get("price_layers") or []
            product_by_layer = []
            for layer in layers:
                slot0 = (layer.get("slots") or [{}])[0]
                product_by_layer.append((layer.get("bbox") or {},
                                         int(slot0.get("product_id") or 0)))
            base_prices = _price_map(db_path, variant_id)
            base_out = tmp_path / "exp_base"
            base_report = _export(manifest_path, db_path, base_out)
            base_jpg = _find_export_file(base_report, base_out, ".jpg")
            if base_jpg is None:
                failures.append("la exportación base (sin cambios) no generó JPG")
            base_arr = _load_rgb(base_jpg) if base_jpg is not None else None
            from autocarta.exporter.standalone_exporter import ExportOptions
            from autocarta.pricing.bulk import preview_adjustment

            if ExportOptions().shrink_to_fit is not False:
                failures.append("ExportOptions por defecto encendió shrink_to_fit (la fuente se achicaría)")
            sample_saved = False
            for pct in percents:
                expected_map = {pid: preview_adjustment(old, percent=pct)["new_price"]
                                for pid, old in base_prices.items()}
                with _bridge(ws["ws_dir"]) as bridge:
                    applied = bridge.bulk_adjust(brand_code, variant_code, "all", "percent", pct, dry_run=False)
                if not applied.get("ok"):
                    failures.append("+%.0f%%: el ajuste masivo falló: %s" % (pct, applied.get("error", "")))
                    continue
                got_map = _price_map(db_path, variant_id)
                for pid, expected in expected_map.items():
                    if got_map.get(pid) != expected:
                        failures.append("+%.0f%%: precio %s quedó %s y la fórmula exacta da %s"
                                        % (pct, pid, got_map.get(pid), expected))
                        break
                out_pct = tmp_path / ("exp_%d" % int(pct))
                report = _export(manifest_path, db_path, out_pct)
                jpg = _find_export_file(report, out_pct, ".jpg")
                pdf = _find_export_file(report, out_pct, ".pdf")
                if jpg is None:
                    failures.append("+%.0f%%: no se generó JPG de imprenta" % pct)
                if pdf is None or pdf.read_bytes()[:4] != b"%PDF":
                    failures.append("+%.0f%%: no se generó PDF válido (%%PDF)" % pct)
                if jpg is not None and base_arr is not None:
                    edited_arr = _load_rgb(jpg)
                    outside = _diff_outside(base_arr, edited_arr, boxes, manifest_path, margin=40.0)
                    if outside:
                        failures.append("+%.0f%%: %d píxeles alterados fuera de la zona de precios + margen"
                                        % (pct, outside))
                    if pct == percents[0] and not sample_saved:
                        img_dir = Path(out_dir) / "img"
                        img_dir.mkdir(parents=True, exist_ok=True)
                        sample = img_dir / ("agresivo_mas%d.jpg" % int(pct))
                        shutil.copy2(jpg, sample)
                        artifacts.append(_rel_out(sample, Path(out_dir)))
                        sample_saved = True
                overrides = {}
                for prod in fx["products"]:
                    overrides[int(prod["product_id"])] = str(expected_map.get(int(prod["price_id"]), prod["final_price"]))
                res_b, arr_b = _render(manifest_path, db_path, variant_id, page_slug)
                res_e, arr_e = _render(manifest_path, db_path, variant_id, page_slug,
                                       overrides=overrides, shrink_to_fit=False)
                if arr_b is not None and arr_e is not None and product_by_layer:
                    for bbox, _pid in product_by_layer:
                        box = dict(bbox)
                        box["page_width"] = fx["width"]
                        box["page_height"] = fx["height"]
                        ink_b = _ink_box(arr_b, box)
                        ink_e = _ink_box(arr_e, box)
                        if ink_b and ink_e:
                            if abs(ink_e[1] - ink_b[1]) > 2:
                                failures.append("+%.0f%%: la altura de la letra cambió %d→%d px (shrink_to_fit=False debe conservarla)"
                                                % (pct, ink_b[1], ink_e[1]))
                                break
                            if ink_e[2] >= arr_e.shape[1] - 4:
                                failures.append("+%.0f%%: el precio se cortó contra el borde de la página" % pct)
                                break
                elif not res_e.get("ok"):
                    failures.append("+%.0f%%: la vista previa con precios nuevos falló: %s" % (pct, res_e.get("error", "")))
                from autocarta.db.repository import CatalogRepository

                repo = CatalogRepository(str(db_path))
                try:
                    for pid, old in base_prices.items():
                        repo.update_price(pid, final_price=old)
                    repo.conn.commit()
                finally:
                    repo.close()
            if failures:
                return _outcome(findings=[_finding(
                    persona, check_id,
                    "Saltos agresivos de precio descuadran el cálculo, achican la letra o salen de la caja",
                    "critical", steps,
                    "Cálculo exacto a +%s%%, fuente intacta con shrink_to_fit=False, dígitos completos y 0 píxeles fuera de zona+margen" % " y +".join("%.0f%%" % p for p in percents),
                    "; ".join(failures[:5]), params, artifacts=artifacts, roots=roots)],
                    artifacts=artifacts)
    return _outcome(artifacts=artifacts)


def _check_four_digit_jump(out_dir: Path, app_dir, params: dict) -> dict:
    persona, check_id = "agresivo", "four_digit_jump"
    steps = [
        "En el fixture sintético deja un precio en $95 y otro en $526.",
        "Salta a $190 (2→3 dígitos) y a $1052 (3→4 dígitos) con edit_cell.",
        "Verifica que los precios queden exactos, sin comas rotas, y que al renderizar la tinta crezca sin cortarse contra el borde.",
    ]
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_agresivo_4d_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp,)
        with _workspace(tmp_path, app_dir, prefer_real=False, with_compiled=False) as ws:
            fx = ws["fixture"]
            if fx is None:
                return _outcome(findings=[_finding(
                    persona, check_id, "Sin fixture para el salto de dígitos", "high", steps,
                    "Fixture sintético", "No se pudo crear el fixture.", params, roots=roots)])
            db_path = ws["db_path"]
            manifest_path = Path(fx["manifest_path"])
            variant_id = int(fx["variant_id"])
            products = fx["products"]
            p1, p2 = products[0], products[1]
            with _bridge(ws["ws_dir"]) as bridge:
                r1 = bridge.edit_cell(int(p1["price_id"]), "95")
                r2 = bridge.edit_cell(int(p2["price_id"]), "526")
                if not (r1.get("ok") and r2.get("ok")):
                    failures.append("no se pudieron preparar $95/$526: %s / %s" % (r1.get("error", ""), r2.get("error", "")))
                e1 = bridge.edit_cell(int(p1["price_id"]), "190")
                e2 = bridge.edit_cell(int(p2["price_id"]), "1052")
            final_map = _price_map(db_path, variant_id)
            if final_map.get(int(p1["price_id"])) != Decimal("190"):
                failures.append("$95 → $190 quedó en %s" % final_map.get(int(p1["price_id"])))
            if final_map.get(int(p2["price_id"])) != Decimal("1052"):
                failures.append("$526 → $1052 quedó en %s" % final_map.get(int(p2["price_id"])))
            for res, want in ((e1, "190"), (e2, "1052")):
                formatted = str(res.get("formatted") or "")
                if res.get("ok") and formatted != want:
                    failures.append("formato roto: se esperaba %s y llegó %r" % (want, formatted))
                if "," in formatted:
                    failures.append("formato con coma inesperada: %r" % formatted)
            try:
                from autocarta.overflow_check import measure_text_width_ratio

                m1 = measure_text_width_ratio("$95", "$190")
                m2 = measure_text_width_ratio("$526", "$1052")
                if int(m1.get("digit_jump") or 0) != 1 or int(m2.get("digit_jump") or 0) != 1:
                    failures.append("saltos de dígito mal medidos: %s / %s" % (m1.get("digit_jump"), m2.get("digit_jump")))
            except Exception as exc:
                failures.append("no se pudo medir el salto de dígitos: %s" % exc)
            layers = (fx.get("manifest") or {}).get("pages", [{}])[0].get("price_layers") or []
            boxes_by_product = {}
            for layer in layers:
                slot0 = (layer.get("slots") or [{}])[0]
                boxes_by_product[int(slot0.get("product_id") or 0)] = layer.get("bbox") or {}
            base_over = {int(p1["product_id"]): "95", int(p2["product_id"]): "526"}
            new_over = {int(p1["product_id"]): "190", int(p2["product_id"]): "1052"}
            _rb, arr_b = _render(manifest_path, db_path, variant_id, fx["page_slug"], overrides=base_over)
            _re, arr_e = _render(manifest_path, db_path, variant_id, fx["page_slug"], overrides=new_over)
            if arr_b is None or arr_e is None:
                failures.append("la vista previa del salto de dígitos no renderizó")
            else:
                for prod, _want in ((p1, "190"), (p2, "1052")):
                    bbox = dict(boxes_by_product.get(int(prod["product_id"])) or {})
                    if not bbox:
                        continue
                    bbox["page_width"] = fx["width"]
                    bbox["page_height"] = fx["height"]
                    ink_b = _ink_box(arr_b, bbox)
                    ink_e = _ink_box(arr_e, bbox)
                    if ink_b and ink_e:
                        if ink_e[0] <= ink_b[0]:
                            failures.append("$%s no ensanchó la tinta (%d→%d px): posible dígito cortado"
                                            % (_want, ink_b[0], ink_e[0]))
                        if ink_e[2] >= arr_e.shape[1] - 4:
                            failures.append("$%s se cortó contra el borde de la página" % _want)
            if failures:
                return _outcome(findings=[_finding(
                    persona, check_id,
                    "El salto a 3-4 dígitos rompe el formato o corta dígitos",
                    "high", steps,
                    "$95→$190 y $526→$1052 exactos, sin comas, tinta creciente y sin cortes",
                    "; ".join(failures[:5]), params, roots=roots)])
    return _outcome()


# --------------------------------------------------------------------------- #
# 5. ui_pantalla_chica                                                         #
# --------------------------------------------------------------------------- #
def _check_edge_laptop_1280x720(out_dir: Path, app_dir, params: dict) -> dict:
    persona, check_id = "ui_pantalla_chica", "edge_laptop_1280x720"
    steps = [
        "Copia aislada de la app y servidor del arnés (BridgeHarnessServer) en 127.0.0.1 efímero.",
        "Abre Edge headless con Playwright a 1280×720 y espera el arranque de la UI (EdgeSession.wait_for_bootstrap).",
        "Revisa errores de consola/página, desborde horizontal (scrollWidth <= clientWidth + 2), navega entre pestañas visibles y guarda captura en img/ui_1280x720.png.",
    ]
    try:
        import playwright  # noqa: F401
    except Exception:
        return _outcome(skipped_reason="Playwright no disponible: prueba de UI omitida sin falsos bugs")
    source = None
    if find_local_app_dir is not None:
        try:
            source = find_local_app_dir(app_dir) if app_dir is not None else find_local_app_dir()
        except Exception:
            source = None
    if source is None:
        return _outcome(skipped_reason="sin 01_AUTOCARTA_APP local: prueba 1280×720 omitida")
    if BridgeHarnessServer is None or EdgeSession is None or IsolatedWorkspace is None:
        return _outcome(skipped_reason="arnés de UI (BridgeHarnessServer/EdgeSession) no disponible: omitido")
    width = int(params.get("width", 1280))
    height = int(params.get("height", 720))
    failures: list[str] = []
    artifacts: list[str] = []
    roots_extra: list[str] = []
    try:
        with IsolatedWorkspace(str(source), compiled_slugs=[], worker_name="bug_hunter_ui") as ws:
            roots_extra.append(ws)
            with BridgeHarnessServer(ws) as server:
                try:
                    session_cm = EdgeSession(server.url, width=width, height=height)
                    edge = session_cm.__enter__()
                except Exception as exc:
                    return _outcome(skipped_reason=(
                        "Edge/Playwright no pudo arrancar en esta máquina: %s" % _clean(exc, ws, str(source))))
                try:
                    try:
                        edge.wait_for_bootstrap()
                    except Exception as exc:
                        failures.append("la UI no terminó de arrancar a %dx%d: %s"
                                        % (width, height, _clean(exc, ws, str(source))))
                    dims = None
                    try:
                        dims = edge.page.evaluate(
                            "() => ({sw: document.documentElement.scrollWidth,"
                            " cw: document.documentElement.clientWidth,"
                            " bw: document.body ? document.body.scrollWidth : 0})")
                    except Exception as exc:
                        failures.append("no se pudo medir el desborde horizontal: %s" % _clean(exc, ws))
                    if dims:
                        sw = int(dims.get("sw") or 0); cw = int(dims.get("cw") or 0)
                        bw = int(dims.get("bw") or 0)
                        if sw > cw + 2 or bw > cw + 2:
                            failures.append("desborde horizontal a %dx%d: scrollWidth=%d/%d clientWidth=%d"
                                            % (width, height, sw, bw, cw))
                    try:
                        edge.page.evaluate(
                            "() => { const els = Array.from(document.querySelectorAll("
                            "'[data-tab], .tab, .nav-tab, .nav-item, .menu-item'))"
                            ".filter(e => e.offsetParent !== null).slice(0, 3);"
                            " els.forEach(e => e.click()); }")
                        edge.page.wait_for_timeout(400)
                    except Exception:
                        pass  # sin pestañas clicables: no es bug por sí solo
                    if edge.console_errors:
                        failures.append("%d error(es) de consola JS: %s"
                                        % (len(edge.console_errors), edge.console_errors[:3]))
                    if edge.page_errors:
                        failures.append("%d error(es) de página JS: %s"
                                        % (len(edge.page_errors), edge.page_errors[:3]))
                    img_dir = Path(out_dir) / "img"
                    img_dir.mkdir(parents=True, exist_ok=True)
                    shot = img_dir / ("ui_%dx%d.png" % (width, height))
                    try:
                        edge.screenshot(str(shot))
                        artifacts.append(_rel_out(shot, Path(out_dir)))
                    except Exception as exc:
                        failures.append("no se pudo guardar la captura UI: %s" % _clean(exc, ws))
                finally:
                    try:
                        session_cm.__exit__(None, None, None)
                    except Exception:
                        pass
    except Exception as exc:
        if not failures:
            return _outcome(artifacts=artifacts, skipped_reason=(
                "arnés de UI no arrancó: %s" % _clean(exc, *roots_extra, str(source))))
    if failures:
        return _outcome(findings=[_finding(
            persona, check_id,
            "La UI se rompe o desborda en pantalla chica 1280×720",
            "high", steps,
            "Arranque limpio a 1280×720, 0 errores JS, sin desborde horizontal y captura guardada",
            "; ".join(failures[:5]), params, artifacts=artifacts, roots=(str(source),))],
            artifacts=artifacts)
    return _outcome(artifacts=artifacts)


# --------------------------------------------------------------------------- #
# 6. imprenta                                                                  #
# --------------------------------------------------------------------------- #
def _check_export_single_and_batch(out_dir: Path, app_dir, params: dict) -> dict:
    persona, check_id = "imprenta", "export_single_and_batch_consistency"
    percent = float(params.get("percent", 15))
    steps = [
        "En copia desechable con fixture sintético, aplica +%s%% a los precios." % percent,
        "Exporta la página sola (manifest_single.json) y el lote completo con export_from_manifest a JPG+PDF.",
        "Verifica JPG válidos y PDF de imprenta reales (CMYK 4 canales, ICC FOGRA39 embebido y DPI efectivo vía fitz), que la página sola sea idéntica a la del lote y que contra la base no haya píxeles fuera de las zonas + margen; guarda un JPG de muestra.",
    ]
    failures: list[str] = []
    artifacts: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_imprenta_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp,)
        with _workspace(tmp_path, app_dir, prefer_real=False, with_compiled=False) as ws:
            fx = ws["fixture"]
            if fx is None:
                return _outcome(findings=[_finding(
                    persona, check_id, "Sin fixture para imprenta", "high", steps,
                    "Fixture sintético", "No se pudo crear el fixture.", params, roots=roots)])
            db_path = ws["db_path"]
            manifest_path = Path(fx["manifest_path"])
            variant_id = int(fx["variant_id"])
            boxes = _manifest_bboxes(manifest_path)
            base_out = tmp_path / "base"
            base_report = _export(manifest_path, db_path, base_out)
            base_jpg = _find_export_file(base_report, base_out, ".jpg")
            base_arr = _load_rgb(base_jpg) if base_jpg is not None else None
            if base_jpg is None:
                failures.append("la exportación base no generó JPG")
            with _bridge(ws["ws_dir"]) as bridge:
                applied = bridge.bulk_adjust(fx["brand_code"], fx["variant_code"], "all",
                                             "percent", percent, dry_run=False)
            if not applied.get("ok"):
                failures.append("el ajuste +%s%% previo a exportar falló: %s" % (percent, applied.get("error", "")))
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            single_data = dict(manifest_data)
            single_data["pages"] = list(manifest_data.get("pages") or [])[:1]
            single_manifest = manifest_path.parent / "manifest_single.json"
            single_manifest.write_text(json.dumps(single_data, ensure_ascii=False), encoding="utf-8")
            single_out = tmp_path / "single"
            batch_out = tmp_path / "batch"
            single_report = _export(single_manifest, db_path, single_out)
            batch_report = _export(manifest_path, db_path, batch_out)
            copies = {}
            for name, report, out in (("single", single_report, single_out),
                                      ("batch", batch_report, batch_out)):
                jpg = _find_export_file(report, out, ".jpg")
                pdf = _find_export_file(report, out, ".pdf")
                copies[name] = jpg
                if not bool(getattr(report, "ok", False)):
                    failures.append("la exportación %s no reportó ok" % name)
                if jpg is None:
                    failures.append("la exportación %s no generó JPG" % name)
                elif jpg.stat().st_size < 1024:
                    failures.append("el JPG %s es sospechosamente chico (%d bytes)" % (name, jpg.stat().st_size))
                else:
                    try:
                        with Image.open(jpg) as im:
                            im.verify()
                    except Exception as exc:
                        failures.append("el JPG %s está corrupto: %s" % (name, _clean(exc, *roots)))
                if pdf is None:
                    failures.append("la exportación %s no generó PDF" % name)
                else:
                    # Imprenta de verdad (no solo cabecera %PDF/tamaño):
                    # canales CMYK, perfil ICC embebido y DPI efectivo real.
                    expected_pages = (1 if name == "single"
                                      else len(manifest_data.get("pages") or []) or 1)
                    try:
                        from autocarta.exporter.post_validator import validate_pdf_cmyk
                        from autocarta.exporter.print_readiness import (
                            evaluate_pdf_print_readiness)

                        pv = validate_pdf_cmyk(
                            str(pdf), expected_pages, 300.0,
                            expected_icc_contains="FOGRA39")
                        if not pv.get("ok"):
                            failures.append(
                                "el PDF %s no pasó la validación de imprenta: %s"
                                % (name, "; ".join(
                                    str(e) for e in (pv.get("errors") or [])[:3])))
                        readiness = evaluate_pdf_print_readiness(
                            pdf, min_dpi=250.0, expected_icc="Coated FOGRA39")
                        if readiness.get("tier") != "print_ready":
                            issues = [str(p.get("issue") or "")
                                      for p in (readiness.get("failing_pages") or [])
                                      if p.get("issue")]
                            failures.append(
                                "el PDF %s no está listo para imprenta: %s"
                                % (name, "; ".join(issues[:3])
                                   or "sin páginas CMYK/ICC/DPI suficientes"))
                    except Exception as exc:
                        failures.append(
                            "el PDF %s no se pudo auditar para imprenta: %s"
                            % (name, _clean(exc, *roots)))
            if copies.get("single") is not None and copies.get("batch") is not None:
                single_arr = _load_rgb(copies["single"])
                batch_arr = _load_rgb(copies["batch"])
                if single_arr.shape != batch_arr.shape or int(np.abs(single_arr - batch_arr).max(initial=0)) != 0:
                    failures.append("la página sola no es idéntica a la misma página exportada en lote")
                if base_arr is not None:
                    outside = _diff_outside(base_arr, batch_arr, boxes, manifest_path, margin=40.0)
                    if outside:
                        failures.append("%d píxeles corruptos fuera de las zonas de precio + margen" % outside)
                img_dir = Path(out_dir) / "img"
                img_dir.mkdir(parents=True, exist_ok=True)
                sample = img_dir / "imprenta_lote.jpg"
                shutil.copy2(copies["batch"], sample)
                artifacts.append(_rel_out(sample, Path(out_dir)))
            if failures:
                return _outcome(findings=[_finding(
                    persona, check_id,
                    "La exportación de imprenta sola y en lote no coinciden o salen corruptas",
                    "critical", steps,
                    "JPG+PDF válidos en single y batch, página idéntica en ambos y 0 píxeles fuera de zona",
                    "; ".join(failures[:5]), params, artifacts=artifacts, roots=roots)],
                    artifacts=artifacts)
    return _outcome(artifacts=artifacts)


_CHECKS = {
    "rapid_edit_undo_redo": _check_rapid_edit_undo_redo,
    "whitespace_and_weird_price_input": _check_whitespace_and_weird_price_input,
    "dirty_excel_roundtrip": _check_dirty_excel_roundtrip,
    "auto_excel_categories_and_order": _check_auto_excel_categories_and_order,
    "spanish_sections_and_no_ghosts": _check_spanish_sections_and_no_ghosts,
    "real_card_order_audit": _check_real_card_order_audit,
    "stress_plus_100_and_59_font_invariance": _check_stress_plus_100_and_59,
    "four_digit_jump": _check_four_digit_jump,
    "edge_laptop_1280x720": _check_edge_laptop_1280x720,
    "export_single_and_batch_consistency": _check_export_single_and_batch,
    **dict(_CORPUS_CHECKS),
}


def _run_check(persona_id: str, check_id: str, params: dict, out_dir: Path,
               app_dir: Path | None) -> dict:
    fn = _CHECKS[check_id]
    try:
        outcome = fn(Path(out_dir), app_dir, dict(params or {}))
        if not isinstance(outcome, dict):
            outcome = _outcome()
        outcome.setdefault("findings", [])
        outcome.setdefault("artifacts", [])
        outcome.setdefault("skipped_reason", None)
        return outcome
    except Exception as exc:
        finding = _finding(
            persona_id, check_id,
            "El check %s tronó antes de terminar" % check_id, "high",
            ["Ejecuta el check %s del perfil %s en una copia desechable." % (check_id, persona_id)],
            "El check termina sin excepciones (hallazgo limpio o pase limpio)",
            "Excepción no atrapada: %s" % _clean(exc, str(REPO_ROOT)),
            params)
        return _outcome(findings=[finding])


def run_persona(persona_id: str, out_dir: Path, app_dir: Path | None = None,
                check_ids: list[str] | None = None) -> dict:
    """Ejecuta los checks del perfil (o solo ``check_ids``) sobre copias desechables."""
    if persona_id not in PERSONAS:
        raise ValueError("perfil desconocido: %r (válidos: %s)"
                         % (persona_id, ", ".join(PERSONAS)))
    meta = PERSONAS[persona_id]
    wanted = list(check_ids) if check_ids is not None else list(meta["checks"])
    unknown = [c for c in wanted if c not in _CHECKS or c not in meta["checks"]]
    if unknown:
        raise ValueError("checks desconocidos para %s: %s" % (persona_id, ", ".join(unknown)))
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    findings: list[dict] = []
    artifacts: list[str] = []
    skipped: list[str] = []
    skipped_checks: list[str] = []
    passed = 0
    for check_id in wanted:
        outcome = _run_check(persona_id, check_id, {}, out_path, app_dir)
        check_findings = outcome.get("findings") or []
        findings.extend(check_findings)
        artifacts.extend(str(a) for a in (outcome.get("artifacts") or []))
        if outcome.get("skipped_reason"):
            skipped.append(str(outcome["skipped_reason"]))
        if check_findings:
            continue  # falló: ni pasado ni omitido limpio
        if outcome.get("skipped_reason"):
            # Omitido ≠ pasado: se reporta aparte, jamás suma a checks_passed.
            skipped_checks.append(check_id)
            continue
        passed += 1
    return {
        "persona": persona_id,
        "label": meta["label"],
        "ok": not findings and not skipped_checks,
        "checks_run": len(wanted),
        "checks_passed": int(passed),
        "checks_skipped": int(len(skipped_checks)),
        "skipped_checks": list(skipped_checks),
        "findings": findings,
        "artifacts": list(dict.fromkeys(artifacts)),
        "duration_s": round(time.perf_counter() - t0, 3),
        "skipped_reason": "; ".join(skipped) if skipped else None,
    }


def rerun_finding(finding: dict, out_dir: Path, app_dir: Path | None = None) -> dict:
    """Re-ejecuta exactamente el check de ``finding['reproducer']`` en un temp limpio."""
    t0 = time.perf_counter()
    finding = finding if isinstance(finding, dict) else {}
    reproducer = finding.get("reproducer") if isinstance(finding.get("reproducer"), dict) else {}
    persona_id = str(reproducer.get("persona") or finding.get("persona") or "")
    check_id = str(reproducer.get("check_id") or "")
    params = reproducer.get("params") if isinstance(reproducer.get("params"), dict) else {}
    bug_id = str(finding.get("bug_id") or "")
    base = {"bug_id": bug_id, "status": "error", "detail": "",
            "duration_s": 0.0, "artifacts": []}
    if persona_id not in PERSONAS or check_id not in _CHECKS or check_id not in PERSONAS[persona_id]["checks"]:
        base["detail"] = _clean(
            "reproducer sin persona/check válidos (persona=%r, check_id=%r)" % (persona_id, check_id))
        base["duration_s"] = round(time.perf_counter() - t0, 3)
        return base
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    try:
        outcome = _run_check(persona_id, check_id, dict(params), out_path, app_dir)
    except Exception as exc:  # _run_check ya atrapa, pero rerun jamás truena hacia arriba
        base["detail"] = _clean("error al re-ejecutar: %s" % exc, str(REPO_ROOT))
        base["duration_s"] = round(time.perf_counter() - t0, 3)
        return base
    artifacts = [str(a) for a in (outcome.get("artifacts") or [])]
    result_findings = outcome.get("findings") or []
    if outcome.get("skipped_reason"):
        base["detail"] = _clean("omitido al re-ejecutar: %s" % outcome["skipped_reason"],
                                str(REPO_ROOT))
    elif result_findings:
        base["status"] = "still_failing"
        first = result_findings[0]
        base["detail"] = _clean(first.get("actual") or first.get("title") or "sigue fallando",
                                str(REPO_ROOT))
    else:
        base["status"] = "fixed"
        base["detail"] = "el check %s ya pasa limpio en un temp nuevo" % check_id
    base["artifacts"] = artifacts
    base["duration_s"] = round(time.perf_counter() - t0, 3)
    return base


__all__ = ["PERSONAS", "run_persona", "rerun_finding"]
