from __future__ import annotations

import base64
from collections import Counter
from functools import lru_cache
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile

from PIL import Image
import pytest

from autocarta import preview_engine as PE
from autocarta import webview_bridge as WB
from autocarta.db.dedupe import dedupe_price_section_products
from autocarta.db.schema import init_db
from autocarta.exporter import icc_profiles as IP
from autocarta.inspector import fonts_check

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT.parent / "01_AUTOCARTA_APP"
NOW = "2026-11-26T00:00:00+00:00"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@lru_cache(maxsize=1)
def _font_name():
    installed = fonts_check.scan_installed_fonts()
    name = next((font.get("postscript") for font in installed.get("fonts") or []
                 if font.get("postscript") and os.path.isfile(str(font.get("file") or ""))), None)
    if not name:
        pytest.skip("sin fuentes instaladas para renderizar texto")
    return str(name)


def _insert_template(conn, template_id, variant_id, menu, name, manifest):
    conn.execute(
        "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,file_name,metadata_json,created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (template_id, 1, variant_id, menu, name, name,
         json.dumps({"compiled_manifest": manifest}), NOW),
    )


def _insert_product(conn, product_id, section, canonical_name, portion="1pz"):
    conn.execute(
        "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,display_name,portion,"
        "created_at,updated_at) VALUES(?,1,'desayunos',?,?,?,?,?,?)",
        (product_id, section, canonical_name, canonical_name.title(), portion, NOW, NOW),
    )


def _insert_price(conn, product_id, variant_id, price, label="default"):
    cursor = conn.execute(
        "INSERT INTO product_prices(product_id,variant_id,price_label,current_price,raw_excel_price,"
        "final_price,active_in_variant,updated_at) VALUES(?,?,?,?,?,?,1,?)",
        (product_id, variant_id, label, price, price, price, NOW),
    )
    return int(cursor.lastrowid)


def _insert_slot(conn, template_id, slot_key, page_name, product_id, layer_index=7):
    cursor = conn.execute(
        "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,layer_path,"
        "token_start,token_end,amount_start,amount_end,original_token,original_amount,"
        "layer_text_sha256,matched_dish_text,product_id,price_label,status,bbox_json,updated_at)"
        " VALUES(?,?,?,?,?,0,4,1,4,'$100','100',?,?,?, 'default','auto_matched',?,?)",
        (template_id, slot_key, page_name, layer_index, "Pag 1 / Precios",
         hashlib.sha256(b"$100\r").hexdigest(), "Muffin tradicional", product_id,
         json.dumps({"line_y": 60}), NOW),
    )
    return int(cursor.lastrowid)


