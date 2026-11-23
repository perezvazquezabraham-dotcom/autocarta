"""Backend seguro de hoja de cálculo: altas/bajas de productos, fórmulas y cierre."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
from pathlib import Path

import pytest

from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge

VARIANTS = ("Puebla", "Teziutlan", "Unidades Grandes")


def _rows(db, sql, params=()):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


@pytest.fixture
def bridge_env():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ws = Path(tmp)
        db = ws / "data" / "autocarta.sqlite"
        comp = ws / "compiled"
        db.parent.mkdir(parents=True, exist_ok=True)
        comp.mkdir(parents=True, exist_ok=True)
        repo = CatalogRepository(str(db))
        try:
            brand_id = repo.ensure_brand("MCP", "Café Plaza")
            for code in VARIANTS:
                repo.ensure_variant(brand_id, code, code)
            repo.conn.commit()
        finally:
            repo.close()
        yield AutoCartaBridge(workspace_dir=str(ws), db_path=str(db),
                              compiled_root=str(comp)), str(db)


def test_add_product_preserves_exact_case_and_creates_all_variant_prices(bridge_env):
    bridge, db = bridge_env
    result = bridge.add_product("mcp", "desayunos", "  Huevo à la Mexicana  ",
                                price="123.75", section="Principal", portion="1 pieza")
    assert result["ok"] is True, result
    assert result["display_name"] == "Huevo à la Mexicana"
    pid = result["product_id"]

    products = _rows(db, "SELECT * FROM products WHERE id=?", (pid,))
    assert len(products) == 1
    product = products[0]
    assert product["display_name"] == "Huevo à la Mexicana"
    assert product["canonical_name"] == "Huevo à la Mexicana"
    assert product["menu_type"] == "desayunos"
    assert product["section"] == "Principal"
    assert product["portion"] == "1 pieza"
    assert product["created_at"] == product["updated_at"]

    prices = _rows(
        db,
        "SELECT pp.*, v.code AS variant_code FROM product_prices pp"
        " JOIN variants v ON v.id=pp.variant_id WHERE pp.product_id=?",
        (pid,),
    )
    assert len(prices) == len(VARIANTS)
    assert {p["variant_code"] for p in prices} == set(VARIANTS)
    for price in prices:
        assert price["current_price"] == "123.75"
        assert price["final_price"] == "123.75"
        assert price["active_in_variant"] == 1

    sheet = bridge.list_sheet_rows("MCP", VARIANTS[0], "desayunos")
    assert sheet["ok"] is True, sheet
    assert "Huevo à la Mexicana" in [r["display_name"] for r in sheet["rows"]]

    batches = _rows(db, "SELECT * FROM change_batches WHERE source_type='product_create'")
    assert len(batches) == 1
    history = _rows(
        db,
        "SELECT h.* FROM price_history h WHERE h.batch_id=?",
        (batches[0]["id"],),
    )
    assert len(history) == len(VARIANTS)
    assert all(h["product_created"] == 1 for h in history)


def test_add_product_defaults_and_validates(bridge_env):
    bridge, db = bridge_env
    result = bridge.add_product("MCP", "comidas", "Sin Precio")
    assert result["ok"] is True, result
    pid = result["product_id"]

    product = _rows(db, "SELECT * FROM products WHERE id=?", (pid,))[0]
    assert product["section"] == "General"
    assert product["portion"] == ""
    prices = _rows(db, "SELECT * FROM product_prices WHERE product_id=?", (pid,))
    assert len(prices) == len(VARIANTS)
    assert all(p["current_price"] == "0" and p["final_price"] == "0" for p in prices)

    assert bridge.add_product("MCP", "comidas", "   ")["ok"] is False
    assert bridge.add_product("", "comidas", "Sin Marca")["ok"] is False
    assert bridge.add_product("NO_EXISTE", "comidas", "Sin Marca")["ok"] is False


def test_delete_product_cleans_all_related_tables(bridge_env):
    bridge, db = bridge_env
    victim = bridge.add_product("MCP", "desayunos", "Platillo Temporal", price="50")
    kept = bridge.add_product("MCP", "desayunos", "Platillo Fijo", price="60")
    assert victim["ok"] and kept["ok"]
    pid, kept_pid = victim["product_id"], kept["product_id"]
    price_ids = [r["id"] for r in _rows(
        db, "SELECT id FROM product_prices WHERE product_id=?", (pid,))]
    marks = ",".join("?" for _ in price_ids)

    repo = CatalogRepository(db)
    try:
        conn = repo.conn
        brand = repo.get_brand("MCP")
        variant = repo.get_variant(brand["id"], VARIANTS[0])
        cur = conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,metadata_json,created_at)"
            " VALUES(?,?,?,?,?,datetime('now'))",
            (brand["id"], variant["id"], "desayunos", "Carta temporal", "{}"),
        )
        template_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO price_bindings(template_id,product_id,price_label) VALUES(?,?,?)",
            (template_id, pid, "default"),
        )
        conn.execute(
            "INSERT INTO blueprint_slots(template_id,slot_key,layer_index,layer_path,"
            "token_start,token_end,amount_start,amount_end,original_token,original_amount,"
            "product_id,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
            (template_id, "slot_tmp", 0, "capa", 0, 1, 1, 2, "txt", "50", pid),
        )
        conn.commit()
    finally:
        repo.close()

    result = bridge.delete_product(pid)
    assert result == {"ok": True, "deleted_product_id": pid}

    assert _rows(db, "SELECT * FROM products WHERE id=?", (pid,)) == []
    assert _rows(db, "SELECT * FROM product_prices WHERE product_id=?", (pid,)) == []
    assert _rows(db, "SELECT * FROM price_bindings WHERE product_id=?", (pid,)) == []
    assert _rows(db, "SELECT * FROM blueprint_slots WHERE product_id=?", (pid,)) == []
    assert _rows(db, "SELECT * FROM price_history WHERE product_price_id IN (%s)" % marks,
                 price_ids) == []
    assert len(_rows(db, "SELECT * FROM price_history WHERE product_price_id IN"
                          " (SELECT id FROM product_prices WHERE product_id=?)",
                     (kept_pid,))) == len(VARIANTS)
    assert len(_rows(db, "SELECT * FROM change_batches WHERE source_type='product_delete'"
                          " AND json_extract(metadata_json,'$.product_id')=?", (pid,))) == 1
    assert bridge.delete_product(pid)["ok"] is False


def test_session_dirty_and_confirm_app_close(bridge_env):
    bridge, db = bridge_env
    assert bridge._session_dirty is False
    assert bridge._allow_close is False

    added = bridge.add_product("MCP", "desayunos", "Platillo Sucio", price="10")
    assert added["ok"] is True
    assert bridge._session_dirty is True

    price_id = _rows(db, "SELECT id FROM product_prices WHERE product_id=? ORDER BY id LIMIT 1",
                     (added["product_id"],))[0]["id"]
    edited = bridge.edit_cell(price_id, "20")
    assert edited["ok"] is True, edited
    assert bridge._session_dirty is True

    destroyed = threading.Event()

    class FakeWindow:
        def destroy(self):
            destroyed.set()

    bridge._attach_window(FakeWindow())
    result = bridge.confirm_app_close()
    assert result == {"ok": True, "discarded": False}
    assert bridge._allow_close is True
    assert destroyed.wait(2.0) is True


def test_confirm_app_close_can_save_named_version(bridge_env):
    bridge, _db = bridge_env
    bridge.add_product("MCP", "desayunos", "Antes de cerrar", price="25")
    result = bridge.confirm_app_close("Cierre de prueba")
    assert result == {"ok": True, "discarded": False}
    assert bridge._allow_close is True
    snapshots = bridge.list_named_snapshots()
    assert snapshots["ok"] is True
    assert any(s["name"] == "Cierre de prueba" for s in snapshots["items"])
