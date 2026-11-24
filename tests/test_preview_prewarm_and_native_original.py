"""Regresiones de prewarm y composicion original del motor nativo."""
from __future__ import annotations

import json

import numpy as np
import pytest
from PIL import Image

from autocarta import preview_engine as PE
from autocarta.exporter import native_compositor as NC


def _prewarm_project(tmp_path, monkeypatch):
    compiled = tmp_path / "compiled"
    compiled.mkdir()
    icc, _ = PE.IP.load_icc_bytes("Coated FOGRA39")
    pages = []
    for index in (1, 2, 3):
        bg = compiled / f"pag{index}.tif"
        Image.fromarray(np.full((40, 60, 4), 20, dtype=np.uint8), "CMYK").save(
            str(bg), format="TIFF", icc_profile=icc, dpi=(300, 300))
        pages.append({"name": f"Pag {index}", "slug": f"pag{index}",
                      "background": bg.name, "background_path": bg.name,
                      "price_layers": []})
    manifest = {"template": {"id": 1}, "pages": pages}
    path = compiled / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    calls = []
    monkeypatch.setattr(PE, "render_page_preview", lambda *a, **k: calls.append((a, k)))
    return path, calls


def test_prewarm_does_not_render_and_discard_full_pages(tmp_path, monkeypatch):
    path, calls = _prewarm_project(tmp_path, monkeypatch)
    db_path = tmp_path / "db.sqlite"
    db_path.write_bytes(b"")
    PE._CACHE = PE.PreviewCache()
    result = PE._do_prewarm(str(path), "pag2", None, 100, db_path=str(db_path), variant_id=1)
    assert result["ok"] is True
    assert calls == []
    assert set(result["warmed_pages"]) == {"pag1", "pag3"}


def _solid_rec(index: int, rgb: tuple[int, int, int], top=0, left=0, bottom=20, right=20) -> dict:
    return {
        "index": index, "visible": True, "clipping": False, "blend_mode": "norm",
        "opacity": 255, "fill_opacity": 255, "effects": None, "mask": None,
        "vector_mask": None, "adjustment": None, "vector_stroke": None,
        "bbox": {"top": top, "left": left, "bottom": bottom, "right": right},
        "channel_offsets": {}, "solid_color": {"space": "RGB", "R": rgb[0], "G": rgb[1], "B": rgb[2]},
        "gradient_fill": None,
    }


def test_native_missing_page_raises_instead_of_rendering_whole_document(tmp_path):
    red = _solid_rec(1, (255, 0, 0))
    doc = object.__new__(NC.LayeredDocument)
    doc.path = str(tmp_path / "fake.bin")
    (tmp_path / "fake.bin").write_bytes(b"\x00" * 16)
    doc.width = doc.height = 20
    doc.color_mode = "RGB"
    doc.n_color_channels = 3
    doc.bps = 8
    doc.dpi = 300.0
    doc.icc_profile = None
    doc.rev = False
    doc.fe = ">"
    doc.wide = False
    doc.records = [red]
    doc.groups = []
    doc.tree = {"name": None, "kind": "root", "visible": True, "children": [red]}

    with pytest.raises(ValueError, match="pagina"):
        NC.render_page_bg_and_orig_native(doc, page_name="Pag 99", max_dim=None)


def test_native_original_preserves_real_layer_order(tmp_path, monkeypatch):
    red = _solid_rec(1, (255, 0, 0))
    price = _solid_rec(2, (0, 0, 255))
    green = _solid_rec(3, (0, 255, 0))
    doc = object.__new__(NC.LayeredDocument)
    doc.path = str(tmp_path / "fake.bin")
    (tmp_path / "fake.bin").write_bytes(b"\x00" * 16)
    doc.width = doc.height = 20
    doc.color_mode = "RGB"
    doc.n_color_channels = 3
    doc.bps = 8
    doc.dpi = 300.0
    doc.icc_profile = None
    doc.rev = False
    doc.fe = ">"
    doc.wide = False
    doc.records = [red, price, green]
    doc.groups = []
    doc.tree = {"name": None, "kind": "root", "visible": True, "children": [red, price, green]}

    _, original = NC.render_page_bg_and_orig_native(
        doc, hide_layer_indices={2}, also_render_orig=True, max_dim=None,
    )

    assert original.shape == (20, 20, 3)
    assert np.all(original == np.array([0, 255, 0], dtype=np.uint8))
