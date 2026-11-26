"""P0/P1: render de cajas multilinea, suplementos, export JPG rapido, ortografia y enlaces."""
from __future__ import annotations

import json
import os
import sqlite3

import numpy as np
import pytest
from openpyxl import Workbook
from PIL import Image

from autocarta import onboarding
from autocarta.blueprint import matcher as _matcher
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import standalone_exporter as SE
from autocarta.spellcheck import check_dish_name
from autocarta.webview_bridge import AutoCartaBridge


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MASTER_COMIDAS = os.path.join(
    r"F:\Descargas\Documentos\03-Auto-Carta\MVP\Zacatlán\Comidas",
    "Carta Comidas 2027 Zacatlán (Impares)-MVP-001.tif")


def _style_run(text, font="ArialMT", size=10.0, leading=12.0, auto=False):
    return {"index": 0, "from": 0, "to": len(text), "start": 0,
            "end": len(text), "font_name": font,
            "font_size": size, "leading": leading, "auto_leading": auto,
            "tracking": 0,
            "fill_color": {"Values": [1.0, 0.0, 0.0, 0.0, 1.0]}}


def _layer(text, bbox, transform=None, leading=12.0):
    return {
        "id": "t", "index": 1, "bbox": bbox,
        "transform": transform or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        "match_text": text, "new_text": text, "replacements": [],
        "style_runs": [_style_run(text, leading=leading)],
        "paragraph_runs": [{"index": 0, "start": 0, "end": len(text),
                            "justification": "left"}],
        "effects": None,
    }


def _monkeypatch_font(monkeypatch):
    monkeypatch.setattr(SE, "_resolve_font_for_render",
                        lambda _fn: SE._fallback_font_path())


# --------------------------------------------------------------------------- #
# Bug A: word-wrap preservando gi
# --------------------------------------------------------------------------- #
def test_word_wrap_preserves_global_char_indices(monkeypatch):
    _monkeypatch_font(monkeypatch)
    text = ("Una descripcion larga con muchas palabras que no caben en una sola "
            "linea\rsegunda linea tambien bastante larga para envolver\r")
    offsets, pos = [], 0
    for line in text.split("\r"):
        offsets.append(pos)
        pos += len(line) + 1
    sr = [_style_run(text)]
    pr = [{"from": 0, "to": len(text), "justification": "left"}]
    vlines = SE._visual_lines(text.split("\r"), offsets, sr, pr, 1.0, 1.0, 110.0)
    assert len(vlines) > 2
    ordered = sorted(vlines, key=lambda v: v["ls"])
    for index, original in enumerate(text.split("\r")):
        rebuilt = "".join(v["text"] for v in ordered if v["line"] == index)
        assert rebuilt == original
    assert all(v["adv"] <= 110.0 * 1.03 or " " not in v["text"] for v in vlines)


def test_short_price_layer_is_not_wrapped(monkeypatch):
    _monkeypatch_font(monkeypatch)
    text = "$125"
    vlines = SE._visual_lines([text], [0], [_style_run(text)],
                              [{"from": 0, "to": len(text), "justification": "left"}],
                              1.0, 1.0, 40.0)
    assert len(vlines) == 1


# --------------------------------------------------------------------------- #
# Bug B: el salto usa el leading de la linea destino
# --------------------------------------------------------------------------- #
def test_baseline_step_uses_next_line_leading():
    sr = [
        {"from": 0, "to": 1, "font_name": "ArialMT", "font_size": 10.0,
         "leading": 1.0, "auto_leading": False, "index": 0},
        {"from": 1, "to": 2, "font_name": "ArialMT", "font_size": 10.0,
         "leading": 100.0, "auto_leading": False, "index": 1},
    ]
    vlines = [{"text": "A", "ls": 0, "max_size": 10.0},
              {"text": "B", "ls": 1, "max_size": 10.0}]
    ys = SE._assign_baselines(vlines, sr, 0.0, 1.0, 1.0)
    assert ys[1] - ys[0] >= 100.0


