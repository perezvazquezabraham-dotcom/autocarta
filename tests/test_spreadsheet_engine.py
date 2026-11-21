"""Pruebas del motor de fórmulas y pegado inteligente (hoja de cálculo).

Ejecutar:
  python -m pytest tests/test_spreadsheet_engine.py -v
"""
from __future__ import annotations

import os
import sys
import unittest
from decimal import Decimal

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from autocarta.spreadsheet import (
    compute_selection_stats,
    evaluate_formula,
    format_range_as_tsv,
    plan_clipboard_paste,
    plan_fill_down,
    preview_batch_formula,
    shift_formula_references,
)


def _target(row_index, name, price, product_price_id=None):
    return {
        "row_index": row_index,
        "product_id": row_index + 1,
        "product_price_id": product_price_id or (row_index + 1),
        "display_name": name,
        "current_price": Decimal(str(price)),
        "final_price": Decimal(str(price)),
    }


class TestEvaluateFormula(unittest.TestCase):
    def test_arithmetic(self):
        cases = {
            "=152*1.12": "170.24",
            "=10+5*2": "20",
            "=(10+5)*2": "30",
            "=-5+10": "5",
            "=100/4": "25",
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                res = evaluate_formula(expr, {})
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["value"], Decimal(expected))
                self.assertEqual(res["formatted"], expected)
                self.assertEqual(res["formula"], expr)

    def test_direct_numbers(self):
        for expr, expected in (("161", "161"), ("$161.50", "161.5"), ("1,250", "1250")):
            with self.subTest(expr=expr):
                res = evaluate_formula(expr, {})
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["value"], Decimal(expected))

    def test_percentage_shortcuts(self):
        ctx = {"current_price": Decimal("161"), "base_price": Decimal("100")}
        res = evaluate_formula("+12%", ctx)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["value"], Decimal("180.32"))
        res = evaluate_formula("-5%", {"current_price": Decimal("200")})
        self.assertEqual(res["value"], Decimal("190"))

    def test_absolute_shortcuts(self):
        ctx = {"current_price": Decimal("100"), "base_price": Decimal("100")}
        self.assertEqual(evaluate_formula("+15", ctx)["value"], Decimal("115"))
        self.assertEqual(evaluate_formula("-10", ctx)["value"], Decimal("90"))

    def test_relative_shortcut_needs_base(self):
        res = evaluate_formula("+12%", {})
        self.assertFalse(res["ok"])
        self.assertIn("precio", res["error"].lower())

    def test_cell_references(self):
        rows = [
            {"base_price": Decimal("100"), "current_price": Decimal("110"), "comparison_price": Decimal("120")},
            {"base_price": Decimal("200"), "current_price": Decimal("210"), "comparison_price": Decimal("220")},
        ]
        self.assertEqual(evaluate_formula("=B1*1.12", {}, rows)["value"], Decimal("112"))
        self.assertEqual(evaluate_formula("=C2+10", {}, rows)["value"], Decimal("220"))
        self.assertEqual(evaluate_formula("=D1-5", {}, rows)["value"], Decimal("115"))
        self.assertFalse(evaluate_formula("=C9+1", {}, rows)["ok"])

    def test_sum_and_avg_ranges(self):
        rows = [{"current_price": Decimal(v)} for v in (10, 20, 30)]
        self.assertEqual(evaluate_formula("=SUM(C1:C3)", {}, rows)["value"], Decimal("60"))
        self.assertEqual(evaluate_formula("=AVG(C1:C3)", {}, rows)["value"], Decimal("20"))
        self.assertEqual(evaluate_formula("=SUM(C1:C3)/3", {}, rows)["value"], Decimal("20"))

    def test_mvc_and_rounding_functions(self):
        self.assertEqual(evaluate_formula("=MVC(152*1.12)", {})["value"], Decimal("170"))
        self.assertEqual(evaluate_formula("=MVC(C1)", {}, [{"current_price": Decimal("152.50")}])["value"], Decimal("153"))
        self.assertEqual(evaluate_formula("=ROUND(1.234, 2)", {})["value"], Decimal("1.23"))
        self.assertEqual(evaluate_formula("=MROUND(152, 5)", {})["value"], Decimal("150"))
        self.assertEqual(evaluate_formula("=CEIL(152.1)", {})["value"], Decimal("153"))
        self.assertEqual(evaluate_formula("=MROUND(152, 5)", {}, rounding_rule="none")["value"], Decimal("150"))

    def test_security_rejects_malicious_expressions(self):
        malicious = [
            "__import__('os')",
            "=().__class__.__mro__",
            "=1; import os",
            "=[x for x in (1, 2)]",
            "=open('/etc/passwd').read()",
            "=lambda: 1",
        ]
        for expr in malicious:
            with self.subTest(expr=expr):
                res = evaluate_formula(expr, {})
                self.assertFalse(res["ok"], expr)
                self.assertIsInstance(res["error"], str)
                self.assertTrue(res["error"])

    def test_division_by_zero(self):
        res = evaluate_formula("=1/0", {})
        self.assertFalse(res["ok"])
        self.assertIn("cero", res["error"].lower())


