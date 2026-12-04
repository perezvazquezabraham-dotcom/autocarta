"""Rendimiento determinista del export con Photoshop (sin abrir Photoshop).

Cubre los cuellos de botella reales medidos en TIFF de 500 MB - 1 GB:

* ``batch_update.jsx`` arma el indice de fuentes SOLO si ``app.fonts.getByName``
  falla (recorrer 1000+ fuentes por COM costaba 5-15 s por documento).
* ``restoreTopVisibility`` restaura TODOS los grupos raiz y ya no fuerza una
  pagina visible (el bit del maestro manda: regla 2).
* ``photoshop_exporter`` inspecciona el maestro 1 vez y el resultado 1 vez
  (la copia del fast-path reutiliza la inspeccion ya hecha: 0 parses extra).
* Plantilla con 0 cambios + solo ``_editable.tif``: copia atomica byte a byte
  del maestro en lugar de abrir Photoshop.
"""

from __future__ import annotations

import os

from autocarta.exporter import photoshop_exporter as PE

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JSX_PATH = os.path.join(ROOT, "autocarta", "engines", "jsx", "batch_update.jsx")


def _jsx() -> str:
    with open(JSX_PATH, encoding="utf-8") as fh:
        return fh.read()


def _fn_body(src: str, name: str) -> str:
    start = src.index("function %s(" % name)
    nxt = src.find("\nfunction ", start + 1)
    return src[start:nxt if nxt != -1 else len(src)]


def _main_body(src: str) -> str:
    return src.split("// MAIN", 1)[1]


def _inspect_dict(**over):
    data = {
        "file": "C:/fake/master.tif", "layers": [], "groups": [], "errors": [],
        "color_mode": "CMYK", "dpi": 300, "icc_profile_name": "FOGRA39",
        "icc_profile_bytes": b"icc", "width": 100, "height": 100, "stats": None,
    }
    data.update(over)
    return data


def _fake_job_run(seen):
    def fake_run(job, out_dir, **kwargs):
        seen["jobs"].append(job)
        return {"ok": True, "runner": {"status": "ok"}, "stages": {},
                "compiled_pages": [], "edited_layers": [],
                "font_resolutions": [], "removed_groups": []}

    return fake_run


def _patch_pipeline(monkeypatch, insp, calls, fake_run):
    """Aisla el pipeline: sin BD, sin fuentes y sin Photoshop real."""

    def fake_inspect(path):
        calls.append(os.path.abspath(str(path)))
        return insp

    monkeypatch.setattr(PE, "inspect_file", fake_inspect)
    monkeypatch.setattr(PE, "load_blueprint_readonly",
                        lambda db, tid: {"template": {}, "slots": []})
    monkeypatch.setattr(PE, "load_db_prices", lambda db, vid: {})
    monkeypatch.setattr(PE, "plan_updates",
                        lambda b, p, i: {"ready_updates": [], "blocked": [],
                                         "unconfirmed": [], "hidden_skipped": []})
    monkeypatch.setattr(PE.PB, "build_font_map",
                        lambda names, installed_fonts=None: {})
    monkeypatch.setattr(PE.PB, "run_photoshop_job", fake_run)


# --------------------------------------------------------------------------- #
# batch_update.jsx
# --------------------------------------------------------------------------- #

def test_font_index_is_lazy_and_uses_get_by_name_first():
    src = _jsx()
    assert "buildFontIndex()" not in _main_body(src), \
        "MAIN no debe indexar 1000+ fuentes antes de abrir el documento"

    body = _fn_body(src, "resolveAppFont")
    assert "lookupAppFont(psName)" in body
    assert body.index("lookupAppFont(psName)") < body.index("buildFontIndex()"), \
        "getByName debe intentarse antes de armar el indice completo"

    lookup = _fn_body(src, "lookupAppFont")
    assert "app.fonts.getByName(" in lookup
    assert "PS_FONTS_BY_PS.hasOwnProperty(psName)" in lookup
    assert "postScriptName" in lookup

    index = _fn_body(src, "buildFontIndex")
    assert "FONT_INDEX_BUILT" in index
    assert "PS_FONTS_LIST.push" in index


def test_restore_top_visibility_restores_every_root_without_forced_page():
    src = _jsx()
    restore = _fn_body(src, "restoreTopVisibility")
    assert "top.visible !== snap[i].vis" in restore, \
        "solo escribir cuando el bit cambia (evita historial/redibujo)"
    assert "subs" in restore and "LayerSet" in restore

    main = _main_body(src)
    assert "anyVisible" not in main, "no se fuerza ninguna pagina visible"
    assert "firstEntry" not in main
    assert "restoreTopVisibility(doc, origVis)" in main


