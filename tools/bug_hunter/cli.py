"""CLI de la Cacería de Bugs: ``hunt`` / ``verify`` / ``promote`` / ``list``.

Uso (desde la raíz del repo): ``python -m tools.bug_hunter <comando> ...``

- ``hunt`` corre perfiles de ``personas.run_persona``, numera los hallazgos
  ``BH-001``, ``BH-002``... y escribe ``bugs.json`` + reportes (Markdown/HTML)
  vía ``report.write_hunt_reports``. Sale 0 sin bugs (o con
  ``--no-fail-on-bugs``) y 2 si hubo bugs.
- ``verify`` re-ejecuta un ``bugs.json`` vía ``verifier.verify_bugs_file`` y
  escribe sus reportes. Sale 0 solo si todo quedó corregido; si no, 1.
- ``promote`` convierte un bug en test de regresión (``promoter``).
- ``list`` muestra las cacerías guardadas bajo ``out/bug_hunter``.

Solo stdlib + módulos de ``tools/bug_hunter/``; las escrituras van por
``schema``/``report`` (atómicas) y sin rutas absolutas en los reportes.
"""
from __future__ import annotations

import argparse
import inspect
import json
import re
import sys
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from . import report as _report
from .promoter import promote_bug_to_test
from .schema import (
    DEFAULT_OUT_ROOT,
    PERSONA_IDS,
    REPO_ROOT,
    SCHEMA_VERSION,
    SEVERITIES,
    make_bug_finding,
    rel_path,
    validate_hunt_payload,
)
from .verifier import verify_bugs_file

try:  # lookup por módulo, parcheable en tests vía cli.personas
    from . import personas as _personas_mod
except Exception:  # personas.py puede no estar aún al integrar
    _personas_mod = None  # type: ignore[assignment]

personas = _personas_mod  # type: ignore[assignment]
_ORIGINAL_PERSONAS = _personas_mod

_SEV_ALIASES = {
    "critica": "critical", "crítica": "critical", "critico": "critical",
    "crítico": "critical", "blocking": "critical", "blocker": "critical",
    "grave": "high", "alta": "high", "alto": "high",
    "media": "medium", "mediana": "medium", "medio": "medium",
    "baja": "low", "bajo": "low",
}
_PASSED_WORDS = {"passed", "pass", "ok", "fixed", "true"}
_FULL_FINDING_KEYS = {
    "bug_id", "persona", "persona_label", "title", "severity", "area",
    "summary", "steps_to_reproduce", "expected", "actual", "reproducer",
    "artifacts", "metrics",
}
_KNOWN_FINDING_KEYS = _FULL_FINDING_KEYS | {
    "id", "label", "perfil", "profile", "titulo", "name", "severidad",
    "location", "ubicacion", "description", "descripcion", "details",
    "steps", "pasos", "how_to_reproduce", "repro_steps", "esperado",
    "obtenido", "actual_behavior", "evidence", "images", "files",
    "check", "check_name",
}


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp_id(prefix: str) -> str:
    return "%s-%s-%s" % (prefix, _now().strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:6])


def _app_version() -> str:
    try:
        lines = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip().splitlines()
        if lines and lines[0].strip():
            return lines[0].strip()
    except OSError:
        pass
    try:
        from autocarta import __version__  # type: ignore

        return str(__version__)
    except Exception:
        return ""


def _display(path) -> str:
    """Ruta para pantalla: relativa al repo si se puede; si no, tal cual."""
    p = Path(path)
    try:
        return p.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)


def _resolve_personas():
    patched = globals().get("personas")
    if patched is not None and patched is not _ORIGINAL_PERSONAS:
        return patched
    fresh = sys.modules.get(__package__ + ".personas") if __package__ else None
    if fresh is not None:
        return fresh
    if patched is not None:
        return patched
    from . import personas as late  # type: ignore

    return late


def _norm_severity(value) -> str:
    text = str(value or "").strip().lower()
    if text in SEVERITIES:
        return text
    return _SEV_ALIASES.get(text, "medium")


