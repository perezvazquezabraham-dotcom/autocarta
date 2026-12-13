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


def test_inline_price_edit_is_optimistic_in_place_and_escape_never_rebuilds(app_js):
    functions = "\n".join(function_source(app_js, name) for name in (
        "resolveSheetCell",
        "liveSheetCell",
        "patchSheetCellInPlace",
        "restoreSheetCellInPlace",
        "editedPriceFromResponse",
        "startInlineSheetEdit",
    ))
    script = """
const assert = require("node:assert/strict");
class El {
  constructor() {
    this.children = []; this.dataset = {}; this.style = {}; this.textContent = "";
    this.value = ""; this.listeners = {}; this.classes = new Set();
    this.classList = {
      add: (...v) => v.forEach((x) => this.classes.add(x)),
      remove: (...v) => v.forEach((x) => this.classes.delete(x)),
      contains: (v) => this.classes.has(v),
      toggle: (v, on) => on ? this.classes.add(v) : this.classes.delete(v),
    };
  }
  set innerHTML(value) {
    this._innerHTML = String(value);
    this.input = new El();
    this.input.value = String(value.match(/value="([^"]*)"/)?.[1] || "");
  }
  get innerHTML() { return this._innerHTML; }
  querySelector(sel) { return sel === "input" ? this.input : null; }
  closest(sel) { return sel === "tr" ? this.row : null; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  focus() {} select() {} setSelectionRange() {}
}
const variation = new El();
const row = new El(); row.querySelector = () => variation;
const td = new El(); td.row = row;
td.dataset = { ppid: "7", r: "0", c: "0", cat: "UG" };
const entry = { active_price: 100, base_price: 100 };
const state = {
  sheetRows: [{ pricesByCat: { UG: entry } }], categories: [{ code: "UG" }],
  roundingRule: "psychological_mvc", selStart: null, selEnd: null,
};
let rebuilds = 0; let selections = 0; let scheduled = 0; let overflow = 0;
const calls = []; let resolveSave;
const renderSheetGrid = () => { rebuilds += 1; };
const updateSheetSelectionVisuals = () => { selections += 1; };
const scheduleSheetProof = () => { scheduled += 1; };
const loadOverflowFlags = () => { overflow += 1; };
const toast = () => {};
const nextVisibleSheetRow = () => -1;
const formatMoney = (v) => `$${v}`;
const parseNumeric = (v) => Number(v);
const escapeHtml = (v) => String(v ?? "");
const sheetPrimaryCatCode = () => "UG";
const computeRowVariationPct = () => 25;
const variationPillHtml = (v) => `<span>${v}%</span>`;
const document = { querySelector: () => null };
const api = (...args) => { calls.push(args); return new Promise((resolve) => { resolveSave = resolve; }); };
(async () => {
  startInlineSheetEdit(td);
  td.input.value = "999";
  await td.input.listeners.keydown[0]({ key: "Escape", preventDefault() {} });
  assert.equal(calls.length, 0);
  assert.equal(td.textContent, "$100");
  assert.equal(rebuilds, 0);

  startInlineSheetEdit(td);
  td.input.value = "125";
  const saving = td.input.listeners.blur[0]();
  assert.equal(entry.active_price, 125);
  assert.equal(td.textContent, "$125");
  assert.equal(td.classList.contains("cell-edited"), true);
  assert.match(variation.innerHTML, /25%/);
  assert.deepEqual(calls[0], ["edit_cell", 7, "125", "psychological_mvc", true]);
  assert.equal(rebuilds, 0);
  resolveSave({ ok: true, price_cents: 12500, formatted: "$125" });
  await saving;
  assert.equal(scheduled, 1);
  assert.equal(overflow, 1);
  assert.equal(rebuilds, 0);

  startInlineSheetEdit(td);
  td.input.value = "130";
  const failing = td.input.listeners.blur[0]();
  assert.equal(entry.active_price, 130);
  resolveSave({ ok: false, error: "fallo" });
  await failing;
  assert.equal(entry.active_price, 125);
  assert.equal(td.textContent, "$125");
  assert.equal(rebuilds, 0);
  console.log(JSON.stringify({ optimistic: true, escape: true, reverted: true, rebuilds }));
})().catch((error) => { console.error(error); process.exit(1); });
""" + functions
    assert run_node(script) == {"optimistic": True, "escape": True, "reverted": True, "rebuilds": 0}


