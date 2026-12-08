"""OPT-02: mascara preview, streaming ZIP por bandas, cache de capas compartidas
y tope de workers full-res para documentos grandes."""
from __future__ import annotations

import io
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from autocarta.exporter import native_compositor as NC
from autocarta.onboarding import _fullres_export_workers


# --------------------------------------------------------------------------- #
# 1) Mascara preview (_build_full_mask_for_node con scale < 1, sin clip_rows) #
# --------------------------------------------------------------------------- #

def _rect_vm(doc_w, doc_h, y0, y1, x0, x1):
    def knot(x, y):
        p = (x / doc_w, y / doc_h)
        return (p, p, p)

    return {
        "invert": False, "disable": False, "initial_fill_all": False,
        "subpaths": [{"closed": True, "op": 1,
                      "knots": [knot(x0, y0), knot(x1, y0), knot(x1, y1), knot(x0, y1)]}],
    }


def test_preview_vector_mask_shape_and_matches_full_resize(monkeypatch):
    doc = SimpleNamespace(width=400, height=300)
    rec = {
        "mask": None,
        "vector_mask": _rect_vm(400, 300, 30, 240, 40, 260),
        "channel_offsets": {},
    }
    seen = []
    orig = NC.rasterize_vector_mask

    def _spy(vm, w, h, clip_rows=None):
        seen.append((w, h))
        return orig(vm, w, h, clip_rows=clip_rows)

    monkeypatch.setattr(NC, "rasterize_vector_mask", _spy)

    preview = NC._build_full_mask_for_node(None, doc, rec, scale=0.25)
    # Buffer preview, NO de resolucion completa (300x400), y rasterizado en preview.
    assert preview.shape == (75, 100)
    assert seen == [(100, 75)], seen

    full = NC._build_full_mask_for_node(None, doc, rec, scale=1.0)
    ref = cv2.resize(full, (100, 75), interpolation=cv2.INTER_AREA)
    diff = np.abs(preview - ref)
    # El AA al rasterizar en preview difiere solo en el borde del vector.
    assert float(diff.mean()) < 0.03
    interior = diff[20:50, 20:55]
    assert float(interior.max()) < 0.05
    assert float(preview[35, 50]) == pytest.approx(1.0)
    assert float(preview[2, 2]) == 0.0


class _MaskDoc:
    width = 400
    height = 300

    def __init__(self, mask_data):
        self._mask = mask_data

    def read_channel_cropped(self, f, rec, cid, h, w, ry0, ry1, rx0, rx1):
        return self._mask[ry0:ry1, rx0:rx1].copy()


def test_preview_raster_mask_matches_full_resize_and_default():
    # Gradiente suave horizontal dentro del bbox de la mascara.
    grad = np.tile(
        np.linspace(0.0, 255.0, 300, dtype=np.float32)[None, :], (200, 1)
    ).astype(np.uint8)
    doc = _MaskDoc(grad)
    rec = {
        "mask": {"top": 60, "left": 50, "bottom": 260, "right": 350,
                 "default_color": 255, "disabled": False, "invert": False,
                 "real": None},
        "vector_mask": None,
        "channel_offsets": {-2: (0, 10)},
    }

    preview = NC._build_full_mask_for_node(None, doc, rec, scale=0.25)
    assert preview.shape == (75, 100)

    full = NC._build_full_mask_for_node(None, doc, rec, scale=1.0)
    assert full.shape == (300, 400)
    ref = cv2.resize(full, (100, 75), interpolation=cv2.INTER_AREA)
    diff = np.abs(preview - ref)
    assert float(diff.mean()) < 0.02, float(diff.mean())
    # Lejos del borde del bbox (donde el resize global mezcla el default),
    # el interior suave coincide casi exacto.
    assert float(diff[25:50, 30:70].max()) < 0.1
    # Fuera del bbox manda default_color=255 -> 1.0.
    assert float(preview[:10, :10].max()) == pytest.approx(1.0)


