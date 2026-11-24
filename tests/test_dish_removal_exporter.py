"""Pruebas del cableado de eliminacion de platillos en el exportador Photoshop.

Cubre:
  * ``export_updated_tiff(..., dish_removals=...)``: reemplazos MVC de borrado,
    ``hide_layers`` y ``layout_moves`` llegan al JOB y el resumen al reporte.
  * ``_visibility_problems``: autoriza SOLO el True->False listado; rechaza
    cualquier otro flip (incluida la capa fantasma False->True).
  * ``batch_update.jsx``: sintaxis ES3 limpia (sin let/const/arrow).

Ejecutar:
    python -m pytest tests/test_dish_removal_exporter.py -q
"""

from __future__ import annotations

import os
import re
import sys
import types
from unittest import mock

from autocarta.exporter import photoshop_exporter as PE

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JSX_PATH = os.path.join(ROOT, "autocarta", "engines", "jsx", "batch_update.jsx")


def _layer(index, path, text, font="Futura-Bold", visible=True):
    return {
        "index": index, "name": path.rsplit(" / ", 1)[-1], "path": path,
        "visible": visible, "effective_visible": visible,
        "bbox": {"top": 10, "left": 20, "bottom": 30, "right": 90},
        "text": {
            "text": text, "transform": [1, 0, 0, 1, 20, 10],
            "engine": {
                "text": text,
                "style_runs": [{"index": 0, "start": 0, "end": len(text),
                                "font_name": font, "font_size": 12}],
                "paragraph_runs": [{"index": 0, "start": 0, "end": len(text)}],
                "font_set": [{"Name": font}],
            },
        },
        "effects": None, "effects_legacy": None, "ancestor_group_effects": [],
    }


def _inspect():
    layers = [_layer(0, "Pag 1 / $100", "$100\r"),
              _layer(1, "Pag 1 / Queso", "Queso\r")]
    return {
        "file": "fake/carta.tif", "width": 100, "height": 100, "dpi": 300.0,
        "color_mode": "CMYK", "icc_profile_name": "Japan Web Coated (Ad)",
        "icc_profile_bytes": 500, "fonts_used": {"Futura-Bold": 2}, "errors": [],
        "groups": [{"name": "Pag 1", "path": "Pag 1", "visible": True}],
        "layers": layers, "text_layers": layers,
    }


def _rem_plan():
    return {
        "ok": True,
        "text_replacements": [{
            "layer_path": "Pag 1 / $100", "match_text": "$100\r",
            "replacements": [{"start": 1, "end": 4, "old": "100", "new": ""}],
        }],
        "hide_layers": [{
            "page_name": "Pag 1", "layer_index": 0, "layer_path": "Pag 1 / $100",
            "layer_name": "$100", "match_text": "$100\r", "reason": "mvc",
        }],
        "layout_moves": [{
            "page_name": "Pag 1", "layer_path": "Pag 1 / Queso",
            "layer_name": "Queso", "dx_px": 0, "dy_px": 18,
            "expected_visible": True,
        }],
        "summary": {"mvc_removed": 1, "mvp_hidden": 0,
                    "layers_reflowed": 1, "skipped": []},
    }


def test_export_wires_dish_removals_into_job(tmp_path):
    rem_plan = _rem_plan()
    captured = {}

    def fake_merge(plan, inspect_result, fixes):
        assert fixes == rem_plan["text_replacements"]
        return {"ready_updates": [{
            "layer_index": 0, "layer_path": "Pag 1 / $100", "layer_name": "$100",
            "match_text": "$100\r", "new_text": "$",
            "replacements": [{"start": 1, "end": 4, "old": "100", "new": ""}],
        }], "blocked": [], "unconfirmed": []}

    def fake_run(job, out_dir, **kwargs):
        captured["job"] = job
        return {"ok": True, "runner": {"status": "ok"}, "stages": {},
                "compiled_pages": [], "edited_layers": [], "font_resolutions": [],
                "removed_groups": []}

    fake_mod = types.ModuleType("autocarta.dish_removal")
    fake_mod.plan_dish_removals = lambda inspect_result, removals: rem_plan

    with mock.patch.dict(sys.modules, {"autocarta.dish_removal": fake_mod}), \
            mock.patch.object(PE, "check_output_safety"), \
            mock.patch.object(PE, "load_blueprint_readonly",
                              return_value={"template": {"id": 1, "variant_id": 1,
                                                         "metadata_json": {}},
                                            "slots": []}), \
            mock.patch.object(PE, "load_db_prices", return_value={}), \
            mock.patch.object(PE, "plan_updates",
                              return_value={"ready_updates": [], "blocked": [],
                                            "unconfirmed": []}), \
            mock.patch("autocarta.card_audit.merge_text_fixes_into_plan",
                       side_effect=fake_merge), \
            mock.patch.object(PE.PB, "build_font_map", return_value={}), \
            mock.patch.object(PE.PB, "run_photoshop_job", side_effect=fake_run), \
            mock.patch.object(PE, "verify_editable",
                              return_value={"ok": True, "problems": []}):
        report = PE.export_updated_tiff(
            "fake/carta.tif", "fake/db.sqlite", 1, str(tmp_path),
            actions={"compile_backgrounds": False, "apply_edits": True,
                     "save_editable_tiff": True},
            inspect_result=_inspect(), dish_removals=[{"dish": "Queso"}])

    job = captured["job"]
    assert job["hide_layers"] == rem_plan["hide_layers"]
    assert job["layout_moves"] == rem_plan["layout_moves"]
    assert job["layers"][0]["replacements"] == [
        {"start": 1, "end": 4, "old": "100", "new": ""}]
    assert report["dish_removals_summary"] == rem_plan["summary"]
    assert report["ok"] is True


def test_visibility_problems_authorizes_only_listed_true_to_false():
    src = {"layers": [_layer(0, "Pag 1 / $100", "$100\r", visible=True)],
           "groups": []}
    hidden = {"layers": [_layer(0, "Pag 1 / $100", "$100\r", visible=False)],
              "groups": []}

    fails, flips, checked, _ = PE._visibility_problems(
        src, hidden, {}, expected_hidden_paths={"Pag 1 / $100"})
    assert fails == []
    assert flips == []
    assert checked == 1

    fails, flips, _, _ = PE._visibility_problems(src, hidden, {})
    assert len(fails) == 1 and len(flips) == 1

    ghost_src = {"layers": [_layer(0, "Pag 1 / $100", "$100\r", visible=False)],
                 "groups": []}
    ghost_new = {"layers": [_layer(0, "Pag 1 / $100", "$100\r", visible=True)],
                 "groups": []}
    fails, flips, _, _ = PE._visibility_problems(
        ghost_src, ghost_new, {}, expected_hidden_paths={"Pag 1 / $100"})
    assert len(fails) == 1
    assert flips[0]["kind"] == "ghost"


def test_batch_update_jsx_is_clean_es3():
    with open(JSX_PATH, encoding="utf-8") as f:
        src = f.read()
    code = re.sub(r"//[^\n]*", "", src)
    assert "let " not in code
    assert "const " not in code
    assert "=>" not in code
