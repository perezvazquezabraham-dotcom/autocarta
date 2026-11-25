"""Pruebas de gramaje editable (deteccion, reversion y vista previa)."""
from __future__ import annotations

import base64
import io
import json
import os

import numpy as np
import pytest
from PIL import Image

from autocarta import portion_edit as pe
from autocarta import preview_engine as PE
from autocarta.blueprint.store import BlueprintStore
from autocarta.card_audit import merge_text_fixes_into_plan
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP

MVP_TEXT = ("CALDO TLALPE\u00d1O\r$138\r(250 ml)\r"
            "Caldillo de jitomate y pollo (30 g) \rcon epazote.")
MVC_TEXT = ("Chalupas poblanas (5 pzas.)\rCon carne de cerdo (40 g)\r"
            "[350 ml]\r(Para 2 pax - 500 g)\r"
            "Indicaciones 7:00 AM IND $270 +$79")


def _make_db(tmp_path, portion=None):
    db_path = str(tmp_path / "catalogo.sqlite")
    repo = CatalogRepository(db_path)
    try:
        brand_id = repo.ensure_brand("MVP", "Mi Viejo Pueblito")
        variant_id = repo.ensure_variant(brand_id, "Zacatlan")
        repo.ensure_menu(variant_id, "comidas")
        row, _ = repo.get_or_create_product(brand_id, "comidas", "Sopas",
                                            "caldo tlalpeno", "Caldo Tlalpe\u00f1o",
                                            portion=portion)
        repo.conn.commit()
        product_id = int(row["id"])
    finally:
        repo.close()
    return db_path, product_id, variant_id


def _portion(db_path, product_id):
    repo = CatalogRepository(db_path)
    try:
        return repo.conn.execute("SELECT portion FROM products WHERE id=?",
                                 (int(product_id),)).fetchone()["portion"]
    finally:
        repo.close()


def _payload(token, product_id, new_value, template_id=1):
    return {
        "template_id": template_id,
        "product_id": product_id,
        "page_name": "Pag 1",
        "layer_index": 8,
        "layer_path": "Pag 1 / Sopas",
        "token_start": token["start"],
        "token_end": token["end"],
        "original_text": token["full_text"],
        "new_value": new_value,
        "open_delim": token["open_delim"],
        "close_delim": token["close_delim"],
        "kind": token["kind"],
        "context": token["context"],
    }


def test_find_portion_tokens_mvp_principal_and_ingredient():
    tokens = pe.find_portion_tokens(MVP_TEXT)
    assert [(t["full_text"], t["kind"]) for t in tokens] == [
        ("(250 ml)", "principal"), ("(30 g)", "ingrediente")]
    assert tokens[0]["inner_text"] == "250 ml"
    assert tokens[0]["open_delim"] == "(" and tokens[0]["close_delim"] == ")"
    assert tokens[1]["context"].endswith("pollo")
    assert not any("$" in t["full_text"] or ":" in t["full_text"] for t in tokens)


def test_find_portion_tokens_mvc_units_and_no_prices_or_times():
    tokens = pe.find_portion_tokens(MVC_TEXT)
    got = [(t["full_text"], t["kind"]) for t in tokens]
    assert got == [
        ("(5 pzas.)", "principal"),
        ("(40 g)", "ingrediente"),
        ("[350 ml]", "ingrediente"),
        ("(Para 2 pax - 500 g)", "ingrediente"),
    ]
    assert tokens[1]["context"] == "carne de cerdo"
    assert tokens[2]["open_delim"] == "[" and tokens[2]["close_delim"] == "]"
    for token in tokens:
        assert "$" not in token["full_text"]
        assert ":" not in token["full_text"]


def test_find_portion_tokens_undelimited():
    tokens = pe.find_portion_tokens("Pollo 30 g con arroz")
    assert [(t["full_text"], t["kind"]) for t in tokens] == [("30 g", "principal")]
    assert tokens[0]["open_delim"] == ""


