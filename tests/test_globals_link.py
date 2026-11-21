"""Complementos enlazados globales: agrupacion, batch atomico y SO externo.

Ejecutar:  python -m pytest tests/test_globals_link.py -v
"""

from __future__ import annotations

import hashlib
import os
import shutil

import pytest

from autocarta.db.repository import CatalogRepository
from autocarta.globals_link import detect_global_complements, update_global_complement_price

REAL_DB = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "out", "phase2", "mvc_bound.sqlite")


def _build_catalog(tmp_path):
    db = str(tmp_path / "catalogo.sqlite")
    repo = CatalogRepository(db)
    conn = repo.conn
    brand_id = repo.ensure_brand("MVC", "Mi Viejo Cafe")
    variant_id = repo.ensure_variant(brand_id, "Puebla", "Puebla")
    templates = {}
    for page in ("Pag 1", "Pag 2", "Pag 3"):
        cur = conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_name,rel_path,"
            "metadata_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (brand_id, variant_id, "desayunos", "Carta Desayunos %s.tif" % page,
             "Carta Desayunos %s.tif" % page, None, "{}", "2026-01-01T00:00:00+00:00"))
        templates[page] = cur.lastrowid

    def add_product(name, section, price, pages):
        row, _ = repo.get_or_create_product(
            brand_id, "desayunos", section, name.lower(), name.upper(), None)
        price_id = repo.insert_price(
            row["id"], variant_id, "default", current_price=price,
            raw_excel_price=price, final_price=price, active=1)
        for page in pages:
            _add_slot(conn, templates[page], page, row["id"], name, "+$", "+$%s" % price,
                      str(price))
        return row["id"], price_id

    ids = {}
    ids["paquete"] = [add_product("hazlo paquete", "Pag %d" % n, 69, ("Pag %d" % n,))
                      for n in (1, 2, 3)]
    ids["cafe"] = [add_product("cambia tu cafe a lechero", "Bebidas %d" % n, 29,
                               ("Pag %d" % n,)) for n in (1, 2)]
    ids["jugo"] = [add_product("cambia tu jugo a energetico", "Jugos %d" % n, 25,
                               ("Pag %d" % n,)) for n in (2, 3)]
    ids["extra"] = [add_product("extra de jarra individual", "JUGOS", 15, ("Pag 1",))]
    repo.close()
    return db, ids


def _add_slot(conn, template_id, page, product_id, name, prefix, token, amount):
    conn.execute(
        "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,layer_path,"
        "layer_name,token_start,token_end,amount_start,amount_end,prefix,original_token,"
        "original_amount,matched_dish_text,product_id,price_label,status,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (template_id, "%s:%s" % (page, name), page, 1, "Pag/%s" % name,
         "%s +$%s" % (name, amount), 0, len(token), 2, len(token), prefix, token, amount,
         name, product_id, "default", "auto_matched", "2026-01-01T00:00:00+00:00"))
    conn.commit()


def _missing_so(layer_name="Cambia tu jugo a energetico +$25"):
    return {"smart_objects": [{
        "layer_name": layer_name,
        "linked": True,
        "source": "external",
        "linked_filename": "energetico_SO.psd",
        "linked_rel_path": "links/energetico_SO.psd",
    }]}


def _group(detected, key_fragment):
    return next(g for g in detected["groups"] if key_fragment in g["group_key"])


def test_grouping_across_pages_and_exclusions(tmp_path):
    db, ids = _build_catalog(tmp_path)
    detected = detect_global_complements(db, "MVC", "Puebla", "desayunos")
    assert detected["ok"] is True

    paquete = _group(detected, "hazlo paquete")
    assert paquete["page_count"] == 3
    assert len(paquete["pages"]) == 3
    assert paquete["product_ids"] == sorted(pid for pid, _ in ids["paquete"])
    assert paquete["product_price_ids"] == sorted(ppid for _, ppid in ids["paquete"])
    assert paquete["active_price"] == "69"
    assert paquete["link_status"] == "editable_linked_text"
    assert paquete["editable"] is True

    cafe = _group(detected, "cambia tu cafe")
    assert cafe["page_count"] == 2

    excluded = detected["excluded_product_ids"]
    assert paquete["product_ids"][0] in excluded
    assert cafe["product_ids"][0] in excluded
    extra_id = ids["extra"][0][0]
    assert extra_id not in excluded
    assert not any("extra de jarra" in g["group_key"] for g in detected["groups"])


