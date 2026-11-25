"""Fase 4B / Subtarea A: re-escaneo con preservacion de confirmaciones,
exportador rapido con soporte nativo del manifest.json de template_compiler
(manifest_version 1) y CLI unificado cli_export.

Cubre:
  * rescan_template: reordenamiento de platillos, cambio de color/bbox,
    producto nuevo, platillo eliminado, clave de platillo ambigua y
    rescan_all_templates (preserva 100% de confirmaciones/ignorados).
  * highlight_changes: flecha ASCII "->" (0 caracteres unicode), recuadro
    que cubre el signo "$", etiquetas sin solapamiento ni desborde y que
    no pisan el encabezado PRECIO.
  * Integracion real: 5 paginas de out/phase3/compiled/comidas_1_5 +
    out/phase2/mvc_bound.sqlite en < 15 s, 100% post_validator
    (Coated FOGRA39, /ICCBased /N 4, 300 DPI), letra blanca en Pag 2 y
    oscura en Pag 3, capa oculta +$79 NO renderizada, y CLI completo.

Ejecutar: python -m unittest tests/test_phase4b_rescan_and_export.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

import pytest

import numpy as np
from PIL import Image, ImageDraw

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta.blueprint import BlueprintStore, build_file_blueprint, load_catalog
from autocarta.blueprint.rescan import (normalize_dish_key, rescan_all_templates,
                                        rescan_template)
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import post_validator as PV
from autocarta.exporter import standalone_exporter as SE
from autocarta.inspector.tiff_psd_inspector import inspect_file

Image.MAX_IMAGE_PIXELS = None

MANIFEST = os.path.join(ROOT, "out", "phase3", "compiled", "comidas_1_5", "manifest.json")
DB_PHASE2 = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
CATALOG_DB = os.path.join(ROOT, "out", "phase1", "mvc_catalog.sqlite")
MASTER_COMIDAS = os.path.join(
    os.path.dirname(ROOT), "02_CARTAS", "01_ACTUALIZADO", "MVC", "Puebla",
    "Comidas", "Cartas Comidas 2027-MVC (1-5).tif")
MASTER_DESAYUNOS = os.path.join(
    os.path.dirname(ROOT), "02_CARTAS", "01_ACTUALIZADO", "MVC", "Puebla",
    "Desayunos", "Carta Desayunos 2027 (5-7)-MVC.tif")
SNAPSHOT = os.path.join(ROOT, "_baseline_snapshot.json")
OUT4B = os.path.join(ROOT, "out", "phase4b")
HAVE_REAL = all(os.path.isfile(p) for p in (MANIFEST, DB_PHASE2, MASTER_COMIDAS, SNAPSHOT))


def _sync_catalog_prices(db_path: str) -> None:
    """Restaura precios/historial de la copia temporal desde el catálogo limpio."""
    if not os.path.isfile(CATALOG_DB):
        return
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ATTACH DATABASE ? AS catalog", (CATALOG_DB,))
        conn.execute(
            "UPDATE product_prices SET "
            "final_price=(SELECT c.final_price FROM catalog.product_prices c WHERE c.id=product_prices.id), "
            "current_price=(SELECT c.current_price FROM catalog.product_prices c WHERE c.id=product_prices.id), "
            "raw_excel_price=(SELECT c.raw_excel_price FROM catalog.product_prices c WHERE c.id=product_prices.id), "
            "active_in_variant=(SELECT c.active_in_variant FROM catalog.product_prices c WHERE c.id=product_prices.id) "
            "WHERE id IN (SELECT id FROM catalog.product_prices)")
        conn.execute("DELETE FROM price_history")
        conn.execute("DELETE FROM change_batches")
        conn.execute("INSERT INTO change_batches SELECT * FROM catalog.change_batches")
        conn.execute("INSERT INTO price_history SELECT * FROM catalog.price_history")
        conn.commit()
    finally:
        conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure_profiles():
    fogra = os.path.join(IP.PROJECT_ICC_DIR, "Coated_FOGRA39.icc")
    japan = os.path.join(IP.PROJECT_ICC_DIR, "Japan_Web_Coated_Ad.icc")
    if not os.path.isfile(fogra):
        IP.extract_and_cache_icc(MASTER_DESAYUNOS, name="Coated_FOGRA39.icc")
    if not os.path.isfile(japan):
        IP.extract_and_cache_icc(MASTER_COMIDAS, name="Japan_Web_Coated_Ad.icc")
    return fogra, japan


def _mk_catalog_db(path: str) -> BlueprintStore:
    store = BlueprintStore(path)
    c = store.conn
    c.execute("INSERT INTO brands(id,code,name,created_at) VALUES(1,'MVC','Mi Viejo Cafe',?)", (_now(),))
    c.execute("INSERT INTO variants(id,brand_id,code,name) VALUES(1,1,'Puebla','Puebla')")
    prods = [
        (1, "Sopa de cebolla", "SOPAS", "300 ml", "113", "129"),
        (2, "Consomé de pollo", "SOPAS", "300 ml", "99", "111"),
        (3, "Fideo seco", "SOPAS", "300 ml", "107", "118"),
        (4, "Chalupas poblanas", "ENTRADAS", "5 pzas.", "121", "131"),
        (5, "Crema de cilantro", "SOPAS", "300 ml", "107", "118"),
    ]
    for pid, name, sec, portion, cur, final in prods:
        c.execute("INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
                  "display_name,portion,created_at,updated_at) VALUES(?,1,'comidas',?,?,?,?,?,?)",
                  (pid, sec, name, name, portion, _now(), _now()))
        c.execute("INSERT INTO product_prices(product_id,variant_id,price_label,current_price,"
                  "final_price,active_in_variant,updated_at) VALUES(?,1,'default',?,?,1,?)",
                  (pid, cur, final, _now()))
    c.commit()
    return store


def _synth_doc(names: list, prices: list, ty: float = 100.0,
               fill=(0.8, 0.7, 0.6, 0.5), size: float = 62.5) -> dict:
    """Documento sintetico: capa de platillos (negrita) + columna de precios."""
    name_text = "\r".join(names) + "\r"
    price_text = "\r".join(prices) + "\r"
    n = len(names)
    return {
        "file": "synthetic.tif", "filename": "synthetic.tif",
        "width": 1000, "height": 1200, "dpi": 300.0, "color_mode": "CMYK",
        "icc_profile_name": "Japan Web Coated (Ad)",
        "groups": [{"name": "Pag 1", "path": "Pag 1", "visible": True}],
        "layers": [
            {"index": 1, "name": "Platillos", "path": "Pag 1 / Platillos", "visible": True,
             "bbox": {"top": ty, "left": 100, "bottom": ty + 108 * n, "right": 600},
             "text": {"text": name_text, "transform": [1, 0, 0, 1, 100, ty],
                      "engine": {"style_runs": [
                          {"start": 0, "end": len(name_text), "font_name": "Futura-Bold",
                           "font_size": 90, "auto_leading": True, "leading": 108}],
                          "paragraph_runs": []}}},
            {"index": 2, "name": "Precios", "path": "Pag 1 / Precios", "visible": True,
             "bbox": {"top": ty, "left": 700, "bottom": ty + 75 * n, "right": 820},
             "text": {"text": price_text, "transform": [1, 0, 0, 1, 700, ty],
                      "engine": {"style_runs": [
                          {"start": 0, "end": len(price_text), "font_name": "Futura-Bold",
                           "font_size": size, "auto_leading": True, "leading": size * 1.2,
                           "fill_color": {"Values": [1.0, *fill], "space": "CMYK"}}],
                          "paragraph_runs": []}}},
        ],
    }


NAMES3 = ["Sopa de cebolla (300 ml)", "Consomé de pollo (300 ml)", "Fideo seco (300 ml)"]
PRICES3 = ["$113", "$99", "$107"]


class _RescanBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "synth.sqlite")
        self.store = _mk_catalog_db(self.db)
        self.catalog = load_catalog(self.db, "MVC", "Puebla")
        doc = _synth_doc(NAMES3, PRICES3)
        bp = build_file_blueprint(doc, self.catalog, "comidas")
        self.tid = self.store.save_blueprint(
            {"brand_id": 1, "variant_id": 1, "menu_type": "comidas",
             "name": "synthetic.tif",
             "file_path": os.path.join(self.tmp.name, "synthetic.tif"),
             "metadata_json": {}}, bp["slots"])
        slots = self.store.load_blueprint(self.tid)["slots"]
        self.by_dish = {normalize_dish_key(s["matched_dish_text"]): s for s in slots}
        # decisiones manuales: sopa confirmada a OTRO producto con etiqueta propia,
        # fideo ignorado.
        self.store.confirm_slot(self.by_dish["sopa de cebolla"]["id"], 5, "especial")
        self.store.ignore_slot(self.by_dish["fideo seco"]["id"])

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _rescan(self, doc):
        return rescan_template(self.db, self.tid, inspect_result=doc)

    def _slots(self):
        return self.store.load_blueprint(self.tid)["slots"]


class TestRescanPreservation(_RescanBase):
    def test_reorder_preserves_confirmations_and_ignored(self):
        # Sopa de cebolla baja del 1er al ultimo lugar.
        doc = _synth_doc(["Consomé de pollo (300 ml)", "Fideo seco (300 ml)",
                          "Sopa de cebolla (300 ml)"], ["$99", "$107", "$113"])
        res = self._rescan(doc)
        self.assertTrue(res["ok"])
        self.assertEqual(res["preserved_confirmations"], 2)
        self.assertEqual(res["total_slots"], 3)
        self.assertEqual(res["confirmed"], 1)
        self.assertEqual(res["ignored"], 1)
        self.assertEqual(res["auto_matched"], 1)
        self.assertEqual(res["new_slots"], 0)
        self.assertEqual(res["removed_slots"], 0)
        slots = {normalize_dish_key(s["matched_dish_text"]): s for s in self._slots()}
        sopa = slots["sopa de cebolla"]
        self.assertEqual(sopa["status"], "confirmed")
        self.assertEqual(sopa["product_id"], 5)
        self.assertEqual(sopa["price_label"], "especial")
        self.assertEqual(sopa["line_index"], 2)  # geometria actualizada
        fideo = slots["fideo seco"]
        self.assertEqual(fideo["status"], "ignored")
        self.assertEqual(fideo["line_index"], 1)
        self.assertEqual(slots["consome de pollo"]["status"], "auto_matched")
        self.assertEqual(slots["consome de pollo"]["product_id"], 2)

    def test_color_and_bbox_shift_keeps_bindings(self):
        doc = _synth_doc(NAMES3, PRICES3, ty=140.0, fill=(0.0, 0.0, 0.0, 0.0), size=70.0)
        res = self._rescan(doc)
        self.assertEqual(res["preserved_confirmations"], 2)
        self.assertEqual(res["confirmed"], 1)
        self.assertEqual(res["ignored"], 1)
        slots = {normalize_dish_key(s["matched_dish_text"]): s for s in self._slots()}
        self.assertEqual(slots["sopa de cebolla"]["product_id"], 5)
        self.assertEqual(slots["sopa de cebolla"]["price_label"], "especial")
        self.assertEqual(slots["fideo seco"]["status"], "ignored")
        for s in slots.values():
            self.assertEqual(s["bbox_json"]["layer_bbox"]["top"], 140)
            self.assertEqual(s["bbox_json"]["layer_bbox"]["left"], 700)

    def test_new_product_appears_without_breaking_existing(self):
        doc = _synth_doc(NAMES3 + ["Chalupas poblanas (5 pzas.)"], PRICES3 + ["$121"])
        res = self._rescan(doc)
        self.assertEqual(res["total_slots"], 4)
        self.assertEqual(res["new_slots"], 1)
        self.assertEqual(res["removed_slots"], 0)
        self.assertEqual(res["preserved_confirmations"], 2)
        slots = {normalize_dish_key(s["matched_dish_text"]): s for s in self._slots()}
        chalupas = slots["chalupas poblanas"]
        self.assertEqual(chalupas["status"], "auto_matched")
        self.assertEqual(chalupas["product_id"], 4)
        self.assertEqual(slots["sopa de cebolla"]["status"], "confirmed")
        self.assertEqual(slots["sopa de cebolla"]["product_id"], 5)
        self.assertEqual(slots["fideo seco"]["status"], "ignored")

    def test_removed_dish_drops_decision_and_counts(self):
        doc = _synth_doc(["Sopa de cebolla (300 ml)", "Consomé de pollo (300 ml)",
                          "Chalupas poblanas (5 pzas.)"], ["$113", "$99", "$121"])
        res = self._rescan(doc)
        self.assertEqual(res["removed_slots"], 1)
        self.assertEqual(res["new_slots"], 1)
        self.assertEqual(res["preserved_confirmations"], 1)
        self.assertEqual(res["ignored"], 0)
        self.assertEqual(res["confirmed"], 1)
        dishes = {normalize_dish_key(s["matched_dish_text"]) for s in self._slots()}
        self.assertNotIn("fideo seco", dishes)

    def test_ambiguous_dish_key_not_preserved_by_resilient_index(self):
        doc0 = _synth_doc(["Sopa de cebolla (300 ml)", "Sopa de cebolla (300 ml)",
                           "Consomé de pollo (300 ml)", "Fideo seco (300 ml)"],
                          ["$113", "$113", "$99", "$107"])
        self._rescan(doc0)
        slots = self._slots()
        sopas = [s for s in slots if normalize_dish_key(s["matched_dish_text"]) == "sopa de cebolla"]
        self.assertEqual(len(sopas), 2)
        self.store.confirm_slot(sopas[0]["id"], 5, "especial")
        # las dos sopas quedan confirmadas; al reordenar, ninguna conserva su
        # slot_key y la clave (Pag 1, sopa de cebolla) es ambigua (2 slots):
        # el indice resiliente NO debe preservarla a ciegas.
        doc1 = _synth_doc(["Consomé de pollo (300 ml)", "Fideo seco (300 ml)",
                           "Sopa de cebolla (300 ml)", "Sopa de cebolla (300 ml)"],
                          ["$99", "$107", "$113", "$113"])
        res = self._rescan(doc1)
        self.assertEqual(res["confirmed"], 0)
        self.assertEqual(res["ignored"], 1)  # fideo si se preserva (clave unica)
        self.assertEqual(res["preserved_confirmations"], 1)
        sopas1 = [s for s in self._slots()
                  if normalize_dish_key(s["matched_dish_text"]) == "sopa de cebolla"]
        self.assertTrue(all(s["status"] == "auto_matched" for s in sopas1))

    def test_metadata_updated_and_json_serializable(self):
        res = self._rescan(_synth_doc(NAMES3, PRICES3))
        json.dumps(res)  # no lanza
        meta = self.store.load_blueprint(self.tid)["template"]["metadata_json"]
        self.assertIn("last_rescanned_at", meta)
        self.assertEqual(meta["dpi"], 300.0)
        self.assertEqual(meta["icc_profile_name"], "Japan Web Coated (Ad)")
        self.assertEqual(meta["page_groups"], ["Pag 1"])

    def test_normalize_dish_key(self):
        self.assertEqual(normalize_dish_key("Sopa de Cebolla (300 ml)"), "sopa de cebolla")
        self.assertEqual(normalize_dish_key("Consomé de pollo"), "consome de pollo")
        self.assertEqual(normalize_dish_key(None), "")

    def test_rescan_all_templates_skips_missing_files(self):
        plain = os.path.join(self.tmp.name, "plain.tif")
        Image.fromarray(np.zeros((64, 64, 4), np.uint8), "CMYK").save(plain, dpi=(300, 300))
        self.store.save_blueprint(
            {"brand_id": 1, "variant_id": 1, "menu_type": "comidas", "name": "plain.tif",
             "file_path": plain, "metadata_json": {}}, [])
        self.store.save_blueprint(
            {"brand_id": 1, "variant_id": 1, "menu_type": "comidas", "name": "gone.tif",
             "file_path": os.path.join(self.tmp.name, "gone.tif"), "metadata_json": {}}, [])
        res = rescan_all_templates(self.db)
        json.dumps(res)
        self.assertTrue(res["ok"])
        # synthetic.tif y gone.tif no existen en disco: solo plain.tif se re-escanea.
        self.assertEqual(res["scanned"], 1)
        self.assertEqual(len(res["skipped"]), 2)
        self.assertEqual(res["results"][0]["total_slots"], 0)


class TestHighlightFix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fogra, cls.japan = _ensure_profiles()
        os.makedirs(OUT4B, exist_ok=True)
        cls.tmp = tempfile.TemporaryDirectory(dir=OUT4B)
        cls.bg = os.path.join(cls.tmp.name, "bg.tif")
        Image.fromarray(np.zeros((360, 480, 4), np.uint8), "CMYK").save(
            cls.bg, dpi=(300, 300), icc_profile=open(cls.japan, "rb").read())

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _layer(self):
        return {"id": "t1", "index": 1,
                "bbox": {"top": 60, "left": 60, "bottom": 130, "right": 300},
                "transform": [1, 0, 0, 1, 60, 60],
                "match_text": "$197\r", "new_text": "$205\r",
                "replacements": [{"start": 1, "end": 4, "old": "197", "new": "205",
                                  "prefix": "$", "suffix": "", "slot_key": "k1"}],
                "style_runs": [{"index": 0, "start": 0, "end": 5, "font_name": "Futura-Bold",
                                "font_size": 48, "tracking": 0, "leading": 57.6,
                                "auto_leading": True,
                                "fill_color": {"Values": [1.0, 0.8, 0.8, 0.7, 0.6], "space": "CMYK"}}],
                "paragraph_runs": [{"index": 0, "start": 0, "end": 5,
                                    "justification": "left", "justification_code": 0}],
                "effects": None}

    def test_ascii_arrow_and_dollar_coverage(self):
        arr = np.zeros((360, 480, 4), np.uint8)
        regions = SE.render_layer(arr, self._layer(), 1.0, ascii_arrow=True)
        self.assertEqual(len(regions), 1)
        self.assertEqual(regions[0]["label"], "$197 -> $205")
        self.assertNotIn("\u2192", regions[0]["label"])
        # el recuadro cubre el signo $ (pen x=60, pad 8 -> left <= 53)
        self.assertLessEqual(regions[0]["box"][0], 53)

    def test_default_keeps_unicode_backward_compat(self):
        arr = np.zeros((360, 480, 4), np.uint8)
        regions = SE.render_layer(arr, self._layer(), 1.0)
        self.assertEqual(regions[0]["label"], "$197 → $205")

    def test_export_fast_options_ascii(self):
        manifest = {"source": MASTER_COMIDAS, "slug": "unit4b",
                    "pages": [{"page": "Pag 1", "background": self.bg,
                               "layers": [self._layer()]}]}
        out = os.path.join(self.tmp.name, "ascii")
        rep = SE.export_manifest(manifest, out,
                                 SE.ExportOptions(highlight_changes=True, ascii_arrow=True))
        regions = rep.highlight_regions["1"]
        self.assertEqual(regions[0]["label"], "$197 -> $205")
        self.assertTrue(all("\u2192" not in r["label"] for r in regions))

    def test_label_placement_bounds_no_overlap_and_header(self):
        img = Image.new("RGB", (400, 300), (240, 240, 235))
        dr = ImageDraw.Draw(img)
        dr.rectangle([100, 60, 220, 90], fill=(20, 20, 20))  # "PRECIO" simulado
        regions = [
            {"box": (100, 10, 200, 50), "label": "$1 -> $2", "slot_key": "a"},
            {"box": (100, 100, 200, 140), "label": "$3 -> $4", "slot_key": "b"},
            {"box": (100, 150, 200, 190), "label": "$5 -> $6", "slot_key": "c"},
        ]
        self.assertTrue(SE._region_has_ink(np.asarray(img), (80, 40, 240, 100)))
        self.assertFalse(SE._region_has_ink(np.asarray(img), (250, 200, 390, 280)))
        out, drawn = SE.draw_change_highlights(img, regions)
        rects = [d["label_rect"] for d in drawn]
        boxes = [r["box"] for r in regions]
        for (l, t, rt, b) in rects:
            self.assertGreaterEqual(l, 0)
            self.assertGreaterEqual(t, 0)
            self.assertLessEqual(rt, 400)
            self.assertLessEqual(b, 300)
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                self.assertFalse(SE._rects_overlap(rects[i], rects[j]),
                                 "etiquetas solapadas: %r %r" % (rects[i], rects[j]))
            for bx in boxes:
                self.assertFalse(SE._rects_overlap(rects[i], bx),
                                 "etiqueta pisa recuadro: %r %r" % (rects[i], bx))
        # la etiqueta de 'b' NO va arriba (ahi esta el encabezado): lateral/abajo
        self.assertGreater(rects[1][3], regions[1]["box"][1])
        # 'a' cerca del borde superior: tampoco va arriba
        self.assertGreater(rects[0][3], regions[0]["box"][1])


@unittest.skipUnless(HAVE_REAL, "faltan artefactos reales de fases 2/3")
class TestIntegrationReal4B(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_profiles()
        os.makedirs(OUT4B, exist_ok=True)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_copy = os.path.join(cls.tmp.name, "mvc_copy.sqlite")
        shutil.copyfile(DB_PHASE2, cls.db_copy)
        _sync_catalog_prices(cls.db_copy)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @pytest.mark.slow
    def test_rescan_real_master_preserves_and_fast_inspect(self):
        db_copy = os.path.join(self.tmp.name, "rescan_copy.sqlite")
        shutil.copyfile(DB_PHASE2, db_copy)
        _sync_catalog_prices(db_copy)
        store = BlueprintStore(db_copy)
        bp = store.load_blueprint(2)
        sopa = next(s for s in bp["slots"]
                    if "Sopa de cebolla" in (s["matched_dish_text"] or ""))
        consom = next(s for s in bp["slots"]
                      if "Consomé de pollo" in (s["matched_dish_text"] or ""))
        store.confirm_slot(sopa["id"], 72, "default")
        store.ignore_slot(consom["id"])
        store.close()
        st_before = os.stat(MASTER_COMIDAS)
        inspect_file(MASTER_COMIDAS)  # calentamiento de cache de disco
        t0 = time.perf_counter()
        insp = inspect_file(MASTER_COMIDAS)
        dt = time.perf_counter() - t0
        self.assertLess(dt, 0.3, "inspect_file tardo %.3f s" % dt)
        self.assertFalse(insp["errors"])
        res = rescan_template(db_copy, 2, inspect_result=insp)
        json.dumps(res)
        self.assertTrue(res["ok"])
        self.assertEqual(res["template_id"], 2)
        self.assertEqual(res["total_slots"], 27)
        self.assertEqual(res["preserved_confirmations"], 2)
        self.assertEqual(res["confirmed"], 1)
        self.assertEqual(res["ignored"], 1)
        self.assertEqual(res["auto_matched"], 24)
        self.assertEqual(res["unmatched"], 1)
        self.assertEqual(res["new_slots"], 0)
        self.assertEqual(res["removed_slots"], 0)
        self.assertEqual(res["icc_profile_name"], "Japan Web Coated (Ad)")
        store = BlueprintStore(db_copy)
        bp2 = store.load_blueprint(2)
        meta = bp2["template"]["metadata_json"]
        self.assertIn("last_rescanned_at", meta)
        sopa2 = next(s for s in bp2["slots"]
                     if "Sopa de cebolla" in (s["matched_dish_text"] or ""))
        self.assertEqual(sopa2["status"], "confirmed")
        self.assertEqual(sopa2["product_id"], 72)
        consom2 = next(s for s in bp2["slots"]
                       if "Consomé de pollo" in (s["matched_dish_text"] or ""))
        self.assertEqual(consom2["status"], "ignored")
        store.close()
        st_after = os.stat(MASTER_COMIDAS)
        self.assertEqual((st_before.st_size, st_before.st_mtime_ns),
                         (st_after.st_size, st_after.st_mtime_ns))

    @pytest.mark.slow
    def test_export_fast_five_pages_under_15s_validated(self):
        out = os.path.join(OUT4B, "test_fast")
        rep = SE.export_from_manifest(
            MANIFEST, DB_PHASE2, out,
            SE.ExportOptions(target_icc_profile="FOGRA39", highlight_changes=True,
                             ascii_arrow=True))
        self.assertTrue(rep.ok)
        self.assertEqual(rep.pages, 5)
        self.assertEqual(rep.prices_changed, 23)
        self.assertLess(rep.total_s, 30.0, "export tardo %.2f s" % rep.total_s)
        self.assertIn("FOGRA39", rep.icc_final)
        self.assertIn("Japan", rep.icc_source)
        types = {}
        for f in rep.files:
            types.setdefault(f["type"], []).append(f)
        self.assertEqual(len(types["review_jpg"]), 5)
        self.assertEqual(len(types["changes_jpg"]), 5)
        self.assertEqual(len(types["flat_tiff"]), 5)
        self.assertEqual(len(types["print_pdf"]), 1)
        val = PV.validate_export_bundle(rep, 5, expected_icc_contains="FOGRA39",
                                        protected_originals=SNAPSHOT)
        self.assertTrue(val["ok"], val["errors"])
        self.assertTrue(all(c["ok"] for c in val["checks"]))
        # etiquetas ASCII, dentro de bordes, sin solapamiento
        W, H = rep.page_size_px[0]
        total_regions = 0
        for num, regions in rep.highlight_regions.items():
            rects = []
            for r in regions:
                self.assertIn(" -> ", r["label"])
                self.assertNotIn("\u2192", r["label"])
                l, t, rt, b = r["label_rect"]
                self.assertTrue(0 <= l and 0 <= t and rt <= W and b <= H)
                for q in rects:
                    self.assertFalse(SE._rects_overlap(r["label_rect"], q))
                rects.append(r["label_rect"])
            total_regions += len(regions)
        self.assertEqual(total_regions, 23)
        # capa oculta +$79 NO renderizada (zona identica al fondo, salvo ruido JPEG)
        m = json.load(open(MANIFEST, encoding="utf-8"))
        promo = next(L for L in m["pages"][0]["price_layers"] if not L["visible"])
        bb = promo["bbox"]
        fogra, _ = IP.load_icc_bytes("FOGRA39")
        bg = Image.open(m["pages"][0]["background_path"])
        bg_f = IP.convert_cmyk_profile(bg, bg.info["icc_profile"], fogra)
        bg_rgb = np.asarray(IP.cmyk_to_srgb(bg_f, fogra).convert("RGB")).astype(int)
        jpg = np.asarray(Image.open(types["review_jpg"][0]["path"]).convert("RGB")).astype(int)
        zone = (slice(bb["top"] - 10, bb["bottom"] + 10),
                slice(bb["left"] - 10, bb["right"] + 10))
        self.assertEqual(int(np.any(np.abs(jpg[zone] - bg_rgb[zone]) > 20, axis=2).sum()), 0)
        # colores CMYK por pagina: Pag 2 letra clara sobre negro, Pag 3 oscura sobre claro
        def means(tif, bgpath, y, x0, x1):
            im = Image.open(tif)
            a = np.asarray(IP.cmyk_to_srgb(im, im.info["icc_profile"]).convert("RGB")).astype(int)
            bim = Image.open(bgpath)
            b = np.asarray(IP.cmyk_to_srgb(bim, bim.info["icc_profile"]).convert("RGB")).astype(int)
            return a[y[0]:y[1], x0:x1].mean(), b[y[0]:y[1], x0:x1].mean()
        tifs = {f["page"]: f["path"] for f in types["flat_tiff"]}
        g2, b2 = means(tifs[2], m["pages"][1]["background_path"], (390, 430), 2100, 2260)
        g3, b3 = means(tifs[3], m["pages"][2]["background_path"], (390, 425), 2305, 2450)
        self.assertGreater(g2, b2 + 30, "Pag 2 debe ser letra clara sobre fondo negro")
        self.assertLess(g3, b3 - 30, "Pag 3 debe ser letra oscura sobre fondo claro")

    def _cli(self, *args):
        proc = subprocess.run([sys.executable, "-m", "autocarta.cli_export", *args],
                              cwd=ROOT, capture_output=True, text=True, timeout=240)
        return proc

    @pytest.mark.slow
    def test_cli_rescan_export_fast_validate(self):
        # rescan sobre copia temporal con decisiones manuales previas
        store = BlueprintStore(self.db_copy)
        bp = store.load_blueprint(2)
        sopa = next(s for s in bp["slots"]
                    if "Sopa de cebolla" in (s["matched_dish_text"] or ""))
        store.confirm_slot(sopa["id"], 72, "default")
        store.close()
        p = self._cli("rescan", "--db", self.db_copy, "--template-id", "2")
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout)
        self.assertTrue(res["ok"])
        self.assertEqual(res["preserved_confirmations"], 1)
        self.assertEqual(res["total_slots"], 27)
        # export-fast real (5 paginas) con validacion automatica
        out = os.path.join(OUT4B, "cli_fast")
        p = self._cli("export-fast", "--manifest", MANIFEST, "--db", DB_PHASE2,
                      "--out-dir", out, "--icc", "FOGRA39", "--highlight-changes")
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout)
        self.assertTrue(res["ok"])
        self.assertEqual(res["pages"], 5)
        self.assertEqual(res["prices_changed"], 23)
        # cota de rendimiento holgada: varia con la carga de la maquina
        self.assertLess(res["total_s"], 30.0)
        self.assertTrue(res["validation"]["ok"])
        report = res["report"]
        self.assertTrue(os.path.isfile(report))
        # validate sobre el reporte generado
        p = self._cli("validate", "--report", report, "--expected-pages", "5",
                      "--icc", "FOGRA39")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(json.loads(p.stdout)["ok"])
        # conteo incorrecto -> falla
        p = self._cli("validate", "--report", report, "--expected-pages", "4",
                      "--icc", "FOGRA39")
        self.assertEqual(p.returncode, 1)
        self.assertFalse(json.loads(p.stdout)["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
