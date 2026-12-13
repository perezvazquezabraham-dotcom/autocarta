"""Generador de reportes legibles del Sistema de Evaluación Empírica.

Escribe, con escritura atómica (vía ``schema.py``), los archivos de cada
corrida (``run.json``, ``EVAL_REPORT.md``, ``EVAL_REPORT.html``) y de cada
comparación (``comparison.json``, ``COMPARE_REPORT.md``,
``COMPARE_REPORT.html``). Todo en español claro, sin rutas absolutas de
máquina y con las imágenes como rutas relativas.

Solo biblioteca estándar.
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------
# Imports del paquete (con respaldo por archivo hermano, como en compare.py)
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


def _fallback_atomic_write_text(path: Path, text: str) -> Path:
    import os
    import tempfile

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def _fallback_atomic_write_json(path: Path, data: dict) -> Path:
    return _fallback_atomic_write_text(
        Path(path), json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    )


try:
    from tools.empirical_eval.schema import atomic_write_json, atomic_write_text
except Exception:  # pragma: no cover - depende de cómo se cargue el módulo
    try:
        from .schema import atomic_write_json, atomic_write_text  # type: ignore
    except Exception:  # pragma: no cover - respaldo por archivo hermano
        try:
            _schema = _load_sibling_module(
                "_empirical_eval_schema_fallback_report", "schema.py"
            )
            atomic_write_text = _schema.atomic_write_text
            atomic_write_json = _schema.atomic_write_json
        except Exception:  # pragma: no cover - último recurso local
            atomic_write_text = _fallback_atomic_write_text
            atomic_write_json = _fallback_atomic_write_json

try:
    from tools.empirical_eval.compare import (
        dimension_label,
        extract_dimensions,
        extract_total_score,
        format_number,
        run_id_of,
        run_version_of,
        sanitize_text,
    )
except Exception:  # pragma: no cover - depende de cómo se cargue el módulo
    try:
        from .compare import (  # type: ignore
            dimension_label,
            extract_dimensions,
            extract_total_score,
            format_number,
            run_id_of,
            run_version_of,
            sanitize_text,
        )
    except Exception:  # pragma: no cover - respaldo por archivo hermano
        _compare = _load_sibling_module("_empirical_eval_compare_fallback", "compare.py")
        dimension_label = _compare.dimension_label
        extract_dimensions = _compare.extract_dimensions
        extract_total_score = _compare.extract_total_score
        format_number = _compare.format_number
        run_id_of = _compare.run_id_of
        run_version_of = _compare.run_version_of
        sanitize_text = _compare.sanitize_text

# --------------------------------------------------------------------------
# Texto, rutas y valores seguros para reportes
# --------------------------------------------------------------------------

_VERDICT_ES = {
    "improved": ("✅", "Mejoró", "improved"),
    "unchanged": ("➖", "Igual", "unchanged"),
    "regressed": ("❌", "Empeoró", "regressed"),
}

_FOOTER_NOTE = (
    "Reporte generado por la herramienta de laboratorio de evaluación "
    "(carpeta `tools/`). No forma parte de la entrega final de AutoCarta "
    "ni toca las cartas originales."
)


def _esc(value: Any) -> str:
    return html.escape(sanitize_text(value), quote=True)


def _verdict_label(verdict: Any) -> str:
    icon, label, _raw = _VERDICT_ES.get(
        str(verdict or ""), ("•", sanitize_text(verdict), str(verdict or ""))
    )
    return f"{icon} {label}"


def _verdict_label_with_raw(verdict: Any) -> str:
    raw = str(verdict or "")
    if raw in _VERDICT_ES:
        return f"{_verdict_label(raw)} ({raw})"
    return sanitize_text(raw or "—")


def _fmt_value(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "Sí" if value else "No"
    if isinstance(value, (int, float)):
        return format_number(value)
    if isinstance(value, (list, dict)):
        text = json.dumps(value, ensure_ascii=False)
        text = sanitize_text(text)
        return text if len(text) <= 140 else text[:137] + "…"
    return sanitize_text(value)


def _fmt_score(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return format_number(value)
    return _fmt_value(value)


def _fmt_delta_abs(value: Any) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "—"
    number = float(value)
    sign = "+" if number > 0 else ""
    return f"{sign}{number:.1f}"


def _relative_path(value: Any) -> str:
    """Ruta relativa para el reporte; si venía absoluta, queda el nombre."""
    if isinstance(value, dict):
        for key in ("path", "relative_path", "file", "filename", "src", "name", "url"):
            if value.get(key):
                value = value[key]
                break
        else:
            return ""
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith(("http://", "https://")):
        return text
    normalized = text.replace("\\", "/")
    if (
        re.match(r"^[A-Za-z]:/", normalized)
        or normalized.startswith("//")
        or normalized.startswith("/")
    ):
        parts = [p for p in normalized.split("/") if p]
        return parts[-1] if parts else ""
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _sanitize_data(value: Any) -> Any:
    """Copia profunda sin rutas absolutas, para escribir los JSON."""
    if isinstance(value, dict):
        return {str(k): _sanitize_data(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_data(v) for v in value]
    if isinstance(value, str):
        return sanitize_text(value)
    return value


def _md_escape(value: Any) -> str:
    text = _fmt_value(value) if not isinstance(value, str) else sanitize_text(value)
    return text.replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def _first_present(obj: Any, keys) -> Any:
    if isinstance(obj, dict):
        for key in keys:
            if key in obj and obj[key] is not None:
                return obj[key]
    return None


# --------------------------------------------------------------------------
# Extracción de casos y artefactos de una corrida
# --------------------------------------------------------------------------


def _normalize_case(item: Any, index: int) -> dict:
    if isinstance(item, str):
        return {"id": sanitize_text(item), "status": "", "score": None, "detail": ""}
    if not isinstance(item, dict):
        return {"id": f"Caso {index + 1}", "status": "", "score": None, "detail": ""}
    case_id = _first_present(item, ("id", "case_id", "name", "title", "case")) or f"Caso {index + 1}"
    raw_status = _first_present(item, ("status", "result", "outcome", "verdict", "state"))
    if raw_status is None and isinstance(item.get("ok"), bool):
        raw_status = "passed" if item["ok"] else "failed"
    status_text = ""
    if raw_status:
        raw = str(raw_status).strip()
        lowered = raw.lower()
        mapping = {
            "pass": "Pasó",
            "passed": "Pasó",
            "ok": "Pasó",
            "success": "Pasó",
            "succeeded": "Pasó",
            "fail": "Falló",
            "failed": "Falló",
            "error": "Falló",
            "skipped": "Saltado",
            "skip": "Saltado",
            "running": "En curso",
        }
        pretty = mapping.get(lowered, raw)
        status_text = pretty if pretty.lower() == lowered else f"{pretty} ({raw})"
    score = _first_present(item, ("score", "total_score", "points"))
    detail = _first_present(
        item,
        ("message", "detail", "summary", "details", "error", "notes", "description", "reason"),
    )
    case_failures = item.get("failures")
    if isinstance(case_failures, (list, tuple)) and case_failures:
        failures_txt = "; ".join(str(f) for f in case_failures[:3])
        detail = f"{detail} Fallos: {failures_txt}" if detail else f"Fallos: {failures_txt}"
    if detail is None and isinstance(item.get("metrics"), dict):
        detail = ", ".join(
            f"{k}: {_fmt_value(v)}" for k, v in list(item["metrics"].items())[:3]
        )
    return {
        "id": sanitize_text(case_id),
        "status": sanitize_text(status_text),
        "score": score if isinstance(score, (int, float)) and not isinstance(score, bool) else None,
        "detail": sanitize_text(detail) if detail else "",
    }


def _extract_cases(run: dict) -> list:
    cases: list = []
    for key in ("cases", "case_results"):
        val = run.get(key)
        if isinstance(val, list):
            cases.extend(_normalize_case(item, i) for i, item in enumerate(val))
            if cases:
                return cases
    # Sin lista propia: casos guardados dentro de cada pilar (dims/dimensions).
    for container_key in ("dims", "dimensions"):
        raw_dims = run.get(container_key)
        if isinstance(raw_dims, dict):
            for dim_name, dim_obj in raw_dims.items():
                if isinstance(dim_obj, dict) and isinstance(dim_obj.get("cases"), list):
                    for i, item in enumerate(dim_obj["cases"]):
                        row = _normalize_case(item, i)
                        row["id"] = f"{row['id']} ({dimension_label(str(dim_name))})"
                        cases.append(row)
    return cases


def _extract_png_artifacts(run: dict) -> list:
    found: list[str] = []
    for key in ("artifacts", "images", "screenshots", "artifact_paths"):
        val = run.get(key)
        items: list = []
        if isinstance(val, list):
            items = list(val)
        elif isinstance(val, dict):
            items = list(val.values())
        elif isinstance(val, str):
            items = [val]
        for item in items:
            path_value: Any = item
            mime = ""
            if isinstance(item, dict):
                mime = str(_first_present(item, ("type", "mime", "media_type")) or "")
                path_value = _first_present(
                    item, ("path", "relative_path", "file", "filename", "src", "name", "url")
                )
            if not path_value:
                continue
            rel = _relative_path(path_value)
            lowered = rel.lower().split("?")[0]
            if lowered.endswith(".png") or "png" in mime.lower():
                if rel and rel not in found:
                    found.append(rel)
    # Artefactos guardados dentro de cada pilar o en sus casos (dims/dimensions).
    for container_key in ("dims", "dimensions"):
        raw_dims = run.get(container_key)
        if not isinstance(raw_dims, dict):
            continue
        for dim_obj in raw_dims.values():
            if not isinstance(dim_obj, dict):
                continue
            extra_items: list = []
            for key in ("artifacts", "images", "screenshots", "artifact_paths"):
                val = dim_obj.get(key)
                if isinstance(val, list):
                    extra_items.extend(val)
                elif isinstance(val, str):
                    extra_items.append(val)
            dim_cases = dim_obj.get("cases")
            if isinstance(dim_cases, list):
                for case in dim_cases:
                    if isinstance(case, dict):
                        if isinstance(case.get("artifacts"), list):
                            extra_items.extend(case["artifacts"])
                        for key in ("image", "artifact", "screenshot", "output_image", "path"):
                            if case.get(key):
                                extra_items.append(case[key])
            for item in extra_items:
                path_value: Any = item
                if isinstance(item, dict):
                    path_value = _first_present(
                        item, ("path", "relative_path", "file", "filename", "src", "name", "url")
                    )
                if not path_value:
                    continue
                rel = _relative_path(path_value)
                if rel.lower().split("?")[0].endswith(".png") and rel not in found:
                    found.append(rel)
    return found


def _run_summary(run: dict) -> dict:
    run = run if isinstance(run, dict) else {}
    dims = extract_dimensions(run)
    total = extract_total_score(run, {name: info["score"] for name, info in dims.items()})
    timestamp = _first_present(
        run, ("timestamp", "started_at", "created_at", "run_at", "date", "time")
    )
    if timestamp is None:
        for meta_key in ("metadata", "meta", "run_info", "info"):
            meta = run.get(meta_key)
            if isinstance(meta, dict):
                timestamp = _first_present(
                    meta, ("timestamp", "started_at", "created_at", "run_at", "date", "time")
                )
                if timestamp:
                    break
    return {
        "run_id": run_id_of(run),
        "version": run_version_of(run),
        "total": float(total),
        "dims": dims,
        "cases": _extract_cases(run),
        "artifacts": _extract_png_artifacts(run),
        "timestamp": sanitize_text(timestamp) if timestamp else "",
        "tier": sanitize_text(run.get("tier")) if run.get("tier") else "",
    }


_CSS = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { margin: 0; font-family: system-ui, "Segoe UI", Arial, sans-serif; background: #f4f6f8; color: #1c2733; }
main { max-width: 1080px; margin: 0 auto; padding: 28px 20px 40px; }
h1 { font-size: 28px; margin: 0 0 6px; }
h2 { font-size: 20px; margin: 30px 0 12px; }
h3 { font-size: 16px; margin: 18px 0 8px; }
.meta { color: #5b6b7a; margin: 0 0 18px; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 14px; }
.card { background: #fff; border: 1px solid #dde4ea; border-radius: 12px; padding: 16px; }
.card.total { border-color: #9db8c9; }
.card .label { font-size: 13px; color: #5b6b7a; text-transform: uppercase; letter-spacing: .04em; }
.card .score { font-size: 34px; font-weight: 700; margin: 6px 0 2px; }
.card .of { color: #5b6b7a; font-size: 13px; }
.meter { height: 10px; background: #e7edf2; border-radius: 999px; overflow: hidden; margin-top: 10px; }
.meter-fill { height: 100%; background: #2f7fc4; border-radius: 999px; }
.badge { display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 13px; font-weight: 600; margin-top: 8px; }
.badge-improved { background: #e3f4e7; color: #146c2e; }
.badge-unchanged { background: #e8eef3; color: #44566a; }
.badge-regressed { background: #fbe4e4; color: #a11c1c; }
table { width: 100%; border-collapse: collapse; background: #fff; border: 1px solid #dde4ea; border-radius: 10px; overflow: hidden; }
th, td { text-align: left; padding: 9px 12px; border-bottom: 1px solid #edf1f4; font-size: 14px; vertical-align: top; }
th { background: #eef3f7; font-size: 12px; text-transform: uppercase; letter-spacing: .04em; color: #44566a; }
tr:last-child td { border-bottom: none; }
ul.good li::marker { color: #146c2e; }
ul.bad li::marker { color: #a11c1c; }
.gallery { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 14px; }
.gallery figure { margin: 0; background: #fff; border: 1px solid #dde4ea; border-radius: 12px; padding: 10px; }
.gallery img { width: 100%; height: auto; border-radius: 8px; display: block; }
.gallery figcaption { font-size: 12px; color: #5b6b7a; margin-top: 8px; word-break: break-all; }
.empty { color: #5b6b7a; background: #fff; border: 1px dashed #c4d0da; border-radius: 10px; padding: 12px 16px; }
footer { margin-top: 36px; color: #5b6b7a; font-size: 13px; }
"""


