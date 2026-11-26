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
from unittest import mock

import numpy as np
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta import links_model
from autocarta import preview_engine as PE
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


def _ink_centroid(img: np.ndarray, x0: int, x1: int, y0: float, y1: float,
                  threshold: float = 120.0):
    """Centroide Y y numero de pixeles de tinta oscura dentro de una ventana."""
    ya, yb = max(0, int(y0)), min(img.shape[0], int(y1))
    if yb <= ya or x1 <= x0:
        return None, 0
    mask = img[ya:yb, x0:x1].mean(axis=2) < threshold
    counts = mask.sum(axis=1).astype(float)
    rows = np.nonzero(counts)[0]
    if rows.size == 0:
        return None, 0
    return float((rows * counts[rows]).sum() / counts[rows].sum() + ya), int(mask.sum())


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
            self.assertIsNotNone(pair["slot_db_id"])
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

    def test_selection_boxes_match_rendered_ink_rows(self):
        """Cada caja envuelve la tinta real: filas 0/1 no solapadas y ordenadas."""
        img = self._render()
        height_px, width_px = img.shape[:2]
        rows = [self._pair(self.base, "PANADERÍA"),
                self._pair(self.base, "MUFFIN DE LA CASA")]
        centres = []
        for pair in rows:
            box = pair["price_box"]
            top = box["y"] * height_px
            h = box["h"] * height_px
            x0 = int(pair["dish_box"]["x"] * width_px)
            x1 = int((pair["dish_box"]["x"] + pair["dish_box"]["w"]) * width_px)
            cy, count = _ink_centroid(img, x0, x1, top - 12, top + h + 12)
            self.assertIsNotNone(cy, "sin tinta de plato en %s" % pair["display_name"])
            self.assertGreater(count, 100)
            self.assertLess(abs(cy - (top + h / 2.0)), 10.0)
            self.assertLess(box["y"], pair["baseline_y"])
            self.assertLess(pair["baseline_y"], box["y"] + box["h"])
            centres.append(cy)
        self.assertLess(centres[0], centres[1])
        top0 = rows[0]["price_box"]["y"]
        bottom0 = top0 + rows[0]["price_box"]["h"]
        top1 = rows[1]["price_box"]["y"]
        self.assertLess(top0, top1)
        self.assertLess(bottom0, top1)

    def test_dish_text_moves_together_with_price_after_move_and_spacing(self):
        """El plato rasterizado se reestampa con el mismo dx/dy que su precio."""
        baseline = self._render()
        height_px, width_px = baseline.shape[:2]
        self.bridge.move_link_group(
            TEMPLATE_ID, PAGE_SLUG, self.group_id,
            delta_x_px=0, delta_y_px=80)
        self.bridge.adjust_link_group_spacing(
            TEMPLATE_ID, PAGE_SLUG, self.group_id, delta_spacing_px=15)
        after = self.bridge.get_page_link_groups(TEMPLATE_ID, PAGE_SLUG)
        changed = self._render()

        for name in ("PANADERÍA", "MUFFIN DE LA CASA"):
            before_pair = self._pair(self.base, name)
            after_pair = self._pair(after, name)
            old_line = before_pair["baseline_y"] * height_px
            new_line = after_pair["baseline_y"] * height_px
            shift = new_line - old_line
            self.assertGreater(shift, 5.0)

            for box_name in ("dish_box", "price_box"):
                box = before_pair[box_name]
                x0 = int(box["x"] * width_px)
                x1 = int((box["x"] + box["w"]) * width_px)
                cy0, n0 = _ink_centroid(baseline, x0, x1, old_line - 20, old_line + 6)
                cy1, n1 = _ink_centroid(changed, x0, x1, new_line - 20, new_line + 6)
                self.assertIsNotNone(cy0, "sin tinta inicial en %s" % box_name)
                self.assertIsNotNone(cy1, "sin tinta movida en %s" % box_name)
                self.assertGreater(n0, 100)
                self.assertLess(abs((cy1 - cy0) - shift), 5.0)

        first = self._pair(self.base, "PANADERÍA")
        dish = first["dish_box"]
        dx0 = int(dish["x"] * width_px)
        dx1 = int((dish["x"] + dish["w"]) * width_px)
        old_line = first["baseline_y"] * height_px
        _, cleaned = _ink_centroid(changed, dx0, dx1, old_line - 18, old_line - 2)
        _, original = _ink_centroid(baseline, dx0, dx1, old_line - 18, old_line - 2)
        self.assertGreater(original, 100)
        self.assertLess(cleaned, 0.2 * original)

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


