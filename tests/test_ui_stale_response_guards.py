"""Guarda contra respuestas viejas de la UI (secuencias por panel).

Riesgo de docs/RIESGOS_PREVENTA.md: "Respuestas antiguas de la UI". La imagen
ya estaba protegida con `proofSeq`; estas pruebas vigilan que las demás
cargas asíncronas (tablas, contextos, paneles y modales) anoten su turno y
descartan la respuesta si ya llegó una más nueva.
"""

from pathlib import Path
import json
import re
import shutil
import subprocess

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


# Cargas de tablas/contextos/paneles con secuencia compartida (nextPanelSeq).
PANEL_LOADS = [
    ("enterHomeView", "homeProjects", 1),
    ("selectCategory", "category", 2),
    ("selectMenu", "menu", 1),
    ("loadGlobalTexts", "globalTexts", 2),
    ("refreshFontOverview", "fonts", 1),
    ("previewFontFamilyMapping", "fontMap", 1),
    ("openFontReplaceModal", "fontModal", 1),
    ("refreshExportPreview", "exportPreview", 1),
    ("loadRemovableDishes", "removable", 1),
    ("openAuditWalkAt", "auditWalk", 2),
    ("jumpFromSheetToDish", "sheetJump", 3),
    ("setPickedXlsxFile", "xlsxPick", 2),
    ("excelSyncPreview", "excelSync", 1),
]

# Carreras con contador local: no dependen de marca/sucursal.
COUNTER_LOADERS = [
    ("loadBootstrap", "bootstrapSeq", 2),
    ("runAudit", "auditRunSeq", 2),
    ("openDoctorModal", "doctorSeq", 2),
    ("loadSnapshotsList", "snapshotsSeq", 1),
]

# Protecciones que ya existían y no se deben perder al tocar app.js.
ALREADY_SEQUENCED = [
    ("refreshActiveContext", "contextSeq"),
    ("loadMultiCategorySheet", "state.sheetLoadSeq"),
    ("loadTemplatePages", "templatePagesSeq"),
    ("renderLiveProof", "proofSeq"),
    ("renderSheetProof", "sheetProofSeq"),
    ("loadAndRenderLinks", "linksSeq"),
    ("loadSheetProofGuides", "sheetProofGuidesSeq"),
    ("loadAndRenderGuides", "guidesSeq"),
    ("loadUnifyVariantsPreview", "unifyVariantsSeq"),
    ("refreshExportPreflight", "preflightSeq"),
    ("exportPreviewLoadImage", "seq !== st.seq"),
    ("loadOverflowFlags", "overflowSeq"),
    ("runDesignAnalysis", "analysisPollToken"),
]

CONTEXT_ENTRY_POINTS = [
    "selectBrand",
    "selectCategory",
    "selectMenu",
    "applyRestoredUiState",
    "openAuditWalkAt",
    "jumpFromSheetToDish",
    "loadBootstrap",
]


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


def test_panel_loaders_have_guards_after_every_api_await(app_js):
    for name, key, min_guards in PANEL_LOADS:
        source = function_source(app_js, name)
        assert f'nextPanelSeq("{key}")' in source, f"{name} no anota su turno ({key})"
        guard = re.compile(rf'isPanelSeqCurrent\("{key}",\s*seq\)')
        positions = [match.start() for match in guard.finditer(source)]
        assert len(positions) >= min_guards, (
            f"{name}: se esperaban {min_guards} guardas de secuencia y hay {len(positions)}"
        )
        for await_at in [m.start() for m in re.finditer(r"await\s+api\(", source)]:
            assert any(pos > await_at for pos in positions), (
                f"{name}: hay un 'await api(...)' sin guarda de secuencia después"
            )


def test_font_modal_rechecks_template_after_await(app_js):
    source = function_source(app_js, "openFontReplaceModal")
    assert "const tplId = state.activeTemplate.id;" in source
    assert "state.activeTemplate.id !== tplId" in source


def test_counter_loaders_guard_their_own_run(app_js):
    for name, counter, min_guards in COUNTER_LOADERS:
        source = function_source(app_js, name)
        assert f"++{counter}" in source, f"{name} no incrementa {counter}"
        assert source.count(f"seq !== {counter}") >= min_guards, (
            f"{name}: faltan guardas contra {counter}"
        )


def test_existing_sequences_stay_in_place(app_js):
    for name, token in ALREADY_SEQUENCED:
        assert token in function_source(app_js, name), f"{name} perdió su secuencia ({token})"


