"""Regresiones reales reportadas en oficina (v1.16.1):

1. Reemplazar una fuente FALTANTE cuya familia base coincide con una instalada
   (p. ej. Futura-75Bold -> Familia Destino "Futura" + Estilo "bold") NO debe
   descartarse como "Sin cambios de fuente".
2. Paridad de visibilidad en ``photoshop_exporter._visibility_problems`` con
   capas duplicadas de titulo (p. ej. 'Pag 6 / CLÁSICOS' oculta y dos copias
   de 'Pag 6 / CLÁSICOS NUEVO DORADO' visible/oculta) nunca debe producir un
   falso flip True->False, mientras un flip genuino sigue fallando.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from autocarta.exporter import photoshop_exporter as PE

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _function_body(source: str, name: str) -> str:
    match = re.search(r"(?:async\s+)?function\s+%s\s*\(" % re.escape(name), source)
    assert match, f"no existe {name}"
    start = match.start()
    depth = 0
    seen = False
    for pos in range(source.find("{", start), len(source)):
        ch = source[pos]
        if ch == "{":
            depth += 1
            seen = True
        elif ch == "}":
            depth -= 1
            if seen and depth == 0:
                return source[start:pos + 1]
    raise AssertionError(f"sin cierre para {name}")


def _run_node(script: str):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node no disponible")
    res = subprocess.run(
        [node, "-e", script],
        capture_output=True, text=True, encoding="utf-8",
        creationflags=NO_WINDOW,
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_missing_futura_75bold_replaced_by_installed_futura_bold_is_saved():
    """Futura-75Bold (faltante) -> Futura / bold debe guardarse y marcar Reemplazada."""
    js = APP_JS.read_text(encoding="utf-8")
    collect_fn = _function_body(js, "collectPendingFontOverrides")
    status_fn = _function_body(js, "refreshFontRowStatus")
    script = f"""
