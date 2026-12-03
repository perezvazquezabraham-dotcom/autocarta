"""Exportación con fuente faltante: contrato estricto, modo forzado y geometría.

``allow_font_fallback=True`` NUNCA genera PDF de imprenta (test_unknown_menus),
pero ``force_missing_fonts=True`` sí lo permite bajo riesgo explícito del
usuario, con advertencia y clave de caché separada de ``strict``/``fallback``.
"""
from __future__ import annotations

import numpy as np
import pytest
from PIL import Image

from autocarta import preview_engine as PE
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE

MISSING_FONT = "LemonMilk"  # no instalada: fuerza el respaldo Arial


def _cmyk_bg(path, with_icc=True):
    arr = np.zeros((360, 480, 4), np.uint8)
    arr[..., 0] = 12
    arr[..., 3] = 40
    kwargs = {"dpi": (300, 300)}
    if with_icc:
        kwargs["icc_profile"] = IP.load_icc_bytes("Coated FOGRA39")[0]
    Image.fromarray(arr, "CMYK").save(str(path), **kwargs)
    return str(path)


def _manifest(bg, with_layers=True):
    layers = [{
        "id": "t1", "index": 1,
        "bbox": {"top": 60, "left": 60, "bottom": 130, "right": 300},
        "transform": [1, 0, 0, 1, 60, 60],
        "match_text": "$197\r",
        "new_text": "$205\r",
        "replacements": [{"start": 1, "end": 4, "old": "197", "new": "205",
                          "prefix": "$", "suffix": "", "slot_key": "k1"}],
        "style_runs": [{"index": 0, "start": 0, "end": 5,
                        "font_name": MISSING_FONT, "font_size": 48,
                        "tracking": 0, "leading": 57.6, "auto_leading": True,
                        "fill_color": {"Values": [1.0, 0.8, 0.8, 0.7, 0.6],
                                       "space": "CMYK"}}],
        "paragraph_runs": [{"index": 0, "start": 0, "end": 5,
                            "justification": "left", "justification_code": 0}],
        "shape_type": 0, "effects": None,
    }] if with_layers else []
    return {"slug": "audit", "pages": [{
        "page": "Pag 1", "background": bg, "dpi": 300.0, "layers": layers,
    }]}


@pytest.mark.parametrize("strict_allow", [False, True])
def test_missing_font_never_reaches_print_pdf_without_force(tmp_path, strict_allow):
    bg = _cmyk_bg(tmp_path / "bg.tif")
    out = tmp_path / ("strict_%s" % strict_allow)
    with pytest.raises(FileNotFoundError):
        SE.export_manifest(
            _manifest(bg), str(out),
            SE.ExportOptions(export_review_jpg=False, highlight_changes=False,
                             export_print_pdf=True, export_flat_tiff=False,
                             allow_font_fallback=strict_allow,
                             write_report_json=False))
    pdfs = [p for p in out.iterdir() if p.suffix.lower() == ".pdf"] if out.is_dir() else []
    assert pdfs == [], "salio un PDF de imprenta con fuente de respaldo: %s" % pdfs


def test_force_missing_fonts_exports_pdf_with_warning_and_separate_cache(tmp_path):
    bg = _cmyk_bg(tmp_path / "bg.tif")
    manifest = _manifest(bg)
    before = set(SE._RENDERED_PAGE_CACHE.keys())

    report = SE.export_manifest(
        manifest, str(tmp_path / "forced"),
        SE.ExportOptions(export_review_jpg=False, highlight_changes=False,
                         export_print_pdf=True, export_flat_tiff=False,
                         force_missing_fonts=True, write_report_json=False))
    assert report.ok is True
    pdfs = list((tmp_path / "forced").glob("*.pdf"))
    assert pdfs, "force_missing_fonts=True no genero el PDF de imprenta"
    assert any(
        "Exportado bajo riesgo del usuario con fuente de respaldo para: %s"
        % MISSING_FONT in w for w in report.warnings), report.warnings

    forced_keys = [k for k in SE._RENDERED_PAGE_CACHE if k not in before]
    assert forced_keys and all(k[-1] == "forced" for k in forced_keys), forced_keys

    # Un export estricto de imprenta sigue fallando y NO reutiliza el render forzado.
    after_forced = set(SE._RENDERED_PAGE_CACHE.keys())
    with pytest.raises(FileNotFoundError):
        SE.export_manifest(
            manifest, str(tmp_path / "strict"),
            SE.ExportOptions(export_review_jpg=False, highlight_changes=False,
                             export_print_pdf=True, export_flat_tiff=False,
                             write_report_json=False))
    assert set(SE._RENDERED_PAGE_CACHE.keys()) == after_forced, \
        "el render forzado contamino la cache del export estricto"

    # El modo JPG de revisión usa su propia etiqueta ("fallback"), no "forced".
    SE.export_manifest(
        manifest, str(tmp_path / "review"),
        SE.ExportOptions(export_review_jpg=True, highlight_changes=False,
                         export_print_pdf=False, export_flat_tiff=False,
                         allow_font_fallback=True, write_report_json=False))
    review_keys = [k for k in SE._RENDERED_PAGE_CACHE if k not in after_forced]
    assert review_keys and all(k[-1] == "fallback" for k in review_keys), review_keys


