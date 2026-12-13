"""Comparador de corridas del Sistema de Evaluación Empírica (solo laboratorio).

Compara dos payloads ``run.json`` (versión anterior vs. nueva) y dice, en
español claro, qué mejoró, qué quedó igual y qué empeoró: puntajes por pilar,
métricas una por una y fallos críticos nuevos.

Solo usa la biblioteca estándar. Nunca escribe archivos por sí solo: el
escritor atómico vive en ``report.py`` junto con los renderizadores.
"""

from __future__ import annotations

import re
from typing import Any

# --------------------------------------------------------------------------
# Contrato con schema.py (con respaldo local si el módulo aún no está junto
# a este archivo o si se carga este archivo suelto fuera del paquete).
# --------------------------------------------------------------------------


def _load_sibling_schema():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).with_name("schema.py")
    if not path.exists():
        raise ImportError("No existe schema.py junto a compare.py")
    spec = importlib.util.spec_from_file_location(
        "_empirical_eval_schema_fallback", path
    )
    if spec is None or spec.loader is None:
        raise ImportError("No se pudo cargar schema.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


try:
    from tools.empirical_eval.schema import (  # type: ignore
        DIM_WEIGHTS,
        METRIC_DIRECTIONS,
        PERF_BUDGETS,
        PERF_NOISE_TOLERANCE_PCT,
        SCHEMA_VERSION,
        SCORE_REGRESSION_THRESHOLD,
    )
except Exception:  # pragma: no cover - depende de cómo se cargue el módulo
    try:
        from .schema import (  # type: ignore
            DIM_WEIGHTS,
            METRIC_DIRECTIONS,
            PERF_BUDGETS,
            PERF_NOISE_TOLERANCE_PCT,
            SCHEMA_VERSION,
            SCORE_REGRESSION_THRESHOLD,
        )
    except Exception:  # pragma: no cover - respaldo por archivo hermano
        try:
            _schema_mod = _load_sibling_schema()
            SCHEMA_VERSION = getattr(_schema_mod, "SCHEMA_VERSION", 1)
            DIM_WEIGHTS = getattr(
                _schema_mod,
                "DIM_WEIGHTS",
                {"visual": 0.40, "excel": 0.35, "perf": 0.25},
            )
            PERF_BUDGETS = getattr(_schema_mod, "PERF_BUDGETS", {})
            SCORE_REGRESSION_THRESHOLD = getattr(
                _schema_mod, "SCORE_REGRESSION_THRESHOLD", 2.0
            )
            PERF_NOISE_TOLERANCE_PCT = getattr(
                _schema_mod, "PERF_NOISE_TOLERANCE_PCT", 5.0
            )
            METRIC_DIRECTIONS = getattr(_schema_mod, "METRIC_DIRECTIONS", {})
        except Exception:  # pragma: no cover - valores del contrato
            SCHEMA_VERSION = 1
            DIM_WEIGHTS = {"visual": 0.40, "excel": 0.35, "perf": 0.25}
            PERF_BUDGETS = {}
            SCORE_REGRESSION_THRESHOLD = 2.0
            PERF_NOISE_TOLERANCE_PCT = 5.0
            METRIC_DIRECTIONS = {}

# --------------------------------------------------------------------------
# Ayudantes de lectura (tolerantes a varias formas de run.json)
# --------------------------------------------------------------------------

_MISSING = object()

_DIM_LABELS = {
    "visual": "Visual",
    "excel": "Excel / Revisor",
    "perf": "Velocidad y RAM",
    "gates": "Controles automáticos",
}

# Métricas que deben dar exactamente el valor de referencia (en general 0).
_EXACT_FALLBACK = {
    "diff_px_outside",
    "corrupted_px",
    "price_errors",
    "outside_px",
    "diff_px",
}

_SKIP_FLAT_KEYS = {
    "score",
    "total_score",
    "overall_score",
    "overall",
    "value",
    "points",
    "status",
    "verdict",
    "critical_failures",
    "critical_failure",
    "critical_errors",
    "fatal_failures",
    "failures",
    "cases",
    "case_results",
    "artifacts",
    "images",
    "screenshots",
    "notes",
    "message",
    "items",
    "checks",
    # Metadatos que el CLI pone en cada pilar: no son métricas de calidad
    # (si una dimensión mide su duración, la trae dentro de "metrics").
    "duration_s",
    "ok",
    "name",
    "summary",
}

_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|]*")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|]+")
_POSIX_ROOT_RE = re.compile(r"/(?:home|Users|var|tmp|private|mnt|media)/[^\s\"'<>|]*")


