from __future__ import annotations

import copy
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import sqlite3
import statistics
import time

import numpy as np
from PIL import Image
import pytest

from autocarta import links_model, preview_engine as PE
from autocarta.db.schema import init_db
from autocarta.exporter import photoshop_exporter as PSE
from autocarta.exporter import standalone_exporter as SE
from autocarta.webview_bridge import AutoCartaBridge

ROOT = Path(__file__).resolve().parents[1]


def _price_layer(index=11, visible=True):
    text = "$100\r$110\r$120\r$130\r$140"
    slots = []
    for line_index in range(5):
        top = 60.0 + line_index * 20.0
        slots.append({
            "id": line_index,
            "slot_key": "s%d" % line_index,
            "line_index": line_index,
            "matched_dish_text": "Plato %d" % line_index,
            "dish_layer_index": 10,
            "dish_bbox": {"top": top, "left": 20.0, "bottom": top + 18.0, "right": 180.0},
        })
    return {
        "layer_index": index,
        "layer_path": "Pag 1 / Precios",
        "layer_name": "Precios",
        "visible": visible,
        "bbox": {"top": 40.0, "left": 200.0, "bottom": 180.0, "right": 400.0},
        "transform": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        "text": text,
        "style_runs": [{
            "start": 0, "end": len(text), "font_name": "Calibri", "font_size": 20.0,
            "fill_color": {"Type": 2, "Values": [0.0, 0.0, 0.0, 0.0, 1.0]},
        }],
        "paragraph_runs": [{"start": 0, "end": len(text), "justification": "left"}],
        "calibration": {
            "anchor": "left", "size_ratio": 1.0, "first_baseline_dy": 20.0,
            "baseline_deltas": [20.0, 20.0, 20.0, 20.0],
        },
        "slots": slots,
    }


def _workspace(tmp_path):
    ws = tmp_path / "ws"
    data = ws / "data"
    compiled = ws / "compiled" / "synthetic"
    data.mkdir(parents=True)
    compiled.mkdir(parents=True)
    db = data / "autocarta.sqlite"
    conn = sqlite3.connect(db)
    init_db(conn)
    conn.execute(
        "INSERT INTO brands(id,code,name,created_at) VALUES(1,'TEST','Test','2026-01-01')"
    )
    conn.execute(
        "INSERT INTO variants(id,brand_id,code,name) VALUES(1,1,'U.G','U.G')"
    )
    metadata = json.dumps({"compiled_manifest": "synthetic/manifest.json"})
    conn.execute(
        "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,metadata_json,created_at) "
        "VALUES(1,1,1,'comidas','Synthetic',?,'2026-01-01')", (metadata,)
    )
    conn.execute(
        "INSERT INTO products(id,brand_id,menu_type,canonical_name,display_name,created_at,updated_at) "
        "VALUES(1,1,'comidas','plato','Plato','2026-01-01','2026-01-01')"
    )
    conn.execute(
        "INSERT INTO product_prices(id,product_id,variant_id,current_price,final_price,updated_at) "
        "VALUES(1,1,1,'100','100','2026-01-01')"
    )
    conn.commit()
    conn.close()
    page = {
        "template_id": 1,
        "name": "Pag 1", "slug": "pag1", "background": "bg.png",
        "background_info": {"width": 600, "height": 400, "dpi": 300},
        "price_layers": [_price_layer()],
    }
    manifest = {
        "manifest_version": 1, "generated_by": "autocarta.exporter.template_compiler",
        "template": {"id": 1, "variant_id": 1, "name": "Synthetic"},
        "source": "synthetic.tif", "width": 600, "height": 400,
        "pages": [page],
    }
    manifest_path = compiled / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    Image.new("RGB", (600, 400), "white").save(compiled / "bg.png")
    return ws, db, manifest_path, manifest


def _bridge(ws, db):
    return AutoCartaBridge(
        workspace_dir=str(ws), db_path=str(db), compiled_root=str(ws / "compiled"),
        exports_root=str(ws / "exports"),
    )


def _first_group(bridge):
    payload = bridge.get_page_link_groups(1, "pag1")
    assert payload["ok"], payload
    return payload, payload["groups"][0]


