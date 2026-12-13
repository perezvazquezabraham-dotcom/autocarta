"""Incidencia A (Marea 1.23.4): pedir JPG+PDF+TIF editable+XLSX juntos.

Con ``tif_editable=True`` el puente delegaba JPG/PDF solo al paso de Photoshop
(``continue`` sin pasar por el exportador standalone); si ese paso no los
generaba (p. ej. pagina plana sin grupos, o Photoshop abierto con keep_open),
el resultado salia ``ok=True`` con solo el editable y el XLSX.

Cubre:
  * 4 formatos juntos con motor nativo y con Photoshop simulado (abierto
    ``keep_open`` y cerrado) cuyo exportador solo entrega el editable:
    deben salir los 4 tipos, reales en disco.
  * Guarda de contrato: si un formato pedido no genera archivo, nunca hay
    ``ok=True`` silencioso; el faltante va explicito en ``errors`` y
    ``missing_formats``.
  * Flujo real con Marea.tif (copia en tmp_path, original intacto) si existe.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import types
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from autocarta import onboarding
from autocarta.webview_bridge import AutoCartaBridge

MAREA = Path(
    r"F:\Descargas\Documentos\03-Auto-Carta\videos\autocarta\tutorial_v2"
    r"\material\Marea.tif")

FORMATS_4 = {"jpg": True, "pdf_cmyk": True, "tif_editable": True,
             "include_changes_xlsx": True, "open_folder": False}
TYPES_4 = {"review_jpg", "print_pdf", "editable_tiff", "changes_xlsx"}


# --------------------------------------------------------------------------- #
# Fixture: importacion plana sintetica (mismo patron que test_export_300dpi)
# --------------------------------------------------------------------------- #
def _write_master(path, width=600, height=800):
    arr = np.zeros((height, width, 4), dtype=np.uint8)
    arr[100:400, 100:500] = (60, 50, 40, 20)
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF", dpi=(300, 300))
    return str(path)


def _inspected(width=600, height=800):
    text = "Platillo Principal $120\r"
    seg = {"start": 0, "end": len(text), "font_name": "ArialMT",
           "font_size": 62.5, "leading": 75.0, "auto_leading": True,
           "substring": text}
    layer = {"index": 0, "name": text.strip(), "path": "price_layer",
             "visible": True, "effective_visible": True,
             "bbox": {"top": 600, "left": 300, "bottom": 800, "right": 1700},
             "text": {"text": text, "transform": [1, 0, 0, 1, 300, 600],
                      "engine": {"style_runs": [seg], "paragraph_runs": []}}}
    return {"file": "master.tif", "filename": "master.tif",
            "width": width, "height": height, "dpi": 300.0,
            "layers": [layer], "text_layers": [layer], "groups": [],
            "artboards": [], "smart_objects": [], "warnings": [], "errors": [],
            "format": "TIFF"}


def _setup(tmp_path, tag="x"):
    master = _write_master(tmp_path / ("master_%s.tif" % tag))
    db = str(tmp_path / ("db_%s.sqlite" % tag))
    compiled = str(tmp_path / ("compiled_%s" % tag))
    os.makedirs(compiled, exist_ok=True)
    imp = onboarding.import_new_design_file(
        master, db, brand_name="MAREA", category_name="General",
        menu_type="general", compiled_root=compiled,
        inspected_cache=_inspected())
    assert imp["ok"] is True, imp
    bridge = AutoCartaBridge(
        workspace_dir=str(tmp_path), db_path=db, compiled_root=compiled,
        exports_root=str(tmp_path / ("exports_%s" % tag)))
    return bridge, imp


def _engine(bridge, monkeypatch, **over):
    eng = {"render_engine": "native", "effective_engine": "native",
           "photoshop_available": False, "photoshop_running": False,
           "photoshop_exe": ""}
    eng.update(over)
    monkeypatch.setattr(bridge, "_resolve_render_engine",
                        lambda *a, **k: dict(eng))
    return eng


def _assert_4_formats(res):
    assert res["ok"] is True, res
    assert res.get("missing_formats") in (None, []), res
    types_ok = {f["type"] for f in res["files"]}
    assert TYPES_4 <= types_ok, res["files"]
    for f in res["files"]:
        if f["type"] in TYPES_4:
            assert f.get("exists") and f["size"] > 0, f
            assert Path(f["path"]).is_file(), f


def _fake_ps_only_editable(captured):
    """Simula el JSX de Photoshop que solo guarda el editable (sin jpg/pdf)."""

    def fake(source_tif, db_path, template_id, out_dir, keep_open=None, **kw):
        captured["keep_open"] = keep_open
        captured["actions"] = kw.get("actions") or {}
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / ("carta_%s_editable.tif" % template_id)
        path.write_bytes(b"fake-editable-tiff")
        return {"ok": True, "editable_tiff": str(path), "warnings": [],
                "text_fixes_applied": [], "dish_removals_summary": {}}

    return fake


def _run_photoshop_case(tmp_path, monkeypatch, tag, running):
    bridge, imp = _setup(tmp_path, tag)
    _engine(bridge, monkeypatch, render_engine="photoshop",
            effective_engine="photoshop", photoshop_available=True,
            photoshop_running=running, photoshop_exe="C:/Fake/Photoshop.exe")
    monkeypatch.setattr(
        "autocarta.engines.photoshop_bridge.is_photoshop_running",
        lambda: running)
    captured = {}
    monkeypatch.setattr(
        "autocarta.exporter.photoshop_exporter.export_updated_tiff",
        _fake_ps_only_editable(captured))
    res = bridge.export_formats(
        [imp["template_id"]], imp["category_code"], formats=dict(FORMATS_4),
        output_dir=str(tmp_path / ("out_%s" % tag)))
    return res, captured


# --------------------------------------------------------------------------- #
# 4 formatos juntos
# --------------------------------------------------------------------------- #
def test_four_formats_native_engine(tmp_path, monkeypatch):
    bridge, imp = _setup(tmp_path, "native")
    _engine(bridge, monkeypatch)
    # El TIF sintetico (PIL) no trae capas PSD: se aisla el escritor nativo
    # (la ruta de enrutado y el standalone si son reales).
    monkeypatch.setattr(
        "autocarta.inspector.tiff_psd_inspector.inspect_file",
        lambda p: {"layers": [], "text_layers": [], "groups": []})
    monkeypatch.setattr(
        "autocarta.exporter.photoshop_exporter.load_blueprint_readonly",
        lambda db, tid: {"template": {}, "slots": []})
    monkeypatch.setattr(
        "autocarta.exporter.photoshop_exporter.load_db_prices",
        lambda db, vid: {})
    monkeypatch.setattr(
        "autocarta.exporter.photoshop_exporter.build_link_layout_moves",
        lambda insp, bp, db, **k: {"warnings": [], "layout_moves": []})

    def fake_native_writer(src, dst, updates, verify=True):
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return {"path": dst, "warnings": [], "ok": True}

    monkeypatch.setattr(
        "autocarta.exporter.native_editable_writer.export_editable_native",
        fake_native_writer)
    res = bridge.export_formats(
        [imp["template_id"]], imp["category_code"], formats=dict(FORMATS_4),
        output_dir=str(tmp_path / "out_native"))
    _assert_4_formats(res)


def test_four_formats_photoshop_open_keep_open(tmp_path, monkeypatch):
    res, captured = _run_photoshop_case(tmp_path, monkeypatch, "psopen", True)
    assert captured.get("keep_open") is True, captured
    _assert_4_formats(res)


def test_four_formats_photoshop_closed(tmp_path, monkeypatch):
    res, captured = _run_photoshop_case(tmp_path, monkeypatch, "psclosed", False)
    assert captured.get("keep_open") is False, captured
    _assert_4_formats(res)


# --------------------------------------------------------------------------- #
# Guarda de contrato: formato pedido sin archivo => nunca ok=True silencioso
# --------------------------------------------------------------------------- #
def test_contract_guard_missing_formats_are_explicit(tmp_path, monkeypatch):
    bridge, imp = _setup(tmp_path, "guard")
    _engine(bridge, monkeypatch, render_engine="photoshop",
            effective_engine="photoshop", photoshop_available=True,
            photoshop_running=True, photoshop_exe="C:/Fake/Photoshop.exe")
    monkeypatch.setattr(
        "autocarta.engines.photoshop_bridge.is_photoshop_running",
        lambda: True)
    monkeypatch.setattr(
        "autocarta.exporter.photoshop_exporter.export_updated_tiff",
        _fake_ps_only_editable({}))

    def empty_export(data, db_path, out_path, opts, **kw):
        return types.SimpleNamespace(files=[], warnings=[], pages=[], ok=True)

    monkeypatch.setattr(
        "autocarta.exporter.standalone_exporter.export_from_manifest",
        empty_export)
    res = bridge.export_formats(
        [imp["template_id"]], imp["category_code"], formats=dict(FORMATS_4),
        output_dir=str(tmp_path / "out_guard"))
    assert res["ok"] is False, res
    assert set(res.get("missing_formats") or []) == {"jpg", "pdf_cmyk"}, res
    joined = " ".join(res.get("errors") or []) + " " + str(res.get("error") or "")
    assert "jpg" in joined and "pdf_cmyk" in joined, joined
    # Parte 2A (A1): el contrato se valida ANTES de publicar; si falta un
    # formato no se mueve nada al destino ni se escribe la Hoja de Entrega.
    present = {f["type"] for f in res["files"]}
    assert present == set(), res["files"]
    out_guard = tmp_path / "out_guard"
    assert not list(out_guard.glob("*.tif"))
    assert not list(out_guard.glob("*.xlsx"))
    assert not (out_guard / "Entrega_Resumen.txt").exists()


# --------------------------------------------------------------------------- #
# Marea real (solo si el material esta en esta maquina)
# --------------------------------------------------------------------------- #
def test_marea_real_four_formats_after_plus20(tmp_path, monkeypatch):
    if not MAREA.is_file():
        pytest.skip("falta material Marea.tif")
    copia = tmp_path / "Marea.tif"
    shutil.copy2(MAREA, copia)
    original_stat = (MAREA.stat().st_size, MAREA.stat().st_mtime_ns)
    db = str(tmp_path / "marea.sqlite")
    compiled = str(tmp_path / "compiled")
    os.makedirs(compiled, exist_ok=True)
    imp = onboarding.import_new_design_file(
        str(copia), db, brand_name="Marea", category_name="General",
        menu_type="general", compiled_root=compiled)
    assert imp["ok"] is True, imp
    bridge = AutoCartaBridge(
        workspace_dir=str(tmp_path), db_path=db, compiled_root=compiled,
        exports_root=str(tmp_path / "exports"))
    tid = int(imp["template_id"])
    rows_res = bridge.list_sheet_rows(imp["brand_code"], imp["category_code"])
    assert rows_res["ok"] is True, rows_res
    ids = [r["product_price_id"] for r in rows_res["rows"]]
    assert ids, rows_res
    bulk = bridge.bulk_edit_cells(ids, "+20")
    assert bulk["ok"] is True, bulk
    _engine(bridge, monkeypatch)
    res = bridge.export_formats(
        [tid], imp["category_code"], formats=dict(FORMATS_4),
        output_dir=str(tmp_path / "out_marea"))
    _assert_4_formats(res)
    assert (MAREA.stat().st_size, MAREA.stat().st_mtime_ns) == original_stat
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM templates").fetchone()[0] >= 1
    finally:
        conn.close()
