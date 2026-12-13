"""Importador determinista de Excel de precios (``openpyxl``, solo lectura).

Maneja las suciedades reales del Excel del chef: encabezados repetidos, títulos
de sección sin precio, filas de totales/promedios, espacios no separables
(``\\xa0``), mayúsculas mezcladas, porciones ``'igual'`` y productos nuevos sin
precio anterior. Nunca modifica el archivo Excel.
"""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal

from openpyxl import load_workbook

from ..db.repository import CatalogRepository
from ..pricing import DEFAULT_RULE, round_price

# Columnas (índice 0 en la tupla values_only): A=0 porción, B=1 nombre,
# C=2 precio actual, D=3 %costo, E=4 $costo, F=5 %util, G=6 $util,
# H=7 incremento%, I=8 $incremento, J=9 precio final, K=10 notas.
_COL_PORTION, _COL_NAME, _COL_CURRENT, _COL_COSTPCT, _COL_COSTAMT = 0, 1, 2, 3, 4
_COL_INCPCT, _COL_FINAL, _COL_NOTES = 7, 9, 10

DEFAULT_SHEET_MAP = {
    "desayunos": ("Puebla", "desayunos"),
    "comidas": ("Puebla", "comidas"),
    "bebidas": ("Puebla", "bebidas"),
    "teziu desayunos": ("Teziutlán", "desayunos"),
    "teziu comidas": ("Teziutlán", "comidas"),
    "bebidas teziu": ("Teziutlán", "bebidas"),
}

BRAND_DEFAULTS = {
    "MVC": {"name": "Mi Viejo Café", "variants": ["Puebla", "Teziutlán"],
            "default_variant": "Puebla"},
    "MVP": {"name": "Mi Viejo Pueblito", "variants": ["U.G.", "U.P.", "Inglés", "Zacatlán"],
            "default_variant": "U.G."},
}

_MENU_TYPES = ("desayunos", "comidas", "bebidas")
_TOTAL_LABELS = {"DESAYUNO", "COMIDA", "BEBIDA", "TOTAL GLOBAL", "TOTAL"}
_HDR_KEYWORDS = ("precio", "producto", "costo", "cantidad", "incremento", "utilidad")

# Hojas de carta con nombres que no son "comidas"/"bebidas" pero sí son menú.
# Se comparan como palabra completa sobre ``canonical_name`` (sin acentos).
_MENU_KEYWORDS = {
    "comidas": ("postres", "postre", "cenas", "cena", "entradas", "entrada",
                "fuertes", "platos", "platillos", "infantil", "kids", "ninos",
                "alimentos", "almuerzos", "comida", "menu", "carta",
                "especialidades", "snacks", "botanas", "ensaladas", "sopas",
                "tacos", "cortes", "mariscos", "pizzas", "pastas"),
    "bebidas": ("vinos", "vino", "cocteleria", "cocteles", "bar", "tragos",
                "licores", "cervezas", "destilados", "cafe", "cafeteria",
                "jugos", "refrescos", "mixologia"),
}
# Pestañas de apoyo que nunca son una carta (ni siquiera en un Excel de 1 hoja).
_NON_MENU_SHEETS = {"resumen", "notas", "portada", "instrucciones", "config",
                    "configuracion", "indice", "contenido"}


