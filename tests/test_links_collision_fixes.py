"""Regresiones de falsas colisiones en Ligas (Plato↔Precio).

La auditoria de las 32 cartas reporto 323/323 auto-colisiones falsas: cada
platillo chocaba contra su propio precio (columna separada con 4 px de margen
o capa integrada con dish_box == price_box) y los manifiestos con ``slot_id``
repetido ocultaban choques reales entre pares distintos.
"""
from __future__ import annotations

from autocarta.links_model import (
    LinkGroup,
    LinkPair,
    build_link_groups_from_manifest,
    detect_collisions,
)


def _bbox(top, left=0.0, height=20.0, width=80.0):
    return {"top": top, "left": left, "bottom": top + height, "right": left + width}


def test_integrated_pair_never_collides_with_its_own_price():
    pairs = []
    for k in range(3):
        box = _bbox(100.0 + 30.0 * k)
        pairs.append(LinkPair(k, "Plato %d" % k, 4, 4, k, box, dict(box)))
    assert detect_collisions(LinkGroup("g", 1, "pag1", pairs)) == []


def test_separate_columns_tight_gap_within_pair_is_not_a_warning():
    pairs = [
        LinkPair(k, "Plato %d" % k, 4, 5, k,
                 _bbox(100.0 + 30.0 * k, left=0.0, width=96.0),
                 _bbox(100.0 + 30.0 * k, left=100.0))
        for k in range(4)
    ]
    assert detect_collisions(LinkGroup("g", 1, "pag1", pairs), min_margin_px=6.0) == []


def test_cross_pair_overlap_and_tight_gap_still_reported():
    anchor = LinkPair(1, "A", 1, 2, 0, _bbox(100.0, left=0.0), _bbox(100.0, left=200.0))
    overlap = LinkPair(2, "B", 1, 2, 1, _bbox(104.0, left=200.0), _bbox(200.0, left=200.0))
    hits = detect_collisions(LinkGroup("g", 1, "pag1", [anchor, overlap]))
    assert len(hits) == 1
    assert hits[0]["severity"] == "error"
    assert hits[0]["overlap_px"] == 16.0

    tight = LinkPair(3, "C", 1, 2, 1, _bbox(124.0, left=200.0), _bbox(200.0, left=200.0))
    hits = detect_collisions(LinkGroup("g", 1, "pag1", [anchor, tight]))
    assert len(hits) == 1
    assert hits[0]["severity"] == "warning"
    assert hits[0]["gap_px"] == 4.0


def test_repeated_slot_id_zero_still_detects_cross_pair_collision():
    first = LinkPair(0, "A", 1, 2, 0, _bbox(100.0), _bbox(100.0))
    second = LinkPair(0, "B", 1, 2, 1, _bbox(112.0), _bbox(112.0))
    hits = detect_collisions(LinkGroup("g", 1, "pag1", [first, second]))
    assert hits
    assert all(hit["severity"] == "error" for hit in hits)
    assert {hit["slot_id_a"] for hit in hits} == {0}
    assert {hit["slot_id_b"] for hit in hits} == {0}


def test_manifest_integrated_single_pair_has_no_false_collision():
    page = {
        "slug": "pag1",
        "template": {"id": 7},
        "price_layers": [{
            "layer_index": 11,
            "bbox": _bbox(100.0, left=200.0),
            "slots": [{
                "id": 0, "line_index": 0, "matched_dish_text": "Tacos",
                "dish_layer_index": 11,
                "dish_bbox": _bbox(100.0, left=200.0),
            }],
        }],
    }
    group = build_link_groups_from_manifest(page)[0]
    assert group.pairs[0].dish_bbox == group.pairs[0].price_bbox
    assert detect_collisions(group) == []
