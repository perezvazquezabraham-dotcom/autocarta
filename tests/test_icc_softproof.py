"""Perfiles ICC CMYK reales y soft-proofing en vivo del preview (Fase C).

Cubre:
  * los 5 perfiles CMYK curados existen, cargan con LittleCMS2 y son CMYK;
  * ``list_available_profiles`` devuelve 5 entradas validas y ordenadas;
  * ``render_page_preview`` con 2 perfiles distintos sobre el manifest real
    genera JPEGs validos CON desplazamiento de color medible (no es un no-op);
  * ``AutoCartaBridge.list_icc_profiles`` / ``get_bootstrap`` / ``render_preview``
    funcionan de extremo a extremo.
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
import pytest
from PIL import Image, ImageCms

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta import preview_engine
from autocarta.exporter import icc_profiles as IP
from autocarta.webview_bridge import AutoCartaBridge

ICC_DIR = os.path.join(ROOT, "autocarta", "assets", "icc")
MANIFEST = os.path.join(ROOT, "out", "phaseA_verify", "desayunos_5_7_puebla",
                        "compiled", "manifest.json")
COMPILED_DIR = os.path.dirname(MANIFEST)
ORIG_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")

EXPECTED_FILES = (
    "Coated_FOGRA39.icc",
    "Japan_Web_Coated_Ad.icc",
    "GRACoL2006_Coated1v2.icc",
    "SWOP2006_Coated3v2.icc",
    "PSO_Coated_v3_FOGRA51.icc",
)


def _decode(result: dict) -> np.ndarray:
    raw = base64.b64decode(result["image_data_uri"].split(",", 1)[1])
    return np.asarray(Image.open(io.BytesIO(raw)).convert("RGB")).astype(np.int16)


class TestCuratedIccProfiles(unittest.TestCase):
    def test_five_real_cmyk_profiles_load_cleanly(self):
        self.assertEqual(len(EXPECTED_FILES), 5)
        for filename in EXPECTED_FILES:
            path = os.path.join(ICC_DIR, filename)
            self.assertTrue(os.path.isfile(path), filename)
            with open(path, "rb") as fh:
                data = fh.read()
            self.assertGreater(len(data), 128)
            self.assertEqual(data[16:20], b"CMYK", filename)
            prof = ImageCms.ImageCmsProfile(io.BytesIO(data))
            self.assertTrue(ImageCms.getProfileDescription(prof).strip(), filename)
            src = ImageCms.ImageCmsProfile(io.BytesIO(data))
            srgb = ImageCms.profileToProfile(
                Image.new("CMYK", (2, 2), (20, 40, 60, 10)), src,
                ImageCms.createProfile("sRGB"), outputMode="RGB")
            self.assertEqual(srgb.mode, "RGB")

    def test_list_available_profiles_curated_schema(self):
        profiles = IP.list_available_profiles()
        self.assertEqual(len(profiles), 5)
        self.assertEqual([p["file"] for p in profiles], list(EXPECTED_FILES))
        ids = [p["id"] for p in profiles]
        self.assertEqual(len(set(ids)), 5)
        for p in profiles:
            for key in ("id", "name", "short_label", "description", "file", "exists"):
                self.assertIn(key, p)
            self.assertTrue(p["exists"], p)
            self.assertTrue(os.path.isfile(p["path"]))
            self.assertEqual(p["color_space"], "CMYK")
            self.assertGreater(p["bytes"], 0)
            data, _name = IP.load_icc_bytes(p["id"])
            self.assertEqual(data[16:20], b"CMYK")

    def test_load_by_id_name_label_and_filename(self):
        for p in IP.list_available_profiles():
            for ref in (p["id"], p["name"], p["short_label"], p["file"]):
                data, _ = IP.load_icc_bytes(ref)
                self.assertEqual(data[16:20], b"CMYK", ref)


class TestSoftProofingPixelDelta(unittest.TestCase):
    def test_two_profiles_produce_distinct_real_jpegs(self):
        self.assertTrue(os.path.isfile(MANIFEST))
        self.assertTrue(os.path.isfile(ORIG_DB))
        rendered = {}
        for ref in ("GRACoL 2006", "SWOP v2"):
            result = preview_engine.render_page_preview(
                MANIFEST, ORIG_DB, 1, "pag5", icc_profile=ref)
            self.assertTrue(result["ok"], result.get("error"))
            uri = result["image_data_uri"]
            self.assertTrue(uri.startswith("data:image/jpeg;base64,"))
            self.assertTrue(base64.b64decode(uri.split(",", 1)[1]).startswith(b"\xff\xd8"))
            self.assertEqual(result["width"], 786)
            self.assertEqual(result["height"], 1100)
            data, _ = IP.load_icc_bytes(ref)
            self.assertIn(data[16:20], (b"CMYK",))
            rendered[ref] = _decode(result)
            self.assertTrue(result["icc_profile_applied"],
                            "icc_profile_applied debe informar el perfil aplicado")

        a, b = rendered["GRACoL 2006"], rendered["SWOP v2"]
        self.assertEqual(a.shape, b.shape)
        delta = np.abs(a - b)
        mean_delta = float(delta.mean())
        max_delta = int(delta.max())
        changed_fraction = float((delta > 2).mean())
        self.assertGreater(max_delta, 8,
                           "el soft-proofing debe transformar el color de verdad")
        self.assertGreater(mean_delta, 0.3)
        self.assertGreater(changed_fraction, 0.01)

    def test_original_and_fogra39_are_identity_and_reported(self):
        base = preview_engine.render_page_preview(MANIFEST, ORIG_DB, 1, "pag5")
        self.assertTrue(base["ok"], base.get("error"))
        self.assertEqual(base["icc_profile_applied"], "Original")
        tagged = preview_engine.render_page_preview(
            MANIFEST, ORIG_DB, 1, "pag5", icc_profile="FOGRA39")
        self.assertTrue(tagged["ok"], tagged.get("error"))
        self.assertIn("FOGRA39", tagged["icc_profile_applied"])
        self.assertTrue(np.array_equal(_decode(base), _decode(tagged)))


class TestBridgeSoftProofing(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autocarta_icc_", dir=ROOT)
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

    def tearDown(self):
        self._tmp.cleanup()

    def test_list_icc_profiles_and_bootstrap(self):
        result = self.bridge.list_icc_profiles()
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["count"], 5)
        self.assertEqual(len(result["icc_profiles"]), 5)
        for p in result["icc_profiles"]:
            for key in ("id", "name", "short_label", "description", "file", "exists"):
                self.assertIn(key, p)
        boot = self.bridge.get_bootstrap()
        self.assertTrue(boot["ok"], boot.get("error"))
        self.assertEqual(len(boot["icc_profiles"]), 5)

    @pytest.mark.slow
    def test_render_preview_with_icc_profile(self):
        result = self.bridge.render_preview(
            7, "Puebla", "pag5", icc_profile="FOGRA51")
        self.assertTrue(result["ok"], result.get("error"))
        self.assertTrue(result["image_data_uri"].startswith("data:image/jpeg;base64,"))
        self.assertIn("FOGRA51", result["icc_profile_applied"])
        plain = self.bridge.render_preview(7, "Puebla", "pag5")
        self.assertTrue(plain["ok"], plain.get("error"))
        self.assertEqual(plain["icc_profile_applied"], "Original")
        self.assertGreater(np.abs(_decode(result) - _decode(plain)).max(), 8)


if __name__ == "__main__":
    unittest.main()