def _page(title: str, body_html: str) -> str:
    return (
        "<!doctype html>\n<html lang=\"es\">\n<head>\n<meta charset=\"utf-8\">\n"
        f"<title>{_esc(title)}</title>\n<style>{_CSS}</style>\n</head>\n<body>\n"
        f"<main>\n{body_html}\n</main>\n</body>\n</html>\n"
    )


def _badge_html(verdict: Any, with_raw: bool = True) -> str:
    raw = str(verdict or "")
    css_class = raw if raw in _VERDICT_ES else "unchanged"
    text = _esc(_verdict_label_with_raw(raw) if with_raw else _verdict_label(raw))
    return f'<span class="badge badge-{html.escape(css_class, quote=True)}">{text}</span>'


def _card_html(label: str, score: Any, verdict: Any = None, extra_class: str = "") -> str:
    numeric = float(score) if isinstance(score, (int, float)) and not isinstance(score, bool) else 0.0
    width = max(0.0, min(100.0, numeric))
    width_text = f"{width:.1f}".rstrip("0").rstrip(".") if "." in f"{width:.1f}" else f"{width:.1f}"
    badge = _badge_html(verdict) if verdict else ""
    return (
        f'<div class="card {html.escape(extra_class, quote=True).strip()}">'
        f'<div class="label">{_esc(label)}</div>'
        f'<div class="score">{_esc(_fmt_score(numeric))}</div>'
        f'<div class="of">de 100</div>'
        f'<div class="meter"><div class="meter-fill" style="width:{html.escape(width_text, quote=True)}%"></div></div>'
        f"{badge}</div>"
    )