class TestPlanClipboardPasteSingleColumn(unittest.TestCase):
    def test_clean_prices(self):
        targets = [_target(0, "A", 100), _target(1, "B", 200)]
        plan = plan_clipboard_paste("160\n170", targets)
        self.assertEqual(plan["mode"], "single_column")
        self.assertEqual(len(plan["matched"]), 2)
        self.assertEqual(plan["changed_count"], 2)
        self.assertEqual(plan["unchanged_count"], 0)
        self.assertEqual(plan["matched"][0]["new_price"], Decimal("160"))
        self.assertEqual(plan["matched"][1]["new_price"], Decimal("170"))
        self.assertEqual(plan["matched"][0]["delta"], Decimal("60"))
        self.assertEqual(plan["matched"][0]["row_index"], 0)

    def test_dollar_signs_commas_and_crlf(self):
        targets = [_target(0, "A", 100), _target(1, "B", 200)]
        plan = plan_clipboard_paste("$1,250.00\r\n$99.50", targets)
        self.assertEqual(plan["matched"][0]["new_price"], Decimal("1250.00"))
        self.assertEqual(plan["matched"][1]["new_price"], Decimal("99.50"))

    def test_start_row_and_overflow(self):
        targets = [_target(i, chr(65 + i), 10 * (i + 1)) for i in range(4)]
        plan = plan_clipboard_paste("500\n600\n700", targets, start_row=2)
        self.assertEqual([m["row_index"] for m in plan["matched"]], [2, 3])
        self.assertEqual(len(plan["unmatched"]), 1)
        self.assertEqual(plan["unmatched"][0]["reason"], "overflow")
        self.assertTrue(any("exceden" in w for w in plan["warnings"]))

    def test_relative_price_in_paste(self):
        targets = [_target(0, "A", 100)]
        plan = plan_clipboard_paste("+12%", targets)
        self.assertEqual(plan["matched"][0]["new_price"], Decimal("112"))


