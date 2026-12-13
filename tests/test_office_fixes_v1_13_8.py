"""Regresiones v1.13.8 · arreglos de oficina de la interfaz (app.js).

Cubre los cuatro fallos reportados trabajando con cartas reales:

1. La columna bloqueada se llamaba "B · Actual" y confundía con el precio del Excel:
   ahora dice "B · Original" (se lee "precio escaneado del original").
2. Vista previa vieja tipo "Canilla": al guardar un precio, la página ya renderizada
   seguía en la caché local y al apagar "Original" volvía la imagen de antes.
3. "Pag 3" reordenaba filas o escribía el precio en otro platillo cuando se cambiaba
   de celda muy rápido: ahora las respuestas viejas se descartan y el guardado se
   escribe por identidad (`product_price_id`), no por número de fila.
4. Importar carpeta con Puebla y Teziutlán aplicaba un solo Excel sobre "General" y
   mezclaba precios: ahora `variant_name` viaja en cada diseño y el Excel queda manual.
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
STYLES_CSS = ROOT / "autocarta" / "webview_app" / "styles.css"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PRICE_MUTATING_METHODS = (
    "edit_cell",
    "apply_cell_updates",
    "bulk_edit_cells",
    "fill_down_cells",
    "apply_paste",
    "bulk_adjust",
    "undo_last_batch",
    "redo_last_batch",
    "update_global_complement_price",
)


@pytest.fixture(scope="module")
def app_js():
    return APP_JS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def styles_css():
    return STYLES_CSS.read_text(encoding="utf-8")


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


# ---------------------------------------------------------------- 1. encabezado

def test_locked_column_header_says_original(app_js, styles_css):
    assert "B · Original" in app_js
    assert "B · Actual" not in app_js
    assert "B Original" in app_js  # comentario del ancho de columnas
    assert "Columna Actual" not in styles_css
    assert "Columna Original" in styles_css


# ---------------------------------------------------- 2. caché de imagen previa

def test_proof_cache_wired_to_price_revision(app_js):
    key_src = function_source(app_js, "proofImageKey")
    assert "sheetPriceRev" in key_src
    assert "let sheetPriceRev = 0;" in app_js

    clear_src = function_source(app_js, "clearProofImageCache")
    for needle in (
        "proofImageCache.clear()",
        "proofImageCacheChars = 0",
        'lastSheetProofKey = ""',
        "sheetPriceRev += 1",
    ):
        assert needle in clear_src, needle

    api_src = function_source(app_js, "api")
    assert "PROOF_INVALIDATING_METHODS.has(method)" in api_src
    # v1.25.1: invalidación selectiva por página (con onlyPageKey) o total
    # (undefined); sheetPriceRev sube en ambas ramas de clearProofImageCache.
    assert "clearProofImageCache(onlyPageKey || undefined)" in api_src
    for method in PRICE_MUTATING_METHODS:
        assert f'"{method}"' in app_js, method

    original_src = function_source(app_js, "setSheetProofOriginal")
    assert "cachedProofImage(proofImageKey(" in original_src


def test_pre_edit_frame_cannot_be_served_after_price_change(app_js):
    script = """
