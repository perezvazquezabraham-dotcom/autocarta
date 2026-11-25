"""Pruebas de vista previa para maestros RGB con perfil ICC embebido (v1.3.5).

Evita la regresión ``PyCMSError: cannot build transform`` que ocurría cuando
un fondo compilado provenía de un maestro RGB (p. ej. Carta Bebidas con
Adobe RGB 1998) y ``preview_engine`` convertía los píxeles a CMYK con PIL
conservando el perfil ICC RGB original.
"""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageCms

from autocarta import onboarding as ONB
from autocarta import preview_engine as PE
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP


def _make_rgb_project(tmp_path: Path, embed_icc: bool = True) -> tuple[str, str, int]:
    """Crea una BD mínima y un manifiesto con fondo RGB (con o sin perfil RGB ICC)."""
    db_path = str(tmp_path / "catalogo.sqlite")
    repo = CatalogRepository(db_path)
    try:
        brand = repo.ensure_brand("MVP", "Mi Viejo Pueblito")
        variant = repo.ensure_variant(brand, "Zacatlán")
        repo.ensure_menu(variant, "bebidas")
    finally:
        repo.close()

    comp_dir = tmp_path / "compiled" / "bebidas_rgb"
    comp_dir.mkdir(parents=True, exist_ok=True)
    bg_path = comp_dir / "pag11_bg_cmyk.tif"

    arr = np.zeros((320, 220, 3), dtype=np.uint8)
    arr[:, :, 0] = 240
    arr[:, :, 1] = 225
    arr[:, :, 2] = 195
    im = Image.fromarray(arr, mode="RGB")
    save_kwargs = {"format": "TIFF", "dpi": (300, 300)}
    if embed_icc:
        save_kwargs["icc_profile"] = ImageCms.ImageCmsProfile(
            ImageCms.createProfile("sRGB")
        ).tobytes()
    im.save(str(bg_path), **save_kwargs)

    manifest = {
        "manifest_version": 1,
        "generated_by": "autocarta.exporter.template_compiler",
        "width": 220,
        "height": 320,
        "dpi": 300.0,
        "color_mode": "RGB",
        "template": {"id": 1, "name": "Carta Bebidas RGB", "variant_id": variant},
        "pages": [{
            "name": "Pag 11",
            "slug": "pag11",
            "background": "pag11_bg_cmyk.tif",
            "background_exists": True,
            "background_info": {
                "width": 220, "height": 320, "dpi": 300.0, "color_mode": "RGB",
            },
            "price_layers": [],
        }],
    }
    man_path = comp_dir / "manifest.json"
    man_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(man_path), db_path, variant


def test_rgb_to_cmyk_produces_consistent_cmyk_and_profile():
    im = Image.new("RGB", (64, 64), (210, 140, 80))
    srgb_bytes = IP.get_srgb_icc_bytes()
    out, out_icc = IP.rgb_to_cmyk(im, src_icc=srgb_bytes)
    assert out.mode == "CMYK"
    assert IP.icc_color_space(out_icc) == "CMYK"
    # La conversión posterior CMYK->sRGB no debe lanzar cannot build transform
    srgb_back = IP.cmyk_to_srgb(out, out_icc)
    assert srgb_back.mode == "RGB"
    assert srgb_back.size == (64, 64)


@pytest.mark.parametrize(
    "icc_arg",
    [None, "Original", "Coated FOGRA39", "Japan Web Coated", "sRGB", "Adobe RGB (1998)"],
)
def test_rgb_master_preview_renders_ok_across_icc_options(tmp_path, icc_arg):
    man_path, db_path, variant_id = _make_rgb_project(tmp_path, embed_icc=True)
    res = PE.render_page_preview(
        man_path, db_path, variant_id, "pag11",
        icc_profile=icc_arg, prewarm=False,
    )
    assert res.get("ok") is True, (icc_arg, res)
    assert str(res.get("image_data_uri") or "").startswith("data:image/jpeg;base64,")
    assert res["width"] == 220 and res["height"] == 320


