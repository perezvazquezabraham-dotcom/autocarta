"""OPT-03/OPT-05: arranque en paralelo real, HKCU sin escrituras redundantes,
enumeracion Win32 sin subprocesos, descubrimiento Illustrator acotado y
doctor con quick_check + cache TTL invalidable."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from autocarta import desktop_main, doctor
from autocarta.db.repository import CatalogRepository
from autocarta.engines import illustrator_bridge as IB
from autocarta.engines import ps_dialogs

ROOT = Path(__file__).resolve().parents[1]
WIN = sys.platform == "win32"


# ---------------------------------------------------------------- webview_app

def test_webview_waits_edge_after_creating_bridge():
    src = (ROOT / "autocarta" / "webview_app" / "__init__.py").read_text(
        encoding="utf-8")
    assert src.count("edge_ready.wait(timeout=10)") == 1
    thread_start = src.index('name="autocarta-startup-edge"')
    bridge = src.index("bridge = AutoCartaBridge(")
    branding = src.index("branding.load_branding(bridge.workspace_dir)")
    wait = src.index("edge_ready.wait(timeout=10)")
    create_window = src.index("webview.create_window(")
    # El prewarm de Edge corre en su hilo mientras se importan branding/Bridge
    # y se construye el puente; la espera va justo antes de crear la ventana.
    assert thread_start < wait
    assert bridge < wait < create_window
    assert branding < wait


# ------------------------------------------------------------------ registro

class _FakeKey:
    def __init__(self, subkey):
        self.subkey = subkey

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeWinreg:
    HKEY_CURRENT_USER = 0x80000001
    KEY_READ = 0x20019
    REG_SZ = 1

    def __init__(self, values):
        self.values = dict(values)
        self.writes = []

    def OpenKey(self, hive, subkey, reserved=0, access=0):
        assert hive == self.HKEY_CURRENT_USER
        assert access == self.KEY_READ
        if subkey not in self.values:
            raise FileNotFoundError(subkey)
        return _FakeKey(subkey)

    def QueryValueEx(self, key, name):
        assert name == ""
        return self.values[key.subkey], self.REG_SZ

    def CreateKey(self, hive, subkey):
        self.writes.append(("CreateKey", subkey))
        return _FakeKey(subkey)

    def SetValueEx(self, key, name, reserved, kind, value):
        self.writes.append(("SetValueEx", key.subkey, value))
        self.values[key.subkey] = value


def _desired_values(launcher: str):
    return {
        r"Software\Classes\.autocarta": "AutoCarta.Project",
        r"Software\Classes\AutoCarta.Project": "Proyecto AutoCarta",
        r"Software\Classes\AutoCarta.Project\shell\open\command":
            '"%s" "%%1"' % launcher,
    }


@pytest.mark.skipif(not WIN, reason="registro Windows")
def test_register_association_zero_writes_when_already_matching(tmp_path, monkeypatch):
    (tmp_path / "AutoCarta.cmd").write_text("@echo off", encoding="utf-8")
    launcher = str(tmp_path / "AutoCarta.cmd")
    fake = _FakeWinreg(_desired_values(launcher))
    monkeypatch.setitem(sys.modules, "winreg", fake)
    assert desktop_main.register_autocarta_association(str(tmp_path)) is True
    assert fake.writes == []


@pytest.mark.skipif(not WIN, reason="registro Windows")
def test_register_association_writes_when_values_differ(tmp_path, monkeypatch):
    (tmp_path / "AutoCarta.cmd").write_text("@echo off", encoding="utf-8")
    launcher = str(tmp_path / "AutoCarta.cmd")
    values = _desired_values(launcher)
    values[r"Software\Classes\AutoCarta.Project\shell\open\command"] = r'C:\viejo.cmd "%1"'
    fake = _FakeWinreg(values)
    monkeypatch.setitem(sys.modules, "winreg", fake)
    assert desktop_main.register_autocarta_association(str(tmp_path)) is True
    assert any(w[0] == "SetValueEx" for w in fake.writes)
    assert fake.values[
        r"Software\Classes\AutoCarta.Project\shell\open\command"] == '"%s" "%%1"' % launcher


# ------------------------------------------------------- procesos Win32 (0 PS)

@pytest.mark.skipif(not WIN, reason="Toolhelp32 solo Windows")
def test_find_pids_by_exe_finds_self_without_subprocess(monkeypatch):
    def boom(*_a, **_kw):
        raise AssertionError("find_pids_by_exe no debe lanzar subprocesos")

    monkeypatch.setattr(subprocess, "run", boom)
    exe = os.path.basename(sys.executable)
    pids = ps_dialogs.find_pids_by_exe(exe)
    assert os.getpid() in pids
    assert all(isinstance(p, int) for p in pids)
    # Sin Photoshop/Illustrator abiertos deben salir listas vacias o de enteros.
    assert all(isinstance(p, int) for p in ps_dialogs.ps_pids())
    ai_pids = IB.illustrator_pids()
    assert isinstance(ai_pids, list)
    assert all(isinstance(p, int) for p in ai_pids)


def test_ps_and_illustrator_pids_delegate_to_find_pids_by_exe(monkeypatch):
    seen = []
    monkeypatch.setattr(ps_dialogs, "find_pids_by_exe",
                        lambda name: seen.append(name) or [4242])
    assert ps_dialogs.ps_pids() == [4242]
    assert IB.illustrator_pids() == [4242]
    assert seen == ["photoshop.exe", "illustrator.exe"]


def test_find_illustrator_exe_has_no_recursive_glob():
    src = Path(IB.__file__).read_text(encoding="utf-8")
    start = src.index("def find_illustrator_exe")
    end = src.index("def illustrator_pids")
    segment = src[start:end]
    assert "recursive" not in segment
    assert "**" not in segment
    assert "GetDriveTypeW" in segment
    assert "Support Files" in segment


@pytest.mark.skipif(not WIN, reason="descubrimiento Windows")
def test_find_illustrator_exe_fixed_depth_patterns(tmp_path, monkeypatch):
    pf = tmp_path / "Program Files"
    monkeypatch.setenv("ProgramFiles", str(pf))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "no86"))
    monkeypatch.setenv("ProgramW6432", str(tmp_path / "no6432"))
    monkeypatch.delenv("AUTOCARTA_ILLUSTRATOR_EXE", raising=False)
    exe = (pf / "Adobe" / "Adobe Illustrator 2099" / "Support Files"
           / "Contents" / "Windows" / "Illustrator.exe")
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    IB.find_illustrator_exe.cache_clear()
    try:
        found = IB.find_illustrator_exe()
    finally:
        IB.find_illustrator_exe.cache_clear()
    assert found is not None
    assert os.path.normcase(found) == os.path.normcase(str(exe))


# --------------------------------------------------------------------- doctor

def test_doctor_uses_quick_check():
    src = Path(doctor.__file__).read_text(encoding="utf-8")
    assert "PRAGMA quick_check" in src
    assert "PRAGMA integrity_check" not in src


def _doctor_ws(tmp_path):
    ws = tmp_path / "ws"
    (ws / "data").mkdir(parents=True)
    db = ws / "data" / "autocarta.sqlite"
    repo = CatalogRepository(str(db))
    repo.close()
    masters = tmp_path / "masters"
    masters.mkdir()
    (ws / "config.json").write_text(
        json.dumps({"masters_root": str(masters)}), encoding="utf-8")
    return ws, db


def test_doctor_cache_hit_and_invalidation(tmp_path, monkeypatch):
    doctor.clear_doctor_cache()
    try:
        ws, db = _doctor_ws(tmp_path)
        calls = []
        orig = doctor._check_os

        def counting_os():
            calls.append(1)
            return orig()

        monkeypatch.setattr(doctor, "_check_os", counting_os)
        r1 = doctor.run_doctor(str(ws), db_path=str(db), fast=True)
        assert len(calls) == 1
        r2 = doctor.run_doctor(str(ws), db_path=str(db), fast=True)
        assert len(calls) == 1, "la segunda llamada dentro del TTL debe usar cache"
        assert r2["generated_at"] == r1["generated_at"]
        # force=True recalcula aun sin cambios.
        doctor.run_doctor(str(ws), db_path=str(db), fast=True, force=True)
        assert len(calls) == 2
        # Cambio de config.json (tamano distinto) invalida al instante.
        (ws / "config.json").write_text(
            json.dumps({"masters_root": str(tmp_path / "masters2")}),
            encoding="utf-8")
        doctor.run_doctor(str(ws), db_path=str(db), fast=True)
        assert len(calls) == 3
        # Escritura en la BD (tamano distinto) invalida al instante.
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE IF NOT EXISTS _probe(x)")
        conn.commit()
        conn.close()
        doctor.run_doctor(str(ws), db_path=str(db), fast=True)
        assert len(calls) == 4
    finally:
        doctor.clear_doctor_cache()


def test_doctor_cache_invalidates_when_db_and_config_appear(tmp_path):
    doctor.clear_doctor_cache()
    try:
        ws = tmp_path / "emptyws"
        ws.mkdir()
        r1 = doctor.run_doctor(str(ws), fast=True)
        by1 = {c["name"]: c for c in r1["checks"]}
        assert by1["sqlite_db"]["status"] == "warning"
        (ws / "data").mkdir()
        repo = CatalogRepository(str(ws / "data" / "autocarta.sqlite"))
        repo.close()
        (ws / "config.json").write_text("{}", encoding="utf-8")
        r2 = doctor.run_doctor(str(ws), fast=True)
        by2 = {c["name"]: c for c in r2["checks"]}
        assert by2["sqlite_db"]["status"] == "ok"
    finally:
        doctor.clear_doctor_cache()
