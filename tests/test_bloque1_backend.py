from __future__ import annotations

import json
import sqlite3

from autocarta import onboarding
from autocarta.db.schema import init_db
from autocarta.globals_link import detect_global_complements
from autocarta.webview_bridge import AutoCartaBridge


NOW = "2026-11-26T00:00:00+00:00"


def _add_price(conn, product_id, variant_id, label="default", price="100"):
    conn.execute(
        "INSERT INTO product_prices(product_id,variant_id,price_label,current_price,"
        "raw_excel_price,final_price,active_in_variant,updated_at)"
        " VALUES(?,?,?,?,?,?,1,?)",
        (product_id, variant_id, label, price, price, price, NOW),
    )


def _add_slot(conn, template_id, page_name, product_id, text, label="default", y=100):
    token = "$100"
    cur = conn.execute(
        "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,layer_path,"
        "layer_name,line_index,token_start,token_end,amount_start,amount_end,original_token,"
        "original_amount,matched_dish_text,product_id,price_label,bbox_json,updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (template_id, "%s:%s:%s:%s" % (template_id, page_name, product_id, label),
         page_name, int(y), "%s / precio" % page_name, "%s +$100" % text, int(y) // 100,
         0, len(token), 1, len(token), token, "100", text, product_id, label,
         json.dumps({"line_y": y}), NOW),
    )
    return cur.lastrowid


