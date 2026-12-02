"""Eliminar una opción de precio (opcion_2) debe ser reversible con Ctrl+Z / Ctrl+Y."""
from __future__ import annotations

import os

from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge

LABELS = ("U.G", "U.P", "Inglés", "Zacatlán")


def _build_workspace(tmp_path):
    ws = tmp_path / "ws"
    db_path = os.path.join(str(ws), "data", "autocarta.sqlite")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    repo = CatalogRepository(db_path)
    try:
        brand_id = repo.ensure_brand("TEST", "Proyecto Test")
        variant_ids = {label: repo.ensure_variant(brand_id, label, label)
                       for label in LABELS}
        product, _ = repo.get_or_create_product(
            brand_id, "comidas", "Pag 1", "platillo prueba", "Platillo Prueba")
        pid = int(product["id"])
        price_ids = {}
        for label in LABELS:
            price_ids[label] = repo.insert_price(
                pid, variant_ids[label], "default", active=1,
                current_price="100", raw_excel_price="100", final_price="100")
        up_price = repo.insert_price(
            pid, variant_ids["U.P"], "opcion_2", active=1,
            current_price="252", raw_excel_price="252", final_price="252")
        batch_id = repo.create_batch("import", "carga de prueba")
        repo.record_history(batch_id, up_price, None, None, "added")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_path,"
            "file_name,rel_path,metadata_json,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (brand_id, variant_ids["U.P"], "comidas", "Carta Test", "carta.tif",
             "carta.tif", "carta.tif", "{}", "2026-01-01T00:00:00+00:00"))
        template_id = int(cur.lastrowid)
        for index, label in enumerate(("default", "opcion_2"), start=1):
            repo.conn.execute(
                "INSERT INTO blueprint_slots(template_id,slot_key,page_name,"
                "layer_index,layer_path,layer_name,line_index,token_start,token_end,"
                "amount_start,amount_end,original_token,original_amount,product_id,"
                "price_label,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (template_id, "UP::%d" % index, "Pag 1", index, "Pag 1 / $252",
                 "$252", 0, 0, 5, 1, 4, "$252", "252", pid, label,
                 "2026-01-01T00:00:00+00:00"))
        repo.conn.commit()
    finally:
        repo.close()
    return ws, db_path, pid


def _rows(db_path, sql, params=()):
    repo = CatalogRepository(db_path)
    try:
        return [dict(r) for r in repo.conn.execute(sql, params)]
    finally:
        repo.close()


def _option_rows(db_path, pid):
    prices = _rows(
        db_path,
        "SELECT * FROM product_prices WHERE product_id=? AND lower(price_label)='opcion_2'",
        (pid,))
    slots = _rows(
        db_path,
        "SELECT * FROM blueprint_slots WHERE product_id=? AND lower(price_label)='opcion_2'",
        (pid,))
    return prices, slots


def test_delete_price_option_is_undoable_and_redoable(tmp_path):
    ws, db_path, pid = _build_workspace(tmp_path)
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=db_path)
    try:
        prices_before = _rows(db_path, "SELECT * FROM product_prices ORDER BY id")
        slots_before = _rows(db_path, "SELECT * FROM blueprint_slots ORDER BY id")
        product_before = _rows(db_path, "SELECT * FROM products WHERE id=?", (pid,))

        # 1) Eliminar sólo opcion_2
        res = bridge.delete_price_option(pid, "opcion_2")
        assert res["ok"] is True, res
        assert res["deleted_prices"] == 1, res

        prices_after, slots_after = _option_rows(db_path, pid)
        assert prices_after == [], "opcion_2 debe desaparecer de product_prices"
        assert slots_after == [], "opcion_2 debe desaparecer de blueprint_slots"

        # El resto: 4 variantes con default + productos intactos
        remaining = [r for r in _rows(db_path, "SELECT * FROM product_prices ORDER BY id")]
        assert remaining == [r for r in prices_before
                             if r["price_label"] == "default"], remaining
        assert len(remaining) == 4
        assert _rows(db_path, "SELECT * FROM blueprint_slots ORDER BY id") == [
            r for r in slots_before if r["price_label"] == "default"]
        assert _rows(db_path, "SELECT * FROM products WHERE id=?", (pid,)) == product_before

        # 2) Ctrl+Z
        undo = bridge.undo_last_batch()
        assert undo["ok"] is True, undo
        assert undo["kind"] == "price_option_delete", undo
        restored_prices, restored_slots = _option_rows(db_path, pid)
        assert len(restored_prices) == 1
        assert restored_prices[0]["final_price"] == "252"
        assert len(restored_slots) == 1
        assert restored_slots[0]["original_amount"] == "252"
        assert _rows(db_path, "SELECT * FROM product_prices ORDER BY id") == prices_before
        assert _rows(db_path, "SELECT * FROM blueprint_slots ORDER BY id") == slots_before
        history = _rows(
            db_path,
            "SELECT * FROM price_history WHERE product_price_id=?",
            (restored_prices[0]["id"],))
        assert len(history) == 1

        # 3) Ctrl+Y
        redo = bridge.redo_last_batch()
        assert redo["ok"] is True, redo
        assert redo["kind"] == "price_option_delete", redo
        assert _option_rows(db_path, pid) == ([], [])
        assert len(_rows(db_path, "SELECT * FROM product_prices")) == 4
    finally:
        bridge.close()


def test_delete_price_option_refuses_default_label(tmp_path):
    ws, db_path, pid = _build_workspace(tmp_path)
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=db_path)
    try:
        before = _rows(db_path, "SELECT * FROM product_prices ORDER BY id")
        for label in ("default", "DEFAULT", "  ", ""):
            res = bridge.delete_price_option(pid, label)
            assert res["ok"] is False, res
            assert res["error"] == "Usa eliminar platillo para borrar la fila principal."
        assert _rows(db_path, "SELECT * FROM product_prices ORDER BY id") == before
    finally:
        bridge.close()
