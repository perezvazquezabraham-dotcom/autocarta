"""Regresiones Stress Level 2 Squad 1: precios de 4 digitos y ligas oscuras.

Cubre cuatro bugs visuales confirmados:

1. Encoger UNA linea editada (``$189`` -> ``$1050``) movia las baselines de
   TODAS las lineas de abajo (se media el interlineado con el tamano encogido).
2. El ultimo digito de ``$1050``/``$1299`` se rebanaba contra el borde derecho
   del bbox cuando el fit se calculaba con un ``box_bounds`` mas ancho.
3. ``IND $1050 / PAQ $197`` se partia en dos renglones al llegar a 4 digitos.
4. En paginas oscuras, ``_dish_ink_layout`` solo detectaba tinta MAS OSCURA
   que el papel y no movia los platillos blancos junto con su precio.
"""
from __future__ import annotations

import numpy as np
import pytest

from autocarta import preview_engine as PE
from autocarta.exporter import standalone_exporter as SE


@pytest.fixture(autouse=True)
def _fallback_font(monkeypatch):
    monkeypatch.setattr(SE, "_resolve_font_for_render",
                        lambda _fn: SE._fallback_font_path())


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #

def _run(text: str, size: float = 40.0, leading: float | None = None,
         baseline_shift: float = 0.0) -> dict:
    return {
        "index": 0, "from": 0, "to": max(1, len(text)),
        "font_name": "ArialMT", "font_size": size,
        "leading": size * 1.2 if leading is None else leading,
        "auto_leading": True, "tracking": 0,
        "horizontal_scale": 1.0, "baseline_shift": baseline_shift,
        "fill_color": {"Type": 2, "Values": [0.0, 0.0, 0.0, 0.0, 1.0]},
    }


def _pr(text: str) -> list:
    return [{"index": 0, "from": 0, "to": len(text), "start": 0, "end": len(text),
             "justification": "left", "justification_code": 0}]


def _offsets(lines: list) -> list:
    out, pos = [], 0
    for ln in lines:
        out.append(pos)
        pos += len(ln) + 1
    return out


def _price_layer(text: str, bbox: dict, *, shape_type: int = 0,
                 box_bounds=None, calibration=None) -> dict:
    return {
        "layer_index": 7, "layer_path": "Pag 1 / Precio",
        "text": text, "match_text": text, "original_text": text,
        "bbox": bbox,
        "transform": [1.0, 0.0, 0.0, 1.0, float(bbox["left"]), float(bbox["top"])],
        "shape_type": shape_type, "box_bounds": box_bounds,
        "style_runs": [dict(_run(text), start=0, end=len(text))],
        "paragraph_runs": [dict(_pr(text)[0])],
        "calibration": calibration or {},
    }


# --------------------------------------------------------------------------- #
# Bug 1: encoger una linea no mueve ninguna baseline
# --------------------------------------------------------------------------- #

def test_shrinking_any_line_never_moves_other_baselines():
    text = "$59\r\r$52\r\r$107\r\r$78\r\r$76\r"
    lines = text.split("\r")
    offsets = _offsets(lines)
    run, pr = _run(text), _pr(text)
    vlines = SE._visual_lines(lines, offsets, [run], pr, 1.0, 1.0, 0.0, wrap=False)
    assert len(vlines) >= 4

    nominal = SE._assign_baselines([dict(v) for v in vlines], [run], 40.0, 1.0, 1.0)
    for shrink_idx in range(len(vlines)):
        shrunk = [dict(v) for v in vlines]
        shrunk[shrink_idx]["fit"] = 0.72
        got = SE._assign_baselines(shrunk, [run], 40.0, 1.0, 1.0)
        assert got == pytest.approx(nominal), (
            "encoger la linea %d movio las baselines: %s vs %s"
            % (shrink_idx, got, nominal))


def test_shrinking_line_with_baseline_shift_keeps_nominal_baselines():
    text = "$59\r$52\r"
    lines = text.split("\r")
    offsets = _offsets(lines)
    run = dict(_run(text), baseline_shift=12.5)
    pr = _pr(text)
    vlines = SE._visual_lines(lines, offsets, [run], pr, 1.0, 1.0, 0.0, wrap=False)
    nominal = SE._assign_baselines([dict(v) for v in vlines], [run], 40.0, 1.0, 1.0)
    shrunk = [dict(v) for v in vlines]
    shrunk[0]["fit"] = 0.5
    assert SE._assign_baselines(shrunk, [run], 40.0, 1.0, 1.0) == pytest.approx(nominal)


