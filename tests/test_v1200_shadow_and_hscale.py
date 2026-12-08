"""MNP-01/MNP-02: DropShadow CMYK Multiply con Dstn/Angl y HorizontalScale real.

Cubre:
  * Multiply CMYK sobre papel blanco [0,0,0,0] suma tinta (no desaparece) y
    sobre fondo de color [20,60,140,0] oscurece sin borrar C/M/Y (sin halo blanco).
  * Multiply RGB sobre fondo claro sigue oscureciendo.
  * ``Dstn`` + ``lagl``/``uglg`` desplazan la sombra segun la convencion de
    Photoshop/native_compositor y ``_shadow_layer_margin`` crece con ``Dstn``.
  * ``horizontal_scale=0.7`` achica el bitmap del glifo (~70%), separa digitos
    adyacentes y el cache de preview distingue 1.0 de 0.7.
"""
from __future__ import annotations

import cv2
import numpy as np
import pytest

from autocarta import preview_engine as PE
from autocarta.exporter import standalone_exporter as SE


def _run(text: str, size: float = 44.0, **extra) -> dict:
    return {"index": 0, "start": 0, "end": len(text),
            "font_name": "ArialMT", "font_size": size, "leading": 0.0,
            "auto_leading": True, "tracking": 0, "baseline_shift": 0.0,
            "fill_color": {"Type": 2, "Values": [1.0, 0.0, 0.0, 0.0, 1.0]},
            **extra}


def _layer(text: str, bbox: dict, effects=None, runs=None) -> dict:
    return {
        "index": 1, "layer_path": "Pag 1 / test", "layer_name": "test",
        "match_text": text, "original_text": text, "new_text": text,
        "bbox": bbox,
        "transform": [1.0, 0.0, 0.0, 1.0, float(bbox["left"]), float(bbox["top"])],
        "style_runs": runs or [_run(text)],
        "paragraph_runs": [{"index": 0, "start": 0, "end": len(text),
                             "justification": "left"}],
        "calibration": {}, "effects": effects,
    }


def _shadow_effects(blur=24.0, opacity=100.0, dstn=0.0, lagl=120.0,
                    uglg=True, blend="Mltp", global_angle=120.0) -> dict:
    return {
        "masterFXSwitch": True, "global_angle": global_angle,
        "effects": [{
            "key": "DrSh", "enabled": True,
            "params": {"blur": blur, "Opct": opacity, "Dstn": dstn,
                       "lagl": lagl, "uglg": uglg, "Md": blend,
                       "color": {"space": "CMYK", "C": 0.0, "M": 0.0,
                                 "Y": 0.0, "K": 100.0}},
        }],
    }


@pytest.fixture(autouse=True)
def _system_font(monkeypatch):
    path = SE._fallback_font_path()
    monkeypatch.setattr(SE, "_resolve_font_for_render", lambda _fn: path)


# --------------------------------------------------------------------------- #
# Render helpers
# --------------------------------------------------------------------------- #

def _render(pixel, effects, shape=(180, 360), text="$10", size=44.0):
    arr = np.empty((shape[0], shape[1], len(pixel)), dtype=np.uint8)
    arr[:] = pixel
    bbox = {"top": 50, "left": 50, "bottom": 130, "right": 300}
    layer = _layer(text, bbox, effects=effects,
                   runs=[_run(text, size=size)])
    SE.render_layer(arr, layer, 1.0)
    return arr


def _dilated_core_cmyk(effects_text="$10"):
    """Core de tinta del glifo (sin sombra), dilatado para excluir el AA."""
    ref = _render([0, 0, 0, 0], None, text=effects_text)
    core = (ref[:, :, 3] > 128).astype(np.uint8)
    return cv2.dilate(core, np.ones((5, 5), np.uint8))


def _halo(arr, core_dilated, k_min=60):
    return (arr[:, :, 3] > k_min) & (core_dilated == 0)


# --------------------------------------------------------------------------- #
# 1. CMYK Multiply: polaridad correcta sobre blanco y sobre color
# --------------------------------------------------------------------------- #

