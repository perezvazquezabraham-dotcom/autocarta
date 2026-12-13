"""Doctor de AutoCarta: pre-flight de entorno + bundle de diagnostico.

``run_doctor(workspace_dir)`` devuelve un dict estructurado con chequeos de
SO/arquitectura, espacio en disco, fuentes requeridas, Photoshop (instalado
y en ejecucion), Edge WebView2 Runtime, integridad/version de la BD SQLite,
vinculo de plantillas, portabilidad de manifests compilados y firma
Authenticode del runtime PSF (pythonw.exe / python312.dll).

``export_diagnostic_zip`` genera un .zip ligero (reporte JSON + log reciente +
resumen de vinculos) SIN TIFFs/PDFs pesados ni secretos.

CLI: ``python -m autocarta.doctor --workspace <carpeta_portable>``.
Solo lectura sobre el sistema (registro/PowerShell de consulta); las unicas
escrituras son el log y el zip dentro del workspace o la ruta pedida.
"""
from __future__ import annotations

import copy
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import workspace
from .logging_setup import setup_logging

__all__ = ["run_doctor", "clear_doctor_cache", "export_diagnostic_zip",
           "WEBVIEW2_CLIENT_KEY"]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WEBVIEW2_CLIENT_KEY = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
_DEFAULT_FONTS = ("Futura-75Bold", "Futura-65Medium")
_INVISIBLE_FONTS = {"AdobeInvisFont"}
_AUTHENTICODE_CACHE: dict[tuple[str, int], tuple[str, str]] = {}
_MANIFEST_LOCK = threading.RLock()
_MANIFEST_FILES: dict[str, tuple] = {}
_MANIFEST_INDEX: dict[str, tuple] = {}
_DOCTOR_CACHE_TTL_S = 30.0
_DOCTOR_CACHE: dict[tuple, tuple[float, dict]] = {}
_DOCTOR_CACHE_LOCK = threading.Lock()


def clear_doctor_cache() -> None:
    """Limpia la cache TTL de run_doctor (util para pruebas y tras cambios)."""
    with _DOCTOR_CACHE_LOCK:
        _DOCTOR_CACHE.clear()


def _check(name, status, detail, **data):
    return {"name": name, "status": status, "detail": detail, **data}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _walk_strings(obj, prefix=""):
    if isinstance(obj, dict):
        for key, val in obj.items():
            yield from _walk_strings(val, "%s.%s" % (prefix, key) if prefix else str(key))
    elif isinstance(obj, list):
        for i, val in enumerate(obj):
            yield from _walk_strings(val, "%s[%d]" % (prefix, i))
    elif isinstance(obj, str):
        yield prefix, obj


def _load_config(workspace_dir, settings=None):
    if isinstance(settings, dict):
        return settings
    cfg = {}
    path = os.path.join(os.path.abspath(str(workspace_dir)), "config.json")
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                cfg = loaded
        except (OSError, ValueError):
            pass
    return cfg


def _check_os():
    if sys.platform == "win32":
        system = "Windows"
        machine = (os.environ.get("PROCESSOR_ARCHITEW6432")
                   or os.environ.get("PROCESSOR_ARCHITECTURE")
                   or ("AMD64" if sys.maxsize > 2**32 else "x86"))
        machine = "AMD64" if machine.lower() in ("amd64", "x86_64") else machine.upper()
        try:
            version = sys.getwindowsversion()
            release = "11" if version.build >= 22000 else str(version.major)
            windows_version = "%d.%d.%d" % (version.major, version.minor, version.build)
        except Exception:
            release = platform.release()
            windows_version = platform.version()
    else:
        system = platform.system()
        machine = platform.machine()
        release = platform.release()
        windows_version = platform.version()
    detail = "%s %s (%s), Python %s" % (system, release, machine, platform.python_version())
    status = "ok" if system == "Windows" and machine in ("AMD64", "x86_64") else "warning"
    if status != "ok":
        detail += " — AutoCarta Portable esta disenado para Windows 64-bit"
    return _check("os", status, detail, system=system, machine=machine,
                  windows_version=windows_version, python=sys.version)