def test_geometry_y0_does_not_shift_when_line0_shrinks_to_4_digits():
    text = "$59\r$52\r$107\r"
    bbox = {"top": 0, "left": 100, "bottom": 140, "right": 180}
    # Sin first_baseline_dy: el y0 sale del modelo de tinta (antes usaba el
    # tamano YA encogido y corria todas las lineas).
    layer = _price_layer(text, bbox)
    edited = dict(layer, new_text=text.replace("$59", "$1050", 1))

    geom0 = SE._price_layer_geometry(layer, 1.0)
    geom1 = SE._price_layer_geometry(edited, 1.0, shrink_to_fit=True)
    assert geom0 is not None and geom1 is not None
    assert geom1["fit_ratio"] < 1.0, "el caso de prueba debe encoger la linea 0"
    for key in sorted(set(geom0["baselines"]) & set(geom1["baselines"])):
        assert geom1["baselines"][key] == pytest.approx(
            geom0["baselines"][key], abs=0.01), (
            "la linea %s se movio al encoger la linea 0: %.3f vs %.3f"
            % (key, geom1["baselines"][key], geom0["baselines"][key]))


def test_geometry_middle_line_shrink_keeps_all_baselines():
    text = "$59\r$52\r$107\r$78\r"
    bbox = {"top": 0, "left": 100, "bottom": 200, "right": 180}
    layer = _price_layer(text, bbox)
    edited = dict(layer, new_text=text.replace("$107", "$1299", 1))

    geom0 = SE._price_layer_geometry(layer, 1.0)
    geom1 = SE._price_layer_geometry(edited, 1.0, shrink_to_fit=True)
    assert geom0 is not None and geom1 is not None
    assert geom1["fit_ratio"] < 1.0
    assert geom1["baselines"] == pytest.approx(geom0["baselines"])


# --------------------------------------------------------------------------- #
# Bug 2: el 4 digitos cabe dentro del recorte real (sin rebanar el ultimo digito)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("old,new", [("$189", "$1050"), ("$222", "$1299")])
def test_4digit_price_fits_inside_bbox_clip_width(old, new):
    text = old + "\r\r" + old + "\r"
    bbox = {"top": 0, "left": 100, "bottom": 260, "right": 200}  # clip = 100 px
    # Area Text: el marco (box_bounds) es 260 px, MAS ancho que el bbox real.
    layer = _price_layer(text, bbox, shape_type=1, box_bounds=[0, 0, 260, 260],
                         calibration={"size_ratio": 1.0, "first_baseline_dy": 90.0,
                                      "baseline_deltas": [100.0],
                                      "anchor": "left", "left_dx": 0.0})
    edited = dict(layer, new_text=text.replace(old, new, 1))

    arr = np.full((300, 500, 4), 255, dtype=np.uint8)
    SE.render_layer(arr, edited, 1.0, shrink_to_fit=True)

    ink = (arr < 250).any(axis=2)
    cols = np.nonzero(ink.any(axis=0))[0]
    assert cols.size > 0
    assert cols.max() < bbox["right"], (
        "%s toca el borde de recorte (%d >= %d): ultimo digito rebanado"
        % (new, cols.max(), bbox["right"]))
    # Y no se perdio tinta contra el borde: hay holgura real del fit (~4%).
    assert cols.max() <= bbox["right"] - 2


def test_4digit_price_mask_is_not_clipped():
    """La mascara completa del precio encogido cabe: mismo ancho que sin clip."""
    text = "$189\r"
    bbox = {"top": 0, "left": 100, "bottom": 260, "right": 200}
    layer = _price_layer(text, bbox, shape_type=1, box_bounds=[0, 0, 260, 260])
    edited = dict(layer, new_text="$1050\r")
    lines, offsets = ["$1050", ""], [0, 6]
    fit, vlines = SE._fit_layer_visual_lines(
        lines, offsets, edited["style_runs"], edited["paragraph_runs"], 1.0, 1.0,
        260.0, wrap=True, edited=True, original_text=text, clip_w=100.0,
        shrink_to_fit=True)
    assert fit < 1.0
    chars, _adv, max_size, _just = SE._line_layout(
        "$1050", 0, edited["style_runs"], edited["paragraph_runs"], 1.0, fit)
    mask, _seg, _adv2, _by, _px, _boxes = SE._line_masks(chars, max_size)
    cols = np.nonzero(mask.any(axis=0))[0]
    assert cols.size > 0
    assert (cols[-1] - cols[0] + 1) <= 100.0


# --------------------------------------------------------------------------- #
# Bug 3: lineas de varios precios son atomicas (nunca se envuelven)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("line", [
    "$1050",
    "+ $ 229",
    "IND $1050 / PAQ $197",
    "IND $295 / COMBO +$79",
    "IND $295 / HAZLO PAQUETE +$79",
])
def test_price_lines_are_atomic(line):
    assert SE._is_atomic_price_line(line)


@pytest.mark.parametrize("line", [
    "",
    "TITULO CORTO",
    "$10 Comida con pollo y arroz extra",
    "$10 TACOS AL PASTOR",
    "$47 (30 g)",
    "IND $128 / PAQ $197 (opcional)",
])
def test_free_text_lines_are_not_atomic(line):
    assert not SE._is_atomic_price_line(line)


