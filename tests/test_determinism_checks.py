"""Pruebas de la puerta de determinismo (Hito 0).

Ejecutar: py -3.14 -m pytest tests/test_determinism_checks.py -q
"""
from __future__ import annotations

import json
import os
import py_compile
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "autocarta", "scripts"))

import check_determinism as CD


def _bbox(top, left, bottom, right):
    return {"top": top, "left": left, "bottom": bottom, "right": right}


def _text_layer(path, visible, bbox, name="capa"):
    return {"path": path, "name": name, "visible": visible, "bbox": bbox,
            "text": {"engine": {"style_runs": [{"font_name": "Futura-Bold"}]}}}


def _inspect(filename, layers, groups=None):
    return {"filename": filename, "layers": layers, "groups": groups or []}


def _patch(gray, box, values):
    t, l, b, r = box
    gray[t:b, l:r] = values


class TestLayerVisibility(unittest.TestCase):
    def _master(self, visible):
        return _inspect("Carta X.tif", [
            _text_layer("Pag 1 / $100", visible, _bbox(10, 10, 40, 90))])

    def _editable(self, visible, path="Pag 1 / $120"):
        return _inspect("Carta X_2027_Puebla_EDITABLE.tif", [
            _text_layer(path, visible, _bbox(10, 10, 40, 90))])

    def test_visible_to_hidden_fails(self):
        res = CD.compare_layer_visibility(self._master(True), self._editable(False))
        self.assertFalse(res["ok"])
        self.assertEqual(res["flips"][0]["kind"], "disappeared")
        self.assertIn("True->False", res["failures"][0])

    def test_hidden_to_visible_fails(self):
        res = CD.compare_layer_visibility(self._master(False), self._editable(True))
        self.assertFalse(res["ok"])
        self.assertEqual(res["flips"][0]["kind"], "ghost")
        self.assertIn("False->True", res["failures"][0])

    def test_unchanged_passes(self):
        for visible in (True, False):
            res = CD.compare_layer_visibility(self._master(visible), self._editable(visible))
            self.assertTrue(res["ok"], res["failures"])

    def test_legacy_group_removal_is_ignored(self):
        master = _inspect("Carta X.tif", [
            _text_layer("Pag 1 / Viejo / $100", True, _bbox(10, 10, 40, 90))])
        editable = _inspect("Carta X_2027_Puebla_EDITABLE.tif", [])
        self.assertTrue(CD.compare_layer_visibility(master, editable)["ok"])


class TestPageVisualParity(unittest.TestCase):
    def _page(self):
        return np.zeros((80, 80), dtype=np.uint8)

    def _draw_text(self, page, box, lit=255):
        t, l, b, r = CD._norm_bbox(box)
        page[t:b:2, l:r] = lit

    def test_valid_price_edit_passes(self):
        orig, flat = self._page(), self._page()
        slot = _bbox(10, 10, 30, 40)
        self._draw_text(orig, slot, 255)
        self._draw_text(flat, slot, 180)
        res = CD.check_page_visual_parity(
            orig, flat, visible_slot_bboxes=[slot], edited_layer_bboxes=[slot])
        self.assertTrue(res["ok"], res["failures"])

    def test_disappeared_price_fails(self):
        orig, flat = self._page(), self._page()
        slot = _bbox(10, 10, 30, 40)
        self._draw_text(orig, slot, 255)
        res = CD.check_page_visual_parity(
            orig, flat, visible_slot_bboxes=[slot], edited_layer_bboxes=[slot])
        self.assertFalse(res["ok"])
        self.assertIn("precio desaparecido", res["failures"][0])

    def test_hidden_layer_ghost_overlap_fails(self):
        orig, flat = self._page(), self._page()
        edited = _bbox(10, 10, 30, 40)
        self._draw_text(orig, edited, 255)
        self._draw_text(flat, edited, 180)
        ghost = _bbox(50, 50, 70, 75)
        self._draw_text(flat, ghost, 255)
        res = CD.check_page_visual_parity(
            orig, flat, visible_slot_bboxes=[edited], edited_layer_bboxes=[edited],
            shadow_margin=5)
        self.assertFalse(res["ok"])
        self.assertTrue(any("inesperado" in f for f in res["failures"]))


