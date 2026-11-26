from pathlib import Path
import json
import re
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
STYLES_CSS = ROOT / "autocarta" / "webview_app" / "styles.css"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.fixture(scope="module")
def app_js():
    return APP_JS.read_text(encoding="utf-8")


def function_source(js, name):
    match = re.search(
        rf"^  (?:async )?function {re.escape(name)}\([^\n]*\) \{{[\s\S]*?^  \}}$",
        js,
        re.MULTILINE,
    )
    assert match, f"No se encontró la función {name}"
    return match.group(0)


def run_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node no está disponible")
    result = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        creationflags=NO_WINDOW,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_app_js_syntax():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node no está disponible")
    result = subprocess.run(
        [node, "--check", str(APP_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        creationflags=NO_WINDOW,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_variant_template_filtering_never_leaks_other_variants(app_js):
    script = """
const assert = require("node:assert/strict");
    """ + function_source(app_js, "templatesForCategory") + "\n" + function_source(app_js, "pickTemplatesForContext") + """
const state = {
  activeBrand: { id: 1 },
  activeCategory: { id: 1, code: "UG" },
  activeMenu: "comidas",
  templates: [
    { id: 10, brand_id: 1, variant_id: null, menu_type: "comidas", compiled: true },
    { id: 11, brand_id: 1, variant_id: 1, menu_type: "comidas", compiled: true },
    { id: 12, brand_id: 1, variant_id: 1, menu_type: "desayunos", compiled: true },
    { id: 13, brand_id: 1, variant_id: 1, menu_type: "cenas", compiled: false },
    { id: 14, brand_id: 1, variant_id: undefined, menu_type: "desayunos", compiled: true },
    { id: 21, brand_id: 1, variant_id: 2, menu_type: "comidas", compiled: true },
    { id: 31, brand_id: 1, variant_id: 3, menu_type: "comidas", compiled: true },
    { id: 41, brand_id: 1, variant_id: 4, menu_type: "comidas", compiled: true },
    { id: 42, brand_id: 1, variant_id: 4, menu_type: "bebidas", compiled: true },
    { id: 99, brand_id: 2, variant_id: 1, menu_type: "comidas", compiled: true },
  ],
};
const ids = (menu, cat) => pickTemplatesForContext(menu, cat).map((tpl) => tpl.id);
const ugComidas = ids("comidas", state.activeCategory);
const ugBebidas = ids("bebidas", state.activeCategory);
const zacBebidas = ids("bebidas", { id: 4, code: "Zac" });
const ugCenas = ids("cenas", state.activeCategory);
assert.deepEqual(ugComidas, [10, 11]);
assert.deepEqual(ugBebidas, []);
assert.deepEqual(zacBebidas, [42]);
assert.deepEqual(ugCenas, [13]);
console.log(JSON.stringify({ ugComidas, ugBebidas, zacBebidas, ugCenas }));
"""
    result = run_node(script)
    assert result == {
        "ugComidas": [10, 11],
        "ugBebidas": [],
        "zacBebidas": [42],
        "ugCenas": [13],
    }


def test_link_overlay_bounds_use_only_valid_boxes(app_js):
    script = """
const assert = require("node:assert/strict");
""" + function_source(app_js, "isValidLinkBox") + "\n" + function_source(app_js, "getLinkBoxBounds") + """
const dish = { x: 0.2, y: 0.3, w: 0.4, h: 0.05 };
const price = { x: 0.65, y: 0.28, w: 0.15, h: 0.06 };
const both = getLinkBoxBounds(dish, price);
const dishOnly = getLinkBoxBounds(dish, {});
const priceOnly = getLinkBoxBounds({ x: NaN, y: 0.1, w: 0.4, h: 0.05 }, price);
const invalid = getLinkBoxBounds({}, { x: "0.6", y: 0.2, w: 0.15, h: 0.03 });
const tiny = getLinkBoxBounds({ x: 0.1, y: 0.2, w: 0.3, h: 0.005 }, {});
const close = (actual, expected) => assert.ok(Math.abs(actual - expected) < 1e-12, `${actual} != ${expected}`);
close(both.minX, 0.2);
close(both.maxX, 0.8);
close(both.topY, 0.28);
close(both.bottomY, 0.35);
close(both.height, 0.07);
close(dishOnly.minX, 0.2);
close(dishOnly.maxX, 0.6);
close(dishOnly.topY, 0.3);
close(dishOnly.bottomY, 0.35);
close(dishOnly.height, 0.05);
close(priceOnly.minX, 0.65);
close(priceOnly.maxX, 0.8);
close(priceOnly.height, 0.06);
assert.equal(invalid, null);
assert.ok(Math.abs(tiny.height - 0.014) < 1e-12);
console.log(JSON.stringify({ both, dishOnly, tinyHeight: tiny.height, invalid }));
"""
    result = run_node(script)
    assert result["dishOnly"]["minX"] == pytest.approx(0.2)
    assert result["dishOnly"]["maxX"] == pytest.approx(0.6)
    assert result["dishOnly"]["height"] == pytest.approx(0.05)
    assert result["tinyHeight"] == pytest.approx(0.014)
    assert result["invalid"] is None

    render_overlay = function_source(app_js, "renderLinksOverlay")
    assert "getLinkBoxBounds(dBox, pBox)" in render_overlay
    assert "Math.max(8" not in render_overlay
    for fallback in ("?? 0.1", "?? 0.6", "?? 0.4", "?? 0.15", "?? 0.022", "?? 0.018"):
        assert fallback not in render_overlay


def test_sheet_page_label_and_category_fallback(app_js):
    script = """
const assert = require("node:assert/strict");
""" + function_source(app_js, "formatSheetPageBtn") + "\n" + function_source(app_js, "sheetJumpMetaForRow") + """
const state = {
  activeCategory: { code: "UG" },
  categories: [{ code: "UG" }, { code: "Zac" }],
  activeMenu: "comidas",
};
assert.equal(formatSheetPageBtn("Pag 7"), "Pag 7");
assert.equal(formatSheetPageBtn("Pag  7"), "Pag 7");
assert.equal(formatSheetPageBtn("Página 1"), "Pag 1");
assert.equal(formatSheetPageBtn("Portada"), "Portada");
const row = {
  metaByCat: {
    UG: { page_name: null, menu_type: "comidas" },
    Zac: { page_name: "Pag  7", page_slug: "pag7", template_id: 42, slot_id: 9, menu_type: "comidas" },
  },
};
const fallback = sheetJumpMetaForRow(row);
assert.equal(fallback.catCode, "Zac");
assert.equal(formatSheetPageBtn(fallback.page_name), "Pag 7");
row.metaByCat.UG = { page_name: "Página 1", page_slug: "pag1", template_id: 11, slot_id: 3, menu_type: "comidas" };
const active = sheetJumpMetaForRow(row);
assert.equal(active.catCode, "UG");
assert.equal(active.slot_id, 3);
console.log(JSON.stringify({ labels: ["Pag 7", "Pag 7", "Pag 1", "Portada"], fallback: fallback.catCode, active: active.catCode }));
"""
    assert run_node(script) == {
        "labels": ["Pag 7", "Pag 7", "Pag 1", "Portada"],
        "fallback": "Zac",
        "active": "UG",
    }


def test_sheet_jump_button_precedes_dish_name_and_is_wired(app_js):
    match = re.search(
        r'<td class="col-dish-sheet">\s*<div class="dish-flex-row">([\s\S]*?)</div>\s*</td>',
        app_js,
    )
    assert match
    dish_cell = match.group(1)
    assert dish_cell.lstrip().startswith("${pageJumpBtn}")
    assert dish_cell.index("${pageJumpBtn}") < dish_cell.index('class="dish-name"')
    assert 'class="sheet-page-jump-btn"' in app_js
    assert "jumpFromSheetToDish(row, targetMeta)" in app_js
    assert "page-tag-mini" not in app_js
    assert "Sin vínculo" in dish_cell

    css = STYLES_CSS.read_text(encoding="utf-8")
    assert ".sheet-page-jump-btn {" in css
    assert "flex-shrink: 0;" in css
    assert "cursor: pointer;" in css


def test_context_switching_and_preview_rows_are_template_scoped(app_js):
    select_category = function_source(app_js, "selectCategory")
    assert "previousPageNum" in select_category
    assert "pickTemplatesForContext(state.activeMenu, cat)" in select_category
    assert "preservePageNum: previousPageNum" in select_category

    load_pages = function_source(app_js, "loadTemplatePages")
    assert "state.activeTemplate = null;" in load_pages
    assert "state.pages = [];" in load_pages
    assert "combined.find((p) => p.page_num === Number(pageNum))" in load_pages

    load_sheet = function_source(app_js, "loadMultiCategorySheet")
    assert "metaByCat: {}" in load_sheet
    for field in ("template_id", "page_name", "page_slug", "slot_id", "menu_type"):
        assert f"{field}: r.{field}" in load_sheet

    preview = function_source(app_js, "renderPreviewTable")
    assert "r.template_id === state.activeTemplate.id" in preview
    assert "if (!state.activePage)" in preview
    assert "emptyMenuMessage()" in preview

    jump = function_source(app_js, "jumpFromSheetToDish")
    assert 'await switchView("preview")' in jump
    assert "state.selectedProductId = row.product_id;" in jump
    assert "state.selectedSlotId =" in jump
    assert 'scrollIntoView({ behavior: "smooth", block: "center" })' in jump
    assert "renderLinksOverlay();" in jump


def test_render_preview_table_sorts_rows_without_const_reassignment(app_js):
    """Regresión v1.8.3: renderPreviewTable no debe lanzar TypeError al ordenar pageRows."""
    script = (
        """
const assert = require("node:assert/strict");
const makeEl = () => ({
  innerHTML: "",
  textContent: "",
  className: "",
  hidden: false,
  dataset: {},
  children: [],
  appendChild(child) { this.children.push(child); return child; },
  addEventListener() {},
  querySelector() { return null; },
  querySelectorAll() { return []; },
});
const elements = {
  previewTableBody: makeEl(),
  previewPriceColHeader: makeEl(),
  activePageHeading: makeEl(),
  editorStats: makeEl(),
};
const $ = (id) => elements[id] || makeEl();
const document = { createElement: () => makeEl() };
const state = {
  activeBrand: { id: 1, code: "MIVIEJOP" },
  activeCategory: { id: 1, code: "U.G", name: "U.G" },
  activeMenu: "desayunos",
  activeTemplate: { id: 28 },
  activePage: { name: "Pag 1", slug: "pag1" },
  excludedGlobalIds: new Set(),
  spellFlags: {},
  selectedProductId: null,
  previewRows: [
    { product_id: 2, product_price_id: 20, template_id: 28, page_name: "Pag 1", section: "Desayunos", display_name: "Chilaquiles", active_price: 120, base_price: 120, visual_order: 2, row_index: 2 },
    { product_id: 1, product_price_id: 10, template_id: 28, page_name: "Pag 1", section: "Desayunos", display_name: "Huevos al gusto", active_price: 95, base_price: 90, visual_order: 1, row_index: 1 },
  ],
};
let lastPreviewCtxSig = "";
const prefersReducedMotion = () => true;
const emptyMenuMessage = () => "Sin carta";
const escapeHtml = (s) => String(s ?? "");
const parseNumeric = (v) => Number(v);
const formatMoney = (v) => "$" + v;
const highlightTypoWords = (name) => name;
const portionEditTriggerHtml = () => "";
const priceLabelText = () => "";
const overflowBadgeHtml = () => "";
const bindSelectionRowHover = () => {};
const applySelectionRow = () => {};
const selectProductRow = () => {};
"""
        + function_source(app_js, "normalizedPageName")
        + "\n"
        + function_source(app_js, "renderPreviewTable")
        + """
renderPreviewTable();
assert.equal(elements.activePageHeading.textContent, "Desayunos");
assert.equal(elements.previewTableBody.children.length, 2);
assert.equal(elements.previewTableBody.children[0].dataset.pid, "1");
assert.equal(elements.previewTableBody.children[1].dataset.pid, "2");
console.log(JSON.stringify({
  heading: elements.activePageHeading.textContent,
  pids: elements.previewTableBody.children.map((c) => c.dataset.pid),
}));
"""
    )
    assert run_node(script) == {"heading": "Desayunos", "pids": ["1", "2"]}
    assert "function startInitialBootstrap()" in app_js
    assert 'window.addEventListener("unhandledrejection"' in app_js


def test_sheet_rows_sort_by_real_page_and_visual_order_in_node(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "pageNumberFromName",
    "sheetJumpMetaForRow",
    "compareSheetRows",
    "loadMultiCategorySheet",
)) + """
const row = (product_id, display_name, price_label, page_name, page_number, visual_order) => ({
  product_id,
  product_price_id: product_id * 10,
  display_name,
  price_label,
  portion: null,
  section: "$49 $56 $49 $49 IND $149",
  page_name,
  page_number,
  visual_order,
  template_id: 1,
  page_slug: page_name ? `pag${page_number}` : null,
  slot_id: product_id,
  menu_type: "comidas",
  base_price: 49,
  active_price: 49,
});
const rowsByCat = {
  UG: [
    row(10, "Zeta", "$49", "Pag 10", 10, 1),
    row(11, "Beta", "$56", "Pag 2", null, 2),
    row(12, "Alfa", "$49", "Página 2", null, 1),
    row(13, "Sin vínculo", "$149", null, null, null),
    row(14, "Pag 1 B", "IND $49", "Pag 1", 1, 2),
    row(15, "Pag 1 A", "$49", "Página 1", null, 1),
    row(16, "Pag 6 A", "$49", "Pag 6", null, 1),
    row(17, "Pag 6 B", "$49", "Pag 6", null, 2),
    row(18, "Mismo", "$56", "Pag 4", 4, 1),
    row(19, "Mismo", "$49", "Pag 4", 4, 1),
  ],
  Zac: [
    row(20, "Solo Zac", "$49", "Pag 3", 3, 1),
    row(11, "Beta en Zac", "$56", "Pag 8", 8, 1),
  ],
};
const state = {
  activeBrand: { code: "UG" },
  activeCategory: { code: "UG", name: "U.G" },
  activeMenu: "comidas",
  categories: [{ code: "UG", name: "U.G" }, { code: "Zac", name: "Zac" }],
  sheetRows: [],
};
const api = async (_method, _brand, category) => ({ ok: true, rows: rowsByCat[category] });
const $ = () => ({ value: "" });
let renderCount = 0;
const renderSheetGrid = () => { renderCount += 1; };
(async () => {
  await loadMultiCategorySheet();
  const order = state.sheetRows.map((item) => item.product_id);
  assert.deepEqual(order, [15, 14, 12, 11, 20, 19, 18, 16, 17, 10, 13]);
  const beta = state.sheetRows.find((item) => item.product_id === 11);
  assert.equal(beta.metaByCat.UG.page_number, 2);
  assert.equal(beta.metaByCat.UG.visual_order, 2);
  assert.equal(beta.metaByCat.Zac.page_number, 8);
  assert.equal(state.sheetRows.find((item) => item.product_id === 12).metaByCat.UG.page_number, 2);
  assert.equal(renderCount, 1);
  console.log(JSON.stringify({ order, betaPages: [beta.metaByCat.UG.page_number, beta.metaByCat.Zac.page_number] }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {
        "order": [15, 14, 12, 11, 20, 19, 18, 16, 17, 10, 13],
        "betaPages": [2, 8],
    }


def test_sheet_grid_groups_by_real_page_and_keeps_row_indices_in_node(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "formatSheetPageBtn",
    "sheetJumpMetaForRow",
    "renderSheetGrid",
)) + """
class El {
  constructor(tag = "div") {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.dataset = {};
    this.className = "";
    this.style = { setProperty() {} };
    this.classList = { add() {}, remove() {}, toggle() {} };
    this._innerHTML = "";
  }
  set innerHTML(value) {
    this._innerHTML = String(value);
    this.children = [];
    if (this.tagName === "TR") {
      const rowMatch = this._innerHTML.match(/data-r="(\\d+)"/);
      if (rowMatch) this.dataset.r = rowMatch[1];
    }
  }
  get innerHTML() { return this._innerHTML; }
  appendChild(child) { this.children.push(child); return child; }
  addEventListener() {}
  querySelector() { return null; }
  querySelectorAll() { return []; }
}
const elements = {
  sheetGridWrap: new El(),
  sheetTableHead: new El(),
  sheetTableBody: new El(),
  sheetTable: new El(),
};
const $ = (id) => elements[id];
const document = { createElement: (tag) => new El(tag) };
const makeRow = (product_id, display_name, page_name, page_number, visual_order, price_label) => ({
  product_id,
  price_label,
  display_name,
  portion: null,
  section: price_label,
  base_price: 49,
  metaByCat: {
    UG: { page_name, page_number, visual_order, template_id: 1, page_slug: null, slot_id: product_id, menu_type: "comidas" },
  },
  pricesByCat: {
    UG: { product_price_id: product_id * 10, active_price: 49, base_price: 49, page_name },
    Zac: { product_price_id: product_id * 20, active_price: 56, base_price: 56, page_name },
  },
});
const state = {
  activeCategory: { code: "UG" },
  categories: [{ code: "UG", name: "U.G" }, { code: "Zac", name: "Zac" }],
  activeMenu: "comidas",
  sheetZoom: 1,
  sheetColWidths: {},
  sheetRowHeights: {},
  spellFlags: {},
  overflowFlags: {},
  selStart: null,
  sheetRows: [
    makeRow(1, "A", "Página 1", 1, 1, "$49"),
    makeRow(2, "B", "Pag 1", 1, 2, "$56"),
    makeRow(3, "C", "Pag 2", 2, 1, "$49"),
    makeRow(4, "D", "Pag 6", 6, 1, "$49"),
    makeRow(5, "E", "Pag 6", 6, 2, "$49"),
    makeRow(6, "F", "Pag 10", 10, 1, "IND $149"),
    makeRow(7, "G", null, null, null, "$49"),
  ],
};
const rowMatchesSheetFilter = () => true;
const colLetter = (index) => String.fromCharCode(65 + index);
const escapeHtml = (value) => String(value ?? "");
const wireColumnResizeHandles = () => {};
const bindColumnHeaderActions = () => {};
const sheetPrimaryCatCode = () => "UG";
const formatMoney = (value) => `$${value}`;
const parseNumeric = Number;
const highlightTypoWords = (name) => name;
const portionBadgeHtml = () => "";
const priceLabelText = () => "";
const overflowBadgeHtml = () => "";
const variationPillHtml = () => "";
const computeRowVariationPct = () => null;
const onSheetCellMouseDown = () => {};
const onSheetCellMouseEnter = () => {};
const startInlineSheetEdit = () => {};
const requestDeleteProduct = () => {};
const startRowResize = () => {};
const saveSheetLayout = () => {};
const toast = () => {};
renderSheetGrid();
const children = elements.sheetTableBody.children;
const sections = children.filter((child) => child.className === "sheet-section-row")
  .map((child) => child.innerHTML.replace(/<[^>]+>/g, ""));
const dataRows = children.filter((child) => child.dataset.r !== undefined);
const indices = dataRows.map((child) => Number(child.dataset.r));
const rowNumbers = dataRows.map((child) => Number(child.innerHTML.match(/row-num-text">(\\d+)/)[1]));
assert.deepEqual(sections, ["Pag 1", "Pag 2", "Pag 6", "Pag 10", "Sin vínculo"]);
assert.deepEqual(indices, [0, 1, 2, 3, 4, 5, 6]);
assert.deepEqual(rowNumbers, [1, 2, 3, 4, 5, 6, 7]);
for (const dataRow of dataRows) {
  assert.equal((dataRow.innerHTML.match(/data-r="\\d+"/g) || []).length, 3);
}
console.log(JSON.stringify({ sections, indices, rowNumbers }));
"""
    assert run_node(script) == {
        "sections": ["Pag 1", "Pag 2", "Pag 6", "Pag 10", "Sin vínculo"],
        "indices": [0, 1, 2, 3, 4, 5, 6],
        "rowNumbers": [1, 2, 3, 4, 5, 6, 7],
    }


def test_globals_modal_summary_hides_file_paths_in_node(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "globalPageLabels",
    "formatGlobalPagesSummary",
    "renderGlobalsModal",
)) + """
class El {
  constructor() {
    this.children = [];
    this.className = "";
    this._innerHTML = "";
    this._toggle = { addEventListener() {} };
  }
  set innerHTML(value) { this._innerHTML = String(value); this.children = []; }
  get innerHTML() { return this._innerHTML; }
  appendChild(child) { this.children.push(child); return child; }
  querySelector(selector) { return selector === ".global-link-toggle" ? this._toggle : null; }
}
const list = new El();
const $ = (id) => id === "globalsList" ? list : null;
const document = { createElement: () => new El() };
const state = {
  activeBrand: { code: "UG" },
  activeCategory: { code: "UG", name: "U.G" },
  activeMenu: "comidas",
  roundingRule: "none",
  globals: [
    {
      display_name: "Salsa",
      page_labels: ["Pag 3", "Pag 4", "Pag 5", "Pag 6", "Pag 7", "Pag 8", "Pag 9", "Pag 10"],
      page_count: 8,
      active_price: 49,
      linked: false,
      editable: true,
    },
    {
      display_name: "Crema",
      pages: [
        "C:/maestros/UG_Pag_2.tif",
        "C:/maestros/UG_Pag_5.psb",
        "C:/maestros/UG_Pag_8.tif",
        "C:/maestros/UG_Pag_2.tif",
      ],
      page_count: 3,
      active_price: 56,
      linked: false,
      editable: true,
    },
    {
      display_name: "Extra",
      pages: ["Pag 1", "Pag 9"],
      page_count: 2,
      active_price: 49,
      linked: false,
      editable: false,
      warning: "Archivo enlazado externo no encontrado: C:/maestros/muy_largo.psb",
    },
  ],
};
const escapeHtml = (value) => String(value ?? "");
const formatMoney = (value) => `$${value}`;
const parseNumeric = Number;
const api = async () => ({ ok: true });
const toast = () => {};
const refreshActiveContext = async () => {};
renderGlobalsModal();
const html = list.children.map((item) => item.innerHTML);
const summaries = html.map((item) => item.match(/global-item-meta">([^<]+)/)[1]);
assert.deepEqual(summaries, [
  "Aparece en 8 páginas de U.G (Pag 3–Pag 10)",
  "Aparece en 3 páginas de U.G (Pag 2, Pag 5, Pag 8)",
  "Aparece en 2 páginas de U.G (Pag 1, Pag 9)",
]);
const hasFileNames = (item) => /\\.tif|\\.psb/i.test(item) || item.includes("C:/");
assert.ok(html.every((item) => !hasFileNames(item)));
assert.ok(html.every((item) => item.includes("Enlazar")));
console.log(JSON.stringify({ summaries, hasFileNames: html.some(hasFileNames) }));
"""
    assert run_node(script) == {
        "summaries": [
            "Aparece en 8 páginas de U.G (Pag 3–Pag 10)",
            "Aparece en 3 páginas de U.G (Pag 2, Pag 5, Pag 8)",
            "Aparece en 2 páginas de U.G (Pag 1, Pag 9)",
        ],
        "hasFileNames": False,
    }

    index_html = APP_JS.with_name("index.html").read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert 'id="globalsModal" class="modal-backdrop"' in index_html
    assert 'class="modal-card modal-compact"' in index_html
    assert "Precios repetidos en varias páginas" in index_html
    assert index_html.count('data-close-modal="globalsModal"') == 2
    assert "globalsDrawer" not in index_html
    assert "globalsDrawer" not in app_js
    assert 'openModal("globalsModal")' in app_js
    assert "set_global_complement_linked" in app_js
    assert "#globalsModal .global-item" in css
    assert "backdrop-filter" not in css[css.index(".modal-backdrop {"):css.index(".modal-card {")]


def test_page_specs_label_uses_master_dpi_in_node(app_js):
    script = """
const assert = require("node:assert/strict");
""" + function_source(app_js, "updatePageSpecsLabel") + """
const label = { textContent: "", title: "" };
const $ = (id) => id === "pageSpecsLabel" ? label : null;
updatePageSpecsLabel({
  width: 2910,
  height: 4200,
  dpi: 109.4,
  source_dpi: 300,
  source_width: 2658,
  source_height: 3839,
  color_mode: "CMYK",
});
assert.equal(label.textContent, "22.5 × 32.5 cm · 300 DPI · CMYK");
assert.equal(label.title, "Archivo maestro a 300 DPI (vista previa ligera a 109 DPI)");
const master = { text: label.textContent, title: label.title };
updatePageSpecsLabel({ width: 1181, height: 1684, dpi: 150, color_mode: "RGB" });
assert.equal(label.textContent, "20.0 × 28.5 cm · 150 DPI · RGB");
assert.equal(label.title, "");
updatePageSpecsLabel({ width: 1181, height: 1684, dpi: 150 });
assert.equal(label.textContent, "20.0 × 28.5 cm · 150 DPI · CMYK");
console.log(JSON.stringify({ master, fallback: label.textContent }));
"""
    result = run_node(script)
    assert result["master"] == {
        "text": "22.5 × 32.5 cm · 300 DPI · CMYK",
        "title": "Archivo maestro a 300 DPI (vista previa ligera a 109 DPI)",
    }
    assert result["fallback"] == "20.0 × 28.5 cm · 150 DPI · CMYK"
    assert "updatePageSpecsLabel(state.activePage)" in function_source(app_js, "loadTemplatePages")
    assert "Math.round(state.activePage.dpi)} DPI · CMYK" not in app_js
