"""Orquestador Fase 2 — Fábrica de QA Visual de AutoCarta (5 escuadrones).

Corre los escuadrones A..E sobre copias aisladas de ``01_AUTOCARTA_APP``,
genera ``QA_FACTORY_REPORT.md`` (ejecutivo, en español) y
``qa_factory_results.json`` (listo para el triaje con IA de la Fase 3).

Uso:
    python tools/qa_harness/run_qa_factory.py
    python tools/qa_harness/run_qa_factory.py --squads a,d --sequential
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
import json
import os
import sys
import time

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools.qa_harness.scenarios import (  # noqa: E402
    SQUAD_MODULES,
    SQUAD_NAMES,
    load_squad,
)

DEFAULT_APP_DIR = os.path.abspath(os.path.join(REPO_ROOT, "..", "01_AUTOCARTA_APP"))
_SQUAD_ORDER = list(SQUAD_MODULES)


# --------------------------------------------------------------------------- #
# Utilidades (nivel de módulo para que ProcessPoolExecutor pueda serializarlas)
# --------------------------------------------------------------------------- #
def _get(obj, key: str, default=None):
    """Lee un campo de un dict, dataclass o cualquier objeto con atributos."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _rel(path: str, base: str) -> str:
    try:
        rel = os.path.relpath(path, base)
    except ValueError:  # unidades distintas en Windows
        rel = path
    return rel.replace("\\", "/")


def _app_version(app_dir: str) -> str:
    candidates = (
        os.path.join(app_dir, "VERSION.txt"),
        os.path.join(app_dir, "VERSION"),
        os.path.join(REPO_ROOT, "VERSION"),
    )
    for path in candidates:
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    value = fh.read().strip()
                if value:
                    return value
            except OSError:
                pass
    return "desconocida"


def _collect_artifacts(result, squad_dir: str) -> list[str]:
    """Recoge rutas de capturas del resultado, en campos o dentro de metrics."""
    candidates: list[str] = []
    for key in ("artifacts", "screenshot", "screenshot_path", "png", "png_path",
                "crop_out_path", "images"):
        candidates.extend(_as_list(_get(result, key)))
    metrics = _get(result, "metrics", {}) or {}
    if isinstance(metrics, dict):
        for value in metrics.values():
            candidates.extend(_as_list(value))

    found: list[str] = []
    for item in candidates:
        if not isinstance(item, str) or len(item) > 1000 or item.startswith("data:"):
            continue
        if not item.lower().endswith((".png", ".jpg", ".jpeg")):
            continue
        abs_path = os.path.abspath(
            item if os.path.isabs(item) else os.path.join(squad_dir, item)
        )
        if abs_path not in found:
            found.append(abs_path)
    return found


def _normalize_result(raw, *, key: str, squad_dir: str, out_dir: str,
                      squad_duration: float) -> dict:
    """Convierte OracleResult / dict en un dict plano y serializable."""
    ok = _get(raw, "ok", None)
    if ok is None:
        ok = _get(raw, "passed", True)
    duration = _get(raw, "duration_s", None)
    if duration is None:
        duration = _get(raw, "elapsed_s", None)
    try:
        duration = round(float(duration), 2) if duration is not None else float(squad_duration)
    except (TypeError, ValueError):
        duration = float(squad_duration)

    metrics = _get(raw, "metrics", {}) or {}
    if not isinstance(metrics, dict):
        metrics = {"value": metrics}

    artifacts = _collect_artifacts(raw, squad_dir)
    return {
        "name": str(_get(raw, "name", "worker") or "worker"),
        "squad": key.upper(),
        "ok": bool(ok),
        "summary": str(_get(raw, "summary", "") or ""),
        "failures": [str(f) for f in _as_list(_get(raw, "failures", []))],
        "metrics": metrics,
        "duration_s": duration,
        "artifacts": [
            {"path": a, "rel": _rel(a, out_dir)} for a in artifacts
        ],
    }


def _crash_report(key: str, reason: str) -> dict:
    """Escuadrón que ni arranca: deja un worker fallido para no perder el aviso."""
    k = str(key).strip().lower()
    return {
        "squad": k.upper(),
        "name": SQUAD_NAMES.get(k, k.upper()),
        "ok": False,
        "duration_s": 0.0,
        "error": reason,
        "results": [{
            "name": f"squad_{k}_crash",
            "squad": k.upper(),
            "ok": False,
            "summary": f"Escuadrón {k.upper()} no pudo ejecutarse: {reason}",
            "failures": [reason],
            "metrics": {},
            "duration_s": 0.0,
            "artifacts": [],
        }],
    }


