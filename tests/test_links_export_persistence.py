"""Fase D End-to-End: Persistencia de Ligas (dx, dy, spacing_delta) en exportacion real.

Verifica sobre una copia temporal aislada de ``out/phase2/mvc_bound.sqlite`` y
``out/phase5/compiled_all/desayunos_1_4/manifest.json`` (``Pag 1``):
  1. Exportacion base (sin Ligas guardadas) genera JPG sRGB y PDF CMYK validos,
     y un LinkGroup con offsets 0 es 100% bit-a-bit identico.
  2. Guardar un LinkGroup con ``dx=+35, dy=+90, spacing_delta=+14`` en SQLite y
     ejecutar ``standalone_exporter.export_from_manifest(...)``:
       - El JPG y el PDF CMYK pasan ``post_validator.validate_review_jpgs`` y
         ``post_validator.validate_pdf_cmyk``.
       - Los pixeles del JPG exportado a 300 DPI se desplazan realmente respecto
         al baseline: la region antigua de plato y precio queda limpia a color
         papel, y tanto la tinta del plato como la del precio aparecen en las
         coordenadas desplazadas alineadas horizontalmente (``|Δy| <= 3 px``).
  3. ``autocarta/engines/jsx/batch_update.jsx`` mantiene sintaxis 100% ES3
     (sin ``const``, ``let``, ``=>``, llaves balanceadas) y soporta
     ``layout_moves`` con ``layer.translate(UnitValue(dx, "px"), UnitValue(dy, "px"))``.
"""
from __future__ import annotations

import copy
from dataclasses import replace
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest

import numpy as np
import pytest
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from autocarta import links_model
from autocarta.exporter import post_validator as PV
from autocarta.exporter import standalone_exporter as SE

MANIFEST_PATH = os.path.join(
    ROOT, "out", "phase5", "compiled_all", "desayunos_1_4", "manifest.json"
)
COMPILED_DIR = os.path.join(ROOT, "out", "phase5", "compiled_all", "desayunos_1_4")
ORIG_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
JSX_PATH = os.path.join(ROOT, "autocarta", "engines", "jsx", "batch_update.jsx")
TEMPLATE_ID = 5
PAGE_SLUG = "pag1"


def _ink_stats(rgb_arr: np.ndarray, x0: int, x1: int, y0: float, y1: float,
               threshold: float = 120.0) -> dict:
    """Estadisticas de tinta oscura en una ventana [y0:y1, x0:x1] a 300 DPI."""
    h, w = rgb_arr.shape[:2]
    ya, yb = max(0, int(round(y0))), min(h, int(round(y1)))
    xa, xb = max(0, int(round(x0))), min(w, int(round(x1)))
    if yb <= ya or xb <= xa:
        return {"count": 0, "cy": None, "cx": None, "top": None, "bottom": None}
    patch = rgb_arr[ya:yb, xa:xb].astype(np.float64)
    mask = patch.mean(axis=2) < threshold
    count = int(mask.sum())
    if count == 0:
        return {"count": 0, "cy": None, "cx": None, "top": None, "bottom": None}
    row_counts = mask.sum(axis=1).astype(np.float64)
    col_counts = mask.sum(axis=0).astype(np.float64)
    rows = np.nonzero(row_counts > 0)[0]
    cols = np.nonzero(col_counts > 0)[0]
    cy = float((rows * row_counts[rows]).sum() / row_counts[rows].sum() + ya)
    cx = float((cols * col_counts[cols]).sum() / col_counts[cols].sum() + xa)
    top = int(rows[0]) + ya
    bottom = int(rows[-1]) + ya
    return {"count": count, "cy": cy, "cx": cx, "top": top, "bottom": bottom}


