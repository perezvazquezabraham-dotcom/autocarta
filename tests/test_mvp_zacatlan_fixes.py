"""Regresion P0: Pueblito (Zacatlán + UP), Bebidas y Excel dual-precio."""

from __future__ import annotations

import os
import sqlite3
from collections import Counter

import pytest

from autocarta import onboarding
from autocarta.inspector.tiff_psd_inspector import inspect_file

ROOT = r"F:\Descargas\Documentos\03-Auto-Carta\MVP\Zacatlán"
BRAND_NAME = "Mi Viejo Pueblito Zacatlán"

DESAYUNOS_IMPARES = os.path.join(
    ROOT, "Desayunos", "Carta Desayunos 2027 Zacatlán (Impares)-MVP.tif")
BEBIDAS = os.path.join(ROOT, "Bebidas", "Carta Bebidas 2027 Zacatlán-MVP.tif")
TIF_SPECS = (
    ("Bebidas", os.path.join(ROOT, "Bebidas", "Carta Bebidas 2027 Zacatlán-MVP.tif")),
    ("Comidas", os.path.join(
        ROOT, "Comidas", "Carta Comidas 2027 Zacatlán (Impares)-MVP-001.tif")),
    ("Comidas", os.path.join(
        ROOT, "Comidas", "Carta Comidas 2027 Zacatlán (Pares)-MVP.tif")),
    ("Desayunos", DESAYUNOS_IMPARES),
    ("Desayunos", os.path.join(
        ROOT, "Desayunos", "Carta Desayunos 2027 Zacatlán (Pares)-MVP.tif")),
)
EXCELS = (
    ("PRECIOS_2027_ZACATLAN_DESAYUNOS.xlsx", "DESAYUNOS"),
    ("PRECIOS_2027_ZACATLAN_COMIDAS.xlsx", "COMIDAS"),
)

_FILES = [p for _c, p in TIF_SPECS] + [os.path.join(ROOT, f) for f, _c in EXCELS]
pytestmark = pytest.mark.skipif(
    not all(os.path.exists(p) for p in _FILES),
    reason="maestros Zacatlán no disponibles en este equipo")


def test_desayunos_impares_v0002_header_parses_cleanly():
    inspected = inspect_file(DESAYUNOS_IMPARES)
    assert inspected.get("errors") == [], inspected.get("errors")
    assert inspected.get("warnings") == [], inspected.get("warnings")
    assert inspected.get("layer_count", 0) >= 100
    assert inspected.get("text_layer_count", 0) >= 50
    assert any(str(g.get("name", "")).lower().startswith("pag")
               for g in inspected.get("groups") or [])

    analysis = onboarding.analyze_design_file(DESAYUNOS_IMPARES)
    assert analysis["ok"] is True, analysis.get("error")
    assert analysis["pages_count"] >= 4
    assert analysis["prices_count"] >= 30


def test_bebidas_parallel_lines_produce_real_drink_names():
    analysis = onboarding.analyze_design_file(BEBIDAS)
    assert analysis["ok"] is True, analysis.get("error")

    inspected = inspect_file(BEBIDAS)
    detections, _sections, _warnings = onboarding._extract_detections(
        inspected, onboarding._group_pages(inspected), "bebidas", "General")
    names = [d["name"] for d in detections if d["price"] is not None]
    assert len(names) >= 35
    assert len(set(names)) >= 30

    joined = " | ".join(names).upper()
    for junk in ("CORAZÓN", "SON BUENAS", "LOREM IPSUM", "FRÍO PAL",
                 "BEBIDAS", "CON DULZURA"):
        assert junk not in joined, junk
    assert any("REFRESCO" in n.upper() for n in names)
    assert any("CACAO CON LECHE" in n.upper() for n in names)


@pytest.fixture(scope="module")
def zacatlan_db(tmp_path_factory):
    db = tmp_path_factory.mktemp("zacatlan") / "catalogo.sqlite"
    for category, path in TIF_SPECS:
        result = onboarding.import_new_design_file(
            path, str(db), brand_name=BRAND_NAME, category_name=category)
        assert result["ok"] is True, (path, result.get("warnings"))
    return str(db)


def test_excel_import_cross_menu_and_dual_price(zacatlan_db):
    des_rep = onboarding.import_universal_excel(
        os.path.join(ROOT, EXCELS[0][0]), zacatlan_db, BRAND_NAME,
        "DESAYUNOS", "PRODUCTO", "PRECIO S/PQ", all_sheets=True, dry_run=True)
    com_rep = onboarding.import_universal_excel(
        os.path.join(ROOT, EXCELS[1][0]), zacatlan_db, BRAND_NAME,
        "COMIDAS", "PRODUCTO", "PRECIO S/PQ", all_sheets=True, dry_run=True)

    for rep in (des_rep, com_rep):
        assert rep["ok"] is True, rep.get("error")
        assert rep["package_price_col"] == 3
        assert rep["family_col"] == 0

    assert des_rep["matched"] >= 70, des_rep["matched"]
    assert com_rep["matched"] >= 35, com_rep["matched"]
    bebidas = sum(1 for c in des_rep["changed"] if c["menu_type"] == "bebidas")
    assert bebidas >= 15, bebidas

    all_changed = des_rep["changed"] + com_rep["changed"]
    paquete = [c for c in all_changed if c["price_label"] == "paquete"]
    assert paquete, "PRECIO C/PQ no actualizo ningun renglon paquete"
    assert any(c["price_label"] in ("default", "individual") for c in all_changed)

    bad = [c for c in all_changed
           if c["excel_name"].strip().lower() == "huevo"
           and "chile" in c["catalog_name"].lower()]
    assert bad == [], bad
    for word in ("queso", "arrachera", "cecina"):
        bad = [c for c in all_changed
               if c["excel_name"].strip().lower() == word
               and " asado" in c["catalog_name"].lower()]
        assert bad == [], bad

    by_code = onboarding.import_universal_excel(
        os.path.join(ROOT, EXCELS[1][0]), zacatlan_db, "MIVIEJOP",
        "COMIDAS", "PRODUCTO", "PRECIO S/PQ", all_sheets=True, dry_run=True)
    assert by_code["ok"] is True and by_code["matched"] == com_rep["matched"]

    conn = sqlite3.connect(zacatlan_db)
    try:
        counts = Counter(r[0] for r in conn.execute("SELECT menu_type FROM products"))
    finally:
        conn.close()
    assert counts["bebidas"] >= 30
    assert counts["comidas"] >= 60
    assert counts["desayunos"] >= 90
