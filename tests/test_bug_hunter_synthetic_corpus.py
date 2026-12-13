"""Pruebas del corpus sintético de la Auditoría (cartas A-D, dev-only).

Todo corre en ``tmp_path`` desechable sobre el fixture sintético; nunca se
tocan originales ni la app instalada. Cada carta debe pasar limpia (sin
findings ni omisiones) y su ``reproducer`` debe ser re-ejecutable.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.bug_hunter import personas as personas_mod  # noqa: E402
from tools.bug_hunter import synthetic_corpus as corpus  # noqa: E402
from tools.bug_hunter.schema import PERSONA_IDS, validate_hunt_payload  # noqa: E402

_DRIVE_RE = re.compile(r"[A-Za-z]:\\")

EXPECTED_CHECKS = [
    "check_carta_a_sencilla",
    "check_carta_b_tramposa",
    "check_carta_c_dos_sucursales",
    "check_carta_d_imprenta_y_recuperacion",
]

_ORIGINAL_IDS = ["prisas", "excel_sucio", "cartas_nuevas",
                 "agresivo", "ui_pantalla_chica", "imprenta"]


def _assert_clean(outcome, tmp_path: Path):
    assert outcome["skipped_reason"] is None, outcome["skipped_reason"]
    assert outcome["findings"] == [], [f.get("actual") for f in outcome["findings"]]
    for artifact in outcome["artifacts"]:
        assert str(tmp_path) not in artifact
        assert not _DRIVE_RE.search(artifact)


def test_corpus_persona_registered_without_breaking_original_six():
    assert list(PERSONA_IDS[:6]) == _ORIGINAL_IDS
    assert "corpus_auditoria" in PERSONA_IDS
    assert corpus.PERSONA_ID == "corpus_auditoria"
    meta = personas_mod.PERSONAS["corpus_auditoria"]
    assert meta["checks"] == EXPECTED_CHECKS
    assert list(corpus.CHECK_IDS) == EXPECTED_CHECKS
    for check_id in EXPECTED_CHECKS:
        assert check_id in personas_mod._CHECKS


def test_carta_a_sencilla(tmp_path):
    outcome = corpus.check_carta_a_sencilla(tmp_path / "a_out", None, {})
    _assert_clean(outcome, tmp_path)


def test_carta_b_tramposa(tmp_path):
    outcome = corpus.check_carta_b_tramposa(tmp_path / "b_out", None, {})
    _assert_clean(outcome, tmp_path)


def test_carta_c_dos_sucursales(tmp_path):
    outcome = corpus.check_carta_c_dos_sucursales(tmp_path / "c_out", None, {})
    _assert_clean(outcome, tmp_path)


def test_carta_d_imprenta_y_recuperacion(tmp_path):
    outcome = corpus.check_carta_d_imprenta_y_recuperacion(tmp_path / "d_out", None, {})
    _assert_clean(outcome, tmp_path)


def test_run_persona_corpus_and_rerun_finding(tmp_path):
    result = personas_mod.run_persona(
        "corpus_auditoria", tmp_path / "hunt",
        check_ids=["check_carta_b_tramposa"])
    assert result["checks_run"] == 1
    assert result["checks_passed"] == 1
    assert result["findings"] == []

    finding = {
        "bug_id": "BH-CORPUS_AUDITORIA-CHECK_CARTA_B_TRAMPOSA",
        "persona": "corpus_auditoria",
        "reproducer": {"persona": "corpus_auditoria",
                       "check_id": "check_carta_b_tramposa", "params": {}},
    }
    rerun = personas_mod.rerun_finding(finding, tmp_path / "rerun")
    assert rerun["status"] == "fixed", rerun


def test_corpus_finding_payload_validates_and_hides_paths(tmp_path):
    # Un finding sintético forzado debe validar contra el esquema y no
    # filtrar rutas de la máquina en artifacts/reproducer.
    finding = corpus._finding(
        "check_carta_a_sencilla", "Titulo", "high",
        ["Paso en %s" % tmp_path], "esperado", "actual", {},
        roots=(str(tmp_path),))
    assert finding["persona"] == "corpus_auditoria"
    assert finding["reproducer"] == {
        "persona": "corpus_auditoria",
        "check_id": "check_carta_a_sencilla",
        "params": {},
    }
    payload = {"schema": 1, "hunt_id": "hunt-corpus", "findings": [finding]}
    assert validate_hunt_payload(payload) == []
    assert str(tmp_path) not in str(finding)
