from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from autocarta.db.schema import init_db
from autocarta.db.unify_variants import (
    _normalize_portion,
    _tokens,
    apply_variant_unifications,
    suggest_variant_unifications,
)
from autocarta.webview_bridge import AutoCartaBridge

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT.parent / "01_AUTOCARTA_APP"
NOW = "2026-11-26T00:00:00+00:00"


def _insert_template(conn, template_id, variant_id, name, manifest=None):
    metadata = {"compiled_manifest": manifest} if manifest else {}
    conn.execute(
        "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,file_name,"
        "metadata_json,created_at) VALUES(?,1,?,'comidas',?,?,?,?)",
        (template_id, variant_id, name, name, json.dumps(metadata), NOW),
    )


def _insert_product(conn, product_id, display_name, page, portion=""):
    conn.execute(
        "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,display_name,"
        "portion,created_at,updated_at) VALUES(?,1,'comidas',?,?,?,?,?,?)",
        (product_id, page, "%s #%s" % (display_name.casefold(), product_id),
         display_name, portion, NOW, NOW),
    )


def _insert_price(conn, product_id, variant_id, price, label="default"):
    cursor = conn.execute(
        "INSERT INTO product_prices(product_id,variant_id,price_label,current_price,"
        "raw_excel_price,final_price,active_in_variant,updated_at)"
        " VALUES(?,?,?,?,?,?,1,?)",
        (product_id, variant_id, label, price, price, price, NOW),
    )
    return int(cursor.lastrowid)


def _insert_slot(conn, template_id, slot_key, page, product_id, y, x, text):
    bbox = {"layer_bbox": {"top": y - 10, "left": x - 10,
                           "bottom": y + 30, "right": x + 10}, "line_y": y}
    cursor = conn.execute(
        "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,layer_path,"
        "token_start,token_end,amount_start,amount_end,original_token,original_amount,"
        "layer_text_sha256,matched_dish_text,product_id,price_label,status,bbox_json,updated_at)"
        " VALUES(?,?,?,1,?,0,4,1,4,'$100','100',?,?,?,'default','auto_matched',?,?)",
        (template_id, slot_key, page, "Pag / %s" % text,
         hashlib.sha256(text.encode("utf-8")).hexdigest(), text, product_id,
         json.dumps(bbox), NOW),
    )
    return int(cursor.lastrowid)


def _write_manifest(conn, compiled, template_id, relative):
    rows = conn.execute(
        "SELECT * FROM blueprint_slots WHERE template_id=? ORDER BY id", (template_id,)
    ).fetchall()
    pages = {}
    for row in rows:
        box = json.loads(row["bbox_json"])["layer_bbox"]
        slot = {"slot_key": row["slot_key"], "bbox": box,
                "product_id": 999999, "page_name": row["page_name"]}
        pages.setdefault(row["page_name"], []).append(slot)
    manifest = {
        "manifest_version": 1,
        "template": {"id": template_id},
        "width": 500, "height": 1000,
        "source_width": 1000, "source_height": 2000,
        "pages": [{"name": name, "slug": name.lower().replace(" ", ""),
                   "price_layers": [{"bbox": slots[0]["bbox"], "slots": slots}]}
                  for name, slots in pages.items()],
    }
    path = compiled / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")


