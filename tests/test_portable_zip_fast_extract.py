"""Pruebas rápidas del empaquetado de site-packages (menos archivos en el ZIP)."""
from __future__ import annotations

import os
import stat
import zipfile

from autocarta.scripts import build_portable_psf as bpsf


def _touch(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _fake_runtime(tmp_path):
    site = tmp_path / "runtime" / "Lib" / "site-packages"
    _touch(site / "openpyxl" / "__init__.py")
    _touch(site / "openpyxl" / "workbook" / "workbook.py")
    _touch(site / "openpyxl" / "__pycache__" / "x.pyc")
    _touch(site / "openpyxl-3.1.5.dist-info" / "METADATA", b"Name: openpyxl\n")
    _touch(site / "openpyxl-3.1.5.dist-info" / "entry_points.txt", b"[console_scripts]\n")
    _touch(site / "openpyxl-3.1.5.dist-info" / "RECORD")
    _touch(site / "openpyxl-3.1.5.dist-info" / "LICENSE")
    _touch(site / "openpyxl-3.1.5.dist-info" / "licenses" / "LICENSE")
    _touch(site / "pypdf" / "__init__.py")
    _touch(site / "pypdf" / "py.typed")
    _touch(site / "et_xmlfile" / "__init__.py")
    _touch(site / "numpy" / "_core" / "multiarray.pyd", b"dll")
    _touch(site / "numpy" / "_core" / "tests" / "test_core.py")
    _touch(site / "numpy" / "lib" / "type_check.pyi")
    _touch(site / "numpy" / "core" / "include" / "numpy" / "arrayobject.h")
    _touch(site / "webview" / "__init__.py")
    _touch(site / "webview" / "lib" / "Microsoft.Web.WebView2.Core.dll", b"dll")
    _touch(site / "clr_loader" / "ffi" / "dlls" / "clrloader.dll", b"dll")
    _touch(site / "cv2" / "config.py")
    _touch(site / "cv2" / "docs" / "guide.md")
    _touch(site / "cv2" / "examples" / "demo.py")
    return site


def test_strip_removes_bloat_and_keeps_runtime_binaries(tmp_path):
    site = _fake_runtime(tmp_path)
    runtime = tmp_path / "runtime"

    removed = bpsf.strip_site_packages_bloat(str(runtime))

    assert removed == 10
    assert not (site / "openpyxl" / "__pycache__").exists()
    assert not (site / "numpy" / "_core" / "tests").exists()
    assert not (site / "numpy" / "lib" / "type_check.pyi").exists()
    assert not (site / "numpy" / "core" / "include").exists()
    assert not (site / "pypdf" / "py.typed").exists()
    assert not (site / "cv2" / "docs").exists()
    assert not (site / "cv2" / "examples").exists()
    dist = site / "openpyxl-3.1.5.dist-info"
    assert (dist / "METADATA").is_file()
    assert (dist / "entry_points.txt").is_file()
    assert not (dist / "RECORD").exists()
    assert not (dist / "LICENSE").exists()
    assert not (dist / "licenses").exists()
    # numpy/_core y los binarios que cargan DLLs quedan intactos
    assert (site / "numpy" / "_core" / "multiarray.pyd").is_file()
    assert (site / "webview" / "lib" / "Microsoft.Web.WebView2.Core.dll").is_file()
    assert (site / "clr_loader" / "ffi" / "dlls" / "clrloader.dll").is_file()
    assert (site / "openpyxl" / "workbook" / "workbook.py").is_file()
    # idempotente
    assert bpsf.strip_site_packages_bloat(str(runtime)) == 0


def test_pack_pure_python_libs_is_deterministic_stored_and_compact(tmp_path):
    hashes = []
    for index in (1, 2):
        site = _fake_runtime(tmp_path / ("run%d" % index))
        runtime = tmp_path / ("run%d" % index) / "runtime"
        bpsf.strip_site_packages_bloat(str(runtime))

        packed = bpsf.pack_pure_python_libs(str(runtime))

        archive = runtime / bpsf.PURE_PYTHON_LIBS_ZIP
        assert packed == 4
        assert archive.is_file()
        for package in bpsf.PURE_PYTHON_PACKAGES:
            assert not (site / package).exists()
        assert (site / "webview" / "__init__.py").is_file()
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            names = [info.filename for info in infos]
            assert names == sorted(names)
            assert names == [
                "et_xmlfile/__init__.py",
                "openpyxl/__init__.py",
                "openpyxl/workbook/workbook.py",
                "pypdf/__init__.py",
            ]
            for info in infos:
                assert info.compress_type == zipfile.ZIP_STORED
                assert info.date_time == bpsf.ZIP_TIMESTAMP
                assert stat.S_IMODE(info.external_attr >> 16) == 0o644
        hashes.append(bpsf._sha256_file(archive))
    assert hashes[0] == hashes[1]


def test_pack_pure_python_libs_without_packages_is_noop(tmp_path):
    runtime = tmp_path / "runtime"
    (runtime / "Lib" / "site-packages").mkdir(parents=True)

    assert bpsf.pack_pure_python_libs(str(runtime)) == 0
    assert not (runtime / bpsf.PURE_PYTHON_LIBS_ZIP).exists()


def test_write_pth_lists_libs_zip_right_after_stdlib(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    bpsf.write_pth(str(runtime), with_app=True)

    lines = (runtime / "python312._pth").read_text(encoding="utf-8").splitlines()
    assert lines == ["python312.zip", "python312_libs.zip", ".",
                     "..\\app", "Lib\\site-packages", "import site"]
    bpsf.write_pth(str(runtime), with_app=False)
    lines = (runtime / "python312._pth").read_text(encoding="utf-8").splitlines()
    assert lines[1] == "python312_libs.zip"
    assert "..\\app" not in lines


def test_install_wheels_passes_no_compile(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(bpsf, "_run", lambda cmd, **kwargs: calls.append(cmd))

    bpsf.install_wheels(str(tmp_path / "runtime"), ["openpyxl==3.1.5"])

    assert len(calls) == 1
    command = calls[0]
    assert "--no-compile" in command
    assert "--target" in command
    assert command[-1] == "openpyxl==3.1.5"
    assert os.path.join(str(tmp_path / "runtime"), "Lib", "site-packages") in command
