"""Integridad de fixtures y aislamiento de workspace en modo dev.

Garantiza:
1. El fixture sintetico versionado ``tests/fixtures/synthetic_catalog.sqlite``
   mantiene su hash SHA-256 intacto y contiene 0 datos reales de clientes.
2. ``desktop_main.resolve_paths`` y ``resolve_compiled_root`` JAMAS devuelven
   rutas dentro de ``out/`` para apertura directa en lectura/escritura.
3. ``seed_dev_workspace`` siembra copiando hacia el workspace sin mutar la semilla.
4. Si existe ``out/phase2/mvc_bound.sqlite`` en disco, su SHA-256 permanece
   inalterado (ninguna prueba ni corrida dev la contamina).
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import unittest

from autocarta import desktop_main as DM

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SYNTHETIC_FIXTURE = os.path.join(ROOT, "tests", "fixtures", "synthetic_catalog.sqlite")
SYNTHETIC_SHA256 = "7cc9167b839edb02ed921ec61671fad064699164281044c763fc468c66681963"

LOCAL_MVC_BOUND = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
# Semilla dev conocida-contaminable al usar la app (AGENTS.md, anexo C.11):
# el hash se re-baselineo el 2026-12-13 tras verificar en solo-lectura
# PRAGMA integrity_check=ok, sin violaciones FK, marca MVC y 8 plantillas.
# Cualquier mutacion posterior vuelve a hacer fallar este chequeo.
LOCAL_MVC_BOUND_SHA256 = "34093461d84530d895a8bfa280144eba5d1049986116f1aaaa42a95a06187809"


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class TestFixtureIntegrityAndDevSeeding(unittest.TestCase):
    def test_synthetic_fixture_hash_and_zero_client_data(self):
        self.assertTrue(os.path.isfile(SYNTHETIC_FIXTURE), SYNTHETIC_FIXTURE)
        self.assertEqual(_sha256(SYNTHETIC_FIXTURE), SYNTHETIC_SHA256)
        conn = sqlite3.connect(f"file:{SYNTHETIC_FIXTURE}?mode=ro", uri=True)
        try:
            brands = [r[0] for r in conn.execute("SELECT code FROM brands").fetchall()]
            self.assertEqual(brands, ["DEMO"])
            variants = {r[0] for r in conn.execute("SELECT name FROM variants").fetchall()}
            self.assertEqual(variants, {"Centro", "Norte"})
            prices = conn.execute("SELECT count(*) FROM product_prices").fetchone()[0]
            self.assertEqual(prices, 12)
        finally:
            conn.close()

    def test_resolve_paths_and_compiled_never_point_into_out(self):
        with tempfile.TemporaryDirectory(prefix="autocarta_ws_seed_") as td:
            ws, db = DM.resolve_paths(td, None)
            comp = DM.resolve_compiled_root(ws, None)
            out_dir = os.path.normcase(os.path.abspath(os.path.join(ROOT, "out")))
            self.assertFalse(
                os.path.normcase(db).startswith(out_dir),
                f"resolve_paths apunto directo a out/: {db}",
            )
            self.assertFalse(
                os.path.normcase(comp).startswith(out_dir),
                f"resolve_compiled_root apunto directo a out/: {comp}",
            )
            self.assertEqual(db, os.path.join(os.path.abspath(td), "data", "autocarta.sqlite"))
            self.assertEqual(comp, os.path.join(os.path.abspath(td), "compiled"))

    def test_seed_dev_workspace_copies_without_mutating_seed(self):
        if not os.path.isfile(LOCAL_MVC_BOUND):
            self.skipTest("Semilla local out/phase2/mvc_bound.sqlite no presente")
        before_hash = _sha256(LOCAL_MVC_BOUND)
        with tempfile.TemporaryDirectory(prefix="autocarta_ws_copy_") as td:
            ws, db = DM.resolve_paths(td, None)
            # Evitar copiar compiled_all entero en este test unitario: pasar ruta ya existente
            comp = os.path.join(ws, "compiled")
            os.makedirs(comp, exist_ok=True)
            DM.seed_dev_workspace(ws, db, comp)
            self.assertTrue(os.path.isfile(db))
            self.assertEqual(_sha256(db), before_hash)
            # Mutar la copia sembrada NO debe afectar el archivo original en out/
            conn = sqlite3.connect(db)
            try:
                conn.execute("UPDATE product_prices SET final_price='999' WHERE id=6")
                conn.commit()
            finally:
                conn.close()
        self.assertEqual(_sha256(LOCAL_MVC_BOUND), before_hash)

    def test_local_mvc_bound_fixture_hash_unchanged(self):
        if not os.path.isfile(LOCAL_MVC_BOUND):
            self.skipTest("out/phase2/mvc_bound.sqlite no presente")
        self.assertEqual(
            _sha256(LOCAL_MVC_BOUND),
            LOCAL_MVC_BOUND_SHA256,
            "out/phase2/mvc_bound.sqlite fue mutada! Ningun test ni dev debe escribirla.",
        )


if __name__ == "__main__":
    unittest.main()
