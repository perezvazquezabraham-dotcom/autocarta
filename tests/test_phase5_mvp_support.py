"""Pruebas de la Fase 5B: soporte real de la marca MVP (Mi Viejo Pueblito).

Ejecutar:  python -m unittest tests/test_phase5_mvp_support.py -v
Cubre: importador Excel MVP (FAMILIA/PRODUCTO/PRECIO S/PQ/C/PQ), patrones de
diseno MVP (titulo en linea anterior de la misma capa, IND/HAZLO PAQUETE,
opciones con vinetas de Pag 04 Desayunos) e integracion real sobre la carta
Comidas UP. Cero regresiones MVC (316 productos, 90.21%/97.77%).
Insumos reales en SOLO LECTURA; salidas solo en out/phase5/mvp/.
"""

import json
import os
import re
import shutil
import tempfile
import unittest
from decimal import Decimal

from openpyxl import Workbook

from autocarta.blueprint import (build_file_blueprint, load_catalog,
                                 normalize_name, validate_blueprint_against_document)
from autocarta.blueprint.matcher import core_tokens
from autocarta.db.repository import CatalogRepository
from autocarta.excel.importer import apply_import, parse_workbook
from autocarta.pricing import round_price

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MVP_XLSX = r"F:\Descargas\Documentos\03-Auto-Carta\MVP\PRECIOS_2027_MVP_COMIDAS.xlsx"
MVP_INV = os.path.join(ROOT, "out", "mvp_inspect", "phase0_inventory.json")
MVC_XLSX = r"F:\Descargas\Documentos\03-Auto-Carta\Precios Carta 2027-MVC (12 %).xlsx"
MVC_INV = os.path.join(ROOT, "out", "phase0_inventory.json")
MVC_DB = os.path.join(ROOT, "out", "phase1", "mvc_catalog.sqlite")
OUT_DIR = os.path.join(ROOT, "out", "phase5", "mvp")
MVP_BOUND_DB = os.path.join(OUT_DIR, "mvp_bound.sqlite")
REAL_MVP = os.path.exists(MVP_XLSX) and os.path.exists(MVP_INV)
REAL_MVC = os.path.exists(MVC_XLSX)
REAL_MVC_BP = os.path.exists(MVC_INV) and os.path.exists(MVC_DB)

_UNIT_AFTER = re.compile(r"^\s*(ml|l|g|kg|pz|pza|pzas|piezas?)\b", re.I)


