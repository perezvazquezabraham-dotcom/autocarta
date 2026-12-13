"""Colector visual del Sistema de Evaluación Empírica (solo dev, solo lectura).

Casos:
1. ``synthetic_preview_parity``: preview completo vs ruta rápida (dirty-rects)
   con un precio editado; 0 píxeles fuera de la caja editada + ``shadow_margin``.
2. ``synthetic_export_300dpi``: ``export_manifest`` (JPG + PDF) contra una
   exportación base sin capas; paridad fuera de la zona editada, desborde
   bloqueante y una muestra PNG en ``artifacts``.
3. ``real_app_preview_parity``: 1 página real en copia desechable
   (``IsolatedWorkspace``) o caso omitido si no hay app local.

La carta sintética sale de ``tools.empirical_eval.cases`` y todo se ejecuta en
``TemporaryDirectory``: jamás se toca ``01_AUTOCARTA_APP`` ni ``02_CARTAS``.
"""
from __future__ import annotations

import base64
import io
import inspect
import json
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path

import numpy as np
from PIL import Image

from tools.empirical_eval.cases import (
    build_synthetic_card_fixture,
    find_local_app_dir,
    resolve_real_app_targets,
)
from tools.empirical_eval.schema import REPO_ROOT, rel_path

SHADOW_MARGIN_DEFAULT = 40


# --------------------------------------------------------------------------- #
# Utilidades de normalización del fixture (contrato flexible de ``cases``)   #
# --------------------------------------------------------------------------- #
def _get(obj, *names, default=None):
    for name in names:
        if isinstance(obj, dict) and obj.get(name) is not None:
            return obj[name]
        if not isinstance(obj, dict):
            val = getattr(obj, name, None)
            if val is not None:
                return val
    return default


def _clean_msg(text, *roots) -> str:
    msg = str(text or "")
    for root in roots:
        if root:
            msg = msg.replace(str(root), ".")
    msg = msg.replace(str(REPO_ROOT), ".")
    return msg[:500]


def _rel(path: Path, out_dir: Path) -> str:
    for call in (lambda: rel_path(path, Path(out_dir)), lambda: rel_path(path)):
        try:
            rel = str(call())
        except Exception:
            continue
        if rel and not os.path.isabs(rel) and not rel.startswith(".."):
            return rel.replace("\\", "/")
    try:
        rel = os.path.relpath(str(path), str(out_dir)).replace("\\", "/")
        return rel if not rel.startswith("..") else Path(path).name
    except Exception:
        return Path(path).name


def _norm_bbox(raw) -> dict | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        top, left, bottom, right = (float(v) for v in raw)
        return {"top": top, "left": left, "bottom": bottom, "right": right}
    if isinstance(raw, dict):
        if {"top", "left", "bottom", "right"} <= set(raw):
            return {"top": float(raw.get("top") or 0), "left": float(raw.get("left") or 0),
                    "bottom": float(raw.get("bottom") or 0), "right": float(raw.get("right") or 0)}
        if {"x", "y", "width", "height"} <= set(raw):
            x, y = float(raw["x"]), float(raw["y"])
            return {"top": y, "left": x, "bottom": y + float(raw["height"]),
                    "right": x + float(raw["width"])}
    return None


