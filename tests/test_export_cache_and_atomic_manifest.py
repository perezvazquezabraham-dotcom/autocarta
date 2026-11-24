"""DPI/ICC no deben mezclarse en cache y los manifiestos deben ser atomicos."""
from __future__ import annotations

import json

import numpy as np

from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import template_compiler as TC


def test_memory_background_refreshes_when_dpi_changes():
    IP._MEM_BG_CACHE.clear()
    arr = np.zeros((10, 10, 4), dtype=np.uint8)
    icc, _ = IP.load_icc_bytes("Coated FOGRA39")
    IP.register_memory_background("same", None, arr, icc, 300.0)
    second = IP.register_memory_background("same", None, arr, icc, 600.0)
    assert second["dpi"] == 600.0


def test_memory_background_refreshes_when_icc_changes():
    IP._MEM_BG_CACHE.clear()
    arr = np.zeros((10, 10, 4), dtype=np.uint8)
    icc_a, _ = IP.load_icc_bytes("Coated FOGRA39")
    icc_b, _ = IP.load_icc_bytes("GRACoL 2006")
    IP.register_memory_background("same", None, arr, icc_a, 300.0)
    second = IP.register_memory_background("same", None, arr, icc_b, 300.0)
    assert second["icc"] == icc_b
    assert second["icc_digest"] == IP._profile_digest(icc_b)


def test_write_manifest_keeps_previous_file_if_dump_fails(tmp_path, monkeypatch):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"old": True}), encoding="utf-8")

    def fail_dump(*_args, **_kwargs):
        raise OSError("disco lleno")

    monkeypatch.setattr(TC.json, "dump", fail_dump)
    try:
        TC.write_manifest({"new": True}, str(tmp_path))
    except OSError:
        pass
    else:
        raise AssertionError("se esperaba error de escritura")
    assert json.loads(path.read_text(encoding="utf-8")) == {"old": True}