def _apply_operation(bridge, operation, group_id, slot_id):
    if operation == "pair":
        return bridge.move_link_pair(1, "pag1", group_id, slot_id, delta_y_px=9.0)
    if operation == "group":
        return bridge.move_link_group(1, "pag1", group_id, delta_x_px=8.0, delta_y_px=9.0)
    if operation == "align":
        return bridge.align_link_group(1, "pag1", group_id, target="prices_x")
    if operation == "spacing":
        return bridge.adjust_link_group_spacing(1, "pag1", group_id, delta_spacing_px=5.0)
    if operation == "reset_pair":
        return bridge.reset_link_pair(1, "pag1", group_id, slot_id)
    if operation == "reset_group":
        return bridge.reset_link_group(1, "pag1", group_id)
    raise AssertionError(operation)


@pytest.mark.parametrize("operation", ["pair", "group", "align", "spacing", "reset_pair", "reset_group"])
def test_link_undo_redo_after_each_mutation(tmp_path, operation):
    ws, db, _path, _manifest = _workspace(tmp_path)
    bridge = _bridge(ws, db)
    initial, group = _first_group(bridge)
    slot_id = group["pairs"][0]["slot_id"]
    if operation == "align":
        bridge.move_link_price_x(1, "pag1", group["group_id"], slot_id, delta_x_px=7.0)
        initial, group = _first_group(bridge)
    if operation in ("reset_pair", "reset_group"):
        bridge.move_link_pair(1, "pag1", group["group_id"], slot_id, delta_y_px=11.0)
        initial, group = _first_group(bridge)
    bridge._session_dirty = False
    changed = _apply_operation(bridge, operation, group["group_id"], slot_id)
    assert changed["ok"], changed
    assert changed["can_undo"] is True
    if operation in ("spacing", "reset_group"):
        assert bridge._session_dirty is True
    undone = bridge.undo_link_move(1, "pag1")
    assert undone["ok"] and undone["undone"] is True, undone
    assert undone["groups"] == initial["groups"]
    assert set(undone) == set(bridge.get_page_link_groups(1, "pag1")) | {"undone"}
    redone = bridge.redo_link_move(1, "pag1")
    assert redone["ok"] and redone["redone"] is True, redone
    assert redone["groups"] == changed["groups"]
    assert set(redone) == set(bridge.get_page_link_groups(1, "pag1")) | {"redone"}


def test_link_undo_does_not_rollback_price_batches(tmp_path):
    ws, db, _path, _manifest = _workspace(tmp_path)
    bridge = _bridge(ws, db)
    edited = bridge.edit_cell(1, "199")
    assert edited["ok"], edited
    _payload, group = _first_group(bridge)
    moved = bridge.move_link_pair(
        1, "pag1", group["group_id"], group["pairs"][0]["slot_id"], delta_y_px=8.0
    )
    assert moved["ok"], moved
    undone = bridge.undo_link_move(1, "pag1")
    assert undone["undone"] is True, undone
    conn = sqlite3.connect(db)
    try:
        price = conn.execute("SELECT final_price FROM product_prices WHERE id=1").fetchone()[0]
        batch = conn.execute("SELECT rolled_back_at FROM change_batches ORDER BY id DESC LIMIT 1").fetchone()[0]
    finally:
        conn.close()
    assert price == "199"
    assert batch is None


def test_new_link_move_clears_redo_and_history_is_bounded(tmp_path):
    ws, db, _path, _manifest = _workspace(tmp_path)
    bridge = _bridge(ws, db)
    _payload, group = _first_group(bridge)
    pair = group["pairs"][0]
    bridge.move_link_pair(1, "pag1", group["group_id"], pair["slot_id"], delta_y_px=1.0)
    bridge.undo_link_move(1, "pag1")
    assert bridge.redo_link_move(1, "pag1")["redone"] is True
    bridge.undo_link_move(1, "pag1")
    bridge.move_link_pair(1, "pag1", group["group_id"], pair["slot_id"], delta_y_px=2.0)
    assert bridge.redo_link_move(1, "pag1")["redone"] is False
    for _ in range(55):
        bridge.move_link_pair(1, "pag1", group["group_id"], pair["slot_id"], delta_y_px=0.1)
    assert len(bridge._links_history[(1, "pag1")]["undo"]) == 50


