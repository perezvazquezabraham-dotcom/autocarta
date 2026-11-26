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


def test_link_modifications_detect_any_pair_price_and_baselines(app_js):
    script = """
const assert = require("node:assert/strict");
""" + function_source(app_js, "hasLinkOffset") + "\n" + function_source(app_js, "hasLinkModifications") + """
const clean = { dx: 0, dy: 0, spacing_delta_px: 0, pairs: [{ dx_offset: 0, dy_offset: 0, price_dx_offset: 0 }] };
const secondMoved = { ...clean, pairs: [clean.pairs[0], { dx_offset: 0, dy_offset: 4, price_dx_offset: 0 }] };
const priceMoved = { ...clean, pairs: [{ dx_offset: 0, dy_offset: 0, price_dx_offset: -3 }] };
const baselineMoved = { ...clean, price_baseline_deltas: [0, 2] };
assert.equal(hasLinkModifications(clean), false);
assert.equal(hasLinkModifications(secondMoved), true);
assert.equal(hasLinkModifications(priceMoved), true);
assert.equal(hasLinkModifications(baselineMoved), true);
console.log(JSON.stringify({ clean: false, secondMoved: true, priceMoved: true, baselineMoved: true }));
"""
    assert run_node(script) == {
        "clean": False,
        "secondMoved": True,
        "priceMoved": True,
        "baselineMoved": True,
    }


def test_composite_selection_resolves_slot_zero_inside_selected_group(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "findLinkPair",
    "selectedLinkPair",
)) + """
const state = {
  selectedGroupId: "B",
  selectedSlotId: 0,
  linkGroups: [
    { group_id: "A", pairs: [{ slot_id: 0, product_id: 10 }] },
    { group_id: "B", pairs: [{ slot_id: 0, product_id: 20 }, { slot_id: 1, product_id: 21 }] },
  ],
};
assert.equal(findLinkPair(0).group.group_id, "B");
assert.equal(selectedLinkPair().pair.product_id, 20);
state.selectedGroupId = "A";
assert.equal(selectedLinkPair().pair.product_id, 10);
state.selectedGroupId = "missing";
assert.equal(selectedLinkPair(), null);
console.log(JSON.stringify({ groupB: 20, groupA: 10, missing: null }));
"""
    assert run_node(script) == {"groupB": 20, "groupA": 10, "missing": None}
    render = function_source(app_js, "renderLinksOverlay")
    assert "String(group.group_id) === String(state.selectedGroupId)" in render
    assert "String(pair.slot_id) === String(state.selectedSlotId)" in render


def test_group_arrow_nudge_uses_group_endpoint_and_discards_stale_page(app_js):
    script = """
const assert = require("node:assert/strict");
class El {
  constructor() {
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.className = "";
    this.value = "0";
    this.classList = { add() {}, remove() {} };
  }
  appendChild(child) { this.children.push(child); return child; }
  querySelectorAll() { return []; }
  remove() { const index = this.children.indexOf(this); if (index >= 0) this.children.splice(index, 1); }
}
const overlay = new El();
const paper = { getBoundingClientRect: () => ({ width: 500, height: 1000 }) };
overlay.getBoundingClientRect = () => ({ width: 500, height: 1000 });
const inputs = { linkOffX: new El(), linkOffY: new El(), linkOffPriceX: new El() };
const $ = (id) => id === "linksOverlay" ? overlay : id === "specimenPaper" ? paper : inputs[id] || null;
const document = { createElement: () => new El(), querySelector: () => null, activeElement: { tagName: "BODY" } };
const group = {
  group_id: "B",
  pairs: [
    { slot_id: 0, dish_box: { x: 0.1, y: 0.1, w: 0.2, h: 0.02 }, price_box: { x: 0.4, y: 0.1, w: 0.1, h: 0.02 } },
    { slot_id: 1, dish_box: { x: 0.1, y: 0.2, w: 0.2, h: 0.02 }, price_box: { x: 0.4, y: 0.2, w: 0.1, h: 0.02 } },
  ],
};
const state = {
  activeTemplate: { id: 7 }, activePage: { slug: "pag1" },
  linksUnlocked: true, view: "preview", linkMoveMode: "group",
  selectedGroupId: "B", selectedSlotId: 0, selectedProductId: 20,
  linkGroups: [group], linkPageW: 1000, linkPageH: 2000,
};
let linkNudgeState = null;
let applyCount = 0;
let proofCount = 0;
const calls = [];
let resolveMove = null;
const api = (method, ...args) => {
  calls.push({ method, args });
  return new Promise((resolve) => { resolveMove = resolve; });
};
const renderLinksOverlay = () => {};
const applyLinkPayload = () => { applyCount += 1; };
const renderLiveProof = async (opts) => { assert.equal(opts.skipReloadLinks, true); proofCount += 1; };
const toast = () => {};
""" + "\n".join(function_source(app_js, name) for name in (
    "currentLinkContext",
    "isCurrentLinkContext",
    "findLinkPair",
    "selectedLinkPair",
    "makeLinkGhost",
    "previewLinkHudMove",
    "buildLinkNudgeGhosts",
    "updateLinkNudgePreview",
    "queueLinkNudge",
    "flushLinkNudge",
    "handleLinkArrowNudge",
)) + """
(async () => {
  const handled = handleLinkArrowNudge({ key: "ArrowRight", shiftKey: false, altKey: false, preventDefault() {} });
  assert.equal(handled, true);
  assert.equal(linkNudgeState.templateId, 7);
  assert.equal(linkNudgeState.pageSlug, "pag1");
  assert.equal(linkNudgeState.groupId, "B");
  assert.equal(linkNudgeState.slotId, 0);
  assert.equal(linkNudgeState.moveMode, "group");
  assert.equal(linkNudgeState.ghosts.length, 4);
  assert.match(linkNudgeState.ghosts[0].style.transform, /translate3d/);
  const flushing = flushLinkNudge();
  assert.deepEqual(calls[0], { method: "move_link_group", args: [7, "pag1", "B", 1, 0, true] });
  state.activePage.slug = "pag2";
  resolveMove({ ok: true, groups: [group], can_undo: true, can_redo: false });
  await flushing;
  assert.equal(applyCount, 0);
  assert.equal(proofCount, 0);
  console.log(JSON.stringify({ handled, method: calls[0].method, context: [7, "pag1", "B", 0], ghosts: 4, staleApplied: false }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {
        "handled": True,
        "method": "move_link_group",
        "context": [7, "pag1", "B", 0],
        "ghosts": 4,
        "staleApplied": False,
    }


def test_link_history_shortcuts_never_call_price_batch_undo(app_js):
    script = """
