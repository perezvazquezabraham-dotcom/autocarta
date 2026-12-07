"""Pruebas de autocarta.card_audit (auditoría previa a exportar)."""

from __future__ import annotations

import json
import sqlite3

from autocarta.card_audit import (
    audit_catalog_vs_cards,
    audit_template_texts,
    merge_text_fixes_into_plan,
)
from autocarta.db.schema import init_db

FINDING_KEYS = {
    "id", "kind", "severity", "template_id", "template_name", "page",
    "page_slug", "layer_index", "layer_path", "layer_name", "excerpt",
    "excerpt_start", "excerpt_end", "box", "message",
    "start", "end", "old", "new", "auto_fixable",
}


def _layer(index, path, text, visible=True, name=None):
    return {"index": index, "path": path, "name": name or path.split(" / ")[-1],
            "visible": visible,
            "text": {"text": text} if isinstance(text, str) else text}


def _inspect(layers, groups=None, width=None, height=None):
    out = {"layers": layers, "groups": groups or []}
    if width is not None:
        out["width"] = width
    if height is not None:
        out["height"] = height
    return out


def _by_kind(findings, kind):
    return [f for f in findings if f["kind"] == kind]


# --------------------------------------------------------------------------- #
# audit_template_texts                                                         #
# --------------------------------------------------------------------------- #
def test_finding_contract_and_surgical_offsets():
    raw = "Claras Revueltas (100g)"
    findings = audit_template_texts(
        _inspect([_layer(0, "Pag 17 / Platillos / Claras", raw)]),
        template_id=7, template_name="Comidas Pag 17")
    assert findings
    for f in findings:
        assert set(f) == FINDING_KEYS
        assert f["template_id"] == 7
        assert f["template_name"] == "Comidas Pag 17"
        assert f["page"] == "Pag 17"
        assert raw[f["start"]:f["end"]] == f["old"]
    unit = _by_kind(findings, "unit_glued")[0]
    assert (unit["old"], unit["new"]) == ("100g", "100 g")
    assert unit["severity"] == "warning" and unit["auto_fixable"] is True


def test_unit_glued_variants():
    raw = "350ml\r25gr\r1.5lt\r100 g"
    findings = audit_template_texts(
        _inspect([_layer(0, "Pag 1 / Bebidas", raw)]))
    got = [(f["old"], f["new"]) for f in _by_kind(findings, "unit_glued")]
    assert got == [("350ml", "350 ml"), ("25gr", "25 gr"), ("1.5lt", "1.5 lt")]


def test_typos_table_preserves_case_and_offsets():
    raw = "REVUELVAS de huevo\rSalsa d ela casa\racompañdos"
    findings = audit_template_texts(_inspect([_layer(0, "Pag 2 / Comidas", raw)]))
    typos = {(f["old"], f["new"]): (f["start"], f["end"])
             for f in _by_kind(findings, "typo")}
    assert typos[("REVUELVAS", "REVUELTAS")] == (0, 9)
    assert ("d ela", "de la") in typos
    assert ("acompañdos", "acompañados") in typos
    for (old, new), (start, end) in typos.items():
        assert raw[start:end] == old


def test_placeholder_is_error_and_not_fixable():
    raw = "Lorem Ipsum dolor sit amet"
    findings = audit_template_texts(_inspect([_layer(0, "Pag 3 / Postres", raw)]))
    placeholder = _by_kind(findings, "placeholder_text")
    assert len(placeholder) == 1
    f = placeholder[0]
    assert f["severity"] == "error" and f["auto_fixable"] is False
    assert raw[f["start"]:f["end"]].lower() == "lorem ipsum"


def test_double_space_and_ignore_rules():
    raw = "Prosa normal con  doble espacio\r$100   en precio\r...líder    con espacios"
    findings = audit_template_texts(_inspect([_layer(0, "Pag 4 / Comidas", raw)]))
    doubles = _by_kind(findings, "double_space")
    assert len(doubles) == 1
    assert doubles[0]["old"] == "  " and doubles[0]["new"] == " "


def test_space_before_punct_but_not_ellipsis():
    raw = "Texto con espacio ,antes de coma\rY luego ..."
    findings = audit_template_texts(_inspect([_layer(0, "Pag 5 / Comidas", raw)]))
    punct = _by_kind(findings, "space_before_punct")
    assert len(punct) == 1
    assert (punct[0]["old"], punct[0]["new"]) == (" ,", ",")


