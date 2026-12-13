from pathlib import Path
import json
import re
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
INDEX_HTML = APP_JS.with_name("index.html")
STYLES_CSS = APP_JS.with_name("styles.css")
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


def test_sheet_proof_meta_uses_exact_column_and_first_visible_link(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "sheetJumpMetaForRow",
    "sheetProofMetaForSelection",
)) + """
const linked = (template_id, page_slug, page_name) => ({ template_id, page_slug, page_name, menu_type: "comidas" });
const state = {
  activeCategory: { code: "U.G" },
  activeMenu: "comidas",
  categories: [{ code: "U.G" }, { code: "Zacatlán" }],
  selStart: null,
  sheetRows: [
    { visible: false, metaByCat: { "U.G": linked(99, "pag99", "Pag 99") } },
    { visible: true, metaByCat: {
      "U.G": linked(11, "pag1", "Página 1"),
      "Zacatlán": linked(42, "pag7", "Pag 7"),
    } },
    { visible: true, metaByCat: {
      "U.G": linked(12, "pag2", "Pag 2"),
      "Zacatlán": { template_id: null, page_slug: null, page_name: "Pag 8" },
    } },
    { visible: true, metaByCat: {
      "Zacatlán": linked(77, "pag10", "Pag 10"),
    } },
  ],
};
const rowMatchesSheetFilter = (row) => row.visible !== false;
state.selStart = { r: 1, c: 1 };
assert.deepEqual(sheetProofMetaForSelection().meta, {
  ...linked(42, "pag7", "Pag 7"), catCode: "Zacatlán", menu: "comidas",
});
state.selStart.c = 0;
assert.equal(sheetProofMetaForSelection().meta.template_id, 11);
assert.equal(sheetProofMetaForSelection().meta.catCode, "U.G");
state.selStart.c = -1;
assert.equal(sheetProofMetaForSelection().meta.template_id, 11);
state.selStart = { r: 2, c: 1 };
assert.equal(sheetProofMetaForSelection().meta, null);
assert.equal(sheetProofMetaForSelection().missingInCat, "Zacatlán");
state.selStart.c = -1;
assert.equal(sheetProofMetaForSelection().meta.template_id, 12);
assert.equal(sheetProofMetaForSelection().meta.catCode, "U.G");
state.selStart = { r: 3, c: 0 };
const missing = sheetProofMetaForSelection();
assert.equal(missing.row, state.sheetRows[3]);
assert.equal(missing.meta, null);
assert.equal(missing.missingInCat, "U.G");
state.selStart.c = 1;
assert.equal(sheetProofMetaForSelection().meta.catCode, "Zacatlán");
assert.equal(sheetProofMetaForSelection().meta.template_id, 77);
state.selStart.c = -1;
assert.equal(sheetProofMetaForSelection().meta.catCode, "Zacatlán");
assert.equal(sheetProofMetaForSelection().meta.template_id, 77);
state.selStart = null;
const fallback = sheetProofMetaForSelection();
assert.equal(fallback.row, state.sheetRows[1]);
assert.equal(fallback.meta.template_id, 11);
console.log(JSON.stringify({ exact: 42, active: 11, missingCat: missing.missingInCat, fallbackCat: "Zacatlán", fallbackRow: 1 }));
"""
    assert run_node(script) == {"exact": 42, "active": 11, "missingCat": "U.G", "fallbackCat": "Zacatlán", "fallbackRow": 1}


