"""Carpeta de proyecto (importar) y opciones de exportacion (menu / impar-par)."""
from __future__ import annotations

import json
import os
import re
import sqlite3

import numpy as np
import pymupdf
import pytest
from PIL import Image

from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.webview_bridge import AutoCartaBridge

REAL_ROOT = r"F:\Descargas\Documentos\03-Auto-Carta\MVP\Zacatlán"

WIDTH, HEIGHT = 120, 160
PAGE_COLORS = {
    "Pag 1": (10, 200, 200, 0),
    "Pag 2": (200, 10, 200, 0),
    "Pag 3": (200, 200, 10, 0),
    "Pag 4": (10, 10, 200, 0),
}


def _bridge(root, db, compiled):
    root.mkdir(parents=True, exist_ok=True)
    return AutoCartaBridge(workspace_dir=str(root), db_path=str(db),
                           compiled_root=str(compiled),
                           exports_root=str(root / "exports"))


def _cmyk_tif(path, color):
    icc, _ = IP.load_icc_bytes("fogra39")
    arr = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    arr[:, :] = color
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF",
                                      dpi=(300, 300), icc_profile=icc)
    return str(path)


def _setup_two_templates(tmp_path, tag):
    root = tmp_path / tag
    compiled = root / "compiled"
    compiled.mkdir(parents=True)
    db = root / "db.sqlite"
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("ZAC", "Zacatlán")
        variant_id = repo.ensure_variant(brand_id, "Puebla", "Puebla")
        repo.conn.commit()
    finally:
        repo.close()

    specs = (("Desayunos Impares", ("Pag 1", "Pag 3")),
             ("Desayunos Pares", ("Pag 2", "Pag 4")))
    tids = []
    conn = sqlite3.connect(str(db))
    try:
        for name, page_names in specs:
            cur = conn.execute(
                "INSERT INTO templates(brand_id,variant_id,menu_type,name,"
                "metadata_json,created_at) VALUES(?,?,?,?,?,datetime('now'))",
                (brand_id, variant_id, "desayunos", name, "{}"))
            tid = int(cur.lastrowid)
            tids.append(tid)
            mdir = compiled / str(tid)
            mdir.mkdir()
            pages = []
            for pname in page_names:
                bg = _cmyk_tif(mdir / ("%s.tif" % pname.replace(" ", "")),
                               PAGE_COLORS[pname])
                pages.append({
                    "name": pname, "slug": pname.lower().replace(" ", ""),
                    "background": os.path.basename(bg),
                    "background_info": {"dpi": 300, "width": WIDTH, "height": HEIGHT},
                    "price_layers": [],
                })
            manifest = {
                "manifest_version": 1, "source": None,
                "template": {"id": tid, "variant_id": variant_id},
                "dpi": 300, "width": WIDTH, "height": HEIGHT,
                "slug": name.lower().replace(" ", "_"), "pages": pages,
            }
            (mdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        conn.commit()
    finally:
        conn.close()
    return _bridge(root, db, compiled), tids, "Puebla"


def _files_of_type(res, kind):
    return [f for f in res["files"] if f["type"] == kind]


# --------------------------------------------------------------------------- #
# Project folder import                                                       #
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(not os.path.isdir(REAL_ROOT), reason="MVP Zacatlán no disponible")
def test_scan_real_zacatan_project_folder(tmp_path):
    bridge = _bridge(tmp_path / "ws", tmp_path / "db.sqlite", tmp_path / "compiled")
    res = bridge.scan_project_folder(REAL_ROOT)
    assert res["ok"] is True, res
    assert res["root"] == os.path.abspath(REAL_ROOT)
    assert res["suggested_brand"] == "Zacatlán"
    assert len(res["designs"]) == 5, res["designs"]
    assert len(res["xlsx"]) == 2, res["xlsx"]

    inferred = {}
    for d in res["designs"]:
        assert d["file_path"] and d["file_name"] and d["rel_path"]
        assert d["size_mb"] > 0
        inferred[d["file_name"]] = d["menu_type"]
    assert inferred == {
        "Carta Bebidas 2027 Zacatlán-MVP.tif": "bebidas",
        "Carta Comidas 2027 Zacatlán (Impares)-MVP-001.tif": "comidas",
        "Carta Comidas 2027 Zacatlán (Pares)-MVP.tif": "comidas",
        "Carta Desayunos 2027 Zacatlán (Impares)-MVP.tif": "desayunos",
        "Carta Desayunos 2027 Zacatlán (Pares)-MVP.tif": "desayunos",
    }, inferred
    assert {x["file_name"] for x in res["xlsx"]} == {
        "PRECIOS_2027_ZACATLAN_COMIDAS.xlsx",
        "PRECIOS_2027_ZACATLAN_DESAYUNOS.xlsx",
    }


def test_scan_project_folder_ignores_temp_files_and_infers_from_subfolder(tmp_path):
    root = tmp_path / "Bebidas Project"
    (root / "Desayuno").mkdir(parents=True)
    (root / "Cena").mkdir()
    (root / ".git").mkdir()
    (root / "__pycache__").mkdir()
    (root / "Bebidas").mkdir()
    for rel in ("Desayuno/carta.tif", "Cena/carta.psd", "Bebidas/carta.ai",
                "Desayuno/~$carta.tif", "Desayuno/.hidden.tif",
                "Desayuno/carta.tif.crdownload", "Desayuno/carta.tif.tmp"):
        (root / rel).write_bytes(b"x")
    for rel in ("Resumen_Cambios.xlsx", "~$PRECIOS.xlsx", "PRECIOS.xlsx"):
        (root / rel).write_bytes(b"x")
    (root / ".git" / "ignored.psd").write_bytes(b"x")
    (root / "__pycache__" / "ignored.psd").write_bytes(b"x")

    bridge = _bridge(tmp_path / "ws", tmp_path / "db.sqlite", tmp_path / "compiled")
    res = bridge.scan_project_folder(str(root))
    assert res["ok"] is True, res
    assert res["suggested_brand"] == "Bebidas Project"
    assert [(d["rel_path"], d["menu_type"]) for d in res["designs"]] == [
        (os.path.join("Bebidas", "carta.ai"), "bebidas"),
        (os.path.join("Cena", "carta.psd"), "cenas"),
        (os.path.join("Desayuno", "carta.tif"), "desayunos"),
    ], res["designs"]
    assert [x["file_name"] for x in res["xlsx"]] == ["PRECIOS.xlsx"]
    assert bridge.scan_project_folder(str(root / "no_existe"))["ok"] is False


# --------------------------------------------------------------------------- #
# Export "Ajustes adicionales"                                                #
# --------------------------------------------------------------------------- #
def test_export_separate_odd_even_into_menu_folders(tmp_path):
    bridge, tids, category = _setup_two_templates(tmp_path, "separate")
    res = bridge.export_formats(
        tids, category,
        formats={"jpg": True, "pdf_cmyk": True,
                 "organize_by_menu": True, "odd_even_mode": "separate"})
    assert res["ok"] is True, res

    desayunos = os.path.join(res["out_dir"], "Desayunos")
    for parity, expected in (("Impares", (1, 3)), ("Pares", (2, 4))):
        folder = os.path.join(desayunos, parity)
        assert os.path.isdir(folder), res["files"]
        jpg_nums = sorted(
            int(m.group(1))
            for f in _files_of_type(res, "review_jpg")
            if os.path.dirname(f["path"]) == folder
            for m in [re.search(r"Pag_(\d+)", os.path.basename(f["path"]))] if m)
        assert jpg_nums == list(expected), (parity, jpg_nums)
        pdfs = [f for f in _files_of_type(res, "print_pdf")
                if os.path.dirname(f["path"]) == folder]
        assert len(pdfs) == 1, (parity, pdfs)
        with pymupdf.open(pdfs[0]["path"]) as doc:
            assert len(doc) == 2


def test_export_interleave_merges_odd_even_into_one_ordered_pdf(tmp_path):
    bridge, tids, category = _setup_two_templates(tmp_path, "interleave")
    res = bridge.export_formats(
        tids, category,
        formats={"jpg": True, "pdf_cmyk": True, "icc_profile": "original",
                 "organize_by_menu": True, "odd_even_mode": "interleave"})
    assert res["ok"] is True, res

    desayunos = os.path.join(res["out_dir"], "Desayunos")
    pdfs = _files_of_type(res, "print_pdf")
    assert len(pdfs) == 1, res["files"]
    assert os.path.dirname(pdfs[0]["path"]) == desayunos, pdfs[0]
    with pymupdf.open(pdfs[0]["path"]) as doc:
        assert len(doc) == 4

    jpgs = {}
    for f in _files_of_type(res, "review_jpg"):
        assert os.path.dirname(f["path"]) == desayunos, f
        m = re.search(r"Pag_(\d+)", os.path.basename(f["path"]))
        assert m, f
        jpgs[int(m.group(1))] = f["path"]
    assert sorted(jpgs) == [1, 2, 3, 4], sorted(jpgs)

    with pymupdf.open(pdfs[0]["path"]) as doc:
        for page_no in (1, 2, 3, 4):
            pix = doc[page_no - 1].get_pixmap(dpi=36, alpha=False)
            off = ((pix.height // 2) * pix.width + pix.width // 2) * pix.n
            pdf_rgb = tuple(pix.samples[off:off + 3])
            with Image.open(jpgs[page_no]) as jpg:
                jpg_rgb = jpg.convert("RGB").getpixel((jpg.width // 2, jpg.height // 2))
            assert all(abs(a - b) <= 40 for a, b in zip(pdf_rgb, jpg_rgb)), \
                (page_no, pdf_rgb, jpg_rgb)


# --------------------------------------------------------------------------- #
# Sucursales / ciudades como variantes distintas                              #
# --------------------------------------------------------------------------- #
def _menu_inspected(text="Platillo Uno $100\r"):
    seg = {"start": 0, "end": len(text), "font_name": "ArialMT", "font_size": 40.0,
           "leading": 48.0, "auto_leading": True, "substring": text}
    layer = {
        "index": 0, "name": text.strip(), "path": "Pag 1 / items",
        "visible": True, "effective_visible": True,
        "bbox": {"top": 100, "left": 100, "bottom": 160, "right": 700},
        "text": {"text": text, "transform": [1, 0, 0, 1, 100, 100],
                 "engine": {"style_runs": [seg], "paragraph_runs": []}},
    }
    return {
        "file": "carta.tif", "filename": "carta.tif",
        "width": 800, "height": 1000, "dpi": 300.0,
        "layers": [layer], "text_layers": [layer],
        "groups": [{"path": "Pag 1", "name": "Pag 1", "visible": True}],
        "artboards": [], "smart_objects": [], "warnings": [], "errors": [],
        "format": "TIFF",
    }


def test_scan_project_folder_separates_sibling_city_variants(tmp_path):
    root = tmp_path / "Sucursales"
    for city in ("Puebla", "Teziutlán"):
        (root / city / "Comidas").mkdir(parents=True)
        (root / city / "Comidas" / "carta.tif").write_bytes(b"x")
        (root / city / "Comidas" / "PRECIOS.xlsx").write_bytes(b"x")

    bridge = _bridge(tmp_path / "ws", tmp_path / "db.sqlite", tmp_path / "compiled")
    res = bridge.scan_project_folder(str(root))
    assert res["ok"] is True, res
    assert res["variants"] == ["Puebla", "Teziutlán"], res
    assert {(d["variant_name"], d["menu_type"]) for d in res["designs"]} == {
        ("Puebla", "comidas"), ("Teziutlán", "comidas")}, res["designs"]
    assert {x["variant_name"] for x in res["xlsx"]} == {"Puebla", "Teziutlán"}, res["xlsx"]


def test_scan_project_folder_single_city_keeps_general_variant(tmp_path):
    root = tmp_path / "Puebla"
    (root / "Comidas").mkdir(parents=True)
    (root / "Comidas" / "carta.tif").write_bytes(b"x")
    (root / "carta_bebidas.tif").write_bytes(b"x")

    bridge = _bridge(tmp_path / "ws", tmp_path / "db.sqlite", tmp_path / "compiled")
    res = bridge.scan_project_folder(str(root))
    assert res["ok"] is True, res
    assert res["variants"] == [], res
    assert [d["variant_name"] for d in res["designs"]] == [None, None], res["designs"]


def _hidden_page_inspect(pages):
    """Maestro con roots de pagina OCULTOS (como artboards de Photoshop)."""
    groups, layers = [], []
    for root, dishes in pages:
        groups.append({"path": root, "visible": False})
        for dish in dishes:
            layers.append({"path": f"{root} / {dish}",
                           "text": {"contents": f"{dish} $100"}})
    return {"groups": groups, "layers": layers, "artboards": []}


def test_hidden_named_page_roots_are_detected():
    from autocarta import onboarding

    for roots in (("Frente", "Vuelta"),
                  ("Mesa de trabajo 1", "Artboard 2")):
        insp = _hidden_page_inspect(
            [(r, ("Platillo Uno", "Platillo Dos")) for r in roots])
        pages = onboarding._group_pages(insp)
        assert [p[0] for p in pages] == list(roots), pages
        assert [len(p[1]) for p in pages] == [2, 2], pages


def test_scan_project_folder_cocteleria_is_bebidas_not_variant(tmp_path):
    root = tmp_path / "MVC"
    for city in ("Puebla",):
        (root / city / "Comidas").mkdir(parents=True)
        (root / city / "Comidas" / "carta.tif").write_bytes(b"x")
    (root / "Coctelería").mkdir()
    (root / "Coctelería" / "carta.tif").write_bytes(b"x")
    (root / "Respaldo" / "Comidas").mkdir(parents=True)
    (root / "Respaldo" / "Comidas" / "carta.tif").write_bytes(b"x")
    (root / "03_entregas").mkdir()
    (root / "03_entregas" / "carta.psd").write_bytes(b"x")

    bridge = _bridge(tmp_path / "ws", tmp_path / "db.sqlite", tmp_path / "compiled")
    res = bridge.scan_project_folder(str(root))
    assert res["ok"] is True, res
    assert res["variants"] == ["Puebla"], res
    assert [(d["rel_path"], d["menu_type"], d["variant_name"])
            for d in res["designs"]] == [
        (os.path.join("Coctelería", "carta.tif"), "bebidas", None),
        (os.path.join("Puebla", "Comidas", "carta.tif"), "comidas", "Puebla"),
    ], res["designs"]


def test_commit_batch_creates_one_variant_per_city(tmp_path, monkeypatch):
    from autocarta import onboarding

    monkeypatch.setattr(onboarding, "inspect_file", lambda p: _menu_inspected())
    bridge = _bridge(tmp_path / "ws", tmp_path / "db.sqlite", tmp_path / "compiled")
    files = []
    for city in ("Puebla", "Teziutlán"):
        f = tmp_path / "in" / city / "carta.tif"
        f.parent.mkdir(parents=True)
        f.write_bytes(b"x")
        files.append({"file_path": str(f), "file_name": "carta.tif",
                      "menu_type": "comidas", "variant_name": city})

    res = bridge.commit_design_import_batch(None, {
        "brand_name": "MVC", "primary_category": "General", "files": files})
    assert res["ok"] is True, res
    assert res["variants"] == ["Puebla", "Teziutlán"], res
    assert res["primary_category"] == "Puebla"

    repo = CatalogRepository(str(tmp_path / "db.sqlite"))
    try:
        brand_id = repo.conn.execute("SELECT id FROM brands").fetchone()["id"]
        codes = [r["code"] for r in repo.conn.execute(
            "SELECT code FROM variants WHERE brand_id=? ORDER BY code", (brand_id,))]
        assert codes == ["Puebla", "Teziutlán"], codes
        per_variant = repo.conn.execute(
            "SELECT v.code AS code, COUNT(t.id) AS n FROM templates t "
            "JOIN variants v ON v.id=t.variant_id WHERE t.brand_id=? GROUP BY v.code",
            (brand_id,)).fetchall()
        assert {r["code"]: r["n"] for r in per_variant} == {
            "Puebla": 1, "Teziutlán": 1}, per_variant
    finally:
        repo.close()


def test_import_reuses_variant_ignoring_accents(tmp_path, monkeypatch):
    from autocarta import onboarding

    monkeypatch.setattr(onboarding, "inspect_file", lambda p: _menu_inspected())
    db = tmp_path / "db.sqlite"
    for tag in ("sin_acento", "con_acento"):
        (tmp_path / "in" / tag).mkdir(parents=True)
        (tmp_path / "in" / tag / "carta.tif").write_bytes(b"x")

    for tag, name in (("sin_acento", "Teziutlan"), ("con_acento", "Teziutlán")):
        imp = onboarding.import_new_design_file(
            str(tmp_path / "in" / tag / "carta.tif"), str(db),
            brand_name="MVC", category_name=name, menu_type="comidas",
            compiled_root=str(tmp_path / "compiled"))
        assert imp["ok"] is True, imp

    repo = CatalogRepository(str(db))
    try:
        rows = repo.conn.execute("SELECT code FROM variants ORDER BY id").fetchall()
        assert [r["code"] for r in rows] == ["Teziutlan"], rows
    finally:
        repo.close()


# --------------------------------------------------------------------------- #
# Sucursales con el MISMO nombre de archivo (carta.psd)                       #
# --------------------------------------------------------------------------- #
def test_sibling_templates_same_filename_get_separate_compiled_dirs(tmp_path):
    from autocarta import onboarding

    compiled = tmp_path / "compiled"
    compiled.mkdir(parents=True)
    db = tmp_path / "db.sqlite"
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("MVC", "MVC")
        variant_id = repo.ensure_variant(brand_id, "Puebla", "Puebla")
        repo.conn.commit()
    finally:
        repo.close()

    tids = []
    conn = sqlite3.connect(str(db))
    try:
        for city in ("Puebla", "Teziutlán"):
            cur = conn.execute(
                "INSERT INTO templates(brand_id,variant_id,menu_type,name,"
                "metadata_json,created_at) VALUES(?,?,?,?,?,datetime('now'))",
                (brand_id, variant_id, "comidas", "carta.psd", "{}"))
            tid = int(cur.lastrowid)
            tids.append(tid)
            out_dir = onboarding.compiled_template_dir(compiled, "carta", tid)
            os.makedirs(out_dir, exist_ok=True)
            bg = _cmyk_tif(os.path.join(out_dir, "pag1_bg.tif"), (10, 200, 200, 0))
            manifest = {
                "manifest_version": 1,
                "generated_by": "autocarta.onboarding",
                "template": {"id": tid, "name": "carta.psd",
                             "variant_id": variant_id, "city": city},
                "dpi": 300, "width": WIDTH, "height": HEIGHT,
                "pages": [{"name": "Pag 1", "slug": "pag1",
                           "background": os.path.basename(bg),
                           "background_info": {"dpi": 300, "width": WIDTH,
                                               "height": HEIGHT},
                           "price_layers": []}],
            }
            with open(os.path.join(out_dir, "manifest.json"), "w",
                      encoding="utf-8") as fh:
                json.dump(manifest, fh)
        conn.commit()
    finally:
        conn.close()

    bridge = _bridge(tmp_path / "ws", db, compiled)
    resolved = {}
    for tid in tids:
        path, data = bridge._find_manifest(tid)
        assert path is not None, tid
        assert int(data["template"]["id"]) == tid, data["template"]
        resolved[tid] = os.path.basename(os.path.dirname(path))
    assert resolved == {tids[0]: "carta", tids[1]: "carta_t%d" % tids[1]}, resolved

    # Ninguna sucursal pisa el manifest de la otra.
    for tid in tids:
        with open(compiled / resolved[tid] / "manifest.json", encoding="utf-8") as fh:
            assert int(json.load(fh)["template"]["id"]) == tid


# --------------------------------------------------------------------------- #
# Archivo aplanado / rasterizado: aviso claro en espanol                      #
# --------------------------------------------------------------------------- #
def _flattened_inspect(name="aplanado.tif"):
    return {"file": name, "filename": name, "width": 800, "height": 1000,
            "dpi": 300.0, "layers": [], "text_layers": [], "groups": [],
            "artboards": [], "smart_objects": [], "warnings": [], "errors": [],
            "format": "TIFF"}


def test_analyze_flattened_file_warns_no_editable_text(tmp_path, monkeypatch):
    from autocarta import onboarding

    flat = _flattened_inspect()
    monkeypatch.setattr(onboarding, "inspect_file", lambda p: flat)
    target = tmp_path / "in" / "aplanado.tif"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")

    res = onboarding.analyze_design_file(str(target))
    assert res["ok"] is True, res
    assert res["prices_count"] == 0, res
    assert onboarding._WARN_NO_TEXT_LAYERS in res["warnings"], res["warnings"]

    imp = onboarding.import_new_design_file(
        str(target), str(tmp_path / "db.sqlite"), brand_name="MVC",
        category_name="Puebla", menu_type="comidas", compiled_root=None,
        inspected_cache=flat)
    assert imp["ok"] is True, imp
    assert onboarding._WARN_NO_TEXT_LAYERS in imp["warnings"], imp["warnings"]
