"""Pruebas de UI para pegar/importar con redondeo, columnas de Excel y Tab.

Los chequeos leen app.js porque no hay runner de JS en la suite; el caso de
`fillMiniGridFromText` y `normalizeXlsxPriceOptions` sí ejecuta el código real
con Node.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
INDEX_HTML = APP_JS.with_name("index.html")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _function_body(source: str, name: str) -> str:
    match = re.search(r"(?:async\s+)?function\s+%s\s*\(" % re.escape(name), source)
    assert match, "no existe la función %s" % name
    start = match.start()
    depth = 0
    seen = False
    for pos in range(source.find("{", start), len(source)):
        char = source[pos]
        if char == "{":
            depth += 1
            seen = True
        elif char == "}":
            depth -= 1
            if seen and depth == 0:
                return source[start:pos + 1]
    raise AssertionError("función %s sin cierre" % name)


def _run_node(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node no está disponible")
    result = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        creationflags=NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr
    line = [item for item in result.stdout.strip().splitlines() if item.strip()][-1]
    return json.loads(line)


# --------------------------------------------------------------------------- #
# 1) Nombre visible del redondeo
# --------------------------------------------------------------------------- #
def test_rounding_is_plain_spanish_with_clear_tooltip():
    html = INDEX_HTML.read_text(encoding="utf-8")
    js = APP_JS.read_text(encoding="utf-8")

    assert "Redondeo MVC" not in html
    assert "Redondeo MVC" not in js

    button = re.search(r'<button[^>]*id="btnRounding"[^>]*>.*?</button>', html)
    assert button, "no existe el botón #btnRounding"
    button_text = button.group(0)
    assert ">Redondeo</button>" in button_text
    for hint in ("124.32", "88.60", "199.50"):
        assert hint in button_text
    assert "Redondeo (peso entero, tope en 9)" in html
    assert "Redondeo aplicado a" in js
    assert "Redondeo activado" in js
    assert "Redondeo desactivado" in js


# --------------------------------------------------------------------------- #
# 2) El redondeo activo viaja al pegar y al importar
# --------------------------------------------------------------------------- #
def test_paste_handlers_forward_rounding_rule():
    js = APP_JS.read_text(encoding="utf-8")
    for name in ("pasteGridIntoSheet", "applyPriceSource", "applyQuickPrices"):
        body = _function_body(js, name)
        assert 'api("apply_paste", matches, state.roundingRule)' in body, name

    import_body = _function_body(js, "importXlsxBook")
    assert "sheetNameCol" in import_body
    assert "state.roundingRule" in import_body
    assert "fallbackName" not in import_body


def test_xlsx_import_keeps_name_col_and_reports_unmatched():
    js = APP_JS.read_text(encoding="utf-8")
    inspection = _function_body(js, "normalizeXlsxInspection")
    assert "name_col: nameCol" in inspection
    assert "nameCol," in inspection

    result = _function_body(js, "xlsxImportResultHtml")
    assert "sin coincidencia" in result
    assert "unmatchedCount" in result


# --------------------------------------------------------------------------- #
# 3) Pegado de 4+ columnas: elige Platillo y Precio final
# --------------------------------------------------------------------------- #
def test_fill_mini_grid_picks_name_and_final_price_from_wide_paste():
    js = APP_JS.read_text(encoding="utf-8")
    body = _function_body(js, "fillMiniGridFromText")
    script = """
const assert = require("node:assert/strict");
""" + body + """
const state = { miniGridRows: [], pendingPriceSource: null };
const ensureMiniGridRows = () => {};
const renderMiniGrid = () => {};
const syncPasteTextarea = () => "";
fillMiniGridFromText([
  ["Cantidad", "Platillo", "Precio actual", "Precio final"].join("\\t"),
  ["1", "Chilaquiles", "124.32", "129"].join("\\t"),
  ["2", "Huevos rancheros", "89.60", "95"].join("\\t"),
].join("\\n"));
const rows = state.miniGridRows.filter((row) => row.name || row.price);
assert.deepEqual(rows, [
  { name: "Chilaquiles", price: "129" },
  { name: "Huevos rancheros", price: "95" },
]);
assert.equal(state.pendingPriceSource, "paste");
console.log(JSON.stringify({ rows: rows.length }));
"""
    assert _run_node(script) == {"rows": 2}


def test_fill_mini_grid_without_header_takes_last_numeric_column():
    js = APP_JS.read_text(encoding="utf-8")
    body = _function_body(js, "fillMiniGridFromText")
    script = """
