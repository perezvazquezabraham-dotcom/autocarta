"""Pruebas del inspector (unittest, sin dependencias externas).

Ejecutar:  python -m unittest discover -s tests -v
           (o pytest si esta disponible)
"""

import os
import struct
import subprocess
import sys
import time
import unittest

from autocarta.inspector import tiff_psd_inspector as M
from autocarta.inspector.fonts_check import (
    _strip_subset, _norm, classify_font_style, list_installed_font_families,
)

DATA_ROOT = r"F:\Descargas\Documentos\03-Auto-Carta"


def _find_real_tif():
    for dirpath, dirnames, filenames in os.walk(DATA_ROOT):
        dirnames[:] = [d for d in dirnames if d not in ("autocarta", ".venv", "__pycache__")]
        for fn in filenames:
            if fn.lower().endswith(".tif") and "5-7" in fn:
                return os.path.join(dirpath, fn)
    for dirpath, dirnames, filenames in os.walk(DATA_ROOT):
        dirnames[:] = [d for d in dirnames if d not in ("autocarta", ".venv", "__pycache__")]
        for fn in filenames:
            if fn.lower().endswith(".tif"):
                return os.path.join(dirpath, fn)
    return None


def _utf16be_string(s: str) -> bytes:
    return b"\xfe\xff" + s.encode("utf-16-be")


def _make_engine_data(text: str, font="Futura-Bold", size=12.0, justification=2,
                      fill=(0.0, 0.0, 0.0, 1.0), tracking=50) -> bytes:
    txt = _utf16be_string(text)
    n = len(text)
    vals = " ".join(repr(v) for v in fill)
    head = (
        b"<< /EngineDict << /Editor << /Text (" + txt + b") >> "
        b"/StyleRun << /RunArray [ << /StyleSheet << /StyleSheetData << "
        b"/Font 0 /FontSize " + repr(size).encode() + b" "
        b"/FauxBold false /FauxItalic false /Tracking " + str(tracking).encode() + b" "
        b"/FillColor << /Type 2 /Values [ " + vals.encode() + b" ] >> "
        b">> >> >> ] /RunLengthArray [ " + str(n).encode() + b" ] >> "
        b"/ParagraphRun << /RunArray [ << /ParagraphSheet << /Properties << "
        b"/Justification " + str(justification).encode() + b" >> >> >> ] "
        b"/RunLengthArray [ " + str(n).encode() + b" ] >> >> "
        b"/ResourceDict << /FontSet [ << /Name (" + font.encode() + b") "
        b"/Script 0 /FontType 1 /Synthetic 0 >> ] >> >>"
    )
    return head


class TestEngineData(unittest.TestCase):
    def test_text_accents_and_cr(self):
        text = "Salmón roll\rCapricho (2 pzas.)\r"
        raw = _make_engine_data(text)
        res = M.parse_engine_data(raw)
        self.assertTrue(res["engine_ok"])
        self.assertEqual(res["text"], text)
        self.assertIn("ó", res["text"])
        self.assertIn("\r", res["text"])

    def test_fontset_and_style_runs(self):
        text = "Hola mundo"
        raw = _make_engine_data(text, font="MyriadPro-Regular", size=41.5,
                                fill=(1.0, 0.5, 0.25, 0.0), tracking=75)
        res = M.parse_engine_data(raw)
        self.assertEqual(res["font_set"][0]["Name"], "MyriadPro-Regular")
        self.assertEqual(len(res["style_runs"]), 1)
        sr = res["style_runs"][0]
        self.assertEqual(sr["start"], 0)
        self.assertEqual(sr["end"], len(text))
        self.assertEqual(sr["substring"], text)
        self.assertEqual(sr["font_name"], "MyriadPro-Regular")
        self.assertAlmostEqual(sr["font_size"], 41.5)
        self.assertEqual(sr["tracking"], 75)
        self.assertEqual(sr["fill_color"]["space"], "CMYK")
        self.assertEqual(sr["fill_color"]["Values"], [1.0, 0.5, 0.25, 0.0])
        self.assertEqual(sr["fill_color"]["Type"], 2)

    def test_paragraph_justification(self):
        raw = _make_engine_data("Texto", justification=2)
        res = M.parse_engine_data(raw)
        self.assertEqual(res["paragraph_runs"][0]["justification"], "center")
        self.assertEqual(res["paragraph_runs"][0]["justification_code"], 2)

    def test_multiple_runs_offsets(self):
        # dos runs con longitudes 4 y 5 sobre "HolaMundo"
        text = "HolaMundo"
        txt = _utf16be_string(text)
        raw = (
            b"<< /EngineDict << /Editor << /Text (" + txt + b") >> "
            b"/StyleRun << /RunArray [ "
            b"<< /StyleSheet << /StyleSheetData << /Font 0 /FontSize 10.0 >> >> >> "
            b"<< /StyleSheet << /StyleSheetData << /Font 1 /FontSize 20.0 >> >> >> "
            b"] /RunLengthArray [ 4 5 ] >> >> "
            b"/ResourceDict << /FontSet [ << /Name (A) >> << /Name (B) >> ] >> >>"
        )
        res = M.parse_engine_data(raw)
        runs = res["style_runs"]
        self.assertEqual(len(runs), 2)
        self.assertEqual((runs[0]["start"], runs[0]["end"]), (0, 4))
        self.assertEqual(runs[0]["substring"], "Hola")
        self.assertEqual(runs[0]["font_name"], "A")
        self.assertEqual((runs[1]["start"], runs[1]["end"]), (4, 9))
        self.assertEqual(runs[1]["substring"], "Mundo")
        self.assertEqual(runs[1]["font_name"], "B")

    def test_octal_and_paren_escapes(self):
        p = M.EngineDataParser(b"<< /T (a\\(b\\)c\\101) >>")
        d = p.parse()
        self.assertEqual(d["T"], "a(b)cA")


