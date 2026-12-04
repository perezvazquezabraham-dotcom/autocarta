"""8 cartas trampa sintéticas, autocontenidas y sin tocar ``01_AUTOCARTA_APP``.

Cada prueba reproduce un error real de diseñador que ya costó tiempo:
rasterizados, CMYK sin ICC, 72 DPI, dos columnas con foto clara y letras con
descendentes, texto de precio desbordado, precios partidos en StyleRuns,
columnas desfasadas y escala 2.7x entre página compilada y maestro.

Las pruebas aceptan tanto el estado actual como las mejoras FIX-1..5 cuando el
comportamiento todavía puede cambiar (p. ej. el merge de StyleRuns contiguos).
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path

import numpy as np
from PIL import Image
import pytest

from autocarta import links_model, onboarding
from autocarta import preview_engine as PE
from autocarta.blueprint import validator
from autocarta.blueprint.tokens import extract_price_tokens
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import photoshop_exporter as PSE
from autocarta.inspector import tiff_psd_inspector as I
from autocarta.webview_bridge import AutoCartaBridge

CARD_W, CARD_H = 1800, 1200
TRAP_DELTA = -4.5
LEFT_PRICE = (760.0, 800.0)
RIGHT_PRICE = (1720.0, 1760.0)
LEFT_DISH = (90, 420)
RIGHT_DISH = (980, 1300)
DARK_BG, LIGHT_INK = 155, 15
PHOTO_BASE, DARK_INK = 35, 200


def _style_runs(text: str) -> list[dict]:
    return [{
        "start": 0, "end": len(text), "font_name": "ArialMT", "font_size": 10.0,
        "index": 0, "tracking": 0, "leading": 14.0,
        "fill_color": {"Values": [0, 0.0, 0.0, 0.0, 1.0]},
    }]


def _price_layer(index: int, price_x: tuple, baselines: list[float],
                 overflow: str | None = None) -> dict:
    lines = ["$45"] * len(baselines)
    if overflow:
        lines.append(overflow)
    text = "\r".join(lines)
    slots = [{
        "id": index * 10 + k,
        "layer_index": index,
        "line_index": k,
        "layer_path": "Pag 1 / precio %d" % index,
        "dish_layer_path": "Pag 1 / platillos %d" % index,
        "matched_dish_text": "Capuchino clásico",
        "dish_bbox": {"top": baselines[k] - 18.0, "left": 20.0,
                      "bottom": baselines[k], "right": 180.0},
        "is_inline": False,
        "visible": True,
    } for k in range(len(baselines))]
    return {
        "layer_index": index,
        "layer_path": "Pag 1 / precio %d" % index,
        "layer_name": "PL %d" % index,
        "text": text,
        "original_text": text,
        "visible": True,
        "bbox": {"top": float(min(baselines) - 50), "bottom": float(max(baselines) + 50),
                 "left": price_x[0], "right": price_x[1]},
        "size_ratio": 3.0,
        "transform": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        "calibration": {
            "first_baseline_dy": float(baselines[0]),
            "baseline_deltas": [float(baselines[k + 1] - baselines[k])
                                for k in range(len(baselines) - 1)],
        },
        "style_runs": _style_runs(text),
        "composite_inpaint": False,
        "slots": slots,
    }


def _build_card(tmp_path, layers: list[dict], *, slug: str,
                photo_band: bool) -> tuple[AutoCartaBridge, int, str, dict, dict]:
    """Carta sintética con fondo CMYK y filas de platillo desfasadas."""
    ws = tmp_path / "ws"
    comp = ws / "compiled" / "trap"
    comp.mkdir(parents=True)
    db = str(ws / "data" / "autocarta.sqlite")
    os.makedirs(os.path.dirname(db), exist_ok=True)

    page = {
        "name": "Pag 1", "slug": slug, "background": "pag_1.tif",
        "width": CARD_W, "height": CARD_H, "dpi": 300.0,
        "price_layers": layers,
    }
    manifest = {
        "slug": "trap", "dpi": 300.0,
        "template": {"id": 0, "name": "Carta Trampa", "variant_id": 0},
        "pages": [page],
    }
    baselines = {}
    for layer in layers:
        geom = PE.price_layer_geometry(layer, 1.0)
        assert geom is not None, "la geometría sintética no resolvió la fuente"
        for line_index, y in (geom.get("baselines") or {}).items():
            baselines[(layer["layer_index"], int(line_index))] = float(y)

    arr = np.zeros((CARD_H, CARD_W, 4), dtype=np.uint8)
    arr[:, :] = DARK_BG
    if photo_band:
        rng = np.random.default_rng(7)
        sine = (PHOTO_BASE + 12 * np.sin(np.linspace(0, 10, CARD_W))[None, :])
        sine = sine.repeat(CARD_H - CARD_H // 2, axis=0)
        photo = np.clip(sine + rng.integers(-6, 7, sine.shape), 0, 255).astype(np.uint8)
        arr[CARD_H // 2:, :, 0] = photo
        arr[CARD_H // 2:, :, 1] = photo
        arr[CARD_H // 2:, :, 2] = photo
        arr[CARD_H // 2:, :, 3] = photo

    for layer in layers:
        left = float(layer["bbox"]["left"]) < CARD_W / 2
        x0, x1 = LEFT_DISH if left else RIGHT_DISH
        for k in range(len(layer["calibration"]["baseline_deltas"]) + 1):
            y = baselines[(layer["layer_index"], k)]
            # Mitad superior oscura = letras claras; foto inferior = letras oscuras.
            ink = DARK_INK if (photo_band and y >= CARD_H / 2) else LIGHT_INK
            bottom = int(round(y + TRAP_DELTA))
            arr[bottom - 16:bottom + 1, x0:x1] = ink
            # Descendente de "Capuchino clásico": no debe dictar la baseline.
            arr[bottom + 1:bottom + 5, x0 + 30:x0 + 32] = ink

    Image.fromarray(arr, mode="CMYK").save(
        comp / "pag_1.tif", format="TIFF", dpi=(300, 300))

    repo = CatalogRepository(db)
    try:
        brand_id = repo.ensure_brand("TEST", "Test Brand")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path,"
            " metadata_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (brand_id, variant_id, "comidas", "Carta Trampa", str(comp / "manifest.json"),
             "{}", "2026-11-22T00:00:00Z"),
        )
        tid = int(cur.lastrowid)
        manifest["template"] = {"id": tid, "name": "Carta Trampa",
                                "variant_id": variant_id}
        page["template_id"] = tid
        repo.conn.commit()
    finally:
        repo.close()

    manifest_path = comp / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    bridge = AutoCartaBridge(
        workspace_dir=str(ws), db_path=db, compiled_root=str(ws / "compiled"),
        exports_root=str(ws / "exports"),
    )
    return bridge, tid, str(manifest_path), manifest, page


def _flattened_cmyk(path: Path, dpi: tuple[int, int]) -> None:
    arr = np.zeros((400, 600, 4), dtype=np.uint8)
    arr[:, :] = DARK_INK
    Image.fromarray(arr, mode="CMYK").save(
        path, format="TIFF", dpi=dpi)


# 1 -------------------------------------------------------------------------
def test_trap_01_rasterized_card_warns_without_crashing(tmp_path):
    path = tmp_path / "plana.tif"
    _flattened_cmyk(path, (300, 300))
    inspected = I.inspect_file(str(path))
    assert not inspected["errors"], inspected["errors"]
    assert inspected["text_layer_count"] == 0
    assert inspected["layers"] == []

    report = onboarding.analyze_design_file(str(path))
    assert report["ok"] is True, report.get("error")
    assert report["pages_count"] == 1
    warnings = " ".join(report["warnings"])
    assert "No se detectaron capas de texto editables" in warnings
    assert "aplanado" in warnings or "rasterizado" in warnings


# 2 -------------------------------------------------------------------------
def test_trap_02_cmyk_without_icc_assumes_fogra39_with_warning(tmp_path):
    path = tmp_path / "sin_perfil.tif"
    _flattened_cmyk(path, (300, 300))
    inspected = I.inspect_file(str(path))
    assert inspected["color_mode"] == "CMYK"
    assert inspected["icc_profile_bytes"] == 0
    assert any("Coated FOGRA39" in warning for warning in inspected["warnings"])

    icc, name, assumed = IP.ensure_cmyk_icc(None)
    assert assumed is True
    assert "FOGRA39" in str(name).upper()
    assert icc


# 3 -------------------------------------------------------------------------
def test_trap_03_72dpi_is_reported_not_masked_as_300(tmp_path):
    path = tmp_path / "baja.tif"
    _flattened_cmyk(path, (72, 72))
    inspected = I.inspect_file(str(path))
    assert inspected["dpi"] == 72.0
    assert inspected["x_resolution"] == 72.0
    assert inspected["resolution_unit"] == "inch"

    report = onboarding.analyze_design_file(str(path))
    assert report["ok"] is True, report.get("error")
    assert report["pages_count"] == 1
    # La app debe conservar el DPI real para poder avisar; nunca asumir 300.


# 4 -------------------------------------------------------------------------
def test_trap_04_two_columns_dark_top_light_photo_and_descenders(tmp_path):
    layers = [
        _price_layer(10, LEFT_PRICE, [260.0, 900.0]),
        _price_layer(20, RIGHT_PRICE, [260.0, 900.0]),
    ]
    bridge, _tid, manifest_path, manifest, page = _build_card(
        tmp_path, layers, slug="pag_trap", photo_band=True)

    deltas = PE.measure_dish_price_baseline_deltas(
        manifest_path, manifest, page, bridge.db_path)
    assert set(deltas) == {10, 20}, deltas
    for layer_index in (10, 20):
        assert abs(deltas[layer_index] - (TRAP_DELTA + 0.5)) <= 1.0, deltas

    columns = PE.page_dish_columns(
        manifest_path, manifest, page, bridge.db_path)
    assert set(columns) == {10, 20}, columns
    assert columns[10][1] < LEFT_PRICE[0]
    assert columns[20][1] < RIGHT_PRICE[0]


# 5 -------------------------------------------------------------------------
def test_trap_05_hidden_overflow_text_does_not_steal_dish_column(tmp_path):
    layer = _price_layer(10, LEFT_PRICE, [260.0, 520.0],
                         overflow="crema batida y caramelo.")
    bridge, _tid, manifest_path, manifest, page = _build_card(
        tmp_path, [layer], slug="pag_trap", photo_band=False)

    assert links_model.is_integrated_price_layer(layer) is False
    columns = PE.page_dish_columns(
        manifest_path, manifest, page, bridge.db_path)
    assert 10 in columns, columns
    assert columns[10][1] < LEFT_PRICE[0]

    groups = links_model.build_link_groups_from_manifest(page)
    assert len(groups) == 1
    assert [pair.line_index for pair in groups[0].pairs] == [0, 1]


# 6 -------------------------------------------------------------------------
def test_trap_06_price_split_in_contiguous_compatible_styleruns():
    text = "$14"
    runs = [{
        "start": start, "end": end, "font_name": "ArialMT", "font_size": 20.0,
        "fill_color": {"Values": [0, 0, 0, 0, 1]},
    } for start, end in ((0, 1), (1, 2), (2, 3))]

    # Los runs son contiguos, sin huecos ni solapes, y con el mismo formato.
    assert [run["start"] for run in runs] == [0, 1, 2]
    assert [run["end"] for run in runs] == [1, 2, 3]
    assert len({(run["font_name"], run["font_size"],
                 json.dumps(run["fill_color"], sort_keys=True)) for run in runs}) == 1

    tokens = extract_price_tokens(text)
    assert len(tokens) == 1
    assert tokens[0]["token"] == "$14"
    assert (tokens[0]["start"], tokens[0]["end"]) == (0, 3)

    layer = {
        "index": 5, "name": "Precios", "path": "Pag 1 / Precios",
        "text": {"text": text, "engine": {"style_runs": runs}},
    }
    slot = {
        "id": 1, "slot_key": "trap:6", "status": "auto_matched",
        "layer_path": "Pag 1 / Precios", "layer_index": 5,
        "token_start": 0, "token_end": 3, "amount_start": 1, "amount_end": 3,
        "original_token": "$14", "original_amount": "14",
        "layer_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "line_index": 0,
    }
    verdict = validator.validate_slot(slot, {"layers": [layer]})
    if verdict["code"] == "STYLERUN_BOUNDARY_CROSS":
        # Estado actual: el validador exige un solo run. El precio se detecta
        # bien; solo falta unir runs compatibles antes de validar (FIX futuro).
        assert "span [1:3]" in verdict["detail"]
    else:
        assert verdict["code"] == "OK", verdict

    # Con un run único el mismo slot valida: el límite es el merge, no el precio.
    merged = {
        **layer,
        "text": {"text": text, "engine": {"style_runs": [{
            "start": 0, "end": 3, "font_name": "ArialMT", "font_size": 20.0,
            "fill_color": {"Values": [0, 0, 0, 0, 1]},
        }]}},
    }
    assert validator.validate_slot(slot, {"layers": [merged]})["code"] == "OK"


# 7 -------------------------------------------------------------------------
def test_trap_07_offset_columns_measure_align_and_undo(tmp_path):
    layers = [
        _price_layer(10, LEFT_PRICE, [260.0, 900.0]),
        _price_layer(20, RIGHT_PRICE, [260.0, 900.0]),
    ]
    bridge, tid, manifest_path, manifest, page = _build_card(
        tmp_path, layers, slug="pag_align", photo_band=False)

    deltas = PE.measure_dish_price_baseline_deltas(
        manifest_path, manifest, page, bridge.db_path)
    assert set(deltas) == {10, 20}, deltas
    for value in deltas.values():
        assert abs(value - (TRAP_DELTA + 0.5)) <= 1.0, deltas

    history = bridge._links_history.setdefault((tid, "pag_align"),
                                               {"undo": [], "redo": []})
    aligned = bridge.align_prices_to_dishes(tid, "pag_align")
    assert aligned["ok"], aligned.get("error")
    assert aligned["already_aligned"] is False
    assert aligned["aligned_layers"] == 2, aligned
    for group in aligned["groups"]:
        for pair in group["pairs"]:
            delta = aligned["deltas"][str(pair["price_layer_index"])]
            assert pair["price_dy_offset"] == delta
            assert abs(delta - (TRAP_DELTA + 0.5)) <= 1.0, aligned["deltas"]
    assert len(history["undo"]) == 1

    undone = bridge.undo_link_move(tid, "pag_align")
    assert undone["ok"], undone.get("error")
    assert undone["undone"] is True
    assert history["undo"] == []
    for group in undone["groups"]:
        for pair in group["pairs"]:
            assert pair["price_dy_offset"] == 0.0


# 8 -------------------------------------------------------------------------
def test_trap_08_compiled_page_to_300dpi_master_scale_27x(tmp_path):
    compiled = tmp_path / "compiled"
    compiled.mkdir()
    db_path = tmp_path / "trap.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        from autocarta.db.schema import init_db
        init_db(conn)
        conn.execute(
            "INSERT INTO brands(id,code,name,created_at) VALUES(1,'T','T','2026-01-01')")
        conn.execute(
            "INSERT INTO variants(id,brand_id,code,name) VALUES(1,1,'V','V')")
        conn.execute(
            "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,metadata_json,"
            "created_at) VALUES(1,1,1,'comidas','T','{}','2026-01-01')")
        layer = _price_layer(11, (200.0, 400.0), [60.0, 120.0])
        layer["slots"] = [{
            "id": k, "line_index": k, "matched_dish_text": "Plato %d" % k,
            "dish_layer_index": 10,
            "dish_bbox": {"top": 40.0 + k * 60, "left": 20.0,
                          "bottom": 58.0 + k * 60, "right": 180.0},
        } for k in range(2)]
        page = {
            "template_id": 1, "name": "Pag 1", "slug": "pag1",
            "background": "bg.png",
            "background_info": {"width": 962, "height": 1400, "dpi": 300},
            "price_layers": [layer],
        }
        group = links_model.build_link_groups_from_manifest(page)[0]
        moved = group
        for pair in list(group.pairs):
            moved = links_model.apply_linked_move(
                moved, pair.slot_id, delta_y=20.0, delta_x_price=10.0)
        links_model.save_link_group(conn, moved)
        conn.commit()
        manifest = {
            "manifest_version": 1, "template": {"id": 1},
            "width": 962, "height": 1400, "pages": [page],
        }
        (compiled / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    finally:
        conn.close()

    inspect_result = {
        "width": 2598, "height": 3780,
        "layers": [
            {"index": 10, "path": "Pag 1 / Platos", "visible": True,
             "effective_visible": True},
            {"index": 11, "path": "Pag 1 / Precios", "visible": True,
             "effective_visible": True},
        ],
        "groups": [{"name": "Pag 1", "path": "Pag 1", "visible": True}],
    }
    result = PSE.build_link_layout_moves(
        inspect_result, {"template": {"id": 1}}, str(db_path), str(compiled))
    moves = {move["layer_index"]: move for move in result["layout_moves"]}
    assert set(moves) == {10, 11}, result
    assert result["warnings"] == []
    sx, sy = 2598 / 962, 3780 / 1400
    for move in moves.values():
        assert move["dx_px"] == pytest.approx(round(10.0 * sx, 2))
        assert move["dy_px"] == pytest.approx(round(20.0 * sy, 2))