const assert = require("node:assert/strict");
const state = {
  activeTemplate: { id: 7 }, activePage: { slug: "pag1" },
  view: "preview", linksUnlocked: true, linkGroups: [], linkCanUndo: true, linkCanRedo: true,
};
const calls = [];
const toasts = [];
let applyCount = 0;
let proofCount = 0;
const button = { disabled: false };
const $ = (id) => id === "btnLinkUndo" || id === "btnLinkRedo" ? button : null;
const document = { activeElement: { tagName: "BODY" } };
const api = async (method, ...args) => {
  calls.push({ method, args });
  return { ok: true, undone: method === "undo_link_move", redone: method === "redo_link_move", groups: [], can_undo: false, can_redo: true };
};
const applyLinkPayload = () => { applyCount += 1; };
const renderLiveProof = async (opts) => { assert.equal(opts.skipReloadLinks, true); proofCount += 1; };
const syncLinkHudState = () => {};
const toast = (message) => toasts.push(message);
""" + "\n".join(function_source(app_js, name) for name in (
    "currentLinkContext",
    "isCurrentLinkContext",
    "runLinkUndo",
    "runLinkRedo",
    "handleLinkHistoryShortcut",
)) + """
(async () => {
  const event = (key, shiftKey = false) => ({
    key, shiftKey, ctrlKey: true, metaKey: false, prevented: false,
    preventDefault() { this.prevented = true; },
  });
  const undo = event("z");
  assert.equal(await handleLinkHistoryShortcut(undo), true);
  assert.equal(undo.prevented, true);
  const redo = event("y");
  assert.equal(await handleLinkHistoryShortcut(redo), true);
  const redoShift = event("Z", true);
  assert.equal(await handleLinkHistoryShortcut(redoShift), true);
  assert.deepEqual(calls.map((call) => call.method), ["undo_link_move", "redo_link_move", "redo_link_move"]);
  assert.equal(calls.some((call) => call.method === "undo_last_batch"), false);
  assert.equal(applyCount, 3);
  assert.equal(proofCount, 3);
  assert.equal(toasts[0], "Movimiento deshecho");
  console.log(JSON.stringify({ methods: calls.map((call) => call.method), batchUndo: false, applied: applyCount }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    result = run_node(script)
    assert result == {
        "methods": ["undo_link_move", "redo_link_move", "redo_link_move"],
        "batchUndo": False,
        "applied": 3,
    }
    assert "if (await handleLinkHistoryShortcut(e)) return;" in app_js
    listener = app_js[app_js.index("if (await handleLinkHistoryShortcut(e)) return;"):]
    assert listener.index("handleLinkHistoryShortcut(e)") < listener.index("await runUndo()")


def test_drag_coalesces_frames_and_uses_cached_gpu_transforms(app_js):
    drag = function_source(app_js, "startLinkDrag")
    assert drag.count("getBoundingClientRect()") == 2
    assert "requestAnimationFrame(applyFrame)" in drag
    assert "translate3d(${lx}px, ${ly}px, 0)" in drag
    on_move = re.search(r"const onMove = \(moveEv\) => \{[\s\S]*?\n    \};", drag).group(0)
    assert "getBoundingClientRect" not in on_move

    script = """
const assert = require("node:assert/strict");
class El {
  constructor(className = "") {
    this.children = [];
    this.dataset = {};
        this.style = { transform: "" };
        this.className = className;

    this._classes = new Set(className.split(/\\s+/).filter(Boolean));
    this.classList = {
      add: (name) => this._classes.add(name),
      remove: (name) => this._classes.delete(name),
    };
  }
  appendChild(child) { this.children.push(child); return child; }
  querySelectorAll(selector) {
    if (selector.includes("link-row-hit")) return this.children.filter((child) => child._classes.has("link-row-hit"));
    if (selector.includes("link-price-x-handle")) return this.children.filter((child) => child._classes.has("link-price-x-handle"));
    return this.children.filter((child) => selector.split(", ").some((name) => child._classes.has(name.replace(".", ""))));
  }
  remove() {}
}
let rectCalls = 0;
const overlay = new El();
overlay.getBoundingClientRect = () => { rectCalls += 1; return { width: 500, height: 1000 }; };
const paper = { getBoundingClientRect: () => { rectCalls += 1; return { width: 500, height: 1000 }; } };
const rows = [
  Object.assign(new El("link-row-hit"), { dataset: { groupId: "B", slotId: "0" } }),
  Object.assign(new El("link-row-hit"), { dataset: { groupId: "B", slotId: "1" } }),
];
rows.forEach((row) => overlay.appendChild(row));
const inputs = { linkOffX: new El(), linkOffY: new El(), linkOffPriceX: new El() };
const $ = (id) => id === "linksOverlay" ? overlay : id === "specimenPaper" ? paper : inputs[id] || null;
const body = new El();
const labels = [];
const document = {
  body,
  createElement: () => new El(),
  querySelectorAll: (selector) => selector.includes("link-drag-label") ? labels : [],
};
body.appendChild = (child) => { labels.push(child); return child; };
const listeners = {};
const frameCallbacks = [];
const window = {
  innerWidth: 1200,
  innerHeight: 900,
  addEventListener: (name, callback) => { listeners[name] = callback; },
  removeEventListener: (name) => { delete listeners[name]; },
};
const requestAnimationFrame = (callback) => { frameCallbacks.push(callback); return frameCallbacks.length; };
const cancelAnimationFrame = () => {};
const state = {
  activeTemplate: { id: 7 }, activePage: { slug: "pag1" },
  linkPageW: 1000, linkPageH: 2000,
};
const group = {
  group_id: "B",
  pairs: [
    { slot_id: 0, dish_box: { x: 0.1, y: 0.1, w: 0.2, h: 0.02 }, price_box: { x: 0.4, y: 0.1, w: 0.1, h: 0.02 } },
    { slot_id: 1, dish_box: { x: 0.1, y: 0.2, w: 0.2, h: 0.02 }, price_box: { x: 0.4, y: 0.2, w: 0.1, h: 0.02 } },
  ],
};
let linkDragState = null;
const commits = [];
const setProofInteracting = () => {};
const syncLinkHudState = () => {};
const commitLinkMove = async (...args) => { commits.push(args); };
const clearLinkDragPreview = () => {};
""" + "\n".join(function_source(app_js, name) for name in (
    "makeLinkGhost",
    "previewLinkHudMove",
    "startLinkDrag",
)) + """
startLinkDrag({ clientX: 0, clientY: 0, shiftKey: false }, group, group.pairs[0], "group");
assert.equal(rectCalls, 2);
listeners.pointermove({ clientX: 10, clientY: 10, shiftKey: false });
listeners.pointermove({ clientX: 20, clientY: 20, shiftKey: false });
assert.equal(frameCallbacks.length, 1);
frameCallbacks.shift()();
assert.equal(rectCalls, 2);
assert.match(rows[0].style.transform, /translate3d/);
assert.match(rows[1].style.transform, /translate3d/);
const ghosts = overlay.children.filter((child) => child.className.includes("link-drag-ghost"));
assert.equal(ghosts.length, 4);
assert.ok(ghosts.every((ghost) => /translate3d/.test(ghost.style.transform)));
listeners.pointerup({ clientX: 20, clientY: 20, shiftKey: false });
assert.equal(rectCalls, 2);
assert.equal(rows[0].style.transform, "");
assert.equal(rows[0]._classes.has("is-dragging"), false);
assert.deepEqual(commits[0], [group, group.pairs[0], "group", 40, 40]);
console.log(JSON.stringify({ rectCalls, frames: 1, ghosts: ghosts.length, movedRows: 2, commit: commits[0].slice(2) }));
"""
    assert run_node(script) == {
        "rectCalls": 2,
        "frames": 1,
        "ghosts": 4,
        "movedRows": 2,
        "commit": ["group", 40, 40],
    }
    index = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert 'id="btnLinkUndo"' in index
    assert 'id="btnLinkRedo"' in index
    assert ".links-overlay .is-dragging {" in css
    assert "will-change: transform;" in css
    assert "transition: none !important;" in css
