"""Pilar 4 v1.17.0: version visible, revinculacion de maestros y keep_open.

Cubre:
  * ``get_bootstrap()`` expone ``app_version`` y la UI pinta ``#appVersionBadge``.
  * ``relink_template_masters()`` reconecta por nombre exacto (case-insensitive),
    reporta lo que falta y actualiza ``templates.file_path`` en SQLite.
  * ``get_export_preflight()`` pasa de ``has_unlinked_masters=True`` a ``False``.
  * ``app.js`` tiene el boton 1-clic y el flujo pick -> relink -> preflight.
  * ``export_formats()`` pasa ``keep_open`` a Photoshop en los archivos
    intermedios del lote y conserva los ``warnings`` del exportador.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from autocarta import __version__
from autocarta.db.schema import init_db
from autocarta.webview_bridge import AutoCartaBridge

NOW = "2026-12-04T10:00:00"
UI_DIR = ROOT / "autocarta" / "webview_app"


def _make_bridge(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    db = tmp_path / "catalog.sqlite"
    conn = sqlite3.connect(str(db))
    init_db(conn)
    brand_id = conn.execute(
        "INSERT INTO brands (code, name, created_at) VALUES ('MVC', 'Mi Viejo Café', ?)",
        (NOW,)).lastrowid
    variant_id = conn.execute(
        "INSERT INTO variants (brand_id, code, name) VALUES (?, 'puebla', 'Puebla')",
        (brand_id,)).lastrowid
    conn.commit()
    conn.close()
    bridge = AutoCartaBridge(
        workspace_dir=str(ws), db_path=str(db),
        compiled_root=str(tmp_path / "compiled"),
        exports_root=str(tmp_path / "exports"))
    return bridge, int(brand_id), int(variant_id)


def _add_template(bridge, brand_id, variant_id, name, file_name, file_path=""):
    conn = sqlite3.connect(bridge.db_path)
    try:
        tid = conn.execute(
            "INSERT INTO templates (brand_id, variant_id, menu_type, name,"
            " file_path, file_name, rel_path, metadata_json, created_at)"
            " VALUES (?, ?, 'comidas', ?, ?, ?, '', '{}', ?)",
            (brand_id, variant_id, name, file_path, file_name, NOW)).lastrowid
        conn.commit()
    finally:
        conn.close()
    return int(tid)


def test_bootstrap_exposes_app_version_and_ui_paints_badge(tmp_path):
    bridge, _, _ = _make_bridge(tmp_path)
    boot = bridge.get_bootstrap()
    assert boot["ok"], boot.get("error")
    assert boot["app_version"] == __version__

    html = (UI_DIR / "index.html").read_text(encoding="utf-8")
    js = (UI_DIR / "app.js").read_text(encoding="utf-8")
    css = (UI_DIR / "styles.css").read_text(encoding="utf-8")
    assert 'id="appVersionBadge"' in html
    assert "app-version-badge" in html and ".app-version-badge" in css
    assert "app_version" in js
    assert "appVersionBadge" in js
    assert "badge.textContent = `v${appVersion}`" in js
    assert "document.title = `AutoCarta v${appVersion}`" in js


def test_pick_masters_folder_returns_path_or_cancel(tmp_path, monkeypatch):
    bridge, _, _ = _make_bridge(tmp_path)
    monkeypatch.setattr(bridge, "_dialog", lambda *a, **k: {
        "ok": True, "path": str(tmp_path / "maestros")})
    assert bridge.pick_masters_folder() == {
        "ok": True, "path": str(tmp_path / "maestros")}
    monkeypatch.setattr(bridge, "_dialog", lambda *a, **k: {
        "ok": False, "error": "Seleccion cancelada"})
    assert bridge.pick_masters_folder() == {"ok": False, "cancelled": True}


def test_relink_template_masters_by_exact_name_and_preflight_flips(tmp_path):
    bridge, brand_id, variant_id = _make_bridge(tmp_path)
    masters = tmp_path / "maestros"
    specs = [
        ("Carta Comidas Puebla", "Carta Comidas Puebla.tif",
         masters / "Comidas" / "carta comidas puebla.TIF"),
        ("Carta Bebidas Puebla", "Carta Bebidas Puebla.tif",
         masters / "Bebidas" / "CARTA BEBIDAS PUEBLA.tif"),
        ("Carta Desayunos Puebla", "Carta Desayunos Puebla.tif",
         masters / "Desayunos" / "sub" / "Carta Desayunos Puebla.tif"),
    ]
    tids = []
    for name, file_name, path in specs:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake-tif")
        tids.append(_add_template(bridge, brand_id, variant_id, name, file_name))
    missing_tid = _add_template(
        bridge, brand_id, variant_id, "Carta Postres Puebla",
        "Carta Postres Puebla.tif")

    before = bridge.get_export_preflight(tids, "puebla")
    assert before["ok"], before.get("error")
    assert before["has_unlinked_masters"] is True
    assert len(before["unlinked_masters"]) == 3

    res = bridge.relink_template_masters(str(masters), brand_id=brand_id)
    assert res["ok"] is True, res.get("error")
    assert res["linked_count"] == 3
    assert res["missing_count"] == 1
    assert res["still_missing"][0]["template_id"] == missing_tid
    assert {item["template_id"] for item in res["linked"]} == set(tids)
    for item in res["linked"]:
        assert Path(item["file_path"]).is_file()

    conn = sqlite3.connect(bridge.db_path)
    try:
        stored = dict(conn.execute(
            "SELECT id, file_path FROM templates WHERE id IN (?,?,?)", tids))
    finally:
        conn.close()
    for tid in tids:
        assert stored[tid] and Path(stored[tid]).is_file()

    after = bridge.get_export_preflight(tids, "puebla")
    assert after["ok"], after.get("error")
    assert after["has_unlinked_masters"] is False
    assert after["unlinked_masters"] == []


def test_relink_never_guesses_when_two_masters_share_the_same_name(tmp_path):
    bridge, brand_id, variant_id = _make_bridge(tmp_path)
    masters = tmp_path / "maestros"
    for folder in ("Puebla", "Zacatlán"):
        path = masters / folder / "Carta Comidas.tif"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fake-tif")
    tid = _add_template(
        bridge, brand_id, variant_id, "Carta Comidas", "Carta Comidas.tif")

    res = bridge.relink_template_masters(str(masters), brand_id=brand_id)
    assert res["ok"] is True
    assert res["linked_count"] == 0
    assert res["missing_count"] == 1
    assert res["still_missing"][0]["template_id"] == tid

    conn = sqlite3.connect(bridge.db_path)
    try:
        assert conn.execute(
            "SELECT file_path FROM templates WHERE id=?", (tid,)).fetchone()[0] == ""
    finally:
        conn.close()


def test_app_js_has_relink_button_and_pick_relink_preflight_flow():
    js = (UI_DIR / "app.js").read_text(encoding="utf-8")
    html = (UI_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="exportRelinkNotice"' in html
    assert "btnRelinkMastersExport" in js
    assert 'api("pick_masters_folder")' in js
    assert 'api("relink_template_masters", picked.path, brandId)' in js
    pick_at = js.index('api("pick_masters_folder")')
    relink_at = js.index('api("relink_template_masters", picked.path, brandId)')
    preflight_at = js.index("await refreshExportPreflight();", relink_at)
    assert pick_at < relink_at < preflight_at
    assert "Se vincularon ${linked} de ${total} archivos maestros" in js
    assert "res.has_unlinked_masters === true" in js
    assert "Faltan ubicar ${total} archivo(s) maestro(s)" in js


def test_export_formats_passes_keep_open_and_keeps_warnings(tmp_path, monkeypatch):
    bridge, brand_id, variant_id = _make_bridge(tmp_path)
    tids = []
    for idx in range(3):
        master = tmp_path / "masters" / ("carta_%d.tif" % idx)
        master.parent.mkdir(parents=True, exist_ok=True)
        master.write_bytes(b"fake-master")
        tids.append(_add_template(
            bridge, brand_id, variant_id, "Carta %d" % idx,
            master.name, str(master)))

    from autocarta import doctor
    from autocarta.engines import photoshop_bridge as PB
    from autocarta.exporter import photoshop_exporter as PE

    monkeypatch.setattr(doctor, "run_doctor", lambda *a, **k: {
        "ok": True, "errors": [], "warnings": [], "counts": {}})
    monkeypatch.setattr(bridge, "_collect_catalog_overflows", lambda *a, **k: {
        "ok": True, "items": [], "blocking_items": [], "overflow_count": 0})
    monkeypatch.setattr(bridge, "_resolve_render_engine", lambda *a, **k: {
        "render_engine": "photoshop",
        "effective_engine": "photoshop",
        "photoshop_available": True,
        "photoshop_running": False,
        "photoshop_exe": "C:/Fake/Photoshop.exe",
    })

    calls = []

    def fake_export(source_tif, db_path, template_id, out_dir, compiled_dir=None,
                    variant_id=None, actions=None, editable_name=None,
                    timeout_s=900.0, inspect_result=None, text_fixes=None,
                    dish_removals=None, keep_open=None,
                    icc_profile="Coated FOGRA39"):
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / ("carta_%s_editable.tif" % template_id)
        path.write_bytes(b"fake-editable-tiff")
        calls.append({"template_id": template_id, "keep_open": keep_open,
                      "icc_profile": icc_profile})
        return {"ok": True, "editable_tiff": str(path),
                "warnings": ["aviso del exportador %s" % template_id],
                "text_fixes_applied": [], "dish_removals_summary": {}}

    monkeypatch.setattr(PE, "export_updated_tiff", fake_export)
    formats = {"jpg": False, "pdf_cmyk": False, "tif_editable": True}

    monkeypatch.setattr(PB, "is_photoshop_running", lambda: False)
    first = bridge.export_formats(
        tids, "puebla", formats=formats, output_dir=str(tmp_path / "out1"))
    assert first["ok"] is True, first.get("error")
    assert [c["keep_open"] for c in calls] == [True, True, False]
    assert [c["icc_profile"] for c in calls] == ["Coated FOGRA39"] * 3
    assert any("aviso del exportador" in w for w in first["warnings"])

    calls.clear()
    monkeypatch.setattr(PB, "is_photoshop_running", lambda: True)
    second = bridge.export_formats(
        tids, "puebla", formats=formats, output_dir=str(tmp_path / "out2"))
    assert second["ok"] is True, second.get("error")
    assert [c["keep_open"] for c in calls] == [True, True, True]
    assert any("aviso del exportador" in w for w in second["warnings"])