def sanitize_text(value: Any) -> str:
    """Texto seguro para reportes: ninguna ruta absoluta de máquina."""
    text = "" if value is None else str(value)

    def _basename(match: re.Match) -> str:
        parts = [part for part in re.split(r"[\\/]+", match.group(0)) if part]
        return parts[-1] if parts else match.group(0)

    text = _WIN_PATH_RE.sub(_basename, text)
    text = _UNC_PATH_RE.sub(_basename, text)
    text = _POSIX_ROOT_RE.sub(_basename, text)
    stripped = text.strip()
    if stripped.startswith("/") and stripped.count("/") >= 1 and " " not in stripped:
        # Ruta POSIX absoluta suelta (p. ej. un artefacto): queda el nombre.
        parts = [p for p in stripped.split("/") if p]
        if parts and (len(parts) > 1 or stripped.startswith("/")):
            # Solo si parece ruta (tiene extensión o más de un segmento).
            if len(parts) > 1 or "." in parts[-1]:
                return parts[-1]
    return text


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _to_float(value: Any, default: float = 0.0) -> float:
    if _is_number(value):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", "."))
        except ValueError:
            return default
    return default


def format_number(value: Any) -> str:
    """Número legible: 90.0 -> '90', 0.98 -> '0.98', texto -> saneado."""
    if value is None or value is _MISSING:
        return "—"
    if isinstance(value, bool):
        return "Sí" if value else "No"
    if _is_number(value):
        return f"{float(value):.10g}"
    return sanitize_text(value)


def dimension_label(dim: str) -> str:
    return _DIM_LABELS.get(dim, str(dim))


def _first_present(obj: dict, keys) -> Any:
    for key in keys:
        if isinstance(obj, dict) and key in obj and obj[key] is not None:
            return obj[key]
    return None


def _meta_dicts(run: dict):
    metas = []
    for key in ("metadata", "meta", "run_info", "info", "run"):
        val = run.get(key)
        if isinstance(val, dict):
            metas.append(val)
    return metas


def run_id_of(run: Any) -> str:
    if not isinstance(run, dict):
        return ""
    for source in [run, *_meta_dicts(run)]:
        val = _first_present(source, ("run_id", "runId", "id"))
        if val:
            return sanitize_text(val)
    return ""


def run_version_of(run: Any) -> str:
    if not isinstance(run, dict):
        return ""
    for source in [run, *_meta_dicts(run)]:
        val = _first_present(
            source, ("version", "app_version", "autocarta_version", "version_label")
        )
        if val:
            return sanitize_text(val)
    return ""


def _metrics_from_value(value: Any) -> dict:
    """Acepta metrics como dict {clave: valor} o lista de objetos."""
    out: dict[str, Any] = {}
    if isinstance(value, dict):
        for key, val in value.items():
            if isinstance(val, dict):
                inner = _first_present(
                    val, ("value", "current", "amount", "result", "score")
                )
                out[str(key)] = inner if inner is not None else val
            else:
                out[str(key)] = val
    elif isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, dict):
                key = _first_present(item, ("key", "name", "metric", "id", "field"))
                if key is None:
                    continue
                val = _first_present(
                    item, ("value", "current", "amount", "result", "score")
                )
                out[str(key)] = val
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                out[str(item[0])] = item[1]
    return out


