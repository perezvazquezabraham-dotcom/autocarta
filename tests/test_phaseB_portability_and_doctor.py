"""Pruebas de Fase B: portabilidad, migraciones SQLite, doctor y respaldo.

Cubre:
  * Migracion v0/v1 -> v2 (PRAGMA user_version) con respaldo automatico y
    preservacion total de filas; BD reales e idempotencia.
  * sanitize_db_for_distribution / sanitize_compiled_dir_for_distribution:
    CERO rutas con letra de unidad y puerta check_determinism --scope portable.
  * rebind_masters_folder + resolve_template_path con file_path apuntando a
    una unidad inexistente (Z:\\missing\\...): nunca explota.
  * run_doctor + export_diagnostic_zip (JSON valido, sin .tif/.pdf).
  * backup_workspace_zip + restore_workspace_zip (roundtrip, zip-slip).
  * logging_setup rotativo idempotente.

Ejecutar: python -m pytest tests/test_phaseB_portability_and_doctor.py -v
"""
from __future__ import annotations

import glob
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from logging.handlers import RotatingFileHandler

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta import doctor, logging_setup, workspace
from autocarta.db import migrations
from autocarta.db.repository import CatalogRepository

ORIG_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
CD_SCRIPT = os.path.join(ROOT, "autocarta", "scripts", "check_determinism.py")
DRIVE = workspace.DRIVE_PATH_RE

LEGACY_TEMPLATES_SQL = """
CREATE TABLE templates (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    brand_id      INTEGER,
    variant_id    INTEGER,
    menu_type     TEXT,
    name          TEXT NOT NULL,
    file_path     TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);
"""


def _tmp():
    return tempfile.TemporaryDirectory(prefix="autocarta_test_b_", dir=ROOT)


def _close_log_handlers():
    logger = logging.getLogger("autocarta")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def _make_legacy_db(path, rows, version=1):
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_TEMPLATES_SQL)
    for name, file_path in rows:
        conn.execute("INSERT INTO templates(name,file_path,created_at) VALUES(?,?,?)",
                     (name, file_path, "2026-01-01T00:00:00+00:00"))
    conn.execute("PRAGMA user_version = %d" % version)
    conn.commit()
    conn.close()


