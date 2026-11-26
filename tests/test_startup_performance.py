"""Regresiones de las rutas rapidas de arranque sin perder verificaciones."""
from __future__ import annotations

import json
import os
import sys
import threading
from types import SimpleNamespace

import pytest

from autocarta import desktop_main, doctor, safety, webview_app


@pytest.mark.skipif(sys.platform != "win32", reason="ADS Zone.Identifier solo existe en Windows NTFS")
def test_unblock_runtime_dlls_scans_without_os_walk(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime"
    nested = runtime / "Lib" / "site-packages" / "pythonnet" / "runtime"
    nested.mkdir(parents=True)
    dll = nested / "Python.Runtime.dll"
    dll.write_bytes(b"MZfake")
    ads = str(dll) + ":Zone.Identifier"
    with open(ads, "w", encoding="utf-8") as fh:
        fh.write("[ZoneTransfer]\r\nZoneId=3\r\n")

    def fail_walk(*_args, **_kwargs):
        raise AssertionError("el arranque no debe depender de os.walk")

    monkeypatch.setattr(os, "walk", fail_walk)
    assert desktop_main.unblock_runtime_dlls([str(runtime)]) == 1
    assert not os.path.exists(ads)
    assert dll.read_bytes() == b"MZfake"
    assert desktop_main.unblock_runtime_dlls([str(runtime)]) == 0


def _write_manifest(workspace, raw):
    package = workspace / "compiled" / "carta"
    package.mkdir(parents=True)
    manifest = package / "manifest.json"
    manifest.write_text(raw, encoding="utf-8")
    return manifest


def test_clean_manifest_skips_recursive_string_walk(monkeypatch, tmp_path):
    raw = json.dumps({
        "template": {"name": "Carta"},
        "pages": [{"name": "Pag 1", "background": "pagina.tif"}],
    }, ensure_ascii=False)
    manifest = _write_manifest(tmp_path, raw)
    (manifest.parent / "pagina.tif").write_bytes(b"tif")

    def fail_walk(*_args, **_kwargs):
        raise AssertionError("un manifiesto limpio no necesita recorrer cada string")

    monkeypatch.setattr(doctor, "_walk_strings", fail_walk)
    check = doctor._check_compiled_portability(str(tmp_path))
    assert check["status"] == "ok"
    assert check["problems"] == []


@pytest.mark.parametrize("raw", [
    r'{"template":{"file_path":"C:\\secret\\master.tif"},"pages":[]}',
    r'{"template":{"file_path":"\u0043\u003a\u005csecret\u005cmaster.tif"},"pages":[]}',
    r'{"template":{"file_path":"C:\/secret\/master.tif"},"pages":[]}',
])
def test_manifest_drive_paths_are_detected_in_all_json_forms(tmp_path, raw):
    _write_manifest(tmp_path, raw)
    check = doctor._check_compiled_portability(str(tmp_path))
    assert check["status"] == "error"
    assert any("ruta local en 'template.file_path'" in problem for problem in check["problems"])


def test_launch_prewarms_edge_and_photoshop_without_blocking(monkeypatch, tmp_path):
    prewarmed = threading.Event()
    edge_prewarmed = threading.Event()
    calls = []

    class FakeEvent:
        def __iadd__(self, _handler):
            return self

    window = SimpleNamespace(events=SimpleNamespace(closing=FakeEvent(), loaded=FakeEvent()))

    class FakeBridge:
        def __init__(self, **kwargs):
            self.workspace_dir = kwargs["workspace_dir"]
            self._allow_close = False
            self._session_dirty = False

        def _attach_window(self, _window):
            pass

    fake_webview = SimpleNamespace(
        __file__="fake_webview.py",
        create_window=lambda *_args, **_kwargs: window,
        start=lambda **_kwargs: None,
    )
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr("autocarta.webview_bridge.AutoCartaBridge", FakeBridge)
    monkeypatch.setattr("autocarta.branding.load_branding", lambda _ws: {"app_name": "AutoCarta"})

    def fake_import(name):
        calls.append(name)
        edge_prewarmed.set()
        return SimpleNamespace()

    def fake_detect(_workspace):
        calls.append("photoshop")
        prewarmed.set()
        return []

    monkeypatch.setattr(webview_app.importlib, "import_module", fake_import)
    monkeypatch.setattr(safety, "detect_photoshop_installations", fake_detect)
    assert webview_app.launch_webview_app(workspace_dir=str(tmp_path)) == 0
    assert prewarmed.wait(timeout=2)
    assert edge_prewarmed.wait(timeout=2)
    assert set(calls) == {"webview.platforms.edgechromium", "photoshop"}


def test_photoshop_detection_cache_reuses_and_invalidates_on_env(monkeypatch, tmp_path):
    scans = []
    safety.clear_photoshop_detection_cache()
    monkeypatch.setattr(safety, "_configured_photoshop_exe", lambda _workspace: "")
    monkeypatch.delenv("AUTOCARTA_PHOTOSHOP_EXE", raising=False)
    monkeypatch.setattr(safety, "_portable_search_roots", lambda _workspace: [])
    monkeypatch.setattr(safety, "_portable_photoshop_exes", lambda roots: scans.append(roots) or [])
    monkeypatch.setitem(sys.modules, "autocarta.engines.photoshop_bridge", SimpleNamespace(
        PS_EXE="", _discover_photoshop_exe=lambda _workspace: "",
    ))

    first = safety.detect_photoshop_installations(str(tmp_path))
    second = safety.detect_photoshop_installations(str(tmp_path))
    assert first == second
    assert first is not second
    assert scans == [[]]

    photoshop = tmp_path / "Photoshop.exe"
    photoshop.write_bytes(b"fake")
    monkeypatch.setenv("AUTOCARTA_PHOTOSHOP_EXE", str(photoshop))
    third = safety.detect_photoshop_installations(str(tmp_path))
    assert len(scans) == 2
    assert any(item["source"] == "env" and item["exists"] for item in third)

    safety.clear_photoshop_detection_cache()
    safety.detect_photoshop_installations(str(tmp_path))
    assert len(scans) == 3
