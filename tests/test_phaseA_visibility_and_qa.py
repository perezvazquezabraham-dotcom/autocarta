"""Fase A: visibilidad oculta, portabilidad del manifest, auto-calibracion e idempotencia.

Ejecutar:
    python -m pytest -q tests/test_phaseA_visibility_and_qa.py
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from unittest import mock

import numpy as np
from PIL import Image

from autocarta.blueprint import validator
from autocarta.blueprint.visibility import is_layer_active_in_page
from autocarta.exporter import photoshop_exporter as PE
from autocarta.exporter import standalone_exporter as SE
from autocarta.exporter import template_compiler as TC

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
DRIVE_RE = re.compile(r"[A-Za-z]:[\\/]")


def _layer(index, path, amount, visible=True):
    text = "$%s\r" % amount
    return {
        "index": index, "name": "$" + amount, "path": path, "visible": visible,
        "effective_visible": visible,
        "bbox": {"top": 10, "left": 20, "bottom": 30, "right": 90},
        "text": {"text": text, "transform": [1, 0, 0, 1, 20, 10],
                 "engine": {"text": text, "style_runs": [
                     {"index": 0, "start": 0, "end": len(text),
                      "font_name": "Futura-Bold", "font_size": 12}],
                     "paragraph_runs": [{"index": 0, "start": 0, "end": len(text)}],
                     "font_set": [{"Name": "Futura-Bold"}]}},
        "effects": None, "ancestor_group_effects": [],
    }


def _slot(sid, layer, product_id, status="auto_matched"):
    text = layer["text"]["text"]
    amount = text[1:-1]
    path = layer["path"]
    return {
        "id": sid, "slot_key": "k%d" % sid, "page_name": path.split(" / ")[0],
        "layer_index": layer["index"], "layer_path": path, "layer_name": layer["name"],
        "layer_visible": layer["visible"], "is_inline": False, "line_index": 0,
        "token_start": 0, "token_end": len(text) - 1,
        "amount_start": 1, "amount_end": len(text) - 1,
        "prefix": "$", "original_token": "$" + amount, "original_amount": amount,
        "suffix": "", "expected_line_context": "$" + amount,
        "layer_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "product_id": product_id, "price_label": "default", "status": status,
        "confidence": 1.0, "matched_dish_text": "platillo", "dish_layer_path": path,
    }


def _meta():
    return {"width": 100, "height": 100, "dpi": 300.0, "color_mode": "CMYK",
            "icc_profile_name": "Japan Web Coated (Ad)", "icc_profile_bytes": 500,
            "file": "C:/fake/carta.tif", "errors": [], "fonts_used": {}}


def _g(path, visible=True):
    return {"name": path.split(" / ")[-1], "path": path, "visible": visible}


class TestVisibilityDomain(unittest.TestCase):
    def test_hidden_page_root_keeps_child_active(self):
        layer = _layer(1, "Pag 16 / $125", "125")
        groups = [_g("Pag 16", False)]
        self.assertTrue(is_layer_active_in_page(layer, groups))

    def test_hidden_subgroup_deactivates_child(self):
        layer = _layer(1, "Pag 13 / correcto / $58", "58")
        groups = [_g("Pag 13", False),
                  _g("Pag 13 / correcto", False)]
        self.assertFalse(is_layer_active_in_page(layer, groups))

    def test_hidden_child_deactivates(self):
        layer = _layer(1, "Pag 5 / Grupo 1 / CLASICOS MVC / $157", "157",
                       visible=False)
        groups = [_g("Pag 5", False),
                  _g("Pag 5 / Grupo 1", True),
                  _g("Pag 5 / Grupo 1 / CLASICOS MVC", True)]
        self.assertFalse(is_layer_active_in_page(layer, groups))

    def test_without_groups_only_layer_bit(self):
        self.assertTrue(is_layer_active_in_page(_layer(1, "Pag 1 / $9", "9"), []))
        self.assertFalse(is_layer_active_in_page(
            _layer(2, "Pag 1 / $9", "9", visible=False), []))


class TestHiddenLayerEditing(unittest.TestCase):
    def _insp(self):
        layers = [
            _layer(1, "Pag 5 / Grupo 1 / CLASICOS MVC / $157", "157", visible=False),
            _layer(2, "Pag 5 / OMELLETES / $152", "152"),
            _layer(3, "Pag 13 / correcto / $58", "58"),
            _layer(4, "Pag 16 / $125", "125"),
            _layer(5, "Pag 17 / $119", "119"),
            _layer(6, "Pag 17 / $103", "103", visible=False),
        ]
        groups = [
            _g("Pag 5", False),
            _g("Pag 5 / Grupo 1", True),
            _g("Pag 5 / Grupo 1 / CLASICOS MVC", True),
            _g("Pag 5 / OMELLETES", True),
            _g("Pag 13", False),
            _g("Pag 13 / correcto", False),
            _g("Pag 16", False),
            _g("Pag 17", False),
        ]
        return dict(_meta(), layers=layers, text_layers=layers, groups=groups)

    def _blueprint(self):
        insp = self._insp()
        slots = [_slot(10 + l["index"], l, 100 + l["index"]) for l in insp["layers"]]
        return {"template": {"id": 1}, "slots": slots}, insp

    def test_plan_skips_hidden_and_keeps_active(self):
        bp, insp = self._blueprint()
        prices = {(100 + l["index"], "default"): Decimal("999") for l in insp["layers"]}
        plan = validator.plan_updates(bp, prices, insp)
        ready = sorted(u["layer_index"] for u in plan["ready_updates"])
        hidden = sorted(h["layer_index"] for h in plan["hidden_skipped"])
        self.assertEqual(ready, [2, 4, 5])
        self.assertEqual(hidden, [1, 3, 6])

    def test_price_layer_specs_exclude_hidden(self):
        bp, insp = self._blueprint()
        indexes = []
        for page in TC.identify_pages(insp):
            indexes.extend(s["layer_index"] for s in TC.price_layer_specs(insp, bp, page))
        self.assertEqual(sorted(indexes), [2, 4, 5])
        self.assertTrue(all(s["expected_visible"] is True
                            for page in TC.identify_pages(insp)
                            for s in TC.price_layer_specs(insp, bp, page)))


class TestVerifyEditableVisibility(unittest.TestCase):
    def _base(self, visible):
        layers = [_layer(0, "Pag 1 / $100", "100", visible=visible)]
        return dict(_meta(), filename="Carta X.tif", layers=layers, text_layers=layers,
                    groups=[_g("Pag 1", True)])

    def _verify(self, source, editable):
        blueprint = {"template": {"id": 1}, "slots": []}
        with mock.patch.object(PE, "inspect_file", return_value=editable):
            return PE.verify_editable("C:/fake/editable.tif", source, blueprint, {}, {})

    def test_visible_to_hidden_fails(self):
        ver = self._verify(self._base(True), self._base(False))
        self.assertFalse(ver["ok"])
        self.assertTrue(any("flipo True->False" in p for p in ver["problems"]))
        self.assertEqual(len(ver["visibility"]["flips"]), 1)

    def test_hidden_to_visible_fails(self):
        ver = self._verify(self._base(False), self._base(True))
        self.assertFalse(ver["ok"])
        self.assertTrue(any("flipo False->True" in p for p in ver["problems"]))

    def test_unchanged_passes(self):
        for visible in (True, False):
            ver = self._verify(self._base(visible), self._base(visible))
            self.assertTrue(ver["ok"], ver["problems"])
            self.assertTrue(ver["visibility"]["ok"])

    def test_hidden_subgroup_flip_fails(self):
        source = self._base(True)
        source["groups"].append(_g("Pag 1 / Grupo", True))
        source["layers"][0]["path"] = "Pag 1 / Grupo / $100"
        editable = json.loads(json.dumps(source))
        editable["filename"] = "Carta X_EDITABLE.tif"
        editable["groups"][1]["visible"] = False
        ver = self._verify(source, editable)
        self.assertFalse(ver["ok"])
        self.assertTrue(any("subgrupo" in p for p in ver["problems"]))


class TestCalibrationAndPortability(unittest.TestCase):
    def test_calibrate_multiline_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            orig = np.zeros((240, 200, 4), dtype=np.uint8)
            for t, b in ((90, 100), (120, 130), (150, 160)):
                orig[t:b, 40:140] = 255
            bg = np.zeros_like(orig)
            orig_path = os.path.join(tmp, "orig.tif")
            bg_path = os.path.join(tmp, "bg.tif")
            Image.fromarray(orig, mode="CMYK").save(orig_path, dpi=(300, 300))
            Image.fromarray(bg, mode="CMYK").save(bg_path, dpi=(300, 300))
            layers = [{
                "layer_index": 7, "bbox": {"top": 80, "left": 40,
                                           "bottom": 190, "right": 140},
                "transform": [1, 0, 0, 1, 40, 80], "text": "$10\r\r$20\r\r$30\r",
                "style_runs": [{"font_size": 20}]}]
            cal = TC.calibrate_layer_baselines(orig_path, bg_path, layers)
        self.assertIn(7, cal)
        self.assertEqual(cal[7]["first_baseline_dy"], 19.0)
        self.assertEqual(cal[7]["baseline_deltas"], [30.0, 30.0])

    def _layer_for_calibration(self, index, text, ty, size, bbox, just="left"):
        return {
            "layer_index": index, "bbox": bbox,
            "transform": [1, 0, 0, 1, 60.0, float(ty)],
            "text": text,
            "style_runs": [{"index": 0, "start": 0, "end": len(text),
                            "font_name": "Futura-Bold", "font_size": size,
                            "tracking": 0, "leading": size * 1.2,
                            "auto_leading": True,
                            "fill_color": {"Values": [1.0, 0.85, 0.75, 0.9, 0.6],
                                           "space": "CMYK"}}],
            "paragraph_runs": [{"index": 0, "start": 0, "end": len(text),
                                "justification": just, "justification_code": 0}],
        }

    def _draw(self, layer, first_dy, deltas, size=50.0):
        arr = np.zeros((520, 760, 4), dtype=np.uint8)
        flat = {k: v for k, v in layer.items() if k != "text"}
        flat.update({"match_text": layer["text"], "new_text": layer["text"],
                     "replacements": [], "calibration": {
                         "size_ratio": 1.0, "first_baseline_dy": first_dy,
                         "baseline_deltas": deltas, "anchor": "left",
                         "left_dx": 0.0}})
        SE.render_layer(arr, flat, 1.0)
        return arr

    def _save_pair(self, tmp, arr, name):
        orig = os.path.join(tmp, name + "_orig.tif")
        bg = os.path.join(tmp, name + "_bg.tif")
        Image.fromarray(arr, mode="CMYK").save(orig, dpi=(300, 300))
        Image.fromarray(np.zeros_like(arr), mode="CMYK").save(bg, dpi=(300, 300))
        return orig, bg

    @staticmethod
    def _ink_bbox(arr):
        ys, xs = np.nonzero(arr.max(axis=2) > 8)
        return {"top": int(ys.min()), "left": int(xs.min()),
                "bottom": int(ys.max()) + 1, "right": int(xs.max()) + 1}

    def _font_available(self):
        try:
            SE.resolve_font_path("Futura-Bold")
        except FileNotFoundError:
            self.skipTest("Futura-Bold no instalada")

    def test_calibrate_single_line_point_text(self):
        self._font_available()
        text, baseline = "$125\r", 130.0
        probe = self._layer_for_calibration(
            5, text, baseline, 50.0,
            {"top": 0, "left": 0, "bottom": 520, "right": 760})
        arr = self._draw(probe, 0.0, [])
        bbox = self._ink_bbox(arr)
        layer = self._layer_for_calibration(5, text, baseline, 50.0, bbox)
        arr = self._draw(layer, 0.0, [])
        with tempfile.TemporaryDirectory() as tmp:
            orig, bg = self._save_pair(tmp, arr, "point")
            cal = TC.calibrate_layer_baselines(orig, bg, [layer])
        self.assertIn(5, cal)
        c = cal[5]
        self.assertLessEqual(abs(c["first_baseline_dy"]), 1.5)
        self.assertLessEqual(abs(c["size_ratio"] - 1.0), 0.03)
        self.assertLessEqual(abs(c.get("left_dx", 0.0)), 1.5)
        self.assertEqual(c["baseline_deltas"], [])
        self.assertEqual(c["rerender"]["first_baseline_dy"], 0.0)

    def test_calibrate_multiline_box_text(self):
        self._font_available()
        text, size, y0 = "$10\r\r$20\r\r$30\r", 50.0, 120.0
        probe = self._layer_for_calibration(
            7, text, 0.0, size,
            {"top": 0, "left": 0, "bottom": 520, "right": 760})
        first = self._draw(probe, y0, [120.0, 120.0])
        bbox = self._ink_bbox(first)
        ty = float(bbox["top"])
        layer = self._layer_for_calibration(7, text, ty, size, bbox)
        arr = self._draw(layer, y0 - ty, [120.0, 120.0])
        with tempfile.TemporaryDirectory() as tmp:
            orig, bg = self._save_pair(tmp, arr, "box")
            cal = TC.calibrate_layer_baselines(orig, bg, [layer])
        self.assertIn(7, cal)
        c = cal[7]
        self.assertLessEqual(abs(c["first_baseline_dy"] - (y0 - ty)), 2.0)
        self.assertEqual(len(c["baseline_deltas"]), 2)
        for d in c["baseline_deltas"]:
            self.assertLessEqual(abs(d - 120.0), 2.0)
        self.assertLessEqual(abs(c["size_ratio"] - 1.0), 0.04)
        self.assertLessEqual(abs(c.get("left_dx", 0.0)), 1.5)
        self.assertGreater(c["rerender"]["first_baseline_dy"], 0.0)

    def test_uncalibrated_point_text_uses_ty_as_baseline(self):
        self._font_available()
        layer = self._layer_for_calibration(
            9, "$125\r", 130.0, 50.0,
            {"top": 80, "left": 60, "bottom": 145, "right": 220})
        flat = {k: v for k, v in layer.items() if k != "text"}
        flat.update({"match_text": layer["text"], "new_text": layer["text"],
                     "replacements": []})
        arr = np.zeros((520, 760, 4), dtype=np.uint8)
        SE.render_layer(arr, flat, 1.0)
        ys, _xs = np.nonzero(arr.max(axis=2) > 8)
        run = layer["style_runs"][0]
        line0 = layer["text"].split("\r")[0]
        ink = SE._first_line_ink([line0], [0], 0,
                                 [{"from": 0, "to": len(line0), **run}],
                                 [{"from": 0, "to": len(line0),
                                   **layer["paragraph_runs"][0]}], 1.0, 1.0)
        baseline = int(ys.max()) + 1 - ink["bottom"]
        self.assertLessEqual(abs(baseline - 130), 2)

    def _manifest_in_tmp(self, tmp, name="pag1_bg_cmyk.tif", with_legacy=False):
        layer = _layer(0, "Pag 1 / $100", "100")
        insp = dict(_meta(), layers=[layer], text_layers=[layer],
                    groups=[_g("Pag 1", True)])
        bp = {"template": {"id": 1, "name": "carta.tif", "file_path": insp["file"]},
              "slots": [_slot(1, layer, 7)]}
        with open(os.path.join(tmp, name), "wb") as f:
            f.write(b"dummy")
        manifest = TC.build_manifest_from_existing_backgrounds(insp, bp, tmp)
        if with_legacy:
            for p in manifest["pages"]:
                p["background_path"] = "F:/viejo/" + p["background"]
        return manifest

    def test_manifest_is_portable(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = self._manifest_in_tmp(tmp)
        text = json.dumps(manifest, ensure_ascii=False)
        self.assertIsNone(DRIVE_RE.search(text))
        self.assertNotIn("background_path", text)
        self.assertNotIn("compiled_dir", text)
        self.assertNotIn("file_path", manifest["template"])
        self.assertEqual(manifest["template"]["source_name"], "carta.tif")
        self.assertEqual(manifest["pages"][0]["background"], "pag1_bg_cmyk.tif")

    def test_standalone_resolves_relative_background(self):
        if not os.path.isfile(DB):
            self.skipTest("db real no disponible")
        with tempfile.TemporaryDirectory() as tmp:
            manifest = self._manifest_in_tmp(tmp)
            manifest["template"]["variant_id"] = 1
            mpath = os.path.join(tmp, "manifest.json")
            with open(mpath, "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False)
            captured = {}

            def fake_export(legacy, out_dir, options=None):
                captured.update(legacy)
                return "ok"

            with mock.patch.object(SE, "export_manifest", fake_export):
                SE.export_from_manifest(mpath, DB, os.path.join(tmp, "out"))
            self.assertEqual(captured["pages"][0]["background"],
                             os.path.join(tmp, "pag1_bg_cmyk.tif"))

    def test_standalone_legacy_background_path_fallback(self):
        if not os.path.isfile(DB):
            self.skipTest("db real no disponible")
        with tempfile.TemporaryDirectory() as tmp:
            manifest = self._manifest_in_tmp(tmp)
            manifest["template"]["variant_id"] = 1
            p = manifest["pages"][0]
            os.remove(os.path.join(tmp, p["background"]))
            legacy_bg = os.path.join(tmp, "legacy_bg.tif")
            with open(legacy_bg, "wb") as f:
                f.write(b"dummy")
            p["background_path"] = legacy_bg
            mpath = os.path.join(tmp, "manifest.json")
            with open(mpath, "w", encoding="utf-8") as f:
                json.dump(manifest, f, ensure_ascii=False)
            captured = {}

            def fake_export(legacy, out_dir, options=None):
                captured.update(legacy)
                return "ok"

            with mock.patch.object(SE, "export_manifest", fake_export):
                SE.export_from_manifest(mpath, DB, os.path.join(tmp, "out"))
            self.assertEqual(captured["pages"][0]["background"], legacy_bg)


class TestEnsureEditableMoved(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = os.path.join(ROOT, "autocarta", "scripts", "generate_mvc_2027_delivery.py")
        spec = importlib.util.spec_from_file_location("gen_mvc_phaseA", path)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_atomic_idempotent_overwrites_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = os.path.join(tmp, "ps")
            dst_dir = os.path.join(tmp, "entrega")
            os.makedirs(out_dir)
            src = os.path.join(out_dir, "carta_editable.tif")
            final = os.path.join(dst_dir, "carta_editable.tif")
            os.makedirs(dst_dir)
            with open(src, "wb") as f:
                f.write(b"nuevo")
            with open(final, "wb") as f:
                f.write(b"obsoleto")
            with mock.patch.object(self.mod, "carta_dir", return_value=dst_dir):
                got = self.mod.ensure_editable_moved({"slug": "x"}, "Puebla",
                                                     out_dir, "carta_editable.tif")
                self.assertEqual(got, final)
                with open(final, "rb") as f:
                    self.assertEqual(f.read(), b"nuevo")
                self.assertFalse(os.path.exists(final + ".tmp"))
                self.assertFalse(os.path.exists(src))
                again = self.mod.ensure_editable_moved({"slug": "x"}, "Puebla",
                                                       out_dir, "carta_editable.tif")
            self.assertEqual(again, final)
            with open(final, "rb") as f:
                self.assertEqual(f.read(), b"nuevo")


if __name__ == "__main__":
    unittest.main()


