"""Pruebas de Fase 5A: app de escritorio portable + guardia de seguridad.

Cubre:
  * Guardas duras de ``autocarta/safety.py`` (escritura/borrado/backup/Photoshop).
  * Auditoria estatica: 0 sockets / 0 localhost / 0 escritura de registro en
    ``autocarta/desktop/`` y ``autocarta/safety.py``.
  * Matriz de Sucursales + Semaforo + Alta/Baja segura sobre copia temporal de
    ``out/phase2/mvc_bound.sqlite`` (la BD original JAMAS se modifica).
  * App tkinter headless (controller + ventana real si hay display) y
    exportacion rapida real (0% Photoshop); la via Photoshop se prueba con mock.

Ejecutar: py -3.14 -m unittest tests/test_phase5_desktop_and_safety.py -v
"""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta import safety
from autocarta.db import status as DBS
from autocarta.db.repository import CatalogRepository

ORIG_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
MASTER_COMIDAS = os.path.join(os.path.dirname(ROOT), "Comidas",
                              "Cartas Comidas 2027-MVC (1-5).tif")
REAL_COMPILED_MANIFEST = os.path.join(ROOT, "out", "phase3", "compiled",
                                      "comidas_1_5", "manifest.json")
XLSX_REAL = os.path.join(os.path.dirname(ROOT), "Precios Carta 2027-MVC (12 %).xlsx")


def _tmp_workspace():
    tmp = tempfile.TemporaryDirectory(prefix="autocarta_test_p5_", dir=ROOT)
    ws = os.path.join(tmp.name, "workspace")
    os.makedirs(os.path.join(ws, "data"), exist_ok=True)
    db = os.path.join(ws, "data", "mvc_bound_copy.sqlite")
    shutil.copy2(ORIG_DB, db)
    return tmp, ws, db


