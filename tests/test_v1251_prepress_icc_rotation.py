"""v1.25.1-D: nombre ICC en print_readiness + DPI real rotado 90°.

PDFs crudos (como los de test_audit_excel_and_print_regressions) con:
  * matriz ``cm`` rotada 90° explícita — el bbox cruza los ejes, así que
    el DPI viejo (pix_w/bbox_w) reportaba 150 en una imagen buena de
    300 DPI y 250 en una mala de 75x1000 DPI (falso positivo);
  * perfil ICC real embebido (/ICCBased): SWOP real ≠ FOGRA39 pedido.
"""
from __future__ import annotations

import pytest

pytest.importorskip("pymupdf")

from autocarta.exporter import icc_profiles as IP  # noqa: E402
from autocarta.exporter.post_validator import _icc_name, validate_pdf_cmyk  # noqa: E402
from autocarta.exporter.print_readiness import (  # noqa: E402
    _pages_with_pypdf,
    evaluate_pdf_print_readiness,
)

_ICC_CACHE: dict[str, bytes] = {}


def _icc_bytes(profile_name: str) -> bytes:
    if profile_name not in _ICC_CACHE:
        data, _label = IP.load_icc_bytes(profile_name)
        _ICC_CACHE[profile_name] = data
    return _ICC_CACHE[profile_name]


def _write_raw_pdf(path, pix_w, pix_h, cm, icc_bytes, page_w_pt, page_h_pt):
    """PDF 1 página, imagen CMYK /ICCBased colocada con matriz ``cm``."""
    import zlib

    comp = zlib.compress(bytes([120, 40, 30, 10]) * (pix_w * pix_h))
    content = ("q %g %g %g %g %g %g cm /Im0 Do Q" % tuple(cm)).encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (f"<< /Type /Page /Parent 2 0 R "
         f"/MediaBox [0 0 {page_w_pt:g} {page_h_pt:g}] "
         f"/Resources << /XObject << /Im0 4 0 R >> >> /Contents 5 0 R >>").encode(),
        (f"<< /Type /XObject /Subtype /Image /Width {pix_w} "
         f"/Height {pix_h} /ColorSpace [/ICCBased 6 0 R] "
         f"/BitsPerComponent 8 /Filter /FlateDecode /Length {len(comp)} >>\nstream\n").encode()
        + comp + b"\nendstream",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
        f"<< /N 4 /Length {len(icc_bytes)} >>\nstream\n".encode()
        + icc_bytes + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for num, obj in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{num} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    path.write_bytes(bytes(out))
    return path


def _fogra39_pdf(path):
    """600x300 px a 300x300 DPI sin rotar, con FOGRA39 real embebido."""
    return _write_raw_pdf(path, 600, 300, (144, 0, 0, 72, 10, 10),
                          _icc_bytes("Coated FOGRA39"), 288, 288)


# --------------------------------------------------------------------------- #
# Rotación 90°: el DPI sale de la matriz, no del bbox
# --------------------------------------------------------------------------- #
def test_rotated_90_300dpi_aprueba_en_ambos(tmp_path):
    # 600x300 px: eje X = 144 pt (2"), eje Y = 72 pt (1") -> 300x300 DPI.
    # Rotado, el bbox mide 72x144 pt: el cálculo viejo daba 150 DPI.
    pdf = _write_raw_pdf(
        tmp_path / "rot300.pdf", 600, 300, (0, 144, 72, 0, 10, 10),
        _icc_bytes("Coated FOGRA39"), 288, 288)

    pr = evaluate_pdf_print_readiness(pdf, min_dpi=250, expected_icc="FOGRA39")
    assert pr["tier"] == "print_ready", pr
    assert pr["pages"][0]["effective_dpi"] == pytest.approx(300.0, abs=0.5)

    pv = validate_pdf_cmyk(str(pdf), 1, expected_dpi=300.0,
                           expected_icc_contains="FOGRA39")
    assert pv["ok"] is True, pv
    assert pv["min_effective_dpi"] == pytest.approx(300.0, abs=0.5)

    # El fallback pypdf (matriz cm) calcula lo mismo sin fitz.
    pages = _pages_with_pypdf(pdf, 250.0, "FOGRA39")
    assert pages[0]["ok"] is True, pages
    assert pages[0]["effective_dpi"] == pytest.approx(300.0, abs=0.5)