def _int_or_none(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _passed_count(raw):
    number = _int_or_none(raw)
    if number is not None:
        return number
    if isinstance(raw, Mapping):
        for key in ("passed", "checks_passed", "ok", "count"):
            found = _int_or_none(raw.get(key))
            if found is not None:
                return found
        return None
    if isinstance(raw, (list, tuple)):
        total = 0
        for item in raw:
            if isinstance(item, Mapping):
                status = str(item.get("status") or item.get("result") or "").strip().lower()
                if item.get("passed") is True or status in _PASSED_WORDS:
                    total += 1
            elif item is True:
                total += 1
        return total
    return None


def _call_run_persona(func, persona_id: str, out_dir: Path, app_dir: Path | None):
    """Llama ``run_persona`` pasando ``app_dir`` solo si la función lo acepta."""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return func(persona_id, out_dir, app_dir=app_dir)
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if "app_dir" in params or has_var_kw:
        return func(persona_id, out_dir, app_dir=app_dir)
    return func(persona_id, out_dir)


def _rel_artifact(value, base: Path | None) -> str:
    text = str(value or "").strip()
    if not text:
        return text
    candidate = Path(text)
    if candidate.is_absolute():
        for root in (base, REPO_ROOT):
            if root is None:
                continue
            try:
                return candidate.resolve().relative_to(Path(root).resolve()).as_posix()
            except (OSError, ValueError):
                continue
        return rel_path(candidate)
    return text.replace("\\", "/")


def _rebase_artifact(value, persona_id: str, persona_out: Path, run_dir: Path) -> str:
    """Artifact relativo a la carpeta del perfil -> relativo a la corrida."""
    text = str(value or "").strip()
    if not text:
        return text
    candidate = Path(text)
    if candidate.is_absolute():
        for root in (run_dir, persona_out, REPO_ROOT):
            try:
                return candidate.resolve().relative_to(Path(root).resolve()).as_posix()
            except (OSError, ValueError):
                continue
        return candidate.name
    posix = text.replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    parts = posix.split("/")
    if parts and parts[0] == persona_id:
        return posix
    if persona_id in parts[1:]:
        return "/".join(parts[parts.index(persona_id):])
    return "%s/%s" % (persona_id, posix) if posix else posix


def _scrub_abs(value, base: Path | None = None):
    """Copia sin rutas absolutas de máquina (para reproducer/artifacts)."""
    if isinstance(value, str):
        return _rel_artifact(value, base) if Path(value).is_absolute() else value
    if isinstance(value, Mapping):
        return {str(k): _scrub_abs(v, base) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_abs(v, base) for v in value]
    return value


def _split_list(raw) -> list[str]:
    """Acepta `--x a,b` repetido o separado por comas/espacios."""
    out: list[str] = []
    values = raw if isinstance(raw, (list, tuple)) else ([raw] if raw else [])
    for value in values:
        out.extend(part for part in re.split(r"[,\s]+", str(value)) if part)
    return out


def _get(raw: Mapping, *names, default=None):
    for name in names:
        if raw.get(name) not in (None, ""):
            return raw.get(name)
    return default


def _steps_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        lines = [line.strip() for line in value.splitlines() if line.strip()]
        return lines or ([value.strip()] if value.strip() else [])
    if isinstance(value, (list, tuple)):
        return [str(s) for s in value if str(s).strip()]
    return [str(value)]


# ---------------------------------------------------------------------------
# Normalización de resultados de personas
# ---------------------------------------------------------------------------

def _persona_outcome(raw) -> dict:
    outcome = {
        "findings": [], "artifacts": [], "checks_passed": None,
        "checks_run": None, "notes": "", "duration_s": None, "error": False,
    }
    if raw is None:
        return outcome
    if isinstance(raw, bool):
        outcome["checks_passed"] = int(raw)
        outcome["checks_run"] = 1
        outcome["notes"] = "" if raw else "el perfil reportó fallo sin detalle"
        return outcome
    if isinstance(raw, Mapping):
        findings = raw.get("findings")
        if findings is None:
            findings = raw.get("bugs")
        if findings is None and ("title" in raw and "severity" in raw):
            findings = [dict(raw)]
        if isinstance(findings, Mapping):
            findings = list(findings.values())
        outcome["findings"] = [f for f in (findings or []) if isinstance(f, Mapping)]
        artifacts = raw.get("artifacts") or raw.get("evidence") or []
        if isinstance(artifacts, (list, tuple)):
            outcome["artifacts"] = list(artifacts)
        elif artifacts:
            outcome["artifacts"] = [artifacts]
        outcome["checks_passed"] = _passed_count(
            raw.get("checks_passed", raw.get("checks")))
        outcome["checks_run"] = _int_or_none(raw.get("checks_run"))
        outcome["duration_s"] = (
            float(raw["duration_s"]) if isinstance(raw.get("duration_s"), (int, float))
            and not isinstance(raw.get("duration_s"), bool) else None)
        outcome["error"] = bool(raw.get("error"))
        outcome["notes"] = str(
            raw.get("skipped_reason") or raw.get("notes") or raw.get("message") or "")
        return outcome
    if isinstance(raw, (list, tuple)):
        items = list(raw)
        if items and isinstance(items[0], (list, tuple)):  # (findings, checks, artifacts)
            outcome["findings"] = [f for f in items[0] if isinstance(f, Mapping)]
            if len(items) > 1:
                outcome["checks_passed"] = _passed_count(items[1])
            if len(items) > 2 and isinstance(items[2], (list, tuple)):
                outcome["artifacts"] = list(items[2])
            return outcome
        outcome["findings"] = [f for f in items if isinstance(f, Mapping)]
        outcome["checks_passed"] = None
        return outcome
    # Objeto con atributos (dataclass de otro diseño).
    for attr in ("findings", "bugs"):
        value = getattr(raw, attr, None)
        if isinstance(value, (list, tuple)):
            outcome["findings"] = [f for f in value if isinstance(f, Mapping)]
            break
    outcome["artifacts"] = list(getattr(raw, "artifacts", None) or [])
    outcome["checks_passed"] = _passed_count(getattr(raw, "checks_passed", None))
    outcome["checks_run"] = _int_or_none(getattr(raw, "checks_run", None))
    outcome["notes"] = str(getattr(raw, "notes", "") or getattr(raw, "message", "") or "")
    return outcome


def _normalize_finding(raw, persona_id: str, label: str, new_id: str,
                       persona_out: Path, run_dir: Path) -> dict:
    """Finding listo para bugs.json: numeración BH-### y sin rutas absolutas."""
    if not isinstance(raw, Mapping):
        raw = {"title": str(raw or "")}
    if _FULL_FINDING_KEYS <= set(raw.keys()) and isinstance(raw.get("reproducer"), Mapping):
        finding = dict(raw)
        finding["bug_id"] = new_id
        finding["persona"] = str(finding.get("persona") or persona_id)
        finding["persona_label"] = str(finding.get("persona_label") or label or persona_id)
        finding["severity"] = _norm_severity(finding.get("severity"))
        finding["steps_to_reproduce"] = _steps_list(finding.get("steps_to_reproduce"))
        finding["artifacts"] = [
            _rebase_artifact(a, persona_id, persona_out, run_dir)
            for a in (finding.get("artifacts") or [])]
        finding["reproducer"] = _scrub_abs(dict(finding.get("reproducer") or {}), run_dir)
        if not isinstance(finding.get("metrics"), Mapping):
            finding["metrics"] = {}
        return finding

    reproducer = dict(raw.get("reproducer")) if isinstance(raw.get("reproducer"), Mapping) else {}
    for key, value in raw.items():
        if key not in _KNOWN_FINDING_KEYS:
            reproducer.setdefault(str(key), value)
    check_value = _get(raw, "check", "check_name", default=None)
    if check_value and "check" not in reproducer:
        reproducer["check"] = check_value
    artifacts_raw = _get(raw, "artifacts", "evidence", "images", "files", default=[]) or []
    if isinstance(artifacts_raw, (str, Path)):
        artifacts_raw = [artifacts_raw]
    metrics = raw.get("metrics")
    finding = make_bug_finding(
        bug_id=new_id,
        persona=str(_get(raw, "persona", "profile", "perfil", default=persona_id) or persona_id),
        persona_label=str(_get(raw, "persona_label", "label", default=label) or label or persona_id),
        title=str(_get(raw, "title", "titulo", "name", default="Bug sin título") or "Bug sin título"),
        severity=_norm_severity(_get(raw, "severity", "severidad", default="")),
        area=str(_get(raw, "area", "location", "ubicacion", default="") or ""),
        summary=str(_get(raw, "summary", "description", "descripcion", "details", default="") or ""),
        steps_to_reproduce=_steps_list(_get(
            raw, "steps_to_reproduce", "steps", "pasos", "how_to_reproduce",
            "repro_steps", default=[])),
        expected=str(_get(raw, "expected", "esperado", default="") or ""),
        actual=str(_get(raw, "actual", "obtenido", "actual_behavior", default="") or ""),
        reproducer=reproducer,
        artifacts=[str(a) for a in artifacts_raw],
        metrics=dict(metrics) if isinstance(metrics, Mapping) else {},
    )
    finding["artifacts"] = [
        _rebase_artifact(a, persona_id, persona_out, run_dir) for a in finding["artifacts"]]
    finding["reproducer"] = _scrub_abs(finding["reproducer"], run_dir)
    return finding


def _available_persona_ids(mod) -> list[str]:
    personas_map = getattr(mod, "PERSONAS", None)
    if isinstance(personas_map, Mapping) and personas_map:
        return [str(k) for k in personas_map.keys()]
    ids = getattr(mod, "PERSONA_IDS", None)
    if ids:
        return [str(i) for i in ids]
    return list(PERSONA_IDS)


def _persona_label(mod, persona_id: str) -> str:
    personas_map = getattr(mod, "PERSONAS", None)
    if isinstance(personas_map, Mapping):
        entry = personas_map.get(persona_id)
        if isinstance(entry, Mapping):
            return str(entry.get("label") or entry.get("name") or persona_id)
        if isinstance(entry, str) and entry:
            return entry
    return persona_id


# ---------------------------------------------------------------------------
# Subcomandos
# ---------------------------------------------------------------------------

def _cmd_hunt(args) -> int:
    try:
        mod = _resolve_personas()
    except Exception as exc:
        print("No se pudo cargar personas: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1
    run_persona = getattr(mod, "run_persona", None)
    if not callable(run_persona):
        print("personas.run_persona no está disponible", file=sys.stderr)
        return 1

    requested = _split_list(args.personas)
    persona_ids = requested or _available_persona_ids(mod)
    app_dir = Path(args.app_dir) if args.app_dir else None

    hunt_id = _stamp_id("hunt")
    run_dir = Path(args.out_dir) if args.out_dir else DEFAULT_OUT_ROOT / "hunts" / hunt_id
    run_dir.mkdir(parents=True, exist_ok=True)

    findings: list[dict] = []
    profiles: list[dict] = []
    total_passed = 0
    total_run = 0
    persona_errors = 0

    for persona_id in persona_ids:
        label = _persona_label(mod, persona_id)
        persona_out = run_dir / persona_id
        persona_out.mkdir(parents=True, exist_ok=True)
        if not args.json:
            print("▶ %s (%s)" % (label, persona_id), flush=True)
        try:
            raw = _call_run_persona(run_persona, persona_id, persona_out, app_dir)
        except Exception as exc:
            persona_errors += 1
            note = "%s: %s" % (type(exc).__name__, exc)
            print("  ✗ tronó: %s" % note, file=sys.stderr)
            profiles.append({
                "persona": persona_id, "id": persona_id, "name": label,
                "label": label, "checks_passed": None, "checks_run": None,
                "artifacts": [], "status": "error", "notes": note,
                "duration_s": None,
            })
            continue

        outcome = _persona_outcome(raw)
        passed = outcome["checks_passed"]
        run_count = outcome["checks_run"]
        if passed is not None:
            total_passed += passed
        if run_count is not None:
            total_run += run_count
        elif passed is not None:
            total_run += passed

        for raw_finding in outcome["findings"]:
            findings.append(_normalize_finding(
                raw_finding, persona_id, label,
                "BH-%03d" % (len(findings) + 1), persona_out, run_dir))

        if outcome["error"]:
            status = "error"
        elif outcome["findings"]:
            status = "con hallazgos"
        elif outcome["notes"]:
            status = "omitido"
        else:
            status = "ok"
        profiles.append({
            "persona": persona_id, "id": persona_id, "name": label,
            "label": label,
            "checks_passed": passed, "checks_run": run_count,
            "artifacts": [
                _rebase_artifact(a, persona_id, persona_out, run_dir)
                for a in outcome["artifacts"]],
            "status": status, "notes": outcome["notes"],
            "duration_s": outcome["duration_s"],
        })

    by_severity = {sev: 0 for sev in SEVERITIES}
    for finding in findings:
        by_severity[finding["severity"]] = by_severity.get(finding["severity"], 0) + 1

    hunt_data = {
        "schema": SCHEMA_VERSION,
        "hunt_id": hunt_id,
        "generated_at": _now().isoformat(),
        "version": _app_version(),
        "personas": list(persona_ids),
        "profiles": profiles,
        "checks": int(total_passed),
        "summary": {
            "profiles_run": len(persona_ids),
            "checks_run": int(total_run),
            "checks_passed": int(total_passed),
            "total_findings": len(findings),
            "findings": len(findings),
            "by_severity": by_severity,
        },
        "findings": findings,
    }

    for error in validate_hunt_payload(hunt_data):
        print("aviso de esquema: %s" % error, file=sys.stderr)

    paths = _report.write_hunt_reports(run_dir, hunt_data)

    if args.json:
        payload = {
            "hunt_id": hunt_id,
            "run_dir": _display(run_dir),
            "reports": {key: _display(value) for key, value in paths.items()},
            "summary": hunt_data["summary"],
            "persona_errors": persona_errors,
            "findings": [
                {"bug_id": f["bug_id"], "persona": f["persona"],
                 "title": f["title"], "severity": f["severity"]}
                for f in findings],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("Cacería %s — perfiles: %d · checks pasados: %d · bugs: %d"
              % (hunt_id, len(persona_ids), total_passed, len(findings)))
        print("Carpeta: %s" % _display(run_dir))
        print("Reporte: %s" % _display(paths["md"]))
        print("Revisión visual: %s" % _display(paths["html"]))
        print("Datos: %s" % _display(paths["json"]))

    if (findings or persona_errors) and not args.no_fail_on_bugs:
        return 2
    return 0


def _cmd_verify(args) -> int:
    bugs_path = Path(args.bugs_json)
    if not bugs_path.is_file():
        print("No existe el archivo de bugs: %s" % bugs_path, file=sys.stderr)
        return 1
    bug_ids = _split_list(args.bugs) or None
    app_dir = Path(args.app_dir) if args.app_dir else None
    verify_dir = (
        Path(args.out_dir) if args.out_dir
        else DEFAULT_OUT_ROOT / "verify" / _stamp_id("verify"))
    try:
        verify_data = verify_bugs_file(
            bugs_path, verify_dir, app_dir=app_dir, bug_ids=bug_ids)
    except Exception as exc:
        print("La verificación tronó: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1

    paths = _report.write_verify_reports(verify_dir, verify_data)
    summary = verify_data.get("summary") or {}

    if args.json:
        print(json.dumps(verify_data, ensure_ascii=False, indent=2, default=str))
    else:
        print("Verificación %s — total: %s · corregidos: %s · siguen fallando: %s · errores: %s"
              % (verify_data.get("verify_id", "?"), summary.get("total", "?"),
                 summary.get("fixed", "?"), summary.get("still_failing", "?"),
                 summary.get("error", "?")))
        print("Carpeta: %s" % _display(verify_dir))
        print("Reporte: %s" % _display(paths["md"]))
        print("Datos: %s" % _display(paths["json"]))

    return 0 if verify_data.get("all_fixed") else 1


def _cmd_promote(args) -> int:
    try:
        result = promote_bug_to_test(
            Path(args.bugs_json), args.bug_id,
            Path(args.out) if args.out else None)
    except Exception as exc:
        print("No se pudo promover %s: %s: %s"
              % (args.bug_id, type(exc).__name__, exc), file=sys.stderr)
        return 1
    print("OK %s -> %s" % (result.get("bug_id", args.bug_id), result.get("path", "")))
    return 0


def _cmd_list(args) -> int:
    root = Path(args.root) if args.root else DEFAULT_OUT_ROOT
    candidates: list[Path] = []
    if root.is_file() and root.name == "bugs.json":
        candidates = [root]
    elif root.is_dir():
        candidates = sorted(
            root.rglob("bugs.json"),
            key=lambda p: p.stat().st_mtime, reverse=True)
    if args.limit and args.limit > 0:
        candidates = candidates[:args.limit]

    if not candidates:
        print("Sin cacerías en %s" % _display(root))
        return 0

    for path in candidates:
        hunt_id = "?"
        generated_at = ""
        version = ""
        count = "?"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                hunt_id = str(data.get("hunt_id") or "?")
                generated_at = str(data.get("generated_at") or data.get("date") or "")
                version = str(data.get("version") or "")
                findings = data.get("findings") or data.get("bugs") or []
                count = len(findings) if isinstance(findings, (list, tuple)) else "?"
        except (OSError, ValueError):
            pass
        parts = [part for part in (
            generated_at, hunt_id, "bugs=%s" % count,
            ("ver=%s" % version) if version else "", _display(path)) if part]
        print("  ".join(parts))
    return 0


# ---------------------------------------------------------------------------
# Argumentos
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.bug_hunter",
        description="Cacería de Bugs Reproducibles (solo laboratorio)")
    sub = parser.add_subparsers(dest="command", required=True)

    hunt = sub.add_parser("hunt", help="correr perfiles y cazar bugs")
    hunt.add_argument("--personas", action="append", default=None,
                      help="perfiles separados por comas (repetible); "
                           "por defecto todos los de personas.PERSONAS")
    hunt.add_argument("--app-dir", default=None,
                      help="copia de la app a usar (si no, la resuelve cada perfil)")
    hunt.add_argument("--out-dir", default=None,
                      help="carpeta de la corrida (por defecto out/bug_hunter/hunts/<id>)")
    hunt.add_argument("--json", action="store_true",
                      help="imprimir el resumen como JSON en stdout")
    hunt.add_argument("--no-fail-on-bugs", action="store_true",
                      help="salir 0 aunque haya bugs")
    hunt.set_defaults(func=_cmd_hunt)

    verify = sub.add_parser("verify", help="re-ejecutar los bugs de un bugs.json")
    verify.add_argument("bugs_json", help="ruta al bugs.json de una cacería")
    verify.add_argument("--bugs", action="append", default=None,
                        help="solo estos bug_id, separados por comas (repetible)")
    verify.add_argument("--app-dir", default=None, help="copia de la app a usar")
    verify.add_argument("--out-dir", default=None,
                        help="carpeta de la verificación (por defecto out/bug_hunter/verify/<id>)")
    verify.add_argument("--json", action="store_true",
                        help="imprimir el resultado completo como JSON en stdout")
    verify.set_defaults(func=_cmd_verify)

    promote = sub.add_parser("promote", help="convertir un bug en test de regresión")
    promote.add_argument("bugs_json", help="ruta al bugs.json de la cacería")
    promote.add_argument("bug_id", help="bug a promover, p. ej. BH-001")
    promote.add_argument("--out", default=None,
                         help="archivo destino (por defecto out/bug_hunter/promoted/)")
    promote.set_defaults(func=_cmd_promote)

    list_cmd = sub.add_parser("list", help="mostrar las cacerías guardadas")
    list_cmd.add_argument("--root", default=None,
                          help="raíz a buscar (por defecto out/bug_hunter)")
    list_cmd.add_argument("--limit", type=int, default=20,
                          help="máximo de cacerías a mostrar (0 = todas)")
    list_cmd.set_defaults(func=_cmd_list)

    return parser


def main(argv=None) -> int:
    # En Windows, stdout/stderr por tubería suelen ser cp1252: sin esto, un
    # símbolo (▶/✗) tumbaría el comando al imprimir.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    return int(args.func(args))


__all__ = ["build_parser", "main"]