def test_multi_price_line_shrinks_on_one_line_instead_of_wrapping():
    old_line = "IND $128 / PAQ $197"
    new_line = "IND $1050 / PAQ $197"
    run, pr = _run(old_line), _pr(old_line)
    orig_adv = SE._line_advance(old_line, 0, [run], pr, 1.0, 1.0)[0]
    new_adv = SE._line_advance(new_line, 0, [run], pr, 1.0, 1.0)[0]
    assert new_adv > orig_adv
    box_w = (orig_adv + new_adv) / 2.0

    # Con el texto nuevo y la caja de siempre: UNA sola linea visual.
    vlines = SE._visual_lines([new_line], [0], [run], pr, 1.0, 1.0,
                              box_w=box_w, wrap=True)
    assert [v["text"] for v in vlines] == [new_line]

    fit, fitted = SE._fit_layer_visual_lines(
        [new_line + "\r"], [0], [run], pr, 1.0, 1.0, box_w, wrap=True,
        edited=True, original_text=old_line + "\r", clip_w=box_w,
        shrink_to_fit=True)
    assert len(fitted) == 1
    assert fitted[0]["fit"] < 1.0
    assert fit < 1.0


def test_plain_paragraph_still_wraps():
    line = "Palabra " * 12
    run, pr = _run(line), _pr(line)
    vlines = SE._visual_lines([line], [0], [run], pr, 1.0, 1.0,
                              box_w=120.0, wrap=True)
    assert len(vlines) > 1


# --------------------------------------------------------------------------- #
# Bug 4: ligas en paginas oscuras (texto claro sobre papel oscuro)
# --------------------------------------------------------------------------- #

def _page(paper: int, ink: int, rows=(30, 50), cols=(40, 250)) -> np.ndarray:
    arr = np.full((120, 320, 4), paper, dtype=np.uint8)
    arr[rows[0]:rows[1], cols[0]:cols[1]] = ink
    return arr


def _layout_kwargs(module):
    return {} if module is SE else {"bg_entry": None}


def _move_kwargs(module):
    return {} if module is SE else {"bg_entry": None}


@pytest.mark.parametrize("module", [SE, PE], ids=["standalone_exporter", "preview_engine"])
def test_white_dish_text_on_black_page_is_detected(module):
    dark_page = _page(paper=160, ink=0)  # pagina oscura CMYK + texto blanco
    layout = module._dish_ink_layout(
        dark_page, [45], 20, 1.0, 210.0, x_right_px=270.0, **_layout_kwargs(module))
    assert layout is not None, "la pagina oscura no detecto la tinta blanca"
    assert layout["block"][0] <= 32 and layout["block"][1] >= 48
    assert layout["x0"] < 60 and layout["x1"] > 230


@pytest.mark.parametrize("module", [SE, PE], ids=["standalone_exporter", "preview_engine"])
def test_white_dish_text_moves_with_price_on_black_page(module):
    paper, ink = 160, 0
    bg = _page(paper=paper, ink=ink)
    layout = module._dish_ink_layout(
        bg, [45], 20, 1.0, 210.0, x_right_px=270.0, **_layout_kwargs(module))
    assert layout is not None
    move_layout = {**layout, "rows": [(18, 63)], "block": (18, 63)}

    arr = bg.copy()
    moved = module._move_dish_with_price(
        arr, bg, move_layout, [12.0], [0.0], safe_mode=True, **_move_kwargs(module))
    assert moved is not None
    # El hueco viejo queda limpio (color papel) y la tinta blanca reaparece abajo.
    assert int(arr[30:38, 60:190].min()) >= paper - 5, "quedo fantasma del plato blanco"
    assert int(arr[52:58, 60:190].max()) <= ink + 5, "el plato blanco no se movio"


@pytest.mark.parametrize("module", [SE, PE], ids=["standalone_exporter", "preview_engine"])
def test_dark_dish_text_still_moves_on_cream_page(module):
    """Regresion: el papel crema con texto oscuro debe seguir funcionando."""
    paper, ink = 20, 190
    bg = _page(paper=paper, ink=ink)
    layout = module._dish_ink_layout(
        bg, [45], 20, 1.0, 210.0, x_right_px=270.0, **_layout_kwargs(module))
    assert layout is not None
    move_layout = {**layout, "rows": [(18, 63)], "block": (18, 63)}
    arr = bg.copy()
    moved = module._move_dish_with_price(
        arr, bg, move_layout, [12.0], [0.0], safe_mode=True, **_move_kwargs(module))
    assert moved is not None
    assert int(arr[30:38, 60:190].max()) <= paper + 15
    assert int(arr[52:58, 60:190].min()) >= ink - 15
