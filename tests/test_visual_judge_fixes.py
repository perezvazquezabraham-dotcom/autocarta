"""Regresiones del Juez Visual: 4 fallos deterministas del exportador 0-PSD.

Cubre:
  * ``_shadow_params`` con ``blur`` / ``Opct`` numericos (no ``{"value":...}``).
  * ``render_layer`` sobre maestros RGB de 3 canales (sin crash de broadcast).
  * Texto con saltos ``\\r`` iniciales anclado a ``bbox.top`` (no -39 px).
  * ``font_caps=2`` (All Caps) y ``horizontal_scale`` en ``_line_layout``.
  * Bloques multilinea con wrap que conservan su ultimo renglon dentro del bbox.
"""
from __future__ import annotations

import numpy as np
import pytest

from autocarta.exporter import standalone_exporter as SE


def _run(text: str, size: float = 20.0, leading: float = 0.0,
         auto_leading: bool = True, **extra) -> dict:
    return {"index": 0, "start": 0, "end": len(text),
            "font_name": "ArialMT", "font_size": size, "leading": leading,
            "auto_leading": auto_leading, "tracking": 0, "baseline_shift": 0.0,
            "fill_color": {"Type": 2, "Values": [1.0, 0.0, 0.0, 0.0, 1.0]},
            **extra}


def _layer(text: str, bbox: dict, transform: list, runs: list | None = None,
           effects: dict | None = None, calibration: dict | None = None) -> dict:
    return {
        "index": 1,
        "layer_path": "Pag 1 / test",
        "layer_name": "test",
        "match_text": text,
        "original_text": text,
        "new_text": text,
        "bbox": bbox,
        "transform": transform,
        "style_runs": runs or [_run(text)],
        "paragraph_runs": [{"index": 0, "start": 0, "end": len(text),
                            "justification": "left"}],
        "calibration": calibration or {},
        "effects": effects,
    }


def _numeric_shadow(blur=40.0, opacity=30.0) -> dict:
    return {
        "masterFXSwitch": True,
        "effects": [{
            "key": "DrSh", "enabled": True,
            "params": {"blur": blur, "Opct": opacity,
                       "color": {"space": "CMYK", "C": 0.0, "M": 0.0,
                                 "Y": 0.0, "K": 100.0},
                       "blend_mode": "Nrml"},
        }],
    }


@pytest.fixture(autouse=True)
def _system_font(monkeypatch):
    path = SE._fallback_font_path()
    monkeypatch.setattr(SE, "_resolve_font_for_render", lambda _fn: path)


# --------------------------------------------------------------------------- #
# 1. Parametros de efecto numericos                                            #
# --------------------------------------------------------------------------- #

def test_shadow_params_accepts_numeric_blur_and_opacity():
    layer = {"transform": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
             "effects": _numeric_shadow(blur=40.0, opacity=30.0)}
    sc = SE._shadow_params(layer, {})
    assert sc is not None
    assert sc["opacity"] == pytest.approx(0.30)
    assert sc["spread_px"] == pytest.approx(40.0 * 0.52)
    assert sc["sigma_px"] == pytest.approx(max(1.0, 40.0 * 0.19))


def test_fx_num_handles_dict_number_and_garbage():
    assert SE._fx_num({"value": 12.5}) == pytest.approx(12.5)
    assert SE._fx_num(7) == pytest.approx(7.0)
    assert SE._fx_num("3.5") == pytest.approx(3.5)
    assert SE._fx_num(None, 9.0) == pytest.approx(9.0)
    assert SE._fx_num("nope", 4.0) == pytest.approx(4.0)


# --------------------------------------------------------------------------- #
# 2. Lienzo RGB de 3 canales                                                   #
# --------------------------------------------------------------------------- #

