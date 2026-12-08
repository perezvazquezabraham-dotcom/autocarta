"""Paquete 1 (v1.19.1) · interfaz.

BUG-04: exportar un JPG/PDF rápido ya no borra los arreglos aprobados del Revisor.
BUG-06: el Diagnóstico muestra la caché recuperable y ofrece liberarla.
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


def test_export_no_wipes_approved_fixes_unconditionally():
    js = _read("app.js")
    # Nunca borrar ambas listas de golpe al terminar una exportación.
    assert re.search(
        r"state\.approvedTextFixes = \[\];\s*state\.approvedDishRemovals = \[\];", js
    ) is None, "la exportación vuelve a borrar los arreglos sin comprobar el backend"

    start = js.index('toast(res.opened_folder ? "Exportación lista')
    end = js.index("syncExportTextFixesNote();", start)
    block = js[start:end]
    assert "Array.isArray(res.text_fixes_applied) && res.text_fixes_applied.length > 0" in block
    assert "Number(res.dish_removals_applied) > 0" in block
    # Cada limpieza queda dentro de su guarda (después de la comprobación).
    assert block.index("Array.isArray(res.text_fixes_applied)") < block.index("state.approvedTextFixes = [];")
    assert block.index("Number(res.dish_removals_applied) > 0") < block.index("state.approvedDishRemovals = [];")
    # El aviso del Revisor y las insignias se refrescan siempre.
    assert "syncExportTextFixesNote();\n        renderAuditBadges();" in js


def test_cleanup_cache_button_in_doctor_modal():
    html = _read("index.html")
    ids = re.findall(r'\bid="([^"]+)"', html)
    dupes = sorted({item for item in ids if ids.count(item) > 1})
    assert not dupes, f"IDs duplicados en index.html: {dupes}"

    actions = html.index('class="doctor-actions"')
    block = html[actions:html.index("</div>", actions)]
    assert 'id="btnCleanupCache"' in block
    assert "Liberar caché antiguo" in block


def test_cleanup_cache_js_wiring():
    js = _read("app.js")
    assert 'api("get_cache_stats")' in js
    assert "Caché recuperable" in js
    assert "doctor-summary-row" in js
    assert 'api("cleanup_caches")' in js
    assert '$("btnCleanupCache").addEventListener("click"' in js
    assert "No había caché antiguo por limpiar" in js
