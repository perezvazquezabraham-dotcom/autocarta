"""Backend: producto exacto en hallazgos del Revisor y overrides de fuente en Vista Previa."""
from __future__ import annotations

import hashlib
import json
import sqlite3

import numpy as np
import pytest
from PIL import Image

from autocarta import preview_engine as PE
from autocarta.blueprint.store import BlueprintStore
from autocarta.card_audit import audit_catalog_vs_cards
from autocarta.db.schema import init_db
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE
from autocarta.inspector import fonts_check

# --------------------------------------------------------------------------- #
# Auditoría: los hallazgos deben decir qué platillo tiene el error            #
# --------------------------------------------------------------------------- #
TEMPLATE_ID = 10
PAGE = "Pag 1"
MULTILINE_PATH = "Pag 1 / Platillos"
MULTILINE_TEXT = "Tacos  de pastor\rSalsa  de la casa\rFlan  napolitano"


def _layer(index, path, text, bbox=None):
    layer = {"index": index, "path": path, "name": path.split(" / ")[-1],
             "visible": True, "text": {"text": text}}
    if bbox:
        layer["bbox"] = bbox
    return layer


def _slot(conn, key, layer_index, layer_path, dish_layer_path, dish,
          expected, product_id, bbox=None, page=PAGE):
    conn.execute(
        "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,"
        "layer_path,layer_name,layer_visible,dish_layer_path,token_start,token_end,"
        "amount_start,amount_end,line_index,original_token,original_amount,"
        "matched_dish_text,expected_line_context,product_id,confidence,status,"
        "bbox_json,updated_at) VALUES(?,?,?,?,?,?,1,?,0,0,0,0,0,'','',?,?,?,"
        "0.95,'confirmed',?,'t')",
        (TEMPLATE_ID, key, page, layer_index, layer_path, "price", dish_layer_path,
         dish, expected, product_id, json.dumps(bbox or {})))


def _build_audit_db(tmp_path):
    db_path = str(tmp_path / "auditoria.sqlite")
    conn = sqlite3.connect(db_path)
    init_db(conn)
    conn.execute("INSERT INTO brands(id,code,name,created_at) VALUES(1,'MVC','MVC','t')")
    conn.execute(
        "INSERT INTO variants(id,brand_id,code,name) VALUES(1,1,'Puebla','Puebla')")
    products = [
        (1, "Tacos de pastor"), (2, "Salsa de la casa"),
        (3, "Flan napolitano"), (4, "Producto ausente"),
    ]
    for pid, name in products:
        conn.execute(
            "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
            "display_name,is_active,created_at,updated_at) "
            "VALUES(?,1,'comidas','',?,?,1,'t','t')", (pid, name, name))
        conn.execute(
            "INSERT INTO product_prices(product_id,variant_id,price_label,"
            "current_price,final_price,updated_at) VALUES(?,1,'default','100',"
            "'100','t')", (pid,))
    conn.execute(
        "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,created_at) "
        "VALUES(10,1,1,'comidas','Comidas Pag 1','t')")
    # Tres platillos comparten la misma capa multilínea.
    for line, (dish, pid) in enumerate([("Tacos de pastor", 1),
                                       ("Salsa de la casa", 2),
                                       ("Flan napolitano", 3)]):
        _slot(conn, "multi%d" % line, 30, "Pag 1 / Precios", MULTILINE_PATH,
              dish, "%s $100" % dish, pid,
              {"layer_bbox": {"top": 120 + 60 * line, "left": 400,
                              "right": 700, "bottom": 140 + 60 * line}})
    # Dos platillos comparten una misma línea (precio inline).
    for pos, (dish, pid) in enumerate([("Tacos de pastor", 1),
                                       ("Salsa de la casa", 2)]):
        _slot(conn, "inline%d" % pos, 35, "Pag 1 / Inline", "Pag 1 / Inline",
              dish, "%s $%d" % (dish, 100 + pos), pid,
              {"layer_bbox": {"top": 200, "left": 100 + 300 * pos,
                              "right": 380 + 300 * pos, "bottom": 220}})
    # Platillo en su propia capa individual.
    _slot(conn, "single", 20, "Pag 1 / Precios", "Pag 1 / Salsa",
          "Salsa de la casa", "Salsa de la casa $90", 2,
          {"layer_bbox": {"top": 150, "left": 400, "right": 700, "bottom": 170}})
    # Texto en la carta que no está ligado a ningún platillo del catálogo.
    _slot(conn, "extra", 50, "Pag 1 / Precios", "Pag 1 / Bebidas",
          "Michelada", "Michelada $70", None,
          {"layer_bbox": {"top": 300, "left": 400, "right": 700, "bottom": 320}})
    conn.commit()
    conn.close()
    return db_path