# --------------------------------------------------------------------------- #
# Helpers sinteticos (mismo contrato que tests/test_phase2_blueprint.py)       #
# --------------------------------------------------------------------------- #
def mk_layer(index, path, text, segs, ty, tx=500, right=None, visible=True, sx=1.0):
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
            "visible": visible, "effective_visible": visible, "bbox": bbox,
            "text": {"transform": [sx, 0, 0, sx, tx, ty], "text": text,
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
    return {"brand_id": 1, "variant_id": 1, "brand_code": "MVP",
            "variant_code": "U.P.", "products": prods}


def seg(text, style):
    return (text, *style)


# Fuentes MVP reales: Carlingford (titulos/precios, SIN negrita) y
# Montserrat-Medium (gramajes/descripciones).
T = ("Carlingford", 75.0, 58.33333, False)
P = ("Carlingford", 62.5, 58.33333, False)
G = ("Montserrat-Medium", 29.16667, 75.0, True)
D = ("Montserrat-Medium", 41.66667, 75.0, True)
SB = ("Montserrat-SemiBold", 33.33333, 37.4, False)


def mvp_catalog():
    return mk_catalog([
        (1, "comidas", "Sopas", "espagueti a la poblana", "180g", "128", "134"),
        (2, "comidas", "Sopas", "arroz con mole poblano", None, "134", "134"),
        (3, "comidas", "Pastas", "espagueti xex", "180g", "286", "295"),
        (4, "comidas", "Arma tus enchiladas", "pollo", None, "213", "223"),
        (5, "comidas", "Arma tus enchiladas", "queso", None, "213", "223"),
        (6, "comidas", "Arma tus enchiladas", "huevo", None, "213", "223"),
        (7, "comidas", "Arma tus enchiladas", "cecina", None, "259", "271"),
        (8, "comidas", "Arma tus enchiladas", "arrachera", None, "259", "271"),
        (9, "desayunos", "Chilaquiles", "agrega arrachera extra", "100g", "59", "59"),
        (10, "desayunos", "", "haz tu cafe lechero", None, "25", "29"),
        (11, "desayunos", "Agrega la Prote", "huevo", None, "37", "37"),
        (12, "desayunos", "Agrega la Prote", "pechuga", None, "37", "37"),
        (13, "desayunos", "Agrega la Prote", "cecina", None, "45", "45"),
        (14, "desayunos", "Agrega la Prote", "arrachera", None, "59", "59"),
        (15, "comidas", "Los tacos", "tacos de gaonera", None, "309", "324"),
        (16, "desayunos", "Chilaquiles", "chilaquiles tradicionales", None, "165", "165"),
    ])


def _make_mvp_xlsx(path, sheet="Comidas 2027"):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(["COMIDAS CON INCREMENTO 2027"])
    ws.append([])
    ws.append(["FAMILIA", "PRODUCTO", "PRECIO S/PQ", "PRECIO C/PQ"])
    ws.append(["Sopas", "Sopa prueba", "134.4", "N/A"])
    ws.append(["Sopas", "Caldo prueba", "137.76", None])
    ws.append(["Pastas", "Pasta prueba", "294.8", "319.2"])
    ws.append(["Tacos", "Taco sin valor", "N/A", "N/A"])
    wb.save(path)
    wb.close()


def _assert_no_gramaje_slots(test, bp, fe):
    text_by_index = {l["index"]: (l.get("text") or {}).get("text") or ""
                     for l in fe["layers"]}
    n = 0
    for s in bp["slots"]:
        n += 1
        test.assertRegex(s["original_token"], r"^(?:IND\s+)?\$|\+\s*\$")
        text = text_by_index[s["layer_index"]]
        test.assertEqual(text[s["token_start"]:s["token_end"]], s["original_token"])
        test.assertEqual(text[s["amount_start"]:s["amount_end"]], s["original_amount"])
        test.assertFalse(_UNIT_AFTER.match(text[s["amount_end"]:s["amount_end"] + 12]))
    return n


# --------------------------------------------------------------------------- #
# 1. Importador Excel MVP                                                      #
# --------------------------------------------------------------------------- #
class TestMvpExcelImport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="phase5_mvp_")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.xlsx = os.path.join(self.tmp, "mvp.xlsx")
        _make_mvp_xlsx(self.xlsx)
        self.db = os.path.join(self.tmp, "mvp.sqlite")

    def test_parse_labels_sections_and_fanout(self):
        products, skipped, counts = parse_workbook(self.xlsx, brand_code="MVP")
        self.assertEqual(counts, {"Comidas 2027": 16})  # 4 variantes x (3 default + 1 paquete)
        self.assertEqual({p["variant"] for p in products},
                         {"U.G.", "U.P.", "Inglés", "Zacatlán"})
        self.assertEqual({p["menu_type"] for p in products}, {"comidas"})
        sopa = [p for p in products if p["canonical_name"] == "sopa prueba"]
        self.assertEqual(len(sopa), 4)
        self.assertEqual(sopa[0]["section"], "Sopas")
        self.assertEqual(sopa[0]["price_label"], "default")
        self.assertEqual(sopa[0]["raw_excel_price"], Decimal("134.4"))
        pasta_pq = [p for p in products if p["canonical_name"] == "pasta prueba"
                    and p["price_label"] == "paquete"]
        self.assertEqual(len(pasta_pq), 4)
        self.assertEqual(pasta_pq[0]["raw_excel_price"], Decimal("319.2"))
        self.assertFalse(any(p["canonical_name"] == "taco sin valor" for p in products))
        self.assertIn("invalid_price", {s["reason"] for s in skipped})

    def test_apply_rounding_and_brand(self):
        report = apply_import(self.xlsx, self.db, brand="MVP")
        self.assertEqual(report.counts().get("added"), 16)
        repo = CatalogRepository.open_readonly(self.db)
        try:
            brand = repo.conn.execute("SELECT * FROM brands WHERE code='MVP'").fetchone()
            self.assertEqual(brand["name"], "Mi Viejo Pueblito")
            variants = {r["code"] for r in repo.conn.execute("SELECT code FROM variants")}
            self.assertEqual(variants, {"U.G.", "U.P.", "Inglés", "Zacatlán"})
            rows = repo.conn.execute(
                "SELECT p.canonical_name, pp.price_label, pp.raw_excel_price, pp.final_price"
                " FROM product_prices pp JOIN products p ON p.id=pp.product_id"
                " JOIN variants v ON v.id=pp.variant_id WHERE v.code='U.P.'").fetchall()
            by = {(r["canonical_name"], r["price_label"]): r for r in rows}
            self.assertEqual(Decimal(by[("sopa prueba", "default")]["final_price"]),
                             round_price(Decimal("134.4")))
            self.assertEqual(Decimal(by[("sopa prueba", "default")]["final_price"]), Decimal(134))
            self.assertEqual(Decimal(by[("pasta prueba", "default")]["final_price"]), Decimal(295))
            self.assertEqual(Decimal(by[("pasta prueba", "paquete")]["final_price"]), Decimal(319))
            self.assertNotIn(("taco sin valor", "default"), by)
        finally:
            repo.close()

    def test_explicit_variant_sheet_no_fanout(self):
        xlsx = os.path.join(self.tmp, "mvp_up.xlsx")
        _make_mvp_xlsx(xlsx, sheet="U.P. Comidas")
        products, _, counts = parse_workbook(xlsx, brand_code="MVP")
        self.assertEqual(counts, {"U.P. Comidas": 4})
        self.assertEqual({p["variant"] for p in products}, {"U.P."})

    @unittest.skipUnless(REAL_MVP, "falta el Excel/inventario real de MVP")
    def test_real_mvp_excel(self):
        db = os.path.join(self.tmp, "real_mvp.sqlite")
        report = apply_import(MVP_XLSX, db, brand="MVP")
        self.assertEqual(report.sheet_counts, {"Comidas 2027": 200})
        self.assertEqual(report.counts().get("added"), 200)
        repo = CatalogRepository.open_readonly(db)
        try:
            n_prices = repo.conn.execute("SELECT COUNT(*) c FROM product_prices").fetchone()["c"]
            self.assertEqual(n_prices, 200)
            names = {r["canonical_name"] for r in repo.conn.execute(
                "SELECT canonical_name FROM products")}
            self.assertEqual(len(names), 50)
            self.assertIn("espagueti xex", names)
            self.assertIn("enchiladas de mole", names)
            self.assertFalse(any("n/a" in n for n in names))
            xex = repo.conn.execute(
                "SELECT pp.raw_excel_price, pp.final_price, p.section FROM product_prices pp"
                " JOIN products p ON p.id=pp.product_id"
                " WHERE p.canonical_name='espagueti xex'").fetchall()
            self.assertEqual(len(xex), 4)
            for r in xex:
                self.assertEqual(Decimal(r["raw_excel_price"]), Decimal("294.8"))
                self.assertEqual(Decimal(r["final_price"]), Decimal(295))
            secs = {r["section"] for r in repo.conn.execute("SELECT section FROM products")}
            self.assertTrue({"Sopas", "Arma tus enchiladas", "Para compartir"} <= secs)
        finally:
            repo.close()

    @unittest.skipUnless(REAL_MVC, "falta el Excel real de MVC")
    def test_mvc_parse_unchanged_316(self):
        products, _, counts = parse_workbook(MVC_XLSX, brand_code="MVC")
        self.assertEqual(counts, {"desayunos": 66, "comidas": 44, "bebidas": 50,
                                  "teziu desayunos": 67, "teziu comidas": 43,
                                  "bebidas teziu": 46})
        self.assertEqual(len(products), 316)
        self.assertTrue(all(p["price_label"] == "default" for p in products))


