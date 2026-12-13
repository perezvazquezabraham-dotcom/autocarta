"""CLI del Sistema de Evaluacion Empirica (dev-only).

Subcomandos: ``run`` (visual/excel/perf + gates opcionales), ``compare``
(baseline vs candidato) y ``list`` (corridas guardadas). Las dimensiones se
invocan de forma tolerante a la firma (kwargs por nombre o ctx unico) para no
acoplar el nucleo a una implementacion concreta de ``dims/*``.
"""
from __future__ import annotations

import argparse
import dataclasses
import importlib
import inspect
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .cases import find_local_app_dir
from .schema import (
    DEFAULT_OUT_ROOT,
    DIM_WEIGHTS,
    REPO_ROOT,
    SCHEMA_VERSION,
    atomic_write_json,
    compute_total_score,
    rel_path,
    validate_run_payload,
)

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DIM_ORDER = ("visual", "excel", "perf")
_CTX_PARAMS = {"ctx", "context", "config", "args", "options", "opts"}


def _read_version() -> str:
    try:
        return (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip().splitlines()[0].strip()
    except (OSError, IndexError):
        return "0.0.0"


def _git_short() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short=8", "HEAD"],
            cwd=str(REPO_ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
            creationflags=NO_WINDOW, check=False,
        )
        text = (proc.stdout or "").strip()
        return text if proc.returncode == 0 and text else "nogit000"
    except (OSError, subprocess.SubprocessError):
        return "nogit000"


def _load_json(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _sanitize(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in text) or "run"


def _call_with_ctx(func, ctx: dict, positional_order: list[str] | None = None):
    """Llama ``func`` pasando solo los parametros que acepta, por nombre."""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return func(ctx)
    names = [name for name in params if name not in ("self", "cls")]
    if len(names) == 1 and names[0] in _CTX_PARAMS:
        return func(dict(ctx))
    positional_only = [
        name for name in names
        if params[name].kind is inspect.Parameter.POSITIONAL_ONLY
    ]
    if positional_only:
        order = positional_order or list(ctx)
        args = [ctx[name] for name in order if name in positional_only]
        return func(*args)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return func(**ctx)
    kwargs = {name: ctx[name] for name in names if name in ctx}
    return func(**kwargs)


def _normalize_dim(name: str, result, duration_s: float) -> dict:
    if dataclasses.is_dataclass(result) and not isinstance(result, type):
        data = dataclasses.asdict(result)
    elif isinstance(result, dict):
        data = dict(result)
    elif result is not None and hasattr(result, "__dict__"):
        data = dict(vars(result))
        for field in ("name", "ok", "score", "summary", "critical_failures",
                      "metrics", "cases", "duration_s"):
            if field not in data and hasattr(result, field):
                data[field] = getattr(result, field)
    elif result is None:
        data = {}
    else:
        data = {"summary": str(result)}
    data.setdefault("name", name)
    if "score" in data and data["score"] is not None:
        try:
            data["score"] = float(data["score"])
        except (TypeError, ValueError):
            data["score"] = None
    if "ok" not in data:
        data["ok"] = bool(data.get("score")) and not data.get("critical_failures")
    data.setdefault("summary", "")
    data.setdefault("critical_failures", [])
    data.setdefault("metrics", {})
    data.setdefault("cases", [])
    data.setdefault("duration_s", round(duration_s, 2))
    return data


def _failed_dim(name: str, exc: BaseException, duration_s: float) -> dict:
    return {
        "name": name,
        "ok": False,
        "score": 0.0,
        "summary": "error: %r" % (exc,),
        "critical_failures": ["dimension %s fallo al ejecutarse: %r" % (name, exc)],
        "metrics": {},
        "cases": [],
        "duration_s": round(duration_s, 2),
    }


def _dim_context(run_dir: Path, app_dir: Path | None, tier: str, repeats: int) -> dict:
    work_dir = run_dir / "work"
    workspace_dir = run_dir / "workspace"
    return {
        "run_dir": run_dir,
        "out_dir": run_dir,
        "output_dir": run_dir,
        "run_root": run_dir,
        "work_dir": work_dir,
        "workspace_dir": workspace_dir,
        "workspace": workspace_dir,
        "ws_dir": workspace_dir,
        "repo_root": REPO_ROOT,
        "root": REPO_ROOT,
        "app_dir": app_dir,
        "local_app_dir": app_dir,
        "explicit_app_dir": app_dir,
        "source_app_dir": app_dir,
        "app_root": app_dir,
        "tier": tier,
        "mode": tier,
        "fast": tier == "fast",
        "full": tier == "full",
        "repeats": repeats,
        "repeat": repeats,
        "n_repeats": repeats,
        "iterations": repeats,
        "scope": "codebase",
    }


def _run_one_dim(dim: str, ctx: dict) -> dict:
    started = time.perf_counter()
    try:
        if dim == "gates":
            from .gates import run_gates_eval

            result = run_gates_eval(
                scope=str(ctx.get("scope") or "codebase"),
                fast_pytest=bool(ctx.get("tier") == "fast"),
            )
        else:
            module = importlib.import_module(".dims." + dim, __package__)
            func = None
            for candidate in ("run_%s_eval" % dim, "run_eval", "evaluate", "main"):
                func = getattr(module, candidate, None)
                if func is not None:
                    break
            if func is None:
                raise AttributeError("dims.%s sin run_%s_eval" % (dim, dim))
            result = _call_with_ctx(func, ctx)
    except BaseException as exc:  # una dimension rota no tumba las demas
        return _failed_dim(dim, exc, time.perf_counter() - started)
    return _normalize_dim(dim, result, time.perf_counter() - started)


def _compare_runs(baseline_data: dict, run_data: dict) -> dict:
    module = importlib.import_module(".compare", __package__)
    return module.compare_runs(baseline_data, run_data)


def _write_run_reports(run_dir: Path, run_data: dict, comparison: dict | None) -> None:
    try:
        module = importlib.import_module(".report", __package__)
        func = getattr(module, "write_run_reports")
    except (ImportError, AttributeError):
        if comparison is not None:
            atomic_write_json(run_dir / "comparison.json", comparison)
        return
    ctx = {
        "run_dir": run_dir, "out_dir": run_dir, "output_dir": run_dir,
        "run_data": run_data, "data": run_data, "run": run_data,
        "payload": run_data, "comparison": comparison,
    }
    _call_with_ctx(func, ctx, positional_order=["run_dir", "run_data", "comparison"])


def _write_comparison_reports(out_dir: Path, baseline_data: dict,
                              candidate_data: dict, comparison: dict) -> None:
    try:
        module = importlib.import_module(".report", __package__)
        func = getattr(module, "write_comparison_reports")
    except (ImportError, AttributeError):
        atomic_write_json(out_dir / "comparison.json", comparison)
        return
    ctx = {
        "out_dir": out_dir, "out": out_dir, "output_dir": out_dir,
        "dir": out_dir, "run_dir": out_dir,
        "baseline": baseline_data, "baseline_data": baseline_data,
        "base": baseline_data, "base_data": baseline_data, "before": baseline_data,
        "candidate": candidate_data, "candidate_data": candidate_data,
        "current": candidate_data, "run": candidate_data,
        "run_data": candidate_data, "after": candidate_data,
        "comparison": comparison, "diff": comparison, "result": comparison,
    }
    _call_with_ctx(
        func, ctx,
        positional_order=["out_dir", "baseline_data", "candidate_data", "comparison"],
    )


def cmd_run(args: argparse.Namespace) -> int:
    selected = [d.strip().lower() for d in str(args.dims).split(",") if d.strip()]
    invalid = [d for d in selected if d not in _DIM_ORDER and d != "gates"]
    if invalid:
        print("dimensiones desconocidas: %s (validas: %s, gates)"
              % (", ".join(invalid), ", ".join(_DIM_ORDER)), file=sys.stderr)
        return 2
    if args.repeats < 1:
        print("--repeats debe ser >= 1", file=sys.stderr)
        return 2

    baseline_data = None
    if args.baseline:
        try:
            baseline_data = _load_json(Path(args.baseline))
        except (OSError, ValueError) as exc:
            print("baseline invalido: %r" % (exc,), file=sys.stderr)
            return 2

    version = _read_version()
    git8 = _git_short()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_id = "%s_v%s_%s" % (stamp, version, git8)
    app_dir = find_local_app_dir(Path(args.app_dir) if args.app_dir else None)

    if args.out_dir:
        run_dir = Path(args.out_dir)
    else:
        run_dir = DEFAULT_OUT_ROOT / "runs" / _sanitize(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "work").mkdir(parents=True, exist_ok=True)
    (run_dir / "workspace").mkdir(parents=True, exist_ok=True)

    ctx = _dim_context(run_dir, app_dir, args.tier, args.repeats)
    dims: dict[str, dict] = {}
    for dim in selected:
        dims[dim] = _run_one_dim(dim, ctx)
    if args.with_gates and "gates" not in dims:
        dims["gates"] = _run_one_dim("gates", ctx)

    scores = compute_total_score(dims)
    ok = all(bool(dim.get("ok")) for dim in dims.values())
    run_data = {
        "schema": SCHEMA_VERSION,
        "run_id": run_id,
        "version": version,
        "tier": args.tier,
        "repeats": args.repeats,
        "git": git8,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "ok": ok,
        "app_dir": rel_path(app_dir) if app_dir else None,
        "out_dir": rel_path(run_dir),
        "dims": dims,
        "scores": scores,
    }
    errors = validate_run_payload(run_data)
    for error in errors:
        print("aviso payload: %s" % error, file=sys.stderr)

    comparison: dict | None = None
    if baseline_data is not None:
        try:
            comparison = _compare_runs(baseline_data, run_data)
        except Exception as exc:  # compare aun no disponible o roto
            comparison = {
                "has_regression": False,
                "error": "compare_runs no disponible: %r" % (exc,),
            }
            print("aviso compare: %s" % comparison["error"], file=sys.stderr)

    atomic_write_json(run_dir / "run.json", run_data)
    try:
        _write_run_reports(run_dir, run_data, comparison)
    except Exception as exc:
        print("aviso report: %r" % (exc,), file=sys.stderr)

    has_regression = bool(comparison and comparison.get("has_regression"))
    if args.json:
        print(json.dumps({
            "run_id": run_id, "version": version, "tier": args.tier,
            "ok": ok, "scores": scores, "out_dir": rel_path(run_dir),
            "has_regression": has_regression,
        }, ensure_ascii=False))
    else:
        print("run %s (v%s, tier=%s) -> %s" % (run_id, version, args.tier, rel_path(run_dir)))
        for dim, result in dims.items():
            print("  %-8s %s score=%s (%s)" % (
                dim, "OK" if result.get("ok") else "FALLA",
                result.get("score"), result.get("summary", "")))
        print("  total=%s ok=%s regresion=%s"
              % (scores.get("total"), ok, has_regression))
    return 1 if (not ok or has_regression) else 0


def cmd_compare(args: argparse.Namespace) -> int:
    try:
        baseline_data = _load_json(Path(args.baseline))
        candidate_data = _load_json(Path(args.candidate))
    except (OSError, ValueError) as exc:
        print("JSON invalido: %r" % (exc,), file=sys.stderr)
        return 2
    try:
        comparison = _compare_runs(baseline_data, candidate_data)
    except Exception as exc:
        print("compare_runs no disponible: %r" % (exc,), file=sys.stderr)
        return 2

    if args.out:
        out_dir = Path(args.out)
    else:
        label = "%s_vs_%s" % (
            _sanitize(str(candidate_data.get("run_id") or "candidate")),
            _sanitize(str(baseline_data.get("run_id") or "baseline")),
        )
        out_dir = DEFAULT_OUT_ROOT / "comparisons" / label
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        _write_comparison_reports(out_dir, baseline_data, candidate_data, comparison)
    except Exception as exc:
        print("aviso report: %r" % (exc,), file=sys.stderr)
        atomic_write_json(out_dir / "comparison.json", comparison)

    has_regression = bool(comparison.get("has_regression"))
    if args.json:
        print(json.dumps({
            "has_regression": has_regression,
            "out_dir": rel_path(out_dir),
            "regressions": len(comparison.get("regressions") or []),
        }, ensure_ascii=False))
    else:
        print("compare -> %s (regresion=%s, %d regresiones)"
              % (rel_path(out_dir), has_regression,
                 len(comparison.get("regressions") or [])))
    return 1 if has_regression else 0


def cmd_list(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else DEFAULT_OUT_ROOT / "runs"
    if not root.is_dir():
        print("sin corridas en %s" % rel_path(root))
        return 0
    run_files = sorted(
        root.glob("*/run.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    print("%-28s %-8s %-6s %6s %6s %6s %6s %s"
          % ("run_id", "version", "tier", "total", "visual", "excel", "perf", "ok"))
    shown = 0
    for path in run_files:
        if shown >= args.limit:
            break
        try:
            data = _load_json(path)
        except (OSError, ValueError):
            continue
        scores = data.get("scores") or {}

        def _fmt(key):
            value = scores.get(key)
            return "-" if value is None else ("%.2f" % float(value))

        print("%-28s %-8s %-6s %6s %6s %6s %6s %s" % (
            str(data.get("run_id") or path.parent.name),
            str(data.get("version") or "-"),
            str(data.get("tier") or "-"),
            _fmt("total"), _fmt("visual"), _fmt("excel"), _fmt("perf"),
            str(data.get("ok")),
        ))
        shown += 1
    if shown == 0:
        print("(sin corridas legibles)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="empirical_eval",
        description="Sistema de Evaluacion Empirica de AutoCarta (dev-only)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="ejecuta dimensiones y guarda la corrida")
    run_p.add_argument("--dims", default="visual,excel,perf",
                       help="dimensiones separadas por coma (default: visual,excel,perf)")
    run_p.add_argument("--tier", choices=["fast", "full"], default="fast")
    run_p.add_argument("--repeats", type=int, default=3)
    run_p.add_argument("--with-gates", action="store_true")
    run_p.add_argument("--baseline", default=None,
                       help="ruta a un run.json baseline para comparar")
    run_p.add_argument("--app-dir", default=None,
                       help="ruta a la copia de 01_AUTOCARTA_APP (solo lectura)")
    run_p.add_argument("--out-dir", default=None,
                       help="directorio de salida de esta corrida")
    run_p.add_argument("--json", action="store_true",
                       help="imprime un resumen JSON corto")
    run_p.set_defaults(func=cmd_run)

    cmp_p = sub.add_parser("compare", help="compara baseline vs candidato")
    cmp_p.add_argument("baseline")
    cmp_p.add_argument("candidate")
    cmp_p.add_argument("--out", default=None)
    cmp_p.add_argument("--json", action="store_true")
    cmp_p.set_defaults(func=cmd_compare)

    list_p = sub.add_parser("list", help="lista corridas guardadas")
    list_p.add_argument("--root", default=None)
    list_p.add_argument("--limit", type=int, default=20)
    list_p.set_defaults(func=cmd_list)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
