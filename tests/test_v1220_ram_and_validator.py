"""OPT-04: cache de paginas con presupuesto en bytes, fuentes por hilo
acotadas y validador TIFF CMYK sin decodificar pixeles (sin im.load())."""
from __future__ import annotations

import os
import sys
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta.exporter import post_validator as PV
from autocarta.exporter import standalone_exporter as SE


@pytest.fixture()
def rendered_cache(monkeypatch):
    monkeypatch.setattr(SE, "_RENDERED_PAGE_CACHE", OrderedDict())
    return SE._RENDERED_PAGE_CACHE


def _page(arr_bytes=400, bg=None):
    return {
        "arr_final": np.zeros(arr_bytes, dtype=np.uint8),
        "icc_final": b"x" * 10,
        "bg_entry": bg if bg is not None else {"cmyk": np.zeros(400, dtype=np.uint8)},
    }


def test_estimate_bytes_shared_seen_and_cycle():
    arr = np.zeros(100, dtype=np.uint8)
    entry = {"a": arr, "blob": b"12345"}
    entry["self"] = entry  # ciclo: no debe colgarse ni contar dos veces
    assert SE._estimate_cache_entry_bytes(entry) == 105
    shared = [entry, entry]
    assert SE._estimate_cache_entry_bytes(shared) == 105


def test_byte_budget_evicts_oldest_and_hit_is_lru(rendered_cache, monkeypatch):
    monkeypatch.setattr(SE, "_RENDERED_PAGE_CACHE_MAX_BYTES", 1000)
    bg = {"cmyk": np.zeros(400, dtype=np.uint8)}
    assert SE._put_rendered_page_cache("k1", _page(bg=bg))
    # bg compartido (400) + arr de k2 (400) = 1200 > 1000 -> sale k1
    assert SE._put_rendered_page_cache("k2", _page(bg=bg))
    assert list(SE._RENDERED_PAGE_CACHE) == ["k2"]

    monkeypatch.setattr(SE, "_RENDERED_PAGE_CACHE_MAX_BYTES", 1700)
    assert SE._get_rendered_page_cache("k2") is not None
    bg2 = {"cmyk": np.zeros(400, dtype=np.uint8)}
    assert SE._put_rendered_page_cache("k3", _page(bg=bg2))
    assert SE._get_rendered_page_cache("k2") is not None  # k2 mas reciente que k1
    assert SE._put_rendered_page_cache("k4", _page(bg=bg2))
    # total 2000 > 1600: el LRU (k3, no tocado tras k2) es el que sale
    assert list(SE._RENDERED_PAGE_CACHE) == ["k2", "k4"]


def test_single_oversized_entry_is_not_pinned(rendered_cache, monkeypatch):
    monkeypatch.setattr(SE, "_RENDERED_PAGE_CACHE_MAX_BYTES", 100)
    assert not SE._put_rendered_page_cache("big", _page(arr_bytes=400, bg={}))
    assert dict(SE._RENDERED_PAGE_CACHE) == {}
    monkeypatch.setattr(SE, "_RENDERED_PAGE_CACHE_MAX_BYTES", 1000)
    assert SE._put_rendered_page_cache("k", _page(arr_bytes=50, bg={}))
    monkeypatch.setattr(SE, "_RENDERED_PAGE_CACHE_MAX_BYTES", 100)
    assert not SE._put_rendered_page_cache("k", _page(arr_bytes=400, bg={}))
    assert dict(SE._RENDERED_PAGE_CACHE) == {}


def test_count_budget_still_enforced(rendered_cache, monkeypatch):
    monkeypatch.setattr(SE, "_RENDERED_PAGE_CACHE_MAX", 2)
    monkeypatch.setattr(SE, "_RENDERED_PAGE_CACHE_MAX_BYTES", 1 << 30)
    for key in ("a", "b", "c"):
        assert SE._put_rendered_page_cache(key, _page(arr_bytes=10, bg={}))
    assert list(SE._RENDERED_PAGE_CACHE) == ["b", "c"]


def _arial_path():
    path = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Fonts", "arial.ttf")
    return path if os.path.isfile(path) else None


@pytest.mark.skipif(_arial_path() is None, reason="falta arial.ttf")
def test_font_objects_are_per_thread_and_bounded(monkeypatch):
    path = _arial_path()
    main_font = SE._font(path, 24)

    def work(_):
        ident = threading.get_ident()
        first = SE._font(path, 24)
        assert SE._font(path, 24) is first
        return ident, id(first)

    with ThreadPoolExecutor(max_workers=4) as pool:
        seen = dict(pool.map(work, range(8)))
    assert len(set(seen.values())) == len(seen)  # un objeto por hilo, sin compartir
    assert id(main_font) not in seen.values()

    monkeypatch.setattr(SE, "_FONT_CACHE_MAX_PER_THREAD", 4)

    def fill(_):
        for size in range(10, 22):
            SE._font(path, float(size))
        return len(getattr(SE._FONT_TLS, "cache", {}))

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(fill, None).result() <= 4


