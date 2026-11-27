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


DOM_HELPERS = """
const assert = require("node:assert/strict");
class El {
  constructor() {
    this.children = [];
    this.dataset = {};
    this.className = "";
    this.innerHTML = "";
    this.textContent = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.indeterminate = false;
    this.classList = {
      contains: (name) => this.className.split(/\\s+/).includes(name),
      add() {},
      remove() {},
    };
  }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
}
const makeRow = (sourceId, suggested, checked, targetValue) => {
  const check = new El();
  check.className = "unify-check";
  check.checked = checked;
  const target = new El();
  target.className = "unify-target-select";
  target.value = targetValue;
  const row = new El();
  row.dataset = { sourceId: String(sourceId), suggested: String(suggested) };
  row.querySelector = (selector) => selector === ".unify-check" ? check
    : selector === ".unify-target-select" ? target : null;
  check.closest = () => row;
  target.closest = () => row;
  return { row, check, target };
};
const escapeHtml = (value) => String(value ?? "")
  .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const formatMoney = (value) => value === null || value === undefined || value === "" ? "—" : `$${value}`;
"""


def test_unify_modal_render_selection_and_duplicate_detection(app_js):
    functions = "\n".join(function_source(app_js, name) for name in (
        "unifyVariantPageLabel",
        "unifyConfidenceClass",
        "unifyVariantReasons",
        "unifyVariantsRowHtml",
        "renderUnifyVariantsList",
        "updateUnifyVariantsSelection",
        "onUnifyVariantsListChange",
        "collectUnifyVariantsPairs",
    ))
    script = DOM_HELPERS + functions + r"""
const first = makeRow(1001, true, true, "801");
const second = makeRow(1002, false, false, "802");
const unmatched = makeRow(1010, false, false, "");
const list = new El();
list.querySelectorAll = (selector) => selector === ".unify-row"
  ? [first.row, second.row, unmatched.row] : [];
const elements = {
  unifyList: list,
  unifySelectAll: new El(),
  unifySummaryMeta: new El(),
  btnApplyUnifyVariants: new El(),
};
const $ = (id) => elements[id];
const state = {
  unifyLoading: false,
  unifyApplying: false,
  unifyVariantsError: "",
  unifyVariants: {
    candidates: [
      {
        source_product_id: 1001,
        source_name: "TLALPEÑO BROTH (250 ml)",
        source_price: "138",
        target_product_id: 801,
        confidence: 94,
        auto_checked: true,
        page_name: "Pag 1",
        reasons: ["Pag 1", "Misma posición", "250 ml", "$138"],
      },
      {
        source_product_id: 1002,
        source_name: "ENCHILADAS",
        source_price: "145",
        target_product_id: 802,
        confidence: 70,
        auto_checked: false,
        page_name: "Página 2",
        reasons: ["Página 2", "Mismo precio"],
      },
    ],
    unmatched_source: [
      { source_product_id: 1010, source_name: "SOPA DEL DÍA", source_price: "99", page_name: "Pag 3", page_num: 3 },
    ],
    available_targets: [
      { product_id: 801, display_name: "CALDO TLALPEÑO (250 ml)", page_name: "Pag 1", price: "138" },
      { product_id: 802, display_name: "ENCHILADAS VERDES", page_name: "Pag 2", price: "145" },
    ],
  },
};
renderUnifyVariantsList();
assert.match(list.innerHTML, /TLALPEÑO BROTH \(250 ml\)/);
assert.match(list.innerHTML, /ENCHILADAS/);
assert.match(list.innerHTML, /SOPA DEL DÍA/);
assert.match(list.innerHTML, /value="801" selected/);
assert.match(list.innerHTML, /Pag 1 · CALDO TLALPEÑO \(250 ml\) \(\$138\)/);
assert.match(list.innerHTML, /Misma posición · 250 ml · \$138/);
assert.match(list.innerHTML, /unify-confidence-badge is-high/);
assert.match(list.innerHTML, /unify-confidence-badge is-medium/);
assert.equal(unifyConfidenceClass(40), "is-low");
assert.equal(elements.unifySummaryMeta.textContent, "1 sugerido de 3 · 1 sin pareja");
assert.equal(elements.btnApplyUnifyVariants.textContent, "Unificar 1 platillo");
assert.equal(elements.btnApplyUnifyVariants.disabled, false);
const initialCount = elements.btnApplyUnifyVariants.textContent;
const initialSummary = elements.unifySummaryMeta.textContent;

first.check.checked = false;
onUnifyVariantsListChange({ target: first.check });
assert.equal(elements.btnApplyUnifyVariants.disabled, true);
assert.equal(elements.btnApplyUnifyVariants.textContent, "Unificar 0 platillos");
const zeroDisabled = elements.btnApplyUnifyVariants.disabled;

unmatched.target.value = "802";
onUnifyVariantsListChange({ target: unmatched.target });
assert.equal(unmatched.check.checked, true);
assert.equal(elements.btnApplyUnifyVariants.textContent, "Unificar 1 platillo");

first.check.checked = true;
onUnifyVariantsListChange({ target: first.check });
second.check.checked = true;
second.target.value = "801";
const result = collectUnifyVariantsPairs();
assert.equal(result.duplicate.targetId, 801);
assert.equal(result.duplicate.targetName, "CALDO TLALPEÑO (250 ml)");

state.unifyVariants = { candidates: [], unmatched_source: [], available_targets: [] };
list.querySelectorAll = () => [];
renderUnifyVariantsList();
assert.match(list.innerHTML, /Todos los platillos de esta variante ya están unificados en la misma fila\./);
assert.equal(elements.btnApplyUnifyVariants.disabled, true);
console.log(JSON.stringify({
  initialCount,
  manualChecked: unmatched.check.checked,
  zeroDisabled,
  duplicateTarget: result.duplicate.targetId,
  summary: initialSummary,
  emptyState: true,
}));
"""
    result = run_node(script)
    assert result["manualChecked"] is True
    assert result["zeroDisabled"] is True
    assert result["duplicateTarget"] == 801
    assert result["summary"] == "1 sugerido de 3 · 1 sin pareja"
    assert result["emptyState"] is True


