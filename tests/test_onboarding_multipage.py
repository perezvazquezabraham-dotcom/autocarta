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
