"""Atomicidad de lectura+escritura: el estado se lee dentro de BEGIN IMMEDIATE.

Cubre repository._bulk_adjust, apply_manual_prices, rollback_batch, el
importador Excel y los flujos de escritura del puente WebView que antes
planeaban con filas leídas fuera de la transacción.
"""
from __future__ import annotations

import json
import sqlite3

import pytest
from openpyxl import Workbook

from autocarta.db import repository
from autocarta.db.repository import CatalogRepository
from autocarta.excel import importer as importer_mod
from autocarta.webview_bridge import AutoCartaBridge


def _rows(db_path, sql, params=()):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _seed_db(db_path):
    """Marca, dos variantes, un platillo y precios base deterministas."""
    repo = CatalogRepository(str(db_path))
    try:
        brand_id = repo.ensure_brand("MCP", "Cafe Plaza")
        puebla = repo.ensure_variant(brand_id, "Puebla", "Puebla")
        teziutlan = repo.ensure_variant(brand_id, "Teziutlan", "Teziutlan")
        repo.ensure_menu(puebla, "comidas")
        repo.ensure_menu(teziutlan, "comidas")
        product, _ = repo.get_or_create_product(
            brand_id, "comidas", "Sopas", "sopa", "Sopa")
        price_id = repo.insert_price(
            product["id"], puebla, "default", active=1,
            current_price="100", raw_excel_price="100", final_price="100")
        option_id = repo.insert_price(
            product["id"], puebla, "opcion_2", active=1,
            current_price="120", raw_excel_price="120", final_price="120")
        repo.conn.commit()
        return {
            "brand": brand_id, "variant": puebla, "variant2": teziutlan,
            "product": int(product["id"]), "price": int(price_id),
            "option": int(option_id),
        }
    finally:
        repo.close()


def _set_price(db_path, price_id, value):
    repo = CatalogRepository(str(db_path))
    try:
        repo.conn.execute(
            "UPDATE product_prices SET current_price=?, final_price=? WHERE id=?",
            (value, value, price_id))
        repo.conn.commit()
    finally:
        repo.close()


def _final_price(db_path, price_id):
    return _rows(db_path, "SELECT final_price FROM product_prices WHERE id=?",
                 (price_id,))[0]["final_price"]


def _history_for_batch(db_path, batch_id):
    return _rows(db_path,
                 "SELECT * FROM price_history WHERE batch_id=? ORDER BY id",
                 (batch_id,))


def _first_index(statements, needle, *, select=True):
    for index, statement in enumerate(statements):
        text = statement.upper()
        if select and "SELECT" not in text:
            continue
        if needle.upper() in text:
            return index
    return None


class Trace:
    def __init__(self):
        self.statements = []

    def __call__(self, statement):
        self.statements.append(statement)

    def clear(self):
        self.statements.clear()

    def assert_lock_before(self, needle):
        statements = self.statements
        begin = _first_index(statements, "BEGIN IMMEDIATE", select=False)
        read = _first_index(statements, needle)
        assert begin is not None, statements
        assert read is not None, statements
        assert begin < read, statements[begin:read + 1]




@pytest.fixture
def traced_repo(monkeypatch):
    """CatalogRepository que registra cada sentencia de cada conexión nueva."""
    trace = Trace()
    original = repository.CatalogRepository

    class TracedRepo(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.conn.set_trace_callback(trace)

    monkeypatch.setattr(repository, "CatalogRepository", TracedRepo)
    return trace


@pytest.fixture
def bridge_env(tmp_path):
    ws = tmp_path / "ws"
    db = ws / "data" / "autocarta.sqlite"
    compiled = ws / "compiled"
    db.parent.mkdir(parents=True)
    compiled.mkdir(parents=True)
    ids = _seed_db(db)
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db),
                             compiled_root=str(compiled))
    try:
        yield bridge, str(db), ids
    finally:
        bridge.close()


