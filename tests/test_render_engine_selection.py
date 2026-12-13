"""Seleccion de motor de render: Photoshop (instalado/portatil) o nativo 0% Photoshop."""
from __future__ import annotations

import json
import os

import numpy as np
from PIL import Image

from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge


def _make_bridge(tmp_path):
    ws = tmp_path / "ws"
    db = str(ws / "data" / "autocarta.sqlite")
    comp = ws / "compiled" / "carta_test"
    comp.mkdir(parents=True)
    os.makedirs(os.path.dirname(db), exist_ok=True)
    master = ws / "master.tif"
    Image.fromarray(np.full((60, 80, 4), 10, dtype=np.uint8), mode="CMYK").save(
        master, format="TIFF")
    repo = CatalogRepository(db)
    try:
        brand_id = repo.ensure_brand("TEST", "Test")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path,"
            " metadata_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (brand_id, variant_id, "comidas", "Carta Test", str(master), "{}",
             "2026-11-22T00:00:00Z"),
        )
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()
    bridge = AutoCartaBridge(
        workspace_dir=str(ws), db_path=db, compiled_root=str(ws / "compiled"),
        exports_root=str(ws / "exports"))
    return bridge, tid, ws


def _fake_portable_exe(ws):
    folder = ws / "PhotoshopPortable"
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / "Photoshop.exe"
    exe.write_bytes(b"MZ")
    return exe


def _no_photoshop(monkeypatch):
    monkeypatch.setattr("autocarta.safety.detect_photoshop_installations",
                        lambda *a, **k: [])
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [])


def _patch_compilers(monkeypatch, calls):
    def _manifest(engine):
        return {
            "generated_by": "autocarta.exporter.template_compiler",
            "dpi": 300.0,
            "pages": [{"name": "Pag 1", "slug": "pag_1",
                       "background": "pag_1.tif", "price_layers": []}],
            "_engine": engine,
        }

    def _write(manifest, out_dir):
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, "manifest.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh)
        return path

    def _with_ps(master_path, blueprint, out_dir, **kwargs):
        calls.append("photoshop")
        return {"manifest": _manifest("photoshop"),
                "manifest_path": _write(_manifest("photoshop"), out_dir)}

    def _native(master_path, blueprint, out_dir, **kwargs):
        calls.append("native")
        return {"manifest": _manifest("native"),
                "manifest_path": _write(_manifest("native"), out_dir)}

    monkeypatch.setattr("autocarta.exporter.template_compiler.compile_template_with_photoshop",
                        _with_ps)
    monkeypatch.setattr("autocarta.exporter.template_compiler.compile_template_native",
                        _native)
    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.load_blueprint_readonly",
                        lambda db_path, tid: {"template": {}})


def test_default_engine_is_auto_and_native_without_photoshop(tmp_path, monkeypatch):
    bridge, _tid, _ws = _make_bridge(tmp_path)
    _no_photoshop(monkeypatch)

    st = bridge._resolve_render_engine()
    assert st["render_engine"] == "auto"
    assert st["effective_engine"] == "native"
    assert st["photoshop_available"] is False

    status = bridge.get_render_engine_status()
    assert status["ok"] is True
    assert status["effective_engine"] == "native"


def test_portable_photoshop_exe_selects_photoshop_and_compiles(tmp_path, monkeypatch):
    bridge, tid, ws = _make_bridge(tmp_path)
    exe = _fake_portable_exe(ws)
    calls = []
    _patch_compilers(monkeypatch, calls)
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [])

    assert bridge.set_photoshop_exe(str(exe))["ok"] is True
    st = bridge._resolve_render_engine()
    assert st["effective_engine"] == "photoshop"
    assert st["photoshop_available"] is True
    assert st["photoshop_exe"].lower().endswith("photoshop.exe")

    res = bridge.compile_template_backgrounds(tid, "auto")
    assert res["ok"] is True, res
    assert res["engine"] == "photoshop"
    assert calls == ["photoshop"]