def _check_disk(workspace_dir):
    ws = os.path.abspath(str(workspace_dir))
    anchor = ws if os.path.isdir(ws) else (os.path.splitdrive(ws)[0] + os.sep)
    try:
        usage = shutil.disk_usage(anchor)
    except OSError as exc:
        return _check("disk_space", "warning", "No se pudo medir el disco: %r" % exc)
    free_gb = usage.free / 1e9
    if free_gb < 3:
        status = "error"
    elif free_gb < 10:
        status = "warning"
    else:
        status = "ok"
    return _check("disk_space", status,
                  "%.1f GB libres en %s (total %.1f GB)" % (free_gb, anchor, usage.total / 1e9),
                  free_gb=round(free_gb, 2), drive=os.path.splitdrive(ws)[0])


def _check_sqlite(workspace_dir, db_path, masters_root):
    ws = os.path.abspath(str(workspace_dir))
    if db_path is None:
        db_path = workspace.find_workspace_db(ws) or os.path.join(ws, "data", "autocarta.sqlite")
    db_path = os.path.abspath(str(db_path))
    if not os.path.isfile(db_path):
        return _check("sqlite_db", "warning",
                      "BD no existe: %s (se creara al iniciar la app)" % db_path,
                      db_path=db_path)
    try:
        conn = sqlite3.connect(Path(db_path).as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return _check("sqlite_db", "error", "BD ilegible: %r" % exc, db_path=db_path)
    try:
        integrity = conn.execute("PRAGMA quick_check").fetchone()[0]
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        cols = {r[1] for r in conn.execute("PRAGMA table_info(templates)")}
        wanted = [c for c in ("id", "name", "file_path", "file_name", "rel_path") if c in cols]
        rows = [dict(zip(wanted, r)) for r in conn.execute(
            "SELECT %s FROM templates ORDER BY id" % ",".join(wanted))] if wanted else []
        links = []
        for r in rows:
            res = workspace.resolve_template_path(r, masters_root)
            links.append({"id": r.get("id"), "name": r.get("name"),
                          "file_name": r.get("file_name"), "rel_path": r.get("rel_path"),
                          "path": res["path"], "status": res["status"]})
        linked = sum(1 for l in links if l["status"] == "linked")
        missing = len(links) - linked
        problems = []
        if integrity != "ok":
            problems.append("quick_check=%s" % integrity)
        if version < 2:
            problems.append("esquema v%d (se migrara a v2 al abrir)" % version)
        if missing:
            problems.append("%d plantilla(s) sin maestro vinculado" % missing)
        status = "error" if integrity != "ok" else ("warning" if problems else "ok")
        detail = "integridad=%s, esquema v%d, plantillas %d vinculadas / %d faltantes" % (
            integrity, version, linked, missing)
        if problems:
            detail += " — " + "; ".join(problems)
        return _check("sqlite_db", status, detail, db_path=db_path,
                      integrity=integrity, schema_version=version,
                      templates_linked=linked, templates_missing=missing,
                      templates=links, masters_root=masters_root or "")
    finally:
        conn.close()


def _drive_path_keys(raw: str, data) -> tuple[str, ...]:
    if not any(marker in raw for marker in (":/", ":\\", r"\u003a", r"\u003A")):
        return ()
    return tuple(key for key, value in _walk_strings(data)
                 if workspace.DRIVE_PATH_RE.search(value))


def _load_manifest(path: str, key=None):
    absolute = os.path.abspath(str(path))
    if key is None:
        try:
            st = os.stat(absolute)
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            key = (None, None)
    with _MANIFEST_LOCK:
        cached = _MANIFEST_FILES.get(absolute)
        if cached is not None and cached[0] == key:
            return cached[1], cached[2], cached[3]
        try:
            with open(absolute, encoding="utf-8") as fh:
                raw = fh.read()
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("el manifiesto debe ser un objeto JSON")
            error = None
            local_paths = _drive_path_keys(raw, data)
        except (OSError, ValueError) as exc:
            data = None
            error = repr(exc)
            local_paths = ()
        result = (data, error, local_paths)
        _MANIFEST_FILES[absolute] = (key, *result)
        return result


def _invalidate_manifest(path: str) -> None:
    with _MANIFEST_LOCK:
        _MANIFEST_FILES.pop(os.path.abspath(str(path)), None)
        _MANIFEST_INDEX.clear()


def _compiled_manifest_data(workspace_dir):
    ws = os.path.abspath(str(workspace_dir))
    root = os.path.join(ws, "compiled")
    directories = []
    manifests = []
    pending = [root]
    while pending:
        base = pending.pop()
        try:
            st = os.stat(base)
            directories.append((base, st.st_mtime_ns))
        except OSError:
            continue
        try:
            with os.scandir(base) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                        elif entry.name == "manifest.json":
                            st = entry.stat(follow_symlinks=False)
                            manifests.append((entry.path, (st.st_mtime_ns, st.st_size)))
                    except OSError:
                        continue
        except OSError:
            continue
    signature = (tuple(sorted(directories)), tuple(sorted(manifests)))
    with _MANIFEST_LOCK:
        cached = _MANIFEST_INDEX.get(ws)
        if cached is not None and cached[0] == signature:
            return cached[1]
        entries = []
        for path, key in sorted(manifests):
            data, error, local_paths = _load_manifest(path, key)
            entries.append({"path": path, "data": data, "error": error,
                            "local_paths": local_paths})
        _MANIFEST_INDEX[ws] = (signature, entries)
        return entries


def _compiled_manifests(workspace_dir):
    return [entry["path"] for entry in _compiled_manifest_data(workspace_dir)]


def _check_fonts(workspace_dir):
    from .inspector import fonts_check
    used = set()
    for entry in _compiled_manifest_data(workspace_dir):
        data = entry["data"]
        if data is not None:
            used.update((data.get("fonts_used") or {}).keys())
    used -= _INVISIBLE_FONTS
    if not used:
        try:
            scan = fonts_check.check_fonts([])
            count = scan.get("installed_font_count", 0)
        except Exception:
            count = 0
        return _check(
            "fonts", "ok",
            "Sin cartas importadas aún — las fuentes se verificarán automáticamente al importar cada carta",
            required=[], installed=[], missing=[], installed_font_count=count,
        )
    try:
        result = fonts_check.check_fonts(sorted(used))
    except Exception as exc:
        return _check("fonts", "warning", "No se pudieron escanear fuentes: %r" % exc)
    missing = result["missing"]
    status = "warning" if missing else "ok"
    detail = "%d/%d fuentes requeridas instaladas" % (len(result["installed"]), len(used))
    if missing:
        detail += " — faltan: %s (instala Futura/Montserrat o Myriad antes de exportar)" % ", ".join(missing)
    return _check("fonts", status, detail, required=sorted(used),
                  installed=result["installed"], missing=missing,
                  installed_font_count=result["installed_font_count"])


def _check_photoshop(workspace_dir=None):
    from . import safety
    try:
        installs = safety.detect_photoshop_installations(workspace_dir=workspace_dir)
    except Exception as exc:
        installs = []
        detail_exc = repr(exc)
    else:
        detail_exc = None
    found = [i for i in installs if i.get("exists")]
    pids = []
    if sys.platform == "win32":
        try:
            from .engines.ps_dialogs import ps_pids
            pids = ps_pids()
        except Exception:
            pids = []
    if pids:
        status = "warning"
        detail = "Photoshop EN EJECUCION (PID %s): cierralo antes de exportar" % ", ".join(map(str, pids))
    elif found:
        status = "ok"
        detail = "Photoshop detectado: %s" % found[0]["exe_path"]
    else:
        status = "warning"
        detail = "Photoshop no detectado (la exportacion rapida 0%% Photoshop sigue funcionando)"
    if detail_exc:
        detail += " (deteccion: %s)" % detail_exc
    return _check("photoshop", status, detail,
                  installations=installs, running_pids=pids)


DOTNET_MIN_RELEASE = 461808  # .NET Framework 4.7.2


def check_dotnet_framework() -> tuple[bool, int | None]:
    """Verifica .NET Framework >= 4.7.2 en solo lectura (HKLM NDP\\v4\\Full Release)."""
    if sys.platform != "win32":
        return True, None
    import winreg
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full",
        ) as key:
            release, _ = winreg.QueryValueEx(key, "Release")
        rel_int = int(release)
        return rel_int >= DOTNET_MIN_RELEASE, rel_int
    except (OSError, ValueError, TypeError):
        return False, None