class TestPortablePaths(unittest.TestCase):
    def test_windows_paths_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "data"))
            db = os.path.join(tmp, "data", "autocarta.sqlite")
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE templates (id INTEGER, file_path TEXT)")
            conn.execute("INSERT INTO templates VALUES (1, ?)",
                         ("F:\\Descargas\\Carta.tif",))
            conn.commit()
            conn.close()

            man_dir = os.path.join(tmp, "compiled", "bebidas")
            os.makedirs(man_dir)
            with open(os.path.join(man_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"template": {"file_path": "C:\\Users\\x\\Carta.tif"},
                           "pages": [{"name": "Pag 1", "background": "bg.tif",
                                      "background_path": "F:/out/bg.tif"}]}, f)
            with open(os.path.join(man_dir, "bg.tif"), "wb") as f:
                f.write(b"x")
            with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"photoshop": "D:\\Adobe\\Photoshop.exe"}, f)

            res = CD.check_portable_no_local_paths(portable_dir=tmp)
            self.assertFalse(res["ok"])
            text = "\n".join(res["failures"])
            self.assertIn("autocarta.sqlite", text)
            self.assertIn("manifest.json", text)
            self.assertIn("config.json", text)

    def test_clean_relative_paths_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "data"))
            db = os.path.join(tmp, "data", "autocarta.sqlite")
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE templates (id INTEGER, file_path TEXT)")
            conn.execute("INSERT INTO templates VALUES (1, ?)", ("templates/Carta.tif",))
            conn.commit()
            conn.close()

            man_dir = os.path.join(tmp, "compiled", "bebidas")
            os.makedirs(man_dir)
            with open(os.path.join(man_dir, "bg.tif"), "wb") as f:
                f.write(b"x")
            with open(os.path.join(man_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"template": {"file_path": "templates/Carta.tif"},
                           "pages": [{"name": "Pag 1", "background": "bg.tif"}]}, f)
            with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"exports_dir": "exports",
                           "support_url": "https://example.com/home/ayuda"}, f)
            app = os.path.join(tmp, "app", "autocarta")
            os.makedirs(app)
            with open(os.path.join(app, "sample.py"), "w", encoding="utf-8") as f:
                f.write('text = value.replace("\\\\r", "\\\\\\\\r")\n')
                f.write('pattern = r\'[<>:"/\\\\\\\\|?*]\'\n')

            res = CD.check_portable_no_local_paths(portable_dir=tmp)
            self.assertTrue(res["ok"], res["failures"])

    def test_missing_background_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "data"))
            sqlite3.connect(os.path.join(tmp, "data", "autocarta.sqlite")).close()
            man_dir = os.path.join(tmp, "compiled", "bebidas")
            os.makedirs(man_dir)
            with open(os.path.join(man_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"pages": [{"name": "Pag 1", "background": "bg.tif"}]}, f)
            with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"exports_dir": "exports"}, f)
            res = CD.check_portable_no_local_paths(portable_dir=tmp)
            self.assertFalse(res["ok"])
            self.assertIn("FONDO FALTANTE", "\n".join(res["failures"]))


def _minimal_portable(root):
    os.makedirs(os.path.join(root, "data"))
    sqlite3.connect(os.path.join(root, "data", "autocarta.sqlite")).close()
    with open(os.path.join(root, "config.json"), "w", encoding="utf-8") as f:
        json.dump({"exports_dir": "exports"}, f)


def _signed_runtime_fixture(root):
    runtime = os.path.join(root, "runtime")
    os.makedirs(runtime)
    for name in ("pythonw.exe", "python312.dll"):
        with open(os.path.join(runtime, name), "wb") as f:
            f.write(b"fake")


