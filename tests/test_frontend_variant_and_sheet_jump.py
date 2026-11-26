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
