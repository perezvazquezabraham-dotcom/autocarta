"""v1.17.0 Pilar 1: los avisos cosmeticos NO bloquean el .tif editable.

Diferencias menores de ``style_runs`` (conteo de runs tras editar texto,
tracking/leading) pasan a ``warnings`` con ``ok=True``. La corrupcion real
(tamano visible, color, precio, visibilidad) sigue en ``problems``.
"""

from __future__ import annotations

from unittest import mock

from autocarta.exporter import photoshop_exporter as PE

BASE = {
    "color_mode": "CMYK", "dpi": 300.0, "icc_profile_name": "Coated FOGRA39",
    "icc_profile_bytes": 1234, "width": 2500, "height": 3500, "errors": [],
    "groups": [{"path": "Pag 17", "visible": True}],
}
LP = "Pag 17 / Pastel de queso fresa"
TEXT = "Pastel de queso fresa\r"
COLOR = {"Type": 1, "space": "CMYK", "Values": [0.0, 0.0, 0.0, 100.0]}


def _runs(specs):
    runs = []
    pos = 0
    for size, length, extra in specs:
        run = {"start": pos, "end": pos + length,
               "font_name": "Futura-Bold", "font_size": size}
        run.update(extra or {})
        runs.append(run)
        pos += length
    return runs


def _inspect(runs, text=TEXT, visible=True):
    return dict(BASE, layers=[{
        "index": 10, "path": LP, "name": "Pastel", "visible": visible,
        "text": {"text": text, "engine": {"style_runs": runs}},
    }])


def _plan(replacements=None):
    return {"ready_updates": [{
        "layer_index": 10, "layer_path": LP, "layer_name": "Pastel",
        "new_text": TEXT, "replacements": replacements or [],
    }]}


def test_minor_style_run_diff_becomes_warning_not_blocker():
    src = _inspect(_runs([(50, 12, {"leading": 74.5}),
                          (41, 9, {"leading": 74.5})]))
    # PS re-segmento el titulo y movio leading/tracking: mismo tamano y color.
    new = _inspect(_runs([(50, 12, {"leading": 75.0}),
                          (50, 2, {"leading": 75.0, "tracking": 1}),
                          (41, 7, {"leading": 74.5})]))
    ver = PE.verify_editable("dummy.tif", src, {"slots": []}, _plan(), {},
                             new_inspect=new)
    assert ver["ok"] is True, ver["problems"]
    assert ver["problems"] == []
    assert any("style_runs (formato) distinto" in w and "NO se bloquea" in w
               for w in ver["warnings"]), ver["warnings"]


def test_severe_font_size_drop_still_blocks():
    src = _inspect(_runs([(50, 12, {}), (41, 9, {})]))
    new = _inspect(_runs([(12, 12, {}), (41, 9, {})]))
    ver = PE.verify_editable("dummy.tif", src, {"slots": []}, _plan(), {},
                             new_inspect=new)
    assert ver["ok"] is False
    assert any("style_runs (formato) distinto" in p for p in ver["problems"])


def test_visible_color_change_still_blocks():
    src = _inspect(_runs([(50, 12, {"fill_color": COLOR}),
                          (41, 9, {"fill_color": COLOR})]))
    red = {"Type": 1, "space": "CMYK", "Values": [0.0, 100.0, 100.0, 0.0]}
    new = _inspect(_runs([(50, 12, {"fill_color": red}),
                          (41, 9, {"fill_color": red})]))
    ver = PE.verify_editable("dummy.tif", src, {"slots": []}, _plan(), {},
                             new_inspect=new)
    assert ver["ok"] is False
    assert any("style_runs (formato) distinto" in p for p in ver["problems"])


