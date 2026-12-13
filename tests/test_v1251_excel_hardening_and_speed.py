"""v1.25.1-B: porciones textuales/sin paréntesis, limpieza genérica y velocidad.

Cubre el veto ``portion_mismatch`` (Café Chico/Grande, media orden vs orden
completa, individual vs familiar, 250 ml vs 500 ml sin paréntesis y columna
``Porción`` genérica), la higiene de layout genérico (TOTAL/SUBTOTAL fuera,
``Descripción`` explícita, SKU secuencial fuera de ``_infer_columns``), la
etiqueta MVC sin encabezado textual y el benchmark 300x200 < 0.5 s.
"""

from __future__ import annotations

import sqlite3
import time

from openpyxl import Workbook

from autocarta.db.schema import init_db
from autocarta.excel.importer import canonical_name
from autocarta.excel_sync import (
    _detect_generic_header_full,
    _extract_portion_from_name,
    _infer_columns,
    _norm_portion_size,
    _parse_generic,
    _parse_sheet_rows_meta,
    _price_plausibility,
    _sheet_provenance,
    diff_excel_vs_catalog,
    inspect_excel_sheets,
)

NOW = "2026-12-13T00:00:00+00:00"


# --------------------------------------------------------------------------- #
# BD / Excel sintéticos                                                       #
# --------------------------------------------------------------------------- #
def _make_db(path, products):
    """products: [(nombre, menu, precio, porcion|None), ...]"""
    conn = sqlite3.connect(str(path))
    init_db(conn)
    brand_id = conn.execute(
        "INSERT INTO brands (code, name, created_at) VALUES ('MVC','Mi Viejo Café',?)",
        (NOW,)).lastrowid
    variant_id = conn.execute(
        "INSERT INTO variants (brand_id, code, name) VALUES (?,'puebla','Puebla')",
        (brand_id,)).lastrowid
    ids = {}
    for name, menu, price, portion in products:
        pid = conn.execute(
            "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
            " display_name, portion, is_active, created_at, updated_at)"
            " VALUES (?,?,'',?,?,?,1,?,?)",
            (brand_id, menu, canonical_name(name), name, portion, NOW, NOW)).lastrowid
        conn.execute(
            "INSERT INTO product_prices (product_id, variant_id, price_label,"
            " current_price, final_price, active_in_variant, updated_at)"
            " VALUES (?,?,'default',?,?,1,?)",
            (pid, variant_id, str(price), str(price), NOW))
        ids[name] = pid
    conn.commit()
    conn.close()
    return brand_id, variant_id, ids


def _write_sheet(path, rows, title="desayunos"):
    wb = Workbook()
    ws = wb.active
    ws.title = title
    for row in rows:
        ws.append(list(row))
    wb.save(path)


def _run_diff(tmp_path, excel_rows, catalog):
    xlsx = tmp_path / "cruce.xlsx"
    db = tmp_path / "catalog.sqlite"
    _write_sheet(xlsx, excel_rows)
    brand_id, variant_id, ids = _make_db(db, catalog)
    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "desayunos", "menu_type": "desayunos"}])
    return result, ids


def _assert_portion_veto(result, product_id):
    assert result["summary"]["matched_count"] == 0
    assert result["summary"]["to_add_count"] == 0
    assert len(result["ambiguous_matches"]) == 1
    amb = result["ambiguous_matches"][0]
    assert amb["reason"] == "portion_mismatch"
    assert amb["candidates"][0]["product_id"] == product_id


HEADER = ["Nombre", "Precio"]


# --------------------------------------------------------------------------- #
# 1. Porciones: equivalencias y extracción sin paréntesis                     #
# --------------------------------------------------------------------------- #
def test_norm_portion_textual_equivalences():
    assert _norm_portion_size("Chico") == "size:chico"
    assert _norm_portion_size("chica") == "size:chico"
    assert _norm_portion_size("ch") == "size:chico"
    assert _norm_portion_size("Mediana") == "size:mediano"
    assert _norm_portion_size("med") == "size:mediano"
    assert _norm_portion_size("gde") == "size:grande"
    assert _norm_portion_size("extra grande") == "size:xl"
    assert _norm_portion_size("XL") == "size:xl"
    assert _norm_portion_size("individual") == "size:individual"
    assert _norm_portion_size("familiar") == "size:familiar"
    assert _norm_portion_size("media orden") == "size:media_orden"
    assert _norm_portion_size("1/2 orden") == "size:media_orden"
    assert _norm_portion_size("½ orden") == "size:media_orden"
    assert _norm_portion_size("orden completa") == "size:orden"
    assert _norm_portion_size("sencilla") == "size:sencillo"
    assert _norm_portion_size("doble") == "size:doble"
    assert _norm_portion_size("triple") == "size:triple"
    assert _norm_portion_size("mini") == "size:mini"
    assert _norm_portion_size("infantil") == "size:mini"
    assert _norm_portion_size("kids") == "size:mini"