def _write_manifest(compiled_root, relative_path, data):
    path = compiled_root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _build_fixture(tmp_path):
    db_path = tmp_path / "catalog.sqlite"
    compiled_root = tmp_path / "compiled"
    conn = sqlite3.connect(db_path)
    try:
        init_db(conn)
        conn.execute("INSERT INTO brands(id,code,name,created_at) VALUES(1,'MVC','Mi Viejo',?)",
                     (NOW,))
        conn.execute("INSERT INTO brands(id,code,name,created_at) VALUES(2,'OLD','Vieja',?)",
                     (NOW,))
        conn.executemany(
            "INSERT INTO variants(id,brand_id,code,name) VALUES(?,?,?,?)",
            [(1, 1, "Puebla", "Puebla"), (2, 1, "Zacatlán", "Zacatlán"),
             (3, 1, "Teziutlán", "Teziutlán"), (4, 1, "Uber", "Uber"),
             (5, 2, "General", "General")],
        )
        products = [
            (101, 1, "comidas", "CARNES", "arrachera", "Arrachera", "complemento global"),
            (102, 1, "comidas", "BEBIDAS", "cafe lechero", "Café lechero", "complemento global"),
            (201, 1, "comidas", "UNO", "uno", "Uno", None),
            (202, 1, "comidas", "DOS", "dos", "Dos", None),
            (203, 1, "comidas", "DIEZ", "diez", "Diez", None),
            (204, 1, "comidas", "SIN VINCULO", "sin vínculo", "Sin vínculo", None),
            (205, 1, "comidas", "ETIQUETAS", "doble etiqueta", "Doble etiqueta", None),
            (206, 1, "comidas", "$49 $56 $49 $49 IND $149", "seccion sucia",
             "Sección sucia", None),
            (301, 2, "desayunos", "Pag 1", "hazlo paquete", "Hazlo paquete", None),
            (302, 2, "desayunos", "Pag 2", "hazlo paquete", "Hazlo paquete", None),
        ]
        conn.executemany(
            "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,display_name,"
            "notes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            [(pid, brand, menu, section, canonical, display, notes, NOW, NOW)
             for pid, brand, menu, section, canonical, display, notes in products],
        )
        for variant_id in (1, 2, 3, 4):
            _add_price(conn, 101, variant_id)
        for product_id in (102, 201, 202, 203, 204, 205, 206):
            _add_price(conn, product_id, 1)
        _add_price(conn, 205, 1, "individual", "100")
        _add_price(conn, 205, 1, "paquete", "180")
        _add_price(conn, 301, 5)
        _add_price(conn, 302, 5)
        templates = [
            (10, 1, 1, "comidas", "Carta Puebla", "v1/manifest.json"),
            (20, 1, 2, "comidas", "Carta Zacatlán", "v2/manifest.json"),
            (30, 1, 3, "comidas", "Carta Teziutlán", "v3/manifest.json"),
            (40, 1, 4, "comidas", "Carta Uber", "v4/manifest.json"),
            (50, 2, None, "desayunos", "Carta Vieja", None),
        ]
        for template_id, brand_id, variant_id, menu, name, manifest in templates:
            metadata = json.dumps({"compiled_manifest": manifest}) if manifest else "{}"
            conn.execute(
                "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,file_name,"
                "metadata_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (template_id, brand_id, variant_id, menu, name, name + ".tif", metadata, NOW),
            )
        slot_ids = {}
        slot_ids["uno"] = _add_slot(conn, 10, "Pag 1", 201, "Uno", y=300)
        slot_ids["dos"] = _add_slot(conn, 10, "Página 2", 202, "Dos", y=100)
        slot_ids["diez"] = _add_slot(conn, 10, "Pag 10", 203, "Diez", y=100)
        slot_ids["individual"] = _add_slot(conn, 10, "Pag 1", 205, "Doble etiqueta",
                                            "individual", y=100)
        slot_ids["paquete"] = _add_slot(conn, 10, "Pag 1", 205, "Doble etiqueta",
                                         "paquete", y=200)
        slot_ids["sucio"] = _add_slot(conn, 10, "Página 2", 206, "Sección sucia", y=200)
        slot_ids["arrachera"] = _add_slot(conn, 10, "Pag 1", 101, "Arrachera", y=400)
        for template_id in (20, 30, 40):
            _add_slot(conn, template_id, "Pag 1", 101, "Arrachera")
        for page_number in (10, 9, 8, 7, 6, 5, 4, 3):
            _add_slot(conn, 10, "Pag %d" % page_number, 102, "Café lechero")
        _add_slot(conn, 50, "Pag 1", 301, "Hazlo paquete")
        _add_slot(conn, 50, "Pag 2", 302, "Hazlo paquete")
        conn.commit()
    finally:
        conn.close()

    _write_manifest(compiled_root, "v1/manifest.json", {
        "template": {"id": 10, "name": "Carta Puebla", "file_name": "Carta Puebla.tif"},
        "width": 1094,
        "height": 1531,
        "source_width": 2480,
        "source_height": 3508,
        "pages": [
            {"name": "Pag 1", "slug": "pag1", "background_info": {
                "width": 1094, "height": 1531, "dpi": 109.4, "source_dpi": 300,
                "source_width": 2954, "source_height": 4134, "color_mode": "RGB",
            }},
            {"name": "Pag 2", "slug": "pag2", "source_dpi": 600,
             "background_info": {"width": 547, "height": 766, "dpi": 72.0}},
        ],
    })
    _write_manifest(compiled_root, "v2/manifest.json", {
        "template": {"id": 20, "variant_id": 1, "name": "Carta Zacatlán"},
        "smart_objects": [{
            "layer_name": "Arrachera +$100", "linked": True, "source": "external",
            "linked_filename": "arrachera_externo.psd", "linked_rel_path": "links/arrachera_externo.psd",
        }],
    })
    for template_id, folder in ((30, "v3"), (40, "v4")):
        _write_manifest(compiled_root, "%s/manifest.json" % folder, {
            "template": {"id": template_id, "name": "Carta %s" % folder},
        })

    bridge = AutoCartaBridge.__new__(AutoCartaBridge)
    bridge.workspace_dir = str(tmp_path)
    bridge.db_path = str(db_path)
    bridge.compiled_root = str(compiled_root)
    bridge.exports_root = str(tmp_path / "exports")
    return bridge, db_path, compiled_root, slot_ids