def test_reference_formula_uses_one_apply_cell_updates_trip(app_js):
    script = """
const assert = require("node:assert/strict");
const cells = [10, 20].map((r) => ({
  r, c: 0, product_price_id: r + 1, row: { product_id: r + 100 },
  entry: { active_price: 10 }, catCode: "UG",
}));
const state = { selectedCells: cells, categories: [{ id: 5, code: "UG" }], roundingRule: "mvc" };
const calls = []; let refreshes = 0;
const bridgeApi = () => ({ apply_cell_updates() {} });
const sheetFormulaHasRefs = () => true;
const evaluateSheetFormula = (_expr, r) => r * 2;
const api = async (...args) => {
  calls.push(args);
  return { ok: true, results: [
    { product_id: 110, variant_id: 5, price_cents: 2500 },
    { product_id: 120, variant_id: 5, price_cents: 4500 },
  ] };
};
const $ = () => ({ hidden: false });
const toast = () => {};
const updateSheetSelectionVisuals = () => {};
const scheduleSheetProof = () => {};
const loadOverflowFlags = () => {};
const renderSheetGrid = () => { refreshes += 1; };
(async () => {
  assert.equal(await applyFormulaToSelection("=B1*2"), true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], "apply_cell_updates");
  assert.deepEqual(calls[0][1].map((u) => u.raw_value), ["20", "40"]);
  assert.deepEqual(calls[0][1].map((u) => u.product_price_id), [11, 21]);
  assert.equal(calls[0][2], "Fórmula =B1*2");
  assert.deepEqual(cells.map((c) => c.entry.active_price), [25, 45]);
  assert.equal(refreshes, 0);
  console.log(JSON.stringify({ trips: calls.length, values: [25, 45], rebuilds: refreshes }));
})().catch((error) => { console.error(error); process.exit(1); });
""" + function_source(app_js, "applyFormulaToSelection")
    assert run_node(script) == {"trips": 1, "values": [25, 45], "rebuilds": 0}


def test_column_and_shift_row_resize_are_coalesced_by_raf(app_js):
    functions = "\n".join(function_source(app_js, name) for name in (
        "sheetColumnElement", "startColumnResize", "startRowResize",
    ))
    script = """
const assert = require("node:assert/strict");
const classes = () => {
  const values = new Set();
  return { add: (...v) => v.forEach((x) => values.add(x)), remove: (...v) => v.forEach((x) => values.delete(x)), contains: (v) => values.has(v) };
};
const frames = [];
global.requestAnimationFrame = (fn) => { frames.push(fn); return frames.length; };
global.cancelAnimationFrame = () => {};
const listeners = {};
const document = {
  body: { classList: classes() },
  addEventListener: (type, fn) => { listeners[type] = fn; },
  removeEventListener: () => {},
};
const col = { dataset: { colKey: "dish" }, style: {} };
const cols = { children: [col] };
const th = { style: {}, getBoundingClientRect: () => ({ width: 100 }) };
const handle = { dataset: { colKey: "dish" }, closest: () => th };
const tbody = {
  classList: classes(), style: { properties: {}, setProperty(k, v) { this.properties[k] = v; }, removeProperty(k) { delete this.properties[k]; } },
  querySelectorAll: () => [tr, section],
};
const tr = { style: {}, classList: classes(), getBoundingClientRect: () => ({ height: 36 }) };
const sectionClasses = classes(); sectionClasses.add("sheet-section-row");
const section = { style: {}, classList: sectionClasses };
const elements = { sheetTableCols: cols, sheetTableBody: tbody };
const $ = (id) => elements[id];
const state = { sheetColWidths: {}, sheetRowHeights: {} };
let saves = 0;
const saveSheetLayout = () => { saves += 1; };
const window = { addEventListener() {}, removeEventListener() {} };
startColumnResize({ button: 0, clientX: 0, preventDefault() {}, stopPropagation() {} }, handle);
listeners.mousemove({ clientX: 10 }); listeners.mousemove({ clientX: 20 });
assert.equal(frames.length, 1); assert.equal(col.style.width, undefined);
frames.shift()();
assert.equal(col.style.width, "120px");
listeners.mouseup();

const rowHandle = { dataset: { rowKey: "1::" } };
startRowResize({ button: 0, clientX: 0, clientY: 0, shiftKey: true, preventDefault() {}, stopPropagation() {} }, rowHandle, tr);
listeners.mousemove({ clientY: 10 }); listeners.mousemove({ clientY: 20 });
assert.equal(frames.length, 1); assert.equal(tr.style.height, undefined);
frames.shift()();
assert.equal(tbody.style.properties["--sheet-row-h"], "56px");
assert.equal(tr.style.height, undefined);
listeners.mouseup();
assert.equal(tr.style.height, "56px");
assert.equal(section.style.height, undefined);
assert.equal(tbody.classList.contains("is-uniform-resize"), false);
assert.equal(saves, 2);
console.log(JSON.stringify({ columnFrames: 1, rowFrames: 1, saves }));
"""
    assert run_node(functions + script) == {"columnFrames": 1, "rowFrames": 1, "saves": 2}


