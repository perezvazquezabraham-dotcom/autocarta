"""Esquema compartido del Sistema de Evaluacion Empirica (dev-only).

Contrato unico que importan ``dims/*``, ``compare.py`` y ``report.py``:
constantes, pesos, presupuestos de rendimiento, direcciones de metricas y
utilidades de escritura atomica / rutas relativas. Solo stdlib.
"""
from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path

SCHEMA_VERSION = 1

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT_ROOT = REPO_ROOT / "out" / "empirical_eval"

DIM_WEIGHTS: dict[str, float] = {"visual": 0.40, "excel": 0.35, "perf": 0.25}

PERF_BUDGETS: dict[str, float] = {
    "startup_import_ms_median": 250.0,
    "preview_cold_ms_median": 1500.0,
    "preview_warm_ms_median": 120.0,
    "export_1page_s_median": 15.0,
    "peak_ws_mib_max": 1024.0,
}

SCORE_REGRESSION_THRESHOLD = 2.0
PERF_NOISE_TOLERANCE_PCT = 5.0

METRIC_DIRECTIONS: dict[str, str] = {
    "diff_px_outside": "exact",
    "corrupted_px": "exact",
    "changed_px_outside": "exact",
    "overflow_blocking": "lower_is_better",
    "bg_correlation": "higher_is_better",
    "mean_abs_diff": "lower_is_better",
    "ssim": "higher_is_better",
    "psnr": "higher_is_better",
    "precision": "higher_is_better",
    "recall": "higher_is_better",
    "f1": "higher_is_better",
    "price_errors": "exact",
    "missing_prices": "exact",
    "extra_prices": "exact",
    "errors": "exact",
    "failures": "exact",
    "critical_failures": "exact",
    "skipped_count": "exact",
    "score": "higher_is_better",
    "duration_s": "lower_is_better",
    "startup_import_ms_median": "lower_is_better",
    "preview_cold_ms_median": "lower_is_better",
    "preview_warm_ms_median": "lower_is_better",
    "export_1page_s_median": "lower_is_better",
    "peak_ws_mib_max": "lower_is_better",
}

_REQUIRED_KEYS = ("schema", "run_id", "version", "dims", "scores")


def atomic_write_text(path: Path, text: str) -> Path:
    """Escribe ``text`` (UTF-8) en ``path`` de forma atomica (temp + os.replace)."""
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
    """Serializa ``data`` como JSON (indent=2, ensure_ascii=False) y escribe atomico."""
    text = json.dumps(data, indent=2, ensure_ascii=False, default=str)
    return atomic_write_text(Path(path), text + "\n")


def rel_path(path: Path | str, base: Path | None = None) -> str:
    """Ruta relativa con ``/``; nunca expone unidad ni usuario de la maquina.

    Si la ruta no puede relativizarse contra ``base`` (o el cwd), devuelve
    solo el nombre del archivo.
    """
    p = Path(path)
    if not p.is_absolute():
        text = p.as_posix()
        while text.startswith("./"):
            text = text[2:]
        return text or "."
    bases = [Path(base).resolve()] if base is not None else [REPO_ROOT, Path.cwd()]
    for root in bases:
        try:
            return os.path.relpath(str(p), str(root)).replace("\\", "/")
        except ValueError:
            continue
    return p.name


def _dim_score(entry) -> float | None:
    value = None
    metrics = None
    if isinstance(entry, Mapping):
        value = entry.get("score")
        metrics = entry.get("metrics")
    elif entry is not None:
        value = getattr(entry, "score", None)
        metrics = getattr(entry, "metrics", None)
    # Dimension con 0 casos evaluados: sin evidencia pesa 0, jamas su puntaje.
    if isinstance(metrics, Mapping):
        evaluated = metrics.get("evaluated_count", metrics.get("cases_evaluated"))
        if evaluated is not None and not isinstance(evaluated, bool):
            try:
                if float(evaluated) == 0:
                    return 0.0
            except (TypeError, ValueError):
                pass
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def compute_total_score(dims: dict[str, dict]) -> dict[str, float]:
    """Pondera las dimensiones presentes por ``DIM_WEIGHTS`` renormalizado.

    Devuelve ``{"visual": ..., "excel": ..., "perf": ..., "total": ...}`` solo
    con las dimensiones que traen score numerico, redondeado a 2 decimales.
    """
    scores: dict[str, float] = {}
    weighted_sum = 0.0
    weight_total = 0.0
    for name, weight in DIM_WEIGHTS.items():
        score = _dim_score((dims or {}).get(name))
        if score is None:
            continue
        rounded = round(score, 2)
        scores[name] = rounded
        weighted_sum += weight * rounded
        weight_total += weight
    scores["total"] = round(weighted_sum / weight_total, 2) if weight_total > 0 else 0.0
    return scores


def validate_run_payload(data: dict) -> list[str]:
    """Errores de estructura de un run (lista vacia = payload valido)."""
    if not isinstance(data, Mapping):
        return ["payload no es un objeto JSON"]
    errors: list[str] = []
    for key in _REQUIRED_KEYS:
        if key not in data:
            errors.append("falta clave requerida: %s" % key)
    if "dims" in data and not isinstance(data.get("dims"), Mapping):
        errors.append("dims debe ser un objeto")
    if "scores" in data and not isinstance(data.get("scores"), Mapping):
        errors.append("scores debe ser un objeto")
    dims = data.get("dims")
    if isinstance(dims, Mapping):
        # Nada de ocultar huecos tras un total: en una corrida completa
        # (tier full) toda dimension obligatoria debe venir con puntaje;
        # en tier fast el usuario elige el subconjunto a proposito.
        # Y ninguna dimension presente puede venir con 0 casos evaluados.
        if str(data.get("tier") or "").casefold() == "full":
            for name in DIM_WEIGHTS:
                if _dim_score(dims.get(name)) is None:
                    errors.append("falta dimension obligatoria con puntaje: %s" % name)
        for name, entry in dims.items():
            if not isinstance(entry, Mapping):
                continue
            metrics = entry.get("metrics")
            if not isinstance(metrics, Mapping):
                continue
            evaluated = metrics.get("evaluated_count", metrics.get("cases_evaluated"))
            if evaluated is not None and not isinstance(evaluated, bool):
                try:
                    sin_evaluar = float(evaluated) == 0
                except (TypeError, ValueError):
                    sin_evaluar = False
                if sin_evaluar:
                    errors.append(
                        "dimension %s sin casos evaluados (omitida): no puede aprobar" % name)
    return errors


__all__ = [
    "SCHEMA_VERSION",
    "REPO_ROOT",
    "DEFAULT_OUT_ROOT",
    "DIM_WEIGHTS",
    "PERF_BUDGETS",
    "SCORE_REGRESSION_THRESHOLD",
    "PERF_NOISE_TOLERANCE_PCT",
    "METRIC_DIRECTIONS",
    "atomic_write_text",
    "atomic_write_json",
    "rel_path",
    "compute_total_score",
    "validate_run_payload",
]
