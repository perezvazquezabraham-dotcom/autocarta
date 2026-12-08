"""OPT-01: transforms ICC por hilo en paralelo real (sin lock global).

Verifica paridad bit a bit contra una conversion de una sola pasada
(``ImageCms.profileToProfile``), seguridad bajo llamadas concurrentes, que
los workers de ``_CMS_POOL`` usan instancias ``ImageCmsTransform`` distintas
sin pasar por ``_CMS_APPLY_LOCK`` y que la cache por hilo esta acotada.
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest
from PIL import Image, ImageCms

from autocarta.exporter import icc_profiles as IP

_REQUIRES_PARALLEL = pytest.mark.skipif(
    IP._CMS_WORKERS <= 1, reason="pool CMS de un solo hilo")

FOGRA39 = IP.cmyk_fallback_icc()
GRACOL, _name = IP.load_icc_bytes("gracol2006_coated1")
_FLAGS = ImageCms.Flags.BLACKPOINTCOMPENSATION | IP._CMS_FLAGS_NOCACHE
_INTENT = ImageCms.Intent.RELATIVE_COLORIMETRIC


def _arr(seed: int, h: int = 900, w: int = 1200) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(0, 256, size=(h, w, 4), dtype=np.uint8)


def _ref(arr: np.ndarray, src_icc: bytes, dst) -> np.ndarray:
    """Referencia de una sola pasada con los mismos intent/flags que la app."""
    im = Image.fromarray(arr, mode="CMYK")
    if dst == "sRGB":
        out = ImageCms.profileToProfile(
            im, IP._get_cms_profile(src_icc), IP._get_srgb_profile(),
            renderingIntent=_INTENT, outputMode="RGB", flags=_FLAGS)
    else:
        out = ImageCms.profileToProfile(
            im, IP._get_cms_profile(src_icc), IP._get_cms_profile(dst),
            renderingIntent=_INTENT, outputMode="CMYK", flags=_FLAGS)
    return np.asarray(out)


@_REQUIRES_PARALLEL
def test_cmyk_to_srgb_large_parallel_bit_exact():
    assert 900 * 1200 > IP._CMS_PARALLEL_MIN_PIXELS
    arr = _arr(1234)
    got = IP.cmyk_array_to_srgb_array(arr, FOGRA39)
    expected = _ref(arr, FOGRA39, "sRGB")
    assert got.shape == expected.shape == (900, 1200, 3)
    assert np.array_equal(got, expected)


@_REQUIRES_PARALLEL
def test_cmyk_to_cmyk_large_parallel_bit_exact():
    arr = _arr(4321)
    got = IP.convert_cmyk_array(arr, FOGRA39, GRACOL)
    expected = _ref(arr, FOGRA39, GRACOL)
    assert got.shape == expected.shape == (900, 1200, 4)
    assert np.array_equal(got, expected)


@_REQUIRES_PARALLEL
def test_cmyk_to_srgb_image_large_bit_exact():
    arr = _arr(99)
    out = IP.cmyk_to_srgb(Image.fromarray(arr, mode="CMYK"), FOGRA39)
    assert np.array_equal(np.asarray(out), _ref(arr, FOGRA39, "sRGB"))


@_REQUIRES_PARALLEL
def test_concurrent_callers_no_corruption():
    seeds = (1, 2, 3, 4)
    arrs = {s: _arr(s, h=700, w=900) for s in seeds}
    expected_srgb = {s: _ref(a, FOGRA39, "sRGB") for s, a in arrs.items()}
    expected_cmyk = {s: _ref(a, FOGRA39, GRACOL) for s, a in arrs.items()}

    def work(seed: int):
        a = arrs[seed]
        return (IP.cmyk_array_to_srgb_array(a, FOGRA39),
                IP.convert_cmyk_array(a, FOGRA39, GRACOL))

    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(work, seeds))
    for seed, (srgb, cmyk) in zip(seeds, results):
        assert np.array_equal(srgb, expected_srgb[seed]), seed
        assert np.array_equal(cmyk, expected_cmyk[seed]), seed


@_REQUIRES_PARALLEL
def test_pool_workers_distinct_xforms_no_global_lock(monkeypatch):
    records: list[tuple[int, int]] = []
    records_lock = threading.Lock()
    orig_get = IP._get_thread_xform

    def spy_get(cache_key, build_fn):
        xform = orig_get(cache_key, build_fn)
        with records_lock:
            records.append((threading.get_ident(), id(xform)))
        return xform

    locked_calls: list[int] = []
    orig_locked = IP._apply_cms_locked

    def spy_locked(xform, source, target):
        locked_calls.append(threading.get_ident())
        return orig_locked(xform, source, target)

    monkeypatch.setattr(IP, "_get_thread_xform", spy_get)
    monkeypatch.setattr(IP, "_apply_cms_locked", spy_locked)

    arr = _arr(77, h=1600, w=1400)
    got = IP.cmyk_array_to_srgb_array(arr, FOGRA39)
    assert np.array_equal(got, _ref(arr, FOGRA39, "sRGB"))
    # La ruta paralela nunca serializa con el lock global de transforms crudas.
    assert locked_calls == []

    by_thread: dict[int, set[int]] = {}
    for ident, xid in records:
        by_thread.setdefault(ident, set()).add(xid)
    # Cada hilo resuelve siempre la MISMA instancia para la misma clave...
    assert all(len(ids) == 1 for ids in by_thread.values()), by_thread
    # ...y al menos dos hilos (pool real) usan instancias distintas.
    assert len(by_thread) >= 2
    assert len({next(iter(ids)) for ids in by_thread.values()}) >= 2


def test_thread_local_cache_is_bounded():
    outcome: dict = {}
    max_entries = IP._CMS_THREAD_XFORM_MAX

    def probe():
        builds: list[object] = []

        def build():
            obj = object()
            builds.append(obj)
            return obj

        first = IP._get_thread_xform("k0", build)
        again = IP._get_thread_xform("k0", build)
        outcome["same_instance"] = again is first
        outcome["builds_after_hit"] = len(builds)
        for i in range(1, max_entries + 25):
            IP._get_thread_xform(f"k{i}", build)
        cache = getattr(IP._CMS_THREAD_LOCAL, "xform_cache", {})
        outcome["size"] = len(cache)
        outcome["first_evicted"] = "k0" not in cache
        outcome["last_present"] = f"k{max_entries + 24}" in cache

    t = threading.Thread(target=probe)
    t.start()
    t.join(timeout=30)
    assert not t.is_alive()
    assert outcome["same_instance"] is True
    assert outcome["builds_after_hit"] == 1
    assert outcome["size"] == max_entries
    assert outcome["first_evicted"] is True
    assert outcome["last_present"] is True


def test_legacy_raw_xform_path_still_works(monkeypatch):
    """Compatibilidad: transform cruda externa sigue aplicando bajo el lock."""
    arr = _arr(5, h=64, w=80)
    xform = IP._get_cmyk_to_srgb_transform(FOGRA39)
    locked_calls: list[int] = []
    orig_locked = IP._apply_cms_locked

    def spy_locked(x, source, target):
        locked_calls.append(1)
        return orig_locked(x, source, target)

    monkeypatch.setattr(IP, "_apply_cms_locked", spy_locked)
    got = IP._apply_cms_transform_array(arr, xform, in_mode="CMYK")
    assert np.array_equal(got, _ref(arr, FOGRA39, "sRGB"))
    assert locked_calls

    im = Image.fromarray(arr, mode="CMYK")
    out = IP._apply_cms_transform(im, xform)
    assert np.array_equal(np.asarray(out), _ref(arr, FOGRA39, "sRGB"))
