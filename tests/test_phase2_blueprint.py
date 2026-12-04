"""Pruebas exhaustivas de la Fase 2 (blueprint determinista de precios).

Ejecutar:  python -m unittest tests/test_phase2_blueprint.py -v
No toca ``autocarta/engines/``, ``out/poc/`` ni otros tests.
Insumos reales en SOLO LECTURA: out/phase0_inventory.json y out/phase1/mvc_catalog.sqlite.
"""

import copy
import json
import os
import re
import tempfile
import unittest

from autocarta.blueprint import (BlueprintStore, build_file_blueprint,
                                 extract_price_tokens, is_pure_price_column,
                                 load_catalog, normalize_name, plan_updates,
                                 split_lines,
                                 validate_blueprint_against_document)
from autocarta.blueprint.matcher import (core_tokens, is_legacy, match_dish,
                                         name_similarity)
from autocarta.blueprint.validator import validate_slot

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INVENTORY = os.path.join(ROOT, "out", "phase0_inventory.json")
CATALOG_DB = os.path.join(ROOT, "out", "phase1", "mvc_catalog.sqlite")
REAL_AVAILABLE = os.path.exists(INVENTORY) and os.path.exists(CATALOG_DB)

_UNIT_AFTER = re.compile(r"^\s*(ml|l|g|kg|pz|pza|pzas|piezas?)\b", re.I)


# --------------------------------------------------------------------------- #
# Helpers sinteticos                                                           #
# --------------------------------------------------------------------------- #
def mk_layer(index, path, text, segs, ty, tx=500, right=None, visible=True):
    runs, pos = [], 0
    for txt, font, size, lead, auto in segs:
        runs.append({"start": pos, "end": pos + len(txt), "font_name": font,
                     "font_size": size, "leading": lead, "auto_leading": auto,
                     "substring": txt})
        pos += len(txt)
    assert pos == len(text), (pos, len(text))
    bbox = {"top": int(ty), "left": tx, "bottom": int(ty) + 300,
            "right": right if right is not None else tx + 800}
    return {"index": index, "name": path.split(" / ")[-1], "path": path,
            "visible": visible, "effective_visible": False, "bbox": bbox,
            "text": {"transform": [1, 0, 0, 1, tx, ty], "text": text,
                     "engine": {"style_runs": runs}}}


def mk_catalog(items):
    prods = []
    for pid, menu, section, name, portion, cur, final in items:
        norm = normalize_name(name)
        prices = {"default": (cur, final)} if (cur or final) else {}
        prods.append({"id": pid, "menu_type": menu, "section": section,
                      "canonical_name": name, "display_name": name,
                      "portion": portion, "prices": prices,
                      "norm": norm, "core": core_tokens(norm)})
    return {"brand_id": 1, "variant_id": 1, "brand_code": "MVC",
            "variant_code": "Puebla", "products": prods}


B = ("Futura-Bold", 62.5, 75.0, True)
R = ("Futura", 41.66667, 50.0, True)


def seg(text, style):
    return (text, *style)


def column_file():
    """Columna paralela: titulos + descripciones + lineas vacias \\r\\r."""
    name_segs = [seg("PLATILLO UNO (300 g)\r", B),
                 seg("Descripcion del platillo uno.\r", R),
                 seg("PLATILLO DOS (200 g)\r", B),
                 seg("Otra descripcion distinta.\r", R),
                 seg("\r", ("Futura-Bold", 50.0, 62.5, True)),
                 seg("\r", ("Futura-Bold", 41.66667, 62.5, True))]
    name_text = "".join(s[0] for s in name_segs)
    price_segs = [seg("$99\r", B), seg("\r", ("Futura-Bold", 41.66667, 62.5, True)),
                  seg("$121\r", B), seg("\r", ("Futura-Bold", 50.0, 62.5, True)),
                  seg("\r", ("MyriadPro-Regular", 41.66667, 62.5, True))]
    price_text = "".join(s[0] for s in price_segs)
    layers = [mk_layer(0, "Pag 1 / platos", name_text, name_segs, 400, right=1300),
              mk_layer(1, "Pag 1 / precios", price_text, price_segs, 400,
                       tx=2000, right=2150)]
    return {"file": "Sintetica.tif", "filename": "Sintetica.tif", "layers": layers}


def column_catalog():
    return mk_catalog([(1, "comidas", "SOPAS", "platillo uno", "300g", "99", "105"),
                       (2, "comidas", "SOPAS", "platillo dos", "200g", "121", "131")])