class TestPortableRuntimeGate(unittest.TestCase):
    def test_empty_portable_fails(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(CD, "_check_webview2_available", return_value=False):
            res = CD.check_portable_no_pyinstaller_no_ports(tmp)
            text = "\n".join(res["failures"])
            self.assertFalse(res["ok"])
            self.assertIn("pythonw.exe", text)
            self.assertIn("python3*.dll", text)
            self.assertIn("WEBVIEW2", text)

    def test_unknown_signature_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            _signed_runtime_fixture(tmp)
            with mock.patch.object(CD, "_check_authenticode", return_value=("Unknown", "")), \
                    mock.patch.object(CD, "_check_webview2_available", return_value=True):
                res = CD.check_portable_no_pyinstaller_no_ports(tmp)
            self.assertFalse(res["ok"])
            self.assertIn("firma invalida", "\n".join(res["failures"]))

    def test_missing_webview2_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            _signed_runtime_fixture(tmp)
            with mock.patch.object(
                    CD, "_check_authenticode",
                    return_value=("Valid", "CN=Python Software Foundation")), \
                    mock.patch.object(CD, "_check_webview2_available", return_value=False):
                res = CD.check_portable_no_pyinstaller_no_ports(tmp)
            self.assertFalse(res["ok"])
            self.assertIn("WEBVIEW2", "\n".join(res["failures"]))

    def test_valid_psf_runtime_and_webview2_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            _signed_runtime_fixture(tmp)
            with mock.patch.object(
                    CD, "_check_authenticode",
                    return_value=("Valid", "CN=Python Software Foundation")), \
                    mock.patch.object(CD, "_check_webview2_available", return_value=True):
                res = CD.check_portable_no_pyinstaller_no_ports(tmp)
            self.assertTrue(res["ok"], res["failures"])

    def test_build_portable_pyc_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            _minimal_portable(tmp)
            _signed_runtime_fixture(tmp)
            scripts = os.path.join(tmp, "app", "autocarta", "scripts")
            os.makedirs(scripts)
            with open(os.path.join(scripts, "build_portable.pyc"), "wb") as f:
                f.write(b"stale")
            with mock.patch.object(
                    CD, "_check_authenticode",
                    return_value=("Valid", "CN=Python Software Foundation")), \
                    mock.patch.object(CD, "_check_webview2_available", return_value=True):
                res = CD.check_portable_no_pyinstaller_no_ports(tmp)
            self.assertFalse(res["ok"])
            self.assertIn("build_portable.pyc", "\n".join(res["failures"]))

    def test_distributed_pyinstaller_invocation_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            _signed_runtime_fixture(tmp)
            package = os.path.join(tmp, "app", "autocarta")
            os.makedirs(package)
            with open(os.path.join(package, "builder.py"), "w", encoding="utf-8") as f:
                f.write('subprocess.run([sys.executable, "-m", "PyInstaller"])\n')
            with mock.patch.object(
                    CD, "_check_authenticode",
                    return_value=("Valid", "CN=Python Software Foundation")), \
                    mock.patch.object(CD, "_check_webview2_available", return_value=True):
                res = CD.check_portable_no_pyinstaller_no_ports(tmp)
            self.assertFalse(res["ok"])
            self.assertIn("invocacion de PyInstaller", "\n".join(res["failures"]))

    def test_port_scan_catches_webview_app(self):
        for code in ("import socket\n", "server.serve_forever()\n"):
            with tempfile.TemporaryDirectory() as tmp:
                _signed_runtime_fixture(tmp)
                app = os.path.join(tmp, "app", "autocarta", "webview_app")
                os.makedirs(app)
                with open(os.path.join(app, "app.js"), "w", encoding="utf-8") as f:
                    f.write(code)
                with mock.patch.object(
                        CD, "_check_authenticode",
                        return_value=("Valid", "CN=Python Software Foundation")), \
                        mock.patch.object(CD, "_check_webview2_available", return_value=True):
                    res = CD.check_portable_no_pyinstaller_no_ports(tmp)
                self.assertFalse(res["ok"])
                self.assertIn("WebView2/file://", "\n".join(res["failures"]))

    def test_legacy_server_modules_are_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            _signed_runtime_fixture(tmp)
            package = os.path.join(tmp, "app", "autocarta")
            os.makedirs(os.path.join(package, "ui"))
            for rel in ("cli_ui.py", os.path.join("ui", "api.py")):
                with open(os.path.join(package, rel), "w", encoding="utf-8") as f:
                    f.write("import socket\nserver.serve_forever()\n")
            with mock.patch.object(
                    CD, "_check_authenticode",
                    return_value=("Valid", "CN=Python Software Foundation")), \
                    mock.patch.object(CD, "_check_webview2_available", return_value=True):
                res = CD.check_portable_no_pyinstaller_no_ports(tmp)
            self.assertTrue(res["ok"], res["failures"])


class TestPortablePathCoverage(unittest.TestCase):
    def test_unc_path_in_sqlite_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            _minimal_portable(tmp)
            db = os.path.join(tmp, "data", "autocarta.sqlite")
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE templates (id INTEGER, file_path TEXT)")
            conn.execute("INSERT INTO templates VALUES (1, ?)",
                         (r"\\server\share\Carta.tif",))
            conn.commit()
            conn.close()
            res = CD.check_portable_no_local_paths(tmp)
            self.assertFalse(res["ok"])
            self.assertIn("server", "\n".join(res["failures"]))
            self.assertIn("share", "\n".join(res["failures"]))

    def test_missing_config_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "data"))
            sqlite3.connect(os.path.join(tmp, "data", "autocarta.sqlite")).close()
            res = CD.check_portable_no_local_paths(tmp)
            self.assertFalse(res["ok"])
            self.assertIn("falta config.json", "\n".join(res["failures"]))

    def test_pyc_co_filename_with_drive_path_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            _minimal_portable(tmp)
            source = os.path.join(tmp, "module.py")
            pyc = os.path.join(tmp, "module.pyc")
            with open(source, "w", encoding="utf-8") as f:
                f.write("VALUE = 1\n")
            py_compile.compile(source, cfile=pyc, dfile=r"F:\build\module.py", doraise=True)
            res = CD.check_portable_no_local_paths(tmp)
            self.assertFalse(res["ok"])
            self.assertIn(repr(r"F:\build\module.py"), "\n".join(res["failures"]))

    def test_zip_rejects_absolute_and_parent_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "portable.zip")
            with zipfile.ZipFile(path, "w") as zf:
                zf.writestr("config.json", "{}")
                zf.writestr("C:/Users/alguien/Carta.tif", b"x")
                zf.writestr("../escape.txt", b"x")
            res = CD.check_portable_no_local_paths(path)
            self.assertFalse(res["ok"])
            text = "\n".join(res["failures"])
            self.assertIn("C:/Users", text)
            self.assertIn("../escape.txt", text)


