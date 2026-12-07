"""P0 oficina: rangos JSX al cruzar bordes y overrides de fuente al exportar.

Cubre los dos bloqueos reportados en vivo:
  * ``adjustFromTo`` de ``batch_update.jsx`` nunca lanza "reemplazo cruza el
    limite de un rango" y deja los rangos contiguos [0, len(new_text)].
  * Los reemplazos de fuente guardados llegan al job de Photoshop y el
    preflight deja de bloquear (incluso si la fuente solo vive en
    ``price_layer.font_name``).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from autocarta.db.repository import CatalogRepository
from autocarta.exporter import photoshop_exporter as PE
from autocarta.inspector import fonts_check
from autocarta.webview_bridge import AutoCartaBridge

_JSX_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "autocarta", "engines", "jsx",
)
JSX_PATH = os.path.join(_JSX_DIR, "batch_update.jsx")
SURGICAL_JSX_PATH = os.path.join(_JSX_DIR, "surgical_replace.jsx")


def _extract_adjust_from_to(jsx_path: str = JSX_PATH) -> str:
    with open(jsx_path, encoding="utf-8") as fh:
        src = fh.read()
    start = src.index("function adjustFromTo(f, t, reps) {")
    end = src.index("\n}\n", start) + len("\n}")
    return src[start:end]


def _apply(text: str, reps: list) -> str:
    out = text
    for rep in sorted(reps, key=lambda r: r["start"], reverse=True):
        s, e = rep["start"], rep["end"]
        assert out[s:e] == rep["old"], (rep, out[s:e])
        out = out[:s] + rep["new"] + out[e:]
    return out


def _case(name: str, text: str, ranges: list, reps: list, expected=None) -> dict:
    full = []
    for rep in reps:
        rep = dict(rep)
        rep.setdefault("old", text[rep["start"]:rep["end"]])
        full.append(rep)
    return {"name": name, "text": text, "ranges": ranges,
            "reps": full, "expected": expected}


CASES = [
    _case("reemplazo dentro de 1 rango", "abcdefghij",
          [[0, 5], [5, 10]], [{"start": 2, "end": 4, "new": "XY"}]),
    _case("reemplazo mas largo dentro de 1 rango", "abcdefghij",
          [[0, 10]], [{"start": 3, "end": 5, "new": "LARGO"}]),
    _case("reemplazo mas corto dentro de 1 rango", "abcdefghij",
          [[0, 10]], [{"start": 2, "end": 8, "new": "x"}]),
    _case("cruza 2 rangos", "01234567890123456789",
          [[0, 12], [12, 20]], [{"start": 10, "end": 14, "new": "99999"}],
          [[0, 15], [15, 21]]),
    _case("cruza 3 rangos absorbiendo el intermedio",
          "012345678901234567890123456789",
          [[0, 10], [10, 20], [20, 30]],
          [{"start": 5, "end": 25, "new": "ABC"}]),
    _case("arranca en la frontera (f == s)", "01234567890123456789",
          [[0, 10], [10, 20]], [{"start": 10, "end": 15, "new": "XYZ"}]),
    _case("insercion pura en la frontera", "01234567890123456789",
          [[0, 10], [10, 20]], [{"start": 10, "end": 10, "new": "AB"}]),
    _case("insercion pura dentro de un rango", "01234567890123456789",
          [[0, 10], [10, 20]], [{"start": 4, "end": 4, "new": "ZZ"}]),
    _case("borrado puro cruzando frontera", "01234567890123456789",
          [[0, 12], [12, 20]], [{"start": 10, "end": 14, "new": ""}]),
    _case("borrado que cubre un rango entero", "012345678901234567890123456789",
          [[0, 10], [10, 20], [20, 30]], [{"start": 10, "end": 20, "new": ""}]),
    _case("multiples reemplazos en la misma capa", "012345678901234",
          [[0, 5], [5, 10], [10, 15]],
          [{"start": 2, "end": 3, "new": "X"},
           {"start": 7, "end": 12, "new": "YY"}]),
]


def _run_adjust_from_to(cases: list, tmp_path, jsx_path: str = JSX_PATH) -> list:
    node = shutil.which("node")
    if not node:
        pytest.skip("node no disponible para ejecutar el JSX")
    payload = [{"ranges": c["ranges"],
                "reps": [{"start": r["start"], "end": r["end"], "new": r["new"]}
                         for r in c["reps"]]} for c in cases]
    script = "\n".join([
        _extract_adjust_from_to(jsx_path),
        "var CASES = %s;" % json.dumps(payload),
        "var output = [];",
        "for (var i = 0; i < CASES.length; i++) {",
        "    var c = CASES[i], adj = [];",
        "    for (var j = 0; j < c.ranges.length; j++) {",
        "        adj.push(adjustFromTo(c.ranges[j][0], c.ranges[j][1], c.reps));",
        "    }",
        "    output.push(adj);",
        "}",
        "process.stdout.write(JSON.stringify(output));",
    ])
    js_path = tmp_path / "adjust_from_to.js"
    js_path.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, str(js_path)], capture_output=True, text=True,
                          timeout=60, check=False)
    assert proc.returncode == 0, (
        "adjustFromTo lanzo excepcion:\n" + (proc.stderr or proc.stdout))
    return json.loads(proc.stdout)


def _assert_adjust_results(results: list) -> None:
    assert len(results) == len(CASES)
    for case, adjusted in zip(CASES, results):
        new_text = _apply(case["text"], case["reps"])
        if case["expected"] is not None:
            assert adjusted == case["expected"], case["name"]
        kept = [[f, t] for f, t in adjusted if t > f]
        assert all(f >= 0 and t >= f for f, t in adjusted), case["name"]
        if not new_text:
            assert not kept, case["name"]
            continue
        assert kept, case["name"]
        assert kept[0][0] == 0, (case["name"], kept)
        for prev, cur in zip(kept, kept[1:]):
            assert cur[0] == prev[1], (case["name"], kept)
        assert kept[-1][1] == len(new_text), (case["name"], kept, new_text)


def test_adjust_from_to_never_throws_and_keeps_ranges_contiguous(tmp_path):
    with open(JSX_PATH, encoding="utf-8") as fh:
        assert "reemplazo cruza el limite de un rango" not in fh.read()

    _assert_adjust_results(_run_adjust_from_to(CASES, tmp_path))


def test_surgical_replace_adjust_from_to_never_throws(tmp_path):
    """Bug A4: el mismo rango partido en 2 StyleRuns ya no rompe surgical."""
    with open(SURGICAL_JSX_PATH, encoding="utf-8") as fh:
        assert "reemplazo cruza el limite de un rango" not in fh.read()

    _assert_adjust_results(
        _run_adjust_from_to(CASES, tmp_path, jsx_path=SURGICAL_JSX_PATH))


def test_resolve_font_override_tolerates_subset_case_and_separators():
    overrides = {"Poppins-Bold": {"target_postscript": "Montserrat-Bold"}}
    for name in ("ABCDEF+Poppins-Bold", "poppins-bold", "Poppins Bold",
                 "PoppinsBold", "Poppins-Bold"):
        assert fonts_check.resolve_font_override(name, overrides) == "Montserrat-Bold"
    assert fonts_check.resolve_font_override("Otro-Bold", overrides) is None

    subset_key = {"ABCDEF+Foo-Bold": {"target_postscript": "Bar-Bold"}}
    assert fonts_check.resolve_font_override("Foo-Bold", subset_key) == "Bar-Bold"
    assert fonts_check.resolve_font_override("ABCDEF+Foo-Bold", subset_key) == "Bar-Bold"
    assert fonts_check.resolve_font_override("Bar-Bold", subset_key) is None

    assert fonts_check.resolve_font_override("Baz-Bold", {"Baz-Bold": "Qux-Bold"}) == "Qux-Bold"
    assert fonts_check.find_font_override("bazbold", {"Baz-Bold": "Qux-Bold"}) == "Qux-Bold"


def test_build_edit_job_injects_sqlite_font_overrides(tmp_path, monkeypatch):
    db = str(tmp_path / "data" / "autocarta.sqlite")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    repo = CatalogRepository(db)
    try:
        fonts_check.save_font_overrides(
            repo.conn, {"FuenteFantasma-Bold": "ArialMT"})
    finally:
        repo.close()

    monkeypatch.setattr(
        PE.PB, "build_font_map",
        lambda names, installed_fonts=None: {
            "FuenteFantasma-Bold": {"postscript": "FallbackAuto-Bold", "via": "exact"}})
    job = PE.build_edit_job(
        {"file": "C:/fake/carta.tif", "layers": [], "groups": []},
        {"template": {}}, {"ready_updates": []},
        str(tmp_path / "out"), str(tmp_path / "compiled"),
        installed_fonts={"fonts": []}, db_path=db,
    )
    assert job["font_map"]["FuenteFantasma-Bold"] == {
        "postscript": "ArialMT", "via": "user_override", "user_override": True}


def _make_bridge(tmp_path, font_name: str):
    ws = tmp_path / "ws"
    db = str(ws / "data" / "autocarta.sqlite")
    comp = ws / "compiled" / "carta_test"
    comp.mkdir(parents=True)
    os.makedirs(os.path.dirname(db), exist_ok=True)

    repo = CatalogRepository(db)
    try:
        brand_id = repo.ensure_brand("TEST", "Test Brand")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path, "
            "metadata_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (brand_id, variant_id, "comidas", "Carta Test",
             str(comp / "pag_1.tif"), "{}", "2026-11-22T00:00:00Z"),
        )
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()

    manifest = {
        "slug": "carta_test",
        "dpi": 300.0,
        "template": {"id": tid, "name": "Carta Test", "variant_id": variant_id},
        "pages": [{
            "name": "Pag 1",
            "slug": "pag_1",
            "background": "pag_1.tif",
            "width": 320,
            "height": 240,
            "dpi": 300.0,
            "price_layers": [{
                "layer_index": 10,
                "layer_path": "Pag 1/Precio",
                "text": "$110",
                "visible": True,
                "font_name": font_name,
                "style_runs": [],
            }],
        }],
    }
    (comp / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    bridge = AutoCartaBridge(
        workspace_dir=str(ws), db_path=db,
        compiled_root=str(ws / "compiled"), exports_root=str(ws / "exports"),
    )
    return bridge, tid


def test_font_only_in_font_name_visible_and_override_unblocks_export(tmp_path):
    installed = fonts_check.scan_installed_fonts()
    ps_names = installed.get("postscript_names") or set()
    if not ps_names:
        pytest.skip("se requiere al menos una fuente instalada")
    target = "ArialMT" if "ArialMT" in ps_names else sorted(ps_names)[0]

    source = "FuenteSoloFontNameInexistente-Bold"
    bridge, tid = _make_bridge(tmp_path, source)

    data = bridge.get_project_fonts_and_installed(tid)
    assert data["ok"] is True
    entry = {f["source_font"]: f for f in data["used_fonts"]}[source]
    assert entry["installed"] is False
    assert entry["effective_installed"] is False
    assert entry["override"] is None

    saved = bridge.save_font_overrides(
        {source: {"target_postscript": target,
                  "target_family": "Arial", "target_style": "Regular"}},
        template_id=tid)
    assert saved["ok"] is True, saved

    data2 = bridge.get_project_fonts_and_installed(tid)
    entry2 = {f["source_font"]: f for f in data2["used_fonts"]}[source]
    assert entry2["override"]["target_postscript"] == target
    assert entry2["effective_installed"] is True

    preflight = bridge.get_export_preflight([tid], "General")
    assert preflight["missing_fonts"] == []
    assert preflight["blocked"] is False

    repo = bridge._repo()
    try:
        row = bridge._template_row(repo, tid)
        assert bridge._collect_missing_fonts([row]) == []
    finally:
        repo.close()


# --------------------------------------------------------------------------- #
# Bug A1: precio recortado fuera de una caja Area Text tras guardar en Photoshop
# --------------------------------------------------------------------------- #
AREA_PATH = "Pag 1 / Postres"
AREA_OLD_TEXT = "$200\r$100\r"
AREA_NEW_TEXT = "$200\r$150\r"
AREA_BASE = {
    "color_mode": "CMYK", "dpi": 300.0, "icc_profile_name": "Coated FOGRA39",
    "icc_profile_bytes": 1234, "width": 2500, "height": 3500, "errors": [],
    "groups": [{"path": "Pag 1", "visible": True}],
}


def _area_runs(text: str) -> list:
    return [
        {"start": 0, "end": 5, "font_name": "Futura-Bold", "font_size": 50.0,
         "leading": 60.0},
        {"start": 5, "end": len(text), "font_name": "Futura-Bold",
         "font_size": 50.0, "leading": 60.0},
    ]


def _area_layer(text: str, bottom: float, shape_type: int = 1) -> dict:
    return {
        "index": 10, "path": AREA_PATH, "name": "Postres", "visible": True,
        "bbox": {"left": 100, "top": 100, "right": 400, "bottom": bottom},
        "text": {
            "text": text, "transform": [1, 0, 0, 1, 0, 0],
            "engine": {"shape_type": shape_type,
                       "box_bounds": [0, 0, 300, 200],
                       "style_runs": _area_runs(text),
                       "paragraph_runs": []},
        },
    }


def _area_plan() -> dict:
    return {"ready_updates": [{
        "layer_index": 10, "layer_path": AREA_PATH, "layer_name": "Postres",
        "match_text": AREA_OLD_TEXT, "new_text": AREA_NEW_TEXT,
        "replacements": [{"start": 6, "end": 9, "old": "100", "new": "150",
                          "slot_id": 7}],
    }]}


def _verify_area_after_save(new_bottom: float) -> dict:
    src = dict(AREA_BASE, layers=[_area_layer(AREA_OLD_TEXT, 200)])
    new = dict(AREA_BASE, layers=[_area_layer(AREA_NEW_TEXT, new_bottom)])
    return PE.verify_editable("dummy.tif", src, {"slots": []}, _area_plan(), {},
                              new_inspect=new)


def test_verify_editable_flags_area_text_price_clipped_after_save():
    """Bug A1: el precio seguia dentro antes de editar y Photoshop lo recorto."""
    ver = _verify_area_after_save(30)
    assert ver["ok"] is False
    assert any(
        "area_text_clipped: Precio recortado fuera de la caja de texto tras guardar en Photoshop"
        in p for p in ver["problems"]), ver["problems"]
    assert ver["area_text"]["checked"] == 1
    assert ver["area_text"]["clipped"], ver["area_text"]


def test_verify_editable_accepts_area_text_price_inside_box():
    ver = _verify_area_after_save(200)
    assert ver["ok"] is True, ver["problems"]
    assert ver["area_text"]["checked"] == 1
    assert ver["area_text"]["clipped"] == []


# --------------------------------------------------------------------------- #
# Bug A2: duplicados apilados se desempatan por expected_visible (bit real)
# --------------------------------------------------------------------------- #
MATCH_FUNCS = [
    "normText", "stripTrailingCR", "findTextLayers", "childSetsByName",
    "resolveContainersAndLeaf", "layerInArray", "hiddenAncestorInfo",
    "visibilityScore", "findLayerByPathAndText", "assertEditableVisibility",
    "pageNames", "isPageName",
]


def _extract_js_function(src: str, name: str) -> str:
    marker = "function %s(" % name
    start = src.index(marker)
    i = src.index("{", start)
    depth = 0
    j = i
    quote = None
    line_comment = False
    block_comment = False
    while j < len(src):
        ch = src[j]
        nxt = src[j + 1] if j + 1 < len(src) else ""
        if line_comment:
            if ch in "\r\n":
                line_comment = False
        elif block_comment:
            if ch == "*" and nxt == "/":
                block_comment = False
                j += 1
        elif quote:
            if ch == "\\":
                j += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "/" and nxt == "/":
            line_comment = True
            j += 1
        elif ch == "/" and nxt == "*":
            block_comment = True
            j += 1
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start:j + 1]
        j += 1
    raise AssertionError("funcion JS no cerrada: %s" % name)


def _run_node(tmp_path, script: str, name: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("node no disponible para ejecutar el JSX")
    js_path = tmp_path / (name + ".js")
    js_path.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, str(js_path)], capture_output=True, text=True,
                          timeout=60, check=False)
    assert proc.returncode == 0, (proc.stderr or proc.stdout)
    return json.loads(proc.stdout)


def _run_batch_matching(tmp_path) -> dict:
    with open(JSX_PATH, encoding="utf-8") as fh:
        src = fh.read()
    funcs = "\n".join(_extract_js_function(src, name) for name in MATCH_FUNCS)
    script = "\n".join([
        "var JOB = { pages: [{ name: 'Pag 1' }] };",
        "var LayerKind = { TEXT: 2 };",
        "function mkSet(name, visible, parent) {",
        "    return { typename: 'LayerSet', name: name, visible: visible,",
        "             parent: parent, layers: [] };",
        "}",
        "function mkText(name, text, visible, parent) {",
        "    return { typename: 'Layer', name: name, kind: LayerKind.TEXT,",
        "             textItem: { contents: text }, visible: visible,",
        "             parent: parent, layers: [] };",
        "}",
        "function add(container, child) { container.layers.push(child); return child; }",
        "function call(fn) {",
        "    try { return { ok: true, value: fn() }; }",
        "    catch (e) { return { ok: false, error: String(e.message || e) }; }",
        "}",
        funcs,
        "var out = {};",
        "var doc = { typename: 'Document', layers: [] };",
        "var page = add(doc, mkSet('Pag 1', true, doc));",
        "var group = add(page, mkSet('Grupo', true, page));",
        "// orden real del DOM: top-to-bottom (la capa oculta queda ARRIBA)",
        "var hiddenTop = add(group, mkText('$100', '$100\\r', false, group));",
        "var visibleBottom = add(group, mkText('$100', '$100\\r', true, group));",
        "out.visible = call(function () {",
        "    return findLayerByPathAndText(doc, 'Pag 1 / Grupo / $100', '$100\\r', [], true) === visibleBottom;",
        "});",
        "out.hidden = call(function () {",
        "    return findLayerByPathAndText(doc, 'Pag 1 / Grupo / $100', '$100\\r', [], false) === hiddenTop;",
        "});",
        "// artboard oculto: el DOM efectivo da false en todas; conserva el orden",
        "page.visible = false;",
        "hiddenTop.visible = false;",
        "visibleBottom.visible = false;",
        "out.artboard = call(function () {",
        "    return findLayerByPathAndText(doc, 'Pag 1 / Grupo / $100', '$100\\r', [], true) === visibleBottom;",
        "});",
        "// Solo el artboard oculto: no se aborta (excepcion regla 1/4)",
        "out.guard_artboard = call(function () {",
        "    assertEditableVisibility({ id: 'layer_11', layer_path: 'Pag 1 / Grupo / $100' }, hiddenTop);",
        "    return 'ok';",
        "});",
        "// Regla 3: una capa oculta de verdad NUNCA se fuerza a visible",
        "page.visible = true;",
        "var hiddenLayer = mkText('$200', '$200\\r', false, group);",
        "out.guard_hidden = call(function () {",
        "    assertEditableVisibility({ id: 'layer_9', layer_path: 'Pag 1 / Grupo / $200' }, hiddenLayer);",
        "    return 'no lanzo';",
        "});",
        "visibleBottom.visible = true;",
        "out.guard_visible = call(function () {",
        "    assertEditableVisibility({ id: 'layer_10', layer_path: 'Pag 1 / Grupo / $100' }, visibleBottom);",
        "    return 'ok';",
        "});",
        "process.stdout.write(JSON.stringify(out));",
    ])
    return _run_node(tmp_path, script, "batch_matching")


def test_batch_update_duplicate_layers_filtered_by_expected_visibility(tmp_path):
    out = _run_batch_matching(tmp_path)
    assert out["visible"] == {"ok": True, "value": True}, out["visible"]
    assert out["hidden"] == {"ok": True, "value": True}, out["hidden"]
    # artboard oculto no se confunde con capa oculta: se mantiene el orden
    assert out["artboard"] == {"ok": True, "value": True}, out["artboard"]


def test_batch_update_refuses_to_flip_hidden_layer_visible(tmp_path):
    out = _run_batch_matching(tmp_path)
    assert out["guard_artboard"] == {"ok": True, "value": "ok"}, out["guard_artboard"]
    assert out["guard_hidden"]["ok"] is False, out["guard_hidden"]
    assert "regla 3" in out["guard_hidden"]["error"], out["guard_hidden"]
    assert out["guard_visible"] == {"ok": True, "value": "ok"}, out["guard_visible"]
    with open(JSX_PATH, encoding="utf-8") as fh:
        assert "assertEditableVisibility(jl, LY[jl.id]);" in fh.read()


def test_build_edit_job_passes_expected_visible_and_layer_index(monkeypatch):
    layer = {"index": 7, "path": "Pag 1 / $100", "name": "$100", "visible": False,
             "text": {"text": "$100\r", "engine": {"style_runs": []}}}
    insp = {"file": "C:/fake/carta.tif", "layers": [layer],
            "groups": [{"path": "Pag 1", "name": "Pag 1", "visible": False}]}
    plan = {"ready_updates": [{
        "layer_index": 7, "layer_path": "Pag 1 / $100", "layer_name": "$100",
        "match_text": "$100\r", "new_text": "$120\r",
        "replacements": [{"start": 1, "end": 4, "old": "100", "new": "120"}],
    }]}
    monkeypatch.setattr(PE.PB, "build_font_map", lambda names, installed_fonts=None: {})
    job = PE.build_edit_job(insp, {"template": {}}, plan, "out", "compiled")
    assert job["layers"][0]["expected_visible"] is False
    assert job["layers"][0]["layer_index"] == 7
