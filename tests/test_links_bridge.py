"""Ligas plato<->precio: orden visual, overlay normalizado y preview en vivo.

Cubre sobre copias temporales de ``out/phase2/mvc_bound.sqlite`` y el manifest
compilado real de ``out/phase5/compiled_all`` (template 5, ``Pag 1``):
  * ``visual_order`` de la hoja respeta el orden fisico de arriba abajo;
  * ``get_page_link_groups`` expone cajas 0..1 por par plato/precio;
  * ``move_link_group`` mueve ambas columnas en X con 0 deriva en Y y persiste;
  * ``adjust_link_group_spacing`` reparte ``k * delta`` sin drift y el preview
    renderiza el cambio;
  * ``reset_link_group`` restaura los valores por defecto.
"""
from __future__ import annotations

import base64
import io
import os
import sqlite3
import sys
import tempfile
import unittest

import numpy as np
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta.webview_bridge import AutoCartaBridge

MANIFEST = os.path.join(ROOT, "out", "phase5", "compiled_all", "desayunos_1_4",
                        "manifest.json")
COMPILED_DIR = os.path.join(ROOT, "out", "phase5", "compiled_all")
ORIG_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
TEMPLATE_ID = 5
PAGE_SLUG = "pag1"
PAGE_NAME = "Pag 1"


def _decode(result: dict) -> np.ndarray:
    raw = base64.b64decode(result["image_data_uri"].split(",", 1)[1])
    return np.asarray(Image.open(io.BytesIO(raw)).convert("RGB")).astype(np.int16)


@unittest.skipUnless(os.path.isfile(ORIG_DB) and os.path.isfile(MANIFEST),
                     "faltan mvc_bound.sqlite o compiled_all/desayunos_1_4")
