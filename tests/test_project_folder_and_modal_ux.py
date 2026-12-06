"""Carpetas de proyecto sin basura y lista de diseños con quitar por archivo.

Dos mejoras de UX del modal "Nuevo proyecto":
- `scan_project_folder` ya no toma `out/`, `obsoletos/`, respaldos ni archivos
  generados por AutoCarta, y reporta cuántas carpetas omitió.
- Cada fila de la lista de diseños se puede quitar con `×` y hay un "Limpiar
  lista"; las respuestas viejas del análisis no reviven filas borradas.
"""

from pathlib import Path
import json
import re
import shutil
import subprocess

import pytest

from autocarta.webview_bridge import AutoCartaBridge


ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _bridge(tmp_path):
    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    return AutoCartaBridge(workspace_dir=str(root), db_path=str(tmp_path / "db.sqlite"),
                           compiled_root=str(tmp_path / "compiled"),
                           exports_root=str(root / "exports"))


def _touch(*paths):
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")


# --------------------------------------------------------------------------- #
# scan_project_folder: poda de salidas, archivos y basura                     #
# --------------------------------------------------------------------------- #
def test_scan_folder_skips_output_archive_and_generated_files(tmp_path):
    root = tmp_path / "Comidas"
    _touch(
        root / "Carta Comidas.tif",
        root / "Carta Comidas_bg_cmyk.tif",
        root / "Carta Comidas_flat.tif",
        root / "Carta Comidas_preview.png",
        root / "PRECIOS.xlsx",
        root / "Unidades Grandes" / "Carta Unidades.tif",
        root / "Desayunos" / "Carta Desayunos.tif",
        root / "Comidas" / "Carta Comidas pag 2.tif",
        root / "Bebidas" / "Carta Bebidas.tif",
        root / "Puebla" / "Carta Puebla.tif",
        root / "obsoletos" / "Carta Comidas vieja TRABAJO.tif",
        root / "out" / "l2_mid.psb",
        root / "out" / "l2_tif.tif",
        root / "backups" / "Carta copia.tif",
        root / "_respaldos" / "Carta respaldo.tif",
        root / "entregas" / "Carta entrega.tif",
        root / "compiled" / "Carta compiled.tif",
        root / "build" / "Carta build.tif",
        root / ".git" / "snippet.tif",
        root / "__pycache__" / "cache.psd",
    )

    res = _bridge(tmp_path).scan_project_folder(str(root))

    assert res["ok"] is True, res
    files = sorted(d["rel_path"].replace("\\", "/") for d in res["designs"])
    assert files == [
        "Bebidas/Carta Bebidas.tif",
        "Carta Comidas.tif",
        "Comidas/Carta Comidas pag 2.tif",
        "Desayunos/Carta Desayunos.tif",
        "Puebla/Carta Puebla.tif",
        "Unidades Grandes/Carta Unidades.tif",
    ], files
    assert [x["file_name"] for x in res["xlsx"]] == ["PRECIOS.xlsx"]

    skipped = sorted(f.replace("\\", "/") for f in res["skipped_folders"])
    assert skipped == ["_respaldos", "backups", "build", "compiled", "entregas", "obsoletos", "out"]
    assert res["skipped_count"] == len(skipped) == 7
    # Las carpetas de sistema no se reportan al usuario.
    assert ".git" not in skipped and "__pycache__" not in skipped


def test_scan_folder_root_named_obsoletos_still_scans_direct_files(tmp_path):
    root = tmp_path / "obsoletos"
    _touch(
        root / "Carta Comidas.tif",
        root / "Paginas" / "Carta pag 2.tif",
        root / "out" / "l2_tif.tif",
    )

    res = _bridge(tmp_path).scan_project_folder(str(root))

    assert res["ok"] is True, res
    names = sorted(d["rel_path"].replace("\\", "/") for d in res["designs"])
    assert names == ["Carta Comidas.tif", "Paginas/Carta pag 2.tif"], names
    assert [f.replace("\\", "/") for f in res["skipped_folders"]] == ["out"]