def _webview2_registry_version():
    if sys.platform != "win32":
        return None
    import winreg
    sub = r"SOFTWARE\Microsoft\EdgeUpdate\Clients\%s" % WEBVIEW2_CLIENT_KEY
    candidates = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\%s" % WEBVIEW2_CLIENT_KEY),
        (winreg.HKEY_LOCAL_MACHINE, sub),
        (winreg.HKEY_CURRENT_USER, sub),
    ]
    for root, key in candidates:
        try:
            with winreg.OpenKey(root, key) as k:
                pv, _ = winreg.QueryValueEx(k, "pv")
            if pv and pv != "0.0.0.0":
                return str(pv)
        except OSError:
            continue
    return None


def _check_webview2():
    if sys.platform != "win32":
        return _check("webview2_runtime", "info", "WebView2 solo aplica en Windows")
    pv = _webview2_registry_version()
    if pv:
        return _check("webview2_runtime", "ok",
                      "Edge WebView2 Runtime instalado (pv=%s)" % pv, version=pv)
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    app_dir = os.path.join(pf86, "Microsoft", "EdgeWebView", "Application")
    if os.path.isdir(app_dir):
        return _check("webview2_runtime", "ok",
                      "Edge WebView2 Runtime encontrado en %s" % app_dir, path=app_dir)
    return _check("webview2_runtime", "warning",
                  "WebView2 Runtime no detectado (registro %s); es requerido para la "
                  "interfaz WebView2 de Fase C" % WEBVIEW2_CLIENT_KEY)