def test_norm_portion_numeric_equivalences_kept():
    assert _norm_portion_size("½ L") == "500ml"
    assert _norm_portion_size("500 ml") == "500ml"
    assert _norm_portion_size("1 l") == "1000ml"
    assert _norm_portion_size("250 gr") == "250g"
    assert _norm_portion_size("5 pzas") == "5pz"
    assert _norm_portion_size("2 piezas") == "2pz"
    assert _norm_portion_size("12 oz") == "12oz"
    assert _norm_portion_size("1/2 kg") == "500g"
    assert _norm_portion_size("Tacos al pastor") is None


def test_extract_portion_suffix_without_parentheses():
    assert _extract_portion_from_name("Café (Chico)") == "size:chico"
    assert _extract_portion_from_name("Café (Grande)") == "size:grande"
    assert _extract_portion_from_name("Jugo naranja 250 ml") == "250ml"
    assert _extract_portion_from_name("Jugo naranja 500 ml") == "500ml"
    assert _extract_portion_from_name("Arrachera 250 gr") == "250g"
    assert _extract_portion_from_name("Café grande") == "size:grande"
    assert _extract_portion_from_name("Chalupas 5 pzas") == "5pz"
    assert _extract_portion_from_name("Chilaquiles media orden") == "size:media_orden"


def test_extract_portion_no_false_positives_on_normal_words():
    assert _extract_portion_from_name("Tacos al pastor") is None
    assert _extract_portion_from_name("Sopa") is None
    assert _extract_portion_from_name("Sopa de tortilla") is None
    assert _extract_portion_from_name("Enchiladas verdes") is None
    assert _extract_portion_from_name("Sandwich") is None


# --------------------------------------------------------------------------- #
# 2. Veto portion_mismatch en el cruce completo                               #
# --------------------------------------------------------------------------- #
def test_portion_mismatch_chico_vs_grande_parenthesized(tmp_path):
    result, ids = _run_diff(
        tmp_path,
        [HEADER, ["Café (Chico)", 45]],
        [("Café (Grande)", "desayunos", 50, None)])
    _assert_portion_veto(result, ids["Café (Grande)"])


def test_portion_mismatch_media_orden_vs_orden_completa(tmp_path):
    excel = "Chilaquiles verdes con pollo y crema poblana media orden"
    catalog = "Chilaquiles verdes con pollo y crema poblana orden completa"
    result, ids = _run_diff(
        tmp_path,
        [HEADER, [excel, 120]],
        [(catalog, "desayunos", 150, None)])
    _assert_portion_veto(result, ids[catalog])


def test_portion_mismatch_individual_vs_familiar(tmp_path):
    excel = "Sandwich club de pollo con queso amarillo especial individual"
    catalog = "Sandwich club de pollo con queso amarillo especial familiar"
    result, ids = _run_diff(
        tmp_path,
        [HEADER, [excel, 110]],
        [(catalog, "desayunos", 180, None)])
    _assert_portion_veto(result, ids[catalog])


def test_portion_mismatch_without_parentheses_ml(tmp_path):
    result, ids = _run_diff(
        tmp_path,
        [HEADER, ["Jugo de naranja natural 250 ml", 40]],
        [("Jugo de naranja natural 500 ml", "desayunos", 55, None)])
    _assert_portion_veto(result, ids["Jugo de naranja natural 500 ml"])


def test_same_portion_still_matches(tmp_path):
    result, _ids = _run_diff(
        tmp_path,
        [HEADER, ["Café (Chico)", 48]],
        [("Café (Chico)", "desayunos", 45, None)])
    assert result["summary"]["matched_count"] == 1
    assert result["matched"][0]["price_differs"] is True
    assert result["summary"]["to_add_count"] == 0


def test_generic_portion_column_is_respected(tmp_path):
    rows = [["Producto", "Porción", "Precio"], ["Café", "Chico", 45]]
    result, ids = _run_diff(
        tmp_path, rows, [("Café (Grande)", "desayunos", 50, None)])
    _assert_portion_veto(result, ids["Café (Grande)"])


def test_generic_portion_column_parsed_into_row():
    rows = [("Producto", "Porción", "Precio"), ("Café", "Chico", 45),
            ("Jugo", "500 ml", 55)]
    assert _detect_generic_header_full(rows) == (0, 0, 2, 1)
    products, _excluded = _parse_generic(rows)
    assert [p["portion"] for p in products] == ["Chico", "500 ml"]


# --------------------------------------------------------------------------- #
# 3. Higiene genérica: Descripción, TOTAL y SKU                               #
# --------------------------------------------------------------------------- #
def test_descripcion_header_is_explicit(tmp_path):
    xlsx = tmp_path / "piezas.xlsx"
    _write_sheet(xlsx, [
        ["Piezas", "Descripción", "Costo"],
        [1, "Chilaquiles verdes", 99],
        [2, "Huevos rancheros", 120],
    ], title="Precios")
    sheet = inspect_excel_sheets(str(xlsx))["sheets"][0]
    assert sheet["column_source"] == "explicit"
    assert sheet["needs_confirmation"] is False
    assert sheet["price_col_header"] == "Costo"
    assert sheet["name_col_header"] == "Descripción"
    assert sheet["row_count"] == 2