def test_preview_raster_mask_default_black_and_invert():
    data = np.full((100, 120), 200, dtype=np.uint8)
    doc = _MaskDoc(data)
    rec = {
        "mask": {"top": 100, "left": 100, "bottom": 200, "right": 220,
                 "default_color": 0, "disabled": False, "invert": True,
                 "real": None},
        "vector_mask": None,
        "channel_offsets": {-2: (0, 10)},
    }
    preview = NC._build_full_mask_for_node(None, doc, rec, scale=0.5)
    assert preview.shape == (150, 200)
    # default 0 invertido -> 1.0 fuera del bbox; dentro: 1 - 200/255.
    assert float(preview[:20, :20].min()) == pytest.approx(1.0)
    assert float(preview[75, 80]) == pytest.approx(1.0 - 200.0 / 255.0, abs=0.01)


# --------------------------------------------------------------------------- #
# 2) Streaming ZIP (comp 2 y 3) en bandas: bit a bit y sin reiniciar el stream #
# --------------------------------------------------------------------------- #

def _zip_doc():
    doc = object.__new__(NC.LayeredDocument)
    doc.bps = 8
    doc.wide = False
    doc.fe = ">"
    return doc


def _zip_file_bytes(raw: np.ndarray, comp: int) -> bytes:
    if comp == 3:
        stored = np.empty_like(raw)
        stored[:, 0] = raw[:, 0]
        stored[:, 1:] = ((raw[:, 1:].astype(np.int16)
                          - raw[:, :-1].astype(np.int16)) & 0xFF).astype(np.uint8)
    else:
        stored = raw
    payload = zlib.compress(np.ascontiguousarray(stored).tobytes())
    return struct.pack(">H", comp) + payload


@pytest.mark.parametrize("comp", [2, 3])
def test_zip_streaming_bands_overlap_bit_exact_and_reuse(comp):
    doc = _zip_doc()
    h, w = 40, 53
    rng = np.random.default_rng(7 + comp)
    raw = rng.integers(0, 256, size=(h, w), dtype=np.uint8)
    blob = _zip_file_bytes(raw, comp)
    rec = {"channel_offsets": {0: (0, len(blob))}}

    pool = NC._ZipStreamPool()
    NC._zip_tls.pool = pool
    try:
        with io.BytesIO(blob) as f:
            bands = [(0, 10), (10, 20), (20, 40)]
            for ry0, ry1 in bands:
                got = doc.read_channel_cropped(f, rec, 0, h, w, ry0, ry1, 5, 50)
                assert np.array_equal(got, raw[ry0:ry1, 5:50]), (comp, ry0, ry1)
            # Solape hacia atras dentro del anillo: sin re-descomprimir.
            got = doc.read_channel_cropped(f, rec, 0, h, w, 15, 25, 5, 50)
            assert np.array_equal(got, raw[15:25, 5:50])
            got = doc.read_channel_cropped(f, rec, 0, h, w, 30, 40, 0, w)
            # rx completo pero ry parcial: sigue por el camino streaming.
            assert np.array_equal(got, raw[30:40, :])
    finally:
        NC._zip_tls.pool = None
        pool.close()
    # Un solo descompresor para todo el render y cada fila decodificada 1 sola vez.
    assert pool.stats["streams_created"] == 1, pool.stats
    assert pool.stats["rows_decoded"] == h, pool.stats


def test_zip_streaming_reset_beyond_ring_bit_exact():
    doc = _zip_doc()
    h, w = 300, 24
    rng = np.random.default_rng(3)
    raw = rng.integers(0, 256, size=(h, w), dtype=np.uint8)
    blob = _zip_file_bytes(raw, 3)
    rec = {"channel_offsets": {0: (0, len(blob))}}

    pool = NC._ZipStreamPool()
    NC._zip_tls.pool = pool
    try:
        with io.BytesIO(blob) as f:
            for ry0, ry1 in [(0, 120), (120, 300)]:
                got = doc.read_channel_cropped(f, rec, 0, h, w, ry0, ry1, 3, 20)
                assert np.array_equal(got, raw[ry0:ry1, 3:20])
            # Mas viejo que el anillo (96 filas): reinicia limpio, mismo resultado.
            got = doc.read_channel_cropped(f, rec, 0, h, w, 0, 5, 3, 20)
            assert np.array_equal(got, raw[0:5, 3:20])
            assert pool.stats["resets"] >= 1, pool.stats
            got = doc.read_channel_cropped(f, rec, 0, h, w, 5, 300, 3, 20)
            assert np.array_equal(got, raw[5:300, 3:20])
    finally:
        NC._zip_tls.pool = None
        pool.close()
    assert pool.stats["streams_created"] == 1, pool.stats
    assert pool.streams == {}, "el pool debe quedar limpio al cerrar"


