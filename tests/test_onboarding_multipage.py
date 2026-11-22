"""Pruebas P0: manifest multipagina pag_folders y composite en blanco."""

from __future__ import annotations

import json
import os
import sqlite3

import numpy as np
from PIL import Image

from autocarta import onboarding, preview_engine
from autocarta.webview_bridge import AutoCartaBridge


def _seg(text):
    return {"start": 0, "end": len(text), "font_name": "ArialMT",
            "font_size": 40.0, "leading": 48.0, "auto_leading": True,
            "substring": text}


def _layer(index, page, text, ty):
    return {
        "index": index, "name": text.strip(), "path": "%s / items" % page,
        "visible": True, "effective_visible": True,
        "bbox": {"top": ty, "left": 100, "bottom": ty + 60, "right": 700},
        "text": {"text": text, "transform": [1, 0, 0, 1, 100, ty],
                 "engine": {"style_runs": [_seg(text)], "paragraph_runs": []}},
    }


def _inspected(layers, groups, white=False):
    return {
        "file": "sintetica.tif", "filename": "sintetica.tif",
        "width": 800, "height": 1000, "dpi": 300.0,
        "layers": layers, "text_layers": list(layers),
        "groups": groups, "artboards": [], "smart_objects": [],
        "warnings": [], "errors": [], "format": "TIFF",
        "_blank": white,
    }


def _write_tif(path, blank=False):
    arr = np.zeros((40, 60, 4), dtype=np.uint8)
    if not blank:
        arr[..., 1] = 200
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF")


def test_multipage_pag_folders_manifest_and_template_pages(tmp_path, monkeypatch):
    tif = tmp_path / "desayunos_3pag.tif"
    _write_tif(tif)

    layers, groups = [], []
    for n in (1, 2, 3):
        page = "Pag %d" % n
        groups.append({"path": page, "name": page, "visible": True})
        layers.append(_layer(n - 1, page, "Platillo %d $%d0\r" % (n, n), 100 * n))
    inspected = _inspected(layers, groups)

    monkeypatch.setattr(onboarding, "inspect_file", lambda p: inspected)
    db = str(tmp_path / "catalogo.sqlite")
    compiled = str(tmp_path / "compiled")
    os.makedirs(compiled, exist_ok=True)

    imp = onboarding.import_new_design_file(
        str(tif), db, brand_name="MVC", category_name="Desayunos",
        compiled_root=compiled, inspected_cache=inspected)
    assert imp["ok"] is True, imp
    assert imp["pages_detected"] == 3, imp
    manifest_path = imp["preview_manifest"]
    assert manifest_path and os.path.isfile(manifest_path)

    with open(manifest_path, encoding="utf-8") as fh:
        manifest = json.load(fh)
    assert len(manifest["pages"]) == 3
    assert [p["name"] for p in manifest["pages"]] == ["Pag 1", "Pag 2", "Pag 3"]
    assert [p["slug"] for p in manifest["pages"]] == ["pag1", "pag2", "pag3"]
    assert "preview_note" in manifest
    for page in manifest["pages"]:
        assert len(page["price_layers"]) == 1, page
        for pl in page["price_layers"]:
            assert all(s["page_name"] == page["name"] for s in pl["slots"]), page

    conn = sqlite3.connect(db)
    try:
        meta = json.loads(conn.execute(
            "SELECT metadata_json FROM templates WHERE id=?",
            (imp["template_id"],)).fetchone()[0])
        assert meta["compiled_pages"] == 3
        page_names = [r[0] for r in conn.execute(
            "SELECT DISTINCT page_name FROM blueprint_slots WHERE template_id=? ORDER BY page_name",
            (imp["template_id"],))]
    finally:
        conn.close()
    assert page_names == ["Pag 1", "Pag 2", "Pag 3"], page_names

    bridge = AutoCartaBridge(workspace_dir=str(tmp_path), db_path=db,
                             compiled_root=compiled)
    pages = bridge.get_template_pages(imp["template_id"])
    assert pages["ok"] is True, pages
    assert pages["count"] == 3
    assert len(pages["pages"]) == 3


def test_blank_composite_marks_background_blank_and_warns(tmp_path):
    tif = tmp_path / "composite_blanco.tif"
    _write_tif(tif, blank=True)
    inspected = _inspected([], [])

    status = {}
    _load = onboarding._load_preview_composite(str(tif), inspected, status=status)
    assert _load[0].mode == "CMYK"
    assert status["background_blank"] is True
    assert "no incluye imagen de vista previa" in status["preview_warning"]

    compiled = str(tmp_path / "compiled")
    os.makedirs(compiled, exist_ok=True)
    meta = {}
    manifest_path = onboarding._build_preview_manifest(
        compiled, 42, str(tif),
        {"brand_id": 1, "variant_id": 1, "menu_type": "desayunos"},
        meta, inspected=inspected)
    with open(manifest_path, encoding="utf-8") as fh:
        manifest = json.load(fh)
    assert manifest["background_blank"] is True
    warning = manifest["preview_warning"]
    assert "Maximizar compatibilidad" in warning
    assert "sí se importaron correctamente" in warning
    assert warning in manifest["warnings"]
    assert meta["compiled_pages"] == 1

    bg = os.path.join(os.path.dirname(manifest_path),
                      manifest["pages"][0]["background"])
    assert os.path.isfile(bg)