def _table_html(headers: list, rows: list) -> str:
    head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
    body_rows = []
    for row in rows:
        cells = "".join(f"<td>{cell}</td>" for cell in row)
        body_rows.append(f"<tr>{cells}</tr>")
    return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(body_rows)}</tbody></table>"


# --------------------------------------------------------------------------
# Markdown: corrida
# --------------------------------------------------------------------------


def render_run_markdown(run_data: dict, comparison: dict | None = None) -> str:
    summary = _run_summary(run_data if isinstance(run_data, dict) else {})
    lines: list[str] = ["# Reporte de evaluación — AutoCarta", ""]
    if summary["run_id"]:
        lines.append(f"- **Corrida:** {_md_escape(summary['run_id'])}")
    if summary["version"]:
        lines.append(f"- **Versión de la app:** {_md_escape(summary['version'])}")
    if summary["timestamp"]:
        lines.append(f"- **Fecha:** {_md_escape(summary['timestamp'])}")
    if summary["tier"]:
        lines.append(f"- **Tamaño de prueba (tier):** {_md_escape(summary['tier'])}")
    lines.append("")

    total_verdict = None
    if isinstance(comparison, dict):
        total_verdict = comparison.get("overall_verdict")
    lines.append("## Puntaje total")
    lines.append("")
    total_line = f"**{_fmt_score(summary['total'])}/100**"
    if total_verdict:
        total_line += f" — {_verdict_label_with_raw(total_verdict)}"
    lines.append(total_line)
    lines.append("")
    lines.append("## Puntaje por pilar")
    lines.append("")
    lines.append("| Pilar | Puntaje |")
    lines.append("|---|---|")
    for dim, info in summary["dims"].items():
        lines.append(
            f"| {_md_escape(dimension_label(dim))} ({_md_escape(dim)}) "
            f"| {_md_escape(_fmt_score(info['score']))}/100 |"
        )
    if not summary["dims"]:
        lines.append("| — | — |")
    lines.append("")

    lines.append("## Métricas por pilar")
    lines.append("")
    any_metrics = False
    for dim, info in summary["dims"].items():
        if not info["metrics"]:
            continue
        any_metrics = True
        lines.append(f"### {_md_escape(dimension_label(dim))} ({_md_escape(dim)})")
        lines.append("")
        lines.append("| Métrica | Valor |")
        lines.append("|---|---|")
        for key, val in info["metrics"].items():
            lines.append(f"| {_md_escape(key)} | {_md_escape(_fmt_value(val))} |")
        lines.append("")
    if not any_metrics:
        lines.append("Sin métricas registradas en esta corrida.")
        lines.append("")

    critical_lines: list[str] = []
    for dim, info in summary["dims"].items():
        for failure in info["critical_failures"]:
            critical_lines.append(
                f"- {_md_escape(dimension_label(dim))} ({_md_escape(dim)}): {_md_escape(failure)}"
            )
    if critical_lines:
        lines.append("## Fallos críticos")
        lines.append("")
        lines.extend(critical_lines)
        lines.append("")

    lines.append("## Casos de prueba")
    lines.append("")
    if summary["cases"]:
        lines.append("| Caso | Estado | Puntaje | Detalle |")
        lines.append("|---|---|---|---|")
        for case in summary["cases"]:
            score_txt = _md_escape(_fmt_score(case["score"])) if case["score"] is not None else "—"
            lines.append(
                f"| {_md_escape(case['id'])} | {_md_escape(case['status'] or '—')} "
                f"| {score_txt} | {_md_escape(case['detail'] or '—')} |"
            )
        lines.append("")
    else:
        lines.append("Sin casos registrados en esta corrida.")
        lines.append("")

    if summary["artifacts"]:
        lines.append("## Imágenes")
        lines.append("")
        for path in summary["artifacts"]:
            name = path.rstrip("/").split("/")[-1]
            lines.append(f"- ![{_md_escape(name)}]({path})")
        lines.append("")

    if isinstance(comparison, dict) and comparison:
        lines.append("## Comparación con la versión anterior")
        lines.append("")
        lines.extend(_comparison_md_lines(comparison))

    lines.append(f"_{_FOOTER_NOTE}_")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# HTML: corrida
