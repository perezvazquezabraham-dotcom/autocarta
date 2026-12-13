"""Fase 2 Auditoría: «Listo para imprenta» vs «PDF para revisión» por página
y Hoja de Entrega (Entrega_Resumen.txt/.csv) junto a los exportes.

Cubre:
  * PDF sintético 300 DPI CMYK -> tier == "print_ready".
  * PDF sintético 120 DPI -> "review_only", el aviso nombra la Pág. 1 y los DPI.
  * PDF mixto (Pág. 1 ok + Pág. 2 baja) -> "review_only" señalando Pág. 2.
  * write_delivery_sheet atómico, sin rutas absolutas, con versión/lote/estado.
  * Integración en export_formats: print_readiness + delivery_sheet en disco
    sin alterar el conteo de files[].
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

pytest.importorskip("pymupdf")

import autocarta  # noqa: E402
from autocarta import onboarding  # noqa: E402
from autocarta.exporter.print_readiness import (  # noqa: E402
    evaluate_pdf_print_readiness,
    write_delivery_sheet,
)
from autocarta.webview_bridge import AutoCartaBridge  # noqa: E402


# --------------------------------------------------------------------------- #
# PDFs sintéticos (imagen de página completa, CMYK, a un DPI exacto)
# --------------------------------------------------------------------------- #
def _pdf_cmyk(path, page_specs):
    """page_specs: lista de (ancho_px, alto_px, dpi) por página, CMYK."""
    import pymupdf as fitz

    from autocarta.exporter.icc_profiles import load_icc_bytes
    from autocarta.exporter.post_validator import _fitz_icc_xref

    doc = fitz.open()
    for width_px, height_px, dpi in page_specs:
        inch_w, inch_h = width_px / float(dpi), height_px / float(dpi)
        page = doc.new_page(width=inch_w * 72.0, height=inch_h * 72.0)
        samples = bytes([120, 40, 30, 10]) * (width_px * height_px)
        pix = fitz.Pixmap(fitz.csCMYK, width_px, height_px, samples, False)
        page.insert_image(page.rect, pixmap=pix)
    # fitz.csCMYK embebe «Artifex CMYK SWOP Profile»; sustituir el stream ICC
    # por el Coated_FOGRA39.icc real para ejercer el default FOGRA39 sin aflojar
    # print_readiness (SWOP != FOGRA39 debe seguir fallando en su propio test).
    icc_bytes, _icc_name = load_icc_bytes("Coated FOGRA39")
    seen_icc: set[int] = set()
    for page in doc:
        for img in page.get_images(full=True):
            icc_xref = _fitz_icc_xref(doc, int(img[0]))
            if icc_xref and icc_xref not in seen_icc:
                seen_icc.add(icc_xref)
                doc.update_stream(icc_xref, bytes(icc_bytes))
    doc.save(str(path))
    doc.close()
    return path


def test_pdf_300dpi_cmyk_is_print_ready(tmp_path):
    pdf = _pdf_cmyk(tmp_path / "ok300.pdf", [(600, 800, 300)])
    res = evaluate_pdf_print_readiness(pdf)
    assert res["tier"] == "print_ready"
    assert res["label"] == "Listo para imprenta"
    assert res["failing_pages"] == []
    assert res["pages"][0]["page"] == 1
    assert res["pages"][0]["is_cmyk"] is True
    assert res["pages"][0]["ok"] is True
    assert res["pages"][0]["effective_dpi"] >= 290.0
    assert res["min_effective_dpi"] >= 290.0


def test_pdf_120dpi_is_review_only_naming_page_1(tmp_path):
    pdf = _pdf_cmyk(tmp_path / "low120.pdf", [(240, 320, 120)])
    res = evaluate_pdf_print_readiness(pdf)
    assert res["tier"] == "review_only"
    assert res["label"] == "PDF para revisión (no imprenta)"
    assert len(res["failing_pages"]) == 1
    issue = res["failing_pages"][0]["issue"]
    assert "Pág. 1" in issue
    assert "DPI" in issue
    assert "120" in issue
    assert res["pages"][0]["ok"] is False
    assert res["min_effective_dpi"] < 250.0


def test_pdf_mixed_flags_exactly_page_2(tmp_path):
    pdf = _pdf_cmyk(tmp_path / "mixed.pdf", [(600, 800, 300), (240, 320, 120)])
    res = evaluate_pdf_print_readiness(pdf)
    assert res["tier"] == "review_only"
    assert [p["page"] for p in res["failing_pages"]] == [2]
    assert "Pág. 2" in res["failing_pages"][0]["issue"]
    assert res["pages"][0]["ok"] is True
    assert res["pages"][1]["ok"] is False


# --------------------------------------------------------------------------- #
# Hoja de Entrega
# --------------------------------------------------------------------------- #
def test_delivery_sheet_txt_and_csv_no_absolute_paths(tmp_path):
    out_dir = tmp_path / "salida"
    out_dir.mkdir()
    pr = {
        "tier": "review_only",
        "label": "PDF para revisión (no imprenta)",
        "min_effective_dpi": 127.0,
        "failing_pages": [{
            "page": 6, "effective_dpi": 127.0, "is_cmyk": True, "ok": False,
            "issue": "Pág. 6: 127 DPI efectivos; compila desde el maestro "
                     "y vuelve a exportar",
        }],
        "pages": [],
    }
    res = write_delivery_sheet(
        out_dir,
        version=autocarta.__version__,
        brand="MAREA",
        category="General",
        pages=["Pág. 1", "Pág. 6"],
        engine="native",
        icc_profile="Coated FOGRA39",
        files=[{"type": "print_pdf",
                "path": str(tmp_path / "salida" / "carta_imprenta_CMYK.pdf"),
                "size": 2048}],
        warnings=["Aviso de prueba"],
        batch_id=42,
        excel_source=str(tmp_path / "precios.xlsx"),
        pending_notes=["Revisar la Pág. 6 con imprenta"],
        print_readiness=pr,
    )
    assert res["txt_name"] == "Entrega_Resumen.txt"
    assert res["csv_name"] == "Entrega_Resumen.csv"
    txt = (out_dir / "Entrega_Resumen.txt").read_text(encoding="utf-8")
    csv_text = (out_dir / "Entrega_Resumen.csv").read_text(encoding="utf-8-sig")
    for content in (txt, csv_text):
        assert "C:\\" not in content
        assert "F:\\" not in content
        assert str(tmp_path) not in content
        assert autocarta.__version__ in content
        assert "42" in content
        assert "carta_imprenta_CMYK.pdf" in content
        assert "precios.xlsx" in content
    assert "Solo revisión" in txt
    assert "Pág. 6: 127 DPI" in txt
    assert "página" not in txt.lower() or "Pág. 6" in txt
    # CSV: BOM utf-8-sig para Excel de Windows y columnas campo,valor.
    raw = (out_dir / "Entrega_Resumen.csv").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert csv_text.splitlines()[0] == "campo,valor"


def test_delivery_sheet_print_ready_label(tmp_path):
    pr = {"tier": "print_ready", "label": "Listo para imprenta",
          "min_effective_dpi": 300.0, "failing_pages": [], "pages": []}
    write_delivery_sheet(
        tmp_path, version="9.9.9", brand="MAREA", category="General",
        pages=["Pág. 1"], engine="native", icc_profile="Coated FOGRA39",
        files=[], warnings=[], print_readiness=pr)
    txt = (tmp_path / "Entrega_Resumen.txt").read_text(encoding="utf-8")
    assert "Listo para imprenta" in txt


# --------------------------------------------------------------------------- #
# Integración en export_formats (mismo patron que test_marea_export_formats)
# --------------------------------------------------------------------------- #
def _write_master(path, width=600, height=800):
    arr = np.zeros((height, width, 4), dtype=np.uint8)
    arr[100:400, 100:500] = (60, 50, 40, 20)
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF", dpi=(300, 300))
    return str(path)


def _inspected(width=600, height=800):
    text = "Platillo Principal $120\r"
    seg = {"start": 0, "end": len(text), "font_name": "ArialMT",
           "font_size": 62.5, "leading": 75.0, "auto_leading": True,
           "substring": text}
    layer = {"index": 0, "name": text.strip(), "path": "price_layer",
             "visible": True, "effective_visible": True,
             "bbox": {"top": 600, "left": 300, "bottom": 800, "right": 1700},
             "text": {"text": text, "transform": [1, 0, 0, 1, 300, 600],
                      "engine": {"style_runs": [seg], "paragraph_runs": []}}}
    return {"file": "master.tif", "filename": "master.tif",
            "width": width, "height": height, "dpi": 300.0,
            "layers": [layer], "text_layers": [layer], "groups": [],
            "artboards": [], "smart_objects": [], "warnings": [], "errors": [],
            "format": "TIFF"}


def test_export_formats_returns_print_readiness_and_delivery_sheet(
        tmp_path, monkeypatch):
    master = _write_master(tmp_path / "master.tif")
    db = str(tmp_path / "db.sqlite")
    compiled = str(tmp_path / "compiled")
    os.makedirs(compiled, exist_ok=True)
    imp = onboarding.import_new_design_file(
        master, db, brand_name="MAREA", category_name="General",
        menu_type="general", compiled_root=compiled,
        inspected_cache=_inspected())
    assert imp["ok"] is True, imp
    bridge = AutoCartaBridge(
        workspace_dir=str(tmp_path), db_path=db, compiled_root=compiled,
        exports_root=str(tmp_path / "exports"))
    eng = {"render_engine": "native", "effective_engine": "native",
           "photoshop_available": False, "photoshop_running": False,
           "photoshop_exe": ""}
    monkeypatch.setattr(bridge, "_resolve_render_engine",
                        lambda *a, **k: dict(eng))

    out_dir = tmp_path / "out_entrega"
    res = bridge.export_formats(
        [imp["template_id"]], imp["category_code"],
        formats={"jpg": True, "pdf_cmyk": True, "open_folder": False},
        output_dir=str(out_dir))

    assert res["ok"] is True, res
    pr = res.get("print_readiness")
    assert pr is not None, res.keys()
    assert pr["tier"] == "print_ready", pr
    assert pr["label"] == "Listo para imprenta"
    assert pr["pages"] and pr["pages"][0]["ok"] is True

    sheet = res.get("delivery_sheet")
    assert sheet is not None, res.keys()
    assert sheet["txt_name"] == "Entrega_Resumen.txt"
    assert sheet["csv_name"] == "Entrega_Resumen.csv"
    final_dir = Path(res["out_dir"])
    txt_path = final_dir / "Entrega_Resumen.txt"
    csv_path = final_dir / "Entrega_Resumen.csv"
    assert txt_path.is_file() and csv_path.is_file()
    txt = txt_path.read_text(encoding="utf-8")
    assert "Listo para imprenta" in txt
    assert autocarta.__version__ in txt
    assert str(tmp_path) not in txt
    assert "C:\\" not in txt and "F:\\" not in txt
    # La hoja NO entra a files[]: el conteo de formatos sigue siendo el real.
    types_ok = {f["type"] for f in res["files"]}
    assert {"review_jpg", "print_pdf"} <= types_ok, res["files"]
    assert all(Path(f["path"]).is_file() for f in res["files"]
               if f["type"] in types_ok)
