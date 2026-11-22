"""Regresion P0: Pueblito (Zacatlán + UP), Bebidas y Excel dual-precio."""

from __future__ import annotations

import os
import sqlite3
from collections import Counter

import pytest
from openpyxl import Workbook

from autocarta import onboarding
from autocarta.db.repository import CatalogRepository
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


@pytest.mark.slow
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


def test_bebidas_nested_pag_folders_are_separate_pages():
    analysis = onboarding.analyze_design_file(BEBIDAS)
    assert analysis["ok"] is True, analysis.get("error")
    assert analysis["structure"] == "pag_folders"
    assert analysis["needs_layer_question"] is False
    assert analysis["pages_count"] == 4
    assert [p["name"] for p in analysis["pages"]] == [
        "Pag 11", "Pag 12", "Pag 13", "Pag 14"]

    inspected = inspect_file(BEBIDAS)
    pages = onboarding._group_pages(inspected)
    roots = {name: root for name, _layers, root in pages}
    assert roots == {
        "Pag 11": "Bebidas (Impares) / Pag 11",
        "Pag 12": "Bebidas (Pares) / Pag 12",
        "Pag 13": "Bebidas (Impares) / Pag 13",
        "Pag 14": "Bebidas (Pares) / Pag 14",
    }
    owner = {}
    for name, layers, root in pages:
        for layer in layers:
            path = layer["path"]
            assert path == root or path.startswith(root + " / "), (name, path)
            assert path not in owner or owner[path] == name, path
            owner[path] = name
    assert len(owner) >= 40

    detections, _sections, _warnings = onboarding._extract_detections(
        inspected, pages, "bebidas", "General")
    priced = [d for d in detections if d["price"] is not None]
    assert priced
    per_page = {}
    for d in priced:
        per_page.setdefault(d["page"], []).append(d)
        path = (d.get("slot") or {}).get("layer_path") or ""
        assert path in owner, (d["page"], path)
        assert owner[path] == d["page"], (d["page"], path)
    assert set(per_page) == set(roots)
    assert all(per_page.values())


def _make_menu_db(path, prices, brand="TEST", category="General"):
    repo = CatalogRepository(str(path))
    try:
        bid = repo.ensure_brand(brand, brand)
        vid = repo.ensure_variant(bid, category, category)
        for name, price in prices:
            prod, _created = repo.get_or_create_product(
                bid, "comidas", "PLATOS",
                onboarding._matcher.normalize_name(name), name, None)
            repo.insert_price(prod["id"], vid, "default",
                              current_price=price, final_price=price)
        repo.conn.commit()
    finally:
        repo.close()


def _make_chef_excel(path, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = "Hoja1"
    ws.append(["Familia", "PRODUCTO", "PRECIO S/PQ"])
    for name, price in rows:
        ws.append(["Comidas", name, price])
    wb.save(str(path))
    wb.close()


def _import_chef_excel(xlsx, db, name_col="PRODUCTO", price_col="PRECIO S/PQ"):
    return onboarding.import_universal_excel(
        str(xlsx), str(db), "TEST", "General", name_col, price_col,
        menu_type="comidas", dry_run=False)


def _stored_prices(db):
    conn = sqlite3.connect(str(db))
    try:
        return {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT p.display_name, pp.raw_excel_price, pp.final_price "
            "FROM product_prices pp JOIN products p ON p.id=pp.product_id")}
    finally:
        conn.close()


def test_chef_decimal_prices_round_to_whole_pesos(tmp_path):
    db = tmp_path / "whole.sqlite"
    _make_menu_db(db, [("Filete de res", "170"), ("Pollo asado", "70"),
                       ("Enchiladas", "110")])
    xlsx = tmp_path / "chef.xlsx"
    _make_chef_excel(xlsx, [("Filete de res", 180.94), ("Pollo asado", 78.48),
                            ("Enchiladas", 115.5)])

    rep = _import_chef_excel(xlsx, db)
    assert rep["ok"] is True, rep.get("error")
    changes = {c["catalog_name"]: c for c in rep["changed"]}
    assert changes["Filete de res"]["new_price"] == "181"
    assert changes["Filete de res"]["raw_excel_price"] == "180.94"
    assert changes["Pollo asado"]["new_price"] == "78"
    assert changes["Enchiladas"]["new_price"] == "116"

    stored = _stored_prices(db)
    assert stored["Filete de res"] == ("180.94", "181")
    assert stored["Pollo asado"] == ("78.48", "78")
    assert stored["Enchiladas"] == ("115.5", "116")


