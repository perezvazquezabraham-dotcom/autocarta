"""Fase 3 / Subtarea 3A: pruebas del exportador rapido 0% Photoshop.

Cubre: gestor ICC (extraccion real de los maestros MVC, listado, conversion
Japan Web Coated -> Coated FOGRA39, identidad, sRGB), PDF CMYK multi-pagina
con ICC compartido, resaltado de cambios, validador post-exportacion (incl.
rechazo de RGB / sin ICC / DPI incorrecto / conteo incorrecto) e integracion
real con el fondo congelado de Pag 3 y el plan real de mvc_bound.sqlite.

Ejecutar: python -m unittest tests/test_phase3_standalone_exporter.py -v
"""
from __future__ import annotations

import io
import json
import os
import sys
import unittest

import numpy as np
import pytest
from PIL import Image, ImageCms

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE
from autocarta.exporter import post_validator as PV

Image.MAX_IMAGE_PIXELS = None

OUT = os.path.join(ROOT, "out", "phase3", "standalone")
UNIT = os.path.join(OUT, "unit")
_WORKSPACE = os.path.dirname(ROOT)


def _find_master(*candidates: str) -> str:
    for rel in candidates:
        cand = os.path.join(_WORKSPACE, rel)
        if os.path.isfile(cand):
            return cand
    return os.path.join(_WORKSPACE, candidates[0])


MASTER_DESAYUNOS = _find_master(
    os.path.join("02_CARTAS", "01_ACTUALIZADO", "MVC", "Puebla", "Desayunos", "Carta Desayunos 2027 (5-7)-MVC.tif"),
    os.path.join("Desayunos", "Carta Desayunos 2027 (5-7)-MVC.tif"),
)
MASTER_COMIDAS = _find_master(
    os.path.join("02_CARTAS", "01_ACTUALIZADO", "MVC", "Puebla", "Comidas", "Cartas Comidas 2027-MVC (1-5).tif"),
    os.path.join("Comidas", "Cartas Comidas 2027-MVC (1-5).tif"),
)
BG_PAG3 = os.path.join(ROOT, "out", "poc", "compiled", "pag3_bg_cmyk.tif")
DB_PHASE2 = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
INVENTORY = os.path.join(ROOT, "out", "phase0_inventory.json")
SNAPSHOT = os.path.join(ROOT, "_baseline_snapshot.json")

FOGRA_PATH = os.path.join(IP.PROJECT_ICC_DIR, "Coated_FOGRA39.icc")
JAPAN_PATH = os.path.join(IP.PROJECT_ICC_DIR, "Japan_Web_Coated_Ad.icc")


def _ensure_profiles():
    if not os.path.isfile(FOGRA_PATH):
        IP.extract_and_cache_icc(MASTER_DESAYUNOS, name="Coated_FOGRA39.icc")
    if not os.path.isfile(JAPAN_PATH):
        IP.extract_and_cache_icc(MASTER_COMIDAS, name="Japan_Web_Coated_Ad.icc")


def _read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def _gradient_cmyk(w=64, h=64):
    y, x = np.mgrid[0:h, 0:w]
    return np.stack([x * 255 // w, y * 255 // h, (x + y) * 255 // (w + h),
                     np.full((h, w), 30)], axis=2).astype(np.uint8)


def _synthetic_bg(path, w=480, h=360, icc=None):
    im = Image.fromarray(np.zeros((h, w, 4), np.uint8), "CMYK")
    im.save(path, dpi=(300, 300), icc_profile=icc)
    return path


def _synthetic_layer(reps=True):
    return {
        "id": "t1", "index": 1,
        "bbox": {"top": 60, "left": 60, "bottom": 130, "right": 300},
        "transform": [1, 0, 0, 1, 60, 60],
        "match_text": "$197\r",
        "new_text": "$205\r" if reps else "$197\r",
        "replacements": ([{"start": 1, "end": 4, "old": "197", "new": "205",
                           "prefix": "$", "suffix": "", "slot_key": "k1"}] if reps else []),
        "style_runs": [{"index": 0, "start": 0, "end": 5, "font_name": "Futura-Bold",
                        "font_size": 48, "tracking": 0, "leading": 57.6,
                        "auto_leading": True,
                        "fill_color": {"Values": [1.0, 0.8, 0.8, 0.7, 0.6], "space": "CMYK"}}],
        "paragraph_runs": [{"index": 0, "start": 0, "end": 5,
                            "justification": "left", "justification_code": 0}],
        "effects": None,
    }


