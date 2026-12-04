"""Salud al importar y mediciones sobre el fondo real (Audit-2/3/4/5).

Contrato:
- `get_guides` y `align_prices_to_dishes` preparan el fondo real de la página
  (`_ensure_page_preview_background`) ANTES de medir; nunca miden Pag 2..N
  contra el fondo compartido de Pag 1.
- El fallback de `dish_right` deja margen junto al precio (no gap 0 px).
- Si `plan_updates` deja precios `blocked`/`unconfirmed`, el editable avisa en
  `warnings` y nunca sale un PSD/TIF con precios viejos en silencio.
- `commit_design_import_batch` devuelve `health` (status/summary/items/counts)
  y el frontend muestra "Salud de la carta importada" sin cerrar solo el modal.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from autocarta import links_model, onboarding, preview_engine
from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge, _editable_blocked_warning

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "autocarta" / "webview_app"
APP_JS = APP / "app.js"
INDEX_HTML = APP / "index.html"
STYLES_CSS = APP / "styles.css"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _bridge(tmp_path):
    return AutoCartaBridge(
        workspace_dir=str(tmp_path / "ws"), db_path=str(tmp_path / "db.sqlite"),
        compiled_root=str(tmp_path / "compiled"),
        exports_root=str(tmp_path / "exports"))


def _menu_inspected(text="Platillo Uno $100\r", warnings=None):
    seg = {"start": 0, "end": len(text), "font_name": "ArialMT", "font_size": 40.0,
           "leading": 48.0, "auto_leading": True, "substring": text}
    layer = {
        "index": 0, "name": text.strip(), "path": "Pag 1 / items",
        "visible": True, "effective_visible": True,
        "bbox": {"top": 100, "left": 100, "bottom": 160, "right": 700},
        "text": {"text": text, "transform": [1, 0, 0, 1, 100, 100],
                 "engine": {"style_runs": [seg], "paragraph_runs": []}},
    }
    return {
        "file": "carta.tif", "filename": "carta.tif",
        "width": 800, "height": 1000, "dpi": 300.0,
        "layers": [layer], "text_layers": [layer],
        "groups": [{"path": "Pag 1", "name": "Pag 1", "visible": True}],
        "artboards": [], "smart_objects": [], "warnings": list(warnings or []),
        "errors": [], "format": "TIFF",
    }


def _function_source(js, name):
    match = re.search(
        rf"^  (?:async )?function {re.escape(name)}\([^\n]*\) \{{[\s\S]*?^  \}}$",
        js, re.MULTILINE)
    assert match, f"No se encontró la función {name}"
    return match.group(0)


def _app_js():
    return APP_JS.read_text(encoding="utf-8")


def _run_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node no está disponible")
    result = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, encoding="utf-8",
        creationflags=NO_WINDOW, check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# --------------------------------------------------------------------------- #
# 1. Guías y alineación sobre el fondo real de la página                      #
# --------------------------------------------------------------------------- #
def test_guides_and_align_prepare_real_page_background_first(tmp_path, monkeypatch):
    bridge = _bridge(tmp_path)
    events = []
    manifest = {"template": {"id": 7}, "width": 800, "height": 1000,
                "pages": [{"name": "Pag 2", "slug": "pag2", "price_layers": []}]}
    page = manifest["pages"][0]
    monkeypatch.setattr(
        bridge, "_find_manifest",
        lambda tid, **kwargs: (str(tmp_path / "manifest.json"), manifest))
    monkeypatch.setattr(
        bridge, "_ensure_page_preview_background",
        lambda tid, slug, *args, **kwargs: events.append(
            ("ensure", int(tid), str(slug))) or False)
    monkeypatch.setattr(
        preview_engine, "get_page_guides",
        lambda *args, **kwargs: events.append(("guides",)) or {"ok": True})

    assert bridge.get_guides(7, "pag2") == {"ok": True}
    assert events == [("ensure", 7, "pag2"), ("guides",)], events

    events.clear()
    monkeypatch.setattr(
        bridge, "_effective_link_groups",
        lambda tid, slug: (manifest, page, [], {}))
    monkeypatch.setattr(
        preview_engine, "measure_dish_price_baseline_deltas",
        lambda *args, **kwargs: events.append(("measure",)) or {})
    monkeypatch.setattr(
        bridge, "get_page_link_groups", lambda tid, slug: {"ok": True})

    payload = bridge.align_prices_to_dishes(7, "pag2")
    assert payload["ok"] is True and payload["already_aligned"] is True, payload
    assert events == [("ensure", 7, "pag2"), ("measure",)], events


# --------------------------------------------------------------------------- #
# 2. dish_right con margen: sin falsa colisión de 0 px                        #
# --------------------------------------------------------------------------- #
def test_dish_right_keeps_margin_from_price_left_edge(tmp_path):
    bridge = _bridge(tmp_path)
    page = {
        "name": "Pag 1", "slug": "pag1", "template_id": 7,
        "background_info": {"width": 800, "height": 1000, "preview_scale": 1.0},
        "price_layers": [{
            "layer_index": 0, "line_index": 0, "visible": True, "text": "$100",
            "bbox": {"top": 100, "left": 300, "bottom": 140, "right": 420},
            "slots": [{"id": 1, "line_index": 0}],
        }],
    }
    manifest = {"template": {"id": 7}, "width": 800, "height": 1000,
                "pages": [page]}
    groups = links_model.build_link_groups_from_manifest(page)
    assert groups and groups[0].pairs

    enriched = bridge._enrich_link_group(groups[0], {}, manifest=manifest, page=page)
    dish = enriched.pairs[0].dish_bbox
    price_left = enriched.pairs[0].price_bbox["left"]
    assert price_left == 300.0, enriched.pairs[0].price_bbox
    assert dish["right"] == 296.0, dish
    assert 0.0 < price_left - dish["right"] <= 4.0, dish

    # En la mitad derecha el platillo se acota a su columna, pero nunca con
    # ancho cero aunque el precio quede pegado al borde izquierdo.
    page_right = dict(page, price_layers=[{
        "layer_index": 0, "line_index": 0, "visible": True, "text": "$100",
        "bbox": {"top": 100, "left": 400, "bottom": 140, "right": 520},
        "slots": [{"id": 1, "line_index": 0}],
    }])
    groups_right = links_model.build_link_groups_from_manifest(page_right)
    enriched_right = bridge._enrich_link_group(
        groups_right[0], {}, manifest=manifest, page=page_right)
    dish_right = enriched_right.pairs[0].dish_bbox
    assert dish_right["right"] > dish_right["left"], dish_right


# --------------------------------------------------------------------------- #
# 3. El editable avisa si plan_updates dejó precios fuera                     #
# --------------------------------------------------------------------------- #
def test_editable_warning_lists_blocked_and_unconfirmed_prices():
    planned = {
        "ready_updates": [{"layer_index": 1}],
        "blocked": [{"code": "NO_CATALOG_PRICE"}, {"code": "LAYER_MISSING"}],
        "unconfirmed": [{"status": "needs_confirmation"}],
    }
    message = _editable_blocked_warning("Desayunos", planned)
    assert message.startswith("Desayunos: 3 precio(s) no se aplicaron al editable")
    assert "1 sin confirmar" in message
    assert "1 sin precio en la carta" in message
    assert "1 con la capa o el texto desalineado" in message
    assert "conservan los precios viejos" in message

    assert _editable_blocked_warning(
        "Bebidas", {"blocked": [], "unconfirmed": [], "ready_updates": []}) is None


def test_export_editable_route_appends_blocked_warning():
    source = (ROOT / "autocarta" / "webview_bridge.py").read_text(encoding="utf-8")
    route = source[source.index("nres = _new.export_editable_native("):]
    route = route[:route.index('reports.append(("native_editable"')]
    assert "_editable_blocked_warning(" in route
    assert "warnings.append(blocked_warning)" in route


# --------------------------------------------------------------------------- #
# 4. Escáner de salud del lote importado                                      #
# --------------------------------------------------------------------------- #
def _fake_import_batch(tmp_path, monkeypatch, warnings=None):
    bridge = _bridge(tmp_path)
    src = tmp_path / "carta.tif"
    src.write_bytes(b"x")
    monkeypatch.setattr(
        onboarding, "inspect_file", lambda path: _menu_inspected(warnings=warnings))
    res = bridge.commit_design_import_batch(None, {
        "brand_name": "MVC", "primary_category": "General",
        "files": [{"file_path": str(src), "menu_type": "comidas"}],
    })
    assert res["ok"] is True, res
    return bridge, res


def test_import_batch_returns_health_and_clean_summary(tmp_path, monkeypatch):
    bridge, res = _fake_import_batch(tmp_path, monkeypatch)
    health = res["health"]
    assert set(health) == {"status", "summary", "items", "counts"}
    assert set(health["counts"]) == {
        "missing_fonts", "unmatched_prices", "pages_without_prices",
        "icc_assumed", "low_dpi", "shared_background_pages"}

    monkeypatch.setattr(bridge, "_find_manifest", lambda tid, **kwargs: (None, None))
    clean_result = {"ok": True, "template_id": res["results"][0]["template_id"],
                    "file_name": "carta.tif", "warnings": []}
    clean = bridge._build_import_health([clean_result])
    assert clean["status"] == "ok", clean
    assert clean["summary"] == "Todo listo para trabajar", clean
    assert clean["items"] == [], clean
    assert all(value == 0 for value in clean["counts"].values()), clean


def test_import_health_reports_fonts_unmatched_icc_dpi_and_shared_background(
        tmp_path, monkeypatch):
    bridge, res = _fake_import_batch(
        tmp_path, monkeypatch,
        warnings=["Capa duplicada: Platillo Uno aparece dos veces"])
    tid = int(res["results"][0]["template_id"])

    repo = CatalogRepository(bridge.db_path)
    try:
        repo.conn.execute(
            "INSERT INTO blueprint_slots (template_id, slot_key, page_name,"
            " layer_index, layer_path, token_start, token_end, amount_start,"
            " amount_end, original_token, original_amount, status, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, "Pag 1::fantasma::0", "Pag 1", 99, "Pag 1 / fantasma",
             0, 4, 0, 4, "$000", "000", "unmatched", "2026-12-04T00:00:00"))
        repo.conn.commit()
    finally:
        repo.close()

    manifest = {
        "template": {"id": tid}, "source_dpi": 120.0, "icc_assumed": True,
        "pages": [
            {"name": "Pag 1", "slug": "pag1", "shared_background": True,
             "background_info": {"width": 800, "height": 1000, "source_dpi": 120.0},
             "price_layers": [{"layer_index": 0, "line_index": 0,
                               "font_name": "ZZFantasmaNoExisteXYZ"}]},
            {"name": "Pag 2", "slug": "pag2", "shared_background": True,
             "background_info": {"width": 800, "height": 1000, "source_dpi": 300.0},
             "price_layers": []},
        ],
    }
    monkeypatch.setattr(
        bridge, "_find_manifest",
        lambda t, **kwargs: (str(tmp_path / "manifest.json"), manifest))

    health = bridge._build_import_health(res["results"])
    assert health["status"] == "warn", health
    assert health["summary"].startswith("Importada con "), health
    assert health["summary"].endswith(" avisos importantes"), health
    assert health["counts"] == {
        "missing_fonts": 1,
        "unmatched_prices": 1,
        "pages_without_prices": 1,
        "icc_assumed": 1,
        "low_dpi": 1,
        "shared_background_pages": 2,
    }, health
    codes = {item["code"] for item in health["items"]}
    assert {
        "missing_fonts", "unmatched_prices", "pages_without_prices",
        "icc_assumed", "low_dpi", "shared_background_pages", "import_warning",
    } <= codes, codes
    font_item = next(item for item in health["items"] if item["code"] == "missing_fonts")
    assert "ZZFantasmaNoExisteXYZ" in font_item["detail"]
    for item in health["items"]:
        assert item["severity"] in ("warn", "info"), item
        assert item["title"] and item["detail"], item


def test_health_uses_onboarding_builder_when_available(tmp_path, monkeypatch):
    bridge = _bridge(tmp_path)
    expected = {"status": "ok", "summary": "Todo listo para trabajar",
                "items": [], "counts": {"missing_fonts": 0, "unmatched_prices": 0,
                                        "pages_without_prices": 0, "icc_assumed": 0,
                                        "low_dpi": 0, "shared_background_pages": 0}}
    monkeypatch.setattr(
        onboarding, "build_import_health_summary", lambda results: expected,
        raising=False)
    assert bridge._build_import_health([]) == expected


# --------------------------------------------------------------------------- #
# 5. Frontend: avisos en el paso 1 y tarjeta de salud antes de abrir          #
# --------------------------------------------------------------------------- #
def test_step_one_shows_three_warnings_and_chip():
    js = _app_js()
    script = """
