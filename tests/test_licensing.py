"""Pruebas unitarias y de integración para licenciamiento offline por clave firmada."""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path

from autocarta import licensing
from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge


def test_generate_and_verify_eval_full_perm_keys():
    today = datetime.date(2026, 11, 22)
    k_eval = licensing.generate_key("EVAL", days=10, today=today)
    v_eval = licensing.parse_and_verify_key(k_eval, today=today)
    assert v_eval["ok"] is True
    assert v_eval["tier"] == "EVAL"
    assert v_eval["expires_at"] == "2026-12-02"
    assert v_eval["days_left"] == 10

    # Vence al día siguiente de la fecha límite
    v_exp = licensing.parse_and_verify_key(k_eval, today=datetime.date(2026, 12, 3))
    assert v_exp["ok"] is False
    assert v_exp["status"] == "expired"

    # Clave permanente nunca vence
    k_perm = licensing.generate_key("PERM", today=today)
    v_perm = licensing.parse_and_verify_key(k_perm, today=datetime.date(2040, 1, 1))
    assert v_perm["ok"] is True
    assert v_perm["permanent"] is True
    assert v_perm["expires_at"] is None


def test_tampered_signature_or_date_rejected():
    today = datetime.date(2026, 11, 22)
    k = licensing.generate_key("EVAL", days=7, key_id="ABCD", today=today)
    # Cambiar fecha en la clave invalida la firma HMAC
    bad_date = k.replace("20261129", "20991231")
    res = licensing.parse_and_verify_key(bad_date, today=today)
    assert res["ok"] is False
    assert res["status"] == "invalid"

    # Cambiar un dígito de la firma
    bad_sig = k[:-1] + ("0" if k[-1] != "0" else "1")
    assert licensing.parse_and_verify_key(bad_sig, today=today)["ok"] is False


def test_activate_persist_clock_rollback_and_deactivate(tmp_path):
    ws = tmp_path / "ws"
    (ws / "app").mkdir(parents=True)
    (ws / "app" / ".license_required").write_text("1", encoding="utf-8")

    d1 = datetime.date(2026, 11, 22)
    st0 = licensing.get_license_status(str(ws), today=d1)
    assert st0["required"] is True
    assert st0["active"] is False
    assert st0["status"] == "missing"

    k = licensing.generate_key("EVAL", days=15, today=d1)
    # Espacios/minúsculas al pegar desde WhatsApp se limpian automáticamente
    act = licensing.activate_license(str(ws), f"  {k.lower()} \n", today=d1)
    assert act["ok"] is True
    assert act["active"] is True
    assert act["days_left"] == 15

    # Avanzar reloj al día siguiente actualiza last_seen y sigue activo
    d2 = datetime.date(2026, 11, 25)
    st2 = licensing.get_license_status(str(ws), today=d2)
    assert st2["active"] is True
    assert st2["days_left"] == 12

    # Retroceder el reloj de Windows detecta clock_tampered
    st_back = licensing.get_license_status(str(ws), today=datetime.date(2026, 11, 23))
    assert st_back["active"] is False
    assert st_back["status"] == "clock_tampered"

    # Alterar license.json manualmente invalida el MAC
    lic_file = ws / "data" / "license.json"
    raw = json.loads(lic_file.read_text(encoding="utf-8"))
    raw["last_seen"] = "2020-01-01"
    lic_file.write_text(json.dumps(raw), encoding="utf-8")
    st_tamper = licensing.get_license_status(str(ws), today=d2)
    assert st_tamper["active"] is False
    assert st_tamper["status"] == "invalid"

    # Desactivar deja estado missing
    deact = licensing.deactivate_license(str(ws))
    assert deact["active"] is False
    assert deact["status"] == "missing"


def test_bridge_gate_blocks_export_until_activated(tmp_path):
    ws = tmp_path / "portable_ws"
    (ws / "app").mkdir(parents=True)
    (ws / "app" / ".license_required").write_text("1", encoding="utf-8")
    db = ws / "data" / "autocarta.sqlite"
    db.parent.mkdir(parents=True)
    repo = CatalogRepository(str(db))
    repo.close()

    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db), compiled_root=str(ws / "compiled"))
    boot = bridge.get_bootstrap()
    assert boot["ok"] is True
    assert boot["license"]["required"] is True
    assert boot["license"]["active"] is False

    # Bloqueado antes de activar
    blocked = bridge.export_formats([1], "General", formats={"jpg": True})
    assert blocked["ok"] is False
    assert blocked.get("license_required") is True
    assert "clave" in (blocked.get("error") or "").lower()

    # Activar con clave válida
    k = licensing.generate_key("FULL", days=30)
    act = bridge.activate_license(k)
    assert act["ok"] is True
    assert act["active"] is True
    assert bridge.get_license_status()["active"] is True