class TestPlanClipboardPasteMultiColumn(unittest.TestCase):
    def test_two_columns_with_header_and_accents(self):
        targets = [_target(0, "Tacos al Pastor", 110), _target(1, "Enchiladas Verdes", 125)]
        raw = "Platillo\tPrecio\nTACOS AL PASTOR\t$120\nenchiladas verdes\t130"
        plan = plan_clipboard_paste(raw, targets)
        self.assertEqual(plan["mode"], "multi_column")
        self.assertEqual(len(plan["matched"]), 2)
        self.assertTrue(all(m["match_type"] == "exact" for m in plan["matched"]))
        self.assertEqual(plan["matched"][0]["display_name"], "Tacos al Pastor")
        self.assertEqual(plan["matched"][0]["new_price"], Decimal("120"))
        self.assertEqual(plan["changed_count"], 2)
        self.assertTrue(any("encabezado" in w for w in plan["warnings"]))

    def test_five_column_messy_chef_excel(self):
        targets = [
            _target(0, "Pizza Margherita", 140),
            _target(1, "Tacos al Pastor", 110),
        ]
        raw = (
            "Platillo\tCosto\tMargen\tCategoría\tPrecio Final 2027\n"
            "PIZZA MARGHERITA\t80\t25%\tItaliana\t$150\n"
            "tacos al pastor\t50\t30%\tMexicana\t$120\n"
            "Platillo Fantasma\t10\t20%\tOtro\t$999"
        )
        plan = plan_clipboard_paste(raw, targets)
        self.assertEqual(plan["mode"], "multi_column")
        self.assertEqual(len(plan["matched"]), 2)
        self.assertEqual(plan["matched"][0]["new_price"], Decimal("150"))
        self.assertEqual(plan["matched"][1]["new_price"], Decimal("120"))
        self.assertEqual(len(plan["unmatched"]), 1)
        self.assertEqual(plan["unmatched"][0]["name"], "Platillo Fantasma")
        self.assertEqual(plan["unmatched"][0]["reason"], "no_match")
        self.assertEqual(plan["changed_count"], 2)
        self.assertEqual(plan["unchanged_count"], 0)
        self.assertTrue(any("columna de precio = 5" in w for w in plan["warnings"]))

    def test_fuzzy_name_matching(self):
        targets = [_target(0, "Sandwich de Jamon y Queso", 90)]
        raw = "Platillo\tPrecio\nSandwich Jamon Queso\t$100"
        plan = plan_clipboard_paste(raw, targets)
        self.assertEqual(len(plan["matched"]), 1)
        matched = plan["matched"][0]
        self.assertEqual(matched["match_type"], "fuzzy")
        self.assertIn("confidence", matched)
        self.assertEqual(matched["new_price"], Decimal("100"))

    def test_unchanged_when_price_identical(self):
        targets = [_target(0, "Cafe de Olla", 55)]
        raw = "Platillo\tPrecio\nCAFÉ DE OLLA\t$55"
        plan = plan_clipboard_paste(raw, targets)
        self.assertEqual(len(plan["matched"]), 1)
        self.assertEqual(plan["matched"][0]["match_type"], "exact")
        self.assertEqual(plan["matched"][0]["delta"], Decimal(0))
        self.assertEqual(plan["changed_count"], 0)
        self.assertEqual(plan["unchanged_count"], 1)

    def test_empty_paste(self):
        plan = plan_clipboard_paste("", [_target(0, "A", 10)])
        self.assertEqual(plan["matched"], [])
        self.assertEqual(plan["unchanged_count"], 1)
        self.assertEqual(plan["changed_count"], 0)


