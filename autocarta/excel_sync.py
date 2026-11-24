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

from openpyxl import load_workbook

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
    try:
        for title in wb.sheetnames:
            fmt, products = _parse_sheet_rows(_read_rows(wb[title]))
            hint = _variant_hint(title)
            selected = bool(products) and (
                not hint or (bool(active_variant) and
                             hint.casefold() == active_variant.casefold()))
            sheets.append({
                "sheet_name": title,
                "format": fmt,
                "suggested_menu_type": _menu_type(title),
                "variant_hint": hint,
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
def _catalog_rows(conn, brand_id):
    rows = conn.execute(
        "SELECT id, menu_type, section, canonical_name, display_name, portion"
        " FROM products WHERE brand_id=? AND is_active=1 ORDER BY id",
        (brand_id,)).fetchall()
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


def _template_rows(conn, brand_id):
    rows = conn.execute(
        "SELECT id, name, menu_type, file_path FROM templates"
        " WHERE brand_id=? ORDER BY id", (brand_id,)).fetchall()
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


def diff_excel_vs_catalog(xlsx_path: str, db_path: str, brand_id: int,
                          variant_id: int,
                          selected_sheets: list | None = None) -> dict:
    """Cruza las hojas elegidas contra el catálogo activo de la variante."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        brand = conn.execute("SELECT code FROM brands WHERE id=?",
                             (brand_id,)).fetchone()
        variant = conn.execute("SELECT name FROM variants WHERE id=?",
                               (variant_id,)).fetchone()
        inspection = inspect_excel_sheets(
            xlsx_path,
            brand_code=brand["code"] if brand else "",
            active_variant=variant["name"] if variant else "")
        if not inspection.get("ok"):
            return {"ok": False, "error": inspection.get("error", "")}

        if selected_sheets is None:
            selected = [{"sheet_name": s["sheet_name"],
                         "menu_type": s["suggested_menu_type"]}
                        for s in inspection["sheets"] if s["selected_by_default"]]
        else:
            selected = list(selected_sheets)

        excel_rows = _parse_selected(xlsx_path, selected, inspection)
        catalog = _catalog_rows(conn, brand_id)
        prices = _price_map(conn, variant_id)
        templates = _template_rows(conn, brand_id)
        slots = _slot_pages(conn, [t["id"] for t in templates])
    finally:
        conn.close()

    available_pages, removable_pairs = _available_pages(templates, slots)

    matched_products, matched_rows = set(), set()
    matched = []
    for row in excel_rows:
        best, best_score = None, 0.0
        for product in catalog:
            if row["menu_type"] and product["menu_type"] != row["menu_type"]:
                continue
            if product["id"] in matched_products:
                continue
            if row["canonical_name"] == product["canonical_name"]:
                score = 1.1
            else:
                score = _similarity(row["display_name"], product["canonical_name"])
            if score < _SIM_THRESHOLD:
                continue
            if score > best_score:
                best, best_score = product, score
        if best is None:
            continue
        matched_products.add(best["id"])
        matched_rows.add(row["row_id"])
        old_price = prices.get(best["id"])
        new_price = row["excel_price"]
        matched.append({
            "product_id": best["id"],
            "display_name": best["display_name"],
            "excel_name": row["display_name"],
            "menu_type": best["menu_type"],
            "current_price": old_price,
            "excel_price": new_price,
            "price_differs": (old_price is not None and new_price is not None
                              and abs(old_price - new_price) > 1e-9),
        })
    matched.sort(key=lambda m: m["product_id"])

    covered = {row["menu_type"] for row in excel_rows if row["menu_type"]}
    to_remove = []
    for product in catalog:
        if product["menu_type"] not in covered:
            continue
        if product["id"] in matched_products:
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
        if row["row_id"] in matched_rows:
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

    return {
        "ok": True,
        "file_path": str(xlsx_path),
        "file_name": os.path.basename(xlsx_path),
        "sheets": inspection["sheets"],
        "available_pages": available_pages,
        "to_remove_candidates": to_remove,
        "to_add_candidates": to_add,
        "matched": matched,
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