def test_adapt_color_for_arr_4_3_and_1_channels():
    cmyk = np.array([0.0, 0.0, 0.0, 255.0])  # negro
    assert SE._adapt_color_for_arr(cmyk, 4).tolist() == cmyk.tolist()
    rgb = SE._adapt_color_for_arr(cmyk, 3)
    assert rgb.shape == (3,)
    assert np.allclose(rgb, [0.0, 0.0, 0.0])
    gray = SE._adapt_color_for_arr(cmyk, 1)
    assert gray.shape == (1,)
    assert gray[0] == pytest.approx(0.0)


def test_render_layer_rgb_three_channel_with_numeric_shadow():
    arr = np.full((120, 220, 3), 255, dtype=np.uint8)
    bbox = {"top": 20, "left": 20, "bottom": 70, "right": 200}
    layer = _layer("$10", bbox, [1.0, 0.0, 0.0, 1.0, 20.0, 20.0],
                   effects=_numeric_shadow())
    regions = SE.render_layer(arr, layer, 2.0)
    assert regions is not None
    assert arr.shape == (120, 220, 3)
    # Hay tinta oscura del texto y no exploto el broadcast 3 vs 4 canales.
    assert int(arr[:, :, 0].min()) < 120


# --------------------------------------------------------------------------- #
# 3. Saltos \\r iniciales anclados a bbox.top                                   #
# --------------------------------------------------------------------------- #

def test_leading_cr_text_is_anchored_to_bbox_top():
    arr = np.full((200, 220, 4), 255, dtype=np.uint8)
    bbox = {"top": 90, "left": 20, "bottom": 160, "right": 200}
    layer = _layer("\r$86\r\r", bbox, [1.0, 0.0, 0.0, 1.0, 20.0, 20.0])
    SE.render_layer(arr, layer, 1.0)
    ink_rows = np.nonzero(arr[:, :, 0].min(axis=1) < 128)[0]
    assert ink_rows.size > 0
    assert ink_rows.min() == pytest.approx(bbox["top"], abs=3)


def test_fallback_first_dy_matches_bbox_top_for_leading_empty_line():
    text = "$86"
    runs = [{"from": 0, "to": 3, **_run(text)}]
    pr = [{"from": 0, "to": 3, "justification": "left"}]
    run = runs[0]
    size = float(run["font_size"])
    m = SE._first_line_ink([text], [0], 0, runs, pr, 1.0, 1.0)
    ty, top = 20.0, 90.0
    dy = SE._fallback_first_dy([text], [0], 0, runs, pr, 1.0, 1.0,
                               size, ty, {"top": top}, leading_empty=True)
    assert ty + dy + float(m["top"]) == pytest.approx(top)


# --------------------------------------------------------------------------- #
# 4. FontCaps, HorizontalScale y bloques multilinea                            #
# --------------------------------------------------------------------------- #

def test_line_layout_applies_all_caps_and_horizontal_scale():
    text = "abc"
    pr = [{"from": 0, "to": 3, "justification": "left"}]
    plain = [{"from": 0, "to": 3, **_run(text)}]
    caps = [{"from": 0, "to": 3, **_run(text, font_caps=2)}]
    wide = [{"from": 0, "to": 3, **_run(text)}]
    narrow = [{"from": 0, "to": 3, **_run(text, horizontal_scale=0.5)}]

    chars, adv_caps, _mx, _j = SE._line_layout(text, 0, caps, pr, 1.0, 1.0)
    assert [c["ch"] for c in chars] == ["A", "B", "C"]

    adv_plain, _mx = SE._line_advance(text, 0, plain, pr, 1.0, 1.0)
    adv_narrow, _mx = SE._line_advance(text, 0, narrow, pr, 1.0, 1.0)
    assert adv_narrow == pytest.approx(adv_plain * 0.5, rel=1e-6)


