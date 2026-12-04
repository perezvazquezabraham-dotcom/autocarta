"""Excel multipagina/sucursal, import paralelo y aviso claro de SmartObjects."""
from __future__ import annotations

import json
import os

import numpy as np
import pytest
from openpyxl import Workbook

from autocarta import onboarding
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import native_compositor as NC


# Header real de MVC: B = platillo (sin etiqueta), C = precio actual,
# J = precio final. Reproduce "Precios Carta 2027-MVC (12 %).xlsx".
MVC_REAL_HEADER = ["cantidad", None, "PRECIO ACTUAL", "% COSTO", "$ COSTO",
                   "% utilidad", "$ utilidad", "incremento%", "$",
                   "precio final ", "Notas"]


def _write_mvc_book(path, sheets):
    wb = Workbook()
    wb.remove(wb.active)
    for title, items in sheets.items():
        ws = wb.create_sheet(title)
        ws.append(MVC_REAL_HEADER)
        for name, current, final in items:
            ws.append(["1pz", name, current, 0.3, 20, 0.7, -20, 0.1, 2,
                       final, ""])
    wb.save(str(path))
    wb.close()


def _seed_brand(path, products, variants=(("puebla", "Puebla"),)):
    repo = CatalogRepository(str(path))
    try:
        brand_id = repo.ensure_brand("MVC", "Mi Viejo Café")
        ids = {}
        for code, name in variants:
            ids[code] = repo.ensure_variant(brand_id, code, name)
        for dish, price, menu in products:
            prod, _created = repo.get_or_create_product(
                brand_id, menu, "Sopas",
                onboarding._matcher.normalize_name(dish), dish, None)
            repo.insert_price(prod["id"], ids["puebla"], "default",
                              current_price=str(price), final_price=str(price))
        repo.conn.commit()
    finally:
        repo.close()


def _comidas_xlsx(path):
    _write_mvc_book(path, {
        "comidas": [("Sopa Azteca", 100, 112)],
        "teziu comidas": [("Sopa Azteca", 90, 101)],
    })


def _saved_price(path):
    import sqlite3

    conn = sqlite3.connect(str(path))
    try:
        return conn.execute(
            "SELECT final_price FROM product_prices").fetchone()[0]
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 1. Excel multi-sucursal                                                     #
# --------------------------------------------------------------------------- #
def test_inspect_excel_for_import_marks_branch_and_price_columns(tmp_path):
    xlsx = tmp_path / "mvc.xlsx"
    _write_mvc_book(xlsx, {
        "desayunos": [("Chilaquiles", 99, 109.89)],
        "comidas": [("Sopa Azteca", 85, 94.35)],
        "bebidas ": [("Café", 45, 49.95)],
        "teziu desayunos": [("Chilaquiles teziu", 95, 105.45)],
        "teziu comidas": [("Sopa teziu", 80, 88.8)],
        "bebidas teziu": [("Café teziu", 40, 44.4)],
    })
    db = tmp_path / "catalog.sqlite"
    _seed_brand(db, [("Sopa Azteca", 100, "comidas")],
                variants=(("puebla", "Puebla"), ("teziu", "Teziutlán")))

    puebla = onboarding.inspect_excel_for_import(
        str(xlsx), str(db), "MVC", "Puebla")
    assert puebla["ok"] is True
    by_sheet = {s["sheet_name"]: s for s in puebla["sheets"]}
    for base in ("desayunos", "comidas", "bebidas "):
        assert by_sheet[base]["selected_by_default"] is True
        assert by_sheet[base]["matched_variant"] == "puebla"
        assert "carta base" in by_sheet[base]["reason"]
    for teziu in ("teziu desayunos", "teziu comidas", "bebidas teziu"):
        assert by_sheet[teziu]["selected_by_default"] is False
        assert by_sheet[teziu]["matched_variant"] == "teziu"
        assert "estás editando Puebla" in by_sheet[teziu]["reason"]

    des = by_sheet["desayunos"]
    assert des["name_col"] == 1
    assert des["price_col"] == 9
    assert des["price_col_label"] == "Precio final"
    options = {o["label"]: o["index"] for o in des["price_col_options"]}
    assert options["Precio actual"] == 2
    assert options["Precio final"] == 9

    teziutlan = onboarding.inspect_excel_for_import(
        str(xlsx), str(db), "MVC", "Teziutlán")
    sel = {s["sheet_name"] for s in teziutlan["sheets"]
           if s["selected_by_default"]}
    assert sel == {"teziu desayunos", "teziu comidas", "bebidas teziu"}
    by_tez = {s["sheet_name"]: s for s in teziutlan["sheets"]}
    assert by_tez["teziu comidas"]["reason"] == \
        "Coincide con tu carta Teziutlán"
    assert by_tez["comidas"]["selected_by_default"] is False
    assert "estás editando Teziutlán" in by_tez["comidas"]["reason"]