# --------------------------------------------------------------------------


def render_run_html(run_data: dict, comparison: dict | None = None) -> str:
    summary = _run_summary(run_data if isinstance(run_data, dict) else {})
    parts: list[str] = ["<h1>Reporte de evaluación — AutoCarta</h1>"]
    meta_bits = []
    if summary["run_id"]:
        meta_bits.append(f"Corrida: {_esc(summary['run_id'])}")
    if summary["version"]:
        meta_bits.append(f"Versión: {_esc(summary['version'])}")
    if summary["timestamp"]:
        meta_bits.append(f"Fecha: {_esc(summary['timestamp'])}")
    if summary["tier"]:
        meta_bits.append(f"Tamaño de prueba (tier): {_esc(summary['tier'])}")
    if meta_bits:
        parts.append(f'<p class="meta">{" · ".join(meta_bits)}</p>')

    total_verdict = comparison.get("overall_verdict") if isinstance(comparison, dict) else None
    cards = [_card_html("Puntaje total", summary["total"], total_verdict, "total")]
    comp_dims = comparison.get("dim_comparisons") if isinstance(comparison, dict) else None
    for dim, info in summary["dims"].items():
        verdict = None
        if isinstance(comp_dims, dict) and isinstance(comp_dims.get(dim), dict):
            verdict = comp_dims[dim].get("verdict")
        cards.append(
            _card_html(f"{dimension_label(dim)} ({dim})", info["score"], verdict)
        )
    parts.append('<section class="cards">' + "".join(cards) + "</section>")

    for dim, info in summary["dims"].items():
        if not info["metrics"]:
            continue
        parts.append(f"<h2>Métricas — {_esc(dimension_label(dim))} ({_esc(dim)})</h2>")
        # _table_html recibe celdas ya escapadas como HTML interno.
        html_rows = [[_esc(key), _esc(_fmt_value(val))] for key, val in info["metrics"].items()]
        parts.append(_table_html(["Métrica", "Valor"], html_rows))

    critical_items = []
    for dim, info in summary["dims"].items():
        for failure in info["critical_failures"]:
            critical_items.append(
                f"<li>{_esc(dimension_label(dim))} ({_esc(dim)}): {_esc(failure)}</li>"
            )
    if critical_items:
        parts.append("<h2>Fallos críticos</h2>")
        parts.append('<ul class="bad">' + "".join(critical_items) + "</ul>")

    parts.append("<h2>Casos de prueba</h2>")
    if summary["cases"]:
        case_rows = [
            [
                _esc(case["id"]),
                _esc(case["status"] or "—"),
                _esc(_fmt_score(case["score"])) if case["score"] is not None else "—",
                _esc(case["detail"] or "—"),
            ]
            for case in summary["cases"]
        ]
        parts.append(_table_html(["Caso", "Estado", "Puntaje", "Detalle"], case_rows))
    else:
        parts.append('<p class="empty">Sin casos registrados en esta corrida.</p>')

    if isinstance(comparison, dict) and comparison:
        parts.append("<h2>Comparación con la versión anterior</h2>")
        parts.append(_comparison_html_body(comparison))

    if summary["artifacts"]:
        parts.append("<h2>Imágenes</h2>")
        figures = []
        for path in summary["artifacts"]:
            name = path.rstrip("/").split("/")[-1]
            figures.append(
                f'<figure><img src="{_esc(path)}" alt="{_esc(name)}">'
                f"<figcaption>{_esc(name)}</figcaption></figure>"
            )
        parts.append('<div class="gallery">' + "".join(figures) + "</div>")

    parts.append(f"<footer>{_esc(_FOOTER_NOTE)}</footer>")
    return _page("Reporte de evaluación — AutoCarta", "\n".join(parts))