def test_move_dish_uses_paper_fill_and_carries_tail_under_price():
    """Al mover una fila ligada, el hueco se rellena con papel del bloque y la
    descripción que corre bajo el precio se mueve completa.

    Antes: el color de papel se muestreaba 3 px a la derecha del texto; si esa
    tira caía sobre la cola de la descripción (bajo el precio), se pintaba una
    barra oscura a lo ancho de la fila. Además el bloque se cortaba 10 px antes
    del precio y la cola quedaba estática. Regresión B3 Comidas Pag 1.
    """
    from autocarta import preview_engine as PE

    paper, ink = 20, 190
    bg = np.full((120, 320, 4), paper, dtype=np.uint8)
    bg[30:50, 40:250] = ink  # fila de plato que pasa por debajo del precio
    old_layout = {"rows": [(18, 63)], "block": (18, 63), "x0": 37, "x1": 200}

    # 1) Ninguna barra oscura en la banda borrada (el tope x1 cae dentro del texto).
    arr_old = bg.copy()
    assert SE._move_dish_with_price(arr_old, bg, old_layout, [12.0], [0.0],
                                   safe_mode=True) is not None
    assert int(arr_old[30:40, 60:190].max()) < 60, "se pintó una barra oscura"

    # 2) El bloque nuevo incluye la cola bajo el precio y se mueve con la fila.
    layout = SE._dish_ink_layout(bg, [45], 20, 1.0, 210.0, x_right_px=270.0)
    assert layout is not None and layout["x1"] > 200
    move_layout = {**layout, "rows": [(18, 63)], "block": (18, 63)}
    arr_new = bg.copy()
    assert SE._move_dish_with_price(arr_new, bg, move_layout, [12.0], [0.0],
                                   safe_mode=True) is not None
    assert int(arr_new[30:40, 210:245].max()) < 60, "la cola se quedó en el viejo Y"
    assert int(arr_new[50:58, 210:245].max()) > 150, "la cola no se movió"

    # La vista previa usa el mismo modelo: mismo corte extendido y mismo papel.
    layout_p = PE._dish_ink_layout(bg, [45], 20, 1.0, 210.0, x_right_px=270.0)
    assert layout_p is not None and layout_p["x1"] > 200
    arr_p = bg.copy()
    assert PE._move_dish_with_price(arr_p, bg, old_layout, [12.0], [0.0],
                                    bg_entry=None, safe_mode=True) is not None
    assert int(arr_p[30:40, 60:190].max()) < 60, "preview pintó una barra oscura"


def _strip_jsx_comments_and_strings(source: str) -> str:
    """Elimina comentarios /*...*/, //... y literales de string/regex para chequeo ES3."""
    out = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] not in "\r\n":
                i += 1
        elif ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                i += 1
            i += 2
        elif ch in ('"', "'"):
            quote = ch
            out.append(" ")
            i += 1
            while i < n and source[i] != quote:
                if source[i] == "\\":
                    i += 2
                else:
                    i += 1
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


