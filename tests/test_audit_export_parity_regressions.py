"""Ola 0 — regresiones de auditoria export/paridad (rojos esperados).

Contratos independientes del bug actual: cada test debe pasar cuando el
bug correspondiente se corrija, sin acoplarse a la solucion concreta.
Aislamiento total: solo tmp_path, BytesIO y DBs sinteticas; nunca los
maestros ni out/phase2/mvc_bound.sqlite.
"""
from __future__ import annotations

import copy
import inspect
import io
import json
import os
import sqlite3
import struct
from pathlib import Path

import numpy as np
import pytest

from autocarta.db.repository import CatalogRepository
from autocarta.engines.text_edit import apply_replacements
from autocarta.exporter import native_editable_writer as NEW
from autocarta.exporter import post_validator as PV
from autocarta.exporter import standalone_exporter as SE
from autocarta.exporter import template_compiler as TC
from autocarta.webview_bridge import AutoCartaBridge

NOW = "2026-11-24T00:00:00+00:00"


# ---------------------------------------------------------------------------
# N1 — TIFF nativo: reps sin 'old' + fallo de render que conserva raster viejo
# ---------------------------------------------------------------------------

def _layer_meta():
    return {
        "text": {
            "text": "$100",
            "transform": [1, 0, 0, 1, 150, 150],
            "engine": {"style_runs": [], "paragraph_runs": [], "font_set": []},
        },
        "bbox": {"top": 140, "left": 140, "bottom": 180, "right": 260},
    }


def test_n1_render_layer_channels_preserves_old_in_replacements(monkeypatch):
    captured = []

    def fake_render(arr, layer, *args, **kwargs):
        captured.append(copy.deepcopy(layer))
        # Contrato real de text_edit.apply_replacements: reps {start,end,old,new}.
        apply_replacements(layer["original_text"], layer["replacements"])
        arr[10:20, 10:30, :] = 0  # tinta: alpha=1 en el doble render
        return []

    monkeypatch.setattr(SE, "render_layer", fake_render)
    result = NEW._render_text_layer_channels(
        _layer_meta(), "$200", [(0, 4, "$200")], 400, 400, "CMYK",
        [0, 1, 2, 3, -1], ">",
    )
    assert result is not None, (
        "render_layer fallo (KeyError 'old' tragado como None): los reps "
        "hacia render_layer deben preservar 'old' ($100)")
    assert captured, "render_layer nunca fue llamado"
    rep = captured[0]["replacements"][0]
    assert rep.get("old") == "$100", "replacement sin 'old' correcto: %r" % (rep,)


def test_n1_patch_layr_header_aborts_when_render_returns_none(monkeypatch):
    # Layr minimo BE: 1 capa, 1 canal, extra = mask/blend vacios + pascal + TySh.
    extra = (
        struct.pack(">I", 0)
        + struct.pack(">I", 0)
        + bytes([1]) + b"A" + b"\x00\x00"  # pascal pad=4: (4-(1+1)%4)%4 = 2
        + b"8BIM" + b"TySh" + struct.pack(">I", 8) + b"TYSHDATA"
    )
    layr = (
        struct.pack(">h", 1)
        + struct.pack(">iiii", 0, 0, 10, 10)
        + struct.pack(">H", 1)
        + struct.pack(">h", 0) + struct.pack(">I", 4)
        + b"8BIMnorm" + bytes([255, 0, 0, 0])
        + struct.pack(">I", len(extra)) + extra
    )
    monkeypatch.setattr(NEW, "_render_text_layer_channels", lambda *a, **k: None)
    monkeypatch.setattr(
        NEW, "patch_tysh_block",
        lambda content, new_text, span_edits=None: content)
    f = io.BytesIO(layr + b"CHAN")
    with pytest.raises(Exception):
        NEW._patch_layr_header(
            f, 0, len(layr) + 4, False, ">", False,
            {0: {"new_text": "$200", "span_edits": [(0, 4, "$200")]}},
            layer_metas={0: _layer_meta()}, doc_w=400, doc_h=400,
            color_mode="CMYK",
        )


# ---------------------------------------------------------------------------
# V1 — Paridad visual: per-canal, desviacion moderada y 25 px fuera del ROI
# ---------------------------------------------------------------------------

def _parity(orig, flat, edited):
    kwargs = {"shadow_margin": 0}
    if "exact" in inspect.signature(PV.validate_page_visual_parity).parameters:
        kwargs["exact"] = True
    return PV.validate_page_visual_parity(orig, flat, [], edited, **kwargs)


def test_v1a_cmyk_ink_swap_outside_roi_fails():
    orig = np.zeros((160, 160, 4), dtype=np.uint8)
    orig[40:70, 40:70] = (200, 0, 0, 0)
    flat = orig.copy()
    flat[40:70, 40:70] = (0, 200, 0, 0)  # mismo maximo, tinta distinta
    res = _parity(orig, flat, [(0, 0, 10, 10)])
    assert res["ok"] is False, f"swap C<->M fuera de ROI paso: {res}"