def test_slice_dish_text_does_not_mix_dishes():
    text = ("CALDO TLALPE\u00d1O\r$138\r(250 ml)\rCaldillo de pollo (30 g)\r\r"
            "POZOLE ROJO\r$145\r(300 ml)\rCerdo (40 g)\r\r"
            "TACOS DE BISTEC\r$99\r(3 pzas.)\rBistec (80 g)")
    slots = [
        {"product_id": 1, "token_start": text.index("$138"),
         "token_end": text.index("$138") + 4,
         "matched_dish_text": "CALDO TLALPE\u00d1O (250 ml"},
        {"product_id": 2, "token_start": text.index("$145"),
         "token_end": text.index("$145") + 4,
         "matched_dish_text": "POZOLE ROJO (300 ml"},
        {"product_id": 3, "token_start": text.index("$99"),
         "token_end": text.index("$99") + 3,
         "matched_dish_text": "TACOS DE BISTEC (3 Pz"},
    ]
    start, end = pe.slice_dish_text(text, slots, 2)
    block = text[start:end]
    assert "POZOLE ROJO" in block
    assert "CALDO" not in block and "TACOS" not in block
    tokens = pe.find_portion_tokens(block, base_offset=start)
    assert [t["full_text"] for t in tokens] == ["(300 ml)", "(40 g)"]

    start1, end1 = pe.slice_dish_text(text, slots, 1)
    assert "CALDO" in text[start1:end1] and "POZOLE" not in text[start1:end1]
    start3, end3 = pe.slice_dish_text(text, slots, 3)
    assert "TACOS" in text[start3:end3] and "POZOLE" not in text[start3:end3]
    assert end3 == len(text)


def _slot(product_id, text, title):
    price = "$" + str(product_id)
    start = text.index(price)
    return {
        "slot_key": "k%d" % product_id, "page_name": "Pag 1", "layer_index": 8,
        "layer_path": "Pag 1 / Sopas", "layer_name": "Sopas",
        "layer_visible": True, "is_inline": True, "line_index": 0,
        "token_start": start, "token_end": start + len(price),
        "amount_start": start + 1, "amount_end": start + len(price),
        "prefix": "$", "original_token": price, "original_amount": str(product_id),
        "suffix": "", "expected_line_context": title, "layer_text_sha256": "",
        "matched_dish_text": title, "dish_layer_path": "Pag 1 / Sopas",
        "product_id": product_id, "price_label": "default", "confidence": 1.0,
        "status": "confirmed", "candidates_json": [], "bbox_json": {},
    }


def test_list_dish_portions_price_layer_and_edit_state(tmp_path):
    db_path, first_product, variant_id = _make_db(tmp_path)
    text = ("CALDO TLALPE\u00d1O\r$1\r(250 ml)\rCaldillo de pollo (30 g)\r\r"
            "POZOLE ROJO\r$2\r(300 ml)\rCerdo (40 g)\r\r"
            "TACOS\r$3\r(3 pzas.)\rBistec (80 g)")
    repo = CatalogRepository(db_path)
    try:
        second, _ = repo.get_or_create_product(1, "comidas", "Sopas", "pozole", "Pozole")
        third, _ = repo.get_or_create_product(1, "comidas", "Sopas", "tacos", "Tacos")
        repo.conn.commit()
        ids = [first_product, int(second["id"]), int(third["id"])]
    finally:
        repo.close()

    titles = ["CALDO TLALPE\u00d1O (250 ml", "POZOLE ROJO (300 ml", "TACOS (3 Pz"]
    slots = [_slot(pid, text, title) for pid, title in zip(ids, titles)]
    store = BlueprintStore(db_path)
    try:
        tid = store.save_blueprint(
            {"file_path": "sintetico.tif", "brand_id": 1, "variant_id": variant_id,
             "menu_type": "comidas", "name": "Carta sintetica"}, slots)
    finally:
        store.close()

    layer = {"layer_index": 8, "layer_path": "Pag 1 / Sopas", "name": "Sopas",
             "text": text,
             "slots": [{"product_id": pid, "token_start": s["token_start"],
                        "token_end": s["token_end"],
                        "matched_dish_text": s["matched_dish_text"]}
                       for pid, s in zip(ids, slots)]}
    manifest = {"template": {"id": tid}, "pages": [{
        "name": "Pag 1", "slug": "pag1", "price_layers": [layer]}]}

    result = pe.list_dish_portions(
        db_path, lambda template_id: (None, manifest), ids[1])
    assert result["ok"] is True
    assert [it["original_text"] for it in result["items"]] == ["(300 ml)", "(40 g)"]
    assert [it["kind"] for it in result["items"]] == ["principal", "ingrediente"]
    assert all(it["live_preview_supported"] is True for it in result["items"])
    assert all(it["template_id"] == tid for it in result["items"])
    assert result["edited_count"] == 0

    principal = result["items"][0]
    pe.save_portion_edit(db_path, {
        "template_id": principal["template_id"],
        "product_id": principal["product_id"],
        "page_name": principal["page_name"],
        "layer_index": principal["layer_index"],
        "layer_path": principal["layer_path"],
        "token_start": principal["token_start"],
        "token_end": principal["token_end"],
        "original_text": principal["original_text"],
        "new_value": "350 ml",
        "open_delim": principal["open_delim"],
        "close_delim": principal["close_delim"],
        "kind": principal["kind"],
        "context": principal["context"],
    })
    again = pe.list_dish_portions(
        db_path, lambda template_id: (None, manifest), ids[1])
    assert again["items"][0]["current_text"] == "(350 ml)"
    assert again["items"][0]["inner_current"] == "350 ml"
    assert again["items"][0]["is_edited"] is True
    assert again["edited_count"] == 1