def test_section_for_rejects_price_junk_and_normalizes_page_fallback():
    assert onboarding._section_for(
        "Pag 2 / $49 $56 $49 $49 IND $149 / PAQ $219", {}, [], "Pag 2") == "Pag 2"
    assert onboarding._section_for(
        "Pag 2 / Espagueti XEX IND $295 / precio", {}, [], "Página 2") == "Pag 2"
    assert onboarding._section_for(
        "Pag 2 / DESAYUNOS / precio", {}, [], "Pag 2") == "DESAYUNOS"


def test_sheet_rows_use_numeric_pages_visual_labels_and_clean_sections(tmp_path):
    bridge, db_path, _compiled_root, slot_ids = _build_fixture(tmp_path)
    result = bridge.list_sheet_rows("MVC", "Puebla", menu="comidas")
    assert result["ok"], result.get("error")
    rows = result["rows"]
    assert [row["row_index"] for row in rows] == list(range(len(rows)))

    page_rows = [row for row in rows if row["product_id"] in (201, 202, 203, 204)]
    assert [row["page_name"] for row in page_rows] == ["Pag 1", "Página 2", "Pag 10", None]
    assert [row["page_number"] for row in page_rows] == [1, 2, 10, None]
    assert rows[-1]["product_id"] == 204

    labels = {row["price_label"]: row for row in rows if row["product_id"] == 205}
    assert labels["individual"]["slot_id"] == slot_ids["individual"]
    assert labels["paquete"]["slot_id"] == slot_ids["paquete"]
    assert labels["individual"]["visual_order"] is not None

    dirty = next(row for row in rows if row["product_id"] == 206)
    assert dirty["section"] == "$49 $56 $49 $49 IND $149"
    assert dirty["section_clean"] == "Página 2"
    assert dirty["display_section"] == "Página 2"
    conn = sqlite3.connect(db_path)
    try:
        stored = conn.execute("SELECT section FROM products WHERE id=206").fetchone()[0]
    finally:
        conn.close()
    assert stored == "$49 $56 $49 $49 IND $149"


def test_global_complements_are_strict_to_variant_and_manifest_directories(tmp_path):
    _bridge, db_path, compiled_root, _slot_ids = _build_fixture(tmp_path)
    detected = detect_global_complements(
        str(db_path), "MVC", "Puebla", "comidas", compiled_root=str(compiled_root))
    assert detected["ok"], detected.get("error")

    arrachera = next(group for group in detected["groups"] if group["display_name"] == "Arrachera")
    assert arrachera["variant_code"] == "Puebla"
    assert arrachera["page_labels"] == ["Pag 1"]
    assert arrachera["page_count"] == 1
    assert len(arrachera["pages"]) == 1
    assert arrachera["product_ids"] == [101]
    assert len(arrachera["product_price_ids"]) == 1
    assert arrachera["link_status"] == "editable_linked_text"
    assert arrachera["editable"] is True

    cafe = next(group for group in detected["groups"] if group["display_name"] == "Café lechero")
    expected_pages = ["Pag %d" % number for number in range(3, 11)]
    assert cafe["page_labels"] == expected_pages
    assert cafe["page_count"] == 8
    assert cafe["variant_code"] == "Puebla"

    legacy = detect_global_complements(str(db_path), "OLD", "General", "desayunos")
    assert legacy["ok"], legacy.get("error")
    assert len(legacy["groups"]) == 1
    assert legacy["groups"][0]["page_labels"] == ["Pag 1", "Pag 2"]
    assert legacy["groups"][0]["page_count"] == 2


def test_template_pages_expose_master_dpi_dimensions_and_color_mode(tmp_path):
    bridge, _db_path, _compiled_root, _slot_ids = _build_fixture(tmp_path)
    result = bridge.get_template_pages(10)
    assert result["ok"], result.get("error")
    first, second = result["pages"]
    assert first["dpi"] == 109.4
    assert first["source_dpi"] == 300
    assert first["source_dpi"] != first["dpi"]
    assert first["source_width"] == 2954
    assert first["source_height"] == 4134
    assert first["color_mode"] == "RGB"
    assert second["source_dpi"] == 600
    assert second["source_width"] == 2480
    assert second["source_height"] == 3508
    assert second["color_mode"] == "CMYK"