class TestSafetyGuards(unittest.TestCase):
    def setUp(self):
        self.tmp, self.ws, self.db = _tmp_workspace()
        self.backups = os.path.join(self.ws, "backups")

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_blocked_system_paths(self):
        for target in (r"C:\Windows\test.txt",
                       r"C:\Windows\System32\drivers\etc\hosts",
                       r"C:\Program Files\Adobe\x.txt",
                       r"C:\Program Files (x86)\x.txt",
                       r"C:\ProgramData\x.txt"):
            with self.assertRaises(safety.SafetyViolationError, msg=target):
                safety.assert_safe_write_path(target, [self.ws])

    def test_write_blocked_master_protected(self):
        master_dir = os.path.dirname(MASTER_COMIDAS)
        with self.assertRaises(safety.SafetyViolationError):
            safety.assert_safe_write_path(
                MASTER_COMIDAS, [self.ws, master_dir],
                protected_paths=[MASTER_COMIDAS])
        ok = safety.assert_safe_write_path(
            os.path.join(master_dir, "nuevo_exporte.txt"),
            [self.ws, master_dir], protected_paths=[MASTER_COMIDAS])
        self.assertTrue(safety.is_within(ok, master_dir))

    def test_write_blocked_outside_allowed_roots(self):
        outside = os.path.join(ROOT, "out", "archivo_suelto.txt")
        with self.assertRaises(safety.SafetyViolationError):
            safety.assert_safe_write_path(outside, [self.ws])
        with self.assertRaises(safety.SafetyViolationError):
            safety.assert_safe_write_path(os.path.join(self.ws, "x.txt"), [])

    def test_write_inside_allowed_root_ok(self):
        target = os.path.join(self.ws, "exports", "carta.jpg")
        resolved = safety.assert_safe_write_path(target, [self.ws])
        self.assertTrue(safety.is_within(resolved, self.ws))

    def test_is_within_cross_drive_false(self):
        self.assertFalse(safety.is_within(r"C:\Users\perez\x.txt", self.ws))
        self.assertTrue(safety.is_within(os.path.join(self.ws, "a", "b"), self.ws))

    def test_delete_blocked_outside_workspace(self):
        for target in (ORIG_DB, MASTER_COMIDAS,
                       os.path.join(os.path.dirname(self.ws), "suelto.txt")):
            with self.assertRaises(safety.SafetyViolationError, msg=target):
                safety.assert_safe_delete_path(target, self.ws)

    def test_delete_blocked_workspace_root(self):
        with self.assertRaises(safety.SafetyViolationError):
            safety.assert_safe_delete_path(self.ws, self.ws)

    def test_delete_inside_workspace_ok(self):
        os.makedirs(self.backups, exist_ok=True)
        victim = os.path.join(self.backups, "temporal.sqlite")
        with open(victim, "w") as fh:
            fh.write("x")
        resolved = safety.assert_safe_delete_path(victim, self.ws)
        os.remove(resolved)
        self.assertFalse(os.path.exists(victim))

    def test_auto_backup_valid_copy(self):
        path = safety.auto_backup_db(self.db, self.backups)
        self.assertTrue(safety.is_within(path, self.backups))
        conn = sqlite3.connect(path)
        try:
            n = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            self.assertEqual(n, 165)
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        finally:
            conn.close()

    def test_auto_backup_rotation(self):
        created = [safety.auto_backup_db(self.db, self.backups, max_backups=3)
                   for _ in range(6)]
        remaining = sorted(os.listdir(self.backups))
        self.assertEqual(len(remaining), 3)
        self.assertIn(os.path.basename(created[-1]), remaining)
        self.assertNotIn(os.path.basename(created[0]), remaining)
        for fn in remaining:
            self.assertTrue(fn.startswith("autocarta_db_"))

    def test_auto_backup_missing_db(self):
        with self.assertRaises(FileNotFoundError):
            safety.auto_backup_db(os.path.join(self.ws, "no_existe.sqlite"),
                                  self.backups)

    def test_detect_photoshop_env_override_first(self):
        fake_dir = os.path.join(self.ws, "Adobe Photoshop CC 2019")
        os.makedirs(fake_dir, exist_ok=True)
        fake_exe = os.path.join(fake_dir, "Photoshop.exe")
        with open(fake_exe, "w") as fh:
            fh.write("fake")
        with mock.patch.dict(os.environ, {"AUTOCARTA_PHOTOSHOP_EXE": fake_exe}):
            installs = safety.detect_photoshop_installations()
        self.assertIsInstance(installs, list)
        self.assertGreaterEqual(len(installs), 1)
        first = installs[0]
        self.assertEqual(first["source"], "env")
        self.assertEqual(os.path.normcase(first["exe_path"]),
                         os.path.normcase(fake_exe))
        self.assertTrue(first["exists"])
        for item in installs:
            for key in ("name", "exe_path", "year", "source", "exists"):
                self.assertIn(key, item)

    def test_detect_photoshop_readonly_structure(self):
        installs = safety.detect_photoshop_installations()
        self.assertIsInstance(installs, list)
        years = [i["year"] for i in installs
                 if i["source"] == "program_files" and i["year"]]
        self.assertEqual(years, sorted(years))


class TestStaticAudit(unittest.TestCase):
    FORBIDDEN_ROOTS = {"http", "socket", "flask", "fastapi", "aiohttp", "uvicorn"}
    FORBIDDEN_CALLS = {"SetValue", "SetValueEx", "CreateKey", "CreateKeyEx"}
    HOST_PATTERN = re.compile(r"localhost|127\.0\.0\.1|0\.0\.0\.0|serve_forever|HTTPServer")

    def _desktop_files(self):
        pkg = os.path.join(ROOT, "autocarta", "desktop")
        files = [os.path.join(pkg, f) for f in os.listdir(pkg) if f.endswith(".py")]
        files.append(os.path.join(ROOT, "autocarta", "safety.py"))
        self.assertGreaterEqual(len(files), 4)
        return files

    def test_no_forbidden_imports(self):
        for path in self._desktop_files():
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=path)
            for node in ast.walk(tree):
                mods = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mods = [node.module]
                for m in mods:
                    root = m.split(".")[0]
                    self.assertNotIn(root, self.FORBIDDEN_ROOTS,
                                     f"{path}: importa prohibido {m}")
                    self.assertFalse(m.startswith("autocarta.ui"),
                                     f"{path}: importa la API HTTP {m}")

    def test_no_registry_writes(self):
        for path in self._desktop_files():
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=path)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    self.assertNotIn(node.func.attr, self.FORBIDDEN_CALLS,
                                     f"{path}: escritura de registro {node.func.attr}")

    def test_no_host_literals(self):
        for path in self._desktop_files():
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            self.assertIsNone(self.HOST_PATTERN.search(text),
                              f"{path}: contiene literal de red/puertos")