def test_inspect_excel_uses_branch_hint_from_file_name(tmp_path):
    xlsx = tmp_path / "desayunos puebla.xlsx"
    _write_mvc_book(xlsx, {"desayunos": [("Chilaquiles", 99, 109.89)]})
    db = tmp_path / "catalog.sqlite"
    _seed_brand(db, [], variants=(("puebla", "Puebla"),
                                  ("teziu", "Teziutlán")))

    puebla = onboarding.inspect_excel_for_import(
        str(xlsx), str(db), "MVC", "Puebla")
    assert puebla["sheets"][0]["selected_by_default"] is True

    teziutlan = onboarding.inspect_excel_for_import(
        str(xlsx), str(db), "MVC", "Teziutlán")
    assert teziutlan["sheets"][0]["selected_by_default"] is False


# --------------------------------------------------------------------------- #
# 2. Importacion por hojas elegidas y sin mezclar sucursales                  #
# --------------------------------------------------------------------------- #
def test_import_selected_sheets_only_touches_chosen_sheet(tmp_path):
    db = tmp_path / "catalog.sqlite"
    _seed_brand(db, [("Sopa Azteca", 100, "comidas")])
    xlsx = tmp_path / "comidas.xlsx"
    _comidas_xlsx(xlsx)

    report = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVC", "Puebla", None, None,
        dry_run=False, all_sheets=True, selected_sheets=["comidas"])

    assert report["ok"] is True, report
    assert report["applied_sheets"] == [{
        "sheet": "comidas", "variant": "puebla", "menu": "comidas",
        "matched": 1, "changed": 1}]
    assert {"sheet": "teziu comidas", "reason": "No seleccionada"} in \
        report["ignored_sheets"]
    assert _saved_price(db) == "112"


def test_missing_teziutlan_variant_never_overwrites_puebla(tmp_path):
    db = tmp_path / "catalog.sqlite"
    _seed_brand(db, [("Sopa Azteca", 100, "comidas")])
    xlsx = tmp_path / "comidas.xlsx"
    _comidas_xlsx(xlsx)

    report = onboarding.import_universal_excel(
        str(xlsx), str(db), "MVC", "Puebla", None, None,
        dry_run=False, all_sheets=True)

    assert report["ok"] is True, report
    reason = "No existe la sucursal Teziutlán en esta marca"
    assert {"sheet": "teziu comidas", "reason": reason} in \
        report["skipped_sheets"]
    assert {"sheet": "teziu comidas", "reason": reason} in \
        report["ignored_sheets"]
    assert [s["sheet"] for s in report["applied_sheets"]] == ["comidas"]
    assert _saved_price(db) == "112"


# --------------------------------------------------------------------------- #
# 3. Aviso de SmartObject en lenguaje claro                                   #
# --------------------------------------------------------------------------- #
def test_smart_object_warning_is_plain_spanish_and_names_file(tmp_path):
    warnings = onboarding._smart_object_warnings({
        "smart_objects": [{
            "linked": True, "linked_filename": "logo proveedor.psd",
            "linked_full_path": None, "linked_rel_path": "logo proveedor.psd",
            "layer_name": "Logo"}],
    }, str(tmp_path / "carta.psd"))

    assert len(warnings) == 1
    message = warnings[0]
    assert "logo proveedor.psd" in message
    assert "Objeto inteligente enlazado faltante" in message
    assert "no está en esta PC" in message
    assert "Capa > Objeto inteligente > Incrustar" in message


# --------------------------------------------------------------------------- #
# 4. Vista previa multipagina en paralelo                                     #
# --------------------------------------------------------------------------- #
class _FakeDoc:
    def __init__(self, roots, *, width=3000, height=2000):
        self.records = [{"index": 1}]
        self.width = width
        self.height = height
        self.dpi = 300.0
        self.color_mode = "CMYK"
        self.icc_profile = None
        self.tree = {"children": [
            {"kind": "group", "name": name} for name in roots]}