def _report(db_path, layer):
    inspect = {"layers": [layer], "groups": [], "width": 1000, "height": 500}
    return audit_catalog_vs_cards(
        db_path, brand_id=1, variant_id=1, inspect_by_template={TEMPLATE_ID: inspect})


def test_audit_finding_in_individual_dish_layer_names_the_product(tmp_path):
    report = _report(_build_audit_db(tmp_path), _layer(
        20, "Pag 1 / Salsa", "Salsa d ela casa",
        {"top": 150, "left": 50, "bottom": 170, "right": 300}))
    typo = next(t for t in report["text_issues"] if t["old"] == "d ela")
    assert typo["product_id"] == 2
    assert typo["dish_name"] == "Salsa de la casa"
    assert typo["template_name"] == "Comidas Pag 1"
    assert typo["page"] == PAGE


def test_audit_finding_in_multiline_layer_names_the_exact_dish_per_line(tmp_path):
    report = _report(_build_audit_db(tmp_path), _layer(
        30, MULTILINE_PATH, MULTILINE_TEXT,
        {"top": 100, "left": 50, "bottom": 300, "right": 900}))
    doubles = [t for t in report["text_issues"] if t["kind"] == "double_space"]
    assert len(doubles) == 3
    got = {}
    for issue in doubles:
        line = MULTILINE_TEXT[:issue["start"]].count("\r")
        got[line] = (issue["product_id"], issue["dish_name"])
    assert got == {
        0: (1, "Tacos de pastor"),
        1: (2, "Salsa de la casa"),
        2: (3, "Flan napolitano"),
    }


def test_audit_finding_in_shared_inline_line_names_the_nearest_dish(tmp_path):
    raw = "Tacos de pastor $100  Salsa d ela casa $90"
    report = _report(_build_audit_db(tmp_path), _layer(
        35, "Pag 1 / Inline", raw,
        {"top": 200, "left": 100, "bottom": 220, "right": 900}))
    typo = next(t for t in report["text_issues"] if t["old"] == "d ela")
    assert typo["product_id"] == 2
    assert typo["dish_name"] == "Salsa de la casa"


def test_audit_finding_in_far_header_has_no_dish(tmp_path):
    report = _report(_build_audit_db(tmp_path), _layer(
        10, "Pag 1 / Encabezado", "Menú  del día",
        {"top": 10, "left": 0, "bottom": 30, "right": 1000}))
    issue = next(t for t in report["text_issues"] if t["kind"] == "double_space")
    assert issue["dish_name"] == ""
    assert issue["product_id"] is None


def test_audit_missing_and_extra_rows_carry_template_name_and_page(tmp_path):
    report = _report(_build_audit_db(tmp_path), _layer(
        60, "Pag 1 / Nota", "Texto sin errores de dedo", None))
    missing = [m for m in report["missing_in_cards"] if m["name"] == "Producto ausente"]
    assert len(missing) == 1
    assert missing[0]["template_name"] == "" and missing[0]["page"] == ""
    extra = [e for e in report["extra_in_cards"] if e["raw_text"] == "Michelada"]
    assert len(extra) == 1
    assert extra[0]["template_name"] == "Comidas Pag 1"
    assert extra[0]["page"] == PAGE


# --------------------------------------------------------------------------- #
# Vista Previa: override de fuente con prefijo subset invalida caché          #
# --------------------------------------------------------------------------- #
PREVIEW_FONT_LAYER = "Pag 1/price"
PREVIEW_TEXT = "PLATO A $10"


