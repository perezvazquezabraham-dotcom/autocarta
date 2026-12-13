"""Parte 2A (A0 + A1): plan de publicación y rollback de exportaciones.

Cubre la desambiguación multi-plantilla con nombre personalizado, la
colisión dura sin distinguir mayúsculas, el nombre limpio de una sola
plantilla, el rollback reversible ante un fallo a mitad de la
publicación, el contrato de staging (formato faltante / XLSX) y la
limpieza de staging/respaldo conservando reportes ajenos intactos.
"""
from __future__ import annotations

import hashlib
import os

import pytest

from autocarta.exporter.publish_plan import (
    PublishPlanError,
    build_publish_plan,
    publish_plan_reversible,
    validate_staging_contract,
)


def _sha256(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write(path, content: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return str(path)


def _entry(src, ftype, template_id=None, slug=""):
    return {"type": ftype, "path": src,
            "template_id": template_id, "template_slug": slug}


def _rollback_dirs(dest):
    return [n for n in os.listdir(dest)
            if n.startswith("._autocarta_rollback_")]


# --------------------------------------------------------------------------- #
# A0: desambiguación multi-plantilla
# --------------------------------------------------------------------------- #
def test_a0_multi_template_disambiguates_same_custom_stem(tmp_path):
    staging = tmp_path / "staging"
    dest = tmp_path / "destino"
    dest.mkdir(parents=True)
    files, hashes = [], {}
    for tid, slug in ((1, "alfa"), (2, "beta")):
        jpg = _write(staging / ("%s_Pag_01.jpg" % slug),
                     ("JPG-%s" % slug).encode())
        pdf = _write(staging / ("%s_imprenta_CMYK.pdf" % slug),
                     ("PDF-%s" % slug).encode())
        hashes[jpg] = hashlib.sha256((staging / ("%s_Pag_01.jpg" % slug)).read_bytes()).hexdigest()
        hashes[pdf] = hashlib.sha256((staging / ("%s_imprenta_CMYK.pdf" % slug)).read_bytes()).hexdigest()
        files.append(_entry(jpg, "review_jpg", tid, slug))
        files.append(_entry(pdf, "print_pdf", tid, slug))

    plan = build_publish_plan(files, str(staging), str(dest),
                              custom_stem="Carta")
    names = sorted(os.path.basename(m.dst_path) for m in plan)
    assert names == ["Carta_alfa_Pag_01.jpg", "Carta_alfa_imprenta_CMYK.pdf",
                     "Carta_beta_Pag_01.jpg", "Carta_beta_imprenta_CMYK.pdf"]
    keys = {os.path.normcase(os.path.abspath(m.dst_path)).casefold()
            for m in plan}
    assert len(keys) == 4

    assert validate_staging_contract(plan, staging_dir=str(staging))["ok"]
    publish_plan_reversible(plan, staging_dir=str(staging))
    for move in plan:
        assert _sha256(tmp_path / "destino" / os.path.basename(move.dst_path)) \
            == hashes[move.src_path]


def test_a0_forced_collision_aborts_before_touching_disk(tmp_path):
    staging = tmp_path / "staging"
    dest = tmp_path / "destino"
    dest.mkdir(parents=True)
    src_a = _write(staging / "uno.jpg", b"uno")
    src_b = _write(staging / "dos.jpg", b"dos")
    files = [
        {"type": "review_jpg", "path": src_a,
         "dst_path": str(dest / "Carta_Pag_01.jpg")},
        {"type": "review_jpg", "path": src_b,
         "dst_path": str(dest / "carta_pag_01.jpg")},
    ]
    with pytest.raises(PublishPlanError) as excinfo:
        build_publish_plan(files, str(staging), str(dest), custom_stem="Carta")
    msg = str(excinfo.value)
    assert "Colisión" in msg
    assert "uno.jpg" in msg and "dos.jpg" in msg
    assert os.listdir(dest) == []
    assert os.path.isfile(src_a) and os.path.isfile(src_b)


def test_a0_single_template_keeps_clean_names(tmp_path):
    staging = tmp_path / "staging"
    dest = tmp_path / "destino"
    dest.mkdir(parents=True)
    jpg = _write(staging / "alfa_Pag_01.jpg", b"jpg-alfa")
    pdf = _write(staging / "alfa_imprenta_CMYK.pdf", b"pdf-alfa")
    files = [_entry(jpg, "review_jpg", 7, "alfa"),
             _entry(pdf, "print_pdf", 7, "alfa")]

    plan = build_publish_plan(files, str(staging), str(dest),
                              custom_stem="Carta")
    publish_plan_reversible(plan, staging_dir=str(staging))
    assert sorted(os.listdir(dest)) == ["Carta_Pag_01.jpg",
                                        "Carta_imprenta_CMYK.pdf"]
    assert _sha256(dest / "Carta_Pag_01.jpg") == hashlib.sha256(b"jpg-alfa").hexdigest()
    assert _sha256(dest / "Carta_imprenta_CMYK.pdf") == hashlib.sha256(b"pdf-alfa").hexdigest()


# --------------------------------------------------------------------------- #
# A1: rollback reversible
# --------------------------------------------------------------------------- #
def _seed_dest(dest):
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "Carta_Pag_01.jpg").write_bytes(b"viejo-jpg")
    (dest / "Carta_imprenta_CMYK.pdf").write_bytes(b"viejo-pdf")
    (dest / "ajeno_export_report.json").write_bytes(b'{"ajeno": true}')


def test_a1_rollback_on_second_move_restores_everything(tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    dest = tmp_path / "destino"
    _seed_dest(dest)
    before = {n: _sha256(dest / n) for n in os.listdir(dest)}
    jpg = _write(staging / "alfa_Pag_01.jpg", b"nuevo-jpg")
    pdf = _write(staging / "alfa_imprenta_CMYK.pdf", b"nuevo-pdf")
    files = [_entry(jpg, "review_jpg", 1, "alfa"),
             _entry(pdf, "print_pdf", 1, "alfa")]
    plan = build_publish_plan(files, str(staging), str(dest),
                              custom_stem="Carta")

    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("archivo bloqueado (fallo inyectado)")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", flaky_replace)
    with pytest.raises(PublishPlanError) as excinfo:
        publish_plan_reversible(plan, staging_dir=str(staging))
    assert "no se modificó la carpeta destino" in str(excinfo.value)

    assert {n: _sha256(dest / n) for n in os.listdir(dest)} == before
    assert _rollback_dirs(dest) == []


def test_a1_contract_failure_aborts_before_publish(tmp_path):
    staging = tmp_path / "staging"
    dest = tmp_path / "destino"
    _seed_dest(dest)
    before = {n: _sha256(dest / n) for n in os.listdir(dest)}
    jpg = _write(staging / "alfa_Pag_01.jpg", b"nuevo-jpg")
    plan = build_publish_plan([_entry(jpg, "review_jpg", 1, "alfa")],
                              str(staging), str(dest), custom_stem="Carta")

    res = validate_staging_contract(
        plan, staging_dir=str(staging),
        requested_types=[("jpg", "review_jpg"), ("pdf_cmyk", "print_pdf")],
        require_xlsx=True)
    assert res["ok"] is False
    joined = " ".join(res["errors"])
    assert "pdf_cmyk" in joined
    assert "changes_xlsx" in joined
    assert {n: _sha256(dest / n) for n in os.listdir(dest)} == before
    assert not (dest / "Entrega_Resumen.txt").exists()
    assert not (dest / "Entrega_Resumen.csv").exists()


def test_a1_contract_flags_empty_staging_file(tmp_path):
    staging = tmp_path / "staging"
    dest = tmp_path / "destino"
    dest.mkdir(parents=True)
    empty = _write(staging / "alfa_Pag_01.jpg", b"")
    plan = build_publish_plan([_entry(empty, "review_jpg", 1, "alfa")],
                              str(staging), str(dest), custom_stem="Carta")
    res = validate_staging_contract(plan, staging_dir=str(staging))
    assert res["ok"] is False
    assert any("vacío" in e for e in res["errors"])


def test_a1_success_cleans_staging_and_backup_keeps_foreign_report(tmp_path):
    staging = tmp_path / "staging"
    dest = tmp_path / "destino"
    _seed_dest(dest)
    foreign_hash = _sha256(dest / "ajeno_export_report.json")
    jpg = _write(staging / "alfa_Pag_01.jpg", b"nuevo-jpg")
    pdf = _write(staging / "alfa_imprenta_CMYK.pdf", b"nuevo-pdf")
    files = [_entry(jpg, "review_jpg", 1, "alfa"),
             _entry(pdf, "print_pdf", 1, "alfa")]
    plan = build_publish_plan(files, str(staging), str(dest),
                              custom_stem="Carta")

    result = publish_plan_reversible(plan, staging_dir=str(staging))
    assert result["ok"] is True
    assert _sha256(dest / "Carta_Pag_01.jpg") == hashlib.sha256(b"nuevo-jpg").hexdigest()
    assert _sha256(dest / "Carta_imprenta_CMYK.pdf") == hashlib.sha256(b"nuevo-pdf").hexdigest()
    assert _sha256(dest / "ajeno_export_report.json") == foreign_hash
    assert not staging.exists()
    assert _rollback_dirs(dest) == []
    replaced = {r["dst_path"] for r in result["replaced"]}
    assert len(replaced) == 2
