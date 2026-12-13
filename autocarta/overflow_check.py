"""Detector de desbordamiento tipográfico (0% Photoshop, solo lectura).

Mide o estima el crecimiento horizontal en píxeles de precios y nombres de
platillos al cambiar tarifas o editar el catálogo, alertando antes de exportar
cuando un precio gana dígitos/ancho o un nombre de platillo crece demasiado
para su caja de texto.
"""

from __future__ import annotations

import json
import math
import os
import threading
from decimal import Decimal, InvalidOperation

from PIL import ImageFont

from autocarta.blueprint.matcher import normalize_name
from autocarta.db.repository import CatalogRepository
from autocarta.inspector import fonts_check

_INSTALLED_FONTS_CACHE: dict | None = None
_INSTALLED_FONTS_SIG = None
_FONT_PATH_CACHE: dict[str, str | None] = {}
_PIL_FONT_CACHE: dict[tuple[str, float], ImageFont.FreeTypeFont] = {}
_COMPILED_CACHE_LOCK = threading.RLock()
_COMPILED_MANIFEST_CACHE: dict[tuple[str, int, int], dict | None] = {}
_COMPILED_INDEX_CACHE: dict[tuple[str, tuple], dict] = {}

# Anchos proporcionales realistas en unidades EM cuando la fuente no se resuelve
_TABULAR_EM = 0.56  # Dígitos 0-9 y símbolo '$' (cifras tabulares)
_NARROW_PUNCT_CHARS = frozenset(".,:;!|¡'’`")
_MID_PUNCT_CHARS = frozenset("()[]{}/*-+?¿\"“”")
_NARROW_LOWER_CHARS = frozenset("ijl")
_SEMI_NARROW_CHARS = frozenset("tfJrI")
_WIDE_CHARS = frozenset("mwMW@%&")


def _clean_str(value) -> str:
    if value is None:
        return ""
    return " ".join(str(value).replace("\xa0", " ").split())


def _parse_dec(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, Decimal):
            return value if value.is_finite() else None
        if isinstance(value, (int, float)):
            dec = Decimal(str(value))
            return dec if dec.is_finite() else None
        txt = _clean_str(value).replace("$", "").replace("+", "").replace(",", "").strip()
        if not txt:
            return None
        dec = Decimal(txt)
        return dec if dec.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _format_price_amount(value) -> str:
    dec = _parse_dec(value)
    if dec is None:
        return _clean_str(value)
    if dec == dec.to_integral_value():
        return str(int(dec))
    text = format(dec, "f")
    if "." in text:
        parts = text.split(".", 1)
        decimals = parts[1].rstrip("0")
        if len(decimals) == 1:
            decimals += "0"
        return f"{parts[0]}.{decimals}" if decimals else parts[0]
    return text


def _resolve_installed_font_path(font_name: str | None) -> str | None:
    if not font_name:
        return None
    key = str(font_name).strip()
    if not key:
        return None
    if os.path.isfile(key):
        return key
    global _INSTALLED_FONTS_CACHE, _INSTALLED_FONTS_SIG
    sig = fonts_check.fast_fonts_signature()
    if _INSTALLED_FONTS_SIG != sig:
        _INSTALLED_FONTS_CACHE = None
        _INSTALLED_FONTS_SIG = sig
        _FONT_PATH_CACHE.clear()
        _PIL_FONT_CACHE.clear()
    if key in _FONT_PATH_CACHE:
        return _FONT_PATH_CACHE[key]
    try:
        if _INSTALLED_FONTS_CACHE is None:
            _INSTALLED_FONTS_CACHE = fonts_check.scan_installed_fonts()
        chk = fonts_check.check_fonts([key], _INSTALLED_FONTS_CACHE)
        det = (chk.get("details") or {}).get(key) or {}
        matched = det.get("matched_name")
        resolved = None
        if det.get("installed") and matched:
            for f in _INSTALLED_FONTS_CACHE.get("fonts") or []:
                if (f.get("postscript") == matched
                        or f.get("alt_postscript") == matched
                        or f.get("family") == matched):
                    if f.get("file") and os.path.isfile(f["file"]):
                        resolved = f["file"]
                        break
        _FONT_PATH_CACHE[key] = resolved
        return resolved
    except Exception:
        _FONT_PATH_CACHE[key] = None
        return None


