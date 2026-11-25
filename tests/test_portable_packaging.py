"""Pruebas rápidas del empaquetador portable PSF."""
from __future__ import annotations

import contextlib
import io
import json
import marshal
import os
import stat
import sys
import zipfile
from types import SimpleNamespace
from unittest import mock

import pytest

from autocarta.scripts import build_portable
from autocarta.scripts import build_portable_psf as bpsf
from autocarta.scripts import update_local_app


def _code_from_pyc(path):
    return marshal.loads(path.read_bytes()[16:])


def test_retired_builder_fails_without_creating_exe(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert build_portable.main() != 0
    assert "build_portable_psf.py" in capsys.readouterr().err
    assert not (tmp_path / "AutoCarta.exe").exists()


def test_copy_app_excludes_retired_builder(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    package = repo / "autocarta"
    scripts = package / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "build_portable.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
    (package / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.setattr(bpsf, "REPO", str(repo))

    target = tmp_path / "package"
    bpsf.copy_app(str(target), require_license=False, bytecode_only=False)

    assert (target / "app" / "autocarta" / "module.py").is_file()
    assert not (target / "app" / "autocarta" / "scripts" / "build_portable.py").exists()
    assert not (target / "app" / "autocarta" / "scripts" / "build_portable.pyc").exists()


def test_bytecode_compilation_strips_machine_path(tmp_path):
    package = tmp_path / "package"
    package.mkdir()
    (package / "module.py").write_text("VALUE = 1\n", encoding="utf-8")

    removed = bpsf._compile_bytecode_only(str(package))

    pyc = package / "module.pyc"
    assert removed == 1
    assert pyc.is_file()
    assert not (package / "module.py").exists()
    code = _code_from_pyc(pyc)
    assert code.co_filename == "module.py"
    assert str(package) not in code.co_filename


def test_update_local_app_cleans_stale_builder_and_strips_paths(tmp_path):
    repo = tmp_path / "repo"
    package = repo / "autocarta"
    package.mkdir(parents=True)
    (repo / "VERSION").write_text("9.9.9\n", encoding="utf-8")
    (package / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / "build_portable.py").write_text("raise SystemExit(1)\n", encoding="utf-8")

    target = tmp_path / "target"
    old_scripts = target / "app" / "autocarta" / "scripts"
    old_scripts.mkdir(parents=True)
    (target / "runtime").mkdir()
    (old_scripts / "build_portable.pyc").write_bytes(b"stale")

    result = update_local_app.update_local_app(
        str(target), repo_root=str(repo), python_exe=sys.executable)

    assert result["ok"] is True
    new_package = target / "app" / "autocarta"
    assert not (new_package / "build_portable.py").exists()
    assert not (new_package / "scripts" / "build_portable.pyc").exists()
    code = _code_from_pyc(new_package / "module.pyc")
    assert code.co_filename == "module.py"
    assert str(target) not in code.co_filename


def test_deterministic_zip_is_reproducible_and_labeled(tmp_path):
    stem = "AutoCarta_v9.9.9_2026-01-02"
    hashes = []
    for index in (1, 2):
        source = tmp_path / ("source%d" % index)
        (source / "nested").mkdir(parents=True)
        (source / "empty").mkdir()
        (source / "VERSION.txt").write_text(stem + "\n", encoding="utf-8")
        (source / "nested" / "b.txt").write_text("b\n", encoding="utf-8")
        (source / "a.txt").write_text("a\n", encoding="utf-8")
        os.utime(source / "a.txt", (1700000000 + index, 1700000000 + index))
        os.chmod(source / "a.txt", 0o600)
        output = tmp_path / ("out%d" % index) / (stem + ".zip")
        bpsf.create_deterministic_zip(str(source), str(output), expected_stem=stem)
        hashes.append(bpsf._sha256_file(output))
        assert bpsf.verify_sha256(str(output)) is True
        with zipfile.ZipFile(output) as zf:
            names = zf.namelist()
            assert names == sorted(names)
            assert zf.read("VERSION.txt").decode("utf-8").strip() == output.stem
            for info in zf.infolist():
                assert info.date_time == bpsf.ZIP_TIMESTAMP
                expected_mode = 0o755 if info.is_dir() else 0o644
                assert stat.S_IMODE(info.external_attr >> 16) == expected_mode
    assert hashes[0] == hashes[1]


def test_atomic_directory_swap_restores_previous_on_failure(tmp_path, monkeypatch):
    target = tmp_path / "package"
    target.mkdir()
    (target / "good.txt").write_text("good", encoding="utf-8")
    staging = tmp_path / "package.tmp"
    staging.mkdir()
    (staging / "new.txt").write_text("new", encoding="utf-8")
    real_replace = os.replace

    def fail_publish(src, dst):
        if os.path.abspath(src) == os.path.abspath(staging) and \
                os.path.abspath(dst) == os.path.abspath(target):
            raise OSError("fallo simulado")
        return real_replace(src, dst)

    monkeypatch.setattr(bpsf.os, "replace", fail_publish)
    with pytest.raises(OSError, match="fallo simulado"):
        bpsf._atomic_swap_directory(str(staging), str(target))

    assert (target / "good.txt").read_text(encoding="utf-8") == "good"
    assert not (target / "new.txt").exists()
    assert not (tmp_path / "package.previous").exists()


def test_failed_build_preserves_previous_package(tmp_path, monkeypatch):
    target = tmp_path / "package"
    target.mkdir()
    (target / "good.txt").write_text("good", encoding="utf-8")
    empty_icc = tmp_path / "icc"
    empty_icc.mkdir()

    monkeypatch.setattr(bpsf, "SRC_ICC", str(empty_icc))
    monkeypatch.setattr(bpsf, "download_embed", lambda **kwargs: "fake.zip")
    monkeypatch.setattr(
        bpsf, "extract_runtime",
        lambda _zip, runtime, **_kwargs: os.makedirs(runtime, exist_ok=True))
    monkeypatch.setattr(bpsf, "verify_signatures", lambda _runtime: [])
    monkeypatch.setattr(bpsf, "write_pth", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bpsf, "download_wheels", lambda **_kwargs: None)
    monkeypatch.setattr(bpsf, "install_wheels", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bpsf, "verify_no_bloat_packages", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(bpsf, "copy_app", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        bpsf, "_write_distribution_data",
        lambda _target, _clean: {"values_scrubbed": 0})

    def fail_launchers(_target):
        raise RuntimeError("fallo simulado antes de publicar")

    monkeypatch.setattr(bpsf, "write_launchers", fail_launchers)
    with pytest.raises(RuntimeError, match="fallo simulado"):
        bpsf.build_portable(
            target_dir=str(target), output_dir=str(tmp_path / "out"),
            build_date="2026-01-02", skip_download=True, clean_day0=True)

    assert (target / "good.txt").read_text(encoding="utf-8") == "good"
    assert not (tmp_path / "package.tmp").exists()
    version = bpsf._read_version()
    assert not (tmp_path / "out" / ("AutoCarta_v%s_2026-01-02.zip" % version)).exists()


def test_embed_extraction_rejects_traversal_and_verifies_hash(tmp_path):
    archive = tmp_path / "embed.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../escape.txt", "bad")
    digest = bpsf._sha256_file(archive)
    runtime = tmp_path / "runtime"

    with pytest.raises(RuntimeError, match="insegura"):
        bpsf.extract_runtime(str(archive), str(runtime), expected_sha256=digest)
    assert not (tmp_path / "escape.txt").exists()

    with pytest.raises(RuntimeError, match="SHA-256 invalido"):
        bpsf.extract_runtime(str(archive), str(runtime), expected_sha256="0" * 64)


def _run_smoke_source(*, edge_error=False, doctor_ok=True, webview2_ok=True):
    doctor = SimpleNamespace(
        run_doctor=lambda _path: {
            "ok": doctor_ok, "errors": [] if doctor_ok else ["doctor fail"],
            "warnings": []},
        _check_webview2=lambda: {
            "status": "ok" if webview2_ok else "warning"},
    )

    def fake_import_module(name):
        if name == "webview.platforms.edgechromium" and edge_error:
            raise ImportError("edge fallido")
        return SimpleNamespace(__version__="fake")

    output = io.StringIO()
    with mock.patch("importlib.import_module", side_effect=fake_import_module), \
            mock.patch.dict(sys.modules, {"autocarta": SimpleNamespace(doctor=doctor)}), \
            mock.patch.object(sys, "argv", ["smoke.py", "workspace"]), \
            contextlib.redirect_stdout(output):
        with pytest.raises(SystemExit) as exc:
            exec(compile(bpsf.SMOKE_PY, "smoke_psf.py", "exec"), {"__name__": "__main__"})
    return exc.value.code, json.loads(output.getvalue())


def test_smoke_source_fails_when_edgechromium_import_fails():
    rc, report = _run_smoke_source(edge_error=True)
    assert rc == 1
    assert report["edgechromium_backend"] != "ok"


def test_smoke_source_fails_when_doctor_fails():
    rc, report = _run_smoke_source(doctor_ok=False)
    assert rc == 1
    assert report["doctor_ok"] is False


def test_smoke_source_fails_without_webview2():
    rc, report = _run_smoke_source(webview2_ok=False)
    assert rc == 1
    assert report["webview2_ok"] is False


def test_standalone_renderer_resolves_relative_config_source(tmp_path, monkeypatch):
    from autocarta.engines import standalone_renderer as renderer

    poc = tmp_path / "poc"
    poc.mkdir()
    profile = poc / "fogra.icc"
    profile.write_bytes(b"icc")
    (poc / "config.json").write_text(
        json.dumps({"fogra_source": "fogra.icc"}), encoding="utf-8")
    monkeypatch.delenv("AUTOCARTA_FOGRA_SOURCE", raising=False)

    assert renderer._resolve_fogra_source(str(poc)) == str(profile)