def test_wrap_tolerates_three_percent_overflow_without_extra_line():
    text = "AAAA BBBB CCCC DDDD"
    run = {"from": 0, "to": len(text), **_run(text)}
    pr = [{"from": 0, "to": len(text), "justification": "left"}]
    phrase = "AAAA BBBB CCCC"
    adv, _mx = SE._line_advance(phrase, 0, [run], pr, 1.0, 1.0)
    box_w = adv / 1.02  # el fragmento se pasa ~2% del ancho de caja
    vlines = SE._visual_lines([text], [0], [run], pr, 1.0, 1.0,
                              box_w=box_w, wrap=True)
    assert vlines[0]["text"] == phrase


def test_wrapped_multiline_block_keeps_last_line_inside_bbox():
    size = 12.0
    text = "TITULO\r$100\r" + "Palabra " * 12
    runs = [{"from": 0, "to": len(text), **_run(text, size=size)}]
    pr = [{"from": 0, "to": len(text), "justification": "left"}]
    right = 250
    left = 50
    top = 100
    lines = text.split("\r")
    offsets, pos = [], 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln) + 1
    box_w = float(right - left)

    # Span natural con un bbox "infinito" para medir sin compresion.
    vlines = SE._visual_lines(lines, offsets, runs, pr, 1.0, 1.0, box_w, wrap=True)
    assert len(vlines) > len(lines)
    natural = SE._assign_baselines(vlines, runs, top, 1.0, 1.0, lines=lines,
                                   offsets=offsets,
                                   bbox={"top": top, "bottom": top + 5000})
    bottom = natural[-1] + 0.05 * vlines[-1]["max_size"]
    bbox = {"top": top, "left": left, "bottom": bottom, "right": right}

    fitted = SE._assign_baselines(vlines, runs, top, 1.0, 1.0, lines=lines,
                                  offsets=offsets, bbox=bbox)
    limit = bottom + 0.35 * vlines[-1]["max_size"]
    assert all(b <= limit for b in fitted), (fitted, limit)

    arr = np.full((int(bottom) + 80, right + 80, 4), 255, dtype=np.uint8)
    layer = _layer(text, bbox, [1.0, 0.0, 0.0, 1.0, float(left), float(top)],
                   runs=runs)
    SE.render_layer(arr, layer, 1.0)
    ink_rows = np.nonzero(arr[:, :, 0].min(axis=1) < 128)[0]
    assert ink_rows.size > 0
    # La ultima linea (palabra "Palabra") realmente se pinto cerca del fondo.
    assert ink_rows.max() >= bottom - 1.2 * size
    assert ink_rows.max() <= limit + 2


