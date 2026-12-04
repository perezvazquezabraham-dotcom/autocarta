"""Mejoras de UI: rectángulo del producto en la vista previa de la Hoja,
botón g/ml en la tabla de la Hoja y toggle real de Guías de corte en Exportar.

Contrato (no romper el CSS/IDs de los tests previos):
- `#sheetLinksOverlay` vive dentro de `#sheetProofPaper` y se pinta con las
  cajas normalizadas de `get_page_link_groups`, cacheadas por página.
- El botón `g/ml` de cada fila abre el mismo popover de gramaje de Vista Previa
  y refresca la fila y la vista previa lateral al guardar.
- `drawExportPreviewCanvas()` dibuja el marco de corte y el margen de
  seguridad SIEMPRE que "Guías de corte" esté marcado (aunque sea JPG/TIF sin
  sangría) y no dibuja ninguna guía cuando está desmarcado.
"""

import os
import re
import shutil
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "autocarta", "webview_app")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _read(name):
    with open(os.path.join(APP, name), "r", encoding="utf-8") as fh:
        return fh.read()


def _block(source, start, end):
    lo = source.index(start)
    hi = source.index(end, lo)
    return source[lo:hi]


def _function_block(js, name):
    match = re.search(
        rf"^  function {re.escape(name)}\([^\n]*\) \{{[\s\S]*?^  \}}$",
        js,
        re.MULTILINE,
    )
    assert match, f"No se encontró la función {name}"
    return match.group(0)


def test_sheet_links_overlay_markup_and_styles():
    html = _read("index.html")
    paper = _block(html, 'id="sheetProofPaper"', 'id="sheetProofEmpty"')
    assert '<div id="sheetLinksOverlay" class="sheet-links-overlay" aria-hidden="true"></div>' in paper

    css = _read("styles.css")
    overlay = _block(css, ".sheet-links-overlay {", "}")
    assert "position: absolute;" in overlay
    assert "inset: 0;" in overlay
    assert "pointer-events: none;" in overlay
    box = _block(css, ".sheet-link-box {", "}")
    assert "border: 1.5px dashed" in box
    assert "1.5px solid #17211D" in _block(css, ".sheet-link-corner {", "}")
    for corner in ("is-tl", "is-tr", "is-bl", "is-br"):
        assert f".sheet-link-corner.{corner}" in css
    assert ".sheet-link-baseline {" in css


def test_sheet_links_overlay_loads_caches_and_paints_selected_product():
    js = _read("app.js")
    assert "const sheetLinkGroupsCache = new Map();" in js
    req = _block(js, "  function requestSheetLinksOverlay(meta) {", "  async function loadSheetProofGuides")
    assert 'api("get_page_link_groups", meta.template_id, meta.page_slug)' in req
    assert "sheetLinkGroupsCache.get(key)" in req
    assert "sheetLinkGroupsCache.set(key, res)" in req

    paint = _block(js, "  function paintSheetLinksOverlay(payload) {", "  function requestSheetLinksOverlay")
    for token in (
        "pair.dish_box", "pair.price_box", "pair.baseline_y",
        '"sheet-link-box"', "sheet-link-corner", "sheet-link-baseline",
        "left * 100", "top * 100", "width", "height",
    ):
        assert token in paint, f"falta {token} en paintSheetLinksOverlay"
    # Unión de la caja del plato con la del precio, o solo precio si no hay plato.
    assert "Math.min(...boxes.map((b) => Number(b.x)))" in paint
    assert "Math.max(...boxes.map((b) => Number(b.x) + Number(b.w)))" in paint

    proof = _block(js, "  async function renderSheetProof(", "  function compareSheetRows")
    assert "requestSheetLinksOverlay(meta);" in proof
    assert proof.count("requestSheetLinksOverlay(meta);") >= 2  # caché y tras pintar la imagen
    assert "clearSheetLinksOverlay();" in proof
    close = _block(js, "  function setSheetProofOpen(open) {", "  function scheduleSheetProof")
    assert "clearSheetLinksOverlay();" in close


