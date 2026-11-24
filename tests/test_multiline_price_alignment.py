"""Alineacion Y de columnas de precio con renglones vacios (cal=None).

Reproduce Pag 6 (idx=51) y Pag 4 (idx=61) de Desayunos: texto con ``\\r\\r``
y ``\\r\\r\\r`` entre precios. Sin calibracion, cada renglon vacio debe sumar
su propio salto; antes todos los precios se apelotonaban arriba y el ultimo
platillo quedaba sin precio.
"""
from __future__ import annotations

from autocarta.exporter import standalone_exporter as SE


def _offsets(text: str) -> list[int]:
    out, pos = [], 0
    for line in text.split("\r"):
        out.append(pos)
        pos += len(line) + 1
    return out


def _run(text: str, size: float = 24.0, leading: float = 30.0) -> dict:
    return {"index": 0, "from": 0, "to": len(text), "start": 0, "end": len(text),
            "font_name": "ArialMT", "font_size": size, "leading": leading,
            "auto_leading": False, "tracking": 0,
            "fill_color": {"Values": [0.0, 0.0, 0.0, 0.0, 1.0]}}


def _vlines(text: str, size: float = 24.0) -> list[dict]:
    lines = text.split("\r")
    offsets = _offsets(text)
    return [{"text": ln, "ls": offsets[i], "line": i, "max_size": size}
            for i, ln in enumerate(lines) if ln]


def _baselines(text: str, bbox: dict, y0: float) -> list[float]:
    return SE._assign_baselines(_vlines(text), [_run(text)], y0, 1.0, 1.0,
                                lines=text.split("\r"), offsets=_offsets(text),
                                bbox=bbox)


PAG6 = "$179 \r\r$199\r\r$174\r\r\r$171\r\r$179\r\r\r\r\r\r\r\r\r\r\r\r"
PAG6_BBOX = {"top": 150, "left": 754, "bottom": 413, "right": 814}

PAG4 = "$135\r\r$135\r\r\r$135\r\r$193  \r\r\r$135\r\r\r$135\r\r\r\r"
PAG4_BBOX = {"top": 130, "left": 707, "bottom": 439, "right": 778}


def test_page6_gaps_scale_with_empty_lines_and_last_price_reaches_bottom():
    ys = _baselines(PAG6, PAG6_BBOX, 168.0)
    assert len(ys) == 5
    one_empty = ys[1] - ys[0]
    two_empty = ys[3] - ys[2]
    assert two_empty > one_empty * 1.4
    assert all(ys[i] < ys[i + 1] for i in range(len(ys) - 1))
    assert 150.0 <= ys[0] and ys[-1] <= 413.0
    assert 400.0 <= ys[-1] <= 413.0


def test_page4_prices_fill_the_bbox_without_clipping():
    ys = _baselines(PAG4, PAG4_BBOX, 148.0)
    assert len(ys) == 6
    assert all(ys[i] < ys[i + 1] for i in range(len(ys) - 1))
    assert 130.0 <= ys[0] <= 200.0
    assert 420.0 <= ys[-1] <= 439.0
    assert all(130.0 <= y <= 439.0 for y in ys)


def test_calibrated_deltas_keep_exact_behavior():
    text = PAG6
    ys = SE._assign_baselines(_vlines(text), [_run(text)], 7.0, 1.0, 1.0,
                              [50.0, 50.0, 50.0, 50.0],
                              lines=text.split("\r"), offsets=_offsets(text),
                              bbox=PAG6_BBOX)
    assert ys == [7.0, 57.0, 107.0, 157.0, 207.0]


def test_price_layer_geometry_also_expands_empty_lines(monkeypatch):
    monkeypatch.setattr(SE, "_resolve_font_for_render",
                        lambda _fn: SE._fallback_font_path())
    layer = {
        "id": "p6", "bbox": PAG6_BBOX,
        "transform": [1.0, 0.0, 0.0, 1.0, 754.0, 168.0],
        "text": PAG6, "new_text": PAG6, "match_text": PAG6,
        "style_runs": [_run(PAG6)],
        "paragraph_runs": [{"index": 0, "start": 0, "end": len(PAG6),
                            "from": 0, "to": len(PAG6), "justification": "left"}],
    }
    geom = SE._price_layer_geometry(layer, 1.0, cal_override={})
    assert geom is not None
    ys = geom["baselines"]
    assert sorted(ys) == [0, 2, 4, 7, 9]
    assert ys[7] - ys[4] > 1.4 * (ys[2] - ys[0])
    assert 400.0 <= ys[9] <= 413.0