class TestPortableLocalVsDistribution(unittest.TestCase):
    def _abs_db(self, root):
        conn = sqlite3.connect(os.path.join(root, "data", "autocarta.sqlite"))
        conn.execute("CREATE TABLE templates (id INTEGER, file_path TEXT, rel_path TEXT)")
        conn.execute("INSERT INTO templates VALUES (1, ?, ?)",
                     (r"F:\Descargas\Carta.tif", "Carta.tif"))
        conn.commit()
        conn.close()

    def _local_marker(self, root):
        with open(os.path.join(root, "VERSION.txt"), "w", encoding="utf-8") as f:
            f.write("AutoCarta_v1.25.1_2026-12-13 (local)\n")

    def _cache_pyc(self, root):
        cache = os.path.join(root, "app", "__pycache__")
        os.makedirs(cache)
        source = os.path.join(root, "boot.py")
        with open(source, "w", encoding="utf-8") as f:
            f.write("VALUE = 1\n")
        py_compile.compile(source, cfile=os.path.join(cache, "boot.cpython-312.pyc"),
                           dfile=os.path.join(root, "app", "boot.py"), doraise=True)

    def test_distribution_package_still_fails_without_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            _minimal_portable(tmp)
            with open(os.path.join(tmp, "VERSION.txt"), "w", encoding="utf-8") as f:
                f.write("AutoCarta_v1.26.0_2026-12-13\n")
            with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"ui_state": {"last_export_dir": r"F:\entregas"}}, f)
            self._abs_db(tmp)
            res = CD.check_portable_no_local_paths(tmp, strict=False)
            self.assertFalse(res["ok"])
            text = "\n".join(res["failures"])
            self.assertIn("last_export_dir", text)
            self.assertIn("autocarta.sqlite", text)

    def test_local_install_preferences_are_notes_and_strict_still_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            _minimal_portable(tmp)
            self._local_marker(tmp)
            with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"ui_state": {"last_export_dir": r"F:\entregas"}}, f)
            self._abs_db(tmp)
            self._cache_pyc(tmp)
            res = CD.check_portable_no_local_paths(tmp, strict=False)
            self.assertTrue(res["ok"], res["failures"])
            text = "\n".join(res["details"])
            self.assertIn("last_export_dir", text)
            self.assertIn("rel_path", text)
            self.assertIn("__pycache__", text)
            self.assertFalse(CD.check_portable_no_local_paths(tmp)["ok"])

    def test_local_install_still_fails_on_compiled_manifest_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            _minimal_portable(tmp)
            self._local_marker(tmp)
            man_dir = os.path.join(tmp, "compiled", "bebidas")
            os.makedirs(man_dir)
            with open(os.path.join(man_dir, "bg.tif"), "wb") as f:
                f.write(b"x")
            with open(os.path.join(man_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"pages": [{"name": "Pag 1", "background": "bg.tif",
                                      "source": "F:/out/pag1.tif"}]}, f)
            res = CD.check_portable_no_local_paths(tmp, strict=False)
            self.assertFalse(res["ok"])
            self.assertIn("manifest.json", "\n".join(res["failures"]))


