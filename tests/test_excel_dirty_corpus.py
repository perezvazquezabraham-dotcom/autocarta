"""Corpus de Exceles sucios contra el importador (``excel/importer.py``).

Cada caso es un error humano real de los Excels de trabajo: formatos de
precio mezclados (europeo/USA, moneda antes o después), gramajes y rangos
que no son precios, fórmulas sin valor cacheado, encabezados repetidos,
filas de total y hojas extra. Lo que no importa debe quedar en ``skipped``
con su motivo, nunca desaparecer en silencio ni leerse como otro precio.
Genera los ``.xlsx`` en ``tmp_path``; no toca datos reales.
"""
from decimal import Decimal

import pytest
from openpyxl import Workbook

from autocarta.excel import importer as IMP


def _xlsx_sheets(path, sheets):
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title)
        for row in rows:
            ws.append(row)
    wb.save(str(path))
    return str(path)


def _by_detail(skipped):
    return {s["detail"]: s for s in skipped if s.get("detail")}


# --------------------------------------------------------------------------- #
# Precios como texto: formatos aceptados y basura rechazada                   #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw, expected", [
    ("$1.250,00", "1250.00"),       # europeo: punto de miles, coma decimal
    ("$250,00", "250.00"),          # europeo sin miles: coma decimal
    ("$99,50", "99.50"),            # europeo sin miles con centavos
    ("250,5", "250.5"),             # coma decimal con 1 dígito
    ("$1,250.00", "1250.00"),       # miles USA clásicos
    ("$1,250", "1250"),             # miles USA sin decimales
    ("$1250", "1250"),
    ("$ 99", "99"),
    ("99.00", "99.00"),
    ("$99.00", "99.00"),
    ("IND $150", "150"),
    ("  $110  ", "110"),
    ("$110.00 MXN", "110.00"),
    ("$110 M.N.", "110"),
    ("$110 MN", "110"),
    ("120 MXN", "120"),
    ("MXN 120", "120"),
    ("MXN $120", "120"),
    ("USD 18", "18"),
    ("USD $18.50", "18.50"),
    ("$9", "9"),                    # extremos reales de carta
    (9, "9"),
    (1050, "1050"),
    (1299, "1299"),
    (110.5, "110.5"),
])
def test_dirty_price_strings_accepted(raw, expected):
    assert IMP._as_price(raw) == Decimal(expected), raw


@pytest.mark.parametrize("raw", [
    "250 g", "355 ml", "5 pzas",    # gramajes/cantidades, no precios
    "2 x 150", "150-200", "10%",    # empaques, rangos y porcentajes
    "-50", "Preguntar", "", "precio", "1.23.1",
    0, -50, 0.5, None, True,
])
def test_dirty_price_strings_rejected(raw):
    assert IMP._as_price(raw) is None, raw


# --------------------------------------------------------------------------- #
# Libro simple de 2 columnas con toda la suciedad junta                        #
# --------------------------------------------------------------------------- #
def test_dirty_simple_workbook(tmp_path):
    path = _xlsx_sheets(tmp_path / "sucio.xlsx", {"Comidas": [
        ["Producto", "Precio"],
        ["  Jamón   Ibérico ", "$1.250,00"],   # europeo + espacios de más
        ["Tacos al pastor", 95],
        ["Enchiladas verdes", "=B3*1.15"],     # fórmula sin valor cacheado
        ["Agua de jamaica (355 ml)", "355 ml"],
        ["Combo familiar", "2 x 150"],
        ["Sopa del día", "150-200"],
        ["Café de olla", "Preguntar"],
        ["Producto", "Precio"],                # encabezado repetido
        ["Total", 999],                        # fila de total
        [None, 50],                            # precio sin nombre
        [None, None],                          # fila vacía
        ["Flan napolitano", "$60.00"],
    ]})
    products, skipped, counts = IMP.parse_workbook(path, "MVC")

    assert [(p["display_name"], p["raw_excel_price"]) for p in products] == [
        ("Jamón Ibérico", Decimal("1250.00")),
        ("Tacos al pastor", Decimal("95")),
        ("Flan napolitano", Decimal("60.00")),
    ], (products, skipped)
    assert counts == {"Comidas": 3}
    jamon = products[0]
    assert jamon["canonical_name"] == "jamon iberico"  # acento y espacios fuera

    by_detail = _by_detail(skipped)
    assert by_detail["Enchiladas verdes"]["reason"] == "formula_sin_valor"
    assert by_detail["Enchiladas verdes"]["row"] == 4
    for name in ("Agua de jamaica (355 ml)", "Combo familiar",
                 "Sopa del día", "Café de olla"):
        assert by_detail[name]["reason"] == "invalid_price", by_detail[name]
    assert by_detail["Total"]["reason"] == "summary"
    assert by_detail["50"]["reason"] == "summary"  # precio sin nombre


def test_dirty_multi_sheet_workbook(tmp_path):
    path = _xlsx_sheets(tmp_path / "sucio_multi.xlsx", {
        "Postres": [["Producto", "Precio"],
                    ["Flan napolitano", "$60.00"],
                    ["Pay de queso", "2 x 90"]],
        "Vinos": [["Producto", "Precio"],
                  ["Tinto de la casa", "180 MXN"],
                  ["Copa de la casa", "¿?"]],
        "Coctelería": [["Producto", "Precio"],
                       ["Mojito", 120],
                       ["Mezcalina", "=B2*1.1"]],
        "Resumen": [["Producto", "Precio"], ["Total", 999]],
    })
    products, skipped, counts = IMP.parse_workbook(path, "MVC")

    assert counts == {"Postres": 1, "Vinos": 1, "Coctelería": 1}, (counts, skipped)
    assert {(p["sheet"], p["display_name"]) for p in products} == {
        ("Postres", "Flan napolitano"), ("Vinos", "Tinto de la casa"),
        ("Coctelería", "Mojito")}
    by_detail = _by_detail(skipped)
    assert by_detail["Pay de queso"]["reason"] == "invalid_price"
    assert by_detail["Copa de la casa"]["reason"] == "invalid_price"
    assert by_detail["Mezcalina"]["reason"] == "formula_sin_valor"
    assert {s["sheet"] for s in skipped if s["reason"] == "unmapped_sheet"} == {"Resumen"}


# --------------------------------------------------------------------------- #
# Layout clásico (columnas de la casa): secciones, precio final y basura      #
# --------------------------------------------------------------------------- #
def _row(portion=None, name=None, current=None, final=None):
    r = [None] * 11
    r[0], r[1], r[2], r[9] = portion, name, current, final
    return r


def test_classic_layout_dirty_rows(tmp_path):
    path = _xlsx_sheets(tmp_path / "clasico_sucio.xlsx", {"Comidas": [
        _row(name="DESAYUNOS"),
        _row(portion="100 g", name="Jamón ibérico", current=210),
        _row(portion="300 g", name="Pasta del día", current="Precio"),
        _row(name="Rib eye", final=450),
        _row(name="TOTAL"),
    ]})
    products, skipped, counts = IMP.parse_workbook(path, "MVC")

    assert [(p["display_name"], p["section"], p["raw_excel_price"]) for p in products] == [
        ("Jamón ibérico", "DESAYUNOS", Decimal("210")),
        ("Rib eye", "DESAYUNOS", Decimal("450")),
    ], (products, skipped)
    assert counts == {"Comidas": 2}
    by_detail = _by_detail(skipped)
    assert by_detail["Pasta del día"]["reason"] == "invalid_price"
    assert by_detail["TOTAL"]["reason"] == "summary"
