"""Mejoras de UI de exportación y recorrido del Revisor (v1.13.12).

Cubre el contrato del modal Exportar (secciones limpias sin romper los IDs
previos), el check para exportar sin fuentes instaladas, el arranque de la
vista previa en la página que el usuario estaba viendo y el resaltado visual
del error en la carta al recorrer los hallazgos del Revisor.
"""

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "autocarta", "webview_app")


def _read(name):
    with open(os.path.join(APP, name), "r", encoding="utf-8") as fh:
        return fh.read()


def _block(source, start, end):
    lo = source.index(start)
    hi = source.index(end, lo)
    return source[lo:hi]


def test_export_modal_sections_keep_ids_and_sentence_case():
    html = _read("index.html")
    for element_id in (
        "exportPreflightBar", "exportTextFixesNote", "exportFontFallbackBox",
        "expConfirmMissingFonts", "lblConfirmMissingFonts", "exportSpellWarning",
        "expConfirmSpelling", "expFmtJpg", "expFmtPdf", "expFmtTif",
        "expIncludeChangesXlsx", "expPageFrom", "expPageTo", "expCategorySelect",
        "expBaseName", "expIccSelect", "exportAdvanced", "exportPrepressBox",
        "expOrganizeByMenu", "expOddEvenMode", "exportResultBox", "btnRunExport",
    ):
        assert html.count(f'id="{element_id}"') == 1, f"#{element_id} ausente o duplicado"
    # Secciones claras y rotuladas en sentence case, sin kickers en mayúsculas.
    assert html.count('class="export-section"') >= 3
    for title in (
        "Qué archivos generar", "Qué páginas y precios usar",
        "Nombre y color", "Preprensa, marcas de corte y carpetas",
    ):
        assert title in html, f"falta la sección «{title}»"
    assert '<p class="export-advanced-note">' in html
    assert "La sangría es el margen extra" in html
    # Guía visible del formato previsualizado y sin el badge "Solo lectura".
    assert 'id="exportPreviewFormat"' in html
    assert "export-preview-pill" not in html


def test_missing_fonts_checkbox_gates_export_and_sends_flag():
    js = _read("app.js")
    assert 'if ($("expConfirmMissingFonts")) $("expConfirmMissingFonts").checked = false;' in js
    assert "function syncExportGate()" in js
    assert "function exportBlockState()" in js
    # Sin confirmar, PDF/TIF con fuentes faltantes bloquean el botón.
    block = _block(js, "function exportBlockState() {", "function syncExportGate()")
    assert "expConfirmMissingFonts" in block
    assert "printFormat" in block
    # Con el check marcado, el payload avisa al backend.
    payload = _block(js, "const formatsPayload = {", "};")
    assert "force_missing_fonts:" in payload
    assert "expConfirmMissingFonts" in js
    # Respuesta con fuentes de respaldo forzadas: nota visible en el resultado.
    assert "res.font_fallback_forced" in js
    assert "Windows usó una fuente de respaldo" in js


def test_export_preview_opens_on_current_page_not_always_one():
    js = _read("app.js")
    assert 'if (state.view === "sheet") return 1;' not in js
    assert "function currentExportPage()" in js
    assert "const proof = sheetProofMetaForSelection();" in js
    assert "function pageIndexForRef(" in js
    current = _block(js, "function currentPreviewPageNum() {", "\n  function suggestExportBaseName")
    assert "state.pages.indexOf(page)" in current
    # La vista previa del modal arranca en la página activa.
    assert "focusExportPreviewOnCurrentPage();" in js
    assert "function focusExportPreviewOnCurrentPage()" in js
    refresh = _block(js, "async function refreshExportPreview() {", "function queueExportPreviewRefresh")
    assert "exportPreviewPageKey(p) === focusKey" in refresh


