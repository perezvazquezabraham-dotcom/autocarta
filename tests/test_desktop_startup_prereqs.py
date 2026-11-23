"""Pruebas de prerrequisitos de arranque en Windows (.NET >= 4.7.2, WebView2 y MOTW)."""
from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from types import SimpleNamespace

import pytest

from autocarta import desktop_main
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
