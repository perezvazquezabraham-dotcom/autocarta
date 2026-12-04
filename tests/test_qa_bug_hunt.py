"""Fase 5E: pruebas adversariales de regresion (caza de bugs para la oficina).

Cubre los bugs reales encontrados y corregidos en la auditoria profunda sobre
los modulos activos (``desktop_main.py`` y ``safety.py``):
  * Modo frozen (sys.frozen): BD autocarta.sqlite junto al exe y creacion de
    esquema vacio listo.
  * Deteccion de Photoshop CC 2019 y variantes (resiste PermissionError).
  * Guardas de ``safety.py`` (escape ``..``, rutas vacias, acentos).
  * Auditoria estatica sobre ``safety.py`` y ``desktop_main.py`` (0 red,
    0 HKLM, escritura HKCU limitada exclusivamente a ``.autocarta``).

Ejecutar:
  python -m unittest tests/test_phase5_desktop_and_safety.py tests/test_qa_bug_hunt.py -v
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

from autocarta import desktop_main as DM
from autocarta import safety

ORIG_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")


def _tmp_workspace(prefix="autocarta_qa5e_"):
    tmp = tempfile.TemporaryDirectory(prefix=prefix, dir=ROOT)
    ws = os.path.join(tmp.name, "workspace")
    os.makedirs(os.path.join(ws, "data"), exist_ok=True)
    db = os.path.join(ws, "data", "mvc_bound_copy.sqlite")
    shutil.copy2(ORIG_DB, db)
    return tmp, ws, db


class TestFrozenPortablePaths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="autocarta_qa5e_frozen_", dir=ROOT)
        self.exe_dir = self.tmp.name
        self.exe = os.path.join(self.exe_dir, "AutoCarta.exe")

    def tearDown(self):
        self.tmp.cleanup()

    def _frozen(self):
        return (mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "executable", self.exe))

    def test_base_dir_and_default_workspace_frozen(self):
        p1, p2 = self._frozen()
        with p1, p2:
            self.assertEqual(DM.base_dir(), self.exe_dir)
            ws, db = DM.resolve_paths(None, None)
            self.assertEqual(ws, self.exe_dir)
            self.assertEqual(db, os.path.join(self.exe_dir, "data", "autocarta.sqlite"))

    def test_source_mode_default_unchanged(self):
        ws, _ = DM.resolve_paths(None, None)
        self.assertEqual(ws, os.path.join(DM.base_dir(), "workspace"))

    def test_ensure_db_creates_ready_empty_schema(self):
        db = os.path.join(self.exe_dir, "data", "autocarta.sqlite")
        self.assertFalse(os.path.exists(db))
        DM.ensure_db(db)
        self.assertTrue(os.path.isfile(db))
        conn = sqlite3.connect(db)
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            conn.close()
        for t in ("brands", "variants", "products", "product_prices",
                  "change_batches", "price_history", "templates", "blueprint_slots"):
            self.assertIn(t, tables)
        DM.ensure_db(db)

    def test_db_candidate_preference(self):
        data = os.path.join(self.exe_dir, "data")
        os.makedirs(data, exist_ok=True)
        p1, p2 = self._frozen()
        with p1, p2:
            DM.ensure_db(os.path.join(data, "mvc_bound.sqlite"))
            _, db = DM.resolve_paths(None, None)
            self.assertEqual(db, os.path.join(data, "mvc_bound.sqlite"))
            DM.ensure_db(os.path.join(data, "autocarta.sqlite"))
            _, db = DM.resolve_paths(None, None)
            self.assertEqual(db, os.path.join(data, "autocarta.sqlite"))


class TestPhotoshopDetection(unittest.TestCase):
    def test_detect_cc2019_and_variants(self):
        adobe = r"C:\Program Files\Adobe"
        entries = ["Adobe Photoshop CC 2019", "Photoshop CC 2019",
                   "Adobe After Effects 2026"]
        exes = {os.path.normcase(os.path.join(adobe, e, "Photoshop.exe"))
                for e in entries[:2]}
        real_listdir, real_isfile, real_isdir = os.listdir, os.path.isfile, os.path.isdir

        def fake_listdir(p):
            if os.path.normcase(str(p)) == os.path.normcase(adobe):
                return list(entries)
            return real_listdir(p)

        def fake_isfile(p):
            if os.path.normcase(str(p)) in exes:
                return True
            return real_isfile(p)

        def fake_isdir(p):
            if os.path.normcase(str(p)) == os.path.normcase(adobe):
                return True
            return real_isdir(p)

        with mock.patch.dict(os.environ):
            os.environ.pop("AUTOCARTA_PHOTOSHOP_EXE", None)
            with mock.patch("autocarta.safety.os.listdir", side_effect=fake_listdir), \
                    mock.patch("autocarta.safety.os.path.isfile", side_effect=fake_isfile), \
                    mock.patch("autocarta.safety.os.path.isdir", side_effect=fake_isdir):
                installs = safety.detect_photoshop_installations()
        pf = [i for i in installs if i["source"] == "program_files"]
        self.assertEqual({i["name"] for i in pf}, set(entries[:2]))
        self.assertTrue(all(i["year"] == 2019 and i["exists"] for i in pf))
        self.assertEqual(installs[0]["year"], 2019)

    def test_detect_survives_permission_error(self):
        adobe = r"C:\Program Files\Adobe"
        real_listdir = os.listdir

        def fake_listdir(p):
            if os.path.normcase(str(p)) == os.path.normcase(adobe):
                raise PermissionError(5, "Access denied")
            return real_listdir(p)

        with mock.patch("autocarta.safety.os.listdir", side_effect=fake_listdir):
            installs = safety.detect_photoshop_installations()
        self.assertIsInstance(installs, list)


class TestSafetyHardening(unittest.TestCase):
    def setUp(self):
        self.tmp, self.ws, self.db = _tmp_workspace()

    def tearDown(self):
        self.tmp.cleanup()

    def test_is_within_empty_paths_false(self):
        self.assertFalse(safety.is_within("", self.ws))
        self.assertFalse(safety.is_within("   ", self.ws))
        self.assertFalse(safety.is_within(os.path.join(self.ws, "x.txt"), ""))

    def test_write_escape_via_dotdot_blocked(self):
        with self.assertRaises(safety.SafetyViolationError):
            safety.assert_safe_write_path(
                os.path.join(self.ws, "..", "escape.txt"), [self.ws])

    def test_backup_with_accented_workspace(self):
        ws2 = os.path.join(self.tmp.name, "Teziutlán_ñ")
        backups = os.path.join(ws2, "backups")
        os.makedirs(backups, exist_ok=True)
        path = safety.auto_backup_db(self.db, backups)
        self.assertTrue(safety.is_within(path, backups))
        conn = sqlite3.connect(path)
        try:
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        finally:
            conn.close()


class TestStaticAndThreadAudit(unittest.TestCase):
    FORBIDDEN_ROOTS = {"http", "socket", "flask", "fastapi", "aiohttp", "uvicorn"}
    FORBIDDEN_CALLS = {"SetValue", "SetValueEx", "CreateKey", "CreateKeyEx"}
    HOST_PATTERN = re.compile(r"localhost|127\.0\.0\.1|0\.0\.0\.0|serve_forever|HTTPServer")

    def _files(self):
        return [
            os.path.join(ROOT, "autocarta", "safety.py"),
            os.path.join(ROOT, "autocarta", "desktop_main.py"),
        ]

    # Excepcion documentada y acotada: asociacion de archivos .autocarta
    # exclusivamente en HKCU (0 admin, 0 HKLM) dentro de desktop_main.py.
    ALLOWED_HKCU_REGISTRY_FN = ("desktop_main.py", "register_autocarta_association")
    ALLOWED_HKCU_SUBKEYS = (
        r"Software\Classes\.autocarta",
        r"Software\Classes\AutoCarta.Project",
        r"Software\Classes\AutoCarta.Project\shell\open\command",
    )

    def test_no_forbidden_imports_or_registry_or_hosts(self):
        for path in self._files():
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            tree = ast.parse(text, filename=path)
            self.assertNotIn("HKEY_LOCAL_MACHINE", text,
                             f"{path}: uso prohibido de HKEY_LOCAL_MACHINE")

            allowed_calls: set[int] = set()
            if os.path.basename(path) == self.ALLOWED_HKCU_REGISTRY_FN[0]:
                for fn in (n for n in ast.walk(tree)
                           if isinstance(n, ast.FunctionDef)
                           and n.name == self.ALLOWED_HKCU_REGISTRY_FN[1]):
                    for sub in ast.walk(fn):
                        if not (isinstance(sub, ast.Call)
                                and isinstance(sub.func, ast.Attribute)
                                and sub.func.attr in self.FORBIDDEN_CALLS):
                            continue
                        if sub.func.attr in ("CreateKey", "CreateKeyEx"):
                            self.assertGreaterEqual(
                                len(sub.args), 2,
                                f"{path}: {sub.func.attr} sin argumentos esperados")
                            root_arg, subkey_arg = sub.args[0], sub.args[1]
                            self.assertTrue(
                                isinstance(root_arg, ast.Attribute)
                                and root_arg.attr == "HKEY_CURRENT_USER",
                                f"{path}: {sub.func.attr} debe usar solo HKEY_CURRENT_USER")
                            self.assertTrue(
                                isinstance(subkey_arg, ast.Constant)
                                and subkey_arg.value in self.ALLOWED_HKCU_SUBKEYS,
                                f"{path}: subclave de registro no permitida: {ast.dump(subkey_arg)}")
                        allowed_calls.add(id(sub))

            for node in ast.walk(tree):
                mods = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mods = [node.module]
                for m in mods:
                    self.assertNotIn(m.split(".")[0], self.FORBIDDEN_ROOTS,
                                     f"{path}: importa prohibido {m}")
                    self.assertFalse(m.startswith("autocarta.ui"),
                                     f"{path}: importa la API HTTP {m}")
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in self.FORBIDDEN_CALLS and id(node) in allowed_calls:
                        continue
                    self.assertNotIn(node.func.attr, self.FORBIDDEN_CALLS,
                                     f"{path}: escritura de registro")
            self.assertIsNone(self.HOST_PATTERN.search(text),
                              f"{path}: contiene literal de red/puertos")


if __name__ == "__main__":
    unittest.main()
