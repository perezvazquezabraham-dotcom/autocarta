"""Pruebas de vista previa para maestros RGB con perfil ICC embebido (v1.3.5).

Evita la regresión ``PyCMSError: cannot build transform`` que ocurría cuando
un fondo compilado provenía de un maestro RGB (p. ej. Carta Bebidas con
Adobe RGB 1998) y ``preview_engine`` convertía los píxeles a CMYK con PIL
conservando el perfil ICC RGB original.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageCms
from pypdf import PdfReader

from autocarta import onboarding as ONB
from autocarta import preview_engine as PE
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE
from autocarta.inspector import fonts_check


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


def _export_font_name() -> str:
    installed = fonts_check.scan_installed_fonts()
    name = next((f.get("postscript") for f in (installed.get("fonts") or [])
                 if f.get("postscript")), None)
    if not name:
        pytest.skip("sin fuentes instaladas para renderizar texto")
    return str(name)


def _save_export_background(path: Path, mode: str = "RGB", embed_icc: bool = True,
                            transparent_left: bool = False) -> bytes:
    rgb = np.zeros((320, 240, 3), dtype=np.uint8)
    rgb[:, 120:, :] = (255, 120, 0)
    if mode == "RGB":
        im = Image.fromarray(rgb, mode="RGB")
    elif mode == "RGBA":
        alpha = np.full((320, 240), 255, dtype=np.uint8)
        if transparent_left:
            alpha[:, :120] = 0
        im = Image.fromarray(np.dstack([rgb, alpha]), mode="RGBA")
    elif mode == "LA":
        alpha = np.full((320, 240), 255, dtype=np.uint8)
        if transparent_left:
            alpha[:, :120] = 0
        im = Image.fromarray(rgb[:, :, 0], mode="L")
        im.putalpha(Image.fromarray(alpha, mode="L"))
    elif mode == "L":
        im = Image.fromarray(rgb[:, :, 0], mode="L")
    else:
        raise ValueError(modo)
    icc = IP.get_srgb_icc_bytes()
    kwargs = {"format": "TIFF", "dpi": (300, 300)}
    if embed_icc:
        kwargs["icc_profile"] = icc
    im.save(str(path), **kwargs)
    return icc


def _make_rgb_export_project(tmp_path: Path, embed_icc: bool = True):
    db_path = str(tmp_path / "catalogo.sqlite")
    repo = CatalogRepository(db_path)
    try:
        brand_id = repo.ensure_brand("MVP", "Mi Viejo Pueblito")
        variant_id = repo.ensure_variant(brand_id, "Zacatlán")
        repo.ensure_menu(variant_id, "bebidas")
        product, _ = repo.get_or_create_product(
            brand_id, "bebidas", "", "menu", "Menu",
        )
        repo.insert_price(product["id"], variant_id, current_price="10", final_price="25")
        repo.conn.commit()
    finally:
        repo.close()

    comp_dir = tmp_path / "compiled" / "bebidas_rgb"
    comp_dir.mkdir(parents=True, exist_ok=True)
    bg_path = comp_dir / "pag1_bg.tif"
    _save_export_background(bg_path, embed_icc=embed_icc)
    text = "MENU $10\r"
    amount_start = text.index("10")
    slot = {
        "slot_key": "price-1", "status": "auto_matched", "page_name": "Pag 1",
        "layer_index": 7, "layer_path": "Pag 1/Menu", "layer_name": "Menu",
        "layer_visible": True, "line_index": 0, "product_id": product["id"],
        "price_label": "default", "token_start": amount_start - 1,
        "token_end": amount_start + 2, "amount_start": amount_start,
        "amount_end": amount_start + 2, "original_token": "$10",
        "original_amount": "10", "prefix": "$", "suffix": "",
        "layer_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "matched_dish_text": "Menu",
    }
    layer = {
        "layer_index": 7, "layer_path": "Pag 1/Menu", "layer_name": "Menu",
        "visible": True, "text": text, "slots": [slot],
        "bbox": {"left": 130, "top": 20, "right": 230, "bottom": 80},
        "transform": [1.0, 0.0, 0.0, 1.0, 130.0, 60.0],
        "style_runs": [{
            "start": 0, "end": len(text), "font_name": _export_font_name(),
            "font_size": 22.0, "leading": 26.0, "tracking": 0,
            "fill_color": {"Type": 1, "Values": [1.0, 0.0, 0.0, 0.0]},
        }],
        "paragraph_runs": [{"start": 0, "end": len(text), "justification": "left"}],
        "calibration": {"first_baseline_dy": 0.0, "size_ratio": 1.0},
        "composite_inpaint": False,
    }
    manifest = {
        "manifest_version": 1, "generated_by": "autocarta.exporter.template_compiler",
        "slug": "rgb_master", "source": "", "width": 240, "height": 320,
        "dpi": 300.0, "color_mode": "RGB", "size_ratio": 1.0,
        "template": {"variant_id": variant_id},
        "pages": [{
            "name": "Pag 1", "slug": "pag1", "background": bg_path.name,
            "background_exists": True,
            "background_info": {"width": 240, "height": 320, "dpi": 300.0,
                                "color_mode": "RGB"},
            "price_layers": [layer],
        }],
    }
    man_path = comp_dir / "manifest.json"
    man_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(man_path), db_path, bg_path


def _assert_cmyk_bundle(report, expected_icc: bytes):
    files = {}
    for entry in report.files:
        files.setdefault(entry["type"], []).append(entry["path"])
    assert len(files["print_pdf"]) == 1
    assert len(files["flat_tiff"]) == 1
    assert len(files["review_jpg"]) == 1
    assert len(files["changes_jpg"]) == 1
    assert Path(files["print_pdf"][0]).name == "rgb_master_imprenta_CMYK.pdf"

    reader = PdfReader(files["print_pdf"][0])
    assert len(reader.pages) == 1
    xobject = reader.pages[0]["/Resources"]["/XObject"]["/Im0"].get_object()
    colorspace = xobject["/ColorSpace"]
    assert str(colorspace[0]) == "/ICCBased"
    icc_object = colorspace[1].get_object()
    assert int(icc_object["/N"]) == 4
    assert icc_object.get_data() == expected_icc
    assert IP.icc_color_space(expected_icc) == "CMYK"

    with Image.open(files["flat_tiff"][0]) as tiff:
        assert tiff.mode == "CMYK"
        assert len(tiff.getbands()) == 4
        assert bytes(tiff.info["icc_profile"]) == expected_icc
        assert tuple(round(float(v)) for v in tiff.info["dpi"]) == (300, 300)
    for path in files["review_jpg"] + files["changes_jpg"]:
        with Image.open(path) as jpg:
            assert jpg.mode == "RGB"
            assert IP.icc_color_space(bytes(jpg.info["icc_profile"])) == "RGB"
    return files["review_jpg"][0]


def _assert_review_pixels(jpg_path: str):
    with Image.open(jpg_path) as im:
        arr = np.asarray(im.convert("RGB"))
    black = np.median(arr[140:260, 20:100].reshape(-1, 3), axis=0)
    orange = np.median(arr[140:260, 140:220].reshape(-1, 3), axis=0)
    text = arr[20:100, 125:235]
    assert int(black.max()) < 25, black
    assert orange[0] > 225 and 90 <= orange[1] <= 150 and orange[2] < 45, orange
    assert int((text.mean(axis=2) < 100).sum()) > 20


def _decode_preview(result: dict) -> np.ndarray:
    assert result.get("ok") is True, result
    raw = base64.b64decode(result["image_data_uri"].split(",", 1)[1])
    return np.asarray(Image.open(io.BytesIO(raw)).convert("RGB"))


@pytest.mark.parametrize(
    "target_profile",
    [None, "US Web Coated (SWOP) v2", "Japan Web Coated"],
)
def test_rgb_master_exports_cmyk_pdf_tiff_and_srgb_jpg(tmp_path, target_profile):
    man_path, db_path, _bg_path = _make_rgb_export_project(tmp_path)
    expected_icc, _ = IP.load_icc_bytes(target_profile or "Coated FOGRA39")
    opts = SE.ExportOptions(
        export_print_pdf=True, export_flat_tiff=True, export_review_jpg=True,
        highlight_changes=True, target_icc_profile=target_profile,
    )
    report = SE.export_from_manifest(man_path, db_path, str(tmp_path / "out"), opts)
    assert report.ok
    assert report.prices_changed == 1
    assert report.icc_final == IP.icc_name(expected_icc)
    assert report.highlight_regions["1"]
    jpg_path = _assert_cmyk_bundle(report, expected_icc)
    _assert_review_pixels(jpg_path)


def test_rgb_master_without_embedded_icc_exports_with_srgb_source(tmp_path):
    man_path, db_path, _bg_path = _make_rgb_export_project(tmp_path, embed_icc=False)
    expected_icc, _ = IP.load_icc_bytes("Coated FOGRA39")
    report = SE.export_from_manifest(
        man_path, db_path, str(tmp_path / "out"), SE.ExportOptions(),
    )
    assert report.ok
    assert "sRGB" in report.icc_source
    jpg_path = _assert_cmyk_bundle(report, expected_icc)
    _assert_review_pixels(jpg_path)


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "LA", "L"])
def test_non_cmyk_disk_backgrounds_export_without_channel_errors(tmp_path, mode):
    man_path, db_path, bg_path = _make_rgb_export_project(tmp_path)
    _save_export_background(
        bg_path, mode=mode, transparent_left=mode in ("RGBA", "LA"),
    )
    expected_icc, _ = IP.load_icc_bytes("Coated FOGRA39")
    report = SE.export_from_manifest(
        man_path, db_path, str(tmp_path / "out"), SE.ExportOptions(),
    )
    assert report.ok
    jpg_path = _assert_cmyk_bundle(report, expected_icc)
    if mode == "RGB":
        _assert_review_pixels(jpg_path)
    elif mode in ("RGBA", "LA"):
        with Image.open(jpg_path) as im:
            left = np.asarray(im.convert("RGB"))[140:260, 20:100]
        assert int(left.min()) > 245


def test_pa_disk_background_composites_alpha_over_white(tmp_path, monkeypatch):
    man_path, db_path, bg_path = _make_rgb_export_project(tmp_path)
    pa = Image.new("P", (240, 320), 0)
    pa.putpalette([0, 0, 0, 255, 120, 0] + [0] * 762)
    pa.paste(1, (120, 0, 240, 320))
    alpha = np.full((320, 240), 255, dtype=np.uint8)
    alpha[:, :120] = 0
    pa.putalpha(Image.fromarray(alpha, mode="L"))
    pa = pa.convert("PA")
    pa.info["icc_profile"] = IP.get_srgb_icc_bytes()
    pa.info["dpi"] = (300, 300)
    original_open = Image.open

    def open_pa(path, *args, **kwargs):
        if os.path.abspath(os.fspath(path)) == os.path.abspath(bg_path):
            return pa
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(SE.Image, "open", open_pa)
    expected_icc, _ = IP.load_icc_bytes("Coated FOGRA39")
    report = SE.export_from_manifest(
        man_path, db_path, str(tmp_path / "out"), SE.ExportOptions(),
    )
    assert report.ok
    jpg_path = _assert_cmyk_bundle(report, expected_icc)
    with Image.open(jpg_path) as im:
        left = np.asarray(im.convert("RGB"))[140:260, 20:100]
    assert int(left.min()) > 245


def test_cached_rgb_background_is_not_mutated_and_preview_survives_export(tmp_path, monkeypatch):
    man_path, db_path, bg_path = _make_rgb_export_project(tmp_path)
    before = _decode_preview(PE.render_page_preview(
        man_path, db_path, 1, "pag1", icc_profile="Original", max_height=320, prewarm=False,
    ))
    with Image.open(bg_path) as im:
        rgb_arr = np.asarray(im.convert("RGB")).copy()
    srgb_icc = IP.get_srgb_icc_bytes()
    bg_key = "rgb-export-%s" % tmp_path.name
    entry = IP.register_memory_background(
        bg_key, str(bg_path), rgb_arr, srgb_icc, 300.0, IP.icc_name(srgb_icc),
    )
    entry.pop("color_mode", None)
    rgb_snapshot = entry["cmyk"].copy()
    manifest = json.loads(Path(man_path).read_text(encoding="utf-8"))
    manifest["pages"][0]["_bg_key"] = bg_key
    Path(man_path).write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    original_convert = IP.rgb_to_cmyk
    conversions = []

    def counted_convert(*args, **kwargs):
        conversions.append(kwargs.get("dst_icc"))
        return original_convert(*args, **kwargs)

    monkeypatch.setattr(IP, "rgb_to_cmyk", counted_convert)
    expected_icc, _ = IP.load_icc_bytes("Coated FOGRA39")
    try:
        first = SE.export_from_manifest(
            man_path, db_path, str(tmp_path / "out1"), SE.ExportOptions(),
        )
        assert first.ok
        assert conversions == [expected_icc]
        digest = IP._profile_digest(expected_icc)
        cached_arr, cached_icc = entry["rgb_to_cmyk_by_dst"][digest]
        assert cached_arr.shape == (320, 240, 4)
        assert cached_icc == expected_icc
        assert entry["cmyk"].shape == (320, 240, 3)
        assert np.array_equal(entry["cmyk"], rgb_snapshot)
        assert entry["icc"] == srgb_icc

        SE._RENDERED_PAGE_CACHE.clear()
        second = SE.export_from_manifest(
            man_path, db_path, str(tmp_path / "out2"), SE.ExportOptions(),
        )
        assert second.ok
        assert conversions == [expected_icc]
        _assert_cmyk_bundle(second, expected_icc)
    finally:
        IP._MEM_BG_CACHE.pop(bg_key, None)

    after = _decode_preview(PE.render_page_preview(
        man_path, db_path, 1, "pag1", icc_profile="Original", max_height=320, prewarm=False,
    ))
    assert np.array_equal(after, before)
    assert int(np.median(after[140:260, 20:100].reshape(-1, 3), axis=0).max()) < 10
    orange = np.median(after[140:260, 140:220].reshape(-1, 3), axis=0)
    assert orange[0] > 245 and 110 <= orange[1] <= 130 and orange[2] < 10


@pytest.mark.parametrize("with_icc", [True, False])
def test_inline_three_channel_background_exports_without_mutation(tmp_path, with_icc):
    man_path, db_path, bg_path = _make_rgb_export_project(tmp_path)
    with Image.open(bg_path) as im:
        rgb_arr = np.asarray(im.convert("RGB")).copy()
    snapshot = rgb_arr.copy()
    manifest = json.loads(Path(man_path).read_text(encoding="utf-8"))
    manifest["pages"][0]["_bg_array"] = rgb_arr
    manifest["pages"][0]["_bg_icc"] = IP.get_srgb_icc_bytes() if with_icc else None
    expected_icc, _ = IP.load_icc_bytes("Coated FOGRA39")
    report = SE.export_from_manifest(
        manifest, db_path, str(tmp_path / "out"), SE.ExportOptions(),
    )
    assert report.ok
    assert np.array_equal(rgb_arr, snapshot)
    jpg_path = _assert_cmyk_bundle(report, expected_icc)
    _assert_review_pixels(jpg_path)


def test_rgb_and_cmyk_style_runs_render_into_four_channel_canvas():
    font_name = _export_font_name()
    arr = np.full((100, 260, 4), 255, dtype=np.uint8)
    text = "O W"
    layer = {
        "layer_index": 1, "new_text": text,
        "bbox": {"left": 10, "top": 10, "right": 250, "bottom": 80},
        "transform": [1.0, 0.0, 0.0, 1.0, 20.0, 55.0],
        "style_runs": [
            {"index": 0, "start": 0, "end": 2, "font_name": font_name, "font_size": 30.0,
             "leading": 36.0, "tracking": 0,
             "fill_color": {"Type": 1, "Values": [1.0, 1.0, 120.0 / 255.0, 0.0]}},
            {"index": 1, "start": 2, "end": 4, "font_name": font_name, "font_size": 30.0,
             "leading": 36.0, "tracking": 0,
             "fill_color": {"Type": 2, "Values": [0.0, 0.0, 0.0, 0.0, 0.0]}},
        ],
        "paragraph_runs": [{"start": 0, "end": 4, "justification": "left"}],
        "replacements": [],
    }
    orange = SE._fill_color_to_cmyk(layer["style_runs"][0]["fill_color"]).astype(np.uint8)
    assert np.array_equal(SE._adapt_color_for_arr(orange, 4), orange)
    SE.render_layer(arr, layer, 1.0)
    assert arr.shape == (100, 260, 4)
    assert int(np.all(arr == orange, axis=2).sum()) > 10
    assert int(np.all(arr == 0, axis=2).sum()) > 10
