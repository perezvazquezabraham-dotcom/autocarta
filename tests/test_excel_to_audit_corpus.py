"""Corpus de integración Excel sucio + multisucursal -> Revisor de carta.

Flujo ejercido (solo ``tmp_path``, nunca datos reales ni producción):

    Excel (.xlsx en tmp_path)
      -> ``autocarta.excel.importer`` (parse_workbook / apply_import)
      -> ``autocarta.excel_sync.inspect_excel_sheets`` (selección por sucursal)
      -> SQLite en tmp_path + ``blueprint_slots`` simulando la carta
      -> ``autocarta.card_audit.audit_catalog_vs_cards``

Casos: aislamiento Puebla/Zacatlán, fórmulas con/sin valor cacheado en el XML
de la hoja, y cruce completo catálogo vs carta (exacto, probable con
typos/acentos/abreviaturas, faltantes, sobrantes, riesgos de precio y
slots ocultos que no deben engañar al Revisor).
"""

from __future__ import annotations

import re
import sqlite3
import zipfile
from decimal import Decimal

import pytest
from openpyxl import Workbook

from autocarta.card_audit import audit_catalog_vs_cards
from autocarta.db.repository import CatalogRepository
from autocarta.excel.importer import apply_import, parse_workbook
from autocarta.excel_sync import inspect_excel_sheets


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #
def _write_simple_xlsx(path, sheets):
    """Excel simple ``PRODUCTO | PRECIO``; ``sheets`` = [(título, filas)]."""
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets:
        ws = wb.create_sheet(title)
        ws.append(["PRODUCTO", "PRECIO"])
        for row in rows:
            ws.append(list(row))
    wb.save(str(path))
    wb.close()
    return path


