"""Ola 0 - regresiones de auditoria de entrega/rollback (rojos esperados).

Solo pruebas nuevas, contra tmp_path. No tocan maestros ni
out/phase2/mvc_bound.sqlite, y no editan produccion.

Grupos:
 P1  Doble bloqueo en rollback (publish_plan_reversible): si restaurar
     tambien falla, el mensaje no puede mentir ("restaurado tal como
     estaba" / "no se modifico"), el respaldo de f1 debe sobrevivir en
     disco y el error debe nombrar lo no restaurado.
 P2  Carpeta elegida por el usuario (output_dir, sin flat_output
     explicito): debe crear subcarpeta con fecha/hora dentro de la
     elegida en vez de publicar plano mezclado con la entrega previa.
     Hoy flat_output por defecto = user_output -> no_timestamp=True.
 P3  Contrato de lote: bundle vacio / sin tipos conocidos no aprueba;
     editable_tiff corrupto o sin CMYK/ICC se valida (hoy se ignora);
     el puente debe pasar expected_counts al contrato de staging
     (publish_plan ya lo soporta, el puente no lo pasa) y el bucle QA
     no debe saltar la validacion de PDF para photoshop/native.
     Las dos ultimas son de contrato sobre el call-site del puente,
     porque esa logica no tiene helper unitario extraible: se acotan
     a la llamada/guard named por la auditoria.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter.post_validator import validate_export_bundle
from autocarta.exporter.publish_plan import (
    PublishPlanError,
    build_publish_plan,
    publish_plan_reversible,
)
from autocarta.webview_bridge import AutoCartaBridge

WIDTH, HEIGHT = 80, 100
_BRIDGE = (Path(__file__).resolve().parent.parent
           / "autocarta" / "webview_bridge.py")


def _write(path, content: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return str(path)


def _entry(src, ftype, template_id=1, slug="alfa"):
    return {"type": ftype, "path": src,
            "template_id": template_id, "template_slug": slug}


# --------------------------------------------------------------------------- #
# P1: doble bloqueo en rollback
# --------------------------------------------------------------------------- #
def _run_double_blocked_publish(tmp_path, monkeypatch):
    """1er reemplazo ok, 2o os.replace falla y el restore de f1 tambien."""
    staging = tmp_path / "staging"
    dest = tmp_path / "destino"
    dest.mkdir(parents=True)
    _write(dest / "Carta_Pag_01.jpg", b"viejo-jpg")
    _write(dest / "Carta_imprenta_CMYK.pdf", b"viejo-pdf")
    jpg = _write(staging / "alfa_Pag_01.jpg", b"nuevo-jpg")
    pdf = _write(staging / "alfa_imprenta_CMYK.pdf", b"nuevo-pdf")
    files = [_entry(jpg, "review_jpg"), _entry(pdf, "print_pdf")]
    plan = build_publish_plan(files, str(staging), str(dest),
                              custom_stem="Carta")

    real_replace = os.replace
    real_copy2 = shutil.copy2
    calls = {"n": 0}

    def flaky_replace(src, dst, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] in (2, 3):
            raise PermissionError("bloqueado por otro proceso (inyectado)")
        return real_replace(src, dst, *args, **kwargs)

    def flaky_copy2(src, dst, *args, **kwargs):
        if "._autocarta_rollback_" in str(src).replace(chr(92), "/"):
            raise PermissionError("respaldo bloqueado (inyectado)")
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(shutil, "copy2", flaky_copy2)
    with pytest.raises(PublishPlanError) as excinfo:
        publish_plan_reversible(plan, staging_dir=str(staging))
    return dest, excinfo.value


def test_p1a_failed_rollback_message_must_not_claim_dest_restored(
        tmp_path, monkeypatch):
    _dest, exc = _run_double_blocked_publish(tmp_path, monkeypatch)
    msg = str(exc).lower()
    assert "se restauró la carpeta destino tal como estaba" not in msg, msg
    assert "no se modificó la carpeta destino" not in msg, msg
    assert "no se modificó" not in msg, msg


def test_p1b_backup_survives_when_rollback_restore_fails(
        tmp_path, monkeypatch):
    dest, _exc = _run_double_blocked_publish(tmp_path, monkeypatch)
    survivors = [
        p for p in dest.rglob("*")
        if p.is_file()
        and "._autocarta_rollback_" in str(p).replace(chr(92), "/")
        and p.read_bytes() == b"viejo-jpg"
    ]
    assert survivors, (
        "el respaldo de Carta_Pag_01.jpg se borro tras un rollback "
        "fallido; sin el no hay recuperacion posible: %s"
        % sorted(os.listdir(dest)))


def test_p1c_failed_rollback_reports_unrestored_file(
        tmp_path, monkeypatch):
    _dest, exc = _run_double_blocked_publish(tmp_path, monkeypatch)
    haystack = (str(exc) + " " + repr(getattr(exc, "__dict__", {})))
    lowered = haystack.lower()
    assert "carta_pag_01.jpg" in lowered, haystack
    assert any(term in lowered for term in (
        "no se pudo restaurar", "sin restaurar", "no restaurad",
        "recuperaci", "pendiente de restaur", "fallo la restauraci",
        "no fue posible restaurar",
    )), haystack


# --------------------------------------------------------------------------- #
# P2: aislamiento de la carpeta elegida por el usuario
# --------------------------------------------------------------------------- #
def _cmyk_tif(path, color):
    icc, _ = IP.load_icc_bytes("fogra39")
    arr = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    arr[:, :] = color
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF",
                                      dpi=(300, 300), icc_profile=icc)
    return str(path)


def _setup_bridge(tmp_path):
    root = tmp_path / "ws"
    compiled = root / "compiled"
    compiled.mkdir(parents=True)
    db = root / "data" / "autocarta.sqlite"
    db.parent.mkdir(parents=True)
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("ZAC", "Zacatlan")
        variant_id = repo.ensure_variant(brand_id, "Puebla", "Puebla")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,"
            "metadata_json,created_at) VALUES(?,?,?,?,?,datetime('now'))",
            (brand_id, variant_id, "comidas", "Comidas", "{}"))
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()
    mdir = compiled / str(tid)
    mdir.mkdir()
    page_list = []
    for num in range(1, 2):
        bg = _cmyk_tif(mdir / ("Pag%d.tif" % num), (10 * num, 200, 40, 0))
        page_list.append({
            "name": "Pag %d" % num, "slug": "pag%d" % num,
            "background": os.path.basename(bg),
            "background_info": {"dpi": 300, "width": WIDTH, "height": HEIGHT},
            "price_layers": [],
        })
    manifest = {
        "manifest_version": 1, "source": None,
        "template": {"id": tid, "variant_id": variant_id},
        "dpi": 300, "width": WIDTH, "height": HEIGHT,
        "slug": "comidas", "pages": page_list,
    }
    (mdir / "manifest.json").write_text(json.dumps(manifest),
                                        encoding="utf-8")
    bridge = AutoCartaBridge(workspace_dir=str(root), db_path=str(db),
                             compiled_root=str(compiled),
                             exports_root=str(root / "exports"))
    return bridge, tid, "Puebla"


def _seed_chosen_dir(dest):
    _write(dest / "Carta_vieja_imprenta_CMYK.pdf", b"PDF-VIEJO-NO-TOCAR")
    _write(dest / "Comidas_Pag_03.jpg", b"JPG-VIEJO-PAG03")
    return {"Carta_vieja_imprenta_CMYK.pdf": b"PDF-VIEJO-NO-TOCAR",
            "Comidas_Pag_03.jpg": b"JPG-VIEJO-PAG03"}


def _assert_isolated_delivery(res, dest, seeded):
    assert res.get("ok") is True, res
    out_dir = os.path.abspath(str(res["out_dir"]))
    dest_abs = os.path.abspath(str(dest))
    assert out_dir != dest_abs, (
        "publico plano en la carpeta elegida (%s), mezclando la entrega "
        "nueva con la previa en vez de crear subcarpeta con fecha/hora"
        % res["out_dir"])
    assert os.path.dirname(out_dir) == dest_abs, res["out_dir"]
    assert (re.search(r"\d{8}[-_]\d{4}", os.path.basename(out_dir))
            or re.search(r"\d{4}-\d{2}-\d{2}", os.path.basename(out_dir))),         os.path.basename(out_dir)
    for name, content in seeded.items():
        assert (dest / name).read_bytes() == content, name
    files = res.get("files") or []
    assert files, res
    for item in files:
        path_abs = os.path.abspath(str(item["path"]))
        assert path_abs.startswith(out_dir + os.sep), path_abs
    top_media = {
        p.name for p in dest.iterdir()
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".pdf",
                                                ".tif", ".tiff")
    }
    assert top_media == set(seeded), top_media


def test_p2_output_dir_kwarg_without_flat_creates_timestamp_subdir(tmp_path):
    bridge, tid, category = _setup_bridge(tmp_path)
    dest = tmp_path / "Elegida"
    dest.mkdir()
    seeded = _seed_chosen_dir(dest)
    res = bridge.export_formats(
        [tid], category,
        formats={"jpg": True, "pdf_cmyk": False, "highlight_changes": False},
        output_dir=str(dest))
    _assert_isolated_delivery(res, dest, seeded)


def test_p2_output_dir_in_formats_without_flat_creates_subdir(tmp_path):
    bridge, tid, category = _setup_bridge(tmp_path)
    dest = tmp_path / "ElegidaFmt"
    dest.mkdir()
    seeded = _seed_chosen_dir(dest)
    res = bridge.export_formats(
        [tid], category,
        formats={"jpg": True, "pdf_cmyk": False,
                 "highlight_changes": False, "output_dir": str(dest)})
    _assert_isolated_delivery(res, dest, seeded)


# --------------------------------------------------------------------------- #
# P3: lote incompleto, bundle vacio y editable ignorado
# --------------------------------------------------------------------------- #
def test_p3_empty_bundle_must_not_pass(tmp_path):
    res = validate_export_bundle({"files": []}, expected_pages=5)
    assert res["ok"] is False, res
    assert res["errors"], res


def test_p3_bundle_without_known_types_must_not_pass(tmp_path):
    unknown = _write(tmp_path / "misterio.bin", b"contenido cualquiera")
    res = validate_export_bundle(
        {"files": [{"type": "tipo_desconocido", "path": unknown}]},
        expected_pages=5)
    assert res["ok"] is False, res
    assert res["errors"], res


def test_p3_editable_tiff_corrupt_must_be_validated(tmp_path):
    corrupt = _write(tmp_path / "Carta_EDITABLE.tif",
                     b"esto no es un TIFF valido")
    res = validate_export_bundle(
        {"files": [{"type": "editable_tiff", "path": corrupt}]},
        expected_pages=1)
    assert res["ok"] is False, res
    assert res["errors"], res


def test_p3_editable_tiff_without_cmyk_or_icc_must_be_validated(tmp_path):
    rgb_tif = tmp_path / "Carta_EDITABLE.tif"
    Image.new("RGB", (8, 8), (200, 100, 50)).save(str(rgb_tif), format="TIFF")
    res = validate_export_bundle(
        {"files": [{"type": "editable_tiff", "path": str(rgb_tif)}]},
        expected_pages=1)
    assert res["ok"] is False, res
    assert res["errors"], res


def test_p3_bundle_single_print_pdf_page_of_five_must_fail(tmp_path,
                                                           monkeypatch):
    # La pagina suelta en si es un PDF valido (se simula su validacion
    # interna OK); lo que debe fallar es el conteo del lote: 1 de 5.
    # Hoy validate_export_bundle valida cada print_pdf_page como 1 pagina
    # y nunca agrega el conteo contra expected_pages -> ok=True.
    import autocarta.exporter.post_validator as pv

    def _fake_validate_pdf(path, *args, **kwargs):
        return {"ok": True, "errors": [], "path": path}

    monkeypatch.setattr(pv, "validate_pdf_cmyk", _fake_validate_pdf)
    only_page = _write(tmp_path / "Carta_imprenta_CMYK_Pag_01.pdf",
                       b"%PDF-1.4 pagina suelta simulada")
    res = validate_export_bundle(
        {"files": [{"type": "print_pdf_page", "path": only_page, "page": 1}]},
        expected_pages=5)
    assert res["ok"] is False, res
    assert res["errors"], res


def test_p3_bridge_staging_contract_passes_expected_counts():
    src = _BRIDGE.read_text(encoding="utf-8")
    idx = src.find("validate_staging_contract(")
    assert idx != -1
    window = src[idx:idx + 1500]
    assert "expected_counts" in window, (
        "el puente llama validate_staging_contract sin expected_counts "
        "(solo presencia >=1 por tipo): %s" % window[:400])


def test_p3_bridge_qa_loop_must_not_skip_pdf_for_non_standalone():
    src = _BRIDGE.read_text(encoding="utf-8")
    anchor = src.find("qa_ok, qa_errors")
    assert anchor != -1
    pdf_idx = src.find("validate_pdf_cmyk(", anchor)
    assert pdf_idx != -1
    guard = re.search(r"_engine\s*!=\s*[\"']standalone[\"']", src[anchor:])
    guard_idx = anchor + guard.start() if guard else -1
    assert not (guard and guard_idx < pdf_idx), (
        "el bucle QA salta la validacion de PDF para motores "
        "photoshop/native con el guard de standalone antes de "
        "validate_pdf_cmyk")