# --------------------------------------------------------------------------
# Comparación: Markdown y HTML (compartidos corrida / comparación)
# --------------------------------------------------------------------------


def _comparison_score_rows(comparison: dict) -> list:
    rows = []
    deltas = comparison.get("score_deltas") if isinstance(comparison.get("score_deltas"), dict) else {}
    if isinstance(deltas.get("total"), dict):
        entry = deltas["total"]
        rows.append(
            ("Puntaje total", entry.get("baseline"), entry.get("candidate"),
             entry.get("delta_abs"), entry.get("verdict"))
        )
    for dim, entry in deltas.items():
        if dim == "total" or not isinstance(entry, dict):
            continue
        rows.append(
            (f"{dimension_label(str(dim))} ({dim})", entry.get("baseline"),
             entry.get("candidate"), entry.get("delta_abs"), entry.get("verdict"))
        )
    if not rows and isinstance(comparison.get("dim_comparisons"), dict):
        for dim, entry in comparison["dim_comparisons"].items():
            if not isinstance(entry, dict):
                continue
            rows.append(
                (f"{dimension_label(str(dim))} ({dim})", entry.get("baseline_score"),
                 entry.get("candidate_score"), entry.get("delta_score"), entry.get("verdict"))
            )
    return rows


def _comparison_metric_rows(comparison: dict) -> list:
    rows = []
    dims = comparison.get("dim_comparisons")
    if not isinstance(dims, dict):
        return rows
    for dim, info in dims.items():
        if not isinstance(info, dict):
            continue
        for metric in info.get("metrics") or []:
            if not isinstance(metric, dict):
                continue
            rows.append((str(dim), metric))
    return rows


