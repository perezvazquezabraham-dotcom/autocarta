"""Fase 5E: pruebas adversariales de regresion (caza de bugs para la oficina).

Cubre los bugs reales encontrados y corregidos en la auditoria profunda:
  * Entradas sucias de precio ("$195", " 195 ", "195,50", "-50", "abc", "").
  * Producto duplicado (ValueError humano, no sqlite3.IntegrityError crudo).
  * Double-rollback con mensaje claro en espanol.
  * Excel corrupto / bloqueado (PermissionError) / vacio -> mensajes humanos.
  * manifest.json movido de unidad (F: -> carpeta portable simulada): fallback
    de background_path y source cross-drive sin crash.
  * Modo frozen (sys.frozen / sys._MEIPASS): BD autocarta.sqlite junto al exe,
    creacion de BD vacia lista, ICC y JSX portables.
  * Photoshop CC 2019 (deteccion de variantes), exe configurado inyectado al
    puente, dialogo claro si Photoshop ya esta abierto, re-ubicacion del .tif.
  * Thread-safety de tkinter (worker -> queue.Queue -> poll en hilo principal),
    cierre con tarea en curso, doble clic en cabecera/espacio vacío del
    Treeview, visor robusto.
  * Guardas de safety.py y auditoria estatica (0 red, 0 registro, 0 localhost).

Ejecutar:
  python -m unittest tests/test_phase5_desktop_and_safety.py tests/test_qa_bug_hunt.py -v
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
import time
import types
import unittest
import zipfile
from decimal import Decimal
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta import safety
from autocarta import desktop_main as DM
from autocarta.db import status as DBS
from autocarta.db.repository import CatalogRepository
from autocarta.desktop import settings as S
from autocarta.desktop.app import DesktopController, _human_error

ORIG_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
REAL_COMPILED_DIR = os.path.join(ROOT, "out", "phase3", "compiled", "comidas_1_5")
REAL_ICC = os.path.join(ROOT, "autocarta", "assets", "icc", "Coated_FOGRA39.icc")


def _tmp_workspace(prefix="autocarta_qa5e_"):
    tmp = tempfile.TemporaryDirectory(prefix=prefix, dir=ROOT)
    ws = os.path.join(tmp.name, "workspace")
    os.makedirs(os.path.join(ws, "data"), exist_ok=True)
    db = os.path.join(ws, "data", "mvc_bound_copy.sqlite")
    shutil.copy2(ORIG_DB, db)
    return tmp, ws, db


def _close_conn(db):
    conn = sqlite3.connect(db)
    try:
        return conn
    except Exception:
        conn.close()
        raise


class TestPriceInputParsing(unittest.TestCase):
    def test_clean_human_inputs(self):
        cases = {"$195": "195", " 195 ": "195", "$ 195": "195",
                 "195,50": "195.50", "1,234.56": "1234.56",
                 "195.50": "195.50", "0": "0", "$195 MXN": "195"}
        for raw, expected in cases.items():
            self.assertEqual(DBS.parse_price_input(raw), Decimal(expected), msg=raw)

    def test_reject_dirty_inputs(self):
        for raw in ("abc", "", "   ", "-50", "-$10", "NaN", "Infinity", "195x"):
            with self.assertRaises(ValueError, msg=raw):
                DBS.parse_price_input(raw)

    def test_negative_message_is_spanish(self):
        with self.assertRaises(ValueError) as ctx:
            DBS.parse_price_input("-10")
        self.assertIn("negativo", str(ctx.exception))

    def test_allow_negative_for_bulk(self):
        self.assertEqual(DBS.parse_price_input("-10", allow_negative=True),
                         Decimal("-10"))
        self.assertEqual(DBS.parse_price_input("$-5", allow_negative=True),
                         Decimal("-5"))

    def test_decimal_and_numbers_passthrough(self):
        self.assertEqual(DBS.parse_price_input(Decimal("12.5")), Decimal("12.5"))
        self.assertEqual(DBS.parse_price_input(195), Decimal("195"))
        self.assertEqual(DBS.parse_price_input(195.5), Decimal("195.5"))


class TestDirtyPriceEdits(unittest.TestCase):
    def setUp(self):
        self.orig_stat = os.stat(ORIG_DB)
        self.tmp, self.ws, self.db = _tmp_workspace()
        self.controller = DesktopController(self.db, self.ws)
        self.row = self.controller.prices_rows()[0]

    def tearDown(self):
        self.tmp.cleanup()
        st = os.stat(ORIG_DB)
        self.assertEqual((st.st_size, st.st_mtime_ns),
                         (self.orig_stat.st_size, self.orig_stat.st_mtime_ns))

    def _final(self):
        return next(r for r in self.controller.prices_rows()
                    if r["id"] == self.row["id"])["final_price"]

    def test_edit_with_dollar_and_spaces(self):
        old = self._final()
        first = self.controller.edit_price(self.row["id"], "$195")
        self.assertEqual(first["new_price"], "195")
        second = self.controller.edit_price(self.row["id"], " 195 ")
        self.assertEqual(second["new_price"], "195")
        self.controller.rollback(second["batch_id"])
        self.controller.rollback(first["batch_id"])
        self.assertEqual(self._final(), old)

    def test_edit_with_comma_decimal(self):
        result = self.controller.edit_price(self.row["id"], "195,50")
        self.assertEqual(result["new_price"], "196")

    def test_edit_negative_rejected_no_write(self):
        old = self._final()
        with self.assertRaises(ValueError) as ctx:
            self.controller.edit_price(self.row["id"], "-50")
        self.assertIn("negativo", str(ctx.exception))
        self.assertEqual(self._final(), old)

    def test_edit_text_rejected_no_write(self):
        old = self._final()
        for raw in ("abc", "", "$"):
            with self.assertRaises(ValueError, msg=raw):
                self.controller.edit_price(self.row["id"], raw)
        self.assertEqual(self._final(), old)

    def test_bulk_preview_accepts_negative_delta(self):
        report = self.controller.bulk_preview(delta=Decimal("-5"))
        self.assertTrue(report["dry_run"])
        self.assertIsNone(report["batch_id"])


class TestDuplicateAndRollback(unittest.TestCase):
    def setUp(self):
        self.orig_stat = os.stat(ORIG_DB)
        self.tmp, self.ws, self.db = _tmp_workspace()
        self.controller = DesktopController(self.db, self.ws)

    def tearDown(self):
        self.tmp.cleanup()
        st = os.stat(ORIG_DB)
        self.assertEqual((st.st_size, st.st_mtime_ns),
                         (self.orig_stat.st_size, self.orig_stat.st_mtime_ns))

    def test_duplicate_product_human_error(self):
        self.controller.create_product(
            "comidas", "QA 5E", "Platillo Duplicado QA", prices_by_variant={"Puebla": "90"})
        with self.assertRaises(ValueError) as ctx:
            self.controller.create_product(
                "comidas", "QA 5E", "Platillo Duplicado QA",
                prices_by_variant={"Puebla": "95"})
        self.assertIn("Ya existe", str(ctx.exception))

    def test_integrity_error_converted_to_value_error(self):
        self.controller.create_product(
            "comidas", "QA 5E", "Platillo Race QA", prices_by_variant={"Puebla": "90"})
        conn = sqlite3.connect(self.db)
        try:
            before = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        finally:
            conn.close()
        with mock.patch.object(CatalogRepository, "get_product", return_value=None):
            with self.assertRaises(ValueError) as ctx:
                self.controller.create_product(
                    "comidas", "QA 5E", "Platillo Race QA",
                    prices_by_variant={"Puebla": "95"})
        self.assertIn("Ya existe", str(ctx.exception))
        conn = sqlite3.connect(self.db)
        try:
            after = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(before, after)

    def test_double_rollback_human_error(self):
        row = self.controller.prices_rows()[0]
        result = self.controller.edit_price(row["id"], "999")
        self.controller.rollback(result["batch_id"])
        with self.assertRaises(ValueError) as ctx:
            self.controller.rollback(result["batch_id"])
        self.assertIn("dos veces", str(ctx.exception))
        restored = next(r for r in self.controller.prices_rows()
                        if r["id"] == row["id"])["final_price"]
        self.assertEqual(restored, row["final_price"])

    def test_create_product_with_dirty_prices(self):
        out = self.controller.create_product(
            "comidas", "QA 5E", "Consomé de Niños QA",
            prices_by_variant={"Puebla": "$195", "Teziutlán": "195,50"})
        self.assertEqual(out["prices_by_variant"]["Puebla"]["final_price"], "195")
        self.assertEqual(out["prices_by_variant"]["Teziutlán"]["final_price"], "196")
        rows = self.controller.prices_rows(q="consomé")
        self.assertTrue(any(r["display_name"] == "Consomé de Niños QA" for r in rows))
        with self.assertRaises(ValueError):
            self.controller.create_product(
                "comidas", "QA 5E", "Precio Negativo QA",
                prices_by_variant={"Puebla": "-10"})


class TestExcelHumanErrors(unittest.TestCase):
    def setUp(self):
        self.orig_stat = os.stat(ORIG_DB)
        self.tmp, self.ws, self.db = _tmp_workspace()
        self.controller = DesktopController(self.db, self.ws)

    def tearDown(self):
        self.tmp.cleanup()
        st = os.stat(ORIG_DB)
        self.assertEqual((st.st_size, st.st_mtime_ns),
                         (self.orig_stat.st_size, self.orig_stat.st_mtime_ns))

    def test_corrupt_xlsx_human_message(self):
        bad = os.path.join(self.ws, "corrupto.xlsx")
        with open(bad, "wb") as fh:
            fh.write(b"esto no es un archivo excel")
        with self.assertRaises(zipfile.BadZipFile):
            self.controller.excel_preview(bad)
        msg = _human_error(zipfile.BadZipFile("File is not a zip file"))
        self.assertIn("dañado", msg)
        self.assertIn("Excel", msg)

    def test_locked_xlsx_human_message(self):
        locked = os.path.join(self.ws, "bloqueado.xlsx")
        with open(locked, "wb") as fh:
            fh.write(b"x")
        with mock.patch("autocarta.excel.importer.load_workbook",
                        side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(PermissionError):
                self.controller.excel_preview(locked)
        msg = _human_error(PermissionError(13, "Permission denied"))
        self.assertIn("Excel", msg)
        self.assertIn("inténtalo de nuevo", msg)

    def test_empty_xlsx_reports_zero(self):
        from openpyxl import Workbook
        empty = os.path.join(self.ws, "vacio.xlsx")
        wb = Workbook()
        wb.save(empty)
        report = self.controller.excel_preview(empty)
        self.assertEqual(report["total_products"], 0)
        self.assertEqual(report["entries"], [])

    def test_missing_xlsx_human_message(self):
        with self.assertRaises(FileNotFoundError):
            self.controller.excel_preview(os.path.join(self.ws, "no_existe.xlsx"))
        self.assertIn("No se encontró",
                      _human_error(FileNotFoundError("no existe")))


class TestManifestMovedToOffice(unittest.TestCase):
    """manifest.json compilado en F: llevado a otra carpeta/unidad (oficina)."""

    def setUp(self):
        if not os.path.isdir(REAL_COMPILED_DIR):
            self.skipTest("paquete compilado real no disponible")
        self.orig_stat = os.stat(ORIG_DB)
        self.tmp, self.ws, self.db = _tmp_workspace()
        self.compiled = os.path.join(self.ws, "compiled", "comidas_1_5")
        shutil.copytree(REAL_COMPILED_DIR, self.compiled)
        mpath = os.path.join(self.compiled, "manifest.json")
        with open(mpath, encoding="utf-8") as fh:
            manifest = json.load(fh)
        for p in manifest.get("pages", []):
            p["background_path"] = (
                "F:/RUTA_VIEJA_DESARROLLO/compiled/comidas_1_5/" + p["background"])
        manifest["source"] = "C:/Users/oficina/Desktop/AutoCarta_VIEJO/maestros/carta.tif"
        with open(mpath, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=1)
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute("SELECT metadata_json FROM templates WHERE id=2").fetchone()
            meta = json.loads(row[0] or "{}")
            meta["compiled_manifest"] = "F:/RUTA_VIEJA_DESARROLLO/compiled/comidas_1_5/manifest.json"
            conn.execute("UPDATE templates SET metadata_json=? WHERE id=2",
                         (json.dumps(meta, ensure_ascii=False),))
            conn.commit()
        finally:
            conn.close()
        self.controller = DesktopController(self.db, self.ws)

    def tearDown(self):
        self.tmp.cleanup()
        st = os.stat(ORIG_DB)
        self.assertEqual((st.st_size, st.st_mtime_ns),
                         (self.orig_stat.st_size, self.orig_stat.st_mtime_ns))

    def test_manifest_found_by_scan_not_stale_path(self):
        trow = self.controller._template_row(2)
        meta = json.loads(trow.get("metadata_json") or "{}")
        mpath = self.controller._find_compiled_manifest(meta, 2, trow.get("file_path"))
        self.assertIsNotNone(mpath)
        self.assertTrue(mpath.startswith(os.path.abspath(self.ws)))

    def test_fast_export_with_relocated_backgrounds(self):
        result = self.controller.export_fast(2, {
            "icc_profile": "Original", "export_jpg": True,
            "highlight_changes": False, "export_pdf": False, "export_tiff": False})
        self.assertTrue(result["ok"])
        self.assertEqual(result["pages_count"], 5)
        self.assertTrue(result["validation"]["ok"])
        for page in result["pages"]:
            self.assertTrue(os.path.isfile(page["normal_path"]))
        tl = {t["template_id"]: t for t in self.controller.traffic_light()}
        self.assertEqual(tl[2]["state"], "up_to_date")

    def test_missing_background_human_error(self):
        mpath = os.path.join(self.compiled, "manifest.json")
        with open(mpath, encoding="utf-8") as fh:
            manifest = json.load(fh)
        victim = os.path.join(self.compiled, manifest["pages"][0]["background"])
        os.remove(victim)
        with self.assertRaises(RuntimeError) as ctx:
            self.controller.export_fast(2, {
                "icc_profile": "Original", "export_jpg": True,
                "highlight_changes": False, "export_pdf": False, "export_tiff": False})
        self.assertIn("Fondo compilado faltante", str(ctx.exception))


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

    def test_empty_db_controller_starts_clean(self):
        ws = os.path.join(self.exe_dir, "portable")
        db = os.path.join(ws, "data", "autocarta.sqlite")
        DM.ensure_db(db)
        controller = DesktopController(db, ws)
        self.assertEqual(controller.prices_rows(), [])
        self.assertEqual(controller.matrix()["rows"], [])
        self.assertEqual(controller.templates(), [])
        self.assertEqual(controller.traffic_light(), [])
        self.assertEqual(controller.batches(), [])

    def test_frozen_compiled_root_is_portable(self):
        ws = os.path.join(self.exe_dir, "portable")
        db = os.path.join(ws, "data", "autocarta.sqlite")
        DM.ensure_db(db)
        p1, p2 = self._frozen()
        with p1, p2:
            controller = DesktopController(db, ws)
            self.assertEqual(controller.compiled_root, os.path.join(ws, "compiled"))

    def test_icc_fallback_portable_and_meipass(self):
        ws = os.path.join(self.exe_dir, "portable")
        db = os.path.join(ws, "data", "autocarta.sqlite")
        DM.ensure_db(db)
        controller = DesktopController(db, ws)
        with open(REAL_ICC, "rb") as fh:
            real_bytes = fh.read()
        icc_dir = os.path.join(self.exe_dir, "assets", "icc")
        os.makedirs(icc_dir, exist_ok=True)
        shutil.copy2(REAL_ICC, os.path.join(icc_dir, "Coated_FOGRA39.icc"))
        p1, p2 = self._frozen()
        with p1, p2, mock.patch("autocarta.exporter.icc_profiles.load_icc_bytes",
                                side_effect=FileNotFoundError("no encontrado")):
            data, name = controller._resolve_icc("Coated FOGRA39")
            self.assertEqual(data, real_bytes)
            self.assertTrue(name)
        mp = os.path.join(self.exe_dir, "meipass")
        mp_icc = os.path.join(mp, "autocarta", "assets", "icc")
        os.makedirs(mp_icc, exist_ok=True)
        shutil.copy2(REAL_ICC, os.path.join(mp_icc, "Coated_FOGRA39.icc"))
        shutil.rmtree(icc_dir)
        with p1, p2, mock.patch.object(sys, "_MEIPASS", mp, create=True), \
                mock.patch("autocarta.exporter.icc_profiles.load_icc_bytes",
                           side_effect=FileNotFoundError("no encontrado")):
            data, _ = controller._resolve_icc("Coated FOGRA39")
            self.assertEqual(data, real_bytes)

    def test_icc_missing_everywhere_human_error(self):
        ws = os.path.join(self.exe_dir, "portable")
        db = os.path.join(ws, "data", "autocarta.sqlite")
        DM.ensure_db(db)
        controller = DesktopController(db, ws)
        with mock.patch("autocarta.exporter.icc_profiles.load_icc_bytes",
                        side_effect=FileNotFoundError("no encontrado")), \
                mock.patch("autocarta.desktop.app._portable_icc_dirs",
                           return_value=[os.path.join(ws, "no_existe")]):
            with self.assertRaises(FileNotFoundError) as ctx:
                controller._resolve_icc("Coated FOGRA39")
        self.assertIn("assets/icc", str(ctx.exception))

    def test_jsx_fallback_portable(self):
        ws = os.path.join(self.exe_dir, "portable")
        db = os.path.join(ws, "data", "autocarta.sqlite")
        DM.ensure_db(db)
        controller = DesktopController(db, ws)
        jsx_dir = os.path.join(ws, "assets", "jsx")
        os.makedirs(jsx_dir, exist_ok=True)
        jsx = os.path.join(jsx_dir, "batch_update.jsx")
        with open(jsx, "w", encoding="utf-8") as fh:
            fh.write("// fake")
        self.assertEqual(controller._find_portable_jsx("batch_update.jsx"),
                         os.path.abspath(jsx))
        self.assertIsNone(controller._find_portable_jsx("inexistente.jsx"))


class TestPhotoshopIntegration(unittest.TestCase):
    def setUp(self):
        self.orig_stat = os.stat(ORIG_DB)
        self.tmp, self.ws, self.db = _tmp_workspace()
        self.controller = DesktopController(self.db, self.ws)
        self.master = os.path.join(self.ws, "maestros", "carta_movida.tif")
        os.makedirs(os.path.dirname(self.master), exist_ok=True)
        with open(self.master, "wb") as fh:
            fh.write(b"fake-tiff")
        self.controller.relocate_master(2, self.master)
        self.fake_exe = os.path.join(self.ws, "tools", "Photoshop.exe")
        os.makedirs(os.path.dirname(self.fake_exe), exist_ok=True)
        with open(self.fake_exe, "wb") as fh:
            fh.write(b"fake-exe")
        self.controller.settings["photoshop_exe"] = self.fake_exe

    def tearDown(self):
        self.tmp.cleanup()
        st = os.stat(ORIG_DB)
        self.assertEqual((st.st_size, st.st_mtime_ns),
                         (self.orig_stat.st_size, self.orig_stat.st_mtime_ns))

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

    def test_configured_exe_and_jsx_injected_into_bridge(self):
        from autocarta.engines import photoshop_bridge as PB
        jsx_dir = os.path.join(self.ws, "assets", "jsx")
        os.makedirs(jsx_dir, exist_ok=True)
        portable_jsx = os.path.join(jsx_dir, "batch_update.jsx")
        with open(portable_jsx, "w", encoding="utf-8") as fh:
            fh.write("// fake")
        orig_run = PB.run_photoshop_job

        def fake_export(master, db_path, tid, out_dir, **kwargs):
            PB.run_photoshop_job(
                {}, out_dir,
                script_path=os.path.join(out_dir, "ruta_vieja", "batch_update.jsx"),
                sentinel_path=os.path.join(out_dir, "ps_batch_result.json"))
            return {"ok": True, "editable_tiff": None, "manifest_path": None,
                    "verification": {"ok": True, "prices": {"changed": 0}},
                    "error": None}

        with mock.patch("autocarta.engines.photoshop_bridge.run_photoshop_job",
                        return_value={"ok": True, "runner": {"status": "ok"}}) as run_mock, \
                mock.patch("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                           side_effect=fake_export):
            result = self.controller.export_photoshop(2, {})
        self.assertTrue(result["ok"])
        run_mock.assert_called_once()
        kwargs = run_mock.call_args.kwargs
        self.assertEqual(kwargs["exe"], self.fake_exe)
        self.assertEqual(kwargs["script_path"], os.path.abspath(portable_jsx))
        self.assertIs(PB.run_photoshop_job, orig_run)

    def test_photoshop_already_open_human_error(self):
        with mock.patch("autocarta.engines.photoshop_bridge.run_photoshop_job") as run_mock, \
                mock.patch("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                           side_effect=RuntimeError(
                               "Ya hay un Photoshop.exe en ejecucion (pids [999])")):
            with self.assertRaises(RuntimeError) as ctx:
                self.controller.export_photoshop(2, {})
        self.assertIn("Cierra Photoshop primero", str(ctx.exception))
        self.assertIn("nunca cierra tu Photoshop abierto", str(ctx.exception))
        run_mock.assert_not_called()

    def test_missing_master_points_to_relocate_button(self):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE templates SET file_path=? WHERE id=3",
                         (r"F:\RUTA_VIEJA\carta.tif",))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(RuntimeError) as ctx:
            self.controller.export_photoshop(3, {})
        self.assertIn("Ubicar .tif maestro", str(ctx.exception))

    def test_no_photoshop_found_human_error(self):
        self.controller.settings["photoshop_exe"] = ""
        with mock.patch("autocarta.desktop.app.safety.detect_photoshop_installations",
                        return_value=[]):
            with self.assertRaises(RuntimeError) as ctx:
                self.controller.export_photoshop(2, {})
        self.assertIn("Configuración", str(ctx.exception))

    def test_relocate_master_validation_and_persistence(self):
        with self.assertRaises(ValueError):
            self.controller.relocate_master(2, os.path.join(self.ws, "no_existe.tif"))
        txt = os.path.join(self.ws, "maestros", "carta.txt")
        with open(txt, "w", encoding="utf-8") as fh:
            fh.write("x")
        with self.assertRaises(ValueError):
            self.controller.relocate_master(2, txt)
        out = self.controller.relocate_master(2, self.master)
        self.assertEqual(out["file_path"], os.path.abspath(self.master))
        self.assertEqual(self.controller._template_row(2)["file_path"],
                         os.path.abspath(self.master))
        with self.assertRaises(ValueError):
            self.controller.relocate_master(9999, self.master)


class TestSettingsCorrupt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="autocarta_qa5e_cfg_", dir=ROOT)
        self.ws = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def _write_cfg(self, text):
        with open(os.path.join(self.ws, S.CONFIG_FILENAME), "w",
                  encoding="utf-8") as fh:
            fh.write(text)

    def test_invalid_json_falls_back_to_defaults(self):
        self._write_cfg("{esto no es json valido")
        cfg = S.load_settings(self.ws)
        self.assertEqual(cfg["icc_profile"], S.DEFAULT_ICC)
        self.assertEqual(cfg["rounding_rule"], S.DEFAULT_RULE)
        self.assertTrue(safety.is_within(cfg["exports_dir"], self.ws))

    def test_wrong_types_sanitized(self):
        self._write_cfg(json.dumps({
            "photoshop_exe": 123, "rounding_rule": "regla_inventada",
            "exports_dir": None, "brand": {"x": 1}, "variant": ["Teziutlán"]}))
        cfg = S.load_settings(self.ws)
        self.assertIsInstance(cfg["photoshop_exe"], str)
        self.assertEqual(cfg["rounding_rule"], S.DEFAULT_RULE)
        self.assertEqual(cfg["brand"], "MVC")
        self.assertIsInstance(cfg["variant"], str)
        self.assertTrue(safety.is_within(cfg["exports_dir"], self.ws))

    def test_exports_dir_outside_workspace_forced_back(self):
        self._write_cfg(json.dumps({"exports_dir": r"C:\Windows\temp"}))
        cfg = S.load_settings(self.ws)
        self.assertTrue(safety.is_within(cfg["exports_dir"], self.ws))

    def test_roundtrip_accents_and_non_serializable(self):
        cfg = S.load_settings(self.ws)
        cfg["variant"] = "Teziutlán"
        cfg["photoshop_name"] = "Adobe Photoshop CC 2019"
        cfg["raro"] = object()
        S.save_settings(self.ws, cfg)
        loaded = S.load_settings(self.ws)
        self.assertEqual(loaded["variant"], "Teziutlán")
        self.assertEqual(loaded["photoshop_name"], "Adobe Photoshop CC 2019")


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
        pkg = os.path.join(ROOT, "autocarta", "desktop")
        files = [os.path.join(pkg, f) for f in os.listdir(pkg) if f.endswith(".py")]
        files.append(os.path.join(ROOT, "autocarta", "safety.py"))
        files.append(os.path.join(ROOT, "autocarta", "desktop_main.py"))
        return files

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
            # Nunca se permite HKEY_LOCAL_MACHINE en ningun archivo desktop.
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

    def test_worker_never_touches_tk_directly(self):
        path = os.path.join(ROOT, "autocarta", "desktop", "app.py")
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=path)
        workers = [n for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef) and n.name == "worker"]
        self.assertEqual(len(workers), 1)
        worker = workers[0]
        tk_methods = {"showerror", "showinfo", "showwarning", "askyesno",
                      "configure", "set", "insert", "delete", "start", "stop",
                      "destroy", "pack", "grid"}

        class DirectCalls(ast.NodeVisitor):
            def __init__(self):
                self.calls = []

            def visit_FunctionDef(self, node):
                pass

            def visit_Call(self, node):
                self.calls.append(node)
                self.generic_visit(node)

        visitor = DirectCalls()
        for stmt in worker.body:
            visitor.visit(stmt)
        for call in visitor.calls:
            if isinstance(call.func, ast.Attribute):
                self.assertNotIn(call.func.attr, tk_methods,
                                 "worker llama tk directamente (debe ir por after)")
        put_calls = [c for c in visitor.calls
                     if isinstance(c.func, ast.Attribute) and c.func.attr == "put"]
        self.assertTrue(put_calls, "worker no entrega el resultado por queue.Queue")
        polls = [n for n in ast.walk(tree)
                 if isinstance(n, ast.FunctionDef) and n.name == "poll"]
        self.assertEqual(len(polls), 1)
        poll_after = [c for c in ast.walk(polls[0])
                      if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                      and c.func.attr == "after" and isinstance(c.func.value, ast.Name)
                      and c.func.value.id == "self"]
        self.assertTrue(poll_after, "poll no re-arma con self.after en el hilo principal")
        threads = [n for n in ast.walk(tree)
                   if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                   and n.func.attr == "Thread"]
        self.assertTrue(threads)
        for t in threads:
            target = next((k.value for k in t.keywords if k.arg == "target"), None)
            self.assertIsInstance(target, ast.Name)
            self.assertEqual(target.id, "worker")

    def test_close_protocol_registered(self):
        path = os.path.join(ROOT, "autocarta", "desktop", "app.py")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("WM_DELETE_WINDOW", text)
        tree = ast.parse(text, filename=path)
        names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.assertIn("_on_close", names)
        self.assertIn("relocate_master_file", names)


class TestUiAdversarial(unittest.TestCase):
    def setUp(self):
        self.orig_stat = os.stat(ORIG_DB)
        self.tmp, self.ws, self.db = _tmp_workspace()
        self.controller = DesktopController(self.db, self.ws)
        self.app = None
        try:
            import tkinter as tk
            from autocarta.desktop.app import AutoCartaApp
            self.app = AutoCartaApp(self.controller)
            self.app.withdraw()
        except tk.TclError:
            self.app = None

    def tearDown(self):
        if self.app is not None:
            self.app.destroy()
            self.app = None
        self.tmp.cleanup()
        st = os.stat(ORIG_DB)
        self.assertEqual((st.st_size, st.st_mtime_ns),
                         (self.orig_stat.st_size, self.orig_stat.st_mtime_ns))

    def _need_app(self):
        if self.app is None:
            self.skipTest("sin display disponible")

    def test_double_click_header_or_empty_is_silent(self):
        self._need_app()
        with mock.patch("autocarta.desktop.app.messagebox.showinfo") as m:
            self.app._edit_price_dialog(types.SimpleNamespace(type="ButtonPress", y=-8, x=20))
            self.app._edit_price_dialog(types.SimpleNamespace(type="ButtonPress", y=100000, x=20))
        m.assert_not_called()

    def test_return_without_selection_shows_info(self):
        self._need_app()
        with mock.patch("autocarta.desktop.app.messagebox.showinfo") as m:
            self.app._edit_price_dialog(types.SimpleNamespace(type="KeyPress"))
        m.assert_called_once()

    def test_close_while_busy_warns_and_can_cancel(self):
        self._need_app()
        import tkinter as tk
        self.app._busy = True
        with mock.patch("autocarta.desktop.app.messagebox.askyesno", return_value=False) as m:
            self.app._on_close()
        m.assert_called_once()
        self.assertTrue(self.app.winfo_exists())
        with mock.patch("autocarta.desktop.app.messagebox.askyesno", return_value=True):
            self.app._on_close()
        destroyed = False
        try:
            destroyed = not self.app.winfo_exists()
        except tk.TclError:
            destroyed = True
        self.assertTrue(destroyed)
        self.app = None

    def test_photoshop_open_blocks_export_with_clear_dialog(self):
        self._need_app()
        with mock.patch.object(self.controller, "photoshop_running_pids",
                               return_value=[4321]), \
                mock.patch.object(self.app, "_selected_traffic",
                                  return_value={"template_id": 2, "name": "Comidas"}), \
                mock.patch("autocarta.desktop.app.messagebox.showwarning") as warn, \
                mock.patch.object(self.app, "_run_async") as run:
            self.app.export_photoshop()
        warn.assert_called_once()
        self.assertIn("Cierra Photoshop primero", warn.call_args.args[1])
        run.assert_not_called()

    def test_empty_excel_shows_error_and_keeps_apply_disabled(self):
        self._need_app()
        self.app._excel_path = os.path.join(self.ws, "vacio.xlsx")
        empty = {"entries": [], "total_products": 0, "counts": {}, "skipped_rows": []}
        with mock.patch.object(self.controller, "excel_preview", return_value=empty), \
                mock.patch("autocarta.desktop.app.messagebox.showerror") as err:
            self.app.excel_preview()
        err.assert_called_once()
        self.assertIn("vacío", err.call_args.args[1])
        self.assertIsNone(self.app._excel_report)
        self.assertEqual(str(self.app.excel_apply_btn.cget("state")), "disabled")

    def test_async_worker_error_reaches_main_thread_safely(self):
        self._need_app()
        fn = mock.Mock(side_effect=RuntimeError("fallo simulado"))
        with mock.patch("autocarta.desktop.app.messagebox.showerror") as err:
            self.app._run_async(fn, lambda r: None, label="Probando…")
            for _ in range(400):
                self.app.update()
                if not self.app._busy:
                    break
                time.sleep(0.005)
        fn.assert_called_once()
        self.assertFalse(self.app._busy)
        err.assert_called_once()
        self.assertIn("fallo simulado", err.call_args.args[1])

    def test_viewer_survives_corrupt_image_and_accents(self):
        self._need_app()
        from PIL import Image
        bad = os.path.join(self.ws, "exports", "rota_Pag_01.jpg")
        os.makedirs(os.path.dirname(bad), exist_ok=True)
        with open(bad, "wb") as fh:
            fh.write(b"esto no es una imagen")
        self.app.load_viewer([{"page": 1, "normal_path": bad}])
        self.assertIn("no disponible", self.app.viewer_label.cget("text"))
        good = os.path.join(self.ws, "exports", "Consomé_Teziutlán_Pag_01.jpg")
        Image.new("RGB", (60, 80), "#ffffff").save(good)
        self.app.load_viewer([{"page": 1, "normal_path": good}], {"ok": True}, "Original")
        self.assertIsNotNone(self.app._photo)
        self.assertEqual(self.app.page_label_var.get(), "Pag 1 de 1")
        pages = self.controller.export_pages_from_dir(os.path.dirname(good))
        self.assertEqual(len(pages), 1)
        self.app.step_page(1)
        self.assertEqual(self.app.page_label_var.get(), "Pag 1 de 1")

    def test_bulk_params_clean_and_negative(self):
        self._need_app()
        self.app.bulk_mode_var.set("+$")
        self.app.bulk_amount_var.set("-5")
        params, _ = self.app._bulk_params()
        self.assertEqual(params["delta"], Decimal("-5"))
        self.app.bulk_amount_var.set("$12")
        params, _ = self.app._bulk_params()
        self.assertEqual(params["delta"], Decimal("12"))
        self.app.bulk_amount_var.set("abc")
        with self.assertRaises(ValueError):
            self.app._bulk_params()

    def test_relocate_button_present_in_links_tab(self):
        self._need_app()
        from tkinter import ttk

        def find(w):
            for child in w.winfo_children():
                if isinstance(child, ttk.Button) and \
                        str(child.cget("text")) == "Ubicar .tif maestro…":
                    return True
                if find(child):
                    return True
            return False

        self.assertTrue(find(self.app))

    def test_first_run_empty_db_window_populates(self):
        self._need_app()
        from autocarta.desktop.app import AutoCartaApp
        ws2 = os.path.join(self.tmp.name, "primera_vez")
        db2 = os.path.join(ws2, "data", "autocarta.sqlite")
        DM.ensure_db(db2)
        controller2 = DesktopController(db2, ws2)
        app2 = AutoCartaApp(controller2)
        app2.withdraw()
        try:
            self.assertEqual(len(app2.price_tree.get_children()), 0)
            self.assertEqual(len(app2.traffic_tree.get_children()), 0)
            self.assertEqual(app2.kpi_prices_active.get(), "0 de 0")
        finally:
            app2.destroy()


if __name__ == "__main__":
    unittest.main(verbosity=2)