def test_audit_highlight_contract():
    html = _read("index.html")
    assert '<div id="auditHighlight" class="audit-highlight-overlay" aria-hidden="true"></div>' in html
    assert html.index('id="auditHighlight"') < html.index('id="previewLoader"')

    js = _read("app.js")
    assert "function focusAuditHighlight(item)" in js
    assert "function clearAuditHighlight()" in js
    assert "focusAuditHighlight(entry.item);" in js
    assert 'paint.className = "audit-highlight-box";' in js
    assert 'label.className = "audit-highlight-label";' in js
    walk = _block(js, "async function openAuditWalkAt(", "function stepAuditWalk")
    assert walk.index("await renderLiveProof();") < walk.index("focusAuditHighlight(entry.item);")
    assert "clearAuditHighlight();" in _block(js, "function closeAuditWalkBar() {", "function openAuditModal")
    assert "clearAuditHighlight();" in _block(js, "async function switchView(", "function openNewProjectWizard")
    # Identidad de página por plantilla + slug/nombre, no solo por número.
    identity = _block(js, "function auditPageIdentity(item) {", "function auditPageForItem")
    assert "page_slug" in identity and "template_id" in identity and "tpl:" in identity
    page = _block(js, "function auditPageForItem(item) {", "function auditJumpButton")
    assert "page_slug" in page and "template_id" in page
    # Fragmento exacto y espacios dobles visibles.
    assert 'mark class="audit-excerpt-mark"' in js
    assert 'inside.replace(/ /g, "·")' in js
    assert "(en esta hoja)" in js

    css = _read("styles.css")
    assert ".audit-highlight-overlay" in css
    assert ".audit-highlight-box" in css
    assert ".audit-highlight-label" in css
    assert ".audit-excerpt-mark" in css
    assert "border: 2px solid #C83E2B;" in css
    assert "@keyframes audit-highlight-pulse" in css
    assert "animation: audit-highlight-pulse 900ms" in css


def test_export_styles_keep_legacy_literals_and_respect_reduced_motion():
    css = _read("styles.css")
    # Literales que exige tests/test_export_preview_v1_13_11.py.
    assert "#exportModal .modal-card.modal-export-preview" in css
    assert "width: min(1040px, 95vw);" in css
    assert "grid-template-columns: minmax(360px, 420px) minmax(0, 1fr);" in css
    assert "padding: 16px 20px;" in css
    assert "max-height: calc(92vh - 140px);" in css
    assert ".export-controls-col > * { flex-shrink: 0; }" in css
    assert "min-height: 300px;" in css
    assert "@media (max-width: 900px)" in css
    assert "#exportModal .modal-body > *" in css
    assert ".export-advanced[open]" in css
    # Aprovecha pantallas anchas sin quitar el literal de 1040px.
    assert "@media (min-width: 1220px)" in css
    assert "width: min(1240px, 94vw);" in css
    assert "grid-template-columns: minmax(430px, 490px) minmax(0, 1fr);" in css
    # Secciones y riesgos sin cajas anidadas dentro de cajas.
    assert ".export-quick-status,\n.export-risk-zone { display: contents; }" in css
    assert ".export-section-title" in css
    assert ".export-grid-2" in css
    assert "transition: all" not in css
    assert "@media (prefers-reduced-motion: reduce)" in css
    reduced = _block(css, "@media (prefers-reduced-motion: reduce)", "\n}")
    assert ".audit-highlight-box { animation: none; }" in reduced


def test_export_copy_has_no_em_dash_in_new_sections():
    html = _read("index.html")
    export = _block(html, '<div id="exportModal"', "MODAL: REVISAR CARTA")
    assert "\u2014" not in export
    assert " \u2013 " not in export


def test_export_ui_js_is_valid_syntax():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        return
    res = subprocess.run(
        [node, "--check", os.path.join(APP, "app.js")],
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr or res.stdout


def test_no_temp_debug_left_in_export_functions():
    js = _read("app.js")
    assert not re.search(r"console\.log\(", _block(js, "function syncExportFontFallbackBox", "// ---------- Reemplazo de fuentes"))