def _get_pil_font(font_path: str, font_size: float) -> ImageFont.FreeTypeFont | None:
    sz = max(1.0, round(float(font_size), 2))
    cache_key = (font_path, sz)
    cached = _PIL_FONT_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        f = ImageFont.truetype(font_path, sz)
        _PIL_FONT_CACHE[cache_key] = f
        return f
    except Exception:
        return None


def _fallback_char_em(ch: str) -> float:
    if ch == " ":
        return 0.28
    if ch == "\t":
        return 0.84
    if ch.isdigit() or ch in ("$", "€", "£"):
        return _TABULAR_EM
    if ch in _NARROW_PUNCT_CHARS:
        return 0.25
    if ch in _MID_PUNCT_CHARS:
        return 0.36
    if ch in _NARROW_LOWER_CHARS:
        return 0.28
    if ch in _SEMI_NARROW_CHARS:
        return 0.38
    if ch in _WIDE_CHARS:
        return 0.82
    if ch.isupper():
        return 0.66
    return 0.54


def _measure_px(text: str, pil_font: ImageFont.FreeTypeFont | None, font_size: float) -> float:
    if not text:
        return 0.0
    if pil_font is not None:
        try:
            # Si es un token puramente numérico/monetario (p. ej. "$95", "$99"),
            # usar el avance tabular del dígito '0' evita falsas diferencias de 1px entre dígitos.
            stripped = text.strip()
            is_numeric_token = all(c.isdigit() or c in "$+,. " for c in stripped) and any(
                c.isdigit() for c in stripped
            )
            if is_numeric_token:
                digit_w = float(pil_font.getlength("0"))
                total = 0.0
                for ch in text:
                    if ch.isdigit():
                        total += digit_w
                    else:
                        total += float(pil_font.getlength(ch))
                return total
            return float(pil_font.getlength(text))
        except Exception:
            pass
    sz = max(1.0, float(font_size))
    return sum(_fallback_char_em(ch) * sz for ch in text)


def measure_text_width_ratio(
    old_text: str,
    new_text: str,
    font_name: str | None = None,
    font_size: float = 48.0,
) -> dict:
    """Mide o estima el ancho en píxeles de ``old_text`` y ``new_text``.

    Devuelve ``{"old_px": float, "new_px": float, "delta_px": float, "ratio": float, "digit_jump": int}``.
    """
    old_s = str(old_text or "")
    new_s = str(new_text or "")
    sz = max(1.0, float(font_size or 48.0))

    font_path = _resolve_installed_font_path(font_name)
    pil_font = _get_pil_font(font_path, sz) if font_path else None

    old_px = _measure_px(old_s, pil_font, sz)
    new_px = _measure_px(new_s, pil_font, sz)
    delta_px = new_px - old_px

    if old_px > 0:
        ratio = new_px / old_px
    elif new_px > 0:
        ratio = 1.0 + (new_px / sz)
    else:
        ratio = 1.0

    old_digits = sum(1 for c in old_s if c.isdigit())
    new_digits = sum(1 for c in new_s if c.isdigit())
    if old_digits > 0 or new_digits > 0:
        digit_jump = new_digits - old_digits
    else:
        digit_jump = len(new_s.strip()) - len(old_s.strip())

    return {
        "old_px": round(old_px, 2),
        "new_px": round(new_px, 2),
        "delta_px": round(delta_px, 2),
        "ratio": round(ratio, 4),
        "digit_jump": int(digit_jump),
    }


def _empty_compiled_index() -> dict:
    return {"by_tpl_layer": {}, "by_name_layer": {}, "by_layer_path": {}}


def _index_compiled_manifest(data) -> dict:
    index = _empty_compiled_index()
    if not isinstance(data, dict):
        return index
    tpl = data.get("template") or {}
    tpl_id = tpl.get("id")
    src_name = os.path.basename(str(tpl.get("source_name") or tpl.get("name") or "")).casefold()
    for page in data.get("pages") or []:
        if not isinstance(page, dict):
            continue
        for pl in page.get("price_layers") or []:
            if not isinstance(pl, dict):
                continue
            li = pl.get("layer_index")
            lpath = pl.get("layer_path")
            if tpl_id is not None and li is not None:
                index["by_tpl_layer"][(int(tpl_id), int(li))] = pl
            if src_name and li is not None:
                index["by_name_layer"][(src_name, int(li))] = pl
            if lpath:
                index["by_layer_path"][str(lpath)] = pl
    return index