def test_unify_preview_uses_selected_variants(app_js):
    script = """
const assert = require("node:assert/strict");
let unifyVariantsSeq = 0;
const elements = {
  unifySourceSelect: { value: "Inglés" },
  unifyTargetSelect: { value: "U.G" },
};
const $ = (id) => elements[id];
const state = {
  activeBrand: { code: "MIVIEJOP" },
  activeMenu: "comidas",
  unifyLoading: false,
  unifyVariants: null,
  unifyVariantsError: "",
};
const calls = [];
const api = async (...args) => {
  calls.push(args);
  return {
    ok: true,
    variants: ["U.G", "Inglés"],
    candidates: [],
    unmatched_source: [],
    available_targets: [],
  };
};
const renderUnifyVariantsList = () => {};
const toast = () => {};
""" + function_source(app_js, "loadUnifyVariantsPreview") + """
(async () => {
  await loadUnifyVariantsPreview();
  assert.deepEqual(calls, [["preview_unify_variants", "MIVIEJOP", "comidas", "Inglés", "U.G"]]);
  assert.equal(state.unifyLoading, false);
  assert.deepEqual(state.unifyVariants.variants, ["U.G", "Inglés"]);
  console.log(JSON.stringify({ calls, loaded: true }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {
        "calls": [["preview_unify_variants", "MIVIEJOP", "comidas", "Inglés", "U.G"]],
        "loaded": True,
    }


def test_apply_unify_variants_sends_only_checked_pairs_and_reloads(app_js):
    functions = "\n".join(function_source(app_js, name) for name in (
        "collectUnifyVariantsPairs",
        "setUnifyVariantsBusy",
        "updateUnifyVariantsSelection",
        "applyUnifyVariants",
    ))
    script = DOM_HELPERS + functions + r"""
const selected = makeRow(1001, true, true, "801");
const unchecked = makeRow(1002, true, false, "802");
const noTarget = makeRow(1010, false, true, "");
const list = new El();
list.querySelectorAll = (selector) => selector === ".unify-row"
  ? [selected.row, unchecked.row, noTarget.row] : [];
