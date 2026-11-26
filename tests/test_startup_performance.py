"""Regresiones de las rutas rapidas de arranque sin perder verificaciones."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from autocarta import desktop_main, doctor, safety, webview_app, webview_bridge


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


def test_launch_prewarms_edge_bootstrap_and_photoshop_without_blocking(monkeypatch, tmp_path):
    prewarmed = threading.Event()
    edge_prewarmed = threading.Event()
    bootstrap_prewarmed = threading.Event()
    calls = []
    start_calls = []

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
        start=lambda **kwargs: start_calls.append(kwargs),
    )
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr("autocarta.webview_bridge.AutoCartaBridge", FakeBridge)
    monkeypatch.setattr("autocarta.branding.load_branding", lambda _ws: {"app_name": "AutoCarta"})

    def fake_import(name):
        calls.append(name)
        if name == "webview.platforms.edgechromium":
            edge_prewarmed.set()
        if name == "autocarta.licensing":
            bootstrap_prewarmed.set()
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
    assert bootstrap_prewarmed.wait(timeout=2)
    assert set(calls) == {
        "clr", "autocarta.doctor", "autocarta.exporter.icc_profiles",
        "autocarta.licensing", "webview.platforms.edgechromium", "photoshop",
    }
    assert start_calls == [{"gui": "edgechromium", "debug": False}]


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


def test_bridge_import_keeps_rendering_stack_lazy():
    root = Path(__file__).resolve().parents[1]
    script = (
        "import json,sys,time; "
        "t=time.perf_counter(); import autocarta.webview_bridge as bridge; "
        "print(json.dumps({'ms':(time.perf_counter()-t)*1000,"
        "'heavy':[name for name in ('PIL','cv2','numpy','autocarta.preview_engine',"
        "'autocarta.exporter.standalone_exporter','autocarta.portion_edit',"
        "'autocarta.doctor') if name in sys.modules]}))"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root)
    completed = subprocess.run(
        [sys.executable, "-c", script], cwd=root, env=env,
        capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["heavy"] == []
    assert result["ms"] < 250.0


def test_manifest_cache_reuses_parse_and_invalidates_on_mtime(monkeypatch, tmp_path):
    manifest = _write_manifest(tmp_path, json.dumps({
        "template": {"name": "Carta"}, "pages": [],
    }))
    real_loads = doctor.json.loads
    parses = []

    def counted_loads(raw):
        parses.append(raw)
        return real_loads(raw)

    monkeypatch.setattr(doctor.json, "loads", counted_loads)
    first = doctor._compiled_manifest_data(str(tmp_path))
    second = doctor._compiled_manifest_data(str(tmp_path))
    assert len(parses) == 1
    assert first[0]["data"] is second[0]["data"]

    manifest.write_text(json.dumps({
        "template": {"name": "Carta nueva"}, "pages": [],
    }), encoding="utf-8")
    st = manifest.stat()
    os.utime(manifest, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    third = doctor._compiled_manifest_data(str(tmp_path))
    assert len(parses) == 2
    assert third[0]["data"]["template"]["name"] == "Carta nueva"


def test_project_thumbnail_disk_cache_avoids_second_decode(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    package = ws / "compiled" / "carta"
    package.mkdir(parents=True)
    background = package / "pag1.png"
    Image.new("RGB", (800, 1200), (20, 40, 60)).save(background)
    manifest = package / "manifest.json"
    manifest.write_text(json.dumps({
        "template": {"id": 1},
        "pages": [{"name": "Pag 1", "background_path": background.name}],
    }), encoding="utf-8")
    local = tmp_path / "local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    bridge = webview_bridge.AutoCartaBridge(
        workspace_dir=str(ws), db_path=str(ws / "data" / "autocarta.sqlite"),
        compiled_root=str(ws / "compiled"),
    )
    entry = {"path": str(manifest), "manifest": json.loads(manifest.read_text(encoding="utf-8"))}

    first = bridge._render_project_thumb(entry)
    assert first.startswith("data:image/jpeg;base64,")
    cache_dir = local / "AutoCarta" / "thumb_cache"
    cached_files = list(cache_dir.glob("*.jpg"))
    assert len(cached_files) == 1
    assert cached_files[0].stat().st_size < 200_000
    assert os.path.commonpath((str(ws), str(cache_dir))) != str(ws)

    real_open = Image.open

    def fail_open(*_args, **_kwargs):
        raise AssertionError("la segunda miniatura debe venir del cache JPEG")

    monkeypatch.setattr(Image, "open", fail_open)
    bridge._thumb_cache.clear()
    assert bridge._render_project_thumb(entry) == first
    monkeypatch.setattr(Image, "open", real_open)

    Image.new("RGB", (800, 1200), (90, 80, 70)).save(background)
    st = background.stat()
    os.utime(background, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert bridge._render_project_thumb(entry) != first
    assert len(list(cache_dir.glob("*.jpg"))) == 2


@pytest.mark.skipif(sys.platform != "win32", reason="ADS Zone.Identifier solo existe en Windows NTFS")
def test_motw_fingerprint_detects_new_dll_and_critical_ads(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime"
    nested = runtime / "Lib" / "site-packages" / "pythonnet" / "runtime"
    nested.mkdir(parents=True)
    (runtime / "python312.dll").write_bytes(b"MZ")
    (runtime / "pythonw.exe").write_bytes(b"MZ")
    critical = nested / "Python.Runtime.dll"
    critical.write_bytes(b"MZ")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    real_scandir = os.scandir
    scans = []

    def counted_scandir(path):
        scans.append(os.fspath(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counted_scandir)
    assert desktop_main.unblock_runtime_dlls([str(runtime)]) == 0
    first_scan_count = len(scans)
    assert first_scan_count > 0
    assert desktop_main.unblock_runtime_dlls([str(runtime)]) == 0
    assert len(scans) == first_scan_count

    added = nested / "nueva.dll"
    added.write_bytes(b"MZ")
    added_ads = str(added) + ":Zone.Identifier"
    Path(added_ads).write_text("[ZoneTransfer]\r\nZoneId=3\r\n", encoding="utf-8")
    st = nested.stat()
    os.utime(nested, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert desktop_main.unblock_runtime_dlls([str(runtime)]) == 1
    assert not os.path.exists(added_ads)
    assert len(scans) > first_scan_count

    critical_ads = str(runtime / "python312.dll") + ":Zone.Identifier"
    Path(critical_ads).write_text("[ZoneTransfer]\r\nZoneId=3\r\n", encoding="utf-8")
    before_critical_scan = len(scans)
    assert desktop_main.unblock_runtime_dlls([str(runtime)]) == 1
    assert not os.path.exists(critical_ads)
    assert len(scans) > before_critical_scan
