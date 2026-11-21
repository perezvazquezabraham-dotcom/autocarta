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

from autocarta.spreadsheet import evaluate_formula, plan_clipboard_paste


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


if __name__ == "__main__":
    unittest.main()
