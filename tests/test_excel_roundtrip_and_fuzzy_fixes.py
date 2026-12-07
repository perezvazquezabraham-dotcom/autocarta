"""Regresiones del Stress Level 2 (Squad 2): Excel round-trip y nombres fuzzy.

Cubre: falsos positivos por prefijo (#1), columna "Actual" vs sucursal (#2),
precios sucios (#3), multi-precio default+paquete (#6), IND/PAQ (#8),
productos faltantes y filas omitidas (#9), precios imposibles (#10) y
metadatos sin rutas de maquina (#12).
"""

from __future__ import annotations

import json
import os
import sqlite3
from decimal import Decimal

import pytest
from openpyxl import Workbook, load_workbook

from autocarta import onboarding
from autocarta.db.repository import CatalogRepository


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #
def _seed_db(tmp_path, products, variant_code="Puebla", variant_name="Puebla",
             brand_code="MVC"):
    """DB minima: ``products`` = [(menu, section, nombre, [(label, precio)])]."""
    db = tmp_path / "catalog.sqlite"
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand(brand_code, "Mi Viejo Café")
        variant_id = repo.ensure_variant(brand_id, variant_code, variant_name)
        for menu, section, name, prices in products:
            prod, _created = repo.get_or_create_product(
                brand_id, menu, section,
                onboarding._matcher.normalize_name(name), name, None)
            for label, price in prices:
                repo.insert_price(prod["id"], variant_id, label,
                                  current_price=price, final_price=price)
        repo.conn.commit()
    finally:
        repo.close()
    return db


def _write_xlsx(path, sheet, header, rows, title=None):
    wb = Workbook()
    ws = wb.active if title is None else wb.create_sheet(title)
    ws.append(header)
    for row in rows:
        ws.append(list(row))
    wb.save(str(path))
    wb.close()
    return path


def _catalog_norm(name):
    return onboarding._matcher.normalize_name(name)


def _product(name, section=""):
    return {"norm": _catalog_norm(name), "display_name": name,
            "canonical_name": name, "section": section,
            "menu_type": "comidas"}


def _stored(db):
    conn = sqlite3.connect(str(db))
    try:
        return {(r[0], r[1]): (r[2], r[3]) for r in conn.execute(
            "SELECT p.display_name, pp.price_label, pp.current_price, pp.final_price "
            "FROM product_prices pp JOIN products p ON p.id=pp.product_id")}
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# #1 Falsos positivos por prefijo compartido                                  #
# --------------------------------------------------------------------------- #
MATCH_NEGATIVES = [
    ("Omelette de jamon", "Omelette de verduras (2 pzas. de huevo)"),
    ("Panino de arrachera", "Panino de roast beef"),
    ("Sopa de tortilla", "TORTILLA"),
    ("Rib eye", "GUACAMOLE DE RIB EYE"),
    ("Chilaquiles verdes", "Chilaquiles rojos"),
]
MATCH_POSITIVES = [
    ("Chilakiles verdes", "Chilaquiles verdes"),
    ("Arracherra", "Arrachera"),
    ("Omelette frances", "Omelette francés"),
    ("  Huevos  al  gusto. ", "Huevos al gusto"),
    ("Enchiladas suizas", "Enchiladas suizas de pollo"),
]


@pytest.mark.parametrize("excel_name,catalog_name", MATCH_NEGATIVES)
def test_prefijo_compartido_no_empareja_platillos_distintos(excel_name, catalog_name):
    score = onboarding._excel_match_score(excel_name, _product(catalog_name))
    assert score < onboarding._MATCH_THRESHOLD, (excel_name, catalog_name, score)


@pytest.mark.parametrize("excel_name,catalog_name", MATCH_POSITIVES)
def test_typos_y_prefijos_reales_siguen_emparejando(excel_name, catalog_name):
    score = onboarding._excel_match_score(excel_name, _product(catalog_name))
    assert score >= onboarding._MATCH_THRESHOLD, (excel_name, catalog_name, score)


def test_import_no_pisa_el_platillo_vecino_por_prefijo(tmp_path):
    db = _seed_db(tmp_path, [
        ("comidas", "Omelettes", "Omelette de verduras",
         [("default", "152")]),
        ("comidas", "Paninos", "Panino de roast beef",
         [("default", "180")]),
    ])
    xlsx = _write_xlsx(tmp_path / "carta.xlsx", "comidas",
                       ["Platillo", "Precio"],
                       [("Omelette de jamon", 190),
                        ("Panino de arrachera", 210)])

    rep = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVC", "Puebla", "Platillo", "Precio",
        dry_run=True)

    assert rep["ok"] is True, rep
    assert rep["changed"] == [], rep["changed"]
    assert sorted(rep["unmatched_names"]) == [
        "Omelette de jamon", "Panino de arrachera"]
    stored = _stored(db)
    assert stored[("Omelette de verduras", "default")][1] == "152"
    assert stored[("Panino de roast beef", "default")][1] == "180"


