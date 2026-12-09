"""v1.23.3 · UI: modal Exportar a <=900px, aviso demo en TIF, Unificar e intercambio
automático de selects, y limpieza de jerga/plurales visibles (solo frontend).
"""

import json
import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "autocarta", "webview_app")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _read(name):
    with open(os.path.join(APP, name), "r", encoding="utf-8") as fh:
        return fh.read()


def _function_source(js, name):
    match = re.search(
        rf"^  (?:async )?function {re.escape(name)}\([^\n]*\) \{{[\s\S]*?^  \}}$",
        js,
        re.MULTILINE,
    )
    assert match, f"No se encontró la función {name}"
    return match.group(0)


def _run_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node no está instalado en este equipo")
    res = subprocess.run(
        [node, "-e", script],
        capture_output=True, text=True, creationflags=NO_WINDOW,
    )
    assert res.returncode == 0, res.stderr or res.stdout
    return json.loads(res.stdout.strip().splitlines()[-1])


# ------------------------------------------------------------------ CSS <=900px


def test_export_modal_media_900_is_clean_flex_column():
    css = _read("styles.css")
    start = css.index("@media (max-width: 900px)")
    block = css[start:css.index(".export-advanced {", start)]
    assert "display: flex" in block
    assert "flex-direction: column" in block
    assert "overflow-y: auto" in block
    assert "grid-template-columns" not in block
    controls = block[block.index(".export-controls-col"):]
    assert "flex: 0 0 auto" in controls
    assert "min-height: auto" in controls
    assert "max-height: none" in controls
    assert "overflow: visible" in controls
    assert "padding-right: 0" in controls
    assert ".export-preview-col { flex: 0 0 auto; min-height: 360px; }" in block


# ------------------------------------------------------------------ Demo TIF


def test_demo_tif_notice_in_export_modal_and_wiring():
    html = _read("index.html")
    js = _read("app.js")
    # El aviso vive dentro de la tarjeta TIF y arranca oculto.
    tif_at = html.index('id="expFmtTif"')
    notice_at = html.index('id="expTifDemoNotice"')
    jpg_pdf_end = html.index('id="expFmtPdf"')
    assert jpg_pdf_end < tif_at < notice_at
    notice = html[notice_at:html.index(">", notice_at)]
    assert "hidden" in notice
    assert "Solo con licencia activa; en Modo Demo exporta JPG/PDF con marca de agua." in html
    # Cableado: al abrir Exportar se sincroniza según el Modo Demo.
    assert "function syncExportTifDemoNotice()" in js
    assert "syncExportTifDemoNotice();" in js
    assert 'openModal("exportModal");\n      syncExportTifDemoNotice();' in js
    # El bloqueo existente al exportar TIF en demo sigue intacto.
    assert (
        'toast("El archivo editable requiere licencia activa. '
        'Desmarca TIF editable o activa tu clave.", true)' in js
    )
    assert "formatsPayload.demo_mode = true" in js


def test_demo_tif_notice_toggles_with_state():
    js = _read("app.js")
    fn = _function_source(js, "syncExportTifDemoNotice")
    script = """
const assert = require("node:assert/strict");
const note = { hidden: true };
const $ = (id) => (id === "expTifDemoNotice" ? note : null);
const state = { demoMode: true, license: { required: true, active: false } };
""" + fn + """
syncExportTifDemoNotice();
assert.equal(note.hidden, false);
state.license.active = true;
syncExportTifDemoNotice();
assert.equal(note.hidden, true);
state.license.active = false;
state.demoMode = false;
syncExportTifDemoNotice();
assert.equal(note.hidden, true);
console.log(JSON.stringify({ demoVisible: true }));
"""
    assert _run_node(script) == {"demoVisible": True}


# ------------------------------------------------------------------ Unificar


