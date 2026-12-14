"""Candados del ZIP liviano v1.25.2: pruning seguro y Deflate nivel 9."""
from __future__ import annotations

import zipfile
import zlib

from autocarta.scripts import build_portable_psf as bpsf


def _touch(root, rel: str, data: bytes = b"x"):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_pruning_removes_development_payload_and_keeps_runtime(tmp_path):
    runtime = tmp_path / "runtime"
    site = runtime / "Lib" / "site-packages"
    essential = {
        "runtime/pythonw.exe": b"psf-pythonw",
        "runtime/python312.dll": b"psf-python312",
        "runtime/python3.dll": b"psf-python3",
        "runtime/_ssl.pyd": b"psf-ssl",
        "runtime/Lib/site-packages/numpy/_core/_multiarray_umath.pyd": b"numpy-core",
        "runtime/Lib/site-packages/numpy/_core/_multiarray_tests.pyd": b"numpy-test-binary",
        "runtime/Lib/site-packages/numpy/lib/__init__.py": b"numpy-lib",
        "runtime/Lib/site-packages/numpy/_pytesttester.py": b"numpy-startup-helper",
        "runtime/Lib/site-packages/PIL/_imaging.pyd": b"pillow-core",
        "runtime/Lib/site-packages/pymupdf/mupdfcpp64.dll": b"mupdf-runtime",
        "runtime/Lib/site-packages/pymupdf/_mupdf.pyd": b"mupdf-bindings",
        "runtime/Lib/site-packages/cv2/cv2.pyd": b"opencv-core",
        "runtime/Lib/site-packages/webview/lib/Microsoft.Web.WebView2.Core.dll": b"webview2",
        "app/autocarta/assets/branding/logo.png": b"branding",
        "assets/icc/Coated_FOGRA39.icc": b"icc-dist",
    }
    for rel, data in essential.items():
        _touch(tmp_path, rel, data)

    bloat = (
        "runtime/Lib/site-packages/bin/f2py.exe",
        "runtime/Lib/site-packages/pytest/__init__.py",
        "runtime/Lib/site-packages/_pytest/__init__.py",
        "runtime/Lib/site-packages/playwright/__init__.py",
        "runtime/Lib/site-packages/pip/__init__.py",
        "runtime/Lib/site-packages/setuptools/__init__.py",
        "runtime/Lib/site-packages/wheel/__init__.py",
        "runtime/Lib/site-packages/mypy/__init__.py",
        "runtime/Lib/site-packages/ruff/__init__.py",
        "runtime/Lib/site-packages/pytest-9.2.0.dist-info/METADATA",
        "runtime/Lib/site-packages/numpy/_core/tests/test_core.py",
        "runtime/Lib/site-packages/numpy/testing/__init__.py",
        "runtime/Lib/site-packages/numpy/f2py/__init__.py",
        "runtime/Lib/site-packages/numpy/distutils/__init__.py",
        "runtime/Lib/site-packages/numpy/doc/ufuncs.py",
        "runtime/Lib/site-packages/numpy/_core/include/numpy/arrayobject.h",
        "runtime/Lib/site-packages/numpy/_core/lib/npymath.lib",
        "runtime/Lib/site-packages/PIL/Tests/test_image.py",
        "runtime/Lib/site-packages/openpyxl/tests/test_workbook.py",
        "runtime/Lib/site-packages/pypdf/tests/test_pdf.py",
        "runtime/Lib/site-packages/fontTools/Tests/test_font.py",
        "runtime/Lib/site-packages/pymupdf/mupdf-devel/lib/mupdfcpp64.lib",
        "runtime/Lib/site-packages/numpy/_core/debug.pdb",
        "runtime/Lib/site-packages/numpy/_core/stub.pyi",
        "runtime/Lib/site-packages/cv2/opencv.hpp",
        "runtime/Lib/site-packages/cffi/_cffi_backend.c",
        "runtime/Lib/site-packages/cffi/_cffi_backend.cpp",
        "runtime/Lib/site-packages/cffi/_cffi_backend.pxd",
        "runtime/Lib/site-packages/cffi/_cffi_backend.pyx",
        # v1.25.2: video, caras y AVIF no se usan en AutoCarta.
        "runtime/Lib/site-packages/cv2/opencv_videoio_ffmpeg510_64.dll",
        "runtime/Lib/site-packages/cv2/data/haarcascade_frontalface_default.xml",
        "runtime/Lib/site-packages/PIL/_avif.cp312-win_amd64.pyd",
    )
    for rel in bloat:
        _touch(tmp_path, rel)

    removed = bpsf.strip_site_packages_bloat(str(runtime))

    assert removed >= len(bloat)
    assert all(not (tmp_path / rel).exists() for rel in bloat)
    assert all((tmp_path / rel).read_bytes() == data for rel, data in essential.items())
    assert bpsf.strip_site_packages_bloat(str(runtime)) == 0


def test_duplicate_icc_copy_is_removed_and_root_copy_kept(tmp_path):
    root_icc = _touch(tmp_path, "assets/icc/Coated_FOGRA39.icc", b"icc-dist")
    for name in ("Coated_FOGRA39", "Japan_Web_Coated_Ad", "GRACoL2006_Coated1v2"):
        _touch(tmp_path, "app/autocarta/assets/icc/%s.icc" % name, b"icc-app")
    keep = _touch(tmp_path, "app/autocarta/ui/app.js", b"ui")

    assert bpsf.strip_duplicate_icc(str(tmp_path)) == 3
    assert not (tmp_path / "app" / "autocarta" / "assets" / "icc").exists()
    assert root_icc.read_bytes() == b"icc-dist"
    assert keep.exists()
    assert bpsf.strip_duplicate_icc(str(tmp_path)) == 0


def test_portable_icc_discovery_searches_package_root(tmp_path, monkeypatch):
    from autocarta.exporter import icc_profiles

    root = tmp_path / "portable"
    runtime = root / "runtime"
    runtime.mkdir(parents=True)
    (root / "assets" / "icc").mkdir(parents=True)
    monkeypatch.setattr(icc_profiles.sys, "executable", str(runtime / "python.exe"))

    dirs = icc_profiles._icc_search_dirs()

    assert str(root / "assets" / "icc") in dirs


def test_distribution_zip_uses_deflated_level9(tmp_path):
    stem = "AutoCarta_v9.9.9_2026-01-02"
    source = tmp_path / "source"
    payload = bytes((index * 73 + index // 251) % 256 for index in range(200_000))
    _touch(source, "VERSION.txt", (stem + "\n").encode("utf-8"))
    _touch(source, "payload.bin", payload)
    output = tmp_path / (stem + ".zip")

    bpsf.create_deterministic_zip(str(source), str(output), expected_stem=stem)

    with zipfile.ZipFile(output) as zf:
        assert zf.read("VERSION.txt").decode("utf-8").strip() == stem
        infos = [info for info in zf.infolist() if not info.is_dir()]
        assert all(info.compress_type == zipfile.ZIP_DEFLATED for info in infos)
        payload_info = zf.getinfo("payload.bin")
        compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
        expected_size = len(compressor.compress(payload) + compressor.flush())
        assert payload_info.compress_size == expected_size
    assert bpsf._zip_info("payload.bin", False)._compresslevel == 9
