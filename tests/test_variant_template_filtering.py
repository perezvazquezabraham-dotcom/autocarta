from __future__ import annotations

import sqlite3

from autocarta.db.schema import init_db
from autocarta.webview_bridge import AutoCartaBridge


def _insert_slot(conn, slot_id, template_id, product_id, page_name, layer_index, line_index):
    conn.execute(
        "INSERT INTO blueprint_slots (id, template_id, slot_key, page_name, layer_index,"
        " layer_path, line_index, token_start, token_end, amount_start, amount_end,"
        " original_token, original_amount, matched_dish_text, product_id, bbox_json,"
        " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1, 0, 1, '$100', '100', ?,"
        " ?, ?, '2026-11-25')",
        (slot_id, template_id, "slot-%s" % slot_id, page_name, layer_index,
         "%s / precio %s" % (page_name, layer_index), line_index, "Plato %s" % product_id,
         product_id, '{"line_y": %s}' % (100 + line_index * 50)),
    )


def _bridge(tmp_path):
    db_path = tmp_path / "catalog.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        init_db(conn)
        conn.execute("INSERT INTO brands (code, name, created_at) VALUES (?, ?, ?)",
                     ("MIVIEJOP", "Mi Viejo", "2026-11-25"))
        conn.executemany(
            "INSERT INTO variants (id, brand_id, code, name) VALUES (?, 1, ?, ?)",
            [(5, "U.G", "U.G"), (8, "Zacatlán", "Zacatlán")],
        )
        conn.executemany(
            "INSERT INTO products (id, brand_id, menu_type, display_name, canonical_name,"
            " created_at, updated_at) VALUES (?, 1, ?, ?, ?, ?, ?)",
            [
                (101, "desayunos", "Bowl", "bowl", "2026-11-25", "2026-11-25"),
                (102, "bebidas", "Café", "cafe", "2026-11-25", "2026-11-25"),
                (103, "desayunos", "Pan", "pan", "2026-11-25", "2026-11-25"),
            ],
        )
        conn.executemany(
            "INSERT INTO product_prices (product_id, variant_id, current_price, final_price,"
            " updated_at) VALUES (?, ?, '100', '100', '2026-11-25')",
            [(101, 5), (101, 8), (102, 5), (102, 8), (103, 5)],
        )
        conn.executemany(
            "INSERT INTO templates (id, brand_id, variant_id, menu_type, name, created_at)"
            " VALUES (?, 1, ?, ?, ?, '2026-11-25')",
            [
                (10, None, "desayunos", "Compartida desayunos"),
                (28, 5, "desayunos", "UG impares"),
                (29, 5, "desayunos", "UG pares"),
                (30, 5, "bebidas", "UG bebidas"),
                (31, None, "bebidas", "Compartida bebidas"),
                (38, 8, "bebidas", "Zacatlán bebidas"),
            ],
        )
        _insert_slot(conn, 1000, 10, 101, "Pag 1", 0, 0)
        _insert_slot(conn, 1001, 10, 103, "Pag 2", 0, 1)
        _insert_slot(conn, 1002, 28, 101, "Pag 7", 1, 0)
        _insert_slot(conn, 1003, 29, 101, "Pag 9", 2, 0)
        _insert_slot(conn, 1004, 30, 102, "Pag 2", 3, 0)
        _insert_slot(conn, 1005, 31, 102, "Pag 3", 4, 0)
        _insert_slot(conn, 1006, 38, 102, "Pag 11", 5, 0)
        conn.commit()
    finally:
        conn.close()
    bridge = AutoCartaBridge.__new__(AutoCartaBridge)
    bridge.workspace_dir = str(tmp_path)
    bridge.db_path = str(db_path)
    bridge.compiled_root = str(tmp_path / "compiled")
    bridge.exports_root = str(tmp_path / "exports")
    return bridge


def test_exact_variant_template_wins_and_rows_include_page_metadata(tmp_path):
    result = _bridge(tmp_path).list_sheet_rows("MIVIEJOP", "U.G", menu="desayunos")
    assert result["ok"], result.get("error")
    rows = {row["product_id"]: row for row in result["rows"]}
    bowl = rows[101]
    assert bowl["template_id"] == 28
    assert bowl["page_name"] == "Pag 7"
    assert bowl["page_slug"] == "pag7"
    assert bowl["slot_id"] == 1002
    assert bowl["menu_type"] == "desayunos"
    for key in ("template_id", "page_name", "page_slug", "slot_id", "menu_type"):
        assert key in rows[103]


def test_variant_filter_never_uses_another_variant_template(tmp_path):
    bridge = _bridge(tmp_path)
    ug = bridge.list_sheet_rows("MIVIEJOP", "U.G", menu="bebidas")
    zacatlan = bridge.list_sheet_rows("MIVIEJOP", "Zacatlán", menu="bebidas")
    assert ug["ok"] and zacatlan["ok"]
    assert ug["rows"][0]["template_id"] == 30
    assert ug["rows"][0]["page_name"] == "Pag 2"
    assert zacatlan["rows"][0]["template_id"] == 38
    assert zacatlan["rows"][0]["page_name"] == "Pag 11"


def test_null_variant_template_is_only_a_fallback(tmp_path):
    result = _bridge(tmp_path).list_sheet_rows("MIVIEJOP", "U.G", menu="desayunos")
    assert result["ok"], result.get("error")
    pan = next(row for row in result["rows"] if row["product_id"] == 103)
    assert pan["template_id"] == 10
    assert pan["page_name"] == "Pag 2"
    assert pan["page_slug"] == "pag2"
    assert pan["slot_id"] == 1001