def test_paragraph_space_before_after_and_overflow_clipping():
    """SpaceBefore/SpaceAfter de ParagraphRun alinea sub-pixel y preserva el 8vo precio."""
    # Modelo sintetico equivalente a Bebidas Pag 15 (8 visibles + 3 overflow)
    text = "$59\r\r$52\r\r$52\r\r$103\r\r$107\r\r$78\r\r$78\r\r$76\r\r\r$76\r\r$78\r\r$78\r\r"
    sr = [
        {"from": 0, "to": 4, "font_size": 50.0, "auto_leading": True, "baseline_shift": 0.0},
        {"from": 4, "to": 5, "font_size": 41.66667, "auto_leading": True, "baseline_shift": 0.0},
        {"from": 5, "to": 9, "font_size": 50.0, "auto_leading": True, "baseline_shift": 0.0},
        {"from": 9, "to": 10, "font_size": 41.66667, "auto_leading": True, "baseline_shift": 0.0},
        {"from": 10, "to": 14, "font_size": 50.0, "auto_leading": True, "baseline_shift": 0.0},
        {"from": 14, "to": 15, "font_size": 41.66667, "auto_leading": True, "baseline_shift": 0.0},
        {"from": 15, "to": 20, "font_size": 50.0, "auto_leading": True, "baseline_shift": 0.0},
        {"from": 20, "to": 21, "font_size": 41.66667, "auto_leading": True, "baseline_shift": 0.0},
        {"from": 21, "to": 26, "font_size": 50.0, "auto_leading": True, "baseline_shift": 0.0},
        {"from": 26, "to": 27, "font_size": 50.0, "auto_leading": True, "baseline_shift": 0.0},
        {"from": 27, "to": 32, "font_size": 50.0, "auto_leading": True, "baseline_shift": 12.5},
        {"from": 32, "to": 36, "font_size": 50.0, "auto_leading": True, "baseline_shift": -25.0},
        {"from": 36, "to": 37, "font_size": 50.0, "auto_leading": True, "baseline_shift": 25.0},
        {"from": 37, "to": 42, "font_size": 50.0, "auto_leading": True, "baseline_shift": -16.66667},
        {"from": 42, "to": 58, "font_size": 50.0, "auto_leading": True, "baseline_shift": -6.25},
    ]
    pr = [
        {"from": 0, "to": 21, "justification": "left"},
        {"from": 21, "to": 26, "justification": "left", "space_before": 50.0},
        {"from": 26, "to": 27, "justification": "left"},
        {"from": 27, "to": 31, "justification": "left", "space_before": -47.91667},
        {"from": 31, "to": 32, "justification": "left"},
        {"from": 32, "to": 36, "justification": "left", "space_before": -47.91667},
        {"from": 36, "to": 37, "justification": "left"},
        {"from": 37, "to": 41, "justification": "left", "space_before": -2.08333},
        {"from": 41, "to": 58, "justification": "left"},
    ]
    lines = text.split("\r")
    offsets, pos = [], 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln) + 1
    vlines = [{"text": ln, "ls": offsets[i], "line": i, "adv": 80.0, "max_size": 50.0}
              for i, ln in enumerate(lines) if ln]
    bb = {"top": 507, "left": 2021, "bottom": 1326, "right": 2156}
    bs = SE._assign_baselines(vlines, sr, 550.0, 1.0, 1.0, None,
                               lines=lines, offsets=offsets, bbox=bb, pr=pr)
    # Deltas esperados respecto a Photoshop real: [110, 110, 110, 160, 60, 109, 110]
    deltas = [round(bs[i] - bs[i - 1], 1) for i in range(1, 8)]
    expected = [110.0, 110.0, 110.0, 160.0, 59.6, 109.6, 109.6]
    for got, exp in zip(deltas, expected):
        assert abs(got - exp) < 0.6, (deltas, expected)
    # El 8vo precio ($76) entra en bbox.bottom + 0.35*50; los 3 overflow quedan fuera.
    cutoff = bb["bottom"] + 0.35 * 50.0
    kept = [i for i, b in enumerate(bs) if b <= cutoff]
    assert kept == list(range(8)), (kept, bs)


def test_native_clean_bg_renders_prices_even_with_stale_composite_inpaint(tmp_path):
    """Un manifest compilado por native_compositor siempre pinta precios aunque quede composite_inpaint=True."""
    import json, sqlite3
    from PIL import Image
    from autocarta import preview_engine as PE
    from autocarta.db.schema import init_db

    db_path = str(tmp_path / "test.sqlite")
    conn = sqlite3.connect(db_path)
    init_db(conn)
    conn.commit()
    conn.close()

    from autocarta.exporter import icc_profiles as IP
    icc_bytes, _ = IP.load_icc_bytes(IP.list_available_profiles()[0]["id"])
    bg_path = tmp_path / "pag1_bg_cmyk.tif"
    Image.new("CMYK", (200, 120), (0, 0, 0, 0)).save(bg_path, icc_profile=icc_bytes)
    manifest = {
        "generated_by": "autocarta.exporter.native_compositor",
        "width": 200,
        "height": 120,
        "dpi": 300.0,
        "preview_scale": 1.0,
        "template": {"id": 1, "brand_id": 1, "variant_id": 1, "name": "test.tif"},
        "pages": [{
            "name": "Pag 1",
            "slug": "pag1",
            "background": "pag1_bg_cmyk.tif",
            "background_exists": True,
            "shared_background": False,
            "price_layers": [{
                "layer_index": 10,
                "layer_name": "$99",
                "layer_path": "Pag 1 / $99",
                "visible": True,
                "effective_visible": True,
                "composite_inpaint": True,  # bandera obsoleta heredada
                "bbox": {"top": 20, "left": 40, "bottom": 60, "right": 140},
                "transform": [1.0, 0.0, 0.0, 1.0, 40.0, 20.0],
                "text": "$99",
                "style_runs": [{
                    "start": 0, "end": 3, "font_name": "Arial", "font_size": 28.0,
                    "fill_color": {"space": "CMYK", "Values": [1.0, 0.0, 0.0, 0.0, 1.0]},
                    "leading": 34.0, "auto_leading": True,
                }],
                "paragraph_runs": [{"start": 0, "end": 3, "justification": "left"}],
                "slots": [],
            }],
        }],
    }
    mf_path = tmp_path / "manifest.json"
    mf_path.write_text(json.dumps(manifest), encoding="utf-8")

    res = PE.render_page_preview(str(mf_path), db_path, 1, "pag1", max_height=200, prewarm=False)
    assert res["ok"], res
    import base64, io
    img = Image.open(io.BytesIO(base64.b64decode(res["image_data_uri"].split(",", 1)[1])))
    arr = np.asarray(img)
    # Con precio negro pintado sobre fondo blanco, debe haber tinta oscura visible.
    assert int((arr.mean(axis=2) < 120).sum()) > 40