def test_missing_period_ignores_mid_sentence_line_break():
    raw = ("Deliciosa sopa de tortilla preparada con jitomate y chile pasilla"
           "\rservida con aguacate, crema y queso fresco")
    findings = audit_template_texts(_inspect([_layer(0, "Pag 6 / Comidas", raw)]))
    missing = _by_kind(findings, "missing_period")
    assert len(missing) == 1
    f = missing[0]
    assert f["start"] == raw.rindex("fresco") + len("fresco") - 1
    assert (f["old"], f["new"]) == ("o", "o.")
    assert raw[f["start"]:f["end"]] == "o"


def test_missing_period_skips_titles_caps_prices_and_stopwords():
    raw = "\r".join([
        "Orden de alitas con salsa (300 ml)",
        "SALSA DE LA CASA ESPECIAL PARA TODOS",
        "Descripción con precio $150 y texto largo aquí",
        "Ensalada fresca con aderezo de",
    ])
    findings = audit_template_texts(_inspect([_layer(0, "Pag 7 / Comidas", raw)]))
    assert _by_kind(findings, "missing_period") == []


def test_hidden_layers_and_hidden_groups_are_ignored():
    layers = [
        _layer(0, "Pag 8 / Oculto", "Lorem ipsum oculto", visible=False),
        _layer(1, "Pag 8 / Grupo oculto / Oculto", "Lorem ipsum grupo"),
        _layer(2, "Pag 8 / Visible", "Lorem ipsum visible"),
    ]
    groups = [{"path": "Pag 8 / Grupo oculto", "visible": False}]
    findings = audit_template_texts(_inspect(layers, groups))
    placeholders = _by_kind(findings, "placeholder_text")
    assert len(placeholders) == 1
    assert placeholders[0]["layer_index"] == 2


# --------------------------------------------------------------------------- #
# Ubicación exacta para el highlight de la Vista Previa                       #
# --------------------------------------------------------------------------- #
def test_findings_carry_page_slug_normalized_box_and_excerpt_offsets():
    raw = "Salsa d ela casa  con espacio doble"
    layer = _layer(0, "Pag 1 / Salsa", raw)
    layer["bbox"] = {"top": 100, "left": 50, "bottom": 200, "right": 250}
    findings = audit_template_texts(
        _inspect([layer], width=1000, height=500),
        template_id=7, template_name="Comidas Pag 17")

    typo = _by_kind(findings, "typo")[0]
    assert typo["page_slug"] == "pag1"
    assert typo["box"] == {"x": 0.05, "y": 0.2, "w": 0.2, "h": 0.2}
    assert typo["excerpt"][typo["excerpt_start"]:typo["excerpt_end"]] == "d ela"

    double = _by_kind(findings, "double_space")[0]
    assert raw[double["start"]:double["end"]] == "  "
    assert (double["excerpt"][double["excerpt_start"]:double["excerpt_end"]]
            == "  ")
    for f in findings:
        assert 0 <= f["excerpt_start"] <= f["excerpt_end"] <= len(f["excerpt"])
        assert f["box"]["x"] + f["box"]["w"] <= 1.0
        assert f["box"]["y"] + f["box"]["h"] <= 1.0


def test_finding_page_slug_from_pizza_name_and_box_none_without_bbox():
    raw = "Lorem ipsum en PIZZA"
    findings = audit_template_texts(
        _inspect([_layer(0, "PIZZA / Postres", raw)], width=800, height=600))
    f = findings[0]
    assert f["page_slug"] == "pizza"
    assert f["page"] == "PIZZA"
    assert f["box"] is None

    layer = _layer(0, "Pag 2 / Postres", "Lorem ipsum")
    layer["bbox"] = {"top": 10, "left": 10, "bottom": 10, "right": 10}
    findings = audit_template_texts(_inspect([layer], width=800, height=600))
    assert findings[0]["box"] is None

    layer["bbox"] = {"top": 10, "left": 10, "bottom": 110, "right": 210}
    findings = audit_template_texts(_inspect([layer]))
    assert findings[0]["box"] is None, "sin dimensiones de pagina no hay highlight"