class TestLinkPayloadUnits(unittest.TestCase):
    def setUp(self):
        self.bridge = AutoCartaBridge.__new__(AutoCartaBridge)
        self.layer = {
            "layer_index": 10,
            "layer_path": "Pag 1 / BOWL DE FRUTOS ROJOS $169",
            "bbox": {"top": 230, "left": 555, "bottom": 582, "right": 791},
            "text": "BOWL DE FRUTOS ROJOS\r$169\r(240 g)\rYogurt con fruta.",
            "slots": [{
                "layer_index": 10,
                "line_index": 1,
                "dish_layer_path": "Pag 1 / BOWL DE FRUTOS ROJOS $169",
                "is_inline": False,
            }],
        }
        self.pair = links_model.LinkPair(
            slot_id=0,
            dish_label="BOWL DE FRUTOS ROJOS",
            dish_layer_index=-1,
            price_layer_index=10,
            line_index=1,
            dish_bbox={"top": 230, "left": 0, "bottom": 582, "right": 555},
            price_bbox=dict(self.layer["bbox"]),
        )
        self.group = links_model.LinkGroup("ligas:pag1:10", 28, "pag1", [self.pair])
        self.manifest = {"template": {"id": 28}, "width": 1107, "height": 1600}
        self.page = {
            "name": "Pag 1",
            "slug": "pag1",
            "background_info": {"width": 969, "height": 1400},
            "price_layers": [self.layer],
        }

    def test_integrated_box_uses_page_dimensions_and_position_lookup(self):
        payload = self.bridge._serialize_link_payload(
            self.manifest, self.page, [self.group],
            {"_by_pos": {(10, 1): {
                "slot_db_id": 629,
                "product_id": 851,
                "display_name": "BOWL DE FRUTOS ROJOS (240 g)",
            }}},
            geometry={10: {"baselines": {1: 260.0}, "font_px": 25.0}},
            dish_columns={10: (0.0, 500.0)},
        )
        self.assertEqual((payload["width"], payload["height"]), (969, 1400))
        pair = payload["groups"][0]["pairs"][0]
        self.assertEqual(pair["slot_id"], 0)
        self.assertEqual(pair["slot_db_id"], 629)
        self.assertEqual(pair["product_id"], 851)
        self.assertEqual(pair["display_name"], "BOWL DE FRUTOS ROJOS (240 g)")
        self.assertAlmostEqual(pair["dish_box"]["x"], 555 / 969, places=6)
        self.assertAlmostEqual(pair["dish_box"]["w"], 236 / 969, places=6)
        self.assertAlmostEqual(pair["price_box"]["x"], pair["dish_box"]["x"], places=6)
        self.assertAlmostEqual(pair["baseline_y"], 260 / 1400, places=6)
        self.assertAlmostEqual(pair["dish_box"]["y"], 240 / 1400, places=6)

    def test_enrich_keeps_integrated_dish_inside_price_layer(self):
        enriched = self.bridge._enrich_link_group(
            self.group, {}, manifest=self.manifest, page=self.page)
        dish = enriched.pairs[0].dish_bbox
        self.assertEqual((dish["left"], dish["right"]), (555.0, 791.0))

    def test_dimensions_fall_back_to_actual_background_image(self):
        with tempfile.TemporaryDirectory(prefix="autocarta_link_dims_") as tmp:
            bg_path = os.path.join(tmp, "bg.png")
            Image.new("RGB", (320, 200), "white").save(bg_path)
            manifest_path = os.path.join(tmp, "manifest.json")
            page = dict(self.page, background_info={}, background="bg.png")
            payload = self.bridge._serialize_link_payload(
                {}, page, [self.group], {}, manifest_path=manifest_path)
        self.assertEqual((payload["width"], payload["height"]), (320, 200))

    def test_dish_column_scan_skips_integrated_layers(self):
        with tempfile.TemporaryDirectory(prefix="autocarta_link_scan_") as tmp:
            bg_path = os.path.join(tmp, "bg.png")
            Image.new("RGB", (10, 10), "white").save(bg_path)
            with mock.patch.object(PE._CACHE, "manifest_with_key",
                                   return_value=(("fixture",), self.manifest)), \
                    mock.patch.object(PE, "_bg_path", return_value=bg_path), \
                    mock.patch.object(PE._CACHE, "background", return_value={
                        "scale": 1.0, "cmyk": np.zeros((10, 10, 4), dtype=np.uint8),
                    }), \
                    mock.patch.object(PE, "_dish_ink_layout") as scan:
                columns = PE.page_dish_columns("unused.json", self.manifest, self.page, "")
        scan.assert_not_called()
        self.assertEqual(columns[10], (555.0, 791.0))


if __name__ == "__main__":
    unittest.main()