def test_rotated_90_75x1000dpi_rechaza_en_ambos(tmp_path):
    # 300x1000 px: eje X = 288 pt (4") a 75 DPI, eje Y = 72 pt (1") a
    # 1000 DPI. Rotado, el bbox mide 72x288 pt: el cálculo viejo daba
    # min(300/1, 1000/4) = 250 DPI y aprobaba (falso positivo).
    pdf = _write_raw_pdf(
        tmp_path / "rot75.pdf", 300, 1000, (0, 288, 72, 0, 10, 10),
        _icc_bytes("Coated FOGRA39"), 360, 360)

    pr = evaluate_pdf_print_readiness(pdf, min_dpi=250, expected_icc="FOGRA39")
    assert pr["tier"] == "review_only", pr
    assert pr["pages"][0]["effective_dpi"] == pytest.approx(75.0, abs=0.5)

    pv = validate_pdf_cmyk(str(pdf), 1, expected_dpi=300.0,
                           expected_icc_contains="FOGRA39")
    assert pv["ok"] is False, pv
    assert pv["min_effective_dpi"] == pytest.approx(75.0, abs=0.5)

    pages = _pages_with_pypdf(pdf, 250.0, "FOGRA39")
    assert pages[0]["ok"] is False, pages
    assert pages[0]["effective_dpi"] == pytest.approx(75.0, abs=0.5)


# --------------------------------------------------------------------------- #
# Nombre del perfil ICC embebido
# --------------------------------------------------------------------------- #
def test_swop_embebido_no_aprueba_cuando_se_pide_fogra39(tmp_path):
    swop = _icc_bytes("US Web Coated (SWOP) v2")
    assert "SWOP" in _icc_name(swop)  # sanidad del fixture
    pdf = _write_raw_pdf(tmp_path / "swop.pdf", 600, 300,
                         (144, 0, 0, 72, 10, 10), swop, 288, 288)

    pr = evaluate_pdf_print_readiness(pdf, min_dpi=250, expected_icc="FOGRA39")
    # Sanidad: CMYK y DPI sí cumplen; lo que falla es el nombre del perfil.
    assert pr["pages"][0]["is_cmyk"] is True
    assert pr["pages"][0]["effective_dpi"] == pytest.approx(300.0, abs=0.5)
    assert pr["pages"][0]["icc_mismatch"] is True
    assert "SWOP" in pr["pages"][0]["icc_name"]
    assert pr["tier"] == "review_only", pr
    issue = pr["failing_pages"][0]["issue"]
    assert "ICC" in issue and "FOGRA39" in issue

    pv = validate_pdf_cmyk(str(pdf), 1, expected_dpi=300.0,
                           expected_icc_contains="FOGRA39")
    assert pv["ok"] is False, pv
    assert any("ICC" in e for e in pv["errors"]), pv


def test_fogra39_real_aprueba_cuando_se_pide_fogra39(tmp_path):
    fogra = _icc_bytes("Coated FOGRA39")
    assert "FOGRA39" in _icc_name(fogra)  # sanidad del fixture
    pdf = _fogra39_pdf(tmp_path / "fogra.pdf")

    pr = evaluate_pdf_print_readiness(pdf, min_dpi=250, expected_icc="FOGRA39")
    assert pr["tier"] == "print_ready", pr
    assert pr["pages"][0]["icc_mismatch"] is False

    # El nombre completo también coincide con el token distintivo.
    pr_full = evaluate_pdf_print_readiness(
        pdf, min_dpi=250, expected_icc="Coated FOGRA39")
    assert pr_full["tier"] == "print_ready", pr_full

    pv = validate_pdf_cmyk(str(pdf), 1, expected_dpi=300.0,
                           expected_icc_contains="FOGRA39")
    assert pv["ok"] is True, pv