def _check_compiled_portability(workspace_dir):
    entries = _compiled_manifest_data(workspace_dir)
    if not entries:
        return _check("compiled_portability", "info", "Sin paquetes compilados en compiled/")
    problems = []
    pages_checked = 0
    for entry in entries:
        man_path = entry["path"]
        rel = os.path.relpath(man_path, os.path.abspath(str(workspace_dir)))
        data = entry["data"]
        if entry["error"] is not None:
            problems.append("%s: ilegible (%s)" % (rel, entry["error"]))
            continue
        for key in entry["local_paths"]:
            problems.append("%s: ruta local en '%s'" % (rel, key))
        for page in data.get("pages") or []:
            bg = page.get("background") or ""
            pages_checked += 1
            if not bg or os.path.isabs(bg) or workspace.DRIVE_PATH_RE.search(bg):
                problems.append("%s pag %s: background no relativo (%r)" % (rel, page.get("name"), bg))
            elif not os.path.isfile(os.path.join(os.path.dirname(man_path), bg)):
                problems.append("%s pag %s: fondo faltante '%s'" % (rel, page.get("name"), bg))
    status = "error" if problems else "ok"
    detail = "%d manifests, %d paginas con fondo relativo presente" % (len(entries), pages_checked)
    if problems:
        detail = "; ".join(problems[:8])
    return _check("compiled_portability", status, detail,
                  manifests=len(entries), pages_checked=pages_checked, problems=problems)


