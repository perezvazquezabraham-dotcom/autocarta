"""Pruebas de autocarta.excel_sync (Excel <-> carta, 100% determinista)."""

from __future__ import annotations

import json
import sqlite3

from openpyxl import Workbook

from autocarta import excel_sync
from autocarta.card_audit import merge_text_fixes_into_plan
from autocarta.db.repository import CatalogRepository
from autocarta.db.schema import init_db
from autocarta.excel.importer import canonical_name
from autocarta.excel_sync import (
    apply_excel_sync_decisions,
    diff_excel_vs_catalog,
    inspect_excel_sheets,
    plan_dish_additions,
)

# --------------------------------------------------------------------------- #
# Excel sintético                                                             #
# --------------------------------------------------------------------------- #
MVC_HEADER = ["Cantidad", "Producto", "Precio actual", "% costo", "$ costo",
              "% util", "$ util", "Incremento %", "$ incremento",
              "Precio final", "Notas"]


def _mvc_sheet(ws, items):
    ws.append(MVC_HEADER)
    ws.append(["", "ANTOJITOS"])
    for name, price in items:
        ws.append(["1", name, price, None, None, None, None, None, None,
                   price, ""])
    ws.append(["", "TOTAL", None, None, None, None, None, None, None,
               sum(p for _n, p in items)])


def _write_mvc(path):
    wb = Workbook()
    wb.remove(wb.active)
    for title, items in (
        ("desayunos", [("Chilaquiles", 99), ("Huevos rancheros", 120)]),
        ("comidas", [("Sopa de tortilla", 85), ("Enchiladas", 140)]),
        ("bebidas", [("Café", 45), ("Jugo", 55)]),
        ("teziu desayunos", [("Chilaquiles teziu", 95)]),
        ("teziu comidas", [("Sopa teziu", 80)]),
        ("bebidas teziu", [("Café teziu", 40)]),
    ):
        _mvc_sheet(wb.create_sheet(title), items)
    wb.save(path)


def _write_mvp(path):
    wb = Workbook()
    ws = wb.active
    ws.title = "U.G. desayunos"
    ws.append(["FAMILIA", "PRODUCTO", "PRECIO S/PQ", "PRECIO C/PQ"])
    ws.append(["DE LA GRANJA", "BARROCOS", 179, 199])
    ws.append(["DE LA GRANJA", "MOTULEÑOS", 105, 120])
    ws2 = wb.create_sheet("U.G. comidas")
    ws2.append(["FAMILIA", "PRODUCTO", "PRECIO S/PQ", "PRECIO C/PQ"])
    ws2.append(["FUERTES", "MOLE POBLANO", 195, 210])
    wb.save(path)


def _write_generic(path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Precios"
    ws.append(["Nombre", "Precio"])
    ws.append(["Sopa de tortilla", 85])
    ws.append(["Flan napolitano", 60])
    wb.save(path)


# --------------------------------------------------------------------------- #
# BD sintética                                                                #
# --------------------------------------------------------------------------- #
NOW = "2026-11-24T00:00:00+00:00"


def _make_db(path, products, template=None):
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
    for name, menu, price in products:
        canonical = canonical_name(name)
        pid = conn.execute(
            "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
            " display_name, portion, is_active, created_at, updated_at)"
            " VALUES (?,?,'',?,?,NULL,1,?,?)",
            (brand_id, menu, canonical, name, NOW, NOW)).lastrowid
        conn.execute(
            "INSERT INTO product_prices (product_id, variant_id, price_label,"
            " current_price, final_price, active_in_variant, updated_at)"
            " VALUES (?,?,'default',?,?,1,?)",
            (pid, variant_id, str(price), str(price), NOW))
        ids[name] = pid
    template_id = None
    if template is not None:
        template_id = conn.execute(
            "INSERT INTO templates (brand_id, variant_id, menu_type, name,"
            " file_path, file_name, rel_path, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (brand_id, variant_id, template[1], template[0], str(template[2]),
             "tpl.tif", "tpl.tif", NOW)).lastrowid
    conn.commit()
    return conn, brand_id, variant_id, ids, template_id


def _add_variant(conn, brand_id, code, name):
    return conn.execute(
        "INSERT INTO variants (brand_id, code, name) VALUES (?,?,?)",
        (brand_id, code, name)).lastrowid


def _add_product(conn, brand_id, variant_id, name, menu, price,
                 section="", is_active=1, price_active=1):
    pid = conn.execute(
        "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
        " display_name, portion, is_active, created_at, updated_at)"
        " VALUES (?,?,?,?,?,NULL,?,?,?)",
        (brand_id, menu, section, canonical_name(name), name, is_active, NOW, NOW)
    ).lastrowid
    conn.execute(
        "INSERT INTO product_prices (product_id, variant_id, price_label,"
        " current_price, final_price, active_in_variant, updated_at)"
        " VALUES (?,?,'default',?,?,?,?)",
        (pid, variant_id, str(price), str(price), price_active, NOW))
    return pid


def _add_label_price(conn, product_id, variant_id, label, price, active=1):
    conn.execute(
        "INSERT INTO product_prices (product_id, variant_id, price_label,"
        " current_price, raw_excel_price, final_price, active_in_variant,"
        " updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (product_id, variant_id, label, str(price), str(price), str(price),
         active, NOW))


def _write_desayunos(path, items):
    wb = Workbook()
    ws = wb.active
    ws.title = "desayunos"
    _mvc_sheet(ws, items)
    wb.save(path)