# --------------------------------------------------------------------------- #
# 2. Patrones de diseno MVP (sinteticos, fieles a las cartas reales)           #
# --------------------------------------------------------------------------- #
class TestMvpPatterns(unittest.TestCase):
    def test_title_previous_line_same_layer(self):
        text = ("ESPAGUETI A LA POBLANA\r$128\r(180 g)\r"
                "Acompañado de elote amarillo y queso.\r\r"
                "ARROZ CON\rMOLE POBLANO\r$134\rPollo (60 g) y mole (100 ml).\r")
        segs = [seg("ESPAGUETI A LA POBLANA\r", T), seg("$128\r", P),
                seg("(180 g)\r", G),
                seg("Acompañado de elote amarillo y queso.\r", D), seg("\r", D),
                seg("ARROZ CON\rMOLE POBLANO\r", T), seg("$134\r", P),
                seg("Pollo (60 g) y mole (100 ml).\r", D)]
        layer = mk_layer(0, "Pag 01 / sopas", text, segs, 400)
        fe = {"file": "MVP.tif", "filename": "MVP.tif", "layers": [layer]}
        bp = build_file_blueprint(fe, mvp_catalog(), "comidas")
        self.assertEqual(len(bp["slots"]), 2)
        s1, s2 = bp["slots"]
        self.assertEqual(s1["matched_dish_text"], "ESPAGUETI A LA POBLANA (180 g)")
        self.assertEqual(s2["matched_dish_text"], "ARROZ CON MOLE POBLANO")
        self.assertEqual([s1["product_id"], s2["product_id"]], [1, 2])
        self.assertTrue(all(s["status"] == "auto_matched" for s in bp["slots"]))
        self.assertFalse(any(s["is_inline"] for s in bp["slots"]))
        _assert_no_gramaje_slots(self, bp, fe)

    def test_ind_hazlo_paquete_same_line(self):
        text = ("Espagueti XEX\rIND $286 / HAZLO PAQUETE +$79\r(180 g)\r"
                "Pasta con verduras y camarón (100 g).\r")
        segs = [seg("Espagueti XEX\r", T),
                seg("IND $286 / HAZLO PAQUETE +$79\r", P),
                seg("(180 g)\r", G),
                seg("Pasta con verduras y camarón (100 g).\r", D)]
        layer = mk_layer(0, "Pag 01 / pastas", text, segs, 400)
        fe = {"file": "MVP.tif", "filename": "MVP.tif", "layers": [layer]}
        bp = build_file_blueprint(fe, mvp_catalog(), "comidas")
        self.assertEqual(len(bp["slots"]), 2)
        ind, paq = bp["slots"]
        self.assertEqual(ind["original_token"], "IND $286")
        self.assertEqual(ind["matched_dish_text"], "Espagueti XEX (180 g)")
        self.assertEqual(ind["product_id"], 3)
        self.assertEqual(ind["price_label"], "default")
        self.assertEqual(ind["status"], "auto_matched")
        self.assertEqual(paq["original_token"], "+$79")
        self.assertEqual(paq["matched_dish_text"], "HAZLO PAQUETE")
        self.assertEqual(paq["price_label"], "paquete")
        self.assertEqual(paq["status"], "unmatched")  # no existe en el Excel MVP
        self.assertIsNone(paq["product_id"])
        _assert_no_gramaje_slots(self, bp, fe)

    def test_bullet_option_column_pag03(self):
        name_text = ("-Pollo (60 g)\r-Queso (60 g)\r-Huevo (2 pz)\r"
                     "-Cecina (100 g)\r-Arrachera (100 g)\r")
        price_text = "$213\r$213\r$213\r$259\r$259\r"
        nl = mk_layer(0, "Pag 03 / Información  / relleno", name_text,
                      [seg(name_text, D)], 400, tx=500, right=1300)
        pl = mk_layer(1, "Pag 03 / Información  / precios", price_text,
                      [seg(price_text, P)], 400, tx=2000, right=2150, sx=2.0)
        fe = {"file": "MVP.tif", "filename": "MVP.tif", "layers": [nl, pl]}
        bp = build_file_blueprint(fe, mvp_catalog(), "comidas")
        self.assertEqual(len(bp["slots"]), 5)
        self.assertEqual([s["product_id"] for s in bp["slots"]], [4, 5, 6, 7, 8])
        self.assertTrue(all(s["status"] == "auto_matched" for s in bp["slots"]))
        self.assertEqual([s["matched_dish_text"] for s in bp["slots"]],
                         ["Pollo (60 g)", "Queso (60 g)", "Huevo (2 pz)",
                          "Cecina (100 g)", "Arrachera (100 g)"])
        _assert_no_gramaje_slots(self, bp, fe)

    def test_pag04_inline_complements(self):
        t1 = "AGREGA ARRACHERA EXTRA (100 g) POR $59\r"
        t2 = "+$25 HAZ TU CAFÉ LECHERO\r"
        layers = [mk_layer(0, "Pag 4 / Información  / Chilaquiles  / extra", t1,
                           [seg(t1, SB)], 600, tx=300, right=1100),
                  mk_layer(1, "Pag 4 / Información  / Chilacos / Título Chilacos / cafe", t2,
                           [seg(t2, SB)], 460, tx=1900, right=2400)]
        fe = {"file": "MVPDes.tif", "filename": "MVPDes.tif", "layers": layers}
        bp = build_file_blueprint(fe, mvp_catalog(), "desayunos")
        self.assertEqual(len(bp["slots"]), 2)
        self.assertTrue(all(s["is_inline"] for s in bp["slots"]))
        self.assertEqual([s["product_id"] for s in bp["slots"]], [9, 10])
        self.assertTrue(all(s["status"] == "auto_matched" for s in bp["slots"]))
        _assert_no_gramaje_slots(self, bp, fe)

    def test_pag04_prote_options_multi_price(self):
        name_text = ("- Huevo (2 pzas)\r- Pechuga (100 g)\r"
                     "- Cecina (100 g)\r- Arrachera (100 g)\r")
        price_text = "$ 37\r$ 37\r$ 45\r$ 59\r"
        nl = mk_layer(0, "Pag 4 / Información  / Chilacos / Chilacos / 4-Agrega la Prote  / Información  / opciones",
                      name_text, [seg(name_text, D)], 400, tx=500, right=1300)
        pl = mk_layer(1, "Pag 4 / Información  / Chilacos / Chilacos / 4-Agrega la Prote  / Información  / precios",
                      price_text, [seg(price_text, D)], 400, tx=2000, right=2150)
        fe = {"file": "MVPDes.tif", "filename": "MVPDes.tif", "layers": [nl, pl]}
        bp = build_file_blueprint(fe, mvp_catalog(), "desayunos")
        self.assertEqual(len(bp["slots"]), 4)
        self.assertEqual([s["product_id"] for s in bp["slots"]], [11, 12, 13, 14])
        self.assertTrue(all(s["status"] == "auto_matched" for s in bp["slots"]))
        _assert_no_gramaje_slots(self, bp, fe)

    def test_pag04_mixed_chilaquiles_title(self):
        text = "CHILAQUILES\rTRADICIONALES\r$165\r\r"
        segs = [seg("CHILAQUILES\rTRADICIONALES\r", T), seg("$165\r\r", P)]
        layer = mk_layer(0, "Pag 4 / Información  / Chilaquiles  / Chilaquiles Tradicionales / titulo",
                         text, segs, 400)
        fe = {"file": "MVPDes.tif", "filename": "MVPDes.tif", "layers": [layer]}
        bp = build_file_blueprint(fe, mvp_catalog(), "desayunos")
        self.assertEqual(len(bp["slots"]), 1)
        s = bp["slots"][0]
        self.assertEqual(s["matched_dish_text"], "CHILAQUILES TRADICIONALES")
        self.assertEqual(s["product_id"], 16)
        self.assertEqual(s["status"], "auto_matched")

    def test_mvc_single_token_inline_unchanged(self):
        text = "ORDEN DE ARRACHERA (100 g) $58\r"
        layer = mk_layer(0, "Pag 10 / COMPLEMENTOS / orden", text,
                         [seg(text, ("MyriadPro-Regular", 49.35, 62.77, False))],
                         600, tx=700, right=1900)
        fe = {"file": "MVC.tif", "filename": "MVC.tif", "layers": [layer]}
        cat = mk_catalog([(9, "desayunos", "CHILAQUILES", "orden de arrachera",
                           "100g", "58", "63")])
        bp = build_file_blueprint(fe, cat, "desayunos")
        self.assertEqual(len(bp["slots"]), 1)
        s = bp["slots"][0]
        self.assertTrue(s["is_inline"])
        self.assertEqual(s["matched_dish_text"], "ORDEN DE ARRACHERA (100 g)")
        self.assertEqual(s["price_label"], "default")
        self.assertEqual(s["status"], "auto_matched")