# --------------------------------------------------------------------------- #
# 5. Shape type, caja de Photoshop, precios atomicos, leading y contorno       #
# --------------------------------------------------------------------------- #

def _stroke_fx(size: float = 6.0, opacity: float = 100.0,
               rgb: tuple = (255, 255, 255)) -> dict:
    return {
        "masterFXSwitch": True,
        "effects": [{
            "key": "FrFX", "enabled": True,
            "params": {"Sz": size, "Opct": opacity,
                       "color": {"space": "RGB", "R": rgb[0], "G": rgb[1],
                                 "B": rgb[2]}},
        }],
    }


def _spy_visual_lines(monkeypatch) -> dict:
    """Captura el ``box_w`` y ``wrap`` que recibe ``_visual_lines``."""
    seen: dict = {}
    real = SE._visual_lines

    def spy(lines, offsets, sr, pr, scale, size_ratio, box_w=0.0, wrap=True):
        seen["box_w"] = box_w
        seen["wrap"] = wrap
        return real(lines, offsets, sr, pr, scale, size_ratio, box_w, wrap)

    monkeypatch.setattr(SE, "_visual_lines", spy)
    return seen


def test_point_text_never_wraps_phrase_or_price(monkeypatch):
    seen = _spy_visual_lines(monkeypatch)
    text = "+$25 HAZ TU CAFÉ LECHERO\r$ 229"
    bbox = {"top": 10, "left": 10, "bottom": 200, "right": 50}  # caja angosta
    layer = _layer(text, bbox, [1.0, 0.0, 0.0, 1.0, 10.0, 10.0])
    layer["shape_type"] = 0  # Point Text: nunca hace word-wrap
    arr = np.full((400, 320, 4), 255, dtype=np.uint8)
    SE.render_layer(arr, layer, 1.0)
    assert seen["wrap"] is False


def test_area_text_uses_photoshop_box_width(monkeypatch):
    seen = _spy_visual_lines(monkeypatch)
    text = "$ 48\r$ 103"
    bbox = {"top": 10, "left": 10, "bottom": 200, "right": 60}  # 50 px apretados
    layer = _layer(text, bbox, [1.0, 0.0, 0.0, 1.0, 10.0, 10.0])
    layer["shape_type"] = 1
    layer["box_bounds"] = [0, 0, 140, 525]
    arr = np.full((300, 300, 4), 255, dtype=np.uint8)
    SE.render_layer(arr, layer, 1.0)
    assert seen["box_w"] == pytest.approx(140.0)
    assert seen["wrap"] is True


