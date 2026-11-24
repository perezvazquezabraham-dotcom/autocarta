"""Pruebas de rendimiento/paridad del compositor nativo (Fast Paths y paralelismo)."""
from __future__ import annotations

import io
import struct

import numpy as np
import pytest

from autocarta.exporter import native_compositor as NC


def _reference_over(dc, da, sc, sa, mode):
    """Formula Porter-Duff de referencia en float64."""
    dc64 = dc.astype(np.float64)
    da64 = da.astype(np.float64)
    sc64 = sc.astype(np.float64)
    sa64 = np.clip(sa.astype(np.float64), 0.0, 1.0)
    blended = NC.blend_colors(dc64, sc64, mode)
    out_a = sa64 + da64 * (1.0 - sa64)
    sa3 = sa64[..., None]
    da3 = da64[..., None]
    num = sa3 * ((1.0 - da3) * sc64 + da3 * blended) + (1.0 - sa3) * da3 * dc64
    safe = np.where(out_a > 1e-6, out_a, 1.0)[..., None]
    out_c = np.where(out_a[..., None] > 1e-6, np.clip(num / safe, 0.0, 1.0), dc64)
    return out_c, out_a


def test_fast_path_a_opaque_source_matches_reference():
    rng = np.random.default_rng(1)
    h, w, n = 40, 50, 4
    dc = rng.random((h, w, n), dtype=np.float32)
    da = rng.random((h, w), dtype=np.float32)
    sc = rng.random((h, w, n), dtype=np.float32)
    sa = np.ones((h, w), dtype=np.float32)

    ref_c, ref_a = _reference_over(dc, da, sc, sa, "norm")
    out_c, out_a = dc.copy(), da.copy()
    NC.composite_over(out_c, out_a, sc, sa, 0, 0, "norm")

    assert np.abs(out_c - ref_c).max() <= 1e-5
    assert np.abs(out_a - ref_a).max() <= 1e-5


def test_fast_path_b_opaque_canvas_matches_reference():
    rng = np.random.default_rng(2)
    h, w, n = 40, 50, 4
    dc = rng.random((h, w, n), dtype=np.float32)
    da = np.ones((h, w), dtype=np.float32)
    sc = rng.random((h, w, n), dtype=np.float32)
    sa = rng.random((h, w), dtype=np.float32)

    ref_c, ref_a = _reference_over(dc, da, sc, sa, "norm")
    out_c, out_a = dc.copy(), da.copy()
    NC.composite_over(out_c, out_a, sc, sa, 0, 0, "norm")

    assert np.abs(out_c - ref_c).max() <= 1e-5
    assert np.abs(out_a - ref_a).max() <= 1e-5

    # Paridad uint8: maximo 1 nivel de diferencia contra la referencia.
    got_u8 = np.rint(out_c * 255.0).astype(np.uint8)
    ref_u8 = np.rint(ref_c * 255.0).astype(np.uint8)
    assert np.abs(got_u8.astype(np.int16) - ref_u8.astype(np.int16)).max() <= 1


@pytest.mark.parametrize("mode", ["mul", "scrn", "over", "diff"])
def test_opaque_canvas_blend_modes_match_reference(mode):
    rng = np.random.default_rng(11)
    h, w, n = 30, 40, 4
    dc = rng.random((h, w, n), dtype=np.float32)
    da = np.ones((h, w), dtype=np.float32)
    sc = rng.random((h, w, n), dtype=np.float32)
    sa = rng.random((h, w), dtype=np.float32) * 0.5

    ref_c, ref_a = _reference_over(dc, da, sc, sa, mode)
    out_c, out_a = dc.copy(), da.copy()
    NC.composite_over(out_c, out_a, sc, sa, 0, 0, mode)

    assert np.abs(out_c - ref_c).max() <= 1e-5
    assert np.abs(out_a - ref_a).max() <= 1e-5


def test_fast_path_c0_empty_canvas_matches_reference():
    rng = np.random.default_rng(3)
    h, w, n = 30, 35, 4
    dc = rng.random((h, w, n), dtype=np.float32)
    da = np.zeros((h, w), dtype=np.float32)
    sc = rng.random((h, w, n), dtype=np.float32)
    sa = rng.random((h, w), dtype=np.float32)
    # Fuerza algunos pixeles transparentes para cubrir el np.where de la referencia.
    sa[0, :] = 0.0

    ref_c, ref_a = _reference_over(dc, da, sc, sa, "norm")
    out_c, out_a = dc.copy(), da.copy()
    NC.composite_over(out_c, out_a, sc, sa, 0, 0, "norm")

    assert np.abs(out_c - ref_c).max() <= 1e-5
    assert np.abs(out_a - ref_a).max() <= 1e-5


@pytest.mark.parametrize("mode", ["mul", "scrn", "over", "diff"])
def test_general_porter_duff_matches_reference(mode):
    rng = np.random.default_rng(4)
    h, w, n = 36, 44, 4
    dc = rng.random((h, w, n), dtype=np.float32)
    da = rng.uniform(0.2, 1.0, size=(h, w)).astype(np.float32)
    sc = rng.random((h, w, n), dtype=np.float32)
    sa = rng.random((h, w), dtype=np.float32)

    ref_c, ref_a = _reference_over(dc, da, sc, sa, mode)
    out_c, out_a = dc.copy(), da.copy()
    NC.composite_over(out_c, out_a, sc, sa, 0, 0, mode)

    assert np.abs(out_c - ref_c).max() <= 1e-5
    assert np.abs(out_a - ref_a).max() <= 1e-5