def test_scan_folder_without_junk_reports_zero_skipped(tmp_path):
    root = tmp_path / "Desayunos"
    _touch(root / "Carta Desayunos.tif", root / "Bebidas" / "Carta Bebidas.tif")

    res = _bridge(tmp_path).scan_project_folder(str(root))

    assert res["skipped_folders"] == []
    assert res["skipped_count"] == 0
    assert sorted(d["file_name"] for d in res["designs"]) == [
        "Carta Bebidas.tif", "Carta Desayunos.tif"]


# --------------------------------------------------------------------------- #
# Lista de diseños en la UI (JavaScript real de app.js)                       #
# --------------------------------------------------------------------------- #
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


def test_design_list_has_remove_button_and_clear_binding(app_js):
    render = function_source(app_js, "renderDesignFileList")
    assert 'data-design-remove="${idx}"' in render
    assert 'aria-label="Quitar ${escapeHtml(row.file_name)}"' in render
    assert "removeDesignFile(Number(btn.dataset.designRemove))" in render
    assert 'btnClearDesignFiles' in app_js
    assert 'addEventListener("click", clearDesignFiles)' in app_js
    # El análisis viejo nunca re-crea filas: merge solo actualiza filas vivas.
    assert "if (!row) continue;" in function_source(app_js, "mergeDesignAnalysis")
    # La carpeta elegida avisa cuántas subcarpetas se omitieron.
    assert "scan.skipped_folders" in function_source(app_js, "pickProjectFolder")


