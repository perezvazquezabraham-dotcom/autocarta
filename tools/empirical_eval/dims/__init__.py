"""Colectores del Sistema de Evaluación Empírica (visual, excel, perf)."""
from __future__ import annotations

from tools.empirical_eval.dims.excel import run_excel_eval
from tools.empirical_eval.dims.perf import run_perf_eval
from tools.empirical_eval.dims.visual import run_visual_eval

__all__ = ["run_excel_eval", "run_perf_eval", "run_visual_eval"]