# --------------------------------------------------------------------------- #
# Doc sintético (mismo contrato de capa que el inspector)                     #
# --------------------------------------------------------------------------- #
DISH_TEXT = (
    "Chilaquiles (250 g)\r"
    "Totopos con salsa roja y crema.\r"
    "Huevos rancheros (2 pzas.)\r"
    "Huevos estrellados sobre tortilla.\r"
    "Tamales (3 pzas.)\r"
    "Tamales de la casa.\r"
)
PRICE_TEXT = "$99\r\r$120\r\r$85\r"

AREA_DISH_TEXT = (
    "Chilaquiles (250 g)\r"
    "Totopos con salsa roja y crema.\r"
    "Huevos rancheros (2 pzas.)\r"
    "Huevos estrellados sobre tortilla.\r"
    "Tamales viejos (3 pzas.)\r"
    "Tamales de la casa.\r"
)
AREA_PRICE_TEXT = "$99\r\r$120\r\r$85\r\r$70\r\r$10\r"
AREA_CLIPPED_DISH = "Tamales viejos (3 pzas.)"
AREA_CLIPPED_PRICE = "$85"


def _layer(index, path, text, bbox, visible=True):
    return {"index": index, "name": path.split(" / ")[-1], "path": path,
            "visible": visible, "bbox": bbox, "text": {"text": text}}


def _area_layer(index, path, text, left=100, shape_type=1, bottom=200):
    """Capa con baselines cada 30 px: lo que pasa de ``bottom`` queda recortado."""
    layer = _layer(index, path, text,
                   {"top": 100, "left": left, "bottom": bottom, "right": 600})
    layer["text"]["transform"] = [1, 0, 0, 1, 0, 100]
    layer["text"]["engine"] = {
        "shape_type": shape_type,
        "box_bounds": [0, 0, 500, bottom - 100],
        "style_runs": [{"start": 0, "end": len(text), "font_size": 20,
                        "leading": 30, "auto_leading": False}],
        "paragraph_runs": [],
    }
    return layer


def _area_doc(shape_type=1, bottom=200):
    return {"layers": [
        _area_layer(0, "Pag 1 / Comidas", AREA_DISH_TEXT,
                    shape_type=shape_type, bottom=bottom),
        _area_layer(1, "Pag 1 / Precios", AREA_PRICE_TEXT,
                    left=700, shape_type=shape_type, bottom=bottom),
    ], "groups": []}


def _inspect_doc():
    return {"layers": [
        _layer(0, "Pag 1 / Comidas", DISH_TEXT,
               {"top": 100, "left": 100, "bottom": 600, "right": 600}),
        _layer(1, "Pag 1 / Precios", PRICE_TEXT,
               {"top": 100, "left": 700, "bottom": 600, "right": 800}),
    ], "groups": []}


def _apply_fixes(doc, text_fixes):
    texts = {layer["index"]: layer["text"]["text"] for layer in doc["layers"]}
    for fix in text_fixes:
        raw = texts[fix["layer_index"]]
        assert raw[fix["start"]:fix["end"]] == fix["old"]
        texts[fix["layer_index"]] = (
            raw[:fix["start"]] + fix["new"] + raw[fix["end"]:])
    return texts


# --------------------------------------------------------------------------- #
# 1. inspect_excel_sheets                                                     #
# --------------------------------------------------------------------------- #
def test_inspect_mvc_six_sheets_selects_puebla_not_teziu(tmp_path):
    path = tmp_path / "mvc.xlsx"
    _write_mvc(path)

    result = inspect_excel_sheets(str(path), brand_code="MVC",
                                  active_variant="Puebla")
    assert result["ok"] is True
    assert result["file_name"] == "mvc.xlsx"
    sheets = {s["sheet_name"]: s for s in result["sheets"]}
    assert set(sheets) == {"desayunos", "comidas", "bebidas",
                           "teziu desayunos", "teziu comidas", "bebidas teziu"}
    assert all(s["format"] == "mvc" for s in sheets.values())
    for base in ("desayunos", "comidas", "bebidas"):
        assert sheets[base]["selected_by_default"] is True
        assert sheets[base]["row_count"] == 2
        assert sheets[base]["suggested_menu_type"] == base
        assert sheets[base]["variant_hint"] == ""
    for teziu in ("teziu desayunos", "teziu comidas", "bebidas teziu"):
        assert sheets[teziu]["selected_by_default"] is False
        assert sheets[teziu]["variant_hint"] == "Teziutlán"
    assert sheets["teziu desayunos"]["row_count"] == 1
    assert sheets["desayunos"]["sample_names"] == ["Chilaquiles",
                                                   "Huevos rancheros"]

    general = inspect_excel_sheets(str(path), active_variant="General")
    gen = {s["sheet_name"]: s for s in general["sheets"]}
    assert gen["comidas"]["selected_by_default"] is True
    assert gen["teziu comidas"]["selected_by_default"] is False


def test_inspect_mvp_and_generic_formats(tmp_path):
    mvp = tmp_path / "mvp.xlsx"
    _write_mvp(mvp)
    result = inspect_excel_sheets(str(mvp), brand_code="MVP",
                                  active_variant="U.G.")
    sheets = {s["sheet_name"]: s for s in result["sheets"]}
    assert sheets["U.G. desayunos"]["format"] == "mvp"
    assert sheets["U.G. desayunos"]["row_count"] == 2
    assert sheets["U.G. desayunos"]["selected_by_default"] is True
    assert sheets["U.G. desayunos"]["variant_hint"] == "U.G."

    generic = tmp_path / "generic.xlsx"
    _write_generic(generic)
    result = inspect_excel_sheets(str(generic), active_variant="General")
    sheet = result["sheets"][0]
    assert sheet["format"] == "generic"
    assert sheet["row_count"] == 2
    assert sheet["sample_names"] == ["Sopa de tortilla", "Flan napolitano"]
    assert sheet["suggested_menu_type"] == ""
    assert sheet["selected_by_default"] is True


