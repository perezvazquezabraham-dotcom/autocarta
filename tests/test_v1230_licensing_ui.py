"""Licencias v3 (v1.23.0) · interfaz.

Código de este equipo visible y copiable en el modal de activación.
Modo Demo: sin clave activa se puede entrar al estudio; JPG/PDF salen
con marca de agua (demo_mode) y el TIF editable exige licencia activa.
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


def test_license_modal_machine_code_and_demo_button():
    html = _read("index.html")
    for element_id in (
        "licenseMachineBox",
        "licenseMachineCode",
        "btnCopyMachineCode",
        "btnLicenseDemo",
    ):
        assert f'id="{element_id}"' in html, element_id
    # El código del equipo va arriba del campo de la clave.
    assert html.index('id="licenseMachineBox"') < html.index('id="licenseKeyInput"')
    # El botón Demo va justo antes de Cerrar, en el pie del modal.
    assert html.index('id="btnLicenseDemo"') < html.index('id="btnLicenseClose"')
    assert ">Probar en modo Demo</button>" in html
    assert "Código de este equipo (compártelo para pedir tu clave)" in html
    assert 'placeholder="AC3-FULL-20271231-A1B2C3D4-XXXX-..."' in html


def test_index_html_no_duplicate_ids():
    html = _read("index.html")
    ids = re.findall(r'\bid="([^"]+)"', html)
    dupes = sorted({item for item in ids if ids.count(item) > 1})
    assert not dupes, f"IDs duplicados en index.html: {dupes}"


def test_demo_mode_wiring_in_app_js():
    js = _read("app.js")
    assert "demoMode: false" in js
    assert "state.demoMode" in js
    # Código de este equipo: se muestra si el backend lo manda y se copia.
    assert "machine_code_display" in js
    assert "machineBox.hidden = !machineCode" in js
    assert '$("btnCopyMachineCode").addEventListener("click"' in js
    assert "navigator.clipboard.writeText(code)" in js
    assert 'document.execCommand("copy")' in js
    assert 'toast("Código de equipo copiado")' in js
    # Entrar en Demo: cierra el modal, pinta la insignia y avisa.
    assert '$("btnLicenseDemo").addEventListener("click"' in js
    assert 'toast("Modo Demo activo: las exportaciones JPG/PDF llevarán marca de agua")' in js
    assert 'return "Modo Demo"' in js
    # Con clave activa el Demo se apaga y ya no autoabre el modal.
    assert "if (lic.active) state.demoMode = false;" in js
    assert "lic.required && !lic.active && !state.demoMode" in js
    # En Demo el modal sí se puede cerrar.
    assert "!state.license.active && !state.demoMode" in js
    # Exportar en Demo: TIF bloqueado, JPG/PDF con demo_mode=true.
    assert "formatsPayload.demo_mode = true" in js
    assert (
        'toast("El archivo editable requiere licencia activa. '
        'Desmarca TIF editable o activa tu clave.", true)' in js
    )
    assert "openLicenseModal(true)" in js


def test_license_modal_close_hardening_m1_h4_l1_l5():
    js = _read("app.js")

    def _block(start, end):
        i = js.index(start)
        return js[i:js.index(end, i)]

    # M1: canCloseModal honra state.demoMode (ESC y clic fuera cierran en Demo).
    can_close = _block("function canCloseModal", "function openModal")
    assert 'modal.id === "licenseGateModal"' in can_close
    assert "!state.license.active && !state.demoMode" in can_close

    # H4: closeModal no esconde el modal de licencia si no se puede cerrar.
    close_modal = _block("function closeModal", "function normalizeUnifySearch")
    assert 'id === "licenseGateModal" && !canCloseModal(modal)' in close_modal

    # L1: escapeHtml también escapa la comilla simple; days_left va como número.
    escape_block = _block("function escapeHtml", "// ---------- Branding")
    assert "&#39;" in escape_block
    assert "/'/" in escape_block
    assert "Number(lic.days_left)" in js
    assert "${lic.days_left ?? 0}" not in js

    # L5: payload de licencia inválido conserva el bloqueo vigente (no desbloquea).
    apply_block = _block(
        "function applyLicenseState", "function closeLicenseModalIfAllowed"
    )
    guard_head = apply_block.split("state.license = lic;", 1)[0]
    assert "state.license && state.license.required" in guard_head
    assert "openLicenseModal(false)" in guard_head