def _comparison_md_lines(comparison: dict) -> list:
    comparison = comparison if isinstance(comparison, dict) else {}
    lines: list[str] = []
    verdict = comparison.get("overall_verdict") or "unchanged"
    lines.append("## Veredicto general")
    lines.append("")
    lines.append(f"**{_verdict_label_with_raw(verdict)}**")
    lines.append("")
    lines.append("| | Antes | Después |")
    lines.append("|---|---|---|")
    lines.append(
        f"| Versión | {_md_escape(comparison.get('baseline_version') or '—')} "
        f"| {_md_escape(comparison.get('candidate_version') or '—')} |"
    )
    lines.append(
        f"| Corrida | {_md_escape(comparison.get('baseline_run_id') or '—')} "
        f"| {_md_escape(comparison.get('candidate_run_id') or '—')} |"
    )
    lines.append("")

    lines.append("## Puntaje: antes y después")
    lines.append("")
    lines.append("| Pilar | Antes | Después | Cambio | Veredicto |")
    lines.append("|---|---|---|---|---|")
    for label, before, after, delta, row_verdict in _comparison_score_rows(comparison):
        lines.append(
            f"| {_md_escape(label)} | {_md_escape(_fmt_score(before))} "
            f"| {_md_escape(_fmt_score(after))} | {_md_escape(_fmt_delta_abs(delta))} "
            f"| {_verdict_label_with_raw(row_verdict)} |"
        )
    lines.append("")

    improvements = comparison.get("improvements") or []
    regressions = comparison.get("regressions") or []
    lines.append("## Qué mejoró")
    lines.append("")
    if improvements:
        lines.extend(f"- {_md_escape(item)}" for item in improvements)
    else:
        lines.append("- Nada mejoró de forma clara en esta comparación.")
    lines.append("")
    lines.append("## Qué empeoró")
    lines.append("")
    if regressions:
        lines.extend(f"- {_md_escape(item)}" for item in regressions)
    else:
        lines.append("- Nada empeoró en esta comparación.")
    lines.append("")

    lines.append("## Métricas por pilar: antes y después")
    lines.append("")
    metric_rows = _comparison_metric_rows(comparison)
    if metric_rows:
        lines.append("| Pilar | Métrica | Antes | Después | Cambio | Veredicto |")
        lines.append("|---|---|---|---|---|---|")
        for dim, metric in metric_rows:
            delta_abs = metric.get("delta_abs")
            delta_pct = metric.get("delta_pct")
            if isinstance(delta_abs, (int, float)) and isinstance(delta_pct, (int, float)):
                change = f"{_fmt_delta_abs(delta_abs)} ({float(delta_pct):+.1f}%)"
            elif isinstance(delta_abs, (int, float)):
                change = _fmt_delta_abs(delta_abs)
            else:
                change = "—"
            lines.append(
                f"| {_md_escape(dimension_label(dim))} ({_md_escape(dim)}) "
                f"| {_md_escape(metric.get('key') or '—')} "
                f"| {_md_escape(_fmt_value(metric.get('baseline')))} "
                f"| {_md_escape(_fmt_value(metric.get('candidate')))} "
                f"| {_md_escape(change)} "
                f"| {_verdict_label_with_raw(metric.get('verdict'))} |"
            )
        lines.append("")
    else:
        lines.append("Sin métricas para comparar.")
        lines.append("")
    return lines