# ---------------------------------------------------------------------- #
# Normalización de texto                                                  #
# ---------------------------------------------------------------------- #
def clean_text(value):
    """Colapsa espacios (incluido ``\\xa0``) y recorta; ``None`` si vacío."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    value = value.replace("\xa0", " ")
    value = " ".join(value.split())
    return value or None


def canonical_name(value) -> str:
    """Nombre normalizado sin acentos, en minúsculas y espacios colapsados."""
    text = clean_text(value) or ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(text.lower().split())


_STR_PRICE_RE = re.compile(
    # BH-001: el dedo repite el signo ("$$165.00", "$ $165"); se acepta 1+ signos
    # con espacios entre ellos, sin abrir la puerta a basura ("abc" sigue fuera).
    r"^(?:(?:IND[ \t]+)?(?:(?:\+[ \t]*)?(?:(?:MXN|USD|M\.?N\.?)[ \t]*)?[$€](?:[ \t]*[$€])*|(?:MXN|USD|M\.?N\.?)[ \t]+)[ \t]*)?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{1,3}(?:\.\d{3})+,\d+|\d+(?:[.,]\d{1,2})?|\d{1,3}(?:\.\d{3})+|\d+\.\d+)"
    r"(?:[ \t]*(?:[$€]|MXN|USD|M\.?N\.?|IND\b))?$",
    re.IGNORECASE,
)


def _as_price(value):
    """Precio real: numérico y >= 1 (excluye promedios/porcentajes < 1 y 0)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            d = Decimal(str(value))
        except Exception:
            return None
        if not d.is_finite():
            return None
    elif isinstance(value, str):
        cleaned = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", value.replace("\xa0", " ")).strip()
        if not cleaned:
            return None
        m = _STR_PRICE_RE.fullmatch(cleaned)
        if not m:
            return None
        num = m.group("num")
        if "," not in num and re.fullmatch(r"\d{1,3}(?:\.\d{3})+", num):
            # Caso C: "$1.250" es 1250 (punto de miles), no 1.25. Solo aplica
            # con grupos de exactamente 3 dígitos y sin coma decimal; "1.25",
            # "$0.99" y "99.00" siguen siendo decimales.
            num = num.replace(".", "")
        if "," in num and "." in num:
            if num.rfind(".") < num.rfind(","):
                num = num.replace(".", "").replace(",", ".")  # europeo: 1.250,00
            else:
                num = num.replace(",", "")                    # miles US: 1,250.00
        elif "," in num:
            # Coma decimal europea (250,00 / 99,5) si hay 1-2 dígitos tras la única coma;
            # si no, separador de miles US (1,250 / 1,250,000).
            if num.count(",") == 1 and len(num.rsplit(",", 1)[1]) in (1, 2):
                num = num.replace(",", ".")
            else:
                num = num.replace(",", "")
        try:
            d = Decimal(num)
        except Exception:
            return None
    else:
        return None
    return d if d >= 1 else None


def _as_num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    return None


def _clean_portion(value):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    text = clean_text(value)
    if text is None:
        return None
    return "igual" if text.lower() == "igual" else text


def _is_header_string(value) -> bool:
    return isinstance(value, str) and any(k in value.lower() for k in _HDR_KEYWORDS)


def _classify(cells):
    """Devuelve ``(kind, data)``: product/section/header/summary/empty/invalid_price."""
    name = clean_text(cells[_COL_NAME])
    c_price = _as_price(cells[_COL_CURRENT])
    j_price = _as_price(cells[_COL_FINAL])
    name_up = (name or "").upper()

    if not name:
        if _is_header_string(cells[_COL_PORTION]) or any(
                _is_header_string(cells[i]) for i in range(2, 10)):
            return "header", None
        if any(isinstance(cells[i], (int, float)) and not isinstance(cells[i], bool)
               for i in range(len(cells))):
            return "summary", None
        return "empty", None

    if name_up == "PRODUCTO":
        return "header", None
    if "LISTA DE PRECIOS" in name_up or "PRECIOS CARTA" in name_up:
        return "header", None
    if name_up in _TOTAL_LABELS:
        return "summary", None
    if c_price is None and j_price is None:
        # Nombre sin precio real: título de sección (actualiza contexto).
        if clean_text(cells[_COL_PORTION]) and _is_header_string(cells[_COL_CURRENT]):
            return "invalid_price", name
        return "section", name

    raw = j_price if j_price is not None else c_price
    return "product", raw


# ---------------------------------------------------------------------- #
# Mapeo de hojas                                                          #
# ---------------------------------------------------------------------- #
def _norm_sheet(name: str) -> str:
    return canonical_name(name)


def _heuristic_sheet(name: str, brand_code: str):
    norm = _norm_sheet(name)
    default_variant = BRAND_DEFAULTS.get(brand_code, {}).get("default_variant", "Puebla")
    if "teziu" in norm:
        variant = "Teziutlán"
    elif "u.g" in norm or norm.startswith("ug"):
        variant = "U.G."
    elif "u.p" in norm or norm.startswith("up"):
        variant = "U.P."
    elif "ingles" in norm:
        variant = "Inglés"
    elif "zacatlan" in norm:
        variant = "Zacatlán"
    else:
        variant = default_variant
    if "desayuno" in norm:
        menu = "desayunos"
    elif "comida" in norm:
        menu = "comidas"
    elif "bebida" in norm:
        menu = "bebidas"
    else:
        menu = None
        for menu_type, words in _MENU_KEYWORDS.items():
            if any(re.search(r"\b" + w + r"\b", norm) for w in words):
                menu = menu_type
                break
        if menu is None:
            return None
    return variant, menu


def resolve_sheet(title: str, brand_code: str, sheet_map=None):
    key = title.strip()
    merged = dict(DEFAULT_SHEET_MAP)
    if sheet_map:
        merged.update(sheet_map)
    if key in merged:
        return merged[key]
    norm = _norm_sheet(key)
    if norm in merged:
        return merged[norm]
    return _heuristic_sheet(key, brand_code)


