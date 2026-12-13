from pathlib import Path
import html
import json
import re
import shutil
import subprocess

import pytest

from autocarta.spellcheck import check_dish_name
from autocarta.webview_bridge import _order_page_slots, _slot_visual_y


ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
INDEX_HTML = APP_JS.with_name("index.html")
STYLES_CSS = APP_JS.with_name("styles.css")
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


def _page_slot(slot_id, section, left, top, *, line_y=None, line_index=None, display_name=""):
    bbox = {"layer_bbox": {"left": left, "top": top}}
    if line_y is not None:
        bbox["line_y"] = line_y
    return {
        "slot_id": slot_id,
        "section": section,
        "page_name": "Pag 1",
        "line_index": slot_id if line_index is None else line_index,
        "display_name": display_name,
        "bbox_json": json.dumps(bbox),
    }


def test_order_page_slots_groups_sections_without_interleaving():
    tops = [1061, 1176, 1291, 1406, 1521]
    burgers = [
        _page_slot(11 + index, "SPECIAL BURGER", 950, top)
        for index, top in enumerate(tops)
    ]
    drinks = [
        _page_slot(21 + index, "SPECIAL DRINKS", 3310, top)
        for index, top in enumerate(tops)
    ]
    drinks[0]["display_name"] = "WATER"
    drinks[0]["bbox_json"] = json.dumps({
        "layer_bbox": {"left": 3310, "top": 1061},
        "line_y": 446.66,
    })
    desserts = [
        _page_slot(31 + index, "SPECIAL DESERTS", 950, top)
        for index, top in enumerate([1834, 1949, 2064, 2179, 2294])
    ]

    slots = [
        drinks[0], burgers[3], desserts[4], burgers[0], drinks[3],
        desserts[0], burgers[4], drinks[1], desserts[3], burgers[1],
        drinks[4], desserts[1], burgers[2], drinks[2], desserts[2],
    ]
    ordered = _order_page_slots(slots)

    # Orden espacial por columnas: columna izquierda (x=950) arriba->abajo
    # (SPECIAL BURGER, luego SPECIAL DESERTS) y despues columna derecha (x=3310)
    # arriba->abajo (SPECIAL DRINKS), sin intercalar columnas ni secciones.
    assert [slot["slot_id"] for slot in ordered] == [
        11, 12, 13, 14, 15,
        31, 32, 33, 34, 35,
        21, 22, 23, 24, 25,
    ]
    assert [slot["section"] for slot in ordered] == (
        ["SPECIAL BURGER"] * 5
        + ["SPECIAL DESERTS"] * 5
        + ["SPECIAL DRINKS"] * 5
    )
    assert ordered[10]["display_name"] == "WATER"

    single_section = [
        _page_slot(30, "SPECIAL BURGER", 950, 1521, line_y=300, line_index=0),
        _page_slot(10, "SPECIAL BURGER", 950, 1061, line_y=100, line_index=2),
        _page_slot(20, "SPECIAL BURGER", 950, 1291, line_y=200, line_index=1),
    ]
    ordered_single = _order_page_slots(single_section)
    assert [slot["slot_id"] for slot in ordered_single] == [10, 20, 30]
    assert [slot["slot_id"] for slot in ordered_single] == [
        slot["slot_id"] for slot in sorted(single_section, key=_slot_visual_y)
    ]


