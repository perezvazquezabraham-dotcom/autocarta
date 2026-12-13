"""Generador de reportes de la Cacería de Bugs (Markdown + HTML visual).

Escribe, con escritura atómica (vía ``schema.py``), los archivos de cada
cacería (``bugs.json``, ``BUG_HUNT_REPORT.md``, ``BUG_HUNT_REVIEW.html``) y
de cada comprobación (``verify.json``, ``VERIFY_REPORT.md``,
``VERIFY_REPORT.html``). Todo en español claro para un diseñador, sin rutas
absolutas de máquina y sin CDNs externos: cada HTML es autocontenido
(CSS + JS inline, todo escapado con ``html.escape``).

Solo biblioteca estándar.
"""
from __future__ import annotations

import html
import json
import re
import unicodedata
from pathlib import Path

# --------------------------------------------------------------------------
# Escritura atómica (contrato de schema.py, con respaldo por archivo hermano
# como en tools/empirical_eval, y último recurso local mínimo)
# --------------------------------------------------------------------------


def _load_sibling_module(module_name: str, file_name: str):
    import importlib.util

    path = Path(__file__).with_name(file_name)
    if not path.exists():
        raise ImportError(f"No existe {file_name} junto a report.py")
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"No se pudo cargar {file_name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _local_atomic_write_text(path: Path, text: str) -> Path:
    import os
    import tempfile

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _local_atomic_write_json(path: Path, data: dict) -> Path:
    return _local_atomic_write_text(
        Path(path), json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n"
    )


try:
    from .schema import atomic_write_json, atomic_write_text  # type: ignore
except Exception:  # pragma: no cover - depende de cómo se cargue el módulo
    try:
        from tools.bug_hunter.schema import atomic_write_json, atomic_write_text  # type: ignore
    except Exception:  # pragma: no cover - respaldo por archivo hermano
        try:
            _schema = _load_sibling_module("_bug_hunter_schema_fallback_report", "schema.py")
            atomic_write_text = _schema.atomic_write_text
            atomic_write_json = _schema.atomic_write_json
        except Exception:  # pragma: no cover - último recurso local
            atomic_write_text = _local_atomic_write_text
            atomic_write_json = _local_atomic_write_json

# --------------------------------------------------------------------------
# Utilidades: texto seguro, rutas relativas, severidades, listas
# --------------------------------------------------------------------------

SEVERITIES = ("Crítico", "Alto", "Medio", "Bajo")

_SEV_MAP = {
    "critico": "Crítico", "critical": "Crítico", "bloqueante": "Crítico",
    "blocking": "Crítico", "blocker": "Crítico", "p0": "Crítico",
    "alto": "Alto", "alta": "Alto", "high": "Alto", "grave": "Alto",
    "error": "Alto", "p1": "Alto",
    "medio": "Medio", "media": "Medio", "medium": "Medio", "normal": "Medio",
    "warning": "Medio", "warn": "Medio", "aviso": "Medio", "p2": "Medio",
    "bajo": "Bajo", "baja": "Bajo", "low": "Bajo", "info": "Bajo",
    "informativo": "Bajo", "menor": "Bajo", "p3": "Bajo", "p4": "Bajo",
}

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
_DRIVE_RE = re.compile(r"[A-Za-z]:\\[^\s\"'<>]+")
_UNC_RE = re.compile(r"\\\\[^\s\"'<>]+")
_ABS_POSIX_PREFIXES = ("/Users/", "/home/", "/tmp/", "/private/", "/var/", "/mnt/", "/media/", "/root/")
_PASSED_WORDS = {"passed", "pass", "ok", "bien", "true", "si", "sí", "corregido", "fixed", "verified", "verificado"}


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _plain(value) -> str:
    return str(value if value is not None else "")


