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
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from .bilingual_glossary import bilingual_similarity
from .blueprint.matcher import (
    _fix_typos,
    core_tokens,
    line_records,
    normalize_name,
    section_prefix_score,
    singularize,
)
from .blueprint.tokens import is_pure_price_column, split_lines
from .card_audit import _equiv, _similarity, _similarity_equiv

_ORIGINAL_SIMILARITY = _similarity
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
from .db.art_ops import (
    enqueue_pending_art_ops,
    ensure_pending_art_ops_table,
    make_dedupe_key,
)

logger = logging.getLogger(__name__)

_MENU_KEYWORDS = (("desayuno", "desayunos"), ("comida", "comidas"),
                  ("bebida", "bebidas"))
_NAME_HEADERS = ("producto", "platillo", "nombre", "item", "dish", "descripcion")
# Columna de porcion en layout generico (se compara contra canonical_name).
_PORTION_HEADER_TOKENS = frozenset({
    "porcion", "porciones", "tamano", "tamanos", "presentacion",
    "presentaciones", "gramaje", "medida"})
# Filas de totales que en layout generico no son platillos (como en MVC).
_GENERIC_TOTAL_LABELS = frozenset({"total", "subtotal", "gran total"})
_PRICE_HEADERS = ("precio", "price", "pvp", "nuevo", "final", "importe",
                  "costo", "monto", "valor", "tarifa", "total")
# Encabezados que jamás son precio (E1): Cantidad/Índice/identificadores.
# Se comparan contra ``canonical_name`` (sin acentos), por token completo.
_NON_PRICE_HEADERS = frozenset({
    "cantidad", "cant", "qty", "unidades", "pzas", "piezas", "sku", "clave",
    "codigo", "calorias", "%", "porcentaje", "orden", "id", "#", "no", "num",
    "numero"})
_HEADER_TOKEN_RE = re.compile(r"[a-z0-9%#]+")


def _is_non_price_header(norm: str) -> bool:
    """True si el encabezado normalizado es de Cantidad/Índice/ID (nunca precio)."""
    if not norm:
        return False
    if norm in _NON_PRICE_HEADERS:
        return True
    return any(tok in _NON_PRICE_HEADERS
               for tok in _HEADER_TOKEN_RE.findall(norm))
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
        # BH-001: tolera "$$165.00"/"$ $165" (signo repetido por dedo) sin
        # aceptar basura: el resto debe seguir siendo un Decimal limpio.
        return float(Decimal(str(value).strip().lstrip("$€ ").replace(",", "")))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _price_text(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value).strip().lstrip("$€ ").replace(",", ""))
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


# --------------------------------------------------------------------------- #
# Porciones comparables y puerta de precios extremos (Ola 2A)                 #
# --------------------------------------------------------------------------- #
_PORTION_UNIT_RE = re.compile(
    r"(?P<num>\d+\s*/\s*\d+(?:\.\d+)?|\d+(?:[.,]\d+)?)\s*"
    r"(?P<unit>ml|cl|litros?|l|kg|gramos?|grs|gr|g|oz|onzas?|pzas?|piezas?|pz)\b",
    re.IGNORECASE)


def _portion_number(raw):
    text = raw.replace(" ", "").replace(",", ".")
    if "/" in text:
        top, bottom = text.split("/", 1)
        return float(top) / float(bottom)
    return float(text)


def _portion_from_num_unit(num_raw, unit_raw):
    try:
        value = _portion_number(num_raw)
    except (ValueError, ZeroDivisionError):
        return None
    unit = str(unit_raw).lower()
    if unit in ("l", "litro", "litros"):
        value *= 1000
        canon = "ml"
    elif unit == "cl":
        value *= 10
        canon = "ml"
    elif unit == "ml":
        canon = "ml"
    elif unit == "kg":
        value *= 1000
        canon = "g"
    elif unit in ("oz", "onza", "onzas"):
        canon = "oz"
    elif unit in ("g", "gr", "grs", "gramo", "gramos"):
        canon = "g"
    else:
        canon = "pz"
    number = str(int(value)) if float(value).is_integer() else ("%g" % value)
    return f"{number}{canon}"


# Tamaños textuales canónicos (v1.25.1-B). El orden importa: ``extra grande``
# antes que ``grande`` y ``media orden``/``orden completa`` antes que ``orden``.
_TEXTUAL_PORTION_PATTERNS = tuple(
    (re.compile(pattern), canon) for pattern, canon in (
        (r"\bextra\s+grande\b", "size:xl"),
        (r"\b(?:1\s*/\s*2\s*(?:de\s+)?orden|media\s+orden)\b", "size:media_orden"),
        (r"\borden\s+completa\b", "size:orden"),
        (r"\b(?:xg|xl)\b", "size:xl"),
        (r"\borden\b", "size:orden"),
        (r"\b(?:chico|chica|chicos|chicas|ch)\b", "size:chico"),
        (r"\b(?:mediano|mediana|medianos|medianas|med)\b", "size:mediano"),
        (r"\b(?:grande|grandes|gde|grde)\b", "size:grande"),
        (r"\b(?:individual|individuales|ind)\b", "size:individual"),
        (r"\b(?:familiar|familiares|fam)\b", "size:familiar"),
        (r"\b(?:sencillo|sencilla|sencillos|sencillas)\b", "size:sencillo"),
        (r"\b(?:doble|dobles)\b", "size:doble"),
        (r"\b(?:triple|triples)\b", "size:triple"),
        (r"\b(?:mini|minis|infantil|infantiles|kids)\b", "size:mini"),
    ))

# Porcion numerica pegada al final del nombre, sin parentesis ("Jugo 500 ml").
_PORTION_SUFFIX_RE = re.compile(
    r"(?P<num>\d+\s*/\s*\d+(?:\.\d+)?|\d+(?:[.,]\d+)?)\s*"
    r"(?P<unit>ml|cl|litros?|l|kg|gramos?|grs|gr|g|oz|onzas?|pzas?|piezas?|pz)"
    r"\s*\.?\s*$",
    re.IGNORECASE)


def _canonical_portion_text(text):
    """Texto comparable para porciones textuales: sin acentos, guiones→espacio."""
    txt = canonical_name(text)
    txt = txt.replace("-", " ").replace("_", " ")
    return " ".join(txt.split())


def _norm_portion_size(text):
    """Normaliza una porción a forma comparable: ``500ml``, ``1000g``, ``3pz``.

    Equivalencias numéricas: ``½ l``/``1/2 l``/``0.5 l``/``500 ml`` → ``500ml``;
    ``1 l``/``1000 ml`` → ``1000ml``; ``kg`` → gramos; ``pza(s)``/``piezas``
    → ``pz``; ``onzas`` → ``oz``. Tamaños textuales canónicos →
    ``size:chico``, ``size:grande``, ``size:media_orden``, etc.
    Sin número+unidad ni tamaño textual reconocible → ``None``.
    """
    if text is None or isinstance(text, bool):
        return None
    raw = str(text).replace("\xa0", " ")
    raw = (raw.replace("½", "1/2").replace("¼", "1/4").replace("¾", "3/4")
           .replace("⁄", "/"))
    match = _PORTION_UNIT_RE.search(raw)
    if match:
        return _portion_from_num_unit(match.group("num"), match.group("unit"))
    txt = _canonical_portion_text(raw)
    for pattern, canon in _TEXTUAL_PORTION_PATTERNS:
        if pattern.search(txt):
            return canon
    return None


def _extract_portion_from_name(name):
    """Porción normalizada del nombre: entre paréntesis o al final sin ellos.

    Entre paréntesis se busca en cada chunk (``Café (Chico)``). Sin paréntesis
    solo cuenta un sufijo final con unidad/tamaño conocidos precedido por
    límite de token (``Jugo naranja 500 ml``, ``Café grande``,
    ``Chalupas 5 pzas``, ``... media orden``): nunca una palabra intermedia
    del platillo (``Tacos al pastor``, ``Sopa`` → ``None``).
    """
    if not name:
        return None
    text = str(name)
    for chunk in reversed(re.findall(r"\(([^()]*)\)", text)):
        normalized = _norm_portion_size(chunk)
        if normalized:
            return normalized
    raw = text.replace("\xa0", " ")
    raw = (raw.replace("½", "1/2").replace("¼", "1/4").replace("¾", "3/4")
           .replace("⁄", "/"))
    stripped = raw.strip()
    while stripped.endswith("."):
        stripped = stripped[:-1].strip()
    if not stripped:
        return None
    match = _PORTION_SUFFIX_RE.search(stripped)
    if match:
        return _portion_from_num_unit(match.group("num"), match.group("unit"))
    txt = _canonical_portion_text(stripped)
    for pattern, canon in _TEXTUAL_PORTION_PATTERNS:
        if pattern.search(txt + " ") and re.search(pattern.pattern + r"\s*$", txt):
            return canon
    return None