def _inspected_pages(roots):
    layers, groups = [], []
    for idx, page in enumerate(roots, start=1):
        groups.append({"path": page, "name": page, "visible": True})
        layers.append({
            "index": idx, "name": "Platillo %d" % idx, "path": page,
            "visible": True, "effective_visible": True,
            "bbox": {"top": 100, "left": 100, "bottom": 200, "right": 400},
            "text": {"text": "Platillo %d $10\r" % idx,
                     "transform": [1, 0, 0, 1, 100, 100],
                     "engine": {"style_runs": [], "paragraph_runs": []}},
        })
    return {
        "format": "PSD", "filename": "carta.psd", "file": "carta.psd",
        "width": 3000, "height": 2000, "dpi": 300.0, "color_mode": "CMYK",
        "icc_profile_name": "Coated FOGRA39",
        "layers": layers, "text_layers": layers, "groups": groups,
        "artboards": [], "smart_objects": [], "warnings": [], "errors": [],
    }


def _install_renderer(monkeypatch, roots):
    doc = _FakeDoc(roots)
    monkeypatch.setattr(NC, "open_layered_document", lambda _path: doc)
    state = {"rendered": [], "saved": []}

    def fake_render(_doc, **kwargs):
        state["rendered"].append(kwargs.get("page_name"))
        value = (len(state["rendered"]) % 250) + 1
        return np.full((20, 30, 4), value, dtype=np.uint8), None

    def fake_save(arr, path, **_kwargs):
        state["saved"].append((os.path.basename(path), int(arr[0, 0, 0])))
        with open(path, "wb") as fh:
            fh.write(b"tiff")
        return path

    monkeypatch.setattr(NC, "render_page_bg_and_orig_native", fake_render)
    monkeypatch.setattr(NC, "save_cmyk_tiff", fake_save)
    return doc, state


def _build_pages(tmp_path, roots, state):
    inspected = _inspected_pages(roots)
    return onboarding._build_preview_manifest(
        str(tmp_path / "compiled"), 7, str(tmp_path / "carta.psd"),
        {"brand_id": 1, "variant_id": 1, "menu_type": "comidas"}, {},
        inspected=inspected, prepared_slots=[],
        grouped_pages=onboarding._group_pages(inspected),
        compile_multipage_native=True, warnings=[])


def test_multipage_preview_uses_parallel_renderer(tmp_path, monkeypatch):
    master = tmp_path / "carta.psd"
    master.write_bytes(b"fake psd")
    roots = ("Pag 1", "Pag 2", "Pag 3")
    doc, state = _install_renderer(monkeypatch, roots)
    calls = []

    def fake_parallel(file_path, jobs, all_page_names, max_dim=1400,
                      max_workers=None, doc=None):
        calls.append({"file": file_path,
                      "jobs": [job["key"] for job in jobs],
                      "max_dim": max_dim, "workers": max_workers})
        out = {}
        for job in jobs:
            arr, _orig = NC.render_page_bg_and_orig_native(
                doc, page_name=job["page_name"],
                all_page_names=all_page_names,
                hide_layer_indices=job["hide_layer_indices"],
                also_render_orig=False, max_dim=max_dim)
            out[job["key"]] = arr
        return doc, out

    monkeypatch.setattr(NC, "render_pages_preview_parallel", fake_parallel,
                        raising=False)

    manifest = json.loads(open(_build_pages(tmp_path, roots, state),
                               encoding="utf-8").read())

    assert calls and calls[0]["workers"] == 3
    assert calls[0]["max_dim"] == onboarding._PREVIEW_MAX_PX
    assert calls[0]["jobs"] == ["1", "2", "3"]
    backgrounds = [page["background"] for page in manifest["pages"]]
    assert len(backgrounds) == 3 and len(set(backgrounds)) == 3
    assert len({value for _name, value in state["saved"]}) == 3
    assert all(page["compositor_version"] == onboarding.COMPOSITOR_VERSION
               for page in manifest["pages"])
    assert "shared_background" not in manifest["pages"][0]


def test_multipage_preview_falls_back_to_sequential_on_render_error(
        tmp_path, monkeypatch):
    master = tmp_path / "carta.psd"
    master.write_bytes(b"fake psd")
    roots = ("Pag 1", "Pag 2")
    _doc, state = _install_renderer(monkeypatch, roots)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("hilo no disponible")

    monkeypatch.setattr(NC, "render_pages_preview_parallel", _boom,
                        raising=False)

    manifest = json.loads(open(_build_pages(tmp_path, roots, state),
                               encoding="utf-8").read())

    assert state["rendered"] == ["Pag 1", "Pag 2"]
    backgrounds = [page["background"] for page in manifest["pages"]]
    assert len(set(backgrounds)) == 2