def test_atomic_linked_update_and_rollback(tmp_path):
    db, ids = _build_catalog(tmp_path)
    key = "hazlo paquete|default"
    result = update_global_complement_price(db, key, "MVC", "Puebla", 79)
    assert result["ok"] is True, result
    assert result["group_key"] == key
    assert result["updated_count"] == 3
    assert len(result["pages_affected"]) == 3
    assert set(result["old_prices"].values()) == {"69"}
    assert result["new_price"] == "79"

    batch_id = result["batch_id"]
    repo = CatalogRepository.open_readonly(db)
    try:
        history = repo.conn.execute(
            "SELECT * FROM price_history WHERE batch_id=?", (batch_id,)).fetchall()
        assert len(history) == 3
        ppids = [row[1] for row in repo.conn.execute(
            "SELECT id,final_price FROM product_prices WHERE id IN (%s)" %
            ",".join("?" * 3), [ppid for _, ppid in ids["paquete"]])]
        assert all(price == "79" for price in ppids)
        batch = repo.conn.execute(
            "SELECT source_type FROM change_batches WHERE id=?", (batch_id,)).fetchone()
        assert batch[0] == "global_complement"
    finally:
        repo.close()

    writer = CatalogRepository(db)
    try:
        rollback_id = writer.rollback_batch(batch_id)
        assert rollback_id > batch_id
    finally:
        writer.close()

    repo = CatalogRepository.open_readonly(db)
    try:
        check = repo.conn.execute(
            "SELECT final_price FROM product_prices WHERE id IN (%s)" %
            ",".join("?" * 3), [ppid for _, ppid in ids["paquete"]]).fetchall()
        assert [row[0] for row in check] == ["69", "69", "69"]
    finally:
        repo.close()


def test_missing_external_smart_object_is_blocked(tmp_path):
    db, _ = _build_catalog(tmp_path)
    compiled = tmp_path / "compiled"
    compiled.mkdir()
    layer_records = _missing_so()

    detected = detect_global_complements(db, "MVC", "Puebla", "desayunos",
                                         compiled_root=str(compiled),
                                         layer_records=layer_records)
    group = _group(detected, "cambia tu jugo")
    assert group["link_status"] == "external_smart_object_missing"
    assert group["editable"] is False
    assert "Archivo enlazado externo no encontrado en esta PC" in group["warning"]
    assert "energetico_SO.psd" in group["warning"]
    assert _group(detected, "hazlo paquete")["editable"] is True

    before = CatalogRepository.open_readonly(db)
    try:
        prices = [tuple(r) for r in before.conn.execute(
            "SELECT id,final_price FROM product_prices ORDER BY id")]
        batches = before.conn.execute("SELECT COUNT(*) FROM change_batches").fetchone()[0]
    finally:
        before.close()

    result = update_global_complement_price(
        db, group["group_key"], "MVC", "Puebla", 99,
        compiled_root=str(compiled), layer_records=layer_records)
    assert result["ok"] is False
    assert result["editable"] is False
    assert "energetico_SO.psd" in result["warning"]

    after = CatalogRepository.open_readonly(db)
    try:
        assert [tuple(r) for r in after.conn.execute(
            "SELECT id,final_price FROM product_prices ORDER BY id")] == prices
        assert after.conn.execute("SELECT COUNT(*) FROM change_batches").fetchone()[0] == batches
    finally:
        after.close()


