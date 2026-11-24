"""Pruebas del puente WebView para autocarta.excel_sync (sin rutas locales)."""

from __future__ import annotations

import sqlite3

from openpyxl import Workbook

from autocarta.db.schema import init_db
from autocarta.excel.importer import canonical_name
from autocarta.webview_bridge import AutoCartaBridge

NOW = "2026-11-24T00:00:00+00:00"
MVC_HEADER = ["Cantidad", "Producto", "Precio actual", "% costo", "$ costo",
              "% util", "$ util", "Incremento %", "$ incremento",
              "Precio final", "Notas"]


def _mvc_sheet(ws, items):
    ws.append(MVC_HEADER)
    ws.append(["", "ANTOJITOS"])
    for name, price in items:
        ws.append(["1", name, price, None, None, None, None, None, None,
                   price, ""])


def _write_xlsx(path):
    wb = Workbook()
    wb.remove(wb.active)
    _mvc_sheet(wb.create_sheet("desayunos"),
               [("Chilaquiles", 99), ("Huevos rancheros", 120)])
    _mvc_sheet(wb.create_sheet("comidas"),
               [("Sopa de tortilla", 85)])
    _mvc_sheet(wb.create_sheet("teziu comidas"),
               [("Sopa teziu", 80)])
    wb.save(path)


def _make_db(path):
    conn = sqlite3.connect(str(path))
    init_db(conn)
    brand_id = conn.execute(
        "INSERT INTO brands (code, name, created_at) VALUES ('MVC','Mi Viejo Café',?)",
        (NOW,)).lastrowid
    variant_id = conn.execute(
        "INSERT INTO variants (brand_id, code, name) VALUES (?,'puebla','Puebla')",
        (brand_id,)).lastrowid
    conn.execute(
        "INSERT INTO variants (brand_id, code, name) VALUES (?,'teziu','Teziutlán')",
        (brand_id,))
    ids = {}
    for name, menu, price in (
        ("Chilaquiles", "desayunos", 90),
        ("Huevos rancheros", "desayunos", 120),
        ("Enchiladas", "comidas", 140),
    ):
        pid = conn.execute(
            "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
            " display_name, portion, is_active, created_at, updated_at)"
            " VALUES (?,?,'',?,?,NULL,1,?,?)",
            (brand_id, menu, canonical_name(name), name, NOW, NOW)).lastrowid
        conn.execute(
            "INSERT INTO product_prices (product_id, variant_id, price_label,"
            " current_price, final_price, active_in_variant, updated_at)"
            " VALUES (?,?,'default',?,?,1,?)",
            (pid, variant_id, str(price), str(price), NOW))
        ids[name] = pid
    conn.commit()
    conn.close()
    return brand_id, variant_id, ids


def _bridge(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    db = tmp_path / "catalog.sqlite"
    brand_id, variant_id, ids = _make_db(db)
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db),
                             compiled_root=str(tmp_path / "compiled"),
                             exports_root=str(tmp_path / "exports"))
    return bridge, brand_id, variant_id, ids


def test_inspect_uses_active_db_variant(tmp_path):
    bridge, _bid, _vid, _ids = _bridge(tmp_path)
    xlsx = tmp_path / "carta.xlsx"
    _write_xlsx(xlsx)
    bridge._save_settings({"ui_state": {"brand_code": "MVC",
                                        "category_code": "teziu"}})

    result = bridge.inspect_excel_sync_sheets(str(xlsx))

    assert result["ok"] is True
    assert result["file_name"] == "carta.xlsx"
    sheets = {s["sheet_name"]: s for s in result["sheets"]}
    assert set(sheets) == {"desayunos", "comidas", "teziu comidas"}
    assert sheets["teziu comidas"]["selected_by_default"] is True
    assert sheets["teziu comidas"]["variant_hint"] == "Teziutlán"
    assert sheets["desayunos"]["row_count"] == 2