def _synthetic_manifest(bg, reps=True, pages=1):
    return {"source": MASTER_COMIDAS, "slug": "unit",
            "pages": [{"page": "Pag %d" % (i + 1), "background": bg,
                       "layers": [_synthetic_layer(reps)]} for i in range(pages)]}


class TestICCProfiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_profiles()
        cls.fogra = _read_bytes(FOGRA_PATH)
        cls.japan = _read_bytes(JAPAN_PATH)

    def test_extract_and_cache_real_profiles(self):
        for path, needle in ((FOGRA_PATH, "FOGRA39"), (JAPAN_PATH, "Japan")):
            self.assertTrue(os.path.isfile(path))
            data = _read_bytes(path)
            self.assertGreater(len(data), 128)
            self.assertIn(needle, IP.icc_name(data))
            self.assertEqual(IP.icc_color_space(data), "CMYK")
        p = IP.extract_and_cache_icc(MASTER_DESAYUNOS, name="Coated_FOGRA39.icc")
        self.assertEqual(_read_bytes(p), self.fogra)

    def test_list_available_profiles(self):
        profs = IP.list_available_profiles()
        by_file = {p["file"]: p for p in profs}
        self.assertIn("Coated_FOGRA39.icc", by_file)
        self.assertIn("Japan_Web_Coated_Ad.icc", by_file)
        for fn in ("Coated_FOGRA39.icc", "Japan_Web_Coated_Ad.icc"):
            p = by_file[fn]
            self.assertEqual(p["color_space"], "CMYK")
            self.assertEqual(p["source"], "project")
            self.assertGreater(p["bytes"], 0)
            self.assertTrue(os.path.isfile(p["path"]))

    def test_load_icc_bytes_modes(self):
        data, name = IP.load_icc_bytes("FOGRA39")
        self.assertEqual(data, self.fogra)
        self.assertIn("FOGRA39", name)
        data, _ = IP.load_icc_bytes(JAPAN_PATH)
        self.assertEqual(data, self.japan)
        data, name = IP.load_icc_bytes(self.japan)
        self.assertEqual(data, self.japan)
        self.assertIn("Japan", name)
        with self.assertRaises(FileNotFoundError):
            IP.load_icc_bytes("PerfilInexistente_XYZ")

    def test_convert_japan_to_fogra(self):
        arr = _gradient_cmyk()
        im = Image.fromarray(arr, "CMYK")
        out = IP.convert_cmyk_profile(im, self.japan, self.fogra)
        self.assertEqual(out.mode, "CMYK")
        self.assertEqual(out.info["icc_profile"], self.fogra)
        self.assertTrue(np.any(np.asarray(out) != arr))

    def test_convert_identity_no_loss(self):
        arr = _gradient_cmyk()
        im = Image.fromarray(arr, "CMYK")
        out = IP.convert_cmyk_profile(im, self.japan, self.japan)
        self.assertIsNot(out, im)
        self.assertTrue(np.array_equal(np.asarray(out), arr))
        self.assertEqual(out.info["icc_profile"], self.japan)

    def test_cmyk_to_srgb(self):
        im = Image.fromarray(_gradient_cmyk(), "CMYK")
        out = IP.cmyk_to_srgb(im, self.japan)
        self.assertEqual(out.mode, "RGB")
        self.assertEqual(out.size, im.size)