def _run_one_squad(key: str, app_dir: str, out_dir: str) -> dict:
    """Arranca un escuadrón y devuelve solo dicts/strings (pickle-safe)."""
    k = str(key).strip().lower()
    out_dir = os.path.abspath(out_dir)
    squad_dir = os.path.join(out_dir, f"squad_{k}")
    os.makedirs(squad_dir, exist_ok=True)

    started = time.perf_counter()
    try:
        module = load_squad(k)
        squad_name = str(getattr(module, "SQUAD_NAME", "") or SQUAD_NAMES.get(k, k.upper()))
        raw_results = list(module.run_squad(app_dir, squad_dir) or [])
    except Exception as exc:  # noqa: BLE001 — un escuadrón caído no mata la fábrica
        return _crash_report(k, f"{type(exc).__name__}: {exc}")

    duration = round(time.perf_counter() - started, 2)
    results = [
        _normalize_result(r, key=k, squad_dir=squad_dir, out_dir=out_dir,
                          squad_duration=duration)
        for r in raw_results
    ]
    if not results:
        results = [{
            "name": f"squad_{k}_sin_workers",
            "squad": k.upper(),
            "ok": False,
            "summary": "El escuadrón no devolvió ningún worker",
            "failures": ["0 workers ejecutados"],
            "metrics": {},
            "duration_s": duration,
            "artifacts": [],
        }]
    return {
        "squad": k.upper(),
        "name": squad_name,
        "ok": all(r["ok"] for r in results),
        "duration_s": duration,
        "error": None,
        "results": results,
    }


# --------------------------------------------------------------------------- #
# Reportes
# --------------------------------------------------------------------------- #
def _append_artifacts(lines: list[str], result: dict, indent: str = "") -> None:
    artifacts = result.get("artifacts") or []
    if not artifacts:
        return
    lines.append(f"{indent}- **Capturas:**")
    for art in artifacts:
        rel = art.get("rel") or os.path.basename(art.get("path", ""))
        alt = os.path.basename(rel)
        lines.append(f"{indent}  - ![{alt}]({rel}) — [{alt}]({rel})")


