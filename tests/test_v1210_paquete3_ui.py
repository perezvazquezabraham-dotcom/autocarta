"""Paquete 3 (v1.21.0) · interfaz.

UX-01: progreso real de exportación con botón Cancelar.
Undo/Redo por marca activa.
Revisor de Carta 2.0: «Aceptar siempre» guarda la palabra en el diccionario
de la marca.
"""

import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "autocarta", "webview_app")


def _read(name):
    with open(os.path.join(APP, name), "r", encoding="utf-8") as fh:
        return fh.read()


def test_app_js_syntax():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node no está instalado en este equipo")
    res = subprocess.run(
        [node, "--check", os.path.join(APP, "app.js")],
        capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr or res.stdout


def test_cancel_export_button_inside_progress_box_no_duplicate_ids():
    html = _read("index.html")
    ids = re.findall(r'\bid="([^"]+)"', html)
    dupes = sorted({item for item in ids if ids.count(item) > 1})
    assert not dupes, f"IDs duplicados en index.html: {dupes}"

    box_at = html.index('id="exportProgressBox"')
    btn_at = html.index('id="btnCancelExport"')
    result_at = html.index('id="exportResultBox"')
    assert box_at < btn_at < result_at
    block = html[box_at:result_at]
    assert 'id="exportProgressText"' in block
    assert '>Cancelar</button>' in block
    assert "hidden>Cancelar</button>" in block


def test_export_progress_polling_and_cancel_wiring():
    js = _read("app.js")
    # Sin porcentaje fijo inventado.
    assert '$("exportProgressFill").style.width = "45%"' not in js
    assert '"Preparando exportación…"' in js
    assert 'api("get_export_progress")' in js
    assert "setInterval" in js
    assert "}, 350);" in js
    assert "Math.min(99, Math.max(5," in js
    assert 'p.message || "Exportando…"' in js
    # El sondeo se detiene siempre y el botón se oculta al terminar.
    assert "clearInterval(exportProgressTimer)" in js
    assert "btnCancelExportDone.hidden = true" in js
    # Cancelar: deshabilita, avisa y llama al backend.
    assert '$("btnCancelExport").addEventListener("click"' in js
    assert '"Cancelando exportación…"' in js
    assert 'api("cancel_export")' in js
    # Rama de cancelación limpia, sin alarma.
    assert "res && res.cancelled" in js
    assert (
        "<strong>Exportación cancelada</strong><br/>"
        '<span class="muted-note">No se modificaron archivos previos.</span>'
    ) in js
    assert 'toast("Exportación cancelada")' in js


def test_undo_redo_pass_active_brand_id():
    js = _read("app.js")
    assert "function activeBrandId()" in js
    assert "state.activeBrand ? state.activeBrand.id : null" in js
    assert 'api("undo_last_batch", activeBrandId())' in js
    assert 'api("redo_last_batch", activeBrandId())' in js


def test_audit_dictionary_accept_always_and_chips():
    js = _read("app.js")
    # Botón «Aceptar siempre» en los hallazgos de texto, escapando la palabra.
    assert "Aceptar siempre" in js
    assert 'data-audit-dict-word="${escapeHtml(dictWord)}"' in js
    assert 'title="Guardar en el diccionario de esta marca para no marcarlo de nuevo"' in js
    assert 'auditPick(item, ["word"]) || auditPick(item, ["old"' in js
    # Guardar/quitar en el diccionario de la marca activa.
    assert 'api("add_brand_dictionary_word", brandCode, word)' in js
    assert 'api("remove_brand_dictionary_word", brandCode, word)' in js
    assert "«${word}» agregada al diccionario de la marca" in js
    # Barra de palabras ya guardadas con botón × para quitarlas.
    assert "report.dictionary_words" in js
    assert 'data-audit-dict-remove="${escapeHtml(word)}"' in js
    # Tras aceptar se refresca la revisión.
    assert "runAudit();" in js
