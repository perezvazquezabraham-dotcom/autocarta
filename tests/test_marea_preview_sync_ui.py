"""Incidencias Marea A/B (frontend, solo app.js).

B: tras editar precios en la Hoja de Cálculo (+20 en C1:C6) y pasar a
«Vista Previa», la lista lateral se pintaba desde `state.previewRows`
(copia cargada al abrir el contexto, nunca actualizada por la hoja)
mientras el diseño sí traía los precios nuevos vía `render_preview`.
La hoja y la lista lateral son dos copias distintas en memoria
(`sheetRows` vs `previewRows`): este test vigila que toda edición de la
hoja sincronice la fila lateral por `product_price_id`, marque
`previewRowsDirty` y que `switchView('preview')` recargue desde el
backend antes de pintar si quedó sucio.

A (payload): `runExport` debe enviar los cuatro flags tal cual están las
casillas (`jpg`, `pdf_cmyk`, `tif_editable`, `include_changes_xlsx`).
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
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
    return json.loads(result.stdout.strip().splitlines()[-1])


# ------------------------------------------------------------------ sintaxis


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


# ------------------------------------------------------- B: sincronía de precios


def test_switchview_preview_reloads_dirty_rows_before_painting(app_js):
    # La lista lateral solo se pinta desde previewRows: si la hoja los dejó
    # sucios, switchView debe recargarlos ANTES de renderPreviewTable().
    source = function_source(app_js, "switchView")
    assert "reloadPreviewRowsIfDirty" in source, (
        "switchView('preview') no recarga previewRows sucios antes de pintar"
    )
    assert source.index("reloadPreviewRowsIfDirty") < source.index("renderPreviewTable();"), (
        "la recarga de previewRows debe ocurrir antes de pintar la lista"
    )
    # El diseño fresco sigue llegando después, igual que siempre.
    assert source.index("renderPreviewTable();") < source.index("await renderLiveProof();")
    # El atajo sin render (salto desde la hoja a un platillo) no recarga:
    # ese flujo ya refresca el contexto o usa la sincronía inmediata.
    assert "skipRender" in source


def test_sheet_edit_points_sync_preview_and_mark_dirty(app_js):
    # Cada camino que muta precios de la hoja debe avisar a la lista lateral.
    for name in ("noteSheetPriceEdited", "reloadPreviewRowsIfDirty"):
        function_source(app_js, name)  # deben existir como funciones propias
    assert "state.previewRowsDirty = false;" in function_source(app_js, "refreshActiveContext"), (
        "refreshActiveContext recarga previewRows del backend: debe limpiar el sucio"
    )
    assert "previewRowsDirty: false" in app_js, "falta el campo previewRowsDirty en state"
    patch = function_source(app_js, "patchSheetCellInPlace")
    assert "noteSheetPriceEdited" in patch, "la edición de celda (vía patch) no sincroniza la lista"
    bulk = function_source(app_js, "applyBulkItemsTo")
    assert "noteSheetPriceEdited" in bulk, "el lote (bulk_edit_cells/+20) no sincroniza la lista"
    formula = function_source(app_js, "applyFormulaToSelection")
    assert "noteSheetPriceEdited" in formula, "la fórmula con referencias no sincroniza la lista"


def test_scenario_marea_plus20_syncs_preview_rows(app_js):
    helpers = "\n".join(
        function_source(app_js, name)
        for name in (
            "noteSheetPriceEdited",
            "reloadPreviewRowsIfDirty",
            "patchSheetCellInPlace",
            "applyBulkItemsTo",
        )
    )
    script = """