def test_cmyk_multiply_shadow_adds_ink_on_white_paper():
    core = _dilated_core_cmyk()
    arr = _render([0, 0, 0, 0], _shadow_effects())
    halo = _halo(arr, core)
    # Con la polaridad vieja (reg * color/255) el K del halo quedaba en 0:
    # la sombra desaparecia sobre papel blanco.
    assert int(halo.sum()) > 30
    assert int(arr[:, :, 3][halo].max()) > 150


def test_cmyk_multiply_shadow_preserves_color_channels():
    core = _dilated_core_cmyk()
    arr = _render([20, 60, 140, 0], _shadow_effects())
    halo = _halo(arr, core)
    assert int(halo.sum()) > 30
    # Sin halo blanco: C/M/Y del fondo se conservan y solo sube K.
    med = np.median(arr[halo][:, :3], axis=0)
    assert med == pytest.approx([20, 60, 140], abs=6), med
    assert int(arr[:, :, 3][halo].max()) > 120


def test_rgb_multiply_shadow_still_darkens():
    ref = _render([245, 245, 245], None)
    core = cv2.dilate((ref.mean(axis=2) < 128).astype(np.uint8),
                      np.ones((5, 5), np.uint8))
    arr = _render([245, 245, 245], _shadow_effects())
    halo = (arr.mean(axis=2) < 180) & (core == 0)
    assert int(halo.sum()) > 30


# --------------------------------------------------------------------------- #
# 2. Dstn/Angl: convencion Photoshop, margen y desplazamiento real
# --------------------------------------------------------------------------- #

def _params_layer(dstn=10.0, lagl=0.0, uglg=False, global_angle=120.0):
    fx = _shadow_effects(dstn=dstn, lagl=lagl, uglg=uglg,
                         global_angle=global_angle)
    return {"transform": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0], "effects": fx}


def test_shadow_params_dstn_angles_match_native_convention():
    # lagl=0 -> sombra a la izquierda; 90 -> abajo; 180 -> derecha.
    sc = SE._shadow_params(_params_layer(lagl=0.0), {})
    assert sc["dx"] == pytest.approx(-10.0) and sc["dy"] == pytest.approx(0.0)
    sc = SE._shadow_params(_params_layer(lagl=90.0), {})
    assert sc["dx"] == pytest.approx(0.0, abs=0.01)
    assert sc["dy"] == pytest.approx(10.0)
    sc = SE._shadow_params(_params_layer(lagl=180.0), {})
    assert sc["dx"] == pytest.approx(10.0)
    assert sc["dy"] == pytest.approx(0.0, abs=0.01)
    # uglg=True manda el global (120): dx=-cos(120)*10=5, dy=sin(120)*10~8.66.
    sc = SE._shadow_params(_params_layer(lagl=0.0, uglg=True), {})
    assert sc["dx"] == pytest.approx(5.0)
    assert sc["dy"] == pytest.approx(8.660, abs=0.01)
    # Sin Dstn: sin desplazamiento (compatibilidad con layers calibrados).
    fx = _shadow_effects()
    del fx["effects"][0]["params"]["Dstn"]
    layer = {"transform": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0], "effects": fx}
    sc = SE._shadow_params(layer, {})
    assert sc["dx"] == 0.0 and sc["dy"] == 0.0
    # La calibracion puede forzar dx/dy.
    sc = SE._shadow_params(_params_layer(), {"drop_shadow": {"dx": 3.0, "dy": -2.0}})
    assert sc["dx"] == pytest.approx(3.0) and sc["dy"] == pytest.approx(-2.0)


def test_shadow_layer_margin_grows_with_dstn():
    plain = {"effects": _shadow_effects(blur=10.0, dstn=0.0)}
    far = {"effects": _shadow_effects(blur=10.0, dstn=50.0)}
    # SE._shadow_layer_margin puede estar envuelto por preview_engine; el
    # wrapper delega al original salvo flag tight (no presente aqui).
    assert SE._shadow_layer_margin(far) == SE._shadow_layer_margin(plain) + 50