def test_preview_splitter_caches_rect_and_persists_only_on_pointerup(app_js):
    functions = "\n".join(function_source(app_js, name) for name in (
        "clampPreviewSplitPct", "persistPreviewSplit", "applyPreviewSplit", "initPreviewSplitter",
    ))
    script = """
const assert = require("node:assert/strict");
const DEFAULT_PREVIEW_SPLIT_PCT = 47, MIN_EDITOR_PX = 260, MIN_PROOFING_PX = 280;
const SPLIT_STORAGE_KEY = "autocarta_preview_split_pct";
const frames = []; const writes = []; let rectReads = 0;
global.requestAnimationFrame = (fn) => { frames.push(fn); return frames.length; };
const events = {};
const splitter = {
  classList: { add() {}, remove() {} }, attributes: {},
  setAttribute(k, v) { this.attributes[k] = v; },
  addEventListener: (type, fn) => { events[type] = fn; },
  setPointerCapture() {}, releasePointerCapture() {},
};
const ws = {
  style: { setProperty(k, v) { this[k] = v; } },
  getBoundingClientRect() { rectReads += 1; return { left: 0, right: 1000, width: 1000 }; },
};
const elements = { previewWorkspace: ws, previewSplitter: splitter };
const $ = (id) => elements[id];
const state = { previewSplitPct: 47 };
const document = { body: { classList: { add() {}, remove() {} } } };
const window = {
  innerWidth: 1200,
  localStorage: { getItem: () => null, setItem: (...args) => writes.push(args) },
  addEventListener() {},
};
const prefersReducedMotion = () => true;
const scheduleUiStateSave = () => {};
initPreviewSplitter();
events.pointerdown({ button: 0, clientX: 500, pointerId: 1, preventDefault() {} });
events.pointermove({ clientX: 700 });
assert.equal(frames.length, 1); assert.equal(writes.length, 0);
frames.shift()();
assert.equal(state.previewSplitPct, 70);
assert.equal(rectReads, 1);
assert.equal(writes.length, 0);
events.pointerup({ pointerId: 1 });
assert.equal(writes.length, 1);
assert.equal(writes[0][1], "70");
console.log(JSON.stringify({ rectReads, writes: writes.length, pct: state.previewSplitPct }));
"""
    assert run_node(functions + script) == {"rectReads": 1, "writes": 1, "pct": 70}


