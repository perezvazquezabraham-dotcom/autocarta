"""Ola 2B (UI Excel: ambiguas, procedencia, outliers, P2) + Ola 4A (caché JS).

Verifica, sin abrir la app, que app.js/index.html traen:
- la pantalla "Requieren tu decisión" con ambiguous_resolutions,
- outliers desmarcados por defecto y con confirm_outlier explícito,
- procedencia de columna (sheet_meta) y filas sin precio omitidas,
- avisos si el backend rechaza outliers/cruces al aplicar,
- P2: la casilla "sin subcarpeta" desmarcada que solo manda flat_output
  si el usuario la marca,
- R1: api() anota sheetPriceRev antes del await y solo guarda la imagen
  si la revisión no cambió (un render tardío ya no envenena la caché),
- R2: mutadores de ligas/porciones invalidan la caché, sheetPriceRev va
  en lastSheetProofKey y el toggle usa la clave categoría:slug.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "autocarta" / "webview_app"
APP_JS = WEB / "app.js"
INDEX_HTML = WEB / "index.html"
STYLES_CSS = WEB / "styles.css"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

NEW_INVALIDATORS = [
    "save_portion_edit",
    "reset_dish_portions",
    "move_link_group",
    "move_link_pair",
    "move_link_price_x",
    "undo_link_move",
    "redo_link_move",
    "align_prices_to_dishes",
]


@pytest.fixture(scope="module")
def app_js():
    return APP_JS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def index_html():
    return INDEX_HTML.read_text(encoding="utf-8")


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


# --------------------------------------------------------------------------- #
# Ola 4A — caché JS                                                           #
# --------------------------------------------------------------------------- #

def test_proof_invalidating_methods_cover_link_and_portion_mutators(app_js):
    match = re.search(
        r"const PROOF_INVALIDATING_METHODS = new Set\(\[([\s\S]*?)\]\);", app_js)
    assert match, "Falta PROOF_INVALIDATING_METHODS"
    for method in NEW_INVALIDATORS:
        assert f'"{method}"' in match.group(1), f"{method} no invalida la caché"
    for method in ("edit_cell", "bulk_adjust", "undo_last_batch"):
        assert f'"{method}"' in match.group(1), f"se perdió {method}"


def test_api_captures_revision_before_await_and_guards_saving(app_js):
    api_src = function_source(app_js, "api")
    capture = api_src.index("const reqRev = sheetPriceRev;")
    await_at = api_src.index("await fn(")
    assert capture < await_at, "sheetPriceRev debe anotarse ANTES del await"
    assert "reqRev === sheetPriceRev" in api_src, (
        "api() debe guardar el render solo si la revisión no cambió"
    )
    assert 'method === "render_preview"' in api_src
    assert "proofPreviewPageKey(args[1], args[2])" in api_src


def test_sheet_proof_keys_include_price_revision(app_js):
    render_src = function_source(app_js, "renderSheetProof")
    assert "sheetPriceRev" in render_src, (
        "el panel de Hoja debe invalidarse solo al cambiar sheetPriceRev"
    )
    key_line = next(
        line for line in render_src.splitlines() if "const key = JSON.stringify" in line
    )
    assert "sheetPriceRev" in key_line
    toggle_src = function_source(app_js, "setSheetProofOriginal")
    assert "sheetPriceRev" in toggle_src, (
        "lastSheetProofKey del toggle de Hoja debe llevar sheetPriceRev"
    )


def test_preview_toggle_uses_same_page_key_helper(app_js):
    helper = function_source(app_js, "proofPreviewPageKey")
    assert "${catCode}:${pageSlug}" in helper
    toggle_src = function_source(app_js, "setShowOriginal")
    assert "proofPreviewPageKey(state.activeCategory" in toggle_src
    assert "proofImageKey(state.activeTemplate.id, state.activePage.slug" not in toggle_src, (
        "el toggle buscaba solo el slug y nunca acertaba la caché"
    )
    sheet_toggle_src = function_source(app_js, "setSheetProofOriginal")
    assert "proofPreviewPageKey(meta.catCode, meta.page_slug)" in sheet_toggle_src
    assert app_js.count("proofPreviewPageKey(") >= 4


def test_link_mutators_still_wired(app_js):
    # Los métodos nuevos existen en el puente JS (no son nombres inventados).
    for method in NEW_INVALIDATORS[:4] + NEW_INVALIDATORS[6:]:
        assert f'api("{method}"' in app_js or f'api("{method}",' in app_js, method


def test_late_render_no_longer_poisons_proof_cache(app_js):
    invalidators = re.search(
        r"const PROOF_INVALIDATING_METHODS = new Set\(\[[\s\S]*?\]\);", app_js)
    assert invalidators, "Falta PROOF_INVALIDATING_METHODS"
    helpers = "\n".join(
        function_source(app_js, name)
        for name in (
            "proofPreviewPageKey",
            "proofImageKey",
            "clearProofImageCache",
            "rememberProofImage",
            "cachedProofImage",
            "api",
        )
    )
    script = (
        '"use strict";\n'
        'const assert = require("node:assert/strict");\n'
        "let sheetPriceRev = 0;\n"
        'let lastSheetProofKey = "";\n'
        "const proofImageCache = new Map();\n"
        "const PROOF_IMAGE_CACHE_LIMIT = 24;\n"
        "const PROOF_IMAGE_CACHE_MAX_CHARS = 48000000;\n"
        "let proofImageCacheChars = 0;\n"
        + invalidators.group(0)
        + "\nfunction hasBridge() { return true; }\n"
        + 'let imageToReturn = "data:vieja";\n'
        + "let releaseGate;\n"
        + "const gate = new Promise((resolve) => { releaseGate = resolve; });\n"
        + "globalThis.window = { pywebview: { api: {\n"
        + "  render_preview: async () => { await gate; return { ok: true, image_data_uri: imageToReturn }; },\n"
        + "  edit_cell: async () => ({ ok: true }),\n"
        + "} } };\n"
        + helpers
        + """