def test_generic_total_rows_excluded(tmp_path):
    rows = [("Nombre", "Precio"), ("Sopa de tortilla", 85), ("TOTAL", 85),
            ("SUBTOTAL", 85), ("GRAN TOTAL", 170), ("Flan napolitano", 60)]
    products, _excluded = _parse_generic(rows)
    assert [p["display_name"] for p in products] == [
        "Sopa de tortilla", "Flan napolitano"]

    result, _ids = _run_diff(
        tmp_path,
        [HEADER, ["Sopa de tortilla", 85], ["TOTAL", 85],
         ["GRAN TOTAL", 170], ["Flan napolitano", 60]],
        [("Sopa de tortilla", "desayunos", 85, None),
         ("Flan napolitano", "desayunos", 60, None)])
    assert result["summary"]["matched_count"] == 2
    assert result["summary"]["to_add_count"] == 0
    assert all("TOTAL" not in a["excel_name"].upper()
               for a in result["to_add_candidates"])


def test_headerless_sku_sequence_does_not_win_as_price():
    rows = [
        (101, "Chilaquiles verdes con pollo", 99),
        (102, "Huevos rancheros especiales", 120),
        (103, "Sopa de tortilla casera", 85),
        (104, "Enchiladas verdes poblanas", 140),
    ]
    assert _infer_columns(rows) == (1, 2)
    assert _price_plausibility([101, 102, 103, 104]) < \
        _price_plausibility([99, 120, 85, 140])
    products, _excluded = _parse_generic(rows)
    assert [float(p["price"]) for p in products] == [99, 120, 85, 140]


# --------------------------------------------------------------------------- #
# 4. MVC/MVP sin encabezado textual de precio                                  #
# --------------------------------------------------------------------------- #
def test_mvc_without_text_header_gets_label_and_no_confirmation():
    def mvc_row(name, price):
        return ("1", name, price, None, None, None, None, None, None, price)

    rows = [mvc_row("Chilaquiles", 99), mvc_row("Huevos rancheros", 120),
            mvc_row("Sopa de tortilla", 85)]
    fmt, _products, meta = _parse_sheet_rows_meta(rows)
    assert fmt == "mvc"
    assert meta["column_source"] == "mvc"
    assert meta["price_col_header"] == "Precio (MVC)"
    assert meta["needs_confirmation"] is False


def test_mvp_without_text_header_gets_label_and_no_confirmation():
    rows = [(None,) * 12, ("FAMILIA", "PRODUCTO", "", "")]
    meta = _sheet_provenance(rows, "mvp", 0)
    assert meta["column_source"] == "mvp"
    assert meta["price_col_header"] == "Precio (MVP)"
    assert meta["needs_confirmation"] is False


# --------------------------------------------------------------------------- #
# 5. Velocidad #1: cruce completo 300 x 200                                   #
# --------------------------------------------------------------------------- #
_BASES = ["Sopa", "Crema", "Ensalada", "Chilaquiles", "Huevos", "Molletes",
          "Quesadilla", "Tacos", "Torta", "Sandwich", "Jugo", "Licuado",
          "Cafe", "Te", "Agua fresca", "Flan", "Gelatina", "Pastel",
          "Galletas", "Hot cakes"]
_MODS = ["verdes", "rojos", "poblanos", "rancheros", "caseros", "especiales",
         "de pollo", "de res", "con queso", "con jamon", "dulce", "salado",
         "picante", "suave"]
_EXTRAS = ["", "clasico", "natural", "mixto"]


def _combo(idx):
    base = _BASES[idx % len(_BASES)]
    mod = _MODS[(idx // len(_BASES)) % len(_MODS)]
    extra = _EXTRAS[(idx // (len(_BASES) * len(_MODS))) % len(_EXTRAS)]
    return f"{base} {mod} {extra}".strip()


def test_benchmark_300x200_under_half_second(tmp_path):
    xlsx = tmp_path / "grande.xlsx"
    db = tmp_path / "catalog.sqlite"
    _write_sheet(xlsx, [HEADER] + [
        [ _combo(200 + i), 50 + (i % 150)] for i in range(300)])
    _make_db(db, [(_combo(i), "desayunos", 90, None) for i in range(200)])
    brand_id, variant_id = 1, 1

    start = time.perf_counter()
    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": "desayunos", "menu_type": "desayunos"}])
    elapsed = time.perf_counter() - start

    assert result["ok"] is True
    assert result["summary"]["excel_count"] == 300
    assert result["summary"]["catalog_count"] == 200
    assert elapsed < 0.5, f"cruce 300x200 tardo {elapsed:.3f} s"
