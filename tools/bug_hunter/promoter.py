"""Promotor de bugs a tests de regresión (dev-only).

Genera un test ``pytest`` limpio y válido a partir de un finding de la
cacería: documenta el bug (título, perfil, pasos, esperado vs real) y exige
que ``rerun_finding`` confirme ``status == "fixed"``. Por defecto el archivo
va a ``out/bug_hunter/promoted/`` para no ensuciar ``tests/`` salvo que el
usuario pase explícitamente ``--out tests/...`` en la CLI.
"""
from __future__ import annotations

import json
import pprint
import re
from collections.abc import Mapping
from pathlib import Path

from .schema import DEFAULT_OUT_ROOT, REPO_ROOT, atomic_write_text

_REPO_POSIX = REPO_ROOT.as_posix()


def _load_findings(bugs_json_path: Path) -> list:
    data = json.loads(Path(bugs_json_path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return list(data)
    if not isinstance(data, Mapping):
        raise ValueError("bugs.json debe ser un objeto JSON con findings[]")
    if data.get("bug_id") and "findings" not in data and "bugs" not in data:
        return [dict(data)]
    findings = data.get("findings")
    if findings is None:
        findings = data.get("bugs")
    if findings is None:
        findings = data.get("results") or []
    if isinstance(findings, Mapping):
        findings = list(findings.values())
    if not isinstance(findings, list):
        raise ValueError("findings debe ser una lista en bugs.json")
    return list(findings)


def _scrub(value):
    """Quita el prefijo absoluto del repo en cadenas (JSON/código sin rutas de máquina)."""
    if isinstance(value, str):
        posix = value.replace("\\", "/")
        if posix.lower().startswith(_REPO_POSIX.lower() + "/"):
            return posix[len(_REPO_POSIX) + 1:]
        if posix.lower() == _REPO_POSIX.lower():
            return ""
        return value
    if isinstance(value, Mapping):
        return {str(key): _scrub(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(item) for item in value]
    return value


def _one_line(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _sanitize_ident(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_]+", "_", str(value)).strip("_")
    return text or "bug"


def _sanitize_filename(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value)).strip("._-")
    return text or "bug"


def generate_regression_test_code(finding: dict) -> str:
    """Código pytest válido que documenta el bug y exige ``status == "fixed"``."""
    if not isinstance(finding, Mapping):
        raise ValueError("finding debe ser un objeto")
    data = _scrub(dict(finding))
    bug_id = str(data.get("bug_id") or "BH-000")
    persona = str(data.get("persona") or "")
    persona_label = str(data.get("persona_label") or persona)
    title = _one_line(data.get("title"))
    severity = _one_line(data.get("severity"))
    area = _one_line(data.get("area"))
    summary = _one_line(data.get("summary"))
    expected = _one_line(data.get("expected"))
    actual = _one_line(data.get("actual"))
    steps_raw = data.get("steps_to_reproduce") or data.get("steps") or []
    if isinstance(steps_raw, str):
        steps = [steps_raw]
    else:
        steps = [_one_line(step) for step in steps_raw]
    func_name = "test_regression_" + _sanitize_ident(bug_id)
    # El docstring generado no debe romperse si el texto trae triple comilla.
    title = title.replace('"""', "'''")
    summary = summary.replace('"""', "'''")
    expected = expected.replace('"""', "'''")
    actual = actual.replace('"""', "'''")
    steps = [step.replace('"""', "'''") for step in steps]

    lines: list[str] = [
        "# Regresión %s — %s" % (bug_id, title),
        "# Bug de la Cacería de Bugs Reproducibles (promovido automáticamente).",
        "# Perfil: %s (%s)" % (persona_label, persona),
        "# Severidad: %s | Área: %s" % (severity, area),
    ]
    if summary:
        lines.append("# Resumen: %s" % summary)
    lines.append("# Pasos para reproducir:")
    if steps:
        for number, step in enumerate(steps, start=1):
            lines.append("#   %d. %s" % (number, step))
    else:
        lines.append("#   (sin pasos registrados; ver el reproducer embebido abajo)")
    lines.append("# Esperado: %s" % expected)
    lines.append("# Real al detectar el bug: %s" % actual)
    lines += [
        "#",
        "# Este test pasa cuando el bug está corregido:",
        "# personas.rerun_finding(finding, tmp_path) debe dar status == \"fixed\".",
        '"""Test de regresión para %s: %s.' % (bug_id, title),
        "",
        "Perfil: %s (%s) · Severidad: %s · Área: %s." % (persona_label, persona, severity, area),
        "",
        "Pasos para reproducir:",
    ]
    if steps:
        lines += ["%d. %s" % (number, step) for number, step in enumerate(steps, start=1)]
    else:
        lines.append("(sin pasos registrados; ver el reproducer embebido abajo)")
    lines += [
        "",
        "Esperado: %s" % expected,
        "Real al detectar el bug: %s" % actual,
        '"""',
        "from __future__ import annotations",
        "",
        "import tempfile",
        "from pathlib import Path",
        "",
        "# Finding completo (con su reproducer) tal como salió en bugs.json.",
        "_FINDING = " + pprint.pformat(data, width=88, sort_dicts=False),
        "",
        "",
        "def %s(tmp_path=None):" % func_name,
        "    from tools.bug_hunter import personas",
        "",
        "    if tmp_path is None:",
        '        tmp_path = Path(tempfile.mkdtemp(prefix="bug_hunter_rerun_"))',
        "    finding = dict(_FINDING)",
        "    result = personas.rerun_finding(finding, tmp_path)",
        "    if isinstance(result, bool):",
        '        status = "fixed" if result else "still_failing"',
        "    elif isinstance(result, dict):",
        '        status = result.get("status")',
        "    else:",
        '        status = getattr(result, "status", None)',
        '    assert status == "fixed", (',
        '        "La regresión " + ' + repr(bug_id)
        + ' + " sigue presente: status=" + repr(status)',
        '        + " resultado de rerun_finding: " + repr(result)',
        "    )",
        "",
    ]
    return "\n".join(lines)


def promote_bug_to_test(
    bugs_json_path: Path, bug_id: str, out_file: Path | None = None
) -> dict:
    """Encuentra ``bug_id`` en bugs.json y escribe su test de regresión (atómico)."""
    findings = _load_findings(Path(bugs_json_path))
    target = None
    for raw in findings:
        if isinstance(raw, Mapping) and str(raw.get("bug_id") or "") == str(bug_id):
            target = dict(raw)
            break
    if target is None:
        raise ValueError("bug no encontrado: %s" % bug_id)
    code = generate_regression_test_code(target)
    if out_file is None:
        out_path = (
            DEFAULT_OUT_ROOT
            / "promoted"
            / ("test_regression_%s.py" % _sanitize_filename(str(bug_id)))
        )
    else:
        out_path = Path(out_file)
    atomic_write_text(out_path, code)
    return {"ok": True, "bug_id": str(bug_id), "path": str(out_path)}


__all__ = [
    "generate_regression_test_code",
    "promote_bug_to_test",
]
