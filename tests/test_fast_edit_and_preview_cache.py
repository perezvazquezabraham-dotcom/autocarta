from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

from PIL import Image
import pytest

from autocarta import preview_engine as PE
from autocarta.db import migrations
from autocarta.db.repository import CatalogRepository
from autocarta.db.schema import init_db
from autocarta.exporter import icc_profiles as IP
from autocarta.inspector import fonts_check
from autocarta.webview_bridge import AutoCartaBridge

NOW = "2026-11-26T00:00:00+00:00"


@lru_cache(maxsize=1)
def _font_name():
    installed = fonts_check.scan_installed_fonts()
    name = next((item.get("postscript") for item in installed.get("fonts") or []
                 if item.get("postscript") and os.path.isfile(str(item.get("file") or ""))), None)
    if not name:
        pytest.skip("sin fuentes instaladas para renderizar texto")
    return str(name)


def _insert_slot(conn, template_id, slot_key, page_name, layer_index, product_id, text):
    conn.execute(
        "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,layer_path,"
        "token_start,token_end,amount_start,amount_end,original_token,original_amount,"
        "layer_text_sha256,matched_dish_text,product_id,price_label,status,bbox_json,updated_at)"
        " VALUES(?,?,?,?,?,0,4,1,4,?,?,?,?,?, 'default','auto_matched',?,?)",
        (template_id, slot_key, page_name, layer_index, "Pag %s / Precios" % page_name[-1],
         text, text[1:], hashlib.sha256((text + "\r").encode()).hexdigest(),
         "Platillo %s" % product_id, product_id, json.dumps({"line_y": 60}), NOW))


def _layer(layer_index, page_number, product_id, price):
    text = "$%s\r" % price
    return {
        "layer_index": layer_index, "layer_path": "Pag %s / Precios" % page_number,
        "layer_name": "Precios", "visible": True, "text": text,
        "slots": [{
            "slot_key": "snapshot-%s" % product_id, "page_name": "Pag %s" % page_number,
            "layer_index": layer_index, "layer_path": "Pag %s / Precios" % page_number,
            "layer_name": "Precios", "layer_visible": True, "line_index": 0,
            "token_start": 0, "token_end": len(text) - 1, "amount_start": 1,
            "amount_end": len(text) - 1, "prefix": "$", "original_token": text[:-1],
            "original_amount": str(price), "suffix": "", "product_id": None,
            "price_label": "default", "status": "auto_matched",
            "matched_dish_text": "Platillo %s" % product_id,
            "layer_text_sha256": hashlib.sha256((text + "\r").encode()).hexdigest(),
        }],
        "bbox": {"left": 20, "top": 20, "right": 220, "bottom": 90},
        "transform": [1.0, 0.0, 0.0, 1.0, 20.0, 60.0],
        "style_runs": [{
            "start": 0, "end": len(text), "font_name": _font_name(),
            "font_size": 24.0, "leading": 28.0, "tracking": 0,
            "fill_color": {"Type": 1, "Values": [1.0, 0.0, 0.0, 0.0]},
        }],
        "paragraph_runs": [{"start": 0, "end": len(text), "justification": "left"}],
        "calibration": {}, "composite_inpaint": False,
    }


