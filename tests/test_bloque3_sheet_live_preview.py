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
assert.equal(sheetProofMetaForSelection().meta.template_id, 12);
assert.equal(sheetProofMetaForSelection().meta.catCode, "U.G");
state.selStart = null;
const fallback = sheetProofMetaForSelection();
assert.equal(fallback.row, state.sheetRows[1]);
assert.equal(fallback.meta.template_id, 11);
console.log(JSON.stringify({ exact: 42, active: 11, fallbackRow: 1 }));
"""
    assert run_node(script) == {"exact": 42, "active": 11, "fallbackRow": 1}


def test_closed_or_hidden_sheet_proof_never_renders(app_js):
    script = """
const assert = require("node:assert/strict");
""" + function_source(app_js, "renderSheetProof") + """
let sheetProofSeq = 0;
let sheetProofTimer = null;
let lastSheetProofKey = "";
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
    "renderSheetProof",
)) + """
let sheetProofSeq = 0;
let sheetProofTimer = null;
let lastSheetProofKey = "";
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
  console.log(JSON.stringify({ calls: pending.length, staleDiscarded: true, forced: true }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {"calls": 3, "staleDiscarded": True, "forced": True}


def test_sheet_proof_loader_waits_140_ms_without_hiding_previous_image(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "sheetJumpMetaForRow",
    "sheetProofMetaForSelection",
    "formatSheetPageBtn",
    "renderSheetProof",
)) + """
let sheetProofSeq = 0;
let sheetProofTimer = null;
let lastSheetProofKey = "";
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
const SHEET_LAYOUT_KEY = "autocarta.sheet.layout.v1";
""" + function_source(app_js, "loadSheetLayout") + "\n" + function_source(app_js, "saveSheetLayout") + """
const storage = new Map();
const window = {
  innerWidth: 1360,
  localStorage: {
    getItem: (key) => storage.has(key) ? storage.get(key) : null,
    setItem: (key, value) => storage.set(key, value),
  },
};
const state = { sheetColWidths: {}, sheetRowHeights: {}, sheetZoom: 1, sheetProofOpen: false };
loadSheetLayout();
assert.equal(state.sheetProofOpen, true);
state.sheetProofOpen = false;
saveSheetLayout();
assert.equal(JSON.parse(storage.get(SHEET_LAYOUT_KEY)).sheetProofOpen, false);
window.innerWidth = 1200;
loadSheetLayout();
assert.equal(state.sheetProofOpen, false);
storage.delete(SHEET_LAYOUT_KEY);
loadSheetLayout();
assert.equal(state.sheetProofOpen, false);
window.innerWidth = 1360;
loadSheetLayout();
assert.equal(state.sheetProofOpen, true);
console.log(JSON.stringify({ wideDefault: true, narrowDefault: false, persisted: false }));
"""
    assert run_node(script) == {"wideDefault": True, "narrowDefault": False, "persisted": False}


def test_sheet_proof_markup_styles_and_edit_hooks(app_js):
    index_html = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")
    for element_id in (
        "btnToggleSheetPreview",
        "sheetProofPanel",
        "sheetProofImage",
        "sheetProofEmpty",
        "sheetProofLoader",
        "btnSheetProofExpand",
        "btnSheetProofClose",
    ):
        assert f'id="{element_id}"' in index_html
    assert 'aria-controls="sheetProofPanel"' in index_html
    assert 'aria-pressed="false"' in index_html
    assert "Abrir completa" in index_html
    assert "Selecciona un platillo vinculado para ver su página en vivo" in index_html
    assert index_html.index('id="sheetGridWrap"') < index_html.index('id="sheetProofPanel"')
    assert index_html.index('id="sheetProofPanel"') < index_html.index('class="sheet-footer"')
    assert ".sheet-main-split {" in css
    assert "grid-template-columns: minmax(0, 1fr) 360px;" in css
    assert "@media (max-width: 1199px)" in css
    assert "overflow-x: auto;" in css[css.index(".sheet-grid-wrap {"):css.index(".sheet-proof-panel {")]
    assert "backdrop-filter" not in css[css.index(".sheet-main-split {"):css.index(".sheet-table {")]

    render = function_source(app_js, "renderSheetProof")
    assert 'api("render_preview", meta.template_id, meta.catCode, meta.page_slug, false, icc, false)' in render
    assert "}, 140);" in render
    assert "if (!force && key === lastSheetProofKey)" in render
    assert "jumpFromSheetToDish(selection.row, selection.meta)" in app_js
    assert "scheduleSheetProof(140);" in function_source(app_js, "updateSheetSelectionVisuals")
    assert "scheduleSheetProof(60, true);" in function_source(app_js, "startInlineSheetEdit")
    assert "scheduleSheetProof(180, true);" in function_source(app_js, "pasteGridIntoSheet")
    assert "scheduleSheetProof(180, true);" in function_source(app_js, "runUndo")
    assert "scheduleSheetProof(180, true);" in function_source(app_js, "runRedo")
    assert "scheduleSheetProof(single ? 60 : 180, true);" in app_js