def _packbits_encode_row(row: bytes) -> bytes:
    out = bytearray()
    n = len(row)
    i = 0
    while i < n:
        j = i + 1
        while j < n and row[j] == row[i] and j - i < 128:
            j += 1
        if j - i >= 3:
            out.append(257 - (j - i))
            out.append(row[i])
            i = j
            continue
        end = i
        while end < n and end - i < 127:
            if end + 2 < n and row[end] == row[end + 1] == row[end + 2]:
                break
            end += 1
        chunk = row[i:end]
        out.append(len(chunk) - 1)
        out.extend(chunk)
        i = end
    return bytes(out)


def test_read_channel_cropped_narrow_packbits_matches_full_decode():
    rng = np.random.default_rng(9)
    h, w = 80, 400
    img = rng.integers(0, 256, size=(h, w), dtype=np.uint8)
    img[20:40, 50:200] = 7  # filas con runs largos
    rows = [_packbits_encode_row(img[r].tobytes()) for r in range(h)]
    hdr = b"".join(struct.pack(">H", len(rb)) for rb in rows)
    payload = struct.pack(">H", 1) + hdr + b"".join(rows)

    doc = object.__new__(NC.LayeredDocument)
    doc.wide = False
    doc.fe = ">"
    doc.bps = 8
    rec = {"channel_offsets": {0: (0, len(payload))}}

    full = doc.read_channel(io.BytesIO(payload), rec, 0, h, w)
    assert full is not None
    crop = doc.read_channel_cropped(
        io.BytesIO(payload), rec, 0, h, w, 10, 70, 20, 90,
    )
    assert crop is not None
    assert np.array_equal(crop, full[10:70, 20:90])


def _solid_rec(index: int, color: dict, top: int, left: int, bottom: int, right: int) -> dict:
    return {
        "index": index,
        "visible": True,
        "clipping": False,
        "blend_mode": "norm",
        "opacity": 255,
        "fill_opacity": 255,
        "effects": None,
        "mask": None,
        "vector_mask": None,
        "adjustment": None,
        "vector_stroke": None,
        "bbox": {"top": top, "left": left, "bottom": bottom, "right": right},
        "channel_offsets": {},
        "solid_color": color,
        "gradient_fill": None,
    }


def _make_doc(tmp_path, width: int = 160, height: int = 120) -> NC.LayeredDocument:
    doc = object.__new__(NC.LayeredDocument)
    doc.path = str(tmp_path / "synthetic_layered.bin")
    (tmp_path / "synthetic_layered.bin").write_bytes(b"\x00" * 16)
    doc.width = width
    doc.height = height
    doc.color_mode = "RGB"
    doc.n_color_channels = 3
    doc.bps = 8
    doc.dpi = 300.0
    doc.icc_profile = None
    doc.rev = False
    doc.fe = ">"
    doc.wide = False
    doc.records = []
    doc.groups = []
    page_groups = []
    for page in (1, 2, 3):
        rec = _solid_rec(
            10 + page,
            {"space": "RGB", "R": 10 * page, "G": 20 * page, "B": 30 * page},
            0, 0, height, width,
        )
        doc.records.append(rec)
        page_groups.append({
            "name": f"Pag {page}",
            "kind": "group",
            "visible": False,
            "folder_index": None,
            "children": [rec],
        })
    doc.tree = {"name": None, "kind": "root", "visible": True, "children": page_groups}
    return doc


def _jobs() -> list[dict]:
    return [
        {"page_name": f"Pag {page}", "hide_layer_indices": set()}
        for page in (1, 2, 3)
    ]


def test_render_pages_preview_parallel_matches_sequential(tmp_path):
    doc = _make_doc(tmp_path)
    pages = {"Pag 1", "Pag 2", "Pag 3"}

    _, seq = NC.render_pages_preview_parallel(
        doc.path, _jobs(), pages, max_dim=80, max_workers=1, doc=doc,
    )
    _, par = NC.render_pages_preview_parallel(
        doc.path, _jobs(), pages, max_dim=80, max_workers=3, doc=doc,
    )

    assert set(seq) == set(par) == pages
    for name in pages:
        assert seq[name].dtype == np.uint8
        assert np.array_equal(seq[name], par[name])


def test_render_pages_preview_parallel_opens_metadata_once(tmp_path, monkeypatch):
    doc = _make_doc(tmp_path)
    calls = []

    def _fake_open(path):
        calls.append(path)
        return doc

    monkeypatch.setattr(NC, "open_layered_document", _fake_open)
    pages = {"Pag 1", "Pag 2", "Pag 3"}

    got_doc, out = NC.render_pages_preview_parallel(
        doc.path, _jobs(), pages, max_dim=80, max_workers=2,
    )

    assert got_doc is doc
    assert len(calls) == 1
    assert set(out) == pages
    for arr in out.values():
        assert arr.shape == (60, 80, 3)