class TestLinksBridge(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autocarta_links_", dir=ROOT)
        self.ws = os.path.join(self._tmp.name, "ws")
        os.makedirs(os.path.join(self.ws, "data"))
        self.db = os.path.join(self.ws, "data", "autocarta.sqlite")
        src = sqlite3.connect("file:%s?mode=ro" % ORIG_DB.replace("\\", "/"), uri=True)
        dst = sqlite3.connect(self.db)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        self.bridge = AutoCartaBridge(
            workspace_dir=self.ws, db_path=self.db, compiled_root=COMPILED_DIR,
            exports_root=os.path.join(self.ws, "exports"))
        self.base = self.bridge.get_page_link_groups(TEMPLATE_ID, PAGE_SLUG)
        self.assertTrue(self.base["ok"], self.base.get("error"))
        self.group_id = self.base["groups"][0]["group_id"]

    def tearDown(self):
        self._tmp.cleanup()

    def _group(self, payload):
        return next(g for g in payload["groups"] if g["group_id"] == self.group_id)

    def _pair(self, payload, display_name):
        return next(p for p in self._group(payload)["pairs"]
                    if p["display_name"] == display_name)

    def _render(self):
        result = self.bridge.render_preview(TEMPLATE_ID, "Puebla", PAGE_SLUG)
        self.assertTrue(result["ok"], result.get("error"))
        return _decode(result)

    def _saved_count(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM price_link_groups WHERE template_id=? AND"
                " page_slug=? AND group_id=?",
                (TEMPLATE_ID, PAGE_SLUG, self.group_id)).fetchone()[0]
        finally:
            conn.close()

    def test_visual_top_to_bottom_ordering(self):
        rows = self.bridge.list_sheet_rows("MVC", "Puebla", menu="desayunos")
        self.assertTrue(rows["ok"], rows.get("error"))
        page_rows = [r for r in rows["rows"]
                     if r["template_id"] == TEMPLATE_ID and r["page_name"] == PAGE_NAME]
        self.assertEqual(len(page_rows), 7)
        pan = next(r for r in page_rows if r["display_name"] == "PANADERÍA")
        can = next(r for r in page_rows if r["display_name"] == "CANILLA")
        self.assertEqual(pan["visual_order"], 1)
        self.assertEqual(can["visual_order"], 7)
        self.assertLess(pan["visual_order"], can["visual_order"])
        self.assertEqual(pan["slot_line_index"], 0)
        self.assertEqual(can["slot_line_index"], 6)
        self.assertLess(pan["visual_y"], can["visual_y"])
        for key in ("row_index", "product_price_id", "page_name", "template_id",
                    "active_price", "delta", "active"):
            self.assertIn(key, pan)

    def test_get_page_link_groups_normalized_coordinates(self):
        payload = self.base
        self.assertEqual(payload["width"], 2954)
        self.assertEqual(payload["height"], 4134)
        self.assertIn("collisions", payload)
        group = self._group(payload)
        self.assertEqual(group["count"], 7)
        for pair in group["pairs"]:
            for key in ("slot_id", "product_id", "display_name", "line_index",
                        "locked", "dish_box", "price_box", "baseline_y"):
                self.assertIn(key, pair)
            self.assertIsNotNone(pair["product_id"])
            for box_name in ("dish_box", "price_box"):
                for axis in ("x", "y", "w", "h"):
                    value = pair[box_name][axis]
                    self.assertGreaterEqual(value, 0.0)
                    self.assertLessEqual(value, 1.0)
            self.assertGreaterEqual(pair["baseline_y"], 0.0)
            self.assertLessEqual(pair["baseline_y"], 1.0)
        self.assertEqual(self._pair(payload, "PANADERÍA")["line_index"], 0)
        self.assertEqual(self._pair(payload, "CANILLA")["line_index"], 6)

    def test_move_link_group_moves_dish_and_price_in_x_and_persists(self):
        delta_x = 20.0
        moved = self.bridge.move_link_group(
            TEMPLATE_ID, PAGE_SLUG, self.group_id,
            delta_x_px=delta_x, delta_y_px=0.0)
        self.assertTrue(moved["ok"], moved.get("error"))
        after = self.bridge.get_page_link_groups(TEMPLATE_ID, PAGE_SLUG)
        expected_dx = delta_x / float(self.base["width"])
        for name in ("PANADERÍA", "CANILLA"):
            before_pair = self._pair(self.base, name)
            after_pair = self._pair(after, name)
            for box_name in ("dish_box", "price_box"):
                self.assertAlmostEqual(
                    after_pair[box_name]["x"] - before_pair[box_name]["x"],
                    expected_dx, places=4)
                self.assertAlmostEqual(
                    after_pair[box_name]["y"] - before_pair[box_name]["y"],
                    0.0, places=6)
        self.assertEqual(self._group(after)["dx"], delta_x)
        self.assertEqual(self._saved_count(), 1)
        reloaded = self.bridge.get_page_link_groups(TEMPLATE_ID, PAGE_SLUG)
        self.assertEqual(self._group(reloaded)["dx"], delta_x)

    def test_spacing_distributes_proportionally_and_preview_reflects(self):
        baseline_img = self._render()
        step = 12.0
        adjusted = self.bridge.adjust_link_group_spacing(
            TEMPLATE_ID, PAGE_SLUG, self.group_id, delta_spacing_px=step)
        self.assertTrue(adjusted["ok"], adjusted.get("error"))
        after = self.bridge.get_page_link_groups(TEMPLATE_ID, PAGE_SLUG)
        before_group, after_group = self._group(self.base), self._group(after)
        self.assertEqual(after_group["spacing_delta_px"], step)
        self.assertAlmostEqual(
            after_group["price_baseline_deltas"][0]
            - before_group["price_baseline_deltas"][0], step, places=4)
        for before_pair, after_pair in zip(before_group["pairs"], after_group["pairs"]):
            line = before_pair["line_index"]
            expected_dy = line * step
            self.assertAlmostEqual(after_pair["dy_offset"], expected_dy, places=4)
            for box_name in ("dish_box", "price_box"):
                self.assertAlmostEqual(
                    after_pair[box_name]["y"] - before_pair[box_name]["y"],
                    expected_dy / float(self.base["height"]), places=4)
            self.assertEqual(after_pair["dish_box"]["y"], after_pair["price_box"]["y"])
        self.assertEqual(self._saved_count(), 1)
        changed_img = self._render()
        self.assertGreater(int(np.abs(changed_img - baseline_img).max()), 8)

    def test_reset_link_group_restores_defaults_and_preview(self):
        baseline_img = self._render()
        self.bridge.move_link_group(
            TEMPLATE_ID, PAGE_SLUG, self.group_id, delta_x_px=20, delta_y_px=0)
        self.bridge.adjust_link_group_spacing(
            TEMPLATE_ID, PAGE_SLUG, self.group_id, delta_spacing_px=12)
        dirty = self.bridge.get_page_link_groups(TEMPLATE_ID, PAGE_SLUG)
        self.assertEqual(self._group(dirty)["dx"], 20.0)
        self.assertEqual(self._group(dirty)["spacing_delta_px"], 12.0)
        self.assertGreater(int(np.abs(self._render() - baseline_img).max()), 8)

        reset = self.bridge.reset_link_group(TEMPLATE_ID, PAGE_SLUG, self.group_id)
        self.assertTrue(reset["ok"], reset.get("error"))
        clean_group = self._group(reset)
        self.assertEqual(clean_group["dx"], 0.0)
        self.assertEqual(clean_group["dy"], 0.0)
        self.assertEqual(clean_group["spacing_delta_px"], 0.0)
        self.assertEqual(self._pair(reset, "PANADERÍA")["dish_box"],
                         self._pair(self.base, "PANADERÍA")["dish_box"])
        self.assertEqual(self._saved_count(), 0)
        self.assertTrue(np.array_equal(self._render(), baseline_img))


if __name__ == "__main__":
    unittest.main()