# --------------------------------------------------------------------------- #
# 1. Extractor de tokens                                                       #
# --------------------------------------------------------------------------- #
class TestTokens(unittest.TestCase):
    def test_currency_variants(self):
        cases = {"$145": ("$", "145", ""), "$ 145": ("$", "145", ""),
                 "+$79": ("+$", "79", ""), "+ $25": ("+ $", "25", ""),
                 "$145.50": ("$", "145.50", ""), "$145 IND": ("$", "145", " IND"),
                 "IND $145": ("IND $", "145", "")}
        for text, (prefix, amount, suffix) in cases.items():
            toks = extract_price_tokens(text)
            self.assertEqual(len(toks), 1, text)
            t = toks[0]
            self.assertEqual(t["prefix"], prefix)
            self.assertEqual(t["amount_str"], amount)
            self.assertEqual(t["suffix"], suffix)
            self.assertEqual(text[t["start"]:t["end"]], t["token"])
            self.assertEqual(text[t["amount_start"]:t["amount_end"]], amount)
            self.assertTrue(t["has_currency_symbol"])

    def test_replacement_preserves_prefix_suffix(self):
        for text, new_amount, expected in [("+$79", "85", "+$85"),
                                           ("$145 IND", "159", "$159 IND"),
                                           ("+ $25", "29", "+ $29")]:
            t = extract_price_tokens(text)[0]
            out = text[:t["amount_start"]] + new_amount + text[t["amount_end"]:]
            self.assertEqual(out, expected)

    def test_no_volume_false_positives(self):
        text = ("Refresco normal o light (355 ml)\rAgua embotellada (600 ml)\r"
                "Naranjada (400 ml)\rJarra (1.75 l) de:\rQueso (300 g)\r"
                "Huevo (1 pza)\rPiezas (5 pzas.)\rGramos (25g)\r(60 g)\r")
        self.assertEqual(extract_price_tokens(text), [])
        self.assertEqual(extract_price_tokens(text, pure_column=True), [])

    def test_inline_price_with_gramaje(self):
        toks = extract_price_tokens("ORDEN DE ARRACHERA (100 g) $58\r")
        self.assertEqual(len(toks), 1)
        self.assertEqual(toks[0]["amount_str"], "58")

    def test_pure_column_bare_numbers(self):
        text = "145\r200\r\r99\r"
        self.assertTrue(is_pure_price_column(text))
        toks = extract_price_tokens(text)
        self.assertEqual([t["amount_str"] for t in toks], ["145", "200", "99"])
        self.assertFalse(any(t["has_currency_symbol"] for t in toks))
        mixed = "Platillo (300 g)\r145\r"
        self.assertFalse(is_pure_price_column(mixed))
        self.assertEqual(extract_price_tokens(mixed), [])

    def test_line_offsets(self):
        text = "Titulo\r$99\rOtro $12\r"
        toks = extract_price_tokens(text)
        self.assertEqual([t["line_index"] for t in toks], [1, 2])
        lines = split_lines(text)
        for t in toks:
            self.assertEqual((t["line_start"], t["line_end"]), lines[t["line_index"]])

    def test_description_numbers_not_captured(self):
        text = "Tres salsas (3 pzas.)\rRellenas de pollo (60 g), 1 suiza, 1 enfrijolada.\r"
        self.assertEqual(extract_price_tokens(text), [])


