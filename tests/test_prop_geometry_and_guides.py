"""Property checks deterministas para geometria, secciones, ligas y visibilidad.

No usa Hypothesis: cada caso tiene ``random.Random(seed)`` propio y todos los
fallos incluyen la semilla, el numero de caso y la entrada exacta para repetirlo.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import random
import sqlite3

from autocarta import globals_link, preview_engine as PE
from autocarta.db.schema import init_db
from autocarta.exporter import standalone_exporter as SE
from autocarta.exporter import template_compiler as TC
from autocarta.inspector import tiff_psd_inspector
from autocarta.webview_bridge import AutoCartaBridge, _order_page_slots


GEOMETRY_SEED = 150500
SECTION_SEED = 111100
LINK_SEED = 158900
VISIBILITY_SEED = 112000
GUIDE_HEIGHT = 2600


def _message(seed, case, counterexample, **details):
    parts = [f"seed={seed}", f"case={case}", f"input={counterexample!r}"]
    parts.extend(f"{key}={value!r}" for key, value in details.items())
    return "; ".join(parts)


def _multiline_layer(rng, case):
    raw_count = rng.randint(2, 12)
    price_count = rng.randint(2, raw_count)
    price_positions = sorted(rng.sample(range(raw_count), price_count))
    lines = [""] * raw_count
    for position in price_positions:
        trailing = rng.choice((0, 1, 4, 12, 30, 60))
        lines[position] = f"$ {rng.randint(10, 999)}" + " " * trailing
    text = "\r".join(lines)

    offsets = []
    cursor = 0
    for line in lines:
        offsets.append(cursor)
        cursor += len(line) + 1

    style_runs = []
    paragraph_runs = []
    for index, line in enumerate(lines):
        font_size = round(rng.uniform(12.0, 28.0), 3)
        auto_leading = rng.choice((True, False))
        leading = (round(rng.uniform(40.0, 160.0), 3) if auto_leading
                   else round(font_size * rng.uniform(0.80, 1.70), 3))
        style_runs.append({
            "index": index,
            "start": offsets[index],
            "end": offsets[index] + len(line),
            "from": offsets[index],
            "to": offsets[index] + len(line),
            "font_name": "ArialMT",
            "font_size": font_size,
            "leading": leading,
            "auto_leading": auto_leading,
            "baseline_shift": round(font_size * rng.uniform(-0.15, 0.15), 3),
            "tracking": rng.randint(0, 50),
            "fill_color": {"Type": 2, "Values": [0.0, 0.0, 0.0, 0.0, 1.0]},
        })
        paragraph_runs.append({
            "index": index,
            "start": offsets[index],
            "end": offsets[index] + len(line),
            "from": offsets[index],
            "to": offsets[index] + len(line),
            "justification": "left",
            "space_before": round(rng.uniform(0.0, 20.0), 3),
            "space_after": round(rng.uniform(0.0, 20.0), 3),
        })

    first_size = style_runs[price_positions[0]]["font_size"]
    layer = {
        "layer_index": 11,
        "layer_path": "Pag 1 / Precios",
        "layer_name": "Precios",
        "visible": True,
        "bbox": {"top": 80.0, "bottom": 2480.0, "left": 160.0, "right": 520.0},
        "transform": [1.0, 0.0, 0.0, 1.0, 180.0, 80.0],
        "shape_type": 0,
        "text": text,
        "original_text": text,
        "match_text": text,
        "style_runs": style_runs,
        "paragraph_runs": paragraph_runs,
        "calibration": {
            "anchor": "left",
            "size_ratio": 1.0,
            "first_baseline_dy": round(first_size * 0.85, 3),
        },
        "slots": [
            {
                "id": 1000 + case * 20 + position,
                "slot_key": f"case-{case}-line-{position}",
                "line_index": position,
                "page_name": "Pag 1",
                "matched_dish_text": f"Plato {position}",
            }
            for position in price_positions
        ],
    }
    return layer, price_positions


def _write_guide_manifest(path, layer, case):
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest = {
        "width": 900,
        "height": GUIDE_HEIGHT,
        "pages": [{
            "name": "Pag 1",
            "slug": f"pag{case}",
            "background_info": {"width": 900, "height": GUIDE_HEIGHT, "dpi": 300},
            "price_layers": [layer],
        }],
    }
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")


def test_multiline_guides_and_space_before_properties(tmp_path, monkeypatch):
    monkeypatch.setattr(SE, "_resolve_font_for_render", lambda _name: SE._fallback_font_path())

    for case in range(100):
        seed = GEOMETRY_SEED + case
        rng = random.Random(seed)
        layer, price_positions = _multiline_layer(rng, case)
        changed = deepcopy(layer)
        paragraph_index = rng.choice(price_positions[1:])
        extra_space = round(rng.uniform(80.0, 140.0), 3)
        changed_paragraph = changed["paragraph_runs"][paragraph_index]
        changed_paragraph["space_before"] = round(
            float(changed_paragraph["space_before"]) + extra_space, 3)
        counterexample = {
            "layer": layer,
            "changed_layer": changed,
            "paragraph_index": paragraph_index,
            "extra_space": extra_space,
        }

        base_path = tmp_path / f"geometry-{case}" / "base.json"
        changed_path = tmp_path / f"geometry-{case}" / "changed.json"
        _write_guide_manifest(base_path, layer, case)
        _write_guide_manifest(changed_path, changed, case)
        base = PE.get_page_guides(str(base_path), f"pag{case}")
        shifted = PE.get_page_guides(str(changed_path), f"pag{case}")

        assert base.get("ok") is True, _message(seed, case, counterexample, result=base)
        assert shifted.get("ok") is True, _message(seed, case, counterexample, result=shifted)
        base_guides = base["horizontal_guides"]
        shifted_guides = shifted["horizontal_guides"]
        assert len(base_guides) == len(price_positions), _message(
            seed, case, counterexample, expected=len(price_positions), actual=base_guides)
        assert len(shifted_guides) == len(price_positions), _message(
            seed, case, counterexample, expected=len(price_positions), actual=shifted_guides)

        base_by_line = {int(guide["line_index"]): guide for guide in base_guides}
        shifted_by_line = {int(guide["line_index"]): guide for guide in shifted_guides}
        assert set(base_by_line) == set(price_positions), _message(
            seed, case, counterexample, actual=base_by_line)
        assert set(shifted_by_line) == set(price_positions), _message(
            seed, case, counterexample, actual=shifted_by_line)
        for guide in base_guides + shifted_guides:
            assert 0.0 <= guide["y_norm"] <= 1.0, _message(
                seed, case, counterexample, guide=guide)
            assert abs(guide["y_norm"] - guide["baseline_norm"]) < 1e-6, _message(
                seed, case, counterexample, guide=guide)

        baselines = [base_by_line[position]["baseline_px"] for position in price_positions]
        assert all(left < right for left, right in zip(baselines, baselines[1:])), _message(
            seed, case, counterexample, baselines=baselines)
        assert len(set(baselines)) == len(price_positions), _message(
            seed, case, counterexample, baselines=baselines)

        for position in price_positions:
            before_y = base_by_line[position]["baseline_px"]
            after_y = shifted_by_line[position]["baseline_px"]
            if position < paragraph_index:
                assert after_y == before_y, _message(
                    seed, case, counterexample, line_index=position,
                    before=before_y, after=after_y)
            else:
                assert after_y > before_y, _message(
                    seed, case, counterexample, line_index=position,
                    before=before_y, after=after_y)


def _section_slots(rng, case):
    column_count = 2 if case % 2 == 0 else 3
    slots = []
    slot_id = case * 1000
    for column in range(column_count):
        section = f"SECTION {case}-{column}"
        left = 120.0 + column * 850.0 + rng.uniform(-20.0, 20.0)
        first_top = rng.uniform(80.0, 700.0)
        step = rng.uniform(55.0, 170.0)
        for row in range(rng.randint(2, 8)):
            slot_id += 1
            top = first_top + row * step + rng.uniform(-15.0, 15.0)
            slots.append({
                "slot_id": slot_id,
                "slot_key": f"case-{case}-column-{column}-row-{row}",
                "section": section,
                "page_name": "Pag 1",
                "line_index": row,
                "display_name": f"Plato {column}-{row}",
                "bbox_json": json.dumps({
                    "layer_bbox": {"left": left, "top": top},
                    "line_y": top + rng.uniform(0.0, 30.0),
                }),
            })
    rng.shuffle(slots)
    return slots


def test_section_blocks_are_conserved_contiguous_and_shuffle_independent():
    for case in range(100):
        seed = SECTION_SEED + case
        rng = random.Random(seed)
        slots = _section_slots(rng, case)
        expected = Counter((slot["slot_id"], slot["slot_key"]) for slot in slots)
        ordered = _order_page_slots(slots)
        actual = Counter((slot["slot_id"], slot["slot_key"]) for slot in ordered)
        assert actual == expected, _message(seed, case, slots, expected=expected, actual=actual)

        sections = sorted({slot["section"] for slot in slots})
        output_sections = [slot["section"] for slot in ordered]
        for section in sections:
            positions = [index for index, value in enumerate(output_sections) if value == section]
            assert positions == list(range(positions[0], positions[-1] + 1)), _message(
                seed, case, slots, section=section, positions=positions, output=output_sections)

        reference = [slot["slot_id"] for slot in ordered]
        for shuffle_index in range(6):
            shuffled = list(slots)
            rng.shuffle(shuffled)
            result = [slot["slot_id"] for slot in _order_page_slots(shuffled)]
            assert result == reference, _message(
                seed, case, slots, shuffle=shuffle_index, shuffled=shuffled,
                expected=reference, actual=result)


def _link_layer(template_id):
    text = "$100\r$110\r$120\r$130\r$140"
    return {
        "layer_index": 11,
        "layer_path": f"Pag 1 / Precios {template_id}",
        "layer_name": "Precios",
        "visible": True,
        "bbox": {"top": 40.0, "bottom": 220.0, "left": 300.0, "right": 500.0},
        "transform": [1.0, 0.0, 0.0, 1.0, 0.0, 40.0],
        "shape_type": 0,
        "text": text,
        "original_text": text,
        "style_runs": [{
            "index": 0, "start": 0, "end": len(text), "from": 0, "to": len(text),
            "font_name": "ArialMT", "font_size": 20.0, "leading": 30.0,
            "auto_leading": False, "baseline_shift": 0.0,
            "fill_color": {"Type": 2, "Values": [0.0, 0.0, 0.0, 0.0, 1.0]},
        }],
        "paragraph_runs": [{
            "index": 0, "start": 0, "end": len(text), "from": 0, "to": len(text),
            "justification": "left", "space_before": 0.0, "space_after": 0.0,
        }],
        "calibration": {
            "anchor": "left", "size_ratio": 1.0, "first_baseline_dy": 20.0,
            "baseline_deltas": [30.0, 30.0, 30.0, 30.0],
        },
        "slots": [
            {
                "id": line + 1,
                "slot_key": f"t{template_id}-line-{line}",
                "line_index": line,
                "page_name": "Pag 1",
                "matched_dish_text": f"Plato {line + 1}",
                "dish_layer_index": 10,
                "dish_bbox": {
                    "top": 40.0 + line * 30.0, "bottom": 62.0 + line * 30.0,
                    "left": 80.0, "right": 260.0,
                },
            }
            for line in range(5)
        ],
    }


def _link_workspace(tmp_path):
    ws = tmp_path / "links"
    data = ws / "data"
    data.mkdir(parents=True)
    db_path = data / "autocarta.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        init_db(conn)
        conn.execute(
            "INSERT INTO brands(id,code,name,created_at) VALUES(1,'TEST','Test','2026-01-01')")
        conn.execute(
            "INSERT INTO variants(id,brand_id,code,name) VALUES(1,1,'GENERAL','General')")
        for template_id in (1, 2):
            folder = f"t{template_id}"
            compiled = ws / "compiled" / folder
            compiled.mkdir(parents=True)
            metadata = json.dumps({"compiled_manifest": f"{folder}/manifest.json"})
            conn.execute(
                "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,metadata_json,created_at)"
                " VALUES(?,?,1,'comidas',?,?,'2026-01-01')",
                (template_id, 1, f"Template {template_id}", metadata))
            manifest = {
                "manifest_version": 1,
                "template": {"id": template_id, "variant_id": 1,
                             "name": f"Template {template_id}"},
                "width": 600,
                "height": 400,
                "pages": [{
                    "template_id": template_id,
                    "name": "Pag 1",
                    "slug": "pag1",
                    "background_info": {"width": 600, "height": 400, "dpi": 300},
                    "price_layers": [_link_layer(template_id)],
                }],
            }
            (compiled / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        conn.commit()
    finally:
        conn.close()
    return ws, db_path


def _payload_offsets(payload):
    return {
        group["group_id"]: {
            int(pair["slot_id"]): (
                round(float(pair["dx_offset"]), 4),
                round(float(pair["dy_offset"]), 4),
                round(float(pair["price_dx_offset"]), 4),
            )
            for pair in group["pairs"]
        }
        for group in payload["groups"]
    }


class _SharedRepo:
    """Conexion real compartida; ``close`` no rompe las 30 secuencias."""

    def __init__(self, conn):
        self.conn = conn

    def close(self):
        pass


def _saved_offsets(db_path, template_id):
    owns_connection = not isinstance(db_path, sqlite3.Connection)
    conn = sqlite3.connect(db_path) if owns_connection else db_path
    try:
        rows = conn.execute(
            "SELECT group_id,payload_json FROM price_link_groups"
            " WHERE template_id=? AND page_slug='pag1'", (int(template_id),)).fetchall()
    finally:
        if owns_connection:
            conn.close()
    out = {}
    for group_id, payload_json in rows:
        group = json.loads(payload_json)
        out[group_id] = {
            int(pair["slot_id"]): (
                round(float(pair.get("dx_offset") or 0.0), 4),
                round(float(pair.get("dy_offset") or 0.0), 4),
                round(float(pair.get("price_dx_offset") or 0.0), 4),
            )
            for pair in group["pairs"]
        }
    return out


def _assert_link_payload(bridge, db_path, template_id, payload, seed, case, sequence, operation):
    msg = _message(seed, case, sequence, operation=operation, template_id=template_id)
    assert payload.get("ok") is True, _message(
        seed, case, sequence, operation=operation, template_id=template_id, result=payload)
    fresh = bridge.get_page_link_groups(template_id, "pag1")
    assert fresh.get("ok") is True, _message(
        seed, case, sequence, operation=operation, template_id=template_id, result=fresh)
    assert fresh["groups"] == payload["groups"], _message(
        seed, case, sequence, operation=operation, template_id=template_id,
        returned=payload["groups"], fresh=fresh["groups"])
    saved = _saved_offsets(db_path, template_id)
    payload_offsets = _payload_offsets(fresh)
    assert set(saved) <= set(payload_offsets), _message(
        seed, case, sequence, operation=operation, template_id=template_id,
        payload=payload_offsets, saved=saved)
    for group_id, pairs in payload_offsets.items():
        expected_saved = saved.get(
            group_id, {slot_id: (0.0, 0.0, 0.0) for slot_id in pairs})
        assert pairs == expected_saved, _message(
            seed, case, sequence, operation=operation, template_id=template_id,
            group_id=group_id, payload=pairs, saved=expected_saved)
    return payload


def _apply_link_operation(bridge, operation, group_id, slot_ids):
    name = operation["op"]
    if name == "pair":
        return bridge.move_link_pair(
            1, "pag1", group_id, operation["slot_id"],
            delta_x_px=operation["dx"], delta_y_px=operation["dy"],
            move_price_with_x=operation["move_price_with_x"])
    if name == "group":
        return bridge.move_link_group(
            1, "pag1", group_id, delta_x_px=operation["dx"],
            delta_y_px=operation["dy"], move_price_with_x=operation["move_price_with_x"])
    if name == "price_x":
        return bridge.move_link_price_x(
            1, "pag1", group_id, operation["slot_id"], delta_x_px=operation["dx"])
    if name == "spacing":
        return bridge.adjust_link_group_spacing(
            1, "pag1", group_id, delta_spacing_px=operation["delta"])
    if name == "undo":
        return bridge.undo_link_move(1, "pag1")
    if name == "redo":
        return bridge.redo_link_move(1, "pag1")
    if name == "reset":
        return bridge.reset_link_group(1, "pag1", group_id)
    raise ValueError(f"operacion de liga desconocida: {name}")


def test_link_move_undo_redo_reset_cache_and_template_isolation(tmp_path, monkeypatch, request):
    # Esta propiedad es del historial/cache de ligas; la geometria se prueba aparte.
    monkeypatch.setattr(
        PE, "page_price_geometry",
        lambda *_args: {11: {"baselines": {line: 60.0 + 30.0 * line for line in range(5)},
                             "font_px": 20.0}})
    monkeypatch.setattr(PE, "page_dish_columns", lambda *_args: {})
    ws, db_path = _link_workspace(tmp_path)
    bridge = AutoCartaBridge(
        workspace_dir=str(ws), db_path=str(db_path), compiled_root=str(ws / "compiled"),
        exports_root=str(ws / "exports"))
    # El presupuesto mide el algebra de ligas, no abrir/cerrar SQLite mil veces.
    db_path = sqlite3.connect(db_path)
    db_path.row_factory = sqlite3.Row
    request.addfinalizer(db_path.close)
    shared_repo = _SharedRepo(db_path)
    bridge._read_repo = lambda: shared_repo
    bridge._repo = lambda: shared_repo
    move_names = ("pair", "group", "price_x", "spacing")

    for case in range(30):
        seed = LINK_SEED + case
        rng = random.Random(seed)
        sequence = []
        for template_id in (1, 2):
            operation = {"op": "reset", "template_id": template_id, "group_id": "ligas:pag1:11"}
            sequence.append(operation)
            payload = bridge.reset_link_group(template_id, "pag1", operation["group_id"])
            _assert_link_payload(
                bridge, db_path, template_id, payload, seed, case, sequence, operation)
        # Cada caso es una secuencia independiente; el reset anterior ya se verifico.
        bridge._links_history.clear()
        bridge._page_link_cache.clear()

        initial_a = _assert_link_payload(
            bridge, db_path, 1, bridge.get_page_link_groups(1, "pag1"),
            seed, case, sequence, {"op": "initial_a"})
        initial_b = _assert_link_payload(
            bridge, db_path, 2, bridge.get_page_link_groups(2, "pag1"),
            seed, case, sequence, {"op": "initial_b"})
        group_id = initial_a["groups"][0]["group_id"]
        slot_ids = [pair["slot_id"] for pair in initial_a["groups"][0]["pairs"]]
        zero_a = _payload_offsets(initial_a)
        zero_b = _payload_offsets(initial_b)
        current = initial_a
        move_count = rng.randint(2, 5)

        for move_index in range(move_count):
            name = move_names[case] if case < len(move_names) else rng.choice(move_names)
            operation = {"op": name}
            if name in ("pair", "price_x"):
                operation["slot_id"] = rng.choice(slot_ids)
            if name in ("pair", "group"):
                operation["dx"] = rng.randint(-40, 40) / 4.0
                operation["dy"] = rng.randint(-40, 40) / 4.0
                if operation["dx"] == 0.0:
                    operation["dx"] = 0.25
                if operation["dy"] == 0.0:
                    operation["dy"] = -0.25
                operation["move_price_with_x"] = rng.choice((True, False))
            if name == "price_x":
                operation["dx"] = rng.choice((-16.0, -7.25, 0.5, 9.75, 20.0))
            if name == "spacing":
                operation["delta"] = rng.choice((-8.0, -2.25, 1.5, 6.75, 12.0))
            sequence.append(operation)
            payload = _apply_link_operation(bridge, operation, group_id, slot_ids)
            current = _assert_link_payload(
                bridge, db_path, 1, payload, seed, case, sequence, operation)

            b_payload = bridge.get_page_link_groups(2, "pag1")
            current_b = _assert_link_payload(
                bridge, db_path, 2, b_payload, seed, case, sequence,
                {"op": "check_template_b_after", "mutation": operation})
            assert _payload_offsets(current_b) == zero_b, _message(
                seed, case, sequence, mutation=operation,
                expected_b=zero_b, actual_b=_payload_offsets(current_b))

            if move_index == 0 or rng.random() < 0.5:
                before_undo = _payload_offsets(current)
                undo_op = {"op": "undo"}
                sequence.append(undo_op)
                undone = _assert_link_payload(
                    bridge, db_path, 1, bridge.undo_link_move(1, "pag1"),
                    seed, case, sequence, undo_op)
                assert undone.get("undone") is True, _message(
                    seed, case, sequence, operation=undo_op, result=undone)
                current_b = _assert_link_payload(
                    bridge, db_path, 2, bridge.get_page_link_groups(2, "pag1"),
                    seed, case, sequence, {"op": "check_template_b_after", "mutation": undo_op})
                assert _payload_offsets(current_b) == zero_b, _message(
                    seed, case, sequence, mutation=undo_op,
                    expected_b=zero_b, actual_b=_payload_offsets(current_b))

                redo_op = {"op": "redo"}
                sequence.append(redo_op)
                redone = _assert_link_payload(
                    bridge, db_path, 1, bridge.redo_link_move(1, "pag1"),
                    seed, case, sequence, redo_op)
                assert redone.get("redone") is True, _message(
                    seed, case, sequence, operation=redo_op, result=redone)
                assert _payload_offsets(redone) == before_undo, _message(
                    seed, case, sequence, operation=redo_op,
                    expected=before_undo, actual=_payload_offsets(redone))
                current = redone
                current_b = _assert_link_payload(
                    bridge, db_path, 2, bridge.get_page_link_groups(2, "pag1"),
                    seed, case, sequence, {"op": "check_template_b_after", "mutation": redo_op})
                assert _payload_offsets(current_b) == zero_b, _message(
                    seed, case, sequence, mutation=redo_op,
                    expected_b=zero_b, actual_b=_payload_offsets(current_b))

        for _ in range(move_count):
            undo_op = {"op": "undo"}
            sequence.append(undo_op)
            current = _assert_link_payload(
                bridge, db_path, 1, bridge.undo_link_move(1, "pag1"),
                seed, case, sequence, undo_op)
            current_b = _assert_link_payload(
                bridge, db_path, 2, bridge.get_page_link_groups(2, "pag1"),
                seed, case, sequence, {"op": "check_template_b_after", "mutation": undo_op})
            assert _payload_offsets(current_b) == zero_b, _message(
                seed, case, sequence, mutation=undo_op,
                expected_b=zero_b, actual_b=_payload_offsets(current_b))
        assert _payload_offsets(current) == zero_a, _message(
            seed, case, sequence, phase="after_all_undos",
            expected=zero_a, actual=_payload_offsets(current))

        for _ in range(rng.randint(1, move_count)):
            redo_op = {"op": "redo"}
            sequence.append(redo_op)
            current = _assert_link_payload(
                bridge, db_path, 1, bridge.redo_link_move(1, "pag1"),
                seed, case, sequence, redo_op)
            current_b = _assert_link_payload(
                bridge, db_path, 2, bridge.get_page_link_groups(2, "pag1"),
                seed, case, sequence, {"op": "check_template_b_after", "mutation": redo_op})
            assert _payload_offsets(current_b) == zero_b, _message(
                seed, case, sequence, mutation=redo_op,
                expected_b=zero_b, actual_b=_payload_offsets(current_b))

        reset_op = {"op": "reset"}
        sequence.append(reset_op)
        reset = _assert_link_payload(
            bridge, db_path, 1, bridge.reset_link_group(1, "pag1", group_id),
            seed, case, sequence, reset_op)
        assert _payload_offsets(reset) == zero_a, _message(
            seed, case, sequence, phase="after_reset",
            expected=zero_a, actual=_payload_offsets(reset))
        assert _saved_offsets(db_path, 1) == {}, _message(
            seed, case, sequence, phase="after_reset", saved=_saved_offsets(db_path, 1))
        assert _saved_offsets(db_path, 2) == {}, _message(
            seed, case, sequence, phase="template_b", saved=_saved_offsets(db_path, 2))


def _visibility_tree(rng, case):
    groups = []
    layers = []
    slots = []
    active_indices = set()
    hidden_indices = set()
    next_index = 1
    page_count = rng.randint(2, 4)
    common_text = f"Aviso global {case} incluyen IVA"

    for page_number in range(1, page_count + 1):
        page = f"Pag {page_number}"
        groups.append({"path": page, "name": page, "visible": rng.choice((True, False))})

        def add_leaf(branch, depth, group_visibility, layer_visible):
            nonlocal next_index
            parts = [page]
            ancestors_active = True
            for level in range(depth):
                name = f"{branch} {level + 1}"
                parts.append(name)
                path = " / ".join(parts)
                visible = group_visibility(level)
                groups.append({"path": path, "name": name, "visible": visible})
                ancestors_active = ancestors_active and visible
            index = next_index
            next_index += 1
            name = f"Capa {index}"
            parts.append(name)
            path = " / ".join(parts)
            effective = bool(layer_visible and ancestors_active)
            layers.append({
                "index": index,
                "name": name,
                "path": path,
                "page": page,
                "visible": layer_visible,
                "effective_visible": effective,
                "text": {"text": common_text},
            })
            slots.append({
                "id": index,
                "slot_key": f"visibility-{case}-{index}",
                "page_name": page,
                "layer_index": index,
                "layer_path": path,
                "layer_name": name,
                "layer_visible": layer_visible,
                "line_index": 0,
            })
            if effective:
                active_indices.add(index)
            elif layer_visible and not ancestors_active:
                hidden_indices.add(index)

        hidden_depth = rng.randint(1, 3)
        add_leaf("Oculto", hidden_depth, lambda level: level != hidden_depth - 1, True)
        add_leaf("Activo", rng.randint(0, 2), lambda _level: True, True)
        add_leaf("CapaOculta", rng.randint(0, 2), lambda _level: True, False)
        for branch in range(rng.randint(0, 3)):
            add_leaf(
                f"Aleatorio {branch}", rng.randint(0, 3),
                lambda _level: rng.choice((True, False)), rng.choice((True, False)))

    inspected = {
        "file": "synthetic.tif",
        "filename": "synthetic.tif",
        "format": "TIFF",
        "groups": groups,
        "layers": layers,
        "text_layers": list(layers),
        "warnings": [],
        "errors": [],
    }
    blueprint = {"slots": slots}
    return inspected, blueprint, active_indices, hidden_indices


def _visibility_workspace(tmp_path):
    ws = tmp_path / "visibility"
    masters = ws / "masters"
    data = ws / "data"
    masters.mkdir(parents=True)
    data.mkdir(parents=True)
    (masters / "carta.tif").write_bytes(b"synthetic")
    db_path = data / "autocarta.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        init_db(conn)
        conn.execute(
            "INSERT INTO brands(id,code,name,created_at) VALUES(1,'TEST','Test','2026-01-01')")
        conn.execute(
            "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,file_path,file_name,"
            " rel_path,metadata_json,created_at)"
            " VALUES(1,1,NULL,'comidas','Template','masters/carta.tif','carta.tif',"
            " 'carta.tif','{}','2026-01-01')")
        conn.commit()
    finally:
        conn.close()
    return ws, db_path


def test_hidden_descendants_never_reach_global_texts_or_active_slots(tmp_path, monkeypatch):
    ws, db_path = _visibility_workspace(tmp_path)

    for case in range(60):
        seed = VISIBILITY_SEED + case
        rng = random.Random(seed)
        inspected, blueprint, active, hidden = _visibility_tree(rng, case)
        counterexample = {
            "groups": inspected["groups"],
            "layers": inspected["layers"],
            "slots": blueprint["slots"],
        }
        msg = _message(seed, case, counterexample)
        assert active and hidden, _message(
            seed, case, counterexample, active=active, hidden=hidden)
        assert active.isdisjoint(hidden), _message(
            seed, case, counterexample, active=active, hidden=hidden)
        assert all(layer["visible"] is True for layer in inspected["layers"]
                   if layer["index"] in hidden), _message(
            seed, case, counterexample, hidden=hidden, layers=inspected["layers"])

        monkeypatch.setattr(
            tiff_psd_inspector, "inspect_file",
            lambda _path, include_linked=False, result=inspected: result)
        detected = globals_link.detect_global_texts(
            str(db_path), "TEST", "General", menu_type="comidas", compiled_root=str(ws / "compiled"))
        assert detected.get("ok") is True, _message(
            seed, case, counterexample, result=detected)
        occurrences = [
            occurrence
            for group in detected["groups"]
            for occurrence in group["occurrences"]
        ]
        actual = {int(occurrence["layer_index"]) for occurrence in occurrences}
        assert actual == active, _message(
            seed, case, counterexample, expected=active, actual=actual,
            hidden=hidden, occurrences=occurrences)
        assert actual.isdisjoint(hidden), _message(
            seed, case, counterexample, actual=actual, hidden=hidden)

        pages = sorted({slot["page_name"] for slot in blueprint["slots"]})
        for page in pages:
            specs = TC.price_layer_specs(inspected, blueprint, page)
            actual_slots = {int(spec["layer_index"]) for spec in specs}
            expected_slots = {
                int(slot["layer_index"]) for slot in blueprint["slots"]
                if slot["page_name"] == page and int(slot["layer_index"]) in active
            }
            assert actual_slots == expected_slots, _message(
                seed, case, counterexample, page=page,
                expected=expected_slots, actual=actual_slots, specs=specs)
            assert actual_slots.isdisjoint(hidden), _message(
                seed, case, counterexample, page=page,
                actual=actual_slots, hidden=hidden)