def test_chef_decimal_prices_kept_on_decimal_menu(tmp_path):
    db = tmp_path / "decimal.sqlite"
    _make_menu_db(db, [("Cafe con leche", "5.50")])
    xlsx = tmp_path / "chef.xlsx"
    _make_chef_excel(xlsx, [("Cafe con leche", 6.75)])

    rep = _import_chef_excel(xlsx, db)
    assert rep["ok"] is True, rep.get("error")
    assert len(rep["changed"]) == 1
    assert rep["changed"][0]["new_price"] == "6.75"
    assert rep["changed"][0]["raw_excel_price"] == "6.75"
    assert _stored_prices(db)["Cafe con leche"][1] == "6.75"


def test_excel_portion_suffix_matching_from_display_name(tmp_path):
    """Regresión Zacatlán: Tecate / Refresco / Frape oreo vs nombres con '(325 ml'."""
    db = tmp_path / "portions.sqlite"
    _make_menu_db(db, [
        ("Tecate (325 ml", "70"),
        ("REFRESCO (355 ml", "55"),
        ("FRAPPÉ OREO (400 ML", "95"),
        ("TÉ (310 ML", "58"),
        ("PARRILLADA (Para 2 pax - 500g", "450"),
    ])
    xlsx = tmp_path / "chef_portions.xlsx"
    _make_chef_excel(xlsx, [
        ("Tecate", 78.48),
        ("Refresco", 62.72),
        ("Frape oreo", 107.52),
        ("Te", 63.84),
        ("Parrillada", 490.5),
    ])

    rep = _import_chef_excel(xlsx, db)
    assert rep["ok"] is True, rep.get("error")
    assert rep["matched"] == 5, rep
    assert rep["unmatched"] == [], rep
    stored = _stored_prices(db)
    assert stored["Tecate (325 ml"] == ("78.48", "78")
    assert stored["REFRESCO (355 ml"] == ("62.72", "63")
    assert stored["FRAPPÉ OREO (400 ML"] == ("107.52", "108")
    assert stored["TÉ (310 ML"] == ("63.84", "64")
    assert stored["PARRILLADA (Para 2 pax - 500g"] == ("490.5", "491")


def test_bulk_adjust_decimal_json_serialization(tmp_path):
    """Regresión Zacatlán +10%: bulk_adjust(dry_run=False) no falla al serializar Decimal."""
    from autocarta.webview_bridge import AutoCartaBridge

    ws = tmp_path / "ws"
    (ws / "data").mkdir(parents=True)
    db = ws / "data" / "autocarta.sqlite"
    _make_menu_db(db, [("Filete de res", "100"), ("Pollo asado", "200")])
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db),
                             compiled_root=str(ws / "compiled"),
                             exports_root=str(ws / "exports"))
    res = bridge.bulk_adjust("TEST", "General", "comidas", "percent", 10,
                             rule="psychological_mvc", dry_run=False)
    assert res["ok"] is True, res
    assert res["changed"] == 2
    assert res["batch_id"] is not None
    stored = _stored_prices(db)
    assert stored["Filete de res"][1] == "110"
    assert stored["Pollo asado"][1] == "220"


