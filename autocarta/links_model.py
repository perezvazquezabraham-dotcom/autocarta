"""Fase D — Ligas geométricas Plato↔Precio.

Modelo de datos, solver de espaciado y detector de colisiones para la
funcionalidad "Ligas" del diseñador: cada línea de plato queda ligada a su
precio para que un movimiento vertical o un reajuste de interlineado se
propague a ambas columnas sin deriva (0 px de desajuste).

Funciones puras: ninguna muta su entrada, todas devuelven copias/dicts nuevos.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, field, replace
from typing import Any

BBox = dict[str, Any]

_BBOX_KEYS = ("top", "left", "bottom", "right")
_LINKS_TABLE = "price_link_groups"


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
        price_index = _as_int(layer.get("layer_index"), -1)
        price_bbox = dict(layer.get("bbox") or {})
        slots = layer.get("slots") or [None]
        pairs = []
        for n, slot in enumerate(slots):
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
    """Detecta solapes (error) y huecos menores que ``min_margin_px`` (warning)."""
    margin = float(min_margin_px)
    boxes = []
    for pair in group.pairs:
        for kind in ("dish", "price"):
            bbox = getattr(pair, kind + "_bbox")
            if _valid_bbox(bbox):
                boxes.append((pair.slot_id, kind, bbox))

    collisions = []
    for i, (slot_a, kind_a, a) in enumerate(boxes):
        for slot_b, kind_b, b in boxes[i + 1:]:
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
    return LinkGroup(
        group_id=data["group_id"],
        template_id=int(data["template_id"]),
        page_slug=data["page_slug"],
        pairs=[LinkPair(**pair) for pair in data["pairs"]],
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
    ensure_links_table(conn)
    rows = conn.execute(
        "SELECT payload_json FROM %s WHERE template_id=? AND page_slug=? "
        "ORDER BY group_id" % _LINKS_TABLE,
        (int(template_id), page_slug),
    ).fetchall()
    return [_group_from_dict(json.loads(row[0])) for row in rows]
