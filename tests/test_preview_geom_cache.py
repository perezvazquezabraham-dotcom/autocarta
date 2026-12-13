"""Tests de invalidacion de cache de geometria en preview_engine."""

from __future__ import annotations

from autocarta import preview_engine as PE


def _base_layer() -> dict:
    return {
        "layer_index": 7,
        "layer_path": "Pag 1 / $99",
        "text": "$99\r",
        "shape_type": 1,
        "box_bounds": [0.0, 0.0, 140.0, 80.0],
        "transform": [1.0, 0.0, 0.0, 1.0, 200.0, 100.0],
        "bbox": {"top": 100, "left": 200, "bottom": 160, "right": 320},
        "style_runs": [{"start": 0, "end": 4, "font_name": "Arial", "font_size": 48.0}],
        "paragraph_runs": [{"start": 0, "end": 4, "justification": "left"}],
        "calibration": {"size_ratio": 1.0, "anchor": "left", "left_dx": 0.0},
    }


def test_geom_cache_key_invalidates_on_new_text_box_bounds_and_shape_type():
    pl0 = _base_layer()
    k0 = PE._geom_cache_key(pl0, 1.0)
    assert k0 == PE._geom_cache_key(_base_layer(), 1.0)

    pl_text = _base_layer()
    pl_text["new_text"] = "$129\r"
    assert PE._geom_cache_key(pl_text, 1.0) != k0

    pl_box = _base_layer()
    pl_box["box_bounds"] = [0.0, 0.0, 240.0, 80.0]
    assert PE._geom_cache_key(pl_box, 1.0) != k0

    pl_shape = _base_layer()
    pl_shape["shape_type"] = 0
    assert PE._geom_cache_key(pl_shape, 1.0) != k0

    pl_anchor = _base_layer()
    pl_anchor["calibration"]["left_dx"] = 18.5
    assert PE._geom_cache_key(pl_anchor, 1.0) != k0

    pl_rep = _base_layer()
    pl_rep["replacements"] = [{"start": 1, "end": 3, "new": "149"}]
    assert PE._geom_cache_key(pl_rep, 1.0) != k0


def test_price_layer_geometry_recomputes_when_new_text_changes(monkeypatch):
    calls = []

    def fake_geom(pl, base_ratio=1.0, allow_font_fallback=False,
                  shrink_to_fit=False):
        calls.append((pl.get("new_text"), tuple(pl.get("box_bounds") or ())))
        return {"baselines": {0: 140.0}, "tag": pl.get("new_text")}

    monkeypatch.setattr(PE.SE, "_price_layer_geometry", fake_geom)
    with PE._CACHE._lock:
        PE._CACHE._geometries.clear()

    pl1 = _base_layer()
    pl1["new_text"] = "$99\r"
    r1 = PE.price_layer_geometry(pl1, 1.0)
    r1_cached = PE.price_layer_geometry(pl1, 1.0)
    assert r1 == r1_cached
    assert len(calls) == 1

    pl2 = _base_layer()
    pl2["new_text"] = "$119\r"
    r2 = PE.price_layer_geometry(pl2, 1.0)
    assert r2["tag"] == "$119\r"
    assert len(calls) == 2
