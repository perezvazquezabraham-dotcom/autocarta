"""Esquema compartido de la Cacería de Bugs Reproducibles (dev-only).

Contrato único que importan ``personas.py``, ``verifier.py``,
``promoter.py``, ``report.py`` y ``cli.py``: constantes, escritura atómica,
rutas relativas sin datos de la máquina y validación del payload de cacería.
Solo stdlib.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path

SCHEMA_VERSION = 1

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT_ROOT = REPO_ROOT / "out" / "bug_hunter"

SEVERITIES = ("critical", "high", "medium", "low")

PERSONA_IDS = (
    "prisas",
    "excel_sucio",
    "cartas_nuevas",
    "agresivo",
    "ui_pantalla_chica",
    "imprenta",
    "corpus_auditoria",
)

_SEVERITY_ALIASES = {
    "critica": "critical",
    "crítica": "critical",
    "alta": "high",
    "media": "medium",
    "mediana": "medium",
    "baja": "low",
    "blocking": "critical",
    "grave": "high",
}

_ABS_PATH_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|/Users/|/home/)")

_REQUIRED_TOP_KEYS = ("schema", "hunt_id", "findings")
_REQUIRED_FINDING_KEYS = ("bug_id", "persona", "title", "severity")


def atomic_write_text(path: Path, text: str) -> Path:
    """Escribe ``text`` (UTF-8) en ``path`` de forma atómica (temp + os.replace)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def atomic_write_json(path: Path, data: dict) -> Path:
    """Serializa ``data`` como JSON (indent=2, ensure_ascii=False) y escribe atómico."""
    text = json.dumps(data, indent=2, ensure_ascii=False, default=str)
    return atomic_write_text(Path(path), text + "\n")


def rel_path(path: Path | str, base: Path | None = None) -> str:
    """Ruta relativa con ``/``; nunca expone unidad ni usuario de la máquina.

    Si la ruta no puede relativizarse contra ``base`` (o el repo/cwd),
    devuelve solo el nombre del archivo.
    """
    p = Path(path)
    if not p.is_absolute():
        text = p.as_posix()
        while text.startswith("./"):
            text = text[2:]
        return text or "."
    bases = [Path(base).resolve()] if base is not None else [REPO_ROOT, Path.cwd().resolve()]
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    for root in bases:
        try:
            return resolved.relative_to(root).as_posix()
        except ValueError:
            continue
    return p.name


def _norm_severity(severity: str) -> str:
    text = str(severity).strip().lower()
    return _SEVERITY_ALIASES.get(text, text)


def _posix_artifact(value) -> str:
    if isinstance(value, Path):
        text = value.as_posix()
    else:
        text = str(value)
    if Path(text).is_absolute():
        return rel_path(text)
    return text.replace("\\", "/")


def make_bug_finding(
    *,
    bug_id: str,
    persona: str,
    persona_label: str,
    title: str,
    severity: str,
    area: str,
    summary: str,
    steps_to_reproduce: list[str],
    expected: str,
    actual: str,
    reproducer: dict,
    artifacts: list[str] | None = None,
    metrics: dict | None = None,
) -> dict:
    """Arma un finding con el contrato completo de la cacería (copia defensiva)."""
    if isinstance(steps_to_reproduce, str):
        steps: list[str] = [steps_to_reproduce]
    else:
        steps = [str(step) for step in (steps_to_reproduce or [])]
    if isinstance(reproducer, Mapping):
        repro: dict = dict(reproducer)
    elif reproducer is None:
        repro = {}
    else:
        repro = {"detail": str(reproducer)}
    if isinstance(metrics, Mapping):
        mets: dict = dict(metrics)
    elif metrics is None:
        mets = {}
    else:
        mets = {"value": metrics}
    return {
        "bug_id": str(bug_id),
        "persona": str(persona),
        "persona_label": str(persona_label) if persona_label else str(persona),
        "title": str(title),
        "severity": _norm_severity(severity),
        "area": str(area),
        "summary": str(summary),
        "steps_to_reproduce": steps,
        "expected": str(expected),
        "actual": str(actual),
        "reproducer": repro,
        "artifacts": [_posix_artifact(item) for item in (artifacts or [])],
        "metrics": mets,
    }