def test_calibrated_deltas_are_not_changed():
    sr = [_style_run("A\rB", leading=1.0)]
    vlines = [{"text": "A", "ls": 0, "max_size": 10.0},
              {"text": "B", "ls": 2, "max_size": 10.0}]
    ys = SE._assign_baselines(vlines, sr, 7.0, 1.0, 1.0, [150.0])
    assert ys == [7.0, 157.0]


# --------------------------------------------------------------------------- #
# Bug C + verificacion real sobre el maestro Zacatlán
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(not os.path.isfile(MASTER_COMIDAS),
                    reason="maestro Zacatlán no disponible")
def test_real_text_boxes_stay_inside_bbox(monkeypatch):
    from autocarta.inspector.tiff_psd_inspector import inspect_file

    _monkeypatch_font(monkeypatch)
    inspected = inspect_file(MASTER_COMIDAS)
    for index in (8, 24):
        raw = next(l for l in inspected["layers"] if l.get("index") == index)
        engine = raw["text"]["engine"]
        layer = _layer(raw["text"]["text"], raw["bbox"],
                       raw["text"]["transform"])
        layer["style_runs"] = engine["style_runs"]
        layer["paragraph_runs"] = engine.get("paragraph_runs") or []
        bb = raw["bbox"]
        arr = np.zeros((min(10000, bb["bottom"] + 200),
                        min(7000, bb["right"] + 400), 4), dtype=np.uint8)
        SE.render_layer(arr, layer, 1.0, True)
        ys, xs = np.nonzero(arr.any(axis=2))
        assert xs.size > 0
        assert int(xs.max()) <= bb["right"] + 60, (index, int(xs.max()))
        assert int(ys.max()) <= bb["bottom"] + 40, (index, int(ys.max()))


# --------------------------------------------------------------------------- #
# P0: paquete +$ es suplemento, no precio total
# --------------------------------------------------------------------------- #
def _seed_package_db(db, with_plus=True, first_package="79"):
    repo = CatalogRepository(str(db))
    try:
        bid = repo.ensure_brand("ZAC", "Zacatlán")
        vid = repo.ensure_variant(bid, "General", "General")
        products = {}
        for name, package in (("Espagueti XEX", first_package),
                              ("Pollo asado", "197")):
            prod, _ = repo.get_or_create_product(
                bid, "comidas", "Sopas", _matcher.normalize_name(name), name, None)
            repo.insert_price(prod["id"], vid, "default",
                              current_price="283", final_price="283")
            repo.insert_price(prod["id"], vid, "paquete",
                              current_price=package, final_price=package)
            products[name] = prod["id"]
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,metadata_json,created_at)"
            " VALUES(?,?,?,?,?,datetime('now'))",
            (bid, vid, "comidas", "carta.tif", "{}"))
        tid = cur.lastrowid
        if with_plus:
            repo.conn.execute(
                "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,"
                "layer_path,layer_name,token_start,token_end,amount_start,amount_end,"
                "prefix,original_token,original_amount,suffix,expected_line_context,"
                "matched_dish_text,product_id,price_label,status,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                (tid, "s1", "Pag 1", 24, "p", "L", 0, 4, 1, 4, "$", "+$79",
                 "79", "", "HAZLO PAQUETE +$79", "", products["Espagueti XEX"],
                 "paquete", "confirmed"))
        repo.conn.commit()
    finally:
        repo.close()


