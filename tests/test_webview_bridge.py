"""Pruebas del Live Preview Engine, branding y puente JS WebView2 (Fase C).

Cubre:
  * branding.load_branding: default Grupo Cafe Plaza + branding.json/logo custom
    (data URI PNG, sin HTTP).
  * preview_engine contra el manifest compilado real: JPEG data URI, tiempo de
    render, guias verticales/horizontales con coordenadas de pixel reales.
  * AutoCartaBridge headless sobre una copia temporal de mvc_bound.sqlite:
    bootstrap, hoja Puebla vs Teziutlan, edicion + undo, y export JPG + PDF CMYK
    (standalone, sin Photoshop).
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import sys
import tempfile
import unittest

import pytest

from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta import branding, preview_engine
from autocarta.exporter import post_validator
from autocarta.webview_bridge import AutoCartaBridge

MANIFEST = os.path.join(ROOT, "out", "phaseA_verify", "desayunos_5_7_puebla",
                        "compiled", "manifest.json")
COMPILED_DIR = os.path.dirname(MANIFEST)
ORIG_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")


class TestBranding(unittest.TestCase):
    def test_default_profile(self):
        with tempfile.TemporaryDirectory(prefix="autocarta_brand_") as ws:
            profile = branding.load_branding(ws)
        self.assertEqual(profile["client_name"], "Grupo Café Plaza")
        self.assertEqual(profile["app_name"], "AutoCarta")
        self.assertEqual(profile["colors"]["primary"], "#43695b")
        self.assertEqual(profile["colors"]["accent"], "#beaa71")
        self.assertIn("logo_data_uri", profile)

    def test_custom_json_and_logo(self):
        with tempfile.TemporaryDirectory(prefix="autocarta_brand_") as ws:
            bdir = os.path.join(ws, "branding")
            os.makedirs(bdir)
            with open(os.path.join(bdir, "branding.json"), "w", encoding="utf-8") as fh:
                json.dump({"client_name": "Taquería El Sol", "app_name": "CartaSol",
                           "colors": {"primary": "#112233"}}, fh)
            Image.new("RGBA", (8, 8), (255, 0, 0, 255)).save(
                os.path.join(bdir, "logo.png"))
            profile = branding.load_branding(ws)
        self.assertEqual(profile["client_name"], "Taquería El Sol")
        self.assertEqual(profile["app_name"], "CartaSol")
        self.assertEqual(profile["colors"]["primary"], "#112233")
        self.assertEqual(profile["colors"]["canvas"], "#ffffff")
        self.assertTrue(profile["logo_data_uri"].startswith("data:image/png;base64,"))
        raw = base64.b64decode(profile["logo_data_uri"].split(",", 1)[1])
        self.assertTrue(raw.startswith(b"\x89PNG"))


class TestPreviewEngine(unittest.TestCase):
    def test_render_page_preview(self):
        result = preview_engine.render_page_preview(
            MANIFEST, ORIG_DB, 1, "pag5", price_overrides={42: "199"})
        self.assertTrue(result["ok"], result.get("error"))
        uri = result["image_data_uri"]
        self.assertTrue(uri.startswith("data:image/jpeg;base64,"))
        raw = base64.b64decode(uri.split(",", 1)[1])
        self.assertTrue(raw.startswith(b"\xff\xd8"))
        self.assertGreater(result["width"], 0)
        self.assertLessEqual(result["height"], 1100)
        self.assertEqual(result["orig_width"], 2954)
        self.assertEqual(result["orig_height"], 4134)
        self.assertLess(result["render_ms"], 2000.0)
        self.assertGreaterEqual(result["changed_count"], 1)

    def test_get_page_guides_real_pixels(self):
        guides = preview_engine.get_page_guides(MANIFEST, "pag5")
        self.assertTrue(guides["ok"], guides.get("error"))
        self.assertEqual(guides["width"], 2954)
        self.assertGreater(guides["vertical_count"], 0)
        self.assertGreater(guides["horizontal_count"], 0)
        for guide in guides["vertical_guides"]:
            self.assertGreater(guide["x_px"], 1000)
            self.assertTrue(0.0 < guide["x_norm"] < 1.0)
            self.assertIn("X:", guide["label"])
        for guide in guides["horizontal_guides"]:
            self.assertIsNotNone(guide["product_id"])
            self.assertIsNotNone(guide["slot_key"])
            self.assertGreater(guide["baseline_px"], 0)
            self.assertLess(guide["baseline_px"], guides["height"])
            self.assertTrue(0.0 < guide["baseline_norm"] < 1.0)


class TestAutoCartaBridge(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autocarta_bridge_", dir=ROOT)
        self.ws = os.path.join(self._tmp.name, "ws")
        os.makedirs(os.path.join(self.ws, "data"))
        self.db = os.path.join(self.ws, "data", "autocarta.sqlite")
        src = sqlite3.connect("file:%s?mode=ro" % ORIG_DB.replace("\\", "/"), uri=True)
        dst = sqlite3.connect(self.db)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        self.bridge = AutoCartaBridge(
            workspace_dir=self.ws, db_path=self.db, compiled_root=COMPILED_DIR,
            exports_root=os.path.join(self.ws, "exports"))

    def tearDown(self):
        # v1.25.1: get_template_pages dispara el pre-render en segundo plano,
        # que abre su propia conexión a la BD; close() lo espera y cierra las
        # conexiones calientes antes de borrar el temporal (si no, Windows
        # bloquea autocarta.sqlite con WinError 32).
        try:
            self.bridge.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_bootstrap_and_compiled_templates(self):
        data = self.bridge.get_bootstrap()
        self.assertTrue(data["ok"], data.get("error"))
        self.assertEqual(data["branding"]["client_name"], "Grupo Café Plaza")
        self.assertIn("MVC", [b["code"] for b in data["brands"]])
        self.assertIn("Puebla", [c["code"] for c in data["categories"]])
        self.assertIn("desayunos", data["menus"])
        self.assertTrue(any(t["compiled"] for t in data["templates"]))
        pages = self.bridge.get_template_pages(7)
        self.assertTrue(pages["ok"], pages.get("error"))
        self.assertEqual(pages["count"], 3)

    def test_list_rows_comparison_and_edit_undo(self):
        result = self.bridge.list_sheet_rows(
            "MVC", "Puebla", menu="desayunos", compare_category_code="Teziutlán")
        self.assertTrue(result["ok"], result.get("error"))
        self.assertGreater(result["count"], 0)
        row = result["rows"][0]
        for key in ("row_index", "product_price_id", "product_id", "display_name",
                    "portion", "section", "page_name", "template_id", "base_price",
                    "active_price", "compare_price", "delta", "active"):
            self.assertIn(key, row)
        self.assertEqual(self.bridge.list_sheet_rows(
            "MVC", "Puebla", menu="desayunos",
            compare_category_code="Teziutlan")["compare_category_code"], "Teziutlán")

        old_price = row["active_price"]
        edited = self.bridge.edit_cell(row["product_price_id"], "199")
        self.assertTrue(edited["ok"], edited.get("error"))
        self.assertIsNotNone(edited["batch_id"])
        self.assertEqual(edited["new_price"], "199")
        self.assertEqual(edited["row"]["active_price"], "199")

        undone = self.bridge.undo_last_batch()
        self.assertTrue(undone["ok"], undone.get("error"))
        self.assertEqual(undone["rolled_back"], edited["batch_id"])
        after = self.bridge.list_sheet_rows("MVC", "Puebla", menu="desayunos")
        restored = next(r for r in after["rows"]
                        if r["product_price_id"] == row["product_price_id"])
        self.assertEqual(restored["active_price"], old_price)

    def test_paste_preview_backup_and_apply(self):
        preview = self.bridge.preview_paste(
            "199\n188", "MVC", "Puebla", menu="desayunos", start_row=0)
        self.assertTrue(preview["ok"], preview.get("error"))
        self.assertEqual(preview["valid_count"], 2)
        applied = self.bridge.apply_paste(preview["matches"])
        self.assertTrue(applied["ok"], applied.get("error"))
        self.assertEqual(applied["applied"], 2)
        self.assertTrue(os.path.isfile(applied["backup_path"]))
        self.assertTrue(self.bridge.undo_last_batch()["ok"])

    @pytest.mark.slow
    def test_export_formats_jpg_pdf_without_photoshop(self):
        result = self.bridge.export_formats(
            [7], "Puebla",
            formats={"jpg": True, "highlight_changes": False,
                     "pdf_cmyk": True, "tif_editable": False},
            icc_profile="Coated FOGRA39")
        self.assertTrue(result["ok"], result.get("errors"))
        self.assertTrue(result["qa_ok"], result.get("errors"))
        self.assertFalse(os.path.exists(result["out_dir"] + ".tmp"))
        self.assertTrue(os.path.isdir(result["out_dir"]))
        types = [f["type"] for f in result["files"]]
        self.assertEqual(types.count("review_jpg"), 3)
        self.assertEqual(types.count("print_pdf"), 1)
        pdf = next(f for f in result["files"] if f["type"] == "print_pdf")
        self.assertTrue(os.path.isfile(pdf["path"]))
        with open(pdf["path"], "rb") as fh:
            self.assertTrue(fh.read(8).startswith(b"%PDF"))
        qa = post_validator.validate_pdf_cmyk(
            pdf["path"], expected_pages=3, expected_dpi=300.0,
            expected_icc_contains="FOGRA39")
        self.assertTrue(qa["ok"], qa["errors"])
        self.assertEqual(qa["icc_objects"], 1)


if __name__ == "__main__":
    unittest.main()