def _db_hits(db_path):
    hits = []
    conn = sqlite3.connect("file:" + db_path.replace("\\", "/") + "?mode=ro", uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for t in tables:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(%s)" % t)]
            for row in conn.execute("SELECT * FROM %s" % t):
                for c, v in zip(cols, row):
                    if isinstance(v, str) and DRIVE.search(v):
                        hits.append((t, c, v))
    finally:
        conn.close()
    return hits


def _fake_compiled(src_dir, name="demo"):
    pkg = os.path.join(src_dir, name)
    os.makedirs(pkg, exist_ok=True)
    manifest = {
        "manifest_version": 1,
        "source": "F:/Descargas/Documentos/03-Auto-Carta/Comidas/carta demo.tif",
        "compiled_dir": "F:/Descargas/Documentos/03-Auto-Carta/autocarta/out/" + name,
        "template": {"id": 99, "name": "carta demo.tif",
                     "file_path": "F:\\Descargas\\Documentos\\03-Auto-Carta\\Comidas\\carta demo.tif"},
        "fonts_used": {"Futura-Bold": 2},
        "pages": [{"name": "Pag 1", "slug": "pag1",
                   "background": "pag1_bg_cmyk.tif",
                   "background_path": "F:/Descargas/Documentos/03-Auto-Carta/autocarta/out/"
                                      + name + "/pag1_bg_cmyk.tif",
                   "background_exists": True, "price_layers": []}],
    }
    with open(os.path.join(pkg, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False)
    with open(os.path.join(pkg, "pag1_bg_cmyk.tif"), "wb") as fh:
        fh.write(b"fake-cmyk-tiff" * 64)
    return pkg


def _walk_strings(obj):
    if isinstance(obj, dict):
        for v in obj.values():
            yield from _walk_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_strings(v)
    elif isinstance(obj, str):
        yield obj


class TestMigrations(unittest.TestCase):
    def setUp(self):
        self.tmp = _tmp()
        self.ws = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_v1_to_v2_preserves_rows_and_creates_backup(self):
        db = os.path.join(self.ws, "legacy.sqlite")
        rows = [("Carta A.tif", "F:\\Maestros\\Comidas\\Carta A.tif"),
                ("Carta B.psd", "Z:\\missing\\Carta B.psd"),
                ("Carta C.tif", "")]
        _make_legacy_db(db, rows, version=1)
        repo = CatalogRepository(db)
        try:
            self.assertEqual(migrations.get_schema_version(repo.conn), 2)
            cols = {r[1] for r in repo.conn.execute("PRAGMA table_info(templates)")}
            self.assertIn("file_name", cols)
            self.assertIn("rel_path", cols)
            got = repo.conn.execute(
                "SELECT name, file_path, file_name FROM templates ORDER BY id").fetchall()
            self.assertEqual(len(got), 3)
            self.assertEqual([tuple(r) for r in got],
                             [("Carta A.tif", "F:\\Maestros\\Comidas\\Carta A.tif", "Carta A.tif"),
                              ("Carta B.psd", "Z:\\missing\\Carta B.psd", "Carta B.psd"),
                              ("Carta C.tif", "", "Carta C.tif")])
        finally:
            repo.close()
        backups = glob.glob(db + ".v1_*.bak.sqlite")
        self.assertEqual(len(backups), 1)
        conn = sqlite3.connect(backups[0])
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            bcols = {r[1] for r in conn.execute("PRAGMA table_info(templates)")}
            self.assertNotIn("file_name", bcols)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM templates").fetchone()[0], 3)
        finally:
            conn.close()

    def test_reopen_is_idempotent_single_backup(self):
        db = os.path.join(self.ws, "legacy.sqlite")
        _make_legacy_db(db, [("Carta A.tif", "F:\\M\\Carta A.tif")], version=0)
        repo = CatalogRepository(db)
        repo.close()
        repo = CatalogRepository(db)
        try:
            self.assertEqual(migrations.get_schema_version(repo.conn), 2)
        finally:
            repo.close()
        self.assertEqual(len(glob.glob(db + ".v0_*.bak.sqlite")), 1)

    def test_memory_db_gets_v2_columns(self):
        repo = CatalogRepository(":memory:")
        try:
            self.assertEqual(migrations.get_schema_version(repo.conn), 2)
            cols = {r[1] for r in repo.conn.execute("PRAGMA table_info(templates)")}
            self.assertTrue({"file_name", "rel_path"} <= cols)
        finally:
            repo.close()

    def test_real_db_copy_migrates_without_touching_original(self):
        if not os.path.isfile(ORIG_DB):
            self.skipTest("BD real no disponible")
        before = os.stat(ORIG_DB)
        db = os.path.join(self.ws, "copy.sqlite")
        shutil.copy2(ORIG_DB, db)
        repo = CatalogRepository(db)
        try:
            self.assertEqual(migrations.get_schema_version(repo.conn), 2)
            self.assertEqual(repo.conn.execute("SELECT COUNT(*) FROM templates").fetchone()[0], 8)
            self.assertEqual(repo.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], 165)
            names = repo.conn.execute(
                "SELECT file_name FROM templates ORDER BY id").fetchall()
            self.assertTrue(all(r[0] for r in names))
        finally:
            repo.close()
        after = os.stat(ORIG_DB)
        self.assertEqual((before.st_size, before.st_mtime_ns),
                         (after.st_size, after.st_mtime_ns))


class TestSanitizeDb(unittest.TestCase):
    def setUp(self):
        self.tmp = _tmp()
        self.ws = self.tmp.name
        if not os.path.isfile(ORIG_DB):
            self.tmp.cleanup()
            self.skipTest("BD real no disponible")
        self.dst = os.path.join(self.ws, "data", "autocarta.sqlite")
        self.report = workspace.sanitize_db_for_distribution(ORIG_DB, self.dst)

    def tearDown(self):
        self.tmp.cleanup()

    def test_zero_drive_paths_and_names_preserved(self):
        self.assertEqual(self.report["schema_version"], 2)
        self.assertEqual(_db_hits(self.dst), [])
        jconn = sqlite3.connect(self.dst)
        try:
            self.assertEqual(jconn.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        finally:
            jconn.close()
        conn = sqlite3.connect(self.dst)
        conn.row_factory = sqlite3.Row
        orig = sqlite3.connect("file:" + ORIG_DB.replace("\\", "/") + "?mode=ro", uri=True)
        orig.row_factory = sqlite3.Row
        try:
            trows = conn.execute("SELECT * FROM templates ORDER BY id").fetchall()
            orows = orig.execute("SELECT * FROM templates ORDER BY id").fetchall()
            self.assertEqual(len(trows), 8)
            for t, o in zip(trows, orows):
                self.assertEqual(t["file_path"], "")
                self.assertEqual(t["file_name"], os.path.basename(o["file_path"]))
                self.assertTrue(not t["rel_path"] or not os.path.isabs(t["rel_path"]))
            for table in ("products", "product_prices", "blueprint_slots", "change_batches"):
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0],
                    orig.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0])
            meta = json.loads(conn.execute(
                "SELECT metadata_json FROM change_batches WHERE id=1").fetchone()[0])
            self.assertEqual(meta["file"], "Precios Carta 2027-MVC (12 %).xlsx")
        finally:
            conn.close()
            orig.close()

    def test_portable_gate_passes(self):
        portable = os.path.join(self.ws, "portable")
        os.makedirs(os.path.join(portable, "data"))
        shutil.copy2(self.dst, os.path.join(portable, "data", "autocarta.sqlite"))
        with open(os.path.join(portable, "config.json"), "w", encoding="utf-8") as fh:
            json.dump({"schema_version": 1, "masters_root": None}, fh)
        src_compiled = os.path.join(self.ws, "compiled_src")
        _fake_compiled(src_compiled)
        workspace.sanitize_compiled_dir_for_distribution(
            src_compiled, os.path.join(portable, "compiled"))
        from autocarta.scripts import check_determinism as CD
        res = CD.check_portable_no_local_paths(portable)
        self.assertTrue(res["ok"], res["failures"])