const assert = require("node:assert/strict");
let contextSeq = 0;
// Marea antes del +20: la copia lateral (previewRows) y la de la hoja
// (entradas pricesByCat) traen los precios viejos.
const OLD = [240, 245, 220, 155, 320, 265];
const NEW = [260, 265, 240, 175, 340, 285];
const state = {
  previewRows: OLD.map((price, i) => ({ product_price_id: 101 + i, active_price: price })),
  previewRowsDirty: false,
  activeBrand: { code: "MAREA" },
  activeCategory: { code: "General" },
  activeMenu: "comidas",
};
const backendRows = NEW.map((price, i) => ({ product_price_id: 101 + i, active_price: price }));
const apiCalls = [];
let bumpContextDuringApi = false;
const api = async (...args) => {
  apiCalls.push(args);
  if (bumpContextDuringApi) contextSeq += 1; // otro refreshActiveContext tomó el turno
  return { ok: true, rows: backendRows };
};
// Stubs mínimos del DOM para patchSheetCellInPlace.
const sheetEntry = { product_price_id: 101, active_price: 240, base_price: 240 };
const resolveSheetCell = () => ({ row: {}, entry: sheetEntry, ppid: 101 });
const liveSheetCell = (td) => td;
const formatMoney = (v) => "$" + v;
const parseNumeric = (v) => (v === null || v === undefined || v === "" ? null : Number(v));
const sheetPrimaryCatCode = () => "General";
const computeRowVariationPct = () => null;
const variationPillHtml = () => "";
""" + helpers + """
(async () => {
  // 1) El +20: applyFormulaToSelection usa bulk_edit_cells + applyBulkItemsTo.
  const cells = NEW.map((price, i) => ({
    product_price_id: 101 + i,
    entry: { product_price_id: 101 + i, active_price: OLD[i], base_price: OLD[i] },
  }));
  const applied = applyBulkItemsTo(cells, NEW.map((price, i) => ({ product_price_id: 101 + i, new_price: price })));
  assert.equal(applied, 6);
  assert.deepEqual(state.previewRows.map((r) => r.active_price), NEW,
    "la lista lateral debe traer los precios nuevos apenas se edita la hoja");
  assert.equal(state.previewRowsDirty, true, "la edición debe marcar previewRows sucio");

  // 2) switchView recarga del backend antes de pintar (backend manda).
  const staleCopy = state.previewRows;
  assert.equal(await reloadPreviewRowsIfDirty(), true);
  assert.deepEqual(apiCalls[0], ["list_sheet_rows", "MAREA", "General", "comidas", null, null]);
  assert.equal(state.previewRows, backendRows, "debe reemplazar la copia por la del backend");
  assert.notEqual(state.previewRows, staleCopy);
  assert.equal(state.previewRowsDirty, false);

  // 3) Sin cambios en la hoja no hay llamada extra al backend.
  assert.equal(await reloadPreviewRowsIfDirty(), false);
  assert.equal(apiCalls.length, 1);

  // 4) Si el contexto cambió durante la recarga, la respuesta vieja se descarta.
  state.previewRowsDirty = true;
  bumpContextDuringApi = true;
  assert.equal(await reloadPreviewRowsIfDirty(), false);
  assert.equal(state.previewRows, backendRows, "respuesta de otro contexto no debe pisar la lista");
  assert.equal(state.previewRowsDirty, true, "sigue sucio: se reintentará al entrar a Vista Previa");
  bumpContextDuringApi = false;

  // 5) Edición directa de una celda (patch optimista) también sincroniza.
  const td = { textContent: "", classList: { toggle() {} }, closest: () => null };
  state.previewRows = [{ product_price_id: 101, active_price: 240 }];
  patchSheetCellInPlace(td, 0, 0, 300);
  assert.equal(sheetEntry.active_price, 300);
  assert.equal(state.previewRows[0].active_price, 300, "la celda editada debe reflejarse en la lista");
  assert.equal(state.previewRowsDirty, true);
  console.log(JSON.stringify({ plus20: NEW, apiCalls: apiCalls.length }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    result = run_node(script)
    assert result["plus20"] == [260, 265, 240, 175, 340, 285]
    assert result["apiCalls"] == 2  # recarga válida + intento descartado por contexto


# ------------------------------------------------------------- A: payload export


def test_formats_payload_maps_the_four_checkboxes(app_js):
    run_export = function_source(app_js, "runExport")
    assert 'const wantJpg = $("expFmtJpg").checked;' in run_export
    assert 'const wantPdf = $("expFmtPdf").checked;' in run_export
    assert 'const wantTif = $("expFmtTif").checked;' in run_export
    assert 'Boolean($("expIncludeChangesXlsx") && $("expIncludeChangesXlsx").checked)' in run_export
    for flag, var in (
        ("jpg:", "wantJpg"),
        ("pdf_cmyk:", "wantPdf"),
        ("tif_editable:", "wantTif"),
        ("include_changes_xlsx:", "includeXlsx"),
    ):
        assert re.search(rf"{re.escape(flag)}\s*{var}\b", run_export), f"payload sin {flag} {var}"
    assert 'api(\n        "export_formats",' in run_export or '"export_formats"' in run_export


def test_formats_payload_with_all_four_checked_sends_four_flags(app_js):
    start = app_js.index("const formatsPayload = {")
    end = app_js.index("\n      };", start) + len("\n      };")
    literal = app_js[start:end]
    script = """
const assert = require("node:assert/strict");
const wantJpg = true, wantPdf = true, wantTif = true, includeXlsx = true;
const forceMissingFonts = false, missingFonts = [];
const organizeByMenu = false, oddEvenMode = "default", bleedMm = 0, perPagePdf = false;
const pageSlugs = null, chosenOutputDir = "/salida", chosenOutputFile = null;
const customFilename = "Marea_General_Pag_1", openFolder = false;
const $ = () => ({ checked: true, value: "flate" });
""" + literal + """
assert.deepEqual(
  [formatsPayload.jpg, formatsPayload.pdf_cmyk, formatsPayload.tif_editable, formatsPayload.include_changes_xlsx],
  [true, true, true, true],
  "con las 4 casillas marcadas el payload debe enviar los 4 formatos",
);
console.log(JSON.stringify({
  jpg: formatsPayload.jpg,
  pdf_cmyk: formatsPayload.pdf_cmyk,
  tif_editable: formatsPayload.tif_editable,
  include_changes_xlsx: formatsPayload.include_changes_xlsx,
}));
"""
    assert run_node(script) == {
        "jpg": True,
        "pdf_cmyk": True,
        "tif_editable": True,
        "include_changes_xlsx": True,
    }
