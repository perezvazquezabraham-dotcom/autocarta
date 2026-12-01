"""Pruebas de preflight de exportación ante fuentes faltantes (bloqueo con nombre exacto)."""
from __future__ import annotations

import json
import os
from decimal import Decimal

import numpy as np
from PIL import Image

from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.inspector import fonts_check
from autocarta.webview_bridge import AutoCartaBridge


def _make_project(tmp_path, font_names: list[str], text: str = "$110",
                  style_runs: list[dict] | None = None):
    ws = tmp_path / "ws"
    db = str(ws / "data" / "autocarta.sqlite")
    comp = ws / "compiled" / "carta_test"
    comp.mkdir(parents=True)
    os.makedirs(os.path.dirname(db), exist_ok=True)

    icc, _ = IP.load_icc_bytes("fogra39")
    bg_path = comp / "pag_1.tif"
    Image.fromarray(np.full((240, 320, 4), 10, dtype=np.uint8), mode="CMYK").save(
        bg_path, format="TIFF", dpi=(300, 300), icc_profile=icc,
    )

    repo = CatalogRepository(db)
    try:
        brand_id = repo.ensure_brand("TEST", "Test Brand")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path, metadata_json, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (brand_id, variant_id, "comidas", "Carta Test", str(bg_path), "{}", "2026-11-22T00:00:00Z"),
        )
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()

    runs = style_runs if style_runs is not None else [
        {
            "start": 0, "end": 4, "font_name": fn, "font_size": 18.0,
            "index": 0, "tracking": 0, "leading": 22.0,
            "fill_color": {"Values": [0, 0.0, 0.0, 0.0, 1.0]},
        }
        for fn in font_names
    ]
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
                "text": text,
                "visible": True,
                "bbox": {"left": 40, "top": 40, "right": 160, "bottom": 80},
                "transform": [1.0, 0.0, 0.0, 1.0, 40.0, 68.0],
                "style_runs": runs,
            }],
        }],
    }
    (comp / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    bridge = AutoCartaBridge(
        workspace_dir=str(ws),
        db_path=db,
        compiled_root=str(ws / "compiled"),
        exports_root=str(ws / "exports"),
    )
    return bridge, tid


def test_preflight_blocks_missing_font_with_exact_name(tmp_path):
    bridge, tid = _make_project(tmp_path, ["LemonMilkUltraMissing-Bold"])
    pf = bridge.get_export_preflight([tid], "General")
    assert pf["ok"] is True
    assert pf["blocked"] is True
    assert pf["can_export"] is False
    assert pf["missing_fonts"] == ["LemonMilkUltraMissing-Bold"]
    assert any("LemonMilkUltraMissing-Bold" in e for e in pf["blocking_errors"])
    assert any("LemonMilkUltraMissing-Bold" in w for w in pf["warnings"])


def test_preflight_fails_closed_when_font_scan_raises(tmp_path, monkeypatch):
    from autocarta.engines import ps_dialogs
    required = ["ZetaAuditMissing-Bold", "AlphaAuditMissing-Regular"]
    bridge, tid = _make_project(tmp_path, required)
    monkeypatch.setattr(ps_dialogs, "ps_pids", lambda: [])

    def broken_check(*_args, **_kwargs):
        raise RuntimeError("escaneo de fuentes no disponible")

    monkeypatch.setattr(fonts_check, "check_fonts", broken_check)
    pf = bridge.get_export_preflight([tid], "General")
    assert pf["missing_fonts"] == sorted(required)
    assert pf["blocked"] is True
    assert pf["can_export"] is False
    assert pf["blocking_errors"]
    assert all(name in " ".join(pf["blocking_errors"]) for name in required)

    out_dir = tmp_path / "salida_escaneo_fallido"
    res = bridge.export_formats(
        [tid], "General",
        formats={"jpg": True, "pdf_cmyk": False, "tif_editable": False},
        output_dir=str(out_dir),
    )
    assert res["ok"] is False
    assert res["blocked"] is True
    assert res["missing_fonts"] == sorted(required)
    assert not out_dir.exists()


def test_preflight_lists_all_missing_fonts_without_truncating(tmp_path):
    missing = [
        "MissingFontAlpha-Reg",
        "MissingFontBeta-Bold",
        "MissingFontGamma-Italic",
        "MissingFontDelta-Black",
        "MissingFontEpsilon-Light",
    ]
    bridge, tid = _make_project(tmp_path, missing)
    pf = bridge.get_export_preflight([tid], "General")
    assert pf["blocked"] is True
    assert set(pf["missing_fonts"]) == set(missing)
    joined_blocks = " ".join(pf["blocking_errors"])
    joined_warns = " ".join(pf["warnings"])
    for name in missing:
        assert name in joined_blocks
        assert name in joined_warns


def test_preflight_reports_required_and_missing_fonts_before_export(tmp_path):
    """El preflight debe informar las fuentes requeridas y las faltantes antes de exportar."""
    bridge, tid = _make_project(
        tmp_path, ["FuenteRequeridaDos-Regular", "FuenteRequeridaUno-Bold"])
    out_dir = tmp_path / "salida_no_creada"

    pf = bridge.get_export_preflight([tid], "General")

    assert pf["ok"] is True, pf
    assert pf["required_fonts"] == [
        "FuenteRequeridaDos-Regular", "FuenteRequeridaUno-Bold"]
    assert pf["missing_fonts"] == pf["required_fonts"]
    assert pf["can_export"] is False
    assert not out_dir.exists()


def test_export_formats_blocks_in_preflight_before_writing_files(tmp_path, monkeypatch):
    from autocarta.engines import ps_dialogs
    monkeypatch.setattr(ps_dialogs, "ps_pids", lambda: [])
    bridge, tid = _make_project(tmp_path, ["NoExisteFuentePrecio-Heavy"])
    out_dir = tmp_path / "salida_bloqueada"

    for fmts in (
        {"jpg": True, "pdf_cmyk": False, "tif_editable": False},
        {"jpg": True, "pdf_cmyk": True, "tif_editable": False},
        {"jpg": False, "pdf_cmyk": True, "tif_editable": False},
        {"jpg": False, "pdf_cmyk": False, "tif_editable": True},
    ):
        res = bridge.export_formats([tid], "General", formats=fmts, output_dir=str(out_dir))
        assert res["ok"] is False, (fmts, res)
        assert res.get("blocked") is True
        assert "NoExisteFuentePrecio-Heavy" in (res.get("missing_fonts") or [])
        assert "NoExisteFuentePrecio-Heavy" in str(res.get("error") or "")
        assert not out_dir.exists()


def test_preflight_and_export_unblock_after_font_override(tmp_path):
    installed = fonts_check.scan_installed_fonts()
    assert installed, "Se requiere al menos una fuente instalada en el sistema"
    target_font = "Arial" if "arial" in installed else next(iter(installed.keys()))

    bridge, tid = _make_project(tmp_path, ["FuenteInexistenteParaOverride"])
    pf_before = bridge.get_export_preflight([tid], "General")
    assert pf_before["blocked"] is True

    saved = bridge.save_font_overrides({"FuenteInexistenteParaOverride": target_font}, template_id=tid)
    assert saved["ok"] is True, saved

    pf_after = bridge.get_export_preflight([tid], "General")
    assert pf_after["blocked"] is False
    assert pf_after["can_export"] is True
    assert pf_after["missing_fonts"] == []
    assert pf_after["blocking_errors"] == []

    res = bridge.export_formats(
        [tid], "General",
        formats={"jpg": True, "pdf_cmyk": False, "tif_editable": False},
        output_dir=str(tmp_path / "salida_ok"),
    )
    assert res["ok"] is True, res
    assert len(res["files"]) >= 1


def _run_doctor_ok(monkeypatch):
    monkeypatch.setattr(
        "autocarta.doctor.run_doctor",
        lambda *a, **k: {"ok": True, "errors": [], "warnings": [], "counts": {}})


def _fake_photoshop_with_bundled_font(tmp_path):
    ps_dir = tmp_path / "PhotoshopPortable"
    fonts = ps_dir / "Required" / "PDFL" / "Resource" / "Fonts"
    fonts.mkdir(parents=True)
    (fonts / "MyriadPro-Regular.otf").write_bytes(b"OTTO")
    exe = ps_dir / "Photoshop.exe"
    exe.write_bytes(b"MZ")
    return exe


def test_newline_only_run_with_missing_font_does_not_block(tmp_path):
    runs = [{"start": 0, "end": 1, "font_name": "NexaLightMissing"}]
    bridge, tid = _make_project(tmp_path, [], text="\r", style_runs=runs)
    pf = bridge.get_export_preflight([tid], "General")
    assert pf["ok"] is True
    assert pf["blocked"] is False
    assert pf["missing_fonts"] == []


def test_visible_run_with_same_missing_font_blocks(tmp_path):
    runs = [{"start": 0, "end": 4, "font_name": "NexaLightMissing"}]
    bridge, tid = _make_project(tmp_path, [], text="$128", style_runs=runs)
    pf = bridge.get_export_preflight([tid], "General")
    assert pf["blocked"] is True
    assert pf["can_export"] is False
    assert "NexaLightMissing" in pf["missing_fonts"]


def test_bundled_photoshop_font_not_blocked_when_photoshop_renders(tmp_path, monkeypatch):
    runs = [{"start": 0, "end": 1, "font_name": "MyriadPro-Regular"}]
    bridge, tid = _make_project(tmp_path, [], text="+", style_runs=runs)
    exe = _fake_photoshop_with_bundled_font(tmp_path)
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [])
    _run_doctor_ok(monkeypatch)
    assert bridge.set_photoshop_exe(str(exe))["ok"] is True

    def _fake_export(source_tif, db_path, template_id, out_dir, **kwargs):
        os.makedirs(out_dir, exist_ok=True)
        editable = os.path.join(out_dir, "editable.tif")
        with open(editable, "wb") as fh:
            fh.write(b"II*\x00")
        return {"ok": True, "editable_tiff": editable}

    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _fake_export)

    res = bridge.export_formats(
        [tid], "General",
        formats={"jpg": False, "pdf_cmyk": False, "tif_editable": True},
        output_dir=str(tmp_path / "salida_ps"),
    )
    assert res["ok"] is True, res
    assert any(f["type"] == "editable_tiff" for f in res["files"]), res


def test_bundled_photoshop_font_blocks_when_not_editable(tmp_path, monkeypatch):
    runs = [{"start": 0, "end": 1, "font_name": "MyriadPro-Regular"}]
    bridge, tid = _make_project(tmp_path, [], text="+", style_runs=runs)
    exe = _fake_photoshop_with_bundled_font(tmp_path)
    monkeypatch.setattr("autocarta.inspector.fonts_check.scan_installed_fonts", lambda: {})
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [])
    _run_doctor_ok(monkeypatch)
    bridge.set_photoshop_exe(str(exe))

    res = bridge.export_formats(
        [tid], "General",
        formats={"jpg": True, "pdf_cmyk": False, "tif_editable": False},
        output_dir=str(tmp_path / "salida_native"),
    )
    assert res["ok"] is False, res
    assert res.get("blocked") is True
    assert "MyriadPro-Regular" in (res.get("missing_fonts") or [])
