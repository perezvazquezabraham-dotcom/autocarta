"""v1.25.1-E: debounce de Hoja 40 ms, invalidación fina de caché JS por
página y UX del botón "Guardar cambios para exportar" en Sincronizar Excel.

Verifica, sin abrir la app, que app.js trae:
- scheduleSheetProof con debounce por defecto de 40 ms (antes 150 ms),
- "set_link_pair_offsets" en PROOF_INVALIDATING_METHODS,
- invalidateProofImagePage / clearProofImageCache(onlyPageKey): invalida
  solo la página indicada, conserva el cache_hit de las demás, bloquea
  renders tardíos de la página invalidada y sube sheetPriceRev siempre,
- bulk_edit_cells (y set_link_pair_offsets) como invalidación global,
- el botón btnAuditSave oculto en la pestaña excel_sync y visible al salir.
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


def test_sheet_proof_default_debounce_is_40ms(app_js):
    assert "function scheduleSheetProof(delayMs = 40, force = false)" in app_js
    schedule_src = function_source(app_js, "scheduleSheetProof")
    assert "delayMs = 40" in schedule_src
    assert "delayMs = 150" not in schedule_src


def test_set_link_pair_offsets_invalidates_proof_cache(app_js):
    match = re.search(
        r"const PROOF_INVALIDATING_METHODS = new Set\(\[([\s\S]*?)\]\);", app_js)
    assert match, "Falta PROOF_INVALIDATING_METHODS"
    assert '"set_link_pair_offsets"' in match.group(1)


def test_per_page_invalidation_wiring_is_present(app_js):
    assert "function invalidateProofImagePage(pageKey)" in app_js
    assert "function clearProofImageCache(onlyPageKey)" in app_js
    api_src = function_source(app_js, "api")
    assert "const reqRev = sheetPriceRev;" in api_src
    assert "clearProofImageCache(onlyPageKey" in api_src
    # El sitio de edición simple de Hoja pasa la página exacta de la celda.
    assert "proofPageHint = proofPreviewPageKey(selMeta.meta.catCode, selMeta.meta.page_slug)" in app_js


def test_per_page_invalidation_behaves_in_node(app_js):
    invalidators = re.search(
        r"const PROOF_INVALIDATING_METHODS = new Set\(\[[\s\S]*?\]\);", app_js)
    assert invalidators, "Falta PROOF_INVALIDATING_METHODS"
    helpers = "\n".join(
        function_source(app_js, name)
        for name in (
            "proofPreviewPageKey",
            "proofImageKey",
            "clearProofImageCache",
            "invalidateProofImagePage",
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
        "let proofPageHint = null;\n"
        'const state = { view: "preview", activeCategory: { code: "UG" }, activePage: { slug: "pag1" } };\n'
        + invalidators.group(0)
        + "\nfunction hasBridge() { return true; }\n"
        + 'let nextImage = "data:x";\n'
        + "let gated = false;\n"
        + "let releaseGate;\n"
        + "const gate = new Promise((resolve) => { releaseGate = resolve; });\n"
        + "globalThis.window = { pywebview: { api: {\n"
        + "  render_preview: async () => { if (gated) await gate; return { ok: true, image_data_uri: nextImage }; },\n"
        + "  edit_cell: async () => ({ ok: true }),\n"
        + "  bulk_edit_cells: async () => ({ ok: true }),\n"
        + "  set_link_pair_offsets: async () => ({ ok: true }),\n"
        + "} } };\n"
        + helpers
        + """
