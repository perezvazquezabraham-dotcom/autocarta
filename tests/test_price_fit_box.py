from __future__ import annotations

import json
import os

import numpy as np
import pytest
from PIL import Image

from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE
from autocarta.overflow_check import detect_catalog_overflows
from autocarta.webview_bridge import AutoCartaBridge


@pytest.fixture(autouse=True)
def _system_font(monkeypatch):
    path = SE._fallback_font_path()
    monkeypatch.setattr(SE, "_resolve_font_for_render", lambda _name: path)


def _run(text: str, size: float = 60.0) -> dict:
    return {
        "index": 0,
        "start": 0,
        "end": max(1, len(text)),
        "font_name": "Arial",
        "font_size": size,
        "leading": size * 1.2,
        "auto_leading": True,
        "tracking": 0,
        "fill_color": {"Type": 2, "Values": [0.0, 0.0, 0.0, 0.0, 1.0]},
    }


def _layer(original: str, new: str, box_w: float = 20.0,
           font_size: float = 60.0, calibration: dict | None = None) -> dict:
    left = 100.0
    return {
        "layer_index": 10,
        "layer_path": "Pag 1 / Precio",
        "text": original,
        "match_text": original,
        "original_text": original,
        "new_text": new,
        "bbox": {"top": 60, "left": left, "bottom": 140, "right": left + box_w},
        "transform": [1.0, 0.0, 0.0, 1.0, left, 100.0],
        "shape_type": 0,
        "style_runs": [_run(new, font_size)],
        "paragraph_runs": [{
            "index": 0, "start": 0, "end": max(1, len(new)),
            "justification": "left", "justification_code": 0,
        }],
        "calibration": calibration or {},
    }


def _render(layer: dict, shrink_to_fit: bool = False) -> tuple[np.ndarray, np.ndarray]:
    arr = np.full((180, 260, 4), 255, dtype=np.uint8)
    SE.render_layer(arr, layer, 1.0, shrink_to_fit=shrink_to_fit)
    return arr, np.any(arr != 255, axis=2)


def _advance(text: str, size: float) -> float:
    run = {"from": 0, "to": len(text), **_run(text, size)}
    pr = [{"from": 0, "to": len(text), "justification": "left"}]
    return SE._line_advance(text, 0, [run], pr, 1.0, 1.0)[0]


def test_extreme_price_has_zero_ink_outside_bbox_and_shared_fit_ratio():
    original, new = "$15", "$1234567890"
    layer = _layer(original, new, box_w=20.0, font_size=60.0)
    expected_ratio = 20.0 * 0.96 / _advance(new, 60.0)

    geom = SE._price_layer_geometry(layer, 1.0, shrink_to_fit=True)
    assert geom is not None
    assert geom["fit_ratio"] == pytest.approx(expected_ratio)
    assert geom["font_px"] == pytest.approx(60.0 * expected_ratio)

    _arr, ink = _render(layer, shrink_to_fit=True)
    cols = np.flatnonzero(ink.any(axis=0))
    assert cols.size > 0
    assert int(cols.min()) >= 100
    assert int(cols.max()) < 120
    outside = ink.copy()
    outside[:, 100:120] = False
    assert not outside.any()


def test_growing_price_fits_inside_tight_box():
    layer = _layer("15$", "99$", box_w=60.0, font_size=60.0)
    geom = SE._price_layer_geometry(layer, 1.0, shrink_to_fit=True)
    assert geom is not None
    assert 0.0 < geom["fit_ratio"] < 1.0

    _arr, ink = _render(layer, shrink_to_fit=True)
    cols = np.flatnonzero(ink.any(axis=0))
    assert cols.size > 0
    assert int(cols.min()) >= 100
    assert int(cols.max()) < 160


