"""Pruebas de la puerta de determinismo (Hito 0).

Ejecutar: py -3.14 -m pytest tests/test_determinism_checks.py -q
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest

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
            res = CD.check_portable_no_local_paths(portable_dir=tmp)
            self.assertFalse(res["ok"])
            self.assertIn("FONDO FALTANTE", "\n".join(res["failures"]))


if __name__ == "__main__":
    unittest.main()