const assert = require("node:assert/strict");
""" + _function_source(js, "designStatus") + """
const many = { status: "done", pages_count: 2, warnings: ["A", "B", "C", "D", "E"] };
const badge = designStatus(many);
assert.ok(badge.text.includes("A") && badge.text.includes("B") && badge.text.includes("C"), badge.text);
assert.ok(!badge.text.includes("D"), badge.text);
assert.equal(badge.extraWarns, 2);
assert.equal(badge.title, "A\\nB\\nC\\nD\\nE");
const few = designStatus({ status: "done", warnings: ["Uno", "Dos"] });
assert.equal(few.extraWarns, 0);
assert.ok(few.text.includes("Uno") && few.text.includes("Dos"));
assert.equal(few.title, "Uno\\nDos");
console.log(JSON.stringify({ ok: true }));
"""
    assert _run_node(script) == {"ok": True}
    assert 'class="design-warn-chip"' in js
    assert "badge.title || badge.text" in js


def test_commit_waits_for_health_card_and_has_confirm_button():
    js = _app_js()
    commit = _function_source(js, "commitDesignImportBatch")
    assert 'typeof showImportHealthCard === "function"' in commit
    assert "health.items.length > 0" in commit
    assert "await openImportedCarta()" in commit

    card = _function_source(js, "showImportHealthCard")
    assert '[data-import-health-ok]' in card
    assert "Entendido, abrir carta" in _function_source(js, "importHealthCardHtml")
    assert "typeof importHealthCardHtml === \"function\"" in card

    html = INDEX_HTML.read_text(encoding="utf-8")
    assert 'id="designImportResult" class="result-box" role="status" aria-live="polite"' in html
    css = STYLES_CSS.read_text(encoding="utf-8")
    for token in (".import-health-card", ".import-health-list",
                  ".import-health-item.is-info", ".design-warn-chip"):
        assert token in css, token


def test_health_card_html_renders_spanish_items_and_escapes():
    js = _app_js()
    script = """
const assert = require("node:assert/strict");
""" + _function_source(js, "escapeHtml") + "\n" + _function_source(js, "importHealthCardHtml") + """
const html = importHealthCardHtml({
  summary: "Importada con 2 avisos importantes",
  items: [
    { severity: "warn", title: "Faltan 1 fuente", detail: "Windows <Arial> corta $110" },
    { severity: "info", title: "Color asumido", detail: "" },
  ],
});
assert.ok(html.includes("Salud de la carta importada"));
assert.ok(html.includes("Importada con 2 avisos importantes"));
assert.ok(html.includes('data-import-health-ok="1"'));
assert.ok(html.includes("Entendido, abrir carta"));
assert.ok(html.includes("import-health-item is-warn"));
assert.ok(html.includes("import-health-item is-info"));
assert.ok(html.includes("&lt;Arial&gt;"));
assert.ok(!html.includes("<Arial>"));
assert.equal((html.match(/<li class="import-health-item/g) || []).length, 2);
const empty = importHealthCardHtml({});
assert.ok(empty.includes("Salud de la carta importada"));
assert.ok(!empty.includes("<li"));
console.log(JSON.stringify({ ok: true }));
"""
    assert _run_node(script) == {"ok": True}