def _package_excel(path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Comidas"
    ws.append(["FAMILIA", "PRODUCTO", "PRECIO S/PQ", "PRECIO C/PQ"])
    ws.append(["Sopas", "Espagueti XEX", 283, 352])
    ws.append(["Sopas", "Pollo asado", 283, 352])
    wb.save(str(path))
    wb.close()
    return str(path)


def test_package_supplement_uses_difference(tmp_path):
    db = tmp_path / "pkg.sqlite"
    _seed_package_db(db, with_plus=True)
    report = onboarding.import_universal_excel(
        _package_excel(tmp_path / "pkg.xlsx"), str(db), "ZAC", "General",
        "PRODUCTO", "PRECIO S/PQ", sheet_name="Comidas", dry_run=True,
        package_price_col="PRECIO C/PQ", family_col="FAMILIA")
    assert report["ok"] is True, report
    packages = {c["catalog_name"]: c for c in report["changed"]
                if c["price_label"] == "paquete"}
    assert packages["Espagueti XEX"]["new_price"] == "69"
    assert packages["Pollo asado"]["new_price"] == "352"


def test_package_without_plus_or_supplement_shape_keeps_total(tmp_path):
    db = tmp_path / "pkg2.sqlite"
    _seed_package_db(db, with_plus=False, first_package="197")
    report = onboarding.import_universal_excel(
        _package_excel(tmp_path / "pkg2.xlsx"), str(db), "ZAC", "General",
        "PRODUCTO", "PRECIO S/PQ", sheet_name="Comidas", dry_run=True,
        package_price_col="PRECIO C/PQ", family_col="FAMILIA")
    assert report["ok"] is True, report
    packages = {c["catalog_name"]: c for c in report["changed"]
                if c["price_label"] == "paquete"}
    assert packages["Espagueti XEX"]["new_price"] == "352"
    assert packages["Pollo asado"]["new_price"] == "352"


# --------------------------------------------------------------------------- #
# P0: exportacion JPG rapida
# --------------------------------------------------------------------------- #
def _hi_dpi_master(path, dpi=762):
    arr = np.zeros((1600, 1200, 4), np.uint8)
    arr[100:400, 100:400] = (40, 30, 20, 10)
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF", dpi=(dpi, dpi))
    return str(path)


def test_fullres_manifest_max_dim_and_uncompressed_temp(tmp_path):
    master = _hi_dpi_master(tmp_path / "hi.tif")
    manifest = {
        "width": 300, "height": 400, "preview_scale": 0.25,
        "source_dpi": 762.0, "source_width": 1200, "source_height": 1600,
        "generated_by": "autocarta.onboarding",
        "pages": [{
            "name": "Pag 1",
            "background_info": {"width": 300, "height": 400},
            "price_layers": [{"bbox": {"left": 10, "top": 20, "right": 200,
                                       "bottom": 100},
                              "transform": [1.0, 0.0, 0.0, 1.0, 10.0, 20.0]}],
        }],
    }
    work = tmp_path / "work"
    out = onboarding.build_fullres_export_manifest(
        manifest, master, str(work), max_dim=2400, fast_jpg=True)
    assert out is not None
    assert out["dpi"] == 300.0
    assert out["width"] < 1200 and out["height"] < 1600
    bg = out["pages"][0]["background_path"]
    with Image.open(bg) as im:
        assert im.size == (out["width"], out["height"])
        assert im.info.get("compression") in (None, "raw")
    tr = out["pages"][0]["price_layers"][0]["transform"]
    expected_k = out["width"] / 300.0
    assert tr[4] == round(10.0 * expected_k, 6)


def test_bridge_jpg_only_requests_fast_fullres(tmp_path, monkeypatch):
    master = _hi_dpi_master(tmp_path / "master.tif", dpi=762)
    db = str(tmp_path / "db.sqlite")
    compiled = str(tmp_path / "compiled")
    os.makedirs(compiled, exist_ok=True)
    inspected = {
        "file": "master.tif", "filename": "master.tif", "width": 1200,
        "height": 1600, "dpi": 762.0, "layers": [], "text_layers": [],
        "groups": [], "artboards": [], "smart_objects": [],
        "warnings": [], "errors": [], "format": "TIFF",
    }
    imp = onboarding.import_new_design_file(
        master, db, brand_name="FASTJPG", category_name="General",
        menu_type="comidas", compiled_root=compiled, inspected_cache=inspected)
    assert imp["ok"] is True, imp
    with open(imp["preview_manifest"], encoding="utf-8") as fh:
        preview = json.load(fh)
    preview["dpi"] = 100.0
    with open(imp["preview_manifest"], "w", encoding="utf-8") as fh:
        json.dump(preview, fh, ensure_ascii=False)
    bridge = AutoCartaBridge(workspace_dir=str(tmp_path), db_path=db,
                             compiled_root=compiled,
                             exports_root=str(tmp_path / "exports"))
    seen = {}
    original = onboarding.build_fullres_export_manifest

    def _spy(manifest, master_path, work_dir, **kwargs):
        seen.update(kwargs)
        return original(manifest, master_path, work_dir, **kwargs)

    monkeypatch.setattr(onboarding, "build_fullres_export_manifest", _spy)
    result = bridge.export_formats(
        [imp["template_id"]], imp["category_code"],
        formats={"jpg": True, "pdf_cmyk": False, "tif_editable": False})
    assert result["ok"] is True, result
    assert seen.get("max_dim") == 2400 and seen.get("fast_jpg") is True
    jpgs = [f["path"] for f in result["files"] if f["type"] == "review_jpg"]
    assert len(jpgs) == 1
    with Image.open(jpgs[0]) as im:
        assert max(im.size) <= 2400


# --------------------------------------------------------------------------- #
# P1: ortografia
# --------------------------------------------------------------------------- #
VALID_WORDS = """FRUTOS FRUTAS ROJOS POBLANAS CHILAQUILES ENCHILADAS HUAUZONTLE
HUITLACOCHE MOLOTES TETELAS GUAJOLOTE CECINA ARRACHERA MACHACA CHICHARRON
TOTOPOS TLALPEÑO ZACATLÁN TEZIUTLÁN PUEBLITO HORCHATA JAMAICA TAMARINDO
MEZCALINAS CANTARITO MICHELADO CHELADO CAPUCHINO FRAPPÉ MOKA CHAI MATCHA
HOTCAKES PANADERÍA GRANOLA REBANADA PORCIÓN PAQUETE SENCILLO DOBLE LECHERO
ESPAGUETI PEPERONCINO CAMARÓN FRIJOLES GUARNICIÓN QUESADILLA PICADITAS
TRIPUEBLITO DIVORCIADOS RANCHEROS MOTULEÑOS PETROLEROS TARASCOS BARROCOS
APORREADOS ENTOMATADAS ENFRIJOLADAS VERACRUZANA ALBAÑIL NOPAL NOPALES RAJAS
PIPIÁN MOLE POZOLE CONSOMÉ CALDO CALDILLO EPAZOTE CHIPOTLE CHAMPIÑONES
LONGANIZA TLALITOS REQUESÓN PANELA MANCHEGO OAXACA COTIJA AGUACATE GUACAMOLE
CILANTRO CEBOLLA JITOMATE CALABAZA EJOTE GARBANZO ELOTE TOSTADAS TACOS BIRRIA
FAJITAS GRINGA HAMBURGUESA CLUB SÁNDWICH OMELETTE WAFFLES CREPAS MOLLETES
TORTA BAGUETTE CIABATTA PANINI CROISSANT MUFFIN BISQUET CONCHA CHURROS HELADO
GELATINA FLAN PAY BROWNIE NIEVE LICUADO MALTEADA LIMONADA NARANJADA REFRESCO
AGUA JARRA COPA VASO BOTELLA CERVEZA CHEVE CHELA CLAMATO MARGARITA COLADA
CARAJILLO EXPRESO ESPRESSO AMERICANO LATTE CACAO CHOCOLATE TÉ TISANA INFUSIÓN
DESAYUNOS COMIDAS BEBIDAS CENAS POSTRES SOPAS PASTAS CORTES ENSALADAS ENTRADAS
ESPECIALES ESPECIALIDADES CLÁSICOS TRADICIONALES REGIONAL MEXICANOS GOURMET
NATURAL NATURALES EXTRA EXTRAS SALSA SALSAS CREMA QUESO POLLO HUEVO HUEVOS RES
CERDO JAMÓN TOCINO CHORIZO SALCHICHA ATÚN SALMÓN PESCADO MARISCOS CARNE FILETE
PECHUGA COSTILLA CHAMORRO MILANESA TAMPIQUEÑA PARRILLADA PLATILLOS INDIVIDUAL
CHICO MEDIANO GRANDE FAMILIAR MEDIA ORDEN PIEZAS PZAS PZA PZ ML GR KG LT PAX"""


@pytest.mark.parametrize("word", VALID_WORDS.split())
def test_gastronomy_vocabulary_has_no_typos(word):
    flags = [f for f in check_dish_name(word)["flags"] if f["severity"] == "typo"]
    assert flags == [], (word, flags)


@pytest.mark.parametrize("word,expected", [
    ("PEROLEROS", "PETROLEROS"),
    ("FETICCINI", "FETUCCINI"),
    ("NUETRO", "NUESTRO"),
])
def test_real_typos_get_useful_suggestions(word, expected):
    flags = [f for f in check_dish_name(word)["flags"] if f["severity"] == "typo"]
    assert flags, word
    assert 1 <= len(flags[0]["suggestions"]) <= 3
    assert expected in flags[0]["suggestions"]


def test_catalog_vocab_is_used_for_suggestions():
    result = check_dish_name("CHILAQIL", catalog_vocab=["chilaquiles"])
    suggestions = [s.upper() for f in result["flags"] for s in f["suggestions"]]
    assert "CHILAQUILES" in suggestions


# --------------------------------------------------------------------------- #
# P1: complementos enlazados (opt-in)
# --------------------------------------------------------------------------- #
def _bridge_with_brand(tmp_path):
    ws = tmp_path / "ws"
    db = str(ws / "data" / "autocarta.sqlite")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    repo = CatalogRepository(db)
    try:
        conn = repo.conn
        brand_id = repo.ensure_brand("ZAC", "Zacatlán")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        templates = []
        for page in ("Pag 1", "Pag 2", "Pag 3"):
            cur = conn.execute(
                "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_name,"
                "metadata_json,created_at) VALUES(?,?,?,?,?,?,datetime('now'))",
                (brand_id, variant_id, "comidas", "Carta %s.tif" % page,
                 "Carta %s.tif" % page, "{}"))
            templates.append((cur.lastrowid, page))
        for tid, page in templates:
            prod, _ = repo.get_or_create_product(
                brand_id, "comidas", page, _matcher.normalize_name("hazlo paquete"),
                "HAZLO PAQUETE", None)
            repo.insert_price(prod["id"], variant_id, "default",
                              current_price="79", final_price="79")
            conn.execute(
                "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,"
                "layer_path,layer_name,token_start,token_end,amount_start,amount_end,"
                "prefix,original_token,original_amount,matched_dish_text,product_id,"
                "price_label,status,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                (tid, "%s:paquete" % page, page, 1, "Pag/%s" % page,
                 "HAZLO PAQUETE +$79", 0, 11, 2, 11, "+$", "+$79", "79",
                 "hazlo paquete", prod["id"], "default", "auto_matched"))
        conn.commit()
    finally:
        repo.close()
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=db,
                             compiled_root=str(ws / "compiled"),
                             exports_root=str(ws / "exports"))
    return bridge


