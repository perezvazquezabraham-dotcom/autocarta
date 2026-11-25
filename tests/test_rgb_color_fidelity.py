"""Fidelidad de color en maestros RGB: sin round-trip por CMYK.

Los maestros RGB (Adobe RGB 1998) se guardaban pasando por FOGRA39 CMYK y de
vuelta a sRGB, lo que deslavaba la saturacion. Ahora el TIFF de fondo queda en
mode "RGB" y la vista previa "Original" convierte RGB->sRGB directamente.
"""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from autocarta import preview_engine as PE
from autocarta.blueprint.store import BlueprintStore
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import native_compositor as NC
from autocarta.inspector import fonts_check

COBALT = (20, 95, 220)


def _rgb_canvas(h: int = 240, w: int = 260) -> np.ndarray:
    arr = np.empty((h, w, 3), dtype=np.uint8)
    arr[:, :] = COBALT
    return arr


def _installed_font_name() -> str:
    installed = fonts_check.scan_installed_fonts()
    names = sorted({f.get("postscript") for f in installed.get("fonts") or []
                    if f.get("postscript")})
    if "ArialMT" in names:
        return "ArialMT"
    return names[0] if names else "ArialMT"


def _price_layer(font_name: str) -> dict:
    text = "$25\r"
    return {
        "layer_index": 50,
        "layer_path": "Pag 1/price",
        "layer_name": "price",
        "visible": True,
        "text": text,
        "style_runs": [{
            "start": 0, "end": len(text), "font_name": font_name, "font_size": 22,
            "tracking": 0, "leading": 26,
            "fill_color": {"Values": [0, 0.0, 0.0, 0.0, 1.0]},
        }],
        "paragraph_runs": [{"start": 0, "end": len(text), "justification_code": 0}],
        "bbox": {"top": 20, "bottom": 90, "left": 20, "right": 200},
        "transform": [1.0, 0.0, 0.0, 1.0, 20.0, 40.0],
        "calibration": {"first_baseline_dy": 25.0, "baseline_deltas": [],
                        "rendered_lines": 1, "size_ratio": 1.0},
        "composite_inpaint": False,
    }


def _save_manifest(tmp_path: Path, bg_name: str, font_name: str) -> tuple[str, str, int]:
    db_path = tmp_path / "data" / "autocarta.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    BlueprintStore(str(db_path)).close()

    variant_id = 1
    manifest = {
        "generated_by": "autocarta.exporter.native_compositor",
        "template": {"id": 1, "variant_id": variant_id},
        "width": 260, "height": 240, "size_ratio": 1.0, "source": "",
        "pages": [{
            "slug": "pag1", "name": "Pag 1",
            "background": bg_name, "background_path": bg_name,
            "shared_background": False,
            "background_info": {"dpi": 300, "width": 260, "height": 240,
                                "preview_scale": 1.0, "color_mode": "RGB"},
            "price_layers": [_price_layer(font_name)],
        }],
    }
    man_path = tmp_path / "manifest.json"
    man_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return str(man_path), str(db_path), variant_id


def _render_rgb(man_path: str, db_path: str, variant_id: int, icc_arg: str) -> np.ndarray:
    res = PE.render_page_preview(
        man_path, db_path, variant_id, "pag1",
        icc_profile=icc_arg, prewarm=False, show_original=True,
    )
    assert res.get("ok") is True, res.get("error")
    raw = base64.b64decode(res["image_data_uri"].split(",", 1)[1])
    return np.asarray(Image.open(io.BytesIO(raw)).convert("RGB")).astype(np.int16)


def test_rgb_patch_to_srgb_converts_non_srgb_rgb_directly():
    arr = np.empty((6, 6, 3), dtype=np.uint8)
    arr[:, :] = COBALT
    srgb = IP.get_srgb_icc_bytes()

    # Perfil RGB distinto de sRGB (mismo espacio, ID alterado) para forzar la rama directa.
    other = bytearray(srgb)
    other[84] ^= 0xFF
    other = bytes(other)
    assert IP.icc_color_space(other) == "RGB"
    assert not IP.same_profile(other, srgb)

    direct = IP.rgb_patch_to_srgb_array(arr, other, None)
    assert direct.shape == arr.shape
    assert np.abs(direct.astype(np.int16) - arr.astype(np.int16)).max() <= 2

    identity = IP.rgb_patch_to_srgb_array(arr, None, None)
    assert np.array_equal(identity, arr)


def test_save_cmyk_tiff_rgb_stays_rgb_and_keeps_icc(tmp_path):
    arr = _rgb_canvas()
    bg_path = tmp_path / "pag1_bg_cmyk.tif"
    NC.save_cmyk_tiff(arr, str(bg_path), color_mode="RGB", dpi=300.0, icc_profile=None)
    with Image.open(str(bg_path)) as im:
        assert im.mode == "RGB"
        assert im.info.get("icc_profile")

    tagged = tmp_path / "pag1_bg_tagged.tif"
    srgb_icc = IP.get_srgb_icc_bytes()
    NC.save_cmyk_tiff(arr, str(tagged), color_mode="RGB", dpi=300.0, icc_profile=srgb_icc)
    with Image.open(str(tagged)) as im:
        assert im.mode == "RGB"
        assert IP.icc_color_space(bytes(im.info.get("icc_profile") or b"")) == "RGB"


def test_rgb_preview_keeps_cobalt_saturation_and_paints_price(tmp_path):
    font_name = _installed_font_name()
    arr = _rgb_canvas()
    bg_name = "pag1_bg_cmyk.tif"
    NC.save_cmyk_tiff(arr, str(tmp_path / bg_name), color_mode="RGB", dpi=300.0, icc_profile=None)
    man_path, db_path, variant_id = _save_manifest(tmp_path, bg_name, font_name)

    img = _render_rgb(man_path, db_path, variant_id, "Original")

    bg_patch = img[190:240, :]
    mean_r = float(bg_patch[..., 0].mean())
    mean_b = float(bg_patch[..., 2].mean())
    assert mean_b - mean_r > 160, (mean_b, mean_r)

    bg_color = np.median(img[0:10, 0:10].reshape(-1, 3), axis=0)
    patch = img[20:100, 10:210]
    ink = np.abs(patch - bg_color).max(axis=2) > 30
    assert int(ink.sum()) >= 15, "el precio quedo invisible sobre el lienzo RGB"


def test_rgb_preview_soft_proof_cmyk_does_not_error(tmp_path):
    font_name = _installed_font_name()
    arr = _rgb_canvas()
    bg_name = "pag1_bg_cmyk.tif"
    NC.save_cmyk_tiff(arr, str(tmp_path / bg_name), color_mode="RGB", dpi=300.0, icc_profile=None)
    man_path, db_path, variant_id = _save_manifest(tmp_path, bg_name, font_name)

    img = _render_rgb(man_path, db_path, variant_id, "fogra39")
    assert img.shape[2] == 3
    assert int(img.max()) > 0
