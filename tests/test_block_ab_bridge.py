"""Pruebas de Bloques A y B en WebViewBridge:
- Persistencia de ui_state en config.json local (sin contaminar SQLite).
- Resumen de Preflight previo a exportar (`get_export_preflight`).
- Creación / clonado de sucursales, canales y temporadas con ajuste % (`create_variant_from_existing`).
- Menús dinámicos por marca (`menus_by_brand`) y metadatos de plantilla en `get_bootstrap`.
- Selector multi-archivo (`pick_design_files`) y carpeta inicial recordada (`pick_folder`).
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from autocarta.webview_bridge import AutoCartaBridge

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DB = os.path.join(REPO, "out", "phase2", "mvc_bound.sqlite")
SRC_COMPILED = os.path.join(REPO, "out", "phase5", "compiled_all")


@unittest.skipUnless(
    os.path.isfile(SRC_DB) and os.path.isdir(SRC_COMPILED),
    "faltan mvc_bound.sqlite o compiled_all",
)
class TestBlockABBridge(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autocarta_blockab_")
        self.ws = self._tmp.name
        data_dir = os.path.join(self.ws, "data")
        os.makedirs(data_dir, exist_ok=True)
        self.db_path = os.path.join(data_dir, "autocarta.sqlite")
        src = sqlite3.connect(f"file:{SRC_DB.replace(os.sep, '/')}?mode=ro", uri=True)
        dst = sqlite3.connect(self.db_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        self.bridge = AutoCartaBridge(
            workspace_dir=self.ws,
            db_path=self.db_path,
            compiled_root=SRC_COMPILED,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_ui_state_roundtrip_in_local_config_json(self):
        res = self.bridge.save_ui_state({
            "brand_code": "MVC",
            "category_code": "Teziutlán",
            "menu": "comidas",
            "page_slug": "pag6",
            "icc_profile": "Coated FOGRA39",
            "view": "sheet",
            "ignored_unknown_key": "should_not_be_saved",
        })
        self.assertTrue(res["ok"])
        self.assertEqual(res["ui_state"]["menu"], "comidas")
        self.assertNotIn("ignored_unknown_key", res["ui_state"])

        boot = self.bridge.get_bootstrap()
        self.assertTrue(boot["ok"])
        self.assertEqual(boot["ui_state"]["category_code"], "Teziutlán")
        self.assertEqual(boot["ui_state"]["page_slug"], "pag6")
        self.assertIn("1", boot["menus_by_brand"])
        self.assertEqual(boot["menus_by_brand"]["1"][:3], ["desayunos", "comidas", "bebidas"])
        # Plantillas exponen language/currency/structure
        self.assertEqual(boot["templates"][0]["currency"], "MXN")
        self.assertEqual(boot["templates"][0]["language"], "es")

    def test_get_export_preflight_reports_pages_changes_and_unlinked(self):
        pf = self.bridge.get_export_preflight([5, 7], "Puebla", icc_profile="Coated FOGRA39")
        self.assertTrue(pf["ok"], pf.get("error"))
        self.assertEqual(pf["templates_count"], 2)
        self.assertEqual(pf["compiled_templates"], 2)
        self.assertEqual(pf["pages_count"], 7)  # 4 (desayunos 1-4) + 3 (desayunos 5-7)
        self.assertEqual(pf["dpi"], 300)
        self.assertEqual(pf["color_mode"], "CMYK")
        self.assertGreater(pf["total_products"], 20)
        self.assertGreaterEqual(pf["changed_prices_count"], 0)

        # Con filtro de página específica
        pf_one = self.bridge.get_export_preflight([7], "Puebla", page_slugs=["pag_5"])
        self.assertTrue(pf_one["ok"])
        self.assertEqual(pf_one["pages_count"], 1)

    def test_create_variant_from_existing_clones_and_adjusts_pct(self):
        created = self.bridge.create_variant_from_existing(
            "MVC", "Uber Eats", source_category_code="Puebla",
            pct_adjust=25.0, rounding_rule="integer",
        )
        self.assertTrue(created["ok"], created.get("error"))
        self.assertGreater(created["cloned_prices"], 100)
        self.assertEqual(created["variant"]["code"], "Uber Eats")

        # Verificar que un precio real se clonó con +25% redondeado a entero
        puebla_rows = self.bridge.list_sheet_rows("MVC", "Puebla", menu="desayunos")["rows"]
        uber_rows = self.bridge.list_sheet_rows("MVC", "Uber Eats", menu="desayunos")["rows"]
        self.assertEqual(len(puebla_rows), len(uber_rows))
        by_pid_p = {r["product_id"]: float(r["active_price"]) for r in puebla_rows if r["active_price"]}
        by_pid_u = {r["product_id"]: float(r["active_price"]) for r in uber_rows if r["active_price"]}
        sample_pid = next(iter(by_pid_p))
        self.assertAlmostEqual(by_pid_u[sample_pid], round(by_pid_p[sample_pid] * 1.25), delta=1.0)

        # Duplicado debe rechazarse limpiamente
        dup = self.bridge.create_variant_from_existing("MVC", "uber eats")
        self.assertFalse(dup["ok"])

    def test_pick_folder_remembers_last_export_dir_and_pick_design_files_multiple(self):
        last_dir = os.path.join(self.ws, "mis_exports_previos")
        os.makedirs(last_dir, exist_ok=True)
        self.bridge.save_ui_state({"last_export_dir": last_dir})

        fake_win = mock.MagicMock()
        fake_win.create_file_dialog.side_effect = [
            (last_dir,),
            ("a.psb", "b.psd", "c.tif"),
        ]
        self.bridge._attach_window(fake_win)
        fake_webview = SimpleNamespace(FOLDER_DIALOG=20, OPEN_DIALOG=10)
        with mock.patch.dict("sys.modules", {"webview": fake_webview}):
            res_dir = self.bridge.pick_folder()
            res_files = self.bridge.pick_design_files()

        self.assertTrue(res_dir["ok"])
        self.assertEqual(res_dir["path"], last_dir)
        # Verificamos que pasó directory=last_dir al selector de carpetas
        self.assertEqual(fake_win.create_file_dialog.call_args_list[0].kwargs.get("directory"), last_dir)

        self.assertTrue(res_files["ok"])
        self.assertEqual(res_files["paths"], ["a.psb", "b.psd", "c.tif"])
        self.assertTrue(fake_win.create_file_dialog.call_args_list[1].kwargs.get("allow_multiple"))

    def test_parallel_background_analysis_and_batch_commit_with_es_en_and_channels(self):
        import time
        from PIL import Image
        from autocarta import onboarding

        # Crea dos archivos TIFF dummy rápidos y simula su inspección ES + EN
        f_es = os.path.join(self.ws, "Carta_Desayunos_ES.tif")
        f_en = os.path.join(self.ws, "Breakfast_Menu_EN.tif")
        Image.new("CMYK", (400, 560), (0, 0, 0, 0)).save(f_es, format="TIFF")
        Image.new("CMYK", (400, 560), (0, 0, 0, 0)).save(f_en, format="TIFF")

        def _fake_inspect(path):
            is_en = "English" in path or "_EN" in path
            dish1 = "Red Chilaquiles" if is_en else "Chilaquiles Rojos"
            dish2 = "Club Sandwich" if is_en else "Sandwich Club"
            return {
                "file": path, "format": "TIFF", "width": 400, "height": 560,
                "dpi": 300.0, "color_mode": "CMYK", "errors": [], "warnings": [],
                "artboards": [],
                "groups": [{"name": "Pag 1", "path": "Pag 1", "visible": True}],
                "layers": [
                    {
                        "index": 1, "name": dish1, "path": f"Pag 1 / {dish1}",
                        "visible": True, "effective_visible": True,
                        "bbox": {"top": 40, "left": 20, "bottom": 80, "right": 260},
                        "text": {"text": f"{dish1} $145", "engine": {"style_runs": [], "paragraph_runs": [], "font_set": []}},
                    },
                    {
                        "index": 2, "name": dish2, "path": f"Pag 1 / {dish2}",
                        "visible": True, "effective_visible": True,
                        "bbox": {"top": 100, "left": 20, "bottom": 140, "right": 260},
                        "text": {"text": f"{dish2} $160", "engine": {"style_runs": [], "paragraph_runs": [], "font_set": []}},
                    },
                ],
                "smart_objects": [],
            }

        # Usamos una BD limpia aislada para probar la marca nueva completa
        fresh_db = os.path.join(self.ws, "data", "fresh_batch.sqlite")
        fresh_comp = os.path.join(self.ws, "compiled_batch")
        os.makedirs(fresh_comp, exist_ok=True)
        b = AutoCartaBridge(workspace_dir=self.ws, db_path=fresh_db, compiled_root=fresh_comp)

        with mock.patch.object(onboarding, "inspect_file", side_effect=_fake_inspect):
            started = b.start_design_analysis([f_es, f_en])
            self.assertTrue(started["ok"], started.get("error"))
            job_id = started["job_id"]

            # Espera a que termine el hilo en background
            for _ in range(50):
                st = b.get_design_analysis(job_id)
                if st.get("status") == "done":
                    break
                time.sleep(0.05)
            self.assertEqual(st["status"], "done")
            self.assertEqual(st["items"][0]["suggested_language"], "es")
            self.assertEqual(st["items"][1]["suggested_language"], "en")

            committed = b.commit_design_import_batch(job_id, {
                "brand_name": "Pueblito Test",
                "primary_category": "Comedor",
                "extra_categories": [
                    {"name": "Uber Eats", "pct": 25, "rounding": "nearest"},
                ],
                "currency": "MXN",
                "files": [
                    {"file_path": f_es, "menu_type": "desayunos", "language": "es"},
                    {"file_path": f_en, "menu_type": "desayunos", "language": "en",
                     "share_prices_with_menu": "desayunos"},
                ],
            })
        self.assertTrue(committed["ok"], committed.get("error"))
        self.assertEqual(committed["templates_imported"], 2)

        boot = b.get_bootstrap()
        brand_id = str(boot["brands"][0]["id"])
        cat_names = [c["name"] for c in boot["categories_by_brand"][brand_id]]
        self.assertIn("Comedor", cat_names)
        self.assertIn("Uber Eats", cat_names)
        # Deben existir exactamente 2 productos (EN comparte precios con ES, 0 duplicados)
        rows_comedor = b.list_sheet_rows(committed["brand_code"], "Comedor", menu="desayunos")["rows"]
        rows_uber = b.list_sheet_rows(committed["brand_code"], "Uber Eats", menu="desayunos")["rows"]
        self.assertEqual(len(rows_comedor), 2)
        self.assertEqual(len(rows_uber), 2)


if __name__ == "__main__":
    unittest.main()
