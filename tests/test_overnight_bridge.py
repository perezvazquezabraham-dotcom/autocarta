"""Pruebas de la ola 2 del puente: rename undoable, redo, ediciones atomicas
masivas, relleno hacia abajo, vista previa en vivo de formulas y guardas de
exportacion por rango de paginas.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge

COMPILED_DIR = os.path.join(ROOT, "out", "phaseA_verify", "desayunos_5_7_puebla",
                            "compiled")


class TestOvernightBridge(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autocarta_overnight_", dir=ROOT)
        self.ws = os.path.join(self._tmp.name, "ws")
        os.makedirs(os.path.join(self.ws, "data"))
        self.db = os.path.join(self.ws, "data", "autocarta.sqlite")
        repo = CatalogRepository(self.db)
        try:
            self._seed(repo)
        finally:
            repo.close()
        self.bridge = AutoCartaBridge(
            workspace_dir=self.ws, db_path=self.db, compiled_root=COMPILED_DIR,
            exports_root=os.path.join(self.ws, "exports"))

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def _seed(repo):
        brand_id = repo.ensure_brand("MVC", "Grupo Cafe Plaza")
        variant_id = repo.ensure_variant(brand_id, "Puebla", "Puebla")
        for index in range(12):
            product, _created = repo.get_or_create_product(
                brand_id, "desayunos", "", "enchilada %d" % index,
                "Enchilada %d" % index)
            price = 100 + index * 10
            repo.insert_price(product["id"], variant_id, "default", active=1,
                              current_price=str(price), final_price=str(price))
        repo.conn.execute(
            "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,"
            "metadata_json,created_at) VALUES(7,?,?,'desayunos',?,?,?)",
            (brand_id, variant_id, "Carta Desayunos 2027 (5-7)-MVC.tif", "{}",
             "2026-01-01T00:00:00+00:00"))
        repo.conn.commit()

    def _rows(self):
        result = self.bridge.list_sheet_rows("MVC", "Puebla", menu="desayunos")
        self.assertTrue(result["ok"], result.get("error"))
        return result["rows"]

    def _price_by_id(self, price_id):
        rows = self._rows()
        return next(r for r in rows if r["product_price_id"] == price_id)

    def test_rename_undo_redo(self):
        row = self._rows()[0]
        product_id, old_name = row["product_id"], row["display_name"]
        renamed = self.bridge.rename_product(product_id, old_name + " CORREGIDO")
        self.assertTrue(renamed["ok"], renamed.get("error"))
        self.assertTrue(renamed["batch_id"])
        self.assertEqual(renamed["old_name"], old_name)
        self.assertEqual(renamed["new_name"], old_name + " CORREGIDO")
        self.assertEqual(self._price_by_id(row["product_price_id"])["display_name"],
                         old_name + " CORREGIDO")

        undone = self.bridge.undo_last_batch()
        self.assertTrue(undone["ok"], undone.get("error"))
        self.assertEqual(undone["rolled_back"], renamed["batch_id"])
        self.assertEqual(undone["kind"], "rename")
        self.assertEqual(undone["restored_name"], old_name)
        self.assertEqual(self._price_by_id(row["product_price_id"])["display_name"],
                         old_name)

        redone = self.bridge.redo_last_batch()
        self.assertTrue(redone["ok"], redone.get("error"))
        self.assertEqual(redone["redone"], renamed["batch_id"])
        self.assertEqual(redone["kind"], "rename")
        self.assertEqual(redone["new_name"], old_name + " CORREGIDO")
        self.assertEqual(self._price_by_id(row["product_price_id"])["display_name"],
                         old_name + " CORREGIDO")

    def test_bulk_edit_single_batch_undo_redo(self):
        rows = self._rows()[:10]
        ids = [r["product_price_id"] for r in rows]
        before = {r["product_price_id"]: r["active_price"] for r in rows}
        result = self.bridge.bulk_edit_cells(ids, "+10%")
        self.assertTrue(result["ok"], result.get("error"))
        self.assertIsNotNone(result["batch_id"])
        self.assertEqual(result["applied"], 10)
        self.assertEqual(result["changed"], 10)
        self.assertEqual(len(result["items"]), 10)
        for price_id in ids:
            self.assertNotEqual(self._price_by_id(price_id)["active_price"],
                                before[price_id])

        undone = self.bridge.undo_last_batch()
        self.assertTrue(undone["ok"], undone.get("error"))
        self.assertEqual(undone["rolled_back"], result["batch_id"])
        for price_id in ids:
            self.assertEqual(self._price_by_id(price_id)["active_price"],
                             before[price_id])

        redone = self.bridge.redo_last_batch()
        self.assertTrue(redone["ok"], redone.get("error"))
        self.assertEqual(redone["redone"], result["batch_id"])
        self.assertEqual(redone["kind"], "prices")
        self.assertEqual(redone["count"], 10)
        for price_id in ids:
            self.assertNotEqual(self._price_by_id(price_id)["active_price"],
                                before[price_id])

    def test_bulk_edit_round_existing_price(self):
        rows = self._rows()[:3]
        ids = [r["product_price_id"] for r in rows]
        result = self.bridge.bulk_edit_cells(ids, None, rule="psychological_mvc")
        self.assertTrue(result["ok"], result.get("error"))
        for item in result["items"]:
            value = float(item["new_price"])
            self.assertEqual(int(value) % 10, 9)

    def test_fill_down_shifts_relative_references(self):
        rows = self._rows()[:4]
        ids = [r["product_price_id"] for r in rows]
        bases = [float(r["base_price"]) for r in rows]
        result = self.bridge.fill_down_cells("=B1*1.10", ids)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertIsNotNone(result["batch_id"])
        self.assertEqual(len(result["items"]), 4)
        for item in result["items"]:
            self.assertEqual(float(item["new_price"]),
                             round(float(item["old_price"]) * 1.10, 4))
        formulas = [item["formula"] for item in result["items"]]
        self.assertEqual(formulas, ["=B1*1.10", "=B2*1.10", "=B3*1.10", "=B4*1.10"])
        self.assertEqual(len(bases), 4)

        undone = self.bridge.undo_last_batch()
        self.assertTrue(undone["ok"], undone.get("error"))
        self.assertEqual(undone["rolled_back"], result["batch_id"])

    def test_preview_formula_live(self):
        cases = [
            ("+12%", "112"),
            ("-5", "95"),
            ("=B1*1.10", "110"),
            ("=SUMA(100, 50)", "150"),
        ]
        for expr, expected in cases:
            result = self.bridge.preview_formula_live(expr, "100")
            self.assertTrue(result["ok"], (expr, result.get("error")))
            self.assertEqual(float(result["value"]), float(expected))
        negative = self.bridge.preview_formula_live("=-5", "100")
        self.assertFalse(negative["ok"])
        self.assertTrue(negative["error"])
        broken = self.bridge.preview_formula_live("=B1*", "100")
        self.assertFalse(broken["ok"])
        self.assertTrue(broken["error"])

    def test_preview_paste_backward_compatible(self):
        preview = self.bridge.preview_paste(
            "199\n188", "MVC", "Puebla", menu="desayunos", start_row=0)
        self.assertTrue(preview["ok"], preview.get("error"))
        self.assertEqual(preview["valid_count"], 2)
        self.assertEqual(preview["count"], 2)
        self.assertIn("matches", preview)
        self.assertIn("errors", preview)

    def test_preview_paste_multi_column_matches_by_name(self):
        rows = self._rows()
        first, second = rows[0], rows[5]
        preview = self.bridge.preview_paste(
            "%s\t%s\n%s\t%s" % (second["display_name"], "250",
                                first["display_name"], "260"),
            "MVC", "Puebla", menu="desayunos", start_row=0)
        self.assertTrue(preview["ok"], preview.get("error"))
        by_id = {m["product_price_id"]: m for m in preview["matches"]
                 if m.get("valid")}
        self.assertEqual(by_id[first["product_price_id"]]["new_price"], "260")
        self.assertEqual(by_id[second["product_price_id"]]["new_price"], "250")

    def test_export_formats_non_matching_page_slugs(self):
        result = self.bridge.export_formats(
            [7], "Puebla",
            formats={"jpg": True, "pdf_cmyk": False, "page_slugs": ["pag_inexistente"]})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"],
                         "Ninguna página coincide con el rango seleccionado")
        self.assertFalse(os.path.exists(os.path.join(self.ws, "exports")) and any(
            name.endswith(".tmp") for name in os.listdir(os.path.join(self.ws, "exports"))))

    def test_export_formats_custom_output_dir_and_auto_open(self):
        from unittest import mock

        custom_dest = os.path.join(self.ws, "mi_carpeta_destino")
        os.makedirs(custom_dest, exist_ok=True)
        opened = []
        with mock.patch.object(
            self.bridge, "_open_dir_in_os",
            side_effect=lambda p: (opened.append(p) or True),
        ):
            result = self.bridge.export_formats(
                [7], "Puebla",
                formats={
                    "jpg": True,
                    "pdf_cmyk": False,
                    "page_slugs": ["pag_5"],
                    "output_dir": custom_dest,
                    "open_folder": True,
                },
            )
        self.assertTrue(result["ok"], result.get("error"))
        self.assertTrue(result["opened_folder"])
        self.assertTrue(os.path.abspath(result["out_dir"]).startswith(os.path.abspath(custom_dest)))
        self.assertEqual(opened, [result["out_dir"]])

    def test_export_formats_rejects_masters_folder_as_output_dir(self):
        import json
        fake_masters = os.path.join(self.ws, "maestros_protegidos")
        os.makedirs(fake_masters, exist_ok=True)
        with open(os.path.join(self.ws, "config.json"), "w", encoding="utf-8") as fh:
            json.dump({"masters_root": fake_masters}, fh)
        sub = os.path.join(fake_masters, "sub")
        os.makedirs(sub, exist_ok=True)
        result = self.bridge.export_formats(
            [7], "Puebla",
            formats={"jpg": True, "pdf_cmyk": False, "output_dir": sub},
        )
        self.assertFalse(result["ok"], result)
        self.assertTrue(result.get("blocked"), result)
        self.assertEqual(result["files"], [])
        self.assertIn("maestro", result["error"].lower())
        self.assertIn("bloquead", result["error"].lower())
        self.assertEqual(os.listdir(sub), [])
        self.assertEqual(os.listdir(fake_masters), ["sub"])

    def test_open_folder_missing_returns_false(self):
        res = self.bridge.open_folder(os.path.join(self.ws, "no_existe_12345"))
        self.assertFalse(res["ok"])


if __name__ == "__main__":
    unittest.main()