# --------------------------------------------------------------------------- #
# 2. Geometria baseline Y + inline                                             #
# --------------------------------------------------------------------------- #
class TestGeometry(unittest.TestCase):
    def test_parallel_column_with_empty_lines(self):
        bp = build_file_blueprint(column_file(), column_catalog(), "comidas")
        slots = bp["slots"]
        self.assertEqual(len(slots), 2)
        self.assertEqual([s["matched_dish_text"] for s in slots],
                         ["PLATILLO UNO (300 g)", "PLATILLO DOS (200 g)"])
        self.assertEqual([s["product_id"] for s in slots], [1, 2])
        self.assertTrue(all(s["status"] == "auto_matched" for s in slots))
        self.assertFalse(any(s["is_inline"] for s in slots))

    def test_extra_price_left_unmatched(self):
        fe = column_file()
        pl = fe["layers"][1]
        pl["text"]["text"] = "$99\r\r$121\r\r$777\r"
        pl["text"]["engine"]["style_runs"] = [
            {"start": 0, "end": 4, "font_name": "Futura-Bold", "font_size": 62.5,
             "leading": 75.0, "auto_leading": True, "substring": "$99\r"},
            {"start": 4, "end": 5, "font_name": "Futura-Bold", "font_size": 41.66667,
             "leading": 62.5, "auto_leading": True, "substring": "\r"},
            {"start": 5, "end": 10, "font_name": "Futura-Bold", "font_size": 62.5,
             "leading": 75.0, "auto_leading": True, "substring": "$121\r"},
            {"start": 10, "end": 11, "font_name": "Futura-Bold", "font_size": 50.0,
             "leading": 62.5, "auto_leading": True, "substring": "\r"},
            {"start": 11, "end": 16, "font_name": "Futura-Bold", "font_size": 62.5,
             "leading": 75.0, "auto_leading": True, "substring": "$777\r"}]
        bp = build_file_blueprint(fe, column_catalog(), "comidas")
        self.assertEqual(len(bp["slots"]), 3)
        self.assertEqual(bp["slots"][2]["status"], "unmatched")
        self.assertEqual(bp["slots"][2]["matched_dish_text"], "")

    def test_dp_skips_never_crosses(self):
        fe = column_file()
        nl = fe["layers"][0]
        text = ("PLATILLO UNO (300 g)\rDesc uno.\rPLATILLO DOS (200 g)\r"
                "Desc dos.\rPLATILLO TRES (100 g)\r")
        segs = [seg("PLATILLO UNO (300 g)\r", B), seg("Desc uno.\r", R),
                seg("PLATILLO DOS (200 g)\r", B), seg("Desc dos.\r", R),
                seg("PLATILLO TRES (100 g)\r", B)]
        runs, pos = [], 0
        for txt, font, size, lead, auto in segs:
            runs.append({"start": pos, "end": pos + len(txt), "font_name": font,
                         "font_size": size, "leading": lead, "auto_leading": auto,
                         "substring": txt})
            pos += len(txt)
        nl["text"]["text"] = text
        nl["text"]["engine"]["style_runs"] = runs
        cat = mk_catalog([(1, "comidas", "", "platillo uno", None, "99", "105"),
                          (2, "comidas", "", "platillo dos", None, "121", "131"),
                          (3, "comidas", "", "platillo tres", None, "777", "799")])
        bp = build_file_blueprint(fe, cat, "comidas")
        self.assertEqual(len(bp["slots"]), 2)
        self.assertEqual([s["product_id"] for s in bp["slots"]], [1, 2])

    def test_inline_mode(self):
        text = "ORDEN DE ARRACHERA (100 g) $58\r"
        layer = mk_layer(0, "Pag 10 / COMPLEMENTOS / orden", text,
                         [seg(text, ("MyriadPro-Regular", 49.35, 62.77, False))],
                         600, tx=700, right=1900)
        fe = {"file": "S.tif", "filename": "S.tif", "layers": [layer]}
        cat = mk_catalog([(9, "desayunos", "CHILAQUILES", "orden de arrachera",
                           "100g", "58", "63")])
        bp = build_file_blueprint(fe, cat, "desayunos")
        self.assertEqual(len(bp["slots"]), 1)
        s = bp["slots"][0]
        self.assertTrue(s["is_inline"])
        self.assertEqual(s["matched_dish_text"], "ORDEN DE ARRACHERA (100 g)")
        self.assertEqual(s["product_id"], 9)
        self.assertEqual(s["status"], "auto_matched")

    def test_legacy_filter_and_hidden_pages(self):
        fe = column_file()
        legacy = copy.deepcopy(fe["layers"][1])
        legacy["index"] = 2
        legacy["path"] = "Pag 1 / Viejo / precios"
        legacy["name"] = "precios"
        fe["layers"].append(legacy)
        bp = build_file_blueprint(fe, column_catalog(), "comidas")
        self.assertEqual(len(bp["slots"]), 2)
        self.assertEqual(len(bp["legacy_skipped"]), 1)
        self.assertTrue(is_legacy("Pag 15 / Bebidas Calientes (15) / ANTIGUOS / x"))
        self.assertFalse(is_legacy("Pag 13 / Nuevo / x"))
        self.assertFalse(is_legacy("Pag 13 / correcto / x"))
        bp2 = build_file_blueprint(fe, column_catalog(), "comidas", ignore_legacy=False)
        self.assertEqual(len(bp2["slots"]), 4)


