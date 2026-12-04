"""Pruebas de los 4 arreglos de Bridge + UI (Excel multi-sucursal, Revisor,
Vista Previa en pantalla dividida y Fuentes intuitivas).

Los chequeos de UI leen el código fuente porque app.js no tiene runner de JS
en la suite; los del puente sí ejecutan el comportamiento real.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from openpyxl import Workbook

from autocarta.db.schema import init_db
from autocarta.inspector import fonts_check
from autocarta.webview_bridge import AutoCartaBridge

NOW = "2026-12-04T00:00:00+00:00"
WEB = Path(__file__).resolve().parents[1] / "autocarta" / "webview_app"
APP_JS = (WEB / "app.js").read_text(encoding="utf-8")
INDEX_HTML = (WEB / "index.html").read_text(encoding="utf-8")
STYLES_CSS = (WEB / "styles.css").read_text(encoding="utf-8")


def _function_body(source: str, name: str) -> str:
    match = re.search(r"(?:async\s+)?function\s+%s\s*\(" % re.escape(name), source)
    assert match, "no existe la función %s" % name
    start = match.start()
    depth = 0
    seen = False
    for pos in range(source.find("{", start), len(source)):
        char = source[pos]
        if char == "{":
            depth += 1
            seen = True
        elif char == "}":
            depth -= 1
            if seen and depth == 0:
                return source[start:pos + 1]
    raise AssertionError("función %s sin cierre" % name)


# --------------------------------------------------------------------------- #
# DB + Excel de apoyo
# --------------------------------------------------------------------------- #
def _make_db(path):
    conn = sqlite3.connect(str(path))
    init_db(conn)
    brand_id = conn.execute(
        "INSERT INTO brands (code, name, created_at) VALUES ('MVC','Mi Viejo Café',?)",
        (NOW,)).lastrowid
    conn.execute(
        "INSERT INTO variants (brand_id, code, name) VALUES (?,'puebla','Puebla')",
        (brand_id,))
    conn.execute(
        "INSERT INTO variants (brand_id, code, name) VALUES (?,'teziu','Teziutlán')",
        (brand_id,))
    conn.commit()
    conn.close()
    return brand_id


def _write_xlsx(path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Puebla"
    ws.append(["Platillo", "Precio actual", "Precio final"])
    ws.append(["Chilaquiles", 90, 99])
    ws.append(["Huevos rancheros", 120, 125])
    ws2 = wb.create_sheet("Teziutlán")
    ws2.append(["Platillo", "Precio actual", "Precio final"])
    ws2.append(["Sopa de tortilla", 80, 85])
    wb.save(path)


def _bridge(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    db = tmp_path / "catalog.sqlite"
    _make_db(db)
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db),
                             compiled_root=str(tmp_path / "compiled"),
                             exports_root=str(tmp_path / "exports"))
    return bridge


# --------------------------------------------------------------------------- #
# 1) Bridge
# --------------------------------------------------------------------------- #
def test_inspect_excel_for_import_lists_sheets_and_price_columns(tmp_path):
    bridge = _bridge(tmp_path)
    xlsx = tmp_path / "carta.xlsx"
    _write_xlsx(xlsx)

    res = bridge.inspect_excel_for_import(str(xlsx), "MVC", "Puebla")

    assert res["ok"] is True
    sheets = {s["sheet_name"]: s for s in res["sheets"]}
    assert set(sheets) == {"Puebla", "Teziutlán"}
    for sheet in sheets.values():
        names = [opt["name"] for opt in sheet["price_col_options"]]
        assert "Precio final" in names
        assert sheet["recommended_price_col"] == "Precio final"
        assert "row_count" in sheet
    assert sheets["Puebla"]["row_count"] == 2
    assert sheets["Puebla"]["matched_variant_name"] == "Puebla"


def test_inspect_excel_for_import_has_graceful_fallback(tmp_path, monkeypatch):
    bridge = _bridge(tmp_path)
    xlsx = tmp_path / "carta.xlsx"
    _write_xlsx(xlsx)
    from autocarta import onboarding

    monkeypatch.delattr(onboarding, "inspect_excel_for_import", raising=False)
    res = bridge.inspect_excel_for_import(str(xlsx), "MVC", "Puebla")

    assert res["ok"] is True
    assert {s["sheet_name"] for s in res["sheets"]} == {"Puebla", "Teziutlán"}


def test_import_universal_excel_passes_selected_sheets(tmp_path, monkeypatch):
    bridge = _bridge(tmp_path)
    calls = {}

    def fake_import(xlsx_path, db_path, brand_code, category_code, name_col, price_col,
                    sheet_name=None, menu_type=None, dry_run=True, all_sheets=False,
                    package_price_col=None, family_col=None, selected_sheets=None):
        calls.update({
            "sheet_name": sheet_name, "all_sheets": all_sheets,
            "selected_sheets": selected_sheets, "dry_run": dry_run,
        })
        return {"ok": True, "matched": 2, "changed": []}

    from autocarta import onboarding
    monkeypatch.setattr(onboarding, "import_universal_excel", fake_import)

    res = bridge.import_universal_excel(
        "carta.xlsx", "MVC", "puebla", "Platillo", "Precio final",
        "Puebla", None, False, False, None, None, ["Puebla"])

    assert res["ok"] is True
    assert calls["selected_sheets"] == ["Puebla"]
    assert calls["all_sheets"] is False
    assert calls["sheet_name"] == "Puebla"


def test_import_universal_excel_without_selected_sheets_support(tmp_path, monkeypatch):
    bridge = _bridge(tmp_path)

    def fake_import(xlsx_path, db_path, brand_code, category_code, name_col, price_col,
                    sheet_name=None, menu_type=None, dry_run=True, all_sheets=False):
        return {"ok": True, "matched": 1, "changed": []}

    from autocarta import onboarding
    monkeypatch.setattr(onboarding, "import_universal_excel", fake_import)

    res = bridge.import_universal_excel(
        "carta.xlsx", "MVC", "puebla", "Platillo", "Precio", "Puebla",
        None, False, False, None, None, ["Puebla"])

    assert res["ok"] is True


def test_save_font_overrides_deletes_none_and_reports_applied_count(tmp_path, monkeypatch):
    bridge = _bridge(tmp_path)
    monkeypatch.setattr(fonts_check, "scan_installed_fonts", lambda: {})
    monkeypatch.setattr(
        fonts_check, "check_fonts",
        lambda fonts, installed: {"details": {str(f): {"installed": True} for f in fonts}})

    saved = bridge.save_font_overrides(
        {"Arial-BoldMT": {"target_postscript": "Helvetica-Bold",
                          "target_family": "Helvetica", "target_style": "bold"}})
    assert saved["ok"] is True
    assert saved["applied_count"] == 1
    assert saved["count"] == 1
    assert "Arial-BoldMT" in fonts_check.load_font_overrides(bridge.db_path)

    deleted = bridge.save_font_overrides({"Arial-BoldMT": None})
    assert deleted["ok"] is True
    assert deleted["applied_count"] == 1
    assert deleted["count"] == 0
    assert "Arial-BoldMT" not in fonts_check.load_font_overrides(bridge.db_path)


# --------------------------------------------------------------------------- #
# 2) Excel multi-hoja / multi-sucursal en la UI
# --------------------------------------------------------------------------- #
def test_excel_sheet_picker_markup_and_wiring():
    assert 'id="xlsxSheets"' in INDEX_HTML
    assert 'id="xlsxImportResult"' in INDEX_HTML
    assert 'api("inspect_excel_for_import", path, brandCode' in APP_JS
    assert "Carta destino:" in APP_JS
    assert "price_col_options" in APP_JS
    assert "data-xlsx-price-col" in APP_JS
    assert "No se encontró ningún platillo coincidente. Revisa la hoja o columna de precio." in APP_JS
    assert "Se aplicaron" in APP_JS and "Se ignoraron" in APP_JS


def test_excel_selected_sheets_are_sent_instead_of_all_sheets():
    body = _function_body(APP_JS, "importXlsxBook")
    assert "[sheet.sheet_name]" in body
    assert "sheet.priceCol" in body
    apply_body = _function_body(APP_JS, "applyQuickPrices")
    assert "importXlsxBook(" in apply_body
    assert "renderXlsxImportResult(" in apply_body
    assert "hasIssues" in apply_body
    assert "all_sheets=true" not in APP_JS
    assert "import_universal_excel" in APP_JS


def test_excel_sync_chips_keep_branch():
    pick_body = _function_body(APP_JS, "excelSyncPick")
    assert "variant_hint" in pick_body
    assert "matched_variant" in pick_body
    render_body = _function_body(APP_JS, "renderExcelSync")
    assert "esync-branch" in render_body
    assert "Base / sin sucursal" in render_body


# --------------------------------------------------------------------------- #
# 3) Revisor de carta
# --------------------------------------------------------------------------- #
def test_audit_walk_switches_template_and_menu_before_page_lookup():
    body = _function_body(APP_JS, "openAuditWalkAt")
    refresh_at = body.find("refreshActiveContext({ skipRender: true })")
    lookup_after = body.find("targetPage = auditPageForItem(entry.item)", refresh_at)
    assert refresh_at > 0
    assert lookup_after > refresh_at
    assert "state.activeCategory = targetCat" in body
    assert "tpl.menu_type" in body
    assert "en esta carta" not in body
    assert "«${tplName}»" in body


def test_audit_page_label_does_not_duplicate_the_word_page():
    body = _function_body(APP_JS, "auditPageLabel")
    code = "\n".join(line for line in body.splitlines()
                     if not line.strip().startswith("//"))
    assert "Página ${page}" not in code
    assert "Página Pag" not in code
    assert "pageNumberFromName" in code


def test_audit_bulk_select_buttons_exist():
    text_body = _function_body(APP_JS, "renderAuditText")
    assert "auditBulkBarHtml()" in text_body
    bar_body = _function_body(APP_JS, "auditBulkBarHtml")
    assert 'data-audit-bulk="select-text"' in bar_body
    assert 'data-audit-bulk="clear-text"' in bar_body
    removals_body = _function_body(APP_JS, "renderAuditRemovals")
    assert 'data-audit-bulk="select-dish"' in removals_body
    assert 'data-audit-bulk="clear-dish"' in removals_body
    click_body = _function_body(APP_JS, "onAuditActionClick")
    assert "select-text" in click_body and "select-dish" in click_body
    assert "Seleccionar todos" in APP_JS and "Deseleccionar todos" in APP_JS


def test_audit_text_shows_dish_card_and_layer():
    body = _function_body(APP_JS, "renderAuditText")
    assert "auditTextHeadHtml" in body
    head = _function_body(APP_JS, "auditTextHeadHtml")
    assert "audit-dish-name" in head
    ctx = _function_body(APP_JS, "auditContextLine")
    assert "Capa:" in ctx
    assert "template_name" in _function_body(APP_JS, "auditItemContext")
    diff = _function_body(APP_JS, "renderAuditDiff")
    assert "auditContextLine" in diff
    assert "section" in diff


# --------------------------------------------------------------------------- #
# 4) Vista Previa en hoja + pantalla dividida
# --------------------------------------------------------------------------- #
def test_sheet_proof_never_auto_closes_on_resize():
    assert "if (state.sheetProofOpen && window.innerWidth < 1200)" not in APP_JS
    assert "window.innerWidth < 1200" not in APP_JS


def test_sheet_layout_migrates_v1_to_v2_with_proof_open():
    body = _function_body(APP_JS, "loadSheetLayout")
    assert 'autocarta.sheet.layout.v2' in APP_JS
    assert '".v1"' in body
    assert "legacyKey" in body
    assert "sheetProofOpen: true" in body
    assert ": true;" in body  # default abierto en instalación nueva


def test_sheet_proof_css_keeps_side_by_side_on_half_screen():
    assert "@media (min-width: 760px) and (max-width: 1199px)" in STYLES_CSS
    assert "min(var(--sheet-proof-width, 320px), 42vw)" in STYLES_CSS
    assert "@media (max-width: 759px)" in STYLES_CSS
    assert "min(var(--sheet-proof-width, 320px), 54vw, 100%)" in STYLES_CSS
    assert "min(var(--sheet-proof-width, 360px), 100%)" not in STYLES_CSS


def test_preview_split_resize_does_not_overwrite_user_ratio():
    body = _function_body(APP_JS, "applyPreviewSplit")
    assert "paintedOnly" in body
    assert "if (!paintedOnly) state.previewSplitPct" in body
    assert "state.previewSplitPct, false, false, null, true" in APP_JS


# --------------------------------------------------------------------------- #
# 5) Fuentes intuitivas
# --------------------------------------------------------------------------- #
def test_font_table_auto_selects_style_and_allows_any_style():
    body = _function_body(APP_JS, "fillFontStyleSelect")
    assert "select.value = chosen" in body
    assert "bestScore" in body
    assert "opt.disabled" not in body
    assert "Sin estilo" not in body


def test_font_table_sends_null_to_remove_override():
    body = _function_body(APP_JS, "collectPendingFontOverrides")
    assert "pending[font.source_font] = null" in body
    assert "Sin reemplazo" in APP_JS


def test_save_and_reset_fonts_refresh_warning_immediately():
    save_body = _function_body(APP_JS, "saveFontOverrides")
    ordered = ["refreshFontOverview()", "refreshExportPreflight()",
               "clearProofImageCache()", "renderLiveProof()"]
    positions = [save_body.find(call) for call in ordered]
    assert all(pos > 0 for pos in positions), positions
    assert positions == sorted(positions)
    assert "applied_count" in save_body
    reset_body = _function_body(APP_JS, "resetFontOverrides")
    for call in ("refreshFontOverview()", "refreshExportPreflight()",
                 "clearProofImageCache()", "renderLiveProof()"):
        assert call in reset_body
