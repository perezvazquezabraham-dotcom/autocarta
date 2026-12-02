"""Preimprenta real en PDF CMYK: sangrado, marcas, /Info y compresion JPEG.

Verifica cajas PDF (Trim/Bleed/Media) al milimetro, marcas de corte/registro
en negro de registro (1 1 1 1 K), slug de datos, OutputIntents PDF/X,
determinismo SHA-256 y que el CMYK JPEG no salga invertido.
"""
from __future__ import annotations

import hashlib

import numpy as np
import pytest
from PIL import Image

from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE

MM = 72.0 / 25.4  # 1 mm en puntos


def _cmyk_gradient(w: int = 300, h: int = 200) -> np.ndarray:
    """Degradado CMYK colorido y claro (K bajo) para verificar color y no invertir."""
    x = np.linspace(0, 255, w)
    y = np.linspace(0, 255, h)
    xg = np.tile(x, (h, 1))
    yg = np.tile(y[:, None], (1, w))
    arr = np.empty((h, w, 4), dtype=np.uint8)
    arr[..., 0] = xg.astype(np.uint8)
    arr[..., 1] = yg.astype(np.uint8)
    arr[..., 2] = (xg / 2 + 40).astype(np.uint8)
    arr[..., 3] = (xg / 8 + yg / 10).astype(np.uint8)
    return arr


@pytest.fixture(scope="module")
def icc() -> bytes:
    return IP.load_icc_bytes("Coated FOGRA39")[0]


def _render(path, zoom: float = 1.0) -> np.ndarray:
    import fitz

    doc = fitz.open(str(path))
    pm = doc[0].get_pixmap(matrix=fitz.Matrix(zoom, zoom),
                           colorspace=fitz.csRGB, alpha=False)
    img = np.frombuffer(pm.samples, dtype=np.uint8).reshape(pm.height, pm.width, 3)
    doc.close()
    return img.copy()


def test_default_pdf_boxes_and_determinism(tmp_path, icc):
    arr = _cmyk_gradient()
    a, b = tmp_path / "a.pdf", tmp_path / "b.pdf"
    SE.build_cmyk_pdf(str(a), [(arr, 300.0)], [icc])
    SE.build_cmyk_pdf(str(b), [(arr, 300.0)], [icc])
    assert hashlib.sha256(a.read_bytes()).digest() == hashlib.sha256(b.read_bytes()).digest()

    import fitz

    page = fitz.open(str(a))[0]
    for key in ("mediabox", "cropbox", "bleedbox", "trimbox"):
        rect = getattr(page, key)
        assert abs(rect.x0) < 0.01 and abs(rect.y0) < 0.01
        assert abs(rect.width - 72.0) < 0.01
        assert abs(rect.height - 48.0) < 0.01


def test_extend_bleed_marks_and_output_intent(tmp_path, icc):
    arr = _cmyk_gradient()
    plain = tmp_path / "plain.pdf"
    marked = tmp_path / "marked.pdf"
    SE.build_cmyk_pdf(str(plain), [(arr, 300.0)], [icc])
    SE.build_cmyk_pdf(str(marked), [(arr, 300.0)], [icc], pdf_options={
        "bleed_mm": 3.0, "bleed_mode": "extend", "crop_marks": True,
        "registration_marks": True, "page_info": True,
    }, doc_title="Carta Prueba")

    import fitz

    doc = fitz.open(str(marked))
    page = doc[0]
    art_w, art_h = 72.0, 48.0
    bleed_pt, slug_pt = 3.0 * MM, 10.0 * MM
    media, bleed, trim = page.mediabox, page.bleedbox, page.trimbox

    assert abs(media.width - (art_w + 2 * bleed_pt + 2 * slug_pt)) < 0.1
    assert abs(media.height - (art_h + 2 * bleed_pt + 2 * slug_pt)) < 0.1
    assert abs(bleed.width - (art_w + 2 * bleed_pt)) < 0.1
    assert abs(trim.width - art_w) < 0.1 and abs(trim.height - art_h) < 0.1
    # MediaBox > BleedBox > TrimBox (margen creciente hacia fuera)
    assert media.x0 < bleed.x0 < trim.x0
    assert media.y0 < bleed.y0 < trim.y0
    assert media.x1 > bleed.x1 > trim.x1
    assert media.y1 > bleed.y1 > trim.y1
    assert abs((trim.x0 - bleed.x0) - bleed_pt) < 0.1
    assert abs((bleed.x0 - media.x0) - slug_pt) < 0.1

    # PDF/X: OutputIntents en el catalogo y perfil ICC destino declarado
    kind, value = doc.xref_get_key(doc.pdf_catalog(), "OutputIntents")
    assert kind == "array" and "GTS_PDFX" in value
    raw = marked.read_bytes()
    assert b"/OutputIntents" in raw and b"/GTS_PDFX" in raw
    assert b"/Producer (AutoCarta)" in raw

    # Marcas vectoriales visibles en el margen exterior...
    img = _render(marked, zoom=2.0)
    left = img[:, :int(round(10.0 * MM * 2))]
    assert left.min() < 60, "sin tinta oscura de marcas en el margen"
    assert int((left.max(axis=2) < 140).sum()) > 20

    # ...y el arte central queda intacto (mismo render que el PDF sin marcas)
    off = int(round((slug_pt + bleed_pt) * 2))
    art = img[off:off + int(round(art_h * 2)), off:off + int(round(art_w * 2))]
    ref = _render(plain, zoom=2.0)[:art.shape[0], :art.shape[1]]
    assert float(np.mean(np.abs(art.astype(int) - ref.astype(int)))) < 4.0