def test_closed_or_hidden_sheet_proof_never_renders(app_js):
    script = """
const assert = require("node:assert/strict");
""" + function_source(app_js, "renderSheetProof") + """
let sheetProofSeq = 0;
let sheetProofGuidesSeq = 0;
let sheetProofTimer = null;
let lastSheetProofKey = "";
let sheetPriceRev = 0;
let calls = 0;
const elements = {
  sheetProofImage: { src: "", hidden: true },
  sheetProofLoader: { hidden: true },
  sheetProofEmpty: { hidden: false, textContent: "" },
  sheetProofMeta: { textContent: "" },
  btnSheetProofExpand: { disabled: false },
};
const $ = (id) => elements[id];
const api = () => { calls += 1; return Promise.resolve({ ok: true }); };
const state = { view: "sheet", sheetProofOpen: false, activeIcc: null };
(async () => {
  await renderSheetProof();
  state.sheetProofOpen = true;
  state.view = "preview";
  await renderSheetProof();
  assert.equal(calls, 0);
  console.log(JSON.stringify({ calls }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {"calls": 0}


def test_sheet_proof_discards_stale_response_and_force_refreshes_same_page(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "sheetJumpMetaForRow",
    "sheetProofMetaForSelection",
    "formatSheetPageBtn",
    "sheetProofPagesForCat",
    "sheetProofContextForSelection",
    "updateSheetProofPager",
    "loadSheetProofGuides",
    "renderSheetProof",
)) + """
let sheetProofSeq = 0;
let sheetProofGuidesSeq = 0;
let sheetProofTimer = null;
let lastSheetProofKey = "";
let sheetPriceRev = 0;
const elements = {
  sheetProofImage: { src: "", hidden: true },
  sheetProofLoader: { hidden: true },
  sheetProofEmpty: { hidden: false, textContent: "" },
  sheetProofMeta: { textContent: "" },
  btnSheetProofExpand: { disabled: false },
};
const $ = (id) => elements[id];
const rowMatchesSheetFilter = () => true;
const toast = () => {};
const state = {
  view: "sheet",
  sheetProofOpen: true,
  activeIcc: "Coated FOGRA39",
  activeCategory: { code: "U.G" },
  activeMenu: "comidas",
  categories: [{ code: "U.G" }],
  selStart: { r: 0, c: 0 },
  sheetRows: [
    { metaByCat: { "U.G": { template_id: 11, page_slug: "pag1", page_name: "Pag 1" } } },
    { metaByCat: { "U.G": { template_id: 42, page_slug: "pag7", page_name: "Pag 7" } } },
  ],
};
const pending = [];
const api = (...args) => new Promise((resolve) => pending.push({ args, resolve }));
(async () => {
  const oldRequest = renderSheetProof();
  state.selStart = { r: 1, c: 0 };
  const newRequest = renderSheetProof();
  assert.equal(pending.length, 2);
  assert.deepEqual(pending[0].args, ["render_preview", 11, "U.G", "pag1", false, "Coated FOGRA39", false]);
  assert.deepEqual(pending[1].args, ["render_preview", 42, "U.G", "pag7", false, "Coated FOGRA39", false]);
  pending[1].resolve({ ok: true, image_data_uri: "data:new-page" });
  await newRequest;
  pending[0].resolve({ ok: true, image_data_uri: "data:old-page" });
  await oldRequest;
  assert.equal(elements.sheetProofImage.src, "data:new-page");
  assert.equal(elements.sheetProofImage.hidden, false);
  await renderSheetProof();
  assert.equal(pending.length, 2);
  const forcedRequest = renderSheetProof(true);
  assert.equal(pending.length, 3);
  assert.deepEqual(pending[2].args, pending[1].args);
  pending[2].resolve({ ok: true, data_uri: "data:new-price" });
  await forcedRequest;
  assert.equal(elements.sheetProofImage.src, "data:new-price");
  const editedKey = lastSheetProofKey;
  state.sheetProofShowOriginal = true;
  const originalRequest = renderSheetProof();
  assert.equal(pending.length, 4);
  assert.deepEqual(pending[3].args, ["render_preview", 42, "U.G", "pag7", false, "Coated FOGRA39", true]);
  pending[3].resolve({ ok: true, image_data_uri: "data:original" });
  await originalRequest;
  assert.notEqual(lastSheetProofKey, editedKey);
  await renderSheetProof();
  assert.equal(pending.length, 4);
  state.sheetProofShowOriginal = false;
  const editedRequest = renderSheetProof();
  assert.equal(pending.length, 5);
  assert.deepEqual(pending[4].args, ["render_preview", 42, "U.G", "pag7", false, "Coated FOGRA39", false]);
  pending[4].resolve({ ok: true, image_data_uri: "data:edited-again" });
  await editedRequest;
  assert.equal(lastSheetProofKey, editedKey);
  console.log(JSON.stringify({ calls: pending.length, staleDiscarded: true, forced: true, originalCachedSeparately: true }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {"calls": 5, "staleDiscarded": True, "forced": True, "originalCachedSeparately": True}


def test_sheet_proof_loader_waits_140_ms_without_hiding_previous_image(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "sheetJumpMetaForRow",
    "sheetProofMetaForSelection",
    "formatSheetPageBtn",
    "sheetProofPagesForCat",
    "sheetProofContextForSelection",
    "updateSheetProofPager",
    "loadSheetProofGuides",
    "renderSheetProof",
)) + """
let sheetProofSeq = 0;
let sheetProofGuidesSeq = 0;
let sheetProofTimer = null;
let lastSheetProofKey = "";
let sheetPriceRev = 0;
const timers = [];
global.setTimeout = (fn, delay) => { timers.push({ fn, delay, cleared: false }); return timers.length; };
global.clearTimeout = (id) => { if (timers[id - 1]) timers[id - 1].cleared = true; };
const elements = {
  sheetProofImage: { src: "data:previous", hidden: false },
  sheetProofLoader: { hidden: true },
  sheetProofEmpty: { hidden: true, textContent: "" },
  sheetProofMeta: { textContent: "" },
  btnSheetProofExpand: { disabled: false },
};
const $ = (id) => elements[id];
const rowMatchesSheetFilter = () => true;
const toast = () => {};
const state = {
  view: "sheet", sheetProofOpen: true, activeIcc: null,
  activeCategory: { code: "U.G" }, activeMenu: "comidas", categories: [{ code: "U.G" }],
  selStart: { r: 0, c: 0 },
  sheetRows: [{ metaByCat: { "U.G": { template_id: 11, page_slug: "pag1", page_name: "Pag 1" } } }],
};
let resolveRender;
const api = () => new Promise((resolve) => { resolveRender = resolve; });
(async () => {
  const request = renderSheetProof();
  assert.equal(timers.length, 1);
  assert.equal(timers[0].delay, 140);
  assert.equal(elements.sheetProofLoader.hidden, true);
  assert.equal(elements.sheetProofImage.src, "data:previous");
  assert.equal(elements.sheetProofImage.hidden, false);
  timers[0].fn();
  assert.equal(elements.sheetProofLoader.hidden, false);
  assert.equal(elements.sheetProofImage.hidden, false);
  resolveRender({ ok: true, image_data_uri: "data:fresh" });
  await request;
  assert.equal(elements.sheetProofLoader.hidden, true);
  assert.equal(elements.sheetProofImage.src, "data:fresh");
  console.log(JSON.stringify({ delay: timers[0].delay, previousVisible: true }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {"delay": 140, "previousVisible": True}


def test_sheet_proof_preference_defaults_and_persists(app_js):
    script = """
const assert = require("node:assert/strict");
const SHEET_LAYOUT_KEY = "autocarta.sheet.layout.v2";
const LEGACY_KEY = "autocarta.sheet.layout.v1";
""" + function_source(app_js, "loadSheetLayout") + "\n" + function_source(app_js, "saveSheetLayout") + """
const storage = new Map();
const window = {
  innerWidth: 1360,
  localStorage: {
    getItem: (key) => storage.has(key) ? storage.get(key) : null,
    setItem: (key, value) => storage.set(key, value),
  },
};
const state = { sheetColWidths: {}, sheetRowHeights: {}, sheetZoom: 1, sheetProofOpen: false, sheetProofWidth: 360 };
loadSheetLayout();
assert.equal(state.sheetProofOpen, true);
assert.equal(state.sheetProofWidth, 360);
state.sheetProofOpen = false;
state.sheetProofWidth = 780;
saveSheetLayout();
const saved = JSON.parse(storage.get(SHEET_LAYOUT_KEY));
assert.equal(saved.sheetProofOpen, false);
assert.equal(saved.sheetProofWidth, 780);
// Persiste la decisión manual aunque la ventana sea angosta; ya no se cierra sola.
window.innerWidth = 800;
loadSheetLayout();
assert.equal(state.sheetProofOpen, false);
assert.equal(state.sheetProofWidth, 780);
// v1 -> v2: rescata el false automático del bug y conserva ancho/zoom.
storage.delete(SHEET_LAYOUT_KEY);
storage.set(LEGACY_KEY, JSON.stringify({ sheetProofOpen: false, sheetProofWidth: 640, zoom: 1.1 }));
loadSheetLayout();
assert.equal(state.sheetProofOpen, true);
assert.equal(state.sheetProofWidth, 640);
assert.equal(state.sheetZoom, 1.1);
// v2 con solo ancho: nace abierta y el ancho se limita a 780.
storage.set(SHEET_LAYOUT_KEY, JSON.stringify({ sheetProofWidth: 900 }));
loadSheetLayout();
assert.equal(state.sheetProofOpen, true);
assert.equal(state.sheetProofWidth, 780);
// Sin nada guardado: abierta y ancho base 360.
storage.delete(SHEET_LAYOUT_KEY);
storage.delete(LEGACY_KEY);
state.sheetProofOpen = false;
state.sheetProofWidth = 500;
loadSheetLayout();
assert.equal(state.sheetProofOpen, true);
assert.equal(state.sheetProofWidth, 360);
console.log(JSON.stringify({ openDefault: true, manualFalsePersists: true, legacyRescued: true, widthPersisted: true, widthClamped: true }));
"""
    assert run_node(script) == {"openDefault": True, "manualFalsePersists": True, "legacyRescued": True, "widthPersisted": True, "widthClamped": True}


def test_sheet_proof_markup_styles_and_edit_hooks(app_js):
    index_html = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")
    for element_id in (
        "btnApplyFormula",
        "btnToggleSheetPreview",
        "sheetProofPanel",
        "sheetProofSplitter",
        "sheetProofViewport",
        "sheetProofCanvas",
        "sheetProofZoomRange",
        "sheetProofImage",
        "sheetProofGuidesOverlay",
        "sheetProofEmpty",
        "sheetProofLoader",
        "btnSheetProofExpand",
        "btnSheetProofClose",
        "btnSheetProofZoomOut",
        "btnSheetProofZoomReset",
        "btnSheetProofZoomIn",
        "btnSheetProofPrevPage",
        "btnSheetProofNextPage",
        "sheetProofPageLabel",
        "btnSheetProofOrig",
        "btnSheetProofGuides",
    ):
        assert f'id="{element_id}"' in index_html
    assert 'aria-controls="sheetProofPanel"' in index_html
    assert 'aria-pressed="false"' in index_html
    assert "Abrir completa" in index_html
    assert "Selecciona un platillo vinculado para ver su página en vivo" in index_html
    assert index_html.index('id="sheetGridWrap"') < index_html.index('id="sheetProofSplitter"')
    assert index_html.index('id="sheetProofSplitter"') < index_html.index('id="sheetProofPanel"')
    assert index_html.index('id="sheetProofPanel"') < index_html.index('class="sheet-footer"')
    assert index_html.index('id="formulaInput"') < index_html.index('id="btnApplyFormula"')
    assert index_html.index('id="btnApplyFormula"') < index_html.index('id="formulaPreviewBadge"')
    assert ".sheet-main-split {" in css
    assert "grid-template-columns: minmax(0, 1fr) 1px var(--sheet-proof-width, 360px);" in css
    assert "translate3d(" in css or "translate3d(" in app_js
    assert "will-change: transform;" in css
    assert "@media (max-width: 1199px)" in css
    assert "overflow-x: auto;" in css[css.index(".sheet-grid-wrap {"):css.index(".sheet-proof-panel {")]
    assert "backdrop-filter" not in css[css.index(".sheet-main-split {"):css.index(".sheet-table {")]

    render = function_source(app_js, "renderSheetProof")
    assert 'api("render_preview", meta.template_id, meta.catCode, meta.page_slug, false, icc, !!state.sheetProofShowOriginal)' in render
    assert "!!state.sheetProofShowOriginal, sheetPriceRev]" in render
    assert "}, 140);" in render
    assert "if (!force && key === lastSheetProofKey)" in render
    assert "jumpFromSheetToDish(context.selection.row, context.meta)" in app_js
    assert "scheduleSheetProof(140);" in function_source(app_js, "updateSheetSelectionVisuals")
    assert "scheduleSheetProof(60, true);" in function_source(app_js, "startInlineSheetEdit")
    assert "scheduleSheetProof(180, true);" in function_source(app_js, "pasteGridIntoSheet")
    assert "scheduleSheetProof(180, true);" in function_source(app_js, "runUndo")
    assert "scheduleSheetProof(180, true);" in function_source(app_js, "runRedo")
    assert "scheduleSheetProof(single ? 60 : 180, true);" in app_js
    controls = function_source(app_js, "initSheetProofControls")
    for element_id in (
        "btnSheetProofZoomOut",
        "btnSheetProofZoomReset",
        "btnSheetProofZoomIn",
        "sheetProofZoomRange",
        "btnSheetProofPrevPage",
        "btnSheetProofNextPage",
        "btnSheetProofOrig",
        "btnSheetProofGuides",
    ):
        assert f'$("{element_id}").addEventListener' in controls
    assert 'splitter.addEventListener("pointerdown"' in controls
    assert 'viewport.addEventListener("wheel"' in controls
    assert "!event.altKey && !event.ctrlKey" in controls
    assert 'addEventListener("mousedown"' in controls
    assert "state.sheetProofSpaceHeld" in controls
    assert "initSheetProofControls();" in app_js
    bindings = function_source(app_js, "bindEvents")
    assert '$("btnApplyFormula").addEventListener' in bindings
    assert 'applyFormulaToSelection($("formulaInput").value.trim())' in bindings
    assert 'scheduleSheetProof(0, true);' in bindings
    assert "state.sheetProofPageOverride = null;" in function_source(app_js, "onSheetCellMouseDown")
    assert function_source(app_js, "applyFormulaToSelection").count("scheduleSheetProof(80, true);") == 3


def test_sheet_proof_missing_variant_keeps_category_and_allows_its_pages(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "sheetJumpMetaForRow",
    "sheetProofMetaForSelection",
    "formatSheetPageBtn",
    "sheetProofPagesForCat",
    "sheetProofContextForSelection",
    "updateSheetProofPager",
    "loadSheetProofGuides",
    "renderSheetProof",
)) + """
let sheetProofSeq = 0;
let sheetProofGuidesSeq = 0;
let sheetProofTimer = null;
let lastSheetProofKey = "";
let sheetPriceRev = 0;
const calls = [];
const elements = {
  sheetProofImage: { src: "", hidden: true },
  sheetProofLoader: { hidden: true },
  sheetProofEmpty: { hidden: false, textContent: "" },
  sheetProofMeta: { textContent: "" },
  btnSheetProofExpand: { disabled: false },
  sheetProofPageLabel: { textContent: "" },
  btnSheetProofPrevPage: { disabled: false },
  btnSheetProofNextPage: { disabled: false },
  btnSheetProofOrig: { disabled: false },
  btnSheetProofGuides: { disabled: false },
  sheetProofGuidesOverlay: { hidden: true, innerHTML: "" },
};
const $ = (id) => elements[id];
const api = async (...args) => { calls.push(args); return { ok: true, image_data_uri: "data:page" }; };
const toast = () => {};
const state = {
  view: "sheet", sheetProofOpen: true, activeIcc: null, activeMenu: "comidas",
  activeCategory: { code: "U.G" }, categories: [{ code: "U.G" }, { code: "Zacatlán" }],
  selStart: { r: 1, c: 0 }, sheetProofPageOverride: null, sheetProofShowOriginal: false,
  sheetProofGuides: false,
  sheetRows: [
    { metaByCat: { "U.G": { template_id: 11, page_slug: "pag1", page_name: "Pag 1" } } },
    { metaByCat: { "Zacatlán": { template_id: 42, page_slug: "pag7", page_name: "Pag 7" } } },
  ],
};
(async () => {
  await renderSheetProof();
  assert.equal(elements.sheetProofEmpty.textContent, "Este platillo no está en la carta de U.G");
  assert.equal(elements.sheetProofImage.hidden, true);
  assert.equal(elements.btnSheetProofExpand.disabled, true);
  assert.equal(calls.length, 0);
  assert.equal(elements.btnSheetProofNextPage.disabled, false);
  state.sheetProofPageOverride = { catCode: "U.G", template_id: 11, page_slug: "pag1" };
  await renderSheetProof(true);
  assert.deepEqual(calls[0], ["render_preview", 11, "U.G", "pag1", false, null, false]);
  assert.equal(elements.sheetProofMeta.textContent, "Pag 1 · U.G");
  console.log(JSON.stringify({ missingMessage: true, stayedInUg: true }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {"missingMessage": True, "stayedInUg": True}


def test_sheet_proof_zoom_pan_width_and_numeric_pagination(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "sheetJumpMetaForRow",
    "sheetProofMetaForSelection",
    "sheetProofPagesForCat",
    "sheetProofContextForSelection",
    "updateSheetProofPager",
    "applySheetProofWidth",
    "applySheetProofTransform",
    "setSheetProofZoom",
)) + """
const makeClassList = () => {
  const values = new Set();
  return {
    add: (value) => values.add(value),
    remove: (value) => values.delete(value),
    toggle: (value, force) => force ? values.add(value) : values.delete(value),
    contains: (value) => values.has(value),
  };
};
let saves = 0;
const elements = {
  sheetProofCanvas: { style: {} },
  sheetProofViewport: { classList: makeClassList(), getBoundingClientRect: () => ({ left: 0, top: 0, width: 300, height: 400 }) },
  btnSheetProofZoomReset: { textContent: "" },
  sheetProofZoomRange: { value: "1" },
  sheetProofSplitter: { attributes: {}, setAttribute(name, value) { this.attributes[name] = value; } },
  sheetMainSplit: { style: { properties: {}, setProperty(name, value) { this.properties[name] = value; } } },
  sheetProofPageLabel: { textContent: "" },
  btnSheetProofPrevPage: { disabled: false },
  btnSheetProofNextPage: { disabled: false },
  btnSheetProofOrig: { disabled: false },
  btnSheetProofGuides: { disabled: false },
};
const $ = (id) => elements[id];
const saveSheetLayout = () => { saves += 1; };
const meta = (page_number) => ({ template_id: 11, page_slug: `pag${page_number}`, page_number, page_name: `Pag ${page_number}` });
const state = {
  activeMenu: "comidas", activeCategory: { code: "U.G" },
  categories: [{ code: "U.G" }, { code: "Zacatlán" }],
  selStart: { r: 0, c: 0 }, sheetProofPageOverride: null,
  sheetProofWidth: 360, sheetProofZoom: 1, sheetProofPanX: 0, sheetProofPanY: 0,
  sheetRows: [10, 2, 1].map((page) => ({ metaByCat: { "U.G": meta(page) } })),
};
assert.deepEqual(sheetProofPagesForCat("U.G").map((page) => page.page_number), [1, 2, 10]);
state.sheetProofPageOverride = { catCode: "U.G", template_id: 11, page_slug: "pag2" };
const context = sheetProofContextForSelection();
assert.equal(context.meta.page_slug, "pag2");
assert.equal(context.pageIndex, 1);
updateSheetProofPager(context);
assert.equal(elements.sheetProofPageLabel.textContent, "Pag 2 / 3");
assert.equal(elements.btnSheetProofPrevPage.disabled, false);
assert.equal(elements.btnSheetProofNextPage.disabled, false);
setSheetProofZoom(2, 200, 250);
assert.equal(state.sheetProofZoom, 2);
assert.equal(state.sheetProofPanX, -50);
assert.equal(state.sheetProofPanY, -50);
assert.equal(elements.sheetProofCanvas.style.transform, "translate3d(-50px, -50px, 0) scale(2)");
assert.equal(elements.btnSheetProofZoomReset.textContent, "200%");
assert.equal(elements.sheetProofZoomRange.value, "2");
assert.equal(elements.sheetProofViewport.classList.contains("is-can-pan"), true);
setSheetProofZoom(1);
assert.equal(state.sheetProofPanX, 0);
assert.equal(state.sheetProofPanY, 0);
assert.equal(elements.btnSheetProofZoomReset.textContent, "100%");
applySheetProofWidth(900);
assert.equal(state.sheetProofWidth, 780);
assert.equal(elements.sheetProofSplitter.attributes["aria-valuenow"], "780");
assert.equal(elements.sheetMainSplit.style.properties["--sheet-proof-width"], "780px");
assert.equal(saves, 1);
applySheetProofWidth(100, false);
assert.equal(state.sheetProofWidth, 300);
assert.equal(saves, 1);
console.log(JSON.stringify({ numericPages: true, zoomPan: true, widthClamped: true, widthPersisted: true }));
"""
    assert run_node(script) == {"numericPages": True, "zoomPan": True, "widthClamped": True, "widthPersisted": True}


def test_apply_formula_forces_sheet_proof_in_every_success_path(app_js):
    script = """
const assert = require("node:assert/strict");
""" + function_source(app_js, "applyFormulaToSelection") + """
let mode = "refs";
const scheduled = [];
const methods = [];
const cell = { product_price_id: 7, r: 0, entry: { active_price: 10 } };
const state = { selectedCells: [cell], roundingRule: "psychological_mvc" };
const bridgeApi = () => mode === "bulk" ? { bulk_edit_cells() {} } : null;
const sheetFormulaHasRefs = () => mode === "refs";
const evaluateSheetFormula = () => 22;
const api = async (method) => {
  methods.push(method);
  if (mode === "fail") return { ok: false, error: "fallo" };
  return { ok: true, new_price: 22, items: [], applied: 1 };
};
const applyBulkItemsTo = () => {};
const $ = () => ({ hidden: false });
const renderSheetGrid = () => {};
const updateSheetSelectionVisuals = () => {};
const loadOverflowFlags = () => {};
const toast = () => {};
const scheduleSheetProof = (...args) => scheduled.push(args);
(async () => {
  for (const nextMode of ["refs", "bulk", "fallback"]) {
    mode = nextMode;
    scheduled.length = 0;
    methods.length = 0;
    assert.equal(await applyFormulaToSelection(mode === "refs" ? "=B1*2" : "+10%"), true);
    assert.deepEqual(scheduled, [[80, true]]);
    assert.equal(methods[0], mode === "bulk" ? "bulk_edit_cells" : "edit_cell");
  }
  mode = "fail";
  scheduled.length = 0;
  assert.equal(await applyFormulaToSelection("+5"), false);
  assert.deepEqual(scheduled, []);
  console.log(JSON.stringify({ successPaths: 3, failureDoesNotRefresh: true }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {"successPaths": 3, "failureDoesNotRefresh": True}


def test_sheet_proof_guides_use_active_template_and_page(app_js):
    script = """
const assert = require("node:assert/strict");
""" + function_source(app_js, "loadSheetProofGuides") + """
let sheetProofGuidesSeq = 0;
const calls = [];
const children = [];
const overlay = { hidden: true, innerHTML: "", appendChild(child) { children.push(child); } };
const $ = () => overlay;
const document = { createElement: () => ({ style: {}, className: "" }) };
const api = async (...args) => {
  calls.push(args);
  return { ok: true, vertical_guides: [0.25], horizontal_guides: [{ y_norm: 0.75 }] };
};
const state = { sheetProofGuides: true };
(async () => {
  await loadSheetProofGuides({ template_id: 11, page_slug: "pag2" });
  assert.deepEqual(calls, [["get_guides", 11, "pag2"]]);
  assert.equal(overlay.hidden, false);
  assert.deepEqual(children.map((child) => child.className), ["guide-v", "guide-h"]);
  assert.equal(children[0].style.left, "25%");
  assert.equal(children[1].style.top, "75%");
  state.sheetProofGuides = false;
  await loadSheetProofGuides({ template_id: 11, page_slug: "pag2" });
  assert.equal(overlay.hidden, true);
  console.log(JSON.stringify({ guides: true }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {"guides": True}


def test_sheet_column_and_page_section_selection_and_ux_shortcuts(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
        "selectSheetColumn",
        "selectSheetPageSection",
    )) + """
const state = {
  categories: [{ code: "U.G" }, { code: "U.P" }, { code: "Inglés" }],
  sheetRows: [
    { id: 1, visible: true },
    { id: 2, visible: true },
    { id: 3, visible: true },
    { id: 4, visible: true },
  ],
  selStart: null,
  selEnd: null,
  sheetProofPageOverride: { page_slug: "pag9" },
};
let visuals = 0;
let proofs = 0;
let blurred = 0;
const document = { activeElement: { id: "formulaInput", blur() { blurred += 1; } } };
const rowMatchesSheetFilter = (row) => row.visible !== false;
const updateSheetSelectionVisuals = () => { visuals += 1; };
const scheduleSheetProof = () => { proofs += 1; };

selectSheetColumn(1, false);
assert.deepEqual(state.selStart, { r: 0, c: 1 });
assert.deepEqual(state.selEnd, { r: 3, c: 1 });
assert.equal(state.sheetProofPageOverride, null);
assert.equal(blurred, 1);

selectSheetColumn(2, true);
assert.deepEqual(state.selStart, { r: 0, c: 1 });
assert.deepEqual(state.selEnd, { r: 3, c: 2 });

selectSheetPageSection(1, 2, false);
assert.deepEqual(state.selStart, { r: 1, c: 0 });
assert.deepEqual(state.selEnd, { r: 2, c: 2 });

selectSheetPageSection(3, 3, true);
assert.deepEqual(state.selStart, { r: 1, c: 0 });
assert.deepEqual(state.selEnd, { r: 3, c: 2 });
console.log(JSON.stringify({ visuals, proofs, blurred }));
"""
    assert run_node(script) == {"visuals": 4, "proofs": 4, "blurred": 4}
    assert 'focusFormulaOperator("+", "%")' in app_js
    assert "allowSheetUndoFromFormula" in app_js
    assert "sheetProofHovered" in app_js
