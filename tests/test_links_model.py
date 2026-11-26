"""Fase D — Pruebas del modelo de Ligas (Plato↔Precio).

Ejecutar:
    python -m pytest tests/test_links_model.py -v
"""

from __future__ import annotations

import sqlite3

from autocarta.links_model import (
    LinkGroup,
    LinkPair,
    apply_group_spacing,
    apply_linked_move,
    build_link_groups_from_manifest,
    compute_group_dy_base,
    detect_collisions,
    ensure_links_table,
    is_integrated_price_layer,
    load_link_groups,
    restore_link_groups,
    save_link_group,
    snapshot_link_groups,
)


def _bbox(top, left=0.0, height=20.0, width=80.0):
    return {"top": top, "left": left, "bottom": top + height, "right": left + width}


def _group(n=5, gap=30.0, locked=True, price_dx=200.0):
    pairs = []
    for k in range(n):
        pairs.append(LinkPair(
            slot_id=k + 1,
            dish_label="Plato %d" % (k + 1),
            dish_layer_index=10,
            price_layer_index=11,
            line_index=k,
            dish_bbox=_bbox(100.0 + gap * k, left=0.0),
            price_bbox=_bbox(100.0 + gap * k, left=price_dx),
            locked=locked,
        ))
    return LinkGroup("ligas:pag1:11", 7, "pag1", pairs)


def test_linked_vertical_move_preserves_zero_drift():
    group = _group(n=1, locked=True)
    before_dish = dict(group.pairs[0].dish_bbox)
    before_price = dict(group.pairs[0].price_bbox)

    moved = apply_linked_move(group, slot_id=1, delta_y=-30.0, delta_x_price=2.0)
    pair = moved.pairs[0]

    dy_dish = pair.dish_bbox["top"] - before_dish["top"]
    dy_price = pair.price_bbox["top"] - before_price["top"]
    assert dy_dish == -30.0
    assert abs(dy_dish - dy_price) == 0.0
    assert pair.price_bbox["left"] - before_price["left"] == 2.0
    assert pair.dish_bbox["left"] == before_dish["left"]
    assert pair.dy_offset == -30.0 and pair.dx_offset == 2.0
    # pureza: el grupo original no cambia
    assert group.pairs[0].dish_bbox == before_dish
    assert group.pairs[0].price_bbox == before_price


def test_unlocked_pair_allows_independent_fine_tuning():
    group = _group(n=1, locked=False)
    before_dish_top = group.pairs[0].dish_bbox["top"]
    before_price_top = group.pairs[0].price_bbox["top"]

    moved = apply_linked_move(group, slot_id=1, delta_y=-12.0, delta_x_price=3.0)
    pair = moved.pairs[0]

    assert pair.dish_bbox["top"] - before_dish_top == -12.0
    assert pair.price_bbox["top"] - before_price_top == 0.0
    assert pair.price_bbox["left"] - group.pairs[0].price_bbox["left"] == 3.0


def test_group_spacing_keeps_all_pairs_synchronized():
    group = _group(n=5, gap=30.0)
    original_tops = [p.price_bbox["top"] for p in group.pairs]

    compressed = apply_group_spacing(group, -8.0)
    for offset in compressed["pair_offsets"]:
        assert offset["dish_dy_delta"] == offset["price_dy_delta"] == offset["line_index"] * -8.0
        assert abs(offset["dish_dy_delta"] - offset["price_dy_delta"]) == 0.0
    for k, pair in enumerate(compressed["group"].pairs):
        assert pair.dish_bbox["top"] == 100.0 + 30.0 * k - 8.0 * k
        assert pair.price_bbox["top"] == 100.0 + 30.0 * k - 8.0 * k
    assert compressed["dish_baseline_deltas"] == [22.0] * 4
    assert compressed["price_baseline_deltas"] == [22.0] * 4
    assert compressed["baseline_deltas"]["dish"] == compressed["baseline_deltas"]["price"]

    expanded = apply_group_spacing(compressed["group"], 8.0)
    assert [p.price_bbox["top"] for p in expanded["group"].pairs] == original_tops
    assert expanded["price_baseline_deltas"] == [30.0] * 4
    assert all(abs(o["dish_dy_delta"] - o["price_dy_delta"]) == 0.0
               for o in expanded["pair_offsets"])
    assert group.pairs[0].price_bbox["top"] == 100.0


def test_detect_collisions_overlap_tight_gap_and_clean():
    # base: top=100, bottom=120
    base = LinkPair(1, "A", 1, 2, 0, {}, _bbox(100.0, left=200.0))

    overlapping = LinkGroup("g", 1, "pag1", [base, LinkPair(
        3, "C", 1, 2, 2, {}, _bbox(112.0, left=200.0))])
    hits = detect_collisions(overlapping)
    assert len(hits) == 1
    assert hits[0]["severity"] == "error"
    assert hits[0]["overlap_px"] == 8.0
    assert hits[0]["gap_px"] == 0.0

    tight = LinkGroup("g", 1, "pag1", [base, LinkPair(
        4, "D", 1, 2, 1, {}, _bbox(125.0, left=200.0))])
    hits = detect_collisions(tight)
    assert len(hits) == 1
    assert hits[0]["severity"] == "warning"
    assert hits[0]["gap_px"] == 5.0

    clean = LinkGroup("g", 1, "pag1", [base, LinkPair(
        5, "E", 1, 2, 1, {}, _bbox(130.0, left=200.0))])
    assert detect_collisions(clean) == []

    at_margin = LinkGroup("g", 1, "pag1", [base, LinkPair(
        6, "F", 1, 2, 1, {}, _bbox(126.0, left=200.0))])
    assert detect_collisions(at_margin) == []