def _failure_label(item: Any) -> str:
    if isinstance(item, str):
        return sanitize_text(item)
    if isinstance(item, dict):
        val = _first_present(
            item, ("id", "name", "code", "key", "title", "message", "error")
        )
        if val is not None:
            return sanitize_text(val)
        return sanitize_text(", ".join(str(v) for v in item.values()))
    return sanitize_text(item)


def extract_critical_failures(obj: Any, include_generic_failures: bool = True) -> list:
    """Fallos graves de un objeto (dimensión o corrida completa)."""
    found: list[str] = []
    if not isinstance(obj, dict):
        return found
    sources = []
    for key in ("critical_failures", "critical_failure", "critical_errors", "fatal_failures"):
        if key in obj:
            sources.append(obj[key])
    if include_generic_failures and "failures" in obj:
        sources.append(obj["failures"])
    for source in sources:
        items = source if isinstance(source, (list, tuple)) else [source]
        for item in items:
            if isinstance(item, dict) and source is obj.get("failures"):
                severity = str(
                    _first_present(item, ("severity", "level", "type")) or ""
                ).lower()
                if severity in {"minor", "info", "warning", "warn", "low"}:
                    continue
            label = _failure_label(item)
            if label and label not in found:
                found.append(label)
    return found


def extract_dimensions(run: Any) -> dict:
    """Normaliza las dimensiones de una corrida.

    Acepta varias formas habituales de ``run.json``: ``dimensions``,
    ``dims``, claves de primer nivel por pilar, mapas de puntajes y
    ``metrics`` por pilar. Devuelve, por pilar:
    ``{"score": float, "metrics": {...}, "critical_failures": [...]}``.
    """
    if not isinstance(run, dict):
        return {}

    per_dim: dict[str, list] = {}

    def _add(name: Any, obj: Any) -> None:
        dim_name = str(name)
        if dim_name.lower() in {"total", "overall", "total_score", "overall_score"}:
            return
        per_dim.setdefault(dim_name, []).append(obj)

    for container_key in ("dimensions", "dims", "dimensions_scores", "scores_by_dimension"):
        container = run.get(container_key)
        if isinstance(container, dict):
            for dim_name, dim_obj in container.items():
                _add(dim_name, dim_obj)

    known_dims = list(DIM_WEIGHTS) + ["gates"] if isinstance(DIM_WEIGHTS, dict) else ["gates"]
    for dim_name in known_dims:
        if dim_name in run:
            _add(dim_name, run[dim_name])

    scores = run.get("scores")
    if isinstance(scores, dict):
        for dim_name, val in scores.items():
            if _is_number(val):
                _add(dim_name, val)

    top_metrics = run.get("metrics")
    if isinstance(top_metrics, dict):
        for dim_name, val in top_metrics.items():
            if dim_name in per_dim or dim_name in known_dims:
                _add(dim_name, {"metrics": val})

    result: dict[str, dict] = {}
    for dim_name, objs in per_dim.items():
        score = None
        metrics: dict[str, Any] = {}
        critical: list[str] = []
        for obj in objs:
            if _is_number(obj):
                if score is None:
                    score = float(obj)
                continue
            if isinstance(obj, (list, tuple)):
                for key, val in _metrics_from_value(obj).items():
                    metrics.setdefault(key, val)
                continue
            if not isinstance(obj, dict):
                continue
            if score is None:
                raw_score = _first_present(
                    obj, ("score", "total_score", "overall_score", "points", "value")
                )
                if _is_number(raw_score) or (
                    isinstance(raw_score, str)
                    and raw_score.strip()
                    and _to_float(raw_score, None) is not None
                ):
                    score = _to_float(raw_score)
            for metrics_key in ("metrics", "measurements", "values", "metric_values"):
                if metrics_key in obj:
                    for key, val in _metrics_from_value(obj[metrics_key]).items():
                        metrics.setdefault(key, val)
            for key, val in obj.items():
                if key in _SKIP_FLAT_KEYS:
                    continue
                if _is_number(val) or isinstance(val, bool):
                    metrics.setdefault(str(key), val)
            for label in extract_critical_failures(obj):
                if label not in critical:
                    critical.append(label)
        result[dim_name] = {
            "score": 0.0 if score is None else float(score),
            "metrics": metrics,
            "critical_failures": critical,
        }
    return result