def test_save_preserves_delimiters_and_reverts(tmp_path):
    db_path, product_id, _variant = _make_db(tmp_path, portion="250 ml")
    token = pe.find_portion_tokens(MVP_TEXT)[0]

    saved = pe.save_portion_edit(db_path, _payload(token, product_id, "300 ml"))
    assert saved["ok"] is True
    assert saved["current_text"] == "(300 ml)"
    assert saved["inner_current"] == "300 ml"
    assert saved["portion"] == "300 ml"
    assert saved["edited_count"] == 1
    assert _portion(db_path, product_id) == "300 ml"

    fixes = pe.load_portion_text_fixes(db_path, 1)
    assert len(fixes) == 1
    assert fixes[0]["old"] == "(250 ml)" and fixes[0]["new"] == "(300 ml)"
    assert fixes[0]["id"].startswith("portion:")
    assert (fixes[0]["start"], fixes[0]["end"]) == (token["start"], token["end"])

    saved2 = pe.save_portion_edit(db_path, _payload(token, product_id, "(400 ml)"))
    assert saved2["current_text"] == "(400 ml)"
    assert pe.load_portion_text_fixes(db_path)[0]["new"] == "(400 ml)"

    restored = pe.save_portion_edit(db_path, _payload(token, product_id, "250 ml"))
    assert restored["current_text"] == "(250 ml)"
    assert restored["edited_count"] == 0
    assert pe.load_portion_text_fixes(db_path) == []
    assert _portion(db_path, product_id) == "250 ml"


def test_reset_dish_portions_restores_principal_portion(tmp_path):
    db_path, product_id, _variant = _make_db(tmp_path, portion="250 ml")
    tokens = pe.find_portion_tokens(MVP_TEXT)
    pe.save_portion_edit(db_path, _payload(tokens[0], product_id, "300 ml"))
    pe.save_portion_edit(db_path, _payload(tokens[1], product_id, "45 g"))
    assert pe.edited_counts_by_product(db_path) == {product_id: 2}
    assert _portion(db_path, product_id) == "300 ml"

    result = pe.reset_dish_portions(db_path, product_id)
    assert result["ok"] is True
    assert result["restored"] == 2
    assert result["edited_count"] == 0
    assert result["portion"] == "250 ml"
    assert pe.edited_counts_by_product(db_path) == {}
    assert pe.load_portion_text_fixes(db_path) == []


def test_edited_counts_by_product_without_table(tmp_path):
    db_path = str(tmp_path / "vacio.sqlite")
    CatalogRepository(db_path).close()
    assert pe.edited_counts_by_product(db_path) == {}


def test_load_portion_text_fixes_merge_with_card_audit(tmp_path):
    db_path, product_id, _variant = _make_db(tmp_path, portion="250 ml")
    token = pe.find_portion_tokens(MVP_TEXT)[0]
    pe.save_portion_edit(db_path, _payload(token, product_id, "300 ml"))

    layer = {"index": 8, "path": "Pag 1 / Sopas", "name": "Sopas", "visible": True,
             "text": {"text": MVP_TEXT}}
    merged = merge_text_fixes_into_plan(
        {"ready_updates": []}, {"layers": [layer], "groups": []},
        pe.load_portion_text_fixes(db_path))
    assert merged["text_fixes_applied"] == 1
    assert merged["text_fixes_skipped"] == []
    assert merged["ready_updates"][0]["new_text"] == \
        MVP_TEXT.replace("(250 ml)", "(300 ml)")


