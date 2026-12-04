"""Guías horizontales acotadas por columna y botón "Alinear al platillo".

Contrato:
- Cada `horizontal_guide` puede traer `x_start_norm` / `x_end_norm`; la línea
  solo cubre esa columna (`left` + `width`, `right: auto`). Sin esos campos se
  mantiene la guía de ancho completo. Dos columnas a la misma altura no se
  deduplican entre sí (clave compuesta).
- `#btnLinkAlignBaseline` (HUD de Ligas) y `#btnQuickAlignBaseline` (cápsula de
  Vista Previa, visible solo con Guías activas) llaman a
  `align_prices_to_dishes` y refrescan la vista.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "autocarta" / "webview_app"
APP_JS = APP / "app.js"
INDEX_HTML = APP / "index.html"
STYLES_CSS = APP / "styles.css"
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


def test_align_baseline_buttons_markup_and_bindings(app_js):
    html = INDEX_HTML.read_text(encoding="utf-8")

    hud_start = html.index('id="linksHud"')
    hud = html[hud_start:html.index('id="auditWalkBar"', hud_start)]
    assert hud.index('id="btnLinkAlignDishes"') < hud.index('id="btnLinkAlignBaseline"')
    assert 'id="btnLinkAlignBaseline" class="hud-btn"' in hud
    assert "reversible con Deshacer" in hud

    capsule_start = html.index('class="capsule-right-group"')
    capsule = html[capsule_start:html.index('id="iccPickerPop"', capsule_start)]
    assert 'id="btnQuickAlignBaseline" class="guides-btn" hidden' in capsule
    assert "reversible con Ctrl+Z" in capsule
    assert capsule.index('id="btnGuides"') < capsule.index('id="btnQuickAlignBaseline"')

    assert 'if ($("btnLinkAlignBaseline")) $("btnLinkAlignBaseline").addEventListener("click", alignPricesToDishesOnPage);' in app_js
    assert 'if ($("btnQuickAlignBaseline")) $("btnQuickAlignBaseline").addEventListener("click", alignPricesToDishesOnPage);' in app_js
    assert "function syncQuickAlignBaselineBtn()" in app_js
    assert "if (typeof syncQuickAlignBaselineBtn === \"function\") syncQuickAlignBaselineBtn();" in app_js

    align = function_source(app_js, "alignPricesToDishesOnPage")
    assert 'api("align_prices_to_dishes", context.templateId, context.pageSlug)' in align
    assert "already_aligned" in align
    assert "aligned_layers" in align
    assert "applyLinkPayload(res)" in align
    assert "syncLinkHudState()" in align
    assert "btn.disabled = true" in align and "btn.disabled = false" in align

    for name in ("renderGuidesOverlay", "loadSheetProofGuides", "renderSheetProofGuides"):
        source = function_source(app_js, name)
        assert "x_start_norm" in source and "x_end_norm" in source, name
        assert 'line.style.right = "auto";' in source, name
        assert "${Math.round(pct * 10)}:${Math.round(xStart * 20)}:${Math.round(xEnd * 20)}" in source, name


def test_bounded_column_guides_render_side_by_side(app_js):
    script = """
const assert = require("node:assert/strict");
""" + function_source(app_js, "renderGuidesOverlay") + """
const children = [];
const overlay = { hidden: true, innerHTML: "", appendChild(child) { children.push(child); } };
const document = { createElement: () => ({ style: {}, className: "" }) };
const res = {
  ok: true,
  vertical_guides: [],
  horizontal_guides: [
    { y_norm: 0.25, x_start_norm: 0.25, x_end_norm: 0.5 },
    { y_norm: 0.25, x_start_norm: 0.75, x_end_norm: 1 },
    { y_norm: 0.5 },
    0.75,
  ],
};
renderGuidesOverlay(overlay, res);
assert.equal(overlay.hidden, false);
assert.deepEqual(children.map((c) => c.className), ["guide-h", "guide-h", "guide-h", "guide-h"]);
const [leftCol, rightCol, wide, numberGuide] = children;
assert.equal(leftCol.style.top, "25%");
assert.equal(leftCol.style.left, "25%");
assert.equal(leftCol.style.width, "25%");
assert.equal(leftCol.style.right, "auto");
assert.equal(rightCol.style.top, "25%");
assert.equal(rightCol.style.left, "75%");
assert.equal(rightCol.style.width, "25%");
assert.equal(rightCol.style.right, "auto");
const px = (value) => Number(String(value).replace("%", ""));
const end = (line) => px(line.style.left) + px(line.style.width);
assert.ok(end(leftCol) <= px(rightCol.style.left), "las columnas no deben cruzarse");
assert.ok(px(leftCol.style.width) < 100 && px(rightCol.style.width) < 100, "sin ancho completo");
// Sin x_start/x_end la guía conserva el ancho completo del CSS (left 0 / right 0).
assert.equal(wide.style.top, "50%");
assert.equal(wide.style.left, undefined);
assert.equal(wide.style.width, undefined);
assert.equal(numberGuide.style.top, "75%");
assert.equal(numberGuide.style.width, undefined);
console.log(JSON.stringify({ guides: children.length }));
"""
    assert run_node(script) == {"guides": 4}


def test_sheet_proof_guides_also_bounded_and_deduped(app_js):
    script = """
