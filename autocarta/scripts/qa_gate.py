"""Puerta de calidad unica de AutoCarta (antes de liberar o actualizar).

Uso:
    python autocarta/scripts/qa_gate.py --fast
    python autocarta/scripts/qa_gate.py --scope all --json
    python autocarta/scripts/qa_gate.py --with-ui --with-photoshop --master "<ruta-a-la-carta.tif>"

Gates:
  1. js_syntax    node --check del app.js real.
  2. pytest       suite por lotes con timeout de 180 s por bloque.
  3. determinism  check_determinism.py --scope codebase|all --skip-pytest.
  4. trap_menus   8 cartas trampa sinteticas (si no corrieron en el gate 2).
  5. ui_edge      Edge real + bridge contra una copia temporal (opcional --with-ui).
  6. photoshop    exportacion real en temp dir con 0 flips (opcional --with-photoshop).

Sin dependencias nuevas: stdlib + modulos del repo. El timeout por bloque evita
que un test colgado deje la puerta esperando para siempre en Windows.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = ROOT.parent
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
TESTS_DIR = ROOT / "tests"
TRAP_TEST = "tests/test_trap_menus_synthetic.py"
PY = sys.executable
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Suites criticas del producto; el resto entra en la corrida completa.
FAST_TESTS = [
    TRAP_TEST,
    "tests/test_bloque2_links_backend.py",
    "tests/test_unify_variants_backend.py",
    "tests/test_v191_batch_rebind_and_dedupe.py",
    "tests/test_preview_performance.py",
    "tests/test_column_guides_and_align_bridge.py",
    "tests/test_links_model.py",
    "tests/test_links_export_persistence.py",
    "tests/test_determinism_checks.py",
    "tests/test_webview_bridge.py",
]

_SUMMARY_RE = re.compile(
    r"(\d+)\s+(passed|failed|error|errors|skipped|xfailed|xpassed)")


def _run(cmd, cwd=ROOT, timeout=180):
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, creationflags=NO_WINDOW, check=False,
        )
        return {
            "returncode": proc.returncode,
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
            "timeout": False,
            "elapsed": time.perf_counter() - started,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "returncode": None,
            "stdout": (exc.stdout or "") if isinstance(exc.stdout, str) else "",
            "stderr": (exc.stderr or "") if isinstance(exc.stderr, str) else "",
            "timeout": True,
            "elapsed": time.perf_counter() - started,
        }


def _last_line(text: str) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _counts(output: str) -> dict:
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0,
              "xfailed": 0, "xpassed": 0}
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    for line in reversed(lines):
        if not re.match(r"^\d+\s+(passed|failed|error|errors|skipped)", line):
            continue
        for number, kind in _SUMMARY_RE.findall(line):
            key = "errors" if kind == "error" else kind
            counts[key] += int(number)
        break
    return counts


def _gate(name: str, ok: bool, elapsed: float, detail: str, **extra) -> dict:
    return {"name": name, "ok": bool(ok), "elapsed": round(elapsed, 2),
            "detail": detail, **extra}


def gate_js_syntax() -> dict:
    started = time.perf_counter()
    node = shutil.which("node")
    if not node:
        return _gate("js_syntax", False, time.perf_counter() - started,
                     "node no esta instalado o no esta en PATH")
    result = _run([node, "--check", str(APP_JS)], timeout=60)
    detail = _last_line(result["stderr"]) or _last_line(result["stdout"]) or "app.js OK"
    return _gate("js_syntax", result["returncode"] == 0,
                 time.perf_counter() - started, detail)


def _pytest_blocks(fast: bool) -> list[list[str]]:
    if fast:
        files = [path for path in FAST_TESTS if (ROOT / path).is_file()]
    else:
        files = [str(path.relative_to(ROOT)).replace("\\", "/")
                 for path in sorted(TESTS_DIR.glob("test_*.py"))]
    return [files[start:start + 4] for start in range(0, len(files), 4)]


def gate_pytest(fast: bool) -> dict:
    started = time.perf_counter()
    blocks = _pytest_blocks(fast)
    totals = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0,
              "xfailed": 0, "xpassed": 0}
    failures = []
    for index, block in enumerate(blocks, start=1):
        result = _run(
            [PY, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider",
             "-o", "norecursedirs=out workspace .* __pycache__ autocarta_*",
             *block],
            timeout=180,
        )
        output = (result["stdout"] or "") + "\n" + (result["stderr"] or "")
        for key, value in _counts(output).items():
            totals[key] += value
        if result["timeout"]:
            failures.append("bloque %d excedio 180 s: %s" % (index, ", ".join(block)))
        elif result["returncode"] not in (0, 5):
            failures.append("bloque %d rc=%s: %s" % (
                index, result["returncode"], _last_line(output)))
    ok = not failures and totals["failed"] == 0 and totals["errors"] == 0
    detail = ("%d passed, %d failed, %d errors, %d skipped en %d bloques"
              % (totals["passed"], totals["failed"], totals["errors"],
                 totals["skipped"], len(blocks)))
    if failures:
        detail = failures[0]
    return _gate("pytest", ok, time.perf_counter() - started, detail,
                 counts=totals, failures=failures)


def gate_determinism(scope: str) -> dict:
    started = time.perf_counter()
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from autocarta.scripts import check_determinism as cd
        checks = cd.run_scope(
            "all" if scope == "all" else "codebase",
            os.path.abspath(cd.DEFAULT_DELIVERY),
            os.path.abspath(cd.DEFAULT_PORTABLE),
            False,
        )
    except Exception as exc:  # noqa: BLE001 - el gate reporta cualquier fallo
        return _gate("determinism", False, time.perf_counter() - started, repr(exc))
    failures = [failure for check in checks for failure in check.get("failures") or []]
    ok = all(check.get("ok") for check in checks)
    detail = ("%d checks OK" % len(checks)) if ok else (failures[0] if failures else "fallo")
    return _gate("determinism", ok, time.perf_counter() - started, detail)


def gate_trap_menus(ran_in_pytest: bool) -> dict:
    started = time.perf_counter()
    if ran_in_pytest and (ROOT / TRAP_TEST).is_file():
        return _gate("trap_menus", True, time.perf_counter() - started,
                     "ya cubierto en el gate pytest")
    result = _run([PY, "-m", "pytest", "-q", "--no-header",
                   "-p", "no:cacheprovider",
                   "-o", "norecursedirs=out workspace .* __pycache__ autocarta_*",
                   TRAP_TEST], timeout=180)
    output = (result["stdout"] or "") + "\n" + (result["stderr"] or "")
    counts = _counts(output)
    ok = (not result["timeout"] and result["returncode"] == 0
          and counts["failed"] == 0 and counts["errors"] == 0)
    return _gate("trap_menus", ok, time.perf_counter() - started,
                 "%d passed, %d failed" % (counts["passed"], counts["failed"]))


def _api(page, method, *args):
    return page.evaluate(
        "([name, args]) => window.pywebview.api[name](...args)",
        [method, list(args)],
    )


def _ui_workspace(tmp: Path) -> tuple[Path | None, str]:
    source = PROJECT_ROOT / "01_AUTOCARTA_APP"
    source_db = source / "data" / "autocarta.sqlite"
    if not source_db.is_file():
        return None, "falta 01_AUTOCARTA_APP/data/autocarta.sqlite"
    workspace = tmp / "ws"
    (workspace / "data").mkdir(parents=True)
    (workspace / "compiled").mkdir()
    (workspace / "exports").mkdir()
    shutil.copy2(source_db, workspace / "data" / "autocarta.sqlite")
    config = source / "config.json"
    if config.is_file():
        shutil.copy2(config, workspace / "config.json")
    branding = source / "branding"
    if branding.is_dir():
        shutil.copytree(branding, workspace / "branding")

    relative = None
    conn = sqlite3.connect(str(source_db))
    try:
        for (metadata_json,) in conn.execute(
                "SELECT metadata_json FROM templates ORDER BY id"):
            try:
                raw = json.loads(metadata_json or "{}").get("compiled_manifest")
            except ValueError:
                continue
            if not raw:
                continue
            package = source / "compiled" / Path(raw).parent
            if (package / "manifest.json").is_file():
                relative = Path(raw)
                shutil.copytree(package, workspace / "compiled" / relative.parent)
                break
    finally:
        conn.close()
    if relative is None:
        return None, "no hay un paquete compilado copiable en 01_AUTOCARTA_APP"
    return workspace, ""


def gate_ui_edge() -> dict:
    started = time.perf_counter()
    try:
        from tools.qa_harness.bridge_harness import BridgeHarnessServer, EdgeSession
    except Exception as exc:  # noqa: BLE001
        return _gate("ui_edge", False, time.perf_counter() - started,
                     "no se pudo importar el arnes Edge: %r" % (exc,))

    with tempfile.TemporaryDirectory(prefix="autocarta_qa_gate_ui_") as raw_tmp:
        workspace, reason = _ui_workspace(Path(raw_tmp))
        if workspace is None:
            return _gate("ui_edge", False, time.perf_counter() - started, reason)
        try:
            with BridgeHarnessServer(str(workspace)) as server:
                with EdgeSession(server.url, width=1366, height=768) as edge:
                    edge.wait_for_bootstrap()
                    boot = _api(edge.page, "get_bootstrap")
                    templates = [t for t in boot.get("templates") or []
                                 if t.get("compiled")]
                    if not templates:
                        return _gate("ui_edge", False,
                                     time.perf_counter() - started,
                                     "la copia temporal no expone plantillas compiladas")
                    tpl = templates[0]
                    brand = next((b for b in boot.get("brands") or []
                                  if b.get("id") == tpl.get("brand_id")), None)
                    variants = ((boot.get("categories_by_brand") or {})
                                .get(str(tpl.get("brand_id"))) or [])
                    variant = next((v for v in variants
                                    if v.get("id") == tpl.get("variant_id")),
                                   variants[0] if variants else None)
                    if brand is None or variant is None:
                        return _gate("ui_edge", False,
                                     time.perf_counter() - started,
                                     "la plantilla no tiene marca o variante")
                    pages = _api(edge.page, "get_template_pages", tpl["id"])
                    page_slug = ((pages.get("pages") or [{}])[0]).get("slug")
                    if not pages.get("ok") or not page_slug:
                        return _gate("ui_edge", False,
                                     time.perf_counter() - started,
                                     "get_template_pages no devolvio paginas")
                    checks = {
                        "preview": _api(edge.page, "render_preview", tpl["id"],
                                        variant["code"], page_slug),
                        "sheet": _api(edge.page, "list_sheet_rows", brand["code"],
                                      variant["code"], tpl.get("menu_type")),
                        "guides": _api(edge.page, "get_guides", tpl["id"], page_slug),
                        "export": _api(edge.page, "get_export_preflight",
                                       [tpl["id"]], variant["code"]),
                    }
                    errors = (edge.console_errors + edge.page_errors)
                    failed = [name for name, result in checks.items()
                              if not result.get("ok")]
                    for selector in ("#previewWorkspace", "#sheetWorkspace",
                                     "#exportModal", "#btnGuides"):
                        if edge.page.query_selector(selector) is None:
                            failed.append("DOM sin %s" % selector)
                    ok = not errors and not failed
                    detail = ("0 errores JS; preview/sheet/guias/export OK"
                              if ok else
                              "errores JS=%d, fallos=%s"
                              % (len(errors), ", ".join(failed) or "ninguno"))
                    return _gate("ui_edge", ok, time.perf_counter() - started,
                                 detail, js_errors=errors[:5])
        except Exception as exc:  # noqa: BLE001
            return _gate("ui_edge", False, time.perf_counter() - started, repr(exc))


def _photoshop_candidate(master: str | None):
    source = PROJECT_ROOT / "01_AUTOCARTA_APP"
    source_db = source / "data" / "autocarta.sqlite"
    if not source_db.is_file():
        return None, None, "falta 01_AUTOCARTA_APP/data/autocarta.sqlite"
    wanted = os.path.abspath(master) if master else None
    conn = sqlite3.connect(str(source_db))
    conn.row_factory = sqlite3.Row
    try:
        for row in conn.execute(
                "SELECT id, variant_id, metadata_json, file_path FROM templates"):
            raw = str(row["file_path"] or "")
            if not raw or not os.path.isfile(raw):
                continue
            if wanted and os.path.abspath(raw) != wanted:
                continue
            try:
                relative = json.loads(row["metadata_json"] or "{}").get("compiled_manifest")
            except ValueError:
                relative = None
            package = source / "compiled" / Path(relative).parent if relative else None
            if package is None or not (package / "manifest.json").is_file():
                continue
            return dict(row), package, ""
    finally:
        conn.close()
    if wanted:
        return None, None, "ningun template de la BD apunta al maestro indicado"
    return None, None, "no hay maestro con compiled/ en 01_AUTOCARTA_APP"


def gate_photoshop(master: str | None) -> dict:
    started = time.perf_counter()
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        from autocarta import safety
        installs = [item for item in safety.detect_photoshop_installations(
            str(PROJECT_ROOT / "workspace")) if item.get("exists")]
    except Exception as exc:  # noqa: BLE001
        return _gate("photoshop", False, time.perf_counter() - started, repr(exc))
    if not installs:
        return _gate("photoshop", False, time.perf_counter() - started,
                     "Photoshop no esta instalado")

    row, package, reason = _photoshop_candidate(master)
    if row is None:
        return _gate("photoshop", False, time.perf_counter() - started, reason)
    source_db = PROJECT_ROOT / "01_AUTOCARTA_APP" / "data" / "autocarta.sqlite"
    master_path = str(row["file_path"])
    try:
        from autocarta.exporter import photoshop_exporter as PSE
        with tempfile.TemporaryDirectory(prefix="autocarta_qa_gate_ps_") as tmp:
            tmp_db = Path(tmp) / "autocarta.sqlite"
            shutil.copy2(source_db, tmp_db)
            conn = sqlite3.connect(str(tmp_db))
            try:
                price = conn.execute(
                    "SELECT pp.id, pp.final_price, pp.current_price"
                    " FROM product_prices pp JOIN blueprint_slots bs"
                    " ON bs.product_id=pp.product_id"
                    " WHERE bs.template_id=? AND pp.variant_id=?"
                    " ORDER BY pp.id LIMIT 1",
                    (int(row["id"]), int(row["variant_id"])),
                ).fetchone()
                if price is None:
                    return _gate("photoshop", False,
                                 time.perf_counter() - started,
                                 "el template no tiene precios ligados a slots")
                old = str(price[1] or price[2] or "0")
                try:
                    new = "%g" % (float(old) + 1.0)
                except ValueError:
                    new = "1"
                if new == old:
                    new = "1"
                conn.execute(
                    "UPDATE product_prices SET final_price=?, active_in_variant=1"
                    " WHERE id=?", (new, int(price[0])))
                conn.commit()
            finally:
                conn.close()
            out_dir = Path(tmp) / "out"
            report = PSE.export_updated_tiff(
                master_path, str(tmp_db), int(row["id"]), str(out_dir),
                compiled_dir=str(package), variant_id=int(row["variant_id"]),
                actions={
                    "apply_edits": True, "save_editable_tiff": True,
                    "compile_backgrounds": False, "export_originals": False,
                    "export_review_jpg": False, "export_print_pdf": False,
                },
                timeout_s=600,
            )
            verification = report.get("verification") or {}
            visibility = verification.get("visibility") or {}
            flips = visibility.get("flips") or []
            ok = (bool(report.get("ok")) and bool(report.get("photoshop_opened"))
                  and not flips and bool(verification.get("ok")))
            detail = ("export real en temp: %d flips de visibilidad"
                      % len(flips))
            if not report.get("photoshop_opened"):
                detail = "no se abrio Photoshop: la BD temporal no genero cambios"
            return _gate("photoshop", ok, time.perf_counter() - started,
                         detail, flips=flips)
    except Exception as exc:  # noqa: BLE001
        return _gate("photoshop", False, time.perf_counter() - started, repr(exc))


def _print_table(gates: list[dict]) -> None:
    print("\n%-3s %-14s %-8s %8s  %s"
          % ("#", "PUERTA", "ESTADO", "TIEMPO", "DETALLE"))
    print("-" * 96)
    for index, gate in enumerate(gates, start=1):
        print("%-3d %-14s %-8s %7.2fs  %s" % (
            index, gate["name"],
            "OK" if gate["ok"] else "FALLA",
            gate["elapsed"], gate["detail"]))
    print("-" * 96)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Puerta de calidad unica de AutoCarta")
    parser.add_argument("--fast", action="store_true",
                        help="suites criticas + cartas trampa (no toda la suite)")
    parser.add_argument("--with-ui", action="store_true",
                        help="verificacion rapida en Microsoft Edge real")
    parser.add_argument("--with-photoshop", action="store_true",
                        help="exportacion real con Photoshop en temp dir")
    parser.add_argument("--scope", choices=["codebase", "all"], default="codebase",
                        help="alcance de determinismo (default: codebase)")
    parser.add_argument("--master", default=None,
                        help="maestro .tif/.psd para el gate de Photoshop")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    started = time.perf_counter()
    pytest_gate = gate_pytest(fast=args.fast)
    gates = [
        gate_js_syntax(),
        pytest_gate,
        gate_determinism(args.scope),
    ]
    # Gate 4 no repite archivo si el gate 2 ya lo incluyo.
    gates.append(gate_trap_menus(TRAP_TEST in (
        FAST_TESTS if args.fast else
        [str(p.relative_to(ROOT)).replace("\\", "/")
         for p in sorted(TESTS_DIR.glob("test_*.py"))])))
    if args.with_ui:
        gates.append(gate_ui_edge())
    if args.with_photoshop:
        gates.append(gate_photoshop(args.master))

    elapsed = time.perf_counter() - started
    ok = all(gate["ok"] for gate in gates)
    if args.as_json:
        print(json.dumps({"ok": ok, "elapsed_s": round(elapsed, 2),
                          "gates": gates}, ensure_ascii=False, indent=1))
    else:
        _print_table(gates)
        print("TOTAL: %d/%d puertas OK en %.2fs"
              % (sum(1 for gate in gates if gate["ok"]), len(gates), elapsed))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
