"""Trampas de menus que no se ven (v1.13.12).

1. Un JPG de revisión con fuente de respaldo (Arial) NO puede contaminar el PDF
   de imprenta: el export estricto inmediato debe fallar con FileNotFoundError.
2. Un Excel simple de 2 columnas (Producto | Precio) importa todos los platillos.
3. Una fórmula sin valor cacheado se reporta como ``formula_sin_valor`` en vez
   de desaparecer en silencio.
"""
from __future__ import annotations

from decimal import Decimal

import numpy as np
import pytest
from openpyxl import Workbook
from PIL import Image

from autocarta.blueprint.tokens import extract_price_tokens
from autocarta.excel import importer as IMP
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE

MISSING_FONT = "LemonMilk"  # no instalada: fuerza el respaldo Arial


# --------------------------------------------------------------------------- #
# 1. Fuga de Arial del JPG de revisión al PDF de imprenta
# --------------------------------------------------------------------------- #
def _cmyk_bg(path):
    arr = np.zeros((360, 480, 4), np.uint8)
    arr[..., 0] = 12
    arr[..., 3] = 40
    icc = IP.load_icc_bytes("Coated FOGRA39")[0]
    Image.fromarray(arr, "CMYK").save(str(path), dpi=(300, 300), icc_profile=icc)
    return str(path)


def _manifest(bg):
    return {"slug": "audit", "pages": [{
        "page": "Pag 1", "background": bg, "dpi": 300.0,
        "layers": [{
            "id": "t1", "index": 1,
            "bbox": {"top": 60, "left": 60, "bottom": 130, "right": 300},
            "transform": [1, 0, 0, 1, 60, 60],
            "match_text": "$197\r",
            "new_text": "$205\r",
            "replacements": [{"start": 1, "end": 4, "old": "197", "new": "205",
                              "prefix": "$", "suffix": "", "slot_key": "k1"}],
            "style_runs": [{"index": 0, "start": 0, "end": 5,
                            "font_name": MISSING_FONT, "font_size": 48,
                            "tracking": 0, "leading": 57.6, "auto_leading": True,
                            "fill_color": {"Values": [1.0, 0.8, 0.8, 0.7, 0.6],
                                           "space": "CMYK"}}],
            "paragraph_runs": [{"index": 0, "start": 0, "end": 5,
                                "justification": "left", "justification_code": 0}],
            "shape_type": 0, "effects": None,
        }],
    }]}


@pytest.mark.parametrize("strict_allow", [False, True])
def test_review_jpg_fallback_never_leaks_arial_into_print_pdf(tmp_path, strict_allow):
    bg = _cmyk_bg(tmp_path / "bg.tif")
    manifest = _manifest(bg)

    review = SE.export_manifest(
        manifest, str(tmp_path / "review"),
        SE.ExportOptions(export_review_jpg=True, highlight_changes=False,
                         export_print_pdf=False, export_flat_tiff=False,
                         allow_font_fallback=True, write_report_json=False))
    assert review.ok is True
    assert any(MISSING_FONT in w for w in review.warnings), review.warnings

    out = tmp_path / ("strict_%s" % strict_allow)
    with pytest.raises(FileNotFoundError):
        SE.export_manifest(
            manifest, str(out),
            SE.ExportOptions(export_review_jpg=False, highlight_changes=False,
                             export_print_pdf=True, export_flat_tiff=False,
                             allow_font_fallback=strict_allow,
                             write_report_json=False))
    pdfs = [p for p in out.iterdir() if p.suffix.lower() == ".pdf"] if out.is_dir() else []
    assert pdfs == [], "salio un PDF de imprenta con fuente de respaldo: %s" % pdfs


# --------------------------------------------------------------------------- #
# 2/3. Excel simple de 2 columnas y fórmulas sin valor cacheado
# --------------------------------------------------------------------------- #
def _xlsx(path, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = "Comidas"
    for row in rows:
        ws.append(row)
    wb.save(str(path))
    return str(path)


def test_simple_two_column_excel_imports_every_product(tmp_path):
    path = _xlsx(tmp_path / "simple.xlsx", [
        ["Producto", "Precio"],
        ["Tacos al pastor", 95],
        ["Enchiladas verdes", 110.5],
    ])
    products, skipped, counts = IMP.parse_workbook(path, "MVC")

    assert counts["Comidas"] == 2, (counts, skipped)
    assert [(p["display_name"], p["raw_excel_price"]) for p in products] == [
        ("Tacos al pastor", Decimal("95")),
        ("Enchiladas verdes", Decimal("110.5")),
    ]
    assert all(p["variant"] == "Puebla" and p["menu_type"] == "comidas"
               for p in products)


def test_simple_two_column_excel_without_header(tmp_path):
    path = _xlsx(tmp_path / "sin_encabezado.xlsx", [
        ["Tacos al pastor", 95],
        ["Enchiladas verdes", 110.5],
    ])
    products, _skipped, counts = IMP.parse_workbook(path, "MVC")
    assert counts["Comidas"] == 2
    assert [p["raw_excel_price"] for p in products] == [Decimal("95"), Decimal("110.5")]


# --------------------------------------------------------------------------- #
# 4/5. Hojas de menús con nombres nuevos y precios europeos / con moneda
# --------------------------------------------------------------------------- #
def _xlsx_sheets(path, sheets):
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title=title)
        for row in rows:
            ws.append(row)
    wb.save(str(path))
    return str(path)


