"""Puerta de determinismo + pytest rapido como dimension ``gates`` (dev-only)."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from .schema import REPO_ROOT

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETERMINISM = REPO_ROOT / "autocarta" / "scripts" / "check_determinism.py"
_QA_GATE = REPO_ROOT / "autocarta" / "scripts" / "qa_gate.py"


def _run_json(cmd: list[str], timeout: int) -> dict:
    """Subproceso sin ventana; parsea el ultimo objeto JSON de stdout."""
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd, cwd=str(REPO_ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            creationflags=NO_WINDOW, check=False,
        )
        stdout = proc.stdout or ""
        returncode = proc.returncode
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        returncode = None
        timed_out = True
    except OSError as exc:
        return {"returncode": None, "timeout": False, "elapsed_s": round(time.perf_counter() - started, 2),
                "data": None, "error": repr(exc), "tail": ""}
    data = None
    text = stdout.strip()
    if text:
        try:
            data = json.loads(text)
        except ValueError:
            start, end = text.find("{"), text.rfind("}")
            if 0 <= start < end:
                try:
                    data = json.loads(text[start:end + 1])
                except ValueError:
                    data = None
    return {
        "returncode": returncode,
        "timeout": timed_out,
        "elapsed_s": round(time.perf_counter() - started, 2),
        "data": data,
        "error": None,
        "tail": "\n".join(stdout.strip().splitlines()[-3:]),
    }


def _flatten_failures(payload: dict | None, prefix: str) -> list[str]:
    failures: list[str] = []
    if not isinstance(payload, dict):
        return ["%s: sin salida JSON valida" % prefix]
    for check in payload.get("checks") or []:
        for failure in check.get("failures") or []:
            failures.append("%s/%s: %s" % (prefix, check.get("check", "?"), failure))
    for gate in payload.get("gates") or []:
        if not gate.get("ok"):
            failures.append("%s/%s: %s" % (prefix, gate.get("name", "?"), gate.get("detail", "")))
    if not failures and payload.get("ok") is False:
        failures.append("%s: fallo sin detalle" % prefix)
    return failures


def _cases_from(payload: dict | None, name: str) -> list[dict]:
    cases: list[dict] = []
    if not isinstance(payload, dict):
        return [{"name": name, "ok": False, "failures": ["sin salida JSON"]}]
    for check in payload.get("checks") or []:
        cases.append({
            "name": "%s:%s" % (name, check.get("check", "?")),
            "ok": bool(check.get("ok")),
            "failures": list(check.get("failures") or []),
        })
    for gate in payload.get("gates") or []:
        cases.append({
            "name": "%s:%s" % (name, gate.get("name", "?")),
            "ok": bool(gate.get("ok")),
            "detail": gate.get("detail", ""),
        })
    if not cases:
        cases.append({"name": name, "ok": bool(payload.get("ok"))})
    return cases


def run_gates_eval(scope: str = "codebase", fast_pytest: bool = True) -> dict:
    """DimResult estandar ``gates``: determinismo (--skip-pytest) + QA rapida.

    Con ``fast_pytest`` corre ``qa_gate.py --fast --json`` si existe (incluye
    la suite rapida); si no, ``pytest -q``. Score 100.0 si todo pasa, 0 si no.
    """
    started = time.perf_counter()
    det_scope = scope if scope in ("codebase", "all") else "codebase"
    det = _run_json(
        [sys.executable, str(_DETERMINISM), "--scope", det_scope,
         "--skip-pytest", "--json"],
        timeout=900,
    )
    det_data = det.get("data") if isinstance(det.get("data"), dict) else None
    det_ok = bool(det_data and det_data.get("ok")) and det["returncode"] == 0 and not det["timeout"]
    critical: list[str] = []
    if not det_ok:
        critical.extend(_flatten_failures(det_data, "check_determinism"))
        if det.get("error"):
            critical.append("check_determinism: %s" % det["error"])
        elif det["timeout"]:
            critical.append("check_determinism: timeout")
        elif det_data is None and det.get("tail"):
            critical.append("check_determinism: %s" % det["tail"].splitlines()[-1])

    cases = _cases_from(det_data, "check_determinism")
    metrics: dict = {
        "determinism_ok": det_ok,
        "determinism_returncode": det["returncode"],
        "determinism_duration_s": det["elapsed_s"],
        "determinism_checks": len((det_data or {}).get("checks") or []),
        "determinism_failures": len(critical),
        "scope": det_scope,
    }
    ok = det_ok

    if fast_pytest:
        if _QA_GATE.is_file():
            qa_scope = "all" if det_scope == "all" else "codebase"
            fast = _run_json(
                [sys.executable, str(_QA_GATE), "--fast", "--json",
                 "--scope", qa_scope],
                timeout=1800,
            )
            fast_data = fast.get("data") if isinstance(fast.get("data"), dict) else None
            fast_ok = bool(fast_data and fast_data.get("ok")) and fast["returncode"] == 0 and not fast["timeout"]
            fast_failures = [] if fast_ok else _flatten_failures(fast_data, "qa_gate_fast")
            fast_failures = [f for f in fast_failures if f not in critical]
            critical.extend(fast_failures)
            if not fast_ok and not fast_failures:
                critical.append("qa_gate_fast: rc=%s tail=%s" % (fast["returncode"], fast.get("tail", "")))
            cases.extend(_cases_from(fast_data, "qa_gate_fast"))
            metrics.update({
                "qa_gate_ok": fast_ok,
                "qa_gate_returncode": fast["returncode"],
                "qa_gate_duration_s": fast["elapsed_s"],
                "qa_gate_failures": len(fast_failures),
            })
            ok = ok and fast_ok
        else:
            proc_started = time.perf_counter()
            try:
                proc = subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
                    cwd=str(REPO_ROOT), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=1800,
                    creationflags=NO_WINDOW, check=False,
                )
                pytest_ok = proc.returncode == 0
                tail = "\n".join(((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-12:])
                if not pytest_ok:
                    critical.append("pytest: %s" % (tail.splitlines()[-1] if tail else "rc=%s" % proc.returncode))
            except subprocess.TimeoutExpired:
                pytest_ok = False
                tail = "timeout"
                critical.append("pytest: timeout")
            cases.append({"name": "pytest", "ok": pytest_ok, "detail": tail})
            metrics.update({
                "pytest_ok": pytest_ok,
                "pytest_duration_s": round(time.perf_counter() - proc_started, 2),
            })
            ok = ok and pytest_ok

    duration_s = round(time.perf_counter() - started, 2)
    passed = sum(1 for case in cases if case.get("ok"))
    summary = "%d/%d checks OK en %.1fs (determinismo scope=%s)" % (
        passed, len(cases), duration_s, det_scope)
    return {
        "name": "gates",
        "ok": bool(ok),
        "score": 100.0 if ok else 0.0,
        "summary": summary,
        "critical_failures": critical,
        "metrics": metrics,
        "cases": cases,
        "duration_s": duration_s,
    }


__all__ = ["run_gates_eval"]
