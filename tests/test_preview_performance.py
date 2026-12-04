"""Pruebas de rendimiento extremo y paridad visual CMYK del Live Preview Engine.

Verifica las metas de desempeno y fidelidad en ``preview_engine.py`` e
``icc_profiles.py`` sobre los paquetes compilados reales de ``out/phase5``:
  1. ``list_available_profiles()`` warm < 1.0 ms (meta < 0.2 ms).
  2. Re-render warm de cambio de precio en la misma pagina y perfil ICC < 15 ms
     (meta stretch < 10 ms) en ``desayunos_1_4`` (``pag1``) y ``desayunos_5_7`` (``pag5``).
  3. Cambio warm de perfil ICC de soft-proofing en la misma pagina < 20 ms.
  4. Cambio de pagina hacia pagina adyacente pre-calentada (``pag ± 1``) < 35 ms
     (mínimo de 3 corridas tibias para no medir picos de Windows).
  5. Paridad de pixeles entre dirty-rect fast path y referencia full-frame CMYK->sRGB
     (``mean_abs_diff < 1.5`` en RGB 0..255) y desplazamientos reales de color
     entre los 5 perfiles ICC curados.
  6. Sincronia 100% en Ligas (``|Δy| == 0 px`` entre plato y precio al mover/espaciar)
     con dirty-rect compositing activo.
"""
from __future__ import annotations

import base64
import io
import os
import sqlite3
import sys
import tempfile
import time
import unittest

import numpy as np
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta import preview_engine as PE
from autocarta.exporter import icc_profiles as IP
from autocarta.webview_bridge import AutoCartaBridge

MANIFEST_1_4 = os.path.join(ROOT, "out", "phase5", "compiled_all", "desayunos_1_4", "manifest.json")
MANIFEST_5_7 = os.path.join(ROOT, "out", "phase5", "compiled_all", "desayunos_5_7", "manifest.json")
COMPILED_DIR = os.path.join(ROOT, "out", "phase5", "compiled_all")
ORIG_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")


def _decode(result: dict) -> np.ndarray:
    raw = base64.b64decode(result["image_data_uri"].split(",", 1)[1])
    return np.asarray(Image.open(io.BytesIO(raw)).convert("RGB")).astype(np.int16)


