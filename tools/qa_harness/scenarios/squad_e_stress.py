"""Escuadra E — estrés, fuentes en vivo y seguridad (Fase 2, dev-only).

Cuatro workers aislados sobre copias temporales de ``01_AUTOCARTA_APP``.
Ninguno modifica el workspace original ni los maestros.
"""
from __future__ import annotations

import os
import re
import sqlite3
import statistics
import struct
import sys
import threading
import time
import zipfile

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools.qa_harness.bridge_harness import IsolatedWorkspace  # noqa: E402
from autocarta.webview_bridge import AutoCartaBridge, _guard  # noqa: E402
from autocarta.blueprint import tokens as TOK  # noqa: E402
from autocarta.inspector import fonts_check as FC  # noqa: E402
from autocarta.pricing import rounding as PR  # noqa: E402

SQUAD_ID = "E"
SQUAD_NAME = "Estrés, Fuentes en Vivo y Seguridad"

_COMIDAS_SLUG = "cartas_comidas_2027_mvc_1_5"
_TEMPLATE_ID = 18
_BRAND = "PUEBLA"
_CATEGORY = "General"
_MENU = "comidas"
_PAGE_SLUG = "pag3"
_ICC = "Coated FOGRA39"

# Errores técnicos crudos que nunca deben llegar al usuario final.
_RAW_TECH_RE = re.compile(
    r"Traceback|BadZipFile|KeyError|NoneType|AttributeError|TypeError|"
    r"InvalidOperation|OperationalError|IntegrityError|ValueError|"
    r"\[Errno|File \"|\bline \d+",
    re.IGNORECASE,
)
_RAW_PYTHON_RE = re.compile(
    r"\bNoneType\b|object has no attribute|object is not iterable|"
    r"invalid literal for int|^\s*'[A-Za-z_]+'\s*$",
    re.IGNORECASE,
)
_SPANISH_RE = re.compile(
    r"archivo|proyecto|formato|ruta|no se (?:encontr|pued)|inv.lid|"
    r"insegur|falta|datos|int.ntalo|acceso|desconocid",
    re.IGNORECASE,
)


class OracleResult(dict):
    """Resultado estandarizado; accesible como dict y como atributos."""

    def __init__(self, name, ok, summary, failures=None, metrics=None):
        super().__init__(
            name=name,
            ok=bool(ok),
            summary=str(summary),
            failures=list(failures or []),
            metrics=dict(metrics or {}),
        )

    @property
    def name(self):
        return self["name"]

    @property
    def ok(self):
        return self["ok"]

    @property
    def summary(self):
        return self["summary"]

    @property
    def failures(self):
        return self["failures"]

    @property
    def metrics(self):
        return self["metrics"]


def _result(name, failures, summary_ok, metrics=None):
    return OracleResult(
        name=name,
        ok=not failures,
        summary=summary_ok if not failures else "%d fallo(s): %s" % (
            len(failures), "; ".join(failures[:3])),
        failures=failures,
        metrics=metrics or {},
    )


def _pag3_price_ids(bridge) -> list[int]:
    sheet = bridge.list_sheet_rows(_BRAND, _CATEGORY, _MENU) or {}
    return [int(r["product_price_id"]) for r in (sheet.get("rows") or [])
            if r.get("page_slug") == _PAGE_SLUG][:4]


