"""Preview y exportacion deben calcular exactamente la misma geometria."""
from __future__ import annotations

import copy

from autocarta import preview_engine as PE
from autocarta.exporter import standalone_exporter as SE


def _layer(leading: float = 1.0) -> dict:
    text = "$10\r\r$20\r"
    return {
        "layer_index": 1,
        "layer_path": "Pag 1 / precios",
        "layer_name": "precios",
        "text": text,
        "bbox": {"top": 0, "left": 0, "bottom": 200, "right": 300},
        "transform": [1.0, 0.0, 0.0, 1.0, 20.0, 0.0],
        "style_runs": [{
            "start": 0, "end": len(text), "font_name": "ArialMT",
            "font_size": 10.0, "leading": leading, "auto_leading": False,
        }],
        "paragraph_runs": [{"start": 0, "end": len(text), "justification": "left"}],
        "calibration": {"first_baseline_dy": 20.0, "size_ratio": 1.0},
    }


def test_preview_geometry_matches_export_geometry_with_blank_lines():
    layer = _layer()
    preview = PE.price_layer_geometry(layer, 1.0)
    exported = SE._price_layer_geometry(layer, 1.0)
    assert preview == exported


def test_preview_geometry_cache_invalidates_when_leading_changes():
    PE._CACHE._geometries.clear()
    layer = _layer(leading=1.0)
    before = PE.price_layer_geometry(layer, 1.0)
    changed = copy.deepcopy(layer)
    changed["style_runs"][0]["leading"] = 100.0
    after = PE.price_layer_geometry(changed, 1.0)
    assert before != after
    assert after == SE._price_layer_geometry(changed, 1.0)