def test_present_external_smart_object_is_editable(tmp_path):
    db, _ = _build_catalog(tmp_path)
    compiled = tmp_path / "compiled"
    linked = compiled / "links"
    linked.mkdir(parents=True)
    (linked / "energetico_SO.psd").write_bytes(b"fake-linked-source")

    detected = detect_global_complements(db, "MVC", "Puebla", "desayunos",
                                         compiled_root=str(compiled),
                                         layer_records=_missing_so())
    group = _group(detected, "cambia tu jugo")
    assert group["link_status"] == "external_smart_object_present"
    assert group["editable"] is True

    result = update_global_complement_price(
        db, group["group_key"], "MVC", "Puebla", 35,
        compiled_root=str(compiled), layer_records=_missing_so())
    assert result["ok"] is True
    assert result["updated_count"] == 2


def test_inspector_style_smart_object_fields_are_detected(tmp_path):
    db, _ = _build_catalog(tmp_path)
    compiled = tmp_path / "compiled"
    compiled.mkdir()
    records = {"smart_objects": [{
        "layer_name": "Cambia tu jugo a energetico +$25",
        "kind": "liFE",
        "smart_object": {"block": "SoLd", "id": "so-1", "linked_hint": "lnk2"},
        "lnk2": {"filename": "jugo_link.psd", "relPath": "links/jugo_link.psd"},
    }]}

    detected = detect_global_complements(db, "MVC", "Puebla", "desayunos",
                                         compiled_root=str(compiled),
                                         layer_records=records)
    group = _group(detected, "cambia tu jugo")
    assert group["link_status"] == "external_smart_object_missing"
    assert "jugo_link.psd" in group["warning"]

    linked = compiled / "links"
    linked.mkdir()
    (linked / "jugo_link.psd").write_bytes(b"fake")
    detected = detect_global_complements(db, "MVC", "Puebla", "desayunos",
                                         compiled_root=str(compiled),
                                         layer_records=records)
    group = _group(detected, "cambia tu jugo")
    assert group["link_status"] == "external_smart_object_present"
    assert group["editable"] is True


def test_menu_type_filter_prevents_cross_menu_slot_leakage(tmp_path):
    """Complements from desayunos must not leak when querying menu_type='comidas'."""
    db, _ = _build_catalog(tmp_path)
    repo = CatalogRepository(db)
    try:
        brand_id = repo.conn.execute("SELECT id FROM brands WHERE code='MVC'").fetchone()[0]
        variant_id = repo.conn.execute("SELECT id FROM variants WHERE brand_id=?", (brand_id,)).fetchone()[0]
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_name,rel_path,"
            "metadata_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (brand_id, variant_id, "comidas", "Carta Comidas Pag 1.tif",
             "Carta Comidas Pag 1.tif", None, "{}", "2026-01-01T00:00:00+00:00"))
        comida_tpl = cur.lastrowid
        row, _ = repo.get_or_create_product(brand_id, "comidas", "SOPAS", "sopa azteca", "SOPA AZTECA", None)
        repo.insert_price(row["id"], variant_id, "default", current_price=95, raw_excel_price=95, final_price=95, active=1)
        _add_slot(repo.conn, comida_tpl, "Pag 1", row["id"], "sopa azteca", "$", "$95", "95")
    finally:
        repo.close()

    comidas = detect_global_complements(db, "MVC", "Puebla", menu_type="comidas")
    assert comidas["ok"] is True
    assert comidas["groups"] == [], f"Desayunos complements leaked into comidas: {comidas['groups']}"

    desayunos = detect_global_complements(db, "MVC", "Puebla", menu_type="desayunos")
    assert desayunos["ok"] is True
    assert len(desayunos["groups"]) == 3


def test_readonly_inspection_of_real_db_copy(tmp_path):
    if not os.path.isfile(REAL_DB):
        pytest.skip("mvc_bound.sqlite no disponible")
    copy = str(tmp_path / "mvc_bound.sqlite")
    shutil.copy2(REAL_DB, copy)
    digest = hashlib.sha256(open(copy, "rb").read()).hexdigest()

    detected = detect_global_complements(copy, "MVC", "Puebla", "desayunos")
    assert detected["ok"] is True
    assert isinstance(detected["groups"], list)
    assert all({"group_key", "pages", "page_count", "product_ids",
                "product_price_ids", "link_status", "editable", "warning"} <= set(g)
               for g in detected["groups"])
    assert hashlib.sha256(open(copy, "rb").read()).hexdigest() == digest