def _project(tmp_path, with_manifest=True):
    workspace = tmp_path / "ws"
    data = workspace / "data"
    compiled = workspace / "compiled"
    data.mkdir(parents=True)
    db_path = data / "autocarta.sqlite"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        init_db(conn)
        conn.execute("INSERT INTO brands(id,code,name,created_at) VALUES(1,'MIVIEJOP','Mi Viejo Pueblito',?)", (NOW,))
        conn.executemany(
            "INSERT INTO variants(id,brand_id,code,name) VALUES(?,1,?,?)",
            [(1, "Inglés", "Inglés"), (2, "U.G", "U.G"), (3, "Zacatlán", "Zacatlán")],
        )
        _insert_template(conn, 1, 1, "English", "en/manifest.json")
        _insert_template(conn, 2, 2, "UG", "ug/manifest.json")
        _insert_template(conn, 3, 3, "Zacatlan", "zac/manifest.json")
        source = [
            (101, "TLALPEÑO BROTH (250 ml)", "Pag 1", 138, 100, 100),
            (102, "MOLE POBLANO CON POLLO (180 g)", "Pag 1", 200, 300, 700),
            (103, "CHOLULA SOUP (250 ml)", "Pag 10", 138, 100, 100),
            (104, "UNMATCHED SOUP (250 ml)", "Pag 2", 120, 100, 100),
        ]
        target = [
            (201, "CALDO TLALPEÑO (250 ml)", "Pag 1", 138, 105, 105),
            (202, "MOLE POBLANO CON POLLO (180 g)", "Pag 1", 201, 305, 705),
            (203, "CHOLULA (250 ml)", "Pag 10", 138, 105, 105),
            (204, "OTHER DISH (250 ml)", "Pag 3", 120, 100, 100),
        ]
        for product_id, name, page, price, y, x in source:
            _insert_product(conn, product_id, name, page)
            _insert_price(conn, product_id, 1, str(price))
            _insert_slot(conn, 1, "en:%s" % product_id, page, product_id, y, x, name)
        for product_id, name, page, price, y, x in target:
            _insert_product(conn, product_id, name, page)
            _insert_price(conn, product_id, 2, str(price))
            _insert_slot(conn, 2, "ug:%s" % product_id, page, product_id, y, x, name)
        _insert_product(conn, 110, "SHARED DISH", "Pag 1")
        _insert_price(conn, 110, 1, "99")
        _insert_price(conn, 110, 2, "99")
        _insert_slot(conn, 1, "en:110", "Pag 1", 110, 500, 100, "SHARED DISH")
        _insert_slot(conn, 2, "ug:110", "Pag 1", 110, 500, 100, "SHARED DISH")
        _insert_product(conn, 301, "ZACATLAN ONLY", "Pag 1")
        _insert_price(conn, 301, 3, "99")
        _insert_slot(conn, 3, "zac:301", "Pag 1", 301, 100, 100, "ZACATLAN ONLY")
        conn.commit()
        if with_manifest:
            _write_manifest(conn, compiled, 1, "en/manifest.json")
            _write_manifest(conn, compiled, 2, "ug/manifest.json")
            _write_manifest(conn, compiled, 3, "zac/manifest.json")
    finally:
        conn.close()
    return workspace, db_path, compiled


@pytest.mark.parametrize("with_manifest", [True, False])
def test_matching_uses_geometry_portion_price_cognates_and_sqlite_fallback(
        tmp_path, with_manifest):
    _workspace, db_path, compiled = _project(tmp_path, with_manifest=with_manifest)
    result = suggest_variant_unifications(
        str(db_path), str(compiled) if with_manifest else None,
        "MIVIEJOP", "comidas", "Inglés", "U.G",
    )
    assert result["ok"]
    assert set(result) == {
        "ok", "brand_code", "menu_type", "source_variant", "target_variant",
        "variants", "candidates", "unmatched_source", "available_targets",
    }
    assert result["source_variant"] == "Inglés"
    assert result["target_variant"] == "U.G"
    assert [item["page_num"] for item in result["candidates"]] == [1, 1, 10]
    pairs = {item["source_product_id"]: item["target_product_id"]
             for item in result["candidates"]}
    assert pairs == {101: 201, 102: 202, 103: 203}
    by_source = {item["source_product_id"]: item for item in result["candidates"]}
    assert by_source[101]["source_portion"] == "250 ml"
    assert by_source[101]["confidence"] == 100
    assert "Cognados: TLALPENO" in by_source[101]["reasons"]
    assert "Misma posición" in by_source[101]["reasons"]
    assert "$138" in by_source[101]["reasons"]
    assert "Precio cercano" in by_source[102]["reasons"]
    assert all(item["auto_checked"] for item in result["candidates"])
    assert result["unmatched_source"] == [{
        "source_product_id": 104,
        "source_name": "UNMATCHED SOUP (250 ml)",
        "source_price": "120",
        "page_name": "Pag 2",
        "page_num": 2,
    }]
    assert {item["product_id"] for item in result["available_targets"]} == {201, 202, 203, 204}
    json.dumps(result)


