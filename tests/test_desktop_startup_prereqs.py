"""Pruebas de prerrequisitos de arranque en Windows (.NET >= 4.7.2, WebView2 y MOTW)."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest

from autocarta import desktop_main, safety
from autocarta.scripts import build_portable_psf as bpsf


def _patch_env(monkeypatch, tmp_path, *, dotnet_ok, dotnet_rel, webview2_ver,
               launch_fn=None):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    fatal_msgs = []
    launched = []

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(desktop_main, "_fatal", lambda msg: fatal_msgs.append(msg))
    monkeypatch.setattr(desktop_main, "register_autocarta_association", lambda _w: False)
    monkeypatch.setattr(desktop_main, "seed_dev_workspace", lambda *a, **k: None)
    monkeypatch.setattr(desktop_main, "ensure_db", lambda p: p)
    monkeypatch.setattr(desktop_main, "unblock_runtime_dlls", lambda *_a, **_k: 0)
    monkeypatch.setattr(desktop_main, "_load_webview_boot_module", lambda _w=None: None)
    monkeypatch.setattr(desktop_main, "check_dotnet_framework", lambda: (dotnet_ok, dotnet_rel))
    monkeypatch.setattr(desktop_main, "check_webview2_runtime", lambda _w=None: webview2_ver)

    def _default_launch(**kwargs):
        launched.append(kwargs)
        return 0

    fake_mod = SimpleNamespace(launch_webview_app=launch_fn or _default_launch)
    monkeypatch.setitem(sys.modules, "autocarta.webview_app", fake_mod)
    return ws, fatal_msgs, launched


def test_workspace_lock_acquire_release_and_context_manager(tmp_path):
    ws = str(tmp_path / "ws")
    lock = safety.WorkspaceInstanceLock(ws)
    assert lock.acquire() is lock
    assert lock.lock_path == os.path.join(ws, "data", ".autocarta.lock")
    lock.release()
    lock.release()
    with lock:
        pass
    with safety.acquire_workspace_lock(ws) as acquired:
        assert acquired.lock_path == lock.lock_path


def test_workspace_lock_blocks_other_process_and_survives_kill(tmp_path):
    ws = tmp_path / "ws"
    other_ws = tmp_path / "other-ws"
    ready = tmp_path / "holder-ready"
    script = (
        "import os, sys, time\n"
        "from autocarta.safety import acquire_workspace_lock\n"
        "lock = acquire_workspace_lock(sys.argv[1])\n"
        "with open(sys.argv[2] + '.tmp', 'w', encoding='ascii') as fh:\n"
        "    fh.write(str(os.getpid()))\n"
        "os.replace(sys.argv[2] + '.tmp', sys.argv[2])\n"
        "time.sleep(60)\n"
    )
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(ws), str(ready)],
        cwd=root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.is_file():
            if child.poll() is not None:
                pytest.fail(f"El proceso portador del lock terminó: {child.stderr.read()}")
            if time.monotonic() >= deadline:
                pytest.fail("El proceso portador del lock no estuvo listo a tiempo")
            time.sleep(0.01)
        assert int(ready.read_text(encoding="ascii")) == child.pid

        lock_path = os.path.join(str(ws), "data", ".autocarta.lock")
        with pytest.raises(safety.WorkspaceAlreadyOpenError) as caught:
            safety.acquire_workspace_lock(str(ws))
        assert caught.value.lock_path == lock_path
        assert caught.value.holder_pid == child.pid

        with safety.acquire_workspace_lock(str(other_ws)) as other_lock:
            assert other_lock.lock_path == os.path.join(
                str(other_ws), "data", ".autocarta.lock"
            )
            with pytest.raises(safety.WorkspaceAlreadyOpenError):
                safety.acquire_workspace_lock(str(ws))

        child.kill()
        child.wait(timeout=5)
        with safety.acquire_workspace_lock(str(ws)):
            pass
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        child.stderr.close()


def test_main_rejects_second_instance_before_db_or_webview(monkeypatch, tmp_path):
    ws, fatal_msgs, launched = _patch_env(
        monkeypatch, tmp_path, dotnet_ok=True, dotnet_rel=528040, webview2_ver="157.0.0.1"
    )
    ensure_calls = []
    prereq_calls = []
    lock_path = os.path.join(str(ws), "data", ".autocarta.lock")

    def already_open(_workspace):
        raise safety.WorkspaceAlreadyOpenError(lock_path, 4321)

    monkeypatch.setattr(desktop_main, "acquire_workspace_lock", already_open)
    monkeypatch.setattr(desktop_main, "ensure_db", lambda path: ensure_calls.append(path))
    monkeypatch.setattr(
        desktop_main, "check_windows_prereqs",
        lambda workspace: prereq_calls.append(workspace) or (True, None),
    )

    rc = desktop_main.main(["--workspace", str(ws)])

    assert rc == 2
    assert not launched
    assert ensure_calls == []
    assert prereq_calls == []
    assert fatal_msgs == [
        "AutoCarta ya está abierta en esta carpeta.\n\n"
        "Cierra la otra ventana antes de abrir una nueva para evitar perder cambios."
    ]
    log = (ws / "logs" / "autocarta.log").read_text(encoding="utf-8")
    assert "AutoCarta ya está abierta en esta carpeta" in log
    assert "pid=4321" in log


@pytest.mark.parametrize("scenario", ["ok", "launch_error", "missing_prereqs"])
def test_main_releases_workspace_lock_on_every_exit(monkeypatch, tmp_path, scenario):
    released = []
    launch_calls = []

    class FakeLock:
        def release(self):
            released.append(True)

    def launch(**kwargs):
        launch_calls.append(kwargs)
        if scenario == "launch_error":
            raise RuntimeError("fallo de lanzamiento")
        return 0

    ws, _fatal_msgs, _launched = _patch_env(
        monkeypatch, tmp_path,
        dotnet_ok=scenario != "missing_prereqs",
        dotnet_rel=528040,
        webview2_ver="157.0.0.1",
        launch_fn=launch,
    )
    monkeypatch.setattr(desktop_main, "acquire_workspace_lock", lambda _workspace: FakeLock())

    rc = desktop_main.main(["--workspace", str(ws)])

    assert rc == (0 if scenario == "ok" else 2)
    assert len(launch_calls) == (0 if scenario == "missing_prereqs" else 1)
    assert released == [True]


def test_missing_dotnet_shows_spanish_message_with_link(monkeypatch, tmp_path):
    ws, fatal_msgs, launched = _patch_env(
        monkeypatch, tmp_path, dotnet_ok=False, dotnet_rel=None, webview2_ver="157.0.0.1"
    )
    rc = desktop_main.main(["--workspace", str(ws)])
    assert rc == 2
    assert not launched
    assert len(fatal_msgs) == 1
    assert ".NET Framework" in fatal_msgs[0]
    assert desktop_main.DOTNET_DOWNLOAD_URL in fatal_msgs[0]
    assert desktop_main.WEBVIEW2_DOWNLOAD_URL not in fatal_msgs[0]


def test_outdated_dotnet_below_472_is_rejected(monkeypatch, tmp_path):
    ws, fatal_msgs, launched = _patch_env(
        monkeypatch, tmp_path, dotnet_ok=False, dotnet_rel=394802, webview2_ver="157.0.0.1"
    )
    rc = desktop_main.main(["--workspace", str(ws)])
    assert rc == 2
    assert not launched
    assert desktop_main.DOTNET_DOWNLOAD_URL in fatal_msgs[0]


def test_missing_webview2_shows_spanish_message_with_link(monkeypatch, tmp_path):
    ws, fatal_msgs, launched = _patch_env(
        monkeypatch, tmp_path, dotnet_ok=True, dotnet_rel=528040, webview2_ver=None
    )
    rc = desktop_main.main(["--workspace", str(ws)])
    assert rc == 2
    assert not launched
    assert len(fatal_msgs) == 1
    assert "WebView2" in fatal_msgs[0]
    assert desktop_main.WEBVIEW2_DOWNLOAD_URL in fatal_msgs[0]
    assert desktop_main.DOTNET_DOWNLOAD_URL not in fatal_msgs[0]


def test_missing_both_dotnet_and_webview2_lists_both(monkeypatch, tmp_path):
    ws, fatal_msgs, launched = _patch_env(
        monkeypatch, tmp_path, dotnet_ok=False, dotnet_rel=None, webview2_ver=None
    )
    rc = desktop_main.main(["--workspace", str(ws)])
    assert rc == 2
    assert not launched
    assert desktop_main.DOTNET_DOWNLOAD_URL in fatal_msgs[0]
    assert desktop_main.WEBVIEW2_DOWNLOAD_URL in fatal_msgs[0]


def test_prereqs_reuses_webview_boot_collect(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    (ws / "app").mkdir(parents=True)
    (ws / "app" / "webview_boot.py").write_text(
        "def collect(check_backend=True):\n"
        "    return {'dotnet_ok': False, 'webview2_runtime': 'no detectado', 'ok': False}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "platform", "win32")
    ok, msg = desktop_main.check_windows_prereqs(str(ws))
    assert ok is False
    assert msg is not None
    assert desktop_main.DOTNET_DOWNLOAD_URL in msg
    assert desktop_main.WEBVIEW2_DOWNLOAD_URL in msg


def test_both_prereqs_ok_launches_app(monkeypatch, tmp_path):
    ws, fatal_msgs, launched = _patch_env(
        monkeypatch, tmp_path, dotnet_ok=True, dotnet_rel=528040, webview2_ver="157.0.0.1"
    )
    rc = desktop_main.main(["--workspace", str(ws)])
    assert rc == 0
    assert not fatal_msgs
    assert len(launched) == 1


def test_python_runtime_loader_error_shows_friendly_spanish_guidance(monkeypatch, tmp_path):
    def _boom(**_kwargs):
        raise RuntimeError(
            r"Failed to resolve Python.Runtime.Loader.Initialize from "
            r"C:\Users\zente\Downloads\Autocarta\runtime\Lib\site-packages\pythonnet\runtime\Python.Runtime.dll"
        )

    ws, fatal_msgs, _launched = _patch_env(
        monkeypatch, tmp_path, dotnet_ok=True, dotnet_rel=528040, webview2_ver="157.0.0.1",
        launch_fn=_boom,
    )
    rc = desktop_main.main(["--workspace", str(ws)])
    assert rc == 2
    assert len(fatal_msgs) == 1
    msg = fatal_msgs[0]
    assert "Desbloquear" in msg
    assert desktop_main.DOTNET_DOWNLOAD_URL in msg
    assert "Traceback" not in msg


@pytest.mark.skipif(sys.platform != "win32", reason="ADS Zone.Identifier solo existe en Windows NTFS")
def test_unblock_runtime_dlls_removes_zone_identifier_ads(tmp_path):
    rt = tmp_path / "runtime"
    sub = rt / "Lib" / "site-packages" / "pythonnet" / "runtime"
    sub.mkdir(parents=True)
    dll = sub / "Python.Runtime.dll"
    dll.write_bytes(b"MZfake")
    ads = str(dll) + ":Zone.Identifier"
    with open(ads, "w", encoding="utf-8") as fh:
        fh.write("[ZoneTransfer]\r\nZoneId=3\r\n")
    assert os.path.exists(ads)

    count = desktop_main.unblock_runtime_dlls([str(rt)])
    assert count >= 1
    assert not os.path.exists(ads)
    assert dll.read_bytes() == b"MZfake"
    # Segunda pasada es idempotente y no falla
    assert desktop_main.unblock_runtime_dlls([str(rt)]) == 0


def test_build_portable_psf_writes_clr_config_and_valid_webview_boot(tmp_path):
    rt = tmp_path / "runtime"
    rt.mkdir()
    bpsf.write_runtime_clr_config(str(rt))
    for name in ("pythonw.exe.config", "python.exe.config"):
        cfg = rt / name
        assert cfg.is_file()
        tree = ET.fromstring(cfg.read_text(encoding="utf-8"))
        node = tree.find("./runtime/loadFromRemoteSources")
        assert node is not None
        assert node.attrib.get("enabled") == "true"

    compile(bpsf.WEBVIEW_BOOT_PY, "webview_boot.py", "exec")
    assert "dotnet_release" in bpsf.WEBVIEW_BOOT_PY
    assert "dotnet_ok" in bpsf.WEBVIEW_BOOT_PY
    assert "461808" in bpsf.WEBVIEW_BOOT_PY

    # Ejecuta el código real generado de webview_boot.py (collect con check_backend=False)
    ns = {"__file__": str(tmp_path / "app" / "webview_boot.py")}
    exec(bpsf.WEBVIEW_BOOT_PY, ns)
    info = ns["collect"](check_backend=False)
    assert "dotnet_ok" in info and "dotnet_release" in info and "webview2_runtime" in info
    if sys.platform == "win32":
        ok_dn, rel = desktop_main.check_dotnet_framework()
        assert isinstance(ok_dn, bool)
        assert rel is None or isinstance(rel, int)


@pytest.mark.skipif(sys.platform != "win32", reason="winreg solo en Windows")
def test_check_dotnet_and_webview2_read_exact_registry_keys(monkeypatch):
    import winreg

    seen_keys = []

    class _FakeKey:
        def __init__(self, path):
            self.path = path
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def _fake_open(root, subkey):
        seen_keys.append((root, subkey))
        return _FakeKey(subkey)

    def _fake_query(key, name):
        if name == "Release":
            return (461808, 4)
        if name == "pv":
            return ("130.0.1.0", 1)
        raise OSError("missing")

    monkeypatch.setattr(winreg, "OpenKey", _fake_open)
    monkeypatch.setattr(winreg, "QueryValueEx", _fake_query)
    monkeypatch.setattr(desktop_main, "_load_webview_boot_module", lambda _w=None: None)

    ok_dn, rel = desktop_main.check_dotnet_framework()
    assert ok_dn is True and rel == 461808
    assert any(r"NET Framework Setup\NDP\v4\Full" in k for _, k in seen_keys)

    pv = desktop_main.check_webview2_runtime()
    assert pv == "130.0.1.0"
    assert any(desktop_main.WEBVIEW2_KEY in k for _, k in seen_keys)


def test_build_portable_psf_pins_all_deps_and_blocks_bloat(tmp_path):
    assert all("==" in spec for spec in bpsf.PACKAGES), bpsf.PACKAGES
    assert any(spec == "pymupdf==1.27.2.3" for spec in bpsf.PACKAGES), bpsf.PACKAGES

    rt = tmp_path / "runtime"
    sp = rt / "Lib" / "site-packages"
    sp.mkdir(parents=True)
    bpsf.verify_no_bloat_packages(str(rt))

    (sp / "onnxruntime").mkdir()
    with pytest.raises(RuntimeError, match="onnxruntime"):
        bpsf.verify_no_bloat_packages(str(rt))


def test_main_creates_log_from_startup(monkeypatch, tmp_path):
    ws, fatal_msgs, launched = _patch_env(
        monkeypatch, tmp_path, dotnet_ok=True, dotnet_rel=528040, webview2_ver="157.0.0.1"
    )
    rc = desktop_main.main(["--workspace", str(ws)])
    assert rc == 0
    assert not fatal_msgs
    assert len(launched) == 1
    log = ws / "logs" / "autocarta.log"
    assert log.is_file()
    text = log.read_text(encoding="utf-8")
    assert "Arranque AutoCarta" in text
    assert str(ws) in text


def test_main_logs_fatal_error_before_showing_dialog(monkeypatch, tmp_path):
    def _boom(**_kwargs):
        raise RuntimeError("boom de prueba")

    ws, fatal_msgs, _launched = _patch_env(
        monkeypatch, tmp_path, dotnet_ok=True, dotnet_rel=528040, webview2_ver="157.0.0.1",
        launch_fn=_boom,
    )
    rc = desktop_main.main(["--workspace", str(ws)])
    assert rc == 2
    assert len(fatal_msgs) == 1
    text = (ws / "logs" / "autocarta.log").read_text(encoding="utf-8")
    assert "Fallo fatal iniciando AutoCarta" in text
    assert "boom de prueba" in text


def test_write_launchers_creates_only_main_cmd(tmp_path):
    bpsf.write_launchers(str(tmp_path))
    assert sorted(fn.name for fn in tmp_path.glob("*.cmd")) == ["AutoCarta.cmd"]
    assert not (tmp_path / "AutoCarta_Diagnostico.cmd").exists()
    assert not (tmp_path / "AutoCarta_Canario.cmd").exists()
    leeme = (tmp_path / "LEEME_OFICINA.txt").read_text(encoding="utf-8")
    assert "AutoCarta_Diagnostico.cmd" not in leeme
    assert "AutoCarta_Canario.cmd" not in leeme
    assert "UNICO archivo .cmd" in leeme


def test_clean_db_and_clean_dist_artifacts(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    db = data / "autocarta.sqlite"
    bpsf.build_clean_db(str(db))

    for name in ("autocarta.sqlite-wal", "autocarta.sqlite-shm",
                 "autocarta.sqlite.v0_20260101_000000_000000.bak.sqlite", "license.json"):
        (data / name).touch()
    (logs / "autocarta.log").write_text("smoke", encoding="utf-8")

    bpsf.clean_dist_artifacts(str(tmp_path))
    assert sorted(os.listdir(data)) == ["autocarta.sqlite"]
    assert list(logs.iterdir()) == []
    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 2
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        conn.close()

    (data / "basura.txt").write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Basura"):
        bpsf.clean_dist_artifacts(str(tmp_path))