@unittest.skipUnless(
    os.path.isfile(ORIG_DB) and os.path.isfile(MANIFEST_1_4) and os.path.isfile(MANIFEST_5_7),
    "faltan mvc_bound.sqlite o paquetes compilados en out/phase5/compiled_all",
)
class TestPreviewPerformanceAndParity(unittest.TestCase):
    def test_list_available_profiles_sub_millisecond_warm(self):
        first = IP.list_available_profiles()
        self.assertEqual(len(first), 5)

        t0 = time.perf_counter()
        iters = 50
        for _ in range(iters):
            profiles = IP.list_available_profiles()
        avg_ms = (time.perf_counter() - t0) * 1000.0 / iters
        self.assertEqual(len(profiles), 5)
        self.assertLess(avg_ms, 1.0, f"list_available_profiles warm tardo {avg_ms:.3f} ms (>= 1.0 ms)")

    def test_warm_price_edit_sub_15ms_on_pag1_and_pag5(self):
        PE.wait_prewarm(timeout=5.0)
        # Warm up caches on both pages (including price layer rendering)
        r1 = PE.render_page_preview(
            MANIFEST_1_4, ORIG_DB, 1, "pag1",
            price_overrides={1: "180"}, prewarm=False,
        )
        self.assertTrue(r1["ok"], r1.get("error"))
        r5 = PE.render_page_preview(
            MANIFEST_5_7, ORIG_DB, 1, "pag5",
            price_overrides={42: "180"}, prewarm=False,
        )
        self.assertTrue(r5["ok"], r5.get("error"))

        prices = ("189", "195", "205", "215", "225", "235", "245", "255")

        times_pag1 = []
        for p in prices:
            t0 = time.perf_counter()
            res = PE.render_page_preview(
                MANIFEST_1_4, ORIG_DB, 1, "pag1",
                price_overrides={1: p}, prewarm=False,
            )
            elapsed = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(res["ok"], res.get("error"))
            times_pag1.append(elapsed)

        times_pag5 = []
        for p in prices:
            t0 = time.perf_counter()
            res = PE.render_page_preview(
                MANIFEST_5_7, ORIG_DB, 1, "pag5",
                price_overrides={42: p}, prewarm=False,
            )
            elapsed = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(res["ok"], res.get("error"))
            times_pag5.append(elapsed)

        avg_pag1 = sum(times_pag1) / len(times_pag1)
        avg_pag5 = sum(times_pag5) / len(times_pag5)
        self.assertLess(avg_pag1, 15.0, f"pag1 warm price edit avg={avg_pag1:.2f} ms (>= 15 ms)")
        self.assertLess(avg_pag5, 15.0, f"pag5 warm price edit avg={avg_pag5:.2f} ms (>= 15 ms)")

    def test_warm_icc_profile_switch_sub_20ms_and_color_shifts(self):
        profiles = ("FOGRA39", "Japan Web", "GRACoL 2006", "SWOP v2", "FOGRA51")
        # Initial pass warms per-ICC background sRGB arrays
        decoded = {}
        for prof in profiles:
            res = PE.render_page_preview(
                MANIFEST_5_7, ORIG_DB, 1, "pag5",
                icc_profile=prof, prewarm=False,
            )
            self.assertTrue(res["ok"], res.get("error"))
            decoded[prof] = _decode(res)

        # Warm ICC profile switching benchmark
        switch_times = []
        for prof in profiles:
            t0 = time.perf_counter()
            res = PE.render_page_preview(
                MANIFEST_5_7, ORIG_DB, 1, "pag5",
                price_overrides={42: "219"}, icc_profile=prof, prewarm=False,
            )
            elapsed = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(res["ok"], res.get("error"))
            switch_times.append(elapsed)

        avg_switch_ms = sum(switch_times) / len(switch_times)
        self.assertLess(avg_switch_ms, 20.0, f"warm ICC switch avg={avg_switch_ms:.2f} ms (>= 20 ms)")

        # Verify distinct CMYK soft-proof color shifts across profiles
        for other in ("Japan Web", "GRACoL 2006", "SWOP v2", "FOGRA51"):
            diff = np.abs(decoded["FOGRA39"] - decoded[other])
            self.assertGreater(int(diff.max()), 5, f"FOGRA39 vs {other} debe mostrar shift CMYK real")
            self.assertGreater(float(diff.mean()), 0.1, f"FOGRA39 vs {other} mean diff demasiado bajo")

    def test_predictive_adjacent_page_prewarm_sub_35ms(self):
        # Render pag1 (triggers background prewarm of pag2)
        res1 = PE.render_page_preview(MANIFEST_1_4, ORIG_DB, 1, "pag1", prewarm=True)
        self.assertTrue(res1["ok"], res1.get("error"))
        self.assertTrue(PE.wait_prewarm(timeout=5.0))

        # Minimo de 3 corridas: un pico de GC/antivirus en Windows no es latencia real.
        times = []
        res2 = None
        for _ in range(3):
            t0 = time.perf_counter()
            res2 = PE.render_page_preview(MANIFEST_1_4, ORIG_DB, 1, "pag2", prewarm=False)
            times.append((time.perf_counter() - t0) * 1000.0)
        switch_ms = min(times)
        self.assertTrue(res2["ok"], res2.get("error"))
        self.assertLess(switch_ms, 35.0, f"page switch pag1->pag2 con prewarm tardo {switch_ms:.2f} ms (>= 35 ms)")

    def test_dirty_rect_vs_full_frame_pixel_parity(self):
        for mpath, slug, overrides in (
            (MANIFEST_1_4, "pag1", {1: "209"}),
            (MANIFEST_5_7, "pag5", {42: "199"}),
        ):
            for prof in (None, "GRACoL 2006", "SWOP v2", "FOGRA51"):
                fast = PE.render_page_preview(
                    mpath, ORIG_DB, 1, slug,
                    price_overrides=overrides, icc_profile=prof,
                    use_dirty_rects=True, prewarm=False,
                )
                ref = PE.render_page_preview(
                    mpath, ORIG_DB, 1, slug,
                    price_overrides=overrides, icc_profile=prof,
                    use_dirty_rects=False, prewarm=False,
                )
                self.assertTrue(fast["ok"] and ref["ok"])
                img_fast = _decode(fast)
                img_ref = _decode(ref)
                mean_diff = float(np.abs(img_fast - img_ref).mean())
                self.assertLess(
                    mean_diff, 1.5,
                    f"paridad dirty-rect vs full-frame en {slug} ({prof}): mean_abs_diff={mean_diff:.4f}",
                )
                self.assertEqual(mean_diff, 0.0)

    def test_ligas_dish_and_price_lockstep_and_speed(self):
        with tempfile.TemporaryDirectory(prefix="autocarta_perf_links_", dir=ROOT) as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, "data"))
            db = os.path.join(ws, "data", "autocarta.sqlite")
            src = sqlite3.connect("file:%s?mode=ro" % ORIG_DB.replace("\\", "/"), uri=True)
            dst = sqlite3.connect(db)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()

            bridge = AutoCartaBridge(
                workspace_dir=ws, db_path=db, compiled_root=COMPILED_DIR,
                exports_root=os.path.join(ws, "exports"),
            )
            base = bridge.get_page_link_groups(5, "pag1")
            self.assertTrue(base["ok"], base.get("error"))
            gid = base["groups"][0]["group_id"]

            moved = bridge.move_link_group(5, "pag1", gid, delta_x_px=16.0, delta_y_px=48.0)
            self.assertTrue(moved["ok"], moved.get("error"))
            spaced = bridge.adjust_link_group_spacing(5, "pag1", gid, delta_spacing_px=10.0)
            self.assertTrue(spaced["ok"], spaced.get("error"))

            for pair in spaced["groups"][0]["pairs"]:
                self.assertEqual(
                    pair["dish_box"]["y"], pair["price_box"]["y"],
                    f"desfase vertical plato vs precio en {pair['display_name']}",
                )

            # Warm render with Ligas active + verify dirty-rect parity with full-frame.
            # Minimo de 3 corridas: mide latencia real, no un pico puntual de CPU.
            PE.render_page_preview(MANIFEST_1_4, db, 1, "pag1", prewarm=False)
            timings = []
            fast = None
            for _ in range(3):
                t0 = time.perf_counter()
                fast = PE.render_page_preview(
                    MANIFEST_1_4, db, 1, "pag1",
                    price_overrides={1: "222"}, use_dirty_rects=True, prewarm=False,
                )
                timings.append((time.perf_counter() - t0) * 1000.0)
            ligas_ms = min(timings)
            ref = PE.render_page_preview(
                MANIFEST_1_4, db, 1, "pag1",
                price_overrides={1: "222"}, use_dirty_rects=False, prewarm=False,
            )
            self.assertTrue(fast["ok"] and ref["ok"])
            self.assertLess(ligas_ms, 35.0, f"Ligas warm render tardo {ligas_ms:.2f} ms")
            mean_diff = float(np.abs(_decode(fast) - _decode(ref)).mean())
            self.assertLess(mean_diff, 1.5)
            self.assertEqual(mean_diff, 0.0)


if __name__ == "__main__":
    unittest.main()