def test_unchanged_calibrated_price_keeps_exact_size_and_pixels():
    layer = _layer(
        "$1234567890", "$1234567890", box_w=20.0, font_size=60.0,
        calibration={"size_ratio": 0.75, "first_baseline_dy": 20.0},
    )
    geom = SE._price_layer_geometry(layer, 1.0)
    assert geom is not None
    assert geom["fit_ratio"] == 1.0
    assert geom["font_px"] == pytest.approx(45.0)

    edited_arr, _ = _render(layer)
    original_layer = dict(layer)
    original_layer.pop("new_text")
    original_arr, _ = _render(original_layer)
    assert np.array_equal(edited_arr, original_arr)


@pytest.mark.parametrize("old,new", [("$63", "$126"), ("$47", "$94")])
def test_default_never_shrinks_font_size_and_expands_box(old, new):
    """Regla del dueño (Pag 13 Hospitales): por defecto el tamaño de letra se
    mantiene intacto y la caja se expande; $126 no debe verse más chico que $94."""
    box_w = _advance(old, 60.0) * 1.15  # caja vieja pensada para 2 dígitos
    layer = _layer(old, new, box_w=box_w, font_size=60.0)
    unchanged = _layer(old, old, box_w=box_w, font_size=60.0)

    geom_new = SE._price_layer_geometry(layer, 1.0)
    geom_old = SE._price_layer_geometry(unchanged, 1.0)
    assert geom_new is not None and geom_old is not None
    assert geom_new["fit_ratio"] == 1.0
    assert geom_new["font_px"] == pytest.approx(geom_old["font_px"])
    assert geom_new["font_px"] == pytest.approx(60.0)

    def _ink_span(lay):
        arr = np.full((260, 700, 4), 255, dtype=np.uint8)
        SE.render_layer(arr, lay, 1.0)
        ink = np.any(arr != 255, axis=2)
        cols = np.flatnonzero(ink.any(axis=0))
        assert cols.size > 0
        return int(cols.min()), int(cols.max())

    left, right = _ink_span(layer)
    wide = _layer(old, new, box_w=500.0, font_size=60.0)
    w_left, w_right = _ink_span(wide)
    # Sin recorte: el ancho de tinta en la caja vieja es el mismo que en una ancha.
    assert (right - left) == pytest.approx(w_right - w_left, abs=2)
    if old == "$63":
        # La caja de dibujo creció a la derecha de la caja vieja (sin cortar dígitos).
        assert right >= 100 + box_w


def test_short_edited_price_is_not_shrunk():
    layer = _layer("$1234567890", "$9", box_w=100.0, font_size=60.0)
    geom = SE._price_layer_geometry(layer, 1.0)
    assert geom is not None
    assert geom["fit_ratio"] == 1.0
    assert geom["font_px"] == pytest.approx(60.0)