def _build_preview_project(tmp_path, layer_font):
    ws = tmp_path / "ws"
    compiled = ws / "compiled"
    data = ws / "data"
    compiled.mkdir(parents=True)
    data.mkdir()
    db = str(data / "autocarta.sqlite")
    store = BlueprintStore(db)
    store.close()

    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
        "display_name,created_at,updated_at) VALUES(1,1,'desayunos','','Plato A',"
        "'Plato A','t','t')")
    conn.execute(
        "INSERT INTO product_prices(product_id,variant_id,price_label,current_price,"
        "final_price,active_in_variant,updated_at) VALUES(1,1,'default','10','10',1,'t')")
    conn.commit()
    conn.close()

    icc, _ = IP.load_icc_bytes("fogra39")
    bg = np.zeros((500, 1000, 4), dtype=np.uint8)
    bg[100:140, 400:700, :] = 255
    bg_path = compiled / "pag1_bg.tif"
    Image.fromarray(bg, "CMYK").save(str(bg_path), format="TIFF", icc_profile=icc,
                                     dpi=(300, 300))

    run = {"start": 0, "end": len(PREVIEW_TEXT), "font_name": layer_font,
           "font_size": 36, "index": 0, "tracking": 0, "leading": 44,
           "fill_color": {"Values": [0, 0.0, 0.0, 0.0, 1.0]}}
    token_start = PREVIEW_TEXT.index("$")
    slot = {
        "id": 1, "slot_key": "slot1", "status": "auto_matched", "product_id": 1,
        "price_label": "default", "line_index": 0, "layer_path": PREVIEW_FONT_LAYER,
        "layer_name": "price", "layer_index": 50,
        "layer_text_sha256": hashlib.sha256(PREVIEW_TEXT.encode("utf-8")).hexdigest(),
        "token_start": token_start, "token_end": token_start + 3,
        "original_token": "$10", "amount_start": token_start + 1,
        "amount_end": token_start + 3, "original_amount": "10", "prefix": "$",
        "suffix": "", "matched_dish_text": "PLATO A", "dish_layer_index": 49,
        "dish_bbox": {"top": 100, "bottom": 140, "left": 100, "right": 300},
    }
    layer = {
        "layer_index": 50, "layer_path": PREVIEW_FONT_LAYER, "layer_name": "price",
        "visible": True, "text": PREVIEW_TEXT, "style_runs": [run],
        "paragraph_runs": [{"start": 0, "end": len(PREVIEW_TEXT),
                            "justification_code": 0}],
        "bbox": {"top": 100, "bottom": 140, "left": 400, "right": 700},
        "transform": [1.0, 0.0, 0.0, 1.0, 400.0, 100.0],
        "calibration": {"first_baseline_dy": 30.0, "baseline_deltas": [],
                        "rendered_lines": 1, "size_ratio": 1.0},
        "slots": [slot],
    }
    manifest = {
        "template": {"id": 500, "variant_id": 1}, "width": 1000, "height": 500,
        "size_ratio": 1.0, "source": "",
        "pages": [{"slug": "pag1", "name": "Pag 1", "background": "pag1_bg.tif",
                   "background_path": "pag1_bg.tif",
                   "background_info": {"dpi": 300, "width": 1000, "height": 500},
                   "price_layers": [layer]}],
    }
    manifest_path = compiled / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return str(manifest_path), db


def _page_hash(manifest_path, db):
    manifest_key, manifest = PE._manifest_with_template_override(manifest_path)
    page = PE._page(manifest, "pag1")
    bg_key = PE._file_key(PE._bg_path(manifest_path, manifest, page))
    return PE._page_snapshot(db, manifest_key, manifest, page, 1, None,
                             bg_key)["page_hash"]


def _installed_target_font():
    installed = fonts_check.scan_installed_fonts()
    entries = [e for e in installed.get("fonts") or [] if e.get("postscript")]
    preferred = ("arial", "segoeui", "calibri", "verdana", "tahoma",
                 "dejavusans", "liberationsans")

    def _resolvable(postscript):
        try:
            SE.resolve_font_path(postscript)
        except Exception:
            return False
        return True

    for needle in preferred:
        for entry in entries:
            postscript = entry["postscript"]
            key = "".join(ch for ch in postscript.lower() if ch.isalnum())
            if needle in key and _resolvable(postscript):
                return postscript
    for entry in entries:
        if _resolvable(entry["postscript"]):
            return entry["postscript"]
    return None


@pytest.mark.parametrize("layer_font, override_key", [
    ("ABCDEF+FuenteFantasma-Bold", "FuenteFantasma-Bold"),
    ("FuenteFantasma-Bold", "ABCDEF+FuenteFantasma-Bold"),
])
def test_font_override_subset_prefix_rerenders_current_page(tmp_path, layer_font,
                                                            override_key):
    target = _installed_target_font()
    if not target:
        pytest.skip("no hay fuentes instaladas para probar el override")

    manifest_path, db = _build_preview_project(tmp_path, layer_font)

    hash_before = _page_hash(manifest_path, db)
    first = PE.render_page_preview(manifest_path, db, 1, "pag1", prewarm=False)
    assert first["ok"], first.get("error")
    assert any("FuenteFantasma" in w and "no instalada" in w
               for w in first["font_warnings"]), first["font_warnings"]

    conn = sqlite3.connect(db)
    try:
        fonts_check.save_font_overrides(conn, {
            override_key: {"target_postscript": target, "target_family": "",
                           "target_style": "", "rule_broken": True}})
    finally:
        conn.close()
    PE.invalidate_font_overrides_cache()

    hash_after = _page_hash(manifest_path, db)
    assert hash_after != hash_before

    second = PE.render_page_preview(manifest_path, db, 1, "pag1", prewarm=False)
    assert second["ok"], second.get("error")
    assert second["cache_hit"] is False
    assert second["font_warnings"] == []