def test_pair_key_disambiguates_repeated_slot_ids(tmp_path):
    ws, db, manifest_path, manifest = _workspace(tmp_path)
    second = copy.deepcopy(manifest["pages"][0]["price_layers"][0])
    second["layer_index"] = 12
    second["layer_path"] = "Pag 1 / Precios 2"
    manifest["pages"][0]["price_layers"].append(second)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    PE._CACHE._manifests.clear()
    bridge = _bridge(ws, db)
    payload = bridge.get_page_link_groups(1, "pag1")
    assert payload["ok"], payload
    keys = [pair["pair_key"] for group in payload["groups"] for pair in group["pairs"]]
    assert len(keys) == len(set(keys))
    assert "ligas:pag1:11::0" in keys and "ligas:pag1:12::0" in keys


def test_hidden_saved_group_is_never_reassigned_to_visible_layer(tmp_path):
    ws, db, manifest_path, manifest = _workspace(tmp_path)
    hidden = _price_layer(index=12, visible=False)
    manifest["pages"][0]["price_layers"].append(hidden)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    visible_groups = links_model.build_link_groups_from_manifest(manifest["pages"][0])
    assert [group.group_id for group in visible_groups] == ["ligas:pag1:11"]
    hidden_group = replace(
        visible_groups[0], group_id="ligas:pag1:11",
        pairs=[replace(pair, price_layer_index=12, dy_offset=25.0)
               for pair in visible_groups[0].pairs],
    )
    conn = sqlite3.connect(db)
    try:
        links_model.save_link_group(conn, hidden_group)
    finally:
        conn.close()
    assert SE._load_saved_link_overrides(manifest, manifest["pages"][0], str(db)) == {}


def test_sparse_spacing_matches_preview_and_export_pixels(tmp_path, monkeypatch):
    ws, db, manifest_path, manifest = _workspace(tmp_path)
    page = manifest["pages"][0]
    group = links_model.build_link_groups_from_manifest(page)[0]
    sparse = replace(group, pairs=group.pairs[3:5])
    spaced = links_model.apply_group_spacing(sparse, 10.0)["group"]
    assert links_model.compute_group_dy_base(spaced) == 0.0
    conn = sqlite3.connect(db)
    try:
        links_model.save_link_group(conn, spaced)
    finally:
        conn.close()
    _applied_manifest, applied_page = PE._apply_saved_link_calibration(
        manifest, page, str(db), "pag1"
    )
    preview_geom = PE.price_layer_geometry(applied_page["price_layers"][0], 1.0)
    captured = {}

    def fake_export(legacy, out_dir, options=None):
        captured.update(legacy)
        return SE.ExportReport(ok=True, slug="synthetic", out_dir=out_dir, pages=1)

    monkeypatch.setattr(SE, "export_manifest", fake_export)
    SE.export_from_manifest(str(manifest_path), str(db), str(tmp_path / "export"))
    export_layer = captured["pages"][0]["layers"][0]
    export_geom = SE._price_layer_geometry(export_layer, 1.0)
    assert preview_geom["baselines"] == export_geom["baselines"]
    preview_arr = np.full((400, 600, 4), 255, dtype=np.uint8)
    export_arr = preview_arr.copy()
    SE.render_layer(preview_arr, applied_page["price_layers"][0])
    SE.render_layer(export_arr, export_layer)
    assert np.array_equal(preview_arr, export_arr)


def test_render_plan_cache_reuses_geometry_but_not_translation(tmp_path):
    layer = _price_layer()
    base_arr = np.full((400, 600, 4), 255, dtype=np.uint8)
    moved_arr = base_arr.copy()
    SE.render_layer(base_arr, layer)
    moved = copy.deepcopy(layer)
    moved["calibration"]["first_baseline_dy"] += 7.0
    moved["calibration"]["left_dx"] = 5.0
    SE.render_layer(moved_arr, moved)
    assert np.array_equal(moved_arr[7:, 5:], base_arr[:-7, :-5])