def extract_total_score(run: Any, dim_scores: dict | None = None) -> float:
    """Puntaje total explícito o promedio ponderado por pilar."""
    if not isinstance(run, dict):
        return 0.0
    for container_key in ("scores", "summary", "totals"):
        container = run.get(container_key)
        if isinstance(container, dict):
            val = _first_present(
                container, ("total", "total_score", "overall", "overall_score", "score", "value")
            )
            if _is_number(val):
                return float(val)
    val = _first_present(run, ("total_score", "overall_score", "score", "total"))
    if _is_number(val):
        return float(val)
    dims_container = run.get("dimensions") if isinstance(run.get("dimensions"), dict) else {}
    if isinstance(dims_container, dict):
        total_like = _first_present(
            dims_container, ("total", "total_score", "overall", "overall_score")
        )
        if _is_number(total_like):
            return float(total_like)
    scores = dim_scores if dim_scores is not None else {
        name: info["score"] for name, info in extract_dimensions(run).items()
    }
    if isinstance(DIM_WEIGHTS, dict) and DIM_WEIGHTS:
        known = {k: v for k, v in scores.items() if k in DIM_WEIGHTS}
        if known:
            weight_sum = sum(float(DIM_WEIGHTS[k]) for k in known)
            if weight_sum > 0:
                return sum(float(DIM_WEIGHTS[k]) * v for k, v in known.items()) / weight_sum
    if scores:
        return sum(scores.values()) / len(scores)
    return 0.0


# --------------------------------------------------------------------------
# Reglas de veredicto
# --------------------------------------------------------------------------


def _score_verdict(delta: float) -> str:
    threshold = float(SCORE_REGRESSION_THRESHOLD)
    if delta < -threshold:
        return "regressed"
    if delta > threshold:
        return "improved"
    return "unchanged"


def metric_direction(dim: str, key: str) -> str:
    if isinstance(METRIC_DIRECTIONS, dict):
        if key in METRIC_DIRECTIONS:
            direction = str(METRIC_DIRECTIONS[key]).lower()
            if direction in {"higher_is_better", "lower_is_better", "exact"}:
                return direction
        for known_key, direction in METRIC_DIRECTIONS.items():
            if str(known_key).lower() == key.lower():
                direction = str(direction).lower()
                if direction in {"higher_is_better", "lower_is_better", "exact"}:
                    return direction
    if key in _EXACT_FALLBACK:
        return "exact"
    if dim == "perf" or (isinstance(PERF_BUDGETS, dict) and key in PERF_BUDGETS):
        return "lower_is_better"
    lowered = key.lower()
    # Reserva para métricas que aún no están en METRIC_DIRECTIONS: se infiere
    # por el nombre (conteos de aciertos suben, tiempos y errores bajan).
    if (
        lowered.endswith(("_tp", "_ok"))
        or lowered == "spell_flagged"
        or any(
            token in lowered
            for token in (
                "similarity",
                "accuracy",
                "coverage",
                "correlation",
                "match_rate",
                "pass_rate",
                "reliab",
                "matches",
            )
        )
    ):
        return "higher_is_better"
    if lowered.endswith("score") or lowered == "score":
        return "higher_is_better"
    if lowered.endswith(("_fp", "_fn", "_ms")) or "diff" in lowered:
        return "lower_is_better"
    return "exact"