def test_spellcheck_accepts_a_caballo_and_never_self_flags_multiword_catalog():
    catalog_vocab = [
        "A CABALLO",
        "DE MARACUYÁ",
        "HUEVOS A CABALLO",
        "TORTA DE MILANESA",
        "CHILAQUILES",
    ]
    for name in ("A CABALLO", "HUEVOS A CABALLO", "DE MARACUYÁ"):
        result = check_dish_name(name, catalog_vocab=catalog_vocab)
        assert result["has_issues"] is False
        assert result["flags"] == []

    zacapu = check_dish_name("A ZACAPU", catalog_vocab=["A ZACAPU"])
    assert zacapu["has_issues"] is False
    assert zacapu["flags"] == []

    for text, wrong_word, suggestion in (
        ("CHILAQILES", "CHILAQILES", "CHILAQUILES"),
        ("SOPA DE CEBOYA", "CEBOYA", "CEBOLLA"),
    ):
        result = check_dish_name(text, catalog_vocab=catalog_vocab)
        assert result["has_issues"] is True
        assert any(
            flag["word"] == wrong_word
            and flag["severity"] == "typo"
            and suggestion in flag["suggestions"]
            for flag in result["flags"]
        )


def test_preview_overlay_moves_only_from_bottom_left_handle(app_js):
    render = function_source(app_js, "renderLinksOverlay")
    assert "link-box-corner" in render
    for corner in ("is-tl", "is-tr", "is-bl", "is-br"):
        assert corner in render

    hit_listener = re.search(
        r'hit\.addEventListener\s*\(\s*["\']pointerdown["\']\s*,\s*\(ev\)\s*=>\s*\{([\s\S]*?)\}\s*\)',
        render,
    )
    assert hit_listener, "Falta el listener pointerdown en .link-row-hit"
    assert re.search(r"selectLinkPair\s*\(\s*pair\s*,\s*group\s*\)", hit_listener.group(1))
    assert "startLinkDrag" not in hit_listener.group(1)

    assert "link-move-xy-handle" in render
    move_listener = re.search(
        r'moveHandle\.addEventListener\s*\(\s*["\']pointerdown["\']\s*,\s*\(ev\)\s*=>\s*\{([\s\S]*?)\}\s*\)',
        render,
    )
    assert move_listener, "Falta el listener pointerdown en .link-move-xy-handle"
    assert re.search(r"selectLinkPair\s*\(\s*pair\s*,\s*group\s*\)", move_listener.group(1))
    assert re.search(
        r"startLinkDrag\s*\(\s*ev\s*,\s*group\s*,\s*pair\s*,\s*state\.linkMoveMode\s*\)",
        move_listener.group(1),
    )

    css = re.sub(r"/\*[\s\S]*?\*/", "", STYLES_CSS.read_text(encoding="utf-8"))
    rules = [
        (selectors, body)
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
    ]

    def selector_bodies(target):
        return [
            body for selectors, body in rules
            if target in [item.strip() for item in selectors.split(",")]
        ]

    handle_bodies = selector_bodies(".link-move-xy-handle")
    assert handle_bodies, "Falta la regla CSS .link-move-xy-handle"
    assert any(re.search(r"\bcursor\s*:\s*move\b", b, re.I) for b in handle_bodies)
    assert any(re.search(r"\btop\s*:\s*calc\(100%\s*\+", b, re.I) for b in handle_bodies)
    assert selector_bodies(".link-box-corner"), "Falta la regla CSS .link-box-corner"

    row_bodies = selector_bodies(".links-overlay.is-unlocked .link-row-hit")
    assert row_bodies, "Falta la regla CSS .links-overlay.is-unlocked .link-row-hit"
    for body in row_bodies:
        assert not re.search(r"\bcursor\s*:\s*move\b", body, re.IGNORECASE)


def test_unify_modal_has_plain_spanish_explanation():
    index_html = INDEX_HTML.read_text(encoding="utf-8")
    start = index_html.index('id="unifyVariantsModal"')
    end = index_html.index('id="importModal"', start)
    modal = index_html[start:end]

    for element_id in (
        "unifyVariantsModal",
        "unifySourceSelect",
        "unifyTargetSelect",
        "btnApplyUnifyVariants",
    ):
        assert f'id="{element_id}"' in modal
    assert re.search(r'class="[^"]*\bunify-explainer\b', modal)
    assert re.search(r'class="[^"]*\bunify-ex-pill\b', modal)

    plain_text = html.unescape(re.sub(r"<[^>]+>", " ", modal))
    plain_text = " ".join(plain_text.split()).lower()
    assert "diseño no cambia" in plain_text
    assert "texto" in plain_text
    assert "originales" in plain_text
    assert "carta en otro idioma" in plain_text
    assert "carta principal" in plain_text


