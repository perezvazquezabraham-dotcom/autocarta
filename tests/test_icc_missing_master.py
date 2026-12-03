"""Maestro CMYK sin perfil ICC: respaldo determinista FOGRA39.

Cubre que un TIFF CMYK sin tag 34675 se abra asumiendo FOGRA39, que
``save_cmyk_tiff`` nunca escriba un CMYK sin perfil, que ``ensure_cmyk_icc``
respete un ICC CMYK valido y que ``extract_icc_bytes`` siga siendo estricto.
"""
from __future__ import annotations

import numpy as np
import pytest
from PIL import Image

from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import native_compositor as NC
from autocarta.inspector import tiff_psd_inspector as INSP


def _write_cmyk_tiff(path, icc: bytes | None = None) -> str:
    im = Image.new("CMYK", (8, 8), (10, 20, 30, 40))
    save_kw = {"format": "TIFF", "compression": "raw", "dpi": (300, 300)}
    if icc:
        save_kw["icc_profile"] = icc
    im.save(str(path), **save_kw)
    return str(path)


def test_open_cmyk_tiff_without_icc_assumes_fogra39(tmp_path):
    path = _write_cmyk_tiff(tmp_path / "sin_icc.tif")
    doc = NC.open_layered_document(path)
    assert doc.color_mode == "CMYK"
    assert doc.icc_assumed is True
    assert doc.icc_profile == IP.cmyk_fallback_icc()
    assert doc.icc_profile[16:20] == b"CMYK"


def test_open_cmyk_tiff_with_valid_icc_keeps_it(tmp_path):
    fallback = IP.cmyk_fallback_icc()
    path = _write_cmyk_tiff(tmp_path / "con_icc.tif", icc=fallback)
    doc = NC.open_layered_document(path)
    assert doc.color_mode == "CMYK"
    assert doc.icc_assumed is False
    assert doc.icc_profile == fallback


def test_save_cmyk_tiff_without_icc_embeds_fogra39(tmp_path):
    out = tmp_path / "fondo.tif"
    arr = np.full((8, 8, 4), 0, dtype=np.uint8)
    NC.save_cmyk_tiff(arr, str(out), color_mode="CMYK", dpi=300, icc_profile=None)
    saved = IP.extract_icc_bytes(str(out))
    assert saved[16:20] == b"CMYK"
    assert saved == IP.cmyk_fallback_icc()


def test_ensure_cmyk_icc_respects_valid_and_falls_back():
    fallback = IP.cmyk_fallback_icc()
    data, name, assumed = IP.ensure_cmyk_icc(fallback)
    assert data == fallback
    assert assumed is False
    assert "fogra" in name.lower()

    for missing in (None, b""):
        data, name, assumed = IP.ensure_cmyk_icc(missing)
        assert data == fallback
        assert name == IP.FOGRA39_NAME
        assert assumed is True

    data, name, assumed = IP.ensure_cmyk_icc(b"no es un perfil icc" * 20)
    assert data == fallback and assumed is True and name == IP.FOGRA39_NAME

    data, _name, assumed = IP.ensure_cmyk_icc(IP.get_srgb_icc_bytes())
    assert data == fallback and assumed is True


def test_extract_icc_bytes_stays_strict(tmp_path):
    path = _write_cmyk_tiff(tmp_path / "estricto.tif")
    with pytest.raises(ValueError):
        IP.extract_icc_bytes(path)


def test_inspector_warns_cmyk_master_without_icc(tmp_path):
    path = _write_cmyk_tiff(tmp_path / "aviso.tif")
    result = INSP.inspect_file(path)
    assert result["color_mode"] == "CMYK"
    assert result["icc_profile_bytes"] == 0
    assert any("FOGRA39" in warning for warning in result["warnings"])
