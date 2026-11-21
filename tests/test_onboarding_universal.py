"""Pruebas del onboarding universal sin Excel, exportador e importador.

Ejecutar:  python -m pytest tests/test_onboarding_universal.py -v
"""

import os
import sqlite3

import pytest
from openpyxl import Workbook, load_workbook

from autocarta import onboarding
from autocarta.db.repository import CatalogRepository

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PHASE2_DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")


# --------------------------------------------------------------------------- #
#estructuras inspeccionadas sinteticas                                         #
# --------------------------------------------------------------------------- #
def mk_layer(index, path, text, segs, ty, tx=500, right=None, visible=True):
    runs, pos = [], 0
    for txt, font, size, lead, auto in segs:
        runs.append({"start": pos, "end": pos + len(txt), "font_name": font,
                     "font_size": size, "leading": lead, "auto_leading": auto,
                     "substring": txt})
        pos += len(txt)
    assert pos == len(text), (pos, len(text))
    bbox = {"top": ty, "left": tx, "bottom": ty + 300,
            "right": right if right is not None else tx + 800}
    return {"index": index, "name": path.split(" / ")[-1], "path": path,
            "visible": visible, "effective_visible": visible, "bbox": bbox,
            "text": {"transform": [1, 0, 0, 1, tx, ty], "text": text,
                     "engine": {"style_runs": runs}}}


B = ("Futura-Bold", 62.5, 75.0, True)
H = ("Futura-Bold", 100.0, 120.0, True)


def _seg(text, style):
    return (text, *style)


def _inspected(layers, groups=None, smart_objects=None):
    return {"file": "sintetica.tif", "filename": "sintetica.tif",
            "layers": layers, "text_layers": [l for l in layers if l.get("text")],
            "groups": groups or [], "smart_objects": smart_objects or [],
            "warnings": [], "errors": [], "format": "TIFF"}


def _fake_tif(tmp_path, monkeypatch, structure):
    path = tmp_path / "diseno.tif"
    path.write_bytes(b"fake")
    monkeypatch.setattr(onboarding, "inspect_file", lambda p: structure)
    return path


# --------------------------------------------------------------------------- #
# 1. Importacion cero-Excel                                                    #
# --------------------------------------------------------------------------- #
def test_zero_excel_pag_groups(tmp_path, monkeypatch):
    heading = mk_layer(0, "Pag 1 / PANADERIA", "PANADERIA\r",
                       [_seg("PANADERIA\r", H)], 100)
    names = mk_layer(1, "Pag 1 / platos", "Pan de yema\rMuffin\r",
                     [_seg("Pan de yema\r", B), _seg("Muffin\r", B)], 400,
                     right=1300)
    prices = mk_layer(2, "Pag 1 / precios", "$51\r$57\r",
                      [_seg("$51\r", B), _seg("$57\r", B)], 400, tx=2000,
                      right=2150)
    inline = mk_layer(3, "Pag 2 / platos", "Jugo natural $70\rAgua fresca $45\r",
                      [_seg("Jugo natural $70\r", B), _seg("Agua fresca $45\r", B)],
                      400)
    structure = _inspected(
        [heading, names, prices, inline],
        [{"path": "Pag 1", "name": "Pag 1", "visible": False},
         {"path": "Pag 2", "name": "Pag 2", "visible": False}])
    path = _fake_tif(tmp_path, monkeypatch, structure)
    db = tmp_path / "pag.sqlite"

    result = onboarding.import_new_design_file(
        str(path), str(db), brand_name="Mi Marca", category_name="General",
        menu_type="desayunos")

    assert result["ok"] is True, result
    assert result["pages_detected"] == 2
    assert result["brand_code"] == "MIMARCA"
    assert result["category_code"] == "General"
    assert result["menu_type"] == "desayunos"
    names_seen = {d["name"] for d in result["dishes"]}
    assert {"Pan de yema", "Muffin", "Jugo natural", "Agua fresca"} <= names_seen
    price_map = {d["name"]: d["price"] for d in result["dishes"]}
    assert price_map["Pan de yema"] == "51"
    assert price_map["Jugo natural"] == "70"
    assert result["dishes_created"] >= 4
    assert result["prices_created"] >= 4
    assert result["slots_created"] >= 4

    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] >= 4
    assert conn.execute("SELECT COUNT(*) FROM product_prices").fetchone()[0] >= 4
    tmpl = conn.execute("SELECT file_name, rel_path FROM templates").fetchone()
    assert tmpl == ("diseno.tif", "diseno.tif")
    assert conn.execute("SELECT COUNT(*) FROM blueprint_slots").fetchone()[0] >= 4
    rows = conn.execute(
        "SELECT current_price, final_price FROM product_prices ORDER BY id LIMIT 1").fetchone()
    assert rows[0] == rows[1]
    conn.close()


