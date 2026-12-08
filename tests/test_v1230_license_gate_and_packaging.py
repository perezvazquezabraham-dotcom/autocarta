"""Puerta de licencia en endpoints criticos, marca Demo y empaquetado limpio.

Cubre:
  * Sin licencia (``app/.license_required``): los endpoints que mutan,
    importan o exportan devuelven ``license_required=True``; bootstrap,
    estado de licencia y doctor siguen funcionando.
  * ``_apply_demo_watermark`` modifica CMYK (4 canales) y RGB (3 canales).
  * ``export_formats`` con ``demo_mode=True`` (solo JPG/PDF) exporta con
    marca; el editable TIFF siempre exige licencia completa.
  * ``copy_app`` excluye ``scripts/`` y escribe ``REQUIRE_LICENSE``.
  * ``CYTHON_CORE_MODULES`` existe y ``--compile-pyd`` falla con mensaje
    claro en espanol cuando falta Cython.
"""
from __future__ import annotations

import importlib.util
import json
import marshal
import os
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from autocarta import cli_export
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE
from autocarta.exporter.standalone_exporter import _apply_demo_watermark
from autocarta.scripts import build_portable_psf as bpsf
from autocarta.scripts import update_local_app
from autocarta.webview_bridge import AutoCartaBridge

WIDTH, HEIGHT = 120, 160
DEMO_WARNING = ("Modo Demo: exportación generada con marca de agua. "
                "Activa tu licencia para exportar sin marca.")


def _seed_unlicensed(tmp_path, monkeypatch):
    """Workspace con centinela de licencia, marca TEST y variante General."""
    monkeypatch.delenv("AUTOCARTA_REQUIRE_LICENSE", raising=False)
    ws = tmp_path / "ws"
    (ws / "app").mkdir(parents=True)
    (ws / "app" / ".license_required").write_text("1\n", encoding="utf-8")
    db = ws / "data" / "autocarta.sqlite"
    compiled = ws / "compiled"
    compiled.mkdir(parents=True)
    db.parent.mkdir(parents=True, exist_ok=True)
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("TEST", "Test")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        repo.conn.commit()
    finally:
        repo.close()
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db),
                             compiled_root=str(compiled),
                             exports_root=str(ws / "exports"))
    return bridge, brand_id, variant_id, ws, compiled


def _cmyk_tif(path, color=(10, 200, 200, 0)):
    icc, _ = IP.load_icc_bytes("fogra39")
    arr = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    arr[:, :] = color
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF",
                                      dpi=(300, 300), icc_profile=icc)
    return str(path)