# Estados Authenticode que PowerShell verificó de verdad (cacheables).
# Cualquier otra cosa (timeout, módulo, salida ilegible) es Unknown y
# jamás se cachea como si fuera una firma inválida comprobada.
_AUTHENTICODE_INVALID = frozenset(
    ("Invalid", "HashMismatch", "NotSigned", "NotTrusted", "Revoked"))


def _normalize_authenticode(status) -> str:
    text = str(status or "").strip()
    if text == "Valid":
        return "Valid"
    if text in _AUTHENTICODE_INVALID:
        return "Invalid"
    return "Unknown"


def _authenticode_batch(paths: list[str]) -> dict[str, tuple[str, str]]:
    """Verifica Authenticode de varios archivos en una sola llamada PowerShell (timeout 12s).

    Devuelve por archivo ``(Valid|Invalid|Unknown, firmante)``. Solo se
    cachean Valid/Invalid verificados; Unknown se reintenta en la
    siguiente llamada. La salida se decodifica siempre en UTF-8 (con
    ``errors="replace"``) para no morir en Windows en español (cp850).
    """
    result: dict[str, tuple[str, str]] = {}
    missing_keys = []
    for p in paths:
        ap = os.path.abspath(p)
        try:
            key = (ap, int(os.path.getmtime(ap)))
        except OSError:
            key = (ap, -1)
        cached = _AUTHENTICODE_CACHE.get(key)
        if cached is not None:
            result[ap] = cached
        else:
            missing_keys.append((ap, key))
    if not missing_keys:
        return result
    ps_items = ",".join("'%s'" % ap.replace("'", "''") for ap, _ in missing_keys)
    ps_exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
    cmd = [
        ps_exe, "-NoProfile", "-WindowStyle", "Hidden", "-Command",
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "$OutputEncoding = [System.Text.Encoding]::UTF8; "
        "foreach ($p in @(%s)) { try { "
        "$s = Get-AuthenticodeSignature -LiteralPath $p; "
        "$subj = ''; if ($s.SignerCertificate) { $subj = $s.SignerCertificate.Subject }; "
        "Write-Output ($p + '|' + $s.Status.ToString() + '|' + $subj) } catch { } }"
        % ps_items,
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=12,
                             creationflags=_NO_WINDOW)
        parsed = {}
        for line in (out.stdout or "").splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3:
                parsed[os.path.normcase(parts[0].strip())] = (
                    _normalize_authenticode(parts[1]), parts[2].strip())
        for ap, key in missing_keys:
            val = parsed.get(os.path.normcase(ap), ("Unknown", ""))
            if val[0] in ("Valid", "Invalid"):
                _AUTHENTICODE_CACHE[key] = val
            result[ap] = val
    except Exception:
        for ap, _key in missing_keys:
            result[ap] = ("Unknown", "")
    return result


def _authenticode(path):
    ap = os.path.abspath(path)
    return _authenticode_batch([ap]).get(ap, ("Unknown", ""))


