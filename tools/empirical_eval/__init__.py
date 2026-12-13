"""Sistema de Evaluacion Empirica de AutoCarta (solo desarrollo, no distribuible).

Uso: ``python -m tools.empirical_eval run|compare|list`` desde la raiz del repo.
"""
from .schema import (
    DEFAULT_OUT_ROOT,
    DIM_WEIGHTS,
    METRIC_DIRECTIONS,
    PERF_BUDGETS,
    REPO_ROOT,
    SCHEMA_VERSION,
    SCORE_REGRESSION_THRESHOLD,
    PERF_NOISE_TOLERANCE_PCT,
    atomic_write_json,
    atomic_write_text,
    compute_total_score,
    rel_path,
    validate_run_payload,
)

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