def _insert_template_with_manifest(bridge, brand_id, variant_id, compiled):
    repo = CatalogRepository(bridge.db_path)
    try:
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name,"
            " metadata_json, created_at) VALUES (?,?,?,?,?,datetime('now'))",
            (brand_id, variant_id, "comidas", "Carta Demo", "{}"))
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()
    mdir = compiled / str(tid)
    mdir.mkdir(parents=True)
    bg = _cmyk_tif(mdir / "Pag1.tif")
    manifest = {
        "manifest_version": 1, "source": None,
        "template": {"id": tid, "variant_id": variant_id},
        "dpi": 300, "width": WIDTH, "height": HEIGHT,
        "slug": "carta_demo",
        "pages": [{
            "name": "Pag 1", "slug": "pag1",
            "background": os.path.basename(bg),
            "background_info": {"dpi": 300, "width": WIDTH, "height": HEIGHT},
            "price_layers": [],
        }],
    }
    (mdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tid


# --------------------------------------------------------------------------- #
# Puerta de licencia                                                          #
# --------------------------------------------------------------------------- #
def test_unlicensed_workspace_blocks_critical_endpoints(tmp_path, monkeypatch):
    bridge, *_rest = _seed_unlicensed(tmp_path, monkeypatch)

    blocked_calls = [
        lambda: bridge.export_project_file("TEST"),
        lambda: bridge.import_project_file("nope.autocarta"),
        lambda: bridge.export_excel_from_catalog("TEST"),
        lambda: bridge.backup_workspace_zip(),
        lambda: bridge.save_named_snapshot("x"),
        lambda: bridge.restore_named_snapshot("x"),
        lambda: bridge.delete_named_snapshot("x"),
        lambda: bridge.delete_brand("TEST"),
        lambda: bridge.delete_template(1),
        lambda: bridge.delete_product(1),
        lambda: bridge.delete_price_option(1, "$100"),
        lambda: bridge.delete_category("TEST", "General"),
        lambda: bridge.cleanup_caches(),
    ]
    for call in blocked_calls:
        res = call()
        assert res["ok"] is False, res
        assert res.get("license_required") is True, res

    # Sandbox Demo: el trabajo local sigue libre sin licencia (podrá fallar
    # por datos inexistentes, pero nunca por ``license_required``).
    for call in (
        lambda: bridge.run_card_audit(),
        lambda: bridge.edit_cell(1, 1, "100"),
    ):
        res = call()
        assert res.get("license_required") is not True, res

    # Lectura, estado de licencia y diagnostico siguen abiertos sin clave.
    boot = bridge.get_bootstrap()
    assert boot["ok"] is True, boot
    assert boot["license"]["required"] is True
    assert boot["license"]["active"] is False

    status = bridge.get_license_status()
    assert status["required"] is True
    assert status["active"] is False

    doctor_res = bridge.run_doctor()
    assert doctor_res["ok"] is True, doctor_res
    assert doctor_res.get("license_required") is not True


# --------------------------------------------------------------------------- #
# Marca de agua Demo                                                          #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("arr", [
    np.zeros((120, 160, 4), dtype=np.uint8),          # CMYK papel blanco (0)
    np.full((120, 160, 4), 255, dtype=np.uint8),      # CMYK tinta plena
    np.zeros((120, 160, 3), dtype=np.uint8),          # RGB negro
    np.full((90, 90, 3), 200, dtype=np.uint8),        # RGB claro
])
def test_demo_watermark_modifies_cmyk_and_rgb(arr):
    original = arr.copy()
    out = _apply_demo_watermark(arr)
    assert out.shape == arr.shape
    assert out.dtype == np.uint8
    assert np.any(out != arr), "la marca Demo debe verse en la pagina"
    assert np.array_equal(arr, original), "no debe mutar el arreglo de entrada"


def test_demo_export_allowed_but_editable_blocked(tmp_path, monkeypatch):
    bridge, brand_id, variant_id, _ws, compiled = _seed_unlicensed(
        tmp_path, monkeypatch)
    tid = _insert_template_with_manifest(bridge, brand_id, variant_id, compiled)
    out_dir = tmp_path / "salida"

    # Editable (TIFF/Photoshop) SIEMPRE exige licencia completa, aun en Demo.
    blocked = bridge.export_formats(
        [tid], "General",
        formats={"jpg": True, "demo_mode": True, "tif_editable": True})
    assert blocked["ok"] is False, blocked
    assert blocked.get("license_required") is True

    # Sin pedir Demo tampoco exporta.
    plain_blocked = bridge.export_formats([tid], "General",
                                          formats={"jpg": True})
    assert plain_blocked["ok"] is False
    assert plain_blocked.get("license_required") is True

    # JPG/PDF en modo Demo: exporta con marca y avisa.
    res = bridge.export_formats([tid], "General",
                                formats={"jpg": True, "demo_mode": True},
                                output_dir=str(out_dir))
    assert res["ok"] is True, res
    assert res.get("demo_mode") is True
    assert DEMO_WARNING in (res.get("warnings") or [])
    jpgs = [f for f in res["files"] if f["type"] == "review_jpg"]
    assert jpgs and all(os.path.isfile(f["path"]) and os.path.getsize(f["path"]) > 0
                        for f in jpgs)


def _direct_opts(demo_watermark):
    return SE.ExportOptions(
        export_review_jpg=True, highlight_changes=False,
        export_print_pdf=False, export_flat_tiff=True,
        demo_watermark=demo_watermark, ascii_arrow=True)


def _file_by_type(rep, kind):
    paths = [f["path"] for f in rep.files if f.get("type") == kind]
    assert paths, rep.files
    return paths[0]


def _load_array(path, mode=None):
    with Image.open(path) as im:
        return np.array(im.convert(mode) if mode else im)