# --------------------------------------------------------------------------- #
# 3. Normalizacion + encabezados + typos                                       #
# --------------------------------------------------------------------------- #
class TestMatching(unittest.TestCase):
    def setUp(self):
        self.cat = mk_catalog([
            (76, "comidas", "SOPAS", "ensalada del chef", "igual", "188", "222"),
            (80, "comidas", "PASTAS", "lasagana", "380g", "208", "239"),
            (105, "comidas", "EMPAREDADOS", "san dwich de pollo frito", None, "221", "252"),
            (108, "comidas", "EMPAREDADOS", "sandwitch cubano del chef", "igual", "204", "243"),
            (89, "comidas", "DESDE MÉXICO", "enchiladas de mole", "3pz", "196", "229"),
            (92, "comidas", "DESDE MÉXICO", "enchiladas a las 3 salsas", "3pz", "159", "184"),
            (124, "bebidas", "", "cerveza", "355ml", "76", "76"),
            (125, "bebidas", "", "cerveza premium", "355ml", "80", "84"),
        ])

    def test_normalization(self):
        self.assertEqual(normalize_name("SÁNDWICH (1 pza.)"), "sandwich")
        self.assertEqual(normalize_name("LASAGANA"), "lasagana")
        self.assertEqual(normalize_name("Crema de cilantro  (300 ml)"), "crema de cilantro")
        self.assertEqual(normalize_name("Tres salsas (3 pzas.)"), "3 salsas")

    def test_section_heading_singularized(self):
        r = match_dish("Del chef (300 g)", ["ENSALADAS"], None, "197", "comidas", self.cat)
        self.assertEqual(r["status"], "auto_matched")
        self.assertEqual(r["product_id"], 76)
        r = match_dish("De mole (3 pzas.)", ["ENCHILADAS"], None, "178", "comidas", self.cat)
        self.assertEqual(r["product_id"], 89)
        r = match_dish("Tres salsas (3 pzas.)", ["ENCHILADAS"], None, "135", "comidas", self.cat)
        self.assertEqual(r["product_id"], 92)

    def test_typo_tolerance(self):
        r = match_dish("Lasagna (380 g)", ["PASTAS"], None, "218", "comidas", self.cat)
        self.assertEqual(r["status"], "auto_matched")
        self.assertEqual(r["product_id"], 80)
        r = match_dish("Sándwich de pollo frito (1 pza.)", ["EMPAREDADOS"], None,
                       "259", "comidas", self.cat)
        self.assertEqual(r["product_id"], 105)
        r = match_dish("Sándwich cubano del chef (1 pza.)", ["EMPAREDADOS"], None,
                       "246", "comidas", self.cat)
        self.assertEqual(r["product_id"], 108)
        self.assertGreaterEqual(name_similarity("sandwich", "san dwich"), 0.8)

    def test_price_disambiguates_homonyms(self):
        r = match_dish("Cerveza regular", ["BEBIDAS"], None, "76", "bebidas", self.cat)
        self.assertEqual(r["product_id"], 124)
        r = match_dish("Cerveza Premium", ["BEBIDAS"], None, "84", "bebidas", self.cat)
        self.assertEqual(r["product_id"], 125)

    def test_thresholds_and_candidates(self):
        r = match_dish("Convierte cualquier platillo en paquete", [], None,
                       "79", "comidas", self.cat)
        self.assertEqual(r["status"], "unmatched")
        self.assertIsNone(r["product_id"])
        r = match_dish("Platillo inexistente xyz", [], None, "999", "comidas", self.cat)
        self.assertEqual(r["status"], "unmatched")
        self.assertLessEqual(len(r["candidates"]), 3)

    def test_needs_confirmation_keeps_top3(self):
        cat = mk_catalog([(1, "comidas", "", "cafe latte", "350ml", "95", "99"),
                          (2, "comidas", "", "matcha latte", "350ml", "102", "107")])
        r = match_dish("Latte (350 ml)", [], None, "92", "comidas", cat)
        self.assertIn(r["status"], ("needs_confirmation", "auto_matched"))
        self.assertLessEqual(len(r["candidates"]), 3)
        self.assertTrue(all("confidence" in c for c in r["candidates"]))