def test_sheet_select_single_column_single_page_and_page_filter(app_js):
    assert 'id="sheetPageFilter"' in INDEX_HTML.read_text(encoding="utf-8")
    script = """
const assert = require("node:assert/strict");
""" + "\n".join(function_source(app_js, name) for name in (
    "pageNumberFromName",
    "normalizedPageName",
    "formatSheetPageBtn",
    "sheetJumpMetaForRow",
    "rowMatchesSheetFilter",
    "selectSheetPageColumn",
)) + """
const categories = [{ code: "ES" }, { code: "EN" }, { code: "MX" }];
const state = {
  categories,
  activeCategory: categories[0],
  activeMenu: "comidas",
  sheetRows: [],
  sheetFilter: "all",
  sheetPageFilter: "all",
  spellFlags: {},
  ignoredSpellIds: new Set(),
  overflowFlags: {},
  selStart: null,
  selEnd: null,
  sheetProofPageOverride: null,
};
const document = { activeElement: null };
let selectionUpdates = 0;
let proofUpdates = 0;
function updateSheetSelectionVisuals() { selectionUpdates += 1; }
function scheduleSheetProof() { proofUpdates += 1; }

state.sheetRows = Array.from({ length: 9 }, (_, index) => ({
  product_id: index + 1,
  metaByCat: { ES: { page_name: "Pag 1", page_slug: "pag1" } },
  pricesByCat: { ES: { active_price: 10, base_price: 10, page_name: "Pag 1" } },
}));
selectSheetPageColumn(2, 5, 1, false);
assert.deepEqual(state.selStart, { r: 2, c: 1 });
assert.deepEqual(state.selEnd, { r: 5, c: 1 });
const firstSelection = { start: { ...state.selStart }, end: { ...state.selEnd } };

selectSheetPageColumn(6, 8, 2, true);
assert.deepEqual(state.selStart, { r: 2, c: 1 });
assert.deepEqual(state.selEnd, { r: 8, c: 2 });
const shiftedSelection = { start: { ...state.selStart }, end: { ...state.selEnd } };

const pageRows = [
  { metaByCat: { ES: { page_name: "Pag 1" } }, pricesByCat: {} },
  { metaByCat: { ES: { page_name: "Pag 2" } }, pricesByCat: {} },
  { metaByCat: { ES: { page_name: "Página 1" } }, pricesByCat: {} },
  { metaByCat: {}, pricesByCat: {} },
];
state.sheetPageFilter = "Pag 1";
const pageOneMatches = pageRows.map((row) => rowMatchesSheetFilter(row));
assert.deepEqual(pageOneMatches, [true, false, true, false]);
state.sheetPageFilter = "all";
const allPageMatches = pageRows.map((row) => rowMatchesSheetFilter(row));
assert.deepEqual(allPageMatches, [true, true, true, true]);
assert.equal(selectionUpdates, 2);
assert.equal(proofUpdates, 2);

console.log(JSON.stringify({
  firstSelection,
  shiftedSelection,
  pageOneMatches,
  allPageMatches,
  selectionUpdates,
  proofUpdates,
}));
"""
    assert run_node(script) == {
        "firstSelection": {"start": {"r": 2, "c": 1}, "end": {"r": 5, "c": 1}},
        "shiftedSelection": {"start": {"r": 2, "c": 1}, "end": {"r": 8, "c": 2}},
        "pageOneMatches": [True, False, True, False],
        "allPageMatches": [True, True, True, True],
        "selectionUpdates": 2,
        "proofUpdates": 2,
    }
