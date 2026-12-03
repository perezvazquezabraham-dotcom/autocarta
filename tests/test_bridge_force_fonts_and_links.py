"""Regresiones del puente: geometría de ligas sin `geom` y export forzado sin fuentes."""
from __future__ import annotations

import json
import os

import numpy as np
from PIL import Image

from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.links_model import LinkGroup, LinkPair
from autocarta.webview_bridge import AutoCartaBridge


def _group(specs: list[tuple[int, dict]]) -> LinkGroup:
    pairs = [
        LinkPair(slot_id=i, dish_label="Plato", dish_layer_index=1,
                 price_layer_index=10, line_index=line_index,
                 dish_bbox={}, price_bbox=price_bbox)
        for i, (line_index, price_bbox) in enumerate(specs)
    ]
    return LinkGroup(group_id="ligas:pag_1:10", template_id=1,
                     page_slug="pag_1", pairs=pairs)


def test_enrich_single_line_uses_top_edge_without_half_line_shift():
    """Antes daba top=488.83 (restaba media línea al borde superior)."""
    slot_info = {0: {"bbox_json": json.dumps({
        "layer_bbox": {"top": 500, "bottom": 519, "left": 40, "right": 160},
    })}}
    out = AutoCartaBridge._enrich_link_group(_group([(0, {})]), slot_info)
    bbox = out.pairs[0].price_bbox
    assert bbox["top"] >= 498, bbox
    assert (bbox["top"], bbox["bottom"]) == (500, 519), bbox


def test_enrich_multiline_line_top_is_not_shifted_up():
    record = {"bbox_json": json.dumps({"line_top": 100, "line_bottom": 400})}
    slot_info = {0: dict(record), 1: dict(record)}
    out = AutoCartaBridge._enrich_link_group(
        _group([(0, {}), (1, {})]), slot_info)
    boxes = [p.price_bbox for p in sorted(out.pairs, key=lambda p: p.line_index)]
    assert all(box["top"] >= 100 for box in boxes), boxes
    assert boxes[0]["top"] == 100, boxes
    assert boxes[1]["top"] > boxes[0]["top"], boxes
    assert all(box["bottom"] > box["top"] for box in boxes), boxes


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
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path,"
            " metadata_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (brand_id, variant_id, "comidas", "Carta Test", str(bg_path), "{}",
             "2026-11-22T00:00:00Z"),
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


MISSING_FONT = "AutoCartaFuenteFantasma-Bold"


def _no_photoshop_running(monkeypatch):
    from autocarta.engines import ps_dialogs
    monkeypatch.setattr(ps_dialogs, "ps_pids", lambda: [])


def test_export_formats_still_blocks_missing_fonts_by_default(tmp_path, monkeypatch):
    _no_photoshop_running(monkeypatch)
    bridge, tid = _make_project(tmp_path, [MISSING_FONT])
    out_dir = tmp_path / "salida_bloqueada"

    res = bridge.export_formats(
        [tid], "General",
        formats={"jpg": True, "pdf_cmyk": True, "tif_editable": False},
        output_dir=str(out_dir),
    )
    assert res["ok"] is False, res
    assert res.get("blocked") is True, res
    assert MISSING_FONT in res["missing_fonts"]
    assert res.get("font_fallback_forced") is not True
    assert not out_dir.exists()


def test_export_formats_forced_missing_fonts_passes_gate(tmp_path, monkeypatch):
    from autocarta.exporter import standalone_exporter as SE
    _no_photoshop_running(monkeypatch)
    bridge, tid = _make_project(tmp_path, [MISSING_FONT])
    captured = {}

    def fake_export(data, db_path, out_path, opts, **_kwargs):
        captured["force_missing_fonts"] = opts.force_missing_fonts
        os.makedirs(out_path, exist_ok=True)
        path = os.path.join(out_path, "pag_1.jpg")
        Image.fromarray(np.full((24, 32, 3), 128, dtype=np.uint8), mode="RGB").save(
            path, format="JPEG")
        return SE.ExportReport(ok=True, slug="carta_test", out_dir=out_path,
                               pages=1, files=[{"type": "review_jpg", "path": path}])

    monkeypatch.setattr(SE, "export_from_manifest", fake_export)
    out_dir = tmp_path / "salida_forzada"
    res = bridge.export_formats(
        [tid], "General",
        formats={"jpg": True, "pdf_cmyk": False, "tif_editable": False,
                 "force_missing_fonts": True},
        output_dir=str(out_dir),
    )
    assert res.get("blocked") is not True, res
    assert res["ok"] is True, res
    assert res["font_fallback_forced"] is True
    assert MISSING_FONT in res["missing_fonts"]
    assert captured["force_missing_fonts"] is True


def _fake_photoshop_with_bundled_font(tmp_path):
    ps_dir = tmp_path / "PhotoshopPortable"
    fonts = ps_dir / "Required" / "PDFL" / "Resource" / "Fonts"
    fonts.mkdir(parents=True)
    (fonts / "MyriadPro-Regular.otf").write_bytes(b"OTTO")
    exe = ps_dir / "Photoshop.exe"
    exe.write_bytes(b"MZ")
    return exe


def test_preflight_editable_tif_uses_photoshop_bundled_fonts(tmp_path, monkeypatch):
    runs = [{"start": 0, "end": 1, "font_name": "MyriadPro-Regular"}]
    bridge, tid = _make_project(tmp_path, [], text="+", style_runs=runs)
    exe = _fake_photoshop_with_bundled_font(tmp_path)
    _no_photoshop_running(monkeypatch)
    monkeypatch.setattr(
        "autocarta.inspector.fonts_check.scan_installed_fonts", lambda: {})
    monkeypatch.setattr(
        "autocarta.doctor.run_doctor",
        lambda *a, **k: {"ok": True, "errors": [], "warnings": [], "counts": {}})
    assert bridge.set_photoshop_exe(str(exe))["ok"] is True

    pf_plain = bridge.get_export_preflight([tid], "General")
    assert "MyriadPro-Regular" in pf_plain["missing_fonts"]

    pf_editable = bridge.get_export_preflight(
        [tid], "General", formats={"tif_editable": True})
    assert "MyriadPro-Regular" not in pf_editable["missing_fonts"]