def _contains_absolute_path(value) -> bool:
    if isinstance(value, str):
        return bool(_ABS_PATH_RE.match(value.strip()))
    if isinstance(value, Mapping):
        return any(_contains_absolute_path(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_absolute_path(v) for v in value)
    return False


def validate_hunt_payload(data: dict) -> list[str]:
    """Errores de estructura de un payload de cacería (lista vacía = válido)."""
    if not isinstance(data, Mapping):
        return ["payload no es un objeto JSON"]
    errors: list[str] = []
    for key in _REQUIRED_TOP_KEYS:
        if key not in data:
            errors.append("falta clave requerida: %s" % key)
    if "schema" in data and data.get("schema") != SCHEMA_VERSION:
        errors.append("schema debe ser %r" % SCHEMA_VERSION)
    if "hunt_id" in data and not str(data.get("hunt_id") or "").strip():
        errors.append("hunt_id debe ser una cadena no vacía")
    if "summary" in data and not isinstance(data.get("summary"), Mapping):
        errors.append("summary debe ser un objeto")
    if "personas" in data and not isinstance(data.get("personas"), (list, tuple, str)):
        errors.append("personas debe ser una lista")
    if "checks" in data and not isinstance(data.get("checks"), (int, list, tuple)):
        errors.append("checks debe ser un entero o una lista")
    if "findings" not in data:
        return errors
    findings = data.get("findings")
    if not isinstance(findings, (list, tuple)):
        errors.append("findings debe ser una lista")
        return errors
    seen: set[str] = set()
    for index, finding in enumerate(findings):
        where = "findings[%d]" % index
        if not isinstance(finding, Mapping):
            errors.append("%s debe ser un objeto" % where)
            continue
        for key in _REQUIRED_FINDING_KEYS:
            if key not in finding or finding.get(key) in (None, ""):
                errors.append("%s: falta %s" % (where, key))
        if finding.get("severity") not in (None, ""):
            if _norm_severity(str(finding.get("severity"))) not in SEVERITIES:
                errors.append("%s: severidad inválida: %r" % (where, finding.get("severity")))
        bug_id = str(finding.get("bug_id") or "")
        if bug_id:
            if bug_id in seen:
                errors.append("%s: bug_id duplicado: %s" % (where, bug_id))
            seen.add(bug_id)
        steps = finding.get("steps_to_reproduce")
        if steps is not None and not (
            isinstance(steps, (list, tuple)) and all(isinstance(s, str) for s in steps)
        ):
            errors.append("%s: steps_to_reproduce debe ser una lista de cadenas" % where)
        if "reproducer" in finding and not isinstance(finding.get("reproducer"), Mapping):
            errors.append("%s: reproducer debe ser un objeto" % where)
        if "metrics" in finding and not isinstance(finding.get("metrics"), Mapping):
            errors.append("%s: metrics debe ser un objeto" % where)
        artifacts = finding.get("artifacts")
        if artifacts is not None and not isinstance(artifacts, (list, tuple)):
            errors.append("%s: artifacts debe ser una lista" % where)
        if _contains_absolute_path(artifacts) or _contains_absolute_path(finding.get("reproducer")):
            errors.append("%s: ruta absoluta de máquina en artifacts/reproducer" % where)
    return errors


__all__ = [
    "SCHEMA_VERSION",
    "REPO_ROOT",
    "DEFAULT_OUT_ROOT",
    "SEVERITIES",
    "PERSONA_IDS",
    "atomic_write_text",
    "atomic_write_json",
    "rel_path",
    "make_bug_finding",
    "validate_hunt_payload",
]