def test_atomic_price_line_never_splits_symbol_from_number():
    run = {"from": 0, "to": 4, **_run("$ 77")}
    pr = [{"from": 0, "to": 4, "justification": "left"}]
    vlines = SE._visual_lines(["$ 77"], [0], [run], pr, 1.0, 1.0,
                              box_w=8.0, wrap=True)
    assert [v["text"] for v in vlines] == ["$ 77"]
    # Un texto normal con caja minima sigue partiendo (el wrap no esta muerto).
    run2 = {"from": 0, "to": 9, **_run("AAAA BBBB")}
    pr2 = [{"from": 0, "to": 9, "justification": "left"}]
    vlines2 = SE._visual_lines(["AAAA BBBB"], [0], [run2], pr2, 1.0, 1.0,
                               box_w=1.0, wrap=True)
    assert len(vlines2) > 1


def test_line_step_honors_tight_manual_leading():
    text = "X"
    run = {"from": 0, "to": 1,
           **_run(text, size=50.6, leading=37.9, auto_leading=False)}
    nxt = {"text": text, "ls": 0, "line": 1}
    step = SE._line_step(nxt, [run], 1.0, 1.0)
    # Linea con texto visible: piso 0.78*size para no cortar las letras vecinas.
    assert step == pytest.approx(max(37.9, 0.78 * 50.6))
    assert step < 1.05 * 50.6
    # auto_leading=None (sin decision explicita) conserva el piso historico.
    run_none = {"from": 0, "to": 1,
                **_run(text, size=50.6, leading=37.9, auto_leading=None)}
    assert SE._line_step(nxt, [run_none], 1.0, 1.0) == pytest.approx(1.05 * 50.6)


def test_stroke_fx_draws_white_contour_around_blue_ink():
    arr = np.full((220, 320, 3), 20, dtype=np.uint8)  # fondo oscuro
    bbox = {"top": 60, "left": 40, "bottom": 160, "right": 280}
    blue = {"Type": 2, "Values": [1.0, 1.0, 0.0, 0.0, 0.0]}  # cian/azul
    layer = _layer("$8", bbox, [1.0, 0.0, 0.0, 1.0, 40.0, 60.0],
                   runs=[_run("$8", size=60.0, fill_color=blue)],
                   effects=_stroke_fx(size=6.0))
    SE.render_layer(arr, layer, 1.0)
    white = (arr[..., 0] > 180) & (arr[..., 1] > 180) & (arr[..., 2] > 180)
    ink = (arr[..., 2] > 180) & (arr[..., 0] < 80)
    assert int(white.sum()) > 10
    assert int(ink.sum()) > 10

# --------------------------------------------------------------------------- #
# 6. Escala de box_bounds, interlineado multi-run, contorno suave y color RGB   #
# --------------------------------------------------------------------------- #

def test_area_text_box_bounds_scaled_by_scale_and_size_ratio(monkeypatch):
    seen = _spy_visual_lines(monkeypatch)
    text = "$10 Comida con pollo y arroz extra"
    bbox = {"top": 10, "left": 10, "bottom": 400, "right": 40}
    layer = _layer(text, bbox, [1.0, 0.0, 0.0, 1.0, 10.0, 10.0])
    layer["shape_type"] = 1
    layer["box_bounds"] = [0, 0, 280, 400]
    arr = np.full((500, 500, 4), 255, dtype=np.uint8)
    SE.render_layer(arr, layer, 0.5)
    assert seen["box_w"] == pytest.approx(280.0 * 0.5)
    assert seen["wrap"] is True

    run = {"from": 0, "to": len(text), **_run(text)}
    pr = [{"from": 0, "to": len(text), "justification": "left"}]
    vlines = SE._visual_lines([text], [0], [run], pr, 1.0, 0.5,
                              seen["box_w"], wrap=True)
    assert len(vlines) > 1, vlines
    for v in vlines:
        assert v["adv"] <= seen["box_w"] * 1.03 + 1e-6, (v, seen["box_w"])


