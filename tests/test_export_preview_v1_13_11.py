"""Vista previa de salida (solo lectura) dentro del modal Exportar.

Verifica el contrato de IDs con el escuadrón Edge de QA, que el JS sea válido
(node --check), que la vista previa esté cableada a render_preview/ICC con
guarda de secuencia y que el CSS de 2 columnas no rompa las reglas previas.
"""

import os
import shutil
import subprocess

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "autocarta", "webview_app")


def _read(name):
    with open(os.path.join(APP, name), "r", encoding="utf-8") as fh:
        return fh.read()


def test_export_preview_html_ids():
    html = _read("index.html")
    for element_id in (
        "exportPreviewPane",
        "exportPreviewCanvas",
        "exportPreviewEmpty",
        "exportPreviewLoading",
        "exportPreviewPrev",
        "exportPreviewNext",
        "exportPreviewPageLabel",
        "exportPreviewShowGuides",
        "exportPreviewSpecs",
    ):
        assert f'id="{element_id}"' in html, f"falta #{element_id}"
    assert "modal-export-preview" in html
    assert 'class="export-controls-col"' in html
    assert 'class="export-preview-col"' in html
    assert 'class="export-preview-stage"' in html
    # El canvas y los avisos viven dentro del stage.
    stage = html[html.index('class="export-preview-stage"')
                 :html.index('id="exportPreviewSpecs"')]
    assert "exportPreviewCanvas" in stage
    assert "exportPreviewEmpty" in stage
    assert "exportPreviewLoading" in stage
    # El modal sigue teniendo un solo cuerpo y el pie con Exportar.
    assert 'id="btnRunExport"' in html


def test_export_preview_js_syntax():
    node = shutil.which("node")
    if not node:
        return  # sin Node en el runner: el resto de asserts cubre la estructura
    res = subprocess.run(
        [node, "--check", os.path.join(APP, "app.js")],
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr or res.stdout


def test_export_preview_js_wiring():
    js = _read("app.js")
    assert "function drawExportPreviewCanvas()" in js
    assert "function refreshExportPreview()" in js
    assert "function bindExportPreviewUI()" in js
    assert "bindExportPreviewUI();" in js
    # backend real con ICC seleccionado y sin highlight/original
    assert 'api("render_preview", page.template_id, exportPreviewCategory(),' in js
    assert "exportPreviewIcc()" in js
    # guarda de secuencia: respuestas viejas se ignoran
    assert "if (seq !== st.seq) return;" in js
    assert "st.seq += 1" in js
    # clave de caché con ICC
    assert '[page.template_id, exportPreviewCategory(), page.slug, exportPreviewIcc() || ""]' in js
    # geometría espejo del exportador
    for token in ("slugMm", "bleedMode", "bleedBox", "trim", "mediaW", "mediaH"):
        assert token in js, f"falta {token}"
    assert "10.0 : 0.0" in js  # slug de 10 mm solo con marcas
    # eventos instantáneos (canvas, sin backend) y eventos que refetchean
    for element_id in (
        "expPrepressPreset", "expBleedMm", "expBleedMode", "expCropMarks",
        "expRegMarks", "expPageInfo", "expPdfCompression", "expFmtPdf",
        "expFmtJpg", "expPerPagePdf", "exportPreviewShowGuides",
        "expCategorySelect", "expIccSelect", "expPageFrom", "expPageTo",
    ):
        assert f'"{element_id}"' in js, f"evento sin cablear: {element_id}"
    assert 'input[name="exportScope"]' in js
    assert "queueExportPreviewRefresh(0);" in js  # al abrir el modal


def test_export_preview_css_layout_and_legacy_rules():
    css = _read("styles.css")
    assert "#exportModal .modal-card.modal-export-preview" in css
    assert "width: min(1040px, 95vw);" in css
    assert "grid-template-columns: minmax(360px, 420px) minmax(0, 1fr);" in css
    assert "padding: 16px 20px;" in css
    assert "max-height: calc(92vh - 140px);" in css
    assert ".export-controls-col > * { flex-shrink: 0; }" in css
    assert "min-height: 300px;" in css
    assert "@media (max-width: 900px)" in css
    # reglas que otros tests ya exigen
    assert "#exportModal .modal-body > *" in css
    assert ".export-advanced[open]" in css