def test_sheet_portion_button_reuses_the_preview_editor_flow():
    js = _read("app.js")
    grid = _block(js, "  function renderSheetGrid() {", "  async function jumpFromSheetToDish")
    assert "sheetPortionTriggerHtml(row)" in grid
    assert 'tr.querySelector(".sheet-portion-btn")' in grid
    assert "openPortionPopover(sheetPortionBtn, row);" in grid
    assert "function sheetPortionTriggerHtml(row)" in js
    assert 'class="portion-chip-btn sheet-portion-btn' in js
    assert 'title="Cambiar gramaje / porción (g/ml)"' in js

    popover = _block(js, "  async function openPortionPopover(", "  function scheduleLiveProofRefresh")
    assert popover.count("scheduleSheetProof(0, true);") == 2  # aplicar y restaurar

    css = _read("styles.css")
    button = _block(css, ".sheet-portion-btn {", "}")
    assert "flex: 0 0 auto;" in button
    assert "height: 16px;" in button


def test_export_guides_toggle_gates_every_guide():
    js = _read("app.js")
    draw = _block(js, "  function drawExportPreviewCanvas() {", "  async function exportPreviewLoadImage")
    assert 'const showGuides = !$("exportPreviewShowGuides") || $("exportPreviewShowGuides").checked;' in draw
    assert "drawExportPreviewGuides(" in draw
    assert draw.count("drawExportPreviewGuides(") == 1
    assert "if (showGuides) {" in draw
    # Ninguna marca debe quedar fuera del toggle (antes crop/reg se pintaban siempre).
    assert "if (geo.crop)" not in draw
    assert "if (geo.reg)" not in draw

    helper = _function_block(js, "drawExportPreviewGuides")
    for token in (
        "geo.bleedMm > 0",
        "if (geo.crop)",
        "if (geo.reg)",
        "strokeBox(geo.trim",
        "rgba(255, 255, 255, 0.95)",
        "safe = Math.min(5",
    ):
        assert token in helper, f"falta {token} en drawExportPreviewGuides"


def test_export_guides_draw_trim_and_safety_without_bleed_or_prepress():
    node = shutil.which("node")
    if not node:
        return
    helper = _function_block(_read("app.js"), "drawExportPreviewGuides")
    script = """
const assert = require("node:assert/strict");
const log = { rects: [], colors: [], strokes: 0 };
const ctx = {
  save() {}, restore() {},
  setLineDash() {},
  strokeRect(x, y, w, h) { log.rects.push([x, y, w, h, this._color]); },
  beginPath() {}, moveTo() {}, lineTo() {},
  stroke() { log.strokes += 1; },
  arc() {}, fillRect() {},
  set strokeStyle(v) { this._color = v; log.colors.push(v); },
  get strokeStyle() { return this._color; },
  set lineWidth(v) { this._w = v; },
  get lineWidth() { return this._w; },
};
const X = (mm) => mm * 2;
const Y = (mm) => mm * 2;
const base = {
  pdfOn: false, bleedMm: 0, bleedMode: "extend", crop: false, reg: false,
  hasMarks: false, mediaW: 100, mediaH: 150,
  trim: [0, 0, 100, 150], bleedBox: [0, 0, 100, 150], place: [0, 0, 100, 150],
};
drawExportPreviewGuides(ctx, base, 2, X, Y);
// Solo TIF editable: sin sangría ni marcas, el marco de corte y el margen
// de seguridad deben existir igual (mínimo: seguridad + 2 trazos del corte).
assert.ok(log.rects.length >= 3, `guías insuficientes: ${log.rects.length}`);
assert.ok(log.rects.some((rect) => rect[4] === "#0f766e"), "falta el marco de corte");
assert.ok(log.rects.some((rect) => rect[4] === "rgba(255, 255, 255, 0.95)"), "falta el trazo claro");
// El marco abarca el trim completo (0..100 x 0..150 mm con escala 2).
assert.ok(log.rects.some((rect) => rect[2] === 199 && rect[3] === 299), "marco fuera del trim");

log.rects.length = 0; log.colors.length = 0;
const marked = {
  ...base, pdfOn: true, bleedMm: 3, hasMarks: true, crop: true, reg: true,
  mediaW: 116, mediaH: 166,
  trim: [8, 8, 108, 158], bleedBox: [5, 5, 111, 161], place: [5, 5, 100, 150],
};
drawExportPreviewGuides(ctx, marked, 2, X, Y);
assert.ok(log.colors.includes("#0284c7"), "falta la zona de sangría");
assert.ok(log.colors.includes("#111827"), "faltan marcas de corte/registro");
assert.ok(log.strokes > 0, "faltan trazos de marcas");
console.log(JSON.stringify({ trimOnly: true, bleed: true, marks: true }));
"""
    result = subprocess.run(
        [node, "-e", helper + script],
        capture_output=True, text=True, encoding="utf-8",
        creationflags=NO_WINDOW, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert '"trimOnly":true' in result.stdout