class TestEvaluateFormulaHardening(unittest.TestCase):
    def _rows(self, values, key="current_price"):
        return [{key: Decimal(str(v))} for v in values]

    def test_spanish_aggregate_aliases(self):
        rows = self._rows((10, 20, 30, 40, 50, 60))
        cases = {
            "=SUM(C1:C6)": "210",
            "=SUMA(C1:C6)": "210",
            "=AVG(C1:C6)": "35",
            "=PROMEDIO(C1:C6)": "35",
            "=AVERAGE(C1:C6)": "35",
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                res = evaluate_formula(expr, {}, rows)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["value"], Decimal(expected))

    def test_range_on_column_b_and_mixed_cases(self):
        rows = [
            {"base_price": Decimal(v), "current_price": Decimal(v * 2)}
            for v in range(1, 11)
        ]
        self.assertEqual(evaluate_formula("=AVG(B1:B10)", {}, rows)["value"], Decimal("5.5"))
        self.assertEqual(evaluate_formula("=suma(b1:b10)", {}, rows)["value"], Decimal("55"))
        self.assertEqual(evaluate_formula("=AVERAGE(C1:C6)", {}, rows)["value"], Decimal("7"))

    def test_min_max_english_and_spanish(self):
        rows = self._rows((10, 60, 30, 20))
        self.assertEqual(evaluate_formula("=MAX(C1:C4)", {}, rows)["value"], Decimal("60"))
        self.assertEqual(evaluate_formula("=MIN(C1:C4)", {}, rows)["value"], Decimal("10"))
        self.assertEqual(evaluate_formula("=max(8,99,3)", {}, rows)["value"], Decimal("99"))
        self.assertEqual(evaluate_formula("=min(8,99,3)", {}, rows)["value"], Decimal("3"))

    def test_rounding_aliases(self):
        cases = {
            "=ROUND(1.234, 2)": "1.23",
            "=REDONDEAR(1.234, 2)": "1.23",
            "=REDONDEAR(152*1.12)": "170",
            "=CEIL(152.1)": "153",
            "=REDONDEAR.MAS(152.1)": "153",
            "=REDONDEAR.MAS(1.231, 2)": "1.24",
            "=MROUND(152, 5)": "150",
            "=MVC(152.50)": "153",
        }
        for expr, expected in cases.items():
            with self.subTest(expr=expr):
                res = evaluate_formula(expr, {})
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["value"], Decimal(expected))

    def test_currency_and_format_tolerance(self):
        ctx = {"current_price": Decimal("100")}
        self.assertEqual(evaluate_formula("$1,250.50", {})["value"], Decimal("1250.50"))
        self.assertEqual(evaluate_formula("145 MXN", {})["value"], Decimal("145"))
        self.assertEqual(evaluate_formula("  150  dolares ", {})["value"], Decimal("150"))
        self.assertEqual(evaluate_formula("  +12.5% ", ctx)["value"], Decimal("112.5"))
        rows = [{"base_price": Decimal(v)} for v in (100, 200, 300, 400)]
        self.assertEqual(evaluate_formula("= B4 * 1.12", {}, rows)["value"], Decimal("448.00"))

    def test_absolute_dollar_locks_inside_formula(self):
        rows = [{"base_price": Decimal("100")}]
        self.assertEqual(evaluate_formula("=$B$1*2", {}, rows)["value"], Decimal("200"))

    def test_division_by_zero_guards(self):
        for expr in ("=1/0", "=10/(5-5)", "=SUM(C1:C3)/0"):
            with self.subTest(expr=expr):
                res = evaluate_formula(expr, {}, self._rows((1, 2, 3)))
                self.assertFalse(res["ok"])
                self.assertIn("cero", res["error"].lower())

    def test_negative_price_guard(self):
        for expr, ctx in (("=-5", {}), ("-10", {"current_price": Decimal("5")})):
            with self.subTest(expr=expr):
                res = evaluate_formula(expr, ctx)
                self.assertFalse(res["ok"])
                self.assertIn("negativo", res["error"].lower())

    def test_empty_expression_guard(self):
        for expr in ("", "   ", None):
            with self.subTest(expr=expr):
                res = evaluate_formula(expr, {})
                self.assertFalse(res["ok"])
                self.assertIn("vac", res["error"].lower())

    def test_absurdly_large_number_guard(self):
        for expr in ("=999999999999999*999999", "=1e20", "=10*10*10*10*10*10*10*10*10*10*10*10*10*10*10*10"):
            with self.subTest(expr=expr):
                res = evaluate_formula(expr, {})
                self.assertFalse(res["ok"])
                self.assertTrue(res["error"])


class TestShiftFormulaReferences(unittest.TestCase):
    def test_relative_shift_down(self):
        self.assertEqual(shift_formula_references("=B1*1.12", 2), "=B3*1.12")
        self.assertEqual(shift_formula_references("=B2+C3", 1), "=B3+C4")
        self.assertEqual(shift_formula_references("=B5", -3), "=B2")

    def test_absolute_locks(self):
        self.assertEqual(shift_formula_references("=$B$1*1.12", 2), "=$B$1*1.12")
        self.assertEqual(shift_formula_references("=$B1*1.12", 2), "=$B3*1.12")
        self.assertEqual(shift_formula_references("=B$1*1.12", 2), "=B$1*1.12")
        self.assertEqual(shift_formula_references("=$C$7+$D2", 3), "=$C$7+$D5")

    def test_out_of_range_returns_ref_error(self):
        self.assertEqual(shift_formula_references("=B1*1.12", -2), "=#REF!*1.12")

    def test_no_shift_and_non_formula(self):
        self.assertEqual(shift_formula_references("=B1*1.12", 0), "=B1*1.12")
        self.assertEqual(shift_formula_references("161", 5), "161")

    def test_does_not_shift_function_names(self):
        self.assertEqual(shift_formula_references("=MAX(B1:B3)*1.1", 1), "=MAX(B2:B4)*1.1")