const elements = {
  unifyList: list,
  unifySourceSelect: new El(),
  unifyTargetSelect: new El(),
  unifySelectAll: new El(),
  btnApplyUnifyVariants: new El(),
  unifyVariantsModal: new El(),
};
const $ = (id) => elements[id];
const state = {
  activeBrand: { code: "MIVIEJOP" },
  activeMenu: "comidas",
  unifyApplying: false,
  unifyLoading: false,
  unifyVariants: {
    available_targets: [
      { product_id: 801, display_name: "CALDO TLALPEÑO (250 ml)" },
      { product_id: 802, display_name: "ENCHILADAS VERDES" },
    ],
  },
};
const apiCalls = [];
const toasts = [];
const events = [];
let reloads = 0;
const api = async (method, ...args) => {
  assert.equal(elements.btnApplyUnifyVariants.disabled, true);
  assert.equal(elements.btnApplyUnifyVariants.textContent, "Unificando…");
  apiCalls.push({ method, args });
  return { ok: true, merged_count: 2, moved_prices: 1, moved_slots: 1, skipped: 0 };
};
const toast = (message, isErr = false) => {
  toasts.push({ message, isErr });
  events.push(["toast", message]);
};
const closeModal = (id) => events.push(["close", id]);
const loadMultiCategorySheet = async () => {
  reloads += 1;
  events.push(["reload"]);
};
const scheduleSheetProof = (...args) => events.push(["proof", ...args]);
(async () => {
  updateUnifyVariantsSelection();
  assert.deepEqual(collectUnifyVariantsPairs().pairs, [
    { source_product_id: 1001, target_product_id: 801 },
  ]);

  unchecked.check.checked = true;
  unchecked.target.value = "801";
  await applyUnifyVariants();
  assert.equal(apiCalls.length, 0);
  assert.match(toasts[0].message, /CALDO TLALPEÑO.*más de un platillo/);
  assert.equal(toasts[0].isErr, true);
  events.length = 0;

  unchecked.check.checked = false;
  await applyUnifyVariants();
  assert.deepEqual(apiCalls, [{
    method: "apply_unify_variants",
    args: ["MIVIEJOP", "comidas", [{ source_product_id: 1001, target_product_id: 801 }]],
  }]);
  assert.deepEqual(events, [
    ["close", "unifyVariantsModal"],
    ["toast", "2 platillos unificados en la Hoja de Cálculo"],
    ["reload"],
    ["proof", 60, true],
  ]);
  assert.equal(reloads, 1);
  assert.equal(elements.btnApplyUnifyVariants.disabled, false);
  console.log(JSON.stringify({ apiCalls, reloads, events, duplicateBlocked: true }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    result = run_node(script)
    assert result["apiCalls"][0]["method"] == "apply_unify_variants"
    assert result["apiCalls"][0]["args"][2] == [
        {"source_product_id": 1001, "target_product_id": 801}
    ]
    assert result["reloads"] == 1
    assert result["duplicateBlocked"] is True


def test_unify_variants_markup_styles_and_button_visibility(app_js):
    html = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    for element_id in (
        "btnOpenUnifyVariants",
        "unifyVariantsModal",
        "unifySourceSelect",
        "unifyTargetSelect",
        "btnApplyUnifyVariants",
    ):
        assert f'id="{element_id}"' in html

    button = re.search(r'<button[^>]*id="btnOpenUnifyVariants"[^>]*>', html)
    assert button
    assert 'class="secondary-btn"' in button.group(0)
    assert 'title="Une platillos en otro idioma con la misma fila en la Hoja de Cálculo"' in button.group(0)
    assert "hidden" in button.group(0)

    modal = html.split('id="unifyVariantsModal"', 1)[1].split("MODAL: IMPORTAR", 1)[0]
    assert 'class="modal-backdrop"' in modal
    assert 'class="modal-card modal-wide unify-variants-card"' in modal
    assert 'data-close-modal="unifyVariantsModal"' in modal
    assert "backdrop-filter" not in modal
    assert "Todos los platillos de esta variante ya están unificados en la misma fila." in app_js

    backdrop_rule = re.search(r"\.modal-backdrop\s*\{([^}]*)\}", css)
    assert backdrop_rule
    assert "backdrop-filter" not in backdrop_rule.group(1)
    unify_styles = css.split("/* Unificar platillos entre variantes / idiomas */", 1)[1].split(".modal-head {", 1)[0]
    assert "backdrop-filter" not in unify_styles
    for selector in (".unify-row {", ".unify-target-select {", ".is-high {", ".is-medium {", ".unify-empty {"):
        assert selector in unify_styles

    for function_name in ("renderCategoryPills", "loadMultiCategorySheet"):
        source = function_source(app_js, function_name)
        assert 'unifyBtn.hidden = state.categories.length < 2;' in source
    assert 'api("apply_unify_variants", state.activeBrand.code, state.activeMenu, pairs)' in app_js
    assert 'api(\n      "preview_unify_variants"' in app_js
    assert '$("unifySourceSelect").addEventListener("change", loadUnifyVariantsPreview)' in app_js
    assert '$("unifyTargetSelect").addEventListener("change", loadUnifyVariantsPreview)' in app_js
    assert '$("unifyList").addEventListener("change", onUnifyVariantsListChange)' in app_js
