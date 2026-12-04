"""Regresiones de auditoría de 32 cartas y 5 Excels.

Cubre: borde izquierdo de la caja del platillo, tope del desfase al ras, DPI
real del JPG de revisión, aviso de maestro a 72 DPI y fan-out de Excel MVP
limitado por la ciudad escrita en el nombre del archivo.
"""

from __future__ import annotations

import os

import numpy as np
import pytest
from PIL import Image
from openpyxl import Workbook

from autocarta import preview_engine as PE
from autocarta.excel import importer as IMP
from autocarta.exporter import standalone_exporter as SE

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WORKSPACE = os.path.dirname(ROOT)
REAL_PUEBLA = os.path.join(
    WORKSPACE, "02_CARTAS", "02_EXCEL_PRECIOS",
    "PRECIOS_2027_MVP_COMIDASdesayunos puebla.xlsx")


# --------------------------------------------------------------------------- #
# Vista previa: borde izquierdo y tope de Al ras                              #
# --------------------------------------------------------------------------- #
def test_dish_layout_skips_rule_glued_to_left_edge():
    """Una regla/foto que cruza el renglón no debe arrastrar la caja a x=0."""
    h, w = 400, 1000
    arr = np.full((h, w, 4), 20, dtype=np.uint8)   # papel claro
    arr[55:57, :, :] = 200                          # marco oscuro de x=0 a x=w
    arr[50:62, 60:240, :] = 200                     # texto oscuro, despegado
    layout = PE._dish_ink_layout(arr, baselines=[60.0], font_px=14.0,
                                 f=1.0, price_left_px=400.0)
    assert layout is not None
    assert 40 <= layout["x0"] <= 60, layout


def test_dish_layout_keeps_real_text_at_left_edge():
    """Si el texto sí nace en x=0, el recorte no debe moverlo."""
    h, w = 400, 1000
    arr = np.full((h, w, 4), 20, dtype=np.uint8)
    arr[50:62, 0:180, :] = 200
    layout = PE._dish_ink_layout(arr, baselines=[60.0], font_px=14.0,
                                 f=1.0, price_left_px=400.0)
    assert layout is not None
    assert layout["x0"] == 0, layout


def test_dish_shift_limit_is_half_line_and_never_a_full_line():
    assert PE._dish_shift_limit(20.0) == pytest.approx(9.0)
    assert PE._dish_shift_limit(40.0) == pytest.approx(12.0)
    assert PE._dish_shift_limit(100.0) == pytest.approx(12.0)


# --------------------------------------------------------------------------- #
# Exportador: DPI del JPG de revisión y aviso de baja resolución              #
# --------------------------------------------------------------------------- #
def _export_single_page(tmp_path, dpi):
    bg = tmp_path / ("fondo_%d.tif" % dpi)
    Image.fromarray(np.full((80, 120, 4), 30, dtype=np.uint8), "CMYK").save(
        bg, format="TIFF", dpi=(dpi, dpi))
    manifest = {"slug": "dpi_test", "pages": [{
        "page": "Pag 1", "background": str(bg), "layers": []}]}
    return SE.export_manifest(manifest, str(tmp_path / ("out_%d" % dpi)),
                              SE.ExportOptions(
                                  export_review_jpg=True,
                                  highlight_changes=False,
                                  export_print_pdf=False,
                                  export_flat_tiff=False,
                                  write_report_json=False))


def test_review_jpg_carries_real_dpi_header(tmp_path):
    report = _export_single_page(tmp_path, 300)
    jpg = next(f for f in report.files if f["type"] == "review_jpg")
    with Image.open(jpg["path"]) as im:
        assert im.info.get("dpi") == pytest.approx((300.0, 300.0), abs=1.0)


def test_low_dpi_source_warns_in_export_report(tmp_path):
    report = _export_single_page(tmp_path, 72)
    assert any("72 DPI" in w and "baja resolución" in w
               for w in report.warnings), report.warnings


# --------------------------------------------------------------------------- #
# Excel MVP: la ciudad del nombre del archivo manda sobre el fan-out          #
# --------------------------------------------------------------------------- #
def _write_mvp(path, sheet_title="Desayunos 2027"):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title
    ws.append(["FAMILIA", "PRODUCTO", "PRECIO S/PQ", "PRECIO C/PQ"])
    ws.append(["DE LA GRANJA", "BARROCOS", 179, 199])
    wb.save(path)


def _variants(products):
    return {p["variant"] for p in products}


def test_puebla_filename_does_not_fan_out_to_zacatlan(tmp_path):
    path = tmp_path / "PRECIOS_2027_MVP_COMIDASdesayunos puebla.xlsx"
    _write_mvp(path)
    products, _skipped, _counts = IMP.parse_workbook(str(path), brand_code="MVP")
    assert products
    assert _variants(products) == {"U.G.", "U.P.", "Inglés"}
    assert not any("zacat" in v.lower() for v in _variants(products))


def test_zacatlan_filename_limits_fan_out_to_zacatlan(tmp_path):
    path = tmp_path / "PRECIOS_2027_MVP_Zacatlán.xlsx"
    _write_mvp(path)
    products, _skipped, _counts = IMP.parse_workbook(str(path), brand_code="MVP")
    assert products
    assert _variants(products) == {"Zacatlán"}


def test_filename_without_city_keeps_full_fan_out(tmp_path):
    path = tmp_path / "PRECIOS_2027_MVP.xlsx"
    _write_mvp(path)
    products, _skipped, _counts = IMP.parse_workbook(str(path), brand_code="MVP")
    assert _variants(products) == set(IMP.BRAND_DEFAULTS["MVP"]["variants"])


@pytest.mark.skipif(not os.path.isfile(REAL_PUEBLA), reason="falta el Excel real")
def test_real_puebla_excel_never_touches_zacatlan():
    products, _skipped, _counts = IMP.parse_workbook(REAL_PUEBLA, brand_code="MVP")
    assert products
    assert _variants(products) <= {"U.G.", "U.P.", "Inglés"}
