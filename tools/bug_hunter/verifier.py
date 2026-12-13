"""Verificador de bugs de la Cacería: re-ejecuta cada finding y clasifica.

Para cada bug llama a ``personas.rerun_finding(finding, out_dir,
app_dir=app_dir)`` y lo clasifica en ``fixed`` | ``still_failing`` |
``error``. Si la re-ejecución explota, el bug queda en ``error`` con el
detalle de la excepción en vez de tumbar toda la verificación.
"""
from __future__ import annotations

import inspect
import json
import re
import sys
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from .schema import DEFAULT_OUT_ROOT, REPO_ROOT, SCHEMA_VERSION, rel_path

try:  # lookup por módulo (parcheable en tests vía personas.rerun_finding)
    from . import personas as _personas_mod
except Exception:  # personas.py puede aún no existir mientras se integra
    _personas_mod = None  # type: ignore[assignment]

try:
    from .personas import rerun_finding as _rerun_finding_fn
except Exception:
    _rerun_finding_fn = None  # type: ignore[assignment]

_ORIGINAL_PERSONAS = _personas_mod
_ORIGINAL_RERUN = _rerun_finding_fn

# Nombres visibles para parches estilo ``verifier.personas`` / ``verifier.rerun_finding``.
personas = _personas_mod  # type: ignore[assignment]
rerun_finding = _rerun_finding_fn  # type: ignore[assignment]

_FIXED_WORDS = {
    "fixed", "pass", "passed", "passing", "ok", "success", "succeeded",
    "resolved", "no_repro", "not_reproduced", "gone",
}
_STILL_WORDS = {
    "still_failing", "failing", "failed", "reproduced", "still_present",
    "present", "open", "exists", "bug_present", "not_fixed",
}
_ERROR_WORDS = {"error", "errored", "exception", "crash", "crashed", "unknown"}


def _sanitize_id(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value)).strip("._-") or "bug"
    return text


