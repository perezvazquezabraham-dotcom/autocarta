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