def _declared_portion(portion_field, name):
    """Porción declarada: columna de porción primero, paréntesis después."""
    normalized = _norm_portion_size(portion_field) if portion_field else None
    if normalized:
        return normalized
    return _extract_portion_from_name(name)


def _portion_conflict(row, product):
    """True si Excel y catálogo declaran porciones comparables y distintas."""
    excel_portion = _declared_portion(row.get("portion"), row.get("display_name"))
    if not excel_portion:
        return False
    catalog_portion = _declared_portion(
        product.get("portion"), product.get("display_name"))
    return bool(catalog_portion) and catalog_portion != excel_portion


def _outlier_reason(old_price, new_price):
    """Motivo de precio extremo: caída >85%, subida >10x o precio diminuto."""
    if old_price is None or new_price is None:
        return None
    try:
        old = float(old_price)
        new = float(new_price)
    except (TypeError, ValueError):
        return None
    if old <= 0 or new <= 0:
        return None
    if new < 5 and old >= 50:
        return "tiny_price"
    if new / old < 0.15:
        return "extreme_drop"
    if new / old > 10:
        return "extreme_increase"
    return None


def _effective_price_value(row):
    """Precio efectivo: ``final_price`` si existe, si no ``current_price``.

    Mismo selector que ``standalone_exporter._load_db_prices`` y
    ``photoshop_exporter.load_db_prices`` (``final or current``), para que la
    comparación Excel↔catálogo vea el mismo precio que se exporta.
    ``current_price`` se conserva como precio original del maestro.
    """
    final = row["final_price"]
    if final is not None and str(final).strip() != "":
        return _to_float(final)
    return _to_float(row["current_price"])


def _explicit_price_label(value):
    """``"paquete"``/``"default"`` si el encabezado lo dice explícito, si no None.

    C/PQ, CON PAQUETE o PAQUETE a secas -> ``"paquete"``;
    S/PQ o SIN PAQUETE -> ``"default"``. Un ``PRECIO`` genérico no es
    explícito (``None``) y conserva el comportamiento ``"default"``.
    """
    norm = canonical_name(value)
    if not norm:
        return None
    if re.search(r"s\s*/\s*pq", norm) or "sin paquete" in norm:
        return "default"
    if re.search(r"c\s*/\s*pq", norm) or "con paquete" in norm or \
            re.search(r"\bpaquete\b", norm):
        return "paquete"
    return None


def _mvp_price_columns_extended(header_cells):
    """Columnas MVP de ``_mvp_price_columns`` + etiquetas paquete explícitas.

    ``C/PQ`` o ``PAQUETE`` sin la palabra PRECIO también cuentan como
    columna de paquete (el helper del importador solo mira PRECIO...).
    """
    cols = dict(_mvp_price_columns(header_cells))
    for j in range(2, 14):
        if j in cols or j >= len(header_cells):
            continue
        label = _explicit_price_label(header_cells[j])
        if label is not None:
            cols[j] = label
    return sorted(cols.items())


def _mvp_header_index(rows):
    """Encabezado MVP: el del importador o uno solo-C/PQ sin ``PRECIO``."""
    hdr = _detect_mvp_header(rows)
    if hdr is not None:
        return hdr
    for i, cells in enumerate(rows[:20]):
        if canonical_name(cells[0]) == "familia" and \
                canonical_name(cells[1]) == "producto" and any(
                    _explicit_price_label(c) == "paquete" for c in cells[2:8]):
            return i
    return None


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


def _is_portion_header(norm: str) -> bool:
    return any(tok in _PORTION_HEADER_TOKENS for tok in norm.split())


def _detect_generic_header_full(rows):
    """``(hdr_idx, name_col, price_col, portion_col)`` o ``None``."""
    for i, cells in enumerate(rows[:10]):
        name_col = price_col = portion_col = None
        for j, value in enumerate(cells):
            norm = canonical_name(value)
            if not norm:
                continue
            if name_col is None and any(k in norm for k in _NAME_HEADERS):
                name_col = j
            if price_col is None and not _is_non_price_header(norm) \
                    and any(k in norm for k in _PRICE_HEADERS):
                price_col = j
            if portion_col is None and _is_portion_header(norm):
                portion_col = j
        if name_col is not None and price_col is not None and name_col != price_col:
            if portion_col in (name_col, price_col):
                portion_col = None
            return i, name_col, price_col, portion_col
    return None


def _detect_generic_header(rows):
    full = _detect_generic_header_full(rows)
    if full is None:
        return None
    return full[0], full[1], full[2]