@unittest.skipUnless(
    os.path.isfile(ORIG_DB) and os.path.isfile(MANIFEST_PATH),
    "faltan mvc_bound.sqlite o compiled_all/desayunos_1_4/manifest.json",
)
class TestLinksExportPersistence(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autocarta_links_export_", dir=ROOT)
        self.db_path = os.path.join(self._tmp.name, "mvc_bound_copy.sqlite")
        src = sqlite3.connect("file:%s?mode=ro" % ORIG_DB.replace("\\", "/"), uri=True)
        dst = sqlite3.connect(self.db_path)
        try:
            src.backup(dst)
            has_table = dst.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_link_groups'"
            ).fetchone()
            if has_table:
                dst.execute("DELETE FROM price_link_groups")
                dst.commit()
        finally:
            dst.close()
            src.close()

        with open(MANIFEST_PATH, encoding="utf-8") as fh:
            full_manifest = json.load(fh)
        pag1 = next(
            p for p in full_manifest["pages"]
            if str(p.get("slug") or "").lower() == PAGE_SLUG
        )
        pag1 = copy.deepcopy(pag1)
        pag1["background_path"] = os.path.join(COMPILED_DIR, pag1["background"])
        self.manifest = {
            **{k: copy.deepcopy(v) for k, v in full_manifest.items() if k != "pages"},
            "compiled_dir": COMPILED_DIR,
            "pages": [pag1],
        }
        self.opts = SE.ExportOptions(
            export_review_jpg=True,
            highlight_changes=False,
            export_print_pdf=True,
            export_flat_tiff=False,
            jpg_quality=92,
            ascii_arrow=True,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _export_to(self, subdir: str):
        out_dir = os.path.join(self._tmp.name, subdir)
        manifest_input = copy.deepcopy(self.manifest)
        snapshot_before = copy.deepcopy(manifest_input)
        report = SE.export_from_manifest(manifest_input, self.db_path, out_dir, self.opts)
        # Invariante: export_from_manifest jamas muta el manifest del llamador.
        self.assertEqual(manifest_input, snapshot_before)
        self.assertTrue(report.ok)
        jpgs = [f["path"] for f in report.files if f["type"] == "review_jpg"]
        pdfs = [f["path"] for f in report.files if f["type"] == "print_pdf"]
        self.assertEqual(len(jpgs), 1)
        self.assertEqual(len(pdfs), 1)
        jpg_val = PV.validate_review_jpgs(jpgs, expected_pages=1)
        self.assertTrue(jpg_val["ok"], jpg_val.get("errors"))
        pdf_val = PV.validate_pdf_cmyk(
            pdfs[0],
            expected_pages=1,
            expected_dpi=300.0,
            expected_width_px=2954,
            expected_height_px=4134,
        )
        self.assertTrue(pdf_val["ok"], pdf_val.get("errors"))
        with Image.open(jpgs[0]) as im:
            rgb_arr = np.asarray(im.convert("RGB")).copy()
        return report, rgb_arr, jpgs[0], pdfs[0]

    @pytest.mark.slow
    def test_baseline_and_moved_link_group_persist_in_300dpi_print_exports(self):
        # 1. Exportar baseline sin Ligas guardadas -> JPG y PDF CMYK validos.
        _rep_base, base_rgb, _base_jpg, _base_pdf = self._export_to("baseline")
        self.assertEqual(base_rgb.shape, (4134, 2954, 3))

        # Verificar que un LinkGroup guardado con todos los offsets en 0 es un
        # no-op 100% bit-a-bit identico al baseline.
        page = self.manifest["pages"][0]
        built_groups = links_model.build_link_groups_from_manifest(page)
        self.assertEqual(len(built_groups), 1)
        zero_group = replace(built_groups[0], template_id=TEMPLATE_ID, page_slug=PAGE_SLUG)
        conn = sqlite3.connect(self.db_path)
        try:
            links_model.save_link_group(conn, zero_group)
        finally:
            conn.close()
        _rep_zero, zero_rgb, _, _ = self._export_to("zero_offsets")
        self.assertTrue(np.array_equal(base_rgb, zero_rgb))

        # 2. Guardar LinkGroup con dx=+35, dy=+90, spacing_delta=+14 via links_model.
        dx, dy, spacing_delta = 35.0, 90.0, 14.0
        moved_group = zero_group
        for pair in list(moved_group.pairs):
            moved_group = links_model.apply_linked_move(
                moved_group, pair.slot_id, delta_y=dy, delta_x_price=dx
            )
        spaced = links_model.apply_group_spacing(moved_group, spacing_delta)
        moved_group = spaced["group"]

        conn = sqlite3.connect(self.db_path)
        try:
            links_model.save_link_group(conn, moved_group)
        finally:
            conn.close()

        _rep_moved, moved_rgb, _moved_jpg, _moved_pdf = self._export_to("moved_ligas")
        self.assertEqual(moved_rgb.shape, (4134, 2954, 3))
        self.assertFalse(np.array_equal(base_rgb, moved_rgb))

        # Geometria original del bloque de plato y precio en Pag 1 a 300 DPI.
        pl = page["price_layers"][0]
        geom0 = SE._price_layer_geometry(pl, 1.0)
        self.assertIsNotNone(geom0)
        baselines0 = [float(geom0["baselines"][k]) for k in sorted(geom0["baselines"])]
        with Image.open(page["background_path"]) as bg_im:
            bg_cmyk = np.asarray(bg_im)
        layout = SE._dish_ink_layout(
            bg_cmyk, baselines0, float(geom0["font_px"]), 1.0, float(pl["bbox"]["left"])
        )
        self.assertIsNotNone(layout)

        dish_x0, dish_x1 = layout["x0"], layout["x1"]
        price_x0, price_x1 = int(pl["bbox"]["left"]) - 4, int(pl["bbox"]["right"]) + 20

        # Region antigua de la fila 0 (y=954..1022): como dy=+90 desplaza la fila 0
        # a y=1044..1112, la banda original y=954..1022 debe quedar limpia (color papel)
        # tanto en la columna de plato como en la columna de precio.
        row0_y0, row0_y1 = layout["rows"][0]
        old_dish_base = _ink_stats(base_rgb, dish_x0, dish_x1, row0_y0, row0_y1)
        old_dish_moved = _ink_stats(moved_rgb, dish_x0, dish_x1, row0_y0, row0_y1)
        old_price_base = _ink_stats(base_rgb, price_x0, price_x1, row0_y0, row0_y1)
        old_price_moved = _ink_stats(moved_rgb, price_x0, price_x1, row0_y0, row0_y1)

        self.assertGreater(old_dish_base["count"], 1500)
        self.assertEqual(old_dish_moved["count"], 0, "quedo fantasma de plato en posicion antigua")
        self.assertGreater(old_price_base["count"], 400)
        self.assertEqual(old_price_moved["count"], 0, "quedo fantasma de precio en posicion antigua")

        # Verificar desplazamiento exacto en X (+35 px) y en Y (+90 + k*14 px) y
        # alineacion horizontal plato<->precio (|Δy| <= 3 px) en las coordenadas movidas.
        for k in range(3):
            expected_shift_y = dy + k * spacing_delta
            ry0, ry1 = layout["rows"][k]

            base_dish = _ink_stats(base_rgb, dish_x0, dish_x1, ry0, ry1)
            base_price = _ink_stats(base_rgb, price_x0, price_x1, ry0, ry1)
            self.assertGreater(base_dish["count"], 1000)
            self.assertGreater(base_price["count"], 400)

            moved_dish = _ink_stats(
                moved_rgb,
                dish_x0 + int(dx),
                dish_x1 + int(dx),
                ry0 + expected_shift_y,
                ry1 + expected_shift_y,
            )
            moved_price = _ink_stats(
                moved_rgb,
                price_x0 + int(dx),
                price_x1 + int(dx),
                ry0 + expected_shift_y,
                ry1 + expected_shift_y,
            )
            self.assertGreater(moved_dish["count"], 1000, "falta tinta de plato movido en fila %d" % k)
            self.assertGreater(moved_price["count"], 400, "falta tinta de precio movido en fila %d" % k)

            dish_shift_y = moved_dish["cy"] - base_dish["cy"]
            price_shift_y = moved_price["cy"] - base_price["cy"]
            self.assertLessEqual(abs(dish_shift_y - expected_shift_y), 1.5)
            self.assertLessEqual(abs(price_shift_y - expected_shift_y), 1.5)
            self.assertLessEqual(abs(dish_shift_y - price_shift_y), 1.0)

            dish_shift_x = moved_dish["cx"] - base_dish["cx"]
            price_shift_x = moved_price["cx"] - base_price["cx"]
            self.assertLessEqual(abs(dish_shift_x - dx), 1.5)
            self.assertLessEqual(abs(price_shift_x - dx), 1.5)

            # Alineacion horizontal plato <-> precio en la nueva coordenada Y (|Δy| <= 3 px).
            self.assertLessEqual(
                abs(moved_dish["top"] - moved_price["top"]),
                3.0,
                "desalineacion vertical tope plato vs precio en fila %d: %s vs %s"
                % (k, moved_dish["top"], moved_price["top"]),
            )
            base_rel_y = base_dish["cy"] - base_price["cy"]
            moved_rel_y = moved_dish["cy"] - moved_price["cy"]
            self.assertLessEqual(
                abs(moved_rel_y - base_rel_y),
                1.5,
                "deriva vertical centroide plato vs precio en fila %d: %.2f vs %.2f"
                % (k, moved_rel_y, base_rel_y),
            )

    def test_batch_update_jsx_es3_syntax_and_layout_moves_support(self):
        self.assertTrue(os.path.isfile(JSX_PATH))
        with open(JSX_PATH, encoding="utf-8") as fh:
            raw = fh.read()
        code = _strip_jsx_comments_and_strings(raw)

        # 1. Prohibido ES6+: const, let, arrow functions (=>), template literals (`).
        self.assertIsNone(re.search(r"\bconst\b", code), "batch_update.jsx contiene 'const'")
        self.assertIsNone(re.search(r"\blet\b", code), "batch_update.jsx contiene 'let'")
        self.assertNotIn("=>", code, "batch_update.jsx contiene arrow function '=>'")
        self.assertNotIn("`", code, "batch_update.jsx contiene template literal '`'")

        # 2. Balance de llaves {}, parentesis () y corchetes [].
        pairs = {"}": "{", ")": "(", "]": "["}
        opens = set(pairs.values())
        stack = []
        for idx, ch in enumerate(code):
            if ch in opens:
                stack.append((ch, idx))
            elif ch in pairs:
                self.assertTrue(stack, "cierre inesperado %r en pos %d" % (ch, idx))
                top, _pos = stack.pop()
                self.assertEqual(top, pairs[ch], "desbalance %r vs %r en pos %d" % (top, ch, idx))
        self.assertEqual(stack, [], "bloques sin cerrar en batch_update.jsx: %r" % (stack,))

        # 3. Soporte de layout_moves y layer.translate(UnitValue(dx, "px"), UnitValue(dy, "px")).
        self.assertIn("JOB.layout_moves", raw)
        self.assertIn('layer.translate(UnitValue(dx, "px"), UnitValue(dy, "px"))', raw)
        self.assertIn("RESULT.layout_moves", raw)
        self.assertIn("jl.expected_visible === false", raw)


if __name__ == "__main__":
    unittest.main()