def test_integrated_price_layer_detection():
    assert is_integrated_price_layer({
        "text": "BOWL DE FRUTOS ROJOS\r$169\r(240 g)\rYogurt con fruta.",
        "layer_path": "Pag 1 / bowl",
        "slots": [{"dish_layer_path": "Pag 1 / bowl", "is_inline": False}],
    })
    assert is_integrated_price_layer({
        "text": "$49 $56 IND $149 / PAQ $219",
        "slots": [{"is_inline": True}],
    })
    pair = LinkPair(0, "Tacos", 4, 4, 0, {}, _bbox(0))
    assert is_integrated_price_layer({"text": "$100"}, pair)
    assert not is_integrated_price_layer({
        "text": "$104\r$85\r$169\rIND $149 / PAQ $219",
        "layer_path": "Pag 1 / precios",
        "slots": [{"dish_layer_path": "Pag 1 / platos", "is_inline": False}],
    })
    assert not is_integrated_price_layer({
        "layer_index": 50,
        "text": "PLATO A $10\rPLATO B $20",
        "slots": [{"dish_layer_index": 49, "is_inline": False}],
    })


def test_build_link_groups_from_manifest():
    manifest_page = {
        "slug": "pag2",
        "template": {"id": 42},
        "price_layers": [{
            "layer_index": 11,
            "bbox": _bbox(100.0, left=200.0),
            "calibration": {"baseline_deltas": [30.0, 31.0]},
            "slots": [
                {"id": 1, "line_index": 0, "matched_dish_text": "Tacos",
                 "dish_layer_index": 10, "dish_bbox": _bbox(100.0)},
                {"id": 2, "line_index": 1, "matched_dish_text": "Burros",
                 "dish_layer_index": 10, "dish_bbox": _bbox(130.0)},
                {"id": 3, "line_index": 2, "matched_dish_text": "Quesadillas",
                 "dish_layer_index": 10, "dish_bbox": _bbox(161.0)},
            ],
        }],
    }
    groups = build_link_groups_from_manifest(manifest_page)
    assert len(groups) == 1
    group = groups[0]
    assert group.template_id == 42 and group.page_slug == "pag2"
    assert len(group.pairs) == 3
    assert group.pairs[0].dish_label == "Tacos"
    assert group.pairs[0].price_layer_index == 11
    assert group.pairs[0].dish_layer_index == 10
    assert group.pairs[2].price_bbox["top"] == 100.0
    assert group.price_baseline_deltas == [30.0, 31.0]
    assert group.dish_baseline_deltas == [30.0, 31.0]


def test_sqlite_persistence_roundtrip():
    group = apply_group_spacing(_group(n=3), -8.0)["group"]
    conn = sqlite3.connect(":memory:")
    try:
        ensure_links_table(conn)
        ensure_links_table(conn)
        save_link_group(conn, group)
        save_link_group(conn, group)
        assert conn.execute("SELECT COUNT(*) FROM price_link_groups").fetchone()[0] == 1

        loaded = load_link_groups(conn, template_id=7, page_slug="pag1")
        assert len(loaded) == 1
        restored = loaded[0]
        assert restored.group_id == group.group_id
        assert restored.template_id == group.template_id
        assert restored.page_slug == group.page_slug
        assert restored.spacing_delta_px == group.spacing_delta_px
        assert restored.dish_baseline_deltas == group.dish_baseline_deltas
        assert restored.price_baseline_deltas == group.price_baseline_deltas
        assert len(restored.pairs) == len(group.pairs)
        for original, copy in zip(group.pairs, restored.pairs):
            assert copy == original
        assert load_link_groups(conn, 999, "pag1") == []
    finally:
        conn.close()


def test_build_link_groups_excludes_hidden_layers_and_hidden_slots():
    page = {
        "slug": "pag1",
        "template": {"id": 7},
        "price_layers": [
            {"layer_index": 11, "visible": False, "slots": [{"id": 0}]},
            {"layer_index": 12, "slots": [
                {"id": 0, "visible": False, "line_index": 0},
                {"id": 1, "line_index": 1},
            ]},
            {"layer_index": 13, "slots": [{"id": 0, "visible": False}]},
            {"layer_index": 14, "slots": [{"id": 0, "line_index": 0}]},
        ],
    }
    groups = build_link_groups_from_manifest(page)
    assert [group.group_id for group in groups] == ["ligas:pag1:12", "ligas:pag1:14"]
    assert [(pair.slot_id, pair.line_index) for pair in groups[0].pairs] == [(1, 1)]


def test_sparse_spacing_uses_shared_group_base():
    group = _group(n=2)
    group = type(group)(
        group.group_id, group.template_id, group.page_slug,
        [type(group.pairs[0])(**{**group.pairs[0].__dict__, "line_index": 3}),
         type(group.pairs[1])(**{**group.pairs[1].__dict__, "line_index": 4})],
    )
    spaced = apply_group_spacing(group, 10.0)["group"]
    assert [pair.dy_offset for pair in spaced.pairs] == [30.0, 40.0]
    assert compute_group_dy_base(spaced) == 0.0


def test_snapshot_restore_roundtrip_and_absent_state():
    conn = sqlite3.connect(":memory:")
    try:
        ensure_links_table(conn)
        group = apply_group_spacing(_group(n=2), 4.0)["group"]
        save_link_group(conn, group)
        snapshot = snapshot_link_groups(conn, 7, "pag1")
        moved = apply_linked_move(group, 1, delta_y=12.0)
        save_link_group(conn, moved)
        restore_link_groups(conn, 7, "pag1", snapshot)
        assert load_link_groups(conn, 7, "pag1") == [group]
        restore_link_groups(conn, 7, "pag1", [])
        assert load_link_groups(conn, 7, "pag1") == []
    finally:
        conn.close()