def test_mvp_syncs_sin_paquete_and_con_paquete_labels(tmp_path):
    xlsx = tmp_path / "mvp.xlsx"
    _write_mvp(xlsx)
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, ids, _tid = _make_db(db, [
        ("BARROCOS", "desayunos", 179),
        ("MOTULEÑOS", "desayunos", 105),
    ])
    _add_label_price(conn, ids["BARROCOS"], variant_id, "paquete", 150)
    _add_label_price(conn, ids["MOTULEÑOS"], variant_id, "paquete", 118)
    conn.commit()
    conn.close()

    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "U.G. desayunos",
                          "menu_type": "desayunos"}])

    assert result["ok"] is True
    matched = {m["excel_name"]: m for m in result["matched"]}
    barrocos = matched["BARROCOS"]
    assert barrocos["excel_prices"] == {"default": 179.0, "paquete": 199.0}
    assert barrocos["current_prices"] == {"default": 179.0, "paquete": 150.0}
    assert barrocos["price_changes"] == [{
        "price_label": "paquete", "current_price": 150.0, "excel_price": 199.0}]
    assert matched["MOTULEÑOS"]["price_differs"] is True
    assert result["summary"]["price_diffs_count"] == 2

    updates = [{"product_id": m["product_id"], "price_changes": m["price_changes"]}
               for m in result["matched"] if m["price_differs"]]
    applied = apply_excel_sync_decisions(str(db), brand_id, variant_id, {
        "price_updates": updates,
    })
    assert applied["ok"] is True
    assert applied["summary"]["prices_updated"] == 2

    check = sqlite3.connect(str(db))
    try:
        rows = dict(check.execute(
            "SELECT price_label, final_price FROM product_prices"
            " WHERE product_id=? AND variant_id=?",
            (ids["BARROCOS"], variant_id)).fetchall())
        assert rows == {"default": "179", "paquete": "199"}
        history = check.execute(
            "SELECT old_price, new_price, change_type FROM price_history"
            " ORDER BY id").fetchall()
        assert ("150", "199", "excel_sync") in history
        assert len(history) == 2
    finally:
        check.close()


def test_mvp_single_price_column_stays_default(tmp_path):
    xlsx = tmp_path / "mvp_unico.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "comidas"
    ws.append(["FAMILIA", "PRODUCTO", "PRECIO"])
    ws.append(["SOPAS", "SOPA DE TORTILLA", 85])
    wb.save(xlsx)
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, _ids, _tid = _make_db(db, [
        ("Sopa de tortilla", "comidas", 80),
    ])
    conn.close()

    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "comidas", "menu_type": "comidas"}])

    match = result["matched"][0]
    assert match["excel_prices"] == {"default": 85.0}
    assert match["price_changes"] == [{
        "price_label": "default", "current_price": 80.0, "excel_price": 85.0}]
    assert result["summary"]["price_diffs_count"] == 1


# --------------------------------------------------------------------------- #
# 2. diff_excel_vs_catalog                                                    #
# --------------------------------------------------------------------------- #
def test_diff_scopes_removals_to_selected_menu_type(tmp_path):
    xlsx = tmp_path / "desayunos.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "desayunos"
    _mvc_sheet(ws, [("Chilaquiles", 99), ("Tamales", 70)])
    wb.save(xlsx)

    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, ids, _tid = _make_db(db, [
        ("Chilaquiles", "desayunos", 99),
        ("Huevos rancheros", "desayunos", 120),
        ("Sopa de tortilla", "comidas", 85),
        ("Café", "bebidas", 45),
    ])
    conn.close()

    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "desayunos",
                          "menu_type": "desayunos"}])
    assert result["ok"] is True
    assert result["summary"]["excel_count"] == 2
    assert result["summary"]["matched_count"] == 1
    removed = {c["display_name"] for c in result["to_remove_candidates"]}
    assert removed == {"Huevos rancheros"}
    assert "Sopa de tortilla" not in removed
    assert "Café" not in removed
    added = {c["excel_name"] for c in result["to_add_candidates"]}
    assert added == {"Tamales"}
    tam = result["to_add_candidates"][0]
    assert tam["menu_type"] == "desayunos"
    assert tam["excel_price"] == 70.0
    assert tam["insert_mode"] == "catalog_only"
    assert result["summary"]["price_diffs_count"] == 0


def test_diff_matches_other_channel_in_same_variant(tmp_path):
    xlsx = tmp_path / "desayunos.xlsx"
    _write_desayunos(xlsx, [
        ("Americano de la casa", 45), ("Refresco", 55),
        ("Té", 40), ("Capuchino", 60),
    ])
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, _ids, _tid = _make_db(db, [
        ("Americano de la casa", "bebidas", 45),
        ("Refresco", "bebidas", 55),
        ("Té", "bebidas", 40),
        ("Capuchino", "bebidas", 60),
    ])
    conn.close()

    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "desayunos",
                          "menu_type": "desayunos"}])

    assert result["ok"] is True
    assert result["summary"] == {
        "excel_count": 4, "catalog_count": 4,
        "to_remove_count": 0, "to_add_count": 0,
        "matched_count": 4, "price_diffs_count": 0,
    }
    assert {m["excel_name"] for m in result["matched"]} == {
        "Americano de la casa", "Refresco", "Té", "Capuchino"}
    assert all(m["matched_other_channel"] is True for m in result["matched"])
    assert all(m["other_channel"] == "bebidas" for m in result["matched"])
    assert result["ambiguous_matches"] == []


