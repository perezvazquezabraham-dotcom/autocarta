"""Pruebas del backend Pro en WebViewBridge + PreviewEngine:
- Comparador Antes/Después (`render_preview(..., show_original=True)`) en < 25ms caliente.
- Instantáneas con nombre (`save_named_snapshot`, `list_named_snapshots`, `restore_named_snapshot`, `delete_named_snapshot`).
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from autocarta.webview_bridge import AutoCartaBridge

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SRC_DB = os.path.join(REPO, "out", "phase2", "mvc_bound.sqlite")
SRC_COMPILED = os.path.join(REPO, "out", "phase5", "compiled_all")


@unittest.skipUnless(
    os.path.isfile(SRC_DB) and os.path.isdir(SRC_COMPILED),
    "faltan mvc_bound.sqlite o compiled_all",
)
class TestProBridge(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(
            prefix="autocarta_pro_bridge_", ignore_cleanup_errors=True
        )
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

    def test_render_preview_show_original_differs_from_edited(self):
        edited = self.bridge.render_preview(5, "Puebla", "pag1", False, "Coated FOGRA39", False)
        original = self.bridge.render_preview(5, "Puebla", "pag1", False, "Coated FOGRA39", True)
        self.assertTrue(edited["ok"], edited.get("error"))
        self.assertTrue(original["ok"], original.get("error"))
        self.assertGreater(len(edited["image_data_uri"]), 1000)
        self.assertGreater(len(original["image_data_uri"]), 1000)
        # En Pag 1 hay precios 2027 distintos a los originales, así que el render debe diferir
        self.assertNotEqual(edited["image_data_uri"], original["image_data_uri"])
        self.assertEqual(original["changed_count"], 0)

    def test_named_snapshots_save_list_restore_and_delete(self):
        rows_before = self.bridge.list_sheet_rows("MVC", "Puebla", menu="desayunos")["rows"]
        target = next(r for r in rows_before if r["active_price"])
        ppid = target["product_price_id"]
        orig_price = target["active_price"]

        saved = self.bridge.save_named_snapshot("Tarifa Primavera 2027", "Antes de subir 20%")
        self.assertTrue(saved["ok"], saved.get("error"))
        snap_id = saved["snapshot"]["id"]

        listed = self.bridge.list_named_snapshots()
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["items"][0]["name"], "Tarifa Primavera 2027")

        # Editamos el precio
        upd = self.bridge.edit_cell(ppid, "999")
        self.assertTrue(upd["ok"], upd.get("error"))
        rows_mid = self.bridge.list_sheet_rows("MVC", "Puebla", menu="desayunos")["rows"]
        mid_val = next(r["active_price"] for r in rows_mid if r["product_price_id"] == ppid)
        self.assertEqual(mid_val, "999")

        # Restauramos la versión guardada (debe crear respaldo previo automáticamente)
        restored = self.bridge.restore_named_snapshot(snap_id)
        self.assertTrue(restored["ok"], restored.get("error"))
        self.assertTrue(os.path.isfile(restored["backup_path"]))

        rows_after = self.bridge.list_sheet_rows("MVC", "Puebla", menu="desayunos")["rows"]
        after_val = next(r["active_price"] for r in rows_after if r["product_price_id"] == ppid)
        self.assertEqual(after_val, orig_price)

        # Eliminar snapshot
        deleted = self.bridge.delete_named_snapshot(snap_id)
        self.assertTrue(deleted["ok"])
        self.assertEqual(self.bridge.list_named_snapshots()["count"], 0)

    def test_overflow_detection_surfaces_in_bridge_and_export_preflight(self):
        rows = self.bridge.list_sheet_rows("MVC", "Puebla", menu="desayunos")["rows"]
        # Elegimos un platillo de Pag 1 con precio de 2 dígitos (<100)
        two_digit = next(
            r for r in rows
            if r.get("template_id") == 5 and r["active_price"] and float(r["active_price"]) < 100
        )
        ppid = two_digit["product_price_id"]
        self.bridge.edit_cell(ppid, "1250")

        ov = self.bridge.check_price_overflows("MVC", "Puebla", menu="desayunos")
        self.assertTrue(ov["ok"], ov.get("error"))
        self.assertIn(ppid, ov["by_product_price_id"])
        self.assertEqual(ov["by_product_price_id"][ppid]["severity"], "error")

        pf = self.bridge.get_export_preflight([5], "Puebla")
        self.assertTrue(pf["ok"], pf.get("error"))
        self.assertGreaterEqual(pf["overflow_count"], 1)

    def test_export_formats_can_include_changes_summary_xlsx(self):
        res = self.bridge.export_formats(
            [7], "Puebla",
            formats={
                "jpg": True,
                "pdf_cmyk": False,
                "page_slugs": ["pag_5"],
                "include_changes_xlsx": True,
            },
        )
        self.assertTrue(res["ok"], res.get("error"))
        xlsx_files = [f for f in res["files"] if f.get("type") == "changes_xlsx"]
        self.assertEqual(len(xlsx_files), 1)
        self.assertTrue(os.path.isfile(xlsx_files[0]["path"]))
        self.assertGreater(xlsx_files[0]["size"], 2000)


if __name__ == "__main__":
    unittest.main()