def _preview_project(tmp_path):
    workspace = tmp_path / "ws"
    data = workspace / "data"
    data.mkdir(parents=True)
    db_path = data / "autocarta.sqlite"
    compiled = workspace / "compiled"
    package = compiled / "ug_28"
    package.mkdir(parents=True)
    conn = sqlite3.connect(db_path)
    try:
        init_db(conn)
        conn.execute("INSERT INTO brands(id,code,name,created_at) VALUES(1,'UG','U.G',?)", (NOW,))
        conn.execute(
            "INSERT INTO variants(id,brand_id,code,name) VALUES(1,1,'U.G','U.G')"
        )
        name = "Cartas Desayunos 2027 UG (IMPARES)-MVP.tif"
        _insert_template(conn, 28, 1, "desayunos", name, "ug_28/manifest.json")
        _insert_product(conn, 101, "Pag 1", "muffin tradicional")
        price_id = _insert_price(conn, 101, 1, "100")
        _insert_slot(conn, 28, "28:pag1:precio", "Pag 1", 101)
        conn.commit()
    finally:
        conn.close()

    background = package / "pag1_bg.tif"
    Image.new("RGB", (240, 320), "white").save(
        background, format="TIFF", dpi=(300, 300), icc_profile=IP.get_srgb_icc_bytes()
    )
    text = "$100\r"
    manifest_slot = {
        "slot_key": "snapshot-price", "page_name": "Pag 1", "layer_index": 7,
        "layer_path": "Pag 1 / Precios", "layer_name": "Precios", "layer_visible": True,
        "line_index": 0, "token_start": 0, "token_end": 4, "amount_start": 1,
        "amount_end": 4, "prefix": "$", "original_token": "$100",
        "original_amount": "100", "suffix": "", "product_id": None,
        "price_label": "default", "status": "auto_matched",
        "matched_dish_text": "Muffin tradicional",
        "layer_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }
    layer = {
        "layer_index": 7, "layer_path": "Pag 1 / Precios", "layer_name": "Precios",
        "visible": True, "text": text, "slots": [manifest_slot],
        "bbox": {"left": 20, "top": 20, "right": 220, "bottom": 80},
        "transform": [1.0, 0.0, 0.0, 1.0, 20.0, 60.0],
        "style_runs": [{
            "start": 0, "end": len(text), "font_name": _font_name(),
            "font_size": 24.0, "leading": 28.0, "tracking": 0,
            "fill_color": {"Type": 1, "Values": [1.0, 0.0, 0.0, 0.0]},
        }],
        "paragraph_runs": [{"start": 0, "end": len(text), "justification": "left"}],
        "calibration": {"first_baseline_dy": 0.0, "size_ratio": 1.0},
        "composite_inpaint": False,
    }
    manifest = {
        "manifest_version": 1,
        "generated_by": "autocarta.exporter.template_compiler",
        "template": {"id": 999, "name": name, "file_name": name},
        "width": 240, "height": 320, "dpi": 300.0, "color_mode": "RGB",
        "pages": [{
            "name": "Pag 1", "slug": "pag1", "background": background.name,
            "shared_background": False,
            "background_info": {"width": 240, "height": 320, "dpi": 300.0,
                                "color_mode": "RGB"},
            "price_layers": [layer],
        }],
    }
    manifest_path = package / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    bridge = WB.AutoCartaBridge(
        workspace_dir=str(workspace), db_path=str(db_path), compiled_root=str(compiled),
        exports_root=str(workspace / "exports"),
    )
    return bridge, db_path, manifest_path, price_id


def test_orphan_manifest_rebind_persists_atomically_and_bulk_render_changes(
        tmp_path, monkeypatch):
    bridge, db_path, manifest_path, price_id = _preview_project(tmp_path)
    original_replace = os.replace
    replacements = []

    def tracked_replace(source, target):
        source_path = Path(source)
        assert source_path.parent == manifest_path.parent
        assert source_path.is_file()
        replacements.append((source_path, Path(target)))
        return original_replace(source, target)

    monkeypatch.setattr(WB.os, "replace", tracked_replace)
    path, manifest = bridge._find_manifest(28)
    assert Path(path) == manifest_path
    assert manifest["template"]["id"] == 28
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["template"]["id"] == 28
    assert any(target == manifest_path for _source, target in replacements)
    assert not list(manifest_path.parent.glob(".manifest-*.tmp"))

    before = bridge.render_preview(28, "U.G", "pag1")
    assert before["ok"], before
    edited = bridge.bulk_edit_cells([price_id], "+10%")
    assert edited["ok"] and edited["changed"] == 1, edited
    after = bridge.render_preview(28, "U.G", "pag1")
    assert after["ok"], after
    assert after["changed_count"] >= 1
    assert after["image_data_uri"] != before["image_data_uri"]
    wrong = PE.render_page_preview(
        str(manifest_path), str(db_path), 1, "pag1",
        price_overrides={101: "999"}, template_id_override=28, prewarm=False,
    )
    assert wrong["ok"] and wrong["image_data_uri"] != after["image_data_uri"]
    guides = bridge.get_guides(28, "pag1")
    assert guides["ok"], guides
    PE.wait_prewarm(timeout=5.0)


def test_template_override_renders_when_manifest_disk_is_read_only(tmp_path, monkeypatch):
    bridge, db_path, manifest_path, price_id = _preview_project(tmp_path)

    def deny_temp(*_args, **_kwargs):
        raise PermissionError("disco de solo lectura")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", deny_temp)
    path, manifest = bridge._find_manifest(28)
    assert Path(path) == manifest_path
    assert manifest["template"]["id"] == 28
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["template"]["id"] == 999
    assert bridge.edit_cell(price_id, "110")["ok"]
    old = PE.render_page_preview(str(manifest_path), str(db_path), 1, "pag1", prewarm=False)
    assert old["ok"], old
    rendered = bridge.render_preview(28, "U.G", "pag1")
    assert rendered["ok"], rendered
    assert rendered["changed_count"] >= 1
    assert rendered["image_data_uri"] != old["image_data_uri"]
    PE.wait_prewarm(timeout=5.0)


def _dedupe_project(tmp_path):
    db_path = tmp_path / "catalog.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        init_db(conn)
        conn.execute("INSERT INTO brands(id,code,name,created_at) VALUES(1,'MVC','MVC',?)", (NOW,))
        conn.executemany(
            "INSERT INTO variants(id,brand_id,code,name) VALUES(?,1,?,?)",
            [(1, "U.G", "U.G"), (2, "U.P", "U.P"), (3, "Ingles", "Ingles"),
             (4, "Zacatlan", "Zacatlan")],
        )
        _insert_template(conn, 10, 1, "desayunos", "UG Impares", "ug/manifest.json")
        _insert_template(conn, 11, 4, "desayunos", "Zacatlan", "zac/manifest.json")
        _insert_product(conn, 101, "$49 $56 $49 $49 IND $149", "muffin tradicional", "1PZ")
        _insert_product(conn, 102, "$47 $56 $49 $49 $37 IND $128", "muffin tradicional", "1pz")
        price_ids = [
            _insert_price(conn, 101, 1, "49"), _insert_price(conn, 101, 2, "56"),
            _insert_price(conn, 102, 3, "47"), _insert_price(conn, 102, 4, "37"),
        ]
        slot_ids = [
            _insert_slot(conn, 10, "ug:muffin", "Página 2", 101),
            _insert_slot(conn, 11, "zac:muffin", "Pag 02", 102),
            _insert_slot(conn, 11, "zac:muffin:extra", "Pag 2", 102),
        ]
        conn.executemany(
            "INSERT INTO price_bindings(template_id,product_id,price_label,metadata_json)"
            " VALUES(?,?,'default','{}')",
            [(10, 101), (11, 102)],
        )
        conn.execute(
            "CREATE TABLE extra_product_refs(product_id INTEGER REFERENCES products(id)"
            " ON DELETE CASCADE, note TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO extra_product_refs(product_id,note) VALUES(102,'conservar')")
        conn.execute(
            "INSERT INTO change_batches(id,source_type,description,created_at)"
            " VALUES(1,'import','fixture',?)", (NOW,),
        )
        for price_id, product_id, variant_id, price in (
                (price_ids[0], 101, 1, "49"), (price_ids[1], 101, 2, "56"),
                (price_ids[2], 102, 3, "47"), (price_ids[3], 102, 4, "37")):
            state = json.dumps({"product_id": product_id, "variant_id": variant_id,
                                "price_label": "default", "final_price": price})
            conn.execute(
                "INSERT INTO price_history(batch_id,product_price_id,old_price,new_price,"
                "change_type,before_state,after_state,created_at) VALUES(1,?,'40',?,'increased',?,?,?)",
                (price_id, price, state, state, NOW),
            )
        conn.commit()
    finally:
        conn.close()
    return db_path, price_ids, slot_ids


def _price_counter(conn):
    rows = conn.execute(
        "SELECT pp.id,pp.variant_id,pp.price_label,pp.current_price,pp.raw_excel_price,"
        "pp.final_price,pp.cost_amount,pp.cost_pct,pp.increment_pct,pp.active_in_variant,"
        "pp.updated_at,p.canonical_name FROM product_prices pp"
        " JOIN products p ON p.id=pp.product_id"
    )
    return Counter(tuple(row) for row in rows)


def _slot_counter(conn):
    rows = conn.execute(
        "SELECT bs.*,p.canonical_name FROM blueprint_slots bs"
        " JOIN products p ON p.id=bs.product_id"
    )
    return Counter(tuple(value for key, value in zip(row.keys(), row) if key != "product_id")
                   for row in rows)


def test_dedupe_dry_run_merge_prices_slots_history_and_idempotence(tmp_path):
    db_path, price_ids, slot_ids = _dedupe_project(tmp_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        before_dump = "\n".join(conn.iterdump())
        before_prices = _price_counter(conn)
        before_slots = _slot_counter(conn)
    finally:
        conn.close()

    dry = dedupe_price_section_products(str(db_path), dry_run=True)
    assert dry["ok"], dry
    assert dry["merged_products"] == 1
    assert dry["cleaned_sections"] == 2
    assert dry["moved_prices"] == 2
    assert dry["moved_slots"] == 2
    assert dry["details"][0]["pairs"] == [{"loser_id": 102, "survivor_id": 101}]
    conn = sqlite3.connect(db_path)
    try:
        assert "\n".join(conn.iterdump()) == before_dump
    finally:
        conn.close()

    result = subprocess.run(
        [sys.executable, "-m", "autocarta.db.dedupe", "--db", str(db_path), "--dry-run"],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
        creationflags=NO_WINDOW, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["merged_products"] == 1

    merged = dedupe_price_section_products(str(db_path))
    assert merged == dry
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        survivor = conn.execute("SELECT * FROM products WHERE id=101").fetchone()
        assert survivor["section"] == "Pag 2"
        assert conn.execute("SELECT COUNT(*) FROM products WHERE id=102").fetchone()[0] == 0
        prices = conn.execute("SELECT * FROM product_prices ORDER BY id").fetchall()
        assert {row["id"] for row in prices} == set(price_ids)
        assert {row["product_id"] for row in prices} == {101}
        assert {row["final_price"] for row in prices} == {"49", "56", "47", "37"}
        assert _price_counter(conn) == before_prices
        assert _slot_counter(conn) == before_slots
        assert {row[0] for row in conn.execute("SELECT id FROM blueprint_slots")} == set(slot_ids)
        assert conn.execute(
            "SELECT COUNT(*) FROM blueprint_slots WHERE product_id=101"
        ).fetchone()[0] == 3
        assert conn.execute(
            "SELECT COUNT(*) FROM price_bindings WHERE product_id=101"
        ).fetchone()[0] == 2
        assert conn.execute(
            "SELECT product_id FROM extra_product_refs"
        ).fetchone()[0] == 101
        history = conn.execute("SELECT * FROM price_history").fetchall()
        assert {row["product_price_id"] for row in history} == set(price_ids)
        assert all(json.loads(row["after_state"])["product_id"] == 101 for row in history)
    finally:
        conn.close()

    again = dedupe_price_section_products(str(db_path))
    assert again["ok"]
    assert again["merged_products"] == 0
    assert again["cleaned_sections"] == 0
    assert again["moved_prices"] == 0
    assert again["moved_slots"] == 0


def test_dedupe_prefers_clean_survivor_and_normalizes_page_label(tmp_path):
    db_path, price_ids, slot_ids = _dedupe_project(tmp_path)
    conn = sqlite3.connect(db_path)
    try:
        _insert_product(conn, 103, "Página 2", "muffin tradicional", "1pz")
        conn.commit()
    finally:
        conn.close()

    report = dedupe_price_section_products(str(db_path))
    assert report["ok"], report
    assert report["merged_products"] == 2
    assert report["cleaned_sections"] == 2
    assert report["moved_prices"] == 4
    assert report["moved_slots"] == 3
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT section FROM products WHERE id=103").fetchone()[0] == "Pag 2"
        assert conn.execute(
            "SELECT COUNT(*) FROM products WHERE id IN (101,102)"
        ).fetchone()[0] == 0
        assert {row[0] for row in conn.execute("SELECT DISTINCT product_id FROM product_prices")} == {103}
        assert {row[0] for row in conn.execute("SELECT DISTINCT product_id FROM blueprint_slots")} == {103}
        assert {row[0] for row in conn.execute("SELECT id FROM product_prices")} == set(price_ids)
        assert {row[0] for row in conn.execute("SELECT id FROM blueprint_slots")} == set(slot_ids)
    finally:
        conn.close()


def test_batch_edit_methods_work_with_lazy_modules(tmp_path, monkeypatch):
    bridge, _db_path, _manifest_path, price_id = _preview_project(tmp_path)
    for attribute, module_name, global_name in (
            ("json", "json", "json"), ("re", "re", "re"),
            ("sqlite3", "sqlite3", "sqlite3"),
            ("spreadsheet", "autocarta.spreadsheet", "spreadsheet")):
        monkeypatch.setattr(WB, attribute, WB._LazyModule(module_name, global_name))

    edited = bridge.edit_cell(price_id, "110")
    assert edited["ok"] and edited["new_price"] == "110", edited
    bulk = bridge.bulk_edit_cells([price_id], "+10%")
    assert bulk["ok"] and bulk["changed"] == 1, bulk
    filled = bridge.fill_down_cells("=B1*1.10", [price_id])
    assert filled["ok"] and filled["items"], filled
    pasted = bridge.apply_paste([
        {"valid": True, "product_price_id": price_id, "new_price": "200"},
    ])
    assert pasted["ok"] and pasted["applied"] == 1, pasted
    conn = sqlite3.connect(bridge.db_path)
    try:
        assert conn.execute(
            "SELECT final_price FROM product_prices WHERE id=?", (price_id,)
        ).fetchone()[0] == "200"
    finally:
        conn.close()


@pytest.fixture
def app_copy_tmp():
    with tempfile.TemporaryDirectory(prefix="autocarta_v191_") as tmp:
        yield Path(tmp)


def _copy_app_database(tmp_path):
    source = APP / "data" / "autocarta.sqlite"
    if not source.is_file():
        pytest.skip("falta la copia local 01_AUTOCARTA_APP")
    workspace = tmp_path / "app_copy"
    data = workspace / "data"
    data.mkdir(parents=True)
    db_path = data / "autocarta.sqlite"
    src = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    dst = sqlite3.connect(db_path)
    try:
        row = src.execute(
            "SELECT metadata_json FROM templates WHERE id=28"
        ).fetchone()
        if row is None:
            pytest.skip(
                "01_AUTOCARTA_APP ya no tiene el template 28 "
                "(la BD de U.G se retiró de la copia local)"
            )
        src.backup(dst)
        metadata = json.loads(row[0])
    finally:
        dst.close()
        src.close()
    relative = metadata.get("compiled_manifest")
    if not relative or not (APP / "compiled" / Path(relative).parent / "manifest.json").is_file():
        pytest.skip("el template 28 de 01_AUTOCARTA_APP no tiene compiled/ en disco")
    return workspace, db_path, relative


def test_real_ug_bulk_edit_changes_preview_immediately(app_copy_tmp):
    workspace, db_path, relative_manifest = _copy_app_database(app_copy_tmp)
    compiled = workspace / "compiled"
    package = Path(relative_manifest).parent
    shutil.copytree(APP / "compiled" / package, compiled / package)
    bridge = WB.AutoCartaBridge(
        workspace_dir=str(workspace), db_path=str(db_path), compiled_root=str(compiled),
        exports_root=str(workspace / "exports"),
    )
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT pp.id,pp.final_price,pp.current_price FROM product_prices pp"
            " JOIN variants v ON v.id=pp.variant_id"
            " JOIN blueprint_slots bs ON bs.product_id=pp.product_id"
            " WHERE bs.template_id=28 AND v.code='U.G' AND pp.active_in_variant=1"
            " AND (pp.final_price IS NOT NULL OR pp.current_price IS NOT NULL) ORDER BY pp.id"
        ).fetchall()
        price_ids = [row[0] for row in rows]
        before_prices = {row[0]: row[1] or row[2] for row in rows}
    finally:
        conn.close()
    assert price_ids

    before = bridge.render_preview(28, "U.G", "pag1")
    assert before["ok"], before
    PE.wait_prewarm(timeout=10.0)
    edited = bridge.bulk_edit_cells(price_ids, "+10%")
    assert edited["ok"] and edited["changed"] > 0, edited
    after = bridge.render_preview(28, "U.G", "pag1")
    assert after["ok"], after
    assert after["image_data_uri"] != before["image_data_uri"]
    conn = sqlite3.connect(db_path)
    try:
        after_prices = dict(conn.execute(
            "SELECT id,final_price FROM product_prices WHERE id IN (%s)"
            % ",".join("?" for _ in price_ids), price_ids,
        ))
    finally:
        conn.close()
    assert all(after_prices[price_id] != before_prices[price_id] for price_id in price_ids)
    assert json.loads((compiled / relative_manifest).read_text(encoding="utf-8"))[
        "template"]["id"] == 28
    PE.wait_prewarm(timeout=10.0)


def test_real_database_dedupe_merges_exactly_six_without_losing_prices_or_slots(app_copy_tmp):
    _workspace, db_path, _relative_manifest = _copy_app_database(app_copy_tmp)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        dirty = [dict(row) for row in conn.execute("SELECT * FROM products")
                 if re.search(r"\$\s*\d", row["section"] or "")]
        if not dirty:
            # La BD real ya fue limpiada en producción: verificar idempotencia (0 cambios).
            res = dedupe_price_section_products(str(db_path))
            assert res["ok"] is True
            assert res["merged_products"] == 0
            assert res["cleaned_sections"] == 0
            return
        groups = {}
        for product in dirty:
            groups.setdefault(product["canonical_name"], []).append(int(product["id"]))
        duplicates = {name: ids for name, ids in groups.items() if len(ids) > 1}
        assert set(duplicates) == {
            "hot cakes", "muffin tradicional", "muffin de chocolate",
            "panaderia tradicional", "panaderia gourmet", "espagueti xex",
        }
        dirty_ids = [int(product["id"]) for product in dirty]
        loser_ids = sorted(product_id for ids in duplicates.values()
                           for product_id in ids if product_id != min(ids))
        marks = ",".join("?" for _ in dirty_ids)
        price_rows = conn.execute(
            "SELECT pp.*,p.canonical_name FROM product_prices pp"
            " JOIN products p ON p.id=pp.product_id WHERE p.id IN (%s)" % marks, dirty_ids,
        ).fetchall()
        slot_rows = conn.execute(
            "SELECT bs.*,p.canonical_name FROM blueprint_slots bs"
            " JOIN products p ON p.id=bs.product_id WHERE p.id IN (%s)" % marks, dirty_ids,
        ).fetchall()
        price_ids = [row["id"] for row in price_rows]
        slot_ids = [row["id"] for row in slot_rows]
        before_prices = Counter(
            tuple(value for key, value in zip(row.keys(), row) if key != "product_id")
            for row in price_rows
        )
        before_slots = Counter(
            tuple(value for key, value in zip(row.keys(), row) if key != "product_id")
            for row in slot_rows
        )
        expected_moved_prices = conn.execute(
            "SELECT COUNT(*) FROM product_prices WHERE product_id IN (%s)"
            % ",".join("?" for _ in loser_ids), loser_ids,
        ).fetchone()[0]
        expected_moved_slots = conn.execute(
            "SELECT COUNT(*) FROM blueprint_slots WHERE product_id IN (%s)"
            % ",".join("?" for _ in loser_ids), loser_ids,
        ).fetchone()[0]
    finally:
        conn.close()

    dry = dedupe_price_section_products(str(db_path), dry_run=True)
    assert dry["ok"], dry
    assert dry["merged_products"] == 6
    assert dry["cleaned_sections"] == len(dirty)
    assert dry["moved_prices"] == expected_moved_prices
    assert dry["moved_slots"] == expected_moved_slots
    expected_pairs = {(loser, min(ids)) for ids in duplicates.values()
                      for loser in ids if loser != min(ids)}
    actual_pairs = {(pair["loser_id"], pair["survivor_id"])
                    for detail in dry["details"] for pair in detail.get("pairs", [])}
    assert actual_pairs == expected_pairs

    merged = dedupe_price_section_products(str(db_path))
    assert merged == dry
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert not [row for row in conn.execute("SELECT section FROM products")
                    if re.search(r"\$\s*\d", row["section"] or "")]
        price_marks = ",".join("?" for _ in price_ids)
        slot_marks = ",".join("?" for _ in slot_ids)
        after_prices = Counter(
            tuple(value for key, value in zip(row.keys(), row) if key != "product_id")
            for row in conn.execute(
                "SELECT pp.*,p.canonical_name FROM product_prices pp"
                " JOIN products p ON p.id=pp.product_id WHERE pp.id IN (%s)" % price_marks,
                price_ids,
            )
        )
        after_slots = Counter(
            tuple(value for key, value in zip(row.keys(), row) if key != "product_id")
            for row in conn.execute(
                "SELECT bs.*,p.canonical_name FROM blueprint_slots bs"
                " JOIN products p ON p.id=bs.product_id WHERE bs.id IN (%s)" % slot_marks,
                slot_ids,
            )
        )
        assert after_prices == before_prices
        assert after_slots == before_slots
        for ids in duplicates.values():
            survivor_id = min(ids)
            assert conn.execute(
                "SELECT COUNT(*) FROM products WHERE id=?", (survivor_id,)
            ).fetchone()[0] == 1
            assert all(conn.execute(
                "SELECT COUNT(*) FROM products WHERE id=?", (product_id,)
            ).fetchone()[0] == 0 for product_id in ids if product_id != survivor_id)
    finally:
        conn.close()

    again = dedupe_price_section_products(str(db_path))
    assert again["ok"]
    assert again["merged_products"] == 0
    assert again["cleaned_sections"] == 0
    assert again["moved_prices"] == 0
    assert again["moved_slots"] == 0