def test_diff_never_crosses_brand_city_or_subvariant(tmp_path):
    xlsx = tmp_path / "desayunos.xlsx"
    _write_desayunos(xlsx, [
        ("Americano de la casa", 45), ("Refresco", 55), ("Capuchino", 60),
    ])
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, puebla_id, _ids, _tid = _make_db(db, [])
    zacatlan_id = _add_variant(conn, brand_id, "zacatlan", "Zacatlán")
    ug_id = _add_variant(conn, brand_id, "ug", "U.G.")
    up_id = _add_variant(conn, brand_id, "up", "U.P.")
    _add_product(conn, brand_id, zacatlan_id, "Americano de la casa",
                 "bebidas", 45)
    _add_product(conn, brand_id, up_id, "Refresco", "bebidas", 55)
    other_brand_id = conn.execute(
        "INSERT INTO brands (code, name, created_at) VALUES ('OTRA','Otra',?)",
        (NOW,)).lastrowid
    other_variant_id = _add_variant(conn, other_brand_id, "puebla", "Puebla")
    _add_product(conn, other_brand_id, other_variant_id, "Capuchino",
                 "bebidas", 60)
    conn.commit()
    conn.close()

    def run(bid, vid):
        return diff_excel_vs_catalog(
            str(xlsx), str(db), bid, vid,
            selected_sheets=[{"sheet_name": "desayunos",
                              "menu_type": "desayunos"}])

    puebla = run(brand_id, puebla_id)
    assert puebla["summary"]["catalog_count"] == 0
    assert puebla["summary"]["matched_count"] == 0
    assert puebla["summary"]["to_add_count"] == 3

    zacatlan = run(brand_id, zacatlan_id)
    assert {m["excel_name"] for m in zacatlan["matched"]} == {
        "Americano de la casa"}
    assert zacatlan["summary"]["to_add_count"] == 2

    ug = run(brand_id, ug_id)
    assert ug["summary"]["catalog_count"] == 0
    assert ug["summary"]["matched_count"] == 0

    up = run(brand_id, up_id)
    assert {m["excel_name"] for m in up["matched"]} == {"Refresco"}

    other_brand = run(other_brand_id, other_variant_id)
    assert {m["excel_name"] for m in other_brand["matched"]} == {"Capuchino"}


def test_diff_excludes_inactive_products_and_variant_prices(tmp_path):
    xlsx = tmp_path / "desayunos.xlsx"
    _write_desayunos(xlsx, [("Inactiva", 90), ("Sin precio activo", 80)])
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, _ids, _tid = _make_db(db, [])
    _add_product(conn, brand_id, variant_id, "Inactiva", "desayunos", 90,
                 is_active=0)
    _add_product(conn, brand_id, variant_id, "Sin precio activo", "desayunos", 80,
                 price_active=0)
    conn.commit()
    conn.close()

    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "desayunos",
                          "menu_type": "desayunos"}])

    assert result["summary"]["catalog_count"] == 0
    assert result["summary"]["matched_count"] == 0
    assert result["summary"]["to_add_count"] == 2
    assert result["summary"]["to_remove_count"] == 0


def test_diff_global_assignment_is_order_independent(tmp_path, monkeypatch):
    scores = {
        ("primero", "producto a"): 0.90,
        ("primero", "producto b"): 0.95,
        ("segundo", "producto a"): 1.00,
        ("segundo", "producto b"): 0.85,
    }
    monkeypatch.setattr(
        excel_sync, "_similarity",
        lambda left, right: scores.get((left.casefold(), right.casefold()), 0.0))
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, _ids, _tid = _make_db(db, [
        ("Producto A", "desayunos", 100),
        ("Producto B", "desayunos", 110),
    ])
    conn.close()

    def run(path, items):
        _write_desayunos(path, items)
        return diff_excel_vs_catalog(
            str(path), str(db), brand_id, variant_id,
            selected_sheets=[{"sheet_name": "desayunos",
                              "menu_type": "desayunos"}])

    first = run(tmp_path / "first.xlsx", [("Primero", 100), ("Segundo", 110)])
    reversed_rows = run(tmp_path / "reversed.xlsx", [
        ("Segundo", 110), ("Primero", 100)])
    expected = {"Primero": "Producto B", "Segundo": "Producto A"}
    assert {m["excel_name"]: m["display_name"] for m in first["matched"]} == expected
    assert {m["excel_name"]: m["display_name"]
            for m in reversed_rows["matched"]} == expected
    assert first["summary"]["to_add_count"] == 0
    assert first["summary"]["to_remove_count"] == 0


def test_diff_duplicate_tie_goes_to_review(tmp_path):
    xlsx = tmp_path / "desayunos.xlsx"
    _write_desayunos(xlsx, [("Empate", 100)])
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, _ids, _tid = _make_db(db, [])
    first_id = _add_product(conn, brand_id, variant_id, "Empate", "desayunos",
                            100, section="A")
    second_id = _add_product(conn, brand_id, variant_id, "Empate", "desayunos",
                             100, section="B")
    conn.commit()
    conn.close()

    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "desayunos",
                          "menu_type": "desayunos"}])

    assert result["summary"]["matched_count"] == 0
    assert result["summary"]["to_add_count"] == 0
    assert result["summary"]["to_remove_count"] == 0
    assert len(result["ambiguous_matches"]) == 1
    review = result["ambiguous_matches"][0]
    assert review["reason"] == "ambiguous_match"
    assert {c["product_id"] for c in review["candidates"]} == {
        first_id, second_id}