def test_inpaint_bbox_edge_to_edge_does_not_whiten_image():
    arr = np.empty((10, 10, 4), dtype=np.uint8)
    arr[:] = (10, 20, 30, 40)
    bbox = {"top": 0, "left": 0, "bottom": 10, "right": 10}
    rect = preview_engine._inpaint_composite_bbox(arr, bbox, pad=0)
    assert np.any(arr), "el borde a borde no debe rellenarse con blanco CMYK (0,0,0,0)"
    if rect is not None:
        assert np.all(arr == (10, 20, 30, 40))


def _named_inspected(specs):
    layers, groups = [], []
    for idx, (name, visible) in enumerate(specs):
        groups.append({"path": name, "name": name, "visible": visible})
        layers.append(_layer(idx, name, "Platillo %d $%d0\r" % (idx + 1, idx + 1),
                             100 * (idx + 1)))
    return _inspected(layers, groups)


def test_accented_pag_and_face_roots_no_layer_question(tmp_path, monkeypatch):
    tif = tmp_path / "caras.tif"
    _write_tif(tif)
    specs = [("Pág. 1", True), ("Página 2", False), ("Frente 1", True), ("Reverso", False)]
    inspected = _named_inspected(specs)
    monkeypatch.setattr(onboarding, "inspect_file", lambda p: inspected)

    analysis = onboarding.analyze_design_file(str(tif))
    assert analysis["ok"] is True, analysis
    assert analysis["structure"] == "pag_folders"
    assert analysis["needs_layer_question"] is False, analysis
    assert analysis["suggested_page_mode"] is None, analysis
    assert [r["name"] for r in analysis["root_folders"]] == [s[0] for s in specs]

    compiled = str(tmp_path / "compiled")
    os.makedirs(compiled, exist_ok=True)
    imp = onboarding.import_new_design_file(
        str(tif), str(tmp_path / "catalogo.sqlite"), brand_name="MVC",
        category_name="General", compiled_root=compiled, inspected_cache=inspected)
    assert imp["ok"] is True, imp
    assert imp["pages_detected"] == 4, imp
    assert imp["prices_created"] == 4, imp

    with open(imp["preview_manifest"], encoding="utf-8") as fh:
        manifest = json.load(fh)
    assert [p["name"] for p in manifest["pages"]] == [
        "Pag 1", "Pag 2", "Frente 1", "Reverso"]
    assert "preview_note" in manifest
    for page in manifest["pages"]:
        assert len(page["price_layers"]) == 1, page
    assert len({p["slug"] for p in manifest["pages"]}) == 4


def test_ambiguous_custom_roots_layer_question_and_modes(tmp_path, monkeypatch):
    tif = tmp_path / "cara_a_b.tif"
    _write_tif(tif)
    inspected = _named_inspected([("Cara A", True), ("Cara B", False)])
    monkeypatch.setattr(onboarding, "inspect_file", lambda p: inspected)

    analysis = onboarding.analyze_design_file(str(tif))
    assert analysis["structure"] == "single_page", analysis
    assert analysis["needs_layer_question"] is True, analysis
    assert analysis["suggested_page_mode"] == "root_folders", analysis
    assert {r["name"] for r in analysis["root_folders"]} == {"Cara A", "Cara B"}

    def _import(mode, folders, tag):
        compiled = str(tmp_path / ("compiled_" + tag))
        os.makedirs(compiled, exist_ok=True)
        res = onboarding.import_new_design_file(
            str(tif), str(tmp_path / ("catalogo_%s.sqlite" % tag)),
            brand_name="CARA", category_name="General", compiled_root=compiled,
            inspected_cache=inspected, page_mode=mode, page_folders=folders)
        assert res["ok"] is True, res
        with open(res["preview_manifest"], encoding="utf-8") as fh:
            return json.load(fh), res

    manifest, res = _import("root_folders", ["Cara A", "Cara B"], "roots")
    assert [p["name"] for p in manifest["pages"]] == ["Cara A", "Cara B"]
    assert res["prices_created"] == 2, res
    assert all(len(p["price_layers"]) == 1 for p in manifest["pages"])

    conn = sqlite3.connect(str(tmp_path / "catalogo_roots.sqlite"))
    try:
        meta = json.loads(conn.execute(
            "SELECT metadata_json FROM templates WHERE id=?",
            (res["template_id"],)).fetchone()[0])
    finally:
        conn.close()
    assert meta["page_mode"] == "root_folders"
    assert meta["page_folders"] == ["Cara A", "Cara B"]

    single, _res = _import("single_page", None, "single")
    assert len(single["pages"]) == 1
    assert single["pages"][0]["name"] == "Página 1"


def test_compiler_identify_pages_named_and_explicit():
    from autocarta.exporter import template_compiler as tc

    groups = [
        {"path": "Página 1", "name": "Página 1", "visible": True},
        {"path": "Reverso", "name": "Reverso", "visible": False},
        {"path": "Frente", "name": "Frente", "visible": True},
        {"path": "Viejo 3", "name": "Viejo 3", "visible": True},
        {"path": "Cara A", "name": "Cara A", "visible": True},
    ]
    inspected = {"groups": groups, "layers": []}
    assert tc.identify_pages(inspected) == ["Página 1", "Frente", "Reverso", "Cara A"]
    assert tc.identify_pages(inspected, page_folders=["Cara A", "Frente"]) == [
        "Cara A", "Frente"]