def _pick_font():
    from autocarta.inspector import fonts_check
    installed = fonts_check.scan_installed_fonts()
    for item in installed.get("fonts") or []:
        postscript = item.get("postscript")
        if postscript and os.path.isfile(str(item.get("file") or "")):
            return postscript
    return None


def _decode(uri):
    raw = base64.b64decode(str(uri).split(",", 1)[1])
    return np.asarray(Image.open(io.BytesIO(raw)).convert("RGB"))


def _make_preview_project(tmp_path):
    db_path, product_id, variant_id = _make_db(tmp_path)
    comp_dir = tmp_path / "compiled" / "comidas"
    comp_dir.mkdir(parents=True, exist_ok=True)
    icc_bytes, _name = IP.load_icc_bytes("fogra39")
    arr = np.full((400, 360, 4), 12, dtype=np.uint8)
    Image.fromarray(arr, mode="CMYK").save(
        str(comp_dir / "pag1_bg.tif"), format="TIFF", dpi=(300, 300),
        icc_profile=icc_bytes)

    text = MVP_TEXT
    font = _pick_font()
    if font is None:
        pytest.skip("sin fuentes instaladas para renderizar la vista previa")
    layer = {
        "layer_index": 8,
        "layer_path": "Pag 1 / Sopas",
        "layer_name": "Sopas",
        "text": text,
        "visible": True,
        "bbox": {"left": 20, "top": 20, "right": 340, "bottom": 220},
        "transform": [1.0, 0.0, 0.0, 1.0, 20.0, 20.0],
        "style_runs": [{"start": 0, "end": len(text), "font_name": font,
                        "font_size": 18.0, "leading": 22.0, "tracking": 0}],
        "paragraph_runs": [{"start": 0, "end": len(text), "justification": "left"}],
        "calibration": {"first_baseline_dy": 18.0, "size_ratio": 1.0},
        "slots": [],
    }
    manifest = {
        "manifest_version": 1,
        "generated_by": "autocarta.exporter.template_compiler",
        "width": 360, "height": 400, "dpi": 300.0, "color_mode": "CMYK",
        "template": {"id": 1, "variant_id": variant_id, "name": "Carta Comidas MVP"},
        "pages": [{
            "name": "Pag 1", "slug": "pag1",
            "background": "pag1_bg.tif", "background_exists": True,
            "background_info": {"width": 360, "height": 400, "dpi": 300.0,
                                "color_mode": "CMYK"},
            "price_layers": [layer],
        }],
    }
    man_path = comp_dir / "manifest.json"
    man_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return str(man_path), db_path, product_id, variant_id, text


def test_preview_reflects_and_reverts_portion_edits(tmp_path):
    man_path, db_path, product_id, variant_id, text = _make_preview_project(tmp_path)
    kwargs = dict(page_slug="pag1", max_height=400, prewarm=False)

    before = PE.render_page_preview(man_path, db_path, variant_id, **kwargs)
    assert before["ok"] is True, before
    base_pixels = _decode(before["image_data_uri"])

    tokens = pe.find_portion_tokens(text)
    principal = next(t for t in tokens if t["kind"] == "principal")
    ingredient = next(t for t in tokens if t["kind"] == "ingrediente")
    pe.save_portion_edit(db_path, _payload(principal, product_id, "300 ml"))
    pe.save_portion_edit(db_path, _payload(ingredient, product_id, "45 g"))

    after = PE.render_page_preview(man_path, db_path, variant_id, **kwargs)
    assert after["ok"] is True, after
    assert after["changed_count"] >= 2
    edited_pixels = _decode(after["image_data_uri"])
    assert np.count_nonzero(base_pixels != edited_pixels) > 0

    pe.reset_dish_portions(db_path, product_id)
    restored = PE.render_page_preview(man_path, db_path, variant_id, **kwargs)
    assert restored["ok"] is True, restored
    assert np.array_equal(_decode(restored["image_data_uri"]), base_pixels)