def test_unseen_restaurant_sheet_names_are_mapped(tmp_path):
    path = _xlsx_sheets(tmp_path / "menus.xlsx", {
        "Postres": [["Producto", "Precio"], ["Flan napolitano", 60]],
        "Vinos": [["Producto", "Precio"], ["Tinto de la casa", 180]],
        "Coctelería": [["Producto", "Precio"], ["Mojito", 120]],
        "Cenas": [["Producto", "Precio"], ["Filete al carbón", 250]],
        "Infantil": [["Producto", "Precio"], ["Nuggets de pollo", 90]],
    })
    products, skipped, counts = IMP.parse_workbook(path, "MVC")

    assert counts == {"Postres": 1, "Vinos": 1, "Coctelería": 1,
                      "Cenas": 1, "Infantil": 1}, (counts, skipped)
    menu = {p["sheet"]: p["menu_type"] for p in products}
    assert menu["Vinos"] == "bebidas" and menu["Coctelería"] == "bebidas"
    for sheet in ("Postres", "Cenas", "Infantil"):
        assert menu[sheet] == "comidas", menu
    assert not [s for s in skipped if s["reason"] == "unmapped_sheet"], skipped


@pytest.mark.parametrize("sheet_name", ["Precios 2026", "Hoja1", "Sheet1"])
def test_single_unnamed_sheet_defaults_to_comidas(tmp_path, sheet_name):
    path = _xlsx_sheets(tmp_path / "precios.xlsx", {
        sheet_name: [["Producto", "Precio"], ["Tacos al pastor", 95]],
    })
    products, skipped, counts = IMP.parse_workbook(path, "MVC")

    assert counts == {sheet_name: 1}, (counts, skipped)
    assert products[0]["menu_type"] == "comidas"
    assert products[0]["variant"] == "Puebla"


def test_multi_sheet_resumen_and_notas_stay_unmapped(tmp_path):
    path = _xlsx_sheets(tmp_path / "con_resumen.xlsx", {
        "Resumen": [["Producto", "Precio"], ["Total", 999]],
        "Notas": [["Producto", "Precio"], ["Ojo", 1]],
        "Comidas": [["Producto", "Precio"], ["Tacos", 95]],
    })
    products, skipped, counts = IMP.parse_workbook(path, "MVC")

    assert counts == {"Comidas": 1}, (counts, skipped)
    assert [p["display_name"] for p in products] == ["Tacos"]
    unmapped = {s["sheet"] for s in skipped if s["reason"] == "unmapped_sheet"}
    assert unmapped == {"Resumen", "Notas"}


def test_european_thousands_price_is_not_read_100x_low():
    toks = extract_price_tokens("$1.250,00")
    assert len(toks) == 1, toks
    assert toks[0]["amount_str"] == "1250.00", toks[0]


def test_currency_labeled_prices_detected_units_and_negative_ignored():
    assert [t["amount_str"] for t in extract_price_tokens("USD 18")] == ["18"]
    assert [t["amount_str"] for t in extract_price_tokens("MXN 120")] == ["120"]
    assert [t["amount_str"] for t in extract_price_tokens("120 MXN")] == ["120"]
    assert [t["amount_str"] for t in extract_price_tokens("18 USD")] == ["18"]
    assert extract_price_tokens("355 ml", pure_column=True) == []
    assert extract_price_tokens("-50", pure_column=True) == []


def test_uncached_formula_surfaces_formula_sin_valor(tmp_path):
    path = _xlsx(tmp_path / "formula.xlsx", [
        ["Producto", "Precio"],
        ["Tacos al pastor", 95],
        ["Enchiladas verdes", "=B2*1.15"],
    ])
    products, skipped, counts = IMP.parse_workbook(path, "MVC")

    assert [p["display_name"] for p in products] == ["Tacos al pastor"]
    assert counts["Comidas"] == 1
    reasons = {s["reason"]: s for s in skipped}
    assert "formula_sin_valor" in reasons, skipped
    assert reasons["formula_sin_valor"]["detail"] == "Enchiladas verdes"
    assert reasons["formula_sin_valor"]["row"] == 3