def _price_plausibility(values):
    """Puntaje de una columna como candidata a precio (a mayor, mejor).

    Penaliza medianas chicas (Cantidad/Índice con 1, 2, 3…), secuencias
    consecutivas ``1..n`` y un solo valor chico repetido, para desempatar
    por precio real y no por la columna más a la izquierda (E1).
    """
    nums = [float(v) for v in values or []]
    if not nums:
        return 0.0
    ordered = sorted(nums)
    n = len(ordered)
    median = ordered[n // 2] if n % 2 else (
        ordered[n // 2 - 1] + ordered[n // 2]) / 2.0
    if median >= 10:
        score = float(n)
    elif median >= 5:
        score = n * 0.35
    else:
        score = n * 0.08
    if len(set(nums)) == n and all(v == int(v) for v in nums) \
            and max(nums) - min(nums) == n - 1 and min(nums) <= 2:
        score *= 0.05
    # SKU/ID secuencial sin encabezado (101, 102, 103, 104...): paso +1
    # constante en orden de fila, desde cualquier arranque, no es un precio.
    if n >= 3 and all(v == int(v) for v in nums) \
            and all(nums[k + 1] - nums[k] == 1 for k in range(n - 1)):
        score *= 0.05
    if len(set(nums)) == 1 and nums[0] < 10:
        score *= 0.1
    return score


def _infer_columns(rows):
    width = max((len(r) for r in rows), default=0)
    if not width:
        return None, None
    denied = set()
    for cells in rows[:10]:
        for j, value in enumerate(cells):
            norm = canonical_name(value)
            if norm and _is_non_price_header(norm):
                denied.add(j)
    sample = rows[:40]
    text_score = [0] * width
    col_values = [[] for _ in range(width)]
    for cells in sample:
        for j in range(width):
            value = cells[j] if j < len(cells) else None
            if isinstance(value, str):
                text = clean_text(value)
                if text and _as_price(value) is None:
                    text_score[j] += 1
                price = _as_price(value)
                if price is not None:
                    col_values[j].append(float(price))
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                if value >= 1:
                    col_values[j].append(float(value))
    name_col = max(range(width), key=lambda j: (text_score[j], -j))
    if text_score[name_col] <= 0:
        return None, None
    best_col, best_key = None, None
    for j in range(width):
        if j == name_col or j in denied:
            continue
        key = (_price_plausibility(col_values[j]), len(col_values[j]), -j)
        if best_key is None or key > best_key:
            best_key, best_col = key, j
    price_col = best_col if best_key is not None and best_key[0] > 0 else None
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
    excluded = 0
    section = ""
    for idx in range(start, len(rows)):
        cells = rows[idx]
        kind, data = _classify(cells)
        if kind == "section":
            section = data or ""
            continue
        if kind == "invalid_price":
            excluded += 1
            continue
        if kind != "product":
            continue
        name = clean_text(cells[1])
        if not name:
            continue
        products.append(_product(name, _clean_portion(cells[0]), section, data, idx + 1))
    return products, excluded


_MVP_LABELS = ("default", "paquete")


def _parse_mvp(rows, hdr_idx):
    all_cols = _mvp_price_columns_extended(rows[hdr_idx])
    price_cols = [(j, label) for j, label in all_cols if label in _MVP_LABELS]
    if not price_cols:
        price_cols = all_cols
    single_col_sheet = len(price_cols) == 1
    # Columna única: conservar "paquete" solo si el encabezado lo dice
    # explícito (PRECIO C/PQ, C/PQ, CON PAQUETE, PAQUETE). Una columna
    # genérica (PRECIO, PRECIO S/PQ, SIN PAQUETE) sigue siendo "default".
    single_label = None
    if single_col_sheet:
        j0, label0 = price_cols[0]
        explicit = _explicit_price_label(rows[hdr_idx][j0]) \
            if j0 < len(rows[hdr_idx]) else None
        single_label = "paquete" if explicit == "paquete" \
            or label0 == "paquete" else "default"
    products = []
    excluded = 0
    section = ""
    for idx in range(hdr_idx + 1, len(rows)):
        cells = rows[idx]
        fam = clean_text(cells[0])
        if fam:
            section = fam
        name = clean_text(cells[1])
        if not name or name.upper() == "PRODUCTO":
            continue
        prices = {}
        for j, label in price_cols:
            value = _as_price(cells[j]) if j < len(cells) else None
            if value is not None:
                prices.setdefault(label, value)
        if not prices:
            excluded += 1
            continue
        # Una sola columna: etiqueta explícita del encabezado (paquete o
        # default). En hojas S/PQ + C/PQ se respeta la etiqueta de cada
        # columna aunque una fila solo traiga precio de paquete.
        if single_col_sheet:
            prices = {single_label: next(iter(prices.values()))}
        product = _product(name, None, section,
                           prices.get("default", next(iter(prices.values()))),
                           idx + 1)
        product["prices"] = prices
        products.append(product)
    return products, excluded


def _parse_generic(rows):
    header = _detect_generic_header_full(rows)
    price_label = "default"
    portion_col = None
    if header is not None:
        hdr_idx, name_col, price_col, portion_col = header
        start = hdr_idx + 1
        header_cells = rows[hdr_idx]
        if price_col is not None and price_col < len(header_cells) and \
                _explicit_price_label(header_cells[price_col]) == "paquete":
            price_label = "paquete"
    else:
        name_col, price_col = _infer_columns(rows)
        start = 0
        if name_col is None:
            return [], 0
    products = []
    excluded = 0
    for idx in range(start, len(rows)):
        cells = rows[idx]
        name = clean_text(cells[name_col]) if name_col < len(cells) else None
        if not name:
            continue
        if canonical_name(name).strip(" .:") in _GENERIC_TOTAL_LABELS:
            continue
        price = None
        if price_col is not None:
            # Columna de precio explicita: una celda vacia = fila sin precio.
            if price_col < len(cells):
                price = _as_price(cells[price_col])
        else:
            # Sin columna reconocible se busca un precio en cualquier celda.
            price = next((p for p in (_as_price(c) for c in cells)
                          if p is not None), None)
        if price is None:
            excluded += 1
            continue
        portion = None
        if portion_col is not None and portion_col < len(cells):
            portion = clean_text(cells[portion_col])
        product = _product(name, portion, "", price, idx + 1)
        product["prices"] = {price_label: price}
        products.append(product)
    return products, excluded


def _sheet_provenance(rows, fmt, excluded):
    """Procedencia de la columna de precio y filas sin precio de una hoja (E1)."""
    price_header, source = "", "inferred"
    name_header = ""
    if fmt == "mvp":
        source = "mvp"
        hdr = _mvp_header_index(rows)
        if hdr is not None:
            cols = _mvp_price_columns_extended(rows[hdr])
            if cols and cols[0][0] < len(rows[hdr]):
                price_header = clean_text(rows[hdr][cols[0][0]]) or ""
            if len(rows[hdr]) > 1:
                name_header = clean_text(rows[hdr][1]) or ""
        if not price_header:
            price_header = "Precio (MVP)"
    elif fmt == "mvc":
        source = "mvc"
        hdr = _detect_mvc_header(rows)
        if hdr is not None and len(rows[hdr]) > 9:
            price_header = clean_text(rows[hdr][9]) or ""
            name_header = clean_text(rows[hdr][1]) or ""
        if not price_header:
            price_header = "Precio (MVC)"
    else:
        header = _detect_generic_header(rows)
        if header is not None:
            source = "explicit"
            hdr_idx, name_col, price_col = header
            if price_col is not None and price_col < len(rows[hdr_idx]):
                price_header = clean_text(rows[hdr_idx][price_col]) or ""
            if name_col < len(rows[hdr_idx]):
                name_header = clean_text(rows[hdr_idx][name_col]) or ""
        else:
            name_col, price_col = _infer_columns(rows)
            if rows and price_col is not None and price_col < len(rows[0]) \
                    and isinstance(rows[0][price_col], str):
                price_header = clean_text(rows[0][price_col]) or ""
            if rows and name_col is not None and name_col < len(rows[0]) \
                    and isinstance(rows[0][name_col], str):
                name_header = clean_text(rows[0][name_col]) or ""
    return {
        "price_col_header": price_header,
        "column_source": source,
        # MVC/MVP reconocido es seguro aunque la fila de precio no traiga
        # encabezado textual (hojas MVC sin renglon de titulos).
        "needs_confirmation": source not in ("mvc", "mvp") and (
            source == "inferred" or not price_header),
        "name_col_header": name_header,
        "excluded_no_price_count": excluded,
    }


def _parse_sheet_rows_meta(rows):
    """Como ``_parse_sheet_rows`` pero además devuelve la procedencia (E1)."""
    hdr = _mvp_header_index(rows)
    if hdr is not None:
        products, excluded = _parse_mvp(rows, hdr)
        return "mvp", products, _sheet_provenance(rows, "mvp", excluded)
    mvc_hdr = _detect_mvc_header(rows)
    if mvc_hdr is not None:
        products, excluded = _parse_mvc(rows, mvc_hdr + 1)
        return "mvc", products, _sheet_provenance(rows, "mvc", excluded)
    if _looks_like_mvc(rows):
        products, excluded = _parse_mvc(rows, 0)
        return "mvc", products, _sheet_provenance(rows, "mvc", excluded)
    products, excluded = _parse_generic(rows)
    return "generic", products, _sheet_provenance(rows, "generic", excluded)


def _parse_sheet_rows(rows):
    fmt, products, _meta = _parse_sheet_rows_meta(rows)
    return fmt, products


# --------------------------------------------------------------------------- #
# 1. Inspeccionar hojas                                                       #
# --------------------------------------------------------------------------- #
def inspect_excel_sheets(xlsx_path: str, brand_code: str = "",
                         active_variant: str = "") -> dict:
    """Describe cada hoja del Excel sin modificarlo."""
    try:
        wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - reporte al usuario, nunca raise
        logger.debug("No se pudo abrir el Excel %s: %s", xlsx_path, exc)
        return {"ok": False, "error": (
            "No se pudo abrir el Excel. Revisa que sea un archivo .xlsx válido "
            "y que no esté abierto en Excel u otro programa.")}
    sheets = []
    sheet_meta = {}
    file_hint = _file_variant_hint(xlsx_path)
    active_norm = canonical_name(active_variant)
    try:
        for title in wb.sheetnames:
            fmt, products, meta = _parse_sheet_rows_meta(_read_rows(wb[title]))
            sheet_meta[title] = meta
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
                "price_col_header": meta["price_col_header"],
                "column_source": meta["column_source"],
                "needs_confirmation": meta["needs_confirmation"],
                "name_col_header": meta["name_col_header"],
                "excluded_no_price_count": meta["excluded_no_price_count"],
            })
    finally:
        wb.close()
    return {
        "ok": True,
        "file_path": str(xlsx_path),
        "file_name": os.path.basename(xlsx_path),
        "sheets": sheets,
        "sheet_meta": sheet_meta,
        "excluded_no_price_count": sum(
            m["excluded_no_price_count"] for m in sheet_meta.values()),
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
        out[pid] = _effective_price_value(r)
    return out


def _price_map_by_label(conn, variant_id):
    """Precios activos de la variante por ``(product_id, price_label)``."""
    out = {}
    rows = conn.execute(
        "SELECT product_id, price_label, current_price, final_price"
        " FROM product_prices WHERE variant_id=? AND active_in_variant=1"
        " ORDER BY id", (variant_id,)).fetchall()
    for r in rows:
        key = (r["product_id"], str(r["price_label"] or "default"))
        if key in out:
            continue
        out[key] = _effective_price_value(r)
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


_FORMULA_TOTAL_LABELS = {"TOTAL", "TOTAL GLOBAL", "DESAYUNO", "COMIDA",
                         "BEBIDA"}


def _formula_warnings_for_rows(title, menu_type, data_rows, formula_rows):
    """Fórmulas sin valor cacheado en filas con platillo válido (C3).

    Con ``data_only=True`` una fórmula que Excel nunca calculó llega como
    ``None`` y la fila desaparecía en silencio (falsa baja). Aquí se cruza
    contra la lectura ``data_only=False`` —mismo patrón que
    ``excel/importer.py``— y se reporta cada celda ``=...`` sin precio.
    """
    mvp_hdr = _mvp_header_index(data_rows)
    mvc_hdr = _detect_mvc_header(data_rows)
    if mvp_hdr is not None:
        name_col, start = 1, mvp_hdr + 1
        price_cols = [j for j, _label in
                      _mvp_price_columns_extended(data_rows[mvp_hdr])]
    elif mvc_hdr is not None:
        name_col, start, price_cols = 1, mvc_hdr + 1, [2, 9]
    elif _looks_like_mvc(data_rows):
        name_col, start, price_cols = 1, 0, [2, 9]
    else:
        generic = _detect_generic_header(data_rows)
        if generic is not None:
            hdr_idx, name_col, price_col = generic
            start = hdr_idx + 1
            price_cols = [price_col] if price_col is not None else []
        else:
            inferred_name, inferred_price = _infer_columns(data_rows)
            if inferred_name is None:
                return []
            name_col, start = inferred_name, 0
            price_cols = [inferred_price] if inferred_price is not None else []

    warnings = []
    for idx in range(start, len(data_rows)):
        if idx >= len(formula_rows):
            break
        dcells, fcells = data_rows[idx], formula_rows[idx]
        if name_col >= len(dcells):
            continue
        dish = clean_text(dcells[name_col])
        if not dish or not any(ch.isalpha() for ch in dish):
            continue
        canon = canonical_name(dish)
        if dish.upper() in _FORMULA_TOTAL_LABELS or canon == "producto" \
                or canon in _NAME_HEADERS or "precio" in canon:
            continue
        cols = price_cols or [j for j in range(len(fcells)) if j != name_col]
        for col in cols:
            if col >= len(fcells):
                continue
            formula = fcells[col]
            if not (isinstance(formula, str) and formula.startswith("=")):
                continue
            cached = dcells[col] if col < len(dcells) else None
            if _as_price(cached) is not None:
                continue  # fórmula calculada por Excel: fila válida, sin aviso
            warnings.append({
                "sheet": title,
                "row": idx + 1,
                "cell": f"{get_column_letter(col + 1)}{idx + 1}",
                "dish": dish,
                "menu_type": menu_type or "",
                "formula": formula,
                "reason": "formula_sin_valor",
            })
    return warnings


def _parse_selected(xlsx_path, selected, inspection):
    rows, _warnings = _parse_selected_with_formulas(
        xlsx_path, selected, inspection)
    return rows


def _parse_selected_with_formulas(xlsx_path, selected, inspection):
    """Filas del Excel + avisos de fórmulas sin valor (ver ``_parse_selected``)."""
    info = {s["sheet_name"]: s for s in inspection.get("sheets", [])}
    out, warnings = [], []
    wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    wb_formulas = None
    try:
        try:
            wb_formulas = load_workbook(xlsx_path, read_only=True,
                                        data_only=False)
        except Exception:  # noqa: BLE001 - sin sonda de fórmulas no se bloquea
            wb_formulas = None
        for sel in selected or []:
            title = sel.get("sheet_name")
            if not title or title not in wb.sheetnames:
                continue
            menu = sel.get("menu_type") or \
                info.get(title, {}).get("suggested_menu_type") or ""
            data_rows = _read_rows(wb[title])
            _fmt, products, _meta = _parse_sheet_rows_meta(data_rows)
            if wb_formulas is not None and title in wb_formulas.sheetnames:
                try:
                    warnings.extend(_formula_warnings_for_rows(
                        title, menu, data_rows,
                        _read_rows(wb_formulas[title])))
                except Exception:  # noqa: BLE001 - aviso_best_effort
                    pass
            elif wb_formulas is None:
                # Sin sonda de fórmulas no se puede descartar una fórmula sin
                # valor cacheado: se avisa y el canal se marca incompleto para
                # protegerlo de falsas bajas.
                warnings.append({
                    "sheet": title, "row": 0, "cell": "", "dish": "",
                    "menu_type": menu, "formula": "",
                    "reason": "formula_probe_unavailable",
                })
            for product in products:
                excel_prices = {}
                for label, value in (product.get("prices") or {}).items():
                    price = _to_float(value)
                    if price is not None:
                        excel_prices[str(label or "default")] = price
                if not excel_prices and product["price"] is not None:
                    excel_prices = {"default": _to_float(product["price"])}
                out.append({
                    "row_id": f"{title}:{product['row']}",
                    "row_num": product["row"],
                    "sheet_name": title,
                    "menu_type": menu,
                    "display_name": product["display_name"],
                    "canonical_name": product["canonical_name"],
                    "portion": product["portion"],
                    "section": product["section"],
                    "excel_price": _to_float(product["price"]),
                    "excel_prices": excel_prices,
                })
    finally:
        wb.close()
        if wb_formulas is not None:
            wb_formulas.close()
    return out, warnings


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


def _section_prefixes_for(section_value):
    """Prefijos de seccion ya con typos corregidos (como section_prefix_score)."""
    norm = normalize_name(section_value or "")
    if not norm:
        return frozenset()
    fixed = _fix_typos(norm)
    first, _, rest = fixed.partition(" ")
    second = " ".join(filter(None, (singularize(first), rest)))
    return frozenset((fixed, second))


def _core_bigram_set(tokens, min_len):
    bigrams = set()
    for tok in tokens:
        if len(tok) < min_len:
            continue
        for i in range(len(tok) - 1):
            bigrams.add(tok[i:i + 2])
    return frozenset(bigrams)


def _precompute_match(entry, is_row):
    """Todo lo que el doble bucle necesita, una sola vez por fila/producto."""
    display = entry.get("display_name") or ""
    canonical = entry.get("canonical_name") or ""
    norm = normalize_name(display if is_row else canonical)
    equiv = _equiv(norm)
    equiv_fixed = _fix_typos(equiv)
    toks = equiv_fixed.split()
    core = core_tokens(equiv_fixed)
    core_counts = {}
    for tok in core:
        core_counts[tok] = core_counts.get(tok, 0) + 1
    token_infos = []
    for tok in toks:
        is_core = core_counts.get(tok, 0) > 0
        if is_core:
            core_counts[tok] -= 1
        bigrams = frozenset(tok[i:i + 2] for i in range(len(tok) - 1))
        token_infos.append((
            tok, len(tok), bigrams, is_core,
            len(bigrams) == max(0, len(tok) - 1)))
    char_counter_ns = {}
    for ch in equiv_fixed:
        if ch != " ":
            char_counter_ns[ch] = char_counter_ns.get(ch, 0) + 1
    return {
        "canonical": canonical,
        "norm_fixed": _fix_typos(norm),
        "equiv": equiv,
        "equiv_fixed": equiv_fixed,
        "tokens": frozenset(toks),
        "token_infos": tuple(token_infos),
        "core_set": frozenset(core),
        "token_count": len(toks),
        "core_count": len(core),
        "len_norm": len(equiv_fixed),
        "len_nospace": len(equiv_fixed) - equiv_fixed.count(" "),
        "core_bigrams_a": _core_bigram_set(core, 3),
        "core_bigrams_b": _core_bigram_set(core, 2),
        "char_counter_ns": char_counter_ns,
        "section_prefixes": _section_prefixes_for(entry.get("section")),
        "declared_portion": _declared_portion(entry.get("portion"), display),
    }


def _char_intersection(a, b):
    if len(a) > len(b):
        a, b = b, a
    total = 0
    for ch, cnt in a.items():
        other = b.get(ch)
        if other:
            total += cnt if cnt < other else other
    return total


def _sim_can_skip(rpre, ppre):
    """True si la similitud real no puede llegar al umbral 0.80.

    Cubre los componentes de ``name_similarity``: cotas de longitud (seq y
    sin espacios) y de conteo de tokens/core, la cota de multiconjunto de
    caracteres (``SequenceMatcher`` nunca empata mas caracteres que la
    interseccion) y el ancla de ``_similarity`` (un par de tokens con
    ratio >= 0.8 siempre comparte un bigram). El boost por subconjunto de
    core tokens queda fuera del atajo: si es posible, no se salta.
    """
    ca, cb = rpre["core_set"], ppre["core_set"]
    if ca and cb and (ca <= cb or cb <= ca):
        return False
    if rpre["core_bigrams_a"].isdisjoint(ppre["core_bigrams_b"]):
        return True
    la, lb = rpre["len_norm"], ppre["len_norm"]
    if not la or not lb:
        return False
    na, nb = rpre["len_nospace"], ppre["len_nospace"]
    seq_ok = 2 * min(la, lb) / (la + lb) < 0.80 and \
        2 * min(na, nb) / (na + nb) < 0.80
    if not seq_ok:
        # Interseccion sin espacios: la cota con espacios es la misma mas
        # los espacios empatables (minimo de ambos), sin segundo recorrido.
        inter_ns = _char_intersection(rpre["char_counter_ns"],
                                       ppre["char_counter_ns"])
        seq_ok = bool(na + nb) and 2 * inter_ns / (na + nb) < 0.80 and \
            2 * (inter_ns + min(la - na, lb - nb)) / (la + lb) < 0.80
    ta, tb = rpre["token_count"], ppre["token_count"]
    ka, kb = rpre["core_count"], ppre["core_count"]
    counts_ok = (not max(ta, tb) or min(ta, tb) / max(ta, tb) < 0.80) and \
        (not max(ka, kb) or min(ka, kb) / max(ka, kb) < 0.80)
    if counts_ok:
        return seq_ok
    # Cota token/core por pares posibles: un par con ratio >= 0.8 exige
    # longitud comparable (2*min/(la+lb) >= 0.8) y un bigram compartido
    # (sin bigram comun los bloques empatados serian de 1 char y el ratio
    # no llega a 0.8); los tokens de 1 char solo empatan identicos.
    need_tok = max(ta, tb)
    need_core = max(ka, kb)
    pa_tok, pb_tok, pa_core, pb_core = set(), set(), set(), set()
    for i, (toka, lena, biga, corea, dista) in enumerate(rpre["token_infos"]):
        for j, (tokb, lenb, bigb, coreb, distb) in enumerate(ppre["token_infos"]):
            if 5 * (lena if lena < lenb else lenb) < 2 * (lena + lenb):
                continue
            if lena == 1 or lenb == 1:
                if lena != 1 or lenb != 1 or toka != tokb:
                    continue
            elif lena >= 5 and lenb >= 5 and dista and distb:
                # Sin bigrams repetidos, un ratio >= 0.8 con min>=5 comparte
                # al menos 2 bigrams (bloques empatados largos).
                if len(biga & bigb) < 2:
                    continue
            elif biga.isdisjoint(bigb):
                continue
            pa_tok.add(i)
            pb_tok.add(j)
            if corea and coreb:
                pa_core.add(i)
                pb_core.add(j)
        if need_tok and len(pa_tok) >= need_tok * 0.80 and \
                len(pb_tok) >= need_tok * 0.80:
            return False
        if need_core and len(pa_core) >= need_core * 0.80 and \
                len(pb_core) >= need_core * 0.80:
            return False
    tok_bound = min(len(pa_tok), len(pb_tok)) / need_tok if need_tok else 0.0
    core_bound = min(len(pa_core), len(pb_core)) / need_core if need_core else 0.0
    return seq_ok and tok_bound < 0.80 and core_bound < 0.80


def _match_score_fast(rpre, ppre, row, product, cache):
    """``_match_score`` con precomputo; mismo veredicto, sin re-normalizar."""
    if rpre["canonical"] == ppre["canonical"]:
        return 1.1
    section_score = 0.0
    card_fixed, prod_fixed = rpre["norm_fixed"], ppre["norm_fixed"]
    for prefixes in (rpre["section_prefixes"], ppre["section_prefixes"]):
        for prefix in prefixes:
            if f"{prefix} {card_fixed}" == prod_fixed:
                section_score = 1.0
                break
        if section_score:
            break
    if _similarity is not _ORIGINAL_SIMILARITY:
        return max(_similarity(row["display_name"],
                                product["canonical_name"]), section_score)
    key = (rpre["equiv"], ppre["equiv"])
    sim = cache.get(key)
    if sim is None:
        sim = 0.0 if _sim_can_skip(rpre, ppre) else _similarity_equiv(
            rpre["equiv"], ppre["equiv"])
        cache[key] = sim
    return max(sim, section_score)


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
                    "error": f"Marca o variante no encontrada (variante {variant_id})."}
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

        excel_rows, formula_warnings = _parse_selected_with_formulas(
            xlsx_path, selected, inspection)
        catalog = _catalog_rows(conn, brand_id, variant_id)
        prices = _price_map(conn, variant_id)
        prices_by_label = _price_map_by_label(conn, variant_id)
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

    # E2: candidatos con porción declarada incompatible (250 ml ≠ 500 ml) se
    # vetan del auto-match; la fila queda para revisión, jamás pisa el precio
    # del otro tamaño.
    portion_vetoes = {}

    def _offer(candidates, row, product, score, method, rpre=None, ppre=None):
        if rpre is not None and ppre is not None:
            conflict = bool(rpre["declared_portion"] and ppre["declared_portion"]
                            and rpre["declared_portion"] != ppre["declared_portion"])
        else:
            conflict = _portion_conflict(row, product)
        if conflict:
            portion_vetoes.setdefault(row["row_id"], {})[product["id"]] = \
                _candidate(row, product, score, method)
        else:
            candidates.append(_candidate(row, product, score, method))

    # Precomputo unico por fila/producto + cache de similitud por par de
    # nombres normalizados (Velocidad #1): el doble bucle ya no re-normaliza.
    row_pre = [_precompute_match(r, True) for r in excel_rows]
    prod_pre = [_precompute_match(p, False) for p in catalog]
    sim_cache = {}

    direct = []
    for ri, row in enumerate(excel_rows):
        rpre = row_pre[ri]
        for pi, product in enumerate(catalog):
            if row["menu_type"] and product["menu_type"] != row["menu_type"]:
                continue
            score = _match_score_fast(rpre, prod_pre[pi], row, product, sim_cache)
            if score >= _SIM_THRESHOLD:
                _offer(direct, row, product, score, "name", rpre, prod_pre[pi])
    resolve_stage(direct, _SIM_THRESHOLD)

    cross_channel = []
    for ri, row in enumerate(excel_rows):
        if not row["menu_type"] or row["row_id"] in ambiguous:
            continue
        rpre = row_pre[ri]
        for pi, product in enumerate(catalog):
            if product["menu_type"] == row["menu_type"] or \
                    product["id"] in review_products:
                continue
            score = _match_score_fast(rpre, prod_pre[pi], row, product, sim_cache)
            if score >= _SIM_THRESHOLD:
                _offer(cross_channel, row, product, score, "other_channel",
                       rpre, prod_pre[pi])
    resolve_stage(cross_channel, _CROSS_CHANNEL_THRESHOLD, _SIM_THRESHOLD)

    if english_variant:
        bilingual = []
        bilingual_cache = {}
        for row in excel_rows:
            if row["row_id"] in ambiguous:
                continue
            for product in catalog:
                if row["menu_type"] and product["menu_type"] != row["menu_type"]:
                    continue
                if product["id"] in review_products:
                    continue
                bkey = (row["display_name"], product["display_name"])
                score = bilingual_cache.get(bkey)
                if score is None:
                    score = bilingual_similarity(
                        row["display_name"], product["display_name"])
                    bilingual_cache[bkey] = score
                if score >= _BILINGUAL_THRESHOLD:
                    _offer(bilingual, row, product, score, "bilingual")
        resolve_stage(bilingual, _BILINGUAL_THRESHOLD)

    pre_veto_ambiguous = set(ambiguous)
    portion_mismatch_rows = set()
    for row_id, group in portion_vetoes.items():
        if row_id in matched_rows:
            continue
        ambiguous.setdefault(row_id, {}).update(group)
        portion_mismatch_rows.add(row_id)
        review_products.update(group)

    matched = []
    for candidate in assignments:
        row, product = candidate["row"], candidate["product"]
        old_price = prices.get(product["id"])
        new_price = row["excel_price"]
        row_prices = row.get("excel_prices") or {}
        current_label_prices, price_changes = {}, []
        outlier_reasons = []
        legacy_labels = []
        for label in sorted(row_prices):
            key = (product["id"], label)
            if key not in prices_by_label:
                # Etiqueta explícita aún no en el catálogo: se propone crearla
                # aparte. JAMÁS usar otra etiqueta (p. ej. el "default" de
                # 90) como destino de un precio "paquete" (120).
                if label in _MVP_LABELS:
                    price_changes.append({
                        "price_label": label,
                        "current_price": None,
                        "excel_price": row_prices[label],
                        "is_new_label": True,
                    })
                else:
                    legacy_labels.append(label)
                continue
            label_old = prices_by_label[key]
            if label_old is None:
                price_changes.append({
                    "price_label": label,
                    "current_price": None,
                    "excel_price": row_prices[label],
                    "is_new_label": True,
                })
                continue
            current_label_prices[label] = label_old
            if abs(label_old - row_prices[label]) > 1e-9:
                change = {
                    "price_label": label,
                    "current_price": label_old,
                    "excel_price": row_prices[label],
                }
                reason = _outlier_reason(label_old, row_prices[label])
                if reason:
                    change["is_outlier"] = True
                    change["outlier_reason"] = reason
                    outlier_reasons.append(reason)
                price_changes.append(change)
        # Compatibilidad heredada SOLO para etiquetas no estándar (ni
        # "default" ni "paquete") en catálogos viejos: nunca entre
        # etiquetas explícitas distintas.
        if legacy_labels and not current_label_prices and not price_changes \
                and old_price is not None and new_price is not None \
                and abs(old_price - new_price) > 1e-9:
            current_label_prices["default"] = old_price
            legacy_change = {
                "price_label": "default",
                "current_price": old_price,
                "excel_price": new_price,
            }
            reason = _outlier_reason(old_price, new_price)
            if reason:
                legacy_change["is_outlier"] = True
                legacy_change["outlier_reason"] = reason
                outlier_reasons.append(reason)
            price_changes.append(legacy_change)
        item = {
            "product_id": product["id"],
            "display_name": product["display_name"],
            "excel_name": row["display_name"],
            "menu_type": product["menu_type"],
            "current_price": old_price,
            "excel_price": new_price,
            "current_prices": current_label_prices,
            "excel_prices": row_prices,
            "price_changes": price_changes,
            "price_differs": bool(price_changes),
            "row_id": row["row_id"],
            "sheet_name": row["sheet_name"],
            "match_score": round(candidate["score"], 4),
            "match_method": candidate["method"],
        }
        if candidate["matched_other_channel"]:
            item["matched_other_channel"] = True
            item["other_channel"] = candidate["other_channel"]
        if outlier_reasons:
            item["is_outlier"] = True
            item["outlier_reason"] = outlier_reasons[0]
            item["needs_confirmation"] = True
        matched.append(item)
    matched.sort(key=lambda m: m["product_id"])

    # Canal con fórmulas sin valor: la hoja está incompleta y ningún
    # platillo de ese canal puede proponerse como baja (sería falsa).
    incomplete_channels = sorted(
        {w["menu_type"] for w in formula_warnings if w["menu_type"]})
    covered = {row["menu_type"] for row in excel_rows if row["menu_type"]}
    to_remove = []
    for product in catalog:
        if product["menu_type"] not in covered:
            continue
        if product["menu_type"] in incomplete_channels:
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
            "excel_prices": row.get("excel_prices") or {},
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
        reason = "portion_mismatch" if (
            row["row_id"] in portion_mismatch_rows
            and row["row_id"] not in pre_veto_ambiguous) else "ambiguous_match"
        excel_portion = _declared_portion(
            row.get("portion"), row.get("display_name")) or (row.get("portion") or "")
        candidates = []
        for cand in options:
            pid = cand["product_id"]
            final_price = prices_by_label.get((pid, "default"))
            if final_price is None:
                final_price = prices.get(pid)
            catalog_portion = _declared_portion(
                cand["product"].get("portion"),
                cand["product"].get("display_name")) or (
                    cand["product"].get("portion") or "")
            candidates.append({
                "product_id": pid,
                "display_name": cand["product"]["display_name"],
                "menu_type": cand["product"]["menu_type"],
                "score": round(cand["score"], 4),
                "match_method": cand["method"],
                "matched_other_channel": cand["matched_other_channel"],
                "other_channel": cand["other_channel"],
                "current_price": prices.get(pid),
                "final_price": final_price,
                "excel_price": row["excel_price"],
                "portion": catalog_portion,
                "section": cand["product"].get("section") or "",
                "excel_name": row["display_name"],
                "sheet_name": row["sheet_name"],
                "row_num": row.get("row_num"),
                "reason": reason,
            })
        ambiguous_matches.append({
            "row_id": row["row_id"],
            "sheet_name": row["sheet_name"],
            "row_num": row.get("row_num"),
            "excel_name": row["display_name"],
            "menu_type": row["menu_type"],
            "reason": reason,
            "excel_price": row["excel_price"],
            "excel_prices": row.get("excel_prices") or {},
            "current_price": prices.get(options[0]["product_id"]) if options else None,
            "final_price": candidates[0]["final_price"] if candidates else None,
            "portion": excel_portion,
            "section": row.get("section") or "",
            "candidates": candidates,
        })
    ambiguous_matches.sort(key=lambda item: (item["sheet_name"], item["row_id"]))

    excluded_by_sheet = {
        s["sheet_name"]: s.get("excluded_no_price_count", 0)
        for s in inspection.get("sheets", [])}
    excluded_total = sum(
        excluded_by_sheet.get(sel.get("sheet_name"), 0) for sel in selected)
    probe_unavailable = any(
        w.get("reason") == "formula_probe_unavailable" for w in formula_warnings)
    summary = {
        "excel_count": len(excel_rows),
        "catalog_count": len(catalog),
        "to_remove_count": len(to_remove),
        "to_add_count": len(to_add),
        "matched_count": len(matched),
        "price_diffs_count": sum(1 for m in matched if m["price_differs"]),
    }
    # Contadores nuevos solo cuando aplican (>0): el contrato histórico del
    # summary (igualdad exacta en tests/pantalla) no cambia en corridas limpias.
    if ambiguous_matches:
        summary["ambiguous_count"] = len(ambiguous_matches)
    if excluded_total:
        summary["excluded_no_price_count"] = excluded_total
    return {
        "ok": True,
        "file_path": str(xlsx_path),
        "file_name": os.path.basename(xlsx_path),
        "sheets": inspection["sheets"],
        "sheet_meta": inspection.get("sheet_meta", {}),
        "available_pages": available_pages,
        "to_remove_candidates": to_remove,
        "to_add_candidates": to_add,
        "matched": matched,
        "ambiguous_matches": ambiguous_matches,
        "ambiguous_count": len(ambiguous_matches),
        "excluded_no_price_count": excluded_total,
        "formula_warnings": formula_warnings,
        "formula_probe_unavailable": probe_unavailable,
        "has_uncached_formulas": bool(formula_warnings),
        "incomplete_channels": incomplete_channels,
        "summary": summary,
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


_AREA_TEXT_TIGHT = (
    "Caja de texto (Area Text) al limite: el platillo nuevo puede quedar "
    "recortado. Si no se ve completo, agranda la caja hacia abajo en Photoshop."
)


def _insert_pos(layer, raw, end_pos):
    """Offset de insercion y aviso para una capa de texto.

    En Area Text (``shape_type == 1``) Photoshop no dibuja los renglones que
    caen debajo de ``bbox.bottom`` (texto recortado que sigue vivo en
    ``EngineData``). Agregar al final de ``raw`` mete el platillo nuevo en esa
    cola invisible, asi que se inserta despues del ultimo renglon visible.
    Devuelve ``(pos, warning)``; sin recorte conocido conserva ``end_pos``.
    """
    eng = (layer.get("text") or {}).get("engine") or {}
    if eng.get("shape_type") != 1:
        return end_pos, None
    try:
        bottom = float((layer.get("bbox") or {}).get("bottom"))
    except (KeyError, TypeError, ValueError):
        return end_pos, None
    if bottom <= 0:
        return end_pos, None
    recs = line_records(layer)
    lines = split_lines(raw)
    if not recs or len(recs) != len(lines):
        return end_pos, None

    def _visual_y(rec):
        return float(rec.get("visual_y", rec.get("y", 0.0)))

    if all(_visual_y(r) <= bottom + 2.0 for r in recs):
        last = recs[-1]
        fits = _visual_y(last) + float(last.get("advance") or 0.0) <= bottom + 2.0
        return end_pos, (None if fits else _AREA_TEXT_TIGHT)
    for i in range(len(recs) - 1, -1, -1):
        if _visual_y(recs[i]) > bottom + 2.0:
            continue
        s, e = lines[i]
        if raw[s:e].strip():
            return e - 1, _AREA_TEXT_TIGHT
    return end_pos, _AREA_TEXT_TIGHT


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
        end_pos = len(raw.rstrip("\r")) - 1
        if end_pos < 0:
            catalog_only.extend(dict(a, reason="empty_dish_layer") for a in items)
            continue
        pos, warning = _insert_pos(dish_layer, raw, end_pos)
        old = raw[pos:pos + 1]
        blocks = []
        for addition in items:
            block = "\r" + _format_title(addition)
            description = str(addition.get("description") or "").strip()
            if description:
                block += "\r" + description
            blocks.append(block)
        fix = {
            "id": f"dish_addition:{dish_idx}:{price_idx}",
            "kind": "dish_addition",
            "template_id": items[0].get("template_id"),
            "layer_index": dish_idx,
            "layer_path": dish_layer.get("path") or "",
            "start": pos,
            "end": pos + 1,
            "old": old,
            "new": old + "".join(blocks),
        }
        if warning:
            fix["area_text_tight"] = True
            fix["warning"] = warning
        text_replacements.append(fix)
        planned += len(items)

        priced = [(a, _price_text(a.get("price"))) for a in items]
        priced = [(a, text) for a, text in priced if text is not None]
        if not priced:
            continue
        price_raw = _raw_text(price_layer)
        price_end = len(price_raw.rstrip("\r")) - 1
        if price_end < 0:
            continue
        price_pos, price_warning = _insert_pos(price_layer, price_raw, price_end)
        has_description = any(str(a.get("description") or "").strip()
                              for a, _text in priced)
        spacers = _spacer_count(price_raw, has_description)
        price_old = price_raw[price_pos:price_pos + 1]
        appended = "".join("\r" * (1 + spacers) + f"${text}"
                           for _a, text in priced)
        fix = {
            "id": f"dish_addition_price:{dish_idx}:{price_idx}",
            "kind": "dish_addition",
            "template_id": items[0].get("template_id"),
            "layer_index": price_idx,
            "layer_path": price_layer.get("path") or "",
            "start": price_pos,
            "end": price_pos + 1,
            "old": price_old,
            "new": price_old + appended,
        }
        if price_warning:
            fix["area_text_tight"] = True
            fix["warning"] = price_warning
        text_replacements.append(fix)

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
def _apply_removals(conn, brand_id, variant_id, removals):
    removed = 0
    dish_removals = []
    history = []
    now = _now()
    for removal in removals or []:
        if not isinstance(removal, dict):
            continue
        product_id = removal.get("product_id")
        product = conn.execute(
            "SELECT id FROM products WHERE id=? AND brand_id=?",
            (product_id, brand_id)).fetchone()
        if product is None:
            continue
        price_rows = conn.execute(
            "SELECT * FROM product_prices WHERE product_id=? AND variant_id=?"
            " AND active_in_variant=1 ORDER BY id",
            (product_id, variant_id)).fetchall()
        if not price_rows:
            continue
        for price_row in price_rows:
            before = dict(price_row)
            conn.execute(
                "UPDATE product_prices SET active_in_variant=0, updated_at=? WHERE id=?",
                (now, price_row["id"]))
            after = dict(conn.execute(
                "SELECT * FROM product_prices WHERE id=?", (price_row["id"],)).fetchone())
            history.append((price_row["id"], before, after))
        # Solo se apaga el platillo completo si ya ninguna sucursal lo conserva.
        still_active = conn.execute(
            "SELECT 1 FROM product_prices WHERE product_id=? AND active_in_variant=1"
            " LIMIT 1", (product_id,)).fetchone()
        conn.execute(
            "UPDATE products SET is_active=?, updated_at=? WHERE id=?",
            (1 if still_active else 0, now, product_id))
        removed += 1
        payload = removal.get("removal_payload")
        if isinstance(payload, dict):
            dish_removals.append(payload)
    if history:
        cur = conn.execute(
            "INSERT INTO change_batches (source_type, description, metadata_json,"
            " created_at) VALUES ('excel_sync','Excel sync dish removals',?,?)",
            (json.dumps({"variant_id": variant_id, "count": len(history)},
                        sort_keys=True), now))
        batch_id = cur.lastrowid
        for price_id, before, after in history:
            conn.execute(
                "INSERT INTO price_history (batch_id, product_price_id, old_price,"
                " new_price, old_raw_price, new_raw_price, change_type,"
                " before_state, after_state, product_created, created_at)"
                " VALUES (?,?,?,?,?,?,'removed',?,?,0,?)",
                (batch_id, price_id, before["final_price"], after["final_price"],
                 before["raw_excel_price"], after["raw_excel_price"],
                 json.dumps(before, sort_keys=True),
                 json.dumps(after, sort_keys=True), now))
    return removed, dish_removals


def _addition_price(addition):
    value = addition.get("price")
    if value is None:
        value = addition.get("excel_price")
    return _price_text(value)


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
        page_name = str(addition.get("page_name") or "")
        section = clean_text(addition.get("section")) or page_name
        now = _now()
        existing = conn.execute(
            "SELECT id, is_active FROM products WHERE brand_id=? AND menu_type=?"
            " AND section=? AND canonical_name=?",
            (brand_id, menu_type, section, canonical)).fetchone()
        if existing is not None:
            product_id = existing["id"]
            if existing["is_active"]:
                has_variant_active = conn.execute(
                    "SELECT 1 FROM product_prices WHERE product_id=? AND variant_id=?"
                    " AND active_in_variant=1 LIMIT 1",
                    (product_id, variant_id)).fetchone()
                if has_variant_active is not None:
                    continue
            conn.execute(
                "UPDATE products SET is_active=1, display_name=?, portion=?,"
                " updated_at=? WHERE id=?",
                (name, clean_text(addition.get("portion")), now, product_id))
        else:
            cur = conn.execute(
                "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
                " display_name, portion, notes, is_active, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,1,?,?)",
                (brand_id, menu_type, section, canonical, name,
                 clean_text(addition.get("portion")), None, now, now))
            product_id = cur.lastrowid
        # Todas las etiquetas del Excel (default y paquete) tienen su fila.
        # Sin excel_prices se cae al precio único previo, como "default".
        label_prices = {}
        raw_prices = addition.get("excel_prices")
        if isinstance(raw_prices, dict):
            for label, value in raw_prices.items():
                price_text = _price_text(value)
                if price_text is not None:
                    label_prices[str(label or "default")] = price_text
        if not label_prices:
            single = _addition_price(addition)
            if single is not None:
                label_prices = {"default": single}
        for label, price in label_prices.items():
            price_row = conn.execute(
                "SELECT id FROM product_prices WHERE product_id=? AND variant_id=?"
                " AND price_label=?", (product_id, variant_id, label)).fetchone()
            if price_row is not None:
                conn.execute(
                    "UPDATE product_prices SET current_price=?, raw_excel_price=?,"
                    " final_price=?, active_in_variant=1, updated_at=? WHERE id=?",
                    (price, price, price, now, price_row["id"]))
            else:
                conn.execute(
                    "INSERT INTO product_prices (product_id, variant_id, price_label,"
                    " current_price, raw_excel_price, final_price, active_in_variant,"
                    " updated_at) VALUES (?,?,?,?,?,?,1,?)",
                    (product_id, variant_id, label, price, price, price, now))
        inserted.append(addition)
    return inserted


def _update_targets(update):
    """``(price_label, precio)`` de una actualización, aceptando 1 o varias etiquetas."""
    raw = update.get("new_prices")
    if isinstance(raw, dict):
        return [(str(label or "default"), value) for label, value in raw.items()]
    changes = update.get("price_changes")
    if isinstance(changes, list) and changes:
        targets = []
        for change in changes:
            if not isinstance(change, dict):
                continue
            value = change.get("new_price")
            if value is None:
                value = change.get("excel_price")
            targets.append((str(change.get("price_label") or "default"), value))
        if targets:
            return targets
    raw_excel = update.get("excel_prices")
    if isinstance(raw_excel, dict):
        return [(str(label or "default"), value) for label, value in raw_excel.items()]
    value = update.get("new_price")
    if value is None:
        value = update.get("excel_price")
    return [(str(update.get("price_label") or "default"), value)]


def _apply_price_updates(conn, brand_id, variant_id, updates,
                         confirm_outliers=None):
    """Aplica precios; devuelve ``(aplicados, rechazados_outlier)``.

    Sin confirmación explícita (``confirm_outlier=True`` por actualización o
    ``confirm_outliers`` global/por producto) ningún precio extremo pisa la
    BD: queda en la lista de rechazados para reportarlo (E1).
    """
    applied = []
    rejected = []
    now = _now()
    for update in updates or []:
        if not isinstance(update, dict):
            continue
        product_id = update.get("product_id")
        if product_id is None:
            continue
        product = conn.execute("SELECT id FROM products WHERE id=? AND brand_id=?",
                               (product_id, brand_id)).fetchone()
        if product is None:
            continue
        for price_label, new_value in _update_targets(update):
            new_price = _price_text(new_value)
            if new_price is None:
                continue
            price_label = str(price_label or "default").strip() or "default"
            price_row = conn.execute(
                "SELECT * FROM product_prices WHERE product_id=?"
                " AND variant_id=? AND price_label=?",
                (product_id, variant_id, price_label)).fetchone()
            if price_row is None:
                # Upsert: etiqueta explícita nueva (p. ej. "paquete") sin
                # tocar ninguna otra fila. Historial "added" para que el
                # rollback la borre, como en repository/importer.
                cur = conn.execute(
                    "INSERT INTO product_prices (product_id, variant_id, price_label,"
                    " current_price, raw_excel_price, final_price, active_in_variant,"
                    " updated_at) VALUES (?,?,?,?,?,?,1,?)",
                    (product_id, variant_id, price_label, new_price, new_price,
                     new_price, now))
                after = dict(conn.execute(
                    "SELECT * FROM product_prices WHERE id=?",
                    (cur.lastrowid,)).fetchone())
                applied.append((cur.lastrowid, None, after, "added"))
                continue
            before = dict(price_row)
            # No-op idempotente (C4): precio efectivo ya igual al pedido.
            effective = _effective_price_value(price_row)
            if effective is not None and int(price_row["active_in_variant"] or 0) == 1 \
                    and abs(effective - _to_float(new_price)) <= 1e-9:
                continue
            confirmed = confirm_outliers is True \
                or update.get("confirm_outlier") is True \
                or (isinstance(confirm_outliers, (set, frozenset, list, tuple))
                    and product_id in confirm_outliers)
            reason = _outlier_reason(effective, _to_float(new_price)) \
                if effective is not None else None
            if reason and not confirmed:
                rejected.append({
                    "product_id": product_id,
                    "price_label": price_label,
                    "current_price": effective,
                    "excel_price": _to_float(new_price),
                    "new_price": _to_float(new_price),
                    "is_outlier": True,
                    "outlier_reason": reason,
                    "reason": reason,
                })
                continue
            # current_price (precio original) se conserva; cambian
            # final_price y raw_excel_price con el precio del Excel.
            conn.execute(
                "UPDATE product_prices SET final_price=?, raw_excel_price=?,"
                " active_in_variant=1, updated_at=? WHERE id=?",
                (new_price, new_price, now, price_row["id"]))
            after = dict(conn.execute(
                "SELECT * FROM product_prices WHERE id=?", (price_row["id"],)).fetchone())
            applied.append((price_row["id"], before, after, "excel_sync"))
    if not applied:
        return 0, rejected
    cur = conn.execute(
        "INSERT INTO change_batches (source_type, description, metadata_json,"
        " created_at) VALUES ('excel_sync','Excel sync price updates',?,?)",
        (json.dumps({"variant_id": variant_id, "count": len(applied)},
                    sort_keys=True), now))
    batch_id = cur.lastrowid
    for price_id, before, after, change_type in applied:
        conn.execute(
            "INSERT INTO price_history (batch_id, product_price_id, old_price,"
            " new_price, old_raw_price, new_raw_price, change_type,"
            " before_state, after_state, product_created, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,0,?)",
            (batch_id, price_id,
             (before["final_price"] if before["final_price"] not in (None, "")
              else before["current_price"]) if before else None,
             after["final_price"],
             before["raw_excel_price"] if before else None,
             after["raw_excel_price"], change_type,
             json.dumps(before, sort_keys=True) if before else None,
             json.dumps(after, sort_keys=True), now))
    return len(applied), rejected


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
            "price": _addition_price(a),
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


def _confirmed_outlier_ids(decisions):
    """``True`` (todos) o conjunto de ``product_id`` confirmados como outlier."""
    raw = None
    if isinstance(decisions, dict):
        for key in ("confirmed_outliers", "confirm_outliers", "confirm_outlier"):
            if decisions.get(key) is not None:
                raw = decisions.get(key)
                break
    if raw is True:
        return True
    ids = set()
    if isinstance(raw, (list, tuple, set, frozenset)):
        for item in raw:
            if isinstance(item, dict):
                pid = item.get("product_id")
                if pid is not None:
                    ids.add(pid)
            elif item is not None:
                ids.add(item)
    return ids


def _ambiguous_resolution_updates(decisions):
    """Convierte ``ambiguous_resolutions`` en actualizaciones de precio (E3).

    Valida asignación única: un producto no puede recibir dos filas y una
    fila no puede ir a dos productos; lo duplicado se rechaza y se reporta.
    Devuelve ``(updates, rechazadas)``.
    """
    raw = decisions.get("ambiguous_resolutions") if isinstance(decisions, dict) else None
    updates, rejected = [], []
    seen_products, seen_rows = {}, {}
    for resolution in raw or []:
        if not isinstance(resolution, dict):
            rejected.append({"reason": "invalid_resolution", "resolution": resolution})
            continue
        product_id = resolution.get("product_id")
        price = resolution.get("excel_price")
        if price is None:
            price = resolution.get("new_price")
        if price is None:
            price = resolution.get("price")
        has_multi = isinstance(resolution.get("excel_prices"), dict) \
            or isinstance(resolution.get("new_prices"), dict) \
            or isinstance(resolution.get("price_changes"), list)
        row_id = resolution.get("row_id")
        if product_id is None or (price is None and not has_multi):
            rejected.append({
                "product_id": product_id, "row_id": row_id,
                "reason": "invalid_resolution",
            })
            continue
        if product_id in seen_products:
            rejected.append({
                "product_id": product_id, "row_id": row_id,
                "reason": "duplicate_product_assignment",
            })
            continue
        if row_id is not None and row_id in seen_rows \
                and seen_rows[row_id] != product_id:
            rejected.append({
                "product_id": product_id, "row_id": row_id,
                "reason": "duplicate_row_assignment",
            })
            continue
        seen_products[product_id] = row_id
        if row_id is not None:
            seen_rows[row_id] = product_id
        update = dict(resolution)
        update["product_id"] = product_id
        if price is not None and update.get("excel_price") is None \
                and update.get("new_price") is None \
                and not isinstance(update.get("excel_prices"), dict):
            update["excel_price"] = price
        updates.append(update)
    return updates, rejected


def apply_excel_sync_decisions(db_path: str, brand_id: int, variant_id: int,
                               decisions: dict) -> dict:
    """Aplica quitar/agregar/precio en una sola transacción y planea el arte."""
    decisions = decisions or {}
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    pending_rows: list = []
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        removed, dish_removals = _apply_removals(
            conn, brand_id, variant_id, decisions.get("removals"))
        inserted = _apply_additions(
            conn, brand_id, variant_id, decisions.get("additions"))
        resolution_updates, rejected_resolutions = \
            _ambiguous_resolution_updates(decisions)
        _all_updates = list(decisions.get("price_updates") or []) \
            + resolution_updates
        prices_updated, rejected_outliers = _apply_price_updates(
            conn, brand_id, variant_id, _all_updates,
            _confirmed_outlier_ids(decisions))
        # A2: las operaciones de arte se planean y se encolan duraderas en
        # la MISMA transacción que el catálogo (atómico: o todo o nada).
        text_fixes, added_in_art, added_catalog_only = _plan_additions_in_art(
            conn, inserted)
        ensure_pending_art_ops_table(conn)
        _ops = []
        for _payload in dish_removals or []:
            if isinstance(_payload, dict):
                _ops.append({"op_type": "dish_removal", "payload": dict(_payload),
                             "brand_id": brand_id, "variant_id": variant_id,
                             "template_id": _payload.get("template_id")})
        for _fix in text_fixes or []:
            if isinstance(_fix, dict):
                _ops.append({"op_type": "text_fix", "payload": dict(_fix),
                             "brand_id": brand_id, "variant_id": variant_id,
                             "template_id": _fix.get("template_id")})
        pending_rows = enqueue_pending_art_ops(conn, _ops) if _ops else []
        conn.execute("COMMIT")
    except Exception as exc:  # noqa: BLE001 - se reporta, nunca se deja a medias
        try:
            conn.execute("ROLLBACK")
        except Exception:  # noqa: BLE001
            pass
        conn.close()
        logger.debug("No se pudieron aplicar los cambios de Excel: %s", exc)
        if isinstance(exc, sqlite3.OperationalError) and any(
            tok in str(exc).lower() for tok in ("locked", "busy")
        ):
            return {"ok": False, "error": (
                "Otra ventana de AutoCarta está usando este archivo; "
                "ciérrala e inténtalo de nuevo.")}
        return {"ok": False, "error": (
            "No se pudieron aplicar los cambios y no quedó nada guardado. "
            "Vuelve a comparar el Excel e inténtalo de nuevo.")}

    conn.close()
    # Cada payload devuelto lleva su op_id de la cola (compatibilidad JS).
    dish_removals = [dict(p) if isinstance(p, dict) else p
                     for p in (dish_removals or [])]
    _op_id_by_dedupe = {r["dedupe_key"]: r["op_id"] for r in pending_rows}
    for _fix in text_fixes or []:
        if isinstance(_fix, dict):
            _fix["op_id"] = _op_id_by_dedupe.get(
                make_dedupe_key("text_fix", _fix), _fix.get("op_id", ""))
    for _payload in dish_removals:
        if isinstance(_payload, dict):
            _payload["op_id"] = _op_id_by_dedupe.get(
                make_dedupe_key("dish_removal", _payload), _payload.get("op_id", ""))
    return {
        "ok": True,
        "summary": {
            "removed": removed,
            "added": len(inserted),
            "added_in_art": added_in_art,
            "added_catalog_only": added_catalog_only,
            "prices_updated": prices_updated,
        },
        "rejected_outliers": rejected_outliers,
        "outliers_rejected_count": len(rejected_outliers),
        "rejected_ambiguous_resolutions": rejected_resolutions,
        "dish_removals": dish_removals,
        "text_fixes": text_fixes,
        # Alias que espera el frontend (misma lista, sin duplicar trabajo).
        "art_dish_removals": dish_removals,
        "art_text_fixes": text_fixes,
        "pending_art_ops": pending_rows,
    }