def test_show_only_page_writes_visibility_only_when_needed():
    body = _fn_body(_jsx(), "showOnlyPage")
    assert "pageSets[i].set.visible !== want" in body
    assert "parent.visible !== parentVis" in body


# --------------------------------------------------------------------------- #
# photoshop_exporter.py: parses y fast-path
# --------------------------------------------------------------------------- #

def test_verify_editable_reuses_given_inspection_without_reparsing(monkeypatch):
    def boom(path):
        raise AssertionError("no debe re-inspeccionar: %s" % path)

    monkeypatch.setattr(PE, "inspect_file", boom)
    insp = _inspect_dict()
    ver = PE.verify_editable("C:/fake/editable.tif", insp, {"slots": []},
                             {"ready_updates": []}, {}, new_inspect=insp)
    assert ver["ok"] is True, ver["problems"]


def test_root_page_group_flip_is_detected():
    src = {"layers": [], "groups": [
        {"path": "Pag 14", "visible": False},
        {"path": "Bebidas (Pares) / Pag 14", "visible": False},
    ]}
    new = {"layers": [], "groups": [
        {"path": "Pag 14", "visible": True},
        {"path": "Bebidas (Pares) / Pag 14", "visible": False},
    ]}
    fails, flips, _checked, groups_checked = PE._visibility_problems(src, new, {})
    assert len(fails) == 1 and "Pag 14" in fails[0], fails
    assert flips[0]["master_visible"] is False
    assert groups_checked == 2


def test_export_inspects_master_once_and_result_once(tmp_path, monkeypatch):
    source = tmp_path / "maestro.tif"
    source.write_bytes(b"II*\x00" + b"x" * 2048)
    editable = tmp_path / "out" / "maestro_editable.tif"
    insp = _inspect_dict(file=str(source))
    calls = []
    seen = {"jobs": []}
    _patch_pipeline(monkeypatch, insp, calls, _fake_job_run(seen))

    report = PE.export_updated_tiff(
        str(source), "db.sqlite", 1, str(tmp_path / "out"),
        actions={"compile_backgrounds": False, "export_originals": True,
                 "save_editable_tiff": True, "export_review_jpg": False,
                 "export_print_pdf": False, "apply_edits": True})

    assert report["ok"] is True, report
    assert len(seen["jobs"]) == 1
    assert calls.count(os.path.abspath(str(source))) == 1
    assert calls.count(os.path.abspath(str(editable))) == 1


def test_fast_path_copies_master_without_opening_photoshop(tmp_path, monkeypatch):
    source = tmp_path / "maestro.tif"
    payload = b"II*\x00" + b"m" * 4096
    source.write_bytes(payload)
    insp = _inspect_dict(file=str(source))
    calls = []

    def boom(*args, **kwargs):
        raise AssertionError("Photoshop no debe abrirse cuando no hay cambios")

    _patch_pipeline(monkeypatch, insp, calls, boom)

    out = tmp_path / "out"
    report = PE.export_updated_tiff(
        str(source), "db.sqlite", 1, str(out),
        actions={"compile_backgrounds": False, "save_editable_tiff": True,
                 "export_review_jpg": False, "export_print_pdf": False,
                 "apply_edits": True})

    editable = out / "maestro_editable.tif"
    assert editable.read_bytes() == payload, "paridad byte a byte con el maestro"
    assert report["ok"] is True, report
    assert report["photoshop_opened"] is False
    assert report["fast_path"] == "copia_atomica_sin_cambios"
    assert calls == [os.path.abspath(str(source))], "resultado: 0 parses extra"


def test_fast_path_skipped_when_legacy_groups_need_cleanup(tmp_path, monkeypatch):
    source = tmp_path / "maestro.tif"
    source.write_bytes(b"II*\x00" + b"l" * 1024)
    insp = _inspect_dict(
        file=str(source),
        groups=[{"path": "Pag 1", "visible": True},
                {"path": "Pag 1 / Antiguos", "visible": False}])
    calls = []
    seen = {"jobs": []}
    _patch_pipeline(monkeypatch, insp, calls, _fake_job_run(seen))

    report = PE.export_updated_tiff(
        str(source), "db.sqlite", 1, str(tmp_path / "out"),
        actions={"compile_backgrounds": False, "save_editable_tiff": True,
                 "export_review_jpg": False, "export_print_pdf": False,
                 "apply_edits": True})

    assert len(seen["jobs"]) == 1, "con grupos legacy debe correr Photoshop"
    assert report["photoshop_opened"] is True
    assert report["fast_path"] is None
