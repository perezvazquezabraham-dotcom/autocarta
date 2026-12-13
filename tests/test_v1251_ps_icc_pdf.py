"""v1.25.1-A: PDF de Photoshop con ICC destino real (FOGRA39 por defecto).

Bug (Marea.tif, Photoshop 2024 real): con el ICC por defecto de la app
(``Coated FOGRA39``) PS genero un PDF con imagenes ``/DeviceCMYK`` sin objeto
``/ICCBased`` (maestro sin perfil o perfil no instalado en PS con ese nombre)
y ``validate_pdf_cmyk`` abortaba toda la entrega. La defensa vive en
``photoshop_exporter.embed_icc_in_devicecmyk_pdf`` (+ perfil destino en la
copia JSX de ``batch_update.jsx``).

Ejecutar:
    python -m pytest tests/test_v1251_ps_icc_pdf.py -q
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import zlib
from pathlib import Path

import pytest

from autocarta.exporter import photoshop_exporter as PE
from autocarta.exporter.post_validator import validate_pdf_cmyk
from autocarta.exporter.print_readiness import evaluate_pdf_print_readiness

ROOT = Path(__file__).resolve().parent.parent
JSX_PATH = ROOT / "autocarta" / "engines" / "jsx" / "batch_update.jsx"


def _write_raw_devicecmyk_pdf(path, width_px=600, height_px=800,
                              width_pt=144.0, height_pt=192.0):
    """PDF crudo 1 pagina con imagen /DeviceCMYK real a 300 DPI, sin ICC.

    Mismo patron que tests/test_audit_excel_and_print_regressions.py: no se
    usa insert_image de MuPDF porque convierte CMYK a /ICCBased con perfil
    propio y enmascararia el bug.
    """
    comp = zlib.compress(bytes([120, 40, 30, 10]) * (width_px * height_px))
    content = ("q %g 0 0 %g 0 0 cm /Im0 Do Q" % (width_pt, height_pt)).encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width_pt:g} {height_pt:g}] "
         f"/Resources << /XObject << /Im0 4 0 R >> >> /Contents 5 0 R >>").encode(),
        (f"<< /Type /XObject /Subtype /Image /Width {width_px} "
         f"/Height {height_px} /ColorSpace /DeviceCMYK /BitsPerComponent 8 "
         f"/Filter /FlateDecode /Length {len(comp)} >>\nstream\n").encode()
        + comp + b"\nendstream",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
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
    Path(path).write_bytes(bytes(out))
    return path


def _sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_helper_embeds_fogra39_and_both_validators_pass(tmp_path):
    pdf = _write_raw_devicecmyk_pdf(tmp_path / "sin_icc.pdf")

    # Sanidad: el fixture reproduce el bug en vivo (DeviceCMYK pelon).
    antes = validate_pdf_cmyk(str(pdf), 1, expected_dpi=300.0,
                              expected_icc_contains="FOGRA39")
    assert antes["ok"] is False, antes
    assert evaluate_pdf_print_readiness(
        pdf, expected_icc="FOGRA39")["tier"] != "print_ready"

    res = PE.embed_icc_in_devicecmyk_pdf(pdf, "Coated FOGRA39")
    assert res["embedded"] is True, res
    assert res["changed_images"] >= 1, res
    assert "FOGRA39" in (res["icc_name"] or ""), res
    assert Path(pdf).read_bytes().startswith(b"%PDF-")

    # 100% contra ambos validadores exigiendo FOGRA39.
    val = validate_pdf_cmyk(str(pdf), 1, expected_dpi=300.0,
                            expected_width_px=600, expected_height_px=800,
                            expected_icc_contains="FOGRA39")
    assert val["ok"] is True, val
    assert val["icc_objects"] >= 1, val

    ready = evaluate_pdf_print_readiness(pdf, expected_icc="FOGRA39")
    assert ready["tier"] == "print_ready", ready
    assert ready["pages"] and ready["pages"][0]["has_icc"] is True, ready
    assert ready["pages"][0]["ok"] is True, ready
    assert ready["failing_pages"] == [], ready


@pytest.mark.parametrize("profile", ["original", "none", "", None])
def test_helper_with_original_or_none_does_not_alter_pdf(tmp_path, profile):
    pdf = _write_raw_devicecmyk_pdf(tmp_path / "intacto.pdf")
    before = _sha(pdf)
    res = PE.embed_icc_in_devicecmyk_pdf(pdf, profile)
    assert res["embedded"] is False, res
    assert res["changed_images"] == 0, res
    assert _sha(pdf) == before, "con original/none el PDF no se toca"


def test_helper_is_idempotent_on_already_embedded_pdf(tmp_path):
    pdf = _write_raw_devicecmyk_pdf(tmp_path / "ya_con_icc.pdf")
    first = PE.embed_icc_in_devicecmyk_pdf(pdf, "Coated FOGRA39")
    assert first["embedded"] is True, first
    after_first = _sha(pdf)
    # Segunda llamada (incluso con otro perfil): ya es /ICCBased, no reescribe.
    second = PE.embed_icc_in_devicecmyk_pdf(pdf, "PSO Coated v3 (FOGRA51)")
    assert second["embedded"] is False, second
    assert second["changed_images"] == 0, second
    assert _sha(pdf) == after_first


def test_helper_rejects_unknown_profile(tmp_path):
    pdf = _write_raw_devicecmyk_pdf(tmp_path / "sin_icc.pdf")
    before = _sha(pdf)
    with pytest.raises((ValueError, FileNotFoundError)):
        PE.embed_icc_in_devicecmyk_pdf(pdf, "perfil-que-no-existe-xyzzy")
    assert _sha(pdf) == before, "si el perfil no existe, el PDF queda intacto"


def test_build_edit_job_carries_target_icc_for_jsx(tmp_path):
    insp = {"file": "C:/fake/carta.tif", "layers": [], "groups": []}
    bp = {"template": {}}
    plan = {"ready_updates": []}
    job = PE.build_edit_job(insp, bp, plan, str(tmp_path),
                            str(tmp_path / "compiled"),
                            installed_fonts={"fonts": []},
                            icc_profile="Coated FOGRA39")
    assert "FOGRA39" in (job["target_icc_profile"] or ""), job
    assert job["icc_profile"] == job["target_icc_profile"]

    job_orig = PE.build_edit_job(insp, bp, plan, str(tmp_path),
                                 str(tmp_path / "compiled"),
                                 installed_fonts={"fonts": []},
                                 icc_profile="original")
    assert job_orig["target_icc_profile"] is None
    assert job_orig["icc_profile"] is None


def test_jsx_pdf_options_embed_target_profile():
    src = JSX_PATH.read_text(encoding="utf-8")
    fn = src.split("function exportPageReview", 1)[1].split(
        "\nfunction ", 1)[0]
    assert "embedColorProfile = true" in fn
    assert "profileInclusionPolicy" in fn
    assert "profileInclusionPolicy = true" in fn
    assert "colorConversion = false" in fn
    assert "target_icc_profile" in fn
    assert "convertProfile" in fn and "RELATIVECOLORIMETRIC" in fn
    assert "assignProfile" in fn
    # La conversion/asignacion va en la copia d2, jamas en el maestro `doc`.
    assert "d2.convertProfile" in fn and "d2.assignProfile" in fn
    assert "doc.convertProfile" not in fn
    assert "doc.assignProfile" not in fn


def test_jsx_passes_node_check(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node no disponible")
    js_copy = tmp_path / "batch_update.js"
    shutil.copyfile(JSX_PATH, js_copy)
    proc = subprocess.run([node, "--check", str(js_copy)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