def test_60fps_css_and_colgroup_contract(app_js):
    index = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert '<colgroup id="sheetTableCols"></colgroup>' in index
    assert "acLiquid" not in index + css
    assert "feGaussianBlur" not in index
    assert "filter: url(#" not in css
    assert "backdrop-filter" not in css
    assert "translate3d(" in css[css.index(".tab-indicator {"):css.index(".seg-btn {")]
    assert "scaleX(" in css[css.index(".tab-indicator {"):css.index(".seg-btn {")]
    assert "width: 10px;" in css[css.index(".col-resize-handle {"):css.index(".row-resize-handle {")]
    assert "height: 10px;" in css[css.index(".row-resize-handle {"):css.index(".row-del-btn {")]
    canvas_start = css.index(".sheet-proof-canvas {")
    canvas_block = css[canvas_start:css.index("}", canvas_start)]
    assert "will-change" not in canvas_block
    assert "body.links-active .specimen-img" not in css
    for line in css.splitlines():
        if "transition:" in line:
            assert not re.search(r"transition:[^;]*(width|height|padding|box-shadow|border-radius|grid-template)", line)
    button = css[css.index("button {"):css.index("button:active")]
    assert "box-shadow" not in button


def test_switch_view_skip_render_avoids_intermediate_preview(app_js):
    script = """
const assert = require("node:assert/strict");
const state = { view: "sheet" }; let table = 0; let proof = 0; let sheet = 0; let saves = 0;
const $ = () => null;
const exitLinksMode = () => {};
const applyAppView = (view) => { state.view = view; };
const triggerDirectionalSlide = () => {};
const loadMultiCategorySheet = async () => { sheet += 1; };
const renderPreviewTable = () => { table += 1; };
const renderLiveProof = async () => { proof += 1; };
const scheduleUiStateSave = () => { saves += 1; };
(async () => {
  await switchView("preview", { skipRender: true });
  assert.deepEqual([table, proof, sheet], [0, 0, 0]);
  state.view = "sheet";
  await switchView("preview");
  assert.deepEqual([table, proof, sheet], [1, 1, 0]);
  assert.equal(saves, 2);
  console.log(JSON.stringify({ skipped: true, normalRenders: table + proof }));
})().catch((error) => { console.error(error); process.exit(1); });
""" + function_source(app_js, "switchView")
    assert run_node(script) == {"skipped": True, "normalRenders": 2}
    jump = function_source(app_js, "jumpFromSheetToDish")
    assert 'switchView("preview", { skipRender: true })' in jump
    assert "refreshActiveContext({ skipRender: true })" in jump


def test_ctrl_alt_wheel_zoom_is_normalized_raf_and_cursor_anchored(app_js):
    functions = "\n".join(function_source(app_js, name) for name in (
        "normalizeWheelDelta", "clampPan", "applyZoomTransform", "scheduleZoomTransform", "setZoom",
    ))
    script = """
const assert = require("node:assert/strict");
const frames = []; let zoomFrame = 0;
global.requestAnimationFrame = (fn) => { frames.push(fn); return 1; };
const window = { innerHeight: 900 };
const stage = { clientWidth: 300, clientHeight: 400, getBoundingClientRect: () => ({ left: 0, top: 0, width: 300, height: 400 }) };
const paper = { offsetWidth: 300, offsetHeight: 400 };
const frame = { style: {} }; const label = { textContent: "" };
const elements = { proofingStage: stage, specimenPaper: paper, specimenFrame: frame, btnZoomReset: label };
const $ = (id) => elements[id];
const state = { zoom: 1, panX: 0, panY: 0 };
assert.equal(normalizeWheelDelta({ deltaY: 3, deltaMode: 1 }, "deltaY"), 48);
assert.equal(normalizeWheelDelta({ deltaY: 2, deltaMode: 2 }, "deltaY"), 1800);
setZoom(2, 200, 250, true);
assert.equal(frames.length, 1);
assert.equal(frame.style.transform, undefined);
frames.shift()();
assert.deepEqual([state.panX, state.panY], [-50, -50]);
assert.equal(frame.style.transform, "translate3d(-50px, -50px, 0) scale(2)");
console.log(JSON.stringify({ lineDelta: 48, pageDelta: 1800, anchored: true, deferred: true }));
"""
    assert run_node(functions + script) == {"lineDelta": 48, "pageDelta": 1800, "anchored": True, "deferred": True}
    assert "if (e.ctrlKey || e.altKey)" in function_source(app_js, "bindEvents")
    assert "setZoom(state.zoom * Math.exp(-delta * 0.0025), e.clientX, e.clientY, true)" in app_js
    sheet_controls = function_source(app_js, "initSheetProofControls")
    assert "!event.altKey && !event.ctrlKey" in sheet_controls
    assert "setSheetProofZoom(state.sheetProofZoom * factor, event.clientX, event.clientY, true)" in sheet_controls