def test_set_render_engine_native_persists_and_forces_native(tmp_path, monkeypatch):
    bridge, tid, ws = _make_bridge(tmp_path)
    exe = _fake_portable_exe(ws)
    calls = []
    _patch_compilers(monkeypatch, calls)
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [])
    bridge.set_photoshop_exe(str(exe))

    res = bridge.set_render_engine("native")
    assert res["ok"] is True, res
    assert res["render_engine"] == "native"
    assert res["effective_engine"] == "native"
    assert res["photoshop_available"] is True

    with open(os.path.join(str(ws), "config.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    assert cfg["render_engine"] == "native"

    out = bridge.compile_template_backgrounds(tid, "auto")
    assert out["ok"] is True, out
    assert out["engine"] == "native"
    assert calls == ["native"]


def test_set_render_engine_photoshop_without_install_rejects_compile(tmp_path, monkeypatch):
    bridge, tid, _ws = _make_bridge(tmp_path)
    _no_photoshop(monkeypatch)

    res = bridge.set_render_engine("photoshop")
    assert res["ok"] is True, res
    assert res["render_engine"] == "photoshop"

    out = bridge.compile_template_backgrounds(tid, "auto")
    assert out["ok"] is False
    assert "Photoshop no está instalado" in out["error"]
    assert "Ajustes" in out["error"]


def test_get_bootstrap_exposes_render_engine(tmp_path, monkeypatch):
    bridge, _tid, _ws = _make_bridge(tmp_path)
    _no_photoshop(monkeypatch)
    monkeypatch.setattr(
        "autocarta.doctor.run_doctor",
        lambda *a, **k: {"ok": True, "errors": [], "warnings": [], "counts": {}})

    boot = bridge.get_bootstrap()
    assert boot["ok"] is True, boot
    assert boot["render_engine"]["render_engine"] == "auto"
    assert boot["render_engine"]["effective_engine"] == "native"


def _write_valid_ps_file(path, kind):
    """Archivo mínimo válido de Photoshop para que el QA real (P3) lo audite.

    JPG RGB legible, PDF CMYK a 300 DPI efectivos y TIFF CMYK a 300 DPI:
    el validador comprueba canales/DPI/páginas de verdad, sin relajarlo.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if kind == "jpg":
        Image.new("RGB", (32, 32), (180, 40, 40)).save(path, format="JPEG")
    elif kind == "pdf":
        Image.fromarray(np.full((64, 64, 4), 30, dtype=np.uint8), "CMYK").save(
            path, format="PDF", resolution=300.0)
    else:
        Image.fromarray(np.full((64, 64, 4), 30, dtype=np.uint8), "CMYK").save(
            path, format="TIFF", dpi=(300, 300))


def _run_doctor_ok(monkeypatch):
    monkeypatch.setattr(
        "autocarta.doctor.run_doctor",
        lambda *a, **k: {"ok": True, "errors": [], "warnings": [], "counts": {}})


def test_export_blocks_explicit_photoshop_without_install(tmp_path, monkeypatch):
    bridge, tid, _ws = _make_bridge(tmp_path)
    _no_photoshop(monkeypatch)
    _run_doctor_ok(monkeypatch)
    bridge.set_render_engine("photoshop")

    res = bridge.export_formats(
        [tid], "General", formats={"jpg": True, "pdf_cmyk": False})
    assert res["ok"] is False, res
    assert res["blocked"] is True, res
    assert res["engine_used"] == "none", res
    assert "Photoshop" in res["error"]


def _fake_keep_open_export(captured):
    def _fake(source_tif, db_path, template_id, out_dir, keep_open=None, **kwargs):
        captured["keep_open"] = keep_open
        os.makedirs(out_dir, exist_ok=True)
        editable = os.path.join(out_dir, "editable.tif")
        with open(editable, "wb") as fh:
            fh.write(b"II*\x00")
        return {"ok": True, "editable_tiff": editable}

    return _fake


def test_export_photoshop_editable_keeps_open_when_running(tmp_path, monkeypatch):
    """Photoshop abierto ya no bloquea el TIF editable: se exporta con keep_open."""
    bridge, tid, ws = _make_bridge(tmp_path)
    _fake_portable_exe(ws)
    bridge.set_photoshop_exe(str(ws / "PhotoshopPortable" / "Photoshop.exe"))
    bridge.set_render_engine("photoshop")
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [1234])
    _run_doctor_ok(monkeypatch)
    captured = {}
    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _fake_keep_open_export(captured))

    res = bridge.export_formats(
        [tid], "General",
        formats={"jpg": False, "pdf_cmyk": False, "tif_editable": True},
        output_dir=str(tmp_path / "salida_ps"))
    assert res["ok"] is True, res
    assert captured.get("keep_open") is True, captured
    assert "Cierra Photoshop" not in (res.get("error") or "")
    assert any("keep_open" in w for w in res["warnings"]), res["warnings"]


def test_export_auto_photoshop_editable_keeps_open_when_running(tmp_path, monkeypatch):
    """Con motor auto y Photoshop abierto, el editable sale con keep_open."""
    bridge, tid, ws = _make_bridge(tmp_path)
    _fake_portable_exe(ws)
    bridge.set_photoshop_exe(str(ws / "PhotoshopPortable" / "Photoshop.exe"))
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [1234])
    _run_doctor_ok(monkeypatch)
    captured = {}
    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _fake_keep_open_export(captured))

    res = bridge.export_formats(
        [tid], "General",
        formats={"jpg": False, "pdf_cmyk": False, "tif_editable": True},
        output_dir=str(tmp_path / "salida_auto"))
    assert res["ok"] is True, res
    assert captured.get("keep_open") is True, captured
    assert "Cierra Photoshop" not in (res.get("error") or "")


def test_export_blocks_multipage_compile_when_photoshop_running(tmp_path, monkeypatch):
    """Compilar fondos multipágina sigue exigiendo cerrar Photoshop."""
    bridge, tid, ws = _make_bridge(tmp_path)
    _fake_portable_exe(ws)
    bridge.set_photoshop_exe(str(ws / "PhotoshopPortable" / "Photoshop.exe"))
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [1234])
    _run_doctor_ok(monkeypatch)
    manifest = {
        "generated_by": "autocarta.onboarding", "dpi": 300.0,
        "template": {"id": tid, "name": "Carta Test"},
        "pages": [{"name": "Pag 1", "slug": "pag_1"},
                  {"name": "Pag 2", "slug": "pag_2"}],
    }
    with open(os.path.join(str(ws / "compiled" / "carta_test"), "manifest.json"),
              "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)
    repo = CatalogRepository(bridge.db_path)
    try:
        repo.conn.execute(
            "UPDATE templates SET metadata_json=? WHERE id=?",
            (json.dumps({"compiled_manifest": "carta_test/manifest.json"}), tid))
        repo.conn.commit()
    finally:
        repo.close()

    res = bridge.export_formats(
        [tid], "General", formats={"jpg": True, "pdf_cmyk": False})
    assert res["ok"] is False, res
    assert res["blocked"] is True, res
    assert res["engine_used"] == "none", res
    assert "Cierra Photoshop" in res["error"]


def test_export_blocks_editable_when_exporter_lacks_keep_open(tmp_path, monkeypatch):
    """Exportador viejo (sin ``keep_open``) conserva el bloqueo seguro."""
    bridge, tid, ws = _make_bridge(tmp_path)
    _fake_portable_exe(ws)
    bridge.set_photoshop_exe(str(ws / "PhotoshopPortable" / "Photoshop.exe"))
    bridge.set_render_engine("photoshop")
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [1234])
    _run_doctor_ok(monkeypatch)

    def _legacy(source_tif, db_path, template_id, out_dir, **kwargs):
        return {"ok": True, "editable_tiff": ""}

    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _legacy)
    res = bridge.export_formats(
        [tid], "General",
        formats={"jpg": False, "pdf_cmyk": False, "tif_editable": True})
    assert res["ok"] is False, res
    assert res["blocked"] is True, res
    assert "Cierra Photoshop" in res["error"]


def _inspected(width, height):
    text = "Platillo Principal $120\r"
    seg = {"start": 0, "end": len(text), "font_name": "ArialMT", "font_size": 62.5,
           "leading": 75.0, "auto_leading": True, "substring": text}
    layer = {
        "index": 0, "name": text.strip(), "path": "price_layer",
        "visible": True, "effective_visible": True,
        "bbox": {"top": 600, "left": 300, "bottom": 800, "right": 1700},
        "text": {"text": text, "transform": [1, 0, 0, 1, 300, 600],
                 "engine": {"style_runs": [seg], "paragraph_runs": []}},
    }
    return {
        "file": "master.tif", "filename": "master.tif", "width": width,
        "height": height, "dpi": 300.0, "layers": [layer], "text_layers": [layer],
        "groups": [], "artboards": [], "smart_objects": [], "warnings": [],
        "errors": [], "format": "TIFF",
    }


def _import_export_bridge(tmp_path):
    from autocarta import onboarding

    master = tmp_path / "master_exp.tif"
    Image.fromarray(np.full((1600, 1200, 4), 30, dtype=np.uint8), "CMYK").save(
        str(master), format="TIFF", dpi=(300, 300))
    db = str(tmp_path / "export_data" / "autocarta.sqlite")
    compiled = str(tmp_path / "export_compiled")
    os.makedirs(compiled, exist_ok=True)
    imp = onboarding.import_new_design_file(
        str(master), db, brand_name="EXP", category_name="General",
        menu_type="comidas", compiled_root=compiled,
        inspected_cache=_inspected(1200, 1600))
    assert imp["ok"] is True, imp
    ws = tmp_path / "export_ws"
    os.makedirs(ws, exist_ok=True)
    bridge = AutoCartaBridge(
        workspace_dir=str(ws), db_path=db, compiled_root=compiled,
        exports_root=str(tmp_path / "export_out"))
    return bridge, imp


def test_export_reports_engine_fields_and_writes_log(tmp_path, monkeypatch):
    from autocarta.logging_setup import setup_logging

    bridge, imp = _import_export_bridge(tmp_path)
    _no_photoshop(monkeypatch)
    setup_logging(bridge.workspace_dir)

    res = bridge.export_formats(
        [imp["template_id"]], imp["category_code"],
        formats={"jpg": True, "pdf_cmyk": False, "allow_font_fallback_jpg": True})
    assert res["ok"] is True, res
    assert res["engine_used"] in ("standalone", "native"), res
    assert isinstance(res["engines_used"], list) and res["engines_used"], res
    assert res["photoshop_exe"] == ""
    assert "engines_by_template" in res

    meta_path = os.path.join(res["out_dir"], "export_metadata.json")
    assert os.path.isfile(meta_path)
    with open(meta_path, encoding="utf-8") as fh:
        meta = json.load(fh)
    assert meta["engine_used"] == res["engine_used"]
    assert meta["render_engine_pref"] == "auto"
    assert "files" in meta and "timestamp" in meta

    log_path = os.path.join(bridge.workspace_dir, "logs", "autocarta.log")
    with open(log_path, encoding="utf-8") as fh:
        log_text = fh.read()
    assert "export_formats fin" in log_text
    assert "engine_used=standalone" in log_text or "engine_used=native" in log_text


def test_set_photoshop_exe_persists_across_new_bridge(tmp_path, monkeypatch):
    bridge, _tid, ws = _make_bridge(tmp_path)
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [])
    folder = tmp_path / "PortableEditor"
    folder.mkdir()
    exe = folder / "Photoshop.exe"
    exe.write_bytes(b"MZ")

    assert bridge.set_photoshop_exe(str(exe))["ok"] is True
    with open(os.path.join(str(ws), "config.json"), encoding="utf-8") as fh:
        assert json.load(fh)["photoshop_exe"] == os.path.abspath(str(exe))

    second = AutoCartaBridge(
        workspace_dir=str(ws), db_path=bridge.db_path,
        compiled_root=bridge.compiled_root, exports_root=bridge.exports_root)
    st = second._resolve_render_engine()
    assert st["photoshop_available"] is True, st
    assert st["photoshop_exe"].lower().endswith("photoshop.exe")


def test_compile_records_compiled_with_and_logs(tmp_path, monkeypatch):
    from autocarta.logging_setup import setup_logging

    bridge, tid, ws = _make_bridge(tmp_path)
    exe = _fake_portable_exe(ws)
    calls = []
    _patch_compilers(monkeypatch, calls)
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [])
    bridge.set_photoshop_exe(str(exe))
    setup_logging(bridge.workspace_dir)

    res = bridge.compile_template_backgrounds(tid, "auto")
    assert res["ok"] is True, res
    assert res["engine"] == "photoshop"
    with open(os.path.join(bridge.compiled_root, "carta_test", "manifest.json"),
              encoding="utf-8") as fh:
        assert json.load(fh)["compiled_with"] == "photoshop"

    log_path = os.path.join(ws, "logs", "autocarta.log")
    with open(log_path, encoding="utf-8") as fh:
        assert "compile_template_backgrounds: engine=photoshop" in fh.read()


def test_export_photoshop_includes_editable_jpg_and_pdf(tmp_path, monkeypatch):
    bridge, tid, ws = _make_bridge(tmp_path)
    exe = _fake_portable_exe(ws)
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [])
    _run_doctor_ok(monkeypatch)
    assert bridge.set_photoshop_exe(str(exe))["ok"] is True

    def _fake_export(source_tif, db_path, template_id, out_dir, **kwargs):
        editable = os.path.join(out_dir, "editable.tif")
        _write_valid_ps_file(editable, "tif")
        _write_valid_ps_file(os.path.join(out_dir, "jpg", "pag1_review.jpg"), "jpg")
        _write_valid_ps_file(os.path.join(out_dir, "pdf", "pag1_print.pdf"), "pdf")
        return {"ok": True, "editable_tiff": editable}

    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _fake_export)

    # icc_profile="none": el fake no embebe ICC FOGRA39; el QA real sigue
    # validando JPG legible y PDF CMYK/300 DPI/páginas sin fingir un perfil.
    res = bridge.export_formats(
        [tid], "General", icc_profile="none",
        formats={"jpg": True, "pdf_cmyk": True, "tif_editable": True},
        output_dir=str(tmp_path / "salida_ps"))
    assert res["ok"] is True, res
    types = {f["type"] for f in res["files"]}
    assert {"editable_tiff", "review_jpg", "print_pdf"} <= types, res["files"]


def test_export_is_all_or_nothing_when_one_template_fails(tmp_path, monkeypatch):
    """Si la plantilla 2 falla, la 1 no deja archivos: todo o nada."""
    from autocarta import onboarding
    from autocarta.exporter import standalone_exporter as SE

    bridge, imp1 = _import_export_bridge(tmp_path)
    _no_photoshop(monkeypatch)
    _run_doctor_ok(monkeypatch)

    master2 = tmp_path / "master_exp_2.tif"
    Image.fromarray(np.full((1600, 1200, 4), 40, dtype=np.uint8), "CMYK").save(
        str(master2), format="TIFF", dpi=(300, 300))
    imp2 = onboarding.import_new_design_file(
        str(master2), bridge.db_path, brand_name="EXP", category_name="General",
        menu_type="comidas", compiled_root=bridge.compiled_root,
        inspected_cache=_inspected(1200, 1600))
    assert imp2["ok"] is True, imp2
    assert imp2["template_id"] != imp1["template_id"]

    class _Report:
        def __init__(self, files):
            self.files = files
            self.pages = len(files)
            self.warnings = []

    calls = {"n": 0}

    def _fake_export(data, db_path, out_path, opts):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("plantilla 2 falló")
        os.makedirs(out_path, exist_ok=True)
        jpg = os.path.join(out_path, "pag_1_review.jpg")
        Image.new("RGB", (32, 32), (200, 200, 200)).save(jpg, format="JPEG")
        return _Report([{"type": "review_jpg", "path": jpg, "page": 1}])

    monkeypatch.setattr(SE, "export_from_manifest", _fake_export)
    monkeypatch.setattr(
        "autocarta.exporter.post_validator.validate_review_jpgs",
        lambda *a, **k: {"ok": True, "errors": []})

    out_dir = tmp_path / "salida_atomica"
    res = bridge.export_formats(
        [imp1["template_id"], imp2["template_id"]], "General",
        formats={"jpg": True, "pdf_cmyk": False},
        output_dir=str(out_dir))

    assert calls["n"] == 2, calls
    assert res["ok"] is False, res
    assert res["error"] is not None and "plantilla 2" in res["error"], res
    assert res["files"] == [], res
    assert res["out_dir"] is None, res
    written = [p for p in out_dir.rglob("*") if p.is_file()] if out_dir.exists() else []
    assert written == [], written



def test_photoshop_export_two_templates_same_menu_no_duplicate_pdf_move(tmp_path, monkeypatch):
    """Dos cartas del mismo menu (Impares + Pares) en organize_by_menu no duplican PDFs/JPGs."""
    from autocarta import onboarding
    from autocarta.exporter import photoshop_exporter as PE
    from PIL import Image
    import numpy as np

    bridge, imp1 = _import_export_bridge(tmp_path)
    _run_doctor_ok(monkeypatch)
    master2 = tmp_path / "master_exp_pares.tif"
    Image.fromarray(np.full((1600, 1200, 4), 40, dtype=np.uint8), "CMYK").save(
        str(master2), format="TIFF", dpi=(300, 300))
    imp2 = onboarding.import_new_design_file(
        str(master2), bridge.db_path, brand_name="EXP", category_name="General",
        menu_type="comidas", compiled_root=bridge.compiled_root,
        inspected_cache=_inspected(1200, 1600))
    assert imp2["ok"] is True, imp2

    exe = _fake_portable_exe(tmp_path)
    bridge.set_photoshop_exe(str(exe))
    bridge.set_render_engine("photoshop")
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [])

    calls = {"n": 0}
    def _fake_ps_export(src, db, tid, out_dir, **kwargs):
        calls["n"] += 1
        tag = "pag01" if calls["n"] == 1 else "pag02"
        ed = os.path.join(out_dir, f"carta_{calls['n']}_editable.tif")
        _write_valid_ps_file(ed, "tif")
        _write_valid_ps_file(os.path.join(out_dir, "jpg", f"{tag}_review.jpg"), "jpg")
        _write_valid_ps_file(os.path.join(out_dir, "pdf", f"{tag}_print.pdf"), "pdf")
        return {"ok": True, "editable_tiff": ed}

    monkeypatch.setattr(PE, "export_updated_tiff", _fake_ps_export)
    out_dir = tmp_path / "salida_comidas"
    # icc_profile="none": igual que arriba, QA real sin fingir ICC embebido.
    res = bridge.export_formats(
        [imp1["template_id"], imp2["template_id"]], "General",
        icc_profile="none",
        formats={"tif_editable": True, "jpg": True, "pdf_cmyk": True,
                 "organize_by_menu": True, "flat_output": True},
        output_dir=str(out_dir))
    assert res["ok"] is True, res
    pdfs = [f for f in res["files"] if f["type"] == "print_pdf"]
    jpgs = [f for f in res["files"] if f["type"] == "review_jpg"]
    assert len(pdfs) == 2 and len(jpgs) == 2, res["files"]
