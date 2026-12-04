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

JSX_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "autocarta", "engines", "jsx", "batch_update.jsx",
)


def _extract_adjust_from_to() -> str:
    with open(JSX_PATH, encoding="utf-8") as fh:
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


def _run_adjust_from_to(cases: list, tmp_path) -> list:
    node = shutil.which("node")
    if not node:
        pytest.skip("node no disponible para ejecutar el JSX")
    payload = [{"ranges": c["ranges"],
                "reps": [{"start": r["start"], "end": r["end"], "new": r["new"]}
                         for r in c["reps"]]} for c in cases]
    script = "\n".join([
        _extract_adjust_from_to(),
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


def test_adjust_from_to_never_throws_and_keeps_ranges_contiguous(tmp_path):
    with open(JSX_PATH, encoding="utf-8") as fh:
        assert "reemplazo cruza el limite de un rango" not in fh.read()

    results = _run_adjust_from_to(CASES, tmp_path)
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