# --------------------------------------------------------------------------- #
# 4. Persistencia                                                              #
# --------------------------------------------------------------------------- #
class TestStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "bp.sqlite")
        self.store = BlueprintStore(self.db)
        self.addCleanup(self.store.close)
        c = self.store.conn
        c.execute("INSERT INTO brands(id,code,name,created_at) VALUES(1,'MVC','MVC','t')")
        c.execute("INSERT INTO variants(id,brand_id,code,name) VALUES(1,1,'Puebla','Puebla')")
        c.execute("INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
                  "display_name,created_at,updated_at) VALUES(1,1,'comidas','','x','X','t','t')")
        c.execute("INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
                  "display_name,created_at,updated_at) VALUES(2,1,'comidas','','y','Y','t','t')")
        c.commit()
        bp = build_file_blueprint(column_file(), column_catalog(), "comidas")
        self.tid = self.store.save_blueprint(
            {"brand_id": 1, "variant_id": 1, "menu_type": "comidas",
             "name": "Sintetica.tif", "file_path": "Sintetica.tif",
             "metadata_json": {"dpi": 300}}, bp["slots"])

    def test_roundtrip(self):
        bp = self.store.load_blueprint(self.tid)
        self.assertEqual(len(bp["slots"]), 2)
        s = bp["slots"][0]
        self.assertIsInstance(s["candidates_json"], list)
        self.assertIsInstance(s["bbox_json"], dict)
        self.assertIsInstance(s["layer_visible"], bool)
        self.assertEqual(s["original_token"], "$99")
        self.assertTrue(s["slot_key"].startswith("Pag 1::"))

    def test_save_idempotent(self):
        bp = build_file_blueprint(column_file(), column_catalog(), "comidas")
        tid2 = self.store.save_blueprint(
            {"brand_id": 1, "variant_id": 1, "menu_type": "comidas",
             "name": "Sintetica.tif", "file_path": "Sintetica.tif"}, bp["slots"])
        self.assertEqual(tid2, self.tid)
        self.assertEqual(len(self.store.load_blueprint(self.tid)["slots"]), 2)

    def test_confirm_and_ignore(self):
        bp = self.store.load_blueprint(self.tid)
        sid = bp["slots"][0]["id"]
        s = self.store.confirm_slot(sid, 1, "default")
        self.assertEqual(s["status"], "confirmed")
        self.assertEqual(s["product_id"], 1)
        with self.assertRaises(ValueError):
            self.store.confirm_slot(sid, 9999)
        s = self.store.ignore_slot(bp["slots"][1]["id"])
        self.assertEqual(s["status"], "ignored")

    def test_export_json(self):
        out = os.path.join(self.tmp.name, "bp.json")
        self.store.export_blueprint_json(out)
        data = json.load(open(out, encoding="utf-8"))
        self.assertEqual(len(data["blueprints"]), 1)
        self.assertEqual(len(data["blueprints"][0]["slots"]), 2)