def test_v1b_moderate_c_deviation_outside_roi_fails():
    orig = np.zeros((160, 160, 4), dtype=np.uint8)
    orig[40:65, 40:65] = (200, 0, 0, 0)  # 625 px
    flat = orig.copy()
    flat[40:65, 40:65] = (220, 0, 0, 0)
    res = _parity(orig, flat, [(0, 0, 10, 10)])
    assert res["ok"] is False, f"C 200->220 en 625 px paso: {res}"


@pytest.mark.parametrize("mode", ["cmyk", "rgb"])
def test_v1c_25_dark_pixels_outside_roi_fail(mode):
    if mode == "cmyk":
        orig = np.zeros((100, 100, 4), dtype=np.uint8)
        flat = orig.copy()
        flat[50:55, 50:55] = (0, 0, 0, 255)
    else:
        orig = np.full((100, 100, 3), 255, dtype=np.uint8)
        flat = orig.copy()
        flat[50:55, 50:55] = 0
    res = _parity(orig, flat, [(0, 0, 10, 10)])
    assert res["ok"] is False, (
        f"25 px negros fuera de ROI pasaron en modo {mode}: {res}")


# ---------------------------------------------------------------------------
# A1 — Carta plana sin grupos raiz + manifiesto de 0 paginas
# ---------------------------------------------------------------------------

def test_a1_flat_letter_without_page_folders_is_one_page():
    inspect_result = {
        "groups": [],
        "layers": [
            {"index": 0, "path": "Platillo", "name": "Platillo"},
            {"index": 1, "path": "$100", "name": "$100"},
        ],
        "text_layers": [
            {"index": 0, "path": "Platillo", "name": "Platillo"},
            {"index": 1, "path": "$100", "name": "$100"},
        ],
    }
    pages = TC.identify_pages(inspect_result)
    assert len(pages) == 1 and pages[0], (
        f"carta plana sin Pag N debe ser 1 pagina, dio: {pages!r}")


def test_a1_write_manifest_never_overwrites_valid_with_zero_pages(tmp_path):
    comp = tmp_path / "compiled"
    TC.write_manifest(
        {"manifest_version": 1,
         "pages": [{"name": "Pag 1", "slug": "pag1"}]}, str(comp))
    try:
        TC.write_manifest({"manifest_version": 1, "pages": []}, str(comp))
    except Exception:
        pass  # fallar cerrado tambien cumple el contrato
    data = json.loads((comp / "manifest.json").read_text(encoding="utf-8"))
    assert len(data.get("pages") or []) >= 1, (
        f"manifiesto valido sobrescrito con 0 paginas: {data!r}")


# ---------------------------------------------------------------------------
# A2 — Correccion omitida marcada como aplicada (puente webview)
# ---------------------------------------------------------------------------

