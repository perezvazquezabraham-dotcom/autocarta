"""Pruebas de la Fase 0 (Hito 0.2): text_edit, PDF CMYK, conversion ICC e
integracion sobre los artefactos reales de out/poc (Prueba A y Prueba B).

Ejecutar:  python -m unittest discover -s tests -v
"""

import json
import os
import tempfile
import unittest

import numpy as np
from PIL import Image

from autocarta.engines import standalone_renderer as SR
from autocarta.engines import poc_verify as V
from autocarta.engines.text_edit import (apply_replacements, adjust_ranges,
                                         build_replacements)

ROOT = SR.ROOT
POC = SR.POC_DIR
METRICS_PATH = os.path.join(POC, "poc_metrics.json")
_WS_ROOT = os.path.dirname(ROOT)
FOGRA_SRC = next(
    (p for p in (
        os.path.join(_WS_ROOT, "02_CARTAS", "01_ACTUALIZADO", "MVC", "Puebla", "Desayunos", "Carta Desayunos 2027 (5-7)-MVC.tif"),
        os.path.join(_WS_ROOT, "Desayunos", "Carta Desayunos 2027 (5-7)-MVC.tif"),
    ) if os.path.isfile(p)),
    os.path.join(_WS_ROOT, "02_CARTAS", "01_ACTUALIZADO", "MVC", "Puebla", "Desayunos", "Carta Desayunos 2027 (5-7)-MVC.tif"),
)


class TestTextEdit(unittest.TestCase):
    def test_multiple_replacements(self):
        text = "$197\r\r\r$188\r\r\r$145\r\r$183\r\r\r"
        reps = [{"start": 0, "end": 4, "old": "$197", "new": "$205"},
                {"start": 14, "end": 18, "old": "$145", "new": "$159"}]
        self.assertEqual(apply_replacements(text, reps),
                         "$205\r\r\r$188\r\r\r$159\r\r$183\r\r\r")

    def test_growth_99_to_105(self):
        text = "$99\r\r$245"
        reps = [{"start": 0, "end": 3, "old": "$99", "new": "$105"}]
        self.assertEqual(apply_replacements(text, reps), "$105\r\r$245")

    def test_shrink_105_to_99(self):
        text = "$105 final"
        reps = [{"start": 0, "end": 4, "old": "$105", "new": "$99"}]
        self.assertEqual(apply_replacements(text, reps), "$99 final")

    def test_adjust_ranges_growth(self):
        ranges = [{"from": 0, "to": 3, "textStyle": {"Font": 0}},
                  {"from": 3, "to": 8, "textStyle": {"Font": 1}}]
        reps = [{"start": 0, "end": 3, "old": "$99", "new": "$105"}]
        out = adjust_ranges(ranges, reps)
        self.assertEqual((out[0]["from"], out[0]["to"]), (0, 4))
        self.assertEqual((out[1]["from"], out[1]["to"]), (4, 9))
        self.assertEqual(out[0]["textStyle"], {"Font": 0})
        self.assertEqual(out[1]["textStyle"], {"Font": 1})

    def test_adjust_ranges_untouched_attributes(self):
        ranges = [{"from": 5, "to": 44, "textStyle": {"FontSize": 79.56},
                   "paragraphStyle": {"Justification": 0}}]
        reps = [{"start": 0, "end": 4, "old": "+$79", "new": "+$85"}]
        out = adjust_ranges(ranges, reps)
        self.assertEqual(out[0]["from"], 5)
        self.assertEqual(out[0]["to"], 44)
        self.assertEqual(out[0]["textStyle"], {"FontSize": 79.56})
        self.assertEqual(out[0]["paragraphStyle"], {"Justification": 0})

    def test_adjust_ranges_multiple_shifts(self):
        ranges = [{"from": 0, "to": 4}, {"from": 4, "to": 5},
                  {"from": 5, "to": 9}, {"from": 9, "to": 26}]
        reps = [{"start": 0, "end": 3, "old": "$99", "new": "$105"},
                {"start": 5, "end": 9, "old": "$245", "new": "$259"}]
        out = adjust_ranges(ranges, reps)
        self.assertEqual([(r["from"], r["to"]) for r in out],
                         [(0, 5), (5, 6), (6, 10), (10, 27)])

    def test_crossing_boundary_raises(self):
        ranges = [{"from": 2, "to": 6}]
        reps = [{"start": 0, "end": 4, "old": "$197", "new": "$205"}]
        with self.assertRaises(ValueError):
            adjust_ranges(ranges, reps)

    def test_old_mismatch_raises(self):
        with self.assertRaises(ValueError):
            apply_replacements("$197", [{"start": 0, "end": 4,
                                         "old": "$999", "new": "$205"}])

    def test_out_of_range_raises(self):
        with self.assertRaises(ValueError):
            apply_replacements("$197", [{"start": 2, "end": 9,
                                         "old": "97", "new": "05"}])

    def test_overlap_raises(self):
        with self.assertRaises(ValueError):
            apply_replacements("$19700", [{"start": 0, "end": 4, "old": "$197", "new": "$205"},
                                          {"start": 3, "end": 6, "old": "700", "new": "500"}])

    def test_build_replacements_occurrence(self):
        text = "$187\r\r$218\r\r$187"
        tokens = [{"text": "$187", "start": 0, "end": 4},
                  {"text": "$218", "start": 6, "end": 10},
                  {"text": "$187", "start": 12, "end": 16}]
        reps = build_replacements(text, [("$187", "$195", 1)], tokens)
        self.assertEqual(reps, [{"start": 12, "end": 16, "old": "$187", "new": "$195"}])


