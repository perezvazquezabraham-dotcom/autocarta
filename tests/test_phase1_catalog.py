"""Pruebas exhaustivas de la Fase 1 (catálogo local + redondeo + importador + masivo).

Ejecutar:  python -m unittest tests/test_phase1_catalog.py -v
No toca ``autocarta/engines/``, ``out/poc/`` ni ``tests/test_poc_phase0.py``.
El Excel real se abre en modo SOLO LECTURA.
"""

import os
import shutil
import tempfile
import time
import unittest
from decimal import Decimal

from openpyxl import Workbook

from autocarta.pricing import round_price
from autocarta.pricing.bulk import adjust_percent, adjust_fixed, preview_adjustment
from autocarta.db.repository import CatalogRepository
from autocarta.excel.importer import (apply_import, preview_import, parse_workbook,
                                      canonical_name, clean_text)
from autocarta import cli_catalog

_WS_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_XLSX = next(
    (p for p in (
        os.path.join(_WS_ROOT, "02_CARTAS", "02_EXCEL_PRECIOS", "Precios Carta 2027-MVC (12 %).xlsx"),
        os.path.join(_WS_ROOT, "Precios Carta 2027-MVC (12 %).xlsx"),
    ) if os.path.isfile(p)),
    os.path.join(_WS_ROOT, "02_CARTAS", "02_EXCEL_PRECIOS", "Precios Carta 2027-MVC (12 %).xlsx"),
)

EXPECTED_SHEET_COUNTS = {
    "desayunos": 66, "comidas": 44, "bebidas": 50,
    "teziu desayunos": 67, "teziu comidas": 43, "bebidas teziu": 46,
}
EXPECTED_TOTAL = 316

_PRICE_COLS = ("id,product_id,variant_id,price_label,current_price,raw_excel_price,"
               "final_price,cost_amount,cost_pct,increment_pct,active_in_variant,updated_at")


def _snapshot(db_path):
    repo = CatalogRepository.open_readonly(db_path)
    try:
        prices = [tuple(r) for r in repo.conn.execute(
            f"SELECT {_PRICE_COLS} FROM product_prices ORDER BY id")]
        products = [tuple(r) for r in repo.conn.execute(
            "SELECT id,brand_id,menu_type,section,canonical_name,display_name,portion,"
            "notes,is_active FROM products ORDER BY id")]
        return prices, products
    finally:
        repo.close()


def _make_price_xlsx(path, products, sheet="comidas"):
    """Excel sintético con encabezado + sección SOPAS + productos."""
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append([None, "LISTA DE PRECIOS TEST"])
    ws.append(["cantidad", None, "precio actual", None, None, None, None, None, None, "precio final"])
    ws.append([None, "SOPAS"])
    for portion, name, current, final in products:
        ws.append([portion, name, current, None, None, None, None, None, None, final])
    wb.save(path)
    wb.close()


class TestRounding(unittest.TestCase):
    def test_psychological_examples(self):
        cases = {
            "149.00": 149, "149.50": 149, "149.99": 149, "99.80": 99,
            "199.47": 199, "249.90": 249, "142.49": 142, "50.40": 50,
            "114.24": 114, "152.50": 153, "148.50": 149, "82.50": 83,
            "98.94": 99, "53.58": 54, "99.99": 99,
        }
        for raw, expected in cases.items():
            self.assertEqual(round_price(Decimal(raw)), Decimal(expected), raw)

    def test_decimal_precision_no_float_artifact(self):
        self.assertEqual(round_price(142.49000000000001), Decimal(142))
        self.assertEqual(round_price(142.49), Decimal(142))
        self.assertEqual(round_price(152.5), Decimal(153))
        self.assertIsInstance(round_price(Decimal("142.49")), Decimal)

    def test_fraction_boundary(self):
        self.assertEqual(round_price(Decimal("142.49")), Decimal(142))
        self.assertEqual(round_price(Decimal("142.495")), Decimal(143))
        self.assertEqual(round_price(Decimal("142.50")), Decimal(143))

    def test_exact_integers_unchanged(self):
        for n in (50, 100, 149, 150, 233, 195):
            self.assertEqual(round_price(Decimal(n)), Decimal(n))

    def test_nonpositive_returns_zero(self):
        self.assertEqual(round_price(Decimal("0")), Decimal("0"))
        self.assertEqual(round_price(Decimal("-5")), Decimal("0"))

    def test_other_modes(self):
        self.assertEqual(round_price(Decimal("142.49"), "none"), Decimal("142.49"))
        self.assertEqual(round_price(Decimal("142.10"), "ceil"), Decimal(143))
        self.assertEqual(round_price(Decimal("142.50"), "nearest"), Decimal(143))
        self.assertEqual(round_price(Decimal("142.49"), "nearest"), Decimal(142))
        self.assertEqual(round_price(Decimal("142.49"), "multiple_5"), Decimal(140))
        self.assertEqual(round_price(Decimal("142.50"), "multiple_5"), Decimal(145))

    def test_unknown_rule_raises(self):
        with self.assertRaises(ValueError):
            round_price(Decimal("10"), "nope")