def test_preview_price_geometry_survives_missing_font_without_global_leak():
    state = SE._font_fallback_state()
    allowed_before = bool(state.get("allowed"))
    layer = {
        "layer_index": 91,
        "bbox": {"top": 60, "left": 60, "bottom": 130, "right": 300},
        "transform": [1, 0, 0, 1, 60, 60],
        "text": "$197\r",
        "style_runs": [{"start": 0, "end": 5, "font_name": MISSING_FONT,
                        "font_size": 48, "tracking": 0, "leading": 57.6,
                        "auto_leading": True,
                        "fill_color": {"Values": [0.0, 0.0, 0.0, 1.0]}}],
        "paragraph_runs": [{"start": 0, "end": 5, "justification": "left",
                            "justification_code": 0}],
        "shape_type": 0,
    }
    geom = PE.price_layer_geometry(layer, 1.0)
    assert geom is not None, "la geometria de overlay se perdio por fuente faltante"
    assert geom["baselines"].get(0) is not None
    assert geom["font_px"] > 0
    assert bool(SE._font_fallback_state().get("allowed")) is allowed_before


def test_preview_background_without_icc_assumes_fogra39(tmp_path):
    path = _cmyk_bg(tmp_path / "sin_perfil.tif", with_icc=False)
    entry = PE._CACHE.background(path, max_height=0)
    assert entry["icc_assumed"] is True
    assert IP.icc_color_space(entry["icc"]) == "CMYK"


def test_render_layer_clips_lines_below_text_box():
    text = "AAA\rBBB\rCCC\rDDD\r"
    layer = {
        "layer_index": 77,
        "bbox": {"top": 0, "left": 0, "bottom": 200, "right": 400},
        "transform": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        "text": text,
        "style_runs": [{"start": 0, "end": len(text), "font_name": "ArialMT",
                        "font_size": 20, "tracking": 0, "leading": 24,
                        "auto_leading": False,
                        "fill_color": {"Values": [0.0, 0.0, 0.0, 1.0]}}],
        "paragraph_runs": [{"start": 0, "end": len(text), "justification": "left",
                            "justification_code": 0}],
        "shape_type": 1,
        "box_bounds": [0, 0, 400, 60],
        "calibration": {"first_baseline_dy": 20.0, "size_ratio": 1.0,
                        "rendered_lines": 4, "baseline_deltas": [24.0, 24.0, 24.0]},
    }
    arr = np.full((200, 400, 4), 255, dtype=np.uint8)
    SE.render_layer(arr, layer, 1.0)
    assert int(arr[60:].min()) == 255, "se dibujaron lineas fuera de la caja de parrafo"
    assert int(arr[:60].min()) < 255, "no se dibujo ninguna linea dentro de la caja"


def test_export_cmyk_without_icc_assumes_fogra39_and_warns(tmp_path):
    bg = _cmyk_bg(tmp_path / "sin_perfil.tif", with_icc=False)
    report = SE.export_manifest(
        _manifest(bg, with_layers=False), str(tmp_path / "out"),
        SE.ExportOptions(export_review_jpg=False, highlight_changes=False,
                         export_print_pdf=False, export_flat_tiff=True,
                         write_report_json=False))
    assert report.ok is True
    assert any("asumió Coated FOGRA39" in w for w in report.warnings), report.warnings