# --------------------------------------------------------------------------- #
# #2 El Excel exportado recomienda la columna editable, no "Actual"           #
# --------------------------------------------------------------------------- #
def test_export_roundtrip_recomienda_la_sucursal_y_aplica_cambios(tmp_path):
    db = _seed_db(tmp_path, [
        ("comidas", "Sopas", "Salmón Roll", [("default", "211")]),
    ])
    xlsx = tmp_path / "maestro.xlsx"
    assert onboarding.export_excel_from_catalog(
        str(db), "MVC", str(xlsx))["ok"] is True

    pv = onboarding.preview_excel_columns(str(xlsx), "comidas")
    assert pv["ok"] is True, pv
    assert pv["price_col_label"] == "Puebla", pv
    assert [o["label"] for o in pv["price_col_options"]] == [
        "Actual", "Puebla"], pv["price_col_options"]

    inspection = onboarding.inspect_excel_for_import(
        str(xlsx), str(db), "MVC", "Puebla")
    sheet = inspection["sheets"][0]
    assert sheet["price_col_label"] == "Puebla", sheet

    wb = load_workbook(xlsx)
    try:
        ws = wb["comidas"]
        headers = [c.value for c in ws[1]]
        col = {h: i + 1 for i, h in enumerate(headers)}
        dish_row = None
        for row in range(2, ws.max_row + 1):
            if ws.cell(row=row, column=1).value == "Salmón Roll":
                dish_row = row
                ws.cell(row=row, column=col["Puebla"]).value = 230
        assert dish_row is not None
        assert ws.cell(row=dish_row, column=col["Actual"]).value == 211
    finally:
        wb.save(xlsx)
        wb.close()

    rep = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVC", "Puebla", None, None, dry_run=False)

    assert rep["ok"] is True, rep
    assert [(c["price_label"], c["old_price"], c["new_price"])
            for c in rep["changed"]] == [("default", "211", "230")]
    assert _stored(db)[("Salmón Roll", "default")][1] == "230"


# --------------------------------------------------------------------------- #
# #3 Solo celdas de precio limpias                                            #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("value", [
    "2 x 150", "10% desc", "=150*1.1", "150-200", "145 IND", "",
    "promo 2x1", "1,050 pesos", "150 200",
])
def test_price_value_rechaza_texto_que_no_es_un_precio(value):
    assert onboarding._price_value(value) is None, value


@pytest.mark.parametrize(("value", "expected"), [
    ("$189.00", "189.00"),
    ("$ 1,050", "1050"),
    ("145 MXN", "145"),
    ("  210 ", "210"),
    ("+$79", "79"),
    ("$1,250.50", "1250.50"),
    ("1.250,00", "1250.00"),
    (149.5, "149.5"),
    (Decimal("200"), "200"),
])
def test_price_value_acepta_celdas_limpias(value, expected):
    assert onboarding._price_value(value) == Decimal(expected)


def test_import_ignora_expresion_promocional_y_no_pisa_el_precio(tmp_path):
    db = _seed_db(tmp_path, [
        ("comidas", "Rolls", "Salmón Roll", [("default", "211")]),
    ])
    xlsx = _write_xlsx(tmp_path / "carta.xlsx", "comidas",
                       ["Platillo", "Precio"], [("Salmón Roll", "2 x 150")])

    rep = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVC", "Puebla", "Platillo", "Precio",
        dry_run=False)

    assert rep["ok"] is True, rep
    assert rep["changed"] == []
    assert _stored(db)[("Salmón Roll", "default")][1] == "211"
    assert rep["skipped_details"][0]["reason"] == "precio vacío o no reconocido"