def test_excel_multi_sheet_menus_no_cross_collision(tmp_path):
    """Hojas separadas Desayunos/Comidas/Bebidas + Jarras no se pisan entre menús."""
    from openpyxl import Workbook
    from autocarta.db.repository import CatalogRepository

    db = tmp_path / "menus.sqlite"
    repo = CatalogRepository(str(db))
    try:
        bid = repo.ensure_brand("MVP", "Mi Viejo Pueblito")
        vid = repo.ensure_variant(bid, "General", "General")
        items = [
            ("comidas", "Información", "ENCHILADAS SUIZAS (3 Pz", "175"),
            ("desayunos", "Flores", "ENCHILADAS SUIZAS (3 Pz", "125"),
            ("bebidas", "Pag 12", "LIMONADA O NARANJADA (350 ml", "70"),
            ("bebidas", "Pag 12", "LIMONADA O NARANJADA", "220"),
            ("desayunos", "Pag 3", "PETROLEROS", "135"),
            ("desayunos", "Información", "CHILAQUILES PETROLEROS", "130"),
        ]
        for menu, sec, name, price in items:
            prod, _ = repo.get_or_create_product(
                bid, menu, sec, onboarding._matcher.normalize_name(name), name, None)
            repo.insert_price(prod["id"], vid, "default", current_price=price, final_price=price)
        repo.conn.commit()
    finally:
        repo.close()

    wb = Workbook()
    ws_d = wb.active
    ws_d.title = "Desayunos"
    ws_d.append(["FAMILIA", "PRODUCTO", "PRECIO S/PQ"])
    ws_d.append(["Arma tus enchiladas", "Enchiladas suizas", 131.48])
    ws_d.append(["De la granja", "Petroleros", 138.2])
    ws_d.append(["Chilaquiles", "Peroleros", 143.8])
    ws_c = wb.create_sheet("Comidas")
    ws_c.append(["FAMILIA", "PRODUCTO", "PRECIO S/PQ"])
    ws_c.append(["Arma tus enchiladas", "Enchiladas suizas", 180.94])
    ws_b = wb.create_sheet("Bebidas")
    ws_b.append(["FAMILIA", "PRODUCTO", "PRECIO S/PQ"])
    ws_b.append(["Bebidas", "Limonada o naranjada", 71.5])
    ws_b.append(["Jarra de 2 litros", "Limonada o naranjada", 183.7])
    xlsx = tmp_path / "multi_menus.xlsx"
    wb.save(xlsx)
    wb.close()

    rep = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVP", "General", "PRODUCTO", "PRECIO S/PQ",
        dry_run=False, all_sheets=True,
    )
    assert rep["ok"] is True, rep
    assert rep["collisions"] == [], rep["collisions"]
    conn = sqlite3.connect(str(db))
    try:
        rows = {(r[0], r[1]): r[2] for r in conn.execute(
            "SELECT p.menu_type, p.display_name, pp.final_price "
            "FROM product_prices pp JOIN products p ON p.id=pp.product_id")}
    finally:
        conn.close()
    assert rows[("desayunos", "ENCHILADAS SUIZAS (3 Pz")] == "131"
    assert rows[("comidas", "ENCHILADAS SUIZAS (3 Pz")] == "181"
    assert rows[("bebidas", "LIMONADA O NARANJADA (350 ml")] == "72"
    assert rows[("bebidas", "LIMONADA O NARANJADA")] == "184"
    assert rows[("desayunos", "PETROLEROS")] == "138"
    assert rows[("desayunos", "CHILAQUILES PETROLEROS")] == "144"