def test_design_list_remove_and_clear_behavior(app_js):
    source = "\n".join(
        function_source(app_js, name)
        for name in (
            "escapeHtml", "sameDesignPath", "designStatus", "defaultFoldersForRow",
            "afterDesignFilesChanged", "removeDesignFile", "clearDesignFiles",
            "renderDesignFileList", "mergeDesignAnalysis",
        )
    )
    script = (
        '"use strict";\n'
        'const assert = require("node:assert/strict");\n'
        + source
        + """
function layerQuestionPanel() { return ""; }
function bindLayerQuestionEvents() {}
const renderCalls = { menu: 0, chrome: 0 };
function renderDesignMenuTable() { renderCalls.menu += 1; }
function updateImportChrome() { renderCalls.chrome += 1; }

let analysisPollToken = 0;

function makeEl(id) {
  const el = {
    id,
    innerHTML: "",
    hidden: false,
    disabled: false,
    textContent: "",
    value: "",
    dataset: {},
    removeButtons: [],
    listeners: {},
    addEventListener(evt, fn) { (el.listeners[evt] = el.listeners[evt] || []).push(fn); },
    querySelectorAll(sel) {
      if (sel !== "[data-design-remove]") return [];
      const out = [];
      const re = /data-design-remove="(\\d+)"/g;
      let match;
      while ((match = re.exec(el.innerHTML))) {
        const btn = makeEl("remove-" + match[1]);
        btn.dataset.designRemove = match[1];
        out.push(btn);
      }
      el.removeButtons = out;
      return out;
    },
  };
  el.classList = {
    toggle(name, force) { el[name] = force; },
    add() {},
    remove(name) { el[name] = false; },
  };
  return el;
}
const els = {};
function $(id) { return els[id] || (els[id] = makeEl(id)); }
const state = { pickedDesignFiles: [], analysisJobId: "job-1" };

function designRow(name) {
  return {
    file_path: "proj/" + name, file_name: name, size_mb: 1, status: "pending",
    structure: null, pages_count: 0, variant_name: null, menu_type: "general",
    warnings: [], error: null, needs_layer_question: false, root_folders: [],
    page_mode: null, selected_folders: [], userPageMode: false,
  };
}
const click = () => ({ preventDefault() {}, stopPropagation() {} });
function removeButtons() { return els.designFileList.removeButtons; }

const report = {};

// 1) Se dibuja un × accesible por fila y el conteo del encabezado.
state.pickedDesignFiles = [designRow("a.tif"), designRow("b.tif"), designRow("c.tif")];
renderDesignFileList();
assert.equal((els.designFileList.innerHTML.match(/data-design-remove=/g) || []).length, 3);
assert.match(els.designFileList.innerHTML, /aria-label="Quitar b\\.tif"/);
assert.equal(els.designFileToolbar.hidden, false);
assert.equal(els.designFileCount.textContent, "3 archivos seleccionados");
assert.equal(els.btnWizNext1.disabled, false);
assert.equal(els.btnRunImportDesign.disabled, false);
assert.equal(els.wizardUploadHero["is-compact"], true);
report.rendered_remove_buttons = removeButtons().length;

// 2) Quitar la fila de en medio: queda solo esa fuera y se refresca la tabla.
renderCalls.menu = 0;
renderCalls.chrome = 0;
removeButtons()[1].listeners.click[0](click());
assert.deepEqual(state.pickedDesignFiles.map((r) => r.file_name), ["a.tif", "c.tif"]);
assert.equal((els.designFileList.innerHTML.match(/data-design-remove=/g) || []).length, 2);
assert.equal(els.designFileCount.textContent, "2 archivos seleccionados");
assert.equal(els.btnWizNext1.disabled, false);
assert.equal(els.btnRunImportDesign.disabled, false);
assert.ok(renderCalls.menu >= 1, "la tabla de menús debe re-renderizarse");
assert.ok(renderCalls.chrome >= 1, "los botones del modal deben refrescarse");
report.after_one_removed = state.pickedDesignFiles.map((r) => r.file_name);

// 3) Respuesta vieja del análisis para el archivo borrado: se ignora sin revivirla.
mergeDesignAnalysis([{ file_path: "proj/b.tif", file_name: "b.tif", status: "done",
                       pages_count: 4, dishes_count: 9, prices_count: 30 }]);
assert.deepEqual(state.pickedDesignFiles.map((r) => r.file_name), ["a.tif", "c.tif"]);
assert.equal(state.pickedDesignFiles[0].status, "pending");
assert.equal(state.pickedDesignFiles[1].status, "pending");
// La respuesta del archivo que sigue vivo sí se aplica.
mergeDesignAnalysis([{ file_path: "proj/a.tif", file_name: "a.tif", status: "done",
                       pages_count: 2 }]);
assert.equal(state.pickedDesignFiles[0].status, "done");
assert.equal(state.pickedDesignFiles[0].pages_count, 2);
report.stale_ignored = true;

// 4) "Limpiar lista" vacía todo y regresa el hero a su tamaño normal.
clearDesignFiles();
assert.equal(state.pickedDesignFiles.length, 0);
assert.equal(els.designFileList.innerHTML, "");
assert.equal(els.designFileToolbar.hidden, true);
assert.equal(els.btnWizNext1.disabled, true);
assert.equal(els.btnRunImportDesign.disabled, true);
assert.equal(els.wizardUploadHero["is-compact"], false);
assert.equal(analysisPollToken, 1);
report.cleared = true;

// 5) Quitar el último archivo con × también apaga los botones.
state.pickedDesignFiles = [designRow("solo.tif")];
renderDesignFileList();
assert.equal(els.designFileToolbar.hidden, true);
assert.equal(els.designFileCount.textContent, "1 archivo seleccionado");
removeButtons()[0].listeners.click[0](click());
assert.equal(state.pickedDesignFiles.length, 0);
assert.equal(els.btnWizNext1.disabled, true);
assert.equal(els.btnRunImportDesign.disabled, true);
assert.equal(els.wizardUploadHero["is-compact"], false);
report.last_removed = true;

console.log(JSON.stringify(report));
"""
    )
    report = run_node(script)
    assert report["rendered_remove_buttons"] == 3
    assert report["after_one_removed"] == ["a.tif", "c.tif"]
    assert report["stale_ignored"] is True
    assert report["cleared"] is True
    assert report["last_removed"] is True