def test_flat_tiff_gets_demo_watermark(tmp_path, monkeypatch):
    bridge, brand_id, variant_id, ws, compiled = _seed_unlicensed(
        tmp_path, monkeypatch)
    # Workspace de desarrollo (sin centinela): limpio vs Demo.
    (ws / "app" / ".license_required").unlink()
    tid = _insert_template_with_manifest(bridge, brand_id, variant_id, compiled)
    manifest = compiled / str(tid) / "manifest.json"

    clean = SE.export_from_manifest(
        str(manifest), bridge.db_path, str(tmp_path / "clean"),
        _direct_opts(demo_watermark=False))
    demo = SE.export_from_manifest(
        str(manifest), bridge.db_path, str(tmp_path / "demo"),
        _direct_opts(demo_watermark=True))

    clean_arr = _load_array(_file_by_type(clean, "flat_tiff"))
    demo_arr = _load_array(_file_by_type(demo, "flat_tiff"))
    assert clean_arr.shape == demo_arr.shape
    assert not np.array_equal(clean_arr, demo_arr), (
        "el TIFF plano Demo debe llevar marca de agua")


def test_engine_enforces_watermark_without_license(tmp_path, monkeypatch):
    bridge, brand_id, variant_id, ws, compiled = _seed_unlicensed(
        tmp_path, monkeypatch)
    tid = _insert_template_with_manifest(bridge, brand_id, variant_id, compiled)
    manifest = compiled / str(tid) / "manifest.json"
    sentinel = ws / "app" / ".license_required"

    # Base limpia de desarrollo: sin centinela no hay exigencia de licencia.
    sentinel.unlink()
    clean = SE.export_from_manifest(
        str(manifest), bridge.db_path, str(tmp_path / "clean"),
        _direct_opts(demo_watermark=False))

    # Sin licencia: ni pidiendo limpio el motor puede sacar salida limpia.
    sentinel.write_text("1\n", encoding="utf-8")
    opts = _direct_opts(demo_watermark=False)
    assert SE._enforce_license_on_options(
        bridge.db_path, opts).demo_watermark is True
    enforced = SE.export_from_manifest(
        str(manifest), bridge.db_path, str(tmp_path / "enforced"), opts)

    clean_tif = _load_array(_file_by_type(clean, "flat_tiff"))
    forced_tif = _load_array(_file_by_type(enforced, "flat_tiff"))
    assert not np.array_equal(clean_tif, forced_tif)

    clean_jpg = _load_array(_file_by_type(clean, "review_jpg"), "RGB")
    forced_jpg = _load_array(_file_by_type(enforced, "review_jpg"), "RGB")
    assert clean_jpg.shape == forced_jpg.shape
    assert not np.array_equal(clean_jpg, forced_jpg)


def test_cli_blocks_unlicensed_workspace(tmp_path, monkeypatch, capsys):
    bridge, _brand_id, _variant_id, _ws, _compiled = _seed_unlicensed(
        tmp_path, monkeypatch)
    db = bridge.db_path
    cases = [
        ["export-fast", "--manifest", str(tmp_path / "manifest.json"),
         "--db", db, "--out-dir", str(tmp_path / "out_fast")],
        ["export-photoshop", "--db", db, "--template-id", "1",
         "--out-dir", str(tmp_path / "out_ps")],
        ["compile", "--db", db, "--template-id", "1",
         "--out-dir", str(tmp_path / "out_compile")],
    ]
    for argv in cases:
        capsys.readouterr()
        code = cli_export.main(argv)
        data = json.loads(capsys.readouterr().out)
        assert code == 2, (argv, data)
        assert data["ok"] is False, data
        assert data["license_required"] is True, data


def test_demo_export_skips_changes_xlsx(tmp_path, monkeypatch):
    bridge, brand_id, variant_id, _ws, compiled = _seed_unlicensed(
        tmp_path, monkeypatch)
    tid = _insert_template_with_manifest(bridge, brand_id, variant_id, compiled)
    out_dir = tmp_path / "salida_xlsx"

    res = bridge.export_formats(
        [tid], "General",
        formats={"jpg": True, "demo_mode": True, "include_changes_xlsx": True},
        output_dir=str(out_dir))
    assert res["ok"] is True, res
    assert not any(os.path.basename(str(f.get("path") or ""))
                   == "Resumen_Cambios.xlsx" for f in res.get("files") or [])
    root = Path(res.get("out_dir") or out_dir)
    assert not list(root.rglob("Resumen_Cambios.xlsx"))


