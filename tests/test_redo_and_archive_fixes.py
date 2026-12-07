"""Regresiones de Undo/Redo y de ``.autocarta`` (Squad 2, Stress Level 2).

Cubre:
  * Bug 4: 5 Undo seguidos en el mismo segundo ya no atoran el Redo (LIFO real
    por ``rolled_back_at`` con microsegundos, no por id del lote).
  * Bug 5: el Redo restaura ``current_price``/``raw_excel_price`` completos y
    el Undo siguiente no falla por "cambios posteriores".
  * Bug 7: exportar ``.autocarta`` sanea rutas dentro de ``metadata_json`` /
    ``before_state`` / ``after_state`` sin romper el JSON.
  * Bug 13: Undo/Redo opcional por ``brand_id``.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from autocarta.db.repository import CatalogRepository
from autocarta.db.schema import init_db
from autocarta.links_model import ensure_links_table
from autocarta.project_archive import export_project_archive, import_project_archive
from autocarta.webview_bridge import AutoCartaBridge

NOW = "2026-01-01T00:00:00+00:00"
NOW2 = "2026-01-02T00:00:00+00:00"
LOCAL = "C:\\Users\\perez\\Cartas"
LOCAL_PSD = LOCAL + "\\psd\\comidas.psd"
LOCAL_XLSX = LOCAL + "\\excel\\comidas fuente.xlsx"


def _seed_db(db_path: str) -> None:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        init_db(conn)
        ensure_links_table(conn)
        conn.execute(
            "INSERT INTO brands(id,code,name,created_at) VALUES(1,'MVC','Mi Viejo',?)",
            (NOW,))
        conn.execute(
            "INSERT INTO brands(id,code,name,created_at) VALUES(2,'OTRA','Otra',?)",
            (NOW,))
        conn.execute(
            "INSERT INTO variants(id,brand_id,code,name) VALUES(1,1,'comidas','Comidas')")
        conn.execute(
            "INSERT INTO variants(id,brand_id,code,name) VALUES(2,2,'comidas','Comidas')")
        for pid, brand, name, variant in ((1, 1, "Sopa", 1), (2, 2, "Taco", 2)):
            conn.execute(
                "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
                "display_name,is_active,created_at,updated_at)"
                " VALUES(?,?,'comidas','',?,?,1,?,?)",
                (pid, brand, name, name, NOW, NOW))
            conn.execute(
                "INSERT INTO product_prices(id,product_id,variant_id,price_label,"
                "current_price,raw_excel_price,final_price,cost_amount,cost_pct,"
                "increment_pct,active_in_variant,updated_at)"
                " VALUES(?,?,?,'default','100','95','120','40','33','0',1,?)",
                (pid, pid, variant, NOW))
        conn.commit()
    finally:
        conn.close()


def _snapshot(db_path: str) -> list[dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM product_prices ORDER BY id")]
    finally:
        conn.close()


def _sync_edit(repo: CatalogRepository, price_id: int, current: str, raw: str,
               final: str) -> int:
    """Edita como lo hace la sincronización de Excel (current/raw incluidos)."""
    before = dict(repo.conn.execute(
        "SELECT * FROM product_prices WHERE id=?", (price_id,)).fetchone())
    batch_id = repo.create_batch(
        "excel_sync", "Sincronización Excel",
        {"product_price_id": price_id})
    repo.update_price(price_id, current_price=current, raw_excel_price=raw,
                      final_price=final)
    after = dict(repo.conn.execute(
        "SELECT * FROM product_prices WHERE id=?", (price_id,)).fetchone())
    repo.record_history(batch_id, price_id, before, after, "increased")
    repo.conn.commit()
    return batch_id


class RedoCycleTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autocarta_redo_")
        self.ws = os.path.join(self._tmp.name, "ws")
        self.db = os.path.join(self._tmp.name, "data", "autocarta.sqlite")
        _seed_db(self.db)
        self.bridge = AutoCartaBridge(workspace_dir=self.ws, db_path=self.db)

    def tearDown(self):
        self._tmp.cleanup()

    def test_five_undo_five_redo_five_undo_restores_exact_snapshots(self):
        snapshots = [_snapshot(self.db)]
        batches = []
        repo = CatalogRepository(self.db)
        try:
            for step in range(1, 6):
                batches.append(_sync_edit(
                    repo, 1, current=str(100 + step), raw=str(95 + step),
                    final=str(120 + step)))
                snapshots.append(_snapshot(self.db))
        finally:
            repo.close()

        for index in range(5, 0, -1):
            undone = self.bridge.undo_last_batch()
            self.assertTrue(undone["ok"], undone)
            self.assertEqual(undone["rolled_back"], batches[index - 1], undone)
            self.assertEqual(_snapshot(self.db), snapshots[index - 1],
                             "Undo %d no dejó el snapshot exacto" % index)

        for index in range(1, 6):
            redone = self.bridge.redo_last_batch()
            self.assertTrue(redone["ok"], redone)
            self.assertEqual(redone["redone"], batches[index - 1], redone)
            self.assertEqual(_snapshot(self.db), snapshots[index],
                             "Redo %d no restauró current_price/raw_excel_price" % index)

        for index in range(5, 0, -1):
            undone = self.bridge.undo_last_batch()
            self.assertTrue(undone["ok"], undone)
            self.assertEqual(undone["rolled_back"], batches[index - 1], undone)
            self.assertEqual(_snapshot(self.db), snapshots[index - 1],
                             "Segundo Undo %d quedó inconsistente" % index)
        self.assertEqual(_snapshot(self.db), snapshots[0])

    def test_redo_restores_current_price_and_raw_excel_price(self):
        repo = CatalogRepository(self.db)
        try:
            before = _snapshot(self.db)
            batch_id = _sync_edit(repo, 1, current="250", raw="200", final="300")
            after = _snapshot(self.db)
        finally:
            repo.close()
        self.assertNotEqual(before, after)

        self.assertEqual(self.bridge.undo_last_batch()["rolled_back"], batch_id)
        self.assertEqual(_snapshot(self.db), before)

        self.assertEqual(self.bridge.redo_last_batch()["redone"], batch_id)
        restored = _snapshot(self.db)
        self.assertEqual(restored, after)
        self.assertEqual(restored[0]["current_price"], "250")
        self.assertEqual(restored[0]["raw_excel_price"], "200")

        # Sin el fix, aquí fallaba: current_price viejo -> conflicto de Undo.
        undone = self.bridge.undo_last_batch()
        self.assertTrue(undone["ok"], undone)
        self.assertEqual(undone["rolled_back"], batch_id, undone)
        self.assertEqual(_snapshot(self.db), before)

    def test_undo_redo_scoped_by_brand(self):
        repo = CatalogRepository(self.db)
        try:
            mvc = _sync_edit(repo, 1, current="200", raw="150", final="220")
            otra = _sync_edit(repo, 2, current="300", raw="250", final="320")
        finally:
            repo.close()
        mvc_after = _snapshot(self.db)

        undone = self.bridge.undo_last_batch(brand_id=1)
        self.assertEqual(undone["rolled_back"], mvc, undone)
        rows = {r["id"]: r for r in _snapshot(self.db)}
        self.assertEqual(rows[1]["final_price"], "120")
        self.assertEqual(rows[2]["final_price"], "320", "no debe tocar otra marca")

        undone = self.bridge.undo_last_batch(brand_id=2)
        self.assertEqual(undone["rolled_back"], otra, undone)
        self.assertEqual(_snapshot(self.db)[1]["final_price"], "120")

        redone = self.bridge.redo_last_batch(brand_id=1)
        self.assertEqual(redone["redone"], mvc, redone)
        rows = {r["id"]: r for r in _snapshot(self.db)}
        self.assertEqual(rows[1]["final_price"], "220")
        self.assertEqual(rows[2]["final_price"], "120")

        self.assertIsNone(self.bridge.redo_last_batch(brand_id=1)["redone"])
        rows_after_redo = {r["id"]: r for r in _snapshot(self.db)}
        self.assertEqual(rows_after_redo[1], mvc_after[0])
        self.assertEqual(rows_after_redo[2]["final_price"], "120")

        self.assertIsNone(self.bridge.undo_last_batch(brand_id=2)["rolled_back"])

    def test_default_undo_still_takes_latest_batch(self):
        repo = CatalogRepository(self.db)
        try:
            first = _sync_edit(repo, 1, current="200", raw="150", final="220")
            second = _sync_edit(repo, 1, current="210", raw="160", final="230")
        finally:
            repo.close()
        self.assertEqual(self.bridge.undo_last_batch()["rolled_back"], second)
        self.assertEqual(self.bridge.undo_last_batch()["rolled_back"], first)


class ArchiveScrubTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="autocarta_archive_")
        self.db = os.path.join(self._tmp.name, "data", "autocarta.sqlite")
        _seed_db(self.db)
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,file_path,"
                "file_name,rel_path,metadata_json,created_at)"
                " VALUES(10,1,1,'comidas','Comidas',?,'comidas.psd',NULL,?,?)",
                (LOCAL_PSD, json.dumps({"source": LOCAL_PSD}), NOW))
            state = {
                "id": 1, "product_id": 1, "variant_id": 1, "price_label": "default",
                "current_price": "100", "raw_excel_price": "95",
                "final_price": "120", "cost_amount": "40", "cost_pct": "33",
                "increment_pct": "0", "active_in_variant": 1,
                "updated_at": NOW, "note": LOCAL_PSD,
            }
            after = dict(state, final_price="130", updated_at=NOW2)
            meta = {
                "product_price_id": 1,
                "source_path": LOCAL_XLSX,
                "folder": LOCAL,
                "nested": {"paths": [LOCAL, LOCAL_XLSX]},
            }
            conn.execute(
                "INSERT INTO change_batches(id,source_type,description,metadata_json,"
                "created_at) VALUES(1,'excel_sync','Sync',?,?)",
                (json.dumps(meta), NOW))
            conn.execute(
                "INSERT INTO price_history(batch_id,product_price_id,old_price,new_price,"
                "old_raw_price,new_raw_price,change_type,before_state,after_state,"
                "product_created,created_at) VALUES(1,1,'120','130','95','95',"
                "'increased',?,?,0,?)",
                (json.dumps(state), json.dumps(after), NOW2))
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        self._tmp.cleanup()

    def test_export_keeps_json_valid_and_scrubs_paths(self):
        archive = os.path.join(self._tmp.name, "mvc.autocarta")
        export_project_archive(self.db, os.path.join(self._tmp.name, "compiled"),
                               "MVC", archive)
        with zipfile.ZipFile(archive) as zf:
            text = zf.read("project.json").decode("utf-8")
        self.assertNotRegex(text, r"[A-Za-z]:[\\/]")
        project = json.loads(text)

        meta = json.loads(project["change_batches"][0]["metadata_json"])
        self.assertEqual(meta["source_path"], "comidas fuente.xlsx")
        self.assertEqual(meta["folder"], "Cartas")
        self.assertEqual(meta["nested"]["paths"], ["Cartas", "comidas fuente.xlsx"])
        self.assertEqual(meta["product_price_id"], 1)

        tpl_meta = json.loads(project["templates"][0]["metadata_json"])
        self.assertEqual(tpl_meta["source"], "comidas.psd")

        before = json.loads(project["price_history"][0]["before_state"])
        after = json.loads(project["price_history"][0]["after_state"])
        self.assertEqual(before["note"], "comidas.psd")
        self.assertEqual(before["final_price"], "120")
        self.assertEqual(after["final_price"], "130")

        dest = os.path.join(self._tmp.name, "import", "autocarta.sqlite")
        import_project_archive(dest, os.path.join(self._tmp.name, "compiled2"), archive)
        conn = sqlite3.connect(dest)
        conn.row_factory = sqlite3.Row
        try:
            imported = json.loads(conn.execute(
                "SELECT metadata_json FROM change_batches").fetchone()[0])
            self.assertEqual(imported["source_path"], "comidas fuente.xlsx")
            self.assertEqual(imported["nested"]["paths"],
                             ["Cartas", "comidas fuente.xlsx"])
            self.assertIn("product_price_id", imported)
            for row in conn.execute("SELECT before_state, after_state FROM price_history"):
                state = json.loads(row["before_state"])
                self.assertEqual(state["note"], "comidas.psd")
                self.assertIsInstance(json.loads(row["after_state"]), dict)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