@pytest.fixture
def project(tmp_path):
    workspace = tmp_path / "ws"
    data = workspace / "data"
    package = workspace / "compiled" / "demo"
    data.mkdir(parents=True)
    package.mkdir(parents=True)
    db_path = data / "autocarta.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        init_db(conn)
        conn.execute("INSERT INTO brands(id,code,name,created_at) VALUES(1,'MVC','MVC',?)", (NOW,))
        conn.execute("INSERT INTO variants(id,brand_id,code,name) VALUES(1,1,'General','General')")
        conn.execute(
            "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,file_name,metadata_json,created_at)"
            " VALUES(1,1,1,'comidas','Demo','demo.tif',?,?)",
            (json.dumps({"compiled_manifest": "demo/manifest.json"}), NOW))
        for product_id, price in ((101, 100), (102, 200), (103, 300)):
            conn.execute(
                "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,display_name,"
                "created_at,updated_at) VALUES(?,1,'comidas',?,?,?,?,?)",
                (product_id, "Pag 1" if product_id != 103 else "Pag 2",
                 "producto-%s" % product_id, "Producto %s" % product_id, NOW, NOW))
            conn.execute(
                "INSERT INTO product_prices(product_id,variant_id,price_label,current_price,"
                "raw_excel_price,final_price,active_in_variant,updated_at) VALUES(?,1,'default',?,?,?,1,?)",
                (product_id, price, price, price, NOW))
        _insert_slot(conn, 1, "p1-a", "Pag 1", 7, 101, "$100")
        _insert_slot(conn, 1, "p1-b", "Pag 1", 8, 102, "$200")
        _insert_slot(conn, 1, "p2-a", "Pag 2", 17, 103, "$300")
        conn.commit()
    finally:
        conn.close()

    pages = []
    for number, product_id, price, layer_index in ((1, 101, 100, 7), (2, 103, 300, 17)):
        background = package / ("pag%s_bg.tif" % number)
        Image.new("RGB", (240, 320), "white").save(
            background, format="TIFF", dpi=(300, 300), icc_profile=IP.get_srgb_icc_bytes())
        pages.append({
            "name": "Pag %s" % number, "slug": "pag%s" % number,
            "background": background.name, "shared_background": False,
            "background_info": {"width": 240, "height": 320, "dpi": 300.0,
                                "color_mode": "RGB"},
            "price_layers": [_layer(layer_index, number, product_id, price)],
        })
    manifest = {
        "manifest_version": 1, "generated_by": "autocarta.exporter.native_compositor",
        "template": {"id": 1, "name": "Demo", "file_name": "demo.tif"},
        "width": 240, "height": 320, "dpi": 300.0, "color_mode": "RGB", "pages": pages,
    }
    (package / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    bridge = AutoCartaBridge(workspace_dir=str(workspace), db_path=str(db_path),
                             compiled_root=str(workspace / "compiled"),
                             exports_root=str(workspace / "exports"))
    bridge._hot_connections = True
    yield bridge, db_path
    bridge.close()
    PE.wait_prewarm(timeout=5.0)


def _prices(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return dict(conn.execute("SELECT product_id,final_price FROM product_prices"))
    finally:
        conn.close()


def test_light_edit_has_one_select_and_no_page_map(project, monkeypatch):
    bridge, _db_path = project
    repo = bridge._repo()
    repo.close()
    assert bridge.edit_cell(101, 1, "105", light=True)["ok"]
    monkeypatch.setattr(bridge, "_page_map", lambda *_args, **_kwargs: pytest.fail("page_map llamado"))
    statements = []
    edit_repo = bridge._edit_repository()
    edit_repo.conn.set_trace_callback(statements.append)
    started = time.perf_counter()
    result = bridge.edit_cell(101, 1, "111", light=True)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    assert result["ok"], result
    assert result["product_id"] == 101 and result["variant_id"] == 1
    assert result["price_cents"] == 11100 and result["formatted"] == "111"
    assert result["old_price_cents"] == 10500 and result["old_formatted"] == "105"
    assert result["changed"] is True and result["batch_id"] is not None
    assert elapsed_ms < 5.0, elapsed_ms
    assert sum(statement.lstrip().upper().startswith("SELECT") for statement in statements) == 1


def test_apply_cell_updates_is_one_undo_batch_and_rolls_back_errors(project):
    bridge, db_path = project
    backups = Path(db_path).parent.parent / "backups"
    before_backups = set(backups.glob("*.sqlite"))
    result = bridge.apply_cell_updates([
        {"product_id": 101, "variant_id": 1, "raw_value": "111"},
        {"product_id": 102, "variant_id": 1, "price_cents": 22200},
    ], note="Fórmula Hoja")
    assert result["ok"] and result["updated_count"] == 2, result
    assert result["results"][0]["changed"] and result["results"][1]["changed"]
    assert _prices(db_path) == {101: "111", 102: "222", 103: "300"}
    conn = sqlite3.connect(db_path)
    try:
        history = conn.execute("SELECT COUNT(*) FROM price_history WHERE batch_id=?",
                               (result["batch_id"],)).fetchone()[0]
    finally:
        conn.close()
    assert history == 2
    assert set(backups.glob("*.sqlite")) == before_backups
    assert bridge.undo_last_batch()["rolled_back"] == result["batch_id"]
    assert _prices(db_path) == {101: "100", 102: "200", 103: "300"}
    assert bridge.redo_last_batch()["redone"] == result["batch_id"]
    assert _prices(db_path) == {101: "111", 102: "222", 103: "300"}
    conn = sqlite3.connect(db_path)
    try:
        batches = conn.execute("SELECT COUNT(*) FROM change_batches").fetchone()[0]
    finally:
        conn.close()

    failed = bridge.apply_cell_updates([
        {"product_id": 101, "variant_id": 1, "raw_value": "333"},
        {"product_id": 999, "variant_id": 1, "raw_value": "444"},
    ])
    assert failed["ok"] is False
    assert _prices(db_path) == {101: "111", 102: "222", 103: "300"}
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM change_batches").fetchone()[0] == batches
    finally:
        conn.close()


def test_schema_cache_survives_reopen_and_detects_replacement(tmp_path, monkeypatch):
    db_path = tmp_path / "schema.sqlite"
    calls = []
    original = migrations.migrate

    def counted(conn, *args, **kwargs):
        calls.append(1)
        return original(conn, *args, **kwargs)

    monkeypatch.setattr(migrations, "migrate", counted)
    CatalogRepository(db_path).close()
    CatalogRepository(db_path).close()
    assert len(calls) == 1
    replacement = tmp_path / "replacement.sqlite"
    CatalogRepository(replacement).close()
    os.replace(replacement, db_path)
    CatalogRepository(db_path).close()
    assert len(calls) == 3  # archivo original + reemplazo + ruta reemplazada


def test_preview_cache_hit_page_isolation_and_immutable_original(project):
    bridge, _db_path = project
    first = bridge.render_preview(1, "General", "pag1")
    assert first["ok"], first
    started = time.perf_counter()
    hit = bridge.render_preview(1, "General", "pag1")
    hit_ms = (time.perf_counter() - started) * 1000.0
    assert hit["ok"] and hit["cache_hit"] is True
    assert hit["image_data_uri"] == first["image_data_uri"]
    assert hit_ms < 5.0, hit_ms

    page2 = bridge.render_preview(1, "General", "pag2")
    assert page2["ok"]
    assert bridge.edit_cell(101, 1, "111", light=True)["ok"]
    page2_after = bridge.render_preview(1, "General", "pag2")
    assert page2_after["ok"] and page2_after["cache_hit"] is True
    assert page2_after["image_data_uri"] == page2["image_data_uri"]
    page1_after = bridge.render_preview(1, "General", "pag1")
    assert page1_after["ok"] and page1_after["cache_hit"] is False
    assert page1_after["fast_path"] is True
    assert page1_after["image_data_uri"] != first["image_data_uri"]

    original = bridge.render_preview(1, "General", "pag1", show_original=True)
    assert original["ok"]
    assert bridge.edit_cell(101, 1, "122", light=True)["ok"]
    original_after = bridge.render_preview(1, "General", "pag1", show_original=True)
    assert original_after["ok"] and original_after["cache_hit"] is True
    assert original_after["image_data_uri"] == original["image_data_uri"]


def test_apply_cell_updates_accepts_product_price_id(project):
    bridge, db_path = project
    conn = sqlite3.connect(db_path)
    try:
        ppids = [
            row[0] for row in conn.execute(
                "SELECT id FROM product_prices ORDER BY product_id"
            ).fetchall()
        ]
    finally:
        conn.close()
    result = bridge.apply_cell_updates([
        {"product_price_id": ppids[0], "product_id": None, "variant_id": None, "raw_value": "145"},
        {"product_price_id": ppids[1], "raw_value": "255"},
    ], note="Fórmula con product_price_id")
    assert result["ok"] and result["updated_count"] == 2, result
    assert [r["product_price_id"] for r in result["results"]] == ppids[:2]
    assert _prices(db_path) == {101: "145", 102: "255", 103: "300"}


def test_batch_update_jsx_handles_duplicate_sibling_groups():
    jsx_path = (
        Path(__file__).resolve().parents[1]
        / "autocarta" / "engines" / "jsx" / "batch_update.jsx"
    )
    src = jsx_path.read_text(encoding="utf-8")
    assert "function childSetsByName(" in src
    assert "function resolveContainersAndLeaf(" in src
    assert "resolveContainersAndLeaf(doc, layerPath)" in src