# ---------------------------------------------------------------------- #
# Formato MVP (FAMILIA | PRODUCTO | PRECIO S/PQ | PRECIO C/PQ)              #
# ---------------------------------------------------------------------- #
def _detect_mvp_header(rows):
    """Indice de la fila-encabezado MVP (``FAMILIA``/``PRODUCTO``/``PRECIO...``).

    El Excel MVC usa ``cantidad``/``precio actual``/``precio final`` en otras
    columnas, por lo que esta deteccion nunca dispara sobre el.
    """
    for i, cells in enumerate(rows[:20]):
        if canonical_name(cells[0]) == "familia" and \
                canonical_name(cells[1]) == "producto" and \
                any("precio" in canonical_name(c) for c in cells[2:8] if c):
            return i
    return None


def _mvp_price_columns(header_cells):
    """Columnas de precio con su etiqueta: S/PQ -> default, C/PQ -> paquete."""
    cols = []
    for j in range(2, 14):
        h = canonical_name(header_cells[j])
        if not h or "precio" not in h:
            continue
        if re.search(r"c\s*/\s*pq|con paquete", h):
            label = "paquete"
        elif re.search(r"s\s*/\s*pq|sin paquete", h):
            label = "default"
        else:
            label = h.replace("precio", "").strip() or "default"
        cols.append((j, label))
    return cols


# ---------------------------------------------------------------------- #
# Formato simple de 2 columnas (A = PRODUCTO, B = PRECIO)                  #
# ---------------------------------------------------------------------- #
_SIMPLE_NAME_HEADERS = {
    "producto", "productos", "platillo", "platillos", "nombre", "nombres",
    "descripcion", "concepto", "articulo", "menu",
}


def _detect_simple_header(rows):
    """Indice de la fila-encabezado ``PRODUCTO | PRECIO`` (2 columnas sin cantidad).

    El Excel MVC trae ``cantidad | producto | precio...`` y el MVP
    ``familia | producto | precio...``: esta deteccion no dispara sobre ellos.
    """
    for i, cells in enumerate(rows[:20]):
        if canonical_name(cells[0]) in _SIMPLE_NAME_HEADERS and \
                "precio" in canonical_name(cells[1]):
            return i
    return None


def _looks_like_simple_sheet(rows) -> bool:
    """Sin encabezado reconocible: ``texto | precio`` en la mayoria de las filas."""
    data = [c for c in rows if clean_text(c[0]) or clean_text(c[1])]
    if len(data) < 2:
        return False
    hits = 0
    for cells in data:
        name = clean_text(cells[0])
        if (name and any(ch.isalpha() for ch in name)
                and _as_price(cells[1]) is not None
                and _as_price(cells[2]) is None):
            hits += 1
    return hits >= max(2, int(len(data) * 0.6))


def _parse_simple_rows(rows, start_row, sheet_key, variant, menu_type, products,
                       skipped, is_formula=None):
    """Parsea hojas de 2 columnas: A = nombre del producto, B = precio."""
    count = 0
    for row_idx in range(start_row):
        cells = rows[row_idx]
        skipped.append({"sheet": sheet_key, "row": row_idx + 1,
                        "reason": "header" if clean_text(cells[0]) else "empty",
                        "detail": clean_text(cells[0]) or ""})
    for row_idx in range(start_row, len(rows)):
        cells = rows[row_idx]
        rn = row_idx + 1
        name = clean_text(cells[0])
        price = _as_price(cells[1])
        if not name:
            if price is not None:
                skipped.append({"sheet": sheet_key, "row": rn,
                                "reason": "summary", "detail": str(price)})
            continue
        if name.upper() in _TOTAL_LABELS:
            skipped.append({"sheet": sheet_key, "row": rn,
                            "reason": "summary", "detail": name})
            continue
        if (canonical_name(name) in _SIMPLE_NAME_HEADERS or _is_header_string(name)
                or "precio" in canonical_name(cells[1])):
            skipped.append({"sheet": sheet_key, "row": rn,
                            "reason": "header", "detail": name})
            continue
        if price is None:
            if cells[1] is None and is_formula is not None and is_formula(rn, 1):
                reason = "formula_sin_valor"
            else:
                reason = "invalid_price"
            skipped.append({"sheet": sheet_key, "row": rn,
                            "reason": reason, "detail": name})
            continue
        products.append({
            "sheet": sheet_key, "row": rn, "variant": variant,
            "menu_type": menu_type, "section": "",
            "display_name": name, "canonical_name": canonical_name(name),
            "portion": None, "notes": None,
            "current_price": None, "raw_excel_price": price,
            "cost_amount": None, "cost_pct": None, "increment_pct": None,
            "price_label": "default",
        })
        count += 1
    return count


