"""Pruebas del parche ligero de actualizacion en 1 clic (Pilar 3, v1.17.0)."""
from __future__ import annotations

import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from autocarta.scripts import build_patch_update as bpu
from autocarta.scripts import build_portable_psf as bpsf

DATE = "2026-12-04"


def _runtime_installed() -> bool:
    return any(os.path.isfile(path) for path in bpu.RUNTIME_CANDIDATES)


@pytest.fixture(scope="module")
def patch(tmp_path_factory):
    if not _runtime_installed():
        pytest.skip("No hay runtime Python 3.12 embebido para compilar .pyc")
    out = tmp_path_factory.mktemp("patch_out")
    return bpu.build_patch_update(output_dir=str(out), build_date=DATE)


def _fake_install(root: Path) -> dict:
    (root / "data").mkdir(parents=True)
    (root / "compiled" / "pkg").mkdir(parents=True)
    (root / "app" / "autocarta" / "assets" / "icc").mkdir(parents=True)
    (root / "runtime").mkdir()
    fixtures = {
        "data": root / "data" / "autocarta.sqlite",
        "compiled": root / "compiled" / "pkg" / "manifest.json",
        "config": root / "config.json",
    }
    fixtures["data"].write_bytes(b"SQLite format 3\x00datos-del-cliente")
    fixtures["compiled"].write_bytes(b'{"background": "bg.tif", "pages": []}')
    fixtures["config"].write_bytes(b'{"brand": "MVC", "icc_profile": "Coated FOGRA39"}')
    (root / "app" / "autocarta" / "__init__.pyc").write_bytes(b"OLD-APP")
    (root / "app" / "autocarta" / "assets" / "icc" / "Coated_FOGRA39.icc").write_bytes(
        b"OLD-ICC")
    (root / "runtime" / "python.exe").write_bytes(b"runtime-intacto")
    (root / "AutoCarta.cmd").write_bytes(b"@echo off\r\n")
    return fixtures


def test_patch_zip_is_small_clean_and_deterministic(patch):
    zip_path = Path(patch["zip"])
    stem = patch["patch"]

    assert zip_path.is_file()
    assert zip_path.name == stem + ".zip"
    assert zip_path.stat().st_size < 15 * 1024 * 1024
    assert patch["size_mb"] < 15

    sidecar = Path(str(zip_path) + ".sha256")
    assert sidecar.is_file()
    assert sidecar.read_text(encoding="ascii").split()[0] == bpsf._sha256_file(zip_path)

    with zipfile.ZipFile(zip_path) as zf:
        files = [info for info in zf.infolist() if not info.is_dir()]
        names = [info.filename for info in files]
        assert len(files) < 100
        assert zf.read(stem + "/VERSION.txt").decode("utf-8-sig").strip() == (
            "AutoCarta_v%s_%s" % (patch["version"], DATE))
        assert stem + "/Actualizar_AutoCarta.cmd" in names
        assert stem + "/LEEME_ACTUALIZAR.txt" in names
        assert stem + "/app/webview_boot.py" in names
        app_files = [n for n in names if n.startswith(stem + "/app/autocarta/")]
        assert any(n.endswith(".pyc") for n in app_files)
        assert not [n for n in app_files if n.endswith(".py")]

    assert bpu.check_patch_zip(str(zip_path), root_prefix=stem + "/") == []

    rebuilt = bpu.build_patch_update(output_dir=str(zip_path.parent), build_date=DATE)
    assert rebuilt["sha256"] == patch["sha256"]

    print("\nParche: %.2f MB, %d archivos, SHA-256 %s"
          % (patch["size_mb"], len(files), patch["sha256"]))


@pytest.mark.skipif(os.name != "nt", reason="el actualizador es cmd.exe")
def test_update_cmd_preserves_user_data(patch, tmp_path):
    stem = patch["patch"]
    patch_dir = tmp_path / "parche"
    with zipfile.ZipFile(patch["zip"]) as zf:
        zf.extractall(patch_dir)
    cmd_path = patch_dir / stem / "Actualizar_AutoCarta.cmd"
    assert cmd_path.is_file()

    fake = tmp_path / "Mi AutoCarta"
    fixtures = _fake_install(fake)
    before = {key: path.read_bytes() for key, path in fixtures.items()}
    before_mtime = {key: path.stat().st_mtime_ns for key, path in fixtures.items()}
    runtime_before = (fake / "runtime" / "python.exe").read_bytes()
    launcher_before = (fake / "AutoCarta.cmd").read_bytes()

    command = 'cmd.exe /c ""%s" "%s" /Y"' % (cmd_path, fake)
    proc = subprocess.run(command, capture_output=True, text=True, timeout=180)

    output = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 0, output
    assert ("Listo: AutoCarta actualizada a v%s." % patch["version"]) in output

    expected_version = "AutoCarta_v%s_%s" % (patch["version"], DATE)
    assert (fake / "VERSION.txt").read_text(encoding="utf-8-sig").strip() == expected_version

    new_init = (fake / "app" / "autocarta" / "__init__.pyc").read_bytes()
    assert new_init != b"OLD-APP"
    assert (fake / "app" / "autocarta" / "desktop_main.pyc").is_file()
    assert (fake / "app" / "webview_boot.py").is_file()
    assert not list((fake / "app" / "autocarta").rglob("*.py"))

    backup = fake / "backups" / "app_prev"
    assert backup.is_dir()
    assert (backup / "autocarta" / "__init__.pyc").read_bytes() == b"OLD-APP"
    assert (fake / "app" / "autocarta" / "assets" / "icc" /
            "Coated_FOGRA39.icc").is_file()

    for key, path in fixtures.items():
        assert path.read_bytes() == before[key], "%s fue modificado" % path
        assert path.stat().st_mtime_ns == before_mtime[key], "%s fue tocado" % path
    assert (fake / "runtime" / "python.exe").read_bytes() == runtime_before
    assert (fake / "AutoCarta.cmd").read_bytes() == launcher_before