# --------------------------------------------------------------------------- #
# E1 — 6 hilos concurrentes sobre el MISMO bridge                             #
# --------------------------------------------------------------------------- #
def _worker_e1(app_dir: str, out_dir: str) -> OracleResult:
    name = "E1_multithread_bridge"
    failures: list[str] = []
    metrics: dict = {}
    with IsolatedWorkspace(app_dir, compiled_slugs=[_COMIDAS_SLUG],
                           worker_name="e1_threads") as ws:
        bridge = AutoCartaBridge(workspace_dir=ws)
        try:
            price_ids = _pag3_price_ids(bridge)
            if len(price_ids) < 3:
                failures.append("Pag 3 no expone suficientes product_price_id")
                return _result(name, failures, "puente concurrente estable", metrics)

            errors: list[str] = []
            counts: dict[str, int] = {}
            count_lock = threading.Lock()

            def worker(tid: int):
                # 6 hilos x 5 operaciones = 30 llamadas mezcladas.
                for i in range(5):
                    step = (tid + i) % 6
                    if step == 0:
                        kind, call = "get_bootstrap", bridge.get_bootstrap
                    elif step == 1:
                        kind, call = "list_brands(projects)", bridge.list_recent_projects
                    elif step == 2:
                        kind, call = "get_page_data", lambda: bridge.list_sheet_rows(
                            _BRAND, _CATEGORY, _MENU)
                    elif step == 3:
                        kind, call = "get_page_data(pages)", lambda: bridge.get_template_pages(
                            _TEMPLATE_ID)
                    elif step == 4:
                        kind, call = "render_page_preview", lambda: bridge.render_preview(
                            _TEMPLATE_ID, _CATEGORY, _PAGE_SLUG, icc_profile=_ICC)
                    else:
                        pid = price_ids[(tid + i) % len(price_ids)]
                        kind, call = "apply_cell_updates", lambda p=pid: bridge.apply_cell_updates(
                            [{"product_price_id": p, "price_cents": 200 + (tid + i) % 7}])
                    try:
                        res = call()
                        if isinstance(res, dict) and res.get("ok") is False:
                            errors.append("hilo %d %s -> %s" % (
                                tid, kind, str(res.get("error"))[:160]))
                    except Exception as exc:
                        errors.append("hilo %d %s excepción %s: %s" % (
                            tid, kind, type(exc).__name__, str(exc)[:160]))
                    finally:
                        with count_lock:
                            counts[kind] = counts.get(kind, 0) + 1

            threads = [threading.Thread(target=worker, args=(tid,),
                                        name="e1-hilo-%d" % tid) for tid in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=90)

            alive = [t.name for t in threads if t.is_alive()]
            if alive:
                failures.append("hilos colgados: %s" % alive)
            locked = [e for e in errors if "database is locked" in e.lower()]
            unhandled = [e for e in errors if e not in locked]
            if locked:
                failures.append("%d error(es) 'database is locked'" % len(locked))
            if unhandled:
                failures.append("%d error(es) no controlado(s): %s" % (
                    len(unhandled), unhandled[0]))

            db_path = os.path.join(ws, "data", "autocarta.sqlite")
            conn = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)
            try:
                integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
            finally:
                conn.close()
            if integrity.lower() != "ok":
                failures.append("PRAGMA integrity_check = %s" % integrity)

            metrics.update({
                "threads": 6, "operations": sum(counts.values()), "by_method": counts,
                "locked_errors": len(locked), "unhandled_errors": len(unhandled),
                "integrity_check": integrity,
            })
        finally:
            bridge.close()

    return _result(name, failures,
                   "0 bloqueos, 0 excepciones, 30 llamadas, integridad ok", metrics)


# --------------------------------------------------------------------------- #
# E2 — seguridad del archivo .autocarta                                        #
# --------------------------------------------------------------------------- #
def _snapshot_outside(worker_root: str) -> set[str]:
    found = set()
    for base, dirs, files in os.walk(worker_root):
        dirs[:] = [d for d in dirs if d != "ws"]
        for filename in files:
            found.add(os.path.normcase(os.path.abspath(
                os.path.join(base, filename))))
    return found