@pytest.mark.skipif(_arial_path() is None, reason="falta arial.ttf")
def test_concurrent_layout_masks_and_bounded_glyph_caches(monkeypatch):
    path = _arial_path()
    monkeypatch.setattr(SE, "_resolve_font_spec_for_render", lambda name: (path, None))
    for name in ("_GLYPH_ADV_MAX", "_GLYPH_KERN_MAX", "_GLYPH_MASK_MAX"):
        monkeypatch.setattr(SE, name, 32)
    monkeypatch.setattr(SE, "_FILL_ARRAY_MAX", 16)
    sr = [{
        "from": 0, "to": 10, "index": 0, "font_name": "Arial", "font_size": 24.0,
        "fill_color": {"Type": 2, "Values": [0, 0.0, 0.0, 0.0, 1.0]},
    }]
    pr = [{"from": 0, "to": 10, "justification": "left"}]

    def work(_):
        chars, adv, max_size, _just = SE._line_layout("PRUEBA $99", 0, sr, pr, 1.0, 1.0)
        result = SE._line_masks(chars, max_size)
        return (tuple((c["ch"], round(c["adv"], 4)) for c in chars), round(adv, 4),
                result[0].shape)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(work, range(8)))
    assert len(set(results)) == 1

    for i in range(60):  # colores distintos: el cache de relleno no crece sin tope
        SE._fill_color_to_cmyk({"Type": 2, "Values": [0, i / 100.0, 0.0, 0.0]})
    assert len(SE._FILL_ARRAY_CACHE) <= 16
    assert len(SE._GLYPH_ADV_CACHE) <= 32
    assert len(SE._GLYPH_KERN_CACHE) <= 32
    assert len(SE._GLYPH_MASK_CACHE) <= 32


def _fogra_icc():
    from autocarta.exporter import icc_profiles as IP
    return IP.load_icc_bytes("Coated FOGRA39")[0]


def _save_tiff(tmp_path, name, mode="CMYK", dpi=300, icc=True):
    shape = (30, 20, 4) if mode == "CMYK" else (30, 20, 3)
    im = Image.fromarray(np.zeros(shape, dtype=np.uint8), mode)
    path = str(tmp_path / name)
    im.save(path, dpi=(dpi, dpi), icc_profile=_fogra_icc() if icc else None)
    return path


def test_validate_tiff_cmyk_without_pixel_decode(tmp_path, monkeypatch):
    path = _save_tiff(tmp_path, "ok.tif")  # guardar tambien llama load(): antes del parche

    def boom(self, *a, **kw):
        raise AssertionError("validate_tiff_cmyk llamo load(): decodifica pixeles")

    monkeypatch.setattr(Image.Image, "load", boom)
    try:
        from PIL import ImageFile
        monkeypatch.setattr(ImageFile.ImageFile, "load", boom)
    except Exception:
        pass
    res = PV.validate_tiff_cmyk(path, expected_icc_contains="FOGRA39")
    assert res["ok"], res["errors"]
    assert res["mode"] == "CMYK" and res["bands"] == 4
    assert res["dpi"] == [300.0, 300.0] and res["size"] == [20, 30]


def test_validate_tiff_cmyk_rejects_bad_files(tmp_path):
    corrupt = tmp_path / "corrupt.tif"
    corrupt.write_bytes(b"esto no es un TIFF")
    res = PV.validate_tiff_cmyk(str(corrupt))
    assert not res["ok"] and "ilegible" in res["errors"][0]

    res = PV.validate_tiff_cmyk(_save_tiff(tmp_path, "rgb.tif", mode="RGB"))
    assert not res["ok"] and any("CMYK" in e for e in res["errors"])

    res = PV.validate_tiff_cmyk(_save_tiff(tmp_path, "dpi150.tif", dpi=150))
    assert not res["ok"] and any("DPI" in e for e in res["errors"])

    res = PV.validate_tiff_cmyk(_save_tiff(tmp_path, "noicc.tif", icc=False))
    assert not res["ok"] and any("ICC" in e for e in res["errors"])

    # Pixel data cortada: la cabecera abre, pero el strip se sale del archivo.
    big = tmp_path / "trunc.tif"
    Image.fromarray(np.zeros((200, 200, 4), dtype=np.uint8), "CMYK").save(
        str(big), dpi=(300, 300), icc_profile=_fogra_icc())
    data = big.read_bytes()
    big.write_bytes(data[:-1000])
    res = PV.validate_tiff_cmyk(str(big))
    assert not res["ok"]
    assert any("truncado" in e or "ilegible" in e for e in res["errors"])
