"""Orden espacial unico: arriba->abajo dentro de cada columna, columnas
izquierda->derecha (nunca corte ciego en ``ancho / 2`` ni orden alfabetico
de pagina ``Pag 1, Pag 11, Pag 3``).

Validado contra Hospitales Impares (ancho 2598: columna izq. x~861..1120,
der. x~2050..2302; hueco entre columnas ~900-1200 px, variacion dentro de
la columna <260 px) y Nonna/MVC (x~1112 vs x~2186 en ancho 2575).
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

_PAGE_NUM_RE = re.compile(r"(?:pag|p[aá]gina)\s*[-_]*\s*0*(\d+)", re.IGNORECASE)

__all__ = [
    "natural_page_sort_key",
    "detect_column_assignments",
    "compute_page_visual_order",
    "assign_visual_orders",
]


def natural_page_sort_key(label: str) -> tuple[int, int, str]:
    """``Pag 1 < Pag 2 < ... < Pag 10 < Pag 11``; sin numero va al final."""
    text = str(label or "")
    match = _PAGE_NUM_RE.search(text)
    if match:
        return (0, int(match.group(1)), text.lower())
    return (1, 0, text.lower())


def _finite(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def detect_column_assignments(
        xs: list[float], page_width: float | None = None) -> list[int]:
    """Clustering 1D por huecos: un hueco >= threshold abre columna nueva.

    ``threshold = max(120.0, 0.14 * ref)`` en espacio de pixeles, donde
    ``ref`` es ``page_width`` o, sin el, el span de las ``x``. En espacio
    normalizado (ref <= 120, p. ej. 0..1) el piso de 120 px no aplica:
    ``threshold = 0.14 * ref``.
    """
    values = [_finite(x) for x in xs]
    unique = sorted({v for v in values if v is not None})
    if not unique:
        return [0] * len(values)
    width = _finite(page_width)
    ref = width if width and width > 0 else (unique[-1] - unique[0])
    if ref > 120.0:
        threshold = max(120.0, 0.14 * ref)
    else:
        threshold = 0.14 * ref
    col_of: dict[float, int] = {}
    col = 0
    prev = None
    for value in unique:
        if prev is not None and value - prev >= threshold:
            col += 1
        col_of[value] = col
        prev = value
    last_col = col + 1  # sin x utilizable: despues de todas las columnas
    return [col_of[v] if v is not None else last_col for v in values]


def _as_dict(value) -> dict:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _box_xy(box) -> tuple[float | None, float | None]:
    """(centro x, top y) de una caja dict ``left/top/...`` o lista ``[x0,y0,x1,y1]``."""
    if isinstance(box, (list, tuple)):
        if len(box) >= 3 and len(box) >= 4:
            x0, x1 = _finite(box[0]), _finite(box[2])
            top = _finite(box[1])
            center_x = (x0 + x1) / 2.0 if x0 is not None and x1 is not None else x0
            return center_x, top
        if box:
            return _finite(box[0]), _finite(box[1]) if len(box) > 1 else None
        return None, None
    if not isinstance(box, dict):
        return None, None
    left, right = _finite(box.get("left")), _finite(box.get("right"))
    top, bottom = _finite(box.get("top")), _finite(box.get("bottom"))
    if left is None:
        left = _finite(box.get("x"))
    if top is None:
        top = _finite(box.get("y"))
    if right is None and left is not None and _finite(box.get("w")) is not None:
        right = left + float(box["w"])
    center_x = (left + right) / 2.0 if left is not None and right is not None else left
    return center_x, top


def _first_num(sources: list[dict], keys: tuple[str, ...]) -> float | None:
    for src in sources:
        for key in keys:
            if isinstance(src, dict) and src.get(key) is not None:
                value = _finite(src.get(key))
                if value is not None:
                    return value
    return None


def _extract_xy(item: dict) -> tuple[float | None, float | None]:
    """(x, y) del renglon/precio: primero ``line_x``/``line_y`` del renglon;
    si faltan, centro x / top de la caja de precio (``layer_bbox``).

    La caja de precio distingue columna izq./der. aunque el renglon no
    traiga ``line_x`` (caso real: ``bbox_json`` de matcher/Hospitales).
    """
    bj = _as_dict(item.get("bbox_json"))
    boxes = [bj.get("layer_bbox"), bj.get("bbox"),
             item.get("layer_bbox"), item.get("bbox"), item.get("price_bbox")]
    box_xys = [_box_xy(box) for box in boxes if box is not None]
    x = _first_num([item, bj], ("line_x", "line_left", "x"))
    if x is None:
        x = _first_num([item], ("_x",))
    if x is None and box_xys:
        x = box_xys[0][0]
    y = _first_num([item, bj], ("line_y", "line_top", "y"))
    if y is None:
        y = _first_num([item], ("_y",))
    if y is None:
        y = _first_num([bj], ("price_visual_y", "price_y"))
    if y is None and box_xys:
        y = box_xys[0][1]
    if y is None:
        y = _first_num([item, bj], ("visual_y", "_visual_y", "line_index"))
    return x, y


def _id_key(item: dict) -> tuple[int, float, str]:
    for key in ("id", "slot_id", "product_id"):
        value = item.get(key)
        if value is not None:
            number = _finite(value)
            if number is not None:
                return (0, number, "")
            return (1, 0.0, str(value))
    return (2, 0.0, "")


def _identity(item: dict) -> Any:
    for key in ("id", "slot_id", "slot_key"):
        value = item.get(key)
        if value is not None:
            return value
    return ("__obj__", id(item))


def compute_page_visual_order(
        items: list[dict], page_width: float | None = None) -> list[dict]:
    """Items de UNA pagina ordenados: columna, ``y``, ``x``, ``token_start``, ``id``.

    No muta la lista original (devuelve una nueva con los mismos dicts).
    """
    items = list(items)
    if len(items) < 2:
        return items
    coords = [_extract_xy(item) for item in items]
    cols = detect_column_assignments([c[0] for c in coords], page_width)

    def sort_key(pair):
        idx, item = pair
        x, y = coords[idx]
        token = _finite(item.get("token_start"))
        return (
            cols[idx],
            y if y is not None else float("inf"),
            x if x is not None else float("inf"),
            token if token is not None else float("inf"),
            _id_key(item),
        )

    return [item for _idx, item in sorted(enumerate(items), key=sort_key)]


def assign_visual_orders(
        slots: list[dict], page_width: float | None = None) -> dict[Any, int]:
    """Rango global ``0..N-1``: paginas en orden natural y, dentro de cada
    una, el orden espacial por columnas."""
    by_page: dict[str, list[dict]] = {}
    for slot in slots or []:
        page = str(slot.get("page_name") or slot.get("page") or "")
        by_page.setdefault(page, []).append(slot)
    ranks: dict[Any, int] = {}
    rank = 0
    for page in sorted(by_page, key=natural_page_sort_key):
        for slot in compute_page_visual_order(by_page[page], page_width):
            ranks[_identity(slot)] = rank
            rank += 1
    return ranks