class TestMargins(unittest.TestCase):
    def _layer(self, blur=None, enabled=True):
        if blur is None:
            return {"effects": None}
        return {"effects": {"effects": [
            {"key": "DrSh", "enabled": enabled, "params": {"blur": {"value": blur}}}]}}

    def test_margin_blur_120(self):
        self.assertEqual(SR.layer_margin(self._layer(120.0)), 200)

    def test_margin_blur_21(self):
        self.assertEqual(SR.layer_margin(self._layer(21.0)), 51)

    def test_margin_no_fx(self):
        self.assertEqual(SR.layer_margin(self._layer()), 20)
        self.assertEqual(SR.layer_margin(self._layer(120.0, enabled=False)), 20)


class TestPdfCmyk(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.icc = SR.extract_icc_from_tif(os.path.join(POC, "compiled", "pag3_bg_cmyk.tif"))
        cls.arr = np.zeros((6, 8, 4), dtype=np.uint8)
        cls.arr[..., 0] = np.arange(8)[None, :] * 30
        cls.arr[..., 1] = np.arange(6)[:, None] * 40
        cls.arr[..., 3] = 25
        cls.tmp = tempfile.TemporaryDirectory()
        cls.path = os.path.join(cls.tmp.name, "test_cmyk.pdf")
        cls.info = SR.build_cmyk_pdf(cls.path, cls.arr, 300.0, cls.icc)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_icc_based_n4(self):
        from pypdf import PdfReader
        page = PdfReader(self.path).pages[0]
        xo = page["/Resources"].get_object()["/XObject"]["/Im0"].get_object()
        cs = xo["/ColorSpace"]
        self.assertIsInstance(cs, list)
        self.assertEqual(str(cs[0]), "/ICCBased")
        self.assertEqual(int(cs[1].get_object()["/N"]), 4)
        self.assertEqual(cs[1].get_object().get_data(), self.icc)

    def test_physical_size_pt(self):
        self.assertAlmostEqual(self.info["width_pt"], 8 * 72 / 300, places=4)
        self.assertAlmostEqual(self.info["height_pt"], 6 * 72 / 300, places=4)
        from pypdf import PdfReader
        mb = PdfReader(self.path).pages[0].mediabox
        self.assertAlmostEqual(float(mb[2]), 8 * 72 / 300, places=3)
        self.assertAlmostEqual(float(mb[3]), 6 * 72 / 300, places=3)

    def test_stream_roundtrip_and_fitz(self):
        from pypdf import PdfReader
        import fitz
        page = PdfReader(self.path).pages[0]
        xo = page["/Resources"].get_object()["/XObject"]["/Im0"].get_object()
        self.assertEqual(xo.get_data(), self.arr.tobytes())
        doc = fitz.open(self.path)
        info = doc.extract_image(doc[0].get_images(full=True)[0][0])
        self.assertEqual(info["colorspace"], 4)
        self.assertEqual((info["width"], info["height"]), (8, 6))
        doc.close()


class TestIccConversion(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.japan = SR.extract_icc_from_tif(os.path.join(POC, "compiled", "pag3_bg_cmyk.tif"))
        cls.fogra = SR.extract_icc_from_tif(FOGRA_SRC)
        a = np.zeros((16, 16, 4), dtype=np.uint8)
        a[..., 0] = np.linspace(0, 200, 16)[None, :].astype(np.uint8)
        a[..., 1] = np.linspace(0, 180, 16)[:, None].astype(np.uint8)
        a[..., 2] = 90
        a[..., 3] = np.linspace(0, 120, 16)[None, :].astype(np.uint8)
        cls.im = Image.fromarray(a, "CMYK")
        cls.im.info["icc_profile"] = cls.japan
        cls.out = SR.convert_cmyk_profile(cls.im, cls.fogra)

    def test_values_changed(self):
        self.assertTrue(np.any(np.asarray(self.out) != np.asarray(self.im)))

    def test_mode_and_profile(self):
        import io
        from PIL import ImageCms
        self.assertEqual(self.out.mode, "CMYK")
        desc = ImageCms.getProfileDescription(
            ImageCms.ImageCmsProfile(io.BytesIO(self.out.info["icc_profile"])))
        self.assertIn("Coated FOGRA39", desc)

    def test_paper_white_stays_near_white(self):
        white = Image.new("CMYK", (4, 4), (0, 0, 0, 0))
        white.info["icc_profile"] = self.japan
        out = np.asarray(SR.convert_cmyk_profile(white, self.fogra))
        self.assertLessEqual(int(out.max()), 10)

    def test_to_srgb_rgb(self):
        rgb = SR.to_srgb(self.im)
        self.assertEqual(rgb.mode, "RGB")
        self.assertEqual(rgb.size, self.im.size)


@unittest.skipUnless(os.path.exists(METRICS_PATH), "falta poc_metrics.json (ejecutar poc_verify)")
class TestIntegrationPhase0(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(METRICS_PATH, encoding="utf-8") as f:
            cls.m = json.load(f)

    def test_a_pixels_outside_zero(self):
        self.assertEqual(self.m["a"]["pixels"]["pag3"]["outside"], 0)
        self.assertEqual(self.m["a"]["pixels"]["pag1"]["outside"], 0)

    def test_a_prices_present_and_old_gone(self):
        self.assertTrue(self.m["a"]["prices_ok"])
        for lid, chk in self.m["a"]["prices"].items():
            self.assertTrue(chk["layer_found"], lid)
            self.assertTrue(all(chk["new_present"].values()), lid)
            self.assertTrue(all(chk["old_gone"].values()), lid)

    def test_a_stylerun_ranges_and_attrs_preserved(self):
        self.assertEqual(self.m["a"]["stylerun_ranges_preserved_pct"], 100.0)
        self.assertEqual(self.m["a"]["stylerun_attrs_preserved_pct"], 100.0)
        for r in self.m["a"]["styleruns"]:
            self.assertTrue(r["ranges_ok"], r["id"])
            self.assertTrue(r["attrs_ok"], r["id"])
            self.assertTrue(r["paragraph_ok"], r["id"])

    def test_a_font_drift_documented(self):
        # Hallazgo real de la Prueba A: el setd AM re-resolvio el FontSet y las
        # 4 capas editadas cayeron a MyriadPro-Regular. El verificador debe
        # reportarlo (no ocultarlo): fuentes 0% preservadas en las 4 capas.
        self.assertTrue(self.m["a"]["fonts_changed"])
        self.assertEqual(self.m["a"]["stylerun_fonts_preserved_pct"], 0.0)
        self.assertEqual(len(self.m["a"]["styleruns"]), 4)
        for r in self.m["a"]["styleruns"]:
            self.assertFalse(r["fonts_ok"], r["id"])
            self.assertTrue(r["font_changes"])
            for fc in r["font_changes"]:
                self.assertTrue(fc["expected"].startswith("Futura"))
                self.assertEqual(fc["actual"], "MyriadPro-Regular")

    def test_a_editable_metadata(self):
        meta = self.m["a"]["metadata"]
        self.assertEqual(meta["color_mode"], "CMYK")
        self.assertEqual(meta["dpi"], 300.0)
        self.assertIn("Japan Web Coated", meta["icc"])
        self.assertEqual(meta["errors"], [])

    def test_b_pixels_outside_zero(self):
        self.assertEqual(self.m["b"]["pixels"]["outside_vs_ps"], 0)
        self.assertEqual(self.m["b"]["pixels"]["outside_vs_bg"], 0)

    def test_b_time_under_5s(self):
        self.assertLess(self.m["b"]["total_s"], 5.0)
        self.assertTrue(self.m["b"]["time_under_5s"])
        stages = self.m["b"]["standalone_result"]["stages"]
        self.assertAlmostEqual(sum(stages.values()), self.m["b"]["total_s"], delta=0.25)

    def test_b_pdf_cmyk_verified(self):
        pdf = self.m["b"]["metadata"]["pdf"]
        self.assertTrue(pdf["pypdf_ok"])
        self.assertTrue(pdf["fitz_ok"])
        self.assertTrue(pdf["cmyk_4ch"])
        self.assertTrue(pdf["icc_embedded"])
        self.assertTrue(pdf["physical_pt_ok"])
        self.assertTrue(pdf["stream_bytes_ok"])
        self.assertEqual(pdf["fitz_colorspace_n"], 4)

    def test_b_fogra39_verified(self):
        f = self.m["b"]["metadata"]["tiff_fogra39"]
        self.assertEqual(f["mode"], "CMYK")
        self.assertEqual(f["dpi"], [300.0, 300.0])
        self.assertIn("Coated FOGRA39", f["icc"])
        self.assertGreater(f["changed_pixels"], 0)

    def test_b_outputs_metadata(self):
        t = self.m["b"]["metadata"]["tiff_cmyk"]
        self.assertEqual(t["mode"], "CMYK")
        self.assertEqual(t["dpi"], [300.0, 300.0])
        self.assertIn("Japan Web Coated", t["icc"])
        self.assertEqual(self.m["b"]["metadata"]["jpg"]["mode"], "RGB")
        self.assertTrue(os.path.exists(self.m["b"]["comparison_image"]))
        for p in self.m["b"]["standalone_result"]["files"].values():
            self.assertTrue(os.path.exists(p), p)

    def test_b_inside_metrics_finite(self):
        for lid, data in self.m["b"]["inside_bbox"].items():
            for cmp_name in ("vs_photoshop", "vs_original"):
                r = data[cmp_name]
                self.assertEqual(len(r["mae_cmyk"]), 4)
                self.assertTrue(all(0 <= v <= 255 for v in r["mae_cmyk"]))
                self.assertTrue(all(0 < s <= 1 for s in r["ssim_cmyk"]))

    def test_integrity_baseline(self):
        ig = self.m["integrity"]
        self.assertTrue(ig["ok"])
        self.assertEqual(ig["changed"], [])
        self.assertEqual(ig["missing"], [])
        self.assertEqual(ig["files_checked"], 9)

    def test_acceptance_summary(self):
        acc = self.m["acceptance"]
        for key in ("1_baseline_intact", "2a_pixels_outside_zero",
                    "2b_styleruns_ranges_attrs_preserved", "3a_b_pixels_outside_zero",
                    "3b_time_under_5s", "3c_pdf_cmyk", "3d_fogra39", "3e_comparison_image"):
            self.assertTrue(acc[key], key)
        # criterio de fuentes: FALLO documentado en los artefactos de Prueba A
        self.assertFalse(acc["2b_styleruns_fully_preserved"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