def _variant_explicit(title: str) -> bool:
    norm = _norm_sheet(title)
    return any(m in norm for m in ("teziu", "u.g", "u.p", "ingles", "zacatlan")) or \
        norm.startswith(("ug", "up"))


def _filename_city_hint(excel_path) -> str | None:
    """Ciudad declarada en el nombre del archivo (puebla / zacatlán)."""
    base = os.path.basename(str(excel_path or "")).lower()
    has_puebla = "puebla" in base
    has_zacatlan = "zacatl" in base
    if has_puebla and not has_zacatlan:
        return "puebla"
    if has_zacatlan and not has_puebla:
        return "zacatlan"
    return None


def _parse_mvp_rows(rows, hdr_idx, sheet_key, variant, menu_type, brand_code,
                    products, skipped, is_formula=None, city_hint=None):
    """Parsea hojas MVP: seccion en FAMILIA, precios multiples por columna.

    Sin marcador de variante en el nombre de la hoja, la lista de precios es
    de marca y se replica en todas las variantes de la marca (U.G., U.P.,
    Ingles, Zacatlan) para que cualquier carta MVP encuentre sus precios.
    """
    price_cols = _mvp_price_columns(rows[hdr_idx])
    defaults = BRAND_DEFAULTS.get(brand_code, {})
    if not _variant_explicit(sheet_key) and \
            variant == defaults.get("default_variant") and \
            len(defaults.get("variants", [])) > 1:
        variants = list(defaults["variants"])
        # El nombre del archivo manda sobre el fan-out: un Excel de Puebla no
        # puede pisar Zacatlán (ni al revés) solo porque la hoja no lo diga.
        if city_hint == "puebla":
            picked = [v for v in variants if "puebla" in _norm_sheet(v)]
            if not picked:
                picked = [v for v in variants
                          if "zacat" not in _norm_sheet(v)
                          and "teziu" not in _norm_sheet(v)]
            variants = picked
        elif city_hint == "zacatlan":
            variants = [v for v in variants if "zacat" in _norm_sheet(v)]
        variants = variants or [variant]
    else:
        variants = [variant]
    for row_idx in range(hdr_idx):
        cells = rows[row_idx]
        skipped.append({"sheet": sheet_key, "row": row_idx + 1,
                        "reason": "header" if clean_text(cells[0]) else "empty",
                        "detail": clean_text(cells[0]) or ""})
    section = ""
    count = 0
    for row_idx in range(hdr_idx + 1, len(rows)):
        cells = rows[row_idx]
        rn = row_idx + 1
        fam = clean_text(cells[0])
        name = clean_text(cells[1])
        if fam:
            section = fam
        if not name:
            skipped.append({"sheet": sheet_key, "row": rn, "reason": "empty",
                            "detail": fam or ""})
            continue
        if name.upper() == "PRODUCTO" or _is_header_string(name):
            skipped.append({"sheet": sheet_key, "row": rn, "reason": "header",
                            "detail": name})
            continue
        prices = [(label, _as_price(cells[j])) for j, label in price_cols]
        prices = [(label, p) for label, p in prices if p is not None]
        if not prices:
            if is_formula is not None and any(
                    cells[j] is None and is_formula(rn, j) for j, _ in price_cols):
                skipped.append({"sheet": sheet_key, "row": rn,
                                "reason": "formula_sin_valor", "detail": name})
                continue
            skipped.append({"sheet": sheet_key, "row": rn,
                            "reason": "invalid_price", "detail": name})
            continue
        for v in variants:
            for label, p in prices:
                products.append({
                    "sheet": sheet_key, "row": rn, "variant": v,
                    "menu_type": menu_type, "section": section,
                    "display_name": name, "canonical_name": canonical_name(name),
                    "portion": None, "notes": None,
                    "current_price": None, "raw_excel_price": p,
                    "cost_amount": None, "cost_pct": None, "increment_pct": None,
                    "price_label": label,
                })
                count += 1
    return count


# ---------------------------------------------------------------------- #
# Parseo                                                                  #
# ---------------------------------------------------------------------- #
def _sheet_has_content(ws) -> bool:
    """¿La hoja trae al menos una celda con algo? (recorrido en streaming)."""
    return any(c is not None and str(c).strip()
               for row in ws.iter_rows(values_only=True) for c in row)