def test_context_changes_invalidate_panels(app_js):
    helper = function_source(app_js, "invalidateContextPanels")
    assert "panelSeqs.keys()" in helper, "invalidateContextPanels debe cubrir todas las claves"
    for name in CONTEXT_ENTRY_POINTS:
        assert "invalidateContextPanels()" in function_source(app_js, name), (
            f"{name} cambia el contexto y no invalida los paneles en vuelo"
        )


def test_out_of_order_responses_do_not_overwrite_state(app_js):
    helpers = "\n".join(
        function_source(app_js, name)
        for name in ("nextPanelSeq", "isPanelSeqCurrent", "invalidateContextPanels")
    )
    declaration = re.search(r"^  const panelSeqs = new Map\(\);$", app_js, re.MULTILINE)
    assert declaration, "Falta la declaración de panelSeqs"
    script = (
        '"use strict";\n'
        'const assert = require("node:assert/strict");\n'
        + declaration.group(0)
        + "\n"
        + helpers
        + """
const state = { painted: null };
let releaseSlow;
const slowGate = new Promise((resolve) => { releaseSlow = resolve; });

async function loadSlow() {
  const seq = nextPanelSeq("tabla");
  await slowGate;
  if (!isPanelSeqCurrent("tabla", seq)) return;
  state.painted = "respuesta 1 (vieja)";
}

async function loadFast() {
  const seq = nextPanelSeq("tabla");
  await Promise.resolve();
  if (!isPanelSeqCurrent("tabla", seq)) return;
  state.painted = "respuesta 2 (nueva)";
}

(async () => {
  const slowRun = loadSlow();
  await loadFast();
  assert.equal(state.painted, "respuesta 2 (nueva)");
  releaseSlow();
  await slowRun;
  assert.equal(state.painted, "respuesta 2 (nueva)", "la respuesta vieja pisó el estado");
  process.stdout.write(JSON.stringify({ ok: true, painted: state.painted }));
})();
"""
    )
    assert run_node(script) == {"ok": True, "painted": "respuesta 2 (nueva)"}


def test_context_invalidation_discards_in_flight_panel(app_js):
    helpers = "\n".join(
        function_source(app_js, name)
        for name in ("nextPanelSeq", "isPanelSeqCurrent", "invalidateContextPanels")
    )
    declaration = re.search(r"^  const panelSeqs = new Map\(\);$", app_js, re.MULTILINE)
    assert declaration, "Falta la declaración de panelSeqs"
    script = (
        '"use strict";\n'
        'const assert = require("node:assert/strict");\n'
        + declaration.group(0)
        + "\n"
        + helpers
        + """
const state = { painted: null };
let releaseSlow;
const slowGate = new Promise((resolve) => { releaseSlow = resolve; });

async function loadOldProject() {
  const seq = nextPanelSeq("tabla");
  await slowGate;
  if (!isPanelSeqCurrent("tabla", seq)) return;
  state.painted = "proyecto anterior";
}

(async () => {
  const run = loadOldProject();
  // El usuario cambia de marca/sucursal/menú antes de que llegue la respuesta.
  invalidateContextPanels();
  releaseSlow();
  await run;
  assert.equal(state.painted, null, "una respuesta del proyecto anterior pintó el panel nuevo");
  process.stdout.write(JSON.stringify({ ok: true, painted: state.painted }));
})();
"""
    )
    assert run_node(script) == {"ok": True, "painted": None}


def test_preview_loader_cleared_on_view_switch_and_finally():
    app_js = APP_JS.read_text(encoding="utf-8")
    assert re.search(
        r'if\s*\(\s*nextView\s*!==\s*"preview"\s*\)\s*\{[^}]*proofSeq\s*\+=\s*1;[^}]*previewLoader[^}]*hidden\s*=\s*true',
        app_js,
    ), "applyAppView debe invalidar proofSeq y ocultar previewLoader al salir de preview"
    assert re.search(
        r'finally\s*\{\s*if\s*\(\s*loaderTimer\s*\)\s*clearTimeout\(\s*loaderTimer\s*\);\s*if\s*\(\s*seq\s*===\s*proofSeq\s*\)\s*loader\.hidden\s*=\s*true;\s*\}',
        app_js,
    ), "renderLiveProof debe limpiar loaderTimer y ocultar loader en finally"

