"""Pruebas de regresión derivadas de la auditoría empírica previa a presentación (v1.13.2).

Cubre cada hallazgo real encontrado por los 5 subagentes de auditoría:
1. Excel con nombres duplicados (no debe tronar con IntegrityError UNIQUE).
2. Precios en Excel guardados como texto con símbolo/coma/IND (no deben perderse).
3. Traducción de errores técnicos en WebviewBridge._guard a español claro y validación
   de price_cents no numérico en apply_cell_updates.
4. Escape HTML en mensajes/páginas de auditoría y guard anti doble-clic en runExport (app.js).
5. tokens.py: búsqueda binaria O(log N) en _line_of y rechazo de negativos sueltos (-50).
6. rounding.py: rechazo limpio con ValueError ante NaN/Infinity/None/basura.
7. matcher.py: _price_signal tolerante a amount=None o numérico.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
import zipfile
from decimal import Decimal, InvalidOperation

import pytest
from openpyxl import Workbook

from autocarta.blueprint.matcher import _price_signal
from autocarta.blueprint.tokens import extract_price_tokens
from autocarta.db.repository import CatalogRepository
from autocarta.excel.importer import _as_price, apply_import, preview_import
from autocarta.pricing.rounding import round_price, to_decimal
from autocarta.webview_bridge import _friendly_error, _guard


def _make_workbook(path, rows, sheet="comidas"):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(["Cantidad", "Producto", "Precio Actual", "", "", "", "", "", "", "Precio Final"])
    for r in rows:
        ws.append(r)
    wb.save(path)


def test_excel_duplicate_product_names_do_not_crash_apply(tmp_path):
    """Dos filas con el mismo nombre canónico no deben lanzar sqlite3.IntegrityError."""
    xlsx = tmp_path / "dups.xlsx"
    db = str(tmp_path / "catalog.sqlite")
    _make_workbook(xlsx, [
        ["1 pza", "Tacos al Pastor", 100, "", "", "", "", "", "", 115],
        ["1 pza", "TACOS   al pastor", 100, "", "", "", "", "", "", 129],
        ["1 pza", "Quesadilla", 80, "", "", "", "", "", "", 89],
    ])

    prev = preview_import(xlsx, db, brand="MVC")
    assert len(prev.upserts) == 2
    assert any(s["reason"] == "duplicate_product" for s in prev.skipped)

    applied = apply_import(xlsx, db, brand="MVC")
    assert applied.applied is True
    assert len(applied.upserts) == 2
    assert any(s["reason"] == "duplicate_product" for s in applied.skipped)

    repo = CatalogRepository.open_readonly(db)
    try:
        rows = repo.conn.execute(
            "SELECT p.canonical_name, pp.final_price FROM products p "
            "JOIN product_prices pp ON pp.product_id = p.id ORDER BY p.canonical_name"
        ).fetchall()
        by_name = {r["canonical_name"]: Decimal(r["final_price"]) for r in rows}
        assert by_name["tacos al pastor"] == Decimal("129")
        assert by_name["quesadilla"] == Decimal("89")
        assert repo.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        repo.close()


@pytest.mark.parametrize("raw,expected", [
    ("$125.50", Decimal("125.50")),
    ("$ 120", Decimal("120")),
    ("1,250.50", Decimal("1250.50")),
    ("14€", Decimal("14")),
    ("$120 IND", Decimal("120")),
    ("\xa0145", Decimal("145")),
    ("120 MXN", Decimal("120")),
    ("$1\u200b25", Decimal("125")),
])
def test_as_price_accepts_formatted_text_prices(raw, expected):
    assert _as_price(raw) == expected


@pytest.mark.parametrize("raw", [
    "=C3*1.1",
    "#REF!",
    "355 ml",
    "$100 / $180",
    "125\n150",
    "-50",
    "0.5",
    float("nan"),
    float("inf"),
    True,
    "SOPAS",
])
def test_as_price_rejects_non_single_prices(raw):
    assert _as_price(raw) is None


def test_excel_text_prices_are_imported_not_dropped(tmp_path):
    xlsx = tmp_path / "text_prices.xlsx"
    db = str(tmp_path / "catalog.sqlite")
    _make_workbook(xlsx, [
        ["1 pza", "Café con leche", "$65.00", "", "", "", "", "", "", "$75.50"],
        ["1 pza", "Sopa de tortilla", "$90", "", "", "", "", "", "", "$110 IND"],
        ["1 pza", "Tapas europeas", "12€", "", "", "", "", "", "", "14€"],
    ])
    rep = apply_import(xlsx, db, brand="MVC")
    assert len(rep.upserts) == 3
    names = {u["canonical_name"] for u in rep.upserts}
    assert names == {"cafe con leche", "sopa de tortilla", "tapas europeas"}


def test_friendly_error_translates_technical_exceptions():
    assert "dañado" in _friendly_error(zipfile.BadZipFile("File is not a zip file"))
    assert "abierto" in _friendly_error(PermissionError(13, "Permission denied"))
    assert "numérico" in _friendly_error(InvalidOperation("ConversionSyntax"))
    assert "duplicados" in _friendly_error(sqlite3.IntegrityError("UNIQUE constraint failed"))
    assert "base de datos" in _friendly_error(sqlite3.OperationalError("database is locked"))
    # Errores de dominio en español se conservan intactos.
    assert _friendly_error(ValueError("precio vacio")) == "precio vacio"


def test_guard_never_leaks_badzipfile_english():
    class Dummy:
        @_guard
        def boom(self):
            raise zipfile.BadZipFile("File is not a zip file")

    res = Dummy().boom()
    assert res["ok"] is False
    assert "zip" not in res["error"].lower()
    assert "dañado" in res["error"]


def test_apply_cell_updates_rejects_non_numeric_price_cents(tmp_path):
    from autocarta.webview_bridge import AutoCartaBridge

    bridge = AutoCartaBridge(workspace_dir=str(tmp_path))
    try:
        res = bridge.apply_cell_updates([{"product_price_id": 1, "price_cents": "abc"}])
        assert res["ok"] is False
        assert "AttributeError" not in res["error"]
        assert "to_integral_value" not in res["error"]
    finally:
        bridge.close()


def test_tokens_fast_on_large_input_and_ignores_negative_bare():
    # -50 en columna pura no debe leerse como precio positivo 50
    toks = extract_price_tokens("-50\r100\r120\r140\r160", pure_column=True)
    amounts = [t["amount_str"] for t in toks]
    assert "50" not in amounts
    assert amounts == ["100", "120", "140", "160"]

    # 10 000 líneas deben procesarse en < 1.5 s gracias a búsqueda binaria en _line_of
    big = "\r".join(f"${100 + (i % 900)}" for i in range(10000))
    t0 = time.perf_counter()
    big_toks = extract_price_tokens(big, pure_column=True)
    dt = time.perf_counter() - t0
    assert len(big_toks) == 10000
    assert big_toks[0]["line_index"] == 0
    assert big_toks[-1]["line_index"] == 9999
    assert dt < 1.5, f"extract_price_tokens demasiado lento: {dt:.2f}s"


@pytest.mark.parametrize("bad", [
    None,
    True,
    Decimal("NaN"),
    Decimal("Infinity"),
    Decimal("-Infinity"),
    float("nan"),
    float("inf"),
    "abc",
    "$125",
])
def test_rounding_rejects_invalid_inputs_cleanly(bad):
    with pytest.raises(ValueError):
        to_decimal(bad)
    with pytest.raises(ValueError):
        round_price(bad)


def test_matcher_price_signal_handles_none_and_numeric():
    prod = {"prices": {"base": ("100", "120")}}
    assert _price_signal(None, prod) == (0.0, "sin precio", False)
    boost, _label, _mm = _price_signal(120, prod)
    assert boost > 0
    assert _price_signal(0, prod)[0] == 0.0


def test_app_js_escapes_audit_fields_and_guards_run_export():
    app_js = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "autocarta", "webview_app", "app.js",
    )
    with open(app_js, "r", encoding="utf-8") as fh:
        src = fh.read()
    assert '<span class="audit-page">${escapeHtml(page)}</span>' in src
    assert '<p class="audit-msg">${escapeHtml(message)}</p>' in src
    assert '<span class="audit-page">${page}</span>' not in src
    assert '<p class="audit-msg">${message}</p>' not in src
    assert re.search(r"async function runExport\(\)\s*\{\s*if \(state\.isExporting\) return;", src)
    assert "r.display_section || r.section" in src


def test_generic_psd_folder_section_normalized_to_page_name():
    from autocarta.webview_bridge import _display_section
    from autocarta.onboarding import _section_for

    assert _display_section("Nuevo", "Pag 13") == "Pag 13"
    assert _display_section("Copia", "Pag 5") == "Pag 5"
    assert _display_section("ENSALADAS", "Pag 3") == "ENSALADAS"
    assert _section_for("Pag 13 / Nuevo / $58 $59", {}, [], "Pag 13") == "Pag 13"


def test_standalone_move_dish_with_price_noop_when_zero_shift():
    import numpy as np
    from autocarta.exporter import standalone_exporter as SE

    bg = np.full((200, 300, 4), 10, dtype=np.uint8)
    # Poner una "foto" rica en el fondo que NO debe barrerse si ningún plato se movió
    bg[60:160, 20:180] = np.arange(160, dtype=np.uint8)[None, :, None] % 200
    arr = bg.copy()
    layout = {"rows": [(20, 50), (70, 100), (120, 150)], "block": (20, 150), "x0": 20, "x1": 180}
    res = SE._move_dish_with_price(arr, bg, layout, [0.0, 0.0, 0.0], [0.0, 0.0, 0.0])
    assert res is None
    assert np.array_equal(arr, bg)


def test_standalone_move_dish_with_price_preserves_unmoved_rows_and_photos():
    import numpy as np
    from autocarta.exporter import standalone_exporter as SE

    bg = np.full((200, 300, 4), 20, dtype=np.uint8)
    bg[60:110, 30:180] = 177  # zona intermedia intacta (descripción / foto)
    arr = bg.copy()
    layout = {"rows": [(10, 40), (120, 150)], "block": (10, 150), "x0": 30, "x1": 180}
    res = SE._move_dish_with_price(arr, bg, layout, [0.0, 10.0], [0.0, 0.0])
    assert res is not None
    # Fila 0 (quieta) y zona intermedia (60..110) deben quedar 100% intactas
    assert np.array_equal(arr[10:40, 30:180], bg[10:40, 30:180])
    assert np.array_equal(arr[60:110, 30:180], bg[60:110, 30:180])


def test_export_modal_advanced_css_prevents_clipping():
    css_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "autocarta", "webview_app", "styles.css",
    )
    with open(css_path, "r", encoding="utf-8") as fh:
        css = fh.read()
    assert "#exportModal .modal-body > *" in css
    assert ".export-advanced[open]" in css
    assert "overflow: visible;" in css


def test_single_page_export_preserves_all_page_roots_in_bridge_and_onboarding():
    onb_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "autocarta", "onboarding.py",
    )
    bridge_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "autocarta", "webview_bridge.py",
    )
    with open(onb_path, "r", encoding="utf-8") as fh:
        onb_src = fh.read()
    with open(bridge_path, "r", encoding="utf-8") as fh:
        br_src = fh.read()
    assert 'data["all_page_roots"] =' in br_src
    assert '"fullres_v2"' in br_src
    assert "all_roots.add(gname)" in onb_src


def test_delete_brand_persists_even_after_discard_on_close(tmp_path):
    """Eliminar un proyecto debe quedar permanente aunque luego se descarten cambios al cerrar."""
    from autocarta.webview_bridge import AutoCartaBridge

    ws = tmp_path / "ws"
    ws.mkdir()
    db_path = str(ws / "data" / "autocarta.sqlite")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    repo = CatalogRepository(db_path)
    b1 = repo.ensure_brand("ALPHA", "Proyecto Alpha")
    v1 = repo.ensure_variant(b1, "General")
    repo.ensure_brand("BETA", "Proyecto Beta")
    p1, _ = repo.get_or_create_product(b1, "comidas", "Pag 1", "taco", "Taco", None, None)
    repo.insert_price(p1["id"], v1, "base", active=1, current_price="100", final_price="100")
    repo.conn.commit()
    repo.close()

    bridge = AutoCartaBridge(workspace_dir=str(ws))
    try:
        # 1) Borrar ALPHA (limpio) y BETA (después de marcar sesión sucia como tras importar algo)
        res1 = bridge.delete_brand("ALPHA")
        assert res1["ok"] is True, res1
        bridge._session_dirty = True
        res2 = bridge.delete_brand("BETA")
        assert res2["ok"] is True, res2
        # 2) Cerrar eligiendo "Descartar cambios" (discard_changes=True)
        close_res = bridge.confirm_app_close(None, True)
        assert close_res["ok"] is True, close_res
    finally:
        bridge.close()

    # 3) Reabrir: ninguna de las 2 marcas borradas debe haber resucitado
    repo2 = CatalogRepository.open_readonly(db_path)
    try:
        codes = [r[0] for r in repo2.conn.execute("SELECT code FROM brands ORDER BY code")]
        assert codes == [], f"Marcas resucitadas tras descartar sesión: {codes}"
    finally:
        repo2.close()


def test_variable_font_fvar_instances_and_live_cache_invalidation(monkeypatch):
    """Las fuentes variables (tabla fvar) deben exponer todas sus instancias y refrescarse en vivo."""
    import struct
    from autocarta.inspector import fonts_check as FC
    from autocarta.engines import standalone_renderer as SR
    from autocarta.exporter import standalone_exporter as SE

    # Construir un SFNT mínimo en memoria con tablas 'name' + 'fvar' (Thin=100, Light=300, Bold=700)
    entries = [
        (1, "Work Sans"),
        (2, "Regular"),
        (4, "Work Sans Regular"),
        (6, "WorkSans-Regular"),
        (256, "Thin"),
        (257, "WorkSansRoman-Thin"),
        (258, "Light"),
        (259, "WorkSansRoman-Light"),
        (260, "Bold"),
        (261, "WorkSansRoman-Bold"),
    ]
    str_blob = bytearray()
    recs = bytearray()
    for nid, txt in entries:
        enc = txt.encode("utf-16-be")
        recs.extend(struct.pack(">HHHHHH", 3, 1, 0x0409, nid, len(enc), len(str_blob)))
        str_blob.extend(enc)
    name_tbl = struct.pack(">HHH", 0, len(entries), 6 + len(recs)) + bytes(recs) + bytes(str_blob)
    # fvar: 1 axis (wght 100..900), 3 instances (Thin, Light, Bold) with postScriptNameID
    fvar_hdr = struct.pack(">HHHHHHHH", 1, 0, 16, 2, 1, 20, 3, 10)
    axis_rec = b"wght" + struct.pack(">iiiHH", 100 << 16, 400 << 16, 900 << 16, 0, 256)
    inst_recs = (
        struct.pack(">HHiH", 256, 0, 100 << 16, 257)
        + struct.pack(">HHiH", 258, 0, 300 << 16, 259)
        + struct.pack(">HHiH", 260, 0, 700 << 16, 261)
    )
    fvar_tbl = fvar_hdr + axis_rec + inst_recs
    # SFNT header + 2 table directory entries
    off_name = 12 + 2 * 16
    off_fvar = off_name + len(name_tbl)
    sfnt = (
        struct.pack(">IHHHH", 0x00010000, 2, 32, 1, 0)
        + b"name" + struct.pack(">III", 0, off_name, len(name_tbl))
        + b"fvar" + struct.pack(">III", 0, off_fvar, len(fvar_tbl))
        + name_tbl
        + fvar_tbl
    )
    parsed = FC._parse_sfnt(sfnt, 0)
    ps_names = {p["postscript"] for p in parsed}
    assert {"WorkSans-Thin", "WorkSans-Light", "WorkSans-Bold"} <= ps_names
    light = next(p for p in parsed if p["postscript"] == "WorkSans-Light")
    assert light["alt_postscript"] == "WorkSansRoman-Light"
    assert light["variation_axes"] == [300.0]

    # Simular instalación en vivo: firma cambia -> SE._installed() invalida caché sin reiniciar
    fake_installed_1 = {"fonts": [], "postscript_names": set(), "families": set(), "registry": {}, "directories": []}
    fake_installed_2 = {
        "fonts": [{**p, "file": "C:\\Fake\\WorkSans-VariableFont_wght.ttf"} for p in parsed],
        "postscript_names": {p["postscript"] for p in parsed} | {p["alt_postscript"] for p in parsed if p.get("alt_postscript")},
        "families": {"Work Sans"},
        "registry": {},
        "directories": [],
    }
    state = {"sig": ("v1",), "data": fake_installed_1}
    monkeypatch.setattr(FC, "fast_fonts_signature", lambda: state["sig"])
    monkeypatch.setattr(FC, "scan_installed_fonts", lambda: state["data"])
    with pytest.raises(FileNotFoundError):
        SE.resolve_font_spec("WorkSans-Light")
    # Instalar fuente en caliente (sin reiniciar proceso)
    state["sig"] = ("v2",)
    state["data"] = fake_installed_2
    fpath, axes = SE.resolve_font_spec("WorkSans-Light")
    assert fpath == "C:\\Fake\\WorkSans-VariableFont_wght.ttf"
    assert axes == (300.0,)
    # También resuelve el alias fvar PostScript
    fpath2, axes2 = SR.resolve_font_spec("WorkSansRoman-Thin", fake_installed_2)
    assert fpath2 == "C:\\Fake\\WorkSans-VariableFont_wght.ttf"
    assert axes2 == [100.0]
    # list_installed_font_families expone las 3 variaciones
    fams = FC.list_installed_font_families(fake_installed_2)
    ws_styles = fams.get("WorkSans") or {}
    assert {"Thin", "Light", "Bold"} <= set(ws_styles.keys())


def test_derive_brand_code_does_not_merge_distinct_projects_with_same_prefix(tmp_path):
    """Dos proyectos distintos con el mismo prefijo de 8 letras no deben fusionarse."""
    from autocarta.onboarding import _derive_brand_code

    db = str(tmp_path / "brands.sqlite")
    repo = CatalogRepository(db)
    try:
        c1 = _derive_brand_code("Sin título - 26 de noviembre 21.47.02", "a.psd", repo.conn)
        repo.ensure_brand(c1, "Sin título - 26 de noviembre 21.47.02")
        # Mismo nombre exacto -> reutiliza el mismo proyecto
        assert _derive_brand_code("Sin título - 26 de noviembre 21.47.02", "a2.psd", repo.conn) == c1
        # Nombre diferente con el mismo prefijo "Sin título" -> código nuevo separado
        c2 = _derive_brand_code("Sin título - 26 de noviembre 21.18.22", "b.psd", repo.conn)
        assert c2 != c1
        repo.ensure_brand(c2, "Sin título - 26 de noviembre 21.18.22")
        c3 = _derive_brand_code("Sin título - otro", "c.psd", repo.conn)
        assert c3 not in (c1, c2)
    finally:
        repo.close()