class TestMultiPagePdf(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_profiles()
        cls.japan = _read_bytes(JAPAN_PATH)
        os.makedirs(UNIT, exist_ok=True)
        cls.path = os.path.join(UNIT, "multi3.pdf")
        cls.pages = [(_gradient_cmyk(200, 300), 300.0) for _ in range(3)]
        SE.build_cmyk_pdf(cls.path, cls.pages, [cls.japan] * 3)

    def test_pypdf_structure(self):
        from pypdf import PdfReader
        r = PdfReader(self.path)
        self.assertEqual(len(r.pages), 3)
        icc_ids = set()
        for i, page in enumerate(r.pages):
            mb = [float(v) for v in page.mediabox]
            self.assertAlmostEqual(mb[2], 200 * 72 / 300, delta=0.01)
            self.assertAlmostEqual(mb[3], 300 * 72 / 300, delta=0.01)
            xo = page["/Resources"].get_object()["/XObject"]["/Im0"].get_object()
            cs = xo["/ColorSpace"]
            self.assertEqual(str(cs[0]), "/ICCBased")
            icc_obj = cs[1].get_object()
            self.assertEqual(int(icc_obj["/N"]), 4)
            self.assertEqual(icc_obj.get_data(), self.japan)
            icc_ids.add(cs[1].idnum)
            self.assertEqual(len(xo.get_data()), 200 * 300 * 4)
        self.assertEqual(len(icc_ids), 1)

    def test_fitz_cmyk(self):
        import fitz
        doc = fitz.open(self.path)
        self.assertEqual(len(doc), 3)
        for p in doc:
            imgs = p.get_images(full=True)
            self.assertTrue(imgs)
            self.assertEqual(doc.extract_image(imgs[0][0])["colorspace"], 4)
        doc.close()

    def test_validator_accepts(self):
        res = PV.validate_pdf_cmyk(self.path, 3, 300.0, 200, 300, "Japan")
        self.assertTrue(res["ok"], res["errors"])
        self.assertEqual(res["icc_objects"], 1)


class TestHighlightChanges(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_profiles()
        os.makedirs(UNIT, exist_ok=True)
        cls.japan = _read_bytes(JAPAN_PATH)
        cls.bg = _synthetic_bg(os.path.join(UNIT, "hl_bg.tif"), icc=cls.japan)

    def _export(self, subdir, reps):
        return SE.export_manifest(_synthetic_manifest(self.bg, reps=reps),
                                  os.path.join(UNIT, subdir),
                                  SE.ExportOptions(highlight_changes=True))

    def test_highlight_confined_to_changed_zones(self):
        rep = self._export("hl_changes", True)
        a = np.asarray(Image.open(os.path.join(UNIT, "hl_changes", "unit_Pag_01.jpg"))
                       .convert("RGB")).astype(int)
        b = np.asarray(Image.open(os.path.join(UNIT, "hl_changes", "unit_Pag_01_cambios.jpg"))
                       .convert("RGB")).astype(int)
        d = np.any(a != b, axis=2)
        self.assertGreater(int(d.sum()), 0)
        regions = rep.highlight_regions["1"]
        self.assertEqual(len(regions), 1)
        self.assertEqual(regions[0]["label"], "$197 → $205")
        mask = np.zeros(d.shape, bool)
        for r in regions:
            for box in (r["box"], r["label_rect"]):
                l, t, rt, bm = box
                mask[max(0, t - 8):bm + 8, max(0, l - 8):rt + 8] = True
        self.assertEqual(int(np.logical_and(d, np.logical_not(mask)).sum()), 0)

    def test_no_changes_clean_image(self):
        self._export("hl_clean", False)
        a = _read_bytes(os.path.join(UNIT, "hl_clean", "unit_Pag_01.jpg"))
        b = _read_bytes(os.path.join(UNIT, "hl_clean", "unit_Pag_01_cambios.jpg"))
        self.assertEqual(a, b)


class TestPostValidator(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_profiles()
        os.makedirs(UNIT, exist_ok=True)
        cls.japan = _read_bytes(JAPAN_PATH)
        cls.bg = _synthetic_bg(os.path.join(UNIT, "pv_bg.tif"), icc=cls.japan)
        cls.rep = SE.export_manifest(_synthetic_manifest(cls.bg),
                                     os.path.join(UNIT, "pv_run"), SE.ExportOptions())
        cls.files = {f["type"]: f["path"] for f in cls.rep.files}

    def test_valid_bundle_passes(self):
        res = PV.validate_export_bundle(self.rep, 1, expected_icc_contains="Japan")
        self.assertTrue(res["ok"], res["errors"])
        self.assertTrue(all(c["ok"] for c in res["checks"]))

    def test_rejects_rgb_pdf(self):
        p = os.path.join(UNIT, "rgb.pdf")
        Image.fromarray(np.zeros((100, 100, 3), np.uint8), "RGB").save(p)
        res = PV.validate_pdf_cmyk(p, 1)
        self.assertFalse(res["ok"])
        self.assertTrue(res["errors"])

    def test_rejects_tiff_without_icc(self):
        p = os.path.join(UNIT, "noicc.tif")
        Image.fromarray(_gradient_cmyk(), "CMYK").save(p, dpi=(300, 300))
        res = PV.validate_tiff_cmyk(p)
        self.assertFalse(res["ok"])
        self.assertTrue(any("ICC" in e for e in res["errors"]))

    def test_rejects_wrong_dpi(self):
        p = os.path.join(UNIT, "dpi150.tif")
        Image.fromarray(_gradient_cmyk(), "CMYK").save(p, dpi=(150, 150),
                                                       icc_profile=self.japan)
        res = PV.validate_tiff_cmyk(p)
        self.assertFalse(res["ok"])
        self.assertTrue(any("DPI" in e for e in res["errors"]))

    def test_rejects_wrong_page_count(self):
        pdf = self.files["print_pdf"]
        res = PV.validate_pdf_cmyk(pdf, 2)
        self.assertFalse(res["ok"])
        self.assertTrue(any("conteo" in e for e in res["errors"]))

    def test_rejects_touched_originals(self):
        fake = {os.path.join(UNIT, "pv_bg.tif"): {"size": 1, "mtime_ns": 1}}
        res = PV.validate_export_bundle(self.rep, 1, protected_originals=fake)
        self.assertFalse(res["ok"])
        self.assertTrue(any("originales" in e for e in res["errors"]))


@unittest.skipUnless(os.path.isfile(BG_PAG3) and os.path.isfile(DB_PHASE2)
                     and os.path.isfile(INVENTORY), "faltan artefactos de fases previas")
@pytest.mark.slow
class TestIntegrationReal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from autocarta.blueprint.store import BlueprintStore
        from autocarta.blueprint.validator import plan_updates
        from autocarta.engines import standalone_renderer as SR
        _ensure_profiles()
        store = BlueprintStore(DB_PHASE2)
        bp = store.load_blueprint(2)
        with open(INVENTORY, encoding="utf-8") as fh:
            inv = json.load(fh)
        cls.doc = next(f for f in inv["files"] if "(1-5)" in f["file"])
        prices = {}
        for r in store.conn.execute(
                "SELECT product_id, price_label, final_price FROM product_prices "
                "WHERE variant_id=1 AND active_in_variant=1"):
            prices[(r["product_id"], r["price_label"])] = r["final_price"]
        cls.plan = plan_updates(bp, prices, cls.doc)
        store.close()
        cls.layers = []
        for u in cls.plan["ready_updates"]:
            if u["layer_index"] not in (41, 43):
                continue
            inv_layer = next(l for l in cls.doc["layers"] if l["index"] == u["layer_index"])
            cal_key = "pag3_nofx" if u["layer_index"] == 41 else "pag3_fx"
            cal = dict(SR.CALIBRATION[cal_key])
            if cal_key == "pag3_fx":
                cal["drop_shadow"] = SR.CALIBRATION["drop_shadow"]
            L = dict(inv_layer)
            L.update({"id": cal_key, "replacements": u["replacements"],
                      "new_text": u["new_text"], "calibration": cal})
            cls.layers.append(L)
        assert len(cls.layers) == 2
        cls.summary = {k: cls.plan[k] for k in ("unchanged", "blocked", "unconfirmed")}

    def _manifest(self, n_pages):
        pages = [{"page": "Pag %d" % (i + 1), "background": BG_PAG3,
                  "layers": self.layers} for i in range(n_pages)]
        return {"source": self.doc["file"], "slug": "mvc_comidas_1_5",
                "size_ratio": 1.12, "plan_summary": self.summary, "pages": pages}

    def _run(self, n_pages, subdir):
        out_dir = os.path.join(OUT, subdir)
        rep = SE.export_manifest(self._manifest(n_pages), out_dir,
                                 SE.ExportOptions(target_icc_profile="FOGRA39",
                                                  per_page_pdf=True))
        self.assertTrue(rep.ok)
        self.assertEqual(rep.pages, n_pages)
        self.assertEqual(rep.prices_changed, 8 * n_pages)
        self.assertIn("FOGRA39", rep.icc_final)
        self.assertIn("Japan", rep.icc_source)
        res = PV.validate_export_bundle(rep, n_pages, expected_icc_contains="FOGRA39",
                                        protected_originals=SNAPSHOT)
        self.assertTrue(res["ok"], res["errors"])
        for num, regions in rep.highlight_regions.items():
            self.assertEqual(len(regions), 8)
            self.assertTrue(all("→" in r["label"] for r in regions))
        return rep

    def test_single_page_real(self):
        rep = self._run(1, "int_1pag")
        self.assertLess(rep.total_s, 15.0)

    def test_three_pages_real_under_10s(self):
        rep = self._run(3, "int_3pag")
        self.assertLess(rep.total_s, 10.0)
        pdf = next(f["path"] for f in rep.files if f["type"] == "print_pdf")
        from pypdf import PdfReader
        self.assertEqual(len(PdfReader(pdf).pages), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)