(async () => {
  const late = api("render_preview", 7, "desayunos", "pag-1", false, null, false);
  await new Promise((resolve) => setImmediate(resolve));
  const mut = await api("edit_cell");
  assert.equal(mut.ok, true);
  releaseGate();
  await late;
  const staleKey = proofImageKey(7, proofPreviewPageKey("desayunos", "pag-1"), null, false);
  assert.equal(cachedProofImage(staleKey), null, "el render tardío envenenó la caché");
  imageToReturn = "data:nueva";
  const fresh = await api("render_preview", 7, "desayunos", "pag-1", false, null, false);
  assert.equal(fresh.ok, true);
  const freshKey = proofImageKey(7, proofPreviewPageKey("desayunos", "pag-1"), null, false);
  assert.equal(cachedProofImage(freshKey), "data:nueva", "el render fresco sí debe guardarse");
  process.stdout.write(JSON.stringify({ ok: true, poisoned: false, freshCached: true }));
})().catch((err) => { console.error(err); process.exit(1); });
"""
    )
    assert run_node(script) == {"ok": True, "poisoned": False, "freshCached": True}


# --------------------------------------------------------------------------- #
# Ola 2B — pantalla de Sincronizar Excel                                      #
# --------------------------------------------------------------------------- #

def test_ambiguous_section_and_kpi_rendered(app_js):
    render_src = function_source(app_js, "renderExcelSyncResults")
    assert "ambiguous_matches" in render_src
    assert "ambiguous_count" in render_src or "ambiguousCount" in render_src
    assert "Requieren tu decisión" in render_src
    assert "is-warning" in render_src
    assert "Dejar sin cambiar" in render_src
    assert "data-esync-ambiguous" in render_src
    assert "excelAmbiguousReasonText(item.reason)" in render_src
    for text in ("Tamaño/porción distinta", "Fila duplicada", "Empate entre platillos"):
        found = text in app_js
        assert found, f"Falta el motivo legible: {text}"
    # Cada opción muestra catálogo vs precio actual → Excel.
    assert "cand.current_price" in render_src
    assert "cand.excel_price" in render_src
    assert "excelAmbiguousKey(item)" in render_src


def test_ambiguous_resolutions_payload_matches_backend_contract(app_js):
    build_src = function_source(app_js, "buildExcelSyncDecisions")
    assert "ambiguous_resolutions" in build_src
    # Claves exactas que acepta _ambiguous_resolution_updates en excel_sync.py.
    for key in ("row_id:", "excel_name:", "sheet_name:", "row_num:", "product_id:", "excel_price:"):
        assert key in build_src, f"buildExcelSyncDecisions no manda {key}"
    assert "preview.ambiguous_matches" in build_src
    change_src = function_source(app_js, "onAuditBodyChange")
    assert "data-esync-ambiguous" in change_src
    assert "ambiguousResolutions.set" in change_src


def test_outlier_rows_unchecked_until_explicitly_confirmed(app_js):
    render_src = function_source(app_js, "renderExcelSyncResults")
    assert "is_outlier" in app_js
    assert "Cambio extremo — confirma manualmente" in render_src
    assert "data-esync-outlier-confirm" in render_src
    assert "excelIsOutlierMatch(m)" in render_src
    build_src = function_source(app_js, "buildExcelSyncDecisions")
    assert "confirm_outlier = true" in build_src
    assert "excelOutlierConfirmed(es, m.product_id)" in build_src
    change_src = function_source(app_js, "onAuditBodyChange")
    assert "data-esync-outlier-confirm" in change_src
    assert "confirmedOutliers" in change_src


def test_excel_name_and_portion_shown_next_to_catalog_name(app_js):
    render_src = function_source(app_js, "renderExcelSyncResults")
    assert "En el Excel:" in render_src
    assert "m.excel_name" in render_src
    assert "m.portion" in render_src
    assert "excelPriceChangeText" in render_src


def test_sheet_provenance_and_excluded_rows_visible(app_js):
    render_src = function_source(app_js, "renderExcelSyncResults")
    assert "sheet_meta" in render_src
    assert "price_col_header" in render_src
    assert "column_source" in render_src
    assert "needs_confirmation" in render_src
    assert "Columna detectada automáticamente — verifica antes de aplicar" in app_js
    assert "excluded_no_price_count" in render_src
    assert "filas sin precio válido omitidas" in render_src
    chips_src = function_source(app_js, "renderExcelSync")
    assert "price_col_header" in chips_src
    assert "needs_confirmation" in chips_src


def test_apply_button_and_rejection_notices(app_js):
    render_src = function_source(app_js, "renderExcelSyncResults")
    assert "counts.ambiguous" in render_src
    apply_src = function_source(app_js, "excelSyncApply")
    assert "counts.ambiguous" in apply_src
    assert "rejected_outliers" in apply_src
    assert "rejected_ambiguous_resolutions" in apply_src
    counts_src = function_source(app_js, "excelSyncDecisionCounts")
    assert "ambiguous" in counts_src
    assert "priceUpdates" in counts_src


def test_excel_decisions_behave_in_node(app_js):
    helpers = "\n".join(
        function_source(app_js, name)
        for name in (
            "excelAmbiguousKey",
            "excelIsOutlierMatch",
            "excelOutlierConfirmed",
            "buildExcelSyncDecisions",
        )
    )
    script = (
        '"use strict";\n'
        'const assert = require("node:assert/strict");\n'
        + helpers
        + """
