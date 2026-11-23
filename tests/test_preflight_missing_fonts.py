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


def _make_project(tmp_path, font_names: list[str]):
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

    runs = [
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
                "text": "$110",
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


def test_export_formats_blocks_in_preflight_before_writing_files(tmp_path):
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