def test_wrong_price_still_blocks():
    lp = "Pag 1 / $100"
    runs_old = [{"start": 0, "end": 5, "font_name": "Futura-Bold", "font_size": 50.0}]
    runs_new = [{"start": 0, "end": 5, "font_name": "Futura-Bold", "font_size": 50.0}]
    base = {"color_mode": "CMYK", "dpi": 300.0, "icc_profile_name": "Coated FOGRA39",
            "icc_profile_bytes": 1, "width": 10, "height": 10, "errors": [],
            "groups": [{"path": "Pag 1", "visible": True}]}
    src = dict(base, layers=[{"index": 10, "path": lp, "name": "$100", "visible": True,
                              "text": {"text": "$100\r", "engine": {"style_runs": runs_old}}}])
    new = dict(base, layers=[{"index": 10, "path": lp, "name": "$100", "visible": True,
                              "text": {"text": "$150\r", "engine": {"style_runs": runs_new}}}])
    blueprint = {"slots": [{
        "id": 7, "status": "auto_matched", "product_id": 1, "page_name": "Pag 1",
        "layer_index": 10, "layer_path": lp, "layer_name": "$100",
        "original_amount": "100", "amount_start": 1, "amount_end": 4,
    }]}
    plan = {"ready_updates": [{
        "layer_index": 10, "layer_path": lp, "layer_name": "$100",
        "new_text": "$150\r",
        "replacements": [{"start": 1, "end": 4, "old": "100", "new": "150",
                          "slot_id": 7}],
    }]}
    # La BD cambio despues del plan: el precio real del .tif ya no coincide.
    ver = PE.verify_editable("dummy.tif", src, blueprint, plan, {1: "999"},
                             new_inspect=new)
    assert ver["ok"] is False
    assert any("precio no verificado slot 7" in p for p in ver["problems"])


def test_visibility_flip_still_blocks():
    src = _inspect(_runs([(50, 21, {})]))
    new = _inspect(_runs([(50, 21, {})]), visible=False)
    ver = PE.verify_editable("dummy.tif", src, {"slots": []}, _plan(), {},
                             new_inspect=new)
    assert ver["ok"] is False
    assert any("visibilidad" in p for p in ver["problems"])


def _export_with(tmp_path, bridge, keep_open):
    job = {"actions": {"save_editable_tiff": True, "export_review_jpg": True},
           "layers": [], "pages": [], "warnings": ["aviso del job"]}
    verification = {"ok": True, "problems": [],
                    "warnings": ["estilo cosmetico", "aviso del job"]}
    with mock.patch.object(PE, "load_blueprint_readonly",
                           return_value={"template": {"variant_id": 1}}), \
         mock.patch.object(PE, "load_db_prices", return_value={}), \
         mock.patch.object(PE, "inspect_file", return_value={}), \
         mock.patch.object(PE, "plan_updates",
                           return_value={"ready_updates": [], "blocked": [],
                                         "unconfirmed": []}), \
         mock.patch.object(PE, "build_edit_job", return_value=job), \
         mock.patch.object(PE, "check_output_safety"), \
         mock.patch.object(PE, "verify_editable", return_value=verification), \
         mock.patch.object(PE.PB, "run_photoshop_job", new=bridge):
        return PE.export_template_photoshop(
            "C:/fake/master.tif", "C:/fake/db.sqlite", 1, str(tmp_path),
            keep_open=keep_open)


def test_export_template_photoshop_keep_open_and_warnings(tmp_path):
    seen = []

    def bridge(job, out_dir, timeout_s=900.0, script_path=None,
               sentinel_path=None, keep_open=None):
        seen.append(keep_open)
        return {"ok": True, "runner": {"status": "ok"}, "stages": {},
                "compiled_pages": [], "edited_layers": [],
                "font_resolutions": [], "removed_groups": []}

    for flag in (True, False):
        seen.clear()
        report = _export_with(tmp_path, bridge, flag)
        assert seen == [flag], (flag, seen)
        assert report["ok"] is True
        assert report["warnings"] == ["aviso del job", "estilo cosmetico"]

    seen.clear()
    _export_with(tmp_path, bridge, None)  # None = decide el bridge
    assert seen == [None]

    # Bridge anterior sin keep_open: no debe romper la exportacion.
    def old_bridge(job, out_dir, timeout_s=900.0, script_path=None,
                   sentinel_path=None):
        seen.append("sin-keep-open")
        return {"ok": True, "runner": {"status": "ok"}, "stages": {},
                "compiled_pages": [], "edited_layers": [],
                "font_resolutions": [], "removed_groups": []}

    seen.clear()
    report = _export_with(tmp_path, old_bridge, True)
    assert seen == ["sin-keep-open"]
    assert report["ok"] is True