def test_zero_excel_frente_vuelta_groups(tmp_path, monkeypatch):
    frente = mk_layer(0, "Frente / platos", "Enchiladas $95\rTacos $60\r",
                      [_seg("Enchiladas $95\r", B), _seg("Tacos $60\r", B)], 400)
    vuelta = mk_layer(1, "Vuelta / platos", "Postre $45\rCafe $25\r",
                      [_seg("Postre $45\r", B), _seg("Cafe $25\r", B)], 400)
    structure = _inspected([frente, vuelta],
                           [{"path": "Frente", "name": "Frente", "visible": True},
                            {"path": "Vuelta", "name": "Vuelta", "visible": True}])
    path = _fake_tif(tmp_path, monkeypatch, structure)
    db = tmp_path / "frente.sqlite"

    result = onboarding.import_new_design_file(str(path), str(db),
                                                brand_name="MVP",
                                                category_name="U.G.",
                                                menu_type="comidas")

    assert result["ok"] is True, result
    assert result["pages_detected"] == 2
    assert {d["page"] for d in result["dishes"]} == {"Frente", "Vuelta"}
    assert {"Enchiladas", "Tacos", "Postre", "Cafe"} <= {d["name"] for d in result["dishes"]}


def test_zero_excel_flat_single_page_and_visibility(tmp_path, monkeypatch):
    visible = mk_layer(0, "Cafe americano", "Cafe americano $35\r",
                       [_seg("Cafe americano $35\r", B)], 400)
    hidden = mk_layer(1, "Cafe oculto", "Cafe oculto $99\r",
                      [_seg("Cafe oculto $99\r", B)], 700, visible=False)
    hidden_sub = mk_layer(2, "Grupo oculto / Platillo oculto",
                          "Platillo oculto $88\r",
                          [_seg("Platillo oculto $88\r", B)], 900)
    structure = _inspected(
        [visible, hidden, hidden_sub],
        [{"path": "Grupo oculto", "name": "Grupo oculto", "visible": False}])
    path = _fake_tif(tmp_path, monkeypatch, structure)
    db = tmp_path / "flat.sqlite"

    result = onboarding.import_new_design_file(str(path), str(db),
                                                menu_type="bebidas")

    assert result["ok"] is True, result
    assert result["pages_detected"] == 1
    assert {d["page"] for d in result["dishes"]} == {"Página 1"}
    assert [d["name"] for d in result["dishes"]] == ["Cafe americano"]
    assert "Cafe oculto" not in {d["name"] for d in result["dishes"]}
    assert "Platillo oculto" not in {d["name"] for d in result["dishes"]}


def test_smart_object_missing_link_warning(tmp_path, monkeypatch):
    layer = mk_layer(0, "Cafe $30\r", "Cafe $30\r", [_seg("Cafe $30\r", B)], 400)
    structure = _inspected([layer], smart_objects=[{
        "linked": True, "linked_filename": "no_existe.psd",
        "linked_full_path": None, "linked_rel_path": "no_existe.psd",
        "layer_name": "Cafe"}])
    path = _fake_tif(tmp_path, monkeypatch, structure)
    db = tmp_path / "so.sqlite"

    result = onboarding.import_new_design_file(str(path), str(db))

    assert result["ok"] is True
    assert any("no_existe.psd" in w for w in result["warnings"])


def test_zero_excel_real_tiff(tmp_path):
    """Integracion real (solo lectura) sobre un TIFF del maestro MVC."""
    if not os.path.isfile(PHASE2_DB):
        pytest.skip("falta out/phase2/mvc_bound.sqlite")
    conn = sqlite3.connect("file:%s?mode=ro" % PHASE2_DB, uri=True)
    try:
        row = conn.execute(
            "SELECT file_path FROM templates WHERE lower(file_path) LIKE '%.tif' "
            "ORDER BY id LIMIT 1").fetchone()
    finally:
        conn.close()
    if not row or not os.path.isfile(row[0]):
        pytest.skip("maestro TIFF no disponible en disco")
    db = tmp_path / "real.sqlite"

    result = onboarding.import_new_design_file(
        row[0], str(db), brand_name="MVC", category_name="Puebla",
        menu_type="desayunos")

    assert result["ok"] is True, result
    assert result["pages_detected"] >= 1
    assert len(result["dishes"]) >= 5
    assert result["prices_created"] >= 5
    priced = [d for d in result["dishes"] if d["price"]]
    assert len(priced) >= 5
    assert all(float(d["price"]) > 0 for d in priced)
    assert any(d.get("section") for d in result["dishes"])
    check = sqlite3.connect(str(db))
    try:
        assert check.execute("SELECT COUNT(*) FROM product_prices").fetchone()[0] >= 5
        assert check.execute("SELECT COUNT(*) FROM blueprint_slots").fetchone()[0] >= 5
    finally:
        check.close()


