"""Pruebas de Fase 4B (Subtarea B): pestaña Exportar + Re-escaneo + visor de páginas.

Trabaja exclusivamente sobre una copia temporal de ``out/phase2/mvc_bound.sqlite``,
un ``exports_root`` temporal y un servidor HTTP real en puerto efímero (port=0).
NUNCA lanza Photoshop.exe (la vía Photoshop se prueba con mock) ni modifica
archivos maestros. La exportación rápida sí se ejecuta de forma real (0% Photoshop).

Ejecutar: python -m unittest tests/test_phase4_ui_api.py tests/test_phase4b_ui_export.py -v
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

import numpy as np
import pytest
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta.blueprint.store import BlueprintStore
from autocarta.ui.api import STATIC_DIR, create_server

Image.MAX_IMAGE_PIXELS = None

ORIG_DB_PATH = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
CATALOG_DB_PATH = os.path.join(ROOT, "out", "phase1", "mvc_catalog.sqlite")
REAL_COMPILED_ROOT = os.path.join(ROOT, "out", "phase3", "compiled")
REAL_COMIDAS_MANIFEST = os.path.join(REAL_COMPILED_ROOT, "comidas_1_5", "manifest.json")
BG_PAG3 = os.path.join(ROOT, "out", "poc", "compiled", "pag3_bg_cmyk.tif")
JAPAN_ICC = os.path.join(ROOT, "autocarta", "assets", "icc", "Japan_Web_Coated_Ad.icc")


def _sync_catalog_prices(db_path: str) -> None:
    """Restaura precios/historial de la copia temporal desde el catálogo limpio."""
    if not os.path.isfile(CATALOG_DB_PATH):
        return
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ATTACH DATABASE ? AS catalog", (CATALOG_DB_PATH,))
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


class TestPhase4BUIExport(unittest.TestCase):
    """Suite de la pestaña Exportar, re-escaneo y seguridad de archivos."""

    def setUp(self) -> None:
        self.assertTrue(os.path.exists(ORIG_DB_PATH), f"Falta la BD base: {ORIG_DB_PATH}")
        self.orig_stat = os.stat(ORIG_DB_PATH)
        # En la misma unidad que el proyecto (F:): el guard del exportador exige
        # que out_dir y los fondos congelados compartan unidad (commonpath).
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="autocarta_test_p4b_", dir=ROOT)
        self.db_path = os.path.join(self.tmp_dir.name, "mvc_bound_copy.sqlite")
        shutil.copy2(ORIG_DB_PATH, self.db_path)
        _sync_catalog_prices(self.db_path)
        self.exports_root = os.path.join(self.tmp_dir.name, "exports")

        # compiled_root real si existe el paquete de comidas_1_5; si no, uno sintético
        self.real_compiled = os.path.isfile(REAL_COMIDAS_MANIFEST)
        if self.real_compiled:
            self.compiled_root = REAL_COMPILED_ROOT
        else:
            self.compiled_root = os.path.join(self.tmp_dir.name, "compiled")
            cdir = os.path.join(self.compiled_root, "comidas_1_5")
            os.makedirs(cdir, exist_ok=True)
            with open(os.path.join(cdir, "manifest.json"), "w", encoding="utf-8") as fh:
                json.dump({"template": {"id": 2}, "source": self.db_path,
                           "pages": [{"name": "Pag 1", "background_path": self.db_path}]}, fh)

        self.server = create_server(
            self.db_path, host="127.0.0.1", port=0,
            exports_root=self.exports_root, compiled_root=self.compiled_root)
        self.host, self.port = self.server.server_address
        self.assertEqual(self.host, "127.0.0.1")
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=3.0)
        self.tmp_dir.cleanup()
        after_stat = os.stat(ORIG_DB_PATH)
        self.assertEqual(self.orig_stat.st_mtime_ns, after_stat.st_mtime_ns)
        self.assertEqual(self.orig_stat.st_size, after_stat.st_size)

    # ------------------------------------------------------------------ #
    # Helpers HTTP y de fixture                                           #
    # ------------------------------------------------------------------ #
    def _request_json(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                return err.code, json.loads(err.read().decode("utf-8"))
            finally:
                err.close()

    def _request_raw(self, path: str) -> tuple[int, str, bytes]:
        try:
            with urllib.request.urlopen(self.base_url + path, timeout=60) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as err:
            try:
                return err.code, err.headers.get("Content-Type", ""), err.read()
            finally:
                err.close()

    def _build_fast_fixture(self) -> tuple[int, str, str]:
        """Plantilla de 1 página + slot confirmado + manifest compilado temporal.

        Usa el fondo CMYK real de Pag 3 si existe; si no, un fondo CMYK sintético
        con el perfil ICC Japan Web Coated del proyecto. Devuelve (tid, manifest, bg).
        """
        if os.path.isfile(BG_PAG3):
            bg = BG_PAG3
        else:
            bg_dir = os.path.join(self.tmp_dir.name, "backgrounds")
            os.makedirs(bg_dir, exist_ok=True)
            bg = os.path.join(bg_dir, "test_bg.tif")
            with open(JAPAN_ICC, "rb") as fh:
                icc = fh.read()
            Image.fromarray(np.zeros((360, 480, 4), np.uint8), "CMYK").save(
                bg, dpi=(300, 300), icc_profile=icc)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        prow = conn.execute(
            "SELECT product_id, final_price FROM product_prices "
            "WHERE variant_id=1 AND active_in_variant=1 AND final_price IS NOT NULL "
            "AND final_price != '197' ORDER BY id LIMIT 1").fetchone()
        conn.close()
        self.assertIsNotNone(prow, "Se requiere un precio activo Puebla distinto de 197")

        text = "$197\r"
        store = BlueprintStore(self.db_path)
        tid = store.save_blueprint(
            {"name": "Carta Test 4B.tif", "file_path": bg, "brand_id": 1,
             "variant_id": 1, "menu_type": "comidas", "metadata_json": {}},
            [{
                "slot_key": "Pag 1::test4b::0", "page_name": "Pag 1", "layer_index": 1,
                "layer_path": "Pag 1 / $197", "layer_name": "$197",
                "layer_visible": True, "is_inline": False, "line_index": 0,
                "token_start": 0, "token_end": 4, "amount_start": 1, "amount_end": 4,
                "prefix": "$", "original_token": "$197", "original_amount": "197",
                "suffix": "", "expected_line_context": "$197",
                "layer_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "matched_dish_text": "Platillo de prueba", "dish_layer_path": "",
                "product_id": prow["product_id"], "price_label": "default",
                "confidence": 1.0, "status": "confirmed",
                "candidates_json": [], "bbox_json": {},
            }])
        store.close()

        compiled_dir = os.path.join(self.tmp_dir.name, "compiled_test")
        os.makedirs(compiled_dir, exist_ok=True)
        manifest = {
            "manifest_version": 1, "generated_by": "test_phase4b_ui_export",
            "template": {"id": tid, "name": "Carta Test 4B.tif", "file_path": bg,
                         "brand_id": 1, "variant_id": 1, "menu_type": "comidas"},
            "source": bg, "slug": "test4b", "dpi": 300.0,
            "compiled_dir": compiled_dir,
            "pages": [{
                "name": "Pag 1", "slug": "pag1",
                "background": os.path.basename(bg), "background_path": bg,
                "background_exists": True, "background_info": {"dpi": 300.0},
                "price_layers": [{
                    "layer_path": "Pag 1 / $197", "layer_name": "$197", "layer_index": 1,
                    "visible": True, "effective_visible": True,
                    "bbox": {"top": 60, "left": 60, "bottom": 130, "right": 300},
                    "transform": [1, 0, 0, 1, 60, 60],
                    "text": text,
                    "style_runs": [{"index": 0, "start": 0, "end": 5,
                                    "font_name": "Futura-Bold", "font_size": 48,
                                    "tracking": 0, "leading": 57.6, "auto_leading": True,
                                    "fill_color": {"Values": [1.0, 0.8, 0.8, 0.7, 0.6],
                                                   "space": "CMYK"}}],
                    "paragraph_runs": [{"index": 0, "start": 0, "end": 5,
                                        "justification": "left", "justification_code": 0}],
                    "effects": None, "slots": [],
                }],
            }],
        }
        mpath = os.path.join(compiled_dir, "manifest.json")
        with open(mpath, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False)
        store = BlueprintStore(self.db_path)
        store.conn.execute("UPDATE templates SET metadata_json=? WHERE id=?",
                           (json.dumps({"compiled_manifest": mpath}), tid))
        store.conn.commit()
        store.close()
        return tid, mpath, bg

    # ------------------------------------------------------------------ #
    # 1. Perfiles ICC + estado de plantillas (manifest real comidas_1_5)  #
    # ------------------------------------------------------------------ #
    def test_01_icc_profiles_and_templates_status(self) -> None:
        st, res = self._request_json("GET", "/api/icc-profiles")
        self.assertEqual(st, 200)
        self.assertTrue(res["ok"])
        profiles = res["profiles"]
        self.assertEqual(profiles[0]["code"], "original")
        codes = [p["code"] for p in profiles]
        self.assertTrue(any("FOGRA39" in c for c in codes), codes)
        self.assertTrue(any("Japan Web Coated" in c for c in codes), codes)
        i_fogra = next(i for i, c in enumerate(codes) if "FOGRA39" in c)
        i_japan = next(i for i, c in enumerate(codes) if "Japan Web Coated" in c)
        self.assertLess(i_fogra, i_japan)  # FOGRA39 y Japan primero tras 'original'

        st, status = self._request_json("GET", "/api/templates/status")
        self.assertEqual(st, 200)
        self.assertEqual(status["count"], 8)
        self.assertIsInstance(status["photoshop_available"], bool)
        t2 = next(t for t in status["templates"] if t["id"] == 2)
        self.assertTrue(t2["compiled"], "debe detectar el manifest compilado de comidas_1_5")
        self.assertTrue(t2["compiled_manifest"].endswith("manifest.json"))
        self.assertEqual(t2["compiled_pages"], 5 if self.real_compiled else 1)
        self.assertIsInstance(t2["master_exists"], bool)
        stats = t2["stats"]
        self.assertEqual(t2["ready_slots"], stats["auto_matched"] + stats["confirmed"])
        self.assertEqual(t2["pending_slots"], stats["needs_confirmation"] + stats["unmatched"])
        self.assertEqual(t2["blocked_slots"], stats["ignored"])

    # ------------------------------------------------------------------ #
    # 2. Re-escaneo (mock limpio del módulo paralelo 4B-A)                #
    # ------------------------------------------------------------------ #
    def test_02_rescan_endpoint_with_mock_and_fallback(self) -> None:
        fake = types.ModuleType("autocarta.blueprint.rescan")

        def rescan_template(db_path, template_id, source_path=None, ignore_legacy=True):
            return {"preserved_confirmations": 3, "total_slots": 10,
                    "needs_confirmation": 4, "unmatched": 3, "auto_matched": 3,
                    "source_path": source_path, "ignore_legacy": ignore_legacy}

        fake.rescan_template = rescan_template
        with mock.patch.dict(sys.modules, {"autocarta.blueprint.rescan": fake}):
            st, res = self._request_json(
                "POST", "/api/blueprints/2/rescan", {"ignore_legacy": True})
            self.assertEqual(st, 200)
            self.assertTrue(res["ok"])
            self.assertEqual(res["preserved_confirmations"], 3)
            self.assertEqual(res["total_slots"], 10)
            self.assertTrue(res["ignore_legacy"])

            st404, _ = self._request_json("POST", "/api/blueprints/999999/rescan", {})
            self.assertEqual(st404, 404)

        # Sin el módulo disponible (desarrollo paralelo) -> 503 limpio, nunca 500
        with mock.patch.dict(sys.modules, {"autocarta.blueprint.rescan": None}):
            st503, err = self._request_json("POST", "/api/blueprints/2/rescan", {})
            self.assertEqual(st503, 503)
            self.assertFalse(err["ok"])

    # ------------------------------------------------------------------ #
    # 3. Exportación rápida REAL + visor + seguridad path traversal       #
    # ------------------------------------------------------------------ #
    @pytest.mark.slow
    def test_03_fast_export_real_validation_and_secure_file_serving(self) -> None:
        tid, mpath, bg = self._build_fast_fixture()
        bg_stat = os.stat(bg)

        st, res = self._request_json("POST", "/api/exports/fast", {
            "template_id": tid, "variant": "Puebla", "icc_profile": "Coated FOGRA39",
            "highlight_changes": True, "export_pdf": True, "export_tiff": True,
            "export_jpg": True,
        })
        self.assertEqual(st, 200, res)
        self.assertTrue(res["ok"])
        self.assertEqual(res["engine"], "fast")
        self.assertEqual(res["changed_prices_count"], 1)
        self.assertEqual(res["pages_count"], 1)
        self.assertGreater(res["elapsed_s"], 0)
        self.assertTrue(res["validation"]["ok"], res["validation"]["errors"])
        self.assertTrue(all(c["ok"] for c in res["validation"]["checks"]))
        self.assertIn("FOGRA39", res["icc_final"])

        # JPG normal + JPG de cambios con URLs relativas seguras
        self.assertEqual(len(res["pages"]), 1)
        page = res["pages"][0]
        self.assertTrue(page["normal_url"].startswith("/api/exports/file?run="))
        self.assertTrue(page["changes_url"].startswith("/api/exports/file?run="))
        self.assertTrue(os.path.isfile(res["pdf_path"]))
        self.assertEqual(len(res["tiff_paths"]), 1)
        self.assertTrue(os.path.isfile(os.path.join(res["out_dir"], "run_summary.json")))

        # El fondo maestro congelado NO fue tocado
        self.assertEqual(os.stat(bg).st_mtime_ns, bg_stat.st_mtime_ns)
        self.assertEqual(os.stat(bg).st_size, bg_stat.st_size)

        # Servido real de imágenes (200 OK)
        st_n, ct_n, body_n = self._request_raw(page["normal_url"])
        self.assertEqual(st_n, 200)
        self.assertEqual(ct_n, "image/jpeg")
        self.assertGreater(len(body_n), 1000)
        st_c, ct_c, body_c = self._request_raw(page["changes_url"])
        self.assertEqual(st_c, 200)
        self.assertEqual(ct_c, "image/jpeg")
        self.assertNotEqual(body_n, body_c)  # el resaltado cambia la imagen
        st_pdf, ct_pdf, _ = self._request_raw(res["pdf_url"])
        self.assertEqual(st_pdf, 200)
        self.assertEqual(ct_pdf, "application/pdf")

        # Path traversal y rutas externas -> 403 estricto
        run_id = res["run_id"]
        q = lambda rid, f: "/api/exports/file?run=%s&file=%s" % (
            urllib.parse.quote(str(rid), safe=""), urllib.parse.quote(str(f), safe=""))
        attacks = [
            q(run_id, "../mvc_bound_copy.sqlite"),
            q(run_id, "../../out/phase2/mvc_bound.sqlite"),
            q(run_id, "..\\..\\mvc_bound_copy.sqlite"),
            q(run_id, os.path.abspath(self.db_path)),
            q(run_id, "C:/Windows/win.ini"),
            q(run_id, "jpg/../../mvc_bound_copy.sqlite"),
            q("../", "x.jpg"),
            q("..%2F", "x.jpg"),
            q(run_id, "run_summary.json"),  # extensión no permitida
        ]
        for attack in attacks:
            st_a, _, _ = self._request_raw(attack)
            self.assertEqual(st_a, 403, f"debía bloquear: {attack}")
        # Archivo válido pero inexistente -> 404
        st_404, _, _ = self._request_raw(q(run_id, "no_existe.jpg"))
        self.assertEqual(st_404, 404)

    # ------------------------------------------------------------------ #
    # 4. Exportación Photoshop (mock: NUNCA abre Photoshop.exe)           #
    # ------------------------------------------------------------------ #
    def test_04_photoshop_export_mocked_persists_compiled_manifest(self) -> None:
        tid, _mpath, bg = self._build_fast_fixture()
        from autocarta.exporter import photoshop_exporter as PE

        captured = {}

        def fake_export(source_tif, db_path, template_id, out_dir,
                        compiled_dir=None, variant_id=None, actions=None, **kw):
            captured.update(source=source_tif, out_dir=out_dir,
                            compiled_dir=compiled_dir, actions=actions)
            os.makedirs(compiled_dir, exist_ok=True)
            mp = os.path.join(compiled_dir, "manifest.json")
            with open(mp, "w", encoding="utf-8") as fh:
                json.dump({"template": {"id": template_id},
                           "pages": [{"name": "Pag 1", "background_path": bg}]}, fh)
            editable = os.path.join(out_dir, "carta_editable.tif")
            with open(editable, "wb") as fh:
                fh.write(b"II*\x00fake-tiff")
            jpg_dir = os.path.join(out_dir, "jpg")
            os.makedirs(jpg_dir, exist_ok=True)
            Image.new("RGB", (16, 16), (200, 30, 30)).save(
                os.path.join(jpg_dir, "pag1_review.jpg"))
            return {
                "ok": True, "editable_tiff": editable, "manifest_path": mp,
                "verification": {
                    "ok": True, "problems": [],
                    "prices": {"bound": 1, "verified": 1, "changed": 1, "unchanged": 0},
                    "fonts": {"myriad_fallbacks": [], "violations": []},
                    "integrity": {"color_mode": "CMYK", "dpi": [300.0, 300.0],
                                  "icc_profile_name": "Japan Web Coated (Ad)"},
                },
            }

        with mock.patch.object(PE, "export_updated_tiff", side_effect=fake_export) as m:
            st, res = self._request_json("POST", "/api/exports/photoshop", {
                "template_id": tid, "variant": "Puebla",
                "compile_backgrounds": True, "save_editable_tiff": True,
                "clean_legacy_groups": True, "export_review_jpg": True,
            })
        self.assertEqual(st, 200, res)
        self.assertEqual(m.call_count, 1)  # Photoshop jamás se lanzó realmente
        self.assertTrue(res["ok"])
        self.assertEqual(res["engine"], "photoshop")
        self.assertTrue(os.path.isfile(res["editable_tiff_path"]))
        self.assertTrue(os.path.isfile(res["compiled_manifest"]))
        self.assertTrue(res["verification"]["ok"])
        self.assertEqual(captured["actions"]["clean_legacy_groups"], True)
        self.assertEqual(len(res["pages"]), 1)
        st_j, ct_j, _ = self._request_raw(res["pages"][0]["normal_url"])
        self.assertEqual(st_j, 200)
        self.assertEqual(ct_j, "image/jpeg")

        # compiled_manifest quedó persistido en templates.metadata_json
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        meta = json.loads(conn.execute(
            "SELECT metadata_json FROM templates WHERE id=?", (tid,)).fetchone()[0])
        conn.close()
        self.assertEqual(meta["compiled_manifest"], os.path.abspath(res["compiled_manifest"]))

        # Y el estado de la plantilla ya la reporta como compilada
        st_s, status = self._request_json("GET", "/api/templates/status")
        t = next(x for x in status["templates"] if x["id"] == tid)
        self.assertTrue(t["compiled"])
        self.assertEqual(t["compiled_pages"], 1)

    # ------------------------------------------------------------------ #
    # 5. Historial de corridas + abrir carpeta (mockeable) + errores      #
    # ------------------------------------------------------------------ #
    def test_05_runs_history_open_folder_and_error_handling(self) -> None:
        tid, _mpath, _bg = self._build_fast_fixture()
        st, res = self._request_json("POST", "/api/exports/fast", {
            "template_id": tid, "icc_profile": "original",
            "export_pdf": False, "export_tiff": False, "highlight_changes": False,
        })
        self.assertEqual(st, 200, res)
        self.assertTrue(res["validation"]["ok"], res["validation"]["errors"])
        self.assertIsNone(res["pdf_path"])
        self.assertEqual(res["tiff_paths"], [])
        self.assertNotIn("changes_url", res["pages"][0])

        st_h, hist = self._request_json("GET", "/api/exports/runs")
        self.assertEqual(st_h, 200)
        self.assertGreaterEqual(hist["count"], 1)
        self.assertEqual(hist["runs"][0]["run_id"], res["run_id"])
        self.assertTrue(hist["runs"][0]["validation_ok"])
        self.assertEqual(hist["runs"][0]["pages"][0]["normal_url"],
                         res["pages"][0]["normal_url"])

        with mock.patch("os.startfile", create=True) as sf:
            st_o, opened = self._request_json(
                "POST", "/api/exports/open-folder", {"run_id": res["run_id"]})
            self.assertEqual(st_o, 200)
            sf.assert_called_once_with(res["out_dir"])
            self.assertEqual(opened["opened"], res["out_dir"])
        st_bad, _ = self._request_json("POST", "/api/exports/open-folder", {"run_id": "../"})
        self.assertEqual(st_bad, 403)
        st_404, _ = self._request_json("POST", "/api/exports/open-folder", {"run_id": "no_existe"})
        self.assertEqual(st_404, 404)

        # Carta no compilada -> 409 con mensaje claro; ids inválidos -> 400/404
        st_nc, err_nc = self._request_json("POST", "/api/exports/fast", {"template_id": 1})
        self.assertEqual(st_nc, 409)
        self.assertIn("compilado", err_nc["error"].lower())
        st_400, _ = self._request_json("POST", "/api/exports/fast", {"template_id": "abc"})
        self.assertEqual(st_400, 400)
        st_404b, _ = self._request_json("POST", "/api/exports/fast", {"template_id": 999999})
        self.assertEqual(st_404b, 404)

    # ------------------------------------------------------------------ #
    # 6. UI 100% offline y sin el placeholder viejo                       #
    # ------------------------------------------------------------------ #
    def test_06_static_assets_offline_and_export_tab_wired(self) -> None:
        ext_url_re = re.compile(r"https?://", re.IGNORECASE)
        contents = {}
        for fname in ("index.html", "styles.css", "app.js"):
            with open(os.path.join(STATIC_DIR, fname), encoding="utf-8") as fh:
                contents[fname] = fh.read()
            self.assertIsNone(ext_url_re.search(contents[fname]),
                              f"URL externa prohibida en {fname}")
        html = contents["index.html"]
        self.assertNotIn("Esta pestaña se conectará en la Fase 4B", html)
        self.assertIn("Exportar Rápido", html)
        self.assertIn("Compilar / Generar .tif Editable (Photoshop)", html)
        self.assertIn("Re-escanear plantilla", html)
        self.assertIn("export-view-toggle", html)
        self.assertIn("export-page-pills", html)
        self.assertIn("export-history-list", html)
        js = contents["app.js"]
        self.assertIn("/api/exports/fast", js)
        self.assertIn("/api/exports/photoshop", js)
        self.assertIn("/api/exports/runs", js)
        self.assertIn("/api/exports/open-folder", js)
        self.assertIn("/api/templates/status", js)
        self.assertIn("/api/icc-profiles", js)
        self.assertIn("/rescan", js)


if __name__ == "__main__":
    unittest.main(verbosity=2)