def test_vectorized_dish_cleanup_matches_row_reference():
    rng = np.random.default_rng(7)
    background = rng.integers(0, 256, (40, 60, 4), dtype=np.uint8)
    original = rng.integers(0, 256, (40, 60, 4), dtype=np.uint8)
    layout = {"block": (5, 20), "x0": 10, "x1": 30, "rows": [(6, 10), (12, 16)]}
    expected = original.copy()
    strips = [background[y0:y1, 10:30].copy() for y0, y1 in layout["rows"]]
    sample = 3
    paper_samples = []
    for ya, yb in ((2, 5), (20, 23)):
        paper_samples.append(expected[ya:yb, 10:30].reshape(-1, 4))
    for xa, xb in ((7, 10), (30, 33)):
        paper_samples.append(expected[5:20, xa:xb].reshape(-1, 4))
    paper_color = np.median(np.concatenate(paper_samples), axis=0)
    ramp = np.arange(20)[:, None] / 19.0
    for ry0, ry1 in layout["rows"]:
        for y in range(ry0, ry1):
            left = background[y, 7:10]
            right = background[y, 30:33]
            lcolor = np.median(left, axis=0)
            rcolor = np.median(right, axis=0)
            expected[y, 10:30] = np.clip(
                lcolor[None, :] + (rcolor - lcolor)[None, :] * ramp, 0, 255
            ).astype(np.uint8)
    for strip, (y0, _y1), shift, dx in zip(
            strips, layout["rows"], (3, -2), (3, -2)):
        x = layout["x0"] + dx
        expected[y0 + shift:y0 + shift + strip.shape[0], x:x + strip.shape[1]] = strip
    actual = original.copy()
    SE._move_dish_with_price(actual, background, layout, [3.0, -2.0], [3.0, -2.0])
    assert np.array_equal(actual, expected)


def test_saved_offsets_move_guides_and_invalidate_cache(tmp_path):
    ws, db, manifest_path, manifest = _workspace(tmp_path)
    before = PE.get_page_guides(str(manifest_path), "pag1", str(db))
    assert before["ok"], before
    group = links_model.build_link_groups_from_manifest(manifest["pages"][0])[0]
    moved = group
    for pair in list(group.pairs):
        moved = links_model.apply_linked_move(moved, pair.slot_id, delta_y=25.0, delta_x_price=15.0)
    moved = links_model.apply_group_spacing(moved, 3.0)["group"]
    conn = sqlite3.connect(db)
    try:
        links_model.save_link_group(conn, moved)
    finally:
        conn.close()
    after = PE.get_page_guides(str(manifest_path), "pag1", str(db))
    assert after["ok"], after
    assert [g["x_px"] for g in after["vertical_guides"]] == [
        g["x_px"] + 15 for g in before["vertical_guides"]
    ]
    geometry = PE.page_price_geometry(manifest, manifest["pages"][0], str(db), "pag1")[11]
    for guide in after["horizontal_guides"]:
        assert guide["baseline_px"] == round(float(geometry["baselines"][guide["line_index"]]), 2)
    bridge = _bridge(ws, db)
    assert bridge.get_guides(1, "pag1")["horizontal_guides"] == after["horizontal_guides"]


def _inspect_layer(index, path, text):
    return {
        "index": index, "name": path.rsplit(" / ", 1)[-1], "path": path,
        "visible": True, "effective_visible": True,
        "bbox": {"top": 40, "left": 200, "bottom": 180, "right": 400},
        "text": {
            "text": text, "transform": [1, 0, 0, 1, 0, 0],
            "engine": {
                "text": text,
                "style_runs": [{
                    "start": 0, "end": len(text), "font_name": "Calibri", "font_size": 20,
                    "fill_color": {"Type": 2, "Values": [0, 0, 0, 0, 1]},
                }],
                "paragraph_runs": [{"start": 0, "end": len(text)}],
            },
        },
        "effects": None, "effects_legacy": None, "ancestor_group_effects": [],
    }


def _photoshop_inputs():
    inspect_result = {
        "file": "synthetic.tif", "width": 600, "height": 400, "dpi": 300.0,
        "color_mode": "CMYK", "errors": [], "fonts_used": {"Arial": 2},
        "groups": [{"name": "Pag 1", "path": "Pag 1", "visible": True}],
        "layers": [
            _inspect_layer(10, "Pag 1 / Platos", "Plato A\rPlato B"),
            _inspect_layer(11, "Pag 1 / Precios", "$100\r$110"),
        ],
        "text_layers": [],
    }
    inspect_result["text_layers"] = inspect_result["layers"]
    blueprint = {
        "template": {"id": 1, "metadata_json": {}},
        "slots": [{
            "layer_index": 11, "layer_path": "Pag 1 / Precios", "layer_name": "Precios",
            "page_name": "Pag 1", "line_index": 0,
        }],
    }
    return inspect_result, blueprint