def _check_psf_runtime(workspace_dir, fast: bool = False):
    ws = os.path.abspath(str(workspace_dir))
    runtime = os.path.join(ws, "runtime")
    targets = [os.path.join(runtime, "pythonw.exe"), os.path.join(runtime, "python312.dll")]
    if not any(os.path.isfile(t) for t in targets):
        return _check("psf_runtime_signature", "info",
                      "runtime/ PSF no presente (modo codigo fuente)")
    if fast:
        present = all(os.path.isfile(t) for t in targets)
        return _check("psf_runtime_signature", "ok" if present else "error",
                      "runtime/ PSF presente (verificacion de firma en Diagnostico)" if present
                      else "Faltan binarios en runtime/")
    existing = [t for t in targets if os.path.isfile(t)]
    sigs = _authenticode_batch(existing)
    results = []
    has_missing = has_invalid = has_unknown = False
    for target in targets:
        if not os.path.isfile(target):
            results.append({"file": os.path.basename(target), "status": "faltante", "subject": ""})
            has_missing = True
            continue
        status, subject = sigs.get(os.path.abspath(target), ("Unknown", ""))
        if status == "Valid" and "Python Software Foundation" in subject:
            pass
        elif status == "Unknown":
            has_unknown = True
        else:
            has_invalid = True
        results.append({"file": os.path.basename(target), "status": status, "subject": subject})
    detail = "; ".join("%s: %s (%s)" % (r["file"], r["status"], r["subject"] or "sin firmante")
                       for r in results)
    # Unknown no es una firma inválida verificada: aviso, no error.
    if has_missing or has_invalid:
        check_status = "error"
    elif has_unknown:
        check_status = "warning"
    else:
        check_status = "ok"
    return _check("psf_runtime_signature", check_status, detail, signatures=results)


def _stat_key(path) -> tuple[int, int]:
    try:
        st = os.stat(path)
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0


def _doctor_cache_key(ws, db_path, settings, fast):
    abs_ws = os.path.abspath(str(ws))
    if db_path and str(db_path) != ":memory:":
        abs_db = os.path.abspath(str(db_path))
    elif db_path:
        abs_db = ":memory:"
    else:
        abs_db = os.path.abspath(
            workspace.find_workspace_db(abs_ws)
            or os.path.join(abs_ws, "data", "autocarta.sqlite"))
    db_mtime_ns, db_size = _stat_key(abs_db)
    config_path = os.path.join(abs_ws, "config.json")
    cfg_mtime_ns, cfg_size = _stat_key(config_path)
    compiled_mtime_ns, _compiled_size = _stat_key(os.path.join(abs_ws, "compiled"))
    if isinstance(settings, dict):
        settings_key = json.dumps(settings, sort_keys=True, default=str)
    elif settings is None:
        settings_key = None
    else:
        settings_key = repr(settings)
    return (abs_ws, abs_db, db_mtime_ns, db_size, cfg_mtime_ns, cfg_size,
            compiled_mtime_ns, bool(fast), settings_key)


def run_doctor(workspace_dir, db_path=None, settings=None, fast: bool = False,
               force: bool = False) -> dict:
    """Pre-flight del workspace portable. Con ``fast=True`` evita subprocesos
    lentos (PowerShell/tasklist/escaneo total de fuentes) al arrancar la app.

    Cache TTL de 30 s por (workspace, BD, config, modo): una escritura en la
    BD o en ``config.json`` cambia mtime/tamano y el resultado se recalcula
    de inmediato. ``force=True`` salta la lectura de cache (pero lo refresca).
    """
    ws = os.path.abspath(str(workspace_dir))
    cache_key = _doctor_cache_key(ws, db_path, settings, fast)
    if not force:
        with _DOCTOR_CACHE_LOCK:
            entry = _DOCTOR_CACHE.get(cache_key)
            if entry is not None and entry[0] > time.monotonic():
                return copy.deepcopy(entry[1])
    cfg = _load_config(ws, settings)
    masters_root = cfg.get("masters_root") or None
    checks = [
        _check_os(),
        _check_disk(ws),
        _check_sqlite(ws, db_path, masters_root),
        (_check("fonts", "ok", "Fuentes verificadas bajo demanda", required=[], installed=[], missing=[])
         if fast else _check_fonts(ws)),
        (_check("photoshop", "ok", "Verificacion diferida", installations=[], running_pids=[])
         if fast else _check_photoshop(ws)),
        _check_webview2(),
        _check_compiled_portability(ws),
        _check_psf_runtime(ws, fast=fast),
    ]
    errors = [c["detail"] for c in checks if c["status"] == "error"]
    warnings = [c["detail"] for c in checks if c["status"] == "warning"]
    counts = {}
    for c in checks:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    report = {"ok": not errors, "generated_at": _now(), "workspace": ws,
              "checks": checks, "errors": errors, "warnings": warnings,
              "counts": counts}
    with _DOCTOR_CACHE_LOCK:
        now = time.monotonic()
        for stale in [k for k, (exp, _rep) in _DOCTOR_CACHE.items() if exp <= now]:
            _DOCTOR_CACHE.pop(stale, None)
        _DOCTOR_CACHE[cache_key] = (now + _DOCTOR_CACHE_TTL_S,
                                     copy.deepcopy(report))
    return report


