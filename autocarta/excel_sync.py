"""Sincronización determinista Excel <-> Carta con decisión final del usuario.

Cuatro piezas independientes (0% IA, sin Photoshop):

* ``inspect_excel_sheets``: lee un .xlsx en modo solo lectura y describe cada
  hoja (formato, canal, variante, filas de producto). Nunca modifica el Excel.
* ``diff_excel_vs_catalog``: cruza las hojas elegidas contra el catálogo activo
  de una marca/variante y propone quitar, agregar o actualizar precios.
* ``plan_dish_additions``: convierte platillos nuevos en reemplazos de texto
  exactos sobre la capa de platillos y su columna de precios (regla 1).
* ``apply_excel_sync_decisions``: aplica la decisión del usuario a la BD en una
  sola transacción ``BEGIN IMMEDIATE`` y planea las altas dentro del arte.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import load_workbook

from .bilingual_glossary import bilingual_similarity
from .blueprint.matcher import normalize_name, section_prefix_score
from .blueprint.tokens import is_pure_price_column
from .card_audit import _similarity
from .dish_removal import (
    _active_text_layers,
    _dish_blocks,
    _find_price_column,
    _layer_index,
    _page_name,
    _raw_text,
    list_removable_dishes,
)
from .excel.importer import (
    _as_price,
    _classify,
    _clean_portion,
    _detect_mvp_header,
    _mvp_price_columns,
    canonical_name,
    clean_text,
)
from .inspector.tiff_psd_inspector import inspect_file

_MENU_KEYWORDS = (("desayuno", "desayunos"), ("comida", "comidas"),
                  ("bebida", "bebidas"))
_NAME_HEADERS = ("producto", "platillo", "nombre", "item", "dish")
_PRICE_HEADERS = ("precio", "price", "pvp", "nuevo", "final")
_SIM_THRESHOLD = 0.80
_MATCH_MARGIN = 0.05
_CROSS_CHANNEL_THRESHOLD = 0.90
_BILINGUAL_THRESHOLD = 0.85


# --------------------------------------------------------------------------- #
# Utilidades                                                                  #
# --------------------------------------------------------------------------- #
def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _to_float(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(Decimal(str(value).replace(",", "")))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _price_text(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value).replace(",", ""))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if d == d.to_integral_value():
        return str(int(d))
    return format(d.normalize(), "f")


def _menu_type(title: str) -> str:
    norm = canonical_name(title)
    for needle, menu in _MENU_KEYWORDS:
        if needle in norm:
            return menu
    return ""


def _variant_hint(title: str) -> str:
    norm = canonical_name(title)
    if "teziu" in norm:
        return "Teziutlán"
    if "u.g" in norm or norm.startswith("ug"):
        return "U.G."
    if "u.p" in norm or norm.startswith("up"):
        return "U.P."
    if "ingles" in norm:
        return "Inglés"
    if "zacatlan" in norm:
        return "Zacatlán"
    return ""


# Variantes que se consideran "carta base": una hoja sin sucursal se marca
# cuando se edita una de ellas y se descarta al editar Teziutlán/Zacatlán.
_BASE_VARIANTS = frozenset({"general", "puebla", "u.g.", "ug", "u. g.", "matriz"})


def _file_variant_hint(xlsx_path) -> str:
    """Sucursal por nombre de archivo (p. ej. ``...desayunos puebla.xlsx``).

    Se usa solo cuando la hoja no declara sucursal propia; evita que un libro
    Puebla marque sus hojas al editar Teziutlán.
    """
    stem = os.path.splitext(os.path.basename(str(xlsx_path or "")))[0]
    hint = _variant_hint(stem)
    if hint:
        return hint
    if "puebla" in canonical_name(stem):
        return "Puebla"
    return ""


def _is_base_variant(name: str) -> bool:
    return canonical_name(name) in _BASE_VARIANTS


def _read_rows(ws, max_col: int = 20) -> list:
    rows = []
    for row in ws.iter_rows(min_row=1, max_col=max_col, values_only=True):
        cells = tuple(row)
        rows.append(cells + (None,) * (max_col - len(cells)))
    return rows


# --------------------------------------------------------------------------- #
# Detección de formato                                                        #
# --------------------------------------------------------------------------- #
def _detect_mvc_header(rows):
    for i, cells in enumerate(rows[:10]):
        norm = [canonical_name(c) for c in cells]
        if "producto" not in norm:
            continue
        prices = sum(1 for n in norm if "precio" in n)
        if "cantidad" in norm or prices >= 2:
            return i
    return None


def _looks_like_mvc(rows) -> bool:
    hits, seen = 0, 0
    for cells in rows[:20]:
        seen += 1
        if len(cells) < 10:
            continue
        if clean_text(cells[1]) and _as_price(cells[9]) is not None:
            hits += 1
    return hits >= 1 and hits * 3 >= max(1, seen)


def _detect_generic_header(rows):
    for i, cells in enumerate(rows[:10]):
        name_col = price_col = None
        for j, value in enumerate(cells):
            norm = canonical_name(value)
            if not norm:
                continue
            if name_col is None and any(k in norm for k in _NAME_HEADERS):
                name_col = j
            if price_col is None and any(k in norm for k in _PRICE_HEADERS):
                price_col = j
        if name_col is not None and price_col is not None and name_col != price_col:
            return i, name_col, price_col
    return None


def _infer_columns(rows):
    width = max((len(r) for r in rows), default=0)
    sample = rows[:40]
    text_score = [0] * width
    numeric_score = [0] * width
    for cells in sample:
        for j in range(width):
            value = cells[j] if j < len(cells) else None
            if isinstance(value, str):
                text = clean_text(value)
                if text and _as_price(value) is None:
                    text_score[j] += 1
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                if value >= 1:
                    numeric_score[j] += 1
    name_col = max(range(width), key=lambda j: (text_score[j], -j)) if width else None
    if name_col is None or text_score[name_col] <= 0:
        return None, None
    price_col = max(range(width), key=lambda j: (numeric_score[j], -j)) if width else None
    if price_col is not None and numeric_score[price_col] <= 0:
        price_col = None
    if price_col == name_col:
        price_col = None
    return name_col, price_col


# --------------------------------------------------------------------------- #
# Parseo de hojas                                                             #
# --------------------------------------------------------------------------- #
def _product(display_name, portion, section, price, row):
    return {
        "display_name": display_name,
        "canonical_name": canonical_name(display_name),
        "portion": portion,
        "section": section,
        "price": price,
        "row": row,
    }


def _parse_mvc(rows, start):
    products = []
    section = ""
    for idx in range(start, len(rows)):
        cells = rows[idx]
        kind, data = _classify(cells)
        if kind == "section":
            section = data or ""
            continue
        if kind != "product":
            continue
        name = clean_text(cells[1])
        if not name:
            continue
        products.append(_product(name, _clean_portion(cells[0]), section, data, idx + 1))
    return products


def _parse_mvp(rows, hdr_idx):
    price_cols = [j for j, _label in _mvp_price_columns(rows[hdr_idx])]
    products = []
    section = ""
    for idx in range(hdr_idx + 1, len(rows)):
        cells = rows[idx]
        fam = clean_text(cells[0])
        if fam:
            section = fam
        name = clean_text(cells[1])
        if not name or name.upper() == "PRODUCTO":
            continue
        price = None
        for j in price_cols:
            price = _as_price(cells[j]) if j < len(cells) else None
            if price is not None:
                break
        if price is None:
            continue
        products.append(_product(name, None, section, price, idx + 1))
    return products


def _parse_generic(rows):
    header = _detect_generic_header(rows)
    if header is not None:
        hdr_idx, name_col, price_col = header
        start = hdr_idx + 1
    else:
        name_col, price_col = _infer_columns(rows)
        start = 0
        if name_col is None:
            return []
    products = []
    for idx in range(start, len(rows)):
        cells = rows[idx]
        name = clean_text(cells[name_col]) if name_col < len(cells) else None
        if not name:
            continue
        price = _as_price(cells[price_col]) if price_col is not None and \
            price_col < len(cells) else None
        if price is None:
            price = next((p for p in (_as_price(c) for c in cells) if p is not None), None)
        if price is None:
            continue
        products.append(_product(name, None, "", price, idx + 1))
    return products


def _parse_sheet_rows(rows):
    hdr = _detect_mvp_header(rows)
    if hdr is not None:
        return "mvp", _parse_mvp(rows, hdr)
    mvc_hdr = _detect_mvc_header(rows)
    if mvc_hdr is not None:
        return "mvc", _parse_mvc(rows, mvc_hdr + 1)
    if _looks_like_mvc(rows):
        return "mvc", _parse_mvc(rows, 0)
    return "generic", _parse_generic(rows)


# --------------------------------------------------------------------------- #
# 1. Inspeccionar hojas                                                       #
# --------------------------------------------------------------------------- #
def inspect_excel_sheets(xlsx_path: str, brand_code: str = "",
                         active_variant: str = "") -> dict:
    """Describe cada hoja del Excel sin modificarlo."""
    try:
        wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - reporte al usuario, nunca raise
        return {"ok": False, "error": str(exc)}
    sheets = []
    file_hint = _file_variant_hint(xlsx_path)
    active_norm = canonical_name(active_variant)
    try:
        for title in wb.sheetnames:
            fmt, products = _parse_sheet_rows(_read_rows(wb[title]))
            sheet_hint = _variant_hint(title)
            hint = sheet_hint or file_hint
            if sheet_hint:
                selected = bool(products) and (
                    not active_norm or canonical_name(sheet_hint) == active_norm)
            elif hint:
                selected = bool(products) and (
                    not active_norm or canonical_name(hint) == active_norm)
            else:
                # Hoja base sin sucursal: solo vale si se edita la carta base.
                selected = bool(products) and (
                    not active_norm or _is_base_variant(active_variant))
            sheets.append({
                "sheet_name": title,
                "format": fmt,
                "suggested_menu_type": _menu_type(title),
                "variant_hint": sheet_hint,
                "file_variant_hint": file_hint,
                "selected_by_default": selected,
                "row_count": len(products),
                "sample_names": [p["display_name"] for p in products[:3]],
            })
    finally:
        wb.close()
    return {
        "ok": True,
        "file_path": str(xlsx_path),
        "file_name": os.path.basename(xlsx_path),
        "sheets": sheets,
    }


# --------------------------------------------------------------------------- #
# 2. Diferencia Excel contra catalogo                                         #
# --------------------------------------------------------------------------- #
def _catalog_rows(conn, brand_id, variant_id):
    rows = conn.execute(
        "SELECT p.id, p.menu_type, p.section, p.canonical_name, p.display_name,"
        " p.portion FROM products p"
        " WHERE p.brand_id=? AND p.is_active=1 AND EXISTS ("
        " SELECT 1 FROM product_prices pp WHERE pp.product_id=p.id"
        " AND pp.variant_id=? AND pp.active_in_variant=1) ORDER BY p.id",
        (brand_id, variant_id)).fetchall()
    return [dict(r) for r in rows]


def _price_map(conn, variant_id):
    out = {}
    rows = conn.execute(
        "SELECT product_id, current_price, final_price FROM product_prices"
        " WHERE variant_id=? AND active_in_variant=1"
        " ORDER BY CASE WHEN price_label='default' THEN 0 ELSE 1 END, id",
        (variant_id,)).fetchall()
    for r in rows:
        pid = r["product_id"]
        if pid in out:
            continue
        out[pid] = _to_float(r["current_price"] if r["current_price"] is not None
                             else r["final_price"])
    return out


def _template_rows(conn, brand_id, variant_id):
    rows = conn.execute(
        "SELECT id, name, menu_type, file_path FROM templates"
        " WHERE brand_id=? AND (variant_id=? OR variant_id IS NULL) ORDER BY id",
        (brand_id, variant_id)).fetchall()
    return [dict(r) for r in rows]


def _slot_pages(conn, template_ids):
    if not template_ids:
        return {}
    marks = ",".join("?" for _ in template_ids)
    rows = conn.execute(
        f"SELECT template_id, page_name FROM blueprint_slots"
        f" WHERE template_id IN ({marks})", tuple(template_ids)).fetchall()
    out = {}
    for r in rows:
        page = str(r["page_name"] or "")
        if not page:
            continue
        out.setdefault(r["template_id"], {}).setdefault(page, 0)
        out[r["template_id"]][page] += 1
    return out


def _available_pages(templates, slots):
    pages = []
    removable_pairs = []
    for template in templates:
        tid = template["id"]
        name = template["name"] or ""
        menu = template.get("menu_type") or ""
        path = template.get("file_path")
        counts = {}
        if path and os.path.exists(path):
            try:
                inspected = inspect_file(path)
                removables = list_removable_dishes(
                    inspected, template_id=tid, template_name=name)
            except Exception:  # noqa: BLE001 - plantilla ilegible no bloquea
                removables = []
            for rem in removables:
                page = str(rem.get("page") or "")
                mode = rem.get("mode") or "other"
                counts[(page, mode)] = counts.get((page, mode), 0) + 1
                removable_pairs.append((rem, menu))
        covered = {page for page, _mode in counts}
        for (page, mode), count in counts.items():
            pages.append({"template_id": tid, "template_name": name,
                          "menu_type": menu, "page_name": page,
                          "mode": mode, "dish_count": count})
        for page, count in slots.get(tid, {}).items():
            if page not in covered:
                pages.append({"template_id": tid, "template_name": name,
                              "menu_type": menu, "page_name": page,
                              "mode": "other", "dish_count": count})
    pages.sort(key=lambda p: (p["menu_type"], p["page_name"], p["mode"],
                              p["template_id"]))
    removable_pairs.sort(key=lambda pair: (
        pair[0].get("template_id") or 0, str(pair[0].get("page") or ""),
        str(pair[0].get("dish_name") or ""), pair[0].get("ordinal") or 0))
    return pages, removable_pairs


def _best_removable(product, pairs):
    best, best_score = None, 0.0
    for rem, tmenu in pairs:
        if tmenu and product["menu_type"] and tmenu != product["menu_type"]:
            continue
        dish = str(rem.get("dish_name") or "")
        if not dish:
            continue
        if canonical_name(dish) == product["canonical_name"]:
            score = 1.1
        else:
            score = _similarity(dish, product["canonical_name"])
        if score >= _SIM_THRESHOLD and score > best_score:
            best, best_score = rem, score
    return best


def _parse_selected(xlsx_path, selected, inspection):
    info = {s["sheet_name"]: s for s in inspection.get("sheets", [])}
    out = []
    wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        for sel in selected or []:
            title = sel.get("sheet_name")
            if not title or title not in wb.sheetnames:
                continue
            menu = sel.get("menu_type") or \
                info.get(title, {}).get("suggested_menu_type") or ""
            _fmt, products = _parse_sheet_rows(_read_rows(wb[title]))
            for product in products:
                out.append({
                    "row_id": f"{title}:{product['row']}",
                    "sheet_name": title,
                    "menu_type": menu,
                    "display_name": product["display_name"],
                    "canonical_name": product["canonical_name"],
                    "portion": product["portion"],
                    "section": product["section"],
                    "excel_price": _to_float(product["price"]),
                })
    finally:
        wb.close()
    return out


def _match_score(row, product):
    if row["canonical_name"] == product["canonical_name"]:
        return 1.1
    card_norm = normalize_name(row["display_name"])
    product_norm = normalize_name(product["canonical_name"])
    score = _similarity(row["display_name"], product["canonical_name"])
    for section in (row.get("section"), product.get("section")):
        score = max(score, section_prefix_score(
            card_norm, product_norm, normalize_name(section)))
    return score


def _candidate(row, product, score, method):
    other_channel = bool(row["menu_type"] and
                         row["menu_type"] != product["menu_type"])
    return {
        "row_id": row["row_id"],
        "product_id": product["id"],
        "score": score,
        "method": method,
        "row": row,
        "product": product,
        "matched_other_channel": other_channel,
        "other_channel": product["menu_type"] if other_channel else "",
    }


def _resolve_matches(candidates, used_rows, used_products,
                     auto_threshold, review_threshold=None):
    review_threshold = auto_threshold if review_threshold is None else review_threshold
    candidates = [c for c in candidates if c["score"] >= review_threshold]
    by_row, by_product = {}, {}
    for candidate in candidates:
        by_row.setdefault(candidate["row_id"], []).append(candidate)
        by_product.setdefault(candidate["product_id"], []).append(candidate)

    def top(group):
        best = max(c["score"] for c in group)
        return [c for c in group if abs(c["score"] - best) <= 1e-9]

    def clear(group):
        scores = sorted((c["score"] for c in group), reverse=True)
        return len(scores) == 1 or scores[0] - scores[1] + 1e-9 >= _MATCH_MARGIN

    ambiguous, review_products = {}, set()

    def flag(candidate):
        row_id, product_id = candidate["row_id"], candidate["product_id"]
        ambiguous.setdefault(row_id, {})[product_id] = candidate
        review_products.add(product_id)

    for group in by_row.values():
        best = top(group)
        if not clear(group) or any(c["product_id"] in used_products for c in best):
            for candidate in best:
                flag(candidate)
    for group in by_product.values():
        best = top(group)
        if not clear(group) or any(c["row_id"] in used_rows for c in best):
            for candidate in best:
                flag(candidate)
    for group in by_row.values():
        best = top(group)
        if any(c["product_id"] in review_products for c in best):
            for candidate in best:
                flag(candidate)

    row_best = {row_id: max(c["score"] for c in group)
                for row_id, group in by_row.items()}
    product_best = {product_id: max(c["score"] for c in group)
                    for product_id, group in by_product.items()}
    qualified = []
    for candidate in candidates:
        row_id, product_id = candidate["row_id"], candidate["product_id"]
        if abs(candidate["score"] - row_best[row_id]) > 1e-9 or \
                abs(candidate["score"] - product_best[product_id]) > 1e-9:
            continue
        if candidate["score"] < auto_threshold:
            continue
        if row_id in ambiguous or product_id in review_products:
            continue
        if row_id in used_rows or product_id in used_products:
            continue
        qualified.append(candidate)
    qualified.sort(key=lambda c: (-c["score"], c["row_id"], c["product_id"]))
    assignments = []
    for candidate in qualified:
        if candidate["row_id"] in used_rows or candidate["product_id"] in used_products:
            continue
        used_rows.add(candidate["row_id"])
        used_products.add(candidate["product_id"])
        assignments.append(candidate)
    return assignments, ambiguous, review_products


def diff_excel_vs_catalog(xlsx_path: str, db_path: str, brand_id: int,
                          variant_id: int,
                          selected_sheets: list | None = None) -> dict:
    """Cruza las hojas elegidas contra el catálogo activo de la variante."""
    db_uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(db_uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        brand = conn.execute("SELECT code FROM brands WHERE id=?",
                             (brand_id,)).fetchone()
        variant = conn.execute(
            "SELECT code, name FROM variants WHERE id=? AND brand_id=?",
            (variant_id, brand_id)).fetchone()
        if brand is None or variant is None:
            return {"ok": False,
                    "error": f"Marca o variante no encontrada: {brand_id}/{variant_id}"}
        english_variant = (
            "ingles" in canonical_name(variant["name"]) or
            "english" in canonical_name(variant["code"]))
        inspection = inspect_excel_sheets(
            xlsx_path,
            brand_code=brand["code"],
            active_variant=variant["name"])
        if not inspection.get("ok"):
            return {"ok": False, "error": inspection.get("error", "")}

        if selected_sheets is None:
            selected = [{"sheet_name": s["sheet_name"],
                         "menu_type": s["suggested_menu_type"]}
                        for s in inspection["sheets"] if s["selected_by_default"]]
        else:
            selected = list(selected_sheets)

        excel_rows = _parse_selected(xlsx_path, selected, inspection)
        catalog = _catalog_rows(conn, brand_id, variant_id)
        prices = _price_map(conn, variant_id)
        templates = _template_rows(conn, brand_id, variant_id)
        slots = _slot_pages(conn, [t["id"] for t in templates])
    finally:
        conn.close()

    available_pages, removable_pairs = _available_pages(templates, slots)

    matched_products, matched_rows = set(), set()
    assignments, ambiguous, review_products = [], {}, set()

    def resolve_stage(candidates, auto_threshold, review_threshold=None):
        found, stage_ambiguous, stage_review = _resolve_matches(
            candidates, matched_rows, matched_products,
            auto_threshold, review_threshold)
        assignments.extend(found)
        review_products.update(stage_review)
        for row_id, group in stage_ambiguous.items():
            ambiguous.setdefault(row_id, {}).update(group)

    direct = []
    for row in excel_rows:
        for product in catalog:
            if row["menu_type"] and product["menu_type"] != row["menu_type"]:
                continue
            score = _match_score(row, product)
            if score >= _SIM_THRESHOLD:
                direct.append(_candidate(row, product, score, "name"))
    resolve_stage(direct, _SIM_THRESHOLD)

    cross_channel = []
    for row in excel_rows:
        if not row["menu_type"] or row["row_id"] in ambiguous:
            continue
        for product in catalog:
            if product["menu_type"] == row["menu_type"] or \
                    product["id"] in review_products:
                continue
            score = _match_score(row, product)
            if score >= _SIM_THRESHOLD:
                cross_channel.append(_candidate(
                    row, product, score, "other_channel"))
    resolve_stage(cross_channel, _CROSS_CHANNEL_THRESHOLD, _SIM_THRESHOLD)

    if english_variant:
        bilingual = []
        for row in excel_rows:
            if row["row_id"] in ambiguous:
                continue
            for product in catalog:
                if row["menu_type"] and product["menu_type"] != row["menu_type"]:
                    continue
                if product["id"] in review_products:
                    continue
                score = bilingual_similarity(
                    row["display_name"], product["display_name"])
                if score >= _BILINGUAL_THRESHOLD:
                    bilingual.append(_candidate(row, product, score, "bilingual"))
        resolve_stage(bilingual, _BILINGUAL_THRESHOLD)

    matched = []
    for candidate in assignments:
        row, product = candidate["row"], candidate["product"]
        old_price = prices.get(product["id"])
        new_price = row["excel_price"]
        item = {
            "product_id": product["id"],
            "display_name": product["display_name"],
            "excel_name": row["display_name"],
            "menu_type": product["menu_type"],
            "current_price": old_price,
            "excel_price": new_price,
            "price_differs": (old_price is not None and new_price is not None
                              and abs(old_price - new_price) > 1e-9),
            "row_id": row["row_id"],
            "sheet_name": row["sheet_name"],
            "match_score": round(candidate["score"], 4),
            "match_method": candidate["method"],
        }
        if candidate["matched_other_channel"]:
            item["matched_other_channel"] = True
            item["other_channel"] = candidate["other_channel"]
        matched.append(item)
    matched.sort(key=lambda m: m["product_id"])

    covered = {row["menu_type"] for row in excel_rows if row["menu_type"]}
    to_remove = []
    for product in catalog:
        if product["menu_type"] not in covered:
            continue
        if product["id"] in matched_products or product["id"] in review_products:
            continue
        rem = _best_removable(product, removable_pairs)
        cur_price = prices.get(product["id"])
        # Ignorar etiquetas sueltas de fotografia sin precio ni platillo removible en el arte.
        if cur_price is None and rem is None:
            continue
        to_remove.append({
            "id": f"remove:{product['id']}",
            "product_id": product["id"],
            "display_name": product["display_name"],
            "portion": product["portion"] or "",
            "menu_type": product["menu_type"],
            "page_name": str(rem.get("page") or "") if rem else "",
            "template_id": rem.get("template_id") if rem else None,
            "template_name": rem.get("template_name") or "" if rem else "",
            "current_price": cur_price,
            "default_decision": "keep",
            "can_remove_in_art": rem is not None,
            "removal_payload": rem,
        })
    to_remove.sort(key=lambda c: (c["menu_type"], c["display_name"],
                                  c["product_id"]))

    to_add = []
    for row in excel_rows:
        if row["row_id"] in matched_rows or row["row_id"] in ambiguous:
            continue
        candidates = [p for p in available_pages
                      if not row["menu_type"] or p["menu_type"] == row["menu_type"]]
        mvc = [p for p in candidates if p["mode"] == "mvc_list"]
        chosen = (mvc or candidates or [None])[0]
        to_add.append({
            "id": f"add:{row['row_id']}",
            "excel_name": row["display_name"],
            "portion": row["portion"] or "",
            "section": row["section"] or "",
            "sheet_name": row["sheet_name"],
            "menu_type": row["menu_type"],
            "excel_price": row["excel_price"],
            "suggested_template_id": chosen["template_id"] if chosen else None,
            "suggested_page_name": chosen["page_name"] if chosen else "",
            "insert_mode": "mvc_list" if chosen and chosen["mode"] == "mvc_list"
                           else "catalog_only",
            "default_decision": "ignore",
        })
    to_add.sort(key=lambda c: (c["sheet_name"], c["id"]))

    ambiguous_matches = []
    for row in excel_rows:
        group = ambiguous.get(row["row_id"])
        if not group:
            continue
        if row["row_id"] in matched_rows and all(
                product_id in matched_products for product_id in group):
            continue
        options = sorted(group.values(), key=lambda c: (
            -c["score"], c["product_id"]))
        ambiguous_matches.append({
            "row_id": row["row_id"],
            "sheet_name": row["sheet_name"],
            "excel_name": row["display_name"],
            "menu_type": row["menu_type"],
            "reason": "ambiguous_match",
            "candidates": [{
                "product_id": c["product_id"],
                "display_name": c["product"]["display_name"],
                "menu_type": c["product"]["menu_type"],
                "score": round(c["score"], 4),
                "match_method": c["method"],
                "matched_other_channel": c["matched_other_channel"],
                "other_channel": c["other_channel"],
            } for c in options],
        })
    ambiguous_matches.sort(key=lambda item: (item["sheet_name"], item["row_id"]))

    return {
        "ok": True,
        "file_path": str(xlsx_path),
        "file_name": os.path.basename(xlsx_path),
        "sheets": inspection["sheets"],
        "available_pages": available_pages,
        "to_remove_candidates": to_remove,
        "to_add_candidates": to_add,
        "matched": matched,
        "ambiguous_matches": ambiguous_matches,
        "summary": {
            "excel_count": len(excel_rows),
            "catalog_count": len(catalog),
            "to_remove_count": len(to_remove),
            "to_add_count": len(to_add),
            "matched_count": len(matched),
            "price_diffs_count": sum(1 for m in matched if m["price_differs"]),
        },
    }


# --------------------------------------------------------------------------- #
# 3. Planear altas dentro del arte                                            #
# --------------------------------------------------------------------------- #
def _format_title(addition):
    name = str(addition.get("dish_name") or "").strip()
    portion = str(addition.get("portion") or "").strip()
    if portion:
        if portion.startswith("(") and portion.endswith(")"):
            portion = portion[1:-1].strip()
        if portion:
            name = f"{name} ({portion})"
    return name


def _spacer_count(price_raw: str, has_description: bool) -> int:
    lines = price_raw.replace("\r\n", "\r").split("\r")
    nonempty = [i for i, line in enumerate(lines) if line.strip()]
    gaps = [b - a - 1 for a, b in zip(nonempty, nonempty[1:])]
    if gaps:
        return max(0, min(3, gaps[0]))
    return 1 if has_description else 0


def _best_list_layer(active, page):
    active_layers = [layer for _fb, layer in active]
    best = None
    for fallback, layer in active:
        if page and _page_name(layer) != page:
            continue
        raw = _raw_text(layer)
        if not raw or is_pure_price_column(raw):
            continue
        blocks = _dish_blocks(raw)
        if not blocks:
            continue
        price_layer = _find_price_column(active_layers, _page_name(layer), layer)
        if price_layer is None:
            continue
        key = (len(blocks), -_layer_index(layer, fallback))
        if best is None or key > best[0]:
            best = (key, layer, price_layer)
    if best is None:
        return None, None
    return best[1], best[2]


def plan_dish_additions(inspect_result: dict, additions: list) -> dict:
    """Convierte altas en reemplazos de texto exactos (sin tocar capas ocultas)."""
    active = _active_text_layers(inspect_result or {})
    groups = {}
    catalog_only = []
    for addition in additions or []:
        if not isinstance(addition, dict):
            continue
        dish = str(addition.get("dish_name") or "").strip()
        if not dish:
            catalog_only.append(dict(addition, reason="empty_dish_name"))
            continue
        page = str(addition.get("page_name") or addition.get("page") or "")
        layer, price_layer = _best_list_layer(active, page)
        if layer is None:
            catalog_only.append(dict(addition, reason="no_mvc_list_layer"))
            continue
        key = (_layer_index(layer, -1), _layer_index(price_layer, -1))
        groups.setdefault(key, {"dish": layer, "price": price_layer,
                               "items": []})
        groups[key]["items"].append(addition)

    text_replacements = []
    planned = 0
    for (dish_idx, price_idx), group in groups.items():
        dish_layer, price_layer = group["dish"], group["price"]
        items = group["items"]
        raw = _raw_text(dish_layer)
        pos = len(raw.rstrip("\r")) - 1
        if pos < 0:
            catalog_only.extend(dict(a, reason="empty_dish_layer") for a in items)
            continue
        old = raw[pos:pos + 1]
        blocks = []
        for addition in items:
            block = "\r" + _format_title(addition)
            description = str(addition.get("description") or "").strip()
            if description:
                block += "\r" + description
            blocks.append(block)
        text_replacements.append({
            "id": f"dish_addition:{dish_idx}:{price_idx}",
            "kind": "dish_addition",
            "template_id": items[0].get("template_id"),
            "layer_index": dish_idx,
            "layer_path": dish_layer.get("path") or "",
            "start": pos,
            "end": pos + 1,
            "old": old,
            "new": old + "".join(blocks),
        })
        planned += len(items)

        priced = [(a, _price_text(a.get("price"))) for a in items]
        priced = [(a, text) for a, text in priced if text is not None]
        if not priced:
            continue
        price_raw = _raw_text(price_layer)
        price_pos = len(price_raw.rstrip("\r")) - 1
        if price_pos < 0:
            continue
        has_description = any(str(a.get("description") or "").strip()
                              for a, _text in priced)
        spacers = _spacer_count(price_raw, has_description)
        price_old = price_raw[price_pos:price_pos + 1]
        appended = "".join("\r" * (1 + spacers) + f"${text}"
                           for _a, text in priced)
        text_replacements.append({
            "id": f"dish_addition_price:{dish_idx}:{price_idx}",
            "kind": "dish_addition",
            "template_id": items[0].get("template_id"),
            "layer_index": price_idx,
            "layer_path": price_layer.get("path") or "",
            "start": price_pos,
            "end": price_pos + 1,
            "old": price_old,
            "new": price_old + appended,
        })

    return {
        "ok": True,
        "text_replacements": text_replacements,
        "catalog_only": catalog_only,
        "summary": {"planned_in_art": planned,
                    "catalog_only_count": len(catalog_only)},
    }


# --------------------------------------------------------------------------- #
# 4. Aplicar decisiones                                                       #
# --------------------------------------------------------------------------- #
def _apply_removals(conn, brand_id, removals):
    removed = 0
    dish_removals = []
    for removal in removals or []:
        if not isinstance(removal, dict):
            continue
        product_id = removal.get("product_id")
        row = conn.execute("SELECT id FROM products WHERE id=? AND brand_id=?",
                           (product_id, brand_id)).fetchone()
        if row is None:
            continue
        conn.execute("UPDATE products SET is_active=0, updated_at=? WHERE id=?",
                     (_now(), product_id))
        removed += 1
        payload = removal.get("removal_payload")
        if isinstance(payload, dict):
            dish_removals.append(payload)
    return removed, dish_removals


def _apply_additions(conn, brand_id, variant_id, additions):
    inserted = []
    for addition in additions or []:
        if not isinstance(addition, dict):
            continue
        name = clean_text(addition.get("excel_name"))
        if not name:
            continue
        canonical = canonical_name(name)
        menu_type = str(addition.get("menu_type") or "")
        exists = conn.execute(
            "SELECT id FROM products WHERE brand_id=? AND canonical_name=?"
            " AND is_active=1", (brand_id, canonical)).fetchone()
        if exists is not None:
            continue
        page_name = str(addition.get("page_name") or "")
        now = _now()
        cur = conn.execute(
            "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
            " display_name, portion, notes, is_active, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,1,?,?)",
            (brand_id, menu_type, page_name, canonical, name,
             clean_text(addition.get("portion")), None, now, now))
        product_id = cur.lastrowid
        price = _price_text(addition.get("price"))
        conn.execute(
            "INSERT INTO product_prices (product_id, variant_id, price_label,"
            " current_price, raw_excel_price, final_price, active_in_variant,"
            " updated_at) VALUES (?,?,'default',?,?,?,1,?)",
            (product_id, variant_id, price, price, price, now))
        inserted.append(addition)
    return inserted


def _apply_price_updates(conn, brand_id, variant_id, updates):
    applied = []
    for update in updates or []:
        if not isinstance(update, dict):
            continue
        product_id = update.get("product_id")
        new_price = _price_text(update.get("new_price"))
        if product_id is None or new_price is None:
            continue
        product = conn.execute("SELECT id FROM products WHERE id=? AND brand_id=?",
                               (product_id, brand_id)).fetchone()
        if product is None:
            continue
        price_row = conn.execute(
            "SELECT id, final_price FROM product_prices WHERE product_id=?"
            " AND variant_id=? AND price_label='default'",
            (product_id, variant_id)).fetchone()
        if price_row is None:
            continue
        old_price = price_row["final_price"]
        conn.execute("UPDATE product_prices SET final_price=?, updated_at=?"
                     " WHERE id=?", (new_price, _now(), price_row["id"]))
        applied.append((price_row["id"], old_price, new_price))
    if not applied:
        return 0
    now = _now()
    cur = conn.execute(
        "INSERT INTO change_batches (source_type, description, metadata_json,"
        " created_at) VALUES ('excel_sync','Excel sync price updates',?,?)",
        (json.dumps({"variant_id": variant_id, "count": len(applied)},
                    sort_keys=True), now))
    batch_id = cur.lastrowid
    for price_id, old_price, new_price in applied:
        conn.execute(
            "INSERT INTO price_history (batch_id, product_price_id, old_price,"
            " new_price, old_raw_price, new_raw_price, change_type,"
            " before_state, after_state, product_created, created_at)"
            " VALUES (?,?,?,?,?,?,'excel_sync',?,?,0,?)",
            (batch_id, price_id, old_price, new_price, old_price, new_price,
             json.dumps({"final_price": old_price}, sort_keys=True),
             json.dumps({"final_price": new_price}, sort_keys=True), now))
    return len(applied)


def _plan_additions_in_art(conn, additions):
    text_fixes = []
    planned_in_art = 0
    catalog_only = 0
    by_template = {}
    for addition in additions:
        tid = addition.get("template_id")
        if tid is None:
            catalog_only += 1
            continue
        by_template.setdefault(int(tid), []).append(addition)
    for tid in sorted(by_template):
        template = conn.execute("SELECT name, file_path FROM templates WHERE id=?",
                                (tid,)).fetchone()
        path = template["file_path"] if template else None
        if not path or not os.path.exists(path):
            catalog_only += len(by_template[tid])
            continue
        plan_additions = [{
            "template_id": tid,
            "page_name": str(a.get("page_name") or ""),
            "dish_name": str(a.get("excel_name") or ""),
            "portion": str(a.get("portion") or ""),
            "description": str(a.get("description") or ""),
            "price": a.get("price"),
        } for a in by_template[tid]]
        try:
            inspected = inspect_file(path)
            plan = plan_dish_additions(inspected, plan_additions)
        except Exception:  # noqa: BLE001 - plantilla ilegible no bloquea
            catalog_only += len(by_template[tid])
            continue
        planned_in_art += plan["summary"]["planned_in_art"]
        catalog_only += plan["summary"]["catalog_only_count"]
        for fix in plan["text_replacements"]:
            fix["template_id"] = tid
            fix["id"] = f"{tid}:{fix['id']}"
            fix["kind"] = "dish_addition"
            text_fixes.append(fix)
    return text_fixes, planned_in_art, catalog_only


def apply_excel_sync_decisions(db_path: str, brand_id: int, variant_id: int,
                               decisions: dict) -> dict:
    """Aplica quitar/agregar/precio en una sola transacción y planea el arte."""
    decisions = decisions or {}
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        removed, dish_removals = _apply_removals(
            conn, brand_id, decisions.get("removals"))
        inserted = _apply_additions(
            conn, brand_id, variant_id, decisions.get("additions"))
        prices_updated = _apply_price_updates(
            conn, brand_id, variant_id, decisions.get("price_updates"))
        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001 - se reporta, nunca se deja a medias
        try:
            conn.execute("ROLLBACK")
        except Exception:  # noqa: BLE001
            pass
        conn.close()
        return {"ok": False, "error": str(exc)}

    try:
        text_fixes, added_in_art, added_catalog_only = _plan_additions_in_art(
            conn, inserted)
    finally:
        conn.close()
    return {
        "ok": True,
        "summary": {
            "removed": removed,
            "added": len(inserted),
            "added_in_art": added_in_art,
            "added_catalog_only": added_catalog_only,
            "prices_updated": prices_updated,
        },
        "dish_removals": dish_removals,
        "text_fixes": text_fixes,
    }