const assert = require("node:assert/strict");
const state = {{
  fontsOverview: {{
    overrides: {{}},
    used_fonts: [
      {{ source_font: "Futura-75Bold", family_base: "Futura", matched_name: null, style_key: "bold", installed: false }},
      {{ source_font: "Futura-Bold", family_base: "Futura", matched_name: "Futura", style_key: "bold", installed: true }},
    ],
  }},
}};
const fontUsedList = () => state.fontsOverview.used_fonts;
const fontInstalledByFamily = () => ({{
  Futura: {{ styles: {{ bold: {{ postscript: "Futura-Bold", weight: 700, italic: false }} }} }},
}});
function makeRow(src, fam, sty) {{
  const badge = {{ className: "", textContent: "" }};
  return {{
    dataset: {{ sourceFont: src }},
    badge,
    querySelector(sel) {{
      if (sel === ".font-row-family") return {{ value: fam }};
      if (sel === ".font-row-style") return {{ value: sty }};
      if (sel === ".font-status-badge") return badge;
      return null;
    }},
  }};
}}
const rows = [
  makeRow("Futura-75Bold", "Futura", "bold"),
  makeRow("Futura-Bold", "Futura", "bold"),
];
const document = {{ querySelectorAll: () => rows }};
{status_fn}
{collect_fn}
refreshFontRowStatus(rows[0]);
refreshFontRowStatus(rows[1]);
const pending = collectPendingFontOverrides();
console.log(JSON.stringify({{
  missingBadge: rows[0].badge.textContent,
  installedBadge: rows[1].badge.textContent,
  pending,
}}));
"""
    out = _run_node(script)
    assert out["missingBadge"] == "Reemplazada", out
    assert out["installedBadge"] == "Instalada", out
    assert "Futura-75Bold" in out["pending"], out
    assert out["pending"]["Futura-75Bold"]["target_postscript"] == "Futura-Bold"
    assert "Futura-Bold" not in out["pending"], out


def test_visibility_parity_does_not_false_flip_duplicate_clasicos_title():
    """Duplicados visible/oculto con mismo texto 'CLÁSICOS' no dan falso flip True->False."""
    src_layers = [
        {"index": 1, "path": "Viejos / Pag 6 / CLÁSICOS NUEVO DORADO", "visible": False,
         "bbox": {"left": 100, "top": 100, "right": 500, "bottom": 200},
         "text": {"text": "CLÁSICOS\r"}},
        {"index": 10, "path": "Pag 6 / CLÁSICOS", "visible": False,
         "bbox": {"left": 475, "top": 166, "right": 1251, "bottom": 275},
         "text": {"text": "CLÁSICOS\r"}},
        {"index": 11, "path": "Pag 6 / CLÁSICOS NUEVO DORADO", "visible": True,
         "bbox": {"left": 475, "top": 166, "right": 1251, "bottom": 275},
         "text": {"text": "CLÁSICOS\r"}},
        {"index": 12, "path": "Pag 6 / CLÁSICOS NUEVO DORADO", "visible": False,
         "bbox": {"left": 475, "top": 166, "right": 1251, "bottom": 275},
         "text": {"text": "CLÁSICOS\r"}},
    ]
    # En el editable guardado: el grupo 'Viejos' se limpio y las 3 capas de Pag 6 siguen intactas.
    new_layers = [dict(l, index=i) for i, l in enumerate(src_layers[1:], start=1)]
    failures, flips, checked, _ = PE._visibility_problems(
        {"layers": src_layers, "groups": []},
        {"layers": new_layers, "groups": []},
        resolved={},
    )
    assert checked == 3
    assert failures == [], failures
    assert flips == [], flips


def test_visibility_parity_still_catches_genuine_true_to_false_flip():
    """Un flip real True->False en una capa unica sigue fallando estrictamente."""
    src = [{"index": 11, "path": "Pag 6 / CLÁSICOS NUEVO DORADO", "visible": True,
            "bbox": {"left": 475, "top": 166, "right": 1251, "bottom": 275},
            "text": {"text": "CLÁSICOS\r"}}]
    new = [{"index": 11, "path": "Pag 6 / CLÁSICOS NUEVO DORADO", "visible": False,
            "bbox": {"left": 475, "top": 166, "right": 1251, "bottom": 275},
            "text": {"text": "CLÁSICOS\r"}}]
    failures, flips, _, _ = PE._visibility_problems(
        {"layers": src, "groups": []},
        {"layers": new, "groups": []},
        resolved={},
    )
    assert len(failures) == 1
    assert "flipo True->False" in failures[0]
    assert flips[0]["kind"] == "disappeared"


def test_shifted_layer_indices_after_deleting_hidden_layers_verify_cleanly():
    """Borrar capas ocultas en Pag 6 recorre layer_index en Pag 6 y Pag 7; plan + verify + specs pasan."""
    import hashlib
    from autocarta.blueprint import validator
    from autocarta.exporter import template_compiler as TC

    def sha(txt):
        return hashlib.sha256(txt.encode("utf-8")).hexdigest()

    # Blueprint guardado ANTES de borrar 3 capas ocultas en Pag 6 (indices 50, 60, 61)
    p6_text = "$195\r$202\r"
    p7_text = "$196\r"
    blueprint = {
        "slots": [
            {
                "id": 139, "slot_key": "s139", "page_name": "Pag 6",
                "layer_index": 50, "layer_path": "Pag 6 / CLASICOS MVC / $195 $202",
                "layer_name": "$195 $202", "line_index": 0,
                "token_start": 0, "token_end": 4, "amount_start": 1, "amount_end": 4,
                "original_token": "$195", "original_amount": "195",
                "prefix": "$", "suffix": "", "layer_text_sha256": sha(p6_text),
                "product_id": 1, "price_label": "default", "status": "auto_matched",
                "expected_line_context": "$195",
                "bbox_json": {"left": 2200, "top": 400, "right": 2400, "bottom": 600},
            },
            {
                "id": 140, "slot_key": "s140", "page_name": "Pag 6",
                "layer_index": 50, "layer_path": "Pag 6 / CLASICOS MVC / $195 $202",
                "layer_name": "$195 $202", "line_index": 1,
                "token_start": 5, "token_end": 9, "amount_start": 6, "amount_end": 9,
                "original_token": "$202", "original_amount": "202",
                "prefix": "$", "suffix": "", "layer_text_sha256": sha(p6_text),
                "product_id": 2, "price_label": "default", "status": "auto_matched",
                "expected_line_context": "$202",
                "bbox_json": {"left": 2200, "top": 400, "right": 2400, "bottom": 600},
            },
            # Dos capas duplicadas con el mismo path "Pag 7 / $196" en posiciones distintas
            {
                "id": 145, "slot_key": "s145", "page_name": "Pag 7",
                "layer_index": 60, "layer_path": "Pag 7 / $196",
                "layer_name": "$196", "line_index": 0,
                "token_start": 0, "token_end": 4, "amount_start": 1, "amount_end": 4,
                "original_token": "$196", "original_amount": "196",
                "prefix": "$", "suffix": "", "layer_text_sha256": sha(p7_text),
                "product_id": 3, "price_label": "default", "status": "auto_matched",
                "expected_line_context": "$196",
                "bbox_json": {"left": 1000, "top": 500, "right": 1150, "bottom": 560},
            },
            {
                "id": 146, "slot_key": "s146", "page_name": "Pag 7",
                "layer_index": 61, "layer_path": "Pag 7 / $196",
                "layer_name": "$196", "line_index": 0,
                "token_start": 0, "token_end": 4, "amount_start": 1, "amount_end": 4,
                "original_token": "$196", "original_amount": "196",
                "prefix": "$", "suffix": "", "layer_text_sha256": sha(p7_text),
                "product_id": 4, "price_label": "default", "status": "auto_matched",
                "expected_line_context": "$196",
                "bbox_json": {"left": 1000, "top": 900, "right": 1150, "bottom": 960},
            },
        ]
    }
    # Despues de borrar 3 capas ocultas en Photoshop, todos los indices se recorren -3 (47, 57, 58)
    def make_layer(idx, path, name, txt, bbox):
        return {
            "index": idx, "path": path, "name": name, "visible": True,
            "bbox": bbox,
            "text": {
                "text": txt,
                "engine": {"style_runs": [{"start": 0, "end": len(txt), "font_name": "Futura-Bold", "font_size": 14.0}]},
            },
        }

    src_inspect = {
        "color_mode": "CMYK", "dpi": 300.0, "icc_profile_name": "Coated FOGRA39",
        "icc_profile_bytes": 1234, "width": 2500, "height": 3500, "errors": [],
        "groups": [
            {"path": "Pag 6", "visible": True},
            {"path": "Pag 6 / CLASICOS MVC", "visible": True},
            {"path": "Pag 7", "visible": True},
        ],
        "layers": [
            make_layer(47, "Pag 6 / CLASICOS MVC / $195 $202", "$195 $202", p6_text,
                       {"left": 2200, "top": 400, "right": 2400, "bottom": 600}),
            make_layer(57, "Pag 7 / $196", "$196", p7_text,
                       {"left": 1000, "top": 500, "right": 1150, "bottom": 560}),
            make_layer(58, "Pag 7 / $196", "$196", p7_text,
                       {"left": 1000, "top": 900, "right": 1150, "bottom": 960}),
        ],
    }
    db_prices = {1: "167", 2: "181", 3: "168", 4: "194"}
    plan = validator.plan_updates(blueprint, db_prices, src_inspect)
    assert plan["blocked"] == [], plan["blocked"]
    assert len(plan["ready_updates"]) == 3

    # Simulamos el TIFF editable ya guardado por Photoshop con los precios nuevos
    new_inspect = dict(src_inspect, layers=[
        make_layer(47, "Pag 6 / CLASICOS MVC / $195 $202", "$195 $202", "$167\r$181\r",
                   {"left": 2200, "top": 400, "right": 2400, "bottom": 600}),
        make_layer(57, "Pag 7 / $168", "$168", "$168\r",
                   {"left": 1000, "top": 500, "right": 1150, "bottom": 560}),
        make_layer(58, "Pag 7 / $194", "$194", "$194\r",
                   {"left": 1000, "top": 900, "right": 1150, "bottom": 960}),
    ])
    ver = PE.verify_editable(
        "dummy.tif", src_inspect, blueprint, plan, db_prices,
        new_inspect=new_inspect,
    )
    assert ver["ok"] is True, ver["problems"]
    assert ver["prices"]["verified"] == 4

    specs_p7 = TC.price_layer_specs(src_inspect, blueprint, "Pag 7")
    assert [s["layer_index"] for s in specs_p7] == [57, 58]


def test_style_runs_verification_ignores_collapsed_whitespace_run_on_text_fix():
    """Al limpiar doble espacio en 'Pag 17 / Pastel de queso fresa', un espacio
    suelto de 41 pt que desaparece NO debe fallar style_runs; un cambio real de
    tamano en texto visible SI falla."""
    old_text = "Pastel de queso  fresa (1 pza.)  \rSinfonia de chocolate\r"
    new_text = "Pastel de queso fresa (1 pza.) \rSinfonia de chocolate\r"
    raw_old = [
        {"start": 0, "end": 23, "font_name": "Futura-Bold", "font_size": 50.0, "leading": 74.5},
        {"start": 23, "end": 31, "font_name": "Futura", "font_size": 41.0, "leading": 74.5},
        {"start": 31, "end": 32, "font_name": "Futura-Bold", "font_size": 41.0, "leading": 74.5},
        {"start": 32, "end": 56, "font_name": "Futura-Bold", "font_size": 50.0, "leading": 74.5},
    ]
    # Photoshop colapso el espacio suelto de 41 pt (31..32) al reemplazar '  ' -> ' '
    raw_new_ok = [
        {"start": 0, "end": 22, "font_name": "Futura-Bold", "font_size": 50.0, "leading": 74.5},
        {"start": 22, "end": 30, "font_name": "Futura", "font_size": 41.0, "leading": 74.5},
        {"start": 30, "end": 54, "font_name": "Futura-Bold", "font_size": 50.0, "leading": 74.5},
    ]
    # Corrupcion real: el titulo visible perdio su tamano 50 -> 12 pt
    raw_new_bad = [
        {"start": 0, "end": 22, "font_name": "Futura-Bold", "font_size": 12.0, "leading": 74.5},
        {"start": 22, "end": 30, "font_name": "Futura", "font_size": 41.0, "leading": 74.5},
        {"start": 30, "end": 54, "font_name": "Futura-Bold", "font_size": 50.0, "leading": 74.5},
    ]
    base_inspect = {
        "color_mode": "CMYK", "dpi": 300.0, "icc_profile_name": "Coated FOGRA39",
        "icc_profile_bytes": 1234, "width": 2500, "height": 3500, "errors": [],
        "groups": [{"path": "Pag 17", "visible": True}],
    }
    lp = "Pag 17 / Pastel de queso fresa (1 pza.) Sinfonia de"
    src = dict(base_inspect, layers=[{
        "index": 10, "path": lp, "name": "Pastel", "visible": True,
        "text": {"text": old_text, "engine": {"style_runs": raw_old}},
    }])
    plan = {"ready_updates": [{
        "layer_index": 10, "layer_path": lp, "layer_name": "Pastel",
        "match_text": old_text, "new_text": new_text, "is_text_fix": True,
        "replacements": [
            {"start": 15, "end": 17, "old": "  ", "new": " "},
            {"start": 31, "end": 33, "old": "  ", "new": " "},
        ],
    }]}
    new_ok = dict(base_inspect, layers=[{
        "index": 10, "path": lp, "name": "Pastel", "visible": True,
        "text": {"text": new_text, "engine": {"style_runs": raw_new_ok}},
    }])
    ver_ok = PE.verify_editable("dummy.tif", src, {"slots": []}, plan, {}, new_inspect=new_ok)
    assert ver_ok["ok"] is True, ver_ok["problems"]

    new_bad = dict(base_inspect, layers=[{
        "index": 10, "path": lp, "name": "Pastel", "visible": True,
        "text": {"text": new_text, "engine": {"style_runs": raw_new_bad}},
    }])
    ver_bad = PE.verify_editable("dummy.tif", src, {"slots": []}, plan, {}, new_inspect=new_bad)
    assert ver_bad["ok"] is False
    assert any("style_runs (formato) distinto" in p for p in ver_bad["problems"])


def test_style_runs_verification_accepts_unified_font_override_and_float_jitter():
    """Al reemplazar Futura-75Bold -> Futura-Bold, runs adyacentes del mismo tamano
    se fusionan en Photoshop y floats como 41.02551->41.02552 no deben disparar fallo."""
    txt = "Pastel de queso fresa (1 pza.)\r"
    raw_old = [
        {"start": 0, "end": 10, "font_index": 0, "font_name": "Futura-75Bold", "font_size": 50.0, "leading": 74.59184, "faux_bold": None, "horizontal_scale": None, "tracking": None},
        {"start": 10, "end": 22, "font_index": 1, "font_name": "Futura-Bold", "font_size": 50.0, "leading": 74.59184, "faux_bold": False, "horizontal_scale": 1.0, "tracking": 0},
        {"start": 22, "end": 31, "font_index": 2, "font_name": "Futura", "font_size": 41.02551, "leading": 74.59184},
    ]
    raw_new = [
        {"start": 0, "end": 22, "font_index": 0, "font_name": "Futura-Bold", "font_size": 50.0, "leading": 74.59183, "faux_bold": False, "horizontal_scale": 1.0, "tracking": 0.0},
        {"start": 22, "end": 31, "font_index": 1, "font_name": "Futura", "font_size": 41.02552, "leading": 74.59183, "faux_bold": False, "horizontal_scale": 1.0, "tracking": 0},
    ]
    base = {
        "color_mode": "CMYK", "dpi": 300.0, "icc_profile_name": "Coated FOGRA39",
        "icc_profile_bytes": 1234, "width": 2500, "height": 3500, "errors": [],
        "groups": [{"path": "Pag 17", "visible": True}],
    }
    lp = "Pag 17 / Pastel de queso fresa (1 pza.) Sinfonía de"
    src = dict(base, layers=[{"index": 10, "path": lp, "name": "Pastel", "visible": True,
                              "text": {"text": txt, "engine": {"style_runs": raw_old}}}])
    new = dict(base, layers=[{"index": 10, "path": lp, "name": "Pastel", "visible": True,
                              "text": {"text": txt, "engine": {"style_runs": raw_new}}}])
    plan = {"ready_updates": [{"layer_index": 10, "layer_path": lp, "layer_name": "Pastel",
                               "match_text": txt, "new_text": txt, "replacements": []}]}
    ver = PE.verify_editable(
        "dummy.tif", src, {"slots": []}, plan, {},
        font_map={"Futura-75Bold": {"postscript": "Futura-Bold", "user_override": True}},
        new_inspect=new,
    )
    assert ver["ok"] is True, ver["problems"]