def _write_mvp_xlsx(path):
    """Excel MVP (FAMILIA | PRODUCTO | PRECIO S/PQ | PRECIO C/PQ)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Especialidades"
    ws.append(["FAMILIA", "PRODUCTO", "PRECIO S/PQ", "PRECIO C/PQ"])
    ws.append(["Desayunos", "Huevos revueltos", 150, 180])
    wb.save(str(path))
    wb.close()
    return path


def _inject_cached_value(xlsx_path, cell_ref, value, tmp_dir):
    """Inyecta ``<v>valor</v>`` limpio en una celda fórmula vía zipfile.

    openpyxl escribe las fórmulas sin valor cacheado como
    ``<c r="B2"><f>100+35</f><v></v></c>``; se reemplaza ese ``<v>` vacío por
    el valor, sin duplicar la etiqueta.
    """
    tmp_zip = tmp_dir / "_con_cache.xlsx"
    with zipfile.ZipFile(xlsx_path) as zin, \
            zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                xml = data.decode("utf-8")
                pattern = (
                    r'(<c r="%s"[^>]*><f[^>]*>.*?</f>)(?:<v>\s*</v>|<v/>)?'
                    % re.escape(cell_ref))
                new_xml, n = re.subn(pattern, r"\1<v>%s</v>" % value, xml, count=1)
                assert n == 1, f"no se encontró la celda fórmula {cell_ref}"
                segment = re.search(
                    r'<c r="%s".*?</c>' % re.escape(cell_ref), new_xml)
                assert segment is not None
                assert segment.group(0).count("<v>") == 1, segment.group(0)
                data = new_xml.encode("utf-8")
            zout.writestr(item, data)
    tmp_zip.replace(xlsx_path)
    return xlsx_path


def _insert_slot(conn, template_id, key, index, dish_text, amount,
                 product_id=None, confidence=0.95, status="confirmed",
                 visible=1):
    conn.execute(
        "INSERT INTO blueprint_slots(template_id,slot_key,page_name,"
        "layer_index,layer_path,layer_name,layer_visible,token_start,"
        "token_end,amount_start,amount_end,original_token,original_amount,"
        "matched_dish_text,product_id,confidence,status,updated_at) "
        "VALUES(?,?,?,?,?,?,?,0,0,0,0,?,?,?,?,?,?,'t')",
        (template_id, key, "Pag 1", index, f"Pag 1 / {index}",
         dish_text.split()[0] if dish_text else "", visible,
         f"${amount}" if amount else "", str(amount),
         dish_text, product_id, confidence, status))


# --------------------------------------------------------------------------- #
# 1. Multisucursal / variantes aisladas                                       #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("filename,expected_variants", [
    # MVP no tiene variante Puebla: su lista de marca se replica en
    # U.G./U.P./Inglés, pero el "puebla" del nombre debe impedir Zacatlán.
    ("precios_puebla.xlsx", {"U.G.", "U.P.", "Inglés"}),
    ("precios_zacatlan.xlsx", {"Zacatlán"}),
])
def test_importer_mvp_nombre_archivo_aisla_sucursal(
        tmp_path, filename, expected_variants):
    """El fan-out MVP respeta la sucursal declarada en el nombre del libro."""
    xlsx = _write_mvp_xlsx(tmp_path / filename)

    products, _skipped, _counts = parse_workbook(str(xlsx), brand_code="MVP")

    assert products, "el Excel MVP de prueba no produjo productos"
    assert {p["variant"] for p in products} == expected_variants
    if "puebla" in filename:
        assert "Zacatlán" not in {p["variant"] for p in products}
    else:
        assert {p["variant"] for p in products} == {"Zacatlán"}


@pytest.mark.parametrize("active_variant,expected_selected", [
    ("Puebla", {"Comidas Puebla"}),
    ("Zacatlán", {"Comidas Zacatlán"}),
])
def test_excel_sync_inspect_selecciona_solo_la_sucursal_activa(
        tmp_path, active_variant, expected_selected):
    """``inspect_excel_sheets`` no preselecciona hojas de otra sucursal."""
    xlsx = _write_simple_xlsx(tmp_path / "lista_puebla.xlsx", [
        ("Comidas Puebla", [("Sopa de tortilla", 120)]),
        ("Comidas Zacatlán", [("Sopa azteca", 130)]),
    ])

    info = inspect_excel_sheets(
        str(xlsx), brand_code="MVC", active_variant=active_variant)

    assert info["ok"] is True, info
    by_sheet = {s["sheet_name"]: s for s in info["sheets"]}
    assert by_sheet["Comidas Zacatlán"]["variant_hint"] == "Zacatlán"
    assert by_sheet["Comidas Puebla"]["file_variant_hint"] == "Puebla"
    # Ambas hojas se leen, pero solo la de la sucursal activa se propone.
    assert {s["row_count"] for s in info["sheets"]} == {1}
    selected = {s["sheet_name"] for s in info["sheets"]
                if s["selected_by_default"]}
    assert selected == expected_selected


def test_apply_import_puebla_actualiza_solo_puebla_y_no_toca_zacatlan(tmp_path):
    """Un libro Puebla sube el precio y retira faltantes SOLO en Puebla."""
    db = tmp_path / "catalogo.sqlite"
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("MVC", "Mi Viejo Café")
        variant_puebla = repo.ensure_variant(brand_id, "Puebla", "Puebla")
        variant_zacatlan = repo.ensure_variant(
            brand_id, "Zacatlán", "Zacatlán")
        sopa, _ = repo.get_or_create_product(
            brand_id, "comidas", "", "sopa de tortilla",
            "Sopa de tortilla", None)
        flan, _ = repo.get_or_create_product(
            brand_id, "comidas", "", "flan napolitano",
            "Flan napolitano", None)
        repo.insert_price(sopa["id"], variant_puebla, "default",
                          current_price="120", final_price="120")
        repo.insert_price(sopa["id"], variant_zacatlan, "default",
                          current_price="999", final_price="999")
        repo.insert_price(flan["id"], variant_puebla, "default",
                          current_price="80", final_price="80")
        repo.insert_price(flan["id"], variant_zacatlan, "default",
                          current_price="777", final_price="777")
        repo.conn.commit()
    finally:
        repo.close()

    # El libro Puebla solo trae la sopa: el flan falta y debe retirarse
    # únicamente de Puebla (alcance variante/menú del plan de importación).
    xlsx = _write_simple_xlsx(tmp_path / "precios_puebla.xlsx", [
        ("Comidas", [("Sopa de tortilla", 135)]),
    ])
    report = apply_import(str(xlsx), str(db), brand="MVC",
                          rounding_rule="none")

    assert report.applied is True
    assert {e["variant"] for e in report.entries} == {"Puebla"}
    assert report.counts()["increased"] == 1
    assert report.counts()["removed"] == 1

    conn = sqlite3.connect(str(db))
    try:
        stored = {(code, name): (final, active) for code, name, final, active
                  in conn.execute(
                      "SELECT v.code, p.display_name, pp.final_price,"
                      " pp.active_in_variant FROM product_prices pp"
                      " JOIN variants v ON v.id=pp.variant_id"
                      " JOIN products p ON p.id=pp.product_id")}
    finally:
        conn.close()
    assert stored[("Puebla", "Sopa de tortilla")] == ("135", 1)
    assert stored[("Puebla", "Flan napolitano")] == ("80", 0)
    assert stored[("Zacatlán", "Sopa de tortilla")] == ("999", 1)
    assert stored[("Zacatlán", "Flan napolitano")] == ("777", 1)


# --------------------------------------------------------------------------- #
# 2. Fórmulas con valor cacheado vs sin valor cacheado                        #
# --------------------------------------------------------------------------- #
def test_formula_cacheada_se_lee_y_sin_cache_queda_omitida(tmp_path):
    """``<v>135</v>`` cacheado vale; la fórmula sin caché no desaparece."""
    xlsx = _write_simple_xlsx(tmp_path / "formulas.xlsx", [
        ("Comidas", [
            ("Platillo cacheado", "=100+35"),
            ("Platillo sin caché", "=100+40"),
        ]),
    ])
    _inject_cached_value(xlsx, "B2", 135, tmp_path)

    products, skipped, _counts = parse_workbook(str(xlsx), brand_code="MVC")

    by_name = {p["display_name"]: p for p in products}
    assert str(by_name["Platillo cacheado"]["raw_excel_price"]) == "135"
    assert by_name["Platillo cacheado"]["raw_excel_price"] == Decimal("135")
    assert "Platillo sin caché" not in by_name

    sin_valor = [s for s in skipped if s["reason"] == "formula_sin_valor"]
    assert [(s["sheet"], s["row"], s["detail"]) for s in sin_valor] == [
        ("Comidas", 3, "Platillo sin caché")]


# --------------------------------------------------------------------------- #
# 3. Cruce completo Excel sucio -> catálogo -> Revisor de carta               #
# --------------------------------------------------------------------------- #
def _build_dirty_corpus(tmp_path):
    """Excel sucio importado a SQLite + slots que simulan la carta real."""
    xlsx = _write_simple_xlsx(tmp_path / "carta_sucia.xlsx", [
        ("Comidas", [
            ("  Sopa   de   tortilla  ", 120),
            ("Pechuga c/ queso", 180),
            ("Jamon con pina", 140),
            ("Enchiladas suizas", 160),
            ("Flan napolitano", 80),
            ("Lasagna", "$250,00"),
            ("Sopa azteca", "MXN $120"),
            ("Crema de elote", 95),
            ("Tarta de limon", 110),
        ]),
    ])
    parsed, _skipped, _counts = parse_workbook(str(xlsx), brand_code="MVC")

    db = tmp_path / "catalogo.sqlite"
    applied = apply_import(str(xlsx), str(db), brand="MVC",
                           rounding_rule="none")

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        brand_id = conn.execute(
            "SELECT id FROM brands WHERE code='MVC'").fetchone()[0]
        variant_id = conn.execute(
            "SELECT id FROM variants WHERE brand_id=? AND code='Puebla'",
            (brand_id,)).fetchone()[0]
        ids = {r["display_name"]: r["id"] for r in conn.execute(
            "SELECT id, display_name FROM products")}
        template_id = conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,"
            "created_at) VALUES(?,?,?,?, 't')",
            (brand_id, variant_id, "comidas", "Comidas Pag 1")).lastrowid

        # Exacto enlazado, con precio de carta correcto.
        _insert_slot(conn, template_id, "exacta", 0, "Sopa de tortilla",
                     "120", product_id=ids["Sopa de tortilla"])
        # Probables sin enlazar: abreviatura, acentos y typo leve.
        _insert_slot(conn, template_id, "pechuga", 1, "Pechuga con queso",
                     "180", confidence=0.0, status="unmatched")
        _insert_slot(conn, template_id, "jamon", 2, "Jamón con piña",
                     "140", confidence=0.0, status="unmatched")
        _insert_slot(conn, template_id, "enchiladas", 3, "Enchildas suizas",
                     "160", confidence=0.0, status="unmatched")
        # Solo en carta.
        _insert_slot(conn, template_id, "extra", 4, "Michelada", "70",
                     confidence=0.0, status="unmatched")
        # Enlazados con riesgo: salto de precio y baja confianza.
        _insert_slot(conn, template_id, "lasagna", 5, "Lasagna", "400",
                     product_id=ids["Lasagna"])
        _insert_slot(conn, template_id, "azteca", 6, "Sopa azteca", "120",
                     product_id=ids["Sopa azteca"], confidence=0.30,
                     status="auto_matched")
        # Ocultos: enlazado a un faltante, fantasma y texto casi igual a
        # un platillo del Excel. Ninguno debe contar como presente.
        _insert_slot(conn, template_id, "oculto_crema", 7, "Crema de elote",
                     "999", product_id=ids["Crema de elote"],
                     confidence=0.10, status="unmatched", visible=0)
        _insert_slot(conn, template_id, "oculto_fantasma", 8,
                     "Platillo fantasma oculto", "55", confidence=0.0,
                     status="unmatched", visible=0)
        _insert_slot(conn, template_id, "oculta_tarta", 9, "Tarta de limón",
                     "110", confidence=0.0, status="unmatched", visible=0)
        conn.commit()
    finally:
        conn.close()

    audit = audit_catalog_vs_cards(str(db), brand_id, variant_id)
    return {"parsed": parsed, "applied": applied, "audit": audit,
            "ids": ids, "brand_id": brand_id, "variant_id": variant_id}


def test_excel_sucio_importado_vs_revisor_carta(tmp_path):
    corpus = _build_dirty_corpus(tmp_path)
    audit = corpus["audit"]

    # --- El importador limpió el Excel sucio tal como existe hoy ---
    by_name = {p["display_name"]: p for p in corpus["parsed"]}
    assert by_name["Sopa de tortilla"]["raw_excel_price"] == Decimal("120")
    assert by_name["Pechuga c/ queso"]["canonical_name"] == "pechuga c/ queso"
    assert by_name["Lasagna"]["raw_excel_price"] == Decimal("250.00")
    assert by_name["Sopa azteca"]["raw_excel_price"] == Decimal("120")
    assert corpus["applied"].applied is True
    assert corpus["applied"].counts()["added"] == 9

    # --- Conteos del Revisor ---
    assert audit["ok"] is True
    assert audit["counts"] == {
        "missing_in_cards": 3,
        "probable_matches": 3,
        "extra_in_cards": 1,
        "price_risks": 2,
        "text_issues": 0,
        "auto_fixable_text": 0,
    }

    missing = {m["name"]: m for m in audit["missing_in_cards"]}
    # Exacto enlazado: no es faltante ni probable.
    assert "Sopa de tortilla" not in missing
    # Probables: abreviatura c/ -> con, acentos faltantes y typo leve.
    pechuga = missing["Pechuga c/ queso"]
    assert pechuga["status"] == "probable_match"
    assert pechuga["suggested_text"] == "Pechuga con queso"
    assert pechuga["score"] >= 0.80
    jamon = missing["Jamon con pina"]
    assert jamon["status"] == "probable_match"
    assert jamon["suggested_text"] == "Jamón con piña"
    assert jamon["score"] >= 0.80
    enchiladas = missing["Enchiladas suizas"]
    assert enchiladas["status"] == "probable_match"
    assert enchiladas["suggested_text"] == "Enchildas suizas"
    assert enchiladas["score"] >= 0.80
    # Faltantes reales en la carta.
    for name in ("Flan napolitano", "Crema de elote", "Tarta de limon"):
        assert missing[name]["status"] == "missing", name
        assert missing[name]["score"] == 0.0

    # --- Sobrantes en carta ---
    extra_by_text = {e["raw_text"]: e for e in audit["extra_in_cards"]}
    michelada = extra_by_text["Michelada"]
    assert michelada["status"] == "only_in_card"
    assert michelada["card_price"] == 70.0
    assert michelada["suggested_product_id"] is None
    assert {e["suggested_product"] for e in audit["extra_in_cards"]
            if e["status"] == "probable_match"} == {
        "Pechuga c/ queso", "Jamon con pina", "Enchiladas suizas"}

    # --- Riesgos de precio: salto brusco y baja confianza ---
    risks = {r["product_name"]: r for r in audit["price_risks"]}
    assert set(risks) == {"Lasagna", "Sopa azteca"}
    salto = risks["Lasagna"]
    assert salto["product_id"] == corpus["ids"]["Lasagna"]
    assert salto["card_price"] == 400.0
    assert salto["catalog_price"] == 250.0
    assert "diferencia" in salto["reason"]
    baja = risks["Sopa azteca"]
    assert baja["product_id"] == corpus["ids"]["Sopa azteca"]
    assert baja["confidence"] == 0.3
    assert "confianza" in baja["reason"]


def test_slots_ocultos_nunca_enganan_al_revisor(tmp_path):
    """``layer_visible=0`` no cuenta como presente, probable ni riesgo."""
    corpus = _build_dirty_corpus(tmp_path)
    audit = corpus["audit"]

    missing = {m["name"]: m for m in audit["missing_in_cards"]}
    # El slot oculto enlazado a Crema de elote no la da por presente.
    assert missing["Crema de elote"]["status"] == "missing"
    # El texto oculto casi igual no crea una coincidencia probable.
    assert missing["Tarta de limon"]["status"] == "missing"

    extra_texts = {e["raw_text"] for e in audit["extra_in_cards"]}
    assert "Platillo fantasma oculto" not in extra_texts
    assert "Tarta de limón" not in extra_texts
    assert "Crema de elote" not in extra_texts

    # Ni el precio ni la confianza del slot oculto generan riesgo.
    assert {r["product_name"] for r in audit["price_risks"]} == {
        "Lasagna", "Sopa azteca"}
    assert audit["counts"]["missing_in_cards"] == 3
    assert audit["counts"]["extra_in_cards"] == 1
    assert audit["counts"]["price_risks"] == 2
