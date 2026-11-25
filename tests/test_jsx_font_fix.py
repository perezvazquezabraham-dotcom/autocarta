"""Pruebas unitarias para la resolucion de fuentes en photoshop_bridge y surgical_replace.jsx.

Ejecutar:
    python -m unittest tests/test_jsx_font_fix.py tests/test_inspector.py -v
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest

from autocarta.engines import photoshop_bridge as PB
from autocarta.inspector.fonts_check import scan_installed_fonts

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JSX_PATH = os.path.join(ROOT, "autocarta", "engines", "jsx", "surgical_replace.jsx")


def _strip_js_comments_and_strings(src: str) -> str:
    """Devuelve codigo JS sin comentarios ni literales de cadena/regex (para validar ES3)."""
    out = []
    i = 0
    n = len(src)
    prev_sig = ""
    while i < n:
        c = src[i]
        # Comentario de linea
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] not in ("\r", "\n"):
                i += 1
            continue
        # Comentario de bloque
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                if src[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue
        # Cadena simple o doble
        if c in ('"', "'"):
            quote = c
            out.append(quote)
            i += 1
            while i < n:
                ch = src[i]
                if ch == "\\":
                    i += 2
                    continue
                if ch == quote:
                    out.append(quote)
                    i += 1
                    break
                i += 1
            prev_sig = quote
            continue
        # Literal regex (tras operador o delimitador)
        if c == "/" and prev_sig in ("", "(", "=", ",", ":", "[", "!", "&", "|", "?", ";", "{", "}", "\n"):
            out.append(" ")
            i += 1
            in_cls = False
            while i < n:
                ch = src[i]
                if ch == "\\":
                    i += 2
                    continue
                if ch == "[":
                    in_cls = True
                elif ch == "]":
                    in_cls = False
                elif ch == "/" and not in_cls:
                    i += 1
                    while i < n and src[i].isalpha():
                        i += 1
                    break
                elif ch in ("\r", "\n"):
                    break
                i += 1
            prev_sig = "/"
            continue
        out.append(c)
        if not c.isspace():
            prev_sig = c
        i += 1
    return "".join(out)


def _check_balanced_delimiters(stripped: str) -> list[str]:
    pairs = {"(": ")", "[": "]", "{": "}"}
    closing = {")": "(", "]": "[", "}": "{"}
    stack: list[tuple[str, int]] = []
    errors: list[str] = []
    line = 1
    for ch in stripped:
        if ch == "\n":
            line += 1
        elif ch in pairs:
            stack.append((ch, line))
        elif ch in closing:
            if not stack or stack[-1][0] != closing[ch]:
                errors.append(f"Cierre inesperado {ch!r} en linea {line}")
            else:
                stack.pop()
    for op, ln in stack:
        errors.append(f"Apertura sin cierre {op!r} en linea {ln}")
    return errors


class TestBuildFontMapRealSystem(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.installed = scan_installed_fonts()

    def test_mvc_fonts_resolved_to_real_postscript(self):
        required = {"Futura-75Bold", "Futura-65Medium", "Futura-55Regular",
                    "Montserrat-Bold", "Montserrat-Medium"}
        missing = required - self.installed["postscript_names"]
        if missing:
            self.skipTest(f"Fuentes del sistema no instaladas en este host: {sorted(missing)}")

        fm = PB.build_font_map(
            ["Futura-Bold", "Futura-Medium", "Futura",
             "Montserrat-Bold", "Montserrat-Medium", "AdobeInvisFont"],
            installed_fonts=self.installed,
        )

        self.assertNotIn("AdobeInvisFont", fm)
        if "Futura-Bold" in self.installed["postscript_names"]:
            self.assertEqual(fm["Futura-Bold"]["postscript"], "Futura-Bold")
        else:
            self.assertEqual(fm["Futura-Bold"]["postscript"], "Futura-75Bold")
            self.assertEqual(fm["Futura-Bold"]["family"], "Futura")
            self.assertEqual(fm["Futura-Bold"]["style"], "75 Bold")
            self.assertEqual(fm["Futura-Bold"]["via"], "family+weight")

        if "Futura-Medium" in self.installed["postscript_names"]:
            self.assertEqual(fm["Futura-Medium"]["postscript"], "Futura-Medium")
        else:
            self.assertEqual(fm["Futura-Medium"]["postscript"], "Futura-65Medium")
            self.assertEqual(fm["Futura-Medium"]["family"], "Futura")
            self.assertEqual(fm["Futura-Medium"]["style"], "65 Medium")
            self.assertEqual(fm["Futura-Medium"]["via"], "family+weight")

        if "Futura" in self.installed["postscript_names"]:
            self.assertEqual(fm["Futura"]["postscript"], "Futura")
        else:
            self.assertEqual(fm["Futura"]["postscript"], "Futura-55Regular")
            self.assertEqual(fm["Futura"]["family"], "Futura")
            self.assertEqual(fm["Futura"]["style"], "55 Regular")
            self.assertEqual(fm["Futura"]["via"], "family+weight")

        self.assertEqual(fm["Montserrat-Bold"]["postscript"], "Montserrat-Bold")
        self.assertEqual(fm["Montserrat-Bold"]["via"], "exact")

        self.assertEqual(fm["Montserrat-Medium"]["postscript"], "Montserrat-Medium")
        self.assertEqual(fm["Montserrat-Medium"]["via"], "exact")


class TestBuildFontMapSynthetic(unittest.TestCase):
    def setUp(self):
        self.synth = {
            "fonts": [
                {"postscript": "Futura-45Light", "family": "Futura Light",
                 "typo_family": "Futura", "full": "Futura 45 Light"},
                {"postscript": "Futura-55Regular", "family": "Futura",
                 "typo_family": "Futura", "full": "Futura 55 Regular"},
                {"postscript": "Futura-56Italic", "family": "Futura",
                 "typo_family": "Futura", "full": "Futura 56 Italic"},
                {"postscript": "Futura-65Medium", "family": "Futura Medium",
                 "typo_family": "Futura", "full": "Futura 65 Medium"},
                {"postscript": "Futura-66MediumItalic", "family": "Futura Medium",
                 "typo_family": "Futura", "full": "Futura 66 Medium Italic"},
                {"postscript": "Futura-75Bold", "family": "Futura",
                 "typo_family": "Futura", "full": "Futura 75 Bold"},
                {"postscript": "Futura-76BoldItalic", "family": "Futura",
                 "typo_family": "Futura", "full": "Futura 76 Bold Italic"},
                {"postscript": "Montserrat-Bold", "family": "Montserrat",
                 "typo_family": None, "full": "Montserrat Bold"},
                {"postscript": "Montserrat-Medium", "family": "Montserrat Medium",
                 "typo_family": "Montserrat", "full": "Montserrat Medium"},
            ]
        }

    def test_exact_and_family_weight_and_variants(self):
        fm = PB.build_font_map(
            [
                "Montserrat-Bold",
                "montserrat-medium",
                "Futura-Bold",
                "Futura-Medium",
                "Futura-Book",
                "Futura-Roman",
                "Futura",
                "Futura-Light",
                "Futura-Italic",
                "Futura-Oblique",
                "Futura-MediumItalic",
                "Futura-BoldItalic",
                "Futura-BoldOblique",
                "AdobeInvisFont",
            ],
            installed_fonts=self.synth,
        )
        self.assertEqual(fm["Montserrat-Bold"]["via"], "exact")
        self.assertEqual(fm["montserrat-medium"]["postscript"], "Montserrat-Medium")
        self.assertEqual(fm["montserrat-medium"]["via"], "postscript-normalized")

        self.assertEqual(fm["Futura-Bold"]["postscript"], "Futura-75Bold")
        self.assertEqual(fm["Futura-Medium"]["postscript"], "Futura-65Medium")
        self.assertEqual(fm["Futura-Book"]["postscript"], "Futura-55Regular")
        self.assertEqual(fm["Futura-Roman"]["postscript"], "Futura-55Regular")
        self.assertEqual(fm["Futura"]["postscript"], "Futura-55Regular")
        self.assertEqual(fm["Futura-Light"]["postscript"], "Futura-45Light")
        self.assertEqual(fm["Futura-Italic"]["postscript"], "Futura-56Italic")
        self.assertEqual(fm["Futura-Oblique"]["postscript"], "Futura-56Italic")
        self.assertEqual(fm["Futura-MediumItalic"]["postscript"], "Futura-66MediumItalic")
        self.assertEqual(fm["Futura-BoldItalic"]["postscript"], "Futura-76BoldItalic")
        self.assertEqual(fm["Futura-BoldOblique"]["postscript"], "Futura-76BoldItalic")
        self.assertNotIn("AdobeInvisFont", fm)

    def test_unknown_font_omitted_with_warning(self):
        with self.assertLogs(PB.logger, level="WARNING") as cm:
            fm = PB.build_font_map(["NonExistentBrand-Black", "Futura-Bold"],
                                   installed_fonts=self.synth)
        self.assertNotIn("NonExistentBrand-Black", fm)
        self.assertIn("Futura-Bold", fm)
        self.assertTrue(any("NonExistentBrand-Black" in msg for msg in cm.output))


class TestBuildPsJobAndSerialization(unittest.TestCase):
    def test_build_ps_job_injects_font_map_and_respects_explicit(self):
        synth = {
            "fonts": [
                {"postscript": "Futura-75Bold", "family": "Futura",
                 "typo_family": "Futura", "full": "Futura 75 Bold"},
                {"postscript": "Futura-65Medium", "family": "Futura Medium",
                 "typo_family": "Futura", "full": "Futura 65 Medium"},
            ]
        }
        raw_job = {
            "source": r"C:\tmp\test.tif",
            "out_dir": r"C:\tmp\out",
            "page_groups": ["Pag 1"],
            "font_map": {
                "Futura-Medium": {
                    "postscript": "Custom-MediumOverride",
                    "family": "Custom",
                    "style": "Medium",
                    "via": "explicit",
                }
            },
            "layers": [
                {
                    "id": "layer1",
                    "style_runs": [{"font_name": "Futura-Bold"}],
                    "font_set": [
                        {"Name": "Futura-Medium"},
                        {"Name": "AdobeInvisFont"},
                    ],
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            job_path = os.path.join(tmp, "job.json")
            out_dir = os.path.join(tmp, "out")
            with open(job_path, "w", encoding="utf-8") as f:
                json.dump(raw_job, f)

            job = PB.build_ps_job(job_path, out_dir, installed_fonts=synth)
            self.assertEqual(job["font_map"]["Futura-Bold"]["postscript"], "Futura-75Bold")
            self.assertEqual(job["font_map"]["Futura-Medium"]["postscript"], "Custom-MediumOverride")
            self.assertNotIn("AdobeInvisFont", job["font_map"])
            self.assertNotIn("\\", job["source"])
            self.assertNotIn("\\", job["out_dir"])

            jsx_data = os.path.join(tmp, "ps", "job_data.jsx")
            PB.write_job_data(job, jsx_data)
            with open(jsx_data, encoding="ascii") as f:
                content = f.read()
            self.assertTrue(content.startswith("var JOB = "))
            self.assertTrue(content.endswith(";\n"))
            parsed = json.loads(content[len("var JOB = "):-2])
            self.assertEqual(parsed["font_map"]["Futura-Bold"]["postscript"], "Futura-75Bold")


class TestSurgicalReplaceJsxES3(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(JSX_PATH, encoding="utf-8") as f:
            cls.src = f.read()
        cls.stripped = _strip_js_comments_and_strings(cls.src)

    def test_balanced_delimiters(self):
        errs = _check_balanced_delimiters(self.stripped)
        self.assertEqual(errs, [], f"Delimitadores desbalanceados: {errs}")

    def test_no_es6_syntax_or_trailing_commas(self):
        self.assertNotRegex(self.stripped, r"\blet\b")
        self.assertNotRegex(self.stripped, r"\bconst\b")
        self.assertNotIn("=>", self.stripped)
        self.assertNotIn("Array.prototype.indexOf", self.stripped)
        self.assertNotIn("Object.keys", self.stripped)
        self.assertNotIn("JSON.stringify", self.stripped)
        self.assertNotIn("JSON.parse", self.stripped)
        self.assertNotRegex(self.stripped, r",\s*[}\]]")
        self.assertNotRegex(self.stripped, r"textItem\.contents\s*=")

    def test_required_font_resolution_symbols_present(self):
        for sym in (
            "buildFontIndex",
            "resolveAppFont",
            "PS_FONTS_BY_PS",
            "fontPostScriptName",
            "baseParentStyle",
            "font_resolutions",
            "fonts_before",
            "fonts_after",
            "MyriadPro-Regular",
        ):
            self.assertIn(sym, self.src, f"Falta simbolo requerido: {sym}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