class TestPlanFillDown(unittest.TestCase):
    def _targets(self, count=3, price="100"):
        return [
            {
                "row_index": i,
                "product_price_id": i + 1,
                "display_name": f"Platillo {i}",
                "current_price": Decimal(price),
                "final_price": Decimal(price),
            }
            for i in range(count)
        ]

    def test_formula_fill_down_shifts_references(self):
        plan = plan_fill_down("=B1*1.12", self._targets())
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["count"], 3)
        self.assertEqual(plan["errors"], [])
        self.assertEqual([i["formula"] for i in plan["items"]], ["=B1*1.12", "=B2*1.12", "=B3*1.12"])
        self.assertTrue(all(i["new_price"] == Decimal("112") for i in plan["items"]))
        self.assertEqual(plan["items"][0]["old_price"], Decimal("100"))
        self.assertEqual(plan["items"][0]["delta"], Decimal("12"))
        self.assertEqual(plan["items"][0]["delta_pct"], Decimal("12.0000"))
        self.assertTrue(all(i["valid"] for i in plan["items"]))

    def test_value_and_shortcut_fill_down(self):
        plan = plan_fill_down("150", self._targets(2))
        self.assertTrue(all(i["new_price"] == Decimal("150") for i in plan["items"]))
        plan = plan_fill_down("+10%", self._targets(2))
        self.assertTrue(all(i["new_price"] == Decimal("110") for i in plan["items"]))

    def test_source_row_index_controls_shift(self):
        plan = plan_fill_down("=B1*1.12", self._targets(4), source_row_index=2)
        self.assertEqual(
            [i["formula"] for i in plan["items"]],
            ["=#REF!*1.12", "=#REF!*1.12", "=B1*1.12", "=B2*1.12"],
        )
        self.assertTrue(plan["items"][0]["valid"] is False)

    def test_all_rows_argument_used_for_references(self):
        all_rows = [{"base_price": Decimal(v)} for v in (100, 200, 300)]
        plan = plan_fill_down("=B1*2", self._targets(3), all_rows=all_rows)
        self.assertEqual([i["new_price"] for i in plan["items"]], [Decimal("200"), Decimal("400"), Decimal("600")])

    def test_invalid_formula_reported(self):
        plan = plan_fill_down("=B1/0", self._targets(3))
        self.assertFalse(plan["ok"])
        self.assertEqual(plan["count"], 3)
        self.assertEqual(len(plan["errors"]), 3)
        self.assertTrue(all(not i["valid"] for i in plan["items"]))
        self.assertIn("cero", plan["items"][0]["error"].lower())

    def test_empty_selection(self):
        plan = plan_fill_down("=B1*1.12", [])
        self.assertEqual(plan, {"ok": True, "count": 0, "items": [], "errors": []})


class TestPreviewBatchFormula(unittest.TestCase):
    def _contexts(self, prices=(100, 200, 300)):
        return [
            {"row_index": i, "product_price_id": i + 1, "current_price": Decimal(str(p)), "final_price": Decimal(str(p))}
            for i, p in enumerate(prices)
        ]

    def test_summary_and_first_cell(self):
        res = preview_batch_formula("+10%", self._contexts())
        self.assertTrue(res["ok"])
        self.assertEqual(res["valid_count"], 3)
        self.assertEqual(res["count"], 3)
        self.assertIsNone(res["error"])
        self.assertEqual(res["preview"]["new_price"], Decimal("110"))
        self.assertEqual(res["first"]["new_price"], Decimal("110"))
        self.assertEqual(res["min_new"], Decimal("110"))
        self.assertEqual(res["max_new"], Decimal("330"))
        self.assertEqual(res["avg_delta_pct"], Decimal("10.0000"))

    def test_empty_expr(self):
        res = preview_batch_formula("", self._contexts())
        self.assertFalse(res["ok"])
        self.assertIsNone(res["preview"])
        self.assertIn("vac", res["error"].lower())

    def test_invalid_expr(self):
        res = preview_batch_formula("=1/0", self._contexts())
        self.assertFalse(res["ok"])
        self.assertIn("cero", res["error"].lower())

    def test_partial_validity(self):
        res = preview_batch_formula("=B1*2", self._contexts(), all_rows=[{"base_price": Decimal("100")}])
        self.assertTrue(res["ok"])
        self.assertEqual(res["valid_count"], 1)
        self.assertEqual(res["min_new"], Decimal("200"))
        self.assertEqual(res["max_new"], Decimal("200"))

    def test_is_fast(self):
        import time
        contexts = self._contexts(tuple(range(100, 600)))
        start = time.perf_counter()
        preview_batch_formula("=B1*1.12", contexts)
        self.assertLess(time.perf_counter() - start, 0.05)