def test_automatic_variant_selection_prefers_exclusive_source_and_largest_target(tmp_path):
    _workspace, db_path, compiled = _project(tmp_path)
    result = suggest_variant_unifications(
        str(db_path), str(compiled), "MIVIEJOP", "comidas")
    assert result["source_variant"] == "Inglés"
    assert result["target_variant"] == "U.G"


def test_assignment_is_one_to_one_when_two_sources_compete_for_one_target(tmp_path):
    db_path = tmp_path / "conflict.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        init_db(conn)
        conn.execute("INSERT INTO brands(id,code,name,created_at) VALUES(1,'B','Brand',?)", (NOW,))
        conn.executemany(
            "INSERT INTO variants(id,brand_id,code,name) VALUES(?,1,?,?)",
            [(1, "EN", "EN"), (2, "UG", "UG")],
        )
        _insert_template(conn, 1, 1, "EN")
        _insert_template(conn, 2, 2, "UG")
        for product_id, template_id, variant_id, y, canonical in (
                (1, 1, 1, 100, "mole a"), (2, 1, 1, 110, "mole b"),
                (11, 2, 2, 105, "mole c"), (12, 2, 2, 300, "mole d")):
            conn.execute(
                "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
                "display_name,portion,created_at,updated_at)"
                " VALUES(?,1,'comidas','Pag 1',?,'MOLE POBLANO','250 ml',?,?)",
                (product_id, canonical, NOW, NOW),
            )
            _insert_price(conn, product_id, variant_id, "100")
            _insert_slot(conn, template_id, "%s:%s" % (template_id, product_id),
                         "Pag 1", product_id, y, 100, "MOLE POBLANO")
        conn.commit()
    finally:
        conn.close()
    result = suggest_variant_unifications(str(db_path), None, "B", "comidas", "EN", "UG")
    assert [(item["source_product_id"], item["target_product_id"])
            for item in result["candidates"]] == [(1, 11), (2, 12)]
    assert len({item["target_product_id"] for item in result["candidates"]}) == 2


@pytest.mark.parametrize("raw,expected", [
    ("250ml", "250 ml"),
    ("180 g", "180 g"),
    ("3 Pcs", "3 pz"),
    ("for2guests500g", "2 pax + 500 g"),
    ("Para 2 pax - 500g", "2 pax + 500 g"),
])
def test_portion_normalization(raw, expected):
    assert _normalize_portion({"portion": raw, "display_name": "Plato"}) == expected


def test_cognate_tokens_ignore_connectors_and_normalize_accents():
    tokens = _tokens("CALDO TLALPEÑO con pollo and the best 2027")
    assert "tlalpeno" in tokens
    assert "best" in tokens
    assert "2027" not in tokens
    assert not {"con", "and", "the"} & tokens