(async () => {
const pageKey = (slug) => proofPreviewPageKey("UG", slug);
const keyFor = (slug, orig) => proofImageKey(7, pageKey(slug), null, orig);

// Semilla: pag1 y pag2, en modo normal y original.
rememberProofImage(keyFor("pag1", false), "data:pag1-editada");
rememberProofImage(keyFor("pag1", true), "data:pag1-original");
rememberProofImage(keyFor("pag2", false), "data:pag2-editada");
rememberProofImage(keyFor("pag2", true), "data:pag2-original");
assert.equal(cachedProofImage(keyFor("pag1", false)), "data:pag1-editada");

// Invalidación fina directa: solo pag1 (normal y original).
const revBefore = sheetPriceRev;
invalidateProofImagePage(pageKey("pag1"));
assert.equal(sheetPriceRev, revBefore + 1, "sheetPriceRev debe subir siempre");
assert.equal(cachedProofImage(keyFor("pag1", false)), null);
assert.equal(cachedProofImage(keyFor("pag1", true)), null, "también la original de pag1");
assert.equal(cachedProofImage(keyFor("pag2", false)), "data:pag2-editada", "pag2 conserva cache_hit");
assert.equal(cachedProofImage(keyFor("pag2", true)), "data:pag2-original");

// Render tardío de pag1 bloqueado tras invalidar pag1; pag2 sigue viva.
nextImage = "data:tarde"; gated = true;
const late = api("render_preview", 7, "UG", "pag1", false, null, false);
await new Promise((resolve) => setImmediate(resolve));
invalidateProofImagePage(pageKey("pag1"));
releaseGate(); gated = false;
await late;
assert.equal(cachedProofImage(keyFor("pag1", false)), null, "el tardío de pag1 no debe envenenar");
assert.equal(cachedProofImage(keyFor("pag2", false)), "data:pag2-editada");

// Render fresco de pag1 sí se cachea.
nextImage = "data:pag1-nueva";
await api("render_preview", 7, "UG", "pag1", false, null, false);
assert.equal(cachedProofImage(keyFor("pag1", false)), "data:pag1-nueva");

// edit_cell con la pista de Hoja invalida solo pag2.
proofPageHint = pageKey("pag2");
await api("edit_cell", 99, "123");
assert.equal(proofPageHint, null, "api() consume la pista al entrar");
assert.equal(cachedProofImage(keyFor("pag2", false)), null);
assert.equal(cachedProofImage(keyFor("pag1", false)), "data:pag1-nueva", "pag1 intacta");

// edit_cell en Vista Previa (sin pista) usa la página activa (pag1).
nextImage = "data:pag2-nueva";
await api("render_preview", 7, "UG", "pag2", false, null, false);
assert.equal(cachedProofImage(keyFor("pag2", false)), "data:pag2-nueva");
await api("edit_cell", 100, "456");
assert.equal(cachedProofImage(keyFor("pag1", false)), null, "preview: invalida pag1 activa");
assert.equal(cachedProofImage(keyFor("pag2", false)), "data:pag2-nueva", "preview: pag2 sobrevive");

// Invalidación global: bulk_edit_cells borra todas las páginas.
await api("bulk_edit_cells", [1, 2], "x");
assert.equal(cachedProofImage(keyFor("pag1", false)), null);
assert.equal(cachedProofImage(keyFor("pag2", false)), null);

// set_link_pair_offsets también invalida todo.
rememberProofImage(keyFor("pag1", false), "data:otra-pag1");
rememberProofImage(keyFor("pag2", false), "data:otra-pag2");
await api("set_link_pair_offsets", 7, "pag1");
assert.equal(cachedProofImage(keyFor("pag1", false)), null);
assert.equal(cachedProofImage(keyFor("pag2", false)), null);

process.stdout.write(JSON.stringify({
  ok: true,
  perPage: true,
  latePag1Blocked: true,
  hintConsumed: true,
  previewEditPerPage: true,
  bulkGlobal: true,
  linkOffsetsGlobal: true,
}));
})().catch((err) => { console.error(err); process.exit(1); });
"""
    )
    result = run_node(script)
    assert result == {
        "ok": True,
        "perPage": True,
        "latePag1Blocked": True,
        "hintConsumed": True,
        "previewEditPerPage": True,
        "bulkGlobal": True,
        "linkOffsetsGlobal": True,
    }


def test_audit_save_button_hidden_on_excel_sync_tab(app_js):
    helper_src = function_source(app_js, "syncAuditSaveButtonVisibility")
    assert '$("btnAuditSave")' in helper_src
    assert 'auditTab === "excel_sync"' in helper_src
    render_src = function_source(app_js, "renderAudit")
    assert "syncAuditSaveButtonVisibility" in render_src

    script = (
        '"use strict";\n'
        'const assert = require("node:assert/strict");\n'
        'let auditTab = "text";\n'
        "const btn = { hidden: false };\n"
        'const $ = (id) => (id === "btnAuditSave" ? btn : null);\n'
        + helper_src
        + """
syncAuditSaveButtonVisibility();
assert.equal(btn.hidden, false, "en Textos el botón debe verse");
auditTab = "excel_sync";
syncAuditSaveButtonVisibility();
assert.equal(btn.hidden, true, "en Sincronizar Excel el botón se oculta");
auditTab = "diff";
syncAuditSaveButtonVisibility();
assert.equal(btn.hidden, false, "al salir de Excel el botón vuelve");
process.stdout.write(JSON.stringify({ ok: true, excelSyncHidden: true, restored: true }));
"""
    )
    assert run_node(script) == {"ok": True, "excelSyncHidden": True, "restored": True}