class TestRealImport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="phase1_real_")
        cls.db = os.path.join(cls.tmp, "real.sqlite")
        t0 = time.perf_counter()
        cls.report = apply_import(REAL_XLSX, cls.db, brand="MVC")
        cls.elapsed = time.perf_counter() - t0
        cls.repo = CatalogRepository.open_readonly(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.repo.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _price(self, variant, menu, canonical):
        return self.repo.conn.execute(
            "SELECT pp.* FROM product_prices pp"
            " JOIN products p ON p.id=pp.product_id"
            " JOIN variants v ON v.id=pp.variant_id"
            " WHERE v.code=? AND p.menu_type=? AND p.canonical_name=?",
            (variant, menu, canonical)).fetchone()

    def test_import_under_2_seconds(self):
        self.assertLess(self.elapsed, 2.0, f"importó en {self.elapsed:.3f}s")

    def test_sheet_counts_exact(self):
        self.assertEqual(self.report.sheet_counts, EXPECTED_SHEET_COUNTS)

    def test_total_products(self):
        self.assertEqual(sum(self.report.sheet_counts.values()), EXPECTED_TOTAL)
        n = self.repo.conn.execute("SELECT COUNT(*) c FROM product_prices").fetchone()["c"]
        self.assertEqual(n, EXPECTED_TOTAL)

    def test_all_added_on_first_import(self):
        self.assertEqual(self.report.counts().get("added"), EXPECTED_TOTAL)

    def test_no_headers_sections_totals_leaked(self):
        bad = {"producto", "total global", "jugos", "sopas", "pastas", "bebidas calientes",
               "bebidas frias", "desayuno", "comida", "bebida", "milkshake", "lattes",
               "postres", "leyendas del viejo", "enchiladas", "chilaquiles", "emparedados",
               "aves", "carnes", "pescados", "saludables", "dulces desayunos", "de la granja",
               "especialidades", "especialidades europeas", "desde mexico", "clasicos de mi viejo cafe",
               "omelletes del chef", "lista de precios carta 2026"}
        rows = self.repo.conn.execute("SELECT canonical_name FROM products").fetchall()
        leaked = [r["canonical_name"] for r in rows if r["canonical_name"] in bad]
        self.assertEqual(leaked, [])

    def test_accents_preserved_in_display(self):
        names = {r["display_name"] for r in self.repo.conn.execute("SELECT display_name FROM products")}
        for expected in ("SÚPER VERDE", "TAMPIQUEÑA", "CONSOMÉ DE POLLO", "CAFÉ LATTE"):
            self.assertIn(expected, names)

    def test_nbsp_cleaned(self):
        row = self._price("Puebla", "bebidas", "naranjada")
        self.assertIsNotNone(row)
        self.assertNotIn("\xa0", row["display_name"] if "display_name" in row.keys() else "")
        prod = self.repo.conn.execute(
            "SELECT display_name FROM products WHERE canonical_name='naranjada'").fetchone()
        self.assertEqual(prod["display_name"], "NARANJADA")
        self.assertEqual(clean_text("NARANJADA\xa0"), "NARANJADA")

    def test_new_product_without_previous_price(self):
        row = self._price("Puebla", "bebidas", "jarra de horchata")
        self.assertIsNotNone(row)
        self.assertIsNone(row["current_price"])
        self.assertEqual(Decimal(row["raw_excel_price"]), Decimal(195))
        self.assertEqual(Decimal(row["final_price"]), Decimal(195))
        extra = self._price("Teziutlán", "desayunos", "extra de jarra individual")
        self.assertIsNotNone(extra)
        self.assertIsNone(extra["current_price"])
        self.assertEqual(Decimal(extra["final_price"]), Decimal(35))

    def test_sopa_de_choclo_both_variants(self):
        for variant, raw in (("Puebla", "114.24"), ("Teziutlán", "94")):
            row = self._price(variant, "comidas", "sopa de choclo")
            self.assertIsNotNone(row, variant)
            self.assertEqual(Decimal(row["raw_excel_price"]), Decimal(raw))

    def test_quiche_poblano_fallback_to_current(self):
        row = self._price("Puebla", "comidas", "quiche poblano")
        self.assertIsNotNone(row)
        self.assertEqual(Decimal(row["raw_excel_price"]), Decimal(233))
        self.assertEqual(Decimal(row["final_price"]), Decimal(233))

    def test_psychological_applied_on_real_data(self):
        self.assertEqual(Decimal(self._price("Puebla", "comidas", "chalupas")["final_price"]), Decimal(99))
        self.assertEqual(Decimal(self._price("Puebla", "comidas", "sopa de choclo")["final_price"]), Decimal(114))
        self.assertEqual(Decimal(self._price("Puebla", "bebidas", "jarra de horchata")["final_price"]), Decimal(195))

    def test_sections_assigned(self):
        prod = self.repo.conn.execute(
            "SELECT section FROM products WHERE canonical_name='sopa de cebolla' AND menu_type='comidas'").fetchone()
        self.assertEqual(prod["section"], "SOPAS")
        esp = self.repo.conn.execute(
            "SELECT section FROM products WHERE canonical_name='espresso' AND menu_type='bebidas'").fetchone()
        self.assertEqual(esp["section"], "BEBIDAS CALIENTES")

    def test_montecristo_two_sections_teziu(self):
        rows = self.repo.conn.execute(
            "SELECT p.section, pp.final_price FROM product_prices pp"
            " JOIN products p ON p.id=pp.product_id JOIN variants v ON v.id=pp.variant_id"
            " WHERE v.code='Teziutlán' AND p.menu_type='desayunos' AND p.canonical_name='montecristo'"
            " ORDER BY p.section").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["section"] for r in rows}, {"DULCES DESAYUNOS", "EMPAREDADOS"})

    def test_portion_igual_and_notes(self):
        row = self.repo.conn.execute(
            "SELECT portion FROM products WHERE canonical_name='panino de la casa' AND menu_type='desayunos'").fetchone()
        self.assertEqual(row["portion"], "igual")
        notes = self.repo.conn.execute(
            "SELECT notes FROM products WHERE canonical_name='sopa de choclo' AND menu_type='comidas'").fetchone()
        self.assertIn("elote", notes["notes"])

    def test_skipped_reasons_present(self):
        reasons = {s["reason"] for s in self.report.skipped}
        for required in ("header", "section", "summary", "empty"):
            self.assertIn(required, reasons)

    def test_variants_and_menus_seeded(self):
        variants = {r["code"] for r in self.repo.conn.execute("SELECT code FROM variants")}
        self.assertEqual(variants, {"Puebla", "Teziutlán"})
        menus = self.repo.conn.execute("SELECT COUNT(*) c FROM menus").fetchone()["c"]
        self.assertEqual(menus, 6)


