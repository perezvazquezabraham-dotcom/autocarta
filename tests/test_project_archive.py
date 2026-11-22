"""Pruebas del módulo autónomo ``autocarta.project_archive``.

Cubre round-trip completo (sanitización de rutas, remapeo de IDs, fondos
compilados), no-sobrescritura (copia limpia ``MVC_2``) y zip-slip.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from autocarta.db.schema import init_db
from autocarta.links_model import ensure_links_table
from autocarta.project_archive import (
    FORMAT,
    DRIVE_PATH_RE,
    export_project_archive,
    import_project_archive,
)

NOW = "2026-01-01T00:00:00+00:00"
LOCAL = r"F:\Descargas\Documentos\03-Auto-Carta"


def _make_source_db(db_path: str, compiled_root: str) -> str:
    """BD origen con 1 marca, 2 variantes, 2 templates, precios y ligas."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    init_db(conn)
    ensure_links_table(conn)
    conn.executemany(
        "INSERT INTO brands(id,code,name,default_rounding_rule,created_at) "
        "VALUES (?,?,?,?,?)",
        [(1, "MVC", "Mi Viejo Café", "psychological_mvc", NOW)],
    )
    conn.executemany(
        "INSERT INTO variants(id,brand_id,code,name,folder_hint) VALUES (?,?,?,?,?)",
        [(1, 1, "comidas", "Comidas", None), (2, 1, "desayunos", "Desayunos", None)],
    )
    conn.executemany(
        "INSERT INTO menus(id,variant_id,code,name,created_at) VALUES (?,?,?,?,?)",
        [(1, 1, "comidas", "Comidas", NOW), (2, 2, "desayunos", "Desayunos", NOW)],
    )
    meta = {"compiled_manifest": os.path.join(LOCAL, "compiled", "mvc_pag1", "manifest.json"),
            "source": os.path.join(LOCAL, "comidas.psd")}
    conn.executemany(
        "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,file_path,"
        "file_name,rel_path,metadata_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (10, 1, 1, "comidas", "Comidas 1-5",
             os.path.join(LOCAL, "comidas.psd"), "comidas.psd", "masters/comidas.psd",
             json.dumps(meta), NOW),
            (11, 1, 2, "desayunos", "Desayunos 1-4",
             os.path.join(LOCAL, "desayunos.psd"), "desayunos.psd", None, "{}", NOW),
        ],
    )
    conn.executemany(
        "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,display_name,"
        "portion,notes,is_active,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, 1, "comidas", "SOPAS", "Sopa de Tortilla", "Sopa de Tortilla",
             "c/j", "nota local", 1, NOW, NOW),
            (2, 1, "comidas", "PLATOS", "Pollo Asado", "Pollo Asado", None, None, 1, NOW, NOW),
            (3, 1, "desayunos", "HUEVOS", "Huevos Rancheros", "Huevos Rancheros",
             None, None, 1, NOW, NOW),
        ],
    )
    prices = []
    pid = 1
    for product_id in (1, 2, 3):
        for variant_id in (1, 2):
            edited = "175.00" if product_id == 1 and variant_id == 1 else "100.00"
            prices.append((pid, product_id, variant_id, "default", edited,
                           "150.00", edited, "50.00", "40", "12", 1, NOW))
            pid += 1
    conn.executemany(
        "INSERT INTO product_prices(id,product_id,variant_id,price_label,current_price,"
        "raw_excel_price,final_price,cost_amount,cost_pct,increment_pct,"
        "active_in_variant,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", prices,
    )
    conn.execute(
        "INSERT INTO change_batches(id,source_type,description,metadata_json,created_at) "
        "VALUES (1,'manual','edicion precio',?,?)", ("{}", NOW))
    conn.execute(
        "INSERT INTO price_history(id,batch_id,product_price_id,old_price,new_price,"
        "change_type,created_at) VALUES (1,1,1,'150.00','175.00','increased',?)", (NOW,))
    conn.execute(
        "INSERT INTO price_bindings(id,template_id,product_id,price_label,layer_hint,"
        "metadata_json) VALUES (1,10,1,'default','Precio 1',?)", ("{}",))
    conn.executemany(
        "INSERT INTO blueprint_slots(id,template_id,slot_key,page_name,layer_index,"
        "layer_path,layer_name,token_start,token_end,amount_start,amount_end,"
        "original_token,original_amount,product_id,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (100, 10, "pag13_s0", "Pag 13", 5, "/Pag 13/Precio 1", "Precio 1",
             0, 10, 11, 16, "Sopa de Tortilla", "150.00", 1, NOW),
            (101, 10, "pag13_s1", "Pag 13", 6, "/Pag 13/Precio 2", "Precio 2",
             0, 8, 9, 14, "Pollo Asado", "100.00", 2, NOW),
        ],
    )
    payload = {
        "group_id": "ligas:pag13:5", "template_id": 10, "page_slug": "pag13",
        "pairs": [
            {"slot_id": 100, "dish_label": "Sopa de Tortilla", "dish_layer_index": 3,
             "price_layer_index": 5, "line_index": 0,
             "dish_bbox": {"top": 10, "left": 20, "bottom": 30, "right": 40},
             "price_bbox": {"top": 10, "left": 50, "bottom": 30, "right": 70}},
            {"slot_id": 101, "dish_label": "Pollo Asado", "dish_layer_index": 4,
             "price_layer_index": 5, "line_index": 1,
             "dish_bbox": {"top": 40, "left": 20, "bottom": 60, "right": 40},
             "price_bbox": {"top": 40, "left": 50, "bottom": 60, "right": 70}},
        ],
        "spacing_delta_px": 0.0, "dish_baseline_deltas": [], "price_baseline_deltas": [],
    }
    conn.execute(
        "INSERT INTO price_link_groups(group_id,template_id,page_slug,payload_json) "
        "VALUES (?,?,?,?)",
        ("ligas:pag13:5", 10, "pag13", json.dumps(payload, sort_keys=True)),
    )
    conn.commit()
    conn.close()

    package = os.path.join(compiled_root, "mvc_pag1")
    os.makedirs(package, exist_ok=True)
    manifest = {
        "template": {"id": 10, "name": "Comidas 1-5",
                     "file_path": os.path.join(LOCAL, "comidas.psd")},
        "compiled_dir": os.path.join(LOCAL, "compiled", "mvc_pag1"),
        "source": os.path.join(LOCAL, "comidas.psd"),
        "pages": [
            {"slug": "pag13", "background": "pag13_bg_cmyk.tif",
             "background_path": os.path.join(package, "pag13_bg_cmyk.tif")},
            {"slug": "pag14", "background": "extra_bg.jpg",
             "background_path": os.path.join(package, "extra_bg.jpg")},
        ],
    }
    with open(os.path.join(package, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)
    for name in ("pag13_bg_cmyk.tif", "extra_bg.jpg", "extra_bg.png"):
        with open(os.path.join(package, name), "wb") as fh:
            fh.write(b"FAKEBACKGROUND" + name.encode("ascii"))
    return db_path


def _count(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()[0]


def _local_paths_in_db(db_path) -> list[str]:
    found = []
    conn = sqlite3.connect(db_path)
    try:
        for (table,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"):
            cols = [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)]
            text_cols = [c for c in cols if c != "id"]
            if not text_cols:
                continue
            for row in conn.execute("SELECT %s FROM %s" % (
                    ",".join('CAST("%s" AS TEXT)' % c for c in text_cols), table)):
                for value in row:
                    if value and DRIVE_PATH_RE.search(str(value)):
                        found.append("%s: %s" % (table, value))
    finally:
        conn.close()
    return found


class TestProjectArchive(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autocarta_archive_")
        self.tmp = self._tmp.name
        self.src_compiled = os.path.join(self.tmp, "src_compiled")
        os.makedirs(self.src_compiled)
        self.src_db = _make_source_db(
            os.path.join(self.tmp, "source.sqlite"), self.src_compiled)
        self.dst_db = os.path.join(self.tmp, "dest.sqlite")
        self.dst_compiled = os.path.join(self.tmp, "dst_compiled")
        os.makedirs(self.dst_compiled)

    def tearDown(self):
        self._tmp.cleanup()

    def _archive_path(self):
        return os.path.join(self.tmp, "mi_proyecto")

    def test_round_trip_sanitization_and_no_overwrite(self):
        report = export_project_archive(
            self.src_db, self.src_compiled, "mVC", self._archive_path())
        self.assertTrue(report["ok"])
        archive = report["path"]
        self.assertTrue(archive.endswith(".autocarta"))
        self.assertEqual(report["brand_code"], "MVC")
        self.assertEqual(report["brand_name"], "Mi Viejo Café")
        self.assertEqual((report["templates"], report["products"]), (2, 3))
        self.assertEqual(report["size_bytes"], os.path.getsize(archive))

        with zipfile.ZipFile(archive) as zf:
            names = zf.namelist()
            self.assertIn("project.json", names)
            self.assertIn("compiled/mvc_pag1/manifest.json", names)
            self.assertIn("compiled/mvc_pag1/pag13_bg_cmyk.tif", names)
            self.assertIn("compiled/mvc_pag1/extra_bg.jpg", names)
            self.assertIn("compiled/mvc_pag1/extra_bg.png", names)
            for name in names:
                if name.endswith(".json"):
                    text = zf.read(name).decode("utf-8")
                    self.assertIsNone(
                        re.search(r"[A-Za-z]:[\\/]", text),
                        "ruta local dentro de %s" % name)
            project = json.loads(zf.read("project.json").decode("utf-8"))
            self.assertEqual(project["format"], FORMAT)
            self.assertEqual(len(project["variants"]), 2)
            self.assertEqual(len(project["product_prices"]), 6)
            self.assertEqual(len(project["blueprint_slots"]), 2)
            self.assertEqual(len(project["price_link_groups"]), 1)
            self.assertEqual(len(project["price_history"]), 1)
            self.assertEqual(project["templates"][0]["file_path"], "comidas.psd")
            self.assertEqual(
                json.loads(project["templates"][0]["metadata_json"])["compiled_manifest"],
                "compiled/mvc_pag1/manifest.json")

        imported = import_project_archive(self.dst_db, self.dst_compiled, archive)
        self.assertTrue(imported["ok"])
        self.assertEqual((imported["brand_code"], imported["brand_name"]),
                         ("MVC", "Mi Viejo Café"))
        self.assertEqual((imported["templates_imported"],
                          imported["products_imported"]), (2, 3))
        self.assertEqual(_local_paths_in_db(self.dst_db), [])

        conn = sqlite3.connect(self.dst_db)
        try:
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM brands"), 1)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM variants"), 2)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM menus"), 2)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM templates"), 2)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM products"), 3)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM product_prices"), 6)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM price_bindings"), 1)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM blueprint_slots"), 2)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM price_link_groups"), 1)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM change_batches"), 1)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM price_history"), 1)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            edited = conn.execute(
                "SELECT pp.final_price FROM product_prices pp "
                "JOIN products p ON p.id=pp.product_id "
                "JOIN variants v ON v.id=pp.variant_id "
                "WHERE v.code='comidas' AND p.canonical_name='Sopa de Tortilla'"
            ).fetchone()[0]
            self.assertEqual(edited, "175.00")
            tpl = conn.execute(
                "SELECT id, metadata_json FROM templates WHERE name='Comidas 1-5'"
            ).fetchone()
            new_tid = tpl[0]
            self.assertNotEqual(new_tid, 10)
            rel = json.loads(tpl[1])["compiled_manifest"]
            self.assertFalse(DRIVE_PATH_RE.search(rel))
            manifest_path = os.path.join(self.dst_compiled, rel.replace("/", os.sep))
            self.assertTrue(os.path.isfile(manifest_path), manifest_path)
            with open(manifest_path, encoding="utf-8") as fh:
                manifest = json.load(fh)
            self.assertEqual(manifest["template"]["id"], new_tid)
            self.assertIsNone(re.search(r"[A-Za-z]:[\\/]", json.dumps(manifest)))
            for page in manifest["pages"]:
                self.assertFalse(DRIVE_PATH_RE.search(page["background_path"]))
                self.assertTrue(os.path.isfile(
                    os.path.join(os.path.dirname(manifest_path), page["background"])))
        finally:
            conn.close()

        second = import_project_archive(self.dst_db, self.dst_compiled, archive)
        self.assertEqual((second["brand_code"], second["brand_name"]),
                         ("MVC_2", "Mi Viejo Café (copia)"))
        conn = sqlite3.connect(self.dst_db)
        try:
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM brands"), 2)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM templates"), 4)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM products"), 6)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM product_prices"), 12)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM blueprint_slots"), 4)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM price_link_groups"), 2)
            self.assertEqual(_count(conn, "SELECT COUNT(*) FROM price_history"), 2)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(
                _count(conn, "SELECT COUNT(*) FROM templates WHERE brand_id=1"), 2)
            copy_tid, payload = conn.execute(
                "SELECT t.id, g.payload_json FROM templates t "
                "JOIN price_link_groups g ON g.template_id=t.id "
                "JOIN brands b ON b.id=t.brand_id WHERE b.code='MVC_2'"
            ).fetchone()
            group = json.loads(payload)
            self.assertEqual(group["template_id"], copy_tid)
            self.assertEqual(
                {p["slot_id"] for p in group["pairs"]},
                {r[0] for r in conn.execute(
                    "SELECT id FROM blueprint_slots WHERE template_id=?", (copy_tid,))},
            )
            self.assertNotIn(100, {p["slot_id"] for p in group["pairs"]})
        finally:
            conn.close()

        self.assertEqual(len(os.listdir(self.dst_compiled)), 2)
        copy_manifest = os.path.join(
            self.dst_compiled, "mvc_2", "mvc_pag1", "manifest.json")
        self.assertTrue(os.path.isfile(copy_manifest))
        with open(copy_manifest, encoding="utf-8") as fh:
            self.assertNotEqual(json.load(fh)["template"]["id"], new_tid)

    def test_zip_slip_is_rejected(self):
        evil = os.path.join(self.tmp, "evil.autocarta")
        with zipfile.ZipFile(evil, "w") as zf:
            zf.writestr("project.json", json.dumps({"format": FORMAT}))
            zf.writestr("../evil.txt", "should not be written")
        with self.assertRaises(ValueError):
            import_project_archive(self.dst_db, self.dst_compiled, evil)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "evil.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "..", "evil.txt")))


if __name__ == "__main__":
    unittest.main()