const assert = require("node:assert/strict");
""" + body + """
const state = { miniGridRows: [], pendingPriceSource: null };
const ensureMiniGridRows = () => {};
const renderMiniGrid = () => {};
const syncPasteTextarea = () => "";
fillMiniGridFromText([
  ["Chilaquiles", "124.32", "129"].join("\\t"),
  ["Sopa", "80", "85"].join("\\t"),
].join("\\n"));
assert.deepEqual(state.miniGridRows,
  [{ name: "Chilaquiles", price: "129" }, { name: "Sopa", price: "85" }]);
console.log(JSON.stringify({ ok: true }));
"""
    assert _run_node(script) == {"ok": True}


# --------------------------------------------------------------------------- #
# 4) Opciones de precio sin perder columnas repetidas
# --------------------------------------------------------------------------- #
def test_normalize_xlsx_price_options_keeps_index_letter_and_disambiguates():
    js = APP_JS.read_text(encoding="utf-8")
    body = _function_body(js, "normalizeXlsxPriceOptions")
    script = """
const assert = require("node:assert/strict");
""" + body + """
const opts = normalizeXlsxPriceOptions([
  { index: 2, letter: "C", label: "Precio actual" },
  { index: 9, letter: "J", label: "Precio actual" },
  { index: 3, name: "Precio final" },
  "Precio promo",
]);
assert.equal(opts.length, 4);
assert.equal(opts[0].value, "C");
assert.equal(opts[0].label, "C · Precio actual");
assert.equal(opts[1].value, "J");
assert.equal(opts[1].label, "J · Precio actual");
assert.equal(opts[2].value, "3");
assert.equal(opts[2].label, "Precio final");
assert.equal(opts[3].value, "Precio promo");
console.log(JSON.stringify({ labels: opts.map((opt) => opt.label) }));
"""
    assert _run_node(script) == {
        "labels": ["C · Precio actual", "J · Precio actual", "Precio final", "Precio promo"]
    }


# --------------------------------------------------------------------------- #
# 5) Tab en la lista de Vista Previa
# --------------------------------------------------------------------------- #
def test_preview_table_tab_moves_between_price_inputs():
    js = APP_JS.read_text(encoding="utf-8")
    body = _function_body(js, "renderPreviewTable")
    assert 'e.key === "Tab"' in body
    assert 'document.querySelectorAll("#previewTableBody .price-input")' in body
    assert "e.shiftKey ? -1 : 1" in body
    assert "e.preventDefault();" in body


# --------------------------------------------------------------------------- #
# 6) Pegar columnas acumulativo (Comidas + Desayunos + Bebidas en varios Ctrl+V)
# --------------------------------------------------------------------------- #
def test_fill_mini_grid_appends_multiple_pastes_in_order():
    js = APP_JS.read_text(encoding="utf-8")
    body = _function_body(js, "fillMiniGridFromText")
    script = """
const assert = require("node:assert/strict");
""" + body + """
const state = { miniGridRows: [{ name: "", price: "" }], pendingPriceSource: null };
const ensureMiniGridRows = () => {
  const last = state.miniGridRows[state.miniGridRows.length - 1];
  if (last && (last.name || last.price)) state.miniGridRows.push({ name: "", price: "" });
};
const renderMiniGrid = () => {};
const syncPasteTextarea = () => "";
const r1 = fillMiniGridFromText("Enchiladas\\t145\\nMole poblano\\t189");
const r2 = fillMiniGridFromText("Platillo\\tPrecio final\\nChilaquiles\\t129\\nHot cakes\\t98");
const r3 = fillMiniGridFromText("Americano\\t45\\nCapuchino\\t81");
const nonEmpty = state.miniGridRows.filter((r) => r.name || r.price);
assert.equal(r1.appended, false);
assert.equal(r2.appended, true);
assert.equal(r3.appended, true);
assert.equal(r3.total, 6);
assert.deepEqual(nonEmpty.map((r) => r.name), [
  "Enchiladas", "Mole poblano", "Chilaquiles", "Hot cakes", "Americano", "Capuchino"
]);
assert.equal(state.miniGridRows[state.miniGridRows.length - 1].name, "");
console.log(JSON.stringify({ total: nonEmpty.length }));
"""
    assert _run_node(script) == {"total": 6}