const assert = require("node:assert/strict");
""" + function_source(app_js, "renderSheetProofGuides") + "\n" + function_source(app_js, "loadSheetProofGuides") + """
const children = [];
const overlay = { hidden: true, innerHTML: "", appendChild(child) { children.push(child); } };
const $ = () => overlay;
const document = { createElement: () => ({ style: {}, className: "" }) };
const payload = {
  ok: true,
  vertical_guides: [],
  horizontal_guides: [
    { y_norm: 0.3, x_start_norm: 0, x_end_norm: 0.5 },
    { y_norm: 0.3, x_start_norm: 0.5, x_end_norm: 1 },
    { y_norm: 0.3 },
  ],
};
renderSheetProofGuides(payload);
assert.equal(overlay.hidden, false);
assert.deepEqual(children.map((c) => c.className), ["guide-h", "guide-h", "guide-h"]);
assert.equal(children[0].style.left, "0%");
assert.equal(children[0].style.width, "50%");
assert.equal(children[1].style.left, "50%");
assert.equal(children[1].style.width, "50%");
assert.equal(children[1].style.right, "auto");
// La guía sin columnas no se come a las dos anteriores (clave distinta).
assert.equal(children[2].style.top, "30%");
assert.equal(children[2].style.width, undefined);

children.length = 0;
let sheetProofGuidesSeq = 0;
const state = { sheetProofGuides: true };
const api = async () => payload;
(async () => {
  await loadSheetProofGuides({ template_id: 3, page_slug: "pag1" });
  assert.deepEqual(children.map((c) => c.className), ["guide-h", "guide-h", "guide-h"]);
  assert.equal(children[0].style.left, "0%");
  assert.equal(children[1].style.left, "50%");
  console.log(JSON.stringify({ bounded: children.length }));
})().catch((error) => { console.error(error); process.exit(1); });
"""
    assert run_node(script) == {"bounded": 3}


def test_has_link_modifications_detects_price_dy_offset(app_js):
    script = """
const assert = require("node:assert/strict");
""" + function_source(app_js, "hasLinkOffset") + "\n" + function_source(app_js, "hasLinkModifications") + """
const aligned = { pairs: [{ slot_id: 1, dx_offset: 0, dy_offset: 0, price_dx_offset: 0, price_dy_offset: -12 }] };
const clean = { pairs: [{ slot_id: 1, dx_offset: 0, dy_offset: 0, price_dx_offset: 0, price_dy_offset: 0 }] };
const noise = { pairs: [{ slot_id: 1, price_dy_offset: 0.02 }] };
assert.equal(hasLinkModifications(aligned), true);
assert.equal(hasLinkModifications(clean), false);
assert.equal(hasLinkModifications(noise), false);
assert.equal(hasLinkModifications(null), false);
console.log(JSON.stringify({ detected: hasLinkModifications(aligned) }));
"""
    assert run_node(script) == {"detected": True}


def test_guide_h_style_stays_one_pixel_and_full_width_by_default():
    css = STYLES_CSS.read_text(encoding="utf-8")
    start = css.index(".guide-h {")
    block = css[start:css.index("}", start)]
    assert "position: absolute;" in block
    assert "left: 0;" in block and "right: 0;" in block
    assert "height: 1px;" in block
    assert "border" not in block