def test_complements_default_unlinked_and_opt_in(tmp_path):
    bridge = _bridge_with_brand(tmp_path)
    result = bridge.list_global_complements("ZAC", "General")
    assert result["ok"] is True, result
    groups = result["groups"]
    assert groups
    assert all(g.get("linked") is False for g in groups)
    alias = bridge.get_global_complements("ZAC", "General")
    assert alias == result

    key = groups[0]["group_key"]
    set_res = bridge.set_global_complement_linked("ZAC", key, True)
    assert set_res == {"ok": True, "linked": True, "key": key}
    linked = bridge.list_global_complements("ZAC", "General")
    by_key = {g["group_key"]: g for g in linked["groups"]}
    assert by_key[key]["linked"] is True
    assert len(bridge._settings()["linked_complements"]["ZAC"]) == 1

    off = bridge.set_global_complement_linked("ZAC", key, False)
    assert off["linked"] is False
    assert bridge.list_global_complements("ZAC", "General")["groups"][0]["linked"] is False


def test_unlinked_complement_is_not_auto_synced(tmp_path):
    bridge = _bridge_with_brand(tmp_path)
    groups = bridge.list_global_complements("ZAC", "General")["groups"]
    key = groups[0]["group_key"]
    blocked = bridge.update_global_complement_price(key, "ZAC", "General", 89)
    assert blocked["ok"] is False and blocked["linked"] is False

    bridge.set_global_complement_linked("ZAC", key, True)
    applied = bridge.update_global_complement_price(key, "ZAC", "General", 89)
    assert applied["ok"] is True, applied
    assert applied["updated_count"] >= 1
