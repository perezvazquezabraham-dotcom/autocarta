"""Fase D — Ligas geométricas Plato↔Precio.

Modelo de datos, solver de espaciado y detector de colisiones para la
funcionalidad "Ligas" del diseñador: cada línea de plato queda ligada a su
precio para que un movimiento vertical o un reajuste de interlineado se
propague a ambas columnas sin deriva (0 px de desajuste).

Funciones puras: ninguna muta su entrada, todas devuelven copias/dicts nuevos.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass, field, replace
from typing import Any

BBox = dict[str, Any]

_BBOX_KEYS = ("top", "left", "bottom", "right")
_LINKS_TABLE = "price_link_groups"
_PRICE_TEXT_NOISE = {
    "ind", "paq", "ml", "g", "kg", "lt", "l", "oz", "cc",
    "pza", "pz", "pieza", "piezas", "onza", "onzas",
}


@dataclass
class LinkPair:
    slot_id: int
    dish_label: str
    dish_layer_index: int
    price_layer_index: int
    line_index: int
    dish_bbox: BBox
    price_bbox: BBox
    dx_offset: float = 0.0
    dy_offset: float = 0.0
    locked: bool = True
    price_dx_offset: float = 0.0
    price_dy_offset: float = 0.0


@dataclass
class LinkGroup:
    group_id: str
    template_id: int
    page_slug: str
    pairs: list[LinkPair]
    spacing_delta_px: float = 0.0
    dish_baseline_deltas: list[float] = field(default_factory=list)
    price_baseline_deltas: list[float] = field(default_factory=list)


def _as_int(value, default: int) -> int:
    return default if value is None else int(value)


def compute_group_dy_base(group: LinkGroup) -> float:
    if not group.pairs:
        return 0.0
    head = min(group.pairs, key=lambda p: (p.line_index, p.slot_id))
    return float(head.dy_offset or 0.0) - float(head.line_index or 0) * float(
        group.spacing_delta_px or 0.0)


def _normalized_layer_path(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _words(text: str) -> list[str]:
    return [
        word.casefold() for word in re.findall(r"[^\W\d_]+", text, flags=re.UNICODE)
        if word.casefold() not in _PRICE_TEXT_NOISE
    ]


def _slot_line_texts(layer: dict, slot: dict) -> list[str]:
    """Líneas que el slot reclama; el desbordamiento oculto de Photoshop no cuenta."""
    text = str(layer.get("original_text") or layer.get("text") or "")
    lines = re.split(r"\r\n|\r|\n", text)
    index = slot.get("line_index")
    if index is not None:
        try:
            index = int(index)
        except (TypeError, ValueError):
            index = None
        if index is not None and 0 <= index < len(lines):
            return [lines[index]]
    context = str(slot.get("expected_line_context") or "").strip()
    if context:
        return [line for line in lines if context in line]
    return []


def is_integrated_price_layer(layer: dict, pair: LinkPair | None = None) -> bool:
    slots = list(layer.get("slots") or [])
    layer_index = layer.get("layer_index")
    layer_path = _normalized_layer_path(layer.get("layer_path"))
    if pair is not None:
        matching = [
            slot for slot in slots
            if _as_int(slot.get("layer_index"), pair.price_layer_index) == pair.price_layer_index
            and _as_int(slot.get("line_index"), pair.line_index) == pair.line_index
        ]
        if matching:
            slots = matching
        if pair.dish_layer_index >= 0 and pair.dish_layer_index == pair.price_layer_index:
            return True
    if any(bool(slot.get("is_inline")) for slot in slots):
        return True
    if pair is not None and pair.dish_layer_index >= 0:
        return False
    same_layer = False
    for slot in slots:
        dish_index = _as_int(slot.get("dish_layer_index"), -1)
        price_index = _as_int(
            layer_index if layer_index is not None else slot.get("layer_index"), -1)
        if dish_index >= 0 and price_index >= 0:
            if dish_index != price_index:
                return False
            same_layer = True
        dish_path = _normalized_layer_path(slot.get("dish_layer_path"))
        price_path = _normalized_layer_path(slot.get("layer_path")) or layer_path
        if dish_path and price_path:
            if dish_path != price_path:
                return False
            same_layer = True
    text = str(layer.get("original_text") or layer.get("text") or "")
    if same_layer:
        return bool(_words(text))
    claimed = [line for slot in slots for line in _slot_line_texts(layer, slot)]
    if claimed:
        # Solo las líneas de los slots activos: las columnas de precio con texto
        # desbordado (p. ej. "crema batida y caramelo.") siguen siendo precio.
        return bool(_words("\r".join(claimed)))
    return len(_words(text)) >= 2


def _bbox_top(bbox: BBox):
    try:
        return float(bbox.get("top"))
    except (AttributeError, TypeError, ValueError):
        return None


def _valid_bbox(bbox: BBox) -> bool:
    return isinstance(bbox, dict) and all(k in bbox for k in _BBOX_KEYS)


def _shift_bbox(bbox: BBox, dy: float = 0.0, dx: float = 0.0) -> BBox:
    """Traslada una caja top/left/bottom/right; {} se conserva sin geometría."""
    if not bbox:
        return {}
    out = dict(bbox)
    for key in ("top", "bottom"):
        if key in out:
            out[key] = float(out[key]) + dy
    for key in ("left", "right"):
        if key in out:
            out[key] = float(out[key]) + dx
    return out


def _baseline_deltas_from_pairs(pairs: list[LinkPair], kind: str) -> list[float]:
    key = "dish_bbox" if kind == "dish" else "price_bbox"
    tops = []
    for pair in sorted(pairs, key=lambda p: (p.line_index, p.slot_id)):
        top = _bbox_top(getattr(pair, key))
        if top is not None:
            tops.append(top)
    return [round(tops[i] - tops[i - 1], 4) for i in range(1, len(tops))]


def build_link_groups_from_manifest(manifest_page: dict) -> list[LinkGroup]:
    """Construye los grupos de ligas de una página del manifest compilado."""
    template = manifest_page.get("template") or {}
    template_id = _as_int(manifest_page.get("template_id", template.get("id")), 0)
    slug = str(manifest_page.get("slug") or "")

    groups = []
    for layer in manifest_page.get("price_layers") or []:
        if layer.get("visible") is False:
            continue
        price_index = _as_int(layer.get("layer_index"), -1)
        price_bbox = dict(layer.get("bbox") or {})
        raw_slots = layer.get("slots") or [None]
        visible_slots = [slot for slot in raw_slots
                         if not isinstance(slot, dict) or slot.get("visible") is not False]
        if not visible_slots:
            continue
        pairs = []
        for n, slot in enumerate(raw_slots):
            if isinstance(slot, dict) and slot.get("visible") is False:
                continue
            slot = slot or {}
            pairs.append(LinkPair(
                slot_id=_as_int(slot.get("id"), n),
                dish_label=str(slot.get("matched_dish_text")
                               or slot.get("dish_layer_path")
                               or slot.get("layer_name")
                               or slot.get("price_label")
                               or ""),
                dish_layer_index=_as_int(slot.get("dish_layer_index"), -1),
                price_layer_index=price_index,
                line_index=_as_int(slot.get("line_index"), n),
                dish_bbox=dict(slot.get("dish_bbox") or slot.get("bbox") or {}),
                price_bbox=dict(price_bbox),
            ))
        calibration = layer.get("calibration") or {}
        price_deltas = [float(d) for d in (calibration.get("baseline_deltas") or [])]
        groups.append(LinkGroup(
            group_id="ligas:%s:%s" % (slug, price_index),
            template_id=template_id,
            page_slug=slug,
            pairs=pairs,
            dish_baseline_deltas=_baseline_deltas_from_pairs(pairs, "dish"),
            price_baseline_deltas=price_deltas
            or _baseline_deltas_from_pairs(pairs, "price"),
        ))
    return groups


def apply_linked_move(group: LinkGroup, slot_id: int, delta_y: float,
                      delta_x_price: float = 0.0) -> LinkGroup:
    """Mueve el plato y, si está ligado, su precio el mismo ``delta_y``.

    ``delta_x_price`` ajusta en horizontal la columna de precio de forma
    independiente (con o sin liga vertical). El grupo original no se modifica.
    """
    dy, dx = float(delta_y), float(delta_x_price)
    moved = []
    for pair in group.pairs:
        if pair.slot_id != slot_id:
            moved.append(replace(pair))
            continue
        price_bbox = pair.price_bbox
        if pair.locked:
            price_bbox = _shift_bbox(price_bbox, dy=dy, dx=dx)
        elif dx:
            price_bbox = _shift_bbox(price_bbox, dx=dx)
        moved.append(replace(
            pair,
            dish_bbox=_shift_bbox(pair.dish_bbox, dy=dy),
            price_bbox=price_bbox,
            dy_offset=pair.dy_offset + dy,
            dx_offset=pair.dx_offset + dx,
        ))
    return replace(group, pairs=moved)


def apply_group_spacing(group: LinkGroup, spacing_delta_px: float) -> dict:
    """Recalcula offsets y ``baseline_deltas`` al cambiar el interlineado.

    Cada línea ``k`` se desplaza ``k * spacing_delta_px`` en AMBAS columnas,
    por lo que la deriva Plato↔Precio es siempre 0 px. Devuelve los offsets
    por par, los deltas sincronizados y el ``LinkGroup`` resultante.
    """
    step_px = float(spacing_delta_px)
    dish_base = group.dish_baseline_deltas or _baseline_deltas_from_pairs(group.pairs, "dish")
    price_base = group.price_baseline_deltas or _baseline_deltas_from_pairs(group.pairs, "price")
    dish_deltas = [round(d + step_px, 4) for d in dish_base]
    price_deltas = [round(d + step_px, 4) for d in price_base]

    pair_offsets, pair_dy_deltas, new_pairs = [], [], []
    for pair in group.pairs:
        step = pair.line_index * step_px
        pair_dy_deltas.append(step)
        pair_offsets.append({
            "slot_id": pair.slot_id,
            "line_index": pair.line_index,
            "dish_dy_delta": step,
            "price_dy_delta": step,
            "dish_dy_offset": pair.dy_offset + step,
            "price_dy_offset": pair.dy_offset + step,
            "dx_offset": pair.dx_offset,
        })
        new_pairs.append(replace(
            pair,
            dish_bbox=_shift_bbox(pair.dish_bbox, dy=step),
            price_bbox=_shift_bbox(pair.price_bbox, dy=step),
            dy_offset=pair.dy_offset + step,
        ))

    new_group = replace(
        group,
        pairs=new_pairs,
        spacing_delta_px=group.spacing_delta_px + step_px,
        dish_baseline_deltas=dish_deltas,
        price_baseline_deltas=price_deltas,
    )
    return {
        "spacing_delta_px": step_px,
        "pair_offsets": pair_offsets,
        "pair_dy_deltas": pair_dy_deltas,
        "baseline_deltas": {"dish": dish_deltas, "price": price_deltas},
        "dish_baseline_deltas": dish_deltas,
        "price_baseline_deltas": price_deltas,
        "group": new_group,
    }


def detect_collisions(group: LinkGroup, min_margin_px: float = 6.0) -> list[dict]:
    """Detecta solapes (error) y huecos menores que ``min_margin_px`` (warning).

    Cada caja lleva el indice de su par y se ignoran las comparaciones dentro
    del mismo par: un platillo nunca choca con su propio precio, ni cuando
    ``dish_box == price_box`` (capas integradas) ni con ``slot_id`` repetido.
    """
    margin = float(min_margin_px)
    boxes = []
    for pair_idx, pair in enumerate(group.pairs):
        for kind in ("dish", "price"):
            bbox = getattr(pair, kind + "_bbox")
            if _valid_bbox(bbox):
                boxes.append((pair_idx, pair.slot_id, kind, bbox))

    collisions = []
    for i, (pair_idx_a, slot_a, kind_a, a) in enumerate(boxes):
        for pair_idx_b, slot_b, kind_b, b in boxes[i + 1:]:
            if pair_idx_a == pair_idx_b:
                continue
            overlap_x = min(float(a["right"]), float(b["right"])) - max(float(a["left"]), float(b["left"]))
            overlap_y = min(float(a["bottom"]), float(b["bottom"])) - max(float(a["top"]), float(b["top"]))
            gap_x = max(float(a["left"]) - float(b["right"]), float(b["left"]) - float(a["right"]))
            gap_y = max(float(a["top"]) - float(b["bottom"]), float(b["top"]) - float(a["bottom"]))
            base = {
                "slot_id_a": slot_a, "kind_a": kind_a,
                "slot_id_b": slot_b, "kind_b": kind_b,
            }
            if overlap_x > 0 and overlap_y > 0:
                collisions.append({
                    **base,
                    "severity": "error",
                    "overlap_px": round(min(overlap_x, overlap_y), 4),
                    "overlap_x_px": round(overlap_x, 4),
                    "overlap_y_px": round(overlap_y, 4),
                    "gap_px": 0.0,
                })
            else:
                gap = max(gap_x, gap_y)
                if gap < margin:
                    collisions.append({
                        **base,
                        "severity": "warning",
                        "overlap_px": 0.0,
                        "gap_px": round(gap, 4),
                    })
    return collisions


def _group_to_dict(group: LinkGroup) -> dict:
    return asdict(group)


def _group_from_dict(data: dict) -> LinkGroup:
    pairs = []
    for raw in data["pairs"]:
        pair = dict(raw)
        pair["price_dx_offset"] = float(pair.get("price_dx_offset") or 0.0)
        pair["price_dy_offset"] = float(pair.get("price_dy_offset") or 0.0)
        pairs.append(LinkPair(**pair))
    return LinkGroup(
        group_id=data["group_id"],
        template_id=int(data["template_id"]),
        page_slug=data["page_slug"],
        pairs=pairs,
        spacing_delta_px=float(data.get("spacing_delta_px", 0.0)),
        dish_baseline_deltas=list(data.get("dish_baseline_deltas") or []),
        price_baseline_deltas=list(data.get("price_baseline_deltas") or []),
    )


def ensure_links_table(conn) -> None:
    """Crea la tabla de ligas de forma idempotente."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS %s ("
        "group_id TEXT NOT NULL, "
        "template_id INTEGER NOT NULL, "
        "page_slug TEXT NOT NULL, "
        "payload_json TEXT NOT NULL, "
        "PRIMARY KEY (template_id, page_slug, group_id))" % _LINKS_TABLE
    )
    conn.commit()