def _worker_e2(app_dir: str, out_dir: str) -> OracleResult:
    name = "E2_archive_security_and_corrupt"
    failures: list[str] = []
    metrics: dict = {}
    with IsolatedWorkspace(app_dir, worker_name="e2_archive") as ws:
        bridge = AutoCartaBridge(workspace_dir=ws)
        try:
            corrupt = os.path.join(ws, "corrupt.autocarta")
            with open(corrupt, "wb") as fh:
                fh.write(b"PK\x03\x04recortado-y-danado")

            traversal = os.path.join(ws, "traversal.autocarta")
            with zipfile.ZipFile(traversal, "w") as zf:
                zf.writestr("../../pwned.txt", "ESCRITO FUERA DEL workspace")
                zf.writestr("project.json", "{}")

            missing = os.path.join(ws, "missing.autocarta")
            with zipfile.ZipFile(missing, "w") as zf:
                zf.writestr("notas.txt", "sin project.json")

            absent = os.path.join(ws, "no_existe.autocarta")
            cases = (
                ("zip corrupto", corrupt),
                ("path traversal", traversal),
                ("sin project.json/db", missing),
                ("ruta inexistente", absent),
            )

            worker_root = os.path.dirname(ws)
            before = _snapshot_outside(worker_root)
            details = []
            for label, path in cases:
                try:
                    res = bridge.import_project_file(path)
                except Exception as exc:
                    failures.append("%s: excepción cruda %s: %s" % (
                        label, type(exc).__name__, str(exc)[:160]))
                    continue
                if not isinstance(res, dict) or res.get("ok") is not False:
                    failures.append("%s:ok=%s (esperado False)" % (
                        label, res.get("ok") if isinstance(res, dict) else repr(res)))
                    continue
                error = str(res.get("error") or "")
                if not error:
                    failures.append("%s: sin mensaje de error" % label)
                if _RAW_TECH_RE.search(error):
                    failures.append("%s: error técnico crudo %s" % (label, error[:160]))
                if not _SPANISH_RE.search(error):
                    failures.append("%s: error no está en español claro: %s" % (
                        label, error[:160]))
                details.append({"case": label, "ok": False, "error": error})

            after = _snapshot_outside(worker_root)
            escaped = sorted(after - before)
            pwned_candidates = [
                os.path.join(worker_root, "pwned.txt"),
                os.path.join(os.path.dirname(worker_root), "pwned.txt"),
                os.path.join(os.path.dirname(os.path.dirname(worker_root)), "pwned.txt"),
            ]
            if escaped or any(os.path.isfile(p) for p in pwned_candidates):
                failures.append("archivo escrito fuera del workspace: %s" % (
                    escaped or [p for p in pwned_candidates if os.path.isfile(p)]))
            metrics.update({"cases": details, "files_outside_workspace": escaped})
        finally:
            bridge.close()

    return _result(name, failures,
                   "4/4 archivos maliciosos rechazados en español, 0 archivos fuera", metrics)


# --------------------------------------------------------------------------- #
# E3 — fuentes variables, caché en vivo y fast_path                           #
# --------------------------------------------------------------------------- #
def _name_table(records: list[tuple[int, str]]) -> bytes:
    strings = bytearray()
    entries = []
    for name_id, text in records:
        raw = text.encode("utf-16-be")
        entries.append((3, 1, 0x409, name_id, len(raw), len(strings)))
        strings.extend(raw)
    return (struct.pack(">HHH", 0, len(entries), 6 + 12 * len(entries))
            + b"".join(struct.pack(">HHHHHH", *e) for e in entries)
            + bytes(strings))


def _synthetic_fvar_font() -> bytes:
    """SFNT mínimo con tabla fvar real (2 instancias nombradas)."""
    names = [
        (1, "SyntheticVF"), (2, "Regular"), (4, "SyntheticVF Regular"),
        (6, "SyntheticVF-Regular"), (16, "SyntheticVF"), (17, "Regular"),
        (256, "Regular"), (257, "Bold"),
        (258, "SyntheticVF-Regular"), (259, "SyntheticVF-Bold"),
    ]
    fvar = struct.pack(">HHHHHHHH", 1, 0, 16, 2, 1, 20, 2, 10)
    fvar += struct.pack(">4siiiHH", b"wght", 100 << 16, 400 << 16, 900 << 16, 256, 0)
    fvar += struct.pack(">HHiH", 256, 0, 400 << 16, 258)
    fvar += struct.pack(">HHiH", 257, 0, 700 << 16, 259)
    tables = [(b"fvar", fvar), (b"name", _name_table(names))]
    offset = 12 + 16 * len(tables)
    records = []
    body = bytearray()
    for tag, data in tables:
        records.append(struct.pack(">4sIII", tag, 0, offset, len(data)))
        body.extend(data)
        offset += len(data)
    return struct.pack(">IHHHH", 0x00010000, len(tables), 16, 1, 0) \
        + b"".join(records) + bytes(body)


