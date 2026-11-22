"""Reemplazo de fuentes y movimiento individual plato/precio (hermetico, tmp_path)."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import sqlite3
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from autocarta import links_model, preview_engine
from autocarta.blueprint.store import BlueprintStore
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE
from autocarta.inspector import fonts_check
from autocarta.webview_bridge import AutoCartaBridge

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ICC_PATH = os.path.join(ROOT, "autocarta", "assets", "icc", "Coated_FOGRA39.icc")

LINES = ["PLATO A $10", "PLATO B $20", "PLATO C $30"]
TEXT = "\r".join(LINES)
_OFFSETS = []
_pos = 0
for _line in LINES:
    _OFFSETS.append(_pos)
    _pos += len(_line) + 1


def _decode(uri: str) -> np.ndarray:
    raw = base64.b64decode(uri.split(",", 1)[1])
    return np.asarray(Image.open(io.BytesIO(raw)).convert("RGB")).astype(np.int16)


def _export_jpg(project, out_dir) -> np.ndarray:
    opts = SE.ExportOptions(highlight_changes=False, export_print_pdf=False,
                            export_flat_tiff=False, write_report_json=False)
    report = SE.export_from_manifest(project.mpath, project.db, str(out_dir), opts)
    assert report.ok, report
    jpgs = sorted(out_dir.glob("*.jpg"))
    assert jpgs, "sin JPG de revision"
    return np.asarray(Image.open(jpgs[0]).convert("RGB")).astype(np.int16)


@pytest.fixture
def project(tmp_path):
    ws = tmp_path / "ws"
    compiled = ws / "compiled"
    data = ws / "data"
    compiled.mkdir(parents=True)
    data.mkdir()
    db = str(data / "autocarta.sqlite")
    store = BlueprintStore(db)
    store.close()

    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO products (id, brand_id, menu_type, section, canonical_name,"
        " display_name, created_at, updated_at) VALUES (1, 1, 'desayunos', '',"
        " 'A', 'A', '2026-01-01', '2026-01-01')")
    for k in range(3):
        conn.execute(
            "INSERT INTO product_prices (product_id, variant_id, price_label,"
            " current_price, final_price, active_in_variant, updated_at)"
            " VALUES (?, 1, 'default', ?, ?, 1, '2026-01-01')",
            (k + 1, LINES[k][-2:], str(int(LINES[k][-2:]) + 1)))
    conn.commit()
    conn.close()

    with open(ICC_PATH, "rb") as fh:
        icc = fh.read()
    bg = np.zeros((500, 1000, 4), dtype=np.uint8)
    for k in range(3):
        y = 110 + 60 * k
        bg[y - 12:y + 6, 100:300, :] = 255
    bg_path = compiled / "pag1_bg.tif"
    Image.fromarray(bg, "CMYK").save(str(bg_path), format="TIFF",
                                     icc_profile=icc, dpi=(300, 300))

    run = {"start": 0, "end": len(TEXT), "font_name": "ArialMT", "font_size": 36,
           "index": 0, "tracking": 0, "leading": 44,
           "fill_color": {"Values": [0, 0.0, 0.0, 0.0, 1.0]}}
    slots = []
    for k, line in enumerate(LINES):
        token = line.index("$") + _OFFSETS[k]
        slots.append({
            "id": k + 1, "slot_key": "slot%d" % (k + 1), "status": "auto_matched",
            "product_id": k + 1, "price_label": "default", "line_index": k,
            "layer_path": "Pag 1/price", "layer_name": "price", "layer_index": 50,
            "layer_text_sha256": hashlib.sha256(TEXT.encode("utf-8")).hexdigest(),
            "token_start": token, "token_end": token + 3,
            "original_token": line[line.index("$"):],
            "amount_start": token + 1, "amount_end": token + 3,
            "original_amount": line[-2:], "prefix": "$", "suffix": "",
            "matched_dish_text": line[:-3], "dish_layer_index": 49,
            "dish_bbox": {"top": 98 + 60 * k, "bottom": 116 + 60 * k,
                          "left": 100, "right": 300},
        })
    layer = {
        "layer_index": 50, "layer_path": "Pag 1/price", "layer_name": "price",
        "visible": True, "text": TEXT, "style_runs": [run],
        "paragraph_runs": [{"start": 0, "end": len(TEXT), "justification_code": 0}],
        "bbox": {"top": 80, "bottom": 320, "left": 400, "right": 900},
        "transform": [1.0, 0.0, 0.0, 1.0, 450.0, 80.0],
        "calibration": {"first_baseline_dy": 30.0, "baseline_deltas": [60.0, 60.0],
                        "rendered_lines": 3, "size_ratio": 1.0},
        "slots": slots,
    }
    manifest = {
        "template": {"id": 500, "variant_id": 1}, "width": 1000, "height": 500,
        "size_ratio": 1.0, "source": "",
        "pages": [{"slug": "pag1", "name": "Pag 1", "background": "pag1_bg.tif",
                   "background_path": "pag1_bg.tif",
                   "background_info": {"dpi": 300, "width": 1000, "height": 500},
                   "price_layers": [layer]}],
    }
    mpath = compiled / "manifest.json"
    with open(mpath, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False)

    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=db,
                             compiled_root=str(compiled),
                             exports_root=str(ws / "exports"))
    payload = bridge.get_page_link_groups(500, "pag1")
    assert payload["ok"], payload.get("error")
    return SimpleNamespace(ws=ws, db=db, mpath=str(mpath), bridge=bridge,
                           payload=payload, gid=payload["groups"][0]["group_id"])


def _pair(payload, slot_id):
    return next(p for p in payload["groups"][0]["pairs"] if p["slot_id"] == slot_id)


def _group(n=3):
    pairs = []
    for k in range(n):
        pairs.append(links_model.LinkPair(
            slot_id=k + 1, dish_label="Plato %d" % (k + 1), dish_layer_index=10,
            price_layer_index=50, line_index=k,
            dish_bbox={"top": 110.0 + 60 * k, "left": 100.0,
                       "bottom": 130.0 + 60 * k, "right": 300.0},
            price_bbox={"top": 110.0 + 60 * k, "left": 450.0,
                        "bottom": 130.0 + 60 * k, "right": 700.0}))
    return links_model.LinkGroup("ligas:pag1:50", 500, "pag1", pairs)


# --------------------------------------------------------------------------- #
# Feature 1: mapeo familia/peso y persistencia SQLite                          #
# --------------------------------------------------------------------------- #

def test_map_fonts_to_family_by_weight():
    installed = {"fonts": [
        {"postscript": "Target-Bold", "family": "Target", "file": "a.ttf",
         "subfamily": "Bold"},
        {"postscript": "Target-Regular", "family": "Target", "file": "b.ttf",
         "subfamily": "Regular"},
    ]}
    res = fonts_check.map_fonts_to_family(
        ["Source-Bold", "Source-Medium"], "Target", installed)
    assert res["target_family"] == "Target"
    assert res["available_styles"] == ["Bold", "Regular"]
    bold, medium = res["mappings"]
    assert bold["matched"] and bold["target_postscript"] == "Target-Bold"
    assert bold["rule_broken"] is False and bold["warning"] is None
    assert medium["matched"] is False and medium["target_postscript"] is None
    assert medium["warning"] == "La familia Target no tiene estilo Medium"
    assert medium["rule_broken"] is True and medium["fallback_style"] == "Bold"
    assert res["missing_styles"] == ["Medium"]


def test_font_overrides_sqlite_roundtrip(tmp_path):
    db = tmp_path / "fonts.sqlite"
    conn = sqlite3.connect(str(db))
    saved = fonts_check.save_font_overrides(conn, {
        "Source-Bold": {"target_postscript": "Arial-BoldMT",
                        "target_family": "Arial", "target_style": "Bold"},
        "Empty": {"target_postscript": ""},
    })
    assert set(saved) == {"Source-Bold"}
    loaded = fonts_check.load_font_overrides(str(db))
    assert loaded["Source-Bold"]["target_postscript"] == "Arial-BoldMT"
    assert fonts_check.resolve_font_override("ABCDEE+Source-Bold", loaded) == "Arial-BoldMT"

    fonts_check.save_font_overrides(conn, {"Source-Bold": None})
    assert fonts_check.load_font_overrides(conn) == {}
    fonts_check.save_font_overrides(conn, {
        "A": {"target_postscript": "X"}, "B": {"target_postscript": "Y"}})
    assert set(fonts_check.reset_font_overrides(conn, "A")) == {"B"}
    assert fonts_check.reset_font_overrides(conn) == {}
    conn.close()


def test_font_rpcs_and_render_changes(project, tmp_path):
    bridge = project.bridge
    fonts = bridge.get_project_fonts_and_installed(500)
    assert fonts["ok"], fonts.get("error")
    used = {item["source_font"]: item for item in fonts["used_fonts"]}
    assert "ArialMT" in used
    assert used["ArialMT"]["style_key"] == "Regular"
    assert used["ArialMT"]["layer_count"] == 1
    assert 500 in used["ArialMT"]["template_ids"]
    assert any(item["family"] == "Calibri" for item in fonts["installed_families"])
    assert "styles" in next(i for i in fonts["installed_families"] if i["family"] == "Calibri")

    preview = bridge.preview_font_family_mapping(["Source-Bold", "Source-Medium"], "Calibri")
    assert preview["ok"]
    assert preview["mappings"][0]["target_postscript"] == "Calibri-Bold"

    bad = bridge.save_font_overrides({"ArialMT": {"target_postscript": "NoSuchFont-XX"}})
    assert bad["ok"] is False

    before = _decode(preview_engine.render_page_preview(
        project.mpath, project.db, 1, "pag1", prewarm=False)["image_data_uri"])
    jpg_before = _export_jpg(project, tmp_path / "before")

    saved = bridge.save_font_overrides({
        "ArialMT": {"target_postscript": "Calibri-Bold", "target_family": "Calibri",
                    "target_style": "Bold"}})
    assert saved["ok"] and saved["count"] == 1
    after = _decode(preview_engine.render_page_preview(
        project.mpath, project.db, 1, "pag1", prewarm=False)["image_data_uri"])
    jpg_after = _export_jpg(project, tmp_path / "after")
    assert int(np.abs(after - before).max()) > 20
    assert int(np.abs(jpg_after - jpg_before).max()) > 20

    reset = bridge.reset_font_overrides()
    assert reset["ok"] and reset["overrides"] == {}
    again = _decode(preview_engine.render_page_preview(
        project.mpath, project.db, 1, "pag1", prewarm=False)["image_data_uri"])
    assert np.array_equal(again, before)


# --------------------------------------------------------------------------- #
# Feature 2: funciones puras de movimiento individual                          #
# --------------------------------------------------------------------------- #

def test_apply_pair_move_affects_only_one_pair():
    group = _group()
    moved = links_model.apply_pair_move(group, 2, delta_x=20.0, delta_y=-5.0)
    assert group.pairs[1] == _group().pairs[1]
    assert moved.pairs[1].dx_offset == 20.0 and moved.pairs[1].dy_offset == -5.0
    assert moved.pairs[1].dish_bbox["left"] == 120.0
    assert moved.pairs[1].price_bbox["left"] == 470.0
    assert moved.pairs[0].dx_offset == 0 and moved.pairs[2].dx_offset == 0
    assert moved.pairs[0].dish_bbox == group.pairs[0].dish_bbox

    no_price_x = links_model.apply_pair_move(
        group, 2, delta_x=20.0, delta_y=0.0, move_price_with_x=False)
    assert no_price_x.pairs[1].price_bbox["left"] == 450.0
    assert no_price_x.pairs[1].price_dx_offset == -20.0
    assert no_price_x.pairs[1].dx_offset + no_price_x.pairs[1].price_dx_offset == 0.0


def test_price_x_move_and_set_offsets():
    group = _group()
    moved = links_model.apply_price_x_move(group, 2, 25.0)
    assert moved.pairs[1].price_bbox["left"] == 475.0
    assert moved.pairs[1].dish_bbox == group.pairs[1].dish_bbox
    assert moved.pairs[1].dy_offset == 0.0 and moved.pairs[1].price_dx_offset == 25.0

    exact = links_model.set_pair_offsets(group, 2, dx=10.0, dy=-5.0, price_dx=30.0)
    pair = exact.pairs[1]
    assert (pair.dx_offset, pair.dy_offset, pair.price_dx_offset) == (10.0, -5.0, 20.0)
    assert pair.dish_bbox["left"] == 110.0 and pair.price_bbox["left"] == 480.0
    assert pair.dish_bbox["top"] == group.pairs[1].dish_bbox["top"] - 5.0


def test_align_and_reset_pair():
    group = _group()
    moved = links_model.apply_price_x_move(group, 2, 25.0)
    aligned = links_model.align_group(moved, "prices_x", anchor_slot_id=1)
    assert [p.dx_offset + p.price_dx_offset for p in aligned.pairs] == [0.0, 0.0, 0.0]
    assert [p.dx_offset for p in aligned.pairs] == [0.0, 0.0, 0.0]

    dish_moved = links_model.apply_pair_move(group, 2, delta_x=40.0)
    aligned_dishes = links_model.align_group(dish_moved, "dishes_x", anchor_slot_id=1)
    assert [p.dx_offset for p in aligned_dishes.pairs] == [0.0, 0.0, 0.0]

    restored = links_model.reset_pair(dish_moved, 2)
    assert restored.pairs[1] == group.pairs[1]


def test_legacy_json_without_price_dx_offset():
    group = _group()
    data = links_model._group_to_dict(group)
    del data["pairs"][0]["price_dx_offset"]
    restored = links_model._group_from_dict(json.loads(json.dumps(data)))
    assert restored.pairs[0].price_dx_offset == 0.0


# --------------------------------------------------------------------------- #
# Feature 2: RPCs y render individual                                          #
# --------------------------------------------------------------------------- #

def test_individual_move_rpcs_serialization(project):
    bridge = project.bridge
    base = project.payload
    other, target = 1, 2

    moved = bridge.move_link_pair(500, "pag1", project.gid, target,
                                  delta_x_px=40.0, delta_y_px=0.0)
    assert moved["ok"], moved.get("error")
    for pair in moved["groups"][0]["pairs"]:
        old = _pair(base, pair["slot_id"])
        if pair["slot_id"] == target:
            assert pair["dx_offset"] == 40.0
            assert pair["price_dx_offset"] == 0.0
            assert pair["dish_box"]["x"] == pytest.approx(old["dish_box"]["x"] + 0.04, abs=1e-4)
            assert pair["price_box"]["x"] == pytest.approx(old["price_box"]["x"] + 0.04, abs=1e-4)
        else:
            assert pair["dx_offset"] == 0.0
            assert pair["dish_box"] == old["dish_box"]

    bridge.reset_link_pair(500, "pag1", project.gid, target)
    priced = bridge.move_link_price_x(500, "pag1", project.gid, target, delta_x_px=25.0)
    assert priced["ok"]
    pair = _pair(priced, target)
    old = _pair(base, target)
    assert pair["price_dx_offset"] == 25.0
    assert pair["dish_box"] == old["dish_box"]
    assert pair["price_box"]["x"] == pytest.approx(old["price_box"]["x"] + 0.025, abs=1e-4)
    assert pair["price_box"]["y"] == pytest.approx(old["price_box"]["y"], abs=1e-6)

    exact = bridge.set_link_pair_offsets(500, "pag1", project.gid, target,
                                         dx_px=10.0, dy_px=-5.0, price_dx_px=30.0)
    assert exact["ok"]
    pair, old = _pair(exact, target), _pair(base, target)
    assert pair["dx_offset"] == 10.0 and pair["dy_offset"] == -5.0
    assert pair["price_dx_offset"] == 20.0
    assert pair["dish_box"]["x"] == pytest.approx(old["dish_box"]["x"] + 0.01, abs=1e-4)
    assert pair["price_box"]["x"] == pytest.approx(old["price_box"]["x"] + 0.03, abs=1e-4)

    aligned = bridge.align_link_group(500, "pag1", project.gid,
                                      target="prices_x", anchor_slot_id=other)
    assert aligned["ok"]
    anchor_x = _pair(aligned, other)["price_box"]["x"]
    assert all(p["price_box"]["x"] == pytest.approx(anchor_x, abs=1e-6)
               for p in aligned["groups"][0]["pairs"])

    bridge.move_link_pair(500, "pag1", project.gid, target, delta_x_px=40.0)
    dishes = bridge.align_link_group(500, "pag1", project.gid,
                                     target="dishes_x", anchor_slot_id=other)
    assert dishes["ok"]
    dish_x = _pair(dishes, other)["dish_box"]["x"]
    assert all(p["dish_box"]["x"] == pytest.approx(dish_x, abs=1e-6)
               for p in dishes["groups"][0]["pairs"])

    bridge.reset_link_pair(500, "pag1", project.gid, target)
    ymoved = bridge.move_link_pair(500, "pag1", project.gid, target,
                                   delta_x_px=0.0, delta_y_px=-15.0)
    assert ymoved["ok"]
    assert _pair(ymoved, target)["price_box"]["y"] == pytest.approx(
        _pair(base, target)["price_box"]["y"] - 0.03, abs=1e-4)
    assert _pair(ymoved, other)["price_box"]["y"] == pytest.approx(
        _pair(base, other)["price_box"]["y"], abs=1e-6)

    bridge.reset_link_pair(500, "pag1", project.gid, target)
    clean = bridge.get_page_link_groups(500, "pag1")
    assert _pair(clean, target)["dish_box"] == _pair(base, target)["dish_box"]
    assert _pair(clean, target)["price_box"] == _pair(base, target)["price_box"]


def test_individual_move_render_preview_and_exporter(project, tmp_path):
    before = _decode(preview_engine.render_page_preview(
        project.mpath, project.db, 1, "pag1", prewarm=False)["image_data_uri"])
    jpg_before = _export_jpg(project, tmp_path / "before")

    moved = project.bridge.move_link_pair(500, "pag1", project.gid, 2,
                                          delta_x_px=40.0, delta_y_px=0.0)
    assert moved["ok"]
    after = _decode(preview_engine.render_page_preview(
        project.mpath, project.db, 1, "pag1", prewarm=False)["image_data_uri"])
    jpg_after = _export_jpg(project, tmp_path / "after")

    for img in (after, jpg_after):
        diff = np.abs(img - before).max(axis=2)
        ys, xs = np.nonzero(diff > 20)
        assert ys.size > 0, "el movimiento individual no cambio pixeles"
        assert 90 <= ys.min() and ys.max() <= 230, (ys.min(), ys.max())
        assert xs.min() >= 90
        assert not np.any(diff[:80, :]), "el fondo fuera del renglon cambio"
        assert not np.any(diff[240:, :]), "el fondo fuera del renglon cambio"


# --------------------------------------------------------------------------- #
# Regresiones encontradas en QA E2E sobre 28 archivos maestros reales          #
# --------------------------------------------------------------------------- #

def test_norm_layer_inherits_none_font_size_across_runs():
    """Regresion (Menu 3 Tri-fold outside.psd): runs con font_size=None no crashean."""
    layer = {
        "style_runs": [
            {"start": 0, "end": 1, "font_name": "ArialMT", "font_size": 14.0},
            {"start": 1, "end": 4, "font_name": "ArialMT", "font_size": None},
            {"start": 4, "end": 7, "font_name": "ArialMT", "font_size": None},
        ],
        "paragraph_runs": [],
        "transform": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        "match_text": "$16.50\r",
    }
    norm = SE._norm_layer(layer)
    assert [r["font_size"] for r in norm["style_runs"]] == [14.0, 14.0, 14.0]


def test_sparse_line_index_offsets_use_raw_line_index():
    """Regresion (MVC Comidas Pag 3): line_dy_offsets con lineas vacias usa vline['line']."""
    layer = {
        "style_runs": [{
            "start": 0, "end": 18, "font_name": "ArialMT", "font_size": 24.0,
            "leading": 30.0, "auto_leading": False, "tracking": 0,
            "fill_color": {"space": "CMYK", "Values": [1.0, 0.0, 0.0, 0.0, 1.0]},
        }],
        "paragraph_runs": [{"start": 0, "end": 18, "justification": "left"}],
        "transform": [1.0, 0.0, 0.0, 1.0, 100.0, 100.0],
        "bbox": {"top": 80, "left": 90, "bottom": 300, "right": 220},
        "text": "$10\r\r\r$20\r\r\r$30",
        "new_text": "$10\r\r\r$20\r\r\r$30",
    }
    g0 = SE._price_layer_geometry(layer, 1.0, cal_override={})
    g1 = SE._price_layer_geometry(layer, 1.0, cal_override={"line_dy_offsets": {3: 25.0}})
    assert g0 is not None and g1 is not None
    assert set(g0["baselines"].keys()) == {0, 3, 6}
    assert g1["baselines"][0] == pytest.approx(g0["baselines"][0], abs=0.1)
    assert g1["baselines"][3] == pytest.approx(g0["baselines"][3] + 25.0, abs=0.1)
    assert g1["baselines"][6] == pytest.approx(g0["baselines"][6], abs=0.1)


def test_preflight_clears_missing_fonts_after_override(project):
    """Regresion: get_export_preflight descuenta fuentes faltantes ya reemplazadas."""
    conn = sqlite3.connect(project.db)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO brands (id, code, name, created_at) "
            "VALUES (1, 'DEMO', 'Demo', '2026-01-01')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO variants (id, brand_id, code, name) "
            "VALUES (1, 1, 'General', 'General')"
        )
        conn.execute(
            "INSERT OR IGNORE INTO templates "
            "(id, brand_id, variant_id, menu_type, name, file_path, file_name, created_at) "
            "VALUES (500, 1, 1, 'desayunos', 'Demo', '', 'demo.tif', '2026-01-01')"
        )
        conn.commit()
    finally:
        conn.close()

    with open(project.mpath, encoding="utf-8") as fh:
        man = json.load(fh)
    man["pages"][0]["price_layers"][0]["style_runs"][0]["font_name"] = "LemonMilkFakeMissing"
    with open(project.mpath, "w", encoding="utf-8") as fh:
        json.dump(man, fh)

    pf_before = project.bridge.get_export_preflight([500], "General")
    assert pf_before.get("ok"), pf_before
    assert "LemonMilkFakeMissing" in (pf_before.get("missing_fonts") or [])

    sv = project.bridge.save_font_overrides({
        "LemonMilkFakeMissing": {
            "target_postscript": "Calibri-Bold",
            "target_family": "Calibri",
            "target_style": "Bold",
            "rule_broken": True,
        }
    }, 500)
    assert sv["ok"]
    pf_after = project.bridge.get_export_preflight([500], "General")
    assert pf_after.get("ok"), pf_after
    assert "LemonMilkFakeMissing" not in (pf_after.get("missing_fonts") or [])
    project.bridge.reset_font_overrides(None, 500)


def test_composite_inpaint_rerenders_on_font_override_without_price_edit(project, tmp_path):
    """Regresion (MVC): reemplazar fuente en capa composite_inpaint sin editar precio re-renderiza."""
    with open(project.mpath, encoding="utf-8") as fh:
        man = json.load(fh)
    man["pages"][0]["price_layers"][0]["composite_inpaint"] = True
    with open(project.mpath, "w", encoding="utf-8") as fh:
        json.dump(man, fh)

    jpg_before = _export_jpg(project, tmp_path / "comp_before")
    sv = project.bridge.save_font_overrides({
        "ArialMT": {
            "target_postscript": "Calibri-Bold",
            "target_family": "Calibri",
            "target_style": "Bold",
            "rule_broken": True,
        }
    }, 500)
    assert sv["ok"]
    jpg_after = _export_jpg(project, tmp_path / "comp_after")
    assert int(np.abs(jpg_after - jpg_before).max()) > 20
    project.bridge.reset_font_overrides(None, 500)