def test_rgb_master_without_embedded_icc_renders_ok(tmp_path):
    man_path, db_path, variant_id = _make_rgb_project(tmp_path, embed_icc=False)
    res = PE.render_page_preview(
        man_path, db_path, variant_id, "pag11",
        icc_profile="Coated FOGRA39", prewarm=False,
    )
    assert res.get("ok") is True, res
    assert str(res.get("image_data_uri") or "").startswith("data:image/jpeg;base64,")


def test_rgb_fill_color_3_channel_renders_into_cmyk_buffer(tmp_path):
    """EngineData Type=1 ([A, R, G, B]) en maestros RGB debe renderizarse en 4 canales CMYK."""
    from autocarta.exporter import standalone_exporter as SE
    from autocarta.inspector import fonts_check

    inst = fonts_check.scan_installed_fonts()
    ps_font = next(
        (f["postscript"] for f in (inst.get("fonts") or [])
         if f.get("postscript") and os.path.isfile(str(f.get("file") or ""))),
        "ArialMT",
    )

    arr = np.full((120, 220, 4), 10, dtype=np.uint8)
    layer = {
        "layer_index": 7,
        "layer_name": "$ 76",
        "new_text": "$ 76\r",
        "bbox": {"left": 20, "top": 20, "right": 140, "bottom": 70},
        "transform": [1.0, 0.0, 0.0, 1.0, 20.0, 55.0],
        "size_ratio": 1.0,
        "style_runs": [{
            "index": 0, "start": 0, "end": 5, "font_name": ps_font,
            "font_size": 24.0, "tracking": 0, "leading": 28.0,
            "fill_color": {"Type": 1, "Values": [1.0, 0.17339, 0.2617, 0.49229]},
        }],
        "paragraph_runs": [{"start": 0, "end": 5, "justification": "left"}],
        "replacements": [],
    }
    SE.render_layer(arr, layer, 1.0)
    assert arr.shape == (120, 220, 4)
    assert int(arr.max()) > 10  # tinta pintada sobre el lienzo CMYK


def _save_rgb_black_orange_tiff(path: Path) -> bytes:
    arr = np.zeros((120, 200, 3), dtype=np.uint8)
    arr[:, 100:, :] = (255, 120, 0)
    icc = IP.get_srgb_icc_bytes()
    Image.fromarray(arr, mode="RGB").save(
        str(path), format="TIFF", compression="raw", dpi=(300, 300), icc_profile=icc,
    )
    return icc


def test_onboarding_rgb_tiff_preview_preserves_black_and_orange(tmp_path, monkeypatch):
    source = tmp_path / "maestro_rgb.tif"
    source_icc = _save_rgb_black_orange_tiff(source)
    assert ONB._fast_tiff_preview_extract(str(source), ONB._PREVIEW_MAX_PX) is not None

    for force_pillow in (False, True):
        if force_pillow:
            monkeypatch.setattr(ONB, "_fast_tiff_preview_extract", lambda *_args, **_kwargs: None)
        image, dpi, scale, icc = ONB._load_preview_composite(
            str(source), {"color_mode": "RGB"},
        )
        assert image.mode == "RGB"
        assert icc == source_icc
        assert image.getpixel((20, 60)) == (0, 0, 0)
        assert image.getpixel((150, 60)) == (255, 120, 0)

        out_path = tmp_path / ("preview_pillow.tif" if force_pillow else "preview_fast.tif")
        info = ONB._save_preview_cmyk_tif(image, str(out_path), dpi, scale, icc)
        assert info["color_mode"] == "RGB"
        with Image.open(out_path) as saved:
            saved_icc = saved.info.get("icc_profile")
            assert saved.mode == "RGB"
            assert saved_icc == source_icc
            assert IP.icc_color_space(saved_icc) == "RGB"
            assert saved.getpixel((20, 60)) == (0, 0, 0)
            assert saved.getpixel((150, 60)) == (255, 120, 0)


