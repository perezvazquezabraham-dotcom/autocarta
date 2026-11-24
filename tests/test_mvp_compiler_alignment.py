"""Alineacion real de precios (MVP Desayunos pag. 2) y propagacion de caja.

100% sintetico: no toca archivos ni rutas locales.
"""
from __future__ import annotations

import numpy as np

import pytest

from autocarta import preview_engine as PE
from autocarta.exporter import template_compiler as TC


def _alpha_bands(bands, width=400, gap=3, band_h=6):
    """Matriz alfa con una banda de tinta por cada (x_left, x_right)."""
    h = len(bands) * band_h + (len(bands) - 1) * gap
    a = np.zeros((h, width), dtype=np.uint8)
    y = 0
    for xl, xr in bands:
        a[y:y + band_h, xl:xr + 1] = 255
        y += band_h + gap
    return a


def test_detect_anchor_right_from_six_bands():
    # 5 angostas + 1 ancha, todas pegadas al borde derecho x=350
    bands = [(230, 350), (220, 350), (210, 350), (240, 350), (250, 350), (50, 350)]
    assert TC._detect_anchor_from_alpha(_alpha_bands(bands)) == "right"


def test_detect_anchor_center_from_mixed_widths():
    bands = [(150, 250), (100, 300), (50, 350)]
    assert TC._detect_anchor_from_alpha(_alpha_bands(bands)) == "center"


def test_detect_anchor_left_is_ambiguous():
    bands = [(50, 150), (50, 200), (50, 250), (50, 300)]
    assert TC._detect_anchor_from_alpha(_alpha_bands(bands)) is None


def test_detect_anchor_same_width_is_ambiguous():
    bands = [(50, 170), (100, 220), (150, 270)]
    assert TC._detect_anchor_from_alpha(_alpha_bands(bands)) is None


def test_detect_anchor_needs_two_bands():
    assert TC._detect_anchor_from_alpha(_alpha_bands([(50, 350)])) is None


def test_scale_layer_keeps_shape_type_and_box_bounds():
    box = {"x": 0.0, "y": 0.0, "w": 600.0, "h": 60.0}
    pl = {
        "layer_path": "Pag 2/Precio",
        "layer_index": 7,
        "layer_name": "Precio",
        "bbox": {"top": 10, "left": 20, "bottom": 40, "right": 120},
        "transform": [1.0, 0.0, 0.0, 1.0, 20.0, 10.0],
        "text": "$47\rIND $128",
        "style_runs": [{"from": 0, "to": 3, "font_size": 10}],
        "paragraph_runs": [{"start": 0, "end": 5, "justification": "right",
                            "justification_code": 2}],
        "shape_type": 1,
        "box_bounds": box,
    }
    out = PE._scale_layer(pl, {"new_text": "$47\rIND $128"}, 0.5, 1.0)
    assert out["shape_type"] == 1
    assert out["box_bounds"] == box
    assert out["bbox"]["right"] == 60
    assert out["transform"][4] == pytest.approx(10.0)


def test_rescale_price_layers_does_not_scale_box_bounds():
    box = {"x": 0.0, "y": 0.0, "w": 600.0, "h": 60.0}
    pls = [{
        "layer_index": 7,
        "bbox": {"top": 100, "left": 200, "bottom": 160, "right": 800},
        "transform": [1.0, 0.0, 0.0, 1.0, 200.0, 100.0],
        "shape_type": 1,
        "box_bounds": box,
    }]
    out = TC._rescale_price_layers(pls, 1.0, 0.5)
    assert out[0]["shape_type"] == 1
    assert out[0]["box_bounds"] == box
    assert out[0]["bbox"]["right"] == 400
    assert out[0]["transform"][4] == pytest.approx(100.0)


def test_rescale_price_layers_same_scale_keeps_everything():
    box = {"x": 0.0, "y": 0.0, "w": 600.0, "h": 60.0}
    pls = [{
        "layer_index": 7,
        "bbox": {"top": 100, "left": 200, "bottom": 160, "right": 800},
        "transform": [1.0, 0.0, 0.0, 1.0, 200.0, 100.0],
        "shape_type": 1,
        "box_bounds": box,
    }]
    out = TC._rescale_price_layers(pls, 0.5, 0.5)
    assert out[0]["shape_type"] == 1
    assert out[0]["box_bounds"] == box
    assert out[0]["bbox"]["right"] == 800


def test_scale_calibration_preserves_anchor():
    scaled = PE._scale_calibration({"anchor": "right", "rendered_lines": 6, "first_baseline_dy": 10.0}, 0.5)
    assert scaled["anchor"] == "right"
    assert scaled["rendered_lines"] == 6
    assert scaled["first_baseline_dy"] == 5.0