# --------------------------------------------------------------------------- #
# 3. Integracion real: Comidas UP + BD MVP + cero regresiones MVC              #
# --------------------------------------------------------------------------- #
def _menu_type(fe):
    hay = (fe.get("file") or fe.get("filename") or "").lower()
    for hint, menu in (("bebida", "bebidas"), ("comida", "comidas"), ("desayuno", "desayunos")):
        if hint in hay:
            return menu
    return "comidas"


@unittest.skipUnless(REAL_MVP, "faltan insumos reales de MVP")
class TestMvpRealIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.makedirs(OUT_DIR, exist_ok=True)
        if os.path.exists(MVP_BOUND_DB):
            os.unlink(MVP_BOUND_DB)
        cls.report = apply_import(MVP_XLSX, MVP_BOUND_DB, brand="MVP")
        with open(MVP_INV, encoding="utf-8") as fh:
            cls.inv = json.load(fh)
        cls.fe = next(f for f in cls.inv["files"] if "Comidas" in f["filename"])
        cls.catalog = load_catalog(MVP_BOUND_DB, "MVP", "U.P.")
        cls.bp = build_file_blueprint(cls.fe, cls.catalog, "comidas")
        cls.by_name = {p["canonical_name"]: p["id"] for p in cls.catalog["products"]}

    def test_auto_match_rates(self):
        st = self.bp["stats"]
        print(f"\n[MVP Comidas UP] auto {st['auto_matched']}/{st['active']} = "
              f"{st['pct_auto_total']}% | Excel {st['auto_in_excel']}/{st['in_excel']} = "
              f"{st['pct_auto_excel']}%")
        self.assertGreaterEqual(st["pct_auto_total"], 90.0)
        self.assertGreaterEqual(st["pct_auto_excel"], 95.0)
        self.assertEqual(st["auto_in_excel"], st["in_excel"])
        self.assertLessEqual(st["unmatched"], 2)

    def test_zero_gramaje_false_positives(self):
        n = _assert_no_gramaje_slots(self, self.bp, self.fe)
        self.assertGreaterEqual(n, 28)

    def test_determinism_two_runs(self):
        def sig(bp):
            return [(s["slot_key"], s["product_id"], s["confidence"], s["status"],
                     s["price_label"]) for s in bp["slots"]]
        again = build_file_blueprint(self.fe, self.catalog, "comidas")
        self.assertEqual(sig(self.bp), sig(again))

    def test_key_bindings(self):
        slots = self.bp["slots"]

        def find(page, token):
            return [s for s in slots if s["page_name"] == page
                    and s["original_token"] == token]

        self.assertEqual(find("Pag 1", "$128")[0]["product_id"],
                         self.by_name["espaguetti a la pobana"])
        xex = find("Pag 1", "IND $286")[0]
        self.assertEqual(xex["product_id"], self.by_name["espagueti xex"])
        self.assertEqual(xex["price_label"], "default")
        paq = find("Pag 1", "+$79")[0]
        self.assertEqual(paq["price_label"], "paquete")
        self.assertEqual(paq["matched_dish_text"], "HAZLO PAQUETE")
        self.assertEqual(paq["status"], "unmatched")
        self.assertEqual(find("Pag 1", "$134")[0]["product_id"],
                         self.by_name["arroz con mole poblano"])
        mole = [s for s in find("Pag 3", "$237")
                if s["matched_dish_text"].startswith("ENCHILADAS DE MOLE")]
        self.assertEqual(mole[0]["product_id"], self.by_name["enchiladas de mole"])
        for dish, name in (("Pollo", "pollo"), ("Queso", "queso"), ("Huevo", "huevo"),
                           ("Cecina", "cecina"), ("Arrachera", "arrachera")):
            s = [x for x in slots if x["page_name"] == "Pag 3"
                 and x["matched_dish_text"].startswith(dish)]
            self.assertEqual(len(s), 1, dish)
            self.assertEqual(s[0]["product_id"], self.by_name[name])
            self.assertEqual(s[0]["status"], "auto_matched")
        gaonera = [s for s in find("Pag 5", "$309")
                   if s["matched_dish_text"] == "TACOS DE GAONERA"]
        self.assertEqual(gaonera[0]["product_id"], self.by_name["tacos de gaonera"])
        self.assertEqual(find("Pag 9", "$366")[0]["product_id"],
                         self.by_name["arrachera arriera"])
        self.assertEqual(find("Pag 9", "$304")[0]["product_id"],
                         self.by_name["fajitas de arracgera o cecina"])
        self.assertEqual(find("Pag 9", "$292")[0]["product_id"],
                         self.by_name["gringa de arrachera"])

    def test_validator_on_pristine_document(self):
        rep = validate_blueprint_against_document(self.bp, self.fe)
        blocked_ids = set()
        for b in rep["blocked"]:
            self.assertEqual(b["code"], "STYLERUN_BOUNDARY_CROSS",
                             f"bloqueo inesperado en documento intacto: {b}")
            blocked_ids.add(b["slot_id"])
        for s in self.bp["slots"]:
            if s["status"] == "auto_matched":
                sid = s.get("id") or s["slot_key"]
                self.assertTrue(sid in blocked_ids or
                                any(r["ok"] and r["slot_id"] == sid
                                    for r in rep["results"]))

    @unittest.skipUnless(REAL_MVC_BP, "faltan insumos reales de MVC")
    def test_mvc_no_regression(self):
        with open(MVC_INV, encoding="utf-8") as fh:
            inv = json.load(fh)
        cat = load_catalog(MVC_DB, "MVC", "Puebla")
        active = auto = in_excel = auto_excel = 0
        for fe in inv["files"]:
            st = build_file_blueprint(fe, cat, _menu_type(fe))["stats"]
            active += st["active"]
            auto += st["auto_matched"]
            in_excel += st["in_excel"]
            auto_excel += st["auto_in_excel"]
        print(f"\n[MVC] auto {auto}/{active} = {100*auto/active:.2f}% | "
              f"Excel {auto_excel}/{in_excel} = {100*auto_excel/in_excel:.2f}%")
        self.assertEqual((auto, active, auto_excel, in_excel), (175, 194, 175, 179))
        self.assertGreaterEqual(100 * auto / active, 90.2)
        self.assertGreaterEqual(100 * auto_excel / in_excel, 97.7)


if __name__ == "__main__":
    unittest.main(verbosity=2)