class TestPriceTokens(unittest.TestCase):
    def test_variants(self):
        text = "$125 +$79 +79 145 IND $1,250.50"
        toks = M.find_price_tokens(text)
        found = {t["text"] for t in toks}
        for expected in ("$125", "+$79", "+79", "145", "IND"):
            self.assertIn(expected, found)
        for t in toks:
            self.assertEqual(text[t["start"]:t["end"]], t["text"])
            self.assertLessEqual(t["start"], t["end"])

    def test_offsets_exact(self):
        text = "Precio $157 final"
        toks = M.find_price_tokens(text)
        m = [t for t in toks if t["text"] == "$157"][0]
        self.assertEqual(text[m["start"]:m["end"]], "$157")
        self.assertEqual(m["start"], 7)


class TestGroupReconstruction(unittest.TestCase):
    def _rec(self, index, name, lsct=None, visible=True, text=None):
        return {"index": index, "name": name, "lsct_type": lsct,
                "visible": visible, "text": text}

    def test_nested_hidden_groups(self):
        records = [
            self._rec(0, "</Layer group>", lsct=3),          # abre Pag 1
            self._rec(1, "</Layer group>", lsct=3),          # abre Inner
            self._rec(2, "L1"),                              # capa en Inner
            self._rec(3, "Inner", lsct=1, visible=True),     # cierra Inner
            self._rec(4, "L2"),                              # capa en Pag 1
            self._rec(5, "Pag 1", lsct=2, visible=False),    # cierra Pag 1 (oculto)
        ]
        root, groups = M.build_group_tree(records)
        out_groups, out_layers = [], []
        M._walk_tree(root, "", out_groups, out_layers, True)
        gpaths = {g["path"]: g for g in out_groups}
        self.assertIn("Pag 1", gpaths)
        self.assertIn("Pag 1 / Inner", gpaths)
        self.assertFalse(gpaths["Pag 1"]["visible"])
        self.assertTrue(gpaths["Pag 1 / Inner"]["visible"])
        self.assertFalse(gpaths["Pag 1 / Inner"]["effective_visible"])
        lpaths = {l["name"]: l for l in out_layers}
        self.assertEqual(lpaths["L1"]["path"], "Pag 1 / Inner / L1")
        self.assertEqual(lpaths["L2"]["path"], "Pag 1 / L2")
        self.assertFalse(lpaths["L1"]["effective_visible"])

    def test_visible_group(self):
        records = [
            self._rec(0, "</Layer group>", lsct=3),
            self._rec(1, "Texto", text={"text": "x"}),
            self._rec(2, "Pag 7", lsct=1, visible=True),
        ]
        root, _ = M.build_group_tree(records)
        og, ol = [], []
        M._walk_tree(root, "", og, ol, True)
        self.assertEqual(og[0]["path"], "Pag 7")
        self.assertTrue(og[0]["effective_visible"])
        self.assertEqual(ol[0]["path"], "Pag 7 / Texto")
        self.assertTrue(ol[0]["effective_visible"])


class TestDescriptorReader(unittest.TestCase):
    def test_long_item(self):
        import io
        # nombre vacio (count 0), classID 'null' (count 0 + OSType), 1 item
        buf = struct.pack(">I", 0)                 # name count 0
        buf += struct.pack(">I", 0) + b"null"      # classID count 0 + OSType
        buf += struct.pack(">I", 1)                # 1 item
        buf += struct.pack(">I", 4) + b"Test"      # key length 4 + 'Test'
        buf += b"long" + struct.pack(">i", 42)     # type long + value
        d = M.read_descriptor(io.BytesIO(buf), ">", False)
        self.assertEqual(d["Test"], 42)

    def test_text_item_utf16(self):
        import io
        s = "Acento ó"
        buf = struct.pack(">I", 0)
        buf += struct.pack(">I", 0) + b"null"
        buf += struct.pack(">I", 1)
        buf += struct.pack(">I", 0) + b"Txt "      # key OSType 'Txt '
        buf += b"TEXT" + struct.pack(">I", len(s)) + s.encode("utf-16-be")
        d = M.read_descriptor(io.BytesIO(buf), ">", False)
        self.assertEqual(d["Txt "], s)


