"""Pruebas Fase 3 / Subtarea 3B: compilador de plantillas + exportador Photoshop.

Unitarias: build_compile_job, orden natural de paginas, ES3 de batch_update.jsx,
bloqueo de sobrescritura del maestro, manejo blocked/unconfirmed, manifest.
Integracion: artefactos reales de la corrida E2E sobre
Cartas Comidas 2027-MVC (1-5).tif (out/phase3/compiled + out/phase3/ps).

Ejecutar:
    python -m unittest tests/test_phase3_photoshop_exporter.py tests/test_jsx_font_fix.py -v
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from unittest import mock

import pytest

from autocarta.blueprint.validator import plan_updates
from autocarta.engines import photoshop_bridge as PB
from autocarta.engines.ps_dialogs import ps_pids
from autocarta.exporter import photoshop_exporter as PE
from autocarta.exporter import template_compiler as TC
from autocarta.inspector.tiff_psd_inspector import inspect_file

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JSX_PATH = os.path.join(ROOT, "autocarta", "engines", "jsx", "batch_update.jsx")
SOURCE = os.path.join(os.path.dirname(ROOT), "02_CARTAS", "01_ACTUALIZADO", "MVC",
                      "Puebla", "Comidas", "Cartas Comidas 2027-MVC (1-5).tif")
DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
BASELINE = os.path.join(ROOT, "_baseline_snapshot.json")
COMPILED = os.path.join(ROOT, "out", "phase3", "compiled", "comidas_1_5")
PSOUT = os.path.join(ROOT, "out", "phase3", "ps", "comidas_1_5")
EDITABLE = os.path.join(PSOUT, "comidas_1_5_editable.tif")
REPORT = os.path.join(PSOUT, "export_report.json")
PAGES = ["Pag 1", "Pag 2", "Pag 3", "Pag 4", "Pag 5"]
SLUGS = ["pag1", "pag2", "pag3", "pag4", "pag5"]

# helpers ES3 reutilizados de la suite de Fase 0 (mismo directorio)
_spec = importlib.util.spec_from_file_location(
    "jsx_font_fix_helpers", os.path.join(ROOT, "tests", "test_jsx_font_fix.py"))
_helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helpers)


def _synth_inspect():
    text = "$100\r"
    layer = {
        "index": 0, "name": "$100", "path": "Pag 1 / $100", "visible": True,
        "effective_visible": True,
        "bbox": {"top": 10, "left": 20, "bottom": 30, "right": 90},
        "text": {"text": text, "transform": [1, 0, 0, 1, 20, 10],
                 "engine": {"text": text, "style_runs": [
                     {"index": 0, "start": 0, "end": 5, "font_name": "Futura-Bold",
                      "font_size": 12}],
                     "paragraph_runs": [{"index": 0, "start": 0, "end": 5}],
                     "font_set": [{"Name": "Futura-Bold"}]}},
        "effects": None, "effects_legacy": None, "ancestor_group_effects": [],
    }
    layer2 = dict(layer, index=1, name="$200", path="Pag 2 / Grupo 28 / $200")
    layer2["text"] = dict(layer["text"], text="$200\r")
    return {
        "file": "C:/fake/carta.tif", "width": 100, "height": 100, "dpi": 300.0,
        "color_mode": "CMYK", "icc_profile_name": "Japan Web Coated (Ad)",
        "icc_profile_bytes": 500, "fonts_used": {"Futura-Bold": 2},
        "groups": [
            {"name": "Pag 10", "path": "Pag 10", "visible": True},
            {"name": "Pag 2", "path": "Pag 2", "visible": False},
            {"name": "Pag 1", "path": "Pag 1", "visible": True},
            {"name": "Viejo", "path": "Viejo", "visible": False},
            {"name": "ANTIGUOS", "path": "ANTIGUOS", "visible": False},
            {"name": "Grupo 28", "path": "Pag 2 / Grupo 28", "visible": True},
        ],
        "layers": [layer, layer2], "text_layers": [layer, layer2],
    }


def _synth_slot(sid, status, product_id, amount="100", path="Pag 1 / $100",
                layer_index=0, page="Pag 1", token_start=0, token_end=4,
                amount_start=1, amount_end=4):
    text = "$%s\r" % amount
    return {
        "id": sid, "slot_key": "k%d" % sid, "page_name": page,
        "layer_index": layer_index, "layer_path": path, "layer_name": "$" + amount,
        "layer_visible": True, "is_inline": False, "line_index": 0,
        "token_start": token_start, "token_end": token_end,
        "amount_start": amount_start, "amount_end": amount_end,
        "prefix": "$", "original_token": "$" + amount, "original_amount": amount,
        "suffix": "", "expected_line_context": "$" + amount,
        "layer_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "product_id": product_id, "price_label": "default", "status": status,
        "confidence": 1.0, "matched_dish_text": "platillo", "dish_layer_path": path,
    }


def _synth_blueprint():
    return {"template": {"id": 99, "name": "carta.tif", "file_path": "C:/fake/carta.tif",
                         "variant_id": 1, "metadata_json": {}},
            "slots": [_synth_slot(1, "auto_matched", 7),
                      _synth_slot(2, "unmatched", None),
                      _synth_slot(3, "needs_confirmation", 8)]}


SYNTH_FONTS = {"fonts": [
    {"postscript": "Futura-75Bold", "family": "Futura", "typo_family": "Futura",
     "full": "Futura 75 Bold"},
    {"postscript": "Futura-55Regular", "family": "Futura", "typo_family": "Futura",
     "full": "Futura 55 Regular"},
]}


class TestBatchUpdateJsxES3(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(JSX_PATH, encoding="utf-8") as f:
            cls.src = f.read()
        cls.stripped = _helpers._strip_js_comments_and_strings(cls.src)

    def test_balanced_delimiters(self):
        errs = _helpers._check_balanced_delimiters(self.stripped)
        self.assertEqual(errs, [], f"Delimitadores desbalanceados: {errs}")

    def test_no_es6_syntax_or_trailing_commas(self):
        self.assertNotRegex(self.stripped, r"\blet\b")
        self.assertNotRegex(self.stripped, r"\bconst\b")
        self.assertNotIn("=>", self.stripped)
        self.assertNotIn("Array.prototype.indexOf", self.stripped)
        self.assertNotIn("Object.keys", self.stripped)
        self.assertNotIn("JSON.stringify", self.stripped)
        self.assertNotIn("JSON.parse", self.stripped)
        self.assertNotRegex(self.stripped, r",\s*[}\]]")
        self.assertNotRegex(self.stripped, r"textItem\.contents\s*=")

    def test_required_symbols_present(self):
        for sym in ("findLayerByPathAndText", "resolveAppFont", "buildFontIndex",
                    "PS_FONTS_BY_PS", "fontPostScriptName", "baseParentStyle",
                    "font_resolutions", "fonts_before", "fonts_after",
                    "MyriadPro-Regular", "textStyleRange", "paragraphStyleRange",
                    "kerningRange", "ps_batch_result.json", "compile_backgrounds",
                    "export_originals", "apply_edits", "export_review_jpg",
                    "export_print_pdf", "save_editable_tiff", "clean_legacy_groups",
                    "DONOTSAVECHANGES", "compiled_pages", "removed_groups"):
            self.assertIn(sym, self.src, f"Falta simbolo requerido: {sym}")

    def test_bridge_fase0_signature_intact(self):
        import inspect as pyinspect
        params = pyinspect.signature(PB.run_photoshop_job).parameters
        self.assertIsNone(params["script_path"].default)
        self.assertIsNone(params["sentinel_path"].default)
        self.assertEqual(params["exe"].default, PB.PS_EXE)
        self.assertEqual(pyinspect.signature(PB.write_launcher).parameters["script"].default,
                         PB.SURGICAL_JSX)


class TestPageOrderingAndCompileJob(unittest.TestCase):
    def test_natural_page_order_and_legacy_exclusion(self):
        pages = TC.identify_pages(_synth_inspect())
        self.assertEqual(pages, ["Pag 1", "Pag 2", "Pag 10"])
        self.assertEqual(TC.page_slug("Pag 10"), "pag10")
        self.assertTrue(TC.is_legacy_name("ANTIGUOS"))
        self.assertTrue(TC.is_legacy_name("Precios Viejo"))
        self.assertFalse(TC.is_legacy_name("Pag 3"))

    def test_build_compile_job_pages_specs_actions(self):
        insp = _synth_inspect()
        bp = _synth_blueprint()
        bp["slots"].append(_synth_slot(4, "auto_matched", 9, amount="200",
                                       path="Pag 2 / Grupo 28 / $200", layer_index=1,
                                       page="Pag 2"))
        bp["slots"].append(_synth_slot(5, "auto_matched", 9, amount="200",
                                       path="Pag 2 / Grupo 28 / $200", layer_index=1,
                                       page="Pag 2"))
        with tempfile.TemporaryDirectory() as tmp:
            compiled = os.path.join(tmp, "compiled")
            job = TC.build_compile_job(insp, bp, compiled, export_originals=True,
                                       installed_fonts=SYNTH_FONTS)
        self.assertEqual([p["name"] for p in job["pages"]], ["Pag 1", "Pag 2", "Pag 10"])
        self.assertEqual([p["slug"] for p in job["pages"]], ["pag1", "pag2", "pag10"])
        specs2 = job["pages"][1]["price_layer_specs"]
        self.assertEqual(len(specs2), 1)  # dedupe por layer_path
        self.assertEqual(specs2[0]["layer_path"], "Pag 2 / Grupo 28 / $200")
        self.assertEqual(specs2[0]["match_text"], "$200\r")
        self.assertTrue(job["actions"]["compile_backgrounds"])
        self.assertTrue(job["actions"]["export_originals"])
        self.assertFalse(job["actions"]["apply_edits"])
        self.assertFalse(job["actions"]["save_editable_tiff"])
        self.assertEqual(job["layers"], [])
        self.assertEqual(job["font_map"]["Futura-Bold"]["postscript"], "Futura-75Bold")
        self.assertNotIn("\\", job["source"])
        self.assertEqual(job["compiled_dir"], compiled.replace("\\", "/"))

    def test_build_compile_job_default_no_originals(self):
        with tempfile.TemporaryDirectory() as tmp:
            job = TC.build_compile_job(_synth_inspect(), _synth_blueprint(), tmp,
                                       installed_fonts=SYNTH_FONTS)
        self.assertFalse(job["actions"]["export_originals"])


class TestOutputSafety(unittest.TestCase):
    def test_rejects_source_overwrite(self):
        with self.assertRaises(ValueError):
            PE.check_output_safety(SOURCE, SOURCE)
        with self.assertRaises(ValueError):
            PE.check_output_safety(SOURCE, SOURCE.lower())
        with self.assertRaises(ValueError):
            PE.check_output_safety("C:/fake/a.tif", "C:/FAKE/A.TIF")

    def test_accepts_distinct_output(self):
        PE.check_output_safety(SOURCE, EDITABLE)
        PE.check_output_safety("C:/fake/a.tif", "C:/fake/b.tif")

    def test_export_rejects_before_photoshop(self):
        with self.assertRaises(ValueError):
            PE.export_updated_tiff(SOURCE, DB, 2, out_dir=os.path.dirname(SOURCE),
                                   editable_name=os.path.basename(SOURCE))


class TestBlockedUnconfirmedHandling(unittest.TestCase):
    def test_only_ready_updates_enter_job(self):
        insp = _synth_inspect()
        bp = _synth_blueprint()
        bp["slots"].append(_synth_slot(4, "auto_matched", 10, token_start=90, token_end=94,
                                       amount_start=91, amount_end=94))
        prices = {(7, "default"): Decimal("120"), (10, "default"): Decimal("130")}
        plan = plan_updates(bp, prices, insp)
        self.assertEqual(len(plan["ready_updates"]), 1)
        self.assertEqual(len(plan["unconfirmed"]), 2)
        self.assertEqual(len(plan["blocked"]), 1)
        self.assertEqual(plan["blocked"][0]["code"], "OFFSET_MISMATCH")
        with tempfile.TemporaryDirectory() as tmp:
            job = PE.build_edit_job(insp, bp, plan, tmp, os.path.join(tmp, "compiled"),
                                    installed_fonts=SYNTH_FONTS)
        self.assertEqual(len(job["layers"]), 1)
        lyr = job["layers"][0]
        self.assertEqual(lyr["id"], "layer_0")
        self.assertEqual(lyr["page_name"], "Pag 1")
        self.assertEqual(lyr["layer_path"], "Pag 1 / $100")
        self.assertEqual(lyr["replacements"],
                         [{"start": 1, "end": 4, "old": "100", "new": "120"}])
        self.assertEqual(lyr["new_text"], "$120\r")
        self.assertTrue(job["actions"]["apply_edits"])
        self.assertTrue(job["actions"]["compile_backgrounds"])
        self.assertTrue(job["actions"]["save_editable_tiff"])
        self.assertTrue(job["actions"]["clean_legacy_groups"])
        self.assertEqual(job["font_map"]["Futura-Bold"]["postscript"], "Futura-75Bold")

    def test_no_blind_edits_when_all_blocked(self):
        insp = _synth_inspect()
        bp = {"template": {"id": 1}, "slots": [_synth_slot(1, "unmatched", None)]}
        plan = plan_updates(bp, {}, insp)
        self.assertEqual(plan["ready_updates"], [])
        with tempfile.TemporaryDirectory() as tmp:
            job = PE.build_edit_job(insp, bp, plan, tmp, tmp, installed_fonts=SYNTH_FONTS)
        self.assertEqual(job["layers"], [])


class TestManifest(unittest.TestCase):
    def test_manifest_from_existing_backgrounds(self):
        insp = _synth_inspect()
        insp["groups"] = [g for g in insp["groups"] if g["name"] != "Pag 10"]
        bp = _synth_blueprint()
        with tempfile.TemporaryDirectory() as tmp:
            for slug in ("pag1", "pag2"):
                with open(os.path.join(tmp, slug + "_bg_cmyk.tif"), "wb") as f:
                    f.write(b"dummy")
            manifest = TC.build_manifest_from_existing_backgrounds(insp, bp, tmp)
            path = TC.write_manifest(manifest, tmp)
            self.assertTrue(os.path.exists(path))
            with open(path, encoding="utf-8") as f:
                loaded = json.load(f)
        self.assertEqual(loaded["manifest_version"], 1)
        self.assertEqual([p["name"] for p in loaded["pages"]], ["Pag 1", "Pag 2"])
        p1 = loaded["pages"][0]
        self.assertTrue(p1["background_exists"])
        self.assertEqual(p1["background"], "pag1_bg_cmyk.tif")
        self.assertEqual(p1["background_info"]["dpi"], 300.0)  # fallback al fuente
        self.assertEqual(p1["background_info"]["color_mode"], "CMYK")
        pl = p1["price_layers"][0]
        self.assertEqual(pl["layer_path"], "Pag 1 / $100")
        self.assertEqual(pl["bbox"]["top"], 10)
        self.assertEqual(pl["transform"][0], 1)
        self.assertEqual(pl["style_runs"][0]["font_name"], "Futura-Bold")
        self.assertEqual(len(pl["slots"]), 3)  # todos los slots de la capa (transparencia)
        self.assertEqual(pl["slots"][0]["original_amount"], "100")
        self.assertEqual(loaded["dpi"], 300.0)
        self.assertEqual(loaded["icc_profile_name"], "Japan Web Coated (Ad)")


@unittest.skipUnless(os.path.exists(REPORT),
                     "falta la corrida E2E (python -m autocarta.exporter.photoshop_exporter)")
@pytest.mark.slow
class TestPhase3IntegrationArtifacts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(REPORT, encoding="utf-8") as f:
            cls.report = json.load(f)
        cls.source_inspect = inspect_file(SOURCE)
        cls.blueprint = PE.load_blueprint_readonly(DB, 2)
        cls.prices = PE.load_db_prices(DB, 1)
        cls.plan = plan_updates(cls.blueprint, cls.prices, cls.source_inspect)
        cls.font_map = PB.build_font_map(["Futura-Bold", "Futura-Medium", "Futura",
                                          "MyriadPro-Regular"])
        cls.verification = PE.verify_editable(EDITABLE, cls.source_inspect, cls.blueprint,
                                              cls.plan, cls.prices, font_map=cls.font_map)

    def test_a_five_backgrounds_cmyk_300_icc_flat(self):
        for slug in SLUGS:
            path = os.path.join(COMPILED, slug + "_bg_cmyk.tif")
            self.assertTrue(os.path.exists(path), path)
            info = inspect_file(path)
            self.assertEqual(info["errors"], [], path)
            self.assertEqual(info["color_mode"], "CMYK", path)
            self.assertEqual(info["dpi"], 300.0, path)
            self.assertEqual(info["icc_profile_name"], "Japan Web Coated (Ad)", path)
            self.assertGreater(info["icc_profile_bytes"], 0, path)
            self.assertEqual(info["layer_count"], 0, path)  # acoplado
        self.assertEqual(len(self.report["compiled_pages"]), 5)

    def test_b_manifest_valid_and_self_sufficient(self):
        path = os.path.join(COMPILED, "manifest.json")
        self.assertTrue(os.path.exists(path))
        with open(path, encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual([p["name"] for p in manifest["pages"]], PAGES)
        total_slots = 0
        for page in manifest["pages"]:
            self.assertTrue(page["background_exists"], page["name"])
            self.assertTrue(os.path.exists(page["background_path"]))
            self.assertEqual(page["background_info"]["color_mode"], "CMYK")
            self.assertEqual(page["background_info"]["dpi"], 300.0)
            self.assertGreater(len(page["price_layers"]), 0, page["name"])
            for pl in page["price_layers"]:
                self.assertIsNotNone(pl["bbox"])
                self.assertIsNotNone(pl["transform"])
                self.assertIsNotNone(pl["style_runs"])
                self.assertIsNotNone(pl["paragraph_runs"])
                self.assertIn("slots", pl)
                total_slots += len(pl["slots"])
        self.assertEqual(total_slots, 27)
        self.assertEqual(manifest["color_mode"], "CMYK")
        self.assertEqual(manifest["dpi"], 300.0)
        self.assertIn("Futura-Bold", manifest["font_map"])

    def test_c_five_review_jpgs_including_hidden_pages(self):
        for slug in SLUGS:
            path = os.path.join(PSOUT, "jpg", slug + "_review.jpg")
            self.assertTrue(os.path.exists(path), path)
            self.assertGreater(os.path.getsize(path), 10000, path)
            with open(path, "rb") as f:
                self.assertEqual(f.read(3), b"\xff\xd8\xff", path)

    @pytest.mark.slow
    def test_d_editable_26_of_26_prices_2027(self):
        self.assertTrue(os.path.exists(EDITABLE))
        prices = self.verification["prices"]
        self.assertEqual(prices["bound"], 26)
        self.assertEqual(prices["verified"], 26)
        self.assertEqual(prices["changed"], 23)
        self.assertEqual(prices["unchanged"], 3)
        self.assertTrue(self.verification["ok"], self.verification["problems"])
        self.assertEqual(self.verification["problems"], [])

    @pytest.mark.slow
    def test_e_editable_zero_myriad_fallback_futura75_preserved(self):
        fonts = self.verification["fonts"]
        self.assertEqual(fonts["myriad_fallbacks"], [])
        self.assertEqual(fonts["violations"], [])
        self.assertGreater(fonts["futura_75_bold_runs"], 0)
        self.assertEqual(len(fonts["edited_layers_checked"]), 6)
        for lyr in fonts["edited_layers_checked"]:
            self.assertTrue(lyr["text_ok"], lyr["layer_path"])
            self.assertEqual(lyr["runs_before"], lyr["runs_after"], lyr["layer_path"])
        resolutions = self.report.get("font_resolutions") or []
        self.assertTrue(any(r["from"] == "Futura-Bold" and r["to"] == "Futura-75Bold"
                            for r in resolutions))

    def test_f_editable_integrity_cmyk_300_icc(self):
        integ = self.verification["integrity"]
        self.assertEqual(integ["color_mode"], "CMYK")
        self.assertEqual(integ["dpi"], 300.0)
        self.assertEqual(integ["icc_profile_name"], "Japan Web Coated (Ad)")
        self.assertGreater(integ["icc_profile_bytes"], 0)
        self.assertEqual(integ["width"], self.source_inspect["width"])
        self.assertEqual(integ["height"], self.source_inspect["height"])

    def test_g_editable_clean_and_page_visible(self):
        info = inspect_file(EDITABLE)
        self.assertEqual(info["errors"], [])
        for g in info["groups"]:
            self.assertFalse(TC.is_legacy_name(g["name"]), g["path"])
        tops = [g for g in info["groups"] if " / " not in g["path"] and g["name"] in PAGES]
        self.assertEqual(len(tops), 5)
        self.assertTrue(any(g["visible"] for g in tops))

    def test_h_timing_under_90s_single_pass(self):
        stages = self.report["stages"]
        self.assertLess(stages["total_s"], 90.0)
        self.assertEqual(len(self.report["edited_layers"]), 6)
        runner = self.report["runner"]
        self.assertEqual(runner["status"], "ok")
        self.assertTrue(runner["clean_exit"])
        self.assertEqual(runner["remaining_photoshop_pids"], [])

    def test_i_no_photoshop_left_running(self):
        self.assertEqual(ps_pids(), [])

    def test_j_transparency_blocked_unconfirmed(self):
        self.assertEqual(self.report["blocked"], [])
        self.assertEqual(len(self.report["unconfirmed"]), 1)
        self.assertEqual(self.report["unconfirmed"][0]["slot_id"], 61)
        self.assertEqual(self.report["job_layers"], 6)
        self.assertTrue(self.report["ok"])

    def test_k_baseline_integrity_9_of_9(self):
        with open(BASELINE, encoding="utf-8") as f:
            snapshot = json.load(f)
        self.assertEqual(len(snapshot), 9)
        for path, meta in snapshot.items():
            st = os.stat(path)
            self.assertEqual(st.st_size, meta["size"], path)
            self.assertEqual(st.st_mtime_ns, meta["mtime_ns"], path)


class TestResolveLayerAfterLegacyCleanup(unittest.TestCase):
    """Regresion Fase 5C: clean_legacy_groups recorre los indices y PS renombra
    las capas de texto editadas; rutas duplicadas ("$125" x2) por orden."""

    def _mk_layer(self, index, path, text, font="Futura-Bold"):
        n = len(text)
        return {
            "index": index, "name": path.rsplit(" / ", 1)[-1], "path": path,
            "visible": True, "effective_visible": True,
            "bbox": {"top": 10, "left": 20, "bottom": 30, "right": 90},
            "text": {"text": text, "transform": [1, 0, 0, 1, 20, 10],
                     "engine": {"text": text,
                                "style_runs": [{"index": 0, "start": 0, "end": n,
                                                "font_name": font, "font_size": 12}],
                                "paragraph_runs": [{"index": 0, "start": 0, "end": n}],
                                "font_set": [{"Name": font}]}},
            "effects": None, "effects_legacy": None, "ancestor_group_effects": [],
        }

    def _fixture(self):
        multi = "$58\r$59\r"
        layers = [self._mk_layer(0, "Pag 1 / Viejo / $10", "$10\r"),
                  self._mk_layer(1, "Pag 1 / G / $58 $59", multi),
                  self._mk_layer(2, "Pag 1 / $125", "$125\r"),
                  self._mk_layer(3, "Pag 1 / $125", "$125\r")]
        insp = {"file": "C:/fake/carta.tif", "width": 100, "height": 100,
                "dpi": 300.0, "color_mode": "CMYK",
                "icc_profile_name": "Japan Web Coated (Ad)", "icc_profile_bytes": 500,
                "fonts_used": {"Futura-Bold": 4}, "errors": [],
                "groups": [{"name": "Pag 1", "path": "Pag 1", "visible": True},
                           {"name": "Viejo", "path": "Pag 1 / Viejo", "visible": False},
                           {"name": "G", "path": "Pag 1 / G", "visible": True}],
                "layers": layers, "text_layers": layers}
        sha_multi = hashlib.sha256(multi.encode("utf-8")).hexdigest()
        s1 = _synth_slot(1, "auto_matched", 7, amount="58", path="Pag 1 / G / $58 $59",
                         layer_index=1, token_start=0, token_end=3,
                         amount_start=1, amount_end=3)
        s2 = _synth_slot(2, "auto_matched", 8, amount="59", path="Pag 1 / G / $58 $59",
                         layer_index=1, token_start=4, token_end=7,
                         amount_start=5, amount_end=7)
        for s, ctx, line in ((s1, "$58", 0), (s2, "$59", 1)):
            s["layer_text_sha256"] = sha_multi
            s["layer_name"] = "$58 $59"
            s["expected_line_context"] = ctx
            s["line_index"] = line
        s3 = _synth_slot(3, "auto_matched", 9, amount="125", path="Pag 1 / $125",
                         layer_index=2)
        s4 = _synth_slot(4, "auto_matched", 10, amount="125", path="Pag 1 / $125",
                         layer_index=3)
        bp = {"template": {"id": 99, "name": "carta.tif", "file_path": insp["file"],
                           "variant_id": 1, "metadata_json": {}},
              "slots": [s1, s2, s3, s4]}
        prices = {(7, "default"): Decimal("64"), (8, "default"): Decimal("65"),
                  (9, "default"): Decimal("125"), (10, "default"): Decimal("125")}
        saved_layers = [self._mk_layer(0, "Pag 1 / G / $64 $65", "$64\r$65\r",
                                       font="Futura-75Bold"),
                        self._mk_layer(1, "Pag 1 / $125", "$125\r"),
                        self._mk_layer(2, "Pag 1 / $125", "$125\r")]
        saved = dict(insp, layers=saved_layers, text_layers=saved_layers,
                     groups=[g for g in insp["groups"] if g["name"] != "Viejo"])
        return insp, bp, prices, saved

    def test_resolve_renamed_shifted_and_duplicate_paths(self):
        insp, _bp, _prices, saved = self._fixture()
        src = insp["layers"]
        hit = PE._resolve_layer(saved["layers"], "Pag 1 / G / $58 $59",
                                layer_index=1, expected_text="$64\r$65\r",
                                source_layers=src)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["index"], 0)  # indice recorrido, resuelto por padre+texto
        dup2 = PE._resolve_layer(saved["layers"], "Pag 1 / $125", layer_index=2,
                                 expected_text="$125\r", source_layers=src)
        dup3 = PE._resolve_layer(saved["layers"], "Pag 1 / $125", layer_index=3,
                                 expected_text="$125\r", source_layers=src)
        self.assertEqual(dup2["index"], 1)
        self.assertEqual(dup3["index"], 2)
        self.assertIsNone(PE._resolve_layer(saved["layers"], "Pag 1 / Viejo / $10",
                                            layer_index=0, expected_text="$10\r",
                                            source_layers=src))
        self.assertIsNone(PE._resolve_layer(saved["layers"], "Pag 1 / G / $58 $59",
                                            layer_index=1, expected_text="$99\r",
                                            source_layers=src))

    def test_verify_editable_full_pass_with_legacy_cleanup(self):
        insp, bp, prices, saved = self._fixture()
        plan = plan_updates(bp, prices, insp)
        self.assertEqual(len(plan["ready_updates"]), 1)
        self.assertEqual(plan["ready_updates"][0]["new_text"], "$64\r$65\r")
        with mock.patch.object(PE, "inspect_file", return_value=saved):
            ver = PE.verify_editable("C:/fake/editable.tif", insp, bp, plan, prices,
                                     font_map={"Futura-Bold": {"postscript": "Futura-75Bold"}})
        self.assertTrue(ver["ok"], ver["problems"])
        self.assertEqual(ver["problems"], [])
        self.assertEqual(ver["prices"]["bound"], 4)
        self.assertEqual(ver["prices"]["verified"], 4)
        self.assertEqual(ver["prices"]["changed"], 2)
        self.assertEqual(ver["fonts"]["myriad_fallbacks"], [])
        self.assertEqual(ver["fonts"]["violations"], [])
        self.assertEqual(len(ver["renamed_layers"]), 1)
        self.assertEqual(ver["fonts"]["edited_layers_checked"][0]["saved_path"],
                         "Pag 1 / G / $64 $65")

    def test_verify_tolerates_ps_whitespace_resegmentation(self):
        """PS re-segmenta un run en varios con estilo identico al editar (caso
        real comidas_6_10: 17->19 runs). El formato no cambia: debe verificar OK."""
        insp, bp, prices, saved = self._fixture()
        plan = plan_updates(bp, prices, insp)
        lyr = saved["layers"][0]
        txt = lyr["text"]["text"]
        lyr["text"]["engine"]["style_runs"] = [
            {"index": i, "start": i, "end": i + 1, "substring": txt[i],
             "font_name": "Futura-75Bold", "font_size": 12}
            for i in range(len(txt))]
        with mock.patch.object(PE, "inspect_file", return_value=saved):
            ver = PE.verify_editable("C:/fake/editable.tif", insp, bp, plan, prices,
                                     font_map={"Futura-Bold": {"postscript": "Futura-75Bold"}})
        self.assertTrue(ver["ok"], ver["problems"])
        self.assertEqual(ver["problems"], [])
        checked = ver["fonts"]["edited_layers_checked"][0]
        self.assertEqual(checked["runs_before"], 1)
        self.assertEqual(checked["runs_after"], len(txt))
        self.assertEqual(ver["fonts"]["myriad_fallbacks"], [])

    def test_resolve_path_reused_by_renamed_neighbor(self):
        """PS renombra "$173"->$159 y "$159"->$142: la ruta "$159" queda ocupada
        por la capa vecina. Slot de "$159"->$142 debe resolver por texto, no por
        la ruta exacta (caso real desayunos_5_7 slot 176)."""
        src = [self._mk_layer(74, "Pag 7 / $173", "$173\r"),
               self._mk_layer(75, "Pag 7 / $159", "$159\r")]
        saved = [self._mk_layer(74, "Pag 7 / $159", "$159\r", font="Futura-75Bold"),
                 self._mk_layer(75, "Pag 7 / $142", "$142\r", font="Futura-75Bold")]
        hit75 = PE._resolve_layer(saved, "Pag 7 / $159", layer_index=75,
                                  expected_text="$142\r", source_layers=src)
        self.assertIsNotNone(hit75)
        self.assertEqual(hit75["index"], 75)
        hit74 = PE._resolve_layer(saved, "Pag 7 / $173", layer_index=74,
                                  expected_text="$159\r", source_layers=src)
        self.assertIsNotNone(hit74)
        self.assertEqual(hit74["index"], 74)


    def test_specs_and_manifest_one_entry_per_physical_duplicate_layer(self):
        insp, bp, _prices, _saved = self._fixture()
        specs = TC.price_layer_specs(insp, bp, "Pag 1")
        self.assertEqual([s["layer_index"] for s in specs], [1, 2, 3])
        self.assertEqual(sum(1 for s in specs if s["layer_path"] == "Pag 1 / $125"), 2)
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "pag1_bg_cmyk.tif"), "wb") as f:
                f.write(b"dummy")
            manifest = TC.build_manifest_from_existing_backgrounds(insp, bp, tmp)
        pls = manifest["pages"][0]["price_layers"]
        self.assertEqual(len(pls), 3)
        dups = [pl for pl in pls if pl["layer_path"] == "Pag 1 / $125"]
        self.assertEqual([pl["layer_index"] for pl in dups], [2, 3])
        self.assertEqual([pl["slots"][0]["product_id"] for pl in dups], [9, 10])
        self.assertTrue(all(len(pl["slots"]) == 1 for pl in dups))


if __name__ == "__main__":
    unittest.main(verbosity=2)