# --------------------------------------------------------------------------- #
# #6 Export multi-precio (default + paquete)                                  #
# --------------------------------------------------------------------------- #
def test_export_conserva_default_y_paquete_roundtrip(tmp_path):
    db = _seed_db(tmp_path, [
        ("comidas", "Rolls", "Salmón Roll",
         [("default", "211"), ("paquete", "250")]),
        ("comidas", "Postres", "Flan", [("default", "80")]),
    ])
    xlsx = tmp_path / "maestro.xlsx"
    assert onboarding.export_excel_from_catalog(
        str(db), "MVC", str(xlsx))["ok"] is True

    wb = load_workbook(xlsx)
    try:
        ws = wb["comidas"]
        headers = [c.value for c in ws[1]]
        assert headers == ["Platillo", "Porción", "Actual", "Puebla", "Paquete"]
        col = {h: i + 1 for i, h in enumerate(headers)}
        rows = {ws.cell(row=r, column=1).value: r
                for r in range(2, ws.max_row + 1)}
        salmon = rows["Salmón Roll"]
        assert ws.cell(row=salmon, column=col["Puebla"]).value == 211
        assert ws.cell(row=salmon, column=col["Paquete"]).value == 250
        flan = rows["Flan"]
        assert ws.cell(row=flan, column=col["Puebla"]).value == 80
        assert ws.cell(row=flan, column=col["Paquete"]).value is None
    finally:
        wb.close()

    pv = onboarding.preview_excel_columns(str(xlsx), "comidas")
    assert pv["package_price_col"] == 4, pv
    assert pv["price_col_label"] == "Puebla", pv

    wb = load_workbook(xlsx)
    try:
        ws = wb["comidas"]
        for row in range(2, ws.max_row + 1):
            if ws.cell(row=row, column=1).value == "Salmón Roll":
                ws.cell(row=row, column=4).value = 230   # Puebla
                ws.cell(row=row, column=5).value = 270   # Paquete
    finally:
        wb.save(xlsx)
        wb.close()

    rep = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVC", "Puebla", None, None, dry_run=False)

    assert rep["ok"] is True, rep
    changed = {(c["price_label"], c["old_price"], c["new_price"])
               for c in rep["changed"]}
    assert changed == {("default", "211", "230"), ("paquete", "250", "270")}, changed
    stored = _stored(db)
    assert stored[("Salmón Roll", "default")] == ("230", "230")
    assert stored[("Salmón Roll", "paquete")] == ("270", "270")
    assert stored[("Flan", "default")] == ("80", "80")


def test_export_sin_etiquetas_extra_mantiene_hoja_limpia(tmp_path):
    db = _seed_db(tmp_path, [
        ("comidas", "Sopas", "Sopa de tortilla", [("default", "120")]),
    ])
    xlsx = tmp_path / "maestro.xlsx"
    assert onboarding.export_excel_from_catalog(
        str(db), "MVC", str(xlsx))["ok"] is True
    wb = load_workbook(xlsx)
    try:
        assert [c.value for c in wb["comidas"][1]] == [
            "Platillo", "Porción", "Actual", "Puebla"]
    finally:
        wb.close()


# --------------------------------------------------------------------------- #
# #8 Columnas IND / PAQ y resolucion de encabezados                           #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(("header", "expected"), [
    ("IND", 1),
    ("PAQ", 2),
    ("S/PQ", 1),
    ("C/PQ", 2),
])
def test_resolve_column_prioriza_encabezado_sobre_letras(header, expected):
    resolved = onboarding._resolve_column(header, ("Platillo", header, "PAQ")
                                         if header in ("IND", "S/PQ")
                                         else ("Platillo", "IND", header))
    assert resolved == expected


@pytest.mark.parametrize(("individual", "package"), [
    ("IND", "PAQ"),
    ("S/PQ", "C/PQ"),
])
def test_preview_detecta_individual_y_paquete(tmp_path, individual, package):
    xlsx = _write_xlsx(tmp_path / "carta.xlsx", "comidas",
                       ["Platillo", individual, package],
                       [("Salmón Roll", 211, 250)])
    pv = onboarding.preview_excel_columns(str(xlsx), "comidas")
    assert pv["ok"] is True, pv
    assert pv["price_col"] == 1, pv
    assert pv["price_col_label"] == individual, pv
    assert pv["package_price_col"] == 2, pv


def test_import_aplica_default_y_paquete_con_ind_paq(tmp_path):
    db = _seed_db(tmp_path, [
        ("comidas", "Rolls", "Salmón Roll",
         [("default", "211"), ("paquete", "250")]),
    ])
    xlsx = _write_xlsx(tmp_path / "carta.xlsx", "comidas",
                       ["Platillo", "IND", "PAQ"],
                       [("Salmón Roll", 230, 270)])

    rep = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVC", "Puebla", None, None, dry_run=True)

    assert rep["ok"] is True, rep
    assert rep["price_col"] == 1, rep
    assert rep["package_price_col"] == 2, rep
    changed = {(c["price_label"], c["new_price"]) for c in rep["changed"]}
    assert changed == {("default", "230"), ("paquete", "270")}, changed