class TestReimportDiff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="phase1_diff_")
        self.db = os.path.join(self.tmp, "diff.sqlite")
        self.a = os.path.join(self.tmp, "a.xlsx")
        self.b = os.path.join(self.tmp, "b.xlsx")
        _make_price_xlsx(self.a, [
            ("300ml", "SOPA A", 100, 100),
            ("300ml", "SOPA B", 100, 100),
            ("300ml", "SOPA C", 100, 100),
            ("300ml", "SOPA D", 100, 100),
        ])
        _make_price_xlsx(self.b, [
            ("300ml", "SOPA A", 100, 100),   # unchanged
            ("300ml", "SOPA B", 100, 120),   # increased
            ("300ml", "SOPA C", 100, 80),    # decreased
            ("300ml", "SOPA E", None, 90),   # added
        ])                                   # SOPA D removed
        apply_import(self.a, self.db, brand="MVC")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_diff_exact_classification(self):
        report = apply_import(self.b, self.db, brand="MVC")
        counts = report.counts()
        self.assertEqual(counts.get("unchanged"), 1)
        self.assertEqual(counts.get("increased"), 1)
        self.assertEqual(counts.get("decreased"), 1)
        self.assertEqual(counts.get("added"), 1)
        self.assertEqual(counts.get("removed"), 1)
        by_name = {e["display_name"]: e["change_type"] for e in report.entries}
        self.assertEqual(by_name["SOPA A"], "unchanged")
        self.assertEqual(by_name["SOPA B"], "increased")
        self.assertEqual(by_name["SOPA C"], "decreased")
        self.assertEqual(by_name["SOPA E"], "added")
        self.assertEqual(by_name["SOPA D"], "removed")

    def test_removed_deactivated_and_rollback_reactivates(self):
        report = apply_import(self.b, self.db, brand="MVC")
        repo = CatalogRepository(self.db)
        d = repo.conn.execute(
            "SELECT pp.active_in_variant FROM product_prices pp JOIN products p ON p.id=pp.product_id"
            " WHERE p.canonical_name='sopa d'").fetchone()
        self.assertEqual(d["active_in_variant"], 0)
        repo.rollback_batch(report.batch_id)
        d2 = repo.conn.execute(
            "SELECT pp.active_in_variant FROM product_prices pp JOIN products p ON p.id=pp.product_id"
            " WHERE p.canonical_name='sopa d'").fetchone()
        self.assertEqual(d2["active_in_variant"], 1)
        e = repo.conn.execute(
            "SELECT COUNT(*) c FROM products WHERE canonical_name='sopa e'").fetchone()
        self.assertEqual(e["c"], 0)  # added product removed on rollback
        repo.close()

    def test_preview_does_not_write(self):
        before = _snapshot(self.db)
        report = preview_import(self.b, self.db, brand="MVC")
        after = _snapshot(self.db)
        self.assertEqual(before, after)
        self.assertEqual(report.counts().get("removed"), 1)
        self.assertFalse(report.applied)

    def test_preview_on_missing_db_is_all_added(self):
        fresh = os.path.join(self.tmp, "fresh.sqlite")
        report = preview_import(self.a, fresh, brand="MVC")
        self.assertEqual(report.counts().get("added"), 4)
        self.assertFalse(os.path.exists(fresh))


