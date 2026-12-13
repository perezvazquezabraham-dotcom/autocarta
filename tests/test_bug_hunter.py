"""Pruebas del Sistema de Cacería de Bugs (tools/bug_hunter, solo dev).

Todo corre en ``tmp_path`` y rápido/determinista: ``personas.run_persona``
y ``personas.rerun_finding`` van mockeados, nunca se toca ``01_AUTOCARTA_APP``
ni ``02_CARTAS``.
"""
from __future__ import annotations

import json
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.bug_hunter import cli, personas as personas_mod, report, verifier  # noqa: E402
from tools.bug_hunter.promoter import generate_regression_test_code, promote_bug_to_test  # noqa: E402
from tools.bug_hunter.schema import (  # noqa: E402
    atomic_write_json,
    make_bug_finding,
    rel_path,
    validate_hunt_payload,
)

_DRIVE_RE = re.compile(r"[A-Za-z]:\\")


def _finding(bug_id="BH-001", **overrides):
    data = dict(
        bug_id=bug_id,
        persona="prisas",
        persona_label="El de las prisas",
        title="El precio se corta",
        severity="high",
        area="ui",
        summary="Al subir el precio se corta el último dígito.",
        steps_to_reproduce=["Abrir la carta", "Subir el precio a 1052"],
        expected="El precio se ve completo.",
        actual="Se corta el último dígito.",
        reproducer={"persona": "prisas", "check_id": "four_digit_jump", "params": {}},
        artifacts=["prisas/captura.png"],
        metrics={"checks": 1},
    )
    data.update(overrides)
    return make_bug_finding(**data)


def _bugs_payload(findings):
    return {"schema": 1, "hunt_id": "hunt-test-1", "version": "1.23.5", "findings": findings}


def _write_bugs(tmp_path: Path, findings, name="bugs.json") -> Path:
    path = tmp_path / name
    atomic_write_json(path, _bugs_payload(findings))
    return path


def _fake_rerun(by_bug):
    def rerun(finding, out_dir, app_dir=None):
        bug_id = str(finding.get("bug_id") or "")
        outcome = by_bug[bug_id]
        if isinstance(outcome, Exception):
            raise outcome
        return {"status": outcome, "detail": "detalle de %s" % bug_id}

    return rerun


def _patch_rerun(monkeypatch, by_bug):
    fake = _fake_rerun(by_bug)
    monkeypatch.setattr(verifier, "rerun_finding", fake)
    monkeypatch.setattr(personas_mod, "rerun_finding", fake)
    return fake


def _assert_no_machine_paths(text: str, tmp_path: Path) -> None:
    assert str(tmp_path) not in text
    assert tmp_path.as_posix() not in text
    assert not _DRIVE_RE.search(text), text[:400]


# ---------------------------------------------------------------------------
# schema.py
# ---------------------------------------------------------------------------

def test_make_bug_finding_normalizes_alias_and_copies():
    reproducer = {"persona": "prisas", "check_id": "x"}
    finding = _finding(
        severity="Alta",
        steps_to_reproduce="paso único",
        reproducer=reproducer,
    )
    assert finding["severity"] == "high"  # alias en español -> canónico
    assert finding["steps_to_reproduce"] == ["paso único"]
    assert finding["artifacts"] == ["prisas/captura.png"]
    reproducer["check_id"] = "mutado"
    assert finding["reproducer"]["check_id"] == "x"  # copia defensiva


def test_validate_hunt_payload_accepts_valid_payload():
    assert validate_hunt_payload(_bugs_payload([_finding()])) == []


def test_validate_hunt_payload_rejects_duplicate_bug_ids():
    errors = validate_hunt_payload(_bugs_payload([_finding(), _finding()]))
    assert any("duplicado" in e for e in errors), errors


def test_validate_hunt_payload_rejects_invalid_severity():
    finding = _finding()
    finding["severity"] = "extrema"
    errors = validate_hunt_payload(_bugs_payload([finding]))
    assert any("severidad inválida" in e for e in errors), errors