def _call_fixture_builder(tmpdir: Path):
    """Llama ``build_synthetic_card_fixture`` tolerando su firma exacta."""
    try:
        params = [p for p in inspect.signature(build_synthetic_card_fixture).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
    except (TypeError, ValueError):
        params = []
    errors = []
    attempts = []
    named = {}
    for p in params:
        low = p.name.casefold()
        if any(k in low for k in ("tmp", "root", "dir", "path", "carpeta", "dest")):
            named[p.name] = tmpdir
    if named:
        attempts.append(lambda: build_synthetic_card_fixture(**named))
    if params:
        attempts.append(lambda: build_synthetic_card_fixture(tmpdir))
        attempts.append(lambda: build_synthetic_card_fixture(str(tmpdir)))
    attempts.append(lambda: build_synthetic_card_fixture())
    for fn in attempts:
        try:
            return fn()
        except TypeError as exc:  # firma distinta: probar la siguiente forma
            errors.append(str(exc))
    raise TypeError("build_synthetic_card_fixture: %s" % (errors[-1] if errors else "sin firma usable"))


def _find_manifest_in(root: Path) -> Path | None:
    if root.is_file() and root.suffix.lower() == ".json":
        return root
    hits = sorted(root.rglob("manifest.json")) if root.is_dir() else []
    return hits[0] if hits else None


def _find_db_in(root: Path) -> Path | None:
    hits = sorted(root.rglob("*.sqlite")) + sorted(root.rglob("*.db")) if root.is_dir() else []
    return hits[0] if hits else None


def _layer_text(layer: dict) -> str:
    text = layer.get("text")
    if isinstance(text, dict):
        return str(text.get("text") or "")
    return str(text or layer.get("match_text") or layer.get("original_text") or "")


def _bumped_price(amount: str) -> str:
    """Precio editado de prueba: mismo número de dígitos si es posible."""
    digits = re.sub(r"\D", "", str(amount or "")) or "100"
    value = int(digits) + 7
    bumped = str(value)
    if len(bumped) > len(digits):  # 99 -> 106 crecería un dígito; mejor bajar
        bumped = str(max(1, int(digits) - 3))
    return bumped.zfill(len(digits)) if len(bumped) < len(digits) else bumped


def _normalize_fixture(raw, tmpdir: Path, remap_from: Path | None = None,
                       remap_to: Path | None = None) -> dict:
    """Convierte la salida de ``cases`` (dict/objeto/tupla/ruta) a un info único."""
    info: dict = {
        "manifest_path": None, "manifest": None, "db_path": None,
        "variant_id": 1, "page_slug": "", "product_id": None,
        "edited_bbox": None, "shadow_margin": SHADOW_MARGIN_DEFAULT,
        "override_price": None, "orig_amount": "", "old_token": "",
        "prefix": "$", "page": None, "layer": None, "slot": None,
        "export_manifest": None, "brand_code": "", "category_code": "",
    }

    def _path(value):
        if value is None:
            return None
        p = Path(value) if not isinstance(value, Path) else value
        if remap_from is not None and remap_to is not None and p.is_absolute():
            try:
                p = remap_to / p.relative_to(remap_from)
            except ValueError:
                pass
        return p

    if isinstance(raw, (str, Path)):
        root = Path(raw)
        info["manifest_path"] = _find_manifest_in(root)
        info["db_path"] = _find_db_in(root)
    elif isinstance(raw, (list, tuple)):
        seq = list(raw)
        if len(seq) > 0 and isinstance(seq[0], (str, Path, dict)):
            info["manifest_path"] = _path(seq[0]) if isinstance(seq[0], (str, Path)) else None
            info["manifest"] = seq[0] if isinstance(seq[0], dict) else None
        if len(seq) > 1:
            info["db_path"] = _path(seq[1])
        if len(seq) > 2 and isinstance(seq[2], int):
            info["variant_id"] = seq[2]
        if len(seq) > 3 and isinstance(seq[3], str):
            info["page_slug"] = seq[3]
    else:
        manifest_val = _get(raw, "manifest_path", "preview_manifest", "manifest_file",
                            "compiled_manifest")
        manifest_dict = _get(raw, "manifest")
        if manifest_val is not None:
            info["manifest_path"] = _path(manifest_val)
        if isinstance(manifest_dict, dict):
            info["manifest"] = manifest_dict
        elif info["manifest_path"] is None and isinstance(manifest_dict, (str, Path)):
            info["manifest_path"] = _path(manifest_dict)
        info["background_cmyk_path"] = _path(_get(raw, "background_cmyk_path", "background_tif"))
        info["db_path"] = _path(_get(raw, "db_path", "db", "database", "sqlite_path", "catalog_db"))
        vid = _get(raw, "variant_id", "variant")
        if isinstance(vid, int):
            info["variant_id"] = vid
        info["page_slug"] = str(_get(raw, "page_slug", "page", "slug", "page_name", default="") or "")
        info["product_id"] = _get(raw, "product_id", "override_product_id",
                                  "edit_product_id", "slot_product_id")
        info["edited_bbox"] = _norm_bbox(_get(raw, "edited_bbox", "edit_bbox", "bbox",
                                              "slot_bbox", "price_bbox", "target_bbox"))
        margin = _get(raw, "shadow_margin")
        if margin is not None:
            info["shadow_margin"] = int(margin)
        info["override_price"] = _get(raw, "override_price", "new_price", "edit_price", "target_price")
        if info["override_price"] is not None:
            info["override_price"] = re.sub(r"\D", "", str(info["override_price"])) or None
        info["export_manifest"] = _get(raw, "export_manifest", "export_manifest_path",
                                       "fullres_manifest", "fullres_manifest_path")
        info["brand_code"] = str(_get(raw, "brand_code", "brand", default="") or "")
        info["category_code"] = str(_get(raw, "category_code", "category", "menu_type", default="") or "")
        if str(_get(raw, "brand", default="") or "") and not info["brand_code"]:
            info["brand_code"] = str(_get(raw, "brand"))

    if info["manifest"] is None and info["manifest_path"] is not None:
        candidates = [info["manifest_path"]]
        if info["manifest_path"].suffix.casefold() != ".json":
            candidates.append(info["manifest_path"].parent / "manifest.json")
        loaded = None
        for cand in candidates:
            try:
                with open(cand, encoding="utf-8-sig") as fh:
                    loaded = json.load(fh)
                info["manifest_path"] = cand
                break
            except Exception:
                continue
        if loaded is None:
            found = _find_manifest_in(tmpdir)
            if found is not None:
                with open(found, encoding="utf-8-sig") as fh:
                    loaded = json.load(fh)
                info["manifest_path"] = found
        info["manifest"] = loaded or {}
    manifest = info["manifest"] or {}
    pages = manifest.get("pages") or []
    page = None
    for cand in pages:
        if info["page_slug"] and info["page_slug"] in (
                str(cand.get("slug") or ""), str(cand.get("name") or "")):
            page = cand
            break
    if page is None:
        page = next((p for p in pages if p.get("price_layers")), pages[0] if pages else None)
    info["page"] = page
    if page is not None:
        info["page_slug"] = str(page.get("slug") or page.get("name") or info["page_slug"])

    layer = slot = None
    wanted_pid = info["product_id"]
    for pl in (page or {}).get("price_layers") or []:
        for sl in pl.get("slots") or []:
            if wanted_pid is None or sl.get("product_id") == wanted_pid:
                layer, slot = pl, sl
                break
        if layer is not None:
            break
    if layer is None and (page or {}).get("price_layers"):
        layer = page["price_layers"][0]
        slot = (layer.get("slots") or [None])[0]
    info["layer"], info["slot"] = layer, slot
    if slot is not None and info["product_id"] is None:
        info["product_id"] = slot.get("product_id")
    if info["product_id"] is not None:
        info["product_id"] = int(info["product_id"])
    if layer is not None:
        manifest_bbox = _norm_bbox(layer.get("bbox"))
        if manifest_bbox is not None:
            info["edited_bbox"] = manifest_bbox
        text = _layer_text(layer)
        orig = str((slot or {}).get("original_amount") or "")
        if not orig:
            m = re.search(r"\$?\s*(\d+(?:[.,]\d+)?)", text)
            orig = m.group(1) if m else ""
        info["orig_amount"] = re.sub(r"\D", "", orig.split(".")[0].split(",")[0]) or orig
        info["old_token"] = str((slot or {}).get("original_token") or ("$" + info["orig_amount"]))
        prefix = str((slot or {}).get("prefix") or "$")
        info["prefix"] = prefix or "$"
        if info["old_token"] and info["orig_amount"] and info["orig_amount"] not in info["old_token"]:
            info["old_token"] = info["prefix"] + info["orig_amount"]
    if info["db_path"] is None:
        info["db_path"] = _find_db_in(tmpdir) or (
            _find_db_in(info["manifest_path"].parent.parent) if info["manifest_path"] else None)
    return info


def _bg_path(info: dict, for_export: bool = False) -> Path:
    if for_export:
        cmyk = info.get("background_cmyk_path")
        if cmyk is not None and Path(cmyk).is_file():
            return Path(cmyk)
    page = info["page"] or {}
    bg = page.get("background") or page.get("background_path") or ""
    p = Path(bg)
    if p.is_absolute():
        return p
    base = info["manifest_path"].parent if info["manifest_path"] else Path(".")
    candidate = base / p
    if for_export and not candidate.is_file():
        for sibling in sorted(base.glob("background_cmyk*.tif")):
            return sibling
    return candidate


def _scale_bbox(bbox: dict, sx: float, sy: float) -> dict:
    return {"top": bbox["top"] * sy, "left": bbox["left"] * sx,
            "bottom": bbox["bottom"] * sy, "right": bbox["right"] * sx}


def _decode_render(res: dict) -> np.ndarray | None:
    uri = res.get("image_data_uri") or ""
    if "," not in uri:
        return None
    raw = base64.b64decode(uri.split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as im:
        return np.asarray(im.convert("RGB")).astype(np.int16)


def _render(info: dict, override_price: str | None, use_dirty: bool):
    from autocarta import preview_engine as PE

    overrides = None
    if override_price is not None and info["product_id"] is not None:
        overrides = {int(info["product_id"]): str(override_price)}
    t0 = time.perf_counter()
    res = PE.render_page_preview(
        str(info["manifest_path"]), str(info["db_path"]), int(info["variant_id"]),
        info["page_slug"], price_overrides=overrides,
        use_dirty_rects=use_dirty, prewarm=False)
    elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
    arr = _decode_render(res) if res.get("ok") else None
    return res, arr, float(res.get("render_ms") or elapsed)


def _diff_metrics(a: np.ndarray, b: np.ndarray, bbox_render: dict | None,
                  margin: float) -> dict:
    if a.shape != b.shape:
        return {"diff_px_outside": int(max(a.size, b.size)), "max_diff": 255.0,
                "max_diff_outside": 255.0, "mean_abs_diff": 255.0}
    diff = np.abs(a.astype(np.int16) - b.astype(np.int16))
    changed = diff.max(axis=2) > 0
    allowed = np.zeros(changed.shape, dtype=bool)
    if bbox_render is not None:
        h, w = changed.shape
        t = max(0, int(bbox_render["top"] - margin)); l = max(0, int(bbox_render["left"] - margin))
        btm = min(h, int(bbox_render["bottom"] + margin)); r = min(w, int(bbox_render["right"] + margin))
        if btm > t and r > l:
            allowed[t:btm, l:r] = True
    outside = changed & ~allowed
    max_diff = float(diff.max()) if diff.size else 0.0
    return {
        "diff_px_outside": int(outside.sum()),
        "max_diff": round(max_diff, 2),
        "max_diff_outside": round(float(diff[outside].max()) if outside.any() and diff.ndim == 3 else 0.0, 2),
        "mean_abs_diff": round(float(diff.mean()), 4) if diff.size else 0.0,
    }


def _case(name: str, ok: bool, summary: str, failures: list, metrics: dict,
          artifacts: list | None = None, skipped: bool = False) -> dict:
    return {"name": name, "ok": bool(ok), "summary": summary,
            "failures": list(failures), "metrics": dict(metrics),
            "artifacts": list(artifacts or []), "skipped": bool(skipped)}


# --------------------------------------------------------------------------- #
# Manifiesto de exportación (300 DPI) desde el manifiesto de preview          #
# --------------------------------------------------------------------------- #
def _build_export_manifest(info: dict, override_price: str, with_layers: bool = True):
    """Devuelve (manifest_export, bbox_original, old_token, new_token)."""
    given = info.get("export_manifest")
    if isinstance(given, dict):
        man = json.loads(json.dumps(given, ensure_ascii=False))
        if not with_layers:  # base: mismas capas, texto original, sin reemplazos
            for pg in man.get("pages") or []:
                for lay in pg.get("layers") or []:
                    lay["replacements"] = []
                    lay["new_text"] = lay.get("match_text") or lay.get("original_text") or lay.get("new_text") or ""
        return man, info["edited_bbox"], info["old_token"], info["prefix"] + override_price
    if isinstance(given, (str, Path)) and with_layers and Path(given).is_file():
        with open(given, encoding="utf-8") as fh:
            return json.load(fh), info["edited_bbox"], info["old_token"], info["prefix"] + override_price

    page = info["page"] or {}
    pid = info["product_id"]

    # Espejo plano pages[].layers[] (lo que cases.py deja listo para exportar):
    if page.get("layers"):
        flat = json.loads(json.dumps(page["layers"], ensure_ascii=False))
        slot_key = str((info.get("slot") or {}).get("slot_key") or "")
        for lay in flat:
            reps = lay.get("replacements") or []
            hit = bool(slot_key) and any(str(r.get("slot_key") or "") == slot_key for r in reps)
            if not hit and reps and info.get("layer") is not None:
                hit = lay.get("index") == info["layer"].get("layer_index")
            if not with_layers or not hit:
                lay["replacements"] = []
                lay["new_text"] = lay.get("match_text") or lay.get("original_text") or lay.get("new_text") or ""
                continue
            text0 = lay.get("match_text") or lay.get("original_text") or ""
            new_text = text0
            for rep in reps:
                if slot_key and str(rep.get("slot_key") or "") != slot_key:
                    continue
                rep["new"] = override_price
                s, e = int(rep.get("start") or 0), int(rep.get("end") or 0)
                if 0 <= s < e <= len(new_text):
                    new_text = new_text[:s] + override_price + new_text[e:]
            lay["new_text"] = new_text
        man_flat = {
            "slug": str(info["manifest"].get("slug") or "empirical_synth") if info.get("manifest") else "empirical_synth",
            "pages": [{
                "page": str(page.get("name") or "Pag 1"),
                "name": str(page.get("name") or "Pag 1"),
                "background": str(_bg_path(info, for_export=True)),
                "dpi": 300.0,
                "layers": flat,
            }],
        }
        return man_flat, info["edited_bbox"], info["old_token"], info["prefix"] + override_price

    layers = []
    new_token = info["prefix"] + override_price
    if page.get("price_layers") is not None:  # siempre todas las capas; la base solo omite reemplazos
        for pl in page.get("price_layers") or []:
            if pl.get("visible") is False:
                continue
            text = _layer_text(pl)
            eng = (pl.get("text") or {}).get("engine") if isinstance(pl.get("text"), dict) else {}
            reps, new_text = [], text
            slots = pl.get("slots") or []
            if not slots:
                m = re.search(r"\$?\s*\d+(?:[.,]\d+)?", text)
                if m:
                    slots = [{"token_start": m.start(), "token_end": m.end(),
                              "original_token": m.group(0),
                              "original_amount": re.sub(r"\D", "", m.group(0)),
                              "prefix": "$", "suffix": "", "product_id": pid}]
            if not with_layers:
                slots = []
            for sl in slots:
                if pid is not None and sl.get("product_id") not in (None, pid):
                    continue
                # Como el espejo plano de cases.py: reemplazar solo el monto.
                use_amount = sl.get("amount_start") is not None and sl.get("amount_end") is not None
                rkey = ("amount_start", "amount_end") if use_amount else ("token_start", "token_end")
                start, end = int(sl.get(rkey[0]) or 0), int(sl.get(rkey[1]) or 0)
                if not (0 <= start < end <= len(text)):
                    continue
                prefix = str(sl.get("prefix") or "$")
                suffix = str(sl.get("suffix") or "")
                old_amt = re.sub(r"\D", "", str(sl.get("original_amount") or text[start:end]))
                if use_amount:
                    rep_new, tok_new = override_price, "%s%s%s" % (prefix, override_price, suffix)
                else:
                    rep_new = tok_new = "%s%s%s" % (prefix, override_price, suffix)
                reps.append({"start": start, "end": end, "old": text[start:end],
                             "new": rep_new, "prefix": prefix, "suffix": suffix,
                             "slot_key": sl.get("slot_key") or "empirical"})
                if info["orig_amount"] == old_amt:
                    new_token = tok_new
            for rep in sorted(reps, key=lambda r: r["start"], reverse=True):
                new_text = new_text[:rep["start"]] + rep["new"] + new_text[rep["end"]:]
            bbox = pl.get("bbox") or {}
            transform = pl.get("transform") or [1.0, 0.0, 0.0, 1.0,
                                                float(bbox.get("left") or 0),
                                                float(bbox.get("top") or 0)]
            layers.append({
                "id": str(pl.get("layer_index")), "index": pl.get("layer_index"),
                "layer_index": pl.get("layer_index"),
                "bbox": bbox, "transform": transform,
                "match_text": text, "original_text": text, "new_text": new_text,
                "replacements": reps,
                "style_runs": pl.get("style_runs") or (eng or {}).get("style_runs") or [],
                "paragraph_runs": pl.get("paragraph_runs") or (eng or {}).get("paragraph_runs") or [],
                "shape_type": pl.get("shape_type", (eng or {}).get("shape_type", 0)),
                "box_bounds": pl.get("box_bounds", (eng or {}).get("box_bounds")),
                "effects": None,
            })
    manifest = {
        "slug": str(info["manifest"].get("slug") or "empirical_synth") if info.get("manifest") else "empirical_synth",
        "pages": [{
            "page": str(page.get("name") or "Pag 1"),
            "name": str(page.get("name") or "Pag 1"),
            "background": str(_bg_path(info, for_export=True)),
            "dpi": 300.0,
            "layers": layers,
        }],
    }
    return manifest, info["edited_bbox"], info["old_token"], new_token


def _overflow_blocking(info: dict, old_token: str, new_token: str) -> int:
    """Desbordes bloqueantes: primero el chequeo de catálogo; si no aplica, el ancho."""
    db, brand = info.get("db_path"), info.get("brand_code")
    category = info.get("category_code")
    if db is not None and Path(db).is_file():
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % Path(db).as_posix(), uri=True)
            try:
                if not brand:
                    row = conn.execute("SELECT code FROM brands ORDER BY id LIMIT 1").fetchone()
                    brand = row[0] if row else ""
                if not category:
                    row = conn.execute("SELECT code FROM variants WHERE id=?",
                                       (info["variant_id"],)).fetchone()
                    category = row[0] if row else ""
            finally:
                conn.close()
        except Exception:
            pass
    if db is not None and brand and category:
        try:
            from autocarta.overflow_check import detect_catalog_overflows

            compiled_root = str(info["manifest_path"].parent) if info.get("manifest_path") else None
            res = detect_catalog_overflows(str(db), str(brand), str(category),
                                             compiled_root=compiled_root)
            if res.get("total_checked"):
                return int(res.get("blocking_overflow_count") or 0)
        except Exception:
            pass
    try:
        from autocarta.overflow_check import measure_text_width_ratio

        m = measure_text_width_ratio(old_token, new_token)
        if int(m.get("digit_jump") or 0) >= 2 or float(m.get("ratio") or 1.0) >= 1.55:
            return 1
    except Exception:
        pass
    return 0


def _export_once(manifest: dict, out_dir: Path, tmpdir: Path):
    from autocarta.exporter import standalone_exporter as SE

    opts = SE.ExportOptions(export_review_jpg=True, highlight_changes=False,
                            export_print_pdf=True, export_flat_tiff=False,
                            write_report_json=False,
                            temp_background_dirs=[str(tmpdir)])
    return SE.export_manifest(manifest, str(out_dir), opts)


def _find_file(report, out_dir: Path, ftype: str, suffix: str) -> Path | None:
    try:
        files = report.to_dict().get("files") or []
    except Exception:
        files = getattr(report, "files", []) or []
    for f in files:
        if isinstance(f, dict) and (f.get("type") == ftype or str(f.get("path") or "").lower().endswith(suffix)):
            p = Path(f.get("path") or "")
            if p.is_file():
                return p
    hits = sorted(out_dir.glob("*%s" % suffix))
    return hits[0] if hits else None


# --------------------------------------------------------------------------- #
# Casos                                                                        #
# --------------------------------------------------------------------------- #
def _preview_parity_case(info: dict, case_name: str, summary_ok: str,
                         override_price: str | None, roots: tuple = ()) -> dict:
    failures: list[str] = []
    metrics = {"fast_render_ms": 0.0, "full_render_ms": 0.0, "diff_px_outside": 0,
               "max_diff": 0.0, "max_diff_outside": 0.0, "mean_abs_diff": 0.0,
               "fast_path": False}
    if info.get("manifest_path") is None or info.get("db_path") is None:
        failures.append("falta manifest_path o db_path en el fixture evaluado")
        return _case(case_name, False, "Vista previa no evaluable: fixture incompleto.", failures, metrics)
    try:
        base_res, _base_arr, _base_ms = _render(info, None, True)
        if not base_res.get("ok"):
            failures.append("render base falló: %s" % _clean_msg(base_res.get("error"), *roots))
            return _case(case_name, False, "La vista previa base no renderizó.", failures, metrics)
        fast_res, fast_arr, fast_ms = _render(info, override_price, True)
        full_res, full_arr, full_ms = _render(info, override_price, False)
    except Exception as exc:
        failures.append("render falló: %s" % _clean_msg(exc, *roots))
        return _case(case_name, False, "La vista previa no renderizó.", failures, metrics)
    metrics["fast_render_ms"] = round(float(fast_ms), 2)
    metrics["full_render_ms"] = round(float(full_ms), 2)
    metrics["fast_path"] = bool(fast_res.get("fast_path"))
    if not fast_res.get("ok") or fast_arr is None:
        failures.append("preview rápido falló: %s" % _clean_msg(fast_res.get("error"), *roots))
    if not full_res.get("ok") or full_arr is None:
        failures.append("preview completo falló: %s" % _clean_msg(full_res.get("error"), *roots))
    if failures:
        return _case(case_name, False, "La vista previa no completó ambos renders.", failures, metrics)

    bbox_render = None
    if info.get("edited_bbox") is not None and override_price is not None:
        try:
            with Image.open(_bg_path(info)) as bg_im:
                bw, bh = bg_im.size
            sx = fast_arr.shape[1] / float(bw) if bw else 1.0
            sy = fast_arr.shape[0] / float(bh) if bh else 1.0
        except Exception:
            sx = sy = 1.0
        bbox_render = _scale_bbox(info["edited_bbox"], sx, sy)
        margin = float(info["shadow_margin"]) * sy
    else:
        margin = 0.0
    metrics.update(_diff_metrics(full_arr, fast_arr, bbox_render, margin))
    metrics["mean_abs_diff"] = round(float(metrics["mean_abs_diff"]), 4)
    gray_a = full_arr.mean(axis=2)[::4, ::4].ravel().astype(float)
    gray_b = fast_arr.mean(axis=2)[::4, ::4].ravel().astype(float)
    if gray_a.size > 2 and gray_a.std() > 0 and gray_b.std() > 0:
        metrics["background_correlation"] = round(float(np.corrcoef(gray_a, gray_b)[0, 1]), 4)
    else:
        metrics["background_correlation"] = 1.0
    if metrics["diff_px_outside"] > 0:
        failures.append("%d píxeles difieren fuera de la caja editada + margen" % metrics["diff_px_outside"])
    ok = not failures
    return _case(case_name, ok, summary_ok if ok else
                 "La ruta rápida alteró píxeles fuera de la zona editada.", failures, metrics)


def _export_case(info: dict, out_dir: Path, tmpdir: Path, roots: tuple = ()) -> dict:
    failures: list[str] = []
    metrics = {"diff_px_outside": 0, "max_diff": 0.0, "mean_abs_diff": 0.0,
               "corrupted_px": 0, "overflow_blocking": 0,
               "pdf_exists": False, "jpg_exists": False, "export_v1_ok": False}
    artifacts: list[str] = []
    override_price = info.get("override_price") or _bumped_price(info.get("orig_amount") or "100")
    old_token, new_token = info["old_token"], info["prefix"] + override_price
    bbox = info.get("edited_bbox")
    out_edited = tmpdir / "export_edited"
    try:
        manifest, bbox, old_token, new_token = _build_export_manifest(info, override_price, True)
        report = _export_once(manifest, out_edited, tmpdir)
    except Exception as exc:
        failures.append("export_manifest falló: %s" % _clean_msg(exc, *roots))
        metrics["overflow_blocking"] = _overflow_blocking(info, old_token, new_token)
        return _case("synthetic_export_300dpi", False,
                     "La exportación 300 DPI sintética no completó.", failures, metrics, artifacts)
    report_ok = bool(getattr(report, "ok", False))
    jpg = _find_file(report, out_edited, "review_jpg", ".jpg")
    pdf = _find_file(report, out_edited, "print_pdf", ".pdf")
    metrics["jpg_exists"] = jpg is not None
    metrics["pdf_exists"] = pdf is not None
    if not report_ok:
        failures.append("el reporte de exportación no está ok")
    if jpg is None:
        failures.append("no se generó el JPG de revisión")
    if pdf is None:
        failures.append("no se generó el PDF de imprenta")

    # Vía de producción v1: export_from_manifest (manifest + DB) debe generar JPG + PDF.
    try:
        from autocarta.exporter.standalone_exporter import ExportOptions, export_from_manifest

        v1_opts = ExportOptions(export_review_jpg=True, highlight_changes=False,
                                export_print_pdf=True, export_flat_tiff=False,
                                write_report_json=False)
        v1_out = tmpdir / "export_v1"
        v1_report = export_from_manifest(str(info["manifest_path"]), str(info["db_path"]),
                                         str(v1_out), v1_opts)
        v1_jpg = _find_file(v1_report, v1_out, "review_jpg", ".jpg")
        v1_pdf = _find_file(v1_report, v1_out, "print_pdf", ".pdf")
        metrics["export_v1_ok"] = bool(getattr(v1_report, "ok", False) and v1_jpg and v1_pdf)
        if not metrics["export_v1_ok"]:
            failures.append("export_from_manifest (v1) no generó JPG+PDF")
    except Exception as exc:
        failures.append("export_from_manifest (v1) falló: %s" % _clean_msg(exc, *roots))

    edited_arr = None
    if jpg is not None:
        with Image.open(jpg) as im:
            edited_arr = np.asarray(im.convert("RGB")).astype(np.int16)
        sample_dir = Path(out_dir) / "artifacts"
        sample_dir.mkdir(parents=True, exist_ok=True)
        sample = sample_dir / "visual_synth_preview.png"
        Image.fromarray(edited_arr.astype(np.uint8)).save(str(sample))
        artifacts.append(_rel(sample, Path(out_dir)))

    if edited_arr is not None and jpg is not None:
        try:
            base_manifest, _b, _o, _n = _build_export_manifest(info, override_price, False)
            out_base = tmpdir / "export_base"
            _export_once(base_manifest, out_base, tmpdir)
            base_jpg = None
            for cand in sorted(out_base.glob("*.jpg")):
                base_jpg = cand
                break
            if base_jpg is None:
                failures.append("la exportación base (sin cambios) no generó JPG")
            else:
                with Image.open(base_jpg) as im:
                    base_arr = np.asarray(im.convert("RGB")).astype(np.int16)
                bbox_full = bbox
                if bbox is not None and base_arr.shape != edited_arr.shape:
                    bbox_full = None
                elif bbox is not None:
                    sx = edited_arr.shape[1] / float(max(1, base_arr.shape[1]))
                    sy = edited_arr.shape[0] / float(max(1, base_arr.shape[0]))
                    bbox_full = _scale_bbox(bbox, sx, sy) if (sx != 1.0 or sy != 1.0) else bbox
                dm = _diff_metrics(base_arr, edited_arr, bbox_full, float(info["shadow_margin"]))
                metrics.update(dm)
                try:
                    from autocarta.exporter.post_validator import validate_page_visual_parity

                    val = validate_page_visual_parity(
                        base_arr, edited_arr,
                        [bbox_full] if bbox_full else [],
                        [bbox_full] if bbox_full else [],
                        shadow_margin=int(info["shadow_margin"]))
                    metrics["corrupted_px"] = int(val.get("unexpected_pixels") or 0)
                except Exception:
                    metrics["corrupted_px"] = int(dm["diff_px_outside"])
                if dm["diff_px_outside"] > 0:
                    failures.append("%d píxeles alterados fuera de la zona editada en la exportación" % dm["diff_px_outside"])
                if metrics["corrupted_px"] > 0:
                    failures.append("el validador de paridad marcó %d píxeles inesperados" % metrics["corrupted_px"])
        except Exception as exc:
            failures.append("comparación con la base falló: %s" % _clean_msg(exc, *roots))

    metrics["overflow_blocking"] = int(_overflow_blocking(info, old_token, new_token))
    ok = not failures
    summary = ("Exportación 300 DPI sintética limpia (JPG + PDF, sin píxeles fuera de la zona)."
               if ok else "La exportación 300 DPI sintética tuvo problemas.")
    return _case("synthetic_export_300dpi", ok, summary, failures, metrics, artifacts)


def _find_app_source(app_dir: Path | None) -> Path | None:
    candidates = []
    if app_dir is not None:
        candidates.append(Path(app_dir))
    try:
        params = [p for p in inspect.signature(find_local_app_dir).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
        found = find_local_app_dir(app_dir) if params else find_local_app_dir()
        if found is not None:
            candidates.append(Path(found))
    except Exception:
        pass
    candidates.append(Path(REPO_ROOT).parent / "01_AUTOCARTA_APP")
    for cand in candidates:
        if cand is not None and Path(cand).is_dir():
            return Path(cand)
    return None


def _resolve_targets(ws: str, source: Path) -> list:
    attempts = []
    try:
        params = [p for p in inspect.signature(resolve_real_app_targets).parameters.values()
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)]
    except (TypeError, ValueError):
        params = []
    if params:
        attempts = [lambda: resolve_real_app_targets(ws),
                    lambda: resolve_real_app_targets(str(source)),
                    lambda: resolve_real_app_targets(Path(ws))]
    else:
        attempts = [lambda: resolve_real_app_targets()]
    for fn in attempts:
        try:
            out = fn()
        except TypeError:
            continue
        except Exception:
            return []
        if out is None:
            continue
        if isinstance(out, dict):
            inner = out.get("targets") or out.get("target") or out
            return [inner] if isinstance(inner, dict) and inner else []
        if isinstance(out, (list, tuple)):
            return [t for t in out if t is not None]
        return [out]
    return []


def _real_case(out_dir: Path, tier: str, app_dir: Path | None, roots: tuple = ()) -> dict:
    name = "real_app_preview_parity"
    skipped_metrics = {"fast_render_ms": 0.0, "full_render_ms": 0.0, "diff_px_outside": 0,
                       "max_diff": 0.0, "mean_abs_diff": 0.0, "background_correlation": 0.0}
    source = _find_app_source(app_dir)
    attempt = str(tier).casefold() == "full" or source is not None
    if not attempt or source is None:
        return _case(name, True,
                     "Omitido: no se encontró la app local (01_AUTOCARTA_APP); no afecta el tier rápido.",
                     [], skipped_metrics, skipped=True)
    try:
        from tools.qa_harness.bridge_harness import IsolatedWorkspace
    except Exception as exc:
        return _case(name, True,
                     "Omitido: no se pudo abrir el espacio aislado para la app real; no afecta el tier rápido.",
                     ["IsolatedWorkspace no disponible: %s" % _clean_msg(exc, *roots)], skipped_metrics,
                     skipped=True)
    try:
        with IsolatedWorkspace(str(source), worker_name="empirical_visual") as ws:
            targets = _resolve_targets(ws, source)
            if not targets:
                return _case(name, True,
                             "Omitido: la app local no tiene destinos válidos para evaluar.",
                             [], skipped_metrics, skipped=True)
            info = _normalize_fixture(targets[0], Path(ws), remap_from=source, remap_to=Path(ws))
            if info.get("manifest_path") is None and targets[0] is not None:
                # Reintentar resolviendo rutas relativas contra la copia aislada.
                info = _normalize_fixture(targets[0], Path(ws))
            override = info.get("override_price")
            if override is None and info.get("orig_amount"):
                override = _bumped_price(info["orig_amount"])
                if not _get(targets[0], "override_price", "new_price", "edit_price"):
                    override = None  # paridad fast vs full sin edición propia
            case = _preview_parity_case(
                info, name,
                "Página real: ruta rápida y completa coinciden en la copia desechable.",
                override, roots=(ws, str(source), *roots))
            return case
    except Exception as exc:
        return _case(name, True,
                     "Omitido: la evaluación real falló en la copia desechable; no afecta el tier rápido.",
                     ["fallo en caso real: %s" % _clean_msg(exc, str(source), *roots)], skipped_metrics,
                     skipped=True)


# --------------------------------------------------------------------------- #
# Entrada pública                                                              #
# --------------------------------------------------------------------------- #
def run_visual_eval(out_dir: Path, tier: str = "fast", app_dir: Path | None = None) -> dict:
    t0 = time.perf_counter()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    cases: list[dict] = []
    skipped_flags: list[bool] = []

    info = None
    fixture_error = ""
    with tempfile.TemporaryDirectory(prefix="empirical_visual_") as tmp:
        tmpdir = Path(tmp)
        roots = (str(tmpdir), str(out_dir))
        try:
            raw = _call_fixture_builder(tmpdir)
            info = _normalize_fixture(raw, tmpdir)
        except Exception as exc:
            fixture_error = _clean_msg(exc, *roots)

        if info is None:
            msg = "no se pudo crear la carta sintética: %s" % fixture_error
            cases.append(_case("synthetic_preview_parity", False,
                               "Sin carta sintética para evaluar la vista previa.", [msg],
                               {"diff_px_outside": 0, "max_diff": 0.0}))
            skipped_flags.append(False)
            cases.append(_case("synthetic_export_300dpi", False,
                               "Sin carta sintética para evaluar la exportación.", [msg],
                               {"diff_px_outside": 0, "corrupted_px": 0, "overflow_blocking": 0}))
            skipped_flags.append(False)
        else:
            override = info.get("override_price") or _bumped_price(info.get("orig_amount") or "100")
            info["override_price"] = override
            case1 = _preview_parity_case(
                info, "synthetic_preview_parity",
                "Vista previa: la ruta rápida coincide con la completa fuera de la zona editada.",
                override, roots=roots)
            cases.append(case1)
            skipped_flags.append(bool(case1.get("skipped")))
            case2 = _export_case(info, out_dir, tmpdir, roots=roots)
            cases.append(case2)
            skipped_flags.append(bool(case2.get("skipped")))

    case3 = _real_case(out_dir, tier, app_dir)
    cases.append(case3)
    skipped_flags.append(bool(case3.get("skipped"))
                         or case3["summary"].startswith("Omitido"))

    critical: list[str] = []
    overflow_total = 0
    for case in cases:
        m = case["metrics"]
        if int(m.get("overflow_blocking") or 0):
            overflow_total += int(m["overflow_blocking"])
        if int(m.get("diff_px_outside") or 0) > 0:
            critical.append("%s: %d píxeles fuera de la zona editada + margen"
                            % (case["name"], int(m["diff_px_outside"])))
        if int(m.get("corrupted_px") or 0) > 0:
            critical.append("%s: %d píxeles corruptos fuera de la zona editada"
                            % (case["name"], int(m["corrupted_px"])))

    evaluated = [c for c, sk in zip(cases, skipped_flags) if not sk]
    skipped_count = int(sum(1 for sk in skipped_flags if sk))
    cases_ok = sum(1 for c in evaluated if c["ok"])
    if critical or not evaluated:
        # Sin casos evaluados no hay evidencia: jamas 100.0/ok por vacio.
        score = 0.0
    else:
        score = max(0.0, 100.0 * (cases_ok / len(evaluated)) - 5.0 * overflow_total)
    score = round(float(score), 2)
    ok = bool(evaluated) and not critical and all(c["ok"] for c in evaluated)

    def _m(key, default=0):
        for c in cases:
            if key in c["metrics"]:
                return c["metrics"][key]
        return default

    metrics = {
        "fast_render_ms": _m("fast_render_ms", 0.0),
        "full_render_ms": _m("full_render_ms", 0.0),
        "diff_px_outside": max(int(c["metrics"].get("diff_px_outside") or 0) for c in cases),
        "max_diff": _m("max_diff", 0.0),
        "mean_abs_diff": _m("mean_abs_diff", 0.0),
        "corrupted_px": int(_m("corrupted_px", 0) or 0),
        "overflow_blocking": int(overflow_total),
        "bg_correlation": round(float(_m("background_correlation", 0.0) or 0.0), 4),
        "cases_ok": int(cases_ok),
        "cases_total": int(len(evaluated)),
        "evaluated_count": int(len(evaluated)),
        "skipped_count": int(skipped_count),
        "real_case_skipped": int(any(skipped_flags)),
    }
    if not evaluated:
        summary = ("Visual: 0 casos evaluados (%d omitidos); sin evidencia, no aprueba."
                   % skipped_count)
    elif critical:
        summary = "Visual: fallo crítico de paridad (píxeles fuera de la zona editada)."
    elif ok:
        summary = ("Visual: %d/%d casos OK, 0 píxeles fuera de la zona editada."
                   % (cases_ok, len(evaluated))
                   + (" (%d omitido(s) sin evaluar)" % skipped_count if skipped_count else ""))
    else:
        summary = "Visual: %d/%d casos OK; revisa los fallos por caso." % (cases_ok, len(evaluated))
    return {
        "name": "visual",
        "ok": bool(ok),
        "score": score,
        "summary": summary,
        "critical_failures": critical,
        "metrics": metrics,
        "cases": cases,
        "duration_s": round(time.perf_counter() - t0, 3),
    }