def _worker_e3(app_dir: str, out_dir: str) -> OracleResult:
    name = "E3_live_fonts_fvar_and_perf"
    failures: list[str] = []
    metrics: dict = {}
    with IsolatedWorkspace(app_dir, compiled_slugs=[_COMIDAS_SLUG],
                           worker_name="e3_fonts") as ws:
        bridge = AutoCartaBridge(workspace_dir=ws)
        try:
            # (a) fvar real: fuente instalada + SFNT sintético.
            installed = FC.scan_installed_fonts()
            families = FC.list_installed_font_families(installed)
            work_sans = sorted((families.get("WorkSans") or {}).keys())
            synthetic = FC._parse_sfnt(_synthetic_fvar_font(), 0)
            instances = [x for x in synthetic if x.get("variation_axes")]
            if len(instances) < 2:
                failures.append("SFNT sintético: solo %d instancias fvar" % len(instances))
            metrics.update({
                "work_sans_variations": len(work_sans),
                "synthetic_fvar_instances": len(instances),
                "synthetic_axes": [x.get("variation_axes") for x in instances],
            })

            # (b) invalidación en vivo de la caché sin reiniciar el proceso.
            original_registry = FC._registry_fonts
            try:
                sig_before = FC.fast_fonts_signature()
                registry_before = FC.scan_installed_fonts().get("registry") or {}
                sentinel = "QA Fuente Viva E"
                FC._registry_fonts = lambda: dict(original_registry(), **{sentinel: "qa.ttf"})
                sig_after = FC.fast_fonts_signature()
                registry_after = FC.scan_installed_fonts().get("registry") or {}
                if sig_after == sig_before:
                    failures.append("fast_fonts_signature() no cambió al instalar fuente en vivo")
                if sentinel not in registry_after:
                    failures.append("scan_installed_fonts() sigue sirviendo la caché vieja")
                metrics.update({
                    "signature_changed": sig_after != sig_before,
                    "registry_refreshed": sentinel in registry_after,
                    "registry_had_sentinel_before": sentinel in registry_before,
                })
            finally:
                FC._registry_fonts = original_registry

            # (c) presupuesto del fast_path editando 3 precios en Pag 3.
            price_ids = _pag3_price_ids(bridge)
            if len(price_ids) < 3:
                failures.append("Pag 3 no expone 3 precios para medir fast_path")
            else:
                warm = bridge.render_preview(_TEMPLATE_ID, _CATEGORY, _PAGE_SLUG,
                                             icc_profile=_ICC)
                if not warm.get("ok"):
                    failures.append("render de calentamiento falló: %s" % warm.get("error"))
                latencies: list[float] = []
                fast_flags: list[bool] = []
                for idx, price_id in enumerate(price_ids[:3]):
                    edit = bridge.apply_cell_updates([{
                        "product_price_id": price_id,
                        "price_cents": 240 + idx,
                    }])
                    if not edit.get("ok"):
                        failures.append("apply_cell_updates(%s) falló: %s" % (
                            price_id, edit.get("error")))
                        continue
                    started = time.perf_counter()
                    res = bridge.render_preview(_TEMPLATE_ID, _CATEGORY, _PAGE_SLUG,
                                                icc_profile=_ICC)
                    latencies.append(round((time.perf_counter() - started) * 1000.0, 2))
                    fast_flags.append(bool(res.get("fast_path")))
                    if not res.get("ok"):
                        failures.append("render tras edición %d falló: %s" % (
                            idx, res.get("error")))
                median = round(statistics.median(latencies), 2) if latencies else 0.0
                if len(latencies) != 3:
                    failures.append("solo se midieron %d/3 renders" % len(latencies))
                elif median >= 250.0:
                    failures.append("mediana de vista previa %.1f ms >= 250 ms" % median)
                if not fast_flags or not all(fast_flags):
                    failures.append("fast_path no activo en todas las ediciones: %s" % fast_flags)
                metrics.update({"latencies_ms": latencies, "median_ms": median,
                                "fast_path_flags": fast_flags})
        finally:
            bridge.close()

    return _result(name, failures,
                   "fvar detectado, caché en vivo y fast_path < 250 ms", metrics)


# --------------------------------------------------------------------------- #
# E4 — fuzz de entradas adversariales                                          #
# --------------------------------------------------------------------------- #
def _clean_error(error: str) -> bool:
    return bool(error) and not _RAW_TECH_RE.search(error) \
        and not _RAW_PYTHON_RE.search(error)