class TestPdfCmykScope(unittest.TestCase):
    def _text_pdf(self, path):
        import fitz
        doc = fitz.open()
        doc.new_page().insert_text((72, 72), "Notas de entrega MVC")
        doc.save(path)
        doc.close()

    def _rgb_pdf(self, path):
        import fitz
        doc = fitz.open()
        page = doc.new_page(width=600, height=600)
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 300, 300), 0)
        pix.set_rect(pix.irect, (255, 0, 0))
        page.insert_image(fitz.Rect(0, 0, 600, 600), pixmap=pix)
        doc.save(path)
        doc.close()

    def _run(self, tmp):
        with mock.patch.object(CD, "_load_master_index", return_value={}):
            return CD.check_typography_and_cmyk(delivery_dir=tmp)

    def test_notes_pdf_is_not_judged_as_carta(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._text_pdf(os.path.join(tmp, "Casos_Especiales_y_Notas_MVC_2027.pdf"))
            res = self._run(tmp)
            self.assertTrue(res["ok"], res["failures"])
            self.assertIn("administrativos", "\n".join(res["details"]))

    def test_carta_pdf_without_cmyk_still_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._rgb_pdf(os.path.join(tmp, "Carta Comidas 2027.pdf"))
            res = self._run(tmp)
            self.assertFalse(res["ok"])
            self.assertIn("ICCBased /N 3", "\n".join(res["failures"]))

    def test_notes_name_with_image_is_still_judged(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._rgb_pdf(os.path.join(tmp, "Hoja_de_Entrega_MVC.pdf"))
            res = self._run(tmp)
            self.assertFalse(res["ok"])
            self.assertIn("ICCBased /N 3", "\n".join(res["failures"]))


class TestBaselineAndVisualWiring(unittest.TestCase):
    def test_baseline_has_nine_existing_relative_originals(self):
        with open(CD.BASELINE, encoding="utf-8") as f:
            baseline = json.load(f)
        self.assertEqual(len(baseline), 9)
        self.assertTrue(all(not os.path.isabs(path) for path in baseline))
        res = CD.check_originals_intact()
        self.assertTrue(res["ok"], res["failures"])

    def test_visual_parity_calls_page_comparator(self):
        with tempfile.TemporaryDirectory() as tmp:
            editable = os.path.join(tmp, "Carta_2027_Puebla_editable.tif")
            master_path = os.path.join(tmp, "Carta.tif")
            open(master_path, "wb").close()
            jpg_dir = os.path.join(tmp, "JPG_Revision")
            os.makedirs(jpg_dir)
            jpg = os.path.join(jpg_dir, "Pag_01.jpg")
            bg = os.path.join(tmp, "bg.tif")
            open(jpg, "wb").close()
            open(bg, "wb").close()
            master = {"filename": "Carta.tif", "file": master_path, "layers": [
                {"path": "Pag 1 / $100", "visible": True, "text": {"text": "$100"},
                 "bbox": _bbox(1, 1, 5, 5)}]}
            flips = {editable: {"master": master, "flips": [{
                "kind": "disappeared", "path": "Pag 1 / $100",
                "bbox": _bbox(1, 1, 5, 5)}]}}
            manifest = {"pages": [{"name": "Pag 1", "background": "bg.tif"}]}
            with mock.patch.object(CD, "_manifest_index",
                                   return_value={"Carta.tif": (manifest, tmp)}), \
                    mock.patch.object(CD, "_load_lum", return_value=np.zeros((10, 10))), \
                    mock.patch.object(CD, "_diff_frac", return_value=0.2), \
                    mock.patch.object(CD, "check_page_visual_parity", return_value={
                        "ok": True, "failures": [], "details": ["pagina ok"]}) as compare:
                res = CD.check_visual_parity_delivery(tmp, flips_by_file=flips)
            self.assertTrue(res["ok"], res["failures"])
            compare.assert_called_once()

    def test_visual_parity_reports_missing_revision_without_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "JPG_Revision"))
            editable = os.path.join(tmp, "Carta_2027_Puebla_editable.tif")
            master = {"filename": "Carta.tif", "file": os.path.join(tmp, "Carta.tif"),
                      "layers": []}
            flips = {editable: {"master": master, "editable": {"layers": []}, "flips": []}}
            manifest = {"pages": [{"name": "Pag 1", "background": "bg.tif"}]}
            with mock.patch.object(CD, "_manifest_index",
                                   return_value={"Carta.tif": (manifest, tmp)}):
                res = CD.check_visual_parity_delivery(tmp, flips_by_file=flips)
            self.assertFalse(res["ok"])
            self.assertIn("faltan artefactos", "\n".join(res["failures"]))

    def test_legacy_delivery_without_review_render_is_informative(self):
        with tempfile.TemporaryDirectory() as tmp:
            editable = os.path.join(tmp, "Carta_2027_Puebla_editable.tif")
            master = {"filename": "Carta.tif", "file": os.path.join(tmp, "Carta.tif"),
                      "layers": []}
            flips = {editable: {"master": master, "editable": {"layers": []}, "flips": []}}
            manifest = {"pages": [{"name": "Pag 1", "background": "bg.tif"}]}
            with mock.patch.object(CD, "_manifest_index",
                                   return_value={"Carta.tif": (manifest, tmp)}):
                res = CD.check_visual_parity_delivery(tmp, flips_by_file=flips)
            self.assertTrue(res["ok"], res["failures"])
            self.assertIn("alcance legado", "\n".join(res["details"]))


if __name__ == "__main__":
    unittest.main()