def _apply_project(tmp_path):
    workspace, db_path, compiled = _project(tmp_path)
    conn = sqlite3.connect(db_path)
    try:
        source_price_id = conn.execute(
            "SELECT id FROM product_prices WHERE product_id=101 AND variant_id=1"
        ).fetchone()[0]
        conn.executemany(
            "INSERT INTO price_bindings(template_id,product_id,price_label,metadata_json)"
            " VALUES(?,?,'default','{}')", [(1, 101), (2, 201)],
        )
        conn.execute(
            "CREATE TABLE extra_product_refs(product_id INTEGER REFERENCES products(id)"
            " ON DELETE CASCADE, note TEXT NOT NULL)"
        )
        conn.executemany("INSERT INTO extra_product_refs(product_id,note) VALUES(?,?)",
                         [(101, "keep source"), (201, "keep target")])
        conn.execute(
            "INSERT INTO change_batches(id,source_type,description,created_at)"
            " VALUES(1,'import','fixture',?)", (NOW,),
        )
        state = json.dumps({"product_id": 101, "variant_id": 1, "final_price": "138"})
        conn.execute(
            "INSERT INTO price_history(batch_id,product_price_id,old_price,new_price,"
            "change_type,before_state,after_state,created_at)"
            " VALUES(1,?,'130','138','increased',?,?,?)",
            (source_price_id, state, state, NOW),
        )
        conn.commit()
    finally:
        conn.close()
    return workspace, db_path, compiled, source_price_id