# --------------------------------------------------------------------------- #
# audit_catalog_vs_cards                                                       #
# --------------------------------------------------------------------------- #
def _build_db(db_path):
    conn = sqlite3.connect(db_path)
    init_db(conn)
    conn.execute("INSERT INTO brands(id,code,name,created_at) VALUES(1,'MVC','MVC','t')")
    conn.execute("INSERT INTO variants(id,brand_id,code,name) VALUES(1,1,'Puebla','Puebla')")
    products = [
        (1, "bebidas", "Tisanas", "Tisana paso de oveja", "Tisana paso de oveja"),
        (2, "bebidas", "Cervezas", "Cerveza regular", "Cerveza regular"),
        (3, "comidas", "Pastas", "Lasagna", "Lasagna"),
        (4, "bebidas", "Postres", "Postre de la casa", "Postre de la casa"),
        (5, "comidas", "Sopas", "Sopa de tortilla", "Sopa de tortilla"),
        (6, "comidas", "Sopas", "Sopa azteca", "Sopa azteca"),
    ]
    for pid, menu, section, canonical, display in products:
        conn.execute(
            "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
            "display_name,is_active,created_at,updated_at) VALUES(?,1,?,?,?,?,1,'t','t')",
            (pid, menu, section, canonical, display))
    for pid, price in [(1, 45), (2, 50), (3, 120), (4, 60), (5, 90), (6, 80)]:
        conn.execute(
            "INSERT INTO product_prices(product_id,variant_id,price_label,current_price,"
            "final_price,updated_at) VALUES(?,1,'default',?,?,'t')",
            (pid, str(price), str(price)))
    conn.execute(
        "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,created_at) "
        "VALUES(10,1,1,'comidas','Comidas Pag 17','t')")
    conn.execute(
        "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,created_at) "
        "VALUES(11,1,1,'bebidas','Bebidas Pag 3','t')")

    def slot(tid, key, index, dish, token, amount, product=None,
             confidence=0.0, status="unmatched", visible=1, page=""):
        conn.execute(
            "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,"
            "layer_path,layer_name,layer_visible, token_start,token_end,amount_start,"
            "amount_end,original_token,original_amount,matched_dish_text,product_id,"
            "confidence,status,updated_at) VALUES(?,?,?,?,?,?,?,0,0,0,0,?,?,?,?,?,?,'t')",
            (tid, key, page, index, f"{page} / {index}", dish.split()[0], visible,
             token, amount, dish, product, confidence, status))

    slot(10, "c1", 0, "Postre de la casa", "", "", page="Pag 17")
    slot(11, "b1", 0, "TISANA PASO DE OBEJA", "$45", "45", page="Pag 3")
    slot(11, "b2", 1, "CERVEZA", "$50", "50", page="Pag 3")
    slot(11, "b3", 2, "MICHELADA", "$70", "70", page="Pag 3")
    slot(11, "b4", 3, "Sopa azteca", "$80", "80", product=6,
         confidence=0.60, page="Pag 3")
    slot(11, "b5", 4, "Lasagna", "$250", "250", product=3,
         confidence=0.95, status="confirmed", page="Pag 3")
    slot(11, "b6", 5, "Michelada especial", "", "", visible=0, page="Pag 3")
    conn.commit()
    conn.close()


def test_catalog_vs_cards_cross_channel(tmp_path):
    db_path = str(tmp_path / "catalogo.sqlite")
    _build_db(db_path)
    report = audit_catalog_vs_cards(db_path, brand_id=1, variant_id=1)

    assert report["ok"] is True
    assert report["counts"] == {
        "missing_in_cards": 1,
        "probable_matches": 3,
        "extra_in_cards": 1,
        "price_risks": 2,
        "text_issues": 0,
        "auto_fixable_text": 0,
    }

    by_name = {m["name"]: m for m in report["missing_in_cards"]}
    assert by_name["Sopa de tortilla"]["status"] == "missing"
    assert by_name["Tisana paso de oveja"]["status"] == "probable_match"
    assert by_name["Cerveza regular"]["status"] == "probable_match"
    postre = by_name["Postre de la casa"]
    assert postre["status"] == "probable_match"
    assert postre["menu"] == "bebidas"
    assert postre["suggested_template"] == "Comidas Pag 17"
    assert postre["suggested_page"] == "Pag 17"
    assert postre["score"] > 0.9

    extra = report["extra_in_cards"]
    michelada = next(e for e in extra if e["raw_text"] == "MICHELADA")
    assert michelada["status"] == "only_in_card"
    assert michelada["card_price"] == 70.0
    assert michelada["suggested_product_id"] is None
    probable_slots = [e for e in extra if e["status"] == "probable_match"]
    assert len(probable_slots) == 3
    assert {e["suggested_product"] for e in probable_slots} == {
        "Tisana paso de oveja", "Cerveza regular", "Postre de la casa"}

    risks = report["price_risks"]
    assert {r["product_id"] for r in risks} == {3, 6}
    low_conf = next(r for r in risks if r["product_id"] == 6)
    assert low_conf["confidence"] == 0.6 and "confianza" in low_conf["reason"]
    price_jump = next(r for r in risks if r["product_id"] == 3)
    assert "diferencia" in price_jump["reason"]
    assert price_jump["card_price"] == 250.0
    assert price_jump["catalog_price"] == 120.0


