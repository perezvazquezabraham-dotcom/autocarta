"""P0/P1: exportacion real 300 DPI, respaldo de fuente solo JPG y columnas."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import types

import numpy as np
import pytest
from PIL import Image

from autocarta import onboarding
from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge


def _write_master(path, width, height, font_name):
    arr = np.zeros((height, width, 4), dtype=np.uint8)
    arr[100:min(height, 1000), 200:min(width, 2200)] = (60, 50, 40, 20)
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF", dpi=(300, 300))
    return str(path)


def _inspected(width, height, font_name):
    text = "Platillo Principal $120\r"
    seg = {
        "start": 0, "end": len(text), "font_name": font_name,
        "font_size": 62.5, "leading": 75.0, "auto_leading": True,
        "substring": text,
    }
    layer = {
        "index": 0, "name": text.strip(), "path": "price_layer",
        "visible": True, "effective_visible": True,
        "bbox": {"top": 600, "left": 300, "bottom": 800, "right": 1700},
        "text": {"text": text, "transform": [1, 0, 0, 1, 300, 600],
                 "engine": {"style_runs": [seg], "paragraph_runs": []}},
    }
    return {
        "file": "master.tif", "filename": "master.tif",
        "width": width, "height": height, "dpi": 300.0,
        "layers": [layer], "text_layers": [layer], "groups": [],
        "artboards": [], "smart_objects": [], "warnings": [], "errors": [],
        "format": "TIFF",
    }


def _import(tmp_path, tag, width, height, font_name="ArialMT"):
    master = _write_master(tmp_path / ("master_%s.tif" % tag), width, height, font_name)
    db = str(tmp_path / ("db_%s.sqlite" % tag))
    compiled = str(tmp_path / ("compiled_%s" % tag))
    os.makedirs(compiled, exist_ok=True)
    imp = onboarding.import_new_design_file(
        master, db, brand_name="TEST300", category_name="General",
        menu_type="comidas", compiled_root=compiled,
        inspected_cache=_inspected(width, height, font_name))
    assert imp["ok"] is True, imp
    assert imp["preview_manifest"] and os.path.isfile(imp["preview_manifest"])
    bridge = AutoCartaBridge(workspace_dir=str(tmp_path), db_path=db,
                             compiled_root=compiled,
                             exports_root=str(tmp_path / ("exports_%s" % tag)))
    return bridge, imp, master, width, height


def _rows(db, sql, params=()):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def test_300dpi_import_preflight_and_export_are_full_resolution(tmp_path):
    bridge, imp, master, width, height = _import(tmp_path, "full", 2480, 3508)

    with open(imp["preview_manifest"], encoding="utf-8") as fh:
        preview = json.load(fh)
    assert preview["generated_by"] == "autocarta.onboarding"
    assert preview["source_dpi"] == 300.0
    assert preview["source_width"] == width and preview["source_height"] == height
    assert 0 < preview["preview_scale"] < 1.0
    bg_name = os.path.join(os.path.dirname(imp["preview_manifest"]),
                           preview["pages"][0]["background"])
    with Image.open(bg_name) as bg:
        assert max(bg.size) <= 1600
        assert bg.mode == "CMYK"

    pf = bridge.get_export_preflight([imp["template_id"]], imp["category_code"])
    assert pf["ok"] is True, pf
    assert pf["dpi"] >= 295, pf

    res = bridge.export_formats(
        [imp["template_id"]], imp["category_code"],
        formats={"jpg": True, "pdf_cmyk": True})
    assert res["ok"] is True, res
    assert os.path.isdir(res["out_dir"])
    assert not any(n.startswith("_fullres_") for n in os.listdir(res["out_dir"]))

    pdfs = [f["path"] for f in res["files"] if f["type"] == "print_pdf"]
    jpgs = [f["path"] for f in res["files"] if f["type"] == "review_jpg"]
    assert len(pdfs) == 1 and len(jpgs) == 1, res["files"]

    import pymupdf
    with pymupdf.open(pdfs[0]) as doc:
        assert len(doc) == 1
        box = doc[0].rect
        assert abs(box.width - width * 72.0 / 300.0) < 1.0, box
        assert abs(box.height - height * 72.0 / 300.0) < 1.0, box
    with Image.open(jpgs[0]) as jpg:
        assert jpg.size == (width, height), jpg.size

    assert not any("vista rápida" in str(w) for w in res["warnings"]), res["warnings"]


def test_font_fallback_only_for_quick_review_jpg(tmp_path):
    bridge, imp, _master, width, height = _import(
        tmp_path, "fonts", 1200, 1600, font_name="LemonMilk")

    strict = bridge.export_formats(
        [imp["template_id"]], imp["category_code"],
        formats={"jpg": True, "pdf_cmyk": True, "allow_font_fallback_jpg": True})
    assert strict["ok"] is False, strict
    assert any("LemonMilk" in e for e in strict["errors"]), strict["errors"]

    quick = bridge.export_formats(
        [imp["template_id"]], imp["category_code"],
        formats={"jpg": True, "pdf_cmyk": False, "allow_font_fallback_jpg": True})
    assert quick["ok"] is True, quick
    assert any("fuente de respaldo para: LemonMilk" in w for w in quick["warnings"]), \
        quick["warnings"]
    assert not any(n.startswith("_fullres_") for n in os.listdir(quick["out_dir"]))


def test_rename_and_delete_category_preserve_templates(tmp_path):
    ws = tmp_path
    db = str(ws / "data" / "autocarta.sqlite")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    repo = CatalogRepository(db)
    try:
        brand_id = repo.ensure_brand("HOJA", "Hoja de Calculo")
        variant_ids = {code: repo.ensure_variant(brand_id, code, code)
                       for code in ("Puebla", "Teziutlan", "Unidades")}
        repo.conn.commit()
    finally:
        repo.close()
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=db,
                             compiled_root=str(ws / "compiled"),
                             exports_root=str(ws / "exports"))
    bridge.add_product("HOJA", "comidas", "Cafe", price="10")
    repo = CatalogRepository(db)
    try:
        conn = repo.conn
        batch_id = repo.create_batch("seed", "seed", {})
        pid = conn.execute("SELECT id FROM products LIMIT 1").fetchone()["id"]
        ppid = conn.execute(
            "SELECT id FROM product_prices WHERE product_id=? AND variant_id=?",
            (pid, variant_ids["Teziutlan"])).fetchone()["id"]
        conn.execute(
            "INSERT INTO price_history(batch_id,product_price_id,change_type,new_price,created_at)"
            " VALUES(?,?,?,?,datetime('now'))", (batch_id, ppid, "edited", "11"))
        conn.execute(
            "INSERT INTO menus(variant_id,code,name,created_at)"
            " VALUES(?,?,?,datetime('now'))", (variant_ids["Teziutlan"], "comidas", "Comidas"))
        cur = conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,metadata_json,created_at)"
            " VALUES(?,?,?,?,?,datetime('now'))",
            (brand_id, variant_ids["Teziutlan"], "comidas", "Carta", "{}"))
        template_id = int(cur.lastrowid)
        conn.commit()
    finally:
        repo.close()

    renamed = bridge.rename_category("hoja", "Puebla", "  Puebla Nueva  ")
    assert renamed["ok"] is True, renamed
    assert renamed["category"] == {"id": variant_ids["Puebla"], "code": "Puebla",
                                   "name": "Puebla Nueva"}
    assert _rows(db, "SELECT name FROM variants WHERE id=?",
                 (variant_ids["Puebla"],))[0]["name"] == "Puebla Nueva"
    assert bridge.rename_category("HOJA", "Teziutlan", "puebla nueva")["ok"] is False
    assert bridge.rename_category("HOJA", "Puebla", "  ")["ok"] is False

    deleted = bridge.delete_category("HOJA", "Teziutlan")
    assert deleted == {"ok": True, "deleted_code": "Teziutlan"}
    assert _rows(db, "SELECT * FROM product_prices WHERE variant_id=?",
                 (variant_ids["Teziutlan"],)) == []
    assert _rows(db, "SELECT * FROM price_history WHERE product_price_id=?", (ppid,)) == []
    assert _rows(db, "SELECT * FROM menus WHERE variant_id=?",
                 (variant_ids["Teziutlan"],)) == []
    assert _rows(db, "SELECT variant_id FROM templates WHERE id=?",
                 (template_id,))[0]["variant_id"] == variant_ids["Puebla"]

    assert bridge.delete_category("HOJA", "Unidades")["ok"] is True
    assert bridge.delete_category("HOJA", "Puebla") == {
        "ok": False, "error": "No puedes eliminar la única columna de precios"}
    assert bridge._session_dirty is True


def test_native_drop_hook_forwards_file_paths(tmp_path, monkeypatch):
    executed = []

    class _Event:
        def __init__(self):
            self.handlers = []

        def __iadd__(self, handler):
            self.handlers.append(handler)
            return self

        def fire(self):
            for handler in self.handlers:
                handler()

    class _Document:
        def __init__(self):
            self.handlers = {}

        def on(self, event, handler):
            self.handlers[event] = handler

        def drop(self, payload):
            self.handlers["drop"](payload)

    class _Window:
        def __init__(self):
            self.events = types.SimpleNamespace(loaded=_Event(), closing=_Event())
            self.dom = types.SimpleNamespace(document=_Document())

        def evaluate_js(self, script):
            executed.append(script)

    from autocarta import webview_app

    win = _Window()
    fake = types.ModuleType("webview")
    fake.create_window = lambda *a, **k: win
    fake.start = lambda **k: None
    fake.dom = types.SimpleNamespace(
        DOMEventHandler=lambda callback, prevent_default=False: callback)
    monkeypatch.setitem(sys.modules, "webview", fake)

    rc = webview_app.launch_webview_app(workspace_dir=str(tmp_path),
                                        db_path=str(tmp_path / "db.sqlite"))
    assert rc == 0
    win.events.loaded.fire()
    win.dom.document.drop({"dataTransfer": {
        "files": [{"name": "carta.tif", "pywebviewFullPath": "C:/masters/carta.tif"}]}})
    assert any("__acNativeDropPaths" in js and "C:/masters/carta.tif" in js
               for js in executed), executed


def test_adjust_ranges_clamp_crossings_and_null_tracking(monkeypatch):
    """Regresión Zacatlán MVP: tracking=None y reemplazo que cruza paragraph_run."""
    from autocarta.engines.text_edit import adjust_ranges
    from autocarta.exporter import standalone_exporter as SE

    ranges = [{"from": 0, "to": 12, "tag": "a"}, {"from": 12, "to": 20, "tag": "b"}]
    reps = [{"start": 11, "end": 13, "old": "$5", "new": "$125"}]
    # Modo estricto por defecto sigue lanzando ValueError
    with pytest.raises(ValueError):
        adjust_ranges(ranges, reps)
    # Modo tolerante (export/preview) absorbe el cruce sin abortar
    out = adjust_ranges(ranges, reps, clamp_crossings=True)
    assert out[0]["from"] == 0 and out[0]["to"] == 15
    assert out[1]["from"] == 15 and out[1]["to"] == 22

    # tracking=None no debe lanzar TypeError en _line_layout
    monkeypatch.setattr(SE, "_resolve_font_for_render",
                        lambda _fn: SE._fallback_font_path())
    sr = [{"from": 0, "to": 5, "font_name": "MissingTestFontForFallback",
           "font_size": 18.0, "tracking": None,
           "fill_color": {"Values": [1.0, 0.0, 0.0, 0.0, 1.0]}}]
    pr = [{"from": 0, "to": 5, "justification": "left"}]
    chars, width, max_sz, just = SE._line_layout("$125", 0, sr, pr, 1.0, 1.0)
    assert len(chars) == 4 and width > 0 and max_sz > 0 and just == "left"