def _worker_e4(app_dir: str, out_dir: str) -> OracleResult:
    name = "E4_edge_inputs_fuzz"
    failures: list[str] = []
    metrics: dict = {}
    with IsolatedWorkspace(app_dir, compiled_slugs=[_COMIDAS_SLUG],
                           worker_name="e4_fuzz") as ws:
        bridge = AutoCartaBridge(workspace_dir=ws)
        try:
            values = [float("nan"), float("inf"), -50, None, True, "abc",
                      "<script>alert(1)</script>", "x" * 5000, "🍕😀"]
            base = {"product_price_id": 538}

            def check_call(label, fn):
                try:
                    res = fn()
                except Exception as exc:
                    failures.append("%s: excepción cruda %s: %s" % (
                        label, type(exc).__name__, str(exc)[:120]))
                    return
                if not isinstance(res, dict):
                    failures.append("%s: respuesta no dict" % label)
                    return
                if res.get("ok") is False and not _clean_error(str(res.get("error") or "")):
                    failures.append("%s: error crudo %s" % (
                        label, str(res.get("error"))[:120]))

            # apply_cell_updates: valores y estructuras malformadas.
            for value in values:
                check_call("price_cents=%s" % ascii(value)[:24],
                           lambda v=value: bridge.apply_cell_updates(
                               [{**base, "price_cents": v}]))
                check_call("raw_value=%s" % ascii(value)[:24],
                           lambda v=value: bridge.apply_cell_updates(
                               [{**base, "raw_value": v}]))
            malformed = (None, True, "abc", [None], [{}],
                         [{"product_price_id": "abc", "price_cents": 10}],
                         [{"product_id": None, "variant_id": None, "price_cents": 10}],
                         [{"product_price_id": -1, "price_cents": -999}])
            for payload in malformed:
                check_call("payload=%s" % ascii(payload)[:32],
                           lambda p=payload: bridge.apply_cell_updates(p))

            # round_price: NaN/Inf/None/bool/texto se rechazan; -50 satura en 0.
            for value in values:
                try:
                    out = PR.round_price(value)
                    if value == -50 and out != 0:
                        failures.append("round_price(-50) = %s (esperado 0)" % out)
                except ValueError as exc:
                    if not _clean_error(str(exc)):
                        failures.append("round_price(%s): error crudo %s" % (
                            ascii(value)[:20], str(exc)[:120]))
                except Exception as exc:
                    failures.append("round_price(%s): excepción inesperada %s" % (
                        ascii(value)[:20], type(exc).__name__))

            # extract_price_tokens: entradas raras + 10.000 líneas < 1.5 s.
            for text in values + [None, ""]:
                try:
                    TOK.extract_price_tokens(text)
                except Exception as exc:
                    failures.append("extract_price_tokens(%s): %s" % (
                        ascii(text)[:20], type(exc).__name__))
            big_text = "".join("$%d IND\r" % (i % 97 + 1) for i in range(10000))
            started = time.perf_counter()
            tokens = TOK.extract_price_tokens(big_text)
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            if elapsed_ms >= 1500.0:
                failures.append("10.000 líneas tardaron %.1f ms (>= 1500 ms)" % elapsed_ms)
            if not tokens:
                failures.append("10.000 líneas no produjeron ningún token")

            # _guard: ningún rastro de traceback en los errores devueltos.
            class _GuardProbe:
                @_guard
                def value_error(self):
                    raise ValueError("valor numérico inválido: x")

                @_guard
                def key_error(self):
                    raise KeyError("clave")

                @_guard
                def db_error(self):
                    raise sqlite3.OperationalError("database is locked")

            probe = _GuardProbe()
            guard_errors = []
            for attr in ("value_error", "key_error", "db_error"):
                res = getattr(probe, attr)()
                if res.get("ok") is not False or not _clean_error(str(res.get("error") or "")):
                    guard_errors.append("%s -> %s" % (attr, str(res.get("error"))[:100]))
            if guard_errors:
                failures.append("_guard filtró mal: %s" % guard_errors)

            metrics.update({
                "adversarial_values": len(values),
                "malformed_payloads": len(malformed),
                "tokens_10k_lines": len(tokens),
                "tokens_10k_ms": elapsed_ms,
                "guard_probes": 3,
            })
        finally:
            bridge.close()

    return _result(name, failures,
                   "entradas raras rechazadas sin tracebacks, 10k líneas < 1.5 s", metrics)


# --------------------------------------------------------------------------- #
# Entrada pública                                                              #
# --------------------------------------------------------------------------- #
def run_squad(app_dir: str, out_dir: str) -> list[OracleResult]:
    """Ejecuta los 4 workers de la escuadra E y devuelve 4 OracleResults."""
    os.makedirs(out_dir, exist_ok=True)
    results = []
    for worker, oracle_name in (
        (_worker_e1, "E1_multithread_bridge"),
        (_worker_e2, "E2_archive_security_and_corrupt"),
        (_worker_e3, "E3_live_fonts_fvar_and_perf"),
        (_worker_e4, "E4_edge_inputs_fuzz"),
    ):
        try:
            results.append(worker(app_dir, out_dir))
        except Exception as exc:
            results.append(_result(
                oracle_name,
                ["worker lanzó %s: %s" % (type(exc).__name__, str(exc)[:200])],
                "worker completado", {}))
    return results