def test_catalog_vs_cards_reads_inspect_texts(tmp_path):
    db_path = str(tmp_path / "catalogo.sqlite")
    _build_db(db_path)
    inspect = _inspect([
        _layer(0, "Pag 17 / Postres", "Lorem ipsum del postre"),
    ])
    report = audit_catalog_vs_cards(
        db_path, brand_id=1, variant_id=1, inspect_by_template={10: inspect})
    assert report["counts"]["text_issues"] == 1
    assert report["counts"]["auto_fixable_text"] == 0
    issue = report["text_issues"][0]
    assert issue["kind"] == "placeholder_text"
    assert issue["template_id"] == 10
    assert issue["template_name"] == "Comidas Pag 17"


def test_manifest_text_issue_uses_manifest_slug_and_page_dims(tmp_path):
    db_path = str(tmp_path / "catalogo.sqlite")
    _build_db(db_path)
    entry = tmp_path / "compiled" / "comidas"
    entry.mkdir(parents=True)
    manifest = {
        "template": {"id": 10, "name": "Comidas Pag 17"},
        "pages": [{
            "slug": "portada", "name": "Pag 1", "width": 1000, "height": 500,
            "layers": [{
                "index": 1, "path": "Pag 1 / Postres", "name": "Postres",
                "visible": True, "text": {"text": "Lorem ipsum"},
                "bbox": {"top": 100, "left": 100, "bottom": 150, "right": 500},
            }],
        }],
    }
    (entry / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8")
    report = audit_catalog_vs_cards(
        db_path, brand_id=1, variant_id=1,
        compiled_root=str(tmp_path / "compiled"))
    issue = report["text_issues"][0]
    assert issue["page"] == "Pag 1"
    assert issue["page_slug"] == "portada"
    assert issue["box"] == {"x": 0.1, "y": 0.2, "w": 0.4, "h": 0.1}


# --------------------------------------------------------------------------- #
# merge_text_fixes_into_plan                                                   #
# --------------------------------------------------------------------------- #
def test_merge_text_fixes_new_combined_and_safe_rejections():
    price_text = "Pasta  $100"
    desc_text = "Claras Revueltas (100g)"
    typo_text = "Salsa d ela casa"
    layers = [
        _layer(0, "Pag 1 / Precio", price_text),
        _layer(1, "Pag 1 / Desc", desc_text),
        _layer(2, "Pag 1 / Oculto", "Oculto 100g", visible=False),
        _layer(3, "Pag 1 / Salsa", typo_text),
    ]
    inspect_result = _inspect(layers)
    price_start = price_text.index("$100")
    gap_start = price_text.index("  ")

    plan = {
        "ready_updates": [
            {"layer_index": 0, "layer_path": "Pag 1 / Precio",
             "layer_name": "Precio", "match_text": price_text,
             "new_text": "Pasta  $120",
             "replacements": [{"start": price_start, "end": price_start + 4,
                               "old": "$100", "new": "$120", "slot_id": 1}],
             "slot_ids": [1]},
        ],
        "unchanged": [],
    }
    fixes = [
        {"id": "u1", "kind": "unit_glued", "layer_index": 1,
         "start": desc_text.index("100g"), "end": desc_text.index("100g") + 4,
         "old": "100g", "new": "100 g"},
        {"id": "d1", "kind": "double_space", "layer_index": 0,
         "start": gap_start, "end": gap_start + 2, "old": "  ", "new": " "},
        {"id": "stale", "kind": "typo", "layer_index": 3,
         "start": typo_text.index("d ela"), "end": typo_text.index("d ela") + 5,
         "old": "Zzz", "new": "de la"},
        {"id": "overlap", "kind": "typo", "layer_index": 0,
         "start": price_start, "end": price_start + 4, "old": "$100", "new": "$110"},
        {"id": "hidden", "kind": "unit_glued", "layer_index": 2,
         "start": 7, "end": 11, "old": "100g", "new": "100 g"},
        {"id": "missing", "kind": "typo", "layer_path": "Pag 9 / No existe",
         "start": 0, "end": 1, "old": "X", "new": "Y"},
    ]

    merged = merge_text_fixes_into_plan(plan, inspect_result, fixes)

    assert plan["ready_updates"][0]["new_text"] == "Pasta  $120"
    assert len(plan["ready_updates"][0]["replacements"]) == 1
    assert merged["text_fixes_applied"] == 2

    combined = next(u for u in merged["ready_updates"] if u["layer_index"] == 0)
    assert [r["start"] for r in combined["replacements"]] == [gap_start, price_start]
    assert combined["new_text"] == "Pasta $120"
    assert combined["slot_ids"] == [1]

    only_text = next(u for u in merged["ready_updates"] if u["layer_index"] == 1)
    assert only_text["is_text_fix"] is True
    assert only_text["slot_ids"] == []
    assert only_text["new_text"] == "Claras Revueltas (100 g)"

    reasons = {s["id"]: s["reason"] for s in merged["text_fixes_skipped"]}
    assert reasons == {
        "stale": "stale_text",
        "overlap": "overlap",
        "hidden": "hidden_layer",
        "missing": "layer_not_found",
    }


# --------------------------------------------------------------------------- #
# Enlaces dudosos: slots ocultos y platillo equivocado                        #
# --------------------------------------------------------------------------- #
def test_hidden_bound_slot_does_not_hide_missing_product(tmp_path):
    db_path = str(tmp_path / "catalogo.sqlite")
    _build_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE blueprint_slots SET product_id=5 WHERE slot_key='b6'")
    conn.commit()
    conn.close()

    report = audit_catalog_vs_cards(db_path, brand_id=1, variant_id=1)

    by_name = {m["name"]: m for m in report["missing_in_cards"]}
    assert "Sopa de tortilla" in by_name, (
        "un slot oculto no debe contar como platillo presente en la carta")
    assert by_name["Sopa de tortilla"]["status"] == "missing"


def test_bound_slot_with_wrong_dish_warns_but_does_not_block(tmp_path):
    db_path = str(tmp_path / "catalogo.sqlite")
    _build_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE blueprint_slots SET matched_dish_text='Enchiladas suizas'"
                 " WHERE slot_key='b5'")
    conn.commit()
    conn.close()

    report = audit_catalog_vs_cards(db_path, brand_id=1, variant_id=1)

    risk = next(r for r in report["price_risks"] if r["product_id"] == 3)
    assert "Posible enlace a platillo distinto" in risk["reason"]
    assert risk["kind"] == "possible_wrong_binding"
    assert "Enchiladas suizas" in risk["reason"]
    assert "Lasagna" in risk["reason"]
    # Aviso no bloqueante: el platillo sigue enlazado y no se marca como faltante.
    assert "Lasagna" not in {m["name"] for m in report["missing_in_cards"]}


def test_bilingual_binding_is_not_flagged_as_wrong(tmp_path):
    db_path = str(tmp_path / "catalogo.sqlite")
    _build_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
        "display_name,is_active,created_at,updated_at)"
        " VALUES(7,1,'comidas','Sopas','Chicken Soup','Chicken Soup',1,'t','t')")
    conn.execute(
        "INSERT INTO product_prices(product_id,variant_id,price_label,current_price,"
        "final_price,updated_at) VALUES(7,1,'default','90','90','t')")
    conn.execute(
        "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,"
        "layer_path,layer_name,layer_visible,token_start,token_end,amount_start,"
        "amount_end,original_token,original_amount,matched_dish_text,product_id,"
        "confidence,status,updated_at)"
        " VALUES(10,'c7','Pag 17',7,'Pag 17 / 7','Sopa',1,0,0,0,0,'$90','90',"
        "'Sopa de pollo',7,0.95,'confirmed','t')")
    conn.commit()
    conn.close()

    report = audit_catalog_vs_cards(db_path, brand_id=1, variant_id=1)

    assert not [r for r in report["price_risks"] if r["product_id"] == 7]