class TestFontsHelpers(unittest.TestCase):
    def test_strip_subset(self):
        self.assertEqual(_strip_subset("ABCDEF+Futura-Bold"), "Futura-Bold")
        self.assertEqual(_strip_subset("Futura-Bold"), "Futura-Bold")

    def test_norm(self):
        self.assertEqual(_norm("Futura-Bold"), "futurabold")


@unittest.skipUnless(_find_real_tif(), "no hay .tif real disponible")
class TestIntegrationRealTif(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = _find_real_tif()
        cls.t0 = time.perf_counter()
        cls.r = M.inspect_file(cls.path)
        cls.elapsed = time.perf_counter() - cls.t0

    def test_no_errors(self):
        self.assertEqual(self.r["errors"], [])

    def test_dpi_300(self):
        self.assertEqual(self.r["dpi"], 300.0)
        self.assertEqual(self.r["x_resolution"], 300.0)
        self.assertEqual(self.r["resolution_unit"], "inch")

    def test_cmyk(self):
        self.assertEqual(self.r["color_mode"], "CMYK")
        self.assertEqual(self.r["photometric"], 5)
        self.assertEqual(self.r["bits_per_sample"], [8, 8, 8, 8])

    def test_icc_fogra39(self):
        self.assertIsNotNone(self.r["icc_profile_name"])
        self.assertIn("Coated FOGRA39", self.r["icc_profile_name"])

    def test_text_layers_visible_and_hidden(self):
        tl = self.r["text_layers"]
        self.assertGreater(len(tl), 0)
        self.assertTrue(any(t["visible"] for t in tl))
        self.assertTrue(any(not t["visible"] for t in tl))
        # acentos intactos en algun texto
        alltext = " ".join(t["text"]["text"] for t in tl)
        self.assertTrue(any(ch in alltext for ch in "áéíóúñÁÉÍÓÚÑ"))
        self.assertNotIn("\ufffd", alltext)

    def test_groups_visible_and_hidden(self):
        groups = self.r["groups"]
        self.assertGreater(len(groups), 0)
        self.assertTrue(any(g["visible"] for g in groups))
        self.assertTrue(any(not g["visible"] for g in groups))

    def test_style_runs_and_prices(self):
        with_runs = [t for t in self.r["text_layers"]
                     if (t["text"].get("engine") or {}).get("style_runs")]
        self.assertGreater(len(with_runs), 0)
        with_prices = [t for t in self.r["text_layers"]
                       if (t["text"].get("engine") or {}).get("price_tokens")]
        self.assertGreater(len(with_prices), 0)

    def test_smart_objects_linked(self):
        self.assertGreater(len(self.r["smart_objects"]), 0)
        self.assertTrue(any(so["linked"] for so in self.r["smart_objects"]))
        ext = [so for so in self.r["smart_objects"] if so["linked"]]
        self.assertTrue(any(so["linked_filename"].lower().endswith(".tif") for so in ext))

    def test_channels_skipped_not_loaded(self):
        self.assertGreater(self.r["channel_bytes_skipped"], 0)

    def test_runtime_fast(self):
        self.assertLess(self.elapsed, 20.0)

    def test_memory_bounded(self):
        """Pico de memoria medido en un subproceso limpio (determinista)."""
        code = (
            "import json, sys;"
            "from autocarta.inspector import tiff_psd_inspector as M;"
            "r = M.inspect_file(sys.argv[1]);"
            "print(json.dumps(r['stats']['peak_memory_mb']))"
        )
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        proc = subprocess.run(
            [sys.executable, "-c", code, self.path],
            cwd=repo_root, capture_output=True, text=True, timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        peak_mb = float(proc.stdout.strip().splitlines()[-1])
        self.assertGreater(peak_mb, 0)
        self.assertLess(peak_mb, 512.0)


class TestFontStyleClassification(unittest.TestCase):
    def test_futura_bold(self):
        info = classify_font_style("Futura-75Bold")
        self.assertEqual(info["family_base"], "Futura")
        self.assertEqual(info["weight"], "Bold")
        self.assertFalse(info["italic"])
        self.assertEqual(info["style_key"], "Bold")

    def test_montserrat_medium_italic(self):
        info = classify_font_style("Montserrat-MediumItalic")
        self.assertEqual(info["family_base"], "Montserrat")
        self.assertEqual(info["weight"], "Medium")
        self.assertTrue(info["italic"])
        self.assertEqual(info["style_key"], "Medium Italic")

    def test_list_installed_font_families(self):
        installed = {"fonts": [
            {"postscript": "Futura-75Bold", "family": "Futura", "full": "Futura Bold",
             "file": "a.ttf", "subfamily": "Bold"},
            {"postscript": "Futura-Book", "family": "Futura", "full": "Futura Book",
             "file": "b.ttf", "subfamily": "Book"},
        ]}
        families = list_installed_font_families(installed)
        self.assertEqual(set(families["Futura"]), {"Bold", "Regular"})
        self.assertEqual(families["Futura"]["Bold"]["postscript"], "Futura-75Bold")


if __name__ == "__main__":
    unittest.main(verbosity=2)