def _load_compiled_layers_index(compiled_root: str | None) -> dict:
    """Indexa capas de precio de ``manifest.json`` en ``compiled_root``."""
    if not compiled_root:
        return _empty_compiled_index()
    root = os.path.abspath(str(compiled_root))
    manifest_paths: list[str] = []
    if os.path.isfile(root) and root.lower().endswith(".json"):
        manifest_paths.append(root)
    elif os.path.isdir(root):
        for base, dirs, files in os.walk(root):
            dirs.sort()
            if "manifest.json" in files:
                manifest_paths.append(os.path.join(base, "manifest.json"))

    keyed_paths = []
    for mpath in manifest_paths:
        try:
            st = os.stat(mpath)
        except OSError:
            continue
        keyed_paths.append((mpath, (os.path.realpath(mpath), st.st_mtime_ns, st.st_size)))
    files_sig = tuple(key for _, key in keyed_paths)
    index_key = (os.path.realpath(root), files_sig)

    with _COMPILED_CACHE_LOCK:
        cached = _COMPILED_INDEX_CACHE.get(index_key)
        if cached is not None:
            return {name: dict(layers) for name, layers in cached.items()}
        index = _empty_compiled_index()
        for mpath, file_key in keyed_paths:
            if file_key not in _COMPILED_MANIFEST_CACHE:
                try:
                    with open(mpath, encoding="utf-8") as fh:
                        data = json.load(fh)
                except (OSError, ValueError):
                    partial = None
                else:
                    partial = _index_compiled_manifest(data)
                _COMPILED_MANIFEST_CACHE[file_key] = partial
            partial = _COMPILED_MANIFEST_CACHE[file_key]
            if partial is not None:
                for name, layers in partial.items():
                    index[name].update(layers)
        _COMPILED_INDEX_CACHE[index_key] = index
        return {name: dict(layers) for name, layers in index.items()}


def _extract_layer_style(
    layer: dict | None, token_start: int = 0,
) -> tuple[str | None, float, bool, float]:
    """Devuelve fuente, tamaño efectivo, presencia de bbox y ancho real de caja."""
    if not isinstance(layer, dict):
        return None, 48.0, False, 0.0
    raw_text = layer.get("text")
    eng = raw_text.get("engine") if isinstance(raw_text, dict) else {}
    bbox = layer.get("bbox") or {}
    has_bbox = isinstance(bbox, dict) and bool(bbox)
    runs = layer.get("style_runs") or eng.get("style_runs") or []
    chosen_run = None
    for r in runs:
        if not isinstance(r, dict):
            continue
        r_start = r.get("start", r.get("from", 0))
        r_end = r.get("end", r.get("to", 0))
        if r_start <= token_start < r_end:
            chosen_run = r
            break
    if chosen_run is None and runs:
        chosen_run = runs[0] if isinstance(runs[0], dict) else None

    font_name = chosen_run.get("font_name") if chosen_run else None
    raw_size = float((chosen_run or {}).get("font_size") or 48.0)

    tr = layer.get("transform") or (
        raw_text.get("transform") if isinstance(raw_text, dict) else None
    )
    scale = 1.0
    if isinstance(tr, (list, tuple)) and len(tr) >= 2:
        try:
            s = math.hypot(float(tr[0]), float(tr[1]))
            if s > 0:
                scale = s
        except (TypeError, ValueError):
            scale = 1.0
    size_ratio = layer.get("size_ratio") or 1.0
    cal = layer.get("calibration")
    if isinstance(cal, dict) and cal.get("size_ratio"):
        size_ratio = cal["size_ratio"]
    try:
        size_ratio = float(size_ratio)
    except (TypeError, ValueError):
        size_ratio = 1.0

    box_w = (float(bbox["right"]) - float(bbox["left"])
             if bbox.get("right") is not None and bbox.get("left") is not None else 0.0)
    box_bounds = (layer.get("box_bounds") if layer.get("box_bounds") is not None
                  else eng.get("box_bounds"))
    shape_type = (layer.get("shape_type") if layer.get("shape_type") is not None
                  else eng.get("shape_type"))
    if shape_type == 1 and isinstance(box_bounds, (list, tuple)) and len(box_bounds) >= 4:
        box_w = max(box_w, abs(float(box_bounds[2]) - float(box_bounds[0]))
                    * scale * size_ratio)
    return (font_name, max(1.0, raw_size * scale * size_ratio),
            has_bbox, max(0.0, box_w))