def test_included_bleed_insets_trim_box(tmp_path, icc):
    arr = _cmyk_gradient()
    pdf = tmp_path / "included.pdf"
    SE.build_cmyk_pdf(str(pdf), [(arr, 300.0)], [icc], pdf_options={
        "bleed_mm": 3.0, "bleed_mode": "included", "crop_marks": True,
    })

    import fitz

    page = fitz.open(str(pdf))[0]
    bleed_pt = 3.0 * MM
    assert abs(page.bleedbox.width - 72.0) < 0.1
    assert abs(page.trimbox.width - (72.0 - 2 * bleed_pt)) < 0.1
    assert abs(page.trimbox.height - (48.0 - 2 * bleed_pt)) < 0.1
    assert abs((page.trimbox.x0 - page.bleedbox.x0) - bleed_pt) < 0.1
    assert page.trimbox.x1 < page.bleedbox.x1 < page.mediabox.x1


def test_jpeg_compression_keeps_cmyk_colors(tmp_path, icc):
    arr = _cmyk_gradient()
    flate = tmp_path / "flate.pdf"
    jpeg = tmp_path / "jpeg.pdf"
    SE.build_cmyk_pdf(str(flate), [(arr, 300.0)], [icc],
                      pdf_options={"compression": "flate"})
    SE.build_cmyk_pdf(str(jpeg), [(arr, 300.0)], [icc],
                      pdf_options={"compression": "jpeg"})
    assert jpeg.stat().st_size < flate.stat().st_size
    diff = np.abs(_render(flate).astype(int) - _render(jpeg).astype(int))
    # Si el CMYK JPEG saliera invertido el diff medio rondaria 200, no < 4.
    assert float(diff.mean()) < 4.0
    raw = jpeg.read_bytes()
    assert b"/DCTDecode" in raw
    assert b"1 0 1 0 1 0 1 0" in raw  # /Decode: Pillow escribe CMYK Adobe invertido


def test_export_manifest_per_page_pdf_with_marks(tmp_path, icc):
    src = tmp_path / "src"
    src.mkdir()
    out = tmp_path / "out"
    rgb = np.zeros((200, 300, 3), dtype=np.uint8)
    rgb[..., 0], rgb[..., 1], rgb[..., 2] = 200, 120, 40
    bg = src / "bg.tif"
    Image.fromarray(rgb, "RGB").save(str(bg), format="TIFF", dpi=(300, 300))
    manifest = {
        "source": str(bg), "slug": "prepress", "pages": [
            {"background": str(bg), "dpi": 300.0, "layers": []},
            {"background": str(bg), "dpi": 300.0, "layers": []},
        ],
    }
    opts = SE.ExportOptions(export_review_jpg=False, highlight_changes=False,
                            export_print_pdf=True, per_page_pdf=True,
                            export_flat_tiff=False, write_report_json=False)
    report = SE.export_manifest(manifest, str(out), opts, pdf_options={
        "bleed_mm": 3.0, "crop_marks": True, "registration_marks": True,
        "page_info": True}, doc_title="Carta Prueba")

    pdfs = [f for f in report.files if f["type"].startswith("print_pdf")]
    assert len(pdfs) == 3  # 1 multipagina + 2 por pagina
    import fitz

    for entry in pdfs:
        doc = fitz.open(entry["path"])
        assert len(doc) == (2 if entry["type"] == "print_pdf" else 1)
        page = doc[0]
        assert page.mediabox.x0 < page.bleedbox.x0 < page.trimbox.x0
        assert abs(page.trimbox.width - 72.0) < 0.1
        assert b"/GTS_PDFX" in open(entry["path"], "rb").read()