def test_cross_channel_duplicate_rows_go_to_review(tmp_path):
    xlsx = tmp_path / "desayunos.xlsx"
    _write_desayunos(xlsx, [("Refresco", 55), ("Refresco", 55)])
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, ids, _tid = _make_db(db, [
        ("Refresco", "bebidas", 55),
    ])
    conn.close()

    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "desayunos",
                          "menu_type": "desayunos"}])

    assert result["summary"]["matched_count"] == 0
    assert result["summary"]["to_add_count"] == 0
    assert result["summary"]["to_remove_count"] == 0
    assert len(result["ambiguous_matches"]) == 2
    for review in result["ambiguous_matches"]:
        assert len(review["candidates"]) == 1
        candidate = review["candidates"][0]
        assert candidate["product_id"] == ids["Refresco"]
        assert candidate["matched_other_channel"] is True
        assert candidate["other_channel"] == "bebidas"


def test_diff_uses_section_prefix_without_fuzzy_match(tmp_path, monkeypatch):
    xlsx = tmp_path / "desayunos.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "desayunos"
    ws.append(["FAMILIA", "PRODUCTO", "PRECIO"])
    ws.append(["CHILAQUILES", "PETROLEROS", 95])
    wb.save(xlsx)
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, _ids, _tid = _make_db(db, [
        ("Chilaquiles petroleros", "desayunos", 95),
    ])
    conn.close()
    monkeypatch.setattr(excel_sync, "_similarity", lambda *_args: 0.0)

    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "desayunos",
                          "menu_type": "desayunos"}])

    assert result["summary"]["matched_count"] == 1
    assert result["matched"][0]["match_score"] == 1.0
    assert result["summary"]["to_add_count"] == 0
    assert result["summary"]["to_remove_count"] == 0


def test_diff_opens_database_read_only(tmp_path, monkeypatch):
    xlsx = tmp_path / "desayunos.xlsx"
    _write_desayunos(xlsx, [("Chilaquiles", 99)])
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, _ids, _tid = _make_db(db, [
        ("Chilaquiles", "desayunos", 99),
    ])
    conn.close()
    real_connect = sqlite3.connect
    observed = {}

    class CheckedConnection(sqlite3.Connection):
        def close(self):
            observed["query_only"] = self.execute(
                "PRAGMA query_only").fetchone()[0]
            try:
                self.execute("CREATE TABLE write_probe (id INTEGER)")
            except sqlite3.OperationalError:
                observed["write_blocked"] = True
            else:
                observed["write_blocked"] = False
            super().close()

    def connect(*args, **kwargs):
        observed["uri"] = args[0]
        return real_connect(*args, factory=CheckedConnection, **kwargs)

    monkeypatch.setattr(excel_sync.sqlite3, "connect", connect)
    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "desayunos",
                          "menu_type": "desayunos"}])

    assert result["ok"] is True
    assert observed["uri"].startswith("file:")
    assert observed["uri"].endswith("?mode=ro")
    assert observed["query_only"] == 1
    assert observed["write_blocked"] is True


def test_bilingual_fallback_is_english_only_and_unique(tmp_path, monkeypatch):
    xlsx = tmp_path / "desayunos.xlsx"
    _write_desayunos(xlsx, [("Consome de pollo", 45)])
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, puebla_id, _ids, _tid = _make_db(db, [])
    english_id = _add_variant(conn, brand_id, "ingles", "Inglés")
    product_id = _add_product(conn, brand_id, puebla_id, "CHICKEN SOUP (250 ml)",
                              "desayunos", 45)
    conn.execute(
        "INSERT INTO product_prices (product_id, variant_id, price_label,"
        " current_price, final_price, active_in_variant, updated_at)"
        " VALUES (?,?,'default','45','45',1,?)",
        (product_id, english_id, NOW))
    conn.commit()
    conn.close()
    selected = [{"sheet_name": "desayunos", "menu_type": "desayunos"}]

    english = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, english_id, selected_sheets=selected)
    assert english["summary"]["matched_count"] == 1
    assert english["matched"][0]["match_method"] == "bilingual"
    assert english["summary"]["to_add_count"] == 0
    assert english["summary"]["to_remove_count"] == 0

    def unexpected_bilingual(*_args):
        raise AssertionError("no debe usar glosario bilingüe en español")

    monkeypatch.setattr(excel_sync, "bilingual_similarity", unexpected_bilingual)
    spanish = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, puebla_id, selected_sheets=selected)
    assert spanish["summary"]["matched_count"] == 0
    assert spanish["summary"]["to_add_count"] == 1
    assert spanish["summary"]["to_remove_count"] == 1


