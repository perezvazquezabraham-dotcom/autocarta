"""Ciclo de vida real de cartas: eliminar, reimportar y previsualizar.

Cubre:
  * ``AutoCartaBridge.delete_template`` (respaldo + borrado transaccional).
  * Reimportar un maestro TIFF real y su manifest compilado (Case A).
  * ``AutoCartaBridge.delete_brand`` deja la marca limpia.
  * Un TIFF nuevo sin paquete compilado obtiene vista previa al instante (Case B).
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

import pytest
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta import onboarding
from autocarta import preview_engine
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.webview_bridge import AutoCartaBridge

ORIG_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
COMPILED_SRC = os.path.join(ROOT, "out", "phaseA_verify", "desayunos_5_7_puebla",
                            "compiled")
MASTER_NAME = "Carta Desayunos 2027 (5-7)-MVC.tif"
MASTER = os.path.abspath(os.path.join(ROOT, "..", "Desayunos", MASTER_NAME))


class TestLifecycleDeleteReimport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autocarta_lifecycle_", dir=ROOT)
        self.ws = os.path.join(self._tmp.name, "ws")
        self.data = os.path.join(self.ws, "data")
        self.compiled = os.path.join(self.ws, "compiled")
        os.makedirs(self.data)
        self.db = os.path.join(self.data, "autocarta.sqlite")
        src = sqlite3.connect("file:%s?mode=ro" % ORIG_DB.replace("\\", "/"), uri=True)
        dst = sqlite3.connect(self.db)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        if os.path.isdir(COMPILED_SRC):
            shutil.copytree(COMPILED_SRC, self.compiled)
        else:
            os.makedirs(self.compiled)
        self.bridge = AutoCartaBridge(
            workspace_dir=self.ws, db_path=self.db, compiled_root=self.compiled,
            exports_root=os.path.join(self.ws, "exports"))

    def tearDown(self):
        preview_engine.wait_prewarm(30.0)
        cache = preview_engine._CACHE
        with cache._lock:
            for store in (cache._backgrounds, cache._manifests, cache._db_Catalog,
                          cache._applied_pages, cache._link_overrides, cache._guides):
                store.clear()
        self._tmp.cleanup()

    # ------------------------------------------------------------------ #
    @pytest.mark.slow
    def test_delete_template_backup_then_reimport_gets_preview(self):
        if not os.path.isfile(MASTER):
            self.skipTest("maestro TIFF no disponible en disco")
        boot = self.bridge.get_bootstrap()
        self.assertTrue(boot["ok"], boot.get("error"))
        target = next((t for t in boot["templates"]
                       if t.get("file_name") == MASTER_NAME), None)
        if target is None:
            self.skipTest("plantilla desayunos 5-7 ausente en la copia de la BD")

        deleted = self.bridge.delete_template(target["id"])
        self.assertTrue(deleted["ok"], deleted.get("error"))
        self.assertEqual(deleted["deleted_template_id"], target["id"])
        self.assertGreaterEqual(deleted["deleted_slots"], 1)
        self.assertTrue(os.path.isfile(deleted["backup_path"]))

        after = self.bridge.get_bootstrap()
        ids = {int(t["id"]) for t in after["templates"]}
        self.assertNotIn(int(target["id"]), ids)

        imported = self.bridge.import_new_design_file(
            MASTER, brand_name="MVC", category_name="Puebla",
            menu_type="desayunos")
        self.assertTrue(imported["ok"], imported.get("error"))
        self.assertGreater(len(imported["dishes"]), 0)
        self.assertTrue(any(d.get("price") for d in imported["dishes"]))
        self.assertGreaterEqual(imported["slots_created"], 1)
        manifest_path = imported.get("preview_manifest")
        self.assertTrue(manifest_path and os.path.isfile(manifest_path),
                        imported.get("warnings"))
        template_id = int(imported["template_id"])

        conn = sqlite3.connect(self.db)
        try:
            slots = conn.execute(
                "SELECT COUNT(*) FROM blueprint_slots WHERE template_id=?",
                (template_id,)).fetchone()[0]
            prices = conn.execute(
                "SELECT COUNT(*) FROM product_prices pp JOIN blueprint_slots bs"
                " ON bs.product_id=pp.product_id WHERE bs.template_id=?",
                (template_id,)).fetchone()[0]
        finally:
            conn.close()
        self.assertGreaterEqual(slots, 1)
        self.assertGreaterEqual(prices, 1)

        refreshed = self.bridge.get_bootstrap()
        item = next(t for t in refreshed["templates"] if int(t["id"]) == template_id)
        self.assertTrue(item["compiled"])
        self.assertEqual(item["compiled_pages"], 3)
        pages = self.bridge.get_template_pages(template_id)
        self.assertTrue(pages["ok"], pages.get("error"))
        self.assertEqual(pages["count"], 3)

        preview = self.bridge.render_preview(
            template_id, "Puebla", pages["pages"][0]["slug"])
        self.assertTrue(preview["ok"], preview.get("error"))
        self.assertTrue(preview["image_data_uri"].startswith("data:image/jpeg;base64,"))

    # ------------------------------------------------------------------ #
    def test_delete_brand_leaves_clean_empty_state(self):
        repo = CatalogRepository(self.db)
        try:
            brand_id = repo.ensure_brand("ZZZ", "Marca Sintetica")
            variant_id = repo.ensure_variant(brand_id, "General", "General")
            product, _created = repo.get_or_create_product(
                brand_id, "comidas", "", "platillo z", "Platillo Z")
            price_id = repo.insert_price(
                product["id"], variant_id, "default",
                current_price="100", final_price="100")
            batch_id = repo.create_batch("test", "marca sintetica")
            repo.record_history(batch_id, price_id, None, None, "created")
            cur = repo.conn.execute(
                "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_path,"
                "file_name,rel_path,metadata_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (brand_id, variant_id, "comidas", "Carta Z", "carta_z.tif",
                 "carta_z.tif", "carta_z.tif", "{}", "2026-01-01T00:00:00+00:00"))
            template_id = cur.lastrowid
            repo.conn.execute(
                "INSERT INTO blueprint_slots(template_id,slot_key,page_name,"
                "layer_index,layer_path,layer_name,line_index,token_start,token_end,"
                "amount_start,amount_end,original_token,original_amount,product_id,"
                "updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (template_id, "Z::1", "Pag 1", 1, "Pag 1 / $100", "$100", 0,
                 0, 4, 0, 4, "$100", "100", product["id"],
                 "2026-01-01T00:00:00+00:00"))
            repo.conn.commit()
        finally:
            repo.close()

        deleted = self.bridge.delete_brand("ZZZ")
        self.assertTrue(deleted["ok"], deleted.get("error"))
        self.assertEqual(deleted["deleted_brand_code"], "ZZZ")
        self.assertTrue(os.path.isfile(deleted["backup_path"]))

        conn = sqlite3.connect(self.db)
        try:
            self.assertIsNone(conn.execute(
                "SELECT id FROM brands WHERE code='ZZZ'").fetchone())
            self.assertIsNone(conn.execute(
                "SELECT id FROM variants WHERE brand_id=?", (brand_id,)).fetchone())
            self.assertIsNone(conn.execute(
                "SELECT id FROM products WHERE brand_id=?", (brand_id,)).fetchone())
            self.assertIsNone(conn.execute(
                "SELECT id FROM templates WHERE brand_id=?", (brand_id,)).fetchone())
            self.assertIsNone(conn.execute(
                "SELECT id FROM blueprint_slots WHERE template_id=?",
                (template_id,)).fetchone())
            self.assertIsNone(conn.execute(
                "SELECT id FROM product_prices WHERE product_id=?",
                (product["id"],)).fetchone())
            self.assertIsNone(conn.execute(
                "SELECT id FROM price_history WHERE product_price_id=?",
                (price_id,)).fetchone())
        finally:
            conn.close()

    # ------------------------------------------------------------------ #
    def test_new_unknown_tiff_gets_instant_preview(self):
        icc, _name = IP.load_icc_bytes("fogra39")
        path = os.path.join(self.ws, "Carta Nueva Lunes.tif")
        Image.new("CMYK", (240, 320), (20, 40, 60, 0)).save(
            path, format="TIFF", compression="tiff_lzw", icc_profile=icc,
            dpi=(300, 300))

        imported = self.bridge.import_new_design_file(
            path, brand_name="Marca Nueva", category_name="General",
            menu_type="comidas")
        self.assertTrue(imported["ok"], imported.get("error"))
        manifest_path = imported.get("preview_manifest")
        self.assertTrue(manifest_path and os.path.isfile(manifest_path),
                        imported.get("warnings"))
        self.assertTrue(imported["preview_manifest"].endswith("manifest.json"))
        template_id = int(imported["template_id"])

        boot = self.bridge.get_bootstrap()
        item = next(t for t in boot["templates"] if int(t["id"]) == template_id)
        self.assertTrue(item["compiled"])
        self.assertEqual(item["compiled_pages"], 1)

        pages = self.bridge.get_template_pages(template_id)
        self.assertTrue(pages["ok"], pages.get("error"))
        preview = self.bridge.render_preview(
            template_id, "General", pages["pages"][0]["slug"])
        self.assertTrue(preview["ok"], preview.get("error"))
        self.assertTrue(preview["image_data_uri"].startswith("data:image/jpeg;base64,"))


if __name__ == "__main__":
    unittest.main()