def test_validate_hunt_payload_rejects_absolute_path_leak(tmp_path):
    finding = _finding()
    finding["artifacts"] = [str(tmp_path / "captura.png")]
    errors = validate_hunt_payload(_bugs_payload([finding]))
    assert any("ruta absoluta" in e for e in errors), errors

    finding2 = _finding()
    finding2["reproducer"] = {"ruta": str(tmp_path / "captura.png")}
    errors2 = validate_hunt_payload(_bugs_payload([finding2]))
    assert any("ruta absoluta" in e for e in errors2), errors2


def test_rel_path_is_relative_and_never_exposes_drive(tmp_path):
    assert rel_path("./capturas/uno.png") == "capturas/uno.png"
    assert rel_path("solo/nombre.png") == "solo/nombre.png"

    inner = tmp_path / "sub" / "f.png"
    inner.parent.mkdir(parents=True)
    inner.write_text("x", encoding="utf-8")
    assert rel_path(inner, base=tmp_path) == "sub/f.png"
    # Fuera de la base: solo el nombre del archivo, sin unidad ni usuario.
    assert rel_path(inner, base=tmp_path / "otra") == "f.png"


def test_atomic_write_json_roundtrip_and_overwrite(tmp_path):
    path = tmp_path / "anidado" / "bugs.json"
    data = {"hunt_id": "hunt-test-1", "nota": "áéíóú", "findings": []}
    assert atomic_write_json(path, data) == path
    assert json.loads(path.read_text(encoding="utf-8")) == data
    assert list(path.parent.glob("*.tmp")) == []

    atomic_write_json(path, {"hunt_id": "hunt-test-2"})
    assert json.loads(path.read_text(encoding="utf-8"))["hunt_id"] == "hunt-test-2"
    assert list(path.parent.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# verifier.py
# ---------------------------------------------------------------------------

def test_verify_bugs_file_classifies_fixed_still_failing_and_error(tmp_path, monkeypatch):
    bugs = _write_bugs(tmp_path, [_finding("BH-001"), _finding("BH-002"), _finding("BH-003")])
    _patch_rerun(monkeypatch, {
        "BH-001": "fixed",
        "BH-002": "still_failing",
        "BH-003": RuntimeError("boom al re-probar"),
    })

    result = verifier.verify_bugs_file(bugs, tmp_path / "verify")

    assert result["summary"] == {"total": 3, "fixed": 1, "still_failing": 1, "error": 1}
    assert result["all_fixed"] is False
    assert [r["status"] for r in result["results"]] == ["fixed", "still_failing", "error"]
    assert "boom al re-probar" in result["results"][2]["detail"]


def test_verify_bugs_file_all_fixed_when_every_rerun_passes(tmp_path, monkeypatch):
    bugs = _write_bugs(tmp_path, [_finding("BH-001"), _finding("BH-002")])
    _patch_rerun(monkeypatch, {"BH-001": "fixed", "BH-002": "fixed"})

    result = verifier.verify_bugs_file(bugs, tmp_path / "verify")

    assert result["summary"] == {"total": 2, "fixed": 2, "still_failing": 0, "error": 0}
    assert result["all_fixed"] is True


# ---------------------------------------------------------------------------
# promoter.py
# ---------------------------------------------------------------------------

def test_generate_regression_test_code_compiles():
    code = generate_regression_test_code(_finding(title='Se corta con """ comillas'))
    compile(code, "test_regression_BH-001.py", "exec")
    assert "BH-001" in code
    assert '"fixed"' in code


def test_promote_bug_to_test_writes_compilable_file_in_tmp(tmp_path):
    bugs = _write_bugs(tmp_path, [_finding()])
    out_file = tmp_path / "promoted" / "test_regression_BH-001.py"

    result = promote_bug_to_test(bugs, "BH-001", out_file)

    assert result["ok"] is True
    assert result["bug_id"] == "BH-001"
    assert result["path"] == str(out_file)
    text = out_file.read_text(encoding="utf-8")
    assert "BH-001" in text
    compile(text, str(out_file), "exec")


def test_promote_unknown_bug_raises(tmp_path):
    bugs = _write_bugs(tmp_path, [_finding()])
    with pytest.raises(ValueError, match="no encontrado"):
        promote_bug_to_test(bugs, "BH-999", tmp_path / "x.py")


# ---------------------------------------------------------------------------
# report.py
# ---------------------------------------------------------------------------

def _hunt_data(tmp_path: Path):
    captura = str(tmp_path / "captura.png")
    return {
        "schema": 1,
        "hunt_id": "hunt-test-1",
        "version": "1.23.5",
        "generated_at": "2026-01-01T00:00:00+00:00",
        "summary": {"profiles_run": 1, "checks_passed": 3},
        "findings": [{
            "bug_id": "BH-001",
            "persona": "prisas",
            "title": "<script>alert(1)</script> se corta",
            "severity": "high",
            "steps": ["paso <b>uno</b>"],
            "expected": "se ve completo",
            "actual": "se corta",
            "artifacts": [captura],
            "reproducer": {"check_id": "four_digit_jump"},
        }],
        "profiles": [{
            "name": "prisas",
            "checks_passed": 3,
            "artifacts": [captura],
        }],
    }


def test_write_hunt_reports_files_escape_html_and_hide_machine_paths(tmp_path):
    paths = report.write_hunt_reports(tmp_path / "hunt", _hunt_data(tmp_path))

    assert paths["json"].name == "bugs.json" and paths["json"].is_file()
    assert paths["md"].name == "BUG_HUNT_REPORT.md" and paths["md"].is_file()
    assert paths["html"].name == "BUG_HUNT_REVIEW.html" and paths["html"].is_file()

    for path in paths.values():
        _assert_no_machine_paths(path.read_text(encoding="utf-8"), tmp_path)

    html_text = paths["html"].read_text(encoding="utf-8")
    assert "&lt;script&gt;" in html_text
    # En el JSON embebido del <script> solo se escapa el cierre (<\/script>);
    # la secuencia cruda completa del payload no debe aparecer en ninguna parte.
    assert "<script>alert(1)</script>" not in html_text
    assert "ArrowRight" in html_text
    assert "ArrowLeft" in html_text
    assert "captura.png" in html_text  # la evidencia queda como nombre relativo


def test_write_verify_reports_files_escape_html_and_hide_machine_paths(tmp_path):
    detalle = "ok en %s" % (tmp_path / "detalle.png")
    verify_data = {
        "version": "1.23.5",
        "generated_at": "2026-01-01T00:00:00+00:00",
        "results": [
            {"bug_id": "BH-001", "title": "<script>alert(2)</script>",
             "persona": "prisas", "severity": "high", "status": "fixed", "detail": detalle},
            {"bug_id": "BH-002", "title": "sigue cortando",
             "persona": "prisas", "severity": "low", "status": "still_failing",
             "detail": "aún falla"},
        ],
    }
    paths = report.write_verify_reports(tmp_path / "verify", verify_data)

    assert paths["json"].name == "verify.json" and paths["json"].is_file()
    assert paths["md"].name == "VERIFY_REPORT.md" and paths["md"].is_file()
    assert paths["html"].name == "VERIFY_REPORT.html" and paths["html"].is_file()

    for path in paths.values():
        _assert_no_machine_paths(path.read_text(encoding="utf-8"), tmp_path)

    html_text = paths["html"].read_text(encoding="utf-8")
    assert "&lt;script&gt;" in html_text
    assert "<script>alert" not in html_text
    # Nota: VERIFY_REPORT.html no lleva JS (script=None en report.py), por eso
    # la navegación ArrowRight/ArrowLeft solo se exige en BUG_HUNT_REVIEW.html.


# ---------------------------------------------------------------------------
# cli.py
# ---------------------------------------------------------------------------

def _fake_personas_module(findings_by_persona):
    def run_persona(persona_id, out_dir, app_dir=None):
        findings = [dict(f) for f in findings_by_persona.get(persona_id, [])]
        return {"findings": findings, "checks_passed": 2, "checks_run": 2, "artifacts": []}

    return types.SimpleNamespace(
        run_persona=run_persona,
        PERSONAS={"prisas": {"label": "El de las prisas"}},
        PERSONA_IDS=["prisas"],
    )


def _raw_finding():
    return {
        "title": "El precio se corta",
        "severity": "high",
        "persona": "prisas",
        "summary": "Se corta el último dígito.",
        "steps_to_reproduce": ["Subir el precio a 1052"],
        "expected": "se ve completo",
        "actual": "se corta",
        "area": "ui",
        "reproducer": {"persona": "prisas", "check_id": "four_digit_jump", "params": {}},
    }


def test_cli_hunt_without_bugs_exits_0(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "personas", _fake_personas_module({"prisas": []}))
    out_dir = tmp_path / "hunt"

    rc = cli.main(["hunt", "--personas", "prisas", "--out-dir", str(out_dir)])

    assert rc == 0
    data = json.loads((out_dir / "bugs.json").read_text(encoding="utf-8"))
    assert data["findings"] == []


def test_cli_hunt_with_bugs_exits_2(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "personas", _fake_personas_module({"prisas": [_raw_finding()]}))
    out_dir = tmp_path / "hunt"

    rc = cli.main(["hunt", "--personas", "prisas", "--out-dir", str(out_dir)])

    assert rc == 2
    data = json.loads((out_dir / "bugs.json").read_text(encoding="utf-8"))
    assert [f["bug_id"] for f in data["findings"]] == ["BH-001"]


def test_cli_hunt_with_no_fail_on_bugs_exits_0(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "personas", _fake_personas_module({"prisas": [_raw_finding()]}))
    out_dir = tmp_path / "hunt"

    rc = cli.main([
        "hunt", "--personas", "prisas", "--out-dir", str(out_dir), "--no-fail-on-bugs",
    ])

    assert rc == 0
    assert (out_dir / "bugs.json").is_file()


def test_cli_verify_exits_0_when_all_fixed(tmp_path, monkeypatch):
    bugs = _write_bugs(tmp_path, [_finding()])
    _patch_rerun(monkeypatch, {"BH-001": "fixed"})

    rc = cli.main(["verify", str(bugs), "--out-dir", str(tmp_path / "v1")])

    assert rc == 0
    assert (tmp_path / "v1" / "verify.json").is_file()


def test_cli_verify_exits_1_when_still_failing(tmp_path, monkeypatch):
    bugs = _write_bugs(tmp_path, [_finding()])
    _patch_rerun(monkeypatch, {"BH-001": "still_failing"})

    rc = cli.main(["verify", str(bugs), "--out-dir", str(tmp_path / "v1")])

    assert rc == 1
    assert (tmp_path / "v1" / "verify.json").is_file()


def test_cli_promote_writes_test_in_tmp(tmp_path):
    bugs = _write_bugs(tmp_path, [_finding()])
    out_file = tmp_path / "test_regression_BH-001.py"

    rc = cli.main(["promote", str(bugs), "BH-001", "--out", str(out_file)])

    assert rc == 0
    text = out_file.read_text(encoding="utf-8")
    assert "BH-001" in text
    compile(text, str(out_file), "exec")


def test_cli_list_shows_saved_hunts(tmp_path, capsys):
    root = tmp_path / "hunts"
    _write_bugs(root / "hunt1", [_finding()], name="bugs.json")

    rc = cli.main(["list", "--root", str(root)])

    assert rc == 0
    out = capsys.readouterr().out
    assert "hunt-test-1" in out
    assert "bugs=1" in out

    empty = tmp_path / "vacio"
    empty.mkdir()
    assert cli.main(["list", "--root", str(empty)]) == 0
    assert "Sin cacerías" in capsys.readouterr().out
