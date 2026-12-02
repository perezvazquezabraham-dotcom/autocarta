"""UX de exportacion (un archivo, sin carpeta timestamp) y apertura .autocarta."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys

import numpy as np
from PIL import Image

from autocarta import project_archive
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.webview_bridge import AutoCartaBridge, _sanitize_filename

WIDTH, HEIGHT = 80, 100


def _cmyk_tif(path, color):
    icc, _ = IP.load_icc_bytes("fogra39")
    arr = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    arr[:, :] = color
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF",
                                      dpi=(300, 300), icc_profile=icc)
    return str(path)


def _setup(tmp_path, pages=1):
    root = tmp_path / "ws"
    compiled = root / "compiled"
    compiled.mkdir(parents=True)
    db = root / "data" / "autocarta.sqlite"
    db.parent.mkdir(parents=True)
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("ZAC", "Zacatlan")
        variant_id = repo.ensure_variant(brand_id, "Puebla", "Puebla")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,"
            "metadata_json,created_at) VALUES(?,?,?,?,?,datetime('now'))",
            (brand_id, variant_id, "comidas", "Comidas", "{}"))
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()

    mdir = compiled / str(tid)
    mdir.mkdir()
    page_list = []
    for num in range(1, pages + 1):
        name = "Pag %d" % num
        bg = _cmyk_tif(mdir / ("Pag%d.tif" % num), (10 * num, 200, 40, 0))
        page_list.append({
            "name": name, "slug": "pag%d" % num,
            "background": os.path.basename(bg),
            "background_info": {"dpi": 300, "width": WIDTH, "height": HEIGHT},
            "price_layers": [],
        })
    manifest = {
        "manifest_version": 1, "source": None,
        "template": {"id": tid, "variant_id": variant_id},
        "dpi": 300, "width": WIDTH, "height": HEIGHT,
        "slug": "comidas", "pages": page_list,
    }
    (mdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    bridge = AutoCartaBridge(workspace_dir=str(root), db_path=str(db),
                             compiled_root=str(compiled),
                             exports_root=str(root / "exports"))
    return bridge, tid, "Puebla", root


def _fmt(**extra):
    data = {"jpg": True, "pdf_cmyk": False, "highlight_changes": False}
    data.update(extra)
    return data


def _reports(folder):
    return [n for n in os.listdir(folder) if n.lower().endswith("_export_report.json")]


def test_sanitize_filename_strips_windows_invalid_chars():
    assert _sanitize_filename('Comidas<Pag1>:.jpg') == "Comidas_Pag1__.jpg"
    assert _sanitize_filename("   ") == "carta"


def test_single_file_saves_exact_name_without_timestamp_folder(tmp_path):
    bridge, tid, category, root = _setup(tmp_path)
    dest = tmp_path / "Usuario" / "Escritorio"
    dest.mkdir(parents=True)
    target = str(dest / "Comidas_Pag1.jpg")

    res = bridge.export_formats([tid], category, formats=_fmt(), output_file=target)

    assert res["ok"] is True, res
    assert res["out_dir"] == str(dest)
    assert os.path.isfile(dest / "Comidas_Pag1.jpg")
    assert [n for n in os.listdir(dest) if n.endswith(".json")] == []
    assert not any(n.startswith("202") for n in os.listdir(dest))
    assert os.path.dirname(res["files"][0]["path"]) == str(dest)


def test_output_dir_plus_custom_filename_has_no_extra_folder(tmp_path):
    bridge, tid, category, root = _setup(tmp_path)
    dest = tmp_path / "Elegida"
    dest.mkdir()

    res = bridge.export_formats(
        [tid], category,
        formats=_fmt(custom_filename="Zacatlan_Pag_1", flat_output=True),
        output_dir=str(dest))

    assert res["ok"] is True, res
    assert res["out_dir"] == str(dest)
    assert os.path.isfile(dest / "Zacatlan_Pag_1.jpg")
    assert _reports(dest) == []


def test_multiple_files_use_custom_base_prefix(tmp_path):
    bridge, tid, category, root = _setup(tmp_path, pages=2)
    dest = tmp_path / "Varias"
    dest.mkdir()

    res = bridge.export_formats(
        [tid], category,
        formats=_fmt(custom_filename="Zacatlan", flat_output=True),
        output_dir=str(dest))

    assert res["ok"] is True, res
    names = sorted(n for n in os.listdir(dest) if n.endswith(".jpg"))
    assert names == ["Zacatlan_Pag_01.jpg", "Zacatlan_Pag_02.jpg"], names
    assert [n for n in os.listdir(dest) if os.path.isdir(dest / n)] == []
    assert all(os.path.isfile(dest / name) for name in names)


def test_default_export_keeps_timestamp_folder_inside_exports_root(tmp_path):
    bridge, tid, category, root = _setup(tmp_path)

    res = bridge.export_formats([tid], category, formats=_fmt())

    assert res["ok"] is True, res
    assert os.path.dirname(res["out_dir"]) == bridge.exports_root
    assert os.path.isdir(res["out_dir"])
    assert os.path.isfile(res["files"][0]["path"])


def test_export_to_master_folder_is_still_blocked(tmp_path):
    bridge, tid, category, root = _setup(tmp_path)
    master_dir = tmp_path / "Maestros"
    master_dir.mkdir()
    master = _cmyk_tif(master_dir / "original.tif", (0, 0, 0, 0))
    conn = sqlite3.connect(bridge.db_path)
    try:
        conn.execute("UPDATE templates SET file_path=? WHERE id=?", (master, tid))
        conn.commit()
    finally:
        conn.close()

    with open(master, "rb") as fh:
        before_sha = hashlib.sha256(fh.read()).hexdigest()

    res = bridge.export_formats([tid], category, formats=_fmt(),
                                output_dir=str(master_dir))

    assert res["ok"] is False, res
    assert res.get("blocked") is True, res
    assert res["files"] == []
    assert "maestro" in res["error"].lower(), res["error"]
    assert "bloquead" in res["error"].lower(), res["error"]
    assert os.path.isfile(master)
    assert os.path.getsize(master) > 0
    with open(master, "rb") as fh:
        assert hashlib.sha256(fh.read()).hexdigest() == before_sha
    assert sorted(os.listdir(master_dir)) == ["original.tif"]
    assert _reports(master_dir) == []


def test_initial_archive_is_consumed_once(tmp_path):
    bridge, tid, category, root = _setup(tmp_path)
    archive = tmp_path / "Zacatlan.autocarta"
    exported = project_archive.export_project_archive(
        bridge.db_path, bridge.compiled_root, "ZAC", str(archive))
    assert exported["ok"] is True, exported

    target_root = tmp_path / "otro_ws"
    target_root.mkdir()
    target = AutoCartaBridge(
        workspace_dir=str(target_root),
        db_path=str(target_root / "data" / "autocarta.sqlite"),
        compiled_root=str(target_root / "compiled"),
        initial_archive=str(archive))

    first = target.consume_initial_archive()
    second = target.consume_initial_archive()

    assert first["ok"] is True, first
    assert first["brand_code"] == "ZAC"
    assert second == {"ok": True, "archive": None, "brand_code": None}


def test_register_association_writes_hkcu_without_admin(tmp_path, monkeypatch):
    from autocarta import desktop_main

    launcher = tmp_path / "AutoCarta.cmd"
    launcher.write_text("@echo off\r\n", encoding="utf-8")

    class _Key:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakeWinreg:
        HKEY_CURRENT_USER = object()
        REG_SZ = 1
        written = {}

        @classmethod
        def CreateKey(cls, root, path):
            return _Key(path)

        @classmethod
        def SetValueEx(cls, key, name, reserved, kind, value):
            cls.written[(key.path, name)] = value

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winreg", _FakeWinreg)

    assert desktop_main.register_autocarta_association(str(tmp_path)) is True
    command = _FakeWinreg.written[
        (r"Software\Classes\AutoCarta.Project\shell\open\command", "")]
    assert str(launcher) in command
    assert command.endswith('"%1"')
    assert _FakeWinreg.written[(r"Software\Classes\.autocarta", "")] == \
        "AutoCarta.Project"


def test_register_association_is_silent_without_launcher(tmp_path):
    from autocarta import desktop_main

    assert desktop_main.register_autocarta_association(str(tmp_path)) is False


def test_portable_launcher_passes_arguments(tmp_path):
    from autocarta.scripts import build_portable_psf

    build_portable_psf.write_launchers(tmp_path)
    text = (tmp_path / "AutoCarta.cmd").read_text(encoding="utf-8")
    assert "-m autocarta.desktop_main" in text
    assert "--workspace" in text
    assert "%*" in text