def parse_workbook(xlsx_path, brand_code="MVC", sheet_map=None):
    """Lee el Excel (solo lectura) y devuelve ``(products, skipped, sheet_counts)``."""
    wb = load_workbook(xlsx_path, data_only=True, read_only=True)
    products, skipped, sheet_counts = [], [], {}
    city_hint = _filename_city_hint(xlsx_path)
    probe = {"wb": None, "rows": {}}
    nonempty_titles = None  # se calcula solo si alguna hoja no se puede mapear

    def is_formula(sheet_title, row, col):
        """Celda con formula? Lectura diferida del workbook sin ``data_only``.

        Con ``data_only=True`` una formula que Excel nunca calculo llega como
        ``None``; sin esta comprobacion el platillo desaparecia en silencio.
        """
        if sheet_title not in probe["rows"]:
            if probe["wb"] is None:
                probe["wb"] = load_workbook(xlsx_path, data_only=False, read_only=True)
            ws_f = probe["wb"][sheet_title]
            probe["rows"][sheet_title] = [
                tuple(c) + (None,) * (14 - len(c)) for c in
                ws_f.iter_rows(min_row=1, max_col=14, values_only=True)]
        rows_f = probe["rows"][sheet_title]
        if not 0 < row <= len(rows_f) or not 0 <= col < len(rows_f[row - 1]):
            return False
        value = rows_f[row - 1][col]
        return isinstance(value, str) and value.startswith("=")

    try:
        for ws in wb.worksheets:
            key = ws.title.strip()
            mapping = resolve_sheet(ws.title, brand_code, sheet_map)
            if mapping is None:
                # Excel de una sola hoja con nombre libre ("Hoja1", "Precios 2026"):
                # es una carta de comidas, no un archivo inservible.
                if nonempty_titles is None:
                    nonempty_titles = [w.title for w in wb.worksheets
                                       if _sheet_has_content(w)]
                if len(nonempty_titles) == 1 and \
                        canonical_name(key) not in _NON_MENU_SHEETS:
                    variant = BRAND_DEFAULTS.get(brand_code, {}).get(
                        "default_variant", "Puebla")
                    mapping = (variant, "comidas")
                else:
                    skipped.append({"sheet": ws.title, "row": 0,
                                    "reason": "unmapped_sheet", "detail": key})
                    continue
            variant, menu_type = mapping
            rows = [tuple(c) + (None,) * (14 - len(c)) for c in
                    ws.iter_rows(min_row=1, max_col=14, values_only=True)]
            hdr_idx = _detect_mvp_header(rows)
            if hdr_idx is not None:
                sheet_counts[key] = _parse_mvp_rows(
                    rows, hdr_idx, key, variant, menu_type, brand_code,
                    products, skipped, city_hint=city_hint,
                    is_formula=lambda r, c: is_formula(ws.title, r, c))
                continue
            simple_hdr = _detect_simple_header(rows)
            if simple_hdr is not None or _looks_like_simple_sheet(rows):
                sheet_counts[key] = _parse_simple_rows(
                    rows, 0 if simple_hdr is None else simple_hdr + 1,
                    key, variant, menu_type, products, skipped,
                    is_formula=lambda r, c: is_formula(ws.title, r, c))
                continue
            current_section = ""
            count = 0
            for row_idx, cells in enumerate(rows, start=1):
                kind, data = _classify(cells)
                if (kind == "section" and cells[_COL_CURRENT] is None
                        and cells[_COL_FINAL] is None
                        and (is_formula(ws.title, row_idx, _COL_CURRENT)
                             or is_formula(ws.title, row_idx, _COL_FINAL))):
                    skipped.append({"sheet": key, "row": row_idx,
                                    "reason": "formula_sin_valor",
                                    "detail": clean_text(cells[_COL_NAME])})
                    continue
                if kind == "section":
                    current_section = data
                    skipped.append({"sheet": key, "row": row_idx,
                                    "reason": "section", "detail": data})
                elif kind == "product":
                    name = clean_text(cells[_COL_NAME])
                    products.append({
                        "sheet": key, "row": row_idx, "variant": variant,
                        "menu_type": menu_type, "section": current_section,
                        "display_name": name, "canonical_name": canonical_name(name),
                        "portion": _clean_portion(cells[_COL_PORTION]),
                        "notes": clean_text(cells[_COL_NOTES]),
                        "current_price": _as_price(cells[_COL_CURRENT]),
                        "raw_excel_price": data,
                        "cost_amount": _as_num(cells[_COL_COSTAMT]),
                        "cost_pct": _as_num(cells[_COL_COSTPCT]),
                        "increment_pct": _as_num(cells[_COL_INCPCT]),
                        "price_label": "default",
                    })
                    count += 1
                else:
                    skipped.append({"sheet": key, "row": row_idx, "reason": kind,
                                    "detail": clean_text(cells[_COL_NAME]) or ""})
            sheet_counts[key] = count
    finally:
        wb.close()
        if probe["wb"] is not None:
            probe["wb"].close()
    return products, skipped, sheet_counts