def test_list_dish_portions_scopes_by_variant_with_shared_fallback(tmp_path):
    db_path, product_id, variant_a = _make_db(tmp_path)
    repo = CatalogRepository(db_path)
    try:
        variant_b = repo.ensure_variant(1, "UG")
        variant_shared = repo.ensure_variant(1, "Teziutlan")
        repo.conn.commit()
    finally:
        repo.close()

    text = "CALDO TLALPE\u00d1O\r$1\r(250 ml)\rCaldillo de pollo (30 g)"
    slot = _slot(product_id, text, "CALDO TLALPE\u00d1O (250 ml")
    store = BlueprintStore(db_path)
    try:
        tid_a = store.save_blueprint(
            {"file_path": "carta_a.tif", "brand_id": 1, "variant_id": variant_a,
             "menu_type": "comidas", "name": "Carta A"}, [slot])
        tid_b = store.save_blueprint(
            {"file_path": "carta_b.tif", "brand_id": 1, "variant_id": variant_b,
             "menu_type": "comidas", "name": "Carta B"}, [slot])
    finally:
        store.close()

    def _manifest_for(tid):
        return (None, {"template": {"id": tid}, "pages": [{
            "name": "Pag 1", "slug": "pag1", "price_layers": [{
                "layer_index": 8, "layer_path": "Pag 1 / Sopas",
                "name": "Sopas", "text": text, "slots": [{
                    "product_id": product_id, "token_start": slot["token_start"],
                    "token_end": slot["token_end"],
                    "matched_dish_text": slot["matched_dish_text"]}]}]}]})

    only_a = pe.list_dish_portions(
        db_path, _manifest_for, product_id, brand_id=1, variant_id=variant_a)
    assert only_a["ok"] is True
    assert len(only_a["items"]) == 2
    assert {it["template_id"] for it in only_a["items"]} == {tid_a}

    only_b = pe.list_dish_portions(
        db_path, _manifest_for, product_id, brand_id=1, variant_id=variant_b)
    assert len(only_b["items"]) == 2
    assert {it["template_id"] for it in only_b["items"]} == {tid_b}

    # Variant without its own templates falls back cleanly to brand templates.
    shared = pe.list_dish_portions(
        db_path, _manifest_for, product_id, brand_id=1, variant_id=variant_shared)
    assert shared["ok"] is True
    assert {it["template_id"] for it in shared["items"]} == {tid_a, tid_b}


def test_list_dish_portions_mvc_separate_dish_layer_dict_text(tmp_path, monkeypatch):
    db_path, product_id, variant_id = _make_db(tmp_path, portion="5pz.")
    price_text = "$99\r$245"
    dish_path = "Pag 1 / Chalupas poblanas (5 pzas.)"
    dish_text = "Chalupas poblanas (5 pzas.)\rCon carne de cerdo deshebrada (40 g)"
    slot = _slot(product_id, "$1", "Chalupas poblanas (5 pzas.)")
    slot["layer_index"] = 10
    slot["layer_path"] = "Pag 1 / $99 $245"
    slot["dish_layer_path"] = dish_path
    slot["original_token"] = "$99"
    slot["token_start"] = 0
    slot["token_end"] = 3

    store = BlueprintStore(db_path)
    try:
        tid = store.save_blueprint(
            {"file_path": "mvc.tif", "brand_id": 1, "variant_id": variant_id,
             "menu_type": "comidas", "name": "MVC Comidas"}, [slot])
    finally:
        store.close()

    manifest = {"template": {"id": tid}, "pages": [{
        "name": "Pag 1", "slug": "pag1", "price_layers": [{
            "layer_index": 10, "layer_path": "Pag 1 / $99 $245",
            "name": "$99", "text": price_text, "slots": []}]}]}

    fake_master = tmp_path / "mvc.tif"
    fake_master.write_bytes(b"fake")
    monkeypatch.setattr(pe, "_inspect_master", lambda _p: {
        "layers": [{"index": 14, "path": dish_path, "text": {"text": dish_text}}],
    })

    result = pe.list_dish_portions(
        db_path, lambda _tid: (None, manifest), product_id, brand_id=1,
        source_path_lookup_fn=lambda _tid: {"path": str(fake_master), "exists": True},
        variant_id=variant_id)
    assert result["ok"] is True
    assert [(it["original_text"], it["kind"], it["live_preview_supported"], it["layer_index"])
            for it in result["items"]] == [
        ("(5 pzas.)", "principal", False, 14),
        ("(40 g)", "ingrediente", False, 14),
    ]
    assert result["items"][1]["context"] == "carne de cerdo deshebrada"


