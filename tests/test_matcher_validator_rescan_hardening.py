"""Regresiones de las auditorias de 12 PSD + 5 TIFF (P0/P1).

Cubre:
  1. validator: un precio partido en StyleRuns cosmeticos (misma fuente/tamano)
     ya no se bloquea con STYLERUN_BOUNDARY_CROSS; los estilos mixtos reales si.
  2. matcher: page_of reconoce Page/Pagina/caras; tolerancia de escala X ratio;
     continuacion de platillo con conector colgante; Foodname como ultimo recurso.
  3. rescan/store: Redetectar conserva productos, price_label y slot_id.
  4. overflow_check: una price_label sin slot propio no se compara contra la caja
     de otra etiqueta.

Ejecutar: python -m pytest tests/test_matcher_validator_rescan_hardening.py -q
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

import pytest

from autocarta.blueprint.matcher import (
    _pair_name_layer, _titles_of, build_file_blueprint, line_records, load_catalog,
    page_of,
)
from autocarta.blueprint.rescan import rescan_template
from autocarta.blueprint.store import BlueprintStore
from autocarta.blueprint.validator import validate_slot
from autocarta.overflow_check import detect_catalog_overflows

BOLD = ("Futura-Bold", 62.5, 75.0, True)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _seg(text: str, style=BOLD):
    return (text, *style)


def _mk_layer(index, path, text, segs=None, ty=400, tx=100, right=None, sx=1.0):
    segs = segs or [_seg(text)]
    runs, pos = [], 0
    for txt, font, size, lead, auto in segs:
        runs.append({"start": pos, "end": pos + len(txt), "font_name": font,
                     "font_size": size, "leading": lead, "auto_leading": auto,
                     "substring": txt})
        pos += len(txt)
    assert pos == len(text), (pos, len(text))
    return {"index": index, "name": path.split(" / ")[-1], "path": path,
            "visible": True, "effective_visible": True,
            "bbox": {"top": ty, "left": tx, "bottom": ty + 300,
                     "right": right if right is not None else tx + 500},
            "text": {"transform": [sx, 0, 0, 1, tx, ty], "text": text,
                     "engine": {"style_runs": runs, "paragraph_runs": []}}}


# --------------------------------------------------------------------------- #
# 1. validator: StyleRun cosmetico vs estilo mixto real                        #
# --------------------------------------------------------------------------- #
def _price_slot(layer, token="$14", amount="14"):
    text = layer["text"]["text"]
    ts = text.index(token)
    as_ = ts + token.index(amount)
    return {"id": 1, "slot_key": "Pag 1::x::0", "status": "auto_matched",
            "layer_path": layer["path"], "layer_index": layer["index"],
            "layer_name": layer["name"],
            "token_start": ts, "token_end": ts + len(token),
            "amount_start": as_, "amount_end": as_ + len(amount),
            "original_token": token, "original_amount": amount,
            "expected_line_context": text, "line_index": 0,
            "layer_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def _split_runs(text, cuts, styles):
    runs, start = [], 0
    for end, (font, size) in zip(cuts + [len(text)], styles):
        runs.append({"start": start, "end": end, "font_name": font,
                     "font_size": size, "substring": text[start:end]})
        start = end
    return runs


def test_validator_allows_cosmetic_stylerun_split():
    layer = _mk_layer(0, "Pag 1 / precios", "$14\r")
    layer["text"]["engine"]["style_runs"] = _split_runs(
        "$14\r", [1, 2], [("Futura-Bold", 50.0)] * 3)
    assert validate_slot(_price_slot(layer), {"layers": [layer]})["code"] == "OK"


def test_validator_blocks_real_mixed_font():
    layer = _mk_layer(0, "Pag 1 / precios", "$14\r")
    layer["text"]["engine"]["style_runs"] = _split_runs(
        "$14\r", [1, 2],
        [("Futura-Bold", 50.0), ("Futura-Bold", 50.0), ("Minion-Regular", 50.0)])
    res = validate_slot(_price_slot(layer), {"layers": [layer]})
    assert res["code"] == "STYLERUN_BOUNDARY_CROSS"


def test_validator_blocks_superscript_size_jump():
    layer = _mk_layer(0, "Pag 1 / precios", "$14\r")
    layer["text"]["engine"]["style_runs"] = _split_runs(
        "$14\r", [1, 2],
        [("Futura-Bold", 50.0), ("Futura-Bold", 50.0), ("Futura-Bold", 30.0)])
    res = validate_slot(_price_slot(layer), {"layers": [layer]})
    assert res["code"] == "STYLERUN_BOUNDARY_CROSS"


def test_validator_allows_inherited_font_size():
    layer = _mk_layer(0, "Pag 1 / precios", "$13.50\r")
    # El inspector a veces devuelve font_size None para la continuacion (hereda).
    layer["text"]["engine"]["style_runs"] = _split_runs(
        "$13.50\r", [3, 5], [("Futura-Bold", 10.0), ("Futura-Bold", 10.0),
                             ("Futura-Bold", None)])
    slot = _price_slot(layer, token="$13.50", amount="13.50")
    assert validate_slot(slot, {"layers": [layer]})["code"] == "OK"


def test_validator_ignores_prefix_style_for_amount_span():
    layer = _mk_layer(0, "Pag 1 / precios", "$14\r")
    # El simbolo $ puede tener otro estilo; solo importa el rango del importe.
    layer["text"]["engine"]["style_runs"] = _split_runs(
        "$14\r", [1, 2], [("Futura-Bold", 50.0), ("Futura", 40.0),
                          ("Futura", 40.0)])
    assert validate_slot(_price_slot(layer), {"layers": [layer]})["code"] == "OK"


# --------------------------------------------------------------------------- #
# 2a. matcher: page_of                                                        #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("path,expected", [
    ("Pag 7 / precios", "Pag 7"),
    ("Page 3 / Prices", "Pag 3"),
    ("Página 12 / Postres", "Pag 12"),
    ("In-Side / Prices", "In-Side"),
    ("Inside / Prices", "In-Side"),
    ("Out-Side / Prices", "Out-Side"),
    ("Outside / Prices", "Out-Side"),
    ("Front / Prices", "Front"),
    ("Back / Prices", "Back"),
    ("Front Side / Prices", "Front Side"),
    ("BackSide / Prices", "Back Side"),
    ("Portada / Platillos", "Portada"),
    ("Contraportada / Contacto", "Contraportada"),
    ("Pag 1 / In-Side", "Pag 1"),
    ("Sección / Front", ""),
])
def test_page_of_root_page_names(path, expected):
    assert page_of(path) == expected


# --------------------------------------------------------------------------- #
# 2b. matcher: tolerancia de escala X platillo/precio                         #
# --------------------------------------------------------------------------- #
def test_pair_name_layer_accepts_moderate_scale_difference():
    name = _mk_layer(1, "Pag 1 / Platillos", "HIGO Y JAMÓN SERRANO\r",
                     tx=100, right=600, sx=1.45)
    price = _mk_layer(2, "Pag 1 / Precios", "$14\r", tx=700, right=820, sx=1.86)
    pv = {"layer": price, "tokens": [{"text": "$14"}],
          "recs": [{"text": "$14\r", "y": 400.0}]}
    nv = {"layer": name,
          "titles": [{"text": "HIGO Y JAMÓN SERRANO", "y": 400.0, "bullet": False}]}
    assert _pair_name_layer(pv, [nv]) is nv


def test_pair_name_layer_rejects_disproportionate_scale():
    name = _mk_layer(1, "Pag 1 / Platillos", "HIGO Y JAMÓN SERRANO\r",
                     tx=100, right=600, sx=4.5)
    price = _mk_layer(2, "Pag 1 / Precios", "$14\r", tx=700, right=820, sx=1.86)
    pv = {"layer": price, "tokens": [{"text": "$14"}],
          "recs": [{"text": "$14\r", "y": 400.0}]}
    nv = {"layer": name,
          "titles": [{"text": "HIGO Y JAMÓN SERRANO", "y": 400.0, "bullet": False}]}
    assert _pair_name_layer(pv, [nv]) is None


# --------------------------------------------------------------------------- #
# 2c. matcher: continuacion de platillo con conector colgante                 #
# --------------------------------------------------------------------------- #
def test_titles_merge_hanging_connector():
    layer = _mk_layer(1, "Pag 1 / Platillos", "HIGO Y\rJAMÓN SERRANO\r")
    titles = _titles_of(line_records(layer))
    assert [t["text"] for t in titles] == ["HIGO Y JAMÓN SERRANO"]


def test_titles_do_not_merge_hanging_connector_across_blank_line():
    layer = _mk_layer(1, "Pag 1 / Platillos", "HIGO Y\r\rJAMÓN SERRANO\r")
    titles = _titles_of(line_records(layer))
    assert [t["text"] for t in titles] == ["HIGO Y", "JAMÓN SERRANO"]


# --------------------------------------------------------------------------- #
# 2d. matcher: Foodname / Item Name como ultimo recurso                       #
# --------------------------------------------------------------------------- #
def _doc(name_text, price_text, name_segs=None, price_segs=None):
    return {"file": "sintetica.psd", "filename": "sintetica.psd",
            "layers": [
                _mk_layer(1, "Pag 1 / Platillos", name_text, name_segs,
                          tx=100, right=600),
                _mk_layer(2, "Pag 1 / Precios", price_text, price_segs,
                          tx=700, right=820)]}


EMPTY_CATALOG = {"brand_id": 1, "variant_id": 1, "products": []}


def test_foodname_used_when_no_real_dish_candidate():
    doc = _doc("Foodname 1\rFoodname 2\r", "$14\r$16\r")
    slots = build_file_blueprint(doc, EMPTY_CATALOG, "comidas")["slots"]
    assert [s["matched_dish_text"] for s in slots] == ["Foodname 1", "Foodname 2"]


def test_item_name_used_when_no_real_dish_candidate():
    doc = _doc("Item Name 1\rItem Name 2\r", "$14\r$16\r")
    slots = build_file_blueprint(doc, EMPTY_CATALOG, "comidas")["slots"]
    assert [s["matched_dish_text"] for s in slots] == ["Item Name 1", "Item Name 2"]


def test_real_names_win_over_placeholder_layers():
    doc = _doc("Foodname 1\rFoodname 2\r", "$14\r$16\r")
    doc["layers"].append(_mk_layer(
        3, "Pag 1 / Nombres reales", "SOPA REAL\rPLATILLO REAL\r",
        ty=400, tx=100, right=600))
    slots = build_file_blueprint(doc, EMPTY_CATALOG, "comidas")["slots"]
    assert [s["matched_dish_text"] for s in slots] == ["SOPA REAL", "PLATILLO REAL"]


# --------------------------------------------------------------------------- #
# 3. rescan/store: conservar vinculos y slot_id                               #
# --------------------------------------------------------------------------- #
def _mk_catalog_db(path):
    store = BlueprintStore(path)
    c = store.conn
    c.execute("INSERT INTO brands(id,code,name,created_at) VALUES(1,'TST','Test',?)",
              (_now(),))
    c.execute("INSERT INTO variants(id,brand_id,code,name) VALUES(1,1,'Uno','Uno')")
    for pid, name, cur, final in [
            (1, "Sopa de cebolla", "113", "129"),
            (2, "Consomé de pollo", "99", "111")]:
        c.execute("INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
                  "display_name,portion,created_at,updated_at) "
                  "VALUES(?,1,'comidas','SOPAS',?,?,'300 ml',?,?)",
                  (pid, name, name, _now(), _now()))
        c.execute("INSERT INTO product_prices(product_id,variant_id,price_label,"
                  "current_price,final_price,active_in_variant,updated_at) "
                  "VALUES(?,1,'default',?,?,1,?)", (pid, cur, final, _now()))
    c.commit()
    return store


def _synth_doc(names, prices, name_path="Pag 1 / Platillos",
               price_path="Pag 1 / Precios"):
    return {"file": "sintetica.tif", "filename": "sintetica.tif",
            "groups": [{"name": "Pag 1", "path": "Pag 1", "visible": True}],
            "layers": [
                _mk_layer(1, name_path, "\r".join(names) + "\r",
                          [_seg(n + "\r") for n in names], ty=100),
                _mk_layer(2, price_path, "\r".join(prices) + "\r",
                          [_seg(p + "\r") for p in prices], ty=100, tx=700,
                          right=820)]}


@pytest.fixture()
def rescan_env(tmp_path):
    store = _mk_catalog_db(str(tmp_path / "rescan.sqlite"))
    catalog = load_catalog(store.db_path, "TST", "Uno")
    doc = _synth_doc(["Sopa de cebolla", "Consomé de pollo"], ["$113", "$99"])
    slots = build_file_blueprint(doc, catalog, "comidas")["slots"]
    tid = store.save_blueprint(
        {"brand_id": 1, "variant_id": 1, "menu_type": "comidas",
         "name": "sintetica.tif", "file_path": str(tmp_path / "sintetica.tif"),
         "metadata_json": {}}, slots)
    yield store, tid, doc
    store.close()


def _auto_slot(store, tid):
    return next(s for s in store.load_blueprint(tid)["slots"]
                if s["status"] == "auto_matched")


def _bind(store, slot_id, product_id, label):
    store.conn.execute(
        "UPDATE blueprint_slots SET product_id=?, price_label=?, status='auto_matched'"
        " WHERE id=?", (product_id, label, slot_id))
    store.conn.commit()


def test_rescan_preserves_price_label_of_auto_matched(rescan_env):
    store, tid, doc = rescan_env
    slot = _auto_slot(store, tid)
    _bind(store, slot["id"], slot["product_id"], "opcion_2")
    res = rescan_template(store.db_path, tid, inspect_result=doc)
    again = next(s for s in store.load_blueprint(tid)["slots"]
                 if s["slot_key"] == slot["slot_key"])
    assert again["product_id"] == slot["product_id"]
    assert again["price_label"] == "opcion_2"
    assert again["status"] == "auto_matched"
    assert res["preserved_links"] >= 1


def test_rescan_restores_link_when_new_matcher_fails(rescan_env):
    store, tid, _doc = rescan_env
    slot = _auto_slot(store, tid)
    _bind(store, slot["id"], slot["product_id"], "opcion_2")
    doc = _synth_doc(["ZZZ SIN CATALOGO", "Consomé de pollo"], ["$113", "$99"])
    rescan_template(store.db_path, tid, inspect_result=doc)
    again = next(s for s in store.load_blueprint(tid)["slots"]
                 if s["slot_key"] == slot["slot_key"])
    assert again["product_id"] == slot["product_id"]
    assert again["price_label"] == "opcion_2"
    assert again["status"] == "auto_matched"


def test_rescan_restores_link_by_position_and_amount(rescan_env):
    store, tid, _doc = rescan_env
    slot = _auto_slot(store, tid)
    _bind(store, slot["id"], slot["product_id"], "grande")
    # Renombrar capa y pagina cambia el slot_key; (layer, linea, importe) se mantiene.
    doc = _synth_doc(["ZZZ SIN CATALOGO", "Consomé de pollo"], ["$113", "$99"],
                     name_path="Page 9 / Platillos",
                     price_path="Page 9 / Precios renombrados")
    rescan_template(store.db_path, tid, inspect_result=doc)
    again = [s for s in store.load_blueprint(tid)["slots"]
             if s["original_amount"] == slot["original_amount"]
             and s["layer_index"] == slot["layer_index"]]
    assert len(again) == 1
    assert again[0]["product_id"] == slot["product_id"]
    assert again[0]["price_label"] == "grande"
    assert again[0]["status"] == "auto_matched"


def test_rescan_preserves_confirmed_when_page_name_changes(rescan_env):
    store, tid, _doc = rescan_env
    slot = _auto_slot(store, tid)
    store.confirm_slot(slot["id"], slot["product_id"], "chico")
    store.conn.execute(
        "UPDATE blueprint_slots SET page_name='' WHERE template_id=?", (tid,))
    store.conn.commit()
    # Un "Page 1" raiz ahora se reconoce como "Pag 1" (antes '' en la BD).
    doc = _synth_doc(["Sopa de cebolla", "Consomé de pollo"], ["$113", "$99"],
                     name_path="Page 1 / Platillos", price_path="Page 1 / Precios")
    rescan_template(store.db_path, tid, inspect_result=doc)
    again = next(s for s in store.load_blueprint(tid)["slots"]
                 if s["matched_dish_text"] == "Sopa de cebolla")
    assert again["status"] == "confirmed"
    assert again["product_id"] == slot["product_id"]
    assert again["price_label"] == "chico"


def test_store_keeps_slot_ids_stable(rescan_env):
    store, tid, _doc = rescan_env
    before = {s["slot_key"]: s["id"] for s in store.load_blueprint(tid)["slots"]}
    bp = store.load_blueprint(tid)
    store.save_blueprint(bp["template"], bp["slots"])
    after = {s["slot_key"]: s["id"] for s in store.load_blueprint(tid)["slots"]}
    assert after == before
    # Un slot removido no arrastra a los demas ids.
    keep = next(iter(before))
    removed_key = next(k for k in before if k != keep)
    store.save_blueprint(bp["template"],
                         [s for s in bp["slots"] if s["slot_key"] == keep])
    remaining = store.load_blueprint(tid)["slots"]
    assert [s["slot_key"] for s in remaining] == [keep]
    assert remaining[0]["id"] == before[keep]
    assert removed_key not in {s["slot_key"] for s in remaining}


# --------------------------------------------------------------------------- #
# 4. overflow_check: cada price_label usa solo su propio slot                 #
# --------------------------------------------------------------------------- #
def _overflow_slot(slot_key, layer_index, layer_path, label="default", amount="13"):
    return {"slot_key": slot_key, "page_name": "Pag 1", "layer_index": layer_index,
            "layer_path": layer_path, "layer_name": layer_path.split(" / ")[-1],
            "layer_visible": True, "is_inline": False, "line_index": 0,
            "token_start": 0, "token_end": 1 + len(amount), "amount_start": 1,
            "amount_end": 1 + len(amount),
            "prefix": "$", "original_token": "$" + amount,
            "original_amount": amount,
            "suffix": "", "expected_line_context": "$" + amount + "\r",
            "layer_text_sha256": "", "matched_dish_text": "Sopa de cebolla",
            "dish_layer_path": "Pag 1 / Platillos", "product_id": 1,
            "price_label": label, "confidence": 1.0, "status": "auto_matched"}


def _manifest(tid, compiled_root):
    pkg = compiled_root / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    layers = [
        {"layer_index": 0, "layer_path": "Pag 1 / Precios",
         "bbox": {"top": 400, "left": 500, "bottom": 500, "right": 540},
         "transform": [1.0, 0.0, 0.0, 1.0, 500.0, 400.0],
         "style_runs": [{"start": 0, "end": 10, "font_name": "Futura-Bold",
                         "font_size": 50.0}]},
        {"layer_index": 1, "layer_path": "Pag 1 / Precios opcion2",
         "bbox": {"top": 400, "left": 500, "bottom": 500, "right": 1000},
         "transform": [1.0, 0.0, 0.0, 1.0, 500.0, 400.0],
         "style_runs": [{"start": 0, "end": 10, "font_name": "Futura-Bold",
                         "font_size": 50.0}]},
    ]
    (pkg / "manifest.json").write_text(json.dumps({
        "manifest_version": 1,
        "template": {"id": tid, "name": "overflow.psd", "source_name": "overflow.psd"},
        "pages": [{"name": "Pag 1", "slug": "pag1", "price_layers": layers}],
    }), encoding="utf-8")


def test_overflow_does_not_compare_against_other_price_label(tmp_path):
    store = _mk_catalog_db(str(tmp_path / "overflow.sqlite"))
    c = store.conn
    c.execute("INSERT INTO product_prices(product_id,variant_id,price_label,"
              "current_price,final_price,active_in_variant,updated_at) "
              "VALUES(1,1,'opcion_2','17.50','19.50',1,?)", (_now(),))
    c.execute("UPDATE product_prices SET final_price='13' "
              "WHERE product_id=1 AND price_label='default'")
    c.commit()
    tid = store.save_blueprint(
        {"brand_id": 1, "variant_id": 1, "menu_type": "comidas",
         "name": "overflow.psd", "file_path": str(tmp_path / "overflow.psd"),
         "metadata_json": {}},
        [_overflow_slot("Pag 1::a::0", 0, "Pag 1 / Precios", "default")])
    _manifest(tid, tmp_path / "compiled")

    res = detect_catalog_overflows(
        store.db_path, "TST", "Uno", template_ids=[tid],
        compiled_root=str(tmp_path / "compiled"))
    # opcion_2 no tiene slot propio: se omite, no se compara con la caja de default.
    assert res["total_checked"] == 2
    assert res["overflow_count"] == 0
    assert res["blocking_overflow_count"] == 0
    opcion_ppid = c.execute(
        "SELECT id FROM product_prices WHERE product_id=1 AND price_label='opcion_2'"
    ).fetchone()[0]
    assert opcion_ppid not in res["by_product_price_id"]

    # Con su propio slot ancho tampoco hay overflow (usa su caja, no la ajena).
    store.save_blueprint(
        {"brand_id": 1, "variant_id": 1, "menu_type": "comidas",
         "name": "overflow.psd", "file_path": str(tmp_path / "overflow.psd"),
         "metadata_json": {}},
        [_overflow_slot("Pag 1::a::0", 0, "Pag 1 / Precios", "default"),
         _overflow_slot("Pag 1::b::0", 1, "Pag 1 / Precios opcion2", "opcion_2",
                        "17.50")])
    res2 = detect_catalog_overflows(
        store.db_path, "TST", "Uno", template_ids=[tid],
        compiled_root=str(tmp_path / "compiled"))
    assert res2["overflow_count"] == 0
    store.close()