class TestSanitizeCompiled(unittest.TestCase):
    def setUp(self):
        self.tmp = _tmp()
        self.ws = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_manifest_relative_and_files_copied(self):
        src = os.path.join(self.ws, "src")
        pkg = _fake_compiled(src)
        dst = os.path.join(self.ws, "dst")
        report = workspace.sanitize_compiled_dir_for_distribution(src, dst)
        self.assertEqual(report["packages"], ["demo"])
        man_path = os.path.join(dst, "demo", "manifest.json")
        with open(man_path, encoding="utf-8") as fh:
            man = json.load(fh)
        self.assertNotIn("source", man)
        self.assertNotIn("compiled_dir", man)
        self.assertEqual(man["source_name"], "carta demo.tif")
        self.assertNotIn("file_path", man["template"])
        self.assertEqual(man["template"]["file_name"], "carta demo.tif")
        page = man["pages"][0]
        self.assertNotIn("background_path", page)
        self.assertEqual(page["background"], "pag1_bg_cmyk.tif")
        self.assertTrue(page["background_exists"])
        self.assertFalse(any(DRIVE.search(s) for s in _walk_strings(man)))
        with open(os.path.join(pkg, "pag1_bg_cmyk.tif"), "rb") as a, \
                open(os.path.join(dst, "demo", "pag1_bg_cmyk.tif"), "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_rebuild_idempotent_no_staging_left(self):
        src = os.path.join(self.ws, "src")
        _fake_compiled(src)
        dst = os.path.join(self.ws, "dst")
        workspace.sanitize_compiled_dir_for_distribution(src, dst)
        first = open(os.path.join(dst, "demo", "manifest.json"), encoding="utf-8").read()
        workspace.sanitize_compiled_dir_for_distribution(src, dst)
        second = open(os.path.join(dst, "demo", "manifest.json"), encoding="utf-8").read()
        self.assertEqual(first, second)
        self.assertFalse(os.path.exists(dst + ".tmp"))


class TestRebindResolve(unittest.TestCase):
    def setUp(self):
        self.tmp = _tmp()
        self.ws = os.path.join(self.tmp.name, "workspace")
        os.makedirs(os.path.join(self.ws, "data"))
        self.masters = os.path.join(self.tmp.name, "masters")
        subdir = os.path.join(self.masters, "Comidas")
        os.makedirs(subdir)
        self.master_file = os.path.join(subdir, "cartas comidas 2027-mvc (1-5).tif")
        with open(self.master_file, "wb") as fh:
            fh.write(b"fake-master")
        self.db = os.path.join(self.ws, "data", "autocarta.sqlite")
        repo = CatalogRepository(self.db)
        repo.conn.execute(
            "INSERT INTO templates(name,file_path,created_at) VALUES(?,?,?)",
            ("Cartas Comidas 2027-MVC (1-5).tif",
             "Z:\\missing\\Cartas Comidas 2027-MVC (1-5).tif",
             "2026-01-01T00:00:00+00:00"))
        repo.conn.commit()
        repo.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _row(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            return dict(conn.execute("SELECT * FROM templates WHERE id=1").fetchone())
        finally:
            conn.close()

    def test_rebind_stores_relpath_and_local_config(self):
        report = workspace.rebind_masters_folder(self.db, self.masters, self.ws)
        self.assertEqual(report["matched"], 1)
        self.assertEqual(report["templates"][0]["rel_path"],
                         "Comidas/cartas comidas 2027-mvc (1-5).tif")
        row = self._row()
        self.assertEqual(row["rel_path"], "Comidas/cartas comidas 2027-mvc (1-5).tif")
        self.assertEqual(row["file_name"], "Cartas Comidas 2027-MVC (1-5).tif")
        with open(os.path.join(self.ws, "config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        self.assertEqual(cfg["masters_root"], os.path.abspath(self.masters))
        self.assertFalse(DRIVE.search(row["rel_path"]))
        self.assertEqual(row["file_path"], "Z:\\missing\\Cartas Comidas 2027-MVC (1-5).tif")

    def test_resolve_linked_via_masters_root(self):
        workspace.rebind_masters_folder(self.db, self.masters, self.ws)
        res = workspace.resolve_template_path(self._row(), self.masters)
        self.assertEqual(res["status"], "linked")
        self.assertTrue(res["exists"])
        self.assertEqual(os.path.normcase(res["path"]), os.path.normcase(self.master_file))

    def test_resolve_missing_never_crashes(self):
        row = self._row()
        res = workspace.resolve_template_path(row)
        self.assertEqual(res["status"], "missing")
        self.assertFalse(res["exists"])
        res2 = workspace.resolve_template_path(row, r"Q:\no_existe_jamas")
        self.assertEqual(res2["status"], "missing")
        self.assertFalse(res2["exists"])

    def test_resolve_recursive_case_insensitive_without_relpath(self):
        row = self._row()
        row["rel_path"] = None
        row["file_name"] = "CARTAS COMIDAS 2027-MVC (1-5).TIF"
        res = workspace.resolve_template_path(row, self.masters)
        self.assertEqual(res["status"], "linked")
        self.assertEqual(os.path.normcase(res["path"]), os.path.normcase(self.master_file))

    def test_resolve_fallback_existing_file_path(self):
        row = self._row()
        row["file_path"] = self.master_file
        res = workspace.resolve_template_path(row)
        self.assertEqual(res["status"], "linked")
        self.assertTrue(res["exists"])


class TestDoctor(unittest.TestCase):
    def setUp(self):
        self.tmp = _tmp()
        self.ws = os.path.join(self.tmp.name, "workspace")
        os.makedirs(os.path.join(self.ws, "data"))
        if not os.path.isfile(ORIG_DB):
            self.tmp.cleanup()
            self.skipTest("BD real no disponible")
        workspace.sanitize_db_for_distribution(
            ORIG_DB, os.path.join(self.ws, "data", "autocarta.sqlite"))
        src_compiled = os.path.join(self.tmp.name, "compiled_src")
        _fake_compiled(src_compiled)
        workspace.sanitize_compiled_dir_for_distribution(
            src_compiled, os.path.join(self.ws, "compiled"))
        self.masters = os.path.join(self.tmp.name, "masters")
        os.makedirs(self.masters)
        conn = sqlite3.connect(os.path.join(self.ws, "data", "autocarta.sqlite"))
        try:
            names = [r[0] for r in conn.execute("SELECT file_name FROM templates")]
        finally:
            conn.close()
        for name in names:
            with open(os.path.join(self.masters, name), "wb") as fh:
                fh.write(b"fake")
        with open(os.path.join(self.ws, "config.json"), "w", encoding="utf-8") as fh:
            json.dump({"masters_root": self.masters}, fh)
        self.logger = logging_setup.setup_logging(self.ws)
        self.logger.info("hola desde las pruebas de Fase B")

    def tearDown(self):
        _close_log_handlers()
        self.tmp.cleanup()

    def test_run_doctor_structure(self):
        rep = doctor.run_doctor(self.ws)
        for key in ("ok", "warnings", "errors", "checks", "generated_at"):
            self.assertIn(key, rep)
        self.assertIsInstance(rep["ok"], bool)
        by_name = {c["name"]: c for c in rep["checks"]}
        for name in ("os", "disk_space", "sqlite_db", "fonts", "photoshop",
                     "webview2_runtime", "compiled_portability", "psf_runtime_signature"):
            self.assertIn(name, by_name)
        self.assertEqual(by_name["sqlite_db"]["status"], "ok")
        self.assertEqual(by_name["sqlite_db"]["templates_linked"], 8)
        self.assertEqual(by_name["sqlite_db"]["templates_missing"], 0)
        self.assertEqual(by_name["compiled_portability"]["status"], "ok")
        self.assertEqual(by_name["psf_runtime_signature"]["status"], "info")

    def test_diagnostic_zip_lightweight_and_valid(self):
        out_zip = os.path.join(self.ws, "diag.zip")
        res = doctor.export_diagnostic_zip(self.ws, out_zip)
        self.assertTrue(os.path.isfile(out_zip))
        with zipfile.ZipFile(out_zip) as zf:
            names = zf.namelist()
            self.assertIn("doctor_report.json", names)
            self.assertIn("template_link_summary.json", names)
            self.assertIn("logs/autocarta.log", names)
            self.assertFalse(any(n.lower().endswith((".tif", ".tiff", ".pdf")) for n in names))
            report = json.loads(zf.read("doctor_report.json").decode("utf-8"))
            summary = json.loads(zf.read("template_link_summary.json").decode("utf-8"))
        self.assertIsInstance(report["ok"], bool)
        self.assertEqual(len(summary["templates"]), 8)
        self.assertEqual(res["report"]["workspace"], os.path.abspath(self.ws))

    def test_doctor_empty_workspace_no_crash(self):
        empty = os.path.join(self.tmp.name, "vacio")
        os.makedirs(empty)
        rep = doctor.run_doctor(empty)
        by_name = {c["name"]: c for c in rep["checks"]}
        self.assertEqual(by_name["sqlite_db"]["status"], "warning")
        self.assertIsInstance(rep["ok"], bool)


class TestBackupRestore(unittest.TestCase):
    def setUp(self):
        self.tmp = _tmp()
        self.ws = os.path.join(self.tmp.name, "workspace")
        os.makedirs(os.path.join(self.ws, "data"))
        self.db = os.path.join(self.ws, "data", "autocarta.sqlite")
        repo = CatalogRepository(self.db)
        repo.ensure_brand("MVC", "Mi Viejo Pueblito")
        repo.conn.execute(
            "INSERT INTO templates(name,file_path,file_name,created_at) VALUES(?,?,?,?)",
            ("Carta X.tif", "", "Carta X.tif", "2026-01-01T00:00:00+00:00"))
        repo.conn.commit()
        repo.close()
        self.cfg = {"masters_root": "X:\\Maestros", "brand": "MVC"}
        with open(os.path.join(self.ws, "config.json"), "w", encoding="utf-8") as fh:
            json.dump(self.cfg, fh)
        pkg = os.path.join(self.ws, "compiled", "demo")
        os.makedirs(pkg)
        self.manifest = {"manifest_version": 1, "pages": [
            {"name": "Pag 1", "background": "pag1_bg_cmyk.tif"}]}
        with open(os.path.join(pkg, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(self.manifest, fh)
        with open(os.path.join(pkg, "pag1_bg_cmyk.tif"), "wb") as fh:
            fh.write(b"heavy-tiff" * 1024)

    def tearDown(self):
        self.tmp.cleanup()

    def test_roundtrip_without_tiffs(self):
        out_zip = os.path.join(self.tmp.name, "backup.zip")
        report = workspace.backup_workspace_zip(self.ws, out_zip)
        self.assertIn("data/autocarta.sqlite", report["entries"])
        self.assertIn("config.json", report["entries"])
        self.assertIn("compiled/demo/manifest.json", report["entries"])
        self.assertFalse(any(n.endswith(".tif") for n in report["entries"]))
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM templates")
        conn.commit()
        conn.close()
        with open(os.path.join(self.ws, "config.json"), "w", encoding="utf-8") as fh:
            fh.write("{}")
        os.remove(os.path.join(self.ws, "compiled", "demo", "manifest.json"))
        result = workspace.restore_workspace_zip(out_zip, self.ws)
        self.assertIn("data/autocarta.sqlite", result["restored"])
        conn = sqlite3.connect(self.db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM templates").fetchone()[0], 1)
        finally:
            conn.close()
        with open(os.path.join(self.ws, "config.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), self.cfg)
        with open(os.path.join(self.ws, "compiled", "demo", "manifest.json"),
                  encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), self.manifest)

    def test_include_tiffs_roundtrip(self):
        out_zip = os.path.join(self.tmp.name, "backup_full.zip")
        report = workspace.backup_workspace_zip(self.ws, out_zip, include_tiffs=True)
        self.assertIn("compiled/demo/pag1_bg_cmyk.tif", report["entries"])
        ws2 = os.path.join(self.tmp.name, "restaurado")
        workspace.restore_workspace_zip(out_zip, ws2)
        with open(os.path.join(ws2, "compiled", "demo", "pag1_bg_cmyk.tif"), "rb") as fh:
            self.assertEqual(fh.read(), b"heavy-tiff" * 1024)

    def test_zip_slip_entries_rejected(self):
        evil = os.path.join(self.tmp.name, "evil.zip")
        with zipfile.ZipFile(evil, "w") as zf:
            zf.writestr("../evil.txt", "x")
            zf.writestr("C:/evil.txt", "x")
            zf.writestr("compiled/../../evil.txt", "x")
            zf.writestr("config.json", json.dumps(self.cfg))
        result = workspace.restore_workspace_zip(evil, self.ws)
        self.assertEqual(result["restored"], ["config.json"])
        self.assertEqual(len(result["skipped"]), 3)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "evil.txt")))


class TestLogging(unittest.TestCase):
    def setUp(self):
        self.tmp = _tmp()
        self.ws = self.tmp.name

    def tearDown(self):
        _close_log_handlers()
        self.tmp.cleanup()

    def test_rotating_idempotent_utf8(self):
        logger = logging_setup.setup_logging(self.ws)
        count = len(logger.handlers)
        again = logging_setup.setup_logging(self.ws)
        self.assertIs(again, logger)
        self.assertEqual(len(logger.handlers), count)
        handler = logger.handlers[-1]
        self.assertIsInstance(handler, RotatingFileHandler)
        self.assertEqual(handler.maxBytes, 2 * 1024 * 1024)
        self.assertEqual(handler.backupCount, 3)
        self.assertEqual(handler.encoding, "utf-8")
        logger.info("mensaje de prueba Fase B — áéíóú")
        handler.flush()
        log_path = os.path.join(self.ws, "logs", "autocarta.log")
        self.assertTrue(os.path.isfile(log_path))
        with open(log_path, encoding="utf-8") as fh:
            self.assertIn("mensaje de prueba Fase B — áéíóú", fh.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)