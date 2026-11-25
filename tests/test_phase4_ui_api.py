"""Pruebas integrales End-to-End de Fase 4 (API HTTP local + UI 100% offline).

Trabaja exclusivamente sobre una copia temporal de ``out/phase2/mvc_bound.sqlite``
en ``tempfile.TemporaryDirectory()`` — NUNCA modifica la base de datos original.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

from autocarta.cli_ui import main as cli_ui_main
from autocarta.ui.api import STATIC_DIR, create_server

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKSPACE_ROOT = os.path.dirname(PROJECT_ROOT)
# TODO(P1): Desacoplar esta prueba de out/phase2/mvc_bound.sqlite (fixture
# mutable que se contamina al probar la app en dev) construyendo una BD limpia
# en TemporaryDirectory durante setUp.
ORIG_DB_PATH = os.path.join(PROJECT_ROOT, "out", "phase2", "mvc_bound.sqlite")
ORIG_EXCEL_PATH = next(
    (p for p in (
        os.path.join(WORKSPACE_ROOT, "02_CARTAS", "02_EXCEL_PRECIOS", "Precios Carta 2027-MVC (12 %).xlsx"),
        os.path.join(WORKSPACE_ROOT, "Precios Carta 2027-MVC (12 %).xlsx"),
    ) if os.path.isfile(p)),
    os.path.join(WORKSPACE_ROOT, "02_CARTAS", "02_EXCEL_PRECIOS", "Precios Carta 2027-MVC (12 %).xlsx"),
)
CATALOG_DB_PATH = os.path.join(PROJECT_ROOT, "out", "phase1", "mvc_catalog.sqlite")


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


class TestPhase4UIAPI(unittest.TestCase):
    """Suite de pruebas para la API HTTP local y activos estáticos de Fase 4."""

    def setUp(self) -> None:
        self.assertTrue(
            os.path.exists(ORIG_DB_PATH),
            f"Se requiere la BD base de Fase 2 en {ORIG_DB_PATH}",
        )
        self.orig_stat = os.stat(ORIG_DB_PATH)
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="autocarta_test_p4_")
        self.db_path = os.path.join(self.tmp_dir.name, "mvc_bound_copy.sqlite")
        shutil.copy2(ORIG_DB_PATH, self.db_path)
        _sync_catalog_prices(self.db_path)

        # Levantar servidor HTTP real en puerto efímero (port=0) sobre 127.0.0.1
        self.server = create_server(self.db_path, host="127.0.0.1", port=0)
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

        # Garantizar que la BD original de Fase 2 no fue tocada
        after_stat = os.stat(ORIG_DB_PATH)
        self.assertEqual(self.orig_stat.st_mtime_ns, after_stat.st_mtime_ns)
        self.assertEqual(self.orig_stat.st_size, after_stat.st_size)

    def _request_json(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                return resp.status, payload
        except urllib.error.HTTPError as err:
            try:
                payload = json.loads(err.read().decode("utf-8"))
                return err.code, payload
            finally:
                err.close()

    def _request_text(self, path: str) -> tuple[int, str]:
        url = self.base_url + path
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")

    # ------------------------------------------------------------------ #
    # 1. Verificación 100% Local / 0 CDNs externos                        #
    # ------------------------------------------------------------------ #
    def test_01_static_assets_100_percent_offline_no_external_urls(self) -> None:
        status, html = self._request_text("/")
        self.assertEqual(status, 200)
        self.assertIn("AutoCarta", html)
        self.assertIn("Hoja de Precios", html)
        self.assertIn('name="autocarta-token"', html)

        status_css, css = self._request_text("/styles.css")
        self.assertEqual(status_css, 200)
        self.assertIn("--bg-app", css)

        status_js, js = self._request_text("/app.js")
        self.assertEqual(status_js, 200)
        self.assertIn("/api/prices", js)

        # Inspeccionar todos los archivos en static/ para confirmar 0 URLs externas
        ext_url_re = re.compile(r"https?://", re.IGNORECASE)
        for fname in os.listdir(STATIC_DIR):
            fpath = os.path.join(STATIC_DIR, fname)
            if not os.path.isfile(fpath):
                continue
            with open(fpath, encoding="utf-8") as fh:
                content = fh.read()
            matches = ext_url_re.findall(content)
            for m in matches:
                self.fail(f"Se encontró URL externa prohibida ({m}) en {fname}")

        # Rechazar enlaces distintos de 127.0.0.1/localhost
        with self.assertRaises(ValueError):
            create_server(self.db_path, host="0.0.0.0", port=0)

    # ------------------------------------------------------------------ #
    # 2. Health, Meta y Listado de Precios (Filtros)                      #
    # ------------------------------------------------------------------ #
    def test_02_health_meta_and_prices_filters(self) -> None:
        st, health = self._request_json("GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertTrue(health["ok"])
        self.assertTrue(health["offline"])

        st, meta = self._request_json("GET", "/api/meta")
        self.assertEqual(st, 200)
        self.assertTrue(meta["ok"])
        self.assertEqual(meta["total_products"], 165)
        self.assertEqual(meta["total_prices"], 316)
        self.assertEqual(meta["total_templates"], 8)
        self.assertEqual(meta["pending_slots"], 19)
        rule_codes = {r["code"] for r in meta["rounding_rules"]}
        self.assertEqual(
            rule_codes,
            {"psychological_mvc", "nearest", "ceil", "multiple_5", "none"},
        )

        # Todos los precios activos de MVC
        st, all_prices = self._request_json("GET", "/api/prices?brand=MVC&only_active=1")
        self.assertEqual(st, 200)
        self.assertEqual(all_prices["count"], 316)

        # Filtro por variante Puebla y carta comidas
        st, puebla_comidas = self._request_json(
            "GET", "/api/prices?brand=MVC&variant=Puebla&menu=comidas"
        )
        self.assertEqual(st, 200)
        self.assertEqual(puebla_comidas["count"], 44)
        self.assertTrue(
            all(
                r["variant_code"] == "Puebla" and r["menu_type"] == "comidas"
                for r in puebla_comidas["items"]
            )
        )

        # Búsqueda por texto sin acento ("cafe" encuentra "Café")
        st, search_res = self._request_json("GET", "/api/prices?brand=MVC&q=cafe")
        self.assertEqual(st, 200)
        self.assertGreater(search_res["count"], 0)

    # ------------------------------------------------------------------ #
    # 3. Edición Manual Inline + Historial + Rollback Exacto              #
    # ------------------------------------------------------------------ #
    def test_03_patch_manual_price_and_rollback(self) -> None:
        _, list_res = self._request_json("GET", "/api/prices?brand=MVC&variant=Puebla")
        target = list_res["items"][0]
        pid = target["product_price_id"]
        orig_price = target["final_price"]

        # Editar precio manualmente
        st, patch_res = self._request_json(
            "PATCH",
            f"/api/prices/{pid}",
            {"final_price": "195", "note": "Ajuste manual test fase 4"},
        )
        self.assertEqual(st, 200)
        self.assertTrue(patch_res["ok"])
        self.assertEqual(patch_res["old_price"], orig_price)
        self.assertEqual(patch_res["new_price"], "195")
        self.assertEqual(patch_res["row"]["final_price"], "195")
        batch_id = patch_res["batch_id"]

        # Verificar en GET /api/batches
        st, batches_res = self._request_json("GET", "/api/batches")
        self.assertEqual(st, 200)
        latest = batches_res["batches"][0]
        self.assertEqual(latest["id"], batch_id)
        self.assertEqual(latest["source_type"], "manual")
        self.assertIsNone(latest["rolled_back_at"])

        # Ejecutar rollback del batch
        st, rb_res = self._request_json("POST", f"/api/batches/{batch_id}/rollback")
        self.assertEqual(st, 200)
        self.assertTrue(rb_res["ok"])
        self.assertEqual(rb_res["rolled_back_batch_id"], batch_id)

        # Intentar revertir por segunda vez -> 409 Conflict
        st_dup, dup_res = self._request_json("POST", f"/api/batches/{batch_id}/rollback")
        self.assertEqual(st_dup, 409)
        self.assertFalse(dup_res["ok"])

        # Verificar que el precio regresó exactamente al valor original
        _, after_list = self._request_json("GET", "/api/prices?brand=MVC&variant=Puebla")
        restored = next(r for r in after_list["items"] if r["product_price_id"] == pid)
        self.assertEqual(restored["final_price"], orig_price)

    # ------------------------------------------------------------------ #
    # 4. Ajuste Masivo (dry_run=True y dry_run=False + Rollback)          #
    # ------------------------------------------------------------------ #
    def test_04_bulk_adjust_dry_run_and_apply_with_rollback(self) -> None:
        _, before_res = self._request_json(
            "GET", "/api/prices?brand=MVC&variant=Puebla&menu=bebidas"
        )
        snapshot_before = {
            r["product_price_id"]: r["final_price"] for r in before_res["items"]
        }

        # 1) dry_run = True (no debe modificar la BD)
        st, preview_res = self._request_json(
            "POST",
            "/api/prices/bulk",
            {
                "mode": "percent",
                "value": "10",
                "rounding_rule": "psychological_mvc",
                "dry_run": True,
                "filter": {"brand": "MVC", "variant": "Puebla", "menu": "bebidas"},
            },
        )
        self.assertEqual(st, 200)
        self.assertTrue(preview_res["dry_run"])
        self.assertIsNone(preview_res["batch_id"])
        self.assertGreater(preview_res["changed"], 0)

        _, mid_res = self._request_json(
            "GET", "/api/prices?brand=MVC&variant=Puebla&menu=bebidas"
        )
        snapshot_mid = {r["product_price_id"]: r["final_price"] for r in mid_res["items"]}
        self.assertEqual(snapshot_before, snapshot_mid)

        # 2) dry_run = False (aplica en lote reversible)
        st, apply_res = self._request_json(
            "POST",
            "/api/prices/bulk",
            {
                "mode": "percent",
                "value": "10",
                "rounding_rule": "psychological_mvc",
                "dry_run": False,
                "filter": {"brand": "MVC", "variant": "Puebla", "menu": "bebidas"},
            },
        )
        self.assertEqual(st, 200)
        self.assertFalse(apply_res["dry_run"])
        self.assertIsNotNone(apply_res["batch_id"])
        self.assertEqual(apply_res["changed"], preview_res["changed"])

        # 3) Rollback restaura todos los precios de bebidas al estado exacto previo
        st_rb, _ = self._request_json(
            "POST", f"/api/batches/{apply_res['batch_id']}/rollback"
        )
        self.assertEqual(st_rb, 200)

        _, after_res = self._request_json(
            "GET", "/api/prices?brand=MVC&variant=Puebla&menu=bebidas"
        )
        snapshot_after = {
            r["product_price_id"]: r["final_price"] for r in after_res["items"]
        }
        self.assertEqual(snapshot_before, snapshot_after)

    # ------------------------------------------------------------------ #
    # 5. Excel Preview (Ruta Local y Subida Base64)                       #
    # ------------------------------------------------------------------ #
    def test_05_excel_preview_readonly_316_rows(self) -> None:
        self.assertTrue(
            os.path.exists(ORIG_EXCEL_PATH),
            f"No se encontró el Excel real de MVC en {ORIG_EXCEL_PATH}",
        )
        _, batches_before = self._request_json("GET", "/api/batches")

        st, rep = self._request_json(
            "POST",
            "/api/excel/preview",
            {
                "xlsx_path": ORIG_EXCEL_PATH,
                "brand": "MVC",
                "rounding_rule": "psychological_mvc",
            },
        )
        self.assertEqual(st, 200)
        self.assertTrue(rep["ok"])
        self.assertFalse(rep["applied"])
        self.assertIsNone(rep["batch_id"])
        self.assertEqual(rep["total_products"], 316)
        self.assertEqual(rep["unchanged"], 316)
        self.assertGreater(rep["skipped_count"], 0)

        # También probar subida vía base64 (como hace el navegador con FileReader)
        with open(ORIG_EXCEL_PATH, "rb") as fh:
            b64_str = base64.b64encode(fh.read()).decode("ascii")
        st_b64, rep_b64 = self._request_json(
            "POST",
            "/api/excel/preview",
            {
                "filename": "Precios Carta 2027-MVC (12 %).xlsx",
                "content_base64": b64_str,
                "brand": "MVC",
                "rounding_rule": "multiple_5",
            },
        )
        self.assertEqual(st_b64, 200)
        self.assertEqual(rep_b64["total_products"], 316)
        self.assertGreater(rep_b64["increased"] + rep_b64["decreased"], 0)

        # Confirmar 0 escrituras en BD tras los previews
        _, batches_after = self._request_json("GET", "/api/batches")
        self.assertEqual(batches_before["count"], batches_after["count"])

    # ------------------------------------------------------------------ #
    # 6. Blueprints, 19 Slots Pendientes, Confirm, Ignore y Search        #
    # ------------------------------------------------------------------ #
    def test_06_blueprints_pending_slots_confirm_ignore_and_search(self) -> None:
        st, bp_res = self._request_json("GET", "/api/blueprints")
        self.assertEqual(st, 200)
        self.assertEqual(bp_res["count"], 8)
        self.assertEqual(bp_res["totals"]["pending"], 19)

        st, slots_res = self._request_json("GET", "/api/blueprints/slots?status=pending")
        self.assertEqual(st, 200)
        self.assertEqual(slots_res["count"], 19)

        # Buscar un producto en el catálogo vía /api/products/search
        st, search_res = self._request_json(
            "GET", "/api/products/search?q=enchiladas&brand=MVC&variant=Puebla"
        )
        self.assertEqual(st, 200)
        self.assertGreater(search_res["count"], 0)
        picked_product_id = search_res["products"][0]["product_id"]

        # Confirmar el primer slot pendiente en 1 clic
        first_slot = slots_res["slots"][0]
        cand_pid = (
            first_slot["candidates"][0]["product_id"]
            if first_slot["candidates"]
            else picked_product_id
        )
        st, conf_res = self._request_json(
            "POST",
            f"/api/blueprints/slots/{first_slot['id']}/confirm",
            {"product_id": cand_pid, "price_label": "default"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(conf_res["slot"]["status"], "confirmed")
        self.assertEqual(conf_res["slot"]["product_id"], cand_pid)
        self.assertIsNotNone(conf_res["slot"]["catalog_final_price"])

        # Ignorar el segundo slot pendiente
        second_slot = slots_res["slots"][1]
        st, ign_res = self._request_json(
            "POST", f"/api/blueprints/slots/{second_slot['id']}/ignore"
        )
        self.assertEqual(st, 200)
        self.assertEqual(ign_res["slot"]["status"], "ignored")

        # Verificar que ahora quedan 17 slots pendientes (19 - 2)
        st, after_slots = self._request_json("GET", "/api/blueprints/slots?status=pending")
        self.assertEqual(st, 200)
        self.assertEqual(after_slots["count"], 17)

    # ------------------------------------------------------------------ #
    # 7. Manejo limpio de errores JSON (400 / 404) y CLI --check-only     #
    # ------------------------------------------------------------------ #
    def test_07_error_handling_and_cli_entry(self) -> None:
        st_404, err_404 = self._request_json("GET", "/api/endpoint-inexistente")
        self.assertEqual(st_404, 404)
        self.assertFalse(err_404["ok"])

        st_slot_404, _ = self._request_json(
            "POST", "/api/blueprints/slots/999999/ignore"
        )
        self.assertEqual(st_slot_404, 404)

        st_bad_price, _ = self._request_json(
            "PATCH", "/api/prices/1", {"final_price": "no-es-numero"}
        )
        self.assertEqual(st_bad_price, 400)

        exit_code = cli_ui_main(
            ["--db", self.db_path, "--port", "0", "--no-browser", "--check-only"]
        )
        self.assertEqual(exit_code, 0)

    # ------------------------------------------------------------------ #
    # 8. H3: rutas de archivo fuera del workspace se rechazan             #
    # ------------------------------------------------------------------ #
    def test_08_excel_path_outside_workspace_rejected(self) -> None:
        outside = os.path.join(os.path.dirname(WORKSPACE_ROOT), "fuera.xlsx")
        st, rep = self._request_json(
            "POST",
            "/api/excel/preview",
            {"xlsx_path": outside, "brand": "MVC"},
        )
        self.assertEqual(st, 403)
        self.assertFalse(rep["ok"])


if __name__ == "__main__":
    unittest.main()