def _load_findings(bugs_json_path: Path) -> tuple[dict, list]:
    data = json.loads(Path(bugs_json_path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return {"findings": data}, list(data)
    if not isinstance(data, Mapping):
        raise ValueError("bugs.json debe ser un objeto JSON con findings[]")
    payload = dict(data)
    if payload.get("bug_id") and "findings" not in payload and "bugs" not in payload:
        return payload, [payload]
    findings = payload.get("findings")
    if findings is None:
        findings = payload.get("bugs")
    if findings is None:
        findings = payload.get("results") or []
    if isinstance(findings, Mapping):
        findings = list(findings.values())
    if not isinstance(findings, list):
        raise ValueError("findings debe ser una lista en bugs.json")
    return payload, list(findings)


def _app_version(payload_version="") -> str:
    if payload_version:
        return str(payload_version)
    version_file = REPO_ROOT / "VERSION"
    try:
        text = version_file.read_text(encoding="utf-8").strip().splitlines()
        if text:
            return text[0].strip()
    except OSError:
        pass
    try:
        from autocarta import __version__  # type: ignore

        return str(__version__)
    except Exception:
        return ""


def _resolve_rerun():
    """Función de re-ejecución vigente, respetando parches habituales de test."""
    patched_mod = globals().get("personas")
    if (
        patched_mod is not None
        and patched_mod is not _ORIGINAL_PERSONAS
        and hasattr(patched_mod, "rerun_finding")
    ):
        return patched_mod.rerun_finding
    patched_fn = globals().get("rerun_finding")
    if patched_fn is not None and patched_fn is not _ORIGINAL_RERUN:
        return patched_fn
    fresh = sys.modules.get(__package__ + ".personas") if __package__ else None
    if fresh is not None and hasattr(fresh, "rerun_finding"):
        return fresh.rerun_finding
    if patched_mod is not None and hasattr(patched_mod, "rerun_finding"):
        return patched_mod.rerun_finding
    if fresh is not None:  # intento de importación tardía (integración en curso)
        try:
            from . import personas as late  # type: ignore

            if hasattr(late, "rerun_finding"):
                return late.rerun_finding
        except Exception:
            pass
    if patched_fn is not None:
        return patched_fn
    raise ImportError("personas.rerun_finding no disponible")


def _call_rerun(func, finding: dict, out_dir: Path, app_dir: Path | None):
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return func(finding, out_dir, app_dir=app_dir)
    params = sig.parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if "app_dir" in params or has_var_kw:
        return func(finding, out_dir, app_dir=app_dir)
    return func(finding, out_dir)


def _status_from_word(word) -> str | None:
    if word is None:
        return None
    text = str(word).strip().lower().replace(" ", "_").replace("-", "_")
    if text in _FIXED_WORDS:
        return "fixed"
    if text in _STILL_WORDS:
        return "still_failing"
    if text in _ERROR_WORDS:
        return "error"
    return None


def _first_detail(mapping: Mapping) -> str:
    for key in ("detail", "message", "error", "reason", "summary", "output"):
        value = mapping.get(key)
        if value:
            return str(value)
    return ""


def _normalize_result(result, finding: Mapping) -> tuple[str, str, list]:
    """(status, detail, artifacts) desde el retorno crudo de rerun_finding."""
    fallback_artifacts = list(finding.get("artifacts") or []) if isinstance(finding, Mapping) else []

    def artifacts_from(value) -> list:
        if value is None:
            return list(fallback_artifacts)
        if isinstance(value, (list, tuple)):
            return list(value)
        return [value]

    if isinstance(result, bool):
        status = "fixed" if result else "still_failing"
        return status, "", artifacts_from(None)
    if isinstance(result, (list, tuple)):
        status = _status_from_word(result[0]) if result else None
        if result and isinstance(result[0], bool):
            status = "fixed" if result[0] else "still_failing"
        detail = str(result[1]) if len(result) > 1 and result[1] else ""
        arts = artifacts_from(result[2]) if len(result) > 2 else artifacts_from(None)
        return status or "error", detail, arts
    if isinstance(result, Mapping):
        status = None
        for key in ("status", "result", "outcome", "state"):
            status = _status_from_word(result.get(key))
            if status:
                break
        if status is None and "fixed" in result:
            status = "fixed" if result.get("fixed") else "still_failing"
        if status is None and "reproduced" in result:
            status = "still_failing" if result.get("reproduced") else "fixed"
        if status is None:
            status = "error"
        detail = _first_detail(result)
        if status == "error" and not detail:
            detail = "rerun_finding no devolvió un status reconocible: %r" % (dict(result),)
        return status, detail, artifacts_from(result.get("artifacts"))
    if result is None:
        return "error", "rerun_finding no devolvió resultado", artifacts_from(None)
    # Objeto con atributos (dataclass/namedtuple de otro diseño).
    status = _status_from_word(getattr(result, "status", None))
    if status is None and hasattr(result, "fixed"):
        status = "fixed" if getattr(result, "fixed") else "still_failing"
    detail = ""
    for attr in ("detail", "message", "error", "reason"):
        if getattr(result, attr, None):
            detail = str(getattr(result, attr))
            break
    return status or "error", detail, artifacts_from(getattr(result, "artifacts", None))


def _rel_artifact(value, bug_out_dir: Path) -> str:
    text = value.as_posix() if isinstance(value, Path) else str(value)
    candidate = Path(text)
    if not candidate.is_absolute():
        return text.replace("\\", "/")
    for base in (bug_out_dir, REPO_ROOT):
        try:
            return candidate.resolve().relative_to(Path(base).resolve()).as_posix()
        except (OSError, ValueError):
            continue
    return rel_path(candidate)


def verify_bugs_file(
    bugs_json_path: Path,
    out_dir: Path | None = None,
    app_dir: Path | None = None,
    bug_ids: list[str] | None = None,
) -> dict:
    """Re-ejecuta los bugs de ``bugs_json_path`` y devuelve el payload de verificación."""
    bugs_json_path = Path(bugs_json_path)
    payload, findings = _load_findings(bugs_json_path)

    now = datetime.now(timezone.utc)
    verify_id = "verify-%s-%s" % (now.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6])
    resolved_out = Path(out_dir) if out_dir is not None else DEFAULT_OUT_ROOT / "verify" / verify_id
    resolved_out.mkdir(parents=True, exist_ok=True)
    resolved_app_dir = Path(app_dir) if app_dir is not None else None

    wanted = None
    if bug_ids:
        if isinstance(bug_ids, str):
            wanted_list = [b.strip() for b in re.split(r"[,\s]+", bug_ids) if b.strip()]
        else:
            wanted_list = [str(b).strip() for b in bug_ids if str(b).strip()]  # type: ignore[union-attr]
        wanted = set(wanted_list) if wanted_list else None

    selected: list[tuple[int, dict]] = []
    for index, raw in enumerate(findings):
        finding = dict(raw) if isinstance(raw, Mapping) else {"title": str(raw)}
        bug_id = str(finding.get("bug_id") or "")
        if wanted is not None and bug_id not in wanted:
            continue
        selected.append((index, finding))

    try:
        rerun_func = _resolve_rerun()
        rerun_error = ""
    except Exception as exc:  # sin personas todavía: todo queda en error, sin tumbar el reporte
        rerun_func = None
        rerun_error = "%s: %s" % (type(exc).__name__, exc)

    results: list[dict] = []
    counts = {"fixed": 0, "still_failing": 0, "error": 0}
    for index, finding in selected:
        bug_id = str(finding.get("bug_id") or "BH-%03d" % (index + 1))
        bug_out = resolved_out / _sanitize_id(bug_id)
        bug_out.mkdir(parents=True, exist_ok=True)
        start = time.perf_counter()
        measured_duration = 0.0
        result_duration = None
        if rerun_func is None:
            status, detail, raw_artifacts = "error", rerun_error, []
        else:
            try:
                raw_result = _call_rerun(rerun_func, finding, bug_out, resolved_app_dir)
                status, detail, raw_artifacts = _normalize_result(raw_result, finding)
                if isinstance(raw_result, Mapping):
                    candidate = raw_result.get("duration_s", raw_result.get("duration"))
                    if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                        result_duration = float(candidate)
            except Exception as exc:
                status = "error"
                detail = "%s: %s" % (type(exc).__name__, exc)
                raw_artifacts = []
        measured_duration = round(time.perf_counter() - start, 3)
        duration_s = result_duration if result_duration is not None else measured_duration
        counts[status] = counts.get(status, 0) + 1
        results.append({
            "bug_id": bug_id,
            "title": str(finding.get("title") or ""),
            "persona": str(finding.get("persona") or ""),
            "severity": str(finding.get("severity") or ""),
            "status": status,
            "detail": detail,
            "duration_s": round(float(duration_s), 3),
            "artifacts": [_rel_artifact(item, bug_out) for item in raw_artifacts],
        })

    total = len(results)
    return {
        "schema": SCHEMA_VERSION,
        "verify_id": verify_id,
        "source_hunt_id": str(payload.get("hunt_id") or payload.get("run_id") or ""),
        "generated_at": now.isoformat(),
        "version": _app_version(payload.get("version")),
        "summary": {
            "total": total,
            "fixed": counts["fixed"],
            "still_failing": counts["still_failing"],
            "error": counts["error"],
        },
        "all_fixed": counts["still_failing"] == 0 and counts["error"] == 0,
        "results": results,
    }


__all__ = [
    "verify_bugs_file",
    "personas",
    "rerun_finding",
]