def test_bilingual_fallback_tie_goes_to_review(tmp_path, monkeypatch):
    xlsx = tmp_path / "desayunos.xlsx"
    _write_desayunos(xlsx, [("Jugo de naranja", 45)])
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, _puebla_id, _ids, _tid = _make_db(db, [])
    english_id = _add_variant(conn, brand_id, "ingles", "Inglés")
    _add_product(conn, brand_id, english_id, "Fresh Orange Juice",
                 "desayunos", 45)
    _add_product(conn, brand_id, english_id, "Orange Juice", "desayunos", 45)
    conn.commit()
    conn.close()
    monkeypatch.setattr(
        excel_sync, "bilingual_similarity",
        lambda _row, product: 0.95 if product in {
            "Fresh Orange Juice", "Orange Juice"} else 0.0)

    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, english_id,
        selected_sheets=[{"sheet_name": "desayunos",
                          "menu_type": "desayunos"}])

    assert result["summary"]["matched_count"] == 0
    assert result["summary"]["to_add_count"] == 0
    assert result["summary"]["to_remove_count"] == 0
    assert len(result["ambiguous_matches"]) == 1
    assert len(result["ambiguous_matches"][0]["candidates"]) == 2


def test_diff_builds_available_pages_and_removal_payload(tmp_path, monkeypatch):
    xlsx = tmp_path / "desayunos.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "desayunos"
    _mvc_sheet(ws, [("Chilaquiles", 99)])
    wb.save(xlsx)

    tpl = tmp_path / "tpl.tif"
    tpl.write_bytes(b"synthetic")
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, ids, tid = _make_db(db, [
        ("Chilaquiles", "desayunos", 99),
        ("Huevos rancheros", "desayunos", 120),
    ], template=("Comidas Pag 1", "desayunos", tpl))
    conn.close()

    monkeypatch.setattr(excel_sync, "inspect_file", lambda path: _inspect_doc())
    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "desayunos",
                          "menu_type": "desayunos"}])

    assert result["available_pages"] == [{
        "template_id": tid, "template_name": "Comidas Pag 1",
        "menu_type": "desayunos", "page_name": "Pag 1",
        "mode": "mvc_list", "dish_count": 3}]
    remove = result["to_remove_candidates"][0]
    assert remove["display_name"] == "Huevos rancheros"
    assert remove["can_remove_in_art"] is True
    assert remove["page_name"] == "Pag 1"
    assert remove["removal_payload"]["mode"] == "mvc_list"


# --------------------------------------------------------------------------- #
# 3. plan_dish_additions                                                      #
# --------------------------------------------------------------------------- #
def test_plan_additions_merges_cleanly_with_two_fixes():
    doc = _inspect_doc()
    plan = plan_dish_additions(doc, [
        {"template_id": 5, "page_name": "Pag 1", "dish_name": "Enchiladas",
         "portion": "3 pzas", "description": "Verdes de la casa.", "price": 130},
        {"template_id": 5, "page_name": "Pag 1", "dish_name": "Flan",
         "portion": "", "description": "", "price": 55},
    ])

    assert plan["ok"] is True
    assert plan["summary"] == {"planned_in_art": 2, "catalog_only_count": 0}
    assert len(plan["text_replacements"]) == 2
    dish_fix = next(f for f in plan["text_replacements"] if f["layer_index"] == 0)
    price_fix = next(f for f in plan["text_replacements"] if f["layer_index"] == 1)
    for fix in plan["text_replacements"]:
        raw = DISH_TEXT if fix["layer_index"] == 0 else PRICE_TEXT
        assert 0 <= fix["start"] < fix["end"] <= len(raw)
        assert raw[fix["start"]:fix["end"]] == fix["old"]
        assert fix["kind"] == "dish_addition"
        assert fix["template_id"] == 5
    assert dish_fix["new"] == dish_fix["old"] + (
        "\rEnchiladas (3 pzas)\rVerdes de la casa.\rFlan")
    assert price_fix["new"] == price_fix["old"] + "\r\r$130\r\r$55"

    merged = merge_text_fixes_into_plan({"ready_updates": []}, doc,
                                        plan["text_replacements"])
    assert merged["text_fixes_applied"] == 2
    assert merged["text_fixes_skipped"] == []
    new_texts = _apply_fixes(doc, plan["text_replacements"])
    assert "Enchiladas (3 pzas)" in new_texts[0]
    assert new_texts[1].rstrip("\r").endswith("$130\r\r$55")


def test_plan_additions_falls_back_to_catalog_only_without_list_layer():
    doc = _inspect_doc()
    plan = plan_dish_additions(doc, [
        {"template_id": 5, "page_name": "Pag 9", "dish_name": "Pizza",
         "price": 200},
    ])

    assert plan["text_replacements"] == []
    assert plan["catalog_only"][0]["reason"] == "no_mvc_list_layer"
    assert plan["summary"] == {"planned_in_art": 0, "catalog_only_count": 1}


def test_plan_additions_area_text_inserts_before_clipped_tail():
    doc = _area_doc()
    plan = plan_dish_additions(doc, [
        {"template_id": 5, "page_name": "Pag 1", "dish_name": "Sopa azteca",
         "price": 130},
    ])

    dish_fix = next(f for f in plan["text_replacements"] if f["layer_index"] == 0)
    price_fix = next(f for f in plan["text_replacements"] if f["layer_index"] == 1)
    # el ancla queda antes de la cola recortada (invisible) de cada capa
    assert dish_fix["start"] < AREA_DISH_TEXT.index(AREA_CLIPPED_DISH)
    assert price_fix["start"] < AREA_PRICE_TEXT.index(AREA_CLIPPED_PRICE)
    assert dish_fix["area_text_tight"] is True
    assert price_fix["area_text_tight"] is True
    assert dish_fix["warning"] == price_fix["warning"]

    texts = _apply_fixes(doc, plan["text_replacements"])
    assert texts[0].index("Sopa azteca") < texts[0].index(AREA_CLIPPED_DISH)
    assert texts[1].index("$130") < texts[1].index(AREA_CLIPPED_PRICE)
    assert texts[0].endswith(AREA_CLIPPED_DISH + "\rTamales de la casa.\r")