# --------------------------------------------------------------------------- #
# 3) Cache de capas compartidas en render_pages_preview_parallel                #
# --------------------------------------------------------------------------- #

class _ChannelFile:
    def __init__(self):
        self.buf = bytearray()

    def add(self, arr: np.ndarray) -> tuple[int, int]:
        arr = np.ascontiguousarray(arr, dtype=np.uint8)
        off = len(self.buf)
        self.buf.extend(struct.pack(">H", 0))
        self.buf.extend(arr.tobytes())
        return off, arr.size + 2


def _pattern(h, w, seed):
    yy, xx = np.mgrid[0:h, 0:w]
    return ((xx * 3 + yy * 5 + seed * 17) % 256).astype(np.uint8)


def _soft_alpha(h, w):
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    cy, cx = (h - 1) / 2.0, (w - 1) / 2.0
    d = np.sqrt(((yy - cy) / max(1.0, h / 2)) ** 2 + ((xx - cx) / max(1.0, w / 2)) ** 2)
    return np.clip(1.2 - d, 0.0, 1.0)


def _rec(index, name, **kw):
    rec = {
        "index": index, "name": name, "visible": True, "clipping": False,
        "blend_mode": "norm", "opacity": 255, "fill_opacity": 255,
        "effects": None, "mask": None, "vector_mask": None,
        "adjustment": None, "vector_stroke": None,
        "solid_color": None, "gradient_fill": None,
        "bbox": {"top": 0, "left": 0, "bottom": 0, "right": 0},
        "channel_offsets": {},
    }
    rec.update(kw)
    return rec


def _raster(index, name, chfile, top, left, h, w, seed=1):
    rec = _rec(index, name,
               bbox={"top": top, "left": left, "bottom": top + h, "right": left + w})
    for cid in range(3):
        rec["channel_offsets"][cid] = chfile.add(_pattern(h, w, seed + cid))
    rec["channel_offsets"][-1] = chfile.add(
        (_soft_alpha(h, w) * 255.0).astype(np.uint8))
    return rec


def _group(index, name, children):
    return {"kind": "group", "name": name, "visible": True,
            "folder_index": index, "children": children}


def _shared_doc(tmp_path: Path):
    width, height = 160, 120
    doc = object.__new__(NC.LayeredDocument)
    doc.path = str(tmp_path / "synthetic_channels.bin")
    doc.width, doc.height = width, height
    doc.color_mode = "RGB"
    doc.n_color_channels = 3
    doc.bps = 8
    doc.dpi = 300.0
    doc.icc_profile = None
    doc.rev = False
    doc.fe = ">"
    doc.wide = False

    chfile = _ChannelFile()
    bg = _raster(1, "Fondo compartido", chfile, 0, 0, height, width, seed=3)
    p1 = _raster(2, "Texto Pag 1", chfile, 10, 10, 80, 120, seed=5)
    p2 = _raster(3, "Texto Pag 2", chfile, 10, 10, 80, 120, seed=9)
    g1 = _group(10, "Pag 1", [p1])
    g2 = _group(11, "Pag 2", [p2])
    doc.records = [
        bg, p1, p2,
        _rec(10, "Pag 1"), _rec(11, "Pag 2"),
    ]
    doc.tree = {"name": None, "kind": "root", "visible": True,
                "children": [bg, g1, g2]}
    Path(doc.path).write_bytes(bytes(chfile.buf))
    return doc