def test_photoshop_job_moves_uniform_blocks_and_warns_for_individual_lines(tmp_path):
    ws, db, _path, manifest = _workspace(tmp_path)
    inspect_result, blueprint = _photoshop_inputs()
    group = replace(
        links_model.build_link_groups_from_manifest(manifest["pages"][0])[0],
        pairs=links_model.build_link_groups_from_manifest(manifest["pages"][0])[0].pairs[:2],
    )
    moved = group
    for pair in list(group.pairs):
        moved = links_model.apply_linked_move(moved, pair.slot_id, delta_y=20.0, delta_x_price=12.0)
    conn = sqlite3.connect(db)
    try:
        links_model.save_link_group(conn, moved)
    finally:
        conn.close()
    plan = {"ready_updates": [], "blocked": [], "unconfirmed": []}
    job = PSE.build_edit_job(
        inspect_result, blueprint, plan, str(tmp_path), str(tmp_path),
        installed_fonts={}, db_path=str(db),
    )
    moves = {move["layer_index"]: move for move in job["layout_moves"]}
    assert set(moves) == {10, 11}
    assert all(move["dx_px"] == 12.0 and move["dy_px"] == 20.0 for move in moves.values())
    assert moves[11]["layer_path"] == "Pag 1 / Precios"
    individual = links_model.apply_pair_move(moved, moved.pairs[0].slot_id, delta_y=7.0)
    conn = sqlite3.connect(db)
    try:
        links_model.save_link_group(conn, individual)
    finally:
        conn.close()
    warned = PSE.build_edit_job(
        inspect_result, blueprint, plan, str(tmp_path), str(tmp_path),
        installed_fonts={}, db_path=str(db),
    )
    assert warned["layout_moves"] == []
    assert any("movimientos individuales" in warning and "Pag 1" in warning
               and "JPG/PDF 0-PSD" in warning for warning in warned["warnings"])


def test_real_miviejop_warm_render_after_link_move(tmp_path):
    app = ROOT.parent / "01_AUTOCARTA_APP"
    source_db = app / "data" / "autocarta.sqlite"
    if not source_db.is_file():
        pytest.skip("falta la copia local 01_AUTOCARTA_APP")
    ws = tmp_path / "miviejop"
    (ws / "data").mkdir(parents=True)
    (ws / "compiled").mkdir()
    db = ws / "data" / "autocarta.sqlite"
    src = sqlite3.connect(source_db)
    dst = sqlite3.connect(db)
    try:
        src.backup(dst)
        rows = dict(src.execute(
            "SELECT id, metadata_json FROM templates WHERE id IN (26,27)"
        ).fetchall())
    finally:
        dst.close()
        src.close()
    missing = []
    for template_id in (26, 27):
        metadata_json = rows.get(template_id)
        relative = (json.loads(metadata_json).get("compiled_manifest")
                    if metadata_json else None)
        package = app / "compiled" / str(Path(relative).parent) if relative else None
        if not relative or not (package / "manifest.json").is_file():
            missing.append(str(template_id))
            continue
        shutil.copytree(package, ws / "compiled" / str(Path(relative).parent))
    if missing:
        pytest.skip(
            "01_AUTOCARTA_APP ya no tiene los templates %s con compiled/ "
            "(la BD vieja MIVIEJOP se retiró de la copia local)" % ", ".join(missing)
        )
    bridge = _bridge(ws, db)
    measurements = []
    for template_id, slug in ((26, "pag1"), (27, "pag2")):
        payload, group = _first_group_bridge(bridge, template_id, slug)
        pair = group["pairs"][0]
        warm = bridge.render_preview(template_id, "U.G", slug)
        assert warm["ok"], warm
        PE.wait_prewarm(timeout=10.0)
        samples = []
        for _ in range(5):
            moved = bridge.move_link_pair(
                template_id, slug, group["group_id"], pair["slot_id"], delta_y_px=1.0
            )
            assert moved["ok"], moved
            started = time.perf_counter()
            rendered = bridge.render_preview(template_id, "U.G", slug)
            samples.append((time.perf_counter() - started) * 1000.0)
            assert rendered["ok"], rendered
        median = statistics.median(samples)
        measurements.append(median)
        print("PERF MIVIEJOP template=%d page=%s warm_move_ms=%.2f" % (
            template_id, slug, median))
    assert max(measurements) < 120.0, measurements


def _first_group_bridge(bridge, template_id, slug):
    payload = bridge.get_page_link_groups(template_id, slug)
    assert payload["ok"], payload
    return payload, payload["groups"][0]