def test_line_step_uses_max_over_style_runs_not_last_char():
    text = "$47 (30 g)"
    runs = [
        {"from": 0, "to": 6, **_run(text, size=42.0)},
        {"from": 6, "to": len(text), **_run(text, size=29.0)},
    ]
    step = SE._line_step({"text": text, "ls": 0, "line": 1}, runs, 1.0, 1.0)
    assert step == pytest.approx(1.20 * 42.0)
    assert step > 1.20 * 29.0

    # Salto \r espaciador (texto vacio) conserva el piso 0.60*size.
    lead_run = {"from": 0, "to": 9,
                **_run(text, size=50.6, leading=20.0, auto_leading=False)}
    empty = SE._line_step({"text": "", "ls": 0, "line": 2},
                          [lead_run], 1.0, 1.0)
    assert empty == pytest.approx(max(20.0, 0.60 * 50.6))


def test_stroke_params_scales_with_size_ratio():
    layer = {"transform": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
             "effects": _stroke_fx(size=6.0)}
    assert SE._stroke_params(layer, 1.0)["size_px"] == pytest.approx(6.0)
    assert SE._stroke_params(layer, 0.5)["size_px"] == pytest.approx(3.0)


def _render_stroke_canvas(size_ratio: float) -> np.ndarray:
    arr = np.full((220, 320, 3), 20, dtype=np.uint8)
    bbox = {"top": 60, "left": 40, "bottom": 160, "right": 280}
    blue = {"Type": 2, "Values": [1.0, 1.0, 0.0, 0.0, 0.0]}
    layer = _layer("$8", bbox, [1.0, 0.0, 0.0, 1.0, 40.0, 60.0],
                   runs=[_run("$8", size=60.0, fill_color=blue)],
                   effects=_stroke_fx(size=3.0))
    SE.render_layer(arr, layer, size_ratio)
    return arr


def test_stroke_distance_transform_is_antialiased_and_scales():
    arr = _render_stroke_canvas(1.0)
    r, g, b = (arr[..., i].astype(int) for i in range(3))
    # Grises intermedios entre fondo (20) y contorno (255): borde suave, no un
    # escalon binario puro del dilate.
    edge = (np.abs(r - g) <= 6) & (np.abs(g - b) <= 6) & (r > 30) & (r < 225)
    assert int(edge.sum()) > 20
    # El contorno se encoge al reducir size_ratio (mismo texto, trazo menor).
    assert int((_render_stroke_canvas(0.5)[..., 0].astype(int) > 180).sum()) \
        < int((r > 180).sum())


def test_rgb_fill_color_roundtrips_faithfully_on_three_channels():
    fill = {"Type": 1, "Values": [1.0, 0.9, 0.2, 0.15]}
    cmyk = SE._fill_color_to_cmyk(fill)
    rgb = SE._adapt_color_for_arr(cmyk, 3)
    assert np.allclose(rgb, [0.9 * 255.0, 0.2 * 255.0, 0.15 * 255.0], atol=1.0)


# --------------------------------------------------------------------------- #
# 7. BearingX negativo de glifos (j) y kerning por par                         #
# --------------------------------------------------------------------------- #

def _glyph_img(value: int, size=(8, 8), zero_cols: int = 0):
    from PIL import Image
    arr = np.full(size, value, dtype=np.uint8)
    arr[:, :zero_cols] = 0
    return Image.fromarray(arr, mode="L")


class _GlyphCore(bytes):
    """Imita el ``ImagingCore`` de Pillow: bytes crudos + ``.size``."""

    def __new__(cls, data: bytes, size: tuple):
        obj = super().__new__(cls, data)
        obj.size = size
        return obj


class _FakeGlyphFont:
    """Fuente de mentira: glifos pre-hechos con offset controlado."""

    def __init__(self, glyphs: dict):
        self._glyphs = glyphs

    def getmask2(self, ch, mode="L", anchor="ls"):
        img, off = self._glyphs[ch]
        return _GlyphCore(img.tobytes(), img.size), off

    def getlength(self, text):
        return 10.0 * len(text)