# --------------------------------------------------------------------------- #
# 2. Exportador Excel                                                          #
# --------------------------------------------------------------------------- #
def _seed_catalog(db):
    repo = CatalogRepository(str(db))
    try:
        bid = repo.ensure_brand("MVC", "Mi Viejo Cafe")
        v1 = repo.ensure_variant(bid, "Puebla", "Puebla")
        v2 = repo.ensure_variant(bid, "Teziutlan", "Teziutlan")
        for i, (section, name) in enumerate([
                ("SOPAS", "Sopa de tortilla"),
                ("SOPAS", "Sopa de pollo"),
                ("POSTRES", "Flan")]):
            p, _ = repo.get_or_create_product(bid, "comidas", section,
                                              name.lower(), name, None)
            repo.insert_price(p["id"], v1, "default", current_price=str(90 + i),
                              final_price=str(95 + i))
            repo.insert_price(p["id"], v2, "default", current_price=str(100 + i),
                              final_price=str(105 + i))
        repo.conn.commit()
    finally:
        repo.close()


def test_export_excel_from_catalog(tmp_path):
    db = tmp_path / "catalog.sqlite"
    _seed_catalog(db)
    out = tmp_path / "maestro.xlsx"

    result = onboarding.export_excel_from_catalog(str(db), "MVC", str(out))

    assert result["ok"] is True, result
    assert result["sheets"] == ["comidas"]
    assert result["rows_written"] == 3
    assert os.path.isfile(result["path"])
    wb = load_workbook(result["path"])
    try:
        ws = wb["comidas"]
        assert [c.value for c in ws[1]][:5] == [
            "Platillo", "Porción", "Actual", "Puebla", "Teziutlan"]
        assert ws["A1"].fill.start_color.rgb.endswith("43695B")
        assert ws["A1"].font.bold is True
        values = [ws.cell(row=r, column=1).value for r in range(2, ws.max_row + 1)]
        assert "Sopa de tortilla" in values and "Flan" in values
        assert "SOPAS" in values
        first_dish = values.index("Sopa de tortilla") + 2
        assert ws.cell(row=first_dish, column=3).number_format == '$#,##0'
    finally:
        wb.close()


# --------------------------------------------------------------------------- #
# 3. Preview + importacion universal                                           #
# --------------------------------------------------------------------------- #
def _messy_excel(path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Hoja1"
    ws.append(["LISTA DE PRECIOS 2027"])
    ws.append(["Familia", "Platillo raro", "Precio $", "Comentario", "Extra"])
    ws.append(["Bebidas", "CAFÉ AMERICANO", "$ 55", "", "x"])
    ws.append([None, "Te helado", 48, "", "y"])
    ws.append([None, "Producto inexistente", "$12", "", "z"])
    ws.append([None, None, None, None, None])
    ws.append(["TOTALES", None, 200, None, None])
    wb.save(str(path))
    wb.close()


def test_preview_and_import_universal_excel(tmp_path):
    db = tmp_path / "universal.sqlite"
    repo = CatalogRepository(str(db))
    try:
        bid = repo.ensure_brand("TEST", "Test")
        vid = repo.ensure_variant(bid, "General", "General")
        p1, _ = repo.get_or_create_product(bid, "bebidas", "CAFE",
                                           "cafe americano", "Café Americano", None)
        repo.insert_price(p1["id"], vid, "default", current_price="50", final_price="50")
        p2, _ = repo.get_or_create_product(bid, "bebidas", "TE",
                                           "te helado", "Té helado", None)
        repo.insert_price(p2["id"], vid, "default", current_price="48", final_price="48")
        repo.conn.commit()
    finally:
        repo.close()

    xlsx = tmp_path / "messy.xlsx"
    _messy_excel(xlsx)

    preview = onboarding.preview_excel_columns(str(xlsx))
    assert preview["ok"] is True
    assert preview["sheets"] == ["Hoja1"]
    assert preview["header_row"] == 2
    names = [c["name"] for c in preview["columns"]]
    assert "Platillo raro" in names and "Precio $" in names
    assert len(preview["samples"]) <= 5
    assert preview["samples"][0][1] == "CAFÉ AMERICANO"

    dry = onboarding.import_universal_excel(
        str(xlsx), str(db), "TEST", "General", "Platillo raro", "Precio $")
    assert dry["ok"] is True and dry["dry_run"] is True
    assert dry["matched"] == 2
    assert len(dry["changed"]) == 1
    assert dry["changed"][0]["catalog_name"] == "Café Americano"
    assert dry["changed"][0]["old_price"] == "50"
    assert dry["changed"][0]["new_price"] == "55"
    assert len(dry["unchanged"]) == 1
    assert len(dry["unmatched"]) == 1
    assert dry["unmatched"][0]["excel_name"] == "Producto inexistente"

    conn = sqlite3.connect(str(db))
    assert conn.execute(
        "SELECT final_price FROM product_prices WHERE final_price='50'").fetchone()
    conn.close()

    applied = onboarding.import_universal_excel(
        str(xlsx), str(db), "TEST", "General", "Platillo raro", "Precio $",
        dry_run=False)
    assert applied["ok"] is True and applied["dry_run"] is False
    assert applied["batch_id"] is not None
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute(
            "SELECT final_price FROM product_prices WHERE final_price='55'").fetchone()
        assert conn.execute(
            "SELECT COUNT(*) FROM price_history").fetchone()[0] >= 1
        assert conn.execute(
            "SELECT description FROM change_batches WHERE id=?",
            (applied["batch_id"],)).fetchone()[0]
    finally:
        conn.close()