# ---------------------------------------------------------------------- #
# Repositorio                                                             #
# ---------------------------------------------------------------------- #
def test_bulk_adjust_locks_before_reading_and_keeps_concurrent_price(tmp_path):
    db = tmp_path / "catalog.sqlite"
    ids = _seed_db(db)
    _set_price(db, ids["price"], "150")  # otro escritor ya confirmó su cambio

    repo = CatalogRepository(str(db))
    trace = Trace()
    repo.conn.set_trace_callback(trace)
    try:
        report = repo.bulk_adjust_percent({"ids": [ids["price"]]}, 10)
    finally:
        repo.close()

    assert report["changed"] == 1, report
    assert report["changes"][0]["old_price"] == "150", report
    trace.assert_lock_before("FROM product_prices")
    assert _final_price(db, ids["price"]) == "165"

    history = _history_for_batch(db, report["batch_id"])
    assert len(history) == 1, history
    before = json.loads(history[0]["before_state"])
    after = json.loads(history[0]["after_state"])
    assert before["final_price"] == "150", before
    assert after["final_price"] == "165", after


def test_bulk_adjust_dry_run_takes_no_write_lock(tmp_path):
    db = tmp_path / "catalog.sqlite"
    ids = _seed_db(db)

    repo = CatalogRepository(str(db))
    trace = Trace()
    repo.conn.set_trace_callback(trace)
    try:
        report = repo.bulk_adjust_percent({"ids": [ids["price"]]}, 10, dry_run=True)
    finally:
        repo.close()

    assert report["batch_id"] is None, report
    assert not any(s.strip().upper().startswith("BEGIN")
                   for s in trace.statements), trace.statements
    assert _final_price(db, ids["price"]) == "100"


def test_bulk_adjust_without_changes_rolls_back_cleanly(tmp_path):
    db = tmp_path / "catalog.sqlite"
    ids = _seed_db(db)

    repo = CatalogRepository(str(db))
    trace = Trace()
    repo.conn.set_trace_callback(trace)
    try:
        report = repo.bulk_adjust_fixed({"ids": [ids["price"]]}, 0)
        rows = repo.conn.execute(
            "SELECT COUNT(*) c FROM change_batches").fetchone()["c"]
    finally:
        repo.close()

    assert report["changed"] == 0, report
    assert report["batch_id"] is None, report
    assert rows == 0
    assert "BEGIN IMMEDIATE" in trace.statements, trace.statements
    assert "ROLLBACK" in trace.statements, trace.statements


def test_apply_manual_prices_and_rollback_read_inside_lock(tmp_path):
    db = tmp_path / "catalog.sqlite"
    ids = _seed_db(db)
    _set_price(db, ids["price"], "150")

    repo = CatalogRepository(str(db))
    trace = Trace()
    repo.conn.set_trace_callback(trace)
    try:
        report = repo.apply_manual_prices(
            [{"product_price_id": ids["price"], "new_price": 200}],
            record_unchanged=True)
        trace.assert_lock_before("FROM product_prices")
        history = _history_for_batch(db, report["batch_id"])
        assert json.loads(history[0]["before_state"])["final_price"] == "150"

        trace.clear()
        repo.rollback_batch(report["batch_id"])
        trace.assert_lock_before("FROM change_batches")
        trace.assert_lock_before("FROM product_prices")
    finally:
        repo.close()

    # El rollback deshace solo la edición manual: conserva el 150 ajeno.
    assert _final_price(db, ids["price"]) == "150"


# ---------------------------------------------------------------------- #
# Importador Excel                                                        #
# ---------------------------------------------------------------------- #
def _make_xlsx(path, products, sheet="comidas"):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append([None, "LISTA DE PRECIOS TEST"])
    ws.append(["cantidad", None, "precio actual", None, None, None, None, None,
               None, "precio final"])
    ws.append([None, "SOPAS"])
    for portion, name, current, final in products:
        ws.append([portion, name, current, None, None, None, None, None, None, final])
    wb.save(path)
    wb.close()