const assert = require("node:assert/strict");
const proofImageCache = new Map();
const PROOF_IMAGE_CACHE_LIMIT = 24;
const PROOF_IMAGE_CACHE_MAX_CHARS = 48000000;
let proofImageCacheChars = 0;
let sheetPriceRev = 0;
let lastSheetProofKey = "";
""" + "\n".join(function_source(app_js, name) for name in (
    "proofImageKey",
    "rememberProofImage",
    "cachedProofImage",
    "clearProofImageCache",
)) + """
const before = proofImageKey(7, "Canilla:pag3", null, false);
rememberProofImage(before, "data:precio-viejo");
assert.equal(cachedProofImage(before), "data:precio-viejo");
// Guardar un precio invalida todo lo renderizado antes del cambio.
clearProofImageCache();
assert.equal(sheetPriceRev, 1);
assert.equal(lastSheetProofKey, "");
assert.equal(proofImageCache.size, 0);
assert.equal(cachedProofImage(before), null);
const after = proofImageKey(7, "Canilla:pag3", null, false);
assert.notEqual(after, before);
// La misma página vuelve a renderizar y sí se cachea con la revisión nueva.
rememberProofImage(after, "data:precio-nuevo");
assert.equal(cachedProofImage(after), "data:precio-nuevo");
assert.equal(cachedProofImage(before), null);
console.log(JSON.stringify({ rev: sheetPriceRev, staleServed: false }));
"""
    assert run_node(script) == {"rev": 1, "staleServed": False}


# ------------------------------------- 3. secuencia de carga y guardado por identidad

def test_sheet_load_uses_sequence_and_identity_patching(app_js):
    load_src = function_source(app_js, "loadMultiCategorySheet")
    assert "sheetLoadSeq" in load_src
    assert "if (seq !== state.sheetLoadSeq) return;" in load_src
    assert "toast(" in load_src  # una categoría caída aborta con aviso

    assert "function resolveSheetCell(" in app_js
    assert "function liveSheetCell(" in app_js

    patch_src = function_source(app_js, "patchSheetCellInPlace")
    assert "resolveSheetCell(td, r, c)" in patch_src
    assert "liveSheetCell(td, ppid)" in patch_src

    restore_src = function_source(app_js, "restoreSheetCellInPlace")
    assert "resolveSheetCell(td, r, c)" in restore_src

    cells_src = function_source(app_js, "patchSheetCellsInPlace")
    assert "data-ppid=" in cells_src
    assert "cell.ppid" in cells_src

    edit_src = function_source(app_js, "startInlineSheetEdit")
    assert "const anchor = resolveSheetCell(td, r, c);" in edit_src
    assert "nextVisibleSheetRow(anchorR)" in edit_src

    sort_src = function_source(app_js, "compareSheetRows")
    assert "a.product_id" in sort_src and "b.product_id" in sort_src


def test_stale_load_response_is_discarded(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "pageNumberFromName",
    "sheetJumpMetaForRow",
    "compareSheetRows",
    "loadMultiCategorySheet",
)) + """
const row = (product_id, display_name, page_name) => ({
  product_id,
  product_price_id: product_id * 10,
  display_name,
  price_label: "$49",
  portion: null,
  section: "General",
  page_name,
  page_number: null,
  visual_order: 1,
  template_id: 1,
  page_slug: page_name ? "pag1" : null,
  slot_id: product_id,
  menu_type: "comidas",
  base_price: 49,
  active_price: 49,
});
const state = {
  activeBrand: { code: "UG" },
  activeCategory: { code: "UG" },
  activeMenu: "comidas",
  categories: [{ code: "UG" }],
  sheetRows: [],
  sheetLoadSeq: 0,
};
let query = "vieja";
const $ = () => ({ value: query });
let renders = 0;
const renderSheetGrid = () => { renders += 1; };
const pending = [];
const api = () => new Promise((resolve) => pending.push(resolve));
const toasts = [];
const toast = (msg) => toasts.push(msg);
(async () => {
  const oldLoad = loadMultiCategorySheet();
  query = "nueva";
  const newLoad = loadMultiCategorySheet();
  assert.equal(pending.length, 2);
  // La consulta nueva responde primero; la vieja llega después y debe descartarse.
  pending[1]({ ok: true, rows: [row(2, "Nueva", "Pag 2")] });
  await newLoad;
  assert.deepEqual(state.sheetRows.map((item) => item.product_id), [2]);
  pending[0]({ ok: true, rows: [row(1, "Vieja", "Pag 1")] });
  await oldLoad;
  assert.deepEqual(state.sheetRows.map((item) => item.product_id), [2]);

  // Una categoría que falla aborta el rebuild: no se deja la tabla a medias.
  const rendersBefore = renders;
  const failedLoad = loadMultiCategorySheet();
  pending[2]({ ok: false, error: "sin datos" });
  await failedLoad;
  assert.deepEqual(state.sheetRows.map((item) => item.product_id), [2]);
  assert.equal(renders, rendersBefore);
  assert.equal(toasts.length, 1);
  console.log(JSON.stringify({ rows: state.sheetRows.map((item) => item.product_id), renders }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {"rows": [2], "renders": 1}


def test_cell_patch_follows_product_price_id_after_reorder(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "resolveSheetCell",
    "liveSheetCell",
    "patchSheetCellInPlace",
)) + """
const parseNumeric = (value) => (value === null || value === undefined || value === "" ? null : Number(value));
const formatMoney = (value) => `$${value}`;
const sheetPrimaryCatCode = () => "UG";
const computeRowVariationPct = () => null;
const variationPillHtml = () => "<span>0%</span>";
const price = (ppid, value) => ({ product_price_id: ppid, active_price: value, base_price: 10 });
const state = {
  categories: [{ code: "UG" }],
  // Tras un re-render la fila 0 es otro platillo: r/c ya no son confiables.
  sheetRows: [
    { product_id: 2, pricesByCat: { UG: price(200, 20) } },
    { product_id: 1, pricesByCat: { UG: price(100, 20) } },
  ],
};
const makeTd = (dataset) => {
  const classes = [];
  return {
    dataset,
    isConnected: true,
    textContent: "",
    classes,
    classList: { toggle: (name, on) => { if (on) classes.push(name); } },
    closest: () => ({ querySelector: () => null }),
  };
};
// La celda editada era el platillo 100, que ahora vive en la fila 1.
const td = makeTd({ ppid: "100", cat: "UG", r: "0", c: "0" });
patchSheetCellInPlace(td, 0, 0, 99);
assert.equal(state.sheetRows[1].pricesByCat.UG.active_price, 99);
assert.equal(state.sheetRows[0].pricesByCat.UG.active_price, 20);
assert.equal(td.textContent, "$99");
// Sin product_price_id se cae a r/c (compatibilidad con celdas sin liga).
const legacy = makeTd({ cat: "UG", r: "1", c: "0" });
patchSheetCellInPlace(legacy, 1, 0, 55);
assert.equal(state.sheetRows[1].pricesByCat.UG.active_price, 55);
assert.equal(legacy.textContent, "$55");
console.log(JSON.stringify({ moved: state.sheetRows[0].pricesByCat.UG.active_price, target: 55 }));
"""
    assert run_node(script) == {"moved": 20, "target": 55}


def test_sheet_sort_ties_break_on_product_id(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "pageNumberFromName",
    "sheetJumpMetaForRow",
    "compareSheetRows",
)) + """
const makeRow = (product_id) => ({
  product_id,
  product_price_id: product_id * 10,
  display_name: "Tacos",
  price_label: "",
  portion: null,
  section: "General",
  page_name: "Pag 3",
  page_number: 3,
  visual_order: 1,
  template_id: 1,
  page_slug: "pag3",
  slot_id: 1,
  menu_type: "comidas",
  base_price: 49,
  active_price: 49,
  metaByCat: { UG: { template_id: 1, page_slug: "pag3", page_name: "Pag 3", page_number: 3, visual_order: 1 } },
});
const state = { activeCategory: { code: "UG" }, categories: [{ code: "UG" }], activeMenu: "comidas" };
const a = makeRow(15);
const b = makeRow(14);
const first = [a, b].sort(compareSheetRows).map((row) => row.product_id);
const second = [b, a].sort(compareSheetRows).map((row) => row.product_id);
assert.deepEqual(first, [14, 15]);
assert.deepEqual(second, [14, 15]);
console.log(JSON.stringify({ first, second }));
"""
    assert run_node(script) == {"first": [14, 15], "second": [14, 15]}


# ---------------------------------------------- 4. variantes en importar carpeta

def test_variant_name_wired_in_folder_import(app_js, styles_css):
    pick_src = function_source(app_js, "pickProjectFolder")
    assert "row.variant_name = design.variant_name || null" in pick_src
    assert "Array.isArray(scan.variants)" in pick_src
    assert "variants.length <= 1" in pick_src

    commit_src = function_source(app_js, "commitDesignImportBatch")
    assert "variant_name: row.variant_name || null" in commit_src

    render_src = function_source(app_js, "renderDesignFileList")
    assert "escapeHtml(row.variant_name)" in render_src
    assert "design-variant-pill" in render_src
    assert ".design-variant-pill" in styles_css

    row_src = function_source(app_js, "buildDesignFileRow")
    assert "variant_name: null" in row_src


def test_multi_variant_folder_never_auto_applies_single_excel(app_js):
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "buildDesignFileRow",
    "pickProjectFolder",
)) + """
const startOfFile = (path) => String(path).split(/[\\\\/]/).pop();
const state = { pickedDesignFiles: [], autoDetectedXlsxList: [], analysisJobId: "job-1" };
let analysisPollToken = 0;
let xlsxPicked = [];
const setPickedXlsxFile = async (path) => { xlsxPicked.push(path); };
const renderAutoXlsxList = () => {};
const renderDesignFileList = () => {};
const renderDesignMenuTable = () => {};
const updateImportChrome = () => {};
const runDesignAnalysis = async () => {};
const toast = () => {};
const $ = () => null;
let scanResult = null;
const withNativePicker = async () => ({ ok: true, path: "C:/cartas" });
const api = async () => scanResult;
(async () => {
  scanResult = {
    ok: true,
    suggested_brand: "Cartas",
    designs: [
      { file_path: "C:/cartas/Puebla/carta.psd", variant_name: "Puebla" },
      { file_path: "C:/cartas/Teziutlan/carta.psd", variant_name: "Teziutlan" },
    ],
    xlsx: [{ file_path: "C:/cartas/precios.xlsx" }],
    variants: [{ name: "Puebla" }, { name: "Teziutlan" }],
  };
  await pickProjectFolder();
  assert.deepEqual(state.pickedDesignFiles.map((row) => row.variant_name), ["Puebla", "Teziutlan"]);
  // Dos variantes: el Excel NO se auto-aplica (mezclaria precios de sucursales).
  assert.deepEqual(xlsxPicked, []);
  assert.deepEqual(state.autoDetectedXlsxList, ["C:/cartas/precios.xlsx"]);

  // Una sola variante: el Excel si se auto-selecciona como antes.
  scanResult = { ...scanResult, variants: [] };
  await pickProjectFolder();
  assert.deepEqual(xlsxPicked, ["C:/cartas/precios.xlsx"]);
  console.log(JSON.stringify({ variants: state.pickedDesignFiles.map((row) => row.variant_name), autoPicked: xlsxPicked.length }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {"variants": ["Puebla", "Teziutlan"], "autoPicked": 1}