def _bridge_project(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    db = str(ws / "data" / "autocarta.sqlite")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    repo = CatalogRepository(db)
    try:
        brand = repo.ensure_brand("TEST", "Test Brand")
        variant = repo.ensure_variant(brand, "General", "General")
        master = ws / "master_A.tif"
        master.write_bytes(b"II*\x00" + b"\x00" * 64)
        comp = ws / "compiled" / "carta_a"
        comp.mkdir(parents=True, exist_ok=True)
        (comp / "pag_1.tif").write_bytes(b"II*\x00" + b"\x00" * 32)
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name,"
            " file_path, metadata_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (brand, variant, "comidas", "Carta A", str(master), "{}", NOW))
        tid = int(cur.lastrowid)
        repo.conn.commit()
        manifest = {
            "slug": "carta_a", "dpi": 300.0,
            "template": {"id": tid, "name": "Carta A", "variant_id": variant},
            "pages": [{"name": "Pag 1", "slug": "pag_1",
                       "background": "pag_1.tif", "width": 80, "height": 100,
                       "dpi": 300.0, "price_layers": []}],
        }
        (comp / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    finally:
        repo.close()
    bridge = AutoCartaBridge(
        workspace_dir=str(ws), db_path=db,
        compiled_root=str(ws / "compiled"), exports_root=str(ws / "exports"))
    bridge._check_license_gate = lambda: None
    return bridge, tid


def test_a2_skipped_text_fix_is_never_marked_applied(tmp_path, monkeypatch):
    bridge, tid = _bridge_project(tmp_path)
    captured = {}

    def fake_ps(source_tif, db_path, template_id, out_dir, keep_open=None, **kw):
        fixes = kw.get("text_fixes") or []
        captured["fixes"] = fixes
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / ("carta_%s_editable.tif" % template_id)
        path.write_bytes(b"fake-editable")
        first = fixes[0] if fixes else {}
        return {
            "ok": True, "editable_tiff": str(path), "warnings": [],
            "text_fixes_applied": 0,
            "text_fixes_skipped": [{
                "id": first.get("id"), "op_id": first.get("op_id"),
                "reason": "stale_text"}],
            "dish_removals_summary": {},
        }

    eng = {"render_engine": "photoshop", "effective_engine": "photoshop",
           "photoshop_available": True, "photoshop_running": False,
           "photoshop_exe": "C:/Fake/Photoshop.exe"}
    monkeypatch.setattr(bridge, "_resolve_render_engine", lambda *a, **k: dict(eng))
    monkeypatch.setattr(
        "autocarta.engines.photoshop_bridge.is_photoshop_running", lambda: False)
    monkeypatch.setattr(
        "autocarta.exporter.photoshop_exporter.export_updated_tiff", fake_ps)
    try:
        out = bridge.export_formats(
            [tid], "General",
            formats={
                "jpg": False, "pdf_cmyk": False, "tif_editable": True,
                "text_fixes": [{
                    "id": "fix-1", "template_id": tid, "layer_index": 3,
                    "start": 0, "end": 2, "old": "aa", "new": "bb"}],
            },
            output_dir=str(tmp_path / "out"))
        assert out.get("ok") is True, out
        fixes = captured.get("fixes") or []
        assert fixes, "el exportador fake nunca recibio la correccion"
        op_id = fixes[0].get("op_id")
        assert op_id, f"payload sin op_id encolado: {fixes!r}"
        assert op_id not in (out.get("applied_art_op_ids") or []), (
            "correccion omitida (skipped) marcada aplicada en el retorno")
        flat_applied = str(out.get("text_fixes_applied") or [])
        assert "fix-1" not in flat_applied and op_id not in flat_applied
        conn = sqlite3.connect(bridge.db_path)
        try:
            row = conn.execute(
                "SELECT status FROM pending_art_ops WHERE op_id=?",
                (op_id,)).fetchone()
        finally:
            conn.close()
        assert row and row[0] == "pending", (
            f"op omitida quedo en SQLite como {row!r}, no 'pending'")
    finally:
        close = getattr(bridge, "close", None)
        if callable(close):
            close()


# ---------------------------------------------------------------------------
# A3 — Porcion en capa de platillo (no price_layer) descartada en silencio
# ---------------------------------------------------------------------------

def test_a3_portion_on_dish_layer_is_not_silently_dropped(tmp_path, monkeypatch):
    db = str(tmp_path / "db.sqlite")
    repo = CatalogRepository(db)
    try:
        brand = repo.ensure_brand("TEST", "Test Brand")
        variant = repo.ensure_variant(brand, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name,"
            " file_path, metadata_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (brand, variant, "comidas", "Carta A", str(tmp_path / "m.tif"),
             "{}", NOW))
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()

    manifest = {
        "manifest_version": 1, "slug": "carta",
        "width": 100, "height": 100, "compiled_dir": str(tmp_path),
        "template": {"id": tid, "variant_id": variant},
        "pages": [{
            "name": "Pag 1", "slug": "pag1", "background": "pag1_bg.tif",
            "price_layers": [{
                "layer_index": 10, "layer_path": "Pag 1 / Precios",
                "layer_name": "Precios", "text": "$100", "visible": True,
                "bbox": {"top": 0, "left": 0, "bottom": 10, "right": 50},
                "transform": [1, 0, 0, 1, 0, 10], "style_runs": [],
                "slots": []}]}],
    }
    # Porcion valida sobre la capa de platillo (index 99), NO price_layer.
    monkeypatch.setattr(
        "autocarta.portion_edit.load_portion_text_fixes",
        lambda db_path, template_id=None: [{
            "id": "portion:1", "kind": "portion_edit", "layer_index": 99,
            "layer_path": "Pag 1 / Platillo", "start": 6, "end": 13,
            "old": "5 pzas.", "new": "9 pzas."}])
    captured = {}

    def fake_export_manifest(legacy, out_dir, opts=None, **kw):
        captured["legacy"] = legacy
        return SE.ExportReport(ok=True, slug="carta", out_dir=str(out_dir), pages=1)

    monkeypatch.setattr(SE, "export_manifest", fake_export_manifest)
    report, exc = None, None
    try:
        report = SE.export_from_manifest(
            manifest, db, str(tmp_path / "out"), SE.ExportOptions())
    except Exception as error:  # fallar en voz alta cumple el contrato
        exc = error
    if exc is not None:
        msg = str(exc).lower()
        assert any(tok in msg for tok in (
            "porci", "skipped", "omitid", "layer_not_found", "platillo")), exc
        return
    skipped = getattr(report, "text_fixes_skipped", None)
    if not skipped and hasattr(report, "to_dict"):
        skipped = report.to_dict().get("text_fixes_skipped")
    summary = (captured.get("legacy") or {}).get("plan_summary") or {}
    loud = (
        not report.ok
        or bool(skipped)
        or bool(getattr(report, "warnings", None))
        or "text_fixes_skipped" in summary
        or bool(summary.get("text_fixes_skipped")))
    assert loud, (
        "porcion '5 pzas.'->'9 pzas.' en capa de platillo desaparecio en "
        f"silencio con ok=True: report={report!r} summary={summary!r}")