def test_apply_import_plans_inside_transaction(tmp_path, monkeypatch):
    db = tmp_path / "import.sqlite"
    first = tmp_path / "first.xlsx"
    second = tmp_path / "second.xlsx"
    _make_xlsx(first, [("300ml", "SOPA A", 100, 100)])
    _make_xlsx(second, [("300ml", "SOPA A", 120, 120)])
    importer_mod.apply_import(str(first), str(db), brand="MVC")
    repo = CatalogRepository(str(db))
    try:
        repo.conn.execute("UPDATE product_prices SET final_price='222'")
        repo.conn.commit()
    finally:
        repo.close()

    original_build_plan = importer_mod._build_plan
    seen = {}

    def spy_build_plan(repo, *args, **kwargs):
        seen["in_transaction"] = repo.conn.in_transaction
        return original_build_plan(repo, *args, **kwargs)

    monkeypatch.setattr(importer_mod, "_build_plan", spy_build_plan)
    report = importer_mod.apply_import(str(second), str(db), brand="MVC")

    assert seen == {"in_transaction": True}, seen
    assert report.counts()["decreased"] == 1, report.counts()
    history = _history_for_batch(db, report.batch_id)
    before = [json.loads(h["before_state"]) for h in history if h["before_state"]]
    assert any(item["final_price"] == "222" for item in before), history


# ---------------------------------------------------------------------- #
# Puente WebView                                                          #
# ---------------------------------------------------------------------- #
def test_add_product_locks_before_reading_brand(bridge_env, traced_repo):
    bridge, _, _ = bridge_env
    result = bridge.add_product("MCP", "comidas", "Nuevo", price="99")
    assert result["ok"] is True, result
    traced_repo.assert_lock_before("FROM brands")
    traced_repo.assert_lock_before("FROM variants")


def test_rename_product_locks_before_reading_name(bridge_env, traced_repo):
    bridge, db, ids = bridge_env
    _set_price(db, ids["price"], "100")
    repo = CatalogRepository(db)
    try:
        repo.conn.execute("UPDATE products SET display_name='Sopa Ajena' WHERE id=?",
                          (ids["product"],))
        repo.conn.commit()
    finally:
        repo.close()

    result = bridge.rename_product(ids["product"], "Sopa Nueva")
    assert result["ok"] is True, result
    assert result["old_name"] == "Sopa Ajena", result
    traced_repo.assert_lock_before("FROM products")


def test_delete_product_locks_before_reading_product(bridge_env, traced_repo):
    bridge, _, ids = bridge_env
    result = bridge.delete_product(ids["product"])
    assert result["ok"] is True, result
    traced_repo.assert_lock_before("FROM products")


def test_delete_price_option_snapshot_reads_inside_lock(bridge_env, traced_repo):
    bridge, _, ids = bridge_env
    result = bridge.delete_price_option(ids["product"], "opcion_2")
    assert result["ok"] is True, result
    traced_repo.assert_lock_before("FROM products")
    traced_repo.assert_lock_before("FROM product_prices")
    traced_repo.assert_lock_before("FROM price_history")


def test_rename_category_locks_before_reading_variants(bridge_env, traced_repo):
    bridge, _, _ = bridge_env
    result = bridge.rename_category("MCP", "Puebla", "Puebla Nueva")
    assert result["ok"] is True, result
    traced_repo.assert_lock_before("FROM brands")
    traced_repo.assert_lock_before("FROM variants")


def test_delete_category_locks_before_reading_variants(bridge_env, traced_repo):
    bridge, _, _ = bridge_env
    result = bridge.delete_category("MCP", "Teziutlan")
    assert result["ok"] is True, result
    traced_repo.assert_lock_before("FROM variants")


def test_create_variant_locks_before_reading_source_prices(bridge_env, traced_repo):
    bridge, db, ids = bridge_env
    _set_price(db, ids["price"], "150")
    result = bridge.create_variant_from_existing("MCP", "Nueva", "Puebla", 10)
    assert result["ok"] is True, result
    assert result["cloned_prices"] == 2, result
    cloned = _rows(db, "SELECT pp.final_price FROM product_prices pp"
                       " JOIN variants v ON v.id=pp.variant_id"
                       " WHERE v.code='Nueva' AND pp.price_label='default'")
    assert cloned[0]["final_price"] == "165", cloned
    traced_repo.assert_lock_before("FROM brands")
    traced_repo.assert_lock_before("FROM variants")
    traced_repo.assert_lock_before("FROM product_prices")


def test_hot_connection_warmup_locks_before_reading_sequence(bridge_env, traced_repo):
    bridge, _, _ = bridge_env
    bridge._hot_connections = True
    bridge._edit_repository()
    traced_repo.assert_lock_before("FROM sqlite_sequence")
    traced_repo.assert_lock_before("FROM product_prices")