def test_excel_multi_sheet_branches_puebla_zac_teziu(tmp_path):
    """Libro con hojas por sucursal (Puebla / Teziu) rutea a cada variante sin pisarse."""
    from openpyxl import Workbook
    from autocarta.db.repository import CatalogRepository

    db = tmp_path / "branches.sqlite"
    repo = CatalogRepository(str(db))
    try:
        bid = repo.ensure_brand("MVP", "Mi Viejo Pueblito")
        v_pue = repo.ensure_variant(bid, "Puebla", "Puebla")
        v_tez = repo.ensure_variant(bid, "Teziutlan", "Teziutlán")
        prod, _ = repo.get_or_create_product(
            bid, "comidas", "Sopas", onboarding._matcher.normalize_name("Sopa Azteca"), "Sopa Azteca", None)
        repo.insert_price(prod["id"], v_pue, "default", current_price="100", final_price="100")
        repo.insert_price(prod["id"], v_tez, "default", current_price="95", final_price="95")
        repo.conn.commit()
    finally:
        repo.close()

    wb = Workbook()
    ws_p = wb.active
    ws_p.title = "Comidas Puebla"
    ws_p.append(["FAMILIA", "PRODUCTO", "PRECIO S/PQ"])
    ws_p.append(["Sopas", "Sopa Azteca", 118])
    ws_t = wb.create_sheet("Comidas Teziu")
    ws_t.append(["FAMILIA", "PRODUCTO", "PRECIO S/PQ"])
    ws_t.append(["Sopas", "Sopa Azteca", 104])
    xlsx = tmp_path / "sucursales.xlsx"
    wb.save(xlsx)
    wb.close()

    rep = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVP", "Puebla", "PRODUCTO", "PRECIO S/PQ",
        dry_run=False, all_sheets=True,
    )
    assert rep["ok"] is True, rep
    assert rep["collisions"] == []
    conn = sqlite3.connect(str(db))
    try:
        by_var = {r[0]: r[1] for r in conn.execute(
            "SELECT v.code, pp.final_price FROM product_prices pp "
            "JOIN variants v ON v.id=pp.variant_id")}
    finally:
        conn.close()
    assert by_var == {"Puebla": "118", "Teziutlan": "104"}

    # Proyecto de una sola sucursal (Zacatlán) ignora hoja de otra sucursal (Puebla)
    db2 = tmp_path / "solo_zac.sqlite"
    repo2 = CatalogRepository(str(db2))
    try:
        bid2 = repo2.ensure_brand("ZAC", "Mi Viejo Pueblito Zacatlán")
        v2 = repo2.ensure_variant(bid2, "General", "General")
        prod2, _ = repo2.get_or_create_product(
            bid2, "comidas", "Sopas", onboarding._matcher.normalize_name("Sopa Azteca"), "Sopa Azteca", None)
        repo2.insert_price(prod2["id"], v2, "default", current_price="100", final_price="100")
        repo2.conn.commit()
    finally:
        repo2.close()

    wb2 = Workbook()
    ws_p2 = wb2.active
    ws_p2.title = "Puebla"
    ws_p2.append(["PRODUCTO", "PRECIO"])
    ws_p2.append(["Sopa Azteca", 199])
    ws_z2 = wb2.create_sheet("Zac")
    ws_z2.append(["PRODUCTO", "PRECIO"])
    ws_z2.append(["Sopa Azteca", 106])
    xlsx2 = tmp_path / "puebla_y_zac.xlsx"
    wb2.save(xlsx2)
    wb2.close()

    rep2 = onboarding.import_universal_excel(
        str(xlsx2), str(db2), "ZAC", "General", "PRODUCTO", "PRECIO",
        dry_run=False, all_sheets=True,
    )
    assert rep2["ok"] is True, rep2
    assert len(rep2["skipped_sheets"]) == 1 and rep2["skipped_sheets"][0]["sheet"] == "Puebla"
    assert _stored_prices(db2)["Sopa Azteca"][1] == "106"


def test_import_project_archive_creates_missing_data_dir(tmp_path):
    """Regresión bug #9: importar .autocarta en workspace vacío crea data/ automáticamente."""
    from autocarta import project_archive

    src_db = tmp_path / "src" / "data" / "autocarta.sqlite"
    src_db.parent.mkdir(parents=True)
    _make_menu_db(src_db, [("Chilaquiles", "120")])
    arc = tmp_path / "demo.autocarta"
    exp = project_archive.export_project_archive(
        str(src_db), str(tmp_path / "src" / "compiled"), "TEST", str(arc))
    assert exp["ok"] is True

    fresh_db = tmp_path / "fresh_ws" / "data" / "autocarta.sqlite"
    fresh_comp = tmp_path / "fresh_ws" / "compiled"
    assert not fresh_db.parent.exists()
    imp = project_archive.import_project_archive(str(fresh_db), str(fresh_comp), str(arc))
    assert imp["ok"] is True and imp["brand_code"] == "TEST"
    assert fresh_db.is_file()
