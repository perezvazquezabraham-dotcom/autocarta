"""Pruebas de regresión de los 7 bugs reales cazados por la Fábrica QA Fase 2 (v1.13.7)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys

from PIL import ImageCms

from autocarta.blueprint.tokens import extract_price_tokens
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles
from autocarta.webview_bridge import AutoCartaBridge, _friendly_error, _guard


def test_friendly_error_sanitizes_file_not_found_key_and_type_errors():
    msg_fnf = _friendly_error(FileNotFoundError(2, "No such file or directory", r"C:\secreto\x.autocarta"))
    assert "No se encontró" in msg_fnf
    assert "Errno" not in msg_fnf
    assert "secreto" not in msg_fnf

    msg_key = _friendly_error(KeyError("clave_secreta"))
    assert "clave_secreta" not in msg_key
    assert "obligatorios" in msg_key

    msg_attr = _friendly_error(AttributeError("'NoneType' object has no attribute 'get'"))
    assert "NoneType" not in msg_attr
    assert "formato" in msg_attr

    class Probe:
        @_guard
        def boom(self):
            raise KeyError("clave")

    res = Probe().boom()
    assert res["ok"] is False
    assert res["error"] != "'clave'"


def test_apply_cell_updates_rejects_malformed_payloads_in_spanish(tmp_path):
    bridge = AutoCartaBridge(workspace_dir=str(tmp_path))
    try:
        bad_payloads = [
            True,
            "abc",
            [None],
            [{}],
            [{"product_price_id": "abc", "price_cents": 100}],
            [{"product_id": None, "variant_id": None, "price_cents": 100}],
            [{"product_price_id": 1, "price_cents": -500}],
            [{"product_price_id": 1, "price_cents": True}],
        ]
        for payload in bad_payloads:
            res = bridge.apply_cell_updates(payload)
            assert res["ok"] is False, payload
            err = str(res.get("error") or "")
            assert err, payload
            for forbidden in ("NoneType", "not iterable", "invalid literal", "int() argument"):
                assert forbidden not in err, (payload, err)
    finally:
        bridge.close()


def test_extract_price_tokens_tolerates_non_string_inputs():
    for bad in (None, True, False, -50, 123, float("nan"), float("inf")):
        assert extract_price_tokens(bad) == []


def test_srgb_icc_bytes_deterministic_across_processes():
    """Dos procesos Python separados deben producir el mismo perfil sRGB ICC byte a byte."""
    b_local = icc_profiles.get_srgb_icc_bytes()
    # Debe seguir siendo un perfil ICC válido para LittleCMS / Pillow.
    prof = ImageCms.ImageCmsProfile(io.BytesIO(b_local))
    assert prof is not None

    code = (
        "import hashlib; from autocarta.exporter import icc_profiles as IP; "
        "print(hashlib.sha256(IP.get_srgb_icc_bytes()).hexdigest())"
    )
    h1 = subprocess.check_output([sys.executable, "-c", code], text=True).strip()
    h2 = subprocess.check_output([sys.executable, "-c", code], text=True).strip()
    assert h1 == h2 == hashlib.sha256(b_local).hexdigest()


def test_export_formats_blocks_master_folder_and_subfolders(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    masters_dir = tmp_path / "masters_fake"
    masters_dir.mkdir()
    sub_dir = masters_dir / "sub"
    sub_dir.mkdir()
    master_file = masters_dir / "Carta_Maestro.tif"
    master_file.write_bytes(b"MAESTRO-INTOCABLE")

    db_path = str(ws / "data" / "autocarta.sqlite")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    repo = CatalogRepository(db_path)
    bid = repo.ensure_brand("TEST", "Test")
    vid = repo.ensure_variant(bid, "General")
    cur = repo.conn.execute(
        "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path, file_name, rel_path, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, '2026-12-01T00:00:00Z')",
        (bid, vid, "comidas", "Carta Maestro", str(master_file), "Carta_Maestro.tif", "Carta_Maestro.tif"),
    )
    tid = int(cur.lastrowid)
    repo.conn.commit()
    repo.close()

    with open(ws / "config.json", "w", encoding="utf-8") as fh:
        json.dump({"masters_root": str(masters_dir)}, fh)

    bridge = AutoCartaBridge(workspace_dir=str(ws))
    try:
        for forbidden_dir in (str(masters_dir), str(sub_dir)):
            res = bridge.export_formats(
                [tid], "GENERAL",
                {"jpg": True, "pdf_cmyk": False, "tif_editable": False},
                output_dir=forbidden_dir,
            )
            assert res["ok"] is False, res
            assert res.get("blocked") is True, res
            assert "maestro" in str(res.get("error") or "").lower()
    finally:
        bridge.close()


def test_app_js_hides_export_progress_box_on_error():
    app_js = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "autocarta", "webview_app", "app.js",
    )
    with open(app_js, "r", encoding="utf-8") as fh:
        src = fh.read()
    idx = src.index("async function runExport()")
    end_idx = src.index("\n  async function openDoctorModal()", idx)
    snippet = src[idx:end_idx]
    assert '$("exportProgressBox").hidden = true;' in snippet
    assert "} catch (err) {" in snippet