def test_standalone_export_applies_portion_edits(tmp_path):
    from autocarta.exporter import standalone_exporter as SE

    man_path, db_path, product_id, variant_id, text = _make_preview_project(tmp_path)
    out_before = tmp_path / "out_before"
    out_after = tmp_path / "out_after"
    opts = SE.ExportOptions(
        export_review_jpg=True, export_print_pdf=False, export_flat_tiff=False,
        ascii_arrow=True,
    )
    def _jpg_of(rep):
        for entry in rep.files:
            path = entry.get("path") if isinstance(entry, dict) else str(entry)
            if str(path).lower().endswith(".jpg"):
                return str(path)
        raise AssertionError(f"sin JPG en {rep.files}")

    rep_before = SE.export_from_manifest(man_path, db_path, str(out_before), opts)
    arr_before = np.asarray(Image.open(_jpg_of(rep_before)).convert("RGB"))

    tokens = pe.find_portion_tokens(text)
    principal = next(t for t in tokens if t["kind"] == "principal")
    pe.save_portion_edit(db_path, _payload(principal, product_id, "350 ml"))

    rep_after = SE.export_from_manifest(man_path, db_path, str(out_after), opts)
    arr_after = np.asarray(Image.open(_jpg_of(rep_after)).convert("RGB"))
    assert np.count_nonzero(arr_before != arr_after) > 0


def test_photoshop_merge_style_runs_ignores_unused_auto_leading():
    from autocarta.exporter import photoshop_exporter as PE

    src_runs = [
        {"index": 0, "start": 0, "end": 8, "font_name": "Montserrat-Medium",
         "font_size": 29.17, "auto_leading": True, "leading": 23.1},
        {"index": 1, "start": 8, "end": 16, "font_name": "Montserrat-Medium",
         "font_size": 29.17, "auto_leading": True, "leading": 58.33},
    ]
    out_runs = [
        {"index": 0, "start": 0, "end": 16, "font_name": "Montserrat-Medium",
         "font_size": 29.17, "auto_leading": True, "leading": 58.33},
    ]
    m_src = PE._merge_style_runs(src_runs)
    m_out = PE._merge_style_runs(out_runs)
    assert len(m_src) == 1 and len(m_out) == 1
    assert [PE._fmt_sig(r) for r in m_src] == [PE._fmt_sig(r) for r in m_out]


def test_list_dish_portions_prefers_db_slots_over_stale_manifest_slots(tmp_path):
    db_path, first_product, variant_id = _make_db(tmp_path)
    text = ("CALDO TLALPE\u00d1O\r$1\r(250 ml)\rCaldillo de pollo (30 g)\r\r"
            "POZOLE ROJO\r$2\r(300 ml)\rCerdo (40 g)")
    repo = CatalogRepository(db_path)
    try:
        second, _ = repo.get_or_create_product(1, "comidas", "Sopas", "pozole", "Pozole")
        repo.conn.commit()
        ids = [first_product, int(second["id"])]
    finally:
        repo.close()

    slots = [_slot(ids[0], text, "CALDO TLALPE\u00d1O (250 ml)"),
             _slot(ids[1], text, "POZOLE ROJO (300 ml)")]
    store = BlueprintStore(db_path)
    try:
        tid = store.save_blueprint(
            {"file_path": "sint.tif", "brand_id": 1, "variant_id": variant_id,
             "menu_type": "comidas", "name": "Carta sint"}, slots)
    finally:
        store.close()

    # Stale manifest with completely different product_ids (e.g. 991, 992)
    stale_layer = {"layer_index": 8, "layer_path": "Pag 1 / Sopas", "name": "Sopas",
                   "text": text,
                   "slots": [{"product_id": 991, "token_start": slots[0]["token_start"],
                              "token_end": slots[0]["token_end"],
                              "matched_dish_text": slots[0]["matched_dish_text"]},
                             {"product_id": 992, "token_start": slots[1]["token_start"],
                              "token_end": slots[1]["token_end"],
                              "matched_dish_text": slots[1]["matched_dish_text"]}]}
    manifest = {"template": {"id": tid}, "pages": [{
        "name": "Pag 1", "slug": "pag1", "price_layers": [stale_layer]}]}
    res = pe.list_dish_portions(db_path, lambda _t: (None, manifest), ids[0])
    assert res["ok"] is True
    assert [it["original_text"] for it in res["items"]] == ["(250 ml)", "(30 g)"]