def test_apply_preserves_price_ids_history_and_english_slot_text_and_is_idempotent(tmp_path):
    _workspace, db_path, _compiled, source_price_id = _apply_project(tmp_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        before_slot = dict(conn.execute("SELECT * FROM blueprint_slots WHERE product_id=101").fetchone())
        before_history = dict(conn.execute("SELECT * FROM price_history").fetchone())
    finally:
        conn.close()
    result = apply_variant_unifications(str(db_path), [
        {"source_product_id": 101, "target_product_id": 201},
        {"source_product_id": 101, "target_product_id": 201},
        {"source_product_id": 101, "target_product_id": 101},
    ])
    assert result == {"ok": True, "merged_count": 1, "moved_prices": 1,
                      "moved_slots": 1, "skipped": 2}
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT 1 FROM products WHERE id=101").fetchone() is None
        price = dict(conn.execute("SELECT * FROM product_prices WHERE id=?", (source_price_id,)).fetchone())
        assert price["product_id"] == 201
        assert price["current_price"] == price["final_price"] == "138"
        slot = dict(conn.execute("SELECT * FROM blueprint_slots WHERE id=?", (before_slot["id"],)).fetchone())
        assert slot["product_id"] == 201
        assert slot["matched_dish_text"] == before_slot["matched_dish_text"]
        assert slot["layer_path"] == before_slot["layer_path"]
        assert slot["original_token"] == before_slot["original_token"]
        assert dict(conn.execute("SELECT * FROM price_history").fetchone()) == before_history
        assert {row[0] for row in conn.execute("SELECT product_id FROM price_bindings")} == {201}
        assert {row[0] for row in conn.execute("SELECT note FROM extra_product_refs")} == {
            "keep source", "keep target"}
    finally:
        conn.close()
    again = apply_variant_unifications(
        str(db_path), [{"source_product_id": 101, "target_product_id": 201}])
    assert again == {"ok": True, "merged_count": 0, "moved_prices": 0,
                     "moved_slots": 0, "skipped": 1}


def test_apply_keeps_conflicting_price_and_rolls_back_everything_on_failure(tmp_path):
    _workspace, db_path, _compiled, _price_id = _apply_project(tmp_path)
    conn = sqlite3.connect(db_path)
    try:
        _insert_price(conn, 101, 2, "999")
        conn.commit()
    finally:
        conn.close()
    conflict = apply_variant_unifications(
        str(db_path), [{"source_product_id": 101, "target_product_id": 201}])
    assert conflict["merged_count"] == 0
    assert conflict["moved_prices"] == 1
    assert conflict["moved_slots"] == 1
    assert conflict["skipped"] == 1
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT 1 FROM products WHERE id=101").fetchone()
        assert conn.execute(
            "SELECT final_price FROM product_prices WHERE product_id=101 AND variant_id=2"
        ).fetchone()[0] == "999"
        assert conn.execute(
            "SELECT final_price FROM product_prices WHERE product_id=201 AND variant_id=2"
        ).fetchone()[0] == "138"
        conn.execute(
            "INSERT INTO extra_product_refs(product_id,note) VALUES(102,'block this merge')"
        )
        conn.execute(
            "CREATE TRIGGER block_product_ref BEFORE UPDATE OF product_id ON extra_product_refs"
            " BEGIN SELECT RAISE(ABORT,'blocked for test'); END"
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(sqlite3.IntegrityError, match="blocked for test"):
        apply_variant_unifications(
            str(db_path), [{"source_product_id": 102, "target_product_id": 202}])
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute(
            "SELECT product_id FROM product_prices WHERE product_id=102 AND variant_id=1"
        ).fetchone()[0] == 102
        assert conn.execute(
            "SELECT product_id FROM blueprint_slots WHERE product_id=102"
        ).fetchone()[0] == 102
        assert conn.execute("SELECT 1 FROM products WHERE id=102").fetchone()
    finally:
        conn.close()


def test_bridge_endpoints_are_guarded_lazy_and_mark_session_dirty(tmp_path):
    workspace, db_path, compiled = _project(tmp_path)
    bridge = AutoCartaBridge(
        workspace_dir=str(workspace), db_path=str(db_path), compiled_root=str(compiled),
        exports_root=str(workspace / "exports"),
    )
    preview = bridge.preview_unify_variants("MIVIEJOP", "comidas", "Inglés", "U.G")
    assert preview["ok"] and preview["candidates"]
    assert not bridge._session_dirty
    pair = preview["candidates"][0]
    applied = bridge.apply_unify_variants("MIVIEJOP", "comidas", [{
        "source_product_id": pair["source_product_id"],
        "target_product_id": pair["target_product_id"],
    }])
    assert applied["ok"] and applied["merged_count"] == 1
    assert bridge._session_dirty
    bridge._session_dirty = False
    again = bridge.apply_unify_variants("MIVIEJOP", "comidas", [{
        "source_product_id": pair["source_product_id"],
        "target_product_id": pair["target_product_id"],
    }])
    assert again["ok"] and again["merged_count"] == 0
    assert not bridge._session_dirty
    invalid = bridge.apply_unify_variants("MIVIEJOP", "comidas", [{}])
    assert invalid["ok"] is False and invalid["error"]
    assert not bridge._session_dirty


def _copy_real_app(tmp_path):
    source = APP / "data" / "autocarta.sqlite"
    if not source.is_file():
        pytest.skip("falta la copia local 01_AUTOCARTA_APP")
    workspace = tmp_path / "app_copy"
    data = workspace / "data"
    data.mkdir(parents=True)
    db_path = data / "autocarta.sqlite"
    source_conn = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    destination = sqlite3.connect(db_path)
    try:
        brand = source_conn.execute(
            "SELECT id FROM brands WHERE code='MIVIEJOP'"
        ).fetchone()
        if brand is None:
            pytest.skip(
                "la marca MIVIEJOP ya no existe en 01_AUTOCARTA_APP "
                "(la copia local se migró a otra marca)"
            )
        source_conn.backup(destination)
        manifests = [row[0] for row in source_conn.execute(
            "SELECT metadata_json FROM templates WHERE brand_id=? AND menu_type='comidas'",
            (brand[0],))]
    finally:
        destination.close()
        source_conn.close()
    compiled = workspace / "compiled"
    for raw in manifests:
        relative = json.loads(raw or "{}").get("compiled_manifest")
        if not relative:
            continue
        source_manifest = APP / "compiled" / relative
        if source_manifest.is_file():
            destination_manifest = compiled / relative
            destination_manifest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_manifest, destination_manifest)
    if not any(compiled.glob("*/manifest.json")):
        pytest.skip(
            "01_AUTOCARTA_APP no tiene manifests compilados de MIVIEJOP/comidas"
        )
    return workspace, db_path, compiled


def test_real_miviejop_english_to_ug_on_temporary_copy(tmp_path):
    workspace, db_path, compiled = _copy_real_app(tmp_path)
    preview = suggest_variant_unifications(
        str(db_path), str(compiled), "MIVIEJOP", "comidas", "Inglés", "U.G")
    assert preview["ok"], preview
    total_source = len(preview["candidates"]) + len(preview["unmatched_source"])
    if total_source != 47:
        pytest.skip(
            f"la copia local 01_AUTOCARTA_APP ya tiene MIVIEJOP comidas unificada "
            f"(pendientes={total_source}, esperado snapshot inicial=47)"
        )
    assert len(preview["candidates"]) == 47
    auto_checked = sum(item["auto_checked"] for item in preview["candidates"])
    assert auto_checked >= 45
    pairs = {item["source_product_id"]: item["target_product_id"]
             for item in preview["candidates"]}
    assert pairs[953] == 789
    assert pairs[954] == 790
    assert pairs[961] == 797
    assert pairs[967] == 803
    assert pairs[968] == 804
    assert pairs[981] == 826
    assert pairs[987] == 837
    assert pairs[993] == 844
    assert pairs[998] == 850
    assert len({item["target_product_id"] for item in preview["candidates"]}) == 47
    print("REAL_MIVIEJOP_EN_UG paired=47 auto_checked=%d" % auto_checked)
    for item in preview["candidates"][:10]:
        print("%s -> %s | %s%% | %s" % (
            item["source_name"], item["target_name"], item["confidence"],
            "; ".join(item["reasons"])))

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        english_text = [tuple(row) for row in conn.execute(
            "SELECT id,matched_dish_text,layer_path,original_token FROM blueprint_slots"
            " WHERE template_id IN (34,35) ORDER BY id")]
        source_price_ids = {row[0] for row in conn.execute(
            "SELECT pp.id FROM product_prices pp JOIN products p ON p.id=pp.product_id"
            " WHERE p.brand_id=4 AND p.menu_type='comidas' AND pp.variant_id=7"
            " AND NOT EXISTS(SELECT 1 FROM product_prices other WHERE other.product_id=p.id"
            " AND other.variant_id=5)")}
        source_slot_ids = {row[0] for row in conn.execute(
            "SELECT bs.id FROM blueprint_slots bs JOIN products p ON p.id=bs.product_id"
            " WHERE p.brand_id=4 AND p.menu_type='comidas' AND bs.template_id IN (34,35)"
            " AND NOT EXISTS(SELECT 1 FROM product_prices other WHERE other.product_id=p.id"
            " AND other.variant_id=5)")}
    finally:
        conn.close()
    manifest_hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest()
                       for path in compiled.glob("*/manifest.json")}
    applied = apply_variant_unifications(str(db_path), [{
        "source_product_id": item["source_product_id"],
        "target_product_id": item["target_product_id"],
    } for item in preview["candidates"]])
    assert applied["ok"]
    assert applied["merged_count"] == 47
    assert applied["moved_prices"] == len(source_price_ids)
    assert applied["moved_slots"] == len(source_slot_ids)
    conn = sqlite3.connect(db_path)
    try:
        assert [tuple(row) for row in conn.execute(
            "SELECT id,matched_dish_text,layer_path,original_token FROM blueprint_slots"
            " WHERE template_id IN (34,35) ORDER BY id")] == english_text
        assert {row[0] for row in conn.execute(
            "SELECT product_id FROM product_prices WHERE id IN (%s)"
            % ",".join("?" for _ in source_price_ids), tuple(source_price_ids))} == {
                item["target_product_id"] for item in preview["candidates"]}
        assert {row[0] for row in conn.execute(
            "SELECT product_id FROM blueprint_slots WHERE id IN (%s)"
            % ",".join("?" for _ in source_slot_ids), tuple(source_slot_ids))} == {
                item["target_product_id"] for item in preview["candidates"]}
    finally:
        conn.close()
    assert {path: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in compiled.glob("*/manifest.json")} == manifest_hashes