def test_bulk_edit_locks_before_reading_cells(bridge_env, traced_repo):
    bridge, db, ids = bridge_env
    _set_price(db, ids["price"], "150")
    result = bridge.bulk_edit_cells([ids["price"]], 200)
    assert result["ok"] is True, result
    assert result["items"][0]["old_price"] == "150", result
    traced_repo.assert_lock_before("FROM product_prices")
    history = _history_for_batch(db, result["batch_id"])
    assert json.loads(history[0]["before_state"])["final_price"] == "150"


def test_fill_down_locks_before_reading_cells(bridge_env, traced_repo):
    bridge, db, ids = bridge_env
    _set_price(db, ids["price"], "150")
    result = bridge.fill_down_cells("=B1*1.10", [ids["price"]])
    assert result["ok"] is True, result
    assert result["items"][0]["old_price"] == "150", result
    traced_repo.assert_lock_before("FROM product_prices")
    history = _history_for_batch(db, result["batch_id"])
    assert json.loads(history[0]["before_state"])["final_price"] == "150"


def test_undo_and_redo_prices_lock_before_reading_batch(bridge_env, traced_repo):
    bridge, db, ids = bridge_env
    edit = bridge.bulk_edit_cells([ids["price"]], 200)
    assert edit["ok"] is True, edit

    traced_repo.clear()
    undo = bridge.undo_last_batch()
    assert undo["ok"] is True and undo["kind"] == "prices", undo
    traced_repo.assert_lock_before("FROM change_batches")
    traced_repo.assert_lock_before("FROM price_history")
    assert _final_price(db, ids["price"]) == "100"

    traced_repo.clear()
    redo = bridge.redo_last_batch()
    assert redo["ok"] is True and redo["kind"] == "prices", redo
    traced_repo.assert_lock_before("FROM change_batches")
    assert _final_price(db, ids["price"]) == "200"


def test_undo_and_redo_rename_lock_before_reading_batch(bridge_env, traced_repo):
    bridge, _, ids = bridge_env
    renamed = bridge.rename_product(ids["product"], "Sopa Nueva")
    assert renamed["ok"] is True, renamed

    traced_repo.clear()
    undo = bridge.undo_last_batch()
    assert undo["ok"] is True and undo["kind"] == "rename", undo
    traced_repo.assert_lock_before("FROM change_batches")

    traced_repo.clear()
    redo = bridge.redo_last_batch()
    assert redo["ok"] is True and redo["kind"] == "rename", redo
    traced_repo.assert_lock_before("FROM change_batches")


def test_undo_and_redo_price_option_delete_lock_before_reading_batch(
        bridge_env, traced_repo):
    bridge, _, ids = bridge_env
    deleted = bridge.delete_price_option(ids["product"], "opcion_2")
    assert deleted["ok"] is True, deleted

    traced_repo.clear()
    undo = bridge.undo_last_batch()
    assert undo["ok"] is True and undo["kind"] == "price_option_delete", undo
    traced_repo.assert_lock_before("FROM change_batches")

    traced_repo.clear()
    redo = bridge.redo_last_batch()
    assert redo["ok"] is True and redo["kind"] == "price_option_delete", redo
    traced_repo.assert_lock_before("FROM change_batches")


def test_delete_template_locks_before_reading_template(bridge_env, traced_repo):
    bridge, db, ids = bridge_env
    repo = CatalogRepository(db)
    try:
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,created_at)"
            " VALUES(?,?,?,?,datetime('now'))",
            (ids["brand"], ids["variant"], "comidas", "Carta prueba"))
        repo.conn.commit()
        template_id = int(cur.lastrowid)
    finally:
        repo.close()

    result = bridge.delete_template(template_id)
    assert result["ok"] is True, result
    traced_repo.assert_lock_before("FROM templates")


def test_delete_brand_locks_before_reading_brand(bridge_env, traced_repo):
    bridge, _, _ = bridge_env
    result = bridge.delete_brand("MCP")
    assert result["ok"] is True, result
    traced_repo.assert_lock_before("FROM brands")