def test_page2_jugos_auto_leading_stale_125_and_baseline_shift():
    """Regresion Desayunos Pag 2 (Jugos): auto_leading=True con leading=125 viejo no debe expulsar precios."""
    text = "$70\r\r\r$86\r\r$86\r\r$86\r\r$86\r\r"
    scale = 0.338655
    bbox = {"top": 220, "left": 661, "bottom": 427, "right": 705}
    specs = [
        (0, 4, 62.5, 0.0),
        (4, 5, 41.66667, 0.0),
        (5, 6, 50.0, 0.0),
        (6, 10, 62.5, 8.33333),
        (10, 11, 50.0, 0.0),
        (11, 14, 62.5, 8.33333),
        (14, 15, 62.5, 25.0),
        (15, 16, 62.5, 0.0),
        (16, 20, 62.5, 20.83333),
        (20, 21, 62.5, 0.0),
        (21, 26, 62.5, 37.5),
    ]
    sr = [
        {"index": i, "from": s, "to": e, "start": s, "end": e,
         "font_name": "ArialMT", "font_size": fs, "leading": 125.0,
         "auto_leading": True, "baseline_shift": bsh, "tracking": 50,
         "fill_color": {"Values": [0.0, 0.0, 0.0, 0.0, 1.0]}}
        for i, (s, e, fs, bsh) in enumerate(specs)
    ]
    lines = text.split("\r")
    offsets = _offsets(text)
    vlines = [{"text": ln, "ls": offsets[i], "line": i, "max_size": 62.5 * scale}
              for i, ln in enumerate(lines) if ln]
    ys = SE._assign_baselines(vlines, sr, 236.6, scale, 1.0,
                              lines=lines, offsets=offsets, bbox=bbox)
    assert len(ys) == 5
    # Ningun precio queda fuera del bbox (antes 3 de 5 salian y se recortaban)
    assert all(220.0 <= y <= 427.0 + 0.35 * 62.5 * scale for y in ys), ys
    assert 418.0 <= ys[-1] <= 427.0, ys
    # El primer salto (2 renglones vacios) es mayor que los siguientes (1 vacio)
    assert (ys[1] - ys[0]) > (ys[2] - ys[1]) * 1.15


def test_page1_panaderia_auto_leading_stale_125_all_7_visible():
    """Regresion Desayunos Pag 1 (Panaderia): 7 precios con auto_leading=True y leading=125 viejo."""
    text = "$51\r$51\r$57\r$59\r$31\r$36\r$35\r"
    scale = 0.338655
    bbox = {"top": 323, "left": 679, "bottom": 497, "right": 724}
    sr = [
        {"index": 0, "from": 0, "to": 8, "start": 0, "end": 8,
         "font_name": "ArialMT", "font_size": 62.5, "leading": 125.0,
         "auto_leading": True, "baseline_shift": 0.0, "tracking": 50,
         "fill_color": {"Values": [0.0, 0.0, 0.0, 0.0, 1.0]}},
        {"index": 1, "from": 8, "to": 12, "start": 8, "end": 12,
         "font_name": "ArialMT", "font_size": 62.5, "leading": 62.5,
         "auto_leading": False, "baseline_shift": 0.0, "tracking": 50,
         "fill_color": {"Values": [0.0, 0.0, 0.0, 0.0, 1.0]}},
        {"index": 2, "from": 12, "to": len(text), "start": 12, "end": len(text),
         "font_name": "ArialMT", "font_size": 62.5, "leading": 125.0,
         "auto_leading": True, "baseline_shift": 0.0, "tracking": 50,
         "fill_color": {"Values": [0.0, 0.0, 0.0, 0.0, 1.0]}},
    ]
    lines = text.split("\r")
    offsets = _offsets(text)
    vlines = [{"text": ln, "ls": offsets[i], "line": i, "max_size": 62.5 * scale}
              for i, ln in enumerate(lines) if ln]
    ys = SE._assign_baselines(vlines, sr, 340.2, scale, 1.0,
                              lines=lines, offsets=offsets, bbox=bbox)
    assert len(ys) == 7
    assert all(323.0 <= y <= 497.0 for y in ys), ys
    assert 490.0 <= ys[-1] <= 497.0, ys


def test_comidas_pag17_trailing_spaces_do_not_wrap(monkeypatch):
    """Regresion Comidas Pag 17: espacios finales largos no deben partir lineas ni recortar precios."""
    monkeypatch.setattr(SE, "_resolve_font_for_render",
                        lambda _fn: SE._fallback_font_path())
    text = ("$ 131" + " " * 60 + "\r"
            "$ 131\r"
            "$ 131" + " " * 40 + "\r"
            "$ 52" + " " * 16 + "\r"
            "$ 138" + " " * 18 + "\r\r"
            "$ 146" + " " * 35 + "\r"
            "$ 77      \r"
            "$ 102             \r\r")
    lines = text.split("\r")
    offsets = _offsets(text)
    sr = [_run(text, size=50.0, leading=74.6)]
    pr = [{"index": 0, "from": 0, "to": len(text), "justification": "left"}]
    vlines = SE._visual_lines(lines, offsets, sr, pr, 0.4324, 1.0, box_w=63.0, wrap=True)
    assert len(vlines) == 8, [v["text"] for v in vlines]
    assert [v["text"] for v in vlines] == [
        "$ 131", "$ 131", "$ 131", "$ 52", "$ 138", "$ 146", "$ 77", "$ 102"
    ]
