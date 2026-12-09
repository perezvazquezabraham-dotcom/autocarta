"""Regresiones v1.23.1: Revisor de carta (pestañas, escape simple, falsos positivos)
y diseño usable a media pantalla en laptops (680–980px)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from autocarta.card_audit import audit_template_texts
from autocarta.spellcheck import check_dish_name

ROOT = Path(__file__).resolve().parents[1]
STYLES_CSS = (ROOT / "autocarta" / "webview_app" / "styles.css").read_text(encoding="utf-8")
APP_JS = (ROOT / "autocarta" / "webview_app" / "app.js").read_text(encoding="utf-8")
WEBVIEW_INIT = (ROOT / "autocarta" / "webview_app" / "__init__.py").read_text(encoding="utf-8")


def _function_body(src: str, name: str) -> str:
    m = re.search(rf"function\s+{re.escape(name)}\s*\([^)]*\)\s*\{{", src)
    assert m, f"No se encontró function {name}"
    start = m.end()
    depth = 1
    i = start
    while i < len(src) and depth > 0:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
        i += 1
    return src[start:i - 1]


def _css_rule_body(css: str, selector: str) -> str:
    m = re.search(rf"(?m)^{re.escape(selector)}\s*\{{([^}}]*)\}}", css)
    assert m, f"No se encontró regla CSS {selector}"
    return m.group(1)


# --------------------------------------------------------------------------- #
# 1) Revisor de carta: pestañas visibles, sin doble escape y sin falsos       #
#    positivos en prosa real de cartas                                        #
# --------------------------------------------------------------------------- #
def test_audit_tabs_and_modal_chrome_never_collapse():
    for selector in (".audit-tabs", ".audit-tab", ".modal-head", ".modal-tabs", ".modal-foot"):
        body = _css_rule_body(STYLES_CSS, selector)
        assert "flex-shrink: 0" in body, f"{selector} debe tener flex-shrink: 0"
    modal_body = _css_rule_body(STYLES_CSS, ".modal-body")
    assert "min-height: 0" in modal_body


def test_render_audit_text_escapes_message_only_once():
    body = _function_body(APP_JS, "renderAuditText")
    assert "const message = auditTextMessage(item);" in body
    assert "const message = escapeHtml(auditTextMessage(item));" not in body
    assert '<p class="audit-msg">${escapeHtml(message)}</p>' in body


@pytest.mark.parametrize("phrase", [
    "Dos tazas de cortesía consumo en mesa.",
    "Americano (180 ml) Normal o descafeinado Americano refill (180 ml)",
    "Caramel macchiato (30 ml) Con crema batida y caramelo.",
    "Incluye acompañamiento a elegir según disponibilidad.",
    "Servido con crema batida, caramelo, avellana y rompope.",
    "Precios con IVA incluido, aplican restricciones.",
])
def test_hospitality_menu_prose_has_no_false_positive_typos(phrase):
    res = check_dish_name(phrase)
    typos = [f for f in res["flags"] if f["severity"] == "typo"]
    assert typos == [], f"Falsos positivos en {phrase!r}: {typos}"


def test_card_audit_does_not_flag_cortesia_or_consumo():
    raw = "Americano (180 ml)\rNormal o descafeinado\rDos tazas de cortesía consumo en mesa."
    inspect = {
        "layers": [{
            "index": 0,
            "path": "Pag 1 / Bebidas",
            "name": "Bebidas",
            "visible": True,
            "text": {"text": raw},
        }],
        "groups": [],
    }
    findings = audit_template_texts(inspect, template_id=1, template_name="Desayunos")
    typos = [f for f in findings if f["kind"] == "typo"]
    assert typos == [], typos


# --------------------------------------------------------------------------- #
# 2) Media pantalla en laptops (680–980px): ventana, Hoja y pie sin recortes  #
# --------------------------------------------------------------------------- #
def test_webview_min_size_allows_laptop_half_screen():
    m = re.search(r"min_size=\((\d+),\s*(\d+)\)", WEBVIEW_INIT)
    assert m, "min_size no encontrado en webview_app/__init__.py"
    min_w, min_h = int(m.group(1)), int(m.group(2))
    assert min_w <= 760, f"min_size width {min_w} bloquea media pantalla en laptop"
    assert min_h <= 600


def test_sheet_table_sets_min_width_so_dish_column_never_collapses():
    body = _function_body(APP_JS, "syncSheetColgroup")
    assert "minWidth" in body
    assert 'if (key === "dish") return 220;' in body


def test_sheet_footer_and_topbar_have_half_screen_responsive_rules():
    assert ".sheet-footer .sync-indicator" in STYLES_CSS
    assert ".sheet-footer .currency-note" in STYLES_CSS
    assert "@media (max-width: 980px)" in STYLES_CSS
    assert ".sheet-footer .sheet-stats { display: none; }" in STYLES_CSS
    assert ".sheet-footer .sheet-filters {" in STYLES_CSS
    assert "overflow-x: auto;" in STYLES_CSS


# --------------------------------------------------------------------------- #
# 3) Regresiones v1.23.2: falsos positivos reales en cartas mexicanas,        #
#    diminutivos, espacios invisibles al final de línea y plural en Globales  #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("phrase", [
    "Frijoles refritos con queso, guacamole, nopal y cebollitas cambray.",
    "Queso asadero (150 g), cebolla morada y cebolla picada.",
    "Suave panza (200 g) picosita en caldillo.",
    "Atún (75 g) acompañado de grano de elote, chícharo, mix de lechugas.",
    "Pozole con codillo o pollo deshebrado y una jarochita.",
    "Guacamole, salsa macha, pollo, tocino y vegetales.",
    "Tortillitas recién hechas y tostaditas crujientes.",
])
def test_real_card_spanish_and_diminutives_have_no_false_positive_typos(phrase):
    res = check_dish_name(phrase)
    typos = [f for f in res["flags"] if f["severity"] == "typo"]
    assert typos == [], f"Falsos positivos en {phrase!r}: {typos}"


def test_card_audit_ignores_trailing_spaces_and_possessive_line_wrap():
    raw = (
        "Con crema batida y caramelo.  \r"
        "   \r"
        "Tortillas bañadas con nuestros tradicionales moles: rojo, verde y el mole de Mi \r"
        "Viejo Pueblito."
    )
    inspect = {
        "layers": [{
            "index": 0,
            "path": "Pag 1 / Comidas",
            "name": "Comidas",
            "visible": True,
            "text": {"text": raw},
        }],
        "groups": [],
    }
    findings = audit_template_texts(inspect, template_id=1, template_name="Comidas")
    assert [f for f in findings if f["kind"] == "double_space"] == []
    assert [f for f in findings if f["kind"] == "missing_period"] == []


def test_global_text_apply_button_uses_singular_for_one_page():
    assert 'Aplicar en ${pageCount} ${pageCount === 1 ? "página" : "páginas"}' in APP_JS


@pytest.mark.parametrize("bad_text", [
    "Tortcita de jamón",
    "Tortcitas",
    "Amargitas",
])
def test_diminutive_rule_still_catches_real_typos(bad_text):
    res = check_dish_name(bad_text)
    typos = [f for f in res["flags"] if f["severity"] == "typo"]
    assert typos, f"Debió marcar typo en {bad_text!r}"


