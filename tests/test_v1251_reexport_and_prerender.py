"""v1.25.1-C: persistencia al re-exportar, friccion keep_open y pre-render.

Bug 2 (en vivo, ``Marea.tif``): la 1a exportacion aplicaba la correccion
de titulo y la marcaba ``applied``; la 2a partia otra vez del maestro
original pero el puente ya no pasaba ese ``text_fix`` y el titulo se
revertia con ``ok=True``. Aqui: tras marcarse aplicada, la 2a y 3a
exportacion reenvian la correccion, y una omitida (``skipped``) jamas
se marca aplicada (A2 intacto).
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge

NOW = "2026-11-24T00:00:00+00:00"


def _bridge_project(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    db = str(ws / "data" / "autocarta.sqlite")
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    repo = CatalogRepository(db)
    try:
        brand = repo.ensure_brand("TEST", "Test Brand")
        variant = repo.ensure_variant(brand, "General", "General")
        master = ws / "master_A.tif"
        master.write_bytes(b"II*\x00" + b"\x00" * 64)
        comp = ws / "compiled" / "carta_a"
        comp.mkdir(parents=True, exist_ok=True)
        (comp / "pag1.tif").write_bytes(b"II*\x00" + b"\x00" * 32)
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name,"
            " file_path, metadata_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (brand, variant, "comidas", "Carta A", str(master), "{}", NOW))
        tid = int(cur.lastrowid)
        repo.conn.commit()
        manifest = {
            "slug": "carta_a", "dpi": 300.0,
            "template": {"id": tid, "name": "Carta A", "variant_id": variant},
            "pages": [{"name": "Pag 1", "slug": "pag1",
                       "background": "pag1.tif", "width": 80, "height": 100,
                       "dpi": 300.0, "price_layers": []}],
        }
        (comp / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    finally:
        repo.close()
    bridge = AutoCartaBridge(
        workspace_dir=str(ws), db_path=db,
        compiled_root=str(ws / "compiled"), exports_root=str(ws / "exports"))
    bridge._check_license_gate = lambda: None
    return bridge, tid, variant


def _photoshop_engine(bridge, monkeypatch, running=False, doctor_warnings=None):
    eng = {"render_engine": "photoshop", "effective_engine": "photoshop",
           "photoshop_available": True, "photoshop_running": running,
           "photoshop_exe": "Photoshop.exe"}
    monkeypatch.setattr(bridge, "_resolve_render_engine",
                        lambda *a, **k: dict(eng))
    monkeypatch.setattr("autocarta.engines.photoshop_bridge.is_photoshop_running",
                        lambda: running)
    monkeypatch.setattr(
        "autocarta.doctor.run_doctor",
        lambda *a, **k: {"ok": True, "errors": [],
                         "warnings": list(doctor_warnings or []), "counts": {}})


def _fake_ps(calls, skipped=False):
    def fake(source_tif, db_path, template_id, out_dir, keep_open=None, **kw):
        fixes = kw.get("text_fixes") or []
        calls.append({"template_id": int(template_id),
                      "text_fixes": list(fixes),
                      "dish_removals": kw.get("dish_removals") or [],
                      "keep_open": keep_open})
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / ("carta_%s_editable.tif" % template_id)
        path.write_bytes(b"fake-editable")
        applied = [{"id": f.get("id"), "op_id": f.get("op_id")} for f in fixes]
        first = fixes[0] if fixes else {}
        return {
            "ok": True, "editable_tiff": str(path), "warnings": [],
            "text_fixes_applied": [] if skipped else applied,
            "text_fixes_applied_ids": [] if skipped else applied,
            "text_fixes_skipped": ([{
                "id": first.get("id"), "op_id": first.get("op_id"),
                "reason": "stale_text"}] if skipped and fixes else []),
            "dish_removals_summary": {},
        }
    return fake


def _status(db_path, op_id):
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT status FROM pending_art_ops WHERE op_id=?",
            (op_id,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


TITLE_FIX = {"id": "title-aguachile", "layer_index": 3, "start": 0, "end": 17,
             "old": "Aguachile verde", "new": "Aguachile negro"}


def test_applied_title_fix_is_resent_on_reexports(tmp_path, monkeypatch):
    bridge, tid, _variant = _bridge_project(tmp_path)
    _photoshop_engine(bridge, monkeypatch)
    calls = []
    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _fake_ps(calls))
    fix = {**TITLE_FIX, "template_id": tid}
    try:
        out1 = bridge.export_formats(
            [tid], "General",
            formats={"jpg": False, "pdf_cmyk": False, "tif_editable": True,
                     "text_fixes": [dict(fix)]},
            output_dir=str(tmp_path / "out1"))
        assert out1.get("ok") is True, out1
        assert [f.get("new") for f in calls[-1]["text_fixes"]] == ["Aguachile negro"]
        op_id = calls[-1]["text_fixes"][0].get("op_id")
        assert op_id and _status(bridge.db_path, op_id) == "applied"

        # 2a desde el maestro original CON payload explicito: no se descarta
        # por ya aplicado y el titulo no se revierte. Ya estaba applied,
        # asi que no se re-transiciona (applied_art_op_ids vacio, A2).
        out2 = bridge.export_formats(
            [tid], "General",
            formats={"jpg": False, "pdf_cmyk": False, "tif_editable": True,
                     "text_fixes": [dict(fix)]},
            output_dir=str(tmp_path / "out2"))
        assert out2.get("ok") is True, out2
        assert any(f.get("new") == "Aguachile negro"
                   for f in calls[-1]["text_fixes"]), calls[-1]
        assert out2.get("applied_art_op_ids") == []
        assert _status(bridge.db_path, op_id) == "applied"

        # 3a sin payload explicito (la UI ya retiro la op aplicada): la
        # correccion vigente en BD sigue enviandose al motor.
        out3 = bridge.export_formats(
            [tid], "General",
            formats={"jpg": False, "pdf_cmyk": False, "tif_editable": True},
            output_dir=str(tmp_path / "out3"))
        assert out3.get("ok") is True, out3
        assert any(f.get("new") == "Aguachile negro"
                   for f in calls[-1]["text_fixes"]), calls[-1]
    finally:
        bridge.close()


def test_skipped_fix_is_never_marked_applied(tmp_path, monkeypatch):
    bridge, tid, _variant = _bridge_project(tmp_path)
    _photoshop_engine(bridge, monkeypatch)
    calls = []
    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _fake_ps(calls, skipped=True))
    fix = {**TITLE_FIX, "template_id": tid, "id": "fix-skip"}
    try:
        out = bridge.export_formats(
            [tid], "General",
            formats={"jpg": False, "pdf_cmyk": False, "tif_editable": True,
                     "text_fixes": [dict(fix)]},
            output_dir=str(tmp_path / "out"))
        assert out.get("ok") is True, out
        assert calls[-1]["text_fixes"], "el fake nunca recibio la correccion"
        op_id = calls[-1]["text_fixes"][0].get("op_id")
        assert op_id
        assert op_id not in (out.get("applied_art_op_ids") or [])
        assert "fix-skip" not in str(out.get("text_fixes_applied") or [])
        assert _status(bridge.db_path, op_id) == "pending"
    finally:
        bridge.close()


def test_keep_open_running_photoshop_has_no_contradictory_warning(tmp_path, monkeypatch):
    bridge, tid, _variant = _bridge_project(tmp_path)
    _photoshop_engine(
        bridge, monkeypatch, running=True,
        doctor_warnings=["Photoshop EN EJECUCION (PID 1234): "
                         "cierralo antes de exportar"])
    calls = []
    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _fake_ps(calls))
    try:
        res = bridge.export_formats(
            [tid], "General",
            formats={"jpg": False, "pdf_cmyk": False, "tif_editable": True},
            output_dir=str(tmp_path / "out"))
        assert res.get("ok") is True, res
        assert calls[-1]["keep_open"] is True, calls[-1]
        warnings = [str(w) for w in (res.get("warnings") or [])]
        assert not any("EN EJECUCION" in w.upper()
                       and "ANTES DE EXPORTAR" in w.upper()
                       for w in warnings), warnings
        assert "Cierra Photoshop" not in (res.get("error") or "")
        # El aviso correcto de keep_open si se conserva.
        assert any("keep_open" in w for w in warnings), warnings
    finally:
        bridge.close()


def test_prerender_first_page_warms_cache_without_blocking_close(tmp_path, monkeypatch):
    bridge, tid, variant = _bridge_project(tmp_path)
    warmed = []

    def fake_render(*args, **kwargs):
        warmed.append({"args": args, "kwargs": kwargs})
        return {"ok": True}

    monkeypatch.setattr("autocarta.preview_engine.render_page_preview", fake_render)
    try:
        thread = bridge._prerender_first_page_async(tid)
        assert thread is not None
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert warmed, "render_page_preview nunca fue llamado"
        args = warmed[0]["args"]
        # (manifest_path, db_path, variant_id, page_slug)
        assert args[2] == variant and args[3] == "pag1"
        assert warmed[0]["kwargs"].get("template_id_override") == tid

        # Segunda apertura: ya calentada para esta firma, no relanza.
        assert bridge._prerender_first_page_async(tid) is None
        assert len(warmed) == 1
    finally:
        bridge.close()  # no bloquea ni falla con el hilo ya terminado
    assert bridge._closed is True