def _render_report(data: dict) -> str:
    lines = [
        f"# Reporte Fábrica QA Visual — AutoCarta · {data['stamp']}",
        "",
        f"- **Escuadrones:** {data['total_squads']} ({', '.join(data['squads_requested']).upper()})",
        f"- **Workers totales:** {data['total_workers']}",
        f"- **Resultado:** `{data['passed']} passed, {data['failed']} failed`",
        f"- **Tiempo total:** {data['elapsed_s']} s",
        f"- **Versión de la app:** `{data['app_version']}`",
        f"- **Workspace fuente (solo lectura):** `{data['app_dir']}`",
        "",
        "## Resumen por escuadrón",
        "",
        "| Squad | Nombre | Workers | OK | Fallos | Tiempo | Estado |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for sq in data["squads"]:
        ok_n = sum(1 for r in sq["results"] if r["ok"])
        fail_n = len(sq["results"]) - ok_n
        state = "OK" if sq["ok"] else "FALLA"
        lines.append(
            f"| {sq['squad']} | {sq['name']} | {len(sq['results'])} | {ok_n} | "
            f"{fail_n} | {sq['duration_s']} s | **{state}** |"
        )

    failures = [r for sq in data["squads"] for r in sq["results"] if not r["ok"]]
    lines += ["", f"## Fallas detectadas ({len(failures)})", ""]
    if not failures:
        lines.append("_Sin fallas._")
    else:
        for r in failures:
            lines += [
                f"### [{r['squad']}] `{r['name']}`",
                "",
                f"- **Resumen:** {r['summary']}",
                f"- **Tiempo:** {r['duration_s']} s",
            ]
            if r["failures"]:
                lines.append("- **Detalle:**")
                for failure in r["failures"]:
                    lines.append(f"  - {failure}")
            _append_artifacts(lines, r, "  ")
            lines.append("")

    lines += ["", f"## Desglose de workers ({data['total_workers']})", ""]
    for sq in data["squads"]:
        lines += [f"### Escuadrón {sq['squad']} — {sq['name']}", ""]
        for r in sq["results"]:
            state = "OK" if r["ok"] else "FALLA"
            lines += [
                f"#### [{r['squad']}] `{r['name']}` — **{state}**",
                "",
                f"- **Resumen:** {r['summary']}",
                f"- **Tiempo:** {r['duration_s']} s",
            ]
            _append_artifacts(lines, r, "  ")
            lines.append("")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _parse_squads(value: str) -> list[str]:
    keys: list[str] = []
    for part in str(value).split(","):
        k = part.strip().lower()
        if k and k not in keys:
            keys.append(k)
    return keys


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Orquesta los 5 escuadrones de la Fábrica de QA Visual y escribe el reporte."
    )
    parser.add_argument(
        "--app-dir", default=DEFAULT_APP_DIR,
        help="Workspace fuente de la app (por defecto ..\\01_AUTOCARTA_APP).",
    )
    parser.add_argument(
        "--out-dir", default=None,
        help="Carpeta de salida (por defecto out/qa_harness/factory_<fecha>).",
    )
    parser.add_argument(
        "--squads", default="a,b,c,d,e",
        help="Subconjunto de escuadrones separado por comas (por defecto a,b,c,d,e).",
    )
    parser.add_argument(
        "--sequential", action="store_true",
        help="Ejecuta los escuadrones uno tras otro (por defecto van en paralelo).",
    )
    args = parser.parse_args(argv)

    squads = _parse_squads(args.squads)
    unknown = [k for k in squads if k not in SQUAD_MODULES]
    if unknown:
        parser.error(
            f"escuadrón(es) desconocido(s): {', '.join(unknown)}. "
            f"Válidos: {', '.join(SQUAD_MODULES)}"
        )
    if not squads:
        parser.error("no se pidió ningún escuadrón")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = os.path.abspath(args.out_dir) if args.out_dir else os.path.join(
        REPO_ROOT, "out", "qa_harness", f"factory_{stamp}"
    )
    os.makedirs(out_dir, exist_ok=True)
    for key in squads:
        os.makedirs(os.path.join(out_dir, f"squad_{key}"), exist_ok=True)

    started = time.perf_counter()
    reports: list[dict] = []
    if args.sequential or len(squads) == 1:
        for key in squads:
            reports.append(_run_one_squad(key, args.app_dir, out_dir))
    else:
        # Procesos aislados: Playwright (C), Pillow/SQLite (A/B/D/E) sin GIL compartido.
        with ProcessPoolExecutor(max_workers=min(5, len(squads))) as pool:
            futures = {
                pool.submit(_run_one_squad, key, args.app_dir, out_dir): key
                for key in squads
            }
            for future in as_completed(futures):
                key = futures[future]
                try:
                    reports.append(future.result())
                except Exception as exc:  # noqa: BLE001 — pool roto, etc.
                    reports.append(_crash_report(key, f"{type(exc).__name__}: {exc}"))
    reports.sort(key=lambda s: _SQUAD_ORDER.index(s["squad"].lower()))
    elapsed = round(time.perf_counter() - started, 2)

    all_results = [r for sq in reports for r in sq["results"]]
    passed = sum(1 for r in all_results if r["ok"])
    failed = len(all_results) - passed
    report_path = os.path.join(out_dir, "QA_FACTORY_REPORT.md")
    json_path = os.path.join(out_dir, "qa_factory_results.json")

    data = {
        "ok": failed == 0,
        "stamp": stamp,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "app_dir": os.path.abspath(args.app_dir),
        "app_version": _app_version(args.app_dir),
        "squads_requested": squads,
        "total_squads": len(reports),
        "total_workers": len(all_results),
        "passed": passed,
        "failed": failed,
        "elapsed_s": elapsed,
        "sequential": bool(args.sequential),
        "out_dir": out_dir,
        "report": report_path,
        "squads": reports,
        "results": all_results,
    }
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    with open(report_path, "w", encoding="utf-8") as fh:
        fh.write(_render_report(data))

    # Consola: corta, pero con cada motivo de falla.
    print(f"QA FACTORY: {passed} passed, {failed} failed in {elapsed}s")
    for sq in reports:
        ok_n = sum(1 for r in sq["results"] if r["ok"])
        fail_n = len(sq["results"]) - ok_n
        print(
            f"  Squad {sq['squad']} ({sq['name']}): {ok_n}/{len(sq['results'])} OK, "
            f"{fail_n} fallos, {sq['duration_s']}s"
        )
        if sq.get("error"):
            print(f"       -> {sq['error']}")
    for r in all_results:
        if not r["ok"]:
            for reason in (r["failures"] or [r["summary"]]):
                print(f"  FALLA [{r['squad']}] {r['name']}: {reason}")
    print("REPORT:", report_path)
    print("JSON:", json_path)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
