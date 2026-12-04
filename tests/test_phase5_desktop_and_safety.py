"""Pruebas de Fase 5A: guardia de seguridad ``autocarta/safety.py``.

Cubre:
  * Guardas duras de ``autocarta/safety.py`` (escritura/borrado/backup/Photoshop).
  * Auditoria estatica: 0 sockets / 0 localhost / 0 escritura de registro en
    ``autocarta/safety.py``.

Ejecutar: py -3.14 -m unittest tests/test_phase5_desktop_and_safety.py -v
"""
from __future__ import annotations

import ast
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

ORIG_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
MASTER_COMIDAS = os.path.join(os.path.dirname(ROOT), "Comidas",
                              "Cartas Comidas 2027-MVC (1-5).tif")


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

    def _safety_files(self):
        return [os.path.join(ROOT, "autocarta", "safety.py")]

    def test_no_forbidden_imports(self):
        for path in self._safety_files():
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
        for path in self._safety_files():
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=path)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    self.assertNotIn(node.func.attr, self.FORBIDDEN_CALLS,
                                     f"{path}: escritura de registro {node.func.attr}")

    def test_no_host_literals(self):
        for path in self._safety_files():
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            self.assertIsNone(self.HOST_PATTERN.search(text),
                              f"{path}: contiene literal de red/puertos")


if __name__ == "__main__":
    unittest.main()