# --------------------------------------------------------------------------- #
# Empaquetado limpio + bandera en codigo                                      #
# --------------------------------------------------------------------------- #
def test_copy_app_excludes_scripts_and_writes_license_flag(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    package = repo / "autocarta"
    scripts = package / "scripts"
    exporter = package / "exporter"
    scripts.mkdir(parents=True)
    exporter.mkdir(parents=True)
    (scripts / "build_portable_psf.py").write_text("raise SystemExit(1)\n",
                                                  encoding="utf-8")
    (scripts / "check_determinism.py").write_text("raise SystemExit(1)\n",
                                                  encoding="utf-8")
    (package / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (exporter / "standalone_exporter.py").write_text("VALUE = 2\n",
                                                     encoding="utf-8")
    monkeypatch.setattr(bpsf, "REPO", str(repo))

    target = tmp_path / "package"
    bpsf.copy_app(str(target), require_license=True, bytecode_only=False)

    copied = target / "app" / "autocarta"
    assert (copied / "module.py").is_file()
    assert not (copied / "scripts").exists(), (
        "scripts/ de desarrollo nunca debe viajar en el paquete del cliente")
    assert (target / "app" / ".license_required").is_file()
    flags = (copied / "_build_flags.py").read_text(encoding="utf-8")
    assert flags == "REQUIRE_LICENSE = True\n"

    target_dev = tmp_path / "package_dev"
    bpsf.copy_app(str(target_dev), require_license=False, bytecode_only=False)
    assert not (target_dev / "app" / ".license_required").exists()
    flags_dev = (target_dev / "app" / "autocarta" / "_build_flags.py").read_text(
        encoding="utf-8")
    assert flags_dev == "REQUIRE_LICENSE = False\n"


def test_update_local_app_excludes_scripts_and_forces_dev_flag(tmp_path):
    repo = tmp_path / "repo"
    package = repo / "autocarta"
    scripts = package / "scripts"
    package.mkdir(parents=True)
    scripts.mkdir(parents=True)
    (repo / "VERSION").write_text("9.9.9\n", encoding="utf-8")
    (package / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (scripts / "update_local_app.py").write_text("raise SystemExit(1)\n",
                                                 encoding="utf-8")

    target = tmp_path / "target"
    (target / "app" / "autocarta").mkdir(parents=True)
    (target / "runtime").mkdir(parents=True)

    result = update_local_app.update_local_app(
        str(target), repo_root=str(repo), python_exe=sys.executable)
    assert result["ok"] is True

    new_package = target / "app" / "autocarta"
    assert not (new_package / "scripts").exists()
    flags_pyc = new_package / "_build_flags.pyc"
    assert flags_pyc.is_file(), "la copia local debe llevar la bandera compilada"
    code = marshal.loads(flags_pyc.read_bytes()[16:])
    assert False in code.co_consts, "copia local: REQUIRE_LICENSE = False"


# --------------------------------------------------------------------------- #
# Cython opcional (.pyd)                                                      #
# --------------------------------------------------------------------------- #
def test_cython_core_modules_listed_and_present_in_repo():
    assert bpsf.CYTHON_CORE_MODULES
    repo_pkg = Path(bpsf.REPO) / "autocarta"
    for rel in bpsf.CYTHON_CORE_MODULES:
        assert (repo_pkg / rel).is_file(), rel
    for expected in ("licensing.py", "webview_bridge.py",
                     os.path.join("exporter", "standalone_exporter.py")):
        assert expected in bpsf.CYTHON_CORE_MODULES


def test_compile_pyd_fails_cleanly_when_cython_absent(tmp_path, monkeypatch):
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name, *args, **kwargs):
        if name == "Cython":
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    with pytest.raises(RuntimeError) as excinfo:
        bpsf._compile_core_pyd(str(tmp_path), py_exe=sys.executable)
    msg = str(excinfo.value)
    assert "Cython" in msg
    assert "pip install" in msg
    assert "Microsoft C++ Build Tools" in msg


def test_compile_pyd_cli_flag_exists(capsys):
    with pytest.raises(SystemExit) as excinfo:
        bpsf.main(["--help"])
    assert excinfo.value.code == 0
    assert "--compile-pyd" in capsys.readouterr().out