class TestBranchMatrixAndTrafficLight(unittest.TestCase):
    def setUp(self):
        self.assertTrue(os.path.isfile(ORIG_DB))
        self.orig_stat = os.stat(ORIG_DB)
        self.tmp, self.ws, self.db = _tmp_workspace()

    def tearDown(self):
        self.tmp.cleanup()
        st = os.stat(ORIG_DB)
        self.assertEqual((st.st_size, st.st_mtime_ns),
                         (self.orig_stat.st_size, self.orig_stat.st_mtime_ns))

    def test_matrix_variants_and_counts(self):
        m = DBS.get_branch_matrix(self.db)
        self.assertEqual(m["variants"], ["Puebla", "Teziutlán"])
        self.assertEqual(len(m["rows"]), 165)
        solo_puebla = [r for r in m["rows"]
                       if set(r["prices_by_variant"]) == {"Puebla"}]
        solo_tezi = [r for r in m["rows"]
                     if set(r["prices_by_variant"]) == {"Teziutlán"}]
        self.assertEqual(len(solo_puebla), 9)
        self.assertEqual(len(solo_tezi), 5)
        for r in solo_puebla:
            self.assertEqual(r["missing_variants"], ["Teziutlán"])
        row = m["rows"][0]
        for key in ("product_id", "menu_type", "section", "display_name",
                    "portion", "notes", "is_active", "prices_by_variant"):
            self.assertIn(key, row)
        cell = row["prices_by_variant"]["Puebla"]
        for key in ("product_price_id", "current_price", "final_price",
                    "active_in_variant"):
            self.assertIn(key, cell)

    def test_matrix_filters(self):
        m = DBS.get_branch_matrix(self.db, menu_type="comidas")
        self.assertEqual(len(m["rows"]), 45)
        m = DBS.get_branch_matrix(self.db, q="QUICHE POBLANO")
        self.assertEqual(len(m["rows"]), 2)
        m = DBS.get_branch_matrix(self.db, brand_code="MVP")
        self.assertEqual(m["variants"], [])
        self.assertEqual(m["rows"], [])

    def test_create_product_with_prices(self):
        result = DBS.create_product_with_prices(
            self.db, "MVC", "comidas", "Pruebas QA", "Producto de prueba QA",
            portion="1 pz", notes="nota de prueba",
            prices_by_variant={"Puebla": "101.6", "Teziutlán": "110"})
        pid = result["product_id"]
        self.assertGreater(pid, 165)
        self.assertIsNotNone(result["batch_id"])
        self.assertEqual(result["prices_by_variant"]["Puebla"]["final_price"], "102")
        self.assertEqual(result["prices_by_variant"]["Teziutlán"]["final_price"], "110")
        m = DBS.get_branch_matrix(self.db)
        self.assertEqual(len(m["rows"]), 166)
        row = next(r for r in m["rows"] if r["product_id"] == pid)
        self.assertEqual(row["section"], "Pruebas QA")
        self.assertEqual(row["notes"], "nota de prueba")
        self.assertEqual(row["portion"], "1 pz")
        with self.assertRaises(ValueError):
            DBS.create_product_with_prices(
                self.db, "MVC", "comidas", "Pruebas QA", "Producto de prueba QA")
        conn = sqlite3.connect(self.db)
        try:
            n = conn.execute("SELECT COUNT(*) FROM change_batches WHERE id=?",
                             (result["batch_id"],)).fetchone()[0]
            self.assertEqual(n, 1)
        finally:
            conn.close()

    def test_deactivate_without_delete(self):
        created = DBS.create_product_with_prices(
            self.db, "MVC", "bebidas", "QA", "Bebida QA temporal",
            prices_by_variant={"Puebla": "50"})
        pid = created["product_id"]
        out = DBS.deactivate_product(self.db, pid)
        self.assertFalse(out["is_active"])
        m = DBS.get_branch_matrix(self.db)
        self.assertEqual(len(m["rows"]), 165)
        self.assertNotIn(pid, [r["product_id"] for r in m["rows"]])
        m = DBS.get_branch_matrix(self.db, include_inactive=True)
        self.assertEqual(len(m["rows"]), 166)
        conn = sqlite3.connect(self.db)
        try:
            n = conn.execute("SELECT COUNT(*) FROM products WHERE id=?",
                             (pid,)).fetchone()[0]
            self.assertEqual(n, 1)
        finally:
            conn.close()
        back = DBS.deactivate_product(self.db, pid, active=True)
        self.assertTrue(back["is_active"])
        self.assertEqual(len(DBS.get_branch_matrix(self.db)["rows"]), 166)

    def test_set_variant_active_only_one_branch(self):
        created = DBS.create_product_with_prices(
            self.db, "MVC", "comidas", "QA", "Platillo QA sucursales",
            prices_by_variant={"Puebla": "80", "Teziutlán": "85"})
        pid = created["product_id"]
        out = DBS.set_variant_active(self.db, pid, "Teziutlán", False)
        self.assertFalse(out["active"])
        row = next(r for r in DBS.get_branch_matrix(self.db)["rows"]
                   if r["product_id"] == pid)
        self.assertFalse(row["prices_by_variant"]["Teziutlán"]["active_in_variant"])
        self.assertTrue(row["prices_by_variant"]["Puebla"]["active_in_variant"])
        self.assertTrue(row["is_active"])
        conn = sqlite3.connect(self.db)
        try:
            types = [r[0] for r in conn.execute(
                "SELECT change_type FROM price_history WHERE batch_id=?",
                (out["batch_id"],))]
            self.assertIn("removed", types)
            n = conn.execute("SELECT COUNT(*) FROM products WHERE id=?",
                             (pid,)).fetchone()[0]
            self.assertEqual(n, 1)
        finally:
            conn.close()
        DBS.set_variant_active(self.db, pid, "Teziutlán", True)
        row = next(r for r in DBS.get_branch_matrix(self.db)["rows"]
                   if r["product_id"] == pid)
        self.assertTrue(row["prices_by_variant"]["Teziutlán"]["active_in_variant"])

    def _linked_product_sets(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            sets = {}
            for tid in range(1, 9):
                sets[tid] = {r["product_id"] for r in conn.execute(
                    "SELECT DISTINCT product_id FROM blueprint_slots "
                    "WHERE template_id=? AND product_id IS NOT NULL "
                    "AND status IN ('auto_matched','confirmed')", (tid,))}
            return sets
        finally:
            conn.close()

    def test_traffic_light_full_cycle(self):
        tl = DBS.get_templates_traffic_light(self.db, "Puebla")
        self.assertEqual(len(tl), 8)
        self.assertTrue(all(t["state"] == "never_exported" for t in tl))

        out_dir = os.path.join(self.ws, "exports", "run_demo")
        os.makedirs(out_dir, exist_ok=True)
        DBS.record_export(self.db, 2, 1, "fast", out_dir, 0, True, {"demo": 1})
        tl = {t["template_id"]: t for t in DBS.get_templates_traffic_light(self.db, "Puebla")}
        self.assertEqual(tl[2]["state"], "up_to_date")
        self.assertTrue(all(tl[i]["state"] == "never_exported" for i in tl if i != 2))

        for tid in range(1, 9):
            if tid != 2:
                DBS.record_export(self.db, tid, 1, "fast", out_dir, 0, True)
        tl = {t["template_id"]: t for t in DBS.get_templates_traffic_light(self.db, "Puebla")}
        self.assertTrue(all(t["state"] == "up_to_date" for t in tl.values()))

        sets = self._linked_product_sets()
        exclusive = sets[2] - set().union(*(sets[i] for i in sets if i != 2))
        self.assertTrue(exclusive, "Comidas (1-5) debe tener productos exclusivos")
        pid = sorted(exclusive)[0]
        repo = CatalogRepository(self.db)
        try:
            price = repo.conn.execute(
                "SELECT pp.id FROM product_prices pp JOIN variants v ON v.id=pp.variant_id "
                "WHERE pp.product_id=? AND v.code='Puebla'", (pid,)).fetchone()
            self.assertIsNotNone(price)
            repo.set_manual_price(price["id"], "199")
        finally:
            repo.close()

        tl = {t["template_id"]: t for t in DBS.get_templates_traffic_light(self.db, "Puebla")}
        self.assertEqual(tl[2]["state"], "dirty")
        self.assertGreaterEqual(tl[2]["changed_count"], 1)
        self.assertIn(pid, [p["product_id"] for p in tl[2]["changed_products"]])
        for tid in tl:
            if tid != 2:
                self.assertEqual(tl[tid]["state"], "up_to_date",
                                 f"carta {tid} no debio ensuciarse")
        self.assertEqual(DBS.get_dirty_template_ids(self.db, "Puebla"), [2])

    def test_record_export_returns_id_and_persists(self):
        rid = DBS.record_export(self.db, 1, 1, "fast", self.ws, 3, True,
                                {"k": "v"})
        self.assertIsInstance(rid, int)
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM export_records WHERE id=?",
                               (rid,)).fetchone()
            self.assertEqual(row["mode"], "fast")
            self.assertEqual(row["changed_count"], 3)
            self.assertEqual(row["validation_ok"], 1)
            self.assertEqual(json.loads(row["summary_json"]), {"k": "v"})
            self.assertIsNotNone(row["exported_at"])
        finally:
            conn.close()