def _halo_centroid_x(arr, core):
    ys, xs = np.nonzero(_halo(arr, core, k_min=50))
    assert xs.size > 30
    return float(xs.mean())


def test_dstn_shifts_shadow_center_left_and_right():
    core = _dilated_core_cmyk()
    center = _render([0, 0, 0, 0], _shadow_effects(blur=16.0, dstn=0.0))
    right = _render([0, 0, 0, 0],
                    _shadow_effects(blur=16.0, dstn=36.0, lagl=180.0, uglg=False))
    left = _render([0, 0, 0, 0],
                   _shadow_effects(blur=16.0, dstn=36.0, lagl=0.0, uglg=False))
    cx = _halo_centroid_x(center, core)
    assert _halo_centroid_x(right, core) > cx + 10
    assert _halo_centroid_x(left, core) < cx - 10


# --------------------------------------------------------------------------- #
# 3. HorizontalScale: bitmap, separacion de digitos y cache de preview
# --------------------------------------------------------------------------- #

def _chars(text: str, h_scale: float, size: float = 64.0):
    run = {"from": 0, "to": len(text),
           **_run(text, size=size, horizontal_scale=h_scale)}
    pr = [{"from": 0, "to": len(text), "justification": "left"}]
    return SE._line_layout(text, 0, [run], pr, 1.0, 1.0)


def _ink_width(mask: np.ndarray) -> int:
    cols = np.nonzero((mask > 0.5).any(axis=0))[0]
    return int(cols[-1] - cols[0] + 1) if cols.size else 0


def test_hscale_scales_glyph_bitmap_and_advance():
    SE._GLYPH_MASK_CACHE.clear()
    SE._LINE_MASKS_CACHE.clear()
    chars, adv, max_size, _j = _chars("8", 1.0)
    mask, _seg, _a, _by, _px, boxes = SE._line_masks(chars, max_size)
    chars_n, adv_n, max_size_n, _j = _chars("8", 0.7)
    mask_n, _seg, _a, _by, _px, boxes_n = SE._line_masks(chars_n, max_size_n)

    assert all(c["h_scale"] == pytest.approx(1.0) for c in chars)
    assert all(c["h_scale"] == pytest.approx(0.7) for c in chars_n)
    assert adv_n == pytest.approx(adv * 0.7, rel=0.02)
    ratio = _ink_width(mask_n) / _ink_width(mask)
    assert 0.55 < ratio < 0.85, ratio
    w_box, w_box_n = boxes[0][2] - boxes[0][0], boxes_n[0][2] - boxes_n[0][0]
    assert w_box_n == pytest.approx(w_box * 0.7, rel=0.15)


def test_hscale_separates_adjacent_digits_without_overlap():
    chars, _adv, max_size, _j = _chars("88", 0.7, size=80.0)
    mask, _seg, _a, _by, _px, _boxes = SE._line_masks(chars, max_size)
    cols = (mask > 0.5).any(axis=0)
    runs = []
    start = None
    for i, on in enumerate(cols):
        if on and start is None:
            start = i
        elif not on and start is not None:
            runs.append((start, i - 1))
            start = None
    if start is not None:
        runs.append((start, len(cols) - 1))
    assert len(runs) == 2, runs
    assert runs[1][0] - runs[0][1] >= 2  # al menos una columna vacia entre digitos


def test_preview_line_masks_cache_differentiates_hscale():
    PE._LINE_MASKS_CACHE.clear()
    PE._LINE_MASKS_OBJECT_CACHE.clear()
    SE._LINE_MASKS_CACHE.clear()
    SE._GLYPH_MASK_CACHE.clear()
    chars, _adv, max_size, _j = _chars("8", 1.0)
    normal = [dict(chars[0], h_scale=1.0)]
    narrow = [dict(chars[0], h_scale=0.7)]  # mismo adv: solo cambia h_scale
    res_n = PE._cached_line_masks(normal, max_size)
    res_07 = PE._cached_line_masks(narrow, max_size)
    assert res_n[0] is not res_07[0]
    ratio = _ink_width(res_07[0]) / _ink_width(res_n[0])
    assert 0.55 < ratio < 0.85, ratio