def _unaccent(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _norm_word(value) -> str:
    return " ".join(_unaccent(str(value or "")).casefold().split())


def _scrub_text(text: str) -> str:
    """Quita rutas absolutas de máquina dentro de un texto libre."""
    out = _DRIVE_RE.sub(lambda m: Path(m.group(0).replace("\\", "/")).name, str(text or ""))
    out = _UNC_RE.sub(lambda m: Path(m.group(0).replace("\\", "/")).name, out)
    return out


def _safe_path(value) -> str:
    """Ruta lista para un reporte: relativa, con ``/``, sin unidad ni usuario."""
    text = _scrub_text(str(value or "").strip())
    if text.casefold().startswith("file:"):
        text = text[5:].lstrip("/")
        text = _scrub_text(text)
    is_drive = len(text) >= 3 and text[1] == ":" and text[2] in "\\/"
    is_unc = text.startswith("\\\\") or text.startswith("//")
    is_abs_posix = any(text.startswith(p) for p in _ABS_POSIX_PREFIXES)
    if is_drive or is_unc or is_abs_posix:
        return Path(text.replace("\\", "/")).name
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _sanitize_data(value):
    """Copia profunda sin rutas absolutas (para bugs.json / verify.json)."""
    if isinstance(value, dict):
        return {str(k): _sanitize_data(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_data(v) for v in value]
    if isinstance(value, str):
        return _safe_path(value) if _looks_like_path(value) else _scrub_text(value)
    return value


def _looks_like_path(value: str) -> bool:
    text = str(value or "").strip()
    if not text or " " in text or "\n" in text:
        return False
    low = text.casefold()
    if low.startswith(("http://", "https://")):
        return False
    return (
        (len(text) >= 3 and text[1] == ":" and text[2] in "\\/")
        or text.startswith(("\\\\", "/"))
        or (("/" in text or "\\" in text) and "." in Path(text.replace("\\", "/")).name)
    )


def _get(data, *names, default=None):
    if not isinstance(data, dict):
        return default
    for name in names:
        if name in data and data.get(name) not in (None, ""):
            return data.get(name)
    meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    for name in names:
        if name in meta and meta.get(name) not in (None, ""):
            return meta.get(name)
    return default


def _summary(data) -> dict:
    found = _get(data, "summary", "resumen", default={})
    return found if isinstance(found, dict) else {}


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, dict):
        return [value]
    return [value]


def _first_list(data, *names) -> list:
    for name in names:
        value = _get(data, name, default=None)
        if isinstance(value, (list, tuple)):
            return list(value)
    return []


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


def _severity_label(raw) -> str:
    key = _norm_word(raw)
    if key in _SEV_MAP:
        return _SEV_MAP[key]
    for token in re.split(r"[^a-z0-9]+", key):
        if token in _SEV_MAP:
            return _SEV_MAP[token]
    return "Medio"


def _is_image(src: str) -> bool:
    return Path(str(src or "").split("?")[0]).suffix.casefold() in _IMAGE_EXTS


def _passed_count(raw) -> int | None:
    """checks pasados desde un entero, una lista de checks o un dict conteo."""
    number = _int_or_none(raw)
    if number is not None:
        return number
    if isinstance(raw, dict):
        for key in ("passed", "checks_passed", "ok", "count"):
            found = _int_or_none(raw.get(key))
            if found is not None:
                return found
        return None
    if isinstance(raw, (list, tuple)):
        total = 0
        for item in raw:
            if isinstance(item, dict):
                status = _norm_word(_get(item, "status", "result", "estado", default=""))
                if item.get("passed") is True or status in _PASSED_WORDS:
                    total += 1
            elif item is True:
                total += 1
            elif isinstance(item, str):
                total += 1
        return total
    return None


def _evidence_items(raw) -> list[dict]:
    items: list[dict] = []
    for entry in _as_list(raw):
        if isinstance(entry, dict):
            src = _get(entry, "path", "src", "file", "image", "imagen", "url", "name", "archivo", default="")
            label = _get(entry, "label", "title", "titulo", "caption", "name", "page", "pagina", default="")
            src = _safe_path(src)
            if src:
                items.append({"src": src, "label": _plain(label) or Path(src).name})
        elif entry not in (None, ""):
            src = _safe_path(entry)
            if src:
                items.append({"src": src, "label": Path(src).name})
    return items


def _steps_list(raw) -> list[str]:
    steps: list[str] = []
    for entry in _as_list(raw):
        if isinstance(entry, dict):
            text = _get(entry, "text", "step", "paso", "action", "accion", default="")
            steps.append(_scrub_text(str(text or "")))
        elif entry not in (None, ""):
            # Un texto con saltos de línea cuenta como varios pasos.
            for line in str(entry).splitlines():
                cleaned = line.strip().lstrip("0123456789.)- ").strip()
                if cleaned:
                    steps.append(_scrub_text(cleaned))
    return steps


# --------------------------------------------------------------------------
# Normalización de los datos de cacería y de verificación
# --------------------------------------------------------------------------


def _bug_id(raw, position: int) -> str:
    found = _get(raw, "bug_id", "id", "code", "codigo", "clave", default=None)
    return _scrub_text(str(found)) if found else "BUG-%03d" % (position + 1)


def _normalize_bug(raw, position: int) -> dict:
    raw = raw if isinstance(raw, dict) else {"title": str(raw or "")}
    evidence = _evidence_items(_get(raw, "evidence", "artifacts", "evidencia", "images", "screenshots", "files", "adjuntos", default=[]))
    return {
        "id": _bug_id(raw, position),
        "title": _scrub_text(_plain(_get(raw, "title", "titulo", "name", "nombre", "summary", "resumen", default="Sin título"))),
        "severity": _severity_label(_get(raw, "severity", "severidad", "priority", "prioridad", "impact", "impacto", default="")),
        "profile": _scrub_text(_plain(_get(raw, "profile", "perfil", "persona", "profile_name", "reporter", "detectado_por", default="Sin perfil"))),
        "description": _scrub_text(_plain(_get(raw, "description", "descripcion", "details", "detail", "message", "mensaje", "what", default=""))),
        "expected": _scrub_text(_plain(_get(raw, "expected", "esperado", "expected_behavior", default=""))),
        "actual": _scrub_text(_plain(_get(raw, "actual", "obtenido", "actual_behavior", "resultado", default=""))),
        "steps": _steps_list(_get(raw, "steps", "pasos", "repro_steps", "reproduction_steps", "how_to_reproduce", "como_reproducir", default=[])),
        "evidence": evidence,
        "location": _scrub_text(_plain(_get(raw, "location", "ubicacion", "page", "pagina", "file", "archivo", default=""))),
        "check": _scrub_text(_plain(_get(raw, "check", "check_name", "assertion", "prueba", default=""))),
    }


def _normalize_profile(raw, position: int) -> dict:
    raw = raw if isinstance(raw, dict) else {"name": str(raw or "")}
    name = _plain(_get(raw, "name", "nombre", "profile", "perfil", "persona", "id", "label", "title", default="Perfil %d" % (position + 1)))
    checks_raw = _get(raw, "checks_passed", "passed_checks", "checks_ok", "checks", default=None)
    passed = _passed_count(checks_raw)
    if passed is None and isinstance(raw.get("checks"), dict):
        passed = _passed_count(raw.get("checks"))
    evidence = _evidence_items(_get(raw, "artifacts", "evidence", "evidencia", "images", "screenshots", "files", default=[]))
    status = _plain(_get(raw, "status", "result", "resultado", "estado", default=""))
    return {
        "name": _scrub_text(name),
        "checks_passed": passed,
        "evidence": evidence,
        "status": _scrub_text(status),
        "notes": _scrub_text(_plain(_get(raw, "notes", "nota", "notas", "message", "detail", "detalle", default=""))),
    }


def _looks_like_profile(item) -> bool:
    if not isinstance(item, dict):
        return False
    if _get(item, "severity", "severidad", default=None) is not None and _get(item, "title", "titulo", default=None) is not None:
        return False
    keys = set(item.keys())
    profile_keys = {"artifacts", "evidence", "evidencia", "images", "screenshots", "checks", "persona"}
    return bool(keys & profile_keys)


def _extract_hunt(data) -> dict:
    data = data if isinstance(data, dict) else {}
    summary = _summary(data)
    bugs = [_normalize_bug(raw, i) for i, raw in enumerate(_first_list(data, "bugs", "findings", "issues", "hallazgos"))]

    raw_profiles = _first_list(data, "profiles", "profile_results", "personas", "profile_runs", "perfiles")
    if not raw_profiles:
        fallback = _first_list(data, "results", "runs")
        if fallback and all(_looks_like_profile(item) for item in fallback):
            raw_profiles = fallback
    profiles = [_normalize_profile(raw, i) for i, raw in enumerate(raw_profiles) if not (
        isinstance(raw, dict) and _get(raw, "severity", "severidad", default=None) is not None
        and _get(raw, "title", "titulo", default=None) is not None and _looks_like_profile(raw) is False
        and _get(raw, "artifacts", "evidence", "checks", "persona", default=None) is None
    )]

    # Si no hubo lista de perfiles, se arma la galería desde los propios bugs.
    if not profiles and bugs:
        grouped: dict[str, dict] = {}
        for bug in bugs:
            entry = grouped.setdefault(bug["profile"], {"name": bug["profile"], "checks_passed": None, "evidence": [], "status": "", "notes": ""})
            seen = {e["src"] for e in entry["evidence"]}
            for item in bug["evidence"]:
                if item["src"] not in seen:
                    entry["evidence"].append(item)
        profiles = list(grouped.values())

    # Evidencias de bugs sin perfil explícito en la lista: se pegan a su perfil.
    if profiles and bugs:
        by_name = {_norm_word(p["name"]): p for p in profiles}
        for bug in bugs:
            entry = by_name.get(_norm_word(bug["profile"]))
            if entry is None:
                continue
            seen = {e["src"] for e in entry["evidence"]}
            for item in bug["evidence"]:
                if item["src"] not in seen:
                    entry["evidence"].append(item)
                    seen.add(item["src"])

    checks_passed = None
    for source in (data, summary):
        found = _passed_count(_get(source, "checks_passed", "passed_checks", "checks_ok", default=None))
        if found is None and isinstance(source.get("checks"), (dict, list)):
            found = _passed_count(source.get("checks"))
        if found is not None:
            checks_passed = found
            break
    if checks_passed is None:
        per_profile = [p["checks_passed"] for p in profiles if p["checks_passed"] is not None]
        if per_profile:
            checks_passed = sum(per_profile)

    profiles_run = _int_or_none(_get(summary, "profiles_run", "profiles_count", "total_profiles", default=None))
    if profiles_run is None:
        profiles_run = _int_or_none(_get(data, "profiles_run", "profiles_count", "total_profiles", default=None))
    if profiles_run is None:
        profiles_run = len(profiles)

    return {
        "version": _scrub_text(_plain(_get(data, "version", "app_version", "autocarta_version", default=""))),
        "date": _scrub_text(_plain(_get(data, "date", "fecha", "generated_at", "run_at", "timestamp", "finished_at", "started_at", default=""))),
        "bugs": bugs,
        "profiles": profiles,
        "profiles_run": profiles_run,
        "checks_passed": checks_passed,
    }


def _severity_counts(bugs: list[dict]) -> dict[str, int]:
    counts = {label: 0 for label in SEVERITIES}
    for bug in bugs:
        counts[bug["severity"]] = counts.get(bug["severity"], 0) + 1
    return counts


def _verify_status_label(raw_item: dict) -> tuple[str, str]:
    """Devuelve (clave, etiqueta): fixed | failing | error."""
    status = _norm_word(_get(raw_item, "status", "estado", "result", "resultado", "verdict", "veredicto", default=""))
    blob = status + " " + _norm_word(_get(raw_item, "detail", "detalle", "message", "mensaje", default=""))
    if raw_item.get("error") or any(w in status for w in ("error", "exception", "excepcion", "traceback", "no se pudo", "could not")):
        return "error", "⚠️ Error al re-probar"
    if raw_item.get("fixed") is True or raw_item.get("verified") is True or raw_item.get("passed") is True:
        return "fixed", "✅ Corregido y verificado"
    if any(w in status for w in ("corregido", "fixed", "verificado", "verified", "resuelto", "resolved", "paso", "passed", "ok")):
        return "fixed", "✅ Corregido y verificado"
    if any(w in blob for w in ("sigue fallando", "still failing", "falla", "failing", "regression", "regresion", "pendiente")):
        return "failing", "❌ Sigue fallando"
    if status:
        return "failing", "❌ Sigue fallando"
    return "error", "⚠️ Error al re-probar"


def _extract_verify(data) -> dict:
    data = data if isinstance(data, dict) else {}
    raw_results = _first_list(data, "results", "verifications", "comprobaciones", "checks", "items", "outcomes", "bugs")
    if not raw_results:
        mapping = _get(data, "by_bug", "por_bug", default=None)
        if isinstance(mapping, dict):
            raw_results = [dict(v, bug_id=k) if isinstance(v, dict) else {"bug_id": k, "detail": v} for k, v in mapping.items()]
    results: list[dict] = []
    for i, raw in enumerate(raw_results):
        raw = raw if isinstance(raw, dict) else {"detail": str(raw or "")}
        key, label = _verify_status_label(raw)
        detail = _plain(_get(raw, "detail", "detalle", "message", "mensaje", "notes", "nota", "check_detail", "evidence", "error", default=""))
        results.append({
            "id": _bug_id(raw, i),
            "title": _scrub_text(_plain(_get(raw, "title", "titulo", "name", "nombre", default=""))),
            "profile": _scrub_text(_plain(_get(raw, "profile", "perfil", "persona", default=""))),
            "severity": _severity_label(_get(raw, "severity", "severidad", default="")),
            "status_key": key,
            "status": label,
            "detail": _scrub_text(detail),
        })
    return {
        "version": _scrub_text(_plain(_get(data, "version", "app_version", "autocarta_version", default=""))),
        "date": _scrub_text(_plain(_get(data, "date", "fecha", "generated_at", "run_at", "timestamp", "finished_at", "started_at", default=""))),
        "results": results,
    }


# --------------------------------------------------------------------------
# Markdown
# --------------------------------------------------------------------------


def _md_cell(value) -> str:
    return " ".join(str(value or "").replace("|", "·").split())


def _md_evidence_list(evidence: list[dict]) -> str:
    if not evidence:
        return "  - Sin evidencia adjunta."
    return "\n".join("  - `%s`" % item["src"] for item in evidence)


def render_hunt_markdown(hunt_data: dict) -> str:
    parts = _extract_hunt(hunt_data)
    bugs, profiles = parts["bugs"], parts["profiles"]
    counts = _severity_counts(bugs)
    checks = parts["checks_passed"]

    lines = [
        "# 🐛 Cacería de Bugs — Reporte",
        "",
        "- **Versión:** %s" % (parts["version"] or "—"),
        "- **Fecha:** %s" % (parts["date"] or "—"),
        "- **Perfiles corridos:** %d" % parts["profiles_run"],
        "- **Checks pasados:** %s" % (checks if checks is not None else "—"),
        "- **Bugs encontrados:** %d (Crítico: %d · Alto: %d · Medio: %d · Bajo: %d)"
        % (len(bugs), counts["Crítico"], counts["Alto"], counts["Medio"], counts["Bajo"]),
        "",
        "## Resumen por severidad",
        "",
        "| Severidad | Bugs |",
        "|---|---:|",
    ]
    for label in SEVERITIES:
        lines.append("| %s | %d |" % (label, counts[label]))
    lines += ["", "## Bugs encontrados", ""]

    if not bugs:
        lines += [
            "> ✅ **0 bugs encontrados en esta cacería**",
            ">",
            "> Todos los checks automáticos pasaron. Abre `BUG_HUNT_REVIEW.html` y revisa con tus ojos",
            "> las evidencias de cada perfil: que los checks pasen no garantiza que todo se vea bien.",
            "",
        ]
    else:
        for bug in bugs:
            lines.append("### [%s] %s — %s" % (bug["severity"], bug["id"], bug["title"] or "Sin título"))
            lines.append("")
            lines.append("- **Perfil:** %s" % (bug["profile"] or "—"))
            if bug["location"]:
                lines.append("- **Dónde:** %s" % bug["location"])
            if bug["check"]:
                lines.append("- **Check:** %s" % bug["check"])
            if bug["description"]:
                lines.append("- **Qué pasó:** %s" % bug["description"])
            if bug["expected"]:
                lines.append("- **Esperado:** %s" % bug["expected"])
            if bug["actual"]:
                lines.append("- **Obtenido:** %s" % bug["actual"])
            if bug["steps"]:
                lines.append("- **Pasos para reproducirlo:**")
                for number, step in enumerate(bug["steps"], 1):
                    lines.append("  %d. %s" % (number, step))
            else:
                lines.append("- **Pasos para reproducirlo:** (no venían en el reporte del bug)")
            lines.append("- **Evidencia:**")
            lines.append(_md_evidence_list(bug["evidence"]))
            lines.append("")

    lines += ["## Perfiles revisados", "", "| Perfil | Checks pasados | Evidencias | Estado |", "|---|---:|---:|---|"]
    if profiles:
        for profile in profiles:
            passed = profile["checks_passed"]
            lines.append(
                "| %s | %s | %d | %s |"
                % (_md_cell(profile["name"]), passed if passed is not None else "—", len(profile["evidence"]), _md_cell(profile["status"] or "—"))
            )
    else:
        lines.append("| — | — | 0 | — |")

    lines += ["", "## Evidencias por perfil", ""]
    if profiles:
        for profile in profiles:
            lines.append("### %s" % profile["name"])
            lines.append("")
            lines.append(_md_evidence_list(profile["evidence"]).replace("  - ", "- "))
            lines.append("")
    else:
        lines += ["Sin perfiles ni evidencias en esta cacería.", ""]

    lines += [
        "---",
        "Revisa cada bug con tus ojos en `BUG_HUNT_REVIEW.html` (pestañas, flechas ←/→, zoom con clic) y deja tu veredicto ahí.",
        "",
    ]
    return "\n".join(lines)


def render_verify_markdown(verify_data: dict) -> str:
    parts = _extract_verify(verify_data)
    results = parts["results"]
    fixed = sum(1 for r in results if r["status_key"] == "fixed")
    failing = sum(1 for r in results if r["status_key"] == "failing")
    errors = sum(1 for r in results if r["status_key"] == "error")

    lines = [
        "# ✅ Verificación de correcciones",
        "",
        "- **Versión:** %s" % (parts["version"] or "—"),
        "- **Fecha:** %s" % (parts["date"] or "—"),
        "- **Bugs re-probados:** %d (✅ Corregido y verificado: %d · ❌ Sigue fallando: %d · ⚠️ Error al re-probar: %d)"
        % (len(results), fixed, failing, errors),
        "",
        "## Resultado por bug",
        "",
    ]
    if not results:
        lines += ["No hubo bugs para re-probar en esta verificación.", ""]
    else:
        lines += [
            "| Bug | Título | Perfil | Severidad | Estado | Detalle de la comprobación |",
            "|---|---|---|---|---|---|",
        ]
        for row in results:
            lines.append(
                "| `%s` | %s | %s | %s | %s | %s |"
                % (
                    _md_cell(row["id"]),
                    _md_cell(row["title"] or "—"),
                    _md_cell(row["profile"] or "—"),
                    row["severity"],
                    row["status"],
                    _md_cell(row["detail"] or "—"),
                )
            )
        lines.append("")
    lines += [
        "---",
        "Si un bug quedó «❌ Sigue fallando», vuelve al paso 3 del playbook (corregir) y corre `verify` otra vez.",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# HTML autocontenido (mismo nivel que VISUAL_REVIEW.html)
# --------------------------------------------------------------------------

_CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,"Segoe UI",Arial,sans-serif;background:#101216;color:#e8eaf0}
header.top{position:sticky;top:0;z-index:20;background:#16181d;border-bottom:1px solid #2a2e37;padding:14px 20px}
header.top h1{font-size:20px;margin:0 0 4px}
.sub{color:#9aa3b2;font-size:13px;margin:2px 0 10px;max-width:1200px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}
.chip{background:#1d2027;border:1px solid #2e3340;border-radius:999px;padding:5px 12px;font-size:13px}
.chip b{color:#fff}
.chip.ok{border-color:#2f6b45}.chip.bad{border-color:#7a3434}.chip.pend{border-color:#5a5322}
.counters{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:6px}
button{background:#23262f;color:#e8eaf0;border:1px solid #3a3f4d;border-radius:9px;padding:8px 14px;font-size:14px;cursor:pointer}
button:hover{background:#2c303c}
button.primary{background:#2f6b45;border-color:#2f6b45;color:#fff;font-weight:600}
button.primary:hover{background:#388054}
button.active{background:#3b5bdb;border-color:#3b5bdb;color:#fff}
nav.tabs{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
main{padding:18px 20px 40px;max-width:1900px;margin:0 auto}
section.view{display:none}
section.view.visible{display:block}
section.view h2{font-size:18px;margin:4px 0 14px}
.grid{display:grid;gap:16px;grid-template-columns:repeat(3,minmax(0,1fr))}
@media(max-width:1200px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:640px){.grid{grid-template-columns:minmax(0,1fr)}}
figure.card{margin:0;background:#171a20;border:1px solid #2a2e37;border-radius:14px;overflow:hidden}
figure.card img{width:100%;height:auto;display:block;cursor:zoom-in;background:#fff}
figure.card.current,.bug-card.current{outline:2px solid #3b5bdb}
.badges{display:flex;flex-wrap:wrap;gap:6px;padding:10px 12px}
.badge{background:#23262f;border:1px solid #3a3f4d;border-radius:999px;padding:3px 10px;font-size:12px}
.badge.sev-Crítico{border-color:#8a2f2f;color:#ffb1b1;font-weight:700}
.badge.sev-Alto{border-color:#7a5a22;color:#f2c94c;font-weight:700}
.badge.sev-Medio{border-color:#2e4a5a;color:#9fd8f2}
.badge.sev-Bajo{color:#9aa3b2}
.badge.file{border-color:#2e4a5a;color:#9fd8f2}
.bug-card{background:#171a20;border:1px solid #2a2e37;border-radius:14px;margin:0 0 16px;overflow:hidden}
.bug-head{padding:14px 16px 6px}
.bug-head h3{margin:4px 0 6px;font-size:16px}
.bug-body{padding:0 16px 6px;font-size:14px;color:#c8d0de}
.bug-body ol{margin:6px 0 6px 20px;padding:0}
.bug-body p{margin:6px 0}
.bug-card figure{border-top:1px solid #2a2e37}
.empty-ok{background:#0e2418;border:1px solid #2f6b45;border-radius:14px;padding:26px 20px;text-align:center;margin:0 0 20px}
.empty-ok .big{font-size:20px;font-weight:700;color:#7ee2a8}
.empty-ok p{color:#b7d8c4;margin:8px auto 0;max-width:760px}
.profile-block{margin:0 0 26px}
.profile-block h3{font-size:16px;margin:0 0 12px}
.noimg{padding:34px 12px;text-align:center;color:#9aa3b2;background:#0c0e11}
.verdict{border-top:1px solid #2a2e37;padding:12px;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.verdict button.ok.on{background:#2f6b45;border-color:#2f6b45;color:#fff}
.verdict button.bad.on{background:#a13b3b;border-color:#a13b3b;color:#fff}
.verdict button.fix.on{background:#2456a6;border-color:#2456a6;color:#fff}
textarea.note{flex:1 1 220px;min-height:38px;background:#101216;color:#e8eaf0;border:1px solid #3a3f4d;border-radius:9px;padding:8px 10px;font-family:inherit;font-size:13px;resize:vertical}
#lightbox{position:fixed;inset:0;z-index:50;background:#050608;display:none;flex-direction:column}
#lightbox.open{display:flex}
.lb-bar{display:flex;gap:8px;align-items:center;padding:12px 16px;border-bottom:1px solid #2a2e37;flex-wrap:wrap}
.lb-bar .cap{font-size:14px;color:#cfd6e4;margin-right:auto}
.lb-view{flex:1;overflow:auto;padding:14px}
.lb-view img{background:#fff;cursor:zoom-in;max-width:100%;height:auto;display:block;margin:0 auto}
.lb-view img.z200{max-width:none;width:200%}
table.verify{border-collapse:collapse;width:100%;font-size:14px}
table.verify th,table.verify td{border:1px solid #2a2e37;padding:9px 11px;text-align:left;vertical-align:top}
table.verify th{background:#1d2027}
.table-wrap{overflow-x:auto;background:#171a20;border:1px solid #2a2e37;border-radius:14px}
.pill{display:inline-block;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:700;white-space:nowrap}
.pill.fixed{background:#123324;color:#7ee2a8;border:1px solid #2f6b45}
.pill.failing{background:#331818;color:#ffb1b1;border:1px solid #7a3434}
.pill.error{background:#332d12;color:#ffd76e;border:1px solid #7a6a22}
footer{color:#7c8595;font-size:12px;padding:0 20px 24px}
"""

_HUNT_JS = """
(function(){
"use strict";
var DATA = __DATA__;
var KEY = "autocarta_bug_hunt_review_" + DATA.run_key;
var state = {};
try { state = JSON.parse(localStorage.getItem(KEY) || "{}") || {}; } catch(e) { state = {}; }
function save(){ try { localStorage.setItem(KEY, JSON.stringify(state)); } catch(e){} }
function entry(key){ if(!state[key]) state[key] = {verdict:null, note:""}; return state[key]; }
var viewSecs = {bugs: document.getElementById("viewBugs"), evidence: document.getElementById("viewEvidence")};
var tabBtns = document.querySelectorAll("nav.tabs button");
var currentView = "bugs";
var currentIdx = 0;
var zoom = 100;

function renderCounters(){
  var c = {confirmed:0, false_positive:0, fixed:0, pending:0};
  DATA.items.forEach(function(it){
    var v = (state[it.key] || {}).verdict;
    if(v==="confirmed") c.confirmed++;
    else if(v==="false_positive") c.false_positive++;
    else if(v==="fixed") c.fixed++;
    else c.pending++;
  });
  document.getElementById("cntConfirmed").innerHTML = "✅ Confirmado <b>"+c.confirmed+"</b>";
  document.getElementById("cntFalse").innerHTML = "❌ Falso positivo <b>"+c.false_positive+"</b>";
  document.getElementById("cntFixed").innerHTML = "🔧 Ya corregido <b>"+c.fixed+"</b>";
  document.getElementById("cntPend").innerHTML = "⏳ Pendiente <b>"+c.pending+"</b>";
}
function applyVerdicts(){
  document.querySelectorAll("[data-item]").forEach(function(box){
    var key = box.getAttribute("data-item");
    var e = entry(key);
    box.querySelectorAll("[data-verdict]").forEach(function(b){
      b.classList.toggle("on", b.getAttribute("data-verdict")===e.verdict);
    });
    box.querySelectorAll("textarea.note").forEach(function(note){
      if(note.value !== (e.note||"")) note.value = e.note||"";
    });
  });
  renderCounters();
}
function navItems(){
  var sec = viewSecs[currentView];
  if(!sec) return [];
  return Array.prototype.slice.call(sec.querySelectorAll("[data-navitem]"));
}
function markCurrent(){
  var items = navItems();
  items.forEach(function(el, i){ el.classList.toggle("current", i===currentIdx); });
}
function goItem(idx, fromLb){
  var items = navItems();
  if(!items.length) return;
  currentIdx = Math.max(0, Math.min(items.length-1, idx));
  markCurrent();
  var el = items[currentIdx];
  if(el && el.scrollIntoView) el.scrollIntoView({block:"nearest", inline:"nearest"});
  if(fromLb){
    var img = el ? el.querySelector("img[data-full]") : null;
    if(img) openLb(img);
  }
}
function stepItem(delta){
  var items = navItems();
  if(!items.length) return;
  goItem(currentIdx + delta, lb.classList.contains("open"));
}
function showView(name){
  currentView = name;
  Object.keys(viewSecs).forEach(function(k){
    if(viewSecs[k]) viewSecs[k].classList.toggle("visible", k===name);
  });
  tabBtns.forEach(function(btn){
    btn.classList.toggle("active", btn.getAttribute("data-view")===name);
  });
  currentIdx = 0;
  markCurrent();
}
tabBtns.forEach(function(btn){
  btn.addEventListener("click", function(){ showView(btn.getAttribute("data-view")); });
});
document.querySelectorAll("[data-verdict]").forEach(function(btn){
  btn.addEventListener("click", function(){
    var box = btn.closest("[data-item]");
    if(!box) return;
    var e = entry(box.getAttribute("data-item"));
    var v = btn.getAttribute("data-verdict");
    e.verdict = (e.verdict===v) ? null : v;
    save(); applyVerdicts();
  });
});
document.querySelectorAll("textarea.note").forEach(function(note){
  note.addEventListener("input", function(){
    var box = note.closest("[data-item]");
    if(box){ entry(box.getAttribute("data-item")).note = note.value; save(); }
  });
});
document.querySelectorAll("[data-navitem]").forEach(function(el){
  el.addEventListener("click", function(){
    var items = navItems();
    var i = items.indexOf(el);
    if(i>=0){ currentIdx = i; markCurrent(); }
  });
});

/* Lightbox con zoom 100% / 200% */
var lb = document.getElementById("lightbox");
var lbImg = document.getElementById("lbImg");
var lbCap = document.getElementById("lbCaption");
function setZoom(z){
  zoom = z;
  lbImg.classList.toggle("z200", z===200);
  document.getElementById("z100").classList.toggle("active", z===100);
  document.getElementById("z200").classList.toggle("active", z===200);
}
function openLb(img){
  lbImg.src = img.getAttribute("data-full") || img.src;
  lbCap.textContent = img.getAttribute("alt") || "";
  setZoom(100);
  lb.classList.add("open");
  document.getElementById("lbView").scrollTop = 0;
  document.getElementById("lbView").scrollLeft = 0;
}
document.querySelectorAll("img[data-full]").forEach(function(img){
  img.addEventListener("click", function(){
    var box = img.closest("[data-navitem]");
    if(box){
      var items = navItems();
      var i = items.indexOf(box);
      if(i>=0){ currentIdx = i; markCurrent(); }
    }
    openLb(img);
  });
});
lbImg.addEventListener("click", function(){ setZoom(zoom===100 ? 200 : 100); });
document.getElementById("z100").addEventListener("click", function(){ setZoom(100); });
document.getElementById("z200").addEventListener("click", function(){ setZoom(200); });
document.getElementById("lbClose").addEventListener("click", function(){ lb.classList.remove("open"); });
document.addEventListener("keydown", function(ev){
  if(ev.key==="Escape"){ lb.classList.remove("open"); return; }
  if(ev.altKey || ev.ctrlKey || ev.metaKey) return;
  var tag = ev.target && ev.target.tagName ? ev.target.tagName.toUpperCase() : "";
  if(tag==="TEXTAREA" || tag==="INPUT" || tag==="SELECT" || (ev.target && ev.target.isContentEditable)) return;
  if(ev.key==="ArrowRight"){
    if(lb.classList.contains("open") && zoom===200) return;
    ev.preventDefault(); stepItem(1);
  } else if(ev.key==="ArrowLeft"){
    if(lb.classList.contains("open") && zoom===200) return;
    ev.preventDefault(); stepItem(-1);
  }
});

/* Exportar revisión (.json) */
document.getElementById("btnExport").addEventListener("click", function(){
  var payload = {
    version: DATA.version,
    fecha: DATA.date,
    exportado: new Date().toISOString(),
    bugs: DATA.bugs.map(function(b){
      var e = state[b.key] || {verdict:null, note:""};
      return {
        bug_id: b.id, titulo: b.title, perfil: b.profile, severidad: b.severity,
        veredicto: e.verdict==="confirmed" ? "✅ Confirmado" : (e.verdict==="false_positive" ? "❌ Falso positivo" : (e.verdict==="fixed" ? "🔧 Ya corregido" : null)),
        nota: e.note || ""
      };
    }),
    evidencias: DATA.evidencias.map(function(ev){
      var e = state[ev.key] || {verdict:null, note:""};
      return {
        perfil: ev.profile, imagen: ev.src,
        veredicto: e.verdict==="confirmed" ? "✅ Confirmado" : (e.verdict==="false_positive" ? "❌ Falso positivo" : (e.verdict==="fixed" ? "🔧 Ya corregido" : null)),
        nota: e.note || ""
      };
    })
  };
  var blob = new Blob([JSON.stringify(payload, null, 2)], {type:"application/json"});
  var a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "revision_caceria_bugs.json";
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(function(){ URL.revokeObjectURL(a.href); }, 1000);
});

showView("bugs");
applyVerdicts();
})();
"""

_LIGHTBOX_HTML = (
    '<div id="lightbox" role="dialog" aria-label="Imagen ampliada">'
    '<div class="lb-bar"><span class="cap" id="lbCaption"></span>'
    '<button type="button" id="z100" class="active">100 %</button>'
    '<button type="button" id="z200">200 %</button>'
    '<button type="button" id="lbClose">✕ Cerrar (Esc)</button></div>'
    '<div class="lb-view" id="lbView"><img id="lbImg" alt=""></div></div>'
)

_VERDICT_LABELS = (
    ("confirmed", "ok", "✅ Confirmado"),
    ("false_positive", "bad", "❌ Falso positivo"),
    ("fixed", "fix", "🔧 Ya corregido"),
)


def _verdict_html(item_key: str, aria_label: str) -> str:
    buttons = "".join(
        '<button type="button" class="%s" data-verdict="%s">%s</button>' % (css, value, label)
        for value, css, label in _VERDICT_LABELS
    )
    return (
        '<div class="verdict">%s'
        '<textarea class="note" placeholder="Nota opcional del diseñador (se guarda sola)…" '
        'aria-label="Nota de %s"></textarea></div>' % (buttons, _esc(aria_label))
    )


def _slug_key(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", _unaccent(str(text or "")).casefold()).strip("_")
    return slug or "item"


def _evidence_key(profile_name: str, item: dict, index: int) -> str:
    stem = Path(item["src"]).stem
    return "evidencia:%s:%03d:%s" % (_slug_key(profile_name), index, _slug_key(stem))


def _bug_media_html(bug: dict) -> str:
    if not bug["evidence"]:
        return '<div class="noimg">Sin evidencia visual adjunta en este bug.</div>'
    parts = []
    for item in bug["evidence"]:
        if _is_image(item["src"]):
            parts.append(
                '<figure><img src="%s" data-full="%s" alt="%s — clic para zoom" loading="lazy"></figure>'
                % (_esc(item["src"]), _esc(item["src"]), _esc("%s · %s" % (bug["id"], item["label"])))
            )
        else:
            parts.append(
                '<div class="badges"><span class="badge file">📎 %s</span></div>' % _esc(item["src"])
            )
    return "".join(parts)


def _bug_card_html(bug: dict, bug_key: str) -> str:
    body = []
    if bug["description"]:
        body.append("<p><b>Qué pasó:</b> %s</p>" % _esc(bug["description"]))
    if bug["expected"]:
        body.append("<p><b>Esperado:</b> %s</p>" % _esc(bug["expected"]))
    if bug["actual"]:
        body.append("<p><b>Obtenido:</b> %s</p>" % _esc(bug["actual"]))
    if bug["steps"]:
        body.append(
            "<p><b>Pasos para reproducirlo:</b></p><ol>%s</ol>"
            % "".join("<li>%s</li>" % _esc(step) for step in bug["steps"])
        )
    badges = [
        '<span class="badge sev-%s">%s</span>' % (_esc(bug["severity"]), _esc(bug["severity"])),
        '<span class="badge">👤 %s</span>' % _esc(bug["profile"] or "Sin perfil"),
        '<span class="badge">%s</span>' % _esc(bug["id"]),
    ]
    if bug["location"]:
        badges.append('<span class="badge">📍 %s</span>' % _esc(bug["location"]))
    if bug["check"]:
        badges.append('<span class="badge">🧪 %s</span>' % _esc(bug["check"]))
    return (
        '<article class="bug-card" data-navitem data-item="%s">'
        '<div class="bug-head"><h3>%s — %s</h3><div class="badges" style="padding:0">%s</div></div>'
        '<div class="bug-body">%s</div>%s%s</article>'
        % (
            _esc(bug_key),
            _esc(bug["id"]),
            _esc(bug["title"] or "Sin título"),
            "".join(badges),
            "".join(body),
            _bug_media_html(bug),
            _verdict_html(bug_key, "%s %s" % (bug["id"], bug["title"] or "")),
        )
    )


def _evidence_gallery_html(profiles: list[dict], keys_by_profile: dict[str, list[str]]) -> str:
    blocks = []
    for profile in profiles:
        keys = keys_by_profile.get(profile["name"], [])
        cards = []
        for item, key in zip(profile["evidence"], keys):
            if _is_image(item["src"]):
                media = (
                    '<img src="%s" data-full="%s" alt="%s — clic para zoom" loading="lazy">'
                    % (_esc(item["src"]), _esc(item["src"]), _esc("%s · %s" % (profile["name"], item["label"])))
                )
            else:
                media = '<div class="noimg">📎 %s</div>' % _esc(item["src"])
            cards.append(
                '<figure class="card" data-navitem data-item="%s">%s'
                '<div class="badges"><span class="badge">%s</span><span class="badge file">%s</span></div>%s</figure>'
                % (
                    _esc(key),
                    media,
                    _esc(profile["name"]),
                    _esc(item["src"]),
                    _verdict_html(key, "%s · %s" % (profile["name"], item["label"])),
                )
            )
        if not cards:
            cards_html = '<div class="noimg">Sin evidencias visuales para este perfil (los checks fueron por datos o texto).</div>'
        else:
            cards_html = '<div class="grid">%s</div>' % "".join(cards)
        meta_badges = []
        if profile["checks_passed"] is not None:
            meta_badges.append('<span class="badge">🧪 %d checks pasados</span>' % profile["checks_passed"])
        if profile["status"]:
            meta_badges.append('<span class="badge">%s</span>' % _esc(profile["status"]))
        blocks.append(
            '<div class="profile-block"><h3>👤 %s %s</h3>%s</div>'
            % (_esc(profile["name"]), "".join(meta_badges), cards_html)
        )
    if not blocks:
        return '<div class="noimg">Sin evidencias visuales en esta cacería.</div>'
    return "".join(blocks)


def _page_shell(title: str, body_header: str, main_html: str, footer_text: str, script: str | None = None) -> str:
    script_html = "<script>%s</script>\n" % script if script else ""
    return (
        "<!doctype html>\n"
        '<html lang="es">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>%s</title>\n<style>%s</style>\n</head>\n<body>\n"
        "%s\n<main>\n%s\n</main>\n%s\n<footer>%s</footer>\n%s</body>\n</html>\n"
        % (_esc(title), _CSS, body_header, main_html, _LIGHTBOX_HTML, _esc(footer_text), script_html)
    )


def render_hunt_html(hunt_data: dict) -> str:
    parts = _extract_hunt(hunt_data)
    bugs, profiles = parts["bugs"], parts["profiles"]
    counts = _severity_counts(bugs)
    checks = parts["checks_passed"]

    bug_keys = ["bug:%s" % bug["id"] for bug in bugs]
    keys_by_profile: dict[str, list[str]] = {}
    evidencia_rows = []
    for profile in profiles:
        keys = []
        for index, item in enumerate(profile["evidence"], 1):
            key = _evidence_key(profile["name"], item, index)
            keys.append(key)
            evidencia_rows.append({"key": key, "profile": profile["name"], "src": item["src"]})
        keys_by_profile[profile["name"]] = keys

    items = [{"key": k} for k in bug_keys] + [{"key": row["key"]} for row in evidencia_rows]
    run_key = _slug_key("%s_%s" % (parts["version"] or "sin_version", parts["date"] or "sin_fecha"))
    data_payload = {
        "run_key": run_key,
        "version": parts["version"],
        "date": parts["date"],
        "items": items,
        "bugs": [
            {"key": key, "id": bug["id"], "title": bug["title"], "profile": bug["profile"], "severity": bug["severity"]}
            for bug, key in zip(bugs, bug_keys)
        ],
        "evidencias": evidencia_rows,
    }
    data_json = json.dumps(data_payload, ensure_ascii=False).replace("</", "<\\/")

    chips = [
        '<span class="chip">Versión <b>%s</b></span>' % _esc(parts["version"] or "—"),
        '<span class="chip">Fecha <b>%s</b></span>' % _esc(parts["date"] or "—"),
        '<span class="chip">Perfiles corridos <b>%d</b></span>' % parts["profiles_run"],
        '<span class="chip">Checks pasados <b>%s</b></span>' % _esc(checks if checks is not None else "—"),
        '<span class="chip">🐛 Bugs <b>%d</b></span>' % len(bugs),
    ]
    for label in SEVERITIES:
        chips.append(
            '<span class="chip"><span class="badge sev-%s">%s</span> <b>%d</b></span>'
            % (_esc(label), _esc(label), counts[label])
        )

    gallery_html = _evidence_gallery_html(profiles, keys_by_profile)
    if bugs:
        bugs_html = "".join(_bug_card_html(bug, key) for bug, key in zip(bugs, bug_keys))
    else:
        bugs_html = (
            '<div class="empty-ok"><div class="big">✅ 0 bugs encontrados en esta cacería</div>'
            "<p>Todos los checks automáticos pasaron. Aun así, revisa con tus ojos la galería de "
            "evidencias de cada perfil: que un check pase no garantiza que todo se vea bien.</p></div>"
            + gallery_html
        )
    evidence_html = (
        "<p class=\"sub\">Capturas y archivos que generó cada perfil. Revísalos con tus ojos aunque los "
        "checks automáticos hayan pasado; si algo se ve raro, márcalo con su veredicto.</p>" + gallery_html
    )

    header = (
        '<header class="top">\n'
        "<h1>🐛 Cacería de Bugs — Revisión</h1>\n"
        '<p class="sub">Versión %s · %s · %d perfiles corridos · %s checks pasados. '
        "Haz clic en cualquier imagen para verla grande. Con las flechas ← y → te mueves de un bug o "
        "evidencia a la siguiente (sin interferir en las notas ni en el zoom 200 %%); Esc cierra el zoom.</p>\n"
        '<div class="chips">%s</div>\n'
        '<div class="counters">'
        '<span class="chip ok" id="cntConfirmed">✅ Confirmado <b>0</b></span>'
        '<span class="chip bad" id="cntFalse">❌ Falso positivo <b>0</b></span>'
        '<span class="chip" id="cntFixed">🔧 Ya corregido <b>0</b></span>'
        '<span class="chip pend" id="cntPend">⏳ Pendientes <b>%d</b></span>'
        '<button type="button" class="primary" id="btnExport">⬇ Exportar revisión (.json)</button></div>\n'
        '<nav class="tabs">'
        '<button type="button" class="active" data-view="bugs">🐛 Bugs encontrados (%d)</button>'
        '<button type="button" data-view="evidence">🖼️ Evidencias visuales por perfil (%d)</button>'
        "</nav>\n</header>"
        % (
            _esc(parts["version"] or "—"),
            _esc(parts["date"] or "—"),
            parts["profiles_run"],
            _esc(checks if checks is not None else "—"),
            "".join(chips),
            len(items),
            len(bugs),
            len(evidencia_rows),
        )
    )
    main_html = (
        '<section class="view" id="viewBugs"><h2>🐛 Bugs encontrados</h2>%s</section>\n'
        '<section class="view" id="viewEvidence"><h2>🖼️ Evidencias visuales por perfil</h2>%s</section>'
        % (bugs_html, evidence_html)
    )
    js = _HUNT_JS.replace("__DATA__", data_json)
    return _page_shell(
        "Cacería de Bugs — Revisión",
        header,
        main_html,
        "Tus veredictos y notas se guardan en este navegador (localStorage). Usa «Exportar revisión (.json)» "
        "para descargarlos y guardar el archivo en la carpeta _revision de esta cacería.",
        script=js,
    )


def render_verify_html(verify_data: dict) -> str:
    parts = _extract_verify(verify_data)
    results = parts["results"]
    fixed = sum(1 for r in results if r["status_key"] == "fixed")
    failing = sum(1 for r in results if r["status_key"] == "failing")
    errors = sum(1 for r in results if r["status_key"] == "error")

    chips = [
        '<span class="chip">Versión <b>%s</b></span>' % _esc(parts["version"] or "—"),
        '<span class="chip">Fecha <b>%s</b></span>' % _esc(parts["date"] or "—"),
        '<span class="chip ok">✅ Corregido y verificado <b>%d</b></span>' % fixed,
        '<span class="chip bad">❌ Sigue fallando <b>%d</b></span>' % failing,
        '<span class="chip pend">⚠️ Error al re-probar <b>%d</b></span>' % errors,
        '<span class="chip">🧪 Bugs re-probados <b>%d</b></span>' % len(results),
    ]
    header = (
        '<header class="top">\n'
        "<h1>✅ Verificación de correcciones</h1>\n"
        '<p class="sub">Qué pasó al re-probar cada bug de la cacería: si quedó corregido, si sigue fallando o si ni siquiera se pudo re-probar.</p>\n'
        '<div class="chips">%s</div>\n</header>' % "".join(chips)
    )
    if results:
        rows = "".join(
            "<tr><td><b>%s</b></td><td>%s</td><td>%s</td>"
            '<td><span class="badge sev-%s">%s</span></td>'
            '<td><span class="pill %s">%s</span></td><td>%s</td></tr>'
            % (
                _esc(row["id"]),
                _esc(row["title"] or "—"),
                _esc(row["profile"] or "—"),
                _esc(row["severity"]),
                _esc(row["severity"]),
                _esc(row["status_key"]),
                _esc(row["status"]),
                _esc(row["detail"] or "—"),
            )
            for row in results
        )
        main_html = (
            '<div class="table-wrap"><table class="verify">'
            "<thead><tr><th>Bug</th><th>Título</th><th>Perfil</th><th>Severidad</th><th>Estado</th><th>Detalle de la comprobación</th></tr></thead>"
            "<tbody>%s</tbody></table></div>" % rows
        )
    else:
        main_html = '<div class="empty-ok"><div class="big">Sin bugs para re-probar</div><p>No hubo bugs en esta verificación.</p></div>'
    return _page_shell(
        "Verificación de correcciones",
        header,
        main_html,
        "Si un bug quedó «❌ Sigue fallando», vuelve al paso 3 del playbook (corregir) y corre verify otra vez.",
        script=None,
    )


# --------------------------------------------------------------------------
# Escritura de archivos (atómica, vía schema.py)
# --------------------------------------------------------------------------


def write_hunt_reports(out_dir: Path, hunt_data: dict) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "bugs.json"
    md_path = out / "BUG_HUNT_REPORT.md"
    html_path = out / "BUG_HUNT_REVIEW.html"
    atomic_write_json(json_path, _sanitize_data(hunt_data if isinstance(hunt_data, dict) else {}))
    atomic_write_text(md_path, render_hunt_markdown(hunt_data))
    atomic_write_text(html_path, render_hunt_html(hunt_data))
    return {"json": json_path, "md": md_path, "html": html_path}


def write_verify_reports(out_dir: Path, verify_data: dict) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "verify.json"
    md_path = out / "VERIFY_REPORT.md"
    html_path = out / "VERIFY_REPORT.html"
    atomic_write_json(json_path, _sanitize_data(verify_data if isinstance(verify_data, dict) else {}))
    atomic_write_text(md_path, render_verify_markdown(verify_data))
    atomic_write_text(html_path, render_verify_html(verify_data))
    return {"json": json_path, "md": md_path, "html": html_path}


__all__ = [
    "render_hunt_markdown",
    "render_hunt_html",
    "render_verify_markdown",
    "render_verify_html",
    "write_hunt_reports",
    "write_verify_reports",
]