class TestBulkManualRollback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="phase1_bulk_")
        cls.db = os.path.join(cls.tmp, "bulk.sqlite")
        apply_import(REAL_XLSX, cls.db, brand="MVC")
        cls.base = _snapshot(cls.db)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_bulk_percent_dry_run_no_write(self):
        repo = CatalogRepository(self.db)
        before = _snapshot(self.db)
        dry = repo.bulk_adjust_percent({"variant": "Puebla", "menu": "comidas"}, 5, dry_run=True)
        repo.close()
        self.assertIsNone(dry["batch_id"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["matched"], 44)
        self.assertGreater(dry["changed"], 0)
        self.assertEqual(_snapshot(self.db), before)

    def test_bulk_percent_apply_and_rollback_exact(self):
        repo = CatalogRepository(self.db)
        before = _snapshot(self.db)
        rep = repo.bulk_adjust_percent({"variant": "Puebla", "menu": "comidas"}, 5)
        self.assertIsNotNone(rep["batch_id"])
        self.assertEqual(rep["changed"], 44)
        self.assertNotEqual(_snapshot(self.db), before)
        repo.rollback_batch(rep["batch_id"])
        repo.close()
        self.assertEqual(_snapshot(self.db), before)

    def test_bulk_fixed_apply_and_rollback(self):
        repo = CatalogRepository(self.db)
        before = _snapshot(self.db)
        rep = repo.bulk_adjust_fixed({"variant": "Teziutlán", "menu": "bebidas"}, 10)
        self.assertGreater(rep["changed"], 0)
        repo.rollback_batch(rep["batch_id"])
        repo.close()
        self.assertEqual(_snapshot(self.db), before)

    def test_bulk_negative_percent(self):
        repo = CatalogRepository(self.db)
        before = _snapshot(self.db)
        rep = repo.bulk_adjust_percent({"variant": "Puebla", "menu": "bebidas"}, -10)
        self.assertTrue(all(c["change_type"] == "decreased" for c in rep["changes"]))
        repo.rollback_batch(rep["batch_id"])
        repo.close()
        self.assertEqual(_snapshot(self.db), before)

    def test_manual_price_and_rollback(self):
        repo = CatalogRepository(self.db)
        before = _snapshot(self.db)
        pp = repo.conn.execute(
            "SELECT pp.id FROM product_prices pp JOIN products p ON p.id=pp.product_id"
            " JOIN variants v ON v.id=pp.variant_id"
            " WHERE v.code='Puebla' AND p.menu_type='comidas' AND p.canonical_name='chalupas'").fetchone()
        man = repo.set_manual_price(pp["id"], 150, note="ajuste puntual")
        self.assertEqual(man["new_price"], "150")
        self.assertNotEqual(_snapshot(self.db), before)
        repo.rollback_batch(man["batch_id"])
        repo.close()
        self.assertEqual(_snapshot(self.db), before)

    def test_rollback_import_empties_catalog(self):
        fresh = os.path.join(self.tmp, "fresh.sqlite")
        report = apply_import(REAL_XLSX, fresh, brand="MVC")
        repo = CatalogRepository(fresh)
        repo.rollback_batch(report.batch_id)
        n_prices = repo.conn.execute("SELECT COUNT(*) c FROM product_prices").fetchone()["c"]
        n_products = repo.conn.execute("SELECT COUNT(*) c FROM products").fetchone()["c"]
        repo.close()
        self.assertEqual(n_prices, 0)
        self.assertEqual(n_products, 0)

    def test_double_rollback_raises(self):
        repo = CatalogRepository(self.db)
        rep = repo.bulk_adjust_fixed({"variant": "Puebla", "menu": "desayunos"}, 5)
        repo.rollback_batch(rep["batch_id"])
        with self.assertRaises(ValueError):
            repo.rollback_batch(rep["batch_id"])
        repo.close()

    def test_pure_bulk_functions(self):
        self.assertEqual(adjust_percent(Decimal(100), 5), Decimal(105))
        self.assertEqual(adjust_percent(Decimal(100), -10), Decimal(90))
        self.assertEqual(adjust_fixed(Decimal(100), 10), Decimal(110))
        self.assertEqual(adjust_fixed(Decimal(100), -200), Decimal(0))
        pv = preview_adjustment(Decimal("98.94"), percent=0)
        self.assertEqual(pv["new_price"], Decimal(99))


class TestCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="phase1_cli_")
        self.db = os.path.join(self.tmp, "cli.sqlite")
        self.xlsx = os.path.join(self.tmp, "menu.xlsx")
        _make_price_xlsx(self.xlsx, [
            ("300ml", "SOPA A", 100, 100),
            ("300ml", "SOPA B", 100, 120),
        ])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, argv):
        import contextlib, io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli_catalog.main(argv)
        return code, buf.getvalue()

    def test_cli_import_and_summary(self):
        code, out = self._run(["import", self.xlsx, "--db", self.db, "--brand", "MVC",
                               "--out-report", os.path.join(self.tmp, "r.md"),
                               "--out-report", os.path.join(self.tmp, "r.json")])
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(self.db))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "r.md")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "r.json")))
        code, out = self._run(["export-summary", "--db", self.db,
                               "--out", os.path.join(self.tmp, "s.json")])
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "s.json")))

    def test_cli_preview_no_db(self):
        code, out = self._run(["import", self.xlsx, "--db", self.db, "--preview"])
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.db))

    def test_cli_bulk_dry_run_and_rollback(self):
        self._run(["import", self.xlsx, "--db", self.db])
        before = _snapshot(self.db)
        code, out = self._run(["bulk", "--db", self.db, "--variant", "Puebla",
                               "--menu", "comidas", "--percent", "5", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertEqual(_snapshot(self.db), before)
        code, out = self._run(["bulk", "--db", self.db, "--variant", "Puebla",
                               "--menu", "comidas", "--percent", "5"])
        self.assertEqual(code, 0)
        self.assertNotEqual(_snapshot(self.db), before)
        repo = CatalogRepository.open_readonly(self.db)
        batch_id = repo.conn.execute(
            "SELECT id FROM change_batches WHERE source_type='bulk_percent' ORDER BY id DESC LIMIT 1").fetchone()["id"]
        repo.close()
        code, out = self._run(["rollback", "--db", self.db, "--batch-id", str(batch_id)])
        self.assertEqual(code, 0)
        self.assertEqual(_snapshot(self.db), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