# ---------------------------------------------------------------------- #
# Plan de importación (lectura de BD, sin escribir)                       #
# ---------------------------------------------------------------------- #
def _cmp_price(old, new) -> str:
    if old is None:
        return "increased"
    if new > old:
        return "increased"
    if new < old:
        return "decreased"
    return "unchanged"


def _build_plan(repo, brand_code, products, rounding_rule, skipped=None):
    brand_row = repo.get_brand(brand_code)
    brand_id = brand_row["id"] if brand_row else None
    upserts, seen = [], defaultdict(set)
    upsert_idx_by_key = {}
    for prod in products:
        final = round_price(prod["raw_excel_price"], rounding_rule)
        before, existing_price_id, change_type = None, None, "added"
        if brand_id is not None:
            vrow = repo.get_variant(brand_id, prod["variant"])
            if vrow is not None:
                prow = repo.get_product(brand_id, prod["menu_type"],
                                        prod["section"], prod["canonical_name"])
                if prow is not None:
                    pr = repo.get_price(prow["id"], vrow["id"], prod["price_label"])
                    if pr is not None:
                        before, existing_price_id = dict(pr), pr["id"]
                        if not pr["active_in_variant"]:
                            change_type = "reactivated"
                        else:
                            old_final = Decimal(pr["final_price"]) if pr["final_price"] else None
                            change_type = _cmp_price(old_final, final)
        entry = {
            "kind": "upsert", "variant": prod["variant"], "menu_type": prod["menu_type"],
            "section": prod["section"], "canonical_name": prod["canonical_name"],
            "display_name": prod["display_name"], "portion": prod["portion"],
            "notes": prod["notes"], "price_label": prod["price_label"],
            "current_price": prod["current_price"], "raw_excel_price": prod["raw_excel_price"],
            "final_price": final, "cost_amount": prod["cost_amount"],
            "cost_pct": prod["cost_pct"], "increment_pct": prod["increment_pct"],
            "change_type": change_type, "before": before,
            "existing_price_id": existing_price_id, "sheet": prod["sheet"], "row": prod["row"],
        }
        dedup_key = (
            prod["variant"], prod["menu_type"], prod["section"],
            prod["canonical_name"], prod["price_label"],
        )
        if dedup_key in upsert_idx_by_key:
            # Evita IntegrityError UNIQUE si el Excel trae el mismo platillo repetido;
            # prevalece la última fila y la anterior queda registrada en skipped.
            prev_idx = upsert_idx_by_key[dedup_key]
            prev = upserts[prev_idx]
            if skipped is not None:
                skipped.append({
                    "sheet": prev["sheet"], "row": prev["row"],
                    "reason": "duplicate_product", "detail": prev["display_name"],
                })
            upserts[prev_idx] = entry
        else:
            upsert_idx_by_key[dedup_key] = len(upserts)
            upserts.append(entry)
        seen[(prod["variant"], prod["menu_type"])].add(
            (prod["section"], prod["canonical_name"], prod["price_label"]))

    removals = []
    if brand_id is not None:
        for (variant, menu_type), keys in seen.items():
            vrow = repo.get_variant(brand_id, variant)
            if vrow is None:
                continue
            rows = repo.conn.execute(
                "SELECT pp.*, p.section, p.canonical_name, p.display_name"
                " FROM product_prices pp JOIN products p ON p.id=pp.product_id"
                " WHERE p.brand_id=? AND pp.variant_id=? AND p.menu_type=?"
                " AND pp.active_in_variant=1",
                (brand_id, vrow["id"], menu_type)).fetchall()
            for r in rows:
                if (r["section"], r["canonical_name"], r["price_label"]) not in keys:
                    removals.append({
                        "kind": "remove", "existing_price_id": r["id"], "before": dict(r),
                        "variant": variant, "menu_type": menu_type, "section": r["section"],
                        "display_name": r["display_name"], "change_type": "removed",
                        "final_price": None, "sheet": None, "row": None,
                    })
    return upserts, removals