def test_unify_selects_swap_instead_of_invalid_call():
    js = _read("app.js")
    # Los listeners existentes no cambian; el intercambio vive dentro de la carga.
    assert '$("unifySourceSelect").addEventListener("change", loadUnifyVariantsPreview)' in js
    assert '$("unifyTargetSelect").addEventListener("change", loadUnifyVariantsPreview)' in js
    fn = _function_source(js, "loadUnifyVariantsPreview")
    assert "state.unifyLastSource" in fn and "state.unifyLastTarget" in fn
    script = """
const assert = require("node:assert/strict");
let unifyVariantsSeq = 0;
const elements = {
  unifySourceSelect: { value: "", options: [] },
  unifyTargetSelect: { value: "", options: [] },
};
const $ = (id) => elements[id];
const state = {
  activeBrand: { code: "MIVIEJOP" },
  activeMenu: "comidas",
  unifyLoading: false,
  unifyVariants: null,
  unifyVariantsError: "",
  unifyLastSource: "Inglés",
  unifyLastTarget: "U.G",
};
const calls = [];
const toasts = [];
const api = async (...args) => {
  calls.push(args);
  return { ok: true, variants: ["U.G", "Inglés"], candidates: [], unmatched_source: [], available_targets: [] };
};
const renderUnifyVariantsList = () => {};
const toast = (...args) => toasts.push(args);
""" + fn + """
(async () => {
  // Cambia el origen y choca con el destino: el destino toma el origen previo.
  elements.unifySourceSelect.value = "U.G";
  elements.unifyTargetSelect.value = "U.G";
  await loadUnifyVariantsPreview();
  assert.equal(elements.unifyTargetSelect.value, "Inglés");
  assert.deepEqual(calls[0], ["preview_unify_variants", "MIVIEJOP", "comidas", "U.G", "Inglés"]);

  // Cambia el destino y choca con el origen: el origen toma el destino previo.
  state.unifyLastSource = "Inglés";
  state.unifyLastTarget = "U.G";
  elements.unifySourceSelect.value = "Inglés";
  elements.unifyTargetSelect.value = "Inglés";
  await loadUnifyVariantsPreview();
  assert.equal(elements.unifySourceSelect.value, "U.G");
  assert.deepEqual(calls[1], ["preview_unify_variants", "MIVIEJOP", "comidas", "U.G", "Inglés"]);
  assert.deepEqual(toasts, []);
  console.log(JSON.stringify({ swapped: true, calls: calls.length }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert _run_node(script) == {"swapped": True, "calls": 2}


# ------------------------------------------------------------------ Copia / jerga


def test_user_facing_copy_no_jargon_or_raw_errors():
    js = _read("app.js")
    html = _read("index.html")
    for old in (
        "Sin conexión pywebview (modo solo lectura).",
        "Método no disponible en puente:",
        "Lote #${res.rolled_back} revertido",
        "Lote #${res.redone} rehecho",
        "Motor de renderizado",
    ):
        assert old not in js, old
        assert old not in html, old
    assert "Cómo se generan las imágenes" in html
    assert "Cómo se generan las imágenes:" in js
    assert 'toast("Cambio revertido")' in js
    assert 'toast("Cambio rehecho")' in js
    # Mensajes nuevos claros + código interno para quien reintenta (no visible en pantalla).
    assert 'code: "method_unavailable"' in js
    assert "Esa acción no está disponible en esta versión de AutoCarta." in js
    assert 'globalsRes.code === "method_unavailable"' in js
    assert "console.error(`Error al ejecutar ${method}:`, err)" in js
    # Arranque / error inesperado: el detalle crudo solo va a la consola.
    assert "Error al iniciar AutoCarta: ${" not in js
    assert "Error inesperado en la interfaz: ${detail}" not in js
    assert 'toast("No se pudo iniciar AutoCarta.' in js
    assert 'toast("Algo salió mal en la pantalla.' in js
    assert 'console.error("Error inesperado en la interfaz:", detail)' in js


def test_bulk_partial_failure_warns_how_many_prices_failed():
    js = _read("app.js")
    assert "Array.isArray(bulkRes.errors)" in js
    assert "precios no se pudieron aplicar" in js
    block = js[js.index("bulk_edit_cells"):js.index("let okCount = 0;", js.index("bulk_edit_cells"))]
    assert "failed" in block
    assert ", true)" in block  # aviso como error, no celebración de éxito total


def test_plural_fix_only_contracted_relink_line_keeps_paren_s():
    js = _read("app.js")
    hits = re.findall(r" [a-záéíóú]{3,}\(s\)", js)
    # Solo queda la línea que test_v1170 afirma tal cual (contrato fuera de alcance).
    assert hits == [" archivo(s)", " maestro(s)"]
    assert "Faltan ubicar ${total} archivo(s) maestro(s)" in js


def test_notify_unlinked_masters_singular_plural():
    js = _read("app.js")
    fn = _function_source(js, "notifyUnlinkedMasters")
    script = """
const assert = require("node:assert/strict");
const messages = [];
const toast = (msg) => messages.push(msg);
""" + fn + """
notifyUnlinkedMasters(1);
notifyUnlinkedMasters(3);
assert.match(messages[0], /^Falta ubicar 1 archivo maestro /);
assert.match(messages[1], /^Faltan ubicar 3 archivos maestros /);
assert.equal(messages.some((m) => m.includes("archivo(s)")), false);
console.log(JSON.stringify({ singular: messages[0].slice(0, 26), plural: messages[1].slice(0, 26) }));
"""
    result = _run_node(script)
    assert result["singular"].startswith("Falta ubicar 1 archivo")
    assert result["plural"].startswith("Faltan ubicar 3 archivos")


def test_app_js_syntax():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node no está instalado en este equipo")
    res = subprocess.run(
        [node, "--check", os.path.join(APP, "app.js")],
        capture_output=True, text=True, creationflags=NO_WINDOW,
    )
    assert res.returncode == 0, res.stderr or res.stdout
