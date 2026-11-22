"""Benchmark y verificacion de calidad 300 DPI real (0% perdida de calidad)."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time

import cv2
import numpy as np
import pymupdf
import pytest
from PIL import Image, ImageFile

from autocarta import onboarding
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE

MASTER_COMIDAS = os.path.join(
    r"F:\Descargas\Documentos\03-Auto-Carta\MVP\Zacatlán\Comidas",
    "Carta Comidas 2027 Zacatlán (Impares)-MVP-001.tif",
)
VERIFY_JPG_OUT = os.path.join(
    r"F:\Descargas\Documentos\03-Auto-Carta\autocarta\out\e2e_live_ui",
    "verify_comidas_pag1.jpg",
)


def _clear_all_export_caches(clear_disk: bool = False):
    IP._CMS_TRANSFORM_CACHE.clear()
    IP._CMS_PROFILE_CACHE.clear()
    IP._MEM_BG_CACHE.clear()
    IP._MEM_BG_PATH_INDEX.clear()
    SE._RENDERED_PAGE_CACHE.clear()
    SE._LINE_MASKS_CACHE.clear()
    SE._SEG_BBOX_CACHE.clear()
    SE._GLYPH_ADV_CACHE.clear()
    SE._GLYPH_MASK_CACHE.clear()
    if clear_disk:
        cache_dir = onboarding._persistent_bg_cache_dir()
        if os.path.isdir(cache_dir):
            for fn in os.listdir(cache_dir):
                try:
                    os.remove(os.path.join(cache_dir, fn))
                except OSError:
                    pass


def test_write_report_json_option_and_memory_handoff(tmp_path):
    """write_report_json=False no deja *_export_report.json y soporta _bg_array en RAM."""
    icc_bytes, _ = IP.load_icc_bytes("Coated FOGRA39")
    arr = np.zeros((320, 240, 4), dtype=np.uint8)
    arr[40:280, 30:210] = (20, 40, 60, 10)
    bg_path = str(tmp_path / "dummy_bg.tif")
    Image.fromarray(arr, mode="CMYK").save(bg_path, format="TIFF", dpi=(300, 300), icc_profile=icc_bytes)

    manifest = {
        "source": None,
        "slug": "clean_folder",
        "pages": [{
            "page": "Pag 1",
            "name": "Pag 1",
            "background": bg_path,
            "_bg_array": arr,
            "_bg_icc": icc_bytes,
            "dpi": 300.0,
            "layers": [],
        }],
    }
    out_clean = str(tmp_path / "out_clean")
    opts = SE.ExportOptions(
        export_review_jpg=True,
        highlight_changes=False,
        export_print_pdf=True,
        export_flat_tiff=False,
        write_report_json=False,
        temp_background_dirs=[str(tmp_path)],
    )
    rep = SE.export_manifest(manifest, out_clean, opts)
    assert rep.ok is True
    out_files = sorted(os.listdir(out_clean))
    assert "clean_folder_export_report.json" not in out_files
    assert "clean_folder_Pag_01.jpg" in out_files
    assert "clean_folder_imprenta_CMYK.pdf" in out_files
    with Image.open(os.path.join(out_clean, "clean_folder_Pag_01.jpg")) as jpg:
        assert jpg.size == (240, 320)
        assert jpg.info.get("icc_profile"), "El JPG debe incluir perfil sRGB ICC embebido"


@pytest.mark.slow
@pytest.mark.skipif(not os.path.isfile(MASTER_COMIDAS), reason="Maestro 2.70 GB no disponible")
def test_monster_2_7gb_speed_and_bit_exact_quality(tmp_path):
    """Reto de rendimiento extremo sobre Carta Comidas 2027 Zacatlán (2.70 GB) a 300 DPI reales."""
    orig_safe_read = ImageFile._safe_read
    db_path = str(tmp_path / "zac.sqlite")
    compiled_dir = str(tmp_path / "compiled")

    imp = onboarding.import_new_design_file(
        MASTER_COMIDAS, db_path,
        brand_name="ZAC", category_name="Comidas",
        menu_type="comidas", compiled_root=compiled_dir,
    )
    assert imp["ok"] is True, imp
    assert ImageFile._safe_read is orig_safe_read

    with open(imp["preview_manifest"], encoding="utf-8") as fh:
        base_manifest = json.load(fh)
    base_manifest["compiled_dir"] = os.path.dirname(imp["preview_manifest"])
    assert len(base_manifest["pages"]) == 5

    # 1) Cold 1-page JPG 300 DPI real (~2657x3839)
    _clear_all_export_caches(clear_disk=True)
    m_p1 = json.loads(json.dumps(base_manifest))
    m_p1["pages"] = m_p1["pages"][:1]
    w_jpg_cold = str(tmp_path / "w_jpg_cold")
    out_jpg_cold = str(tmp_path / "out_jpg_cold")

    t0 = time.perf_counter()
    full_m_cold = onboarding.build_fullres_export_manifest(
        m_p1, MASTER_COMIDAS, w_jpg_cold, max_dim=None, fast_jpg=False
    )
    t_manifest_cold = time.perf_counter() - t0
    assert full_m_cold is not None
    assert ImageFile._safe_read is orig_safe_read

    opts_jpg = SE.ExportOptions(
        export_review_jpg=True,
        highlight_changes=False,
        export_print_pdf=False,
        export_flat_tiff=False,
        jpg_quality=92,
        target_icc_profile="Coated FOGRA39",
        temp_background_dirs=[w_jpg_cold],
        write_report_json=False,
    )
    t_exp0 = time.perf_counter()
    rep_jpg_cold = SE.export_from_manifest(full_m_cold, db_path, out_jpg_cold, opts_jpg)
    t_exp_cold = time.perf_counter() - t_exp0
    total_jpg_cold = time.perf_counter() - t0
    assert rep_jpg_cold.ok is True

    jpg_path = rep_jpg_cold.files[0]["path"]
    verify_jpg = str(tmp_path / "verify_comidas_pag1.jpg")
    shutil.copy2(jpg_path, verify_jpg)
    if os.environ.get("AUTOCARTA_WRITE_VERIFY_JPG") == "1":
        os.makedirs(os.path.dirname(VERIFY_JPG_OUT), exist_ok=True)
        shutil.copy2(jpg_path, VERIFY_JPG_OUT)
    assert os.path.isfile(verify_jpg) and os.path.getsize(verify_jpg) > 500_000

    # Verificacion de calidad 300 DPI + sRGB ICC + paridad bit-exacta contra conversion sin cache
    with Image.open(verify_jpg) as v_im:
        assert v_im.size == (2657, 3839), v_im.size
        srgb_icc = v_im.info.get("icc_profile")
        assert srgb_icc and len(srgb_icc) >= 400, "Falta perfil sRGB ICC en JPG"

    # Paridad bit-exacta del array RGB renderizado vs conversion full-frame sin cache
    page_entry = next(iter(SE._RENDERED_PAGE_CACHE.values()))
    arr_final_cmyk = page_entry["arr_final"]
    icc_final_bytes = page_entry["icc_final"]
    cached_rgb_arr = page_entry["rgb_arr"]
    uncached_rgb_im = IP.cmyk_to_srgb(Image.fromarray(arr_final_cmyk, mode="CMYK"), icc_final_bytes)
    uncached_rgb_arr = np.asarray(uncached_rgb_im)
    max_delta = int(np.max(np.abs(cached_rgb_arr.astype(np.int16) - uncached_rgb_arr.astype(np.int16))))
    assert max_delta == 0, f"Delta de color inesperado: {max_delta}"

    # 2) Warm 1-page JPG 300 DPI real (incluso re-renderizando desde cache de fondo)
    SE._RENDERED_PAGE_CACHE.clear()
    w_jpg_warm = str(tmp_path / "w_jpg_warm")
    out_jpg_warm = str(tmp_path / "out_jpg_warm")
    t0 = time.perf_counter()
    full_m_warm = onboarding.build_fullres_export_manifest(
        m_p1, MASTER_COMIDAS, w_jpg_warm, max_dim=None, fast_jpg=False
    )
    opts_jpg_warm = SE.ExportOptions(
        export_review_jpg=True,
        highlight_changes=False,
        export_print_pdf=False,
        export_flat_tiff=False,
        jpg_quality=92,
        target_icc_profile="Coated FOGRA39",
        temp_background_dirs=[w_jpg_warm],
        write_report_json=False,
    )
    rep_jpg_warm = SE.export_from_manifest(full_m_warm, db_path, out_jpg_warm, opts_jpg_warm)
    total_jpg_warm = time.perf_counter() - t0
    assert rep_jpg_warm.ok is True

    # 3) Cold 1-page PDF CMYK 300 DPI real
    _clear_all_export_caches(clear_disk=True)
    w_pdf_cold = str(tmp_path / "w_pdf_cold")
    out_pdf_cold = str(tmp_path / "out_pdf_cold")
    t0 = time.perf_counter()
    full_m_pdf_cold = onboarding.build_fullres_export_manifest(
        m_p1, MASTER_COMIDAS, w_pdf_cold, max_dim=None, fast_jpg=False
    )
    opts_pdf_cold = SE.ExportOptions(
        export_review_jpg=False,
        highlight_changes=False,
        export_print_pdf=True,
        export_flat_tiff=False,
        target_icc_profile="Coated FOGRA39",
        temp_background_dirs=[w_pdf_cold],
        write_report_json=False,
    )
    rep_pdf_cold = SE.export_from_manifest(full_m_pdf_cold, db_path, out_pdf_cold, opts_pdf_cold)
    total_pdf_cold = time.perf_counter() - t0
    assert rep_pdf_cold.ok is True
    pdf_path = rep_pdf_cold.files[0]["path"]
    with pymupdf.open(pdf_path) as doc:
        assert len(doc) == 1
        rect = doc[0].rect
        assert abs(rect.width - 2657 * 72.0 / 300.0) < 0.5
        assert abs(rect.height - 3839 * 72.0 / 300.0) < 0.5

    # 4) Warm 1-page PDF CMYK 300 DPI real
    w_pdf_warm = str(tmp_path / "w_pdf_warm")
    out_pdf_warm = str(tmp_path / "out_pdf_warm")
    t0 = time.perf_counter()
    full_m_pdf_warm = onboarding.build_fullres_export_manifest(
        m_p1, MASTER_COMIDAS, w_pdf_warm, max_dim=None, fast_jpg=False
    )
    opts_pdf_warm = SE.ExportOptions(
        export_review_jpg=False,
        highlight_changes=False,
        export_print_pdf=True,
        export_flat_tiff=False,
        target_icc_profile="Coated FOGRA39",
        temp_background_dirs=[w_pdf_warm],
        write_report_json=False,
    )
    rep_pdf_warm = SE.export_from_manifest(full_m_pdf_warm, db_path, out_pdf_warm, opts_pdf_warm)
    total_pdf_warm = time.perf_counter() - t0
    assert rep_pdf_warm.ok is True

    # 5) 5 paginas completas JPG + PDF CMYK 300 DPI (Cold y Warm)
    _clear_all_export_caches(clear_disk=True)
    m_all = json.loads(json.dumps(base_manifest))
    w_5p_cold = str(tmp_path / "w_5p_cold")
    out_5p_cold = str(tmp_path / "out_5p_cold")
    t0 = time.perf_counter()
    full_5p_cold = onboarding.build_fullres_export_manifest(
        m_all, MASTER_COMIDAS, w_5p_cold, max_dim=None, fast_jpg=False
    )
    opts_5p_cold = SE.ExportOptions(
        export_review_jpg=True,
        highlight_changes=False,
        export_print_pdf=True,
        export_flat_tiff=False,
        target_icc_profile="Coated FOGRA39",
        temp_background_dirs=[w_5p_cold],
        write_report_json=False,
    )
    rep_5p_cold = SE.export_from_manifest(full_5p_cold, db_path, out_5p_cold, opts_5p_cold)
    total_5p_cold = time.perf_counter() - t0
    assert rep_5p_cold.ok is True and rep_5p_cold.pages == 5

    # Warm 5 paginas (re-renderizando las 5 paginas sobre el fondo cacheado en RAM)
    SE._RENDERED_PAGE_CACHE.clear()
    w_5p_warm = str(tmp_path / "w_5p_warm")
    out_5p_warm = str(tmp_path / "out_5p_warm")
    t0 = time.perf_counter()
    full_5p_warm = onboarding.build_fullres_export_manifest(
        m_all, MASTER_COMIDAS, w_5p_warm, max_dim=None, fast_jpg=False
    )
    opts_5p_warm = SE.ExportOptions(
        export_review_jpg=True,
        highlight_changes=False,
        export_print_pdf=True,
        export_flat_tiff=False,
        target_icc_profile="Coated FOGRA39",
        temp_background_dirs=[w_5p_warm],
        write_report_json=False,
    )
    rep_5p_warm = SE.export_from_manifest(full_5p_warm, db_path, out_5p_warm, opts_5p_warm)
    total_5p_warm = time.perf_counter() - t0
    assert rep_5p_warm.ok is True and rep_5p_warm.pages == 5

    print(
        f"\n[BENCHMARK RESULTS 300 DPI (2657x3839)]"
        f"\n  1-page JPG COLD: {total_jpg_cold:.3f}s (manifest={t_manifest_cold:.3f}s, export={t_exp_cold:.3f}s, stages={rep_jpg_cold.timings})"
        f"\n  1-page JPG WARM: {total_jpg_warm:.3f}s (stages={rep_jpg_warm.timings})"
        f"\n  1-page PDF COLD: {total_pdf_cold:.3f}s (stages={rep_pdf_cold.timings})"
        f"\n  1-page PDF WARM: {total_pdf_warm:.3f}s (stages={rep_pdf_warm.timings})"
        f"\n  5-pages JPG+PDF COLD: {total_5p_cold:.3f}s (stages={rep_5p_cold.timings})"
        f"\n  5-pages JPG+PDF WARM (re-render): {total_5p_warm:.3f}s (stages={rep_5p_warm.timings})"
    )

    assert total_jpg_cold < 8.0, f"1-page JPG cold {total_jpg_cold:.3f}s >= 8.0s"
    assert total_jpg_warm < 1.0, f"1-page JPG warm {total_jpg_warm:.3f}s >= 1.0s"
    assert total_pdf_cold < 2.5, f"1-page PDF cold {total_pdf_cold:.3f}s >= 2.5s"
    assert total_pdf_warm < 0.8, f"1-page PDF warm {total_pdf_warm:.3f}s >= 0.8s"
    assert total_5p_warm < 3.0, f"5-pages JPG+PDF warm {total_5p_warm:.3f}s >= 3.0s"