# --------------------------------------------------------------------------- #
# #9 Productos faltantes y filas omitidas                                     #
# --------------------------------------------------------------------------- #
def test_import_reporta_faltantes_y_motivos_de_omision(tmp_path):
    db = _seed_db(tmp_path, [
        ("comidas", "Sopas", "Sopa de tortilla", [("default", "120")]),
        ("comidas", "Sopas", "Sopa de pollo", [("default", "130")]),
        ("comidas", "Postres", "Flan", [("default", "80")]),
    ])
    xlsx = _write_xlsx(tmp_path / "carta.xlsx", "comidas",
                       ["Platillo", "Precio"],
                       [("SOPAS", None),
                        (None, 150),
                        ("Sopa de tortilla", 140)])

    rep = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVC", "Puebla", "Platillo", "Precio",
        dry_run=True)

    assert rep["ok"] is True, rep
    assert {m["catalog_name"] for m in rep["missing_products"]} == {
        "Sopa de pollo", "Flan"}
    missing = {m["catalog_name"]: m for m in rep["missing_products"]}
    assert missing["Flan"]["variant"] == "Puebla"
    assert missing["Flan"]["price"] == "80"
    assert {"product_id", "catalog_name", "variant", "menu_type",
            "section", "price"} <= set(missing["Flan"])

    assert rep["skipped"] == len(rep["skipped_details"])
    reasons = {(d["raw_name"], d["reason"]) for d in rep["skipped_details"]}
    assert ("SOPAS", "precio vacío o no reconocido") in reasons
    assert ("", "sin nombre") in reasons
    for detail in rep["skipped_details"]:
        assert {"row", "raw_name", "raw_price", "reason"} <= set(detail)
        assert isinstance(detail["row"], int) and detail["row"] >= 2

    # Las llaves historicas siguen existiendo.
    for key in ("matched", "changed", "unchanged", "unmatched",
                "unmatched_names", "skipped", "batch_id", "menu_counts"):
        assert key in rep


# --------------------------------------------------------------------------- #
# #10 Aviso de precio imposible (sin bloquear $1,050 legítimos)               #
# --------------------------------------------------------------------------- #
def test_precio_extremo_genera_aviso_pero_no_bloquea(tmp_path):
    db = _seed_db(tmp_path, [
        ("comidas", "Cortes", "Rib eye", [("default", "179")]),
    ])
    xlsx = _write_xlsx(tmp_path / "carta.xlsx", "comidas",
                       ["Platillo", "Precio"], [("Rib eye", 999999)])

    rep = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVC", "Puebla", "Platillo", "Precio",
        dry_run=True)

    assert rep["ok"] is True, rep
    assert rep["changed"][0]["new_price"] == "999999"
    assert rep["suspicious_prices"], rep
    suspicious = rep["suspicious_prices"][0]
    assert suspicious["old_price"] == "179"
    assert suspicious["new_price"] == "999999"
    assert suspicious["reason"] == "es demasiado alto"
    assert any("Revisa el Excel" in w for w in rep["warnings"]), rep["warnings"]


def test_precio_de_mil_cincuenta_no_es_sospechoso(tmp_path):
    db = _seed_db(tmp_path, [
        ("comidas", "Parrilladas", "Parrillada", [("default", "179")]),
    ])
    xlsx = _write_xlsx(tmp_path / "carta.xlsx", "comidas",
                       ["Platillo", "Precio"], [("Parrillada", "$ 1,050")])

    rep = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVC", "Puebla", "Platillo", "Precio",
        dry_run=True)

    assert rep["ok"] is True, rep
    assert rep["changed"][0]["new_price"] == "1050"
    assert rep["suspicious_prices"] == [], rep["suspicious_prices"]
    assert rep["warnings"] == []


# --------------------------------------------------------------------------- #
# #12 La BD nunca guarda rutas absolutas del Excel                             #
# --------------------------------------------------------------------------- #
def test_batch_metadata_guarda_solo_el_nombre_del_archivo(tmp_path):
    db = _seed_db(tmp_path, [
        ("comidas", "Rolls", "Salmón Roll", [("default", "211")]),
    ])
    xlsx = _write_xlsx(tmp_path / "carta.xlsx", "comidas",
                       ["Platillo", "Precio"], [("Salmón Roll", 230)])

    rep = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVC", "Puebla", "Platillo", "Precio",
        dry_run=False)

    assert rep["batch_id"] is not None
    conn = sqlite3.connect(str(db))
    try:
        raw = conn.execute("SELECT metadata_json FROM change_batches WHERE id=?",
                           (rep["batch_id"],)).fetchone()[0]
    finally:
        conn.close()
    metadata = json.loads(raw)
    assert metadata["file"] == "carta.xlsx"
    assert not os.path.isabs(metadata["file"])
    assert os.path.dirname(metadata["file"]) == ""
    assert str(tmp_path) not in raw