def test_pick_excel_for_sync_cancel_and_success(tmp_path, monkeypatch):
    bridge, _bid, _vid, _ids = _bridge(tmp_path)
    assert bridge.pick_excel_for_sync() == {"ok": False, "cancelled": True}

    xlsx = tmp_path / "carta.xlsx"
    _write_xlsx(xlsx)
    monkeypatch.setattr(bridge, "_dialog",
                        lambda *a, **k: {"ok": True, "path": str(xlsx)})
    picked = bridge.pick_excel_for_sync(brand_code="MVC",
                                        variant_name="Puebla")
    assert picked["ok"] is True
    assert picked["file_name"] == "carta.xlsx"


def test_preview_excel_sync_matches_catalog(tmp_path):
    bridge, _bid, variant_id, _ids = _bridge(tmp_path)
    xlsx = tmp_path / "carta.xlsx"
    _write_xlsx(xlsx)

    result = bridge.preview_excel_sync(
        str(xlsx), selected_sheets=[{"sheet_name": "desayunos",
                                     "menu_type": "desayunos"}],
        brand_code="MVC", variant_id=variant_id)

    assert result["ok"] is True
    assert result["summary"] == {
        "excel_count": 2, "catalog_count": 3,
        "to_remove_count": 0, "to_add_count": 0,
        "matched_count": 2, "price_diffs_count": 1}
    matched = {m["display_name"]: m for m in result["matched"]}
    assert matched["Chilaquiles"]["current_price"] == 90.0
    assert matched["Chilaquiles"]["excel_price"] == 99.0
    assert matched["Chilaquiles"]["price_differs"] is True


def test_preview_excel_sync_unknown_variant_reports_error(tmp_path):
    bridge, _bid, _vid, _ids = _bridge(tmp_path)
    xlsx = tmp_path / "carta.xlsx"
    _write_xlsx(xlsx)

    result = bridge.preview_excel_sync(str(xlsx), brand_code="MVC",
                                       variant_id=9999)
    assert result["ok"] is False
    assert "9999" in result["error"]


def test_apply_excel_sync_updates_db(tmp_path):
    bridge, brand_id, variant_id, ids = _bridge(tmp_path)

    result = bridge.apply_excel_sync({
        "removals": [{"product_id": ids["Enchiladas"],
                      "removal_payload": {"mode": "mvc_list",
                                          "page": "Pag 2",
                                          "dish_name": "Enchiladas"}}],
        "additions": [{"excel_name": "Tamales", "portion": "3 pzas",
                       "price": 85, "menu_type": "desayunos",
                       "page_name": "Pag 1"}],
        "price_updates": [{"product_id": ids["Chilaquiles"],
                           "new_price": 105}],
    }, brand_code="MVC", variant_id=variant_id)

    assert result["ok"] is True
    assert result["summary"] == {
        "removed": 1, "added": 1, "added_in_art": 0,
        "added_catalog_only": 1, "prices_updated": 1}
    assert result["dish_removals"][0]["dish_name"] == "Enchiladas"
    assert result["text_fixes"] == []

    conn = sqlite3.connect(str(bridge.db_path))
    try:
        assert conn.execute("SELECT is_active FROM products WHERE id=?",
                            (ids["Enchiladas"],)).fetchone()[0] == 0
        new_row = conn.execute(
            "SELECT id FROM products WHERE canonical_name='tamales'"
            " AND brand_id=?", (brand_id,)).fetchone()
        assert new_row is not None
        new_price = conn.execute(
            "SELECT final_price FROM product_prices WHERE product_id=?",
            (new_row[0],)).fetchone()[0]
        assert new_price == "85"
        updated = conn.execute(
            "SELECT final_price FROM product_prices WHERE product_id=?"
            " AND variant_id=? AND price_label='default'",
            (ids["Chilaquiles"], variant_id)).fetchone()[0]
        assert updated == "105"
    finally:
        conn.close()


def test_apply_excel_sync_invalid_input_never_crashes(tmp_path):
    bridge, _bid, variant_id, _ids = _bridge(tmp_path)

    result = bridge.apply_excel_sync([], brand_code="MVC",
                                     variant_id=variant_id)

    assert result["ok"] is True
    assert result["summary"]["removed"] == 0
    assert result["summary"]["added"] == 0
    assert result["summary"]["prices_updated"] == 0
    assert result["dish_removals"] == []
    assert result["text_fixes"] == []