class TestFormatRangeAsTsv(unittest.TestCase):
    def test_headers_decimals_and_empty(self):
        rows = [
            {"name": "Tacos", "price": Decimal("10.50")},
            {"name": "Enchiladas", "price": None},
        ]
        tsv = format_range_as_tsv(rows, ["name", "price"], include_headers=True)
        self.assertEqual(tsv, "name\tprice\r\nTacos\t10.5\r\nEnchiladas\t")

    def test_without_headers(self):
        tsv = format_range_as_tsv([{"a": 1, "b": 2}], ["a", "b"])
        self.assertEqual(tsv, "1\t2")

    def test_quotes_embedded_tabs_and_newlines(self):
        tsv = format_range_as_tsv([{"a": "x\ty", "b": 'say "hi"'}], ["a", "b"])
        self.assertEqual(tsv, '"x\ty"\t"say ""hi"""')

    def test_empty_rows(self):
        self.assertEqual(format_range_as_tsv([], ["a"]), "")


class TestComputeSelectionStats(unittest.TestCase):
    def test_exact_stats(self):
        res = compute_selection_stats([100, 200, 300])
        self.assertEqual(res["count"], 3)
        self.assertEqual(res["sum"], Decimal("600"))
        self.assertEqual(res["avg"], Decimal("200"))
        self.assertEqual(res["min"], Decimal("100"))
        self.assertEqual(res["max"], Decimal("300"))
        self.assertIsNone(res["avg_variation_pct"])

    def test_messy_values(self):
        res = compute_selection_stats(["100", "200 MXN", "$3"])
        self.assertEqual(res["count"], 3)
        self.assertEqual(res["sum"], Decimal("303"))
        self.assertEqual(res["min"], Decimal("3"))
        self.assertEqual(res["max"], Decimal("200"))

    def test_variation_pct(self):
        res = compute_selection_stats([110, 220], [100, 200])
        self.assertEqual(res["avg_variation_pct"], Decimal("10.0000"))

    def test_variation_skips_zero_base(self):
        res = compute_selection_stats([100, 200], [0, 100])
        self.assertEqual(res["avg_variation_pct"], Decimal("100.0000"))

    def test_skips_invalid_values(self):
        res = compute_selection_stats(["abc", None, "50"])
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["sum"], Decimal("50"))

    def test_empty(self):
        res = compute_selection_stats([])
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["sum"], Decimal("0"))
        self.assertIsNone(res["avg"])
        self.assertIsNone(res["min"])
        self.assertIsNone(res["max"])
        self.assertIsNone(res["avg_variation_pct"])


class TestPlanClipboardPasteHardening(unittest.TestCase):
    def test_blank_lines_crlf_and_dollars(self):
        targets = [_target(0, "A", 100), _target(1, "B", 200)]
        plan = plan_clipboard_paste("$1,250.00\r\n\r\n$99.50\n", targets)
        self.assertEqual(len(plan["matched"]), 2)
        self.assertEqual(plan["matched"][0]["new_price"], Decimal("1250.00"))
        self.assertEqual(plan["matched"][1]["new_price"], Decimal("99.50"))

    def test_trailing_currency(self):
        targets = [_target(0, "A", 100), _target(1, "B", 200)]
        plan = plan_clipboard_paste("150 MXN\n120 MXN", targets)
        self.assertEqual([m["new_price"] for m in plan["matched"]], [Decimal("150"), Decimal("120")])

    def test_excel_four_column_paste(self):
        targets = [_target(0, "Tacos al Pastor", 110), _target(1, "Enchiladas Verdes", 125)]
        raw = (
            "Platillo\tActual\tPuebla\tTeziutlán\r\n"
            "TACOS AL PASTOR\t$120\t130\t140\r\n"
            "enchiladas verdes\t130\t140\t150"
        )
        plan = plan_clipboard_paste(raw, targets)
        self.assertEqual(plan["mode"], "multi_column")
        self.assertEqual(len(plan["matched"]), 2)
        self.assertTrue(any("columna de precio = 2" in w for w in plan["warnings"]))
        self.assertEqual(plan["matched"][0]["new_price"], Decimal("120"))
        self.assertEqual(plan["matched"][1]["new_price"], Decimal("130"))

    def test_lf_only_and_blank_separators(self):
        targets = [_target(0, "A", 10), _target(1, "B", 20)]
        plan = plan_clipboard_paste("160\n\n\n170\n", targets)
        self.assertEqual([m["new_price"] for m in plan["matched"]], [Decimal("160"), Decimal("170")])


if __name__ == "__main__":
    unittest.main()