def _fake_char(ch, font, adv=10.0):
    return {"ch": ch, "font": font, "adv": adv,
            "fill": np.zeros(4, dtype=np.float64), "run": 0, "gi": 0}


def test_line_masks_keeps_neighbor_ink_with_negative_bearing_x():
    SE._GLYPH_MASK_CACHE.clear()
    SE._LINE_MASKS_CACHE.clear()
    # "j" tiene bearingX negativo y su primera columna es transparente: al
    # pegarla encima de la letra anterior no debe borrarle tinta.
    font = _FakeGlyphFont({
        "A": (_glyph_img(200), (0, 0)),
        "j": (_glyph_img(255, zero_cols=1), (-7, 0)),
    })
    full, segments, adv, _baseline, pad_x, boxes = SE._line_masks(
        [_fake_char("A", font), _fake_char("j", font)], 20.0)

    assert full.dtype == np.float64
    assert segments[0][1] is full
    assert float(full.min()) >= 0.0 and float(full.max()) <= 1.0
    assert adv == pytest.approx(20.0)
    # "A" en x=0 y "j" en x=10-7=3: se solapan 5 columnas.
    assert boxes[0][0] == pytest.approx(0.0)
    assert boxes[1][0] == pytest.approx(3.0)
    row = int(20.0 * 1.3) + 5
    assert full[row, pad_x] == pytest.approx(200.0 / 255.0)       # A intacta
    assert full[row, pad_x + 2] == pytest.approx(200.0 / 255.0)   # A intacta
    assert full[row, pad_x + 3] == pytest.approx(200.0 / 255.0)   # j transparente
    assert full[row, pad_x + 4] == pytest.approx(1.0)             # maximo gana
    assert full[row, pad_x + 9] == pytest.approx(1.0)             # j sigue pintada


def test_line_masks_clips_glyph_outside_canvas_without_crash():
    SE._GLYPH_MASK_CACHE.clear()
    SE._LINE_MASKS_CACHE.clear()
    font = _FakeGlyphFont({
        "A": (_glyph_img(200), (0, 0)),
        "b": (_glyph_img(255), (-500, 0)),
    })
    full, _segments, _adv, _baseline, pad_x, _boxes = SE._line_masks(
        [_fake_char("A", font), _fake_char("b", font)], 20.0)
    row = int(20.0 * 1.3) + 5
    assert full[row, pad_x] == pytest.approx(200.0 / 255.0)
    # El glifo fuera de lienzo se recorta: no pinta nada.
    assert float(full.max()) == pytest.approx(200.0 / 255.0)


def _pairwise_advance(font, text: str) -> float:
    total = sum(font.getlength(c) for c in text)
    total += sum(font.getlength(a + b) - font.getlength(a) - font.getlength(b)
                 for a, b in zip(text, text[1:]))
    return total


@pytest.mark.parametrize("text", ["jitomate", "AV", "To"])
def test_line_layout_kerning_keeps_advances_finite_and_consistent(text):
    sr = [{"from": 0, "to": len(text), **_run(text, size=40.0)}]
    pr = [{"from": 0, "to": len(text), "justification": "left"}]
    chars, adv, _max_size, _just = SE._line_layout(text, 0, sr, pr, 1.0, 1.0)

    assert [c["ch"] for c in chars] == list(text)
    font = chars[0]["font"]
    assert all(c["font"] is font for c in chars)
    assert np.isfinite(adv) and adv > 0.0
    assert all(np.isfinite(c["adv"]) and c["adv"] >= 0.0 for c in chars)
    assert sum(c["adv"] for c in chars) == pytest.approx(adv, rel=1e-6)
    # El avance total acumula exactamente el kerning nativo por par.
    assert adv == pytest.approx(_pairwise_advance(font, text), rel=1e-6)