def detect_catalog_overflows(
    db_path: str,
    brand_code: str,
    category_code: str,
    menu_type: str | None = None,
    template_ids: list[int] | None = None,
    compiled_root: str | None = None,
) -> dict:
    """Detecta desbordes tipográficos de precio y nombre de platillo en modo solo lectura."""
    base_res = {
        "ok": True,
        "total_checked": 0,
        "overflow_count": 0,
        "blocking_overflow_count": 0,
        "blocking_items": [],
        "by_product_price_id": {},
        "items": [],
    }
    if not db_path or not os.path.isfile(str(db_path)):
        base_res["ok"] = False
        base_res["error"] = f"base de datos no existe: {db_path}"
        return base_res

    compiled_index = _load_compiled_layers_index(compiled_root)
    repo = CatalogRepository.open_readonly(str(db_path))
    try:
        conn = repo.conn
        brand = repo.get_brand(brand_code)
        if brand is None:
            brand = conn.execute(
                "SELECT * FROM brands WHERE lower(code)=lower(?) OR lower(name)=lower(?)",
                (str(brand_code or ""), str(brand_code or "")),
            ).fetchone()
        if brand is None:
            return base_res

        variant = repo.get_variant(brand["id"], category_code)
        if variant is None:
            variant = conn.execute(
                "SELECT * FROM variants WHERE brand_id=? AND (lower(code)=lower(?) OR lower(name)=lower(?))",
                (brand["id"], str(category_code or ""), str(category_code or "")),
            ).fetchone()
        if variant is None:
            return base_res

        tpl_id_list = [int(t) for t in (template_ids or []) if t is not None]
        allowed_pids: set[int] | None = None
        allowed_menus: set[str] | None = None

        if tpl_id_list:
            marks = ",".join("?" * len(tpl_id_list))
            slot_pid_rows = conn.execute(
                f"SELECT DISTINCT product_id FROM blueprint_slots "
                f"WHERE template_id IN ({marks}) AND product_id IS NOT NULL "
                f"AND (status IS NULL OR status != 'ignored')",
                tpl_id_list,
            ).fetchall()
            if slot_pid_rows:
                allowed_pids = {int(r["product_id"]) for r in slot_pid_rows}
            else:
                tpl_menu_rows = conn.execute(
                    f"SELECT DISTINCT lower(menu_type) AS m FROM templates "
                    f"WHERE id IN ({marks}) AND menu_type IS NOT NULL",
                    tpl_id_list,
                ).fetchall()
                if tpl_menu_rows:
                    allowed_menus = {str(r["m"]) for r in tpl_menu_rows if r["m"]}

        sql = (
            "SELECT pp.id AS product_price_id, pp.product_id, pp.price_label, "
            "pp.current_price, pp.final_price, "
            "p.display_name, p.canonical_name, p.menu_type, p.section "
            "FROM product_prices pp "
            "JOIN products p ON p.id = pp.product_id "
            "WHERE p.brand_id = ? AND pp.variant_id = ? AND pp.active_in_variant = 1"
        )
        params: list = [brand["id"], variant["id"]]
        if menu_type:
            sql += " AND lower(p.menu_type) = lower(?)"
            params.append(str(menu_type).strip())
        sql += " ORDER BY pp.id"
        price_rows = conn.execute(sql, params).fetchall()

        if allowed_pids is not None:
            price_rows = [r for r in price_rows if int(r["product_id"]) in allowed_pids]
        elif allowed_menus is not None:
            price_rows = [
                r for r in price_rows
                if str(r["menu_type"] or "").lower() in allowed_menus
            ]

        # Cargar slots relevantes de la marca
        slot_sql = (
            "SELECT bs.*, t.file_name AS tpl_file_name, t.variant_id AS tpl_variant_id "
            "FROM blueprint_slots bs "
            "JOIN templates t ON t.id = bs.template_id "
            "WHERE t.brand_id = ? AND bs.product_id IS NOT NULL "
            "AND (bs.status IS NULL OR bs.status != 'ignored')"
        )
        slot_params: list = [brand["id"]]
        if tpl_id_list:
            marks = ",".join("?" * len(tpl_id_list))
            slot_sql += f" AND bs.template_id IN ({marks})"
            slot_params.extend(tpl_id_list)
        slot_sql += " ORDER BY (CASE WHEN t.variant_id = ? THEN 0 ELSE 1 END), bs.id"
        slot_params.append(variant["id"])

        slots_by_key: dict[tuple[int, str], list[dict]] = {}
        for srow in conn.execute(slot_sql, slot_params):
            sdict = dict(srow)
            pid = int(sdict["product_id"])
            plbl = _clean_str(sdict.get("price_label")) or "default"
            slots_by_key.setdefault((pid, plbl), []).append(sdict)
    finally:
        repo.close()

    by_ppid: dict[int, dict] = {}
    items: list[dict] = []

    for row in price_rows:
        base_res["total_checked"] += 1
        ppid = int(row["product_price_id"])
        pid = int(row["product_id"])
        plabel = _clean_str(row["price_label"]) or "default"
        display_name = _clean_str(row["display_name"])

        # Sin fallback a otra price_label: comparar `opcion_2` contra la caja
        # angosta de `default` inventa un overflow que no existe.
        cand_slots = slots_by_key.get((pid, plabel)) or []
        primary_slot = cand_slots[0] if cand_slots else None

        # Determinar fuente y tamaño tipográfico real si existe en manifest compilado
        font_name: str | None = None
        font_size: float = 48.0
        has_manifest_bbox = False
        box_w = 0.0
        if primary_slot is not None:
            tpl_id = int(primary_slot["template_id"])
            li = int(primary_slot.get("layer_index") or 0)
            src_name = os.path.basename(str(primary_slot.get("tpl_file_name") or "")).casefold()
            lpath = str(primary_slot.get("layer_path") or "")
            manifest_layer = (
                compiled_index["by_tpl_layer"].get((tpl_id, li))
                or compiled_index["by_name_layer"].get((src_name, li))
                or compiled_index["by_layer_path"].get(lpath)
            )
            if manifest_layer is not None:
                font_name, font_size, has_manifest_bbox, box_w = _extract_layer_style(
                    manifest_layer, int(primary_slot.get("token_start") or 0)
                )

        # 1. Evaluación de desborde de PRECIO
        raw_old_price = (
            primary_slot.get("original_amount")
            if (primary_slot and _clean_str(primary_slot.get("original_amount")))
            else row["current_price"]
        )
        raw_new_price = row["final_price"] if row["final_price"] is not None else row["current_price"]

        old_amt_str = _format_price_amount(raw_old_price)
        new_amt_str = _format_price_amount(raw_new_price)
        old_dec = _parse_dec(raw_old_price)
        new_dec = _parse_dec(raw_new_price)

        prefix = _clean_str(primary_slot.get("prefix")) if primary_slot else "$"
        if not prefix:
            prefix = "$"
        old_token = f"{prefix}{old_amt_str}" if old_amt_str else ""
        new_token = f"{prefix}{new_amt_str}" if new_amt_str else ""

        price_overflow = False
        price_severity = "warning"
        price_blocking = False
        price_fit_ratio = None
        price_metrics = {
            "old_px": 0.0,
            "new_px": 0.0,
            "delta_px": 0.0,
            "ratio": 1.0,
            "digit_jump": 0,
        }
        price_reason = ""

        price_changed = (not old_amt_str) or (old_amt_str != new_amt_str)
        if new_amt_str and price_changed:
            price_metrics = measure_text_width_ratio(
                old_token, new_token, font_name=font_name, font_size=font_size
            )
            new_px = float(price_metrics["new_px"])
            price_grew = (
                not old_amt_str
                or new_px > float(price_metrics["old_px"])
                or price_metrics["digit_jump"] > 0
            )
            if price_grew and box_w > 0 and new_px > box_w:
                price_overflow = True
                price_fit_ratio = box_w / new_px
                price_blocking = price_fit_ratio < 0.65
                price_severity = "error" if price_blocking else "warning"
                price_reason = (
                    f"{old_token} → {new_token}: {new_px:.0f} px superan "
                    f"la caja de {box_w:.0f} px; la caja se expandirá sin "
                    f"cambiar el tamaño de letra"
                )
                if price_blocking:
                    price_reason += " y quedaría ilegible"
            elif old_amt_str and old_amt_str != new_amt_str:
                digit_jump = price_metrics["digit_jump"]
                char_jump = len(new_amt_str) - len(old_amt_str)
                eff_jump = max(digit_jump, char_jump)
                ratio = price_metrics["ratio"]
                delta_px = price_metrics["delta_px"]

                price_increased = (
                    (old_dec is not None and new_dec is not None and new_dec > old_dec)
                    or eff_jump > 0
                    or delta_px > 0
                )
                if price_increased:
                    if eff_jump >= 1 or ratio >= 1.25:
                        price_overflow = True
                    elif has_manifest_bbox and (delta_px >= 18.0 or ratio >= 1.28):
                        price_overflow = True

                if price_overflow:
                    price_severity = "error" if eff_jump >= 2 or ratio >= 1.55 else "warning"
                    jump_for_label = digit_jump if digit_jump > 0 else eff_jump
                    if jump_for_label > 0:
                        plural = "s" if jump_for_label != 1 else ""
                        price_reason = (
                            f"{old_token} → {new_token} "
                            f"(+{jump_for_label} dígito{plural}, +{delta_px:.0f} px)"
                        )
                    else:
                        price_reason = f"{old_token} → {new_token} (+{delta_px:.0f} px)"

        # 2. Evaluación de desborde de NOMBRE DE PLATILLO
        old_name = ""
        if primary_slot and _clean_str(primary_slot.get("matched_dish_text")):
            old_name = _clean_str(primary_slot.get("matched_dish_text"))
        elif row["canonical_name"] and normalize_name(display_name) != normalize_name(row["canonical_name"]):
            old_name = _clean_str(row["canonical_name"])

        name_overflow = False
        name_severity = "warning"
        name_metrics = {
            "old_px": 0.0,
            "new_px": 0.0,
            "delta_px": 0.0,
            "ratio": 1.0,
            "digit_jump": 0,
        }
        name_reason = ""

        if (
            old_name
            and display_name
            and old_name.lower() != display_name.lower()
            and len(display_name) >= len(old_name) + 5
        ):
            name_metrics = measure_text_width_ratio(
                old_name, display_name, font_name=font_name, font_size=font_size
            )
            if name_metrics["ratio"] >= 1.25:
                name_overflow = True
                name_severity = "error" if name_metrics["ratio"] >= 1.55 else "warning"
                char_diff = len(display_name) - len(old_name)
                name_reason = (
                    f"{old_name} → {display_name} "
                    f"(+{char_diff} caracteres, +{name_metrics['delta_px']:.0f} px)"
                )

        if not price_overflow and not name_overflow:
            continue

        if price_overflow and name_overflow:
            kind = "both"
            severity = (price_severity if price_fit_ratio is not None else
                        "error" if "error" in (price_severity, name_severity) else "warning")
            old_val = f"{old_token} ({old_name})"
            new_val = f"{new_token} ({display_name})"
            d_jump = price_metrics["digit_jump"]
            d_px = round(max(price_metrics["delta_px"], name_metrics["delta_px"]), 2)
            rat = round(max(price_metrics["ratio"], name_metrics["ratio"]), 4)
            reason = f"{price_reason} | {name_reason}"
        elif price_overflow:
            kind = "price"
            severity = price_severity
            old_val = old_token
            new_val = new_token
            d_jump = price_metrics["digit_jump"]
            d_px = price_metrics["delta_px"]
            rat = price_metrics["ratio"]
            reason = price_reason
        else:
            kind = "name"
            severity = name_severity
            old_val = old_name
            new_val = display_name
            d_jump = len(display_name) - len(old_name)
            d_px = name_metrics["delta_px"]
            rat = name_metrics["ratio"]
            reason = name_reason

        entry = {
            "product_price_id": ppid,
            "product_id": pid,
            "product_name": display_name,
            "display_name": display_name,
            "slot_id": int(primary_slot["id"]) if primary_slot else None,
            "slot_key": str(primary_slot.get("slot_key") or "") if primary_slot else "",
            "layer_path": str(primary_slot.get("layer_path") or "") if primary_slot else "",
            "kind": kind,
            "severity": severity,
            "blocking": bool(price_blocking),
            "auto_fit_ratio": price_fit_ratio,
            "fit_ratio": price_fit_ratio,
            "box_w": round(float(box_w), 2),
            "new_advance_px": float(
                price_metrics["new_px"] if price_overflow else name_metrics["new_px"]
            ),
            "old_value": old_val,
            "new_value": new_val,
            "digit_jump": int(d_jump),
            "delta_px": float(d_px),
            "ratio": float(rat),
            "reason": reason,
        }
        by_ppid[ppid] = entry
        items.append(entry)

    blocking_items = [item for item in items if item.get("blocking")]
    base_res["overflow_count"] = len(items)
    base_res["blocking_overflow_count"] = len(blocking_items)
    base_res["blocking_items"] = blocking_items
    base_res["by_product_price_id"] = by_ppid
    base_res["items"] = items
    return base_res