def save_link_group(conn, group: LinkGroup) -> None:
    """Guarda (o reemplaza) un grupo; idempotente por clave primaria."""
    ensure_links_table(conn)
    payload = json.dumps(_group_to_dict(group), ensure_ascii=False, sort_keys=True)
    conn.execute(
        "INSERT OR REPLACE INTO %s (group_id, template_id, page_slug, payload_json) "
        "VALUES (?, ?, ?, ?)" % _LINKS_TABLE,
        (group.group_id, int(group.template_id), group.page_slug, payload),
    )
    conn.commit()


def load_link_groups(conn, template_id: int, page_slug: str) -> list[LinkGroup]:
    """Carga todos los grupos de una plantilla/página."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_LINKS_TABLE,)
    ).fetchone()
    if not exists:
        return []
    rows = conn.execute(
        "SELECT payload_json FROM %s WHERE template_id=? AND page_slug=? "
        "ORDER BY group_id" % _LINKS_TABLE,
        (int(template_id), page_slug),
    ).fetchall()
    return [_group_from_dict(json.loads(row[0])) for row in rows]


def snapshot_link_groups(conn, template_id: int, page_slug: str) -> list[dict]:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (_LINKS_TABLE,)
    ).fetchone()
    if not exists:
        return []
    rows = conn.execute(
        "SELECT payload_json FROM %s WHERE template_id=? AND page_slug=? "
        "ORDER BY group_id" % _LINKS_TABLE,
        (int(template_id), page_slug),
    ).fetchall()
    return [json.loads(row[0]) for row in rows]


def restore_link_groups(conn, template_id: int, page_slug: str,
                        snapshot: list[dict]) -> None:
    ensure_links_table(conn)
    conn.execute(
        "DELETE FROM %s WHERE template_id=? AND page_slug=?" % _LINKS_TABLE,
        (int(template_id), page_slug),
    )
    for data in snapshot:
        group = _group_from_dict(data)
        payload = json.dumps(_group_to_dict(group), ensure_ascii=False, sort_keys=True)
        conn.execute(
            "INSERT OR REPLACE INTO %s (group_id, template_id, page_slug, payload_json) "
            "VALUES (?, ?, ?, ?)" % _LINKS_TABLE,
            (group.group_id, int(group.template_id), group.page_slug, payload),
        )
    conn.commit()


def _pair_by_slot(group: LinkGroup, slot_id: int) -> LinkPair | None:
    return next((p for p in group.pairs if int(p.slot_id) == int(slot_id)), None)


def _replace_pair(group: LinkGroup, slot_id: int, **changes) -> LinkGroup:
    pairs = []
    for pair in group.pairs:
        pairs.append(replace(pair, **changes) if int(pair.slot_id) == int(slot_id) else replace(pair))
    return replace(group, pairs=pairs)


def apply_pair_move(group: LinkGroup, slot_id: int, delta_x: float = 0.0,
                    delta_y: float = 0.0, move_price_with_x: bool = True) -> LinkGroup:
    """Mueve un solo par: plato en (dx,dy) y precio en X solo si se liga."""
    pair = _pair_by_slot(group, slot_id)
    if pair is None:
        return replace(group, pairs=[replace(p) for p in group.pairs])
    dx, dy = float(delta_x), float(delta_y)
    price_bbox = pair.price_bbox
    if (dx and move_price_with_x) or (dy and pair.locked):
        price_bbox = _shift_bbox(price_bbox, dy=dy if pair.locked else 0.0,
                                 dx=dx if move_price_with_x else 0.0)
    return _replace_pair(
        group, slot_id,
        dish_bbox=_shift_bbox(pair.dish_bbox, dy=dy, dx=dx),
        price_bbox=price_bbox,
        dx_offset=pair.dx_offset + dx,
        dy_offset=pair.dy_offset + dy,
        price_dx_offset=pair.price_dx_offset - (dx if not move_price_with_x else 0.0),
    )


def apply_price_x_move(group: LinkGroup, slot_id: int,
                       delta_x_price: float) -> LinkGroup:
    """Mueve solo la X del precio de un par; su Y sigue ligada al plato."""
    pair = _pair_by_slot(group, slot_id)
    if pair is None:
        return replace(group, pairs=[replace(p) for p in group.pairs])
    return _replace_pair(
        group, slot_id,
        price_bbox=_shift_bbox(pair.price_bbox, dx=float(delta_x_price)),
        price_dx_offset=pair.price_dx_offset + float(delta_x_price),
    )


def set_pair_offsets(group: LinkGroup, slot_id: int, dx: float, dy: float,
                     price_dx: float) -> LinkGroup:
    """Deja un par exactamente en (dx_offset, dy_offset, X total del precio)."""
    pair = _pair_by_slot(group, slot_id)
    if pair is None:
        return replace(group, pairs=[replace(p) for p in group.pairs])
    dx, dy, price_dx = float(dx), float(dy), float(price_dx)
    dish_dx = dx - float(pair.dx_offset)
    dish_dy = dy - float(pair.dy_offset)
    price_dx_total = price_dx - (float(pair.dx_offset) + float(pair.price_dx_offset))
    return _replace_pair(
        group, slot_id,
        dish_bbox=_shift_bbox(pair.dish_bbox, dy=dish_dy, dx=dish_dx),
        price_bbox=_shift_bbox(pair.price_bbox,
                               dy=dish_dy if pair.locked else 0.0, dx=price_dx_total),
        dx_offset=dx, dy_offset=dy, price_dx_offset=price_dx - dx,
    )


def align_group(group: LinkGroup, target: str = "prices_x",
                anchor_slot_id: int | None = None) -> LinkGroup:
    """Alinea precios o platos a la X del ancla sin mover la otra columna."""
    if not group.pairs:
        return replace(group)
    anchor = (_pair_by_slot(group, anchor_slot_id) if anchor_slot_id is not None else None)
    if anchor is None:
        anchor = min(group.pairs, key=lambda p: (p.line_index, p.slot_id))
    out = group
    for pair in list(group.pairs):
        if target == "prices_x":
            out = set_pair_offsets(
                out, pair.slot_id, pair.dx_offset, pair.dy_offset,
                anchor.dx_offset + anchor.price_dx_offset)
        elif target == "dishes_x":
            out = set_pair_offsets(
                out, pair.slot_id, anchor.dx_offset, pair.dy_offset,
                anchor.dx_offset + pair.price_dx_offset)
    return out


def set_group_price_dy(group: LinkGroup, target_price_dy_px: float) -> LinkGroup:
    """Alinea la Y de TODOS los precios sin mover platillos ni tocar la X.

    El ``price_dy_offset`` es exclusivo de la columna de precios (p. ej. para
    subirla al ras de las letras del platillo); ``dy_offset`` sigue mandando en
    las tiras de platillo.
    """
    target = float(target_price_dy_px)
    pairs = []
    for pair in group.pairs:
        delta = target - float(pair.price_dy_offset)
        pairs.append(replace(
            pair,
            price_bbox=_shift_bbox(pair.price_bbox, dy=delta),
            price_dy_offset=target,
        ))
    return replace(group, pairs=pairs)


def reset_pair(group: LinkGroup, slot_id: int) -> LinkGroup:
    """Restaura un par a (0, 0, 0, 0) recuperando sus bboxes originales."""
    pair = _pair_by_slot(group, slot_id)
    if pair is None:
        return replace(group, pairs=[replace(p) for p in group.pairs])
    dx, dy = float(pair.dx_offset), float(pair.dy_offset)
    price_total_dx = dx + float(pair.price_dx_offset)
    price_dy = (-dy if pair.locked else 0.0) - float(pair.price_dy_offset)
    return _replace_pair(
        group, slot_id,
        dish_bbox=_shift_bbox(pair.dish_bbox, dy=-dy, dx=-dx),
        price_bbox=_shift_bbox(pair.price_bbox, dy=price_dy, dx=-price_total_dx),
        dx_offset=0.0, dy_offset=0.0, price_dx_offset=0.0, price_dy_offset=0.0,
    )


def reset_group(group: LinkGroup) -> LinkGroup:
    """Restaura todos los pares del grupo a su posición original."""
    out = group
    for pair in group.pairs:
        out = reset_pair(out, pair.slot_id)
    return out