# --------------------------------------------------------------------------- #
# 5. Validador: 0% corrupcion por desfase                                      #
# --------------------------------------------------------------------------- #
class TestValidator(unittest.TestCase):
    def setUp(self):
        self.fe = column_file()
        bp = build_file_blueprint(self.fe, column_catalog(), "comidas")
        self.blueprint = {"template": {"id": 1}, "slots": bp["slots"]}

    def test_pristine_ok(self):
        for s in self.blueprint["slots"]:
            r = validate_slot(s, self.fe)
            self.assertTrue(r["ok"], r)

    def test_offset_shift_blocked(self):
        fe = copy.deepcopy(self.fe)
        layer = fe["layers"][1]
        layer["text"]["text"] = "X" + layer["text"]["text"]
        for r in layer["text"]["engine"]["style_runs"]:
            r["start"] += 1
            r["end"] += 1
        for s in self.blueprint["slots"]:
            r = validate_slot(s, fe)
            self.assertFalse(r["ok"])
            self.assertEqual(r["code"], "OFFSET_MISMATCH")

    def test_token_mutation_blocked(self):
        fe = copy.deepcopy(self.fe)
        layer = fe["layers"][1]
        layer["text"]["text"] = layer["text"]["text"].replace("$99", "$98")
        r = validate_slot(self.blueprint["slots"][0], fe)
        self.assertEqual(r["code"], "OFFSET_MISMATCH")

    def test_other_line_edit_allowed_by_context(self):
        fe = copy.deepcopy(self.fe)
        layer = fe["layers"][1]
        layer["text"]["text"] = layer["text"]["text"][:-1] + "Z"
        for s in self.blueprint["slots"]:
            r = validate_slot(s, fe)
            self.assertTrue(r["ok"], r)

    def test_length_changing_edit_elsewhere_blocks_shifted_slots(self):
        fe = copy.deepcopy(self.fe)
        layer = fe["layers"][1]
        layer["text"]["text"] = layer["text"]["text"].replace("$99\r\r", "$99\rX\r", 1)
        r0 = validate_slot(self.blueprint["slots"][0], fe)
        self.assertTrue(r0["ok"])
        r1 = validate_slot(self.blueprint["slots"][1], fe)
        self.assertEqual(r1["code"], "OFFSET_MISMATCH")

    def test_stylerun_boundary_cross(self):
        fe = copy.deepcopy(self.fe)
        runs = fe["layers"][1]["text"]["engine"]["style_runs"]
        first = runs[0]
        extra = dict(first, start=2, end=first["end"], substring=first["substring"][2:])
        # Split con estilo REAL distinto (superindice): el cruce cosmetico con
        # misma fuente/tamano ya es seguro y no debe bloquear.
        extra["font_size"] = 30.0
        first["end"] = 2
        first["substring"] = first["substring"][:2]
        runs.insert(1, extra)
        r = validate_slot(self.blueprint["slots"][0], fe)
        self.assertEqual(r["code"], "STYLERUN_BOUNDARY_CROSS")

    def test_layer_missing(self):
        fe = copy.deepcopy(self.fe)
        fe["layers"] = [fe["layers"][0]]
        r = validate_slot(self.blueprint["slots"][0], fe)
        self.assertEqual(r["code"], "LAYER_MISSING")

    def test_unconfirmed_slot_blocked_until_confirm(self):
        s = dict(self.blueprint["slots"][0], status="needs_confirmation", id=42)
        r = validate_slot(s, self.fe)
        self.assertEqual(r["code"], "UNCONFIRMED_SLOT")
        plan = plan_updates({"slots": [s]}, {(1, "default"): "105"}, self.fe)
        self.assertEqual(plan["ready_updates"], [])
        self.assertEqual(len(plan["unconfirmed"]), 1)
        s2 = dict(s, status="confirmed")
        plan = plan_updates({"slots": [s2]}, {(1, "default"): "105"}, self.fe)
        self.assertEqual(len(plan["ready_updates"]), 1)

    def test_plan_updates_exact_replacements(self):
        plan = plan_updates(self.blueprint, {(1, "default"): "105", (2, "default"): "121"},
                            self.fe)
        self.assertEqual(len(plan["ready_updates"]), 1)
        self.assertEqual(len(plan["unchanged"]), 1)
        upd = plan["ready_updates"][0]
        rep = upd["replacements"][0]
        self.assertEqual((rep["start"], rep["end"], rep["old"], rep["new"]), (1, 3, "99", "105"))
        self.assertEqual(upd["new_text"], "$105\r\r$121\r\r\r")
        self.assertEqual(upd["match_text"], "$99\r\r$121\r\r\r")

    def test_plan_prefix_preserved(self):
        text = "+$79 Convierte cualquier platillo en paquete\r"
        layer = mk_layer(0, "Pag 1 / paquete", text,
                         [seg(text, ("Futura-Bold", 79.56, 300.0, True))], 460)
        fe = {"file": "P.tif", "filename": "P.tif", "layers": [layer]}
        cat = mk_catalog([(50, "comidas", "", "convierte cualquier platillo en paquete",
                           None, "79", "85")])
        bp = build_file_blueprint(fe, cat, "comidas")
        plan = plan_updates({"slots": bp["slots"]}, {(50, "default"): "85"}, fe)
        self.assertEqual(plan["ready_updates"][0]["new_text"],
                         "+$85 Convierte cualquier platillo en paquete\r")

    def test_plan_no_catalog_price_blocked(self):
        plan = plan_updates(self.blueprint, {}, self.fe)
        self.assertEqual(plan["ready_updates"], [])
        self.assertEqual({b["code"] for b in plan["blocked"]}, {"NO_CATALOG_PRICE"})

    def test_blueprint_report(self):
        rep = validate_blueprint_against_document(self.blueprint, self.fe)
        self.assertEqual(rep["valid"], 2)
        self.assertEqual(rep["blocked"], [])


# --------------------------------------------------------------------------- #
# 6. Integracion real sobre los 8 .tif de MVC                                  #
# --------------------------------------------------------------------------- #
def _menu_type(fe):
    hay = (fe.get("file") or "").lower()
    for hint, menu in (("bebida", "bebidas"), ("comida", "comidas"), ("desayuno", "desayunos")):
        if hint in hay:
            return menu
    return "comidas"


