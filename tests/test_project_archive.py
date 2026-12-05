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

from autocarta.db.repository import CatalogRepository
from autocarta.db.schema import init_db
from autocarta.links_model import ensure_links_table
from autocarta.project_archive import (
    FORMAT,
    DRIVE_PATH_RE,
    export_project_archive,
    import_project_archive,
)

NOW = "2026-01-01T00:00:00+00:00"
NOW2 = "2026-01-02T00:00:00+00:00"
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


def _price_state(conn, price_id, **changes):
    row = dict(conn.execute(
        "SELECT * FROM product_prices WHERE id=?", (price_id,)).fetchone())
    row.update(changes)
    return json.dumps(row, sort_keys=True)


def _add_history_fixture(db_path: str) -> None:
    """Historial real: edición manual, alta, rollback y edición masiva."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        def batch(bid, source_type, description, metadata):
            conn.execute(
                "INSERT INTO change_batches(id,source_type,description,metadata_json,"
                "created_at) VALUES (?,?,?,?,?)",
                (bid, source_type, description, json.dumps(metadata), NOW))

        def history(hid, bid, price_id, before, after, change_type, created=0):
            state = json.loads(before or after)
            conn.execute(
                "INSERT INTO price_history(id,batch_id,product_price_id,old_price,"
                "new_price,old_raw_price,new_raw_price,change_type,before_state,"
                "after_state,product_created,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (hid, bid, price_id,
                 json.loads(before)["final_price"] if before else None,
                 state["final_price"],
                 json.loads(before)["raw_excel_price"] if before else None,
                 state["raw_excel_price"],
                 change_type, before, after, created, NOW2))

        before = _price_state(conn, 1)
        after = _price_state(conn, 1, final_price="180.00", updated_at=NOW2)
        batch(2, "manual", "edicion manual",
              {"product_price_id": 1, "product_price_ids": [1]})
        history(2, 2, 1, before, after, "increased")
        conn.execute("UPDATE product_prices SET final_price='180.00', updated_at=? "
                     "WHERE id=1", (NOW2,))

        conn.execute(
            "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
            "display_name,portion,notes,is_active,created_at,updated_at) "
            "VALUES (4,1,'comidas','PLATOS','Tostadas','Tostadas',NULL,NULL,1,?,?)",
            (NOW, NOW))
        for pid, vid in ((7, 1), (8, 2)):
            conn.execute(
                "INSERT INTO product_prices(id,product_id,variant_id,price_label,"
                "current_price,raw_excel_price,final_price,cost_amount,cost_pct,"
                "increment_pct,active_in_variant,updated_at) "
                "VALUES (?,4,?,'default','90.00','90.00','90.00',NULL,NULL,NULL,1,?)",
                (pid, vid, NOW))
        batch(3, "product_create", "alta de producto",
              {"brand_code": "MVC", "menu": "comidas", "section": "PLATOS",
               "price": "90.00"})
        history(3, 3, 7, None, _price_state(conn, 7), "added", created=1)
        history(4, 3, 8, None, _price_state(conn, 8), "added", created=1)

        batch(4, "rollback", "Rollback del batch 1", {"rolled_back_batch_id": 1})
        history(5, 4, 1, _price_state(conn, 1, final_price="175.00"),
                _price_state(conn, 1, final_price="150.00"), "decreased")

        batch(5, "bulk_edit", "edicion masiva",
              {"product_price_ids": [2, 3], "value": "+5", "rule": "none"})
        for hid, price_id, new_price in ((6, 2, "105.00"), (7, 3, "110.00")):
            before = _price_state(conn, price_id)
            after = _price_state(conn, price_id, final_price=new_price)
            history(hid, 5, price_id, before, after, "increased")
            conn.execute("UPDATE product_prices SET final_price=? WHERE id=?",
                         (new_price, price_id))
        conn.commit()
    finally:
        conn.close()


def _make_existing_db(db_path: str) -> None:
    """BD destino que ya tiene otra marca con productos, precios y batches."""
    conn = sqlite3.connect(db_path)
    init_db(conn)
    ensure_links_table(conn)
    try:
        conn.execute(
            "INSERT INTO brands(id,code,name,default_rounding_rule,created_at) "
            "VALUES (1,'OTRA','Otra Marca','none',?)", (NOW,))
        conn.execute(
            "INSERT INTO variants(id,brand_id,code,name,folder_hint) "
            "VALUES (1,1,'unica','Unica',NULL)")
        conn.execute(
            "INSERT INTO menus(id,variant_id,code,name,created_at) "
            "VALUES (1,1,'unica','Unica',?)", (NOW,))
        conn.execute(
            "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
            "display_name,portion,notes,is_active,created_at,updated_at) "
            "VALUES (1,1,'unica','General','Producto Ajeno','Producto Ajeno',"
            "NULL,NULL,1,?,?)", (NOW, NOW))
        conn.execute(
            "INSERT INTO product_prices(id,product_id,variant_id,price_label,"
            "current_price,raw_excel_price,final_price,cost_amount,cost_pct,"
            "increment_pct,active_in_variant,updated_at) "
            "VALUES (1,1,1,'default','50.00','50.00','50.00',NULL,NULL,NULL,1,?)",
            (NOW,))
        conn.execute(
            "INSERT INTO change_batches(id,source_type,description,metadata_json,"
            "created_at) VALUES (1,'manual','batch ajeno',?,?)",
            (json.dumps({"product_price_ids": [1]}), NOW))
        conn.execute(
            "INSERT INTO price_history(id,batch_id,product_price_id,old_price,"
            "new_price,change_type,created_at) "
            "VALUES (1,1,1,'40.00','50.00','increased',?)", (NOW,))
        conn.commit()
    finally:
        conn.close()


def _brand_fingerprint(conn, code: str) -> dict:
    """Filas exactas de la marca preexistente (para probar que nada la toca)."""
    brand = dict(conn.execute("SELECT * FROM brands WHERE code=?", (code,)).fetchone())
    brand_id = brand["id"]
    data = {"brand": brand}
    data["variants"] = [dict(r) for r in conn.execute(
        "SELECT * FROM variants WHERE brand_id=? ORDER BY id", (brand_id,))]
    data["menus"] = [dict(r) for r in conn.execute(
        "SELECT * FROM menus WHERE variant_id IN "
        "(SELECT id FROM variants WHERE brand_id=?) ORDER BY id", (brand_id,))]
    data["products"] = [dict(r) for r in conn.execute(
        "SELECT * FROM products WHERE brand_id=? ORDER BY id", (brand_id,))]
    data["prices"] = [dict(r) for r in conn.execute(
        "SELECT pp.* FROM product_prices pp JOIN products p ON p.id=pp.product_id "
        "WHERE p.brand_id=? ORDER BY pp.id", (brand_id,))]
    batch = dict(conn.execute(
        "SELECT * FROM change_batches WHERE description='batch ajeno'").fetchone())
    data["batch"] = batch
    data["history"] = [dict(r) for r in conn.execute(
        "SELECT * FROM price_history WHERE batch_id=? ORDER BY id", (batch["id"],))]
    return data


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

    def test_history_ids_remapped_and_rollback_safe(self):
        _add_history_fixture(self.src_db)
        archive = export_project_archive(
            self.src_db, self.src_compiled, "MVC", self._archive_path())["path"]
        _make_existing_db(self.dst_db)

        conn = sqlite3.connect(self.dst_db)
        conn.row_factory = sqlite3.Row
        try:
            dest_before = _brand_fingerprint(conn, "OTRA")
        finally:
            conn.close()

        imported = import_project_archive(self.dst_db, self.dst_compiled, archive)
        self.assertTrue(imported["ok"])
        self.assertEqual(imported["brand_code"], "MVC")

        conn = sqlite3.connect(self.dst_db)
        conn.row_factory = sqlite3.Row
        try:
            self.assertEqual(_brand_fingerprint(conn, "OTRA"), dest_before)
            brand_id = conn.execute(
                "SELECT id FROM brands WHERE code='MVC'").fetchone()[0]
            self.assertNotEqual(brand_id, 1)

            def price_id(canonical, variant_code):
                return conn.execute(
                    "SELECT pp.id FROM product_prices pp "
                    "JOIN products p ON p.id=pp.product_id "
                    "JOIN variants v ON v.id=pp.variant_id "
                    "WHERE p.brand_id=? AND p.canonical_name=? AND v.code=?",
                    (brand_id, canonical, variant_code)).fetchone()[0]

            prices = [dict(r) for r in conn.execute(
                "SELECT pp.* FROM product_prices pp JOIN products p ON p.id=pp.product_id "
                "WHERE p.brand_id=? ORDER BY pp.id", (brand_id,))]
            prices_by_id = {r["id"]: r for r in prices}
            products = {r[0] for r in conn.execute(
                "SELECT id FROM products WHERE brand_id=?", (brand_id,))}
            variants = {r[0] for r in conn.execute(
                "SELECT id FROM variants WHERE brand_id=?", (brand_id,))}
            history = [dict(r) for r in conn.execute(
                "SELECT * FROM price_history WHERE product_price_id IN (%s) ORDER BY id"
                % ",".join("?" * len(prices_by_id)), list(prices_by_id))]
            self.assertEqual(len(history), 7)

            states = 0
            for row in history:
                for col in ("before_state", "after_state"):
                    if not row[col]:
                        continue
                    state = json.loads(row[col])
                    states += 1
                    self.assertEqual(state["id"], row["product_price_id"])
                    self.assertIn(state["id"], prices_by_id)
                    self.assertEqual(state["product_id"],
                                     prices_by_id[state["id"]]["product_id"])
                    self.assertEqual(state["variant_id"],
                                     prices_by_id[state["id"]]["variant_id"])
                    self.assertIn(state["product_id"], products)
                    self.assertIn(state["variant_id"], variants)
            self.assertEqual(states, 10)

            sopa = price_id("Sopa de Tortilla", "comidas")
            self.assertNotEqual(sopa, 1)
            manual = conn.execute(
                "SELECT * FROM price_history WHERE batch_id="
                "(SELECT id FROM change_batches WHERE description='edicion manual')"
            ).fetchone()
            self.assertEqual(manual["product_price_id"], sopa)
            self.assertEqual(json.loads(manual["before_state"])["final_price"], "175.00")
            self.assertEqual(json.loads(manual["after_state"])["final_price"], "180.00")
            manual_meta = json.loads(conn.execute(
                "SELECT metadata_json FROM change_batches "
                "WHERE description='edicion manual'").fetchone()[0])
            self.assertEqual(manual_meta["product_price_id"], sopa)
            self.assertEqual(manual_meta["product_price_ids"], [sopa])

            original_batch = conn.execute(
                "SELECT id FROM change_batches WHERE description='edicion precio'"
            ).fetchone()[0]
            self.assertNotEqual(original_batch, 1)
            rollback_meta = json.loads(conn.execute(
                "SELECT metadata_json FROM change_batches "
                "WHERE description='Rollback del batch 1'").fetchone()[0])
            self.assertEqual(rollback_meta["rolled_back_batch_id"], original_batch)

            bulk_batch = conn.execute(
                "SELECT id FROM change_batches WHERE description='edicion masiva'"
            ).fetchone()[0]
            bulk_meta = json.loads(conn.execute(
                "SELECT metadata_json FROM change_batches WHERE id=?",
                (bulk_batch,)).fetchone()[0])
            self.assertEqual(bulk_meta["product_price_ids"],
                             [price_id("Sopa de Tortilla", "desayunos"),
                              price_id("Pollo Asado", "comidas")])

            create_batch = conn.execute(
                "SELECT id FROM change_batches WHERE source_type='product_create'"
            ).fetchone()[0]
            tostadas = conn.execute(
                "SELECT id FROM products WHERE brand_id=? AND canonical_name='Tostadas'",
                (brand_id,)).fetchone()[0]
            tostadas_prices = [r[0] for r in conn.execute(
                "SELECT id FROM product_prices WHERE product_id=?", (tostadas,))]
            create_history = [dict(r) for r in conn.execute(
                "SELECT * FROM price_history WHERE batch_id=? ORDER BY id",
                (create_batch,))]
            self.assertEqual(len(create_history), 2)
            for row in create_history:
                self.assertEqual(row["product_created"], 1)
                self.assertEqual(json.loads(row["after_state"])["product_id"], tostadas)

            pollo = conn.execute(
                "SELECT id FROM products WHERE brand_id=? AND canonical_name='Pollo Asado'",
                (brand_id,)).fetchone()[0]
            comidas = conn.execute(
                "SELECT id FROM variants WHERE brand_id=? AND code='comidas'",
                (brand_id,)).fetchone()[0]
            pollo_price = price_id("Pollo Asado", "comidas")
        finally:
            conn.close()

        repo = CatalogRepository(self.dst_db)
        try:
            repo.rollback_batch(create_batch)
            self.assertIsNone(repo.conn.execute(
                "SELECT id FROM products WHERE id=?", (tostadas,)).fetchone())
            for price_id_ in tostadas_prices:
                self.assertIsNone(repo.conn.execute(
                    "SELECT id FROM product_prices WHERE id=?", (price_id_,)).fetchone())

            # Fila borrada: el rollback la re-inserta desde before_state.
            repo.conn.execute("DELETE FROM product_prices WHERE id=?", (pollo_price,))
            repo.conn.commit()
            repo.rollback_batch(bulk_batch, force=True)
            restored = repo.conn.execute(
                "SELECT * FROM product_prices WHERE id=?", (pollo_price,)).fetchone()
            self.assertIsNotNone(restored)
            self.assertEqual(restored["product_id"], pollo)
            self.assertEqual(restored["variant_id"], comidas)
            self.assertEqual(restored["final_price"], "100.00")
            self.assertEqual(
                repo.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            dest_after = _brand_fingerprint(repo.conn, "OTRA")
        finally:
            repo.close()
        self.assertEqual(dest_after, dest_before)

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