def _budget_for(key: str):
    if isinstance(PERF_BUDGETS, dict) and key in PERF_BUDGETS:
        val = PERF_BUDGETS[key]
        if _is_number(val):
            return float(val)
    return None


def _metric_verdict(dim: str, key: str, baseline: Any, candidate: Any, direction: str) -> str:
    if baseline is _MISSING or candidate is _MISSING:
        return "unchanged"
    if baseline == candidate:
        return "unchanged"
    if not (_is_number(baseline) and _is_number(candidate)):
        return "unchanged"

    base = float(baseline)
    cand = float(candidate)

    # Métrica sin dirección conocida en el contrato: no se juzga por cambios
    # chicos (conteos y tiempos secundarios varían solos entre corridas);
    # solo cuenta un cambio grande, o pasar de 0 a positivo y viceversa.
    known = (
        (isinstance(METRIC_DIRECTIONS, dict) and key in METRIC_DIRECTIONS)
        or (isinstance(PERF_BUDGETS, dict) and key in PERF_BUDGETS)
    )
    if not known:
        if direction == "exact":
            if base == 0 and cand > 0:
                return "regressed"
            if cand == 0 and base > 0:
                return "improved"
            return "unchanged"
        if base == 0:
            if cand == 0:
                return "unchanged"
            return "improved" if direction == "higher_is_better" else "regressed"
        change_pct = (cand - base) / abs(base) * 100.0
        if direction == "higher_is_better":
            if change_pct > 15.0:
                return "improved"
            if change_pct < -15.0:
                return "regressed"
            return "unchanged"
        if change_pct < -15.0:
            return "improved"
        if change_pct > 15.0:
            return "regressed"
        return "unchanged"

    # Ruido de ±5 % para todo lo que sea tiempo/RAM, viva en el pilar que viva.
    is_perf = (
        dim == "perf"
        or key == "duration_s"
        or key.endswith(("_ms", "_s_median"))
        or (isinstance(PERF_BUDGETS, dict) and key in PERF_BUDGETS)
    )

    if is_perf:
        higher = direction == "higher_is_better"
        if base == 0:
            worse = cand < base if higher else cand > base
            if not worse:
                return "improved"
            budget = _budget_for(key)
            if budget is not None:
                over = cand < budget if higher else cand > budget
                return "regressed" if over else "unchanged"
            return "regressed"
        worsen_pct = (base - cand) / abs(base) * 100.0 if higher else (cand - base) / abs(base) * 100.0
        if worsen_pct > 15.0:
            return "regressed"
        if worsen_pct > float(PERF_NOISE_TOLERANCE_PCT):
            budget = _budget_for(key)
            if budget is not None:
                over = cand < budget if higher else cand > budget
                if over:
                    return "regressed"
            return "unchanged"
        if worsen_pct < -float(PERF_NOISE_TOLERANCE_PCT):
            return "improved"
        return "unchanged"

    if direction == "higher_is_better":
        return "improved" if cand > base else "regressed"
    if direction == "lower_is_better":
        return "improved" if cand < base else "regressed"
    # exact: lo ideal es el valor de referencia (casi siempre 0); subir es malo.
    return "improved" if cand < base else "regressed"


def _ordered_dim_names(baseline_dims: dict, candidate_dims: dict) -> list:
    names: list[str] = []
    if isinstance(DIM_WEIGHTS, dict):
        for name in DIM_WEIGHTS:
            if name in baseline_dims or name in candidate_dims:
                names.append(name)
    for name in list(baseline_dims) + list(candidate_dims):
        if name not in names:
            names.append(name)
    return names


def _delta_pct(baseline: Any, candidate: Any):
    if not (_is_number(baseline) and _is_number(candidate)):
        return None
    base = float(baseline)
    cand = float(candidate)
    if base == 0:
        return 0.0 if cand == 0 else None
    return (cand - base) / abs(base) * 100.0