@unittest.skipUnless(REAL_AVAILABLE, "faltan insumos reales de Fase 0/1")
class TestRealIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INVENTORY, encoding="utf-8") as fh:
            cls.inv = json.load(fh)
        cls.catalog = load_catalog(CATALOG_DB, "MVC", "Puebla")
        cls.bps = []
        for fe in cls.inv["files"]:
            bp = build_file_blueprint(fe, cls.catalog, _menu_type(fe))
            bp["file_entry"] = fe
            cls.bps.append(bp)

    def test_01_auto_match_rates(self):
        total = sum(bp["stats"]["active"] for bp in self.bps)
        auto = sum(bp["stats"]["auto_matched"] for bp in self.bps)
        in_excel = sum(bp["stats"]["in_excel"] for bp in self.bps)
        auto_excel = sum(bp["stats"]["auto_in_excel"] for bp in self.bps)
        pct = 100.0 * auto / total
        pct_excel = 100.0 * auto_excel / in_excel
        print(f"\n[real] auto {auto}/{total} = {pct:.2f}% total | "
              f"{auto_excel}/{in_excel} = {pct_excel:.2f}% en Excel")
        self.assertGreaterEqual(pct_excel, 90.0)
        self.assertGreaterEqual(pct, 90.0)

    def test_02_legacy_ignored(self):
        skipped = [p for bp in self.bps for p in bp["legacy_skipped"]]
        self.assertGreaterEqual(len(skipped), 4)
        self.assertTrue(any("Viejo" in p for p in skipped))
        self.assertTrue(any("ANTIGUOS" in p for p in skipped))
        for bp in self.bps:
            for s in bp["slots"]:
                self.assertFalse(is_legacy(s["layer_path"]))

    def test_03_hidden_current_pages_processed(self):
        fe = next(f for f in self.inv["files"] if "Comidas 2027-MVC (1-5)" in f["filename"])
        hidden = {g["name"] for g in fe["groups"]
                  if re.match(r"(?i)^pag\s*\d+$", g["name"] or "")
                  and not g["effective_visible"]}
        self.assertTrue({"Pag 1", "Pag 2", "Pag 4", "Pag 5"} <= hidden)
        bp = next(b for b in self.bps if b["file_entry"] is fe)
        pages = {s["page_name"] for s in bp["slots"]}
        self.assertTrue({"Pag 1", "Pag 2", "Pag 3", "Pag 4", "Pag 5"} <= pages)

    def test_04_zero_gramaje_false_positives(self):
        n = 0
        for bp in self.bps:
            text_by_index = {l["index"]: (l.get("text") or {}).get("text") or ""
                             for l in bp["file_entry"]["layers"]}
            for s in bp["slots"]:
                n += 1
                self.assertRegex(s["original_token"], r"^\$|\+\s*\$")
                text = text_by_index[s["layer_index"]]
                self.assertEqual(text[s["token_start"]:s["token_end"]], s["original_token"])
                self.assertEqual(text[s["amount_start"]:s["amount_end"]], s["original_amount"])
                self.assertFalse(_UNIT_AFTER.match(text[s["amount_end"]:s["amount_end"] + 12]))
        self.assertGreaterEqual(n, 190)

    def test_05_determinism_two_runs(self):
        def sig(bps):
            return [(s["slot_key"], s["product_id"], s["confidence"], s["status"])
                    for bp in bps for s in bp["slots"]]
        again = [build_file_blueprint(fe, self.catalog, _menu_type(fe))
                 for fe in self.inv["files"]]
        self.assertEqual(sig(self.bps), sig(again))

    def test_06_validator_on_pristine_documents(self):
        for bp in self.bps:
            rep = validate_blueprint_against_document(bp, bp["file_entry"])
            blocked_ids = set()
            for b in rep["blocked"]:
                self.assertEqual(b["code"], "STYLERUN_BOUNDARY_CROSS",
                                 f"bloqueo inesperado en documento intacto: {b}")
                blocked_ids.add(b["slot_id"])
            for s in bp["slots"]:
                if s["status"] == "auto_matched":
                    sid = s.get("id") or s["slot_key"]
                    self.assertTrue(sid in blocked_ids or
                                    any(r["ok"] and r["slot_id"] == sid
                                        for r in rep["results"]))

    def test_07_key_bindings(self):
        def find(fname, page, token):
            bp = next(b for b in self.bps if fname in b["file_entry"]["filename"])
            return [s for s in bp["slots"]
                    if s["page_name"] == page and s["original_token"] == token]
        for token, pid in (("$197", 76), ("$188", 77), ("$145", 78), ("$183", 79),
                           ("$218", 80)):
            s = find("Comidas 2027-MVC (1-5)", "Pag 3", token)[0]
            self.assertEqual(s["product_id"], pid)
            self.assertEqual(s["status"], "auto_matched")
        self.assertEqual(find("Comidas 2027-MVC (11-12)", "Pag 11", "$173")[0]["product_id"], 110)
        self.assertEqual(find("Desayunos 2027 (11-12)", "Pag 11", "$173")[0]["product_id"], 65)
        self.assertEqual(find("Bebidas", "Pag 14", "$92")[0]["product_id"], 132)
        self.assertEqual(find("Bebidas", "Pag 14", "$74")[0]["product_id"], 131)
        jarra = {s["matched_dish_text"]: s["product_id"]
                 for s in find("Bebidas", "Pag 13", "$150") + find("Bebidas", "Pag 13", "$164")
                 if s["matched_dish_text"] in ("Jamaica", "Horchata")}
        self.assertEqual(jarra, {"Jamaica": 122, "Horchata": 121})

    def test_08_inline_and_legend(self):
        bp = next(b for b in self.bps if "Desayunos 2027 (8-10)" in b["file_entry"]["filename"])
        inline = [s for s in bp["slots"] if s["is_inline"] and s["page_name"] == "Pag 10"]
        self.assertEqual(len(inline), 7)
        self.assertTrue(all(s["matched_dish_text"] for s in inline))
        bp2 = next(b for b in self.bps if "Comidas 2027-MVC (1-5)" in b["file_entry"]["filename"])
        ley = [s for s in bp2["slots"] if s["original_token"] == "+$79"]
        self.assertEqual(len(ley), 1)
        self.assertEqual(ley[0]["status"], "unmatched")
        self.assertTrue(ley[0]["is_inline"])

    def test_09_plan_real_never_touches_unconfirmed(self):
        bp = next(b for b in self.bps if "Comidas 2027-MVC (1-5)" in b["file_entry"]["filename"])
        prices = {}
        for p in self.catalog["products"]:
            for label, (cur, final) in p["prices"].items():
                if final is not None:
                    prices[(p["id"], label)] = final
        plan = plan_updates(bp, prices, bp["file_entry"])
        eligible = {s["slot_key"] for s in bp["slots"]
                    if s["status"] in ("auto_matched", "confirmed")}
        for upd in plan["ready_updates"]:
            for rep in upd["replacements"]:
                self.assertIn(rep["slot_key"], eligible)
        self.assertTrue(plan["ready_updates"])
        for upd in plan["ready_updates"]:
            text = upd["match_text"]
            for rep in sorted(upd["replacements"], key=lambda r: -r["start"]):
                self.assertEqual(text[rep["start"]:rep["end"]], rep["old"])
                text = text[:rep["start"]] + rep["new"] + text[rep["end"]:]
            self.assertEqual(text, upd["new_text"])

    def test_10_chilaquiles_standalone_regression(self):
        """Regresion (e404665): capas de 1 solo precio en Pag 9-10 deben seguir
        siendo standalone y auto-emparejar los 6 chilaquiles por nombre y precio."""
        bp = next(b for b in self.bps if "Desayunos 2027 (8-10)" in b["file_entry"]["filename"])
        expected = {
            ("Pag 9", "$205", "Chilaquiles KETO"): 55,
            ("Pag 9", "$171", "Chilaquiles con pollo (30 g)"): 53,
            ("Pag 9", "$123", "Media orden de chilaquiles"): 54,
            ("Pag 10", "$258", "Chilaquiles Yucatecos"): 57,
            ("Pag 10", "$258", "Rancheros"): 56,
            ("Pag 10", "$201", "Chilaquiles morita"): 58,
        }
        found = {}
        for s in bp["slots"]:
            if s["page_name"] in ("Pag 9", "Pag 10") and not s["is_inline"]:
                key = (s["page_name"], s["original_token"], s["matched_dish_text"])
                found[key] = (s["status"], s["product_id"])
        for key, expected_pid in expected.items():
            self.assertIn(key, found, f"Falta slot de chilaquiles {key}; encontrados={list(found)}")
            status, pid = found[key]
            self.assertEqual(status, "auto_matched", f"{key}: status={status}")
            self.assertEqual(pid, expected_pid, f"{key}: pid={pid} != {expected_pid}")


if __name__ == "__main__":
    unittest.main()