def test_shared_preview_layer_cache(tmp_path, monkeypatch):
    doc = _shared_doc(tmp_path)
    all_pages = {"Pag 1", "Pag 2"}

    counts = {1: 0}
    orig_build = NC._build_layer_pixels

    def _counting(f, d, rec, **kw):
        if rec.get("index") == 1:
            counts[1] += 1
        return orig_build(f, d, rec, **kw)

    monkeypatch.setattr(NC, "_build_layer_pixels", _counting)

    caches = []
    real_cache_cls = NC._PreviewLayerCache

    def _capturing_cache(*a, **kw):
        cache = real_cache_cls(*a, **kw)
        caches.append(cache)
        return cache

    monkeypatch.setattr(NC, "_PreviewLayerCache", _capturing_cache)

    jobs = [
        {"page_name": "Pag 1", "key": "p1", "hide_layer_indices": set()},
        {"page_name": "Pag 2", "key": "p2", "hide_layer_indices": set()},
    ]
    _doc, rendered = NC.render_pages_preview_parallel(
        doc.path, jobs, all_pages, max_dim=80, max_workers=2, doc=doc,
    )
    shared_decodes_parallel = counts[1]
    assert shared_decodes_parallel == 1, counts
    assert len(caches) == 1
    assert caches[0]._entries == {}, "la cache debe limpiarse al salir"
    assert caches[0].hits >= 1

    for page, key in (("Pag 1", "p1"), ("Pag 2", "p2")):
        single, _ = NC.render_page_bg_and_orig_native(
            doc, page_name=page, all_page_names=all_pages,
            hide_layer_indices=set(), also_render_orig=False, max_dim=80,
        )
        assert np.array_equal(rendered[key], single), page
    assert not np.array_equal(rendered["p1"], rendered["p2"])


# --------------------------------------------------------------------------- #
# 4) Tope de workers full-res en documentos grandes                             #
# --------------------------------------------------------------------------- #

def test_fullres_worker_cap_large_docs():
    assert _fullres_export_workers(6000, 5000, 5, cpu_count=8) == 1   # 30 MP
    assert _fullres_export_workers(5000, 5000, 5, cpu_count=8) == 1   # 25 MP exacto
    assert _fullres_export_workers(4000, 4000, 5, cpu_count=8) == 2   # 16 MP
    assert _fullres_export_workers(3875, 3875, 5, cpu_count=8) <= 4   # ~15 MP
    assert _fullres_export_workers(1000, 1000, 5, cpu_count=8) == 4   # chico, sin tope
    assert _fullres_export_workers(6000, 5000, 1, cpu_count=8) == 1


def test_rescale_price_layers_scales_calibration_metrics():
    from autocarta.exporter.template_compiler import _rescale_price_layers

    layers = [{
        "layer_index": 10,
        "bbox": {"top": 500, "left": 1000, "bottom": 1000, "right": 1200},
        "transform": [1.0, 0.0, 0.0, 1.0, 1000.0, 500.0],
        "calibration": {
            "size_ratio": 0.97,
            "first_baseline_dy": 50.0,
            "baseline_deltas": [120.0, 180.0],
            "left_dx": 2.0,
            "anchor": "left",
            "rerender": {"size_ratio": 1.0, "first_baseline_dy": 46.0},
            "drop_shadow": {"spread_px": 10.0, "sigma_px": 4.0, "dx": -6.0, "dy": 8.0},
        },
    }]
    scaled = _rescale_price_layers(layers, old_scale=1.0, new_scale=0.5)
    cal = scaled[0]["calibration"]
    assert cal["size_ratio"] == 0.97
    assert cal["first_baseline_dy"] == 25.0
    assert cal["baseline_deltas"] == [60.0, 90.0]
    assert cal["left_dx"] == 1.0
    assert cal["rerender"]["first_baseline_dy"] == 23.0
    assert cal["drop_shadow"] == {"spread_px": 5.0, "sigma_px": 2.0, "dx": -3.0, "dy": 4.0}


def test_compositor_version_shared_without_importing_onboarding():
    from autocarta.exporter.native_compositor import COMPOSITOR_VERSION
    from autocarta.onboarding import COMPOSITOR_VERSION as ONB_VER

    assert COMPOSITOR_VERSION == ONB_VER >= 2
