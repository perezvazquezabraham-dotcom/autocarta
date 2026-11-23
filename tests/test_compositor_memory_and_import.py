"""Pruebas de memoria acotada, recorte en streaming y vista previa multipagina del compositor nativo."""
from __future__ import annotations

import io
import os
import struct
import zlib

import numpy as np
import pytest

from autocarta.exporter import native_compositor as NC


def _packbits_encode_row(row: bytes) -> bytes:
    """Codificador PackBits simple (literal runs <= 128 bytes) para pruebas."""
    out = bytearray()
    n = len(row)
    i = 0
    while i < n:
        chunk = row[i:i + 128]
        out.append(len(chunk) - 1)
        out.extend(chunk)
        i += len(chunk)
    return bytes(out)


def _make_fake_doc(raw_channel_bytes: bytes, wide: bool = False, fe: str = ">", bps: int = 8):
    doc = object.__new__(NC.LayeredDocument)
    doc.wide = wide
    doc.fe = fe
    doc.bps = bps
    doc.width = 64
    doc.height = 64
    doc.n_color_channels = 4
    doc.color_mode = "CMYK"
    rec = {"channel_offsets": {0: (0, len(raw_channel_bytes))}}
    return doc, rec, io.BytesIO(raw_channel_bytes)


@pytest.mark.parametrize("comp", [0, 1, 2, 3])
def test_read_channel_cropped_matches_full_decode_all_compressions(comp):
    rng = np.random.default_rng(42 + comp)
    h, w = 40, 50
    img = rng.integers(0, 256, size=(h, w), dtype=np.uint8)

    if comp == 0:
        payload = struct.pack(">H", 0) + img.tobytes()
    elif comp == 1:
        rows = [_packbits_encode_row(img[r].tobytes()) for r in range(h)]
        hdr = b"".join(struct.pack(">H", len(rb)) for rb in rows)
        payload = struct.pack(">H", 1) + hdr + b"".join(rows)
    elif comp == 2:
        payload = struct.pack(">H", 2) + zlib.compress(img.tobytes())
    else:
        # ZIP con prediccion horizontal (diferencias mod 256)
        diff = np.empty_like(img)
        diff[:, 0] = img[:, 0]
        diff[:, 1:] = (img[:, 1:].astype(np.int16) - img[:, :-1].astype(np.int16)) & 0xFF
        payload = struct.pack(">H", 3) + zlib.compress(diff.tobytes())

    doc, rec, fh = _make_fake_doc(payload, wide=False, fe=">", bps=8)
    full = doc.read_channel(fh, rec, 0, h, w)
    assert np.array_equal(full, img)

    for ry0, ry1, rx0, rx1 in (
        (0, 10, 0, 15),
        (12, 31, 7, 43),
        (35, 40, 40, 50),
        (5, 39, 0, 50),
    ):
        cropped = doc.read_channel_cropped(fh, rec, 0, h, w, ry0, ry1, rx0, rx1)
        assert cropped is not None
        assert cropped.shape == (ry1 - ry0, rx1 - rx0)
        assert np.array_equal(cropped, img[ry0:ry1, rx0:rx1])


def test_build_layer_pixels_skips_completely_off_canvas_layer():
    doc = object.__new__(NC.LayeredDocument)
    doc.width = 200
    doc.height = 200
    doc.n_color_channels = 4
    doc.color_mode = "CMYK"
    doc.wide = False
    doc.fe = ">"
    doc.bps = 8

    # Capa gigante completamente fuera del lienzo: nunca debe leer ni asignar RAM
    rec = {
        "index": 1,
        "bbox": {"top": 5000, "left": 5000, "bottom": 55000, "right": 40000},
        "channel_offsets": {0: (0, 100), 1: (100, 100), 2: (200, 100), 3: (300, 100)},
    }

    class _BoomFile:
        def seek(self, *_a):
            raise AssertionError("No debe leer disco para una capa 100% fuera del lienzo")
        def read(self, *_a):
            raise AssertionError("No debe leer disco para una capa 100% fuera del lienzo")

    assert NC._build_layer_pixels(_BoomFile(), doc, rec, scale=1.0) is None


def test_chunked_composite_over_matches_exact_formula():
    # Supera el umbral de 500,000 px para ejercitar el camino por franjas (256 filas)
    h, w = 800, 700
    rng = np.random.default_rng(7)
    canvas_c = rng.random((h, w, 4), dtype=np.float32)
    canvas_a = rng.uniform(0.2, 1.0, size=(h, w)).astype(np.float32)
    src_c = rng.random((h, w, 4), dtype=np.float32)
    src_a = rng.uniform(0.0, 1.0, size=(h, w)).astype(np.float32)

    # Referencia sobre una muestra de filas que cruzan el limite de franja (255..258)
    sample_dc = canvas_c[254:260].copy()
    sample_da = canvas_a[254:260].copy()
    sample_sc = src_c[254:260].copy()
    sample_sa = src_a[254:260].copy()
    NC.composite_over(sample_dc, sample_da, sample_sc, sample_sa, 0, 0, "mul")

    NC.composite_over(canvas_c, canvas_a, src_c, src_a, 0, 0, "mul")
    assert np.allclose(canvas_c[254:260], sample_dc, atol=1e-6)
    assert np.allclose(canvas_a[254:260], sample_da, atol=1e-6)


def test_group_can_flatten_detects_non_normal_and_adjustments():
    recs = {
        1: {"index": 1, "blend_mode": "norm", "visible": True},
        2: {"index": 2, "blend_mode": "mul", "visible": True},
        3: {"index": 3, "blend_mode": "norm", "visible": True, "adjustment": {"type": "brit"}},
        4: {"index": 4, "blend_mode": "mul", "visible": False},
    }
    assert NC._group_can_flatten([recs[1], recs[4]], recs) is True
    assert NC._group_can_flatten([recs[1], recs[2]], recs) is False
    assert NC._group_can_flatten([recs[1], recs[3]], recs) is False