const preview = {
  available_pages: [],
  to_remove_candidates: [],
  to_add_candidates: [],
  matched: [
    { product_id: 1, excel_price: 110, price_differs: true,
      price_changes: [{ price_label: "default", current_price: 90, excel_price: 110 }] },
    { product_id: 2, display_name: "Mole", excel_name: "Mole chico", excel_price: 9,
      price_differs: true, is_outlier: true,
      price_changes: [{ price_label: "default", current_price: 90, excel_price: 9, is_outlier: true }] },
  ],
  ambiguous_matches: [{
    row_id: "Comidas:5", sheet_name: "Comidas", row_num: 5,
    excel_name: "Sopa grande", excel_price: 120, reason: "portion_mismatch",
    candidates: [
      { product_id: 9, display_name: "Sopa", portion: "chica", current_price: 100, excel_price: 120 },
      { product_id: 10, display_name: "Sopa grande", current_price: 130, excel_price: 120 },
    ],
  }],
};
function makeEs() {
  return {
    preview, removals: new Set(), additions: new Map(),
    ambiguousResolutions: new Map(), confirmedOutliers: new Set(), priceUpdate: true,
  };
}
let es = makeEs();
let decisions = buildExcelSyncDecisions(es);
assert.deepEqual(decisions.price_updates.map((u) => u.product_id), [1],
  "sin confirmar, el outlier no debe salir aunque el botón general esté marcado");
assert.deepEqual(decisions.ambiguous_resolutions, []);
es.confirmedOutliers.add("2");
es.ambiguousResolutions.set("Comidas:5", "9");
decisions = buildExcelSyncDecisions(es);
assert.deepEqual(decisions.price_updates.map((u) => u.product_id), [1, 2]);
assert.equal(decisions.price_updates[1].confirm_outlier, true);
assert.deepEqual(decisions.ambiguous_resolutions, [{
  row_id: "Comidas:5", excel_name: "Sopa grande", sheet_name: "Comidas",
  row_num: 5, product_id: 9, excel_price: 120,
}]);
es.priceUpdate = false;
decisions = buildExcelSyncDecisions(es);
assert.deepEqual(decisions.price_updates.map((u) => u.product_id), [2],
  "confirmado a mano, el outlier sale aunque el botón general esté apagado");
process.stdout.write(JSON.stringify({ ok: true }));
"""
    )
    assert run_node(script) == {"ok": True}


# --------------------------------------------------------------------------- #
# Ola 2B — P2: carpeta destino con subcarpeta de fecha/hora                   #
# --------------------------------------------------------------------------- #

def test_flat_output_checkbox_unchecked_and_only_sent_when_marked(app_js, index_html):
    assert 'id="expFlatOutput"' in index_html
    tag = re.search(r'<input type="checkbox" id="expFlatOutput"([^>]*)>', index_html)
    assert tag, "Falta la casilla expFlatOutput"
    assert "checked" not in tag.group(1), "P2 debe venir desmarcada por defecto"
    assert "Guardar directo en esa carpeta (sin subcarpeta)" in index_html
    assert "subcarpeta con la fecha y la hora corta" in index_html
    run_src = function_source(app_js, "runExport")
    assert "expFlatOutput" in run_src
    assert "flat_output: true" not in run_src, (
        "ya no se manda plano siempre: solo si el usuario lo marca"
    )
    assert "flat_output = true" in run_src
    assert "$(\"expFlatOutput\")" in run_src


def test_new_esync_styles_exist():
    css = STYLES_CSS.read_text(encoding="utf-8")
    for cls in (
        ".esync-confirm-tag",
        ".esync-price-source",
        ".esync-meta-line",
        ".esync-kpi.is-warning",
        ".esync-row.is-outlier",
        ".esync-outlier-confirm",
        ".esync-ambiguous-pick",
    ):
        assert cls in css, f"Falta el estilo {cls}"