class TestDesktopHeadless(unittest.TestCase):
    def setUp(self):
        self.orig_stat = os.stat(ORIG_DB)
        self.tmp, self.ws, self.db = _tmp_workspace()
        from autocarta.desktop.app import AutoCartaApp, DesktopController
        self.DesktopController = DesktopController
        self.AutoCartaApp = AutoCartaApp
        self.controller = DesktopController(self.db, self.ws)
        self.app = None
        try:
            import tkinter as tk
            self.app = AutoCartaApp(self.controller)
            self.app.withdraw()
        except tk.TclError:
            self.app = None

    def tearDown(self):
        if self.app is not None:
            self.app.destroy()
        self.tmp.cleanup()
        st = os.stat(ORIG_DB)
        self.assertEqual((st.st_size, st.st_mtime_ns),
                         (self.orig_stat.st_size, self.orig_stat.st_mtime_ns))

    def test_settings_defaults_and_roundtrip(self):
        from autocarta.desktop import settings as S
        cfg = S.load_settings(self.ws)
        self.assertEqual(cfg["icc_profile"], "Coated FOGRA39")
        self.assertEqual(cfg["rounding_rule"], "psychological_mvc")
        self.assertTrue(safety.is_within(cfg["exports_dir"], self.ws))
        cfg["icc_profile"] = "Japan Web Coated (Ad)"
        cfg["exports_dir"] = r"C:\Windows\temp"
        S.save_settings(self.ws, cfg)
        self.assertTrue(os.path.isfile(os.path.join(self.ws, "config.json")))
        loaded = S.load_settings(self.ws)
        self.assertEqual(loaded["icc_profile"], "Japan Web Coated (Ad)")
        self.assertTrue(safety.is_within(loaded["exports_dir"], self.ws))

    def test_controller_loads_real_data(self):
        self.assertEqual(len(self.controller.prices_rows()), 160)
        self.assertEqual(len(self.controller.matrix()["rows"]), 165)
        self.assertEqual(len(self.controller.templates()), 8)
        tl = self.controller.traffic_light()
        self.assertEqual(len(tl), 8)
        self.assertTrue(all(t["state"] == "never_exported" for t in tl))
        self.assertEqual(len(self.controller.slots(1)), 60)
        self.assertGreater(len(self.controller.slots(1, only_pending=True)), 0)
        self.assertEqual(len(self.controller.prices_rows(menu="comidas")), 44)

    def test_app_window_populates_and_destroys(self):
        if self.app is None:
            self.skipTest("sin display disponible")
        self.assertEqual(len(self.app.price_tree.get_children()), 160)
        self.assertEqual(len(self.app.matrix_tree.get_children()), 165)
        self.assertEqual(len(self.app.traffic_tree.get_children()), 8)
        self.app.price_menu_var.set("Comidas")
        self.app.refresh_prices()
        self.assertEqual(len(self.app.price_tree.get_children()), 44)
        self.app.price_q_var.set("quiche")
        self.assertEqual(len(self.app.price_tree.get_children()), 2)
        self.assertEqual(self.app.status_var.get() != "", True)

    def test_edit_price_and_rollback_with_backup(self):
        row = self.controller.prices_rows()[0]
        old = row["final_price"]
        result = self.controller.edit_price(row["id"], "999")
        self.assertEqual(result["new_price"], "999")
        rows = self.controller.prices_rows()
        self.assertEqual(next(r for r in rows if r["id"] == row["id"])["final_price"],
                         "999")
        rb = self.controller.rollback(result["batch_id"])
        self.assertEqual(rb["rolled_back_batch_id"], result["batch_id"])
        rows = self.controller.prices_rows()
        self.assertEqual(next(r for r in rows if r["id"] == row["id"])["final_price"],
                         old)
        self.assertTrue(self.controller.list_backups())

    def test_bulk_preview_and_apply_with_backup(self):
        preview = self.controller.bulk_preview(percent=10)
        self.assertTrue(preview["dry_run"])
        self.assertGreater(preview["changed"], 0)
        self.assertIsNone(preview["batch_id"])
        report = self.controller.bulk_apply(percent=10)
        self.assertFalse(report["dry_run"])
        self.assertIsNotNone(report["batch_id"])
        self.assertTrue(self.controller.list_backups())
        self.controller.rollback(report["batch_id"])

    def test_excel_preview_and_apply_with_backup(self):
        if not os.path.isfile(XLSX_REAL):
            self.skipTest("Excel real no disponible")
        preview = self.controller.excel_preview(XLSX_REAL)
        self.assertFalse(preview["applied"])
        self.assertIn("counts", preview)
        self.assertGreater(len(preview["entries"]), 0)
        report = self.controller.excel_apply(XLSX_REAL)
        self.assertTrue(report["applied"])
        self.assertIsNotNone(report["batch_id"])
        self.assertTrue(self.controller.list_backups())

    def test_fast_export_real_and_traffic_light(self):
        if not os.path.isfile(REAL_COMPILED_MANIFEST):
            self.skipTest("paquete compilado real no disponible")
        with open(REAL_COMPILED_MANIFEST, encoding="utf-8") as fh:
            manifest = json.load(fh)
        protected = [manifest.get("source")] + [
            os.path.join(os.path.dirname(REAL_COMPILED_MANIFEST),
                         p.get("background") or "")
            for p in manifest.get("pages", [])]
        before = {p: os.stat(p) for p in protected if p and os.path.isfile(p)}
        result = self.controller.export_fast(2, {
            "icc_profile": "Original", "export_jpg": True,
            "highlight_changes": True, "export_pdf": False, "export_tiff": False})
        self.assertTrue(result["ok"])
        self.assertEqual(result["pages_count"], 5)
        self.assertTrue(result["validation"]["ok"])
        for page in result["pages"]:
            self.assertTrue(os.path.isfile(page["normal_path"]))
        for p, st in before.items():
            now = os.stat(p)
            self.assertEqual((now.st_size, now.st_mtime_ns),
                             (st.st_size, st.st_mtime_ns))
        tl = {t["template_id"]: t for t in self.controller.traffic_light()}
        self.assertEqual(tl[2]["state"], "up_to_date")
        self.assertEqual(tl[2]["last_export"]["mode"], "fast")
        if self.app is not None:
            self.app.load_viewer(result["pages"], result["validation"],
                                 result.get("icc_final"))
            self.assertIsNotNone(self.app._photo)
            self.assertEqual(self.app.page_label_var.get(), "Pag 1 de 5")
            self.app.step_page(1)
            self.assertEqual(self.app.page_label_var.get(), "Pag 2 de 5")

    def test_photoshop_export_mocked(self):
        tid = 2
        trow = self.controller._template_row(tid)
        if not trow.get("file_path") or not os.path.exists(trow["file_path"]):
            self.skipTest("maestro .tif no disponible")

        def fake_export(master, db_path, template_id, out_dir, **kwargs):
            editable = os.path.join(out_dir, "carta_editable.tif")
            with open(editable, "wb") as fh:
                fh.write(b"fake-tiff")
            jpg_dir = os.path.join(out_dir, "jpg")
            os.makedirs(jpg_dir, exist_ok=True)
            with open(os.path.join(jpg_dir, "pag1_review.jpg"), "wb") as fh:
                fh.write(b"fake-jpg")
            return {"ok": True, "editable_tiff": editable, "manifest_path": None,
                    "verification": {"ok": True, "prices": {"changed": 3}},
                    "error": None}

        fake_ps = os.path.join(self.ws, "FakePhotoshop.exe")
        with open(fake_ps, "wb") as fh:
            fh.write(b"fake-ps")
        with mock.patch.object(self.controller, "_resolve_photoshop_exe", return_value=fake_ps), \
                mock.patch("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                           side_effect=fake_export) as m:
            result = self.controller.export_photoshop(tid, {})
        m.assert_called_once()
        self.assertTrue(result["ok"])
        self.assertTrue(os.path.isfile(result["editable_tiff_path"]))
        tl = {t["template_id"]: t for t in self.controller.traffic_light()}
        self.assertEqual(tl[tid]["state"], "up_to_date")
        self.assertEqual(tl[tid]["last_export"]["mode"], "photoshop")

    def test_viewer_with_synthetic_page(self):
        if self.app is None:
            self.skipTest("sin display disponible")
        from PIL import Image
        jpg = os.path.join(self.ws, "exports", "demo_Pag_01.jpg")
        os.makedirs(os.path.dirname(jpg), exist_ok=True)
        Image.new("RGB", (60, 80), "#ffffff").save(jpg)
        changes = jpg.replace("_Pag_01.jpg", "_Pag_01_cambios.jpg")
        Image.new("RGB", (60, 80), "#ffcccc").save(changes)
        self.app.load_viewer([{"page": 1, "normal_path": jpg, "changes_path": changes}],
                             {"ok": True}, "Coated FOGRA39")
        self.assertIsNotNone(self.app._photo)
        self.app.highlight_var.set(True)
        self.app.show_current_page()
        self.assertIsNotNone(self.app._photo)
        self.assertIn("OK", self.app.validation_var.get())
        pages = self.controller.export_pages_from_dir(os.path.dirname(jpg))
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0]["changes_path"], changes)

    def test_open_folder_guard(self):
        with self.assertRaises(safety.SafetyViolationError):
            self.controller.open_folder(os.path.dirname(ROOT))
        with mock.patch("os.startfile") as m:
            self.controller.open_folder(self.controller.exports_root)
        m.assert_called_once()

    def test_desktop_main_paths(self):
        from autocarta import desktop_main as DM
        ws, db = DM.resolve_paths(self.ws, self.db)
        self.assertEqual(ws, os.path.abspath(self.ws))
        self.assertEqual(db, os.path.abspath(self.db))
        default_ws, _ = DM.resolve_paths(None, None)
        self.assertEqual(default_ws, os.path.join(DM.base_dir(), "workspace"))
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", r"C:\Portable\AutoCarta.exe"):
            self.assertEqual(DM.base_dir(), r"C:\Portable")

    def test_ui_kpis_clipboard_and_viewer_aspect_ratio(self):
        if self.app is None:
            self.skipTest("sin display disponible")
        self.assertEqual(self.app.kpi_prices_active.get(), "160 de 160")
        self.assertEqual(self.app.kpi_exp_never.get(), "8")
        self.assertEqual(self.app.kpi_exp_icc.get(), "Coated FOGRA39")
        self.app.copy_changes_summary()
        clip = self.app.clipboard_get()
        self.assertIn("AutoCarta", clip)
        self.assertIn("Coated FOGRA39", clip)
        from PIL import Image
        jpg = os.path.join(self.ws, "exports", "ratio_Pag_01.jpg")
        os.makedirs(os.path.dirname(jpg), exist_ok=True)
        Image.new("RGB", (400, 800), "#ffffff").save(jpg)
        self.app.load_viewer([{"page": 1, "normal_path": jpg}], {"ok": True}, "Original")
        self.assertIsNotNone(self.app._photo)
        w, h = self.app._photo.width(), self.app._photo.height()
        self.assertAlmostEqual(w / h, 0.5, places=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)