def render_comparison_markdown(comparison: dict) -> str:
    lines = ["# Comparación de versiones", ""]
    lines.extend(_comparison_md_lines(comparison if isinstance(comparison, dict) else {}))
    lines.append(f"_{_FOOTER_NOTE}_")
    lines.append("")
    return "\n".join(lines)


def _comparison_html_body(comparison: dict) -> str:
    comparison = comparison if isinstance(comparison, dict) else {}
    parts: list[str] = []
    verdict = comparison.get("overall_verdict") or "unchanged"
    parts.append("<h2>Veredicto general</h2>")
    parts.append(f"<p>{_badge_html(verdict)}</p>")
    version_rows = [
        [
            _esc("Versión"),
            _esc(comparison.get("baseline_version") or "—"),
            _esc(comparison.get("candidate_version") or "—"),
        ],
        [
            _esc("Corrida"),
            _esc(comparison.get("baseline_run_id") or "—"),
            _esc(comparison.get("candidate_run_id") or "—"),
        ],
    ]
    parts.append(_table_html(["", "Antes", "Después"], version_rows))

    parts.append("<h2>Puntaje: antes y después</h2>")
    score_rows = []
    for label, before, after, delta, row_verdict in _comparison_score_rows(comparison):
        score_rows.append(
            [
                _esc(label),
                _esc(_fmt_score(before)),
                _esc(_fmt_score(after)),
                _esc(_fmt_delta_abs(delta)),
                _badge_html(row_verdict),
            ]
        )
    if score_rows:
        parts.append(
            _table_html(["Pilar", "Antes", "Después", "Cambio", "Veredicto"], score_rows)
        )

    improvements = comparison.get("improvements") or []
    regressions = comparison.get("regressions") or []
    parts.append("<h2>Qué mejoró</h2>")
    if improvements:
        parts.append(
            '<ul class="good">' + "".join(f"<li>{_esc(item)}</li>" for item in improvements) + "</ul>"
        )
    else:
        parts.append('<p class="empty">Nada mejoró de forma clara en esta comparación.</p>')
    parts.append("<h2>Qué empeoró</h2>")
    if regressions:
        parts.append(
            '<ul class="bad">' + "".join(f"<li>{_esc(item)}</li>" for item in regressions) + "</ul>"
        )
    else:
        parts.append('<p class="empty">Nada empeoró en esta comparación.</p>')

    parts.append("<h2>Métricas por pilar: antes y después</h2>")
    metric_rows = _comparison_metric_rows(comparison)
    if metric_rows:
        rows = []
        for dim, metric in metric_rows:
            delta_abs = metric.get("delta_abs")
            delta_pct = metric.get("delta_pct")
            if isinstance(delta_abs, (int, float)) and isinstance(delta_pct, (int, float)):
                change = f"{_fmt_delta_abs(delta_abs)} ({float(delta_pct):+.1f}%)"
            elif isinstance(delta_abs, (int, float)):
                change = _fmt_delta_abs(delta_abs)
            else:
                change = "—"
            rows.append(
                [
                    _esc(f"{dimension_label(dim)} ({dim})"),
                    _esc(metric.get("key") or "—"),
                    _esc(_fmt_value(metric.get("baseline"))),
                    _esc(_fmt_value(metric.get("candidate"))),
                    _esc(change),
                    _badge_html(metric.get("verdict")),
                ]
            )
        parts.append(
            _table_html(
                ["Pilar", "Métrica", "Antes", "Después", "Cambio", "Veredicto"], rows
            )
        )
    else:
        parts.append('<p class="empty">Sin métricas para comparar.</p>')
    return "\n".join(parts)


