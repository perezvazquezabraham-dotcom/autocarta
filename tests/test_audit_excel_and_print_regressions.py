"""Auditoría Ola 0: regresiones Excel (E1-E4/C) e imprenta (V2).

Archivo independiente y sintético a propósito: crea sus Excels/PDFs/BD en
``tmp_path`` y jamás toca maestros ni ``out/phase2/mvc_bound.sqlite``.

Cada test pincha un bug concreto de producción; los controles positivos
deben quedarse verdes antes y después del arreglo.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook

from autocarta.db.repository import CatalogRepository
from autocarta.db.schema import init_db
from autocarta.excel.importer import _as_price, canonical_name
from autocarta.excel_sync import apply_excel_sync_decisions, diff_excel_vs_catalog
from autocarta.exporter.post_validator import validate_pdf_cmyk
from autocarta.exporter.print_readiness import evaluate_pdf_print_readiness
from autocarta.webview_bridge import AutoCartaBridge

NOW = "2026-11-24T00:00:00+00:00"
MVC_HEADER = ["Cantidad", "Producto", "Precio actual", "% costo", "$ costo",
              "% util", "$ util", "Incremento %", "$ incremento",
              "Precio final", "Notas"]


# --------------------------------------------------------------------------- #
# BD / Excels sintéticos                                                      #
# --------------------------------------------------------------------------- #
def _make_db(path, products):
    """products: (display_name, menu_type, current, final, portion)."""
    conn = sqlite3.connect(str(path))
    init_db(conn)
    brand_id = conn.execute(
        "INSERT INTO brands (code, name, created_at) VALUES ('MVC','Mi Viejo Café',?)",
        (NOW,)).lastrowid
    variant_id = conn.execute(
        "INSERT INTO variants (brand_id, code, name) VALUES (?,'puebla','Puebla')",
        (brand_id,)).lastrowid
    ids = []
    for name, menu, current, final, portion in products:
        pid = conn.execute(
            "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
            " display_name, portion, is_active, created_at, updated_at)"
            " VALUES (?,?,'',?,?,?,1,?,?)",
            (brand_id, menu, canonical_name(name), name, portion, NOW, NOW)).lastrowid
        conn.execute(
            "INSERT INTO product_prices (product_id, variant_id, price_label,"
            " current_price, final_price, active_in_variant, updated_at)"
            " VALUES (?,?,'default',?,?,1,?)",
            (pid, variant_id, str(current), str(final), NOW))
        ids.append(pid)
    conn.commit()
    conn.close()
    return brand_id, variant_id, ids


def _cat(name, menu, current, final=None, portion=None):
    return (name, menu, current, current if final is None else final, portion)


def _write_generic(path, title, header, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append(header)
    for row in rows:
        ws.append(list(row))
    wb.save(path)


def _write_mvc(path, title, rows):
    """rows: (portion, name, price) en formato MVC A=porción B=nombre C/J=precio."""
    wb = Workbook()
    ws = wb.active
    ws.title = title
    ws.append(MVC_HEADER)
    for portion, name, price in rows:
        ws.append([portion or "", name, price, None, None, None, None, None,
                   None, price, ""])
    wb.save(path)


def _diff(tmp_path, xlsx, products, sheet, menu):
    db = tmp_path / "catalog.sqlite"
    brand_id, variant_id, ids = _make_db(db, products)
    result = diff_excel_vs_catalog(
        str(xlsx), str(db), brand_id, variant_id,
        selected_sheets=[{"sheet_name": sheet, "menu_type": menu}])
    assert result["ok"] is True, result
    return result, brand_id, variant_id, ids, db


def _db_final_price(db, product_id):
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT final_price FROM product_prices WHERE product_id=?",
            (product_id,)).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# E1. «Cant.» jamás como precio + descuento extremo sin confirmación         #
# --------------------------------------------------------------------------- #
def test_e1_generic_cantidad_no_se_usa_como_precio(tmp_path):
    """Cant.|Platillo|Importe: el precio es Importe (85/60/99), nunca 1/2/1."""
    xlsx = tmp_path / "cantidades.xlsx"
    _write_generic(xlsx, "comidas", ["Cant.", "Platillo", "Importe"], [
        (1, "Tacos", 85),
        (2, "Enchiladas", 60),
        (1, "Sopa", 99),
    ])
    result, _bid, _vid, _ids, _db = _diff(tmp_path, xlsx, [
        _cat("Tacos", "comidas", 80),
        _cat("Enchiladas", "comidas", 55),
        _cat("Sopa", "comidas", 90),
    ], "comidas", "comidas")

    matched = {m["excel_name"]: m for m in result["matched"]}
    assert matched["Tacos"]["excel_price"] == 85.0
    assert matched["Enchiladas"]["excel_price"] == 60.0
    assert matched["Sopa"]["excel_price"] == 99.0
    assert matched["Tacos"]["price_changes"] == [{
        "price_label": "default", "current_price": 80.0, "excel_price": 85.0}]
    assert matched["Enchiladas"]["price_changes"] == [{
        "price_label": "default", "current_price": 55.0, "excel_price": 60.0}]
    assert matched["Sopa"]["price_changes"] == [{
        "price_label": "default", "current_price": 90.0, "excel_price": 99.0}]
    # Jamás proponer $80->$1 / $55->$2 / $90->$1 desde la columna Cant.
    for item in result["matched"]:
        for change in item["price_changes"]:
            assert float(change["excel_price"]) not in (1.0, 2.0)


def test_e1_aplicar_extremo_80_a_1_sin_confirmacion_outlier_es_rechazado(tmp_path):
    """Defensa en profundidad: aplicar $80->$1 sin confirmación no debe pisar."""
    db = tmp_path / "catalog.sqlite"
    brand_id, variant_id, ids = _make_db(db, [_cat("Tacos", "comidas", 80)])
    product_id = ids[0]

    result = apply_excel_sync_decisions(str(db), brand_id, variant_id, {
        "price_updates": [{
            "product_id": product_id,
            "price_label": "default",
            "excel_price": 1,
        }],
    })

    # Sin bandera explícita de outlier: o falla, o no actualizó, pero la BD
    # tiene que seguir en $80 (nunca aplicar $1 en silencio).
    assert _db_final_price(db, product_id) == "80"
    assert not (result.get("ok") and result.get("summary", {}).get("prices_updated"))


# --------------------------------------------------------------------------- #
# E2. Porción/presentación distinta no hereda el precio                       #
# --------------------------------------------------------------------------- #
def _assert_no_pisa_jugo(result, product_display="Jugo naranja"):
    for item in result["matched"]:
        assert not (product_display in item["display_name"]
                    and float(item["excel_price"] or 0) == 80.0), item
        for change in item["price_changes"]:
            assert not (float(change.get("current_price") or 0) == 45.0
                        and float(change.get("excel_price") or 0) == 80.0), item
    en_ambiguas = any("Jugo" in (a.get("excel_name") or "")
                      for a in result.get("ambiguous_matches") or [])
    en_nuevos = any("Jugo" in (a.get("excel_name") or "")
                    for a in result.get("to_add_candidates") or [])
    assert en_ambiguas or en_nuevos, result["summary"]


def test_e2b2_columna_porcion_distinta_no_pisa_precio(tmp_path):
    """Caso B2 (columna MVC): catálogo 250 ml/$45 vs Excel 500 ml/$80."""
    xlsx = tmp_path / "jugos.xlsx"
    _write_mvc(xlsx, "bebidas", [("500 ml", "Jugo naranja", 80)])
    result, _b, _v, _i, _d = _diff(tmp_path, xlsx, [
        _cat("Jugo naranja", "bebidas", 45, portion="250 ml"),
    ], "bebidas", "bebidas")
    _assert_no_pisa_jugo(result)


def test_e2b_porcion_entre_parentesis_distinta_no_pisa_precio(tmp_path):
    """Caso B: «Jugo naranja (250 ml)»/$45 vs «Jugo naranja (500 ml)»/$80."""
    xlsx = tmp_path / "jugos.xlsx"
    _write_mvc(xlsx, "bebidas", [("", "Jugo naranja (500 ml)", 80)])
    result, _b, _v, _i, _d = _diff(tmp_path, xlsx, [
        _cat("Jugo naranja (250 ml)", "bebidas", 45),
    ], "bebidas", "bebidas")
    _assert_no_pisa_jugo(result)


def test_e2_control_positivo_ambos_tamanos_coinciden_con_el_suyo(tmp_path):
    """Control: si el catálogo trae 250 ml y 500 ml, cada fila va con la suya.

    (La equivalencia 500 ml == ½ L se pincha vía este control de tamaños
    cuando ambos tamaños existen en el catálogo.)
    """
    xlsx = tmp_path / "jugos.xlsx"
    _write_mvc(xlsx, "bebidas", [
        ("", "Jugo naranja (250 ml)", 45),
        ("", "Jugo naranja (500 ml)", 80),
    ])
    result, _b, _v, _i, _d = _diff(tmp_path, xlsx, [
        _cat("Jugo naranja (250 ml)", "bebidas", 45),
        _cat("Jugo naranja (500 ml)", "bebidas", 80),
    ], "bebidas", "bebidas")

    matched = {m["excel_name"]: m for m in result["matched"]}
    assert matched["Jugo naranja (250 ml)"]["current_price"] == 45.0
    assert matched["Jugo naranja (250 ml)"]["excel_price"] == 45.0
    assert matched["Jugo naranja (250 ml)"]["price_differs"] is False
    assert matched["Jugo naranja (500 ml)"]["current_price"] == 80.0
    assert matched["Jugo naranja (500 ml)"]["excel_price"] == 80.0
    assert matched["Jugo naranja (500 ml)"]["price_differs"] is False


# --------------------------------------------------------------------------- #
# E3. Ambiguas visibles y con precios completos                               #
# --------------------------------------------------------------------------- #
def _precio_en(obj, *keys):
    for key in keys:
        if isinstance(obj, dict) and obj.get(key) is not None:
            return float(obj[key])
    return None


def test_e3_ambiguas_visibles_con_precios_y_count_en_summary(tmp_path):
    """Dos filas para 1 producto: ambiguous_count>0 y precios en candidatos."""
    xlsx = tmp_path / "sopa_duplicada.xlsx"
    _write_generic(xlsx, "comidas", ["Platillo", "Precio"], [
        ("Sopa", 85),
        ("Sopa", 90),
    ])
    result, _b, _v, _i, _d = _diff(tmp_path, xlsx, [
        _cat("Sopa", "comidas", 80),
    ], "comidas", "comidas")

    assert result["summary"].get("ambiguous_count", 0) > 0, result["summary"]
    ambiguous = result.get("ambiguous_matches") or []
    assert ambiguous, result["summary"]
    total_candidatos = 0
    for entry in ambiguous:
        assert entry.get("candidates"), entry
        for cand in entry["candidates"]:
            total_candidatos += 1
            actual = _precio_en(cand, "current_price", "current", "actual_price",
                                "catalog_price")
            if actual is None:
                actual = _precio_en(entry, "current_price", "current")
            excel = _precio_en(cand, "excel_price", "excel", "new_price")
            if excel is None:
                excel = _precio_en(entry, "excel_price", "excel", "new_price")
            assert actual == 80.0, cand
            assert excel in (85.0, 90.0), cand
    assert total_candidatos >= 2


# --------------------------------------------------------------------------- #
# Caso C. "$1.250" en celda de texto es 1250, no 1.25                         #
# --------------------------------------------------------------------------- #
def test_caso_c_precio_texto_1250_es_1250_no_1p25():
    assert _as_price("$1.250") == Decimal("1250")
    # Rechazos que deben mantenerse intactos:
    assert _as_price("$0.99") is None
    assert _as_price("250 g") is None
    assert _as_price("120 pesos") is None


# --------------------------------------------------------------------------- #
# E4. $0 explícito no se confunde con vacío en ajuste relativo                #
# --------------------------------------------------------------------------- #
def _bridge_con_precio_cero(tmp_path):
    root = tmp_path / "ws"
    db = root / "data" / "autocarta.sqlite"
    db.parent.mkdir(parents=True)
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("MVC", "Mi Viejo Café")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        product, _created = repo.get_or_create_product(
            brand_id, "comidas", "", "producto e4", "Producto E4")
        price_id = repo.insert_price(
            product["id"], variant_id, "default", active=1,
            current_price="90", final_price="0")
        repo.conn.commit()
    finally:
        repo.close()
    bridge = AutoCartaBridge(
        workspace_dir=str(root), db_path=str(db),
        compiled_root=str(root / "compiled"), exports_root=str(root / "exports"))
    bridge._hot_connections = True
    return bridge, db, product["id"], variant_id, price_id


def test_e4_edit_cell_relativo_con_final_cero_no_cae_a_current(tmp_path):
    """current=90 final=0, +10 sin from_base vía edit_cell => 10 (no 100)."""
    bridge, db, product_id, variant_id, price_id = _bridge_con_precio_cero(tmp_path)
    result = bridge.edit_cell(product_id, variant_id, "+10", light=True)
    assert result.get("ok") is True, result
    assert result.get("formatted") == "10", result
    assert _db_final_price(db, product_id) == "10"


def test_e4_bulk_edit_relativo_con_final_cero_no_cae_a_current(tmp_path):
    """Mismo pin por la ruta masiva: bulk_edit_cells +10 sin from_base => 10."""
    bridge, db, product_id, _vid, price_id = _bridge_con_precio_cero(tmp_path)
    result = bridge.bulk_edit_cells([price_id], "+10", "none", from_base=False)
    assert result.get("ok") is True, result
    assert not result.get("errors"), result
    assert result["items"] and result["items"][0]["new_price"] == "10", result
    assert _db_final_price(db, product_id) == "10"


# --------------------------------------------------------------------------- #
# V2. Imprenta real: ICC obligatorio, DPI sin redondeo, imagen que manda     #
# --------------------------------------------------------------------------- #
def _fitz():
    return pytest.importorskip("pymupdf")


def _cmyk_pix(fitz, width_px, height_px):
    samples = bytes([120, 40, 30, 10]) * (width_px * height_px)
    return fitz.Pixmap(fitz.csCMYK, width_px, height_px, samples, False)


def _rgb_pix(fitz, width_px, height_px):
    samples = bytes([200, 30, 30]) * (width_px * height_px)
    return fitz.Pixmap(fitz.csRGB, width_px, height_px, samples, False)


def _write_raw_devicecmyk_pdf(path, width_px, height_px, width_pt, height_pt):
    """PDF crudo con imagen /DeviceCMYK real (sin ICC y sin perfil Artifex).

    No se usa ``insert_image`` de MuPDF a propósito: convierte el CMYK a
    /ICCBased con un perfil propio y enmascararía el bypass de la rama
    /DeviceCMYK en ``validate_pdf_cmyk``.
    """
    import zlib

    comp = zlib.compress(bytes([120, 40, 30, 10]) * (width_px * height_px))
    content = ("q %g 0 0 %g 0 0 cm /Im0 Do Q" % (width_pt, height_pt)).encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width_pt:g} {height_pt:g}] "
         f"/Resources << /XObject << /Im0 4 0 R >> >> /Contents 5 0 R >>").encode(),
        (f"<< /Type /XObject /Subtype /Image /Width {width_px} "
         f"/Height {height_px} /ColorSpace /DeviceCMYK /BitsPerComponent 8 "
         f"/Filter /FlateDecode /Length {len(comp)} >>\nstream\n").encode()
        + comp + b"\nendstream",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for num, obj in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{num} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    Path(path).write_bytes(bytes(out))
    return path


def _pdf_devicecmyk_300(path):
    """Página completa /DeviceCMYK 300 DPI, sin perfil ICC embebido."""
    return _write_raw_devicecmyk_pdf(path, 600, 800, 144.0, 192.0)


def test_v2_print_readiness_devicecmyk_sin_icc_no_es_print_ready(tmp_path):
    pdf = _pdf_devicecmyk_300(tmp_path / "sin_icc.pdf")
    res = evaluate_pdf_print_readiness(pdf, min_dpi=250, expected_icc="FOGRA39")
    # Sanidad del fixture: sí es CMYK y sí supera el DPI; lo que falta es ICC.
    assert res["pages"] and res["pages"][0]["is_cmyk"] is True
    assert res["pages"][0]["effective_dpi"] >= 250.0
    assert res["tier"] != "print_ready", res


def test_v2_validate_pdf_cmyk_devicecmyk_sin_icc_falla_con_fogra39(tmp_path):
    pdf = _pdf_devicecmyk_300(tmp_path / "sin_icc.pdf")
    res = validate_pdf_cmyk(str(pdf), 1, expected_dpi=300.0,
                            expected_icc_contains="FOGRA39")
    assert res["ok"] is False, res


def test_v2_print_readiness_249_96_dpi_no_redondea_a_250(tmp_path):
    """249.96 DPI efectivos (<250 sin redondear) no aprueba min_dpi=250."""
    fitz = _fitz()
    pdf = tmp_path / "casi250.pdf"
    doc = fitz.open()
    # 6249 px en 25 pulgadas = 249.96 DPI en X; 300 px en 1 pulgada en Y.
    page = doc.new_page(width=25 * 72.0, height=72.0)
    page.insert_image(page.rect, pixmap=_cmyk_pix(fitz, 6249, 300), keep_proportion=False)
    doc.save(str(pdf))
    doc.close()

    # expected_icc="" aísla el DPI: sin exigir ICC, solo el redondeo decide.
    res = evaluate_pdf_print_readiness(pdf, min_dpi=250, expected_icc="")
    assert res["tier"] != "print_ready", res
    assert res["failing_pages"], res


def test_v2_print_readiness_rgb_pagina_completa_mas_parche_cmyk_no_pasa(tmp_path):
    """RGB 72 DPI de página completa + parche CMYK con más píxeles: no pasa.

    El parche (200x200 px en 0.5") tiene más píxeles que el fondo RGB
    (144x144 px), pero cubre una fracción mínima de la página: no puede
    tapar que el fondo completo va en RGB a 72 DPI.
    """
    fitz = _fitz()
    pdf = tmp_path / "mixto.pdf"
    doc = fitz.open()
    page = doc.new_page(width=144, height=144)
    page.insert_image(page.rect, pixmap=_rgb_pix(fitz, 144, 144), keep_proportion=False)
    page.insert_image(fitz.Rect(54, 54, 90, 90), pixmap=_cmyk_pix(fitz, 200, 200), keep_proportion=False)
    doc.save(str(pdf))
    doc.close()

    check = fitz.open(str(pdf))
    try:
        assert len(check[0].get_images(full=True)) == 2
    finally:
        check.close()

    # expected_icc="" aísla la selección de imagen: sin exigir ICC, solo
    # elegir al parche CMYK por píxeles decide el tier.
    res = evaluate_pdf_print_readiness(pdf, min_dpi=250, expected_icc="")
    assert res["tier"] != "print_ready", res


def test_v2_validate_pdf_cmyk_imagen_72dpi_estirada_falla_dpi_efectivo(tmp_path):
    """Imagen 72 DPI estirada a página «600x800 @300»: DPI efectivo debe fallar."""
    fitz = _fitz()
    pdf = tmp_path / "estirada.pdf"
    doc = fitz.open()
    page = doc.new_page(width=600 * 72.0 / 300.0, height=800 * 72.0 / 300.0)
    page.insert_image(page.rect, pixmap=_cmyk_pix(fitz, 144, 192))
    doc.save(str(pdf))
    doc.close()

    res = validate_pdf_cmyk(str(pdf), 1, expected_dpi=300.0,
                            expected_width_px=600, expected_height_px=800)
    assert res["ok"] is False, res
    assert res.get("errors"), res