# ---------------------------------------------------------------------- #
# Reporte                                                                 #
# ---------------------------------------------------------------------- #
class ImportDiffReport:
    def __init__(self, brand, rounding_rule, upserts, removals, skipped,
                 sheet_counts, applied=False, batch_id=None, source=None):
        self.brand = brand
        self.rounding_rule = rounding_rule
        self.upserts = upserts
        self.removals = removals
        self.skipped = skipped
        self.sheet_counts = sheet_counts
        self.applied = applied
        self.batch_id = batch_id
        self.source = source
        self.entries = upserts + removals

    def counts(self) -> Counter:
        return Counter(e["change_type"] for e in self.entries)

    def by_scope(self) -> dict:
        scopes = defaultdict(list)
        for e in self.entries:
            scopes[(e["variant"], e["menu_type"])].append(e)
        return dict(scopes)

    def _entry_dict(self, e):
        before = e.get("before")
        old_price = before.get("final_price") if before else None
        new_price = e.get("final_price")
        return {
            "variant": e["variant"], "menu_type": e["menu_type"], "section": e["section"],
            "name": e["display_name"], "change_type": e["change_type"],
            "old_price": old_price,
            "new_price": None if new_price is None else str(new_price),
            "raw_excel_price": None if e.get("raw_excel_price") is None else str(e["raw_excel_price"]),
            "sheet": e.get("sheet"), "row": e.get("row"),
        }

    def to_dict(self) -> dict:
        return {
            "brand": self.brand, "rounding_rule": self.rounding_rule,
            "applied": self.applied, "batch_id": self.batch_id, "source": self.source,
            "sheet_counts": self.sheet_counts,
            "total_products": sum(self.sheet_counts.values()),
            "counts": dict(self.counts()),
            "entries": [self._entry_dict(e) for e in self.entries],
            "skipped_rows": self.skipped,
            "skipped_counts": dict(Counter(s["reason"] for s in self.skipped)),
        }

    def to_markdown(self) -> str:
        d = self.to_dict()
        lines = []
        mode = "APLICADO" if self.applied else "PREVIEW (sin escritura)"
        lines.append(f"# Reporte de importación — {self.brand} ({mode})")
        lines.append("")
        lines.append(f"- Regla de redondeo: `{self.rounding_rule}`")
        if self.source:
            lines.append(f"- Origen: `{self.source}`")
        if self.batch_id is not None:
            lines.append(f"- Batch: `{self.batch_id}`")
        lines.append(f"- Productos válidos extraídos: **{d['total_products']}**")
        lines.append("")
        lines.append("## Conteo por hoja")
        lines.append("")
        lines.append("| Hoja | Productos |")
        lines.append("|---|---|")
        for sheet, n in self.sheet_counts.items():
            lines.append(f"| {sheet} | {n} |")
        lines.append("")
        lines.append("## Clasificación global")
        lines.append("")
        lines.append("| Tipo | Cantidad |")
        lines.append("|---|---|")
        for kind in ("increased", "decreased", "unchanged", "added", "removed", "reactivated"):
            lines.append(f"| {kind} | {d['counts'].get(kind, 0)} |")
        lines.append("")
        lines.append("## Detalle por variante / carta")
        for (variant, menu), entries in sorted(self.by_scope().items()):
            lines.append("")
            lines.append(f"### {variant} / {menu}")
            sub = Counter(e["change_type"] for e in entries)
            lines.append("")
            lines.append(", ".join(f"{k}={v}" for k, v in sorted(sub.items())))
            for kind in ("added", "removed", "increased", "decreased", "reactivated"):
                subset = [e for e in entries if e["change_type"] == kind]
                if not subset:
                    continue
                lines.append("")
                lines.append(f"**{kind}** ({len(subset)}):")
                for e in subset:
                    ed = self._entry_dict(e)
                    old = ed["old_price"] if ed["old_price"] is not None else "—"
                    new = ed["new_price"] if ed["new_price"] is not None else "—"
                    lines.append(f"- {ed['name']} [{ed['section'] or 's/sección'}]: {old} → {new}")
        lines.append("")
        lines.append("## Filas ignoradas (auditabilidad)")
        lines.append("")
        lines.append("| Motivo | Cantidad |")
        lines.append("|---|---|")
        for reason, n in sorted(d["skipped_counts"].items()):
            lines.append(f"| {reason} | {n} |")
        lines.append("")
        lines.append("<details><summary>Muestra de filas ignoradas</summary>")
        lines.append("")
        lines.append("| Hoja | Fila | Motivo | Detalle |")
        lines.append("|---|---|---|---|")
        for s in self.skipped[:80]:
            detail = (s["detail"] or "").replace("|", "\\|")
            lines.append(f"| {s['sheet']} | {s['row']} | {s['reason']} | {detail} |")
        lines.append("")
        lines.append("</details>")
        lines.append("")
        return "\n".join(lines)