def export_diagnostic_zip(workspace_dir, out_zip, db_path=None, settings=None) -> dict:
    """Zip ligero de diagnostico: doctor_report.json + log + resumen de vinculos.

    Nunca incluye .tif/.pdf ni secretos: solo JSON y el log rotativo.
    """
    ws = os.path.abspath(str(workspace_dir))
    out_zip = os.path.abspath(str(out_zip))
    report = run_doctor(ws, db_path=db_path, settings=settings)
    db_check = next((c for c in report["checks"] if c["name"] == "sqlite_db"), {})
    link_summary = {
        "generated_at": report["generated_at"],
        "db_path": db_check.get("db_path", ""),
        "masters_root": db_check.get("masters_root", ""),
        "templates_linked": db_check.get("templates_linked", 0),
        "templates_missing": db_check.get("templates_missing", 0),
        "templates": db_check.get("templates", []),
    }
    entries = ["doctor_report.json", "template_link_summary.json"]
    os.makedirs(os.path.dirname(out_zip), exist_ok=True)
    tmp_zip = out_zip + ".tmp"
    with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doctor_report.json", json.dumps(report, ensure_ascii=False, indent=1))
        zf.writestr("template_link_summary.json",
                    json.dumps(link_summary, ensure_ascii=False, indent=1))
        log_path = os.path.join(ws, "logs", "autocarta.log")
        if os.path.isfile(log_path):
            zf.write(log_path, "logs/autocarta.log")
            entries.append("logs/autocarta.log")
    os.replace(tmp_zip, out_zip)
    return {"zip": out_zip, "entries": entries, "report": report}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(
        prog="autocarta.doctor",
        description="Doctor de AutoCarta: diagnostico del entorno portable (solo lectura).")
    ap.add_argument("--workspace", default=os.getcwd(),
                    help="Carpeta portable (data/, compiled/, runtime/, logs/)")
    ap.add_argument("--db", default=None, help="Ruta a la BD SQLite (opcional)")
    ap.add_argument("--zip", default=None, help="Exporta ademas un bundle de diagnostico .zip")
    ap.add_argument("--json", action="store_true", dest="as_json",
                    help="Imprime el reporte completo en JSON")
    args = ap.parse_args(argv)
    ws = os.path.abspath(args.workspace)
    logger = setup_logging(ws)
    if args.zip:
        out = export_diagnostic_zip(ws, args.zip, db_path=args.db)
        report = out["report"]
    else:
        report = run_doctor(ws, db_path=args.db)
    logger.info("doctor ok=%s errores=%d avisos=%d", report["ok"],
                len(report["errors"]), len(report["warnings"]))
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print("AutoCarta Doctor — workspace: %s" % ws)
        labels = {"ok": "OK", "warning": "AVISO", "error": "ERROR", "info": "—"}
        for c in report["checks"]:
            print("[%s] %s: %s" % (labels.get(c["status"], c["status"]), c["name"], c["detail"]))
        print("\nRESULTADO: %s (%d errores, %d avisos)" % (
            "OK" if report["ok"] else "CON ERRORES",
            len(report["errors"]), len(report["warnings"])))
        if args.zip:
            print("Diagnostico exportado: %s" % args.zip)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())