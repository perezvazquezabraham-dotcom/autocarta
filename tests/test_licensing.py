"""Pruebas unitarias y de integración para licenciamiento offline por clave firmada."""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path

import pytest

from autocarta import licensing
from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge


_V2_PUBLIC_KEY = bytes.fromhex(
    "e4e8b51e849ef89bc140e4acbb21d0106c820f2dde6cf214067233cf10f9250a"
)
_V2_KEYS = {
    "EVAL": (
        "AC2-EVAL-20261202-ABCD-"
        "O3FTE2CYA3GZVSB57722NVA2EDWQLHCCADSIKUT5KVAJ4BUQCWFQEEDKZI3NUYVT5MTS6BIUUBG4J34W4CCU7XBCAW5NNMRRNXOX4CQ"
    ),
    "FULL": (
        "AC2-FULL-20261222-ABCD-"
        "5KYB2BZKNMDWWFGKZTCGGBGBJCZ33H4JFSLRLQLOHJD7FXAMFRQZZPICO64BJRB4RZZRXWNEQLAMA2PF4F4JQYNMO4VYWMNPN5EN2CQ"
    ),
    "PERM": (
        "AC2-PERM-99991231-ABCD-"
        "OPDEJWZ7WN24O4T6SQL7IWB5P6DOIH5QVSR7BGGVQQUY7UZRNN52EKHUUBNBVKLZ2LLIOCLERN3OXT7Q762VDFDUSEMYWZJVLPPWIAQ"
    ),
}
_V1_RETIRED_ERROR = (
    "Esta clave v1 (AC-...) ya no es aceptada. "
    "Usa una clave oficial v2 firmada (AC2-...)."
)


@pytest.fixture
def v2_keys(monkeypatch):
    monkeypatch.setattr(licensing, "_PUBLIC_KEY", _V2_PUBLIC_KEY)
    return _V2_KEYS


def test_legacy_v1_keys_verify_only_with_explicit_opt_in():
    today = datetime.date(2026, 11, 22)
    k_eval = licensing.generate_key("EVAL", days=10, today=today)
    v_eval = licensing.parse_and_verify_key(k_eval, today=today, allow_v1=True)
    assert v_eval["ok"] is True
    assert v_eval["tier"] == "EVAL"
    assert v_eval["expires_at"] == "2026-12-02"
    assert v_eval["days_left"] == 10

    v_exp = licensing.parse_and_verify_key(
        k_eval, today=datetime.date(2026, 12, 3), allow_v1=True
    )
    assert v_exp["ok"] is False
    assert v_exp["status"] == "expired"

    k_perm = licensing.generate_key("PERM", today=today)
    v_perm = licensing.parse_and_verify_key(
        k_perm, today=datetime.date(2040, 1, 1), allow_v1=True
    )
    assert v_perm["ok"] is True
    assert v_perm["permanent"] is True
    assert v_perm["expires_at"] is None


def test_v2_keys_verify(v2_keys):
    today = datetime.date(2026, 11, 22)
    v_eval = licensing.parse_and_verify_key(v2_keys["EVAL"], today=today)
    assert v_eval["ok"] is True
    assert v_eval["tier"] == "EVAL"
    assert v_eval["expires_at"] == "2026-12-02"
    assert v_eval["days_left"] == 10

    v_full = licensing.parse_and_verify_key(v2_keys["FULL"], today=today)
    assert v_full["ok"] is True
    assert v_full["tier"] == "FULL"
    assert v_full["days_left"] == 30

    v_perm = licensing.parse_and_verify_key(
        v2_keys["PERM"], today=datetime.date(2040, 1, 1)
    )
    assert v_perm["ok"] is True
    assert v_perm["tier"] == "PERM"
    assert v_perm["permanent"] is True
    assert v_perm["expires_at"] is None


def test_tampered_v2_key_rejected(v2_keys):
    today = datetime.date(2026, 11, 22)
    key = v2_keys["EVAL"]
    tampered_keys = (
        key.replace("-EVAL-", "-PERM-", 1),
        key.replace("20261202", "20261203", 1),
        key.replace("-ABCD-", "-ABCE-", 1),
        key[:-1] + ("A" if key[-1] != "A" else "B"),
    )
    for tampered in tampered_keys:
        result = licensing.parse_and_verify_key(tampered, today=today)
        assert result["ok"] is False
        assert result["status"] == "invalid"


@pytest.mark.parametrize("tier", ["EVAL", "FULL", "PERM"])
def test_v1_keys_rejected_by_default(tier, tmp_path):
    today = datetime.date(2026, 11, 22)
    key = licensing.generate_key(tier, days=10, today=today)
    ws = tmp_path / "ws"

    parsed = licensing.parse_and_verify_key(key, today=today)
    assert parsed["ok"] is False
    assert parsed["valid"] is False
    assert parsed["status"] == "retired"
    assert parsed["error"] == _V1_RETIRED_ERROR

    activated = licensing.activate_license(str(ws), key, require=True, today=today)
    assert activated == {
        "ok": False,
        "status": "retired",
        "error": _V1_RETIRED_ERROR,
        "expires_at": None,
    }
    assert not os.path.exists(licensing._license_file(str(ws)))


def test_persisted_v1_key_cannot_pass_workspace_validation(tmp_path):
    today = datetime.date(2026, 11, 22)
    ws = tmp_path / "ws"
    key = licensing.generate_key("PERM", today=today)
    today_iso = today.isoformat()
    licensing._write_license_state(
        licensing._license_file(str(ws)), key, today_iso, today_iso
    )

    status = licensing.get_license_status(str(ws), require=True, today=today)
    assert status["ok"] is True
    assert status["active"] is False
    assert status["licensed"] is False
    assert status["status"] == "retired"
    assert status["error"] == _V1_RETIRED_ERROR


def test_activate_persist_clock_rollback_and_deactivate(tmp_path, v2_keys):
    ws = tmp_path / "ws"
    (ws / "app").mkdir(parents=True)
    (ws / "app" / ".license_required").write_text("1", encoding="utf-8")

    d1 = datetime.date(2026, 11, 22)
    st0 = licensing.get_license_status(str(ws), today=d1)
    assert st0["required"] is True
    assert st0["active"] is False
    assert st0["status"] == "missing"

    k = v2_keys["EVAL"]
    act = licensing.activate_license(str(ws), f"  {k.lower()} \n", today=d1)
    assert act["ok"] is True
    assert act["active"] is True
    assert act["days_left"] == 10

    d2 = datetime.date(2026, 11, 25)
    st2 = licensing.get_license_status(str(ws), today=d2)
    assert st2["active"] is True
    assert st2["days_left"] == 7

    st_back = licensing.get_license_status(str(ws), today=datetime.date(2026, 11, 23))
    assert st_back["active"] is False
    assert st_back["status"] == "clock_tampered"

    lic_file = ws / "data" / "license.json"
    raw = json.loads(lic_file.read_text(encoding="utf-8"))
    raw["last_seen"] = "2020-01-01"
    lic_file.write_text(json.dumps(raw), encoding="utf-8")
    st_tamper = licensing.get_license_status(str(ws), today=d2)
    assert st_tamper["active"] is False
    assert st_tamper["status"] == "invalid"

    deact = licensing.deactivate_license(str(ws))
    assert deact["active"] is False
    assert deact["status"] == "missing"


def test_bridge_gate_blocks_export_until_activated(tmp_path, v2_keys):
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

    blocked = bridge.export_formats([1], "General", formats={"jpg": True})
    assert blocked["ok"] is False
    assert blocked.get("license_required") is True
    assert "clave" in (blocked.get("error") or "").lower()

    act = bridge.activate_license(v2_keys["PERM"])
    assert act["ok"] is True
    assert act["active"] is True
    assert bridge.get_license_status()["active"] is True