def _metric_message(dim: str, key: str, baseline: Any, candidate: Any, verdict: str, delta_pct) -> str:
    label = dimension_label(dim)
    base_txt = format_number(baseline)
    cand_txt = format_number(candidate)
    if verdict == "regressed":
        if dim == "perf" and delta_pct is not None:
            return (
                f"{label} ({dim}) · {key}: empeoró {abs(delta_pct):.1f}% "
                f"(de {base_txt} a {cand_txt})."
            )
        if baseline == 0 and _is_number(candidate) and float(candidate) > 0:
            return (
                f"{label} ({dim}) · {key}: pasó de 0 a {cand_txt} "
                f"y debe dar exactamente 0."
            )
        return f"{label} ({dim}) · {key}: empeoró (de {base_txt} a {cand_txt})."
    if dim == "perf" and delta_pct is not None:
        return (
            f"{label} ({dim}) · {key}: mejoró {abs(delta_pct):.1f}% "
            f"(de {base_txt} a {cand_txt})."
        )
    return f"{label} ({dim}) · {key}: mejoró (de {base_txt} a {cand_txt})."


# --------------------------------------------------------------------------
# Comparación principal
# --------------------------------------------------------------------------


def compare_runs(baseline: dict, candidate: dict) -> dict:
    """Compara la corrida anterior (``baseline``) con la nueva (``candidate``)."""
    base_run = baseline if isinstance(baseline, dict) else {}
    cand_run = candidate if isinstance(candidate, dict) else {}

    base_dims = extract_dimensions(base_run)
    cand_dims = extract_dimensions(cand_run)
    dim_names = _ordered_dim_names(base_dims, cand_dims)

    base_total = extract_total_score(
        base_run, {name: info["score"] for name, info in base_dims.items()}
    )
    cand_total = extract_total_score(
        cand_run, {name: info["score"] for name, info in cand_dims.items()}
    )
    total_delta = cand_total - base_total

    score_deltas: dict[str, dict] = {
        "total": {
            "baseline": float(base_total),
            "candidate": float(cand_total),
            "delta_abs": float(total_delta),
            "verdict": _score_verdict(total_delta),
        }
    }
    for dim in dim_names:
        base_score = float(base_dims.get(dim, {}).get("score", 0.0))
        cand_score = float(cand_dims.get(dim, {}).get("score", 0.0))
        delta = cand_score - base_score
        score_deltas[dim] = {
            "baseline": base_score,
            "candidate": cand_score,
            "delta_abs": float(delta),
            "verdict": _score_verdict(delta),
        }

    regressions: list[str] = []
    improvements: list[str] = []
    dim_comparisons: dict[str, dict] = {}
    any_dim_improved = False
    any_dim_score_drop = False
    any_dim_score_rise = False

    for dim in dim_names:
        label = dimension_label(dim)
        base_info = base_dims.get(dim, {"score": 0.0, "metrics": {}, "critical_failures": []})
        cand_info = cand_dims.get(dim, {"score": 0.0, "metrics": {}, "critical_failures": []})
        base_score = float(base_info["score"])
        cand_score = float(cand_info["score"])
        delta_score = cand_score - base_score

        metric_rows: list[dict] = []
        metric_keys = list(base_info["metrics"]) + [
            k for k in cand_info["metrics"] if k not in base_info["metrics"]
        ]
        for key in metric_keys:
            base_val = base_info["metrics"].get(key, _MISSING)
            cand_val = cand_info["metrics"].get(key, _MISSING)
            direction = metric_direction(dim, key)
            verdict = _metric_verdict(
                dim,
                key,
                base_val,
                cand_val,
                direction,
            )
            if _is_number(base_val) and _is_number(cand_val):
                delta_abs = float(cand_val) - float(base_val)
                delta_pct = _delta_pct(base_val, cand_val)
            else:
                delta_abs = None
                delta_pct = None
            metric_rows.append(
                {
                    "key": str(key),
                    "baseline": None if base_val is _MISSING else base_val,
                    "candidate": None if cand_val is _MISSING else cand_val,
                    "delta_abs": delta_abs,
                    "delta_pct": delta_pct,
                    "direction": direction,
                    "verdict": verdict,
                }
            )
            if verdict == "regressed":
                regressions.append(
                    _metric_message(dim, key, base_val, cand_val, verdict, delta_pct)
                )
            elif verdict == "improved":
                improvements.append(
                    _metric_message(dim, key, base_val, cand_val, verdict, delta_pct)
                )

        new_critical = [
            item
            for item in cand_info["critical_failures"]
            if item not in base_info["critical_failures"]
        ]
        for failure in new_critical:
            regressions.append(
                f"{label} ({dim}): apareció un fallo crítico nuevo: {failure}."
            )

        threshold = float(SCORE_REGRESSION_THRESHOLD)
        if delta_score < -threshold:
            any_dim_score_drop = True
            regressions.append(
                f"{label} ({dim}): el puntaje bajó {abs(delta_score):.1f} puntos "
                f"(de {format_number(base_score)} a {format_number(cand_score)})."
            )
        if delta_score > threshold:
            any_dim_score_rise = True
            improvements.append(
                f"{label} ({dim}): el puntaje subió {delta_score:.1f} puntos "
                f"(de {format_number(base_score)} a {format_number(cand_score)})."
            )

        if (
            new_critical
            or any(row["verdict"] == "regressed" for row in metric_rows)
            or delta_score < -threshold
        ):
            dim_verdict = "regressed"
        elif delta_score > threshold or any(
            row["verdict"] == "improved" for row in metric_rows
        ):
            dim_verdict = "improved"
        else:
            dim_verdict = "unchanged"
        if dim_verdict == "improved":
            any_dim_improved = True

        dim_comparisons[dim] = {
            "baseline_score": base_score,
            "candidate_score": cand_score,
            "delta_score": float(delta_score),
            "verdict": dim_verdict,
            "new_critical_failures": new_critical,
            "metrics": metric_rows,
        }

    # Fallos críticos anotados solo a nivel corrida completa.
    base_top_critical = extract_critical_failures(base_run, include_generic_failures=False)
    cand_top_critical = extract_critical_failures(cand_run, include_generic_failures=False)
    for failure in cand_top_critical:
        if failure not in base_top_critical:
            regressions.append(f"Puntaje general: apareció un fallo crítico nuevo: {failure}.")

    threshold = float(SCORE_REGRESSION_THRESHOLD)
    if total_delta < -threshold and not any_dim_score_drop:
        regressions.append(
            f"Puntaje total: bajó {abs(total_delta):.1f} puntos "
            f"(de {format_number(base_total)} a {format_number(cand_total)})."
        )
    if total_delta > threshold and not any_dim_score_rise:
        improvements.append(
            f"Puntaje total: subió {total_delta:.1f} puntos "
            f"(de {format_number(base_total)} a {format_number(cand_total)})."
        )

    has_regression = bool(regressions) or any(
        info["verdict"] == "regressed" for info in dim_comparisons.values()
    )
    if has_regression:
        overall_verdict = "regressed"
    elif total_delta > threshold or any_dim_improved:
        overall_verdict = "improved"
    else:
        overall_verdict = "unchanged"

    return {
        "schema": SCHEMA_VERSION,
        "baseline_run_id": run_id_of(base_run),
        "candidate_run_id": run_id_of(cand_run),
        "baseline_version": run_version_of(base_run),
        "candidate_version": run_version_of(cand_run),
        "overall_verdict": overall_verdict,
        "has_regression": has_regression,
        "score_deltas": score_deltas,
        "dim_comparisons": dim_comparisons,
        "regressions": regressions,
        "improvements": improvements,
    }