def test_plan_additions_point_text_still_appends_at_end():
    doc = _area_doc(shape_type=0)  # mismos renglones "fuera de caja"
    plan = plan_dish_additions(doc, [
        {"template_id": 5, "page_name": "Pag 1", "dish_name": "Sopa azteca",
         "price": 130},
    ])

    for fix, raw in ((plan["text_replacements"][0], AREA_DISH_TEXT),
                     (plan["text_replacements"][1], AREA_PRICE_TEXT)):
        assert fix["start"] == len(raw.rstrip("\r")) - 1
        assert "area_text_tight" not in fix


def test_plan_additions_area_text_without_overflow_appends_at_end():
    plan = plan_dish_additions(_area_doc(bottom=600), [
        {"template_id": 5, "page_name": "Pag 1", "dish_name": "Sopa azteca",
         "price": 130},
    ])

    for fix, raw in ((plan["text_replacements"][0], AREA_DISH_TEXT),
                     (plan["text_replacements"][1], AREA_PRICE_TEXT)):
        assert fix["start"] == len(raw.rstrip("\r")) - 1
        assert "area_text_tight" not in fix


# --------------------------------------------------------------------------- #
# 4. apply_excel_sync_decisions                                               #
# --------------------------------------------------------------------------- #
def test_apply_decisions_updates_db_and_plans_art(tmp_path, monkeypatch):
    tpl = tmp_path / "tpl.tif"
    tpl.write_bytes(b"synthetic")
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, ids, tid = _make_db(db, [
        ("Chilaquiles", "desayunos", 99),
        ("Huevos rancheros", "desayunos", 120),
    ], template=("Comidas Pag 1", "desayunos", tpl))
    monkeypatch.setattr(excel_sync, "inspect_file", lambda path: _inspect_doc())

    result = apply_excel_sync_decisions(str(db), brand_id, variant_id, {
        "removals": [{"product_id": ids["Chilaquiles"],
                      "removal_payload": {"mode": "mvc_list",
                                          "page": "Pag 1",
                                          "dish_name": "Chilaquiles"}}],
        "additions": [{"excel_name": "Tamales", "portion": "3 pzas",
                       "description": "Tamales de la casa.", "price": 85,
                       "menu_type": "desayunos", "template_id": tid,
                       "page_name": "Pag 1"}],
        "price_updates": [{"product_id": ids["Huevos rancheros"],
                           "new_price": 135}],
    })

    assert result["ok"] is True
    assert result["summary"] == {
        "removed": 1, "added": 1, "added_in_art": 1,
        "added_catalog_only": 0, "prices_updated": 1}
    assert result["dish_removals"][0]["dish_name"] == "Chilaquiles"
    assert len(result["text_fixes"]) == 2
    assert {f["kind"] for f in result["text_fixes"]} == {"dish_addition"}
    assert {f["template_id"] for f in result["text_fixes"]} == {tid}

    check = sqlite3.connect(str(db))
    try:
        active = check.execute(
            "SELECT is_active FROM products WHERE id=?",
            (ids["Chilaquiles"],)).fetchone()[0]
        assert active == 0
        new_row = check.execute(
            "SELECT id, is_active FROM products WHERE canonical_name='tamales'"
            " AND brand_id=?", (brand_id,)).fetchone()
        assert new_row is not None and new_row[1] == 1
        new_price = check.execute(
            "SELECT final_price FROM product_prices WHERE product_id=?",
            (new_row[0],)).fetchone()[0]
        assert new_price == "85"
        updated = check.execute(
            "SELECT final_price FROM product_prices WHERE product_id=?"
            " AND variant_id=? AND price_label='default'",
            (ids["Huevos rancheros"], variant_id)).fetchone()[0]
        assert updated == "135"
        assert check.execute("SELECT COUNT(*) FROM change_batches").fetchone()[0] == 2
        assert check.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] == 2
    finally:
        check.close()


def test_apply_decisions_is_atomic_on_error(tmp_path, monkeypatch):
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, ids, _tid = _make_db(db, [
        ("Chilaquiles", "desayunos", 99),
    ])
    conn.close()

    def _boom(*_args, **_kwargs):
        raise RuntimeError("falla simulada")

    monkeypatch.setattr(excel_sync, "_apply_price_updates", _boom)
    result = apply_excel_sync_decisions(str(db), brand_id, variant_id, {
        "removals": [{"product_id": ids["Chilaquiles"]}],
        "price_updates": [{"product_id": ids["Chilaquiles"], "new_price": 50}],
    })

    assert result["ok"] is False
    check = sqlite3.connect(str(db))
    try:
        active = check.execute("SELECT is_active FROM products WHERE id=?",
                               (ids["Chilaquiles"],)).fetchone()[0]
        assert active == 1
    finally:
        check.close()


def _variant_id(conn, code):
    return conn.execute("SELECT id FROM variants WHERE code=?", (code,)).fetchone()[0]


