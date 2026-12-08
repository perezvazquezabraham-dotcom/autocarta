"""Regresiones del paquete 1 de v1.19.1 (BUG-03, BUG-08, BUG-09, BUG-10)."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from autocarta import excel_sync, workspace
from autocarta.db.schema import init_db
from autocarta.scripts import build_patch_update as bpu
from autocarta.scripts import build_portable_psf as bpsf

NOW = "2026-12-07T00:00:00+00:00"
VERSION = "1.19.1"


# --------------------------------------------------------------------------- #
# BUG-03: rebind descubre .psb y .ai                                          #
# --------------------------------------------------------------------------- #
def test_rebind_masters_folder_finds_psb_and_ai(tmp_path):
    masters = tmp_path / "Maestros"
    (masters / "sub").mkdir(parents=True)
    for rel in ("carta.tif", "carta.psd", "sub/plastificado.psb",
                "sub/vector.ai"):
        (masters / rel).write_bytes(b"x")

    db = tmp_path / "ws" / "data" / "autocarta.sqlite"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db))
    init_db(conn)
    for name, filename in (("Carta", "carta.tif"),
                           ("Plastificado", "plastificado.psb"),
                           ("Vector", "vector.ai")):
        conn.execute(
            "INSERT INTO templates (name, file_path, file_name, created_at)"
            " VALUES (?, '', ?, ?)", (name, filename, NOW))
    conn.commit()
    conn.close()

    result = workspace.rebind_masters_folder(
        str(db), str(masters), workspace_dir=str(tmp_path / "ws"))

    assert result["scanned_files"] == 4
    assert result["ok"] is True
    by_name = {t["name"]: t for t in result["templates"]}
    assert by_name["Carta"]["rel_path"] == "carta.tif"
    assert by_name["Plastificado"]["rel_path"] == "sub/plastificado.psb"
    assert by_name["Vector"]["rel_path"] == "sub/vector.ai"


# --------------------------------------------------------------------------- #
# BUG-08: el actualizador hace swap atomico, nunca borra app\ primero        #
# --------------------------------------------------------------------------- #
def _write_patch_dir(root: Path) -> Path:
    patch = root / "parche"
    (patch / "app" / "autocarta").mkdir(parents=True)
    (patch / "app" / "autocarta" / "__init__.pyc").write_bytes(b"NEW-APP")
    (patch / "app" / "webview_boot.py").write_text("boot", encoding="utf-8")
    (patch / "VERSION.txt").write_text(
        "AutoCarta_v1.19.1_2026-12-07", encoding="utf-8")
    bpu._write_update_cmd(str(patch), VERSION)
    return patch


def _fake_install(root: Path) -> Path:
    (root / "runtime").mkdir(parents=True)
    (root / "runtime" / "python.exe").write_bytes(b"runtime")
    (root / "AutoCarta.cmd").write_bytes(b"@echo off\r\n")
    (root / "app" / "autocarta" / "assets" / "icc").mkdir(parents=True)
    (root / "app" / "autocarta" / "__init__.pyc").write_bytes(b"OLD-APP")
    (root / "app" / "autocarta" / "assets" / "icc" / "Coated.icc").write_bytes(
        b"OLD-ICC")
    (root / "data").mkdir()
    (root / "data" / "autocarta.sqlite").write_bytes(
        b"SQLite format 3\x00datos-del-cliente")
    return root


def _run_update(install: Path, patch: Path):
    cmd_path = patch / "Actualizar_AutoCarta.cmd"
    command = 'cmd.exe /c ""%s" "%s" /Y"' % (cmd_path, install)
    proc = subprocess.run(command, capture_output=True, text=True, timeout=180)
    return proc, (proc.stdout or "") + (proc.stderr or "")


def test_update_cmd_uses_app_new_atomic_swap(tmp_path):
    patch = _write_patch_dir(tmp_path)
    text = (patch / "Actualizar_AutoCarta.cmd").read_text(encoding="utf-8")
    assert 'rd /s /q "%TARGET%\\app"' not in text
    assert 'ren "%TARGET%\\app" app_old' in text
    assert 'ren "%TARGET%\\app_new" app' in text
    assert 'if exist "%TARGET%\\app" goto fail_locked' in text


@pytest.mark.skipif(os.name != "nt", reason="el actualizador es cmd.exe")
def test_update_cmd_updates_and_preserves_icc(tmp_path):
    patch = _write_patch_dir(tmp_path)
    install = _fake_install(tmp_path / "Mi AutoCarta")
    data_before = (install / "data" / "autocarta.sqlite").read_bytes()

    proc, output = _run_update(install, patch)

    assert proc.returncode == 0, output
    assert "Listo: AutoCarta actualizada a v1.19.1." in output
    assert (install / "app" / "autocarta" / "__init__.pyc").read_bytes() == b"NEW-APP"
    assert (install / "app" / "webview_boot.py").is_file()
    assert not (install / "app_new").exists()
    assert not (install / "app_old").exists()
    backup = install / "backups" / "app_prev"
    assert (backup / "autocarta" / "__init__.pyc").read_bytes() == b"OLD-APP"
    assert (install / "app" / "autocarta" / "assets" / "icc" /
            "Coated.icc").read_bytes() == b"OLD-ICC"
    assert (install / "data" / "autocarta.sqlite").read_bytes() == data_before
    assert (install / "VERSION.txt").read_text(
        encoding="utf-8-sig").strip() == "AutoCarta_v1.19.1_2026-12-07"


@pytest.mark.skipif(os.name != "nt", reason="el actualizador es cmd.exe")
def test_update_cmd_leaves_app_intact_when_swap_is_locked(tmp_path):
    patch = _write_patch_dir(tmp_path)
    install = _fake_install(tmp_path / "Mi AutoCarta")
    # app_old con un archivo abierto sin FILE_SHARE_DELETE: rd falla y el
    # ren de app -> app_old tampoco puede completarse.
    stale = install / "app_old" / "bloqueado"
    stale.mkdir(parents=True)
    locked = stale / "lock.bin"
    locked.write_bytes(b"x")

    handle = open(locked, "rb")
    try:
        proc, output = _run_update(install, patch)
    finally:
        handle.close()

    assert proc.returncode != 0, output
    assert "no pude reemplazar app" in output.lower()
    assert (install / "app" / "autocarta" / "__init__.pyc").read_bytes() == b"OLD-APP"
    assert not (install / "app_new").exists()
    assert not (install / "VERSION.txt").exists()


# --------------------------------------------------------------------------- #
# BUG-09: precio vacio no se inventa desde SKU / calorias                    #
# --------------------------------------------------------------------------- #
def test_generic_explicit_price_column_skips_blank_rows(tmp_path):
    path = tmp_path / "generic.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["Nombre", "Precio", "Calorias"])
    ws.append(["Sopa de tortilla", 85, 320])
    ws.append(["Flan napolitano", None, 250])
    ws.append(["Agua", "", 30])
    ws.append(["Tarta", 60, 700])
    wb.save(path)
    wb.close()

    loaded = load_workbook(path)
    fmt, products = excel_sync._parse_sheet_rows(
        excel_sync._read_rows(loaded.active))
    loaded.close()

    assert fmt == "generic"
    assert [p["display_name"] for p in products] == [
        "Sopa de tortilla", "Tarta"]
    assert [float(p["price"]) for p in products] == [85.0, 60.0]


def test_generic_headerless_without_price_column_still_scans_cells(tmp_path):
    path = tmp_path / "sin_encabezado.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["Sopa de tortilla", "$85"])
    ws.append(["Flan napolitano", "$60"])
    wb.save(path)
    wb.close()

    loaded = load_workbook(path)
    fmt, products = excel_sync._parse_sheet_rows(
        excel_sync._read_rows(loaded.active))
    loaded.close()

    assert fmt == "generic"
    assert [p["display_name"] for p in products] == [
        "Sopa de tortilla", "Flan napolitano"]
    assert [float(p["price"]) for p in products] == [85.0, 60.0]


# --------------------------------------------------------------------------- #
# BUG-10: scrub de rutas conserva el JSON completo                           #
# --------------------------------------------------------------------------- #
def test_scrub_sqlite_local_paths_preserves_json(tmp_path):
    db = tmp_path / "portable.sqlite"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE change_batches (id INTEGER PRIMARY KEY, metadata_json TEXT,"
        " before_state TEXT, after_state TEXT, solo_unc TEXT, note TEXT)")
    metadata = {
        "file": "C:\\Clientes\\MVC\\Precios 2027.xlsx",
        "rows": 12,
        "note": "sin cambios",
        "nested": {"tpl": "\\\\servidor\\cartas\\maestro_mvc.psd"},
    }
    before = {"source": "/Users/ana/Diseno/carta.psd", "price": 99}
    after = ["C:/tmp/out.png", "literal", 3]
    plain = ("ver C:\\tmp\\reporte.txt y \\\\servidor\\cartas\\foto.psd"
             " y /home/ana/x.txt")
    conn.execute(
        "INSERT INTO change_batches (id, metadata_json, before_state,"
        " after_state, solo_unc, note) VALUES (1, ?, ?, ?, ?, ?)",
        (json.dumps(metadata), json.dumps(before), json.dumps(after),
         json.dumps({"tpl": "\\\\servidor\\cartas\\x.psd"}), plain))
    conn.commit()
    conn.close()

    scrubbed = bpsf._scrub_sqlite_local_paths(db)
    assert scrubbed == 5

    conn = sqlite3.connect(str(db))
    try:
        meta_raw, before_raw, after_raw, unc_raw, note_raw = conn.execute(
            "SELECT metadata_json, before_state, after_state, solo_unc, note"
            " FROM change_batches WHERE id=1").fetchone()
    finally:
        conn.close()

    for raw in (meta_raw, before_raw, after_raw, unc_raw, note_raw):
        assert bpsf._LOCAL_PATH_RE.search(raw) is None, raw
    meta = json.loads(meta_raw)
    assert json.loads(before_raw) == {"source": "carta.psd", "price": 99}
    assert json.loads(after_raw) == ["out.png", "literal", 3]
    assert json.loads(unc_raw) == {"tpl": "x.psd"}
    assert meta["file"] == "Precios 2027.xlsx"
    assert meta["rows"] == 12
    assert meta["note"] == "sin cambios"
    assert meta["nested"]["tpl"] == "maestro_mvc.psd"
    assert "reporte.txt" in note_raw
    assert "foto.psd" in note_raw
    assert "x.txt" in note_raw
    assert "servidor" not in note_raw