# ---------------------------------------------------------------------- #
# Preview / Apply                                                         #
# ---------------------------------------------------------------------- #
def _resolve_rule(repo, brand_code, rounding_rule):
    if rounding_rule:
        return rounding_rule
    row = repo.get_brand(brand_code)
    if row:
        return row["default_rounding_rule"]
    return DEFAULT_RULE


def preview_import(xlsx_path, db_path, brand="MVC", rounding_rule=None, sheet_map=None):
    """Solo lectura: NO escribe en SQLite (BD en modo ``ro`` o en memoria)."""
    products, skipped, sheet_counts = parse_workbook(xlsx_path, brand, sheet_map)
    if os.path.exists(db_path):
        repo = CatalogRepository.open_readonly(db_path)
    else:
        repo = CatalogRepository(":memory:")
    try:
        rule = _resolve_rule(repo, brand, rounding_rule)
        upserts, removals = _build_plan(repo, brand, products, rule, skipped=skipped)
        return ImportDiffReport(brand, rule, upserts, removals, skipped, sheet_counts,
                                applied=False, batch_id=None, source=str(xlsx_path))
    finally:
        repo.close()


def apply_import(xlsx_path, db_path, brand="MVC", rounding_rule=None, sheet_map=None):
    """Aplica la importación en un ``change_batch`` reversible. Devuelve el reporte."""
    products, skipped, sheet_counts = parse_workbook(xlsx_path, brand, sheet_map)
    repo = CatalogRepository(db_path)
    try:
        conn = repo.conn
        # El plan (lecturas de precios vigentes) se calcula dentro del mismo
        # BEGIN IMMEDIATE que aplica: así ``before`` nunca queda obsoleto si
        # otro escritor tocó la BD entre el preview y la escritura.
        conn.execute("BEGIN IMMEDIATE")
        try:
            rule = _resolve_rule(repo, brand, rounding_rule)
            upserts, removals = _build_plan(repo, brand, products, rule, skipped=skipped)
            defaults = BRAND_DEFAULTS.get(brand, {"name": brand, "variants": []})
            brand_id = repo.ensure_brand(brand, defaults["name"], rule)
            variant_ids = {}
            for vcode in defaults.get("variants", []):
                variant_ids[vcode] = repo.ensure_variant(brand_id, vcode)
            for vcode, vid in variant_ids.items():
                for menu in _MENU_TYPES:
                    repo.ensure_menu(vid, menu)
            batch_id = repo.create_batch(
                "excel_import", f"Importación Excel {os.path.basename(str(xlsx_path))}",
                {"file": str(xlsx_path), "brand": brand, "rounding_rule": rule,
                 "sheet_counts": sheet_counts})
            for op in upserts:
                vid = variant_ids.get(op["variant"])
                if vid is None:
                    vid = repo.ensure_variant(brand_id, op["variant"])
                    variant_ids[op["variant"]] = vid
                repo.ensure_menu(vid, op["menu_type"])
                product, created = repo.get_or_create_product(
                    brand_id, op["menu_type"], op["section"], op["canonical_name"],
                    op["display_name"], op["portion"], op["notes"])
                fields = {k: op[k] for k in ("current_price", "raw_excel_price", "final_price",
                                             "cost_amount", "cost_pct", "increment_pct")}
                if op["existing_price_id"] is None:
                    pid = repo.insert_price(product["id"], vid, op["price_label"], active=1, **fields)
                    after = dict(repo.get_price(product["id"], vid, op["price_label"]))
                    repo.record_history(batch_id, pid, None, after, "added", product_created=created)
                else:
                    pid = op["existing_price_id"]
                    repo.update_price(pid, active=1, **fields)
                    after = dict(conn.execute(
                        "SELECT * FROM product_prices WHERE id=?", (pid,)).fetchone())
                    repo.record_history(batch_id, pid, op["before"], after, op["change_type"])
            for op in removals:
                pid = op["existing_price_id"]
                repo.update_price(pid, active=0)
                after = dict(conn.execute(
                    "SELECT * FROM product_prices WHERE id=?", (pid,)).fetchone())
                repo.record_history(batch_id, pid, op["before"], after, "removed")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return ImportDiffReport(brand, rule, upserts, removals, skipped, sheet_counts,
                                applied=True, batch_id=batch_id, source=str(xlsx_path))
    finally:
        repo.close()
