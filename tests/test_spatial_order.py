import json

from autocarta.blueprint.spatial_order import (
    assign_visual_orders,
    compute_page_visual_order,
    detect_column_assignments,
    natural_page_sort_key,
)


def test_natural_page_sort_key_never_alphabetical():
    labels = ["Pag 11", "Pag 1", "Pag 13", "Pag 3", "pag_02", "página 10", "Portada"]
    assert sorted(labels, key=natural_page_sort_key) == [
        "Pag 1", "pag_02", "Pag 3", "página 10", "Pag 11", "Pag 13", "Portada"]


def test_detect_columns_by_gap_not_midpoint():
    # Hospitales Pag 3: izq. x~911, der. x~2116 (ancho 2598); MVC x~1112/2186.
    xs = [911.0, 913.0, 2116.5, 911.0]
    assert detect_column_assignments(xs, page_width=2598) == [0, 0, 1, 0]
    assert detect_column_assignments(xs) == [0, 0, 1, 0]
    # Coordenadas normalizadas 0..1 (unify_variants): sin piso de 120 px.
    assert detect_column_assignments([0.35, 0.36, 0.82]) == [0, 0, 1]
    assert detect_column_assignments([]) == []
    assert detect_column_assignments([5.0]) == [0]


def _slot(slot_id, left, line_y, page="Pag 1"):
    return {
        "id": slot_id,
        "page_name": page,
        "token_start": slot_id,
        "bbox_json": json.dumps({
            "layer_bbox": {"left": left, "right": left + 100, "top": line_y, "bottom": line_y + 40},
            "line_y": line_y,
        }),
    }


def test_compute_page_visual_order_is_column_major_without_mutating():
    # Derecha arriba (id 3) va DESPUES de toda la columna izquierda.
    items = [_slot(3, 2050, 100), _slot(1, 861, 300), _slot(2, 861, 100), _slot(4, 2050, 300)]
    original = list(items)
    ordered = compute_page_visual_order(items, page_width=2598)
    assert [s["id"] for s in ordered] == [2, 1, 3, 4]
    assert items == original


def test_assign_visual_orders_global_rank_by_natural_pages():
    slots = [_slot(1, 861, 100, "Pag 11"), _slot(2, 2050, 100, "Pag 1"), _slot(3, 861, 100, "Pag 1")]
    ranks = assign_visual_orders(slots)
    assert ranks[3] < ranks[2] < ranks[1]
    assert sorted(ranks.values()) == [0, 1, 2]