def _make_onboarding_rgb_project(tmp_path: Path) -> tuple[str, str, int]:
    source = tmp_path / "maestro_rgb.tif"
    _save_rgb_black_orange_tiff(source)
    db_path = str(tmp_path / "catalogo.sqlite")
    repo = CatalogRepository(db_path)
    try:
        brand_id = repo.ensure_brand("MVP", "Mi Viejo Pueblito")
        variant_id = repo.ensure_variant(brand_id, "Zacatlán")
        repo.ensure_menu(variant_id, "bebidas")
    finally:
        repo.close()

    compiled_root = tmp_path / "compiled"
    meta: dict = {}
    manifest_path = ONB._build_preview_manifest(
        str(compiled_root), 1, str(source),
        {"brand_id": brand_id, "variant_id": variant_id, "menu_type": "bebidas"},
        meta,
        inspected={
            "file": str(source), "filename": source.name, "format": "TIFF",
            "width": 200, "height": 120, "dpi": 300.0, "color_mode": "RGB",
            "layers": [], "groups": [], "artboards": [],
        },
        grouped_pages=[("Pag 1", [], None)],
    )
    assert manifest_path is not None
    return manifest_path, db_path, variant_id


def test_onboarding_rgb_manifest_preview_keeps_vivid_colors(tmp_path):
    man_path, db_path, variant_id = _make_onboarding_rgb_project(tmp_path)
    manifest = json.loads(Path(man_path).read_text(encoding="utf-8"))
    page = manifest["pages"][0]
    assert manifest["generated_by"] == "autocarta.onboarding"
    assert manifest["color_mode"] == "RGB"
    assert page["background_info"]["color_mode"] == "RGB"

    res = PE.render_page_preview(
        man_path, db_path, variant_id, page["slug"],
        icc_profile="Original", prewarm=False,
    )
    assert res.get("ok") is True, res
    raw = base64.b64decode(res["image_data_uri"].split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as rendered:
        arr = np.asarray(rendered.convert("RGB"))

    black = np.median(arr[30:90, 20:80].reshape(-1, 3), axis=0)
    orange = np.median(arr[30:90, 120:180].reshape(-1, 3), axis=0)
    assert np.all(black < 10), black
    assert orange[0] > 245, orange
    assert 110 <= orange[1] <= 130, orange
    assert orange[2] < 10, orange


def test_real_zacatlan_bebidas_rgb_preview_ok():
    """Si existe un proyecto compilado de Zacatlán junto al repo, verifica template 1 (Bebidas RGB)."""
    ws = Path(__file__).resolve().parents[2] / "out" / "entrega_zacatlan_v133_2026-11-23" / "_project"
    if not (ws / "data" / "autocarta.sqlite").is_file():
        pytest.skip("Proyecto local de Zacatlán no presente en esta máquina")
    from autocarta.webview_bridge import AutoCartaBridge

    bridge = AutoCartaBridge(workspace_dir=str(ws))
    for icc_arg in (None, "Original", "Coated FOGRA39", "sRGB", "Adobe RGB (1998)"):
        res = bridge.render_preview(1, "Zacatlán", "pag11", False, icc_arg, False)
        assert res.get("ok") is True, (icc_arg, res)
        assert str(res.get("image_data_uri") or "").startswith("data:image/jpeg;base64,")
    # También verificar show_original=True y una página CMYK para descartar regresiones
    res_orig = bridge.render_preview(1, "Zacatlán", "pag11", False, "Original", True)
    assert res_orig.get("ok") is True, res_orig
    res_cmyk = bridge.render_preview(2, "Zacatlán", "pag01", False, "Coated FOGRA39", False)
    assert res_cmyk.get("ok") is True, res_cmyk