def _make_overflow_project(tmp_path, final_price: str, box_w: float = 20.0):
    ws = tmp_path / "ws"
    db_path = str(ws / "data" / "autocarta.sqlite")
    comp = ws / "compiled" / "carta_fit"
    comp.mkdir(parents=True)
    os.makedirs(os.path.dirname(db_path), exist_ok=True)

    icc, _ = IP.load_icc_bytes("fogra39")
    bg_path = comp / "pag_1.tif"
    Image.fromarray(np.full((240, 320, 4), 255, dtype=np.uint8), mode="CMYK").save(
        bg_path, format="TIFF", dpi=(300, 300), icc_profile=icc,
    )

    repo = CatalogRepository(db_path)
    try:
        brand_id = repo.ensure_brand("FIT", "Fit Test")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path, metadata_json, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (brand_id, variant_id, "comidas", "Carta Fit", str(bg_path), "{}", "2026-11-25T00:00:00Z"),
        )
        tid = int(cur.lastrowid)
        product, _ = repo.get_or_create_product(
            brand_id, "comidas", "PRECIOS", "precio extremo", "Precio Extremo"
        )
        ppid = repo.insert_price(
            int(product["id"]), variant_id, current_price="15", final_price=final_price
        )
        slot_cur = repo.conn.execute(
            "INSERT INTO blueprint_slots(template_id, slot_key, page_name, layer_index, "
            "layer_path, layer_name, token_start, token_end, amount_start, amount_end, "
            "prefix, original_token, original_amount, suffix, matched_dish_text, "
            "product_id, price_label, status, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, "fit-slot-1", "Pag 1", 10, "Pag 1 / Precio", "Precio",
             0, 3, 1, 3, "$", "$15", "15", "", "Precio Extremo",
             int(product["id"]), "default", "confirmed", "2026-11-25T00:00:00Z"),
        )
        slot_id = int(slot_cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()

    manifest = {
        "slug": "carta_fit",
        "dpi": 300.0,
        "template": {"id": tid, "name": "Carta Fit", "variant_id": variant_id},
        "pages": [{
            "name": "Pag 1", "slug": "pag_1", "background": "pag_1.tif",
            "width": 320, "height": 240, "dpi": 300.0,
            "price_layers": [_layer("$15", "$15", box_w=box_w, font_size=60.0)],
        }],
    }
    (comp / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    bridge = AutoCartaBridge(
        workspace_dir=str(ws), db_path=db_path,
        compiled_root=str(ws / "compiled"), exports_root=str(ws / "exports"),
    )
    return bridge, tid, ppid, slot_id


def test_severe_overflow_blocks_detector_preflight_and_export(tmp_path, monkeypatch):
    from autocarta.engines import ps_dialogs
    monkeypatch.setattr(ps_dialogs, "ps_pids", lambda: [])
    bridge, tid, ppid, slot_id = _make_overflow_project(tmp_path, "1234567890", 20.0)

    report = detect_catalog_overflows(
        bridge.db_path, "FIT", "General", template_ids=[tid],
        compiled_root=bridge.compiled_root,
    )
    assert report["blocking_overflow_count"] == 1
    item = report["blocking_items"][0]
    assert item["product_price_id"] == ppid
    assert item["slot_id"] == slot_id
    assert item["product_name"] == "Precio Extremo"
    assert item["blocking"] is True
    assert item["severity"] == "error"
    assert item["fit_ratio"] < 0.65

    pf = bridge.get_export_preflight([tid], "General")
    assert pf["blocked"] is True
    assert pf["can_export"] is False
    assert pf["blocking_overflow_count"] == 1
    errors = " ".join(pf["blocking_errors"])
    assert "Precio Extremo" in errors
    assert f"slot {slot_id}" in errors

    out_dir = tmp_path / "export_bloqueado"
    res = bridge.export_formats(
        [tid], "General",
        formats={"jpg": True, "pdf_cmyk": False, "tif_editable": False},
        output_dir=str(out_dir),
    )
    assert res["ok"] is False
    assert res["blocked"] is True
    assert res["can_export"] is False
    assert "Precio Extremo" in str(res["error"])
    assert not out_dir.exists()


def test_mild_overflow_warns_without_blocking(tmp_path):
    new_price = "1234567890"
    box_w = _advance(f"${new_price}", 60.0) * 0.80
    bridge, tid, ppid, _slot_id = _make_overflow_project(tmp_path, new_price, box_w)

    report = detect_catalog_overflows(
        bridge.db_path, "FIT", "General", template_ids=[tid],
        compiled_root=bridge.compiled_root,
    )
    assert report["overflow_count"] == 1
    assert report["blocking_overflow_count"] == 0
    item = report["by_product_price_id"][ppid]
    assert item["blocking"] is False
    assert item["severity"] == "warning"
    assert item["auto_fit_ratio"] >= 0.65

    pf = bridge.get_export_preflight([tid], "General")
    assert pf["blocked"] is False
    assert pf["can_export"] is True
    assert pf["blocking_errors"] == []
    assert any("desbordamiento" in warning for warning in pf["warnings"])