def test_original_comparator_uses_bounded_client_cache(app_js):
    functions = "\n".join(function_source(app_js, name) for name in (
        "proofPreviewPageKey", "proofImageKey", "rememberProofImage", "cachedProofImage", "setShowOriginal",
    ))
    script = """
const assert = require("node:assert/strict");
const proofImageCache = new Map();
const PROOF_IMAGE_CACHE_LIMIT = 24, PROOF_IMAGE_CACHE_MAX_CHARS = 48000000;
let proofImageCacheChars = 0; let renders = 0; let proofSeq = 0;
let sheetPriceRev = 0; let lastSheetProofKey = "";
const image = { src: "", hidden: true }; const empty = { hidden: false };
const pill = { hidden: true }; const btn = { classList: { toggle() {} } };
const elements = { previewImage: image, previewEmpty: empty, originalPill: pill, btnCompareOriginal: btn };
const $ = (id) => elements[id];
const state = { showOriginal: false, view: "preview", activeTemplate: { id: 7 }, activeCategory: { code: "UG" }, activePage: { slug: "pag1" }, activeIcc: "icc-a" };
const renderLiveProof = async () => { renders += 1; };
const originalKey = proofImageKey(7, proofPreviewPageKey("UG", "pag1"), "icc-a", true);
const editedKey = proofImageKey(7, proofPreviewPageKey("UG", "pag1"), "icc-a", false);
rememberProofImage(originalKey, "data:original");
rememberProofImage(editedKey, "data:edited");
(async () => {
  await setShowOriginal(true);
  assert.equal(image.src, "data:original");
  await setShowOriginal(false);
  assert.equal(image.src, "data:edited");
  assert.equal(renders, 0);
  for (let i = 0; i < 30; i += 1) rememberProofImage(`extra-${i}`, "x");
  assert.ok(proofImageCache.size <= PROOF_IMAGE_CACHE_LIMIT);
  console.log(JSON.stringify({ renders, bounded: proofImageCache.size, toggled: true }));
})().catch((error) => { console.error(error); process.exit(1); });
""" + functions
    result = run_node(script)
    assert result["renders"] == 0
    assert result["bounded"] <= 24
    assert result["toggled"] is True


def test_overflow_atomic_swap_and_overlay_selection_do_not_rebuild(app_js):
    overflow = function_source(app_js, "loadOverflowFlags")
    assert "}, 120);" in overflow
    assert "renderSheetGrid" not in overflow
    assert "renderPreviewTable" not in overflow
    assert "applyOverflowFlagsInPlace();" in overflow

    live = function_source(app_js, "renderLiveProof")
    assert "swapProofImageAtomically" in live
    assert 'renderGuidesOverlay($("guidesOverlay"), guidesRes)' in live
    sheet = function_source(app_js, "renderSheetProof")
    assert "tmp.decode()" in sheet
    assert "requestAnimationFrame(apply)" in sheet
    assert "renderSheetProofGuides(guidesRes)" in sheet

    for name in ("selectLinkPair", "selectProductRow"):
        selected = function_source(app_js, name)
        assert "syncLinksOverlaySelection();" in selected
        assert "renderLinksOverlay();" not in selected
    assert "syncLinksOverlaySelection" in function_source(app_js, "syncLinksOverlaySelection")
    schedule = function_source(app_js, "scheduleLiveProofRefresh")
    assert "}, 40);" in schedule
    assert "renderLiveProof({ skipReloadLinks: true })" in schedule
    assert "scheduleLiveProofRefresh();" in function_source(app_js, "renderPreviewTable")