def test_removal_is_variant_scoped_and_undo_restores(tmp_path):
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, ids, _tid = _make_db(db, [
        ("Caldo de res", "comidas", 80),
    ])
    teziu_id = _variant_id(conn, "teziu")
    _add_label_price(conn, ids["Caldo de res"], teziu_id, "default", 85)
    conn.commit()
    conn.close()

    result = apply_excel_sync_decisions(str(db), brand_id, variant_id, {
        "removals": [{"product_id": ids["Caldo de res"]}],
    })
    assert result["ok"] is True
    assert result["summary"]["removed"] == 1

    check = sqlite3.connect(str(db))
    try:
        puebla_active = check.execute(
            "SELECT active_in_variant FROM product_prices"
            " WHERE product_id=? AND variant_id=?",
            (ids["Caldo de res"], variant_id)).fetchone()[0]
        teziu_active = check.execute(
            "SELECT active_in_variant FROM product_prices"
            " WHERE product_id=? AND variant_id=?",
            (ids["Caldo de res"], teziu_id)).fetchone()[0]
        product_active = check.execute(
            "SELECT is_active FROM products WHERE id=?",
            (ids["Caldo de res"],)).fetchone()[0]
        history = check.execute(
            "SELECT change_type, before_state, after_state FROM price_history"
            " ORDER BY id").fetchall()
        batch_id = check.execute(
            "SELECT id FROM change_batches WHERE source_type='excel_sync'"
        ).fetchone()[0]
    finally:
        check.close()

    assert puebla_active == 0
    assert teziu_active == 1, "la otra sucursal conserva el platillo"
    assert product_active == 1
    assert len(history) == 1
    change_type, before_state, after_state = history[0]
    assert change_type == "removed"
    assert json.loads(before_state)["active_in_variant"] == 1
    assert json.loads(after_state)["active_in_variant"] == 0

    repo = CatalogRepository(str(db))
    try:
        repo.rollback_batch(batch_id)
    finally:
        repo.close()
    check = sqlite3.connect(str(db))
    try:
        restored = check.execute(
            "SELECT active_in_variant, final_price FROM product_prices"
            " WHERE product_id=? AND variant_id=?",
            (ids["Caldo de res"], variant_id)).fetchone()
    finally:
        check.close()
    assert restored[0] == 1 and restored[1] == "80"


def test_removal_last_variant_deactivates_product(tmp_path):
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, ids, _tid = _make_db(db, [
        ("Flan napolitano", "postres", 60),
    ])
    conn.close()

    result = apply_excel_sync_decisions(str(db), brand_id, variant_id, {
        "removals": [{"product_id": ids["Flan napolitano"]}],
    })
    assert result["ok"] is True

    check = sqlite3.connect(str(db))
    try:
        assert check.execute("SELECT is_active FROM products WHERE id=?",
                             (ids["Flan napolitano"],)).fetchone()[0] == 0
        assert check.execute("SELECT active_in_variant FROM product_prices"
                             " WHERE product_id=?",
                             (ids["Flan napolitano"],)).fetchone()[0] == 0
    finally:
        check.close()


def test_readd_reactivates_inactive_product_without_unique_crash(tmp_path):
    db = tmp_path / "catalog.sqlite"
    conn, brand_id, variant_id, ids, _tid = _make_db(db, [
        ("Tamales", "desayunos", 70),
    ])
    product_id = ids["Tamales"]
    conn.execute("UPDATE products SET section='ANTOJITOS', is_active=0 WHERE id=?",
                 (product_id,))
    conn.execute("UPDATE product_prices SET active_in_variant=0, final_price='70'"
                 " WHERE product_id=?", (product_id,))
    conn.commit()
    conn.close()

    result = apply_excel_sync_decisions(str(db), brand_id, variant_id, {
        "additions": [{
            "excel_name": "Tamales", "portion": "3 pzas", "price": 85,
            "menu_type": "desayunos", "section": "ANTOJITOS",
            "page_name": "Pag 9",
        }],
    })
    assert result["ok"] is True, result.get("error")
    assert result["summary"]["added"] == 1

    check = sqlite3.connect(str(db))
    try:
        rows = check.execute(
            "SELECT id, section, is_active FROM products"
            " WHERE brand_id=? AND canonical_name='tamales'", (brand_id,)).fetchall()
        assert rows == [(product_id, "ANTOJITOS", 1)]
        price = check.execute(
            "SELECT final_price, active_in_variant FROM product_prices"
            " WHERE product_id=? AND variant_id=?",
            (product_id, variant_id)).fetchone()
        assert price == ("85", 1)
    finally:
        check.close()

    section_result = apply_excel_sync_decisions(str(db), brand_id, variant_id, {
        "additions": [{
            "excel_name": "Pizza margarita", "price": 200,
            "menu_type": "desayunos", "section": "POSTRES",
            "page_name": "Pag 12",
        }],
    })
    assert section_result["ok"] is True
    check = sqlite3.connect(str(db))
    try:
        section = check.execute(
            "SELECT section FROM products WHERE canonical_name='pizza margarita'"
        ).fetchone()[0]
    finally:
        check.close()
    assert section == "POSTRES", "la sección viene del Excel, no del nombre de página"


def test_double_dollar_price_parsed_exact_bh001():
    """BH-001: "$$165.00" (signo repetido por dedo) no debe perderse como precio."""
    from decimal import Decimal

    from autocarta.excel.importer import _as_price

    assert _as_price("$$165.00") == Decimal("165.00")
    assert _as_price("$$ 165") == Decimal("165")
    assert _as_price("$ $99.50") == Decimal("99.50")
    assert _as_price("MXN $$120") == Decimal("120")
    assert _as_price("$$abc") is None
    assert _as_price("abc") is None
    # Los helpers de excel_sync (diff/aplicacion) tambien toleran el doble signo.
    assert excel_sync._to_float("$$165.00") == 165.0
    assert excel_sync._price_text("$$165.00") == "165"
    assert excel_sync._to_float("abc") is None
