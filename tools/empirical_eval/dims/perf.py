"""Colector de rendimiento del Sistema de Evaluación Empírica.

Cada medición de arranque y de pico de RAM corre en un **subproceso Python
aislado** (``python -m tools.empirical_eval.dims.perf --worker ...`` con
``CREATE_NO_WINDOW``) para que el Working Set no se contamine entre casos
(Anexo C #10). El pico se mide con ``ctypes`` + ``psapi.GetProcessMemoryInfo``
(mismo patrón que ``tests/test_native_compositor_banded_ram.py``, sin psutil).

Uso como worker: ``python -m tools.empirical_eval.dims.perf --worker <modo>``
imprime una sola línea JSON en stdout.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from tools.empirical_eval.schema import PERF_BUDGETS, REPO_ROOT


# --------------------------------------------------------------------------- #
# Presupuesto / subscores                                                      #
# --------------------------------------------------------------------------- #
def _budget_value(raw):
    if isinstance(raw, (list, tuple)) and raw:
        raw = raw[0]
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 and math.isfinite(value) else None


def _budgets_map() -> dict:
    src = PERF_BUDGETS
    if isinstance(src, dict) and isinstance(src.get("budgets"), dict):
        src = src["budgets"]
    if isinstance(src, dict):
        return {str(k).casefold(): _budget_value(v) for k, v in src.items()}
    if src is not None:
        return {str(k).casefold(): _budget_value(v) for k, v in vars(src).items()
                if not str(k).startswith("_")}
    return {}


def _budget_for(aliases: tuple[str, ...]) -> float | None:
    budgets = _budgets_map()
    for alias in aliases:
        if budgets.get(alias.casefold()) is not None:
            return budgets[alias.casefold()]
    for alias in aliases:
        stem = alias.casefold().replace("_median", "").replace("_max", "")
        for key, value in budgets.items():
            if value is not None and stem in key:
                return value
    return None


def _subscore(value: float, budget: float) -> float:
    if value <= budget:
        return 100.0
    if value >= 2.0 * budget:
        return 0.0
    return 100.0 * (2.0 * budget - value) / budget


def _median(values: list[float]) -> float:
    return float(statistics.median(values)) if values else 0.0


# --------------------------------------------------------------------------- #
# Padre: lanza workers aislados                                                #
# --------------------------------------------------------------------------- #
def _run_worker(mode: str, fixture_json: Path | None, repeats: int, roots: tuple = (),
                timeout: int = 900) -> dict:
    cmd = [sys.executable, "-m", "tools.empirical_eval.dims.perf",
           "--worker", mode, "--repeats", str(int(repeats))]
    if fixture_json is not None:
        cmd += ["--fixture-json", str(fixture_json)]
    env = dict(os.environ)
    prev = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + prev if prev else "")
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            cmd, cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:400]}
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().replace(str(REPO_ROOT), ".")
        for r in roots:
            err = err.replace(str(r), ".")
        return {"ok": False, "error": err[-600:]}
    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    return data
            except ValueError:
                continue
    return {"ok": False, "error": "el worker no devolvió JSON"}


def _case(name, ok, summary, failures, metrics):
    return {"name": name, "ok": bool(ok), "summary": summary,
            "failures": list(failures), "metrics": dict(metrics), "artifacts": []}


def run_perf_eval(out_dir: Path, tier: str = "fast", repeats: int = 3,
                  app_dir: Path | None = None) -> dict:
    t0 = time.perf_counter()
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    repeats = max(1, int(repeats or 1))
    cases: list[dict] = []
    peaks: list[float] = []
    failures_all: list[str] = []

    with tempfile.TemporaryDirectory(prefix="empirical_perf_") as tmp:
        tmpdir = Path(tmp)
        roots = (str(tmpdir),)
        fixture_json: Path | None = None
        fixture_error = ""
        try:
            from tools.empirical_eval.dims.visual import (
                _build_export_manifest, _bumped_price, _call_fixture_builder,
                _normalize_fixture)

            raw = _call_fixture_builder(tmpdir)
            info = _normalize_fixture(raw, tmpdir)
            override = info.get("override_price") or _bumped_price(info.get("orig_amount") or "100")
            info["override_price"] = override
            # Persistir el manifiesto de exportación listo para el worker.
            exp_manifest, _bb, _ot, _nt = _build_export_manifest(info, override, True)
            exp_path = tmpdir / "export_manifest.json"
            exp_path.write_text(json.dumps(exp_manifest, ensure_ascii=False), encoding="utf-8")
            plain = {
                "manifest_path": str(info["manifest_path"]) if info.get("manifest_path") else None,
                "db_path": str(info["db_path"]) if info.get("db_path") else None,
                "variant_id": int(info["variant_id"]),
                "page_slug": info["page_slug"],
                "product_id": info["product_id"],
                "edited_bbox": info["edited_bbox"],
                "shadow_margin": int(info["shadow_margin"]),
                "override_price": override,
                "orig_amount": info.get("orig_amount") or "",
                "export_manifest_path": str(exp_path),
            }
            fixture_json = tmpdir / "fixture.json"
            fixture_json.write_text(json.dumps(plain, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            fixture_error = str(exc).replace(str(tmpdir), ".")[:400]

        # --- Arranque: importar webview_bridge en subproceso limpio ---
        startup_ms: list[float] = []
        heavy_loaded = 0
        startup_fail = ""
        for _ in range(repeats):
            res = _run_worker("startup", None, 1, roots)
            if res.get("peak_ws_mib") is not None:
                peaks.append(float(res["peak_ws_mib"]))
            if res.get("ok") and res.get("startup_import_ms") is not None:
                startup_ms.append(float(res["startup_import_ms"]))
                heavy_loaded = max(heavy_loaded, int(res.get("heavy_modules_loaded") or 0))
            else:
                startup_fail = str(res.get("error") or "sin datos")[:300]
        startup_med = round(_median(startup_ms), 2)
        cases.append(_case(
            "startup_import", bool(startup_ms),
            "Arranque (importar la app) en %s ms (mediana de %d subprocesos)."
            % (startup_med, len(startup_ms)) if startup_ms else
            "No se pudo medir el arranque en subproceso.",
            [startup_fail] if startup_fail and not startup_ms else [],
            {"startup_import_ms_median": startup_med, "startup_runs": len(startup_ms),
             "startup_heavy_modules_loaded": int(heavy_loaded)}))
        if startup_fail and startup_ms:
            failures_all.append("arranque: %s" % startup_fail)

        # --- Preview en frío (una corrida por subproceso) ---
        if fixture_json is None:
            msg = "sin carta sintética: %s" % fixture_error
            cases.append(_case("preview_cold", False, "Preview en frío no evaluable.", [msg],
                               {"preview_cold_ms_median": 0.0}))
            cases.append(_case("preview_warm", False, "Preview en caliente no evaluable.", [msg],
                               {"preview_warm_ms_median": 0.0}))
            cases.append(_case("export_1page", False, "Exportación no evaluable.", [msg],
                               {"export_1page_s_median": 0.0}))
        else:
            cold_ms: list[float] = []
            cold_fail = ""
            for _ in range(repeats):
                res = _run_worker("cold", fixture_json, 1, roots)
                if res.get("peak_ws_mib") is not None:
                    peaks.append(float(res["peak_ws_mib"]))
                if res.get("ok") and res.get("render_ms") is not None:
                    cold_ms.append(float(res["render_ms"]))
                else:
                    cold_fail = str(res.get("error") or "sin datos")[:300]
            cold_med = round(_median(cold_ms), 2)
            cases.append(_case(
                "preview_cold", bool(cold_ms),
                "Preview en frío en %s ms (mediana de %d subprocesos)." % (cold_med, len(cold_ms))
                if cold_ms else "No se pudo medir el preview en frío.",
                [cold_fail] if cold_fail and not cold_ms else [],
                {"preview_cold_ms_median": cold_med, "preview_cold_runs": len(cold_ms)}))
            if cold_fail and cold_ms:
                failures_all.append("preview frío: %s" % cold_fail)

            res = _run_worker("warm", fixture_json, repeats, roots)
            if res.get("peak_ws_mib") is not None:
                peaks.append(float(res["peak_ws_mib"]))
            warm_times = [float(v) for v in (res.get("times_ms") or []) if v is not None]
            warm_used = warm_times[1:] if len(warm_times) >= 2 else warm_times
            warm_med = round(_median(warm_used), 2)
            warm_fail = "" if res.get("ok") else str(res.get("error") or "sin datos")[:300]
            cases.append(_case(
                "preview_warm", bool(warm_used),
                "Preview en caliente en %s ms (mediana, descartando el primero)." % warm_med
                if warm_used else "No se pudo medir el preview en caliente.",
                [warm_fail] if warm_fail and not warm_used else [],
                {"preview_warm_ms_median": warm_med, "preview_warm_runs": len(warm_used)}))
            if warm_fail and warm_used:
                failures_all.append("preview caliente: %s" % warm_fail)

            n_export = max(1, repeats - 1)
            export_s: list[float] = []
            exp_fail = ""
            for _ in range(n_export):
                res = _run_worker("export", fixture_json, 1, roots)
                if res.get("peak_ws_mib") is not None:
                    peaks.append(float(res["peak_ws_mib"]))
                if res.get("ok") and res.get("export_s") is not None:
                    export_s.append(float(res["export_s"]))
                else:
                    exp_fail = str(res.get("error") or "sin datos")[:300]
            exp_med = round(_median(export_s), 3)
            cases.append(_case(
                "export_1page", bool(export_s),
                "Exportar 1 página en %s s (mediana de %d subprocesos)." % (exp_med, len(export_s))
                if export_s else "No se pudo medir la exportación de 1 página.",
                [exp_fail] if exp_fail and not export_s else [],
                {"export_1page_s_median": exp_med, "export_runs": len(export_s)}))
            if exp_fail and export_s:
                failures_all.append("exportación: %s" % exp_fail)

    peak_max = round(max(peaks), 2) if peaks else 0.0
    cases.append(_case(
        "peak_memory", bool(peaks),
        "Pico de RAM (Working Set) %s MiB entre subprocesos medidos." % peak_max
        if peaks else "Sin medición de RAM (plataforma no Windows).",
        [] if peaks else ["no se obtuvo PeakWorkingSetSize de ningún subproceso"],
        {"peak_ws_mib_max": peak_max, "peak_workers": len(peaks)}))

    def _metric(key):
        for c in cases:
            if key in c["metrics"]:
                return float(c["metrics"][key])
        return None

    metric_specs = [
        ("startup_import_ms_median",
         ("startup_import_ms_median", "startup_import_ms", "startup_ms", "import_ms", "startup")),
        ("preview_cold_ms_median",
         ("preview_cold_ms_median", "preview_cold_ms", "cold_preview_ms", "preview_cold", "cold_ms")),
        ("preview_warm_ms_median",
         ("preview_warm_ms_median", "preview_warm_ms", "warm_preview_ms", "preview_warm", "warm_ms")),
        ("export_1page_s_median",
         ("export_1page_s_median", "export_1page_s", "export_1page_seconds", "export_s", "export_1page")),
        ("peak_ws_mib_max",
         ("peak_ws_mib_max", "peak_ws_mib", "peak_memory_mib", "peak_ws", "ram_mib", "memory_mib")),
    ]
    subscores = []
    for key, aliases in metric_specs:
        value = _metric(key)
        budget = _budget_for(aliases)
        if value is not None and budget is not None and value > 0:
            sub = _subscore(value, budget)
            subscores.append(sub)
            for c in cases:
                if key in c["metrics"]:
                    c["metrics"][key + "_budget"] = budget
                    c["metrics"][key + "_subscore"] = round(sub, 2)
    score = round(sum(subscores) / len(subscores), 2) if subscores else 0.0

    metrics = {
        "startup_import_ms_median": _metric("startup_import_ms_median") or 0.0,
        "preview_cold_ms_median": _metric("preview_cold_ms_median") or 0.0,
        "preview_warm_ms_median": _metric("preview_warm_ms_median") or 0.0,
        "export_1page_s_median": _metric("export_1page_s_median") or 0.0,
        "peak_ws_mib_max": peak_max,
        "repeats": int(repeats),
    }
    failed_cases = [c for c in cases if not c["ok"]]
    ok = not failed_cases and bool(subscores)
    summary = ("Rendimiento: arranque %s ms, preview frío %s ms, caliente %s ms, "
               "export 1 pág. %s s, pico RAM %s MiB."
               % (metrics["startup_import_ms_median"], metrics["preview_cold_ms_median"],
                  metrics["preview_warm_ms_median"], metrics["export_1page_s_median"],
                  metrics["peak_ws_mib_max"]))
    if failed_cases:
        summary = "Rendimiento: mediciones incompletas (%d casos con fallo)." % len(failed_cases)
    return {
        "name": "perf",
        "ok": bool(ok),
        "score": score,
        "summary": summary,
        "critical_failures": failures_all,
        "metrics": metrics,
        "cases": cases,
        "duration_s": round(time.perf_counter() - t0, 3),
    }


# --------------------------------------------------------------------------- #
# Worker (subproceso aislado)                                                  #
# --------------------------------------------------------------------------- #
def _peak_ws_mib() -> float:
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]

        pmc = PMC()
        pmc.cb = ctypes.sizeof(pmc)
        fn = ctypes.windll.psapi.GetProcessMemoryInfo
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        fn.restype = wintypes.BOOL
        if fn(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return round(float(pmc.PeakWorkingSetSize) / 2**20, 2)
    except Exception:
        pass
    return 0.0


def _load_info(fixture_json: str) -> dict:
    from tools.empirical_eval.dims.visual import _normalize_fixture

    plain = json.loads(Path(fixture_json).read_text(encoding="utf-8"))
    return _normalize_fixture(plain, Path(fixture_json).parent)


def _worker_main(argv) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", required=True)
    parser.add_argument("--fixture-json", default="")
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args(argv)
    out: dict = {"ok": True, "mode": args.worker}
    try:
        if args.worker == "startup":
            t0 = time.perf_counter()
            import autocarta.webview_bridge  # noqa: F401
            out["startup_import_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            heavy = [m for m in ("cv2", "playwright", "pymupdf", "fitz") if m in sys.modules]
            out["heavy_modules_loaded"] = len(heavy)
            out["heavy_modules"] = ",".join(heavy)
        elif args.worker in ("cold", "warm", "export"):
            from tools.empirical_eval.dims import visual as V

            info = _load_info(args.fixture_json)
            override = info.get("override_price") or V._bumped_price(info.get("orig_amount") or "100")
            if args.worker == "cold":
                res, _arr, ms = V._render(info, override, True)
                if not res.get("ok"):
                    out["ok"] = False
                    out["error"] = str(res.get("error") or "render frío falló")[:400]
                out["render_ms"] = round(float(ms), 2)
            elif args.worker == "warm":
                base_res, _a, _m = V._render(info, None, True)
                if not base_res.get("ok"):
                    out["ok"] = False
                    out["error"] = str(base_res.get("error") or "render base falló")[:400]
                times = []
                base_amount = info.get("orig_amount") or "100"
                for i in range(max(1, int(args.repeats))):
                    price = V._bumped_price(base_amount) if i == 0 else str(int(override) + i) \
                        if str(override).isdigit() else override
                    r, _arr, ms = V._render(info, price, True)
                    if not r.get("ok"):
                        out["ok"] = False
                        out["error"] = str(r.get("error") or "render caliente falló")[:400]
                        break
                    times.append(round(float(ms), 2))
                out["times_ms"] = times
            else:  # export v1 (manifest + DB)
                from autocarta.exporter import standalone_exporter as SE

                out_dir = Path(tempfile.mkdtemp(prefix="empirical_perf_export_"))
                opts = SE.ExportOptions(export_review_jpg=True, highlight_changes=False,
                                        export_print_pdf=True, export_flat_tiff=False,
                                        write_report_json=False,
                                        temp_background_dirs=[str(Path(args.fixture_json).parent)])
                t0 = time.perf_counter()
                report = SE.export_from_manifest(
                    str(info["manifest_path"]), str(info["db_path"]), str(out_dir), opts)
                out["export_s"] = round(time.perf_counter() - t0, 3)
                if not getattr(report, "ok", False):
                    out["ok"] = False
                    out["error"] = "export_from_manifest reportó ok=False"
        else:
            out["ok"] = False
            out["error"] = "modo worker desconocido: %s" % args.worker
    except Exception as exc:
        out["ok"] = False
        out["error"] = ("%s: %s" % (type(exc).__name__, exc))[:600]
    out["peak_ws_mib"] = _peak_ws_mib()
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_worker_main(sys.argv[1:]))
