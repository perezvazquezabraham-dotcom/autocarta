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