def render_comparison_html(comparison: dict) -> str:
    comparison = comparison if isinstance(comparison, dict) else {}
    parts: list[str] = ["<h1>Comparación de versiones</h1>"]
    total_entry = {}
    deltas = comparison.get("score_deltas")
    if isinstance(deltas, dict) and isinstance(deltas.get("total"), dict):
        total_entry = deltas["total"]
    cards = []
    if total_entry:
        cards.append(
            _card_html(
                "Puntaje total — Después",
                total_entry.get("candidate"),
                comparison.get("overall_verdict"),
                "total",
            )
        )
    dims = comparison.get("dim_comparisons")
    if isinstance(dims, dict):
        for dim, info in dims.items():
            if isinstance(info, dict):
                cards.append(
                    _card_html(
                        f"{dimension_label(str(dim))} ({dim}) — Después",
                        info.get("candidate_score"),
                        info.get("verdict"),
                    )
                )
    if cards:
        parts.append('<section class="cards">' + "".join(cards) + "</section>")
    parts.append(_comparison_html_body(comparison))
    parts.append(f"<footer>{_esc(_FOOTER_NOTE)}</footer>")
    return _page("Comparación de versiones — AutoCarta", "\n".join(parts))


# --------------------------------------------------------------------------
# Escritura de archivos (atómica, vía schema.py)
# --------------------------------------------------------------------------


def write_run_reports(
    out_dir: Path, run_data: dict, comparison: dict | None = None
) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    safe_run = _sanitize_data(run_data if isinstance(run_data, dict) else {})
    json_path = atomic_write_json(out / "run.json", safe_run)
    md_path = atomic_write_text(
        out / "EVAL_REPORT.md", render_run_markdown(run_data, comparison)
    )
    html_path = atomic_write_text(
        out / "EVAL_REPORT.html", render_run_html(run_data, comparison)
    )
    return {"json": Path(json_path), "md": Path(md_path), "html": Path(html_path)}


def write_comparison_reports(out_dir: Path, comparison: dict) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    safe_comparison = _sanitize_data(comparison if isinstance(comparison, dict) else {})
    json_path = atomic_write_json(out / "comparison.json", safe_comparison)
    md_path = atomic_write_text(
        out / "COMPARE_REPORT.md",
        render_comparison_markdown(comparison),
    )
    html_path = atomic_write_text(
        out / "COMPARE_REPORT.html", render_comparison_html(comparison)
    )
    return {"json": Path(json_path), "md": Path(md_path), "html": Path(html_path)}
