"""Redondeo al pegar/importar y desempate de columnas de precio (Diag-5)."""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

from openpyxl import Workbook

from autocarta import onboarding, spreadsheet
from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge


def _seed(tmp_path, prices):
    """DB con marca/variante y un precio por platillo. Devuelve ruta y ids."""
    db = tmp_path / "catalog.sqlite"
    repo = CatalogRepository(str(db))
    ids = []
    try:
        brand_id = repo.ensure_brand("MVC", "Mi Viejo Café")
        variant_id = repo.ensure_variant(brand_id, "puebla", "Puebla")
        for name, price in prices:
            product, _ = repo.get_or_create_product(
                brand_id, "comidas", "General", name.lower(), name, None)
            ids.append(repo.insert_price(
                product["id"], variant_id, "default",
                current_price=price, final_price=price))
        repo.conn.commit()
    finally:
        repo.close()
    return str(db), ids


def _bridge(tmp_path, db_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return AutoCartaBridge(
        workspace_dir=str(workspace), db_path=str(db_path),
        compiled_root=str(tmp_path / "compiled"),
        exports_root=str(tmp_path / "exports"))


# --------------------------------------------------------------------------- #
# 1) apply_paste: respeta la regla configurada
# --------------------------------------------------------------------------- #
def test_apply_paste_rounds_with_psychological_rule(tmp_path):
    db, ids = _seed(tmp_path, [("Uno", "100"), ("Dos", "100"),
                               ("Tres", "100"), ("Cuatro", "100")])
    bridge = _bridge(tmp_path, db)
    matches = [{"valid": True, "product_price_id": pid, "new_price": price}
               for pid, price in zip(ids, ("124.32", "89.60", "129.90", "199.50"))]

    applied = bridge.apply_paste(matches, rounding_rule="psychological_mvc")

    assert applied["ok"] is True
    assert applied["rounding_rule"] == "psychological_mvc"
    # 89.60 conserva 89: la regla nunca sube un precio que ya termina en 9.
    assert [c["new_price"] for c in applied["changes"]] == \
        ["124", "89", "129", "199"]
    conn = sqlite3.connect(db)
    try:
        meta = conn.execute("SELECT metadata_json FROM change_batches WHERE id=?",
                            (applied["batch_id"],)).fetchone()[0]
    finally:
        conn.close()
    assert json.loads(meta)["rounding_rule"] == "psychological_mvc"


def test_apply_paste_without_rule_keeps_decimals(tmp_path):
    db, ids = _seed(tmp_path, [("Uno", "100")])
    bridge = _bridge(tmp_path, db)

    applied = bridge.apply_paste(
        [{"valid": True, "product_price_id": ids[0], "new_price": "124.32"}])

    assert applied["rounding_rule"] == "none"
    assert applied["changes"][0]["new_price"] == "124.32"


# --------------------------------------------------------------------------- #
# 2) import_universal_excel: redondeo, filas $0 y columnas de precio
# --------------------------------------------------------------------------- #
def test_import_universal_excel_rounds_and_skips_zero_rows(tmp_path):
    db, _ids = _seed(tmp_path, [("Enchiladas suizas", "100"),
                                ("Tacos al pastor", "200"),
                                ("Flan napolitano", "150")])
    xlsx = tmp_path / "carta.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "menu"
    ws.append(["Platillo", "Precio"])
    ws.append(["JUGOS", 0])
    ws.append(["Enchiladas suizas", 169.52])
    ws.append(["SOPAS", 0])
    ws.append(["Tacos al pastor", 249.90])
    ws.append(["Flan napolitano", 199.50])
    wb.save(str(xlsx))
    wb.close()

    res = onboarding.import_universal_excel(
        str(xlsx), db, "MVC", "Puebla", "Platillo", "Precio",
        rounding_rule="psychological_mvc")

    assert res["ok"] is True
    new_by_name = {c["excel_name"]: c["new_price"] for c in res["changed"]}
    assert new_by_name == {"Enchiladas suizas": "169",
                          "Tacos al pastor": "249",
                          "Flan napolitano": "199"}
    # Los encabezados de sección ($0) no cuentan como platillos sin match.
    assert res["unmatched"] == []
    assert res["unmatched_names"] == []
    assert res["skipped"] >= 2

    options = onboarding.preview_excel_columns(str(xlsx), "menu")["price_col_options"]
    assert options
    for opt in options:
        assert {"index", "letter", "name", "label", "value"} <= set(opt)
        assert opt["value"] == str(opt["index"])


def test_import_universal_excel_default_rounds_whole_peso_catalog(tmp_path):
    db, _ids = _seed(tmp_path, [("Enchiladas suizas", "100")])
    xlsx = tmp_path / "carta.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["Platillo", "Precio"])
    ws.append(["Enchiladas suizas", 169.52])
    wb.save(str(xlsx))
    wb.close()

    res = onboarding.import_universal_excel(
        str(xlsx), db, "MVC", "Puebla", "Platillo", "Precio")

    assert res["changed"][0]["new_price"] == "169"


# --------------------------------------------------------------------------- #
# 3) preview_excel_columns: contrato de opciones y desempate a la última
# --------------------------------------------------------------------------- #
def test_preview_price_options_tiebreak_prefers_last_numeric_column(tmp_path):
    xlsx = tmp_path / "bebidas.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "bebidas"
    ws.append(["cantidad", "Platillo"] + ["precio actual"] * 8)
    ws.append(["1pz", "Café Americano"] + [100, 110, 120, 130, 140, 150, 160, 169])
    ws.append(["1pz", "Té helado"] + [80, 90, 95, 99, 100, 105, 110, 119])
    wb.save(str(xlsx))
    wb.close()

    pv = onboarding.preview_excel_columns(str(xlsx), "bebidas")

    assert pv["ok"] is True
    options = pv["price_col_options"]
    assert [o["letter"] for o in options] == list("CDEFGHIJ")
    assert [o["index"] for o in options] == list(range(2, 10))
    for opt in options:
        assert opt["value"] == str(opt["index"])
        assert opt["name"] == opt["label"] == "Precio actual"
    # J (precio 2027) gana sobre C (2026) en el empate.
    assert pv["price_col"] == 9


# --------------------------------------------------------------------------- #
# 4) spreadsheet: encabezados de precio y gramajes
# --------------------------------------------------------------------------- #
def _targets(*names):
    return [{"row_index": i, "product_price_id": i + 1,
             "display_name": name, "final_price": "100"}
            for i, name in enumerate(names)]


def test_multi_column_plan_prefers_final_over_actual():
    raw = ("Platillo\tPRECIO ACTUAL\tPRECIO FINAL\n"
           "Enchiladas suizas (240 g)\t$169.52\t$249.90")

    plan = spreadsheet.plan_clipboard_paste(
        raw, _targets("Enchiladas suizas"), rounding_rule="none")

    assert plan["mode"] == "multi_column"
    assert len(plan["matched"]) == 1
    item = plan["matched"][0]
    assert item["match_type"] == "exact"
    assert item["new_price"] == Decimal("249.90")
    assert any("columna de precio = 3" in w for w in plan["warnings"])


def test_multi_column_plan_price_tie_prefers_last_numeric_column():
    raw = ("Platillo\tPrecio\tPrecio\n"
           "Enchiladas suizas\t$100\t$120")

    plan = spreadsheet.plan_clipboard_paste(
        raw, _targets("Enchiladas suizas"), rounding_rule="none")

    assert plan["matched"][0]["new_price"] == Decimal("120")


def test_match_name_ignores_portion_grams_and_milliliters():
    targets = [spreadsheet._normalize("Enchiladas suizas"),
               spreadsheet._normalize("Agua fresca")]
    used = set()

    assert spreadsheet._match_name("Enchiladas suizas (240 g)", targets, used)[:2] \
        == (0, "exact")
    assert spreadsheet._match_name("Agua fresca 355 ml", targets, used)[:2] \
        == (1, "exact")
    assert spreadsheet._match_name("Enchiladas suizas 200gr", targets, used)[:2] \
        == (0, "exact")
