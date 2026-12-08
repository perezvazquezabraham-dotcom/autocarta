"""Entry point de AutoCarta Portable (Edge WebView2 nativo, 0 puertos, 0 admin).

Uso:
    python -m autocarta.desktop_main --workspace <carpeta_portable> --db <sqlite>

Lanza la interfaz comercial moderna en Edge WebView2 mediante ``pywebview``
conectada directamente a ``AutoCartaBridge`` (sin servidores HTTP ni puertos).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import stat
import sys

from autocarta.safety import WorkspaceAlreadyOpenError, acquire_workspace_lock

DOTNET_MIN_RELEASE = 461808  # .NET Framework 4.7.2
DOTNET_DOWNLOAD_URL = "https://dotnet.microsoft.com/es-es/download/dotnet-framework/net48"
WEBVIEW2_DOWNLOAD_URL = "https://developer.microsoft.com/es-es/microsoft-edge/webview2/"
WEBVIEW2_KEY = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
_UNBLOCK_EXTS = (".dll", ".pyd", ".exe")
_MOTW_CACHE_VERSION = 2
_MOTW_CRITICAL_FILES = (
    "Python.Runtime.dll",
    "pythonw.exe",
    "python312.dll",
    os.path.join("Lib", "site-packages", "pythonnet", "runtime", "Python.Runtime.dll"),
)


def base_dir() -> str:
    """Junto al ejecutable si esta congelado; raiz del proyecto si es codigo fuente."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_paths(workspace=None, db=None) -> tuple[str, str]:
    """Resuelve carpeta de trabajo y BD. Nunca abre out/phase2/mvc_bound.sqlite directo."""
    base = base_dir()
    frozen = getattr(sys, "frozen", False)
    ws = os.path.abspath(workspace or (base if frozen else os.path.join(base, "workspace")))
    if db:
        db_path = os.path.abspath(db)
    else:
        candidates = [
            os.path.join(ws, "data", "autocarta.sqlite"),
            os.path.join(ws, "data", "mvc_bound.sqlite"),
        ]
        db_path = next((c for c in candidates if os.path.isfile(c)), candidates[0])
    return ws, db_path


def resolve_compiled_root(ws: str, compiled=None) -> str:
    """Resuelve carpeta de plantillas compiladas dentro del workspace (nunca out/ directo)."""
    if compiled:
        return os.path.abspath(compiled)
    return os.path.join(os.path.abspath(str(ws)), "compiled")


def seed_dev_workspace(ws: str, db_path: str, compiled_root: str) -> None:
    """Siembra el workspace dev COPIANDO desde out/ sin abrir jamas el fixture original."""
    if getattr(sys, "frozen", False):
        return
    base = base_dir()
    default_db = os.path.join(os.path.abspath(str(ws)), "data", "autocarta.sqlite")
    if os.path.abspath(db_path) == default_db and not os.path.isfile(db_path):
        seed_db = os.path.join(base, "out", "phase2", "mvc_bound.sqlite")
        if os.path.isfile(seed_db):
            os.makedirs(os.path.dirname(db_path), exist_ok=True)
            shutil.copy2(seed_db, db_path)
    default_compiled = os.path.join(os.path.abspath(str(ws)), "compiled")
    if os.path.abspath(compiled_root) == default_compiled and not os.path.isdir(compiled_root):
        seed_comp = os.path.join(base, "out", "phase5", "compiled_all")
        if os.path.isdir(seed_comp):
            shutil.copytree(seed_comp, compiled_root)


def ensure_db(db_path: str) -> str:
    """Crea la BD portable con el esquema completo si no existe (idempotente)."""
    db_path = os.path.abspath(str(db_path))
    if not os.path.isfile(db_path):
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        from autocarta.db.repository import CatalogRepository
        repo = CatalogRepository(db_path)
        repo.close()
    return db_path


def _fatal(msg: str) -> None:
    """Error visible incluso sin consola (pythonw.exe): dialogo Windows nativo."""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, str(msg), "AutoCarta", 0x10)
        return
    except Exception:
        pass
    print(msg, file=sys.stderr)


def _motw_cache_path(root: str) -> str:
    import hashlib
    import tempfile

    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    key = hashlib.sha256(os.path.normcase(os.path.abspath(root)).encode("utf-8")).hexdigest()
    return os.path.join(base, "AutoCarta", "motw_cache", key + ".json")


def _motw_critical_blocked(root: str) -> bool:
    for relative in _MOTW_CRITICAL_FILES:
        try:
            if os.path.exists(os.path.join(root, relative) + ":Zone.Identifier"):
                return True
        except OSError:
            return True
    return False


def _motw_cache_valid(root: str) -> bool:
    try:
        with open(_motw_cache_path(root), encoding="utf-8") as fh:
            payload = json.load(fh)
        if payload.get("version") != _MOTW_CACHE_VERSION:
            return False
        directories = payload.get("directories")
        files = payload.get("files")
        if not isinstance(directories, list) or not directories or not isinstance(files, list):
            return False
        if payload.get("directory_count") != len(directories) or payload.get("file_count") != len(files):
            return False
        checks = []
        for item in directories:
            if not isinstance(item, list) or len(item) != 2:
                return False
            relative, expected_mtime = item
            if relative == ".":
                path = root
            else:
                parts = str(relative).replace("/", "\\").split("\\")
                if os.path.isabs(str(relative)) or ".." in parts:
                    return False
                path = os.path.join(root, str(relative))
            checks.append((path, int(expected_mtime), None, True))
        for item in files:
            if not isinstance(item, list) or len(item) != 3:
                return False
            relative, expected_mtime, expected_size = item
            parts = str(relative).replace("/", "\\").split("\\")
            if os.path.isabs(str(relative)) or ".." in parts:
                return False
            checks.append((os.path.join(root, str(relative)), int(expected_mtime),
                           int(expected_size), False))

        def matches(check):
            try:
                st = os.stat(check[0])
                if check[3]:
                    return stat.S_ISDIR(st.st_mode) and st.st_mtime_ns == check[1]
                return (stat.S_ISREG(st.st_mode) and st.st_mtime_ns == check[1]
                        and st.st_size == check[2])
            except OSError:
                return False

        if len(checks) < 64:
            return all(matches(check) for check in checks)
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=8) as pool:
            return all(pool.map(matches, checks))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _save_motw_cache(root: str, directories: list[tuple[str, int]],
                     files: list[tuple[str, int, int]]) -> None:
    payload = {
        "version": _MOTW_CACHE_VERSION,
        "directory_count": len(directories),
        "file_count": len(files),
        "max_directory_mtime_ns": max((mtime for _, mtime in directories), default=0),
        "directories": [[relative, mtime] for relative, mtime in directories],
        "files": [[relative, mtime, size] for relative, mtime, size in files],
    }
    path = _motw_cache_path(root)
    tmp = path + ".%s.tmp" % os.getpid()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def unblock_runtime_dlls(roots=None) -> int:
    """Elimina el flujo Mark-of-the-Web (:Zone.Identifier) de DLLs/PYDs en Windows.

    Cuando un usuario descarga el .zip en Descargas y lo descomprime con el
    Explorador de Windows, Windows marca cada .dll con :Zone.Identifier y .NET
    rechaza cargar Python.Runtime.dll ('Failed to resolve Python.Runtime.Loader.Initialize').
    """
    if sys.platform != "win32":
        return 0
    if roots is None:
        roots = [os.path.dirname(os.path.abspath(sys.executable))]
    seen: set[str] = set()
    unblocked = 0
    for root in roots:
        if not root:
            continue
        aroot = os.path.normcase(os.path.abspath(str(root)))
        if aroot in seen or not os.path.isdir(aroot):
            continue
        seen.add(aroot)
        if not _motw_critical_blocked(aroot) and _motw_cache_valid(aroot):
            continue
        directories = []
        files = []
        complete = True
        try:
            pending = [aroot]
            while pending:
                base = pending.pop()
                try:
                    with os.scandir(base) as entries:
                        for entry in entries:
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    pending.append(entry.path)
                                    continue
                                if not entry.name.lower().endswith(_UNBLOCK_EXTS):
                                    continue
                                if entry.is_symlink() and entry.is_dir():
                                    continue
                                try:
                                    os.remove(entry.path + ":Zone.Identifier")
                                    unblocked += 1
                                except OSError:
                                    pass
                                try:
                                    st = os.stat(entry.path)
                                    files.append((os.path.relpath(entry.path, aroot),
                                                  st.st_mtime_ns, st.st_size))
                                except OSError:
                                    complete = False
                            except OSError:
                                complete = False
                    try:
                        directories.append((os.path.relpath(base, aroot), os.stat(base).st_mtime_ns))
                    except OSError:
                        complete = False
                except OSError:
                    complete = False
        except OSError:
            complete = False
        if complete:
            directories.sort()
            files.sort()
            _save_motw_cache(aroot, directories, files)
    return unblocked


def _load_webview_boot_module(workspace_dir: str | None = None):
    """Carga app/webview_boot.py si existe en el paquete portable para reusar collect()."""
    candidates = []
    if workspace_dir:
        candidates.append(os.path.join(os.path.abspath(str(workspace_dir)), "app", "webview_boot.py"))
    bdir = base_dir()
    candidates.append(os.path.join(bdir, "app", "webview_boot.py"))
    candidates.append(os.path.join(os.path.dirname(bdir), "app", "webview_boot.py"))
    for path in candidates:
        if os.path.isfile(path):
            try:
                spec = importlib.util.spec_from_file_location("_autocarta_webview_boot", path)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    return mod
            except Exception:
                return None
    return None


def check_dotnet_framework() -> tuple[bool, int | None]:
    """Verifica .NET Framework >= 4.7.2 en solo lectura delegando a doctor."""
    from autocarta import doctor
    return doctor.check_dotnet_framework()


def check_webview2_runtime(workspace_dir: str | None = None) -> str | None:
    """Verifica presencia de Microsoft Edge WebView2 Runtime (reusa webview_boot o doctor)."""
    if sys.platform != "win32":
        return "non-win32"
    boot = _load_webview_boot_module(workspace_dir)
    if boot is not None and hasattr(boot, "webview2_pv"):
        try:
            return boot.webview2_pv()
        except Exception:
            pass
    from autocarta import doctor
    return doctor._webview2_registry_version()


def check_windows_prereqs(workspace_dir: str | None = None) -> tuple[bool, str | None]:
    """Comprueba .NET Framework >= 4.7.2 y WebView2 antes de abrir la ventana.

    Reusa la lógica de ``app/webview_boot.py`` (``collect()``) cuando está presente.
    """
    if sys.platform != "win32":
        return True, None

    dotnet_ok = None
    webview2_ver = None
    boot = _load_webview_boot_module(workspace_dir)
    if boot is not None and hasattr(boot, "collect"):
        try:
            info = boot.collect(check_backend=False)
            if isinstance(info, dict):
                if "dotnet_ok" in info:
                    dotnet_ok = bool(info["dotnet_ok"])
                wv = info.get("webview2_runtime")
                if wv and wv != "no detectado":
                    webview2_ver = str(wv)
                else:
                    webview2_ver = None
        except TypeError:
            # Compatibilidad con webview_boot.py sin parámetro check_backend:
            if hasattr(boot, "webview2_pv"):
                try:
                    webview2_ver = boot.webview2_pv()
                except Exception:
                    webview2_ver = None
        except Exception:
            pass

    if dotnet_ok is None:
        dotnet_ok, _rel = check_dotnet_framework()
    if webview2_ver is None and boot is None:
        webview2_ver = check_webview2_runtime(workspace_dir)

    missing_items = []
    if not dotnet_ok:
        missing_items.append(
            "• Microsoft .NET Framework 4.8 (se requiere 4.7.2 o superior)\n"
            f"  Descarga oficial: {DOTNET_DOWNLOAD_URL}"
        )
    if not webview2_ver:
        missing_items.append(
            "• Microsoft Edge WebView2 Runtime\n"
            f"  Descarga oficial: {WEBVIEW2_DOWNLOAD_URL}"
        )
    if not missing_items:
        return True, None

    msg = (
        "AutoCarta no puede abrir en esta computadora porque falta un componente de Windows:\n\n"
        + "\n\n".join(missing_items)
        + "\n\nInstala lo anterior (toma 1 minuto), reinicia si Windows lo pide y vuelve a abrir AutoCarta."
    )
    return False, msg


def _format_startup_error(exc: Exception) -> str:
    """Convierte errores técnicos de pythonnet/clr_loader en instrucciones claras en español."""
    raw = str(exc or "")
    low = raw.lower()
    if (
        "python.runtime.loader.initialize" in low
        or "python.runtime.dll" in low
        or "clr_loader" in low
    ):
        return (
            "No se pudo iniciar AutoCarta porque Windows bloqueó un archivo interno "
            "(Python.Runtime.dll) o falta .NET Framework.\n\n"
            "Cómo resolverlo en 1 minuto:\n"
            "1. Si descargaste AutoCarta en un archivo .zip: haz clic derecho sobre el .zip → "
            "Propiedades → marca la casilla 'Desbloquear' → Aceptar, y vuelve a descomprimirlo.\n"
            "2. Instala o repara Microsoft .NET Framework 4.8:\n"
            f"   {DOTNET_DOWNLOAD_URL}\n"
            "3. Asegúrate de tener Microsoft Edge WebView2 instalado:\n"
            f"   {WEBVIEW2_DOWNLOAD_URL}\n"
            "4. Si usas antivirus, revisa que no haya bloqueado Python.Runtime.dll."
        )
    return f"No se pudo iniciar AutoCarta:\n{raw}"


def register_autocarta_association(workspace_dir: str) -> bool:
    """Asocia ``.autocarta`` al lanzador portable en HKCU (0 admin, 0 UAC)."""
    try:
        if sys.platform != "win32":
            return False
        launcher = os.path.join(os.path.abspath(str(workspace_dir)), "AutoCarta.cmd")
        if not os.path.isfile(launcher):
            return False
        import winreg
        desired = (
            (r"Software\Classes\.autocarta", "AutoCarta.Project"),
            (r"Software\Classes\AutoCarta.Project", "Proyecto AutoCarta"),
            (r"Software\Classes\AutoCarta.Project\shell\open\command",
             '"%s" "%%1"' % launcher),
        )

        def _already_matches(subkey, expected) -> bool:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0,
                                    winreg.KEY_READ) as key:
                    value, _kind = winreg.QueryValueEx(key, "")
                return value == expected
            except Exception:
                return False

        if all(_already_matches(subkey, expected) for subkey, expected in desired):
            return True
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                              r"Software\Classes\.autocarta") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "AutoCarta.Project")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                              r"Software\Classes\AutoCarta.Project") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, "Proyecto AutoCarta")
        with winreg.CreateKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Classes\AutoCarta.Project\shell\open\command") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, '"%s" "%%1"' % launcher)
        return True
    except Exception:
        return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="autocarta.desktop_main",
        description="AutoCarta: estudio de escritorio nativo en Edge WebView2 (0 puertos).",
    )
    parser.add_argument("--workspace", default=None,
                        help="Carpeta portable (data/, compiled/, exports/, backups/, config.json)")
    parser.add_argument("--db", default=None, help="Ruta a la BD SQLite del catalogo")
    parser.add_argument("--compiled", default=None, help="Carpeta de plantillas compiladas")
    parser.add_argument("--debug", action="store_true", help="Habilitar DevTools en WebView2")
    parser.add_argument("archive", nargs="?", default=None,
                        help="Proyecto .autocarta a abrir al iniciar (doble clic)")
    args = parser.parse_args(argv)

    ws, db_path = resolve_paths(args.workspace, args.db)
    logger = None
    try:
        from autocarta.logging_setup import setup_logging
        logger = setup_logging(ws)
    except Exception:
        pass
    compiled_root = resolve_compiled_root(ws, args.compiled)
    initial_archive = None
    if args.archive:
        candidate = os.path.abspath(str(args.archive))
        if candidate.lower().endswith(".autocarta") and os.path.isfile(candidate):
            initial_archive = candidate
    if logger is not None:
        logger.info("Arranque AutoCarta: workspace=%s python=%s archivo_inicial=%s",
                    ws, sys.version.split()[0], initial_archive or "-")
    workspace_lock = None
    try:
        workspace_lock = acquire_workspace_lock(ws)
        register_autocarta_association(ws)
        seed_dev_workspace(ws, db_path, compiled_root)
        ensure_db(db_path)
        unblock_runtime_dlls([
            os.path.dirname(os.path.abspath(sys.executable)),
            os.path.join(ws, "runtime"),
            os.path.join(ws, "app"),
        ])
        ok_prereqs, err_msg = check_windows_prereqs(ws)
        if not ok_prereqs:
            _fatal(err_msg or "Faltan componentes de Windows para iniciar AutoCarta.")
            return 2
        from autocarta.webview_app import launch_webview_app
        return launch_webview_app(
            workspace_dir=ws,
            db_path=db_path,
            compiled_root=compiled_root,
            debug=args.debug,
            initial_archive=initial_archive,
        )
    except WorkspaceAlreadyOpenError as exc:
        if logger is not None:
            logger.warning("AutoCarta ya está abierta en esta carpeta: lock=%s pid=%s",
                           exc.lock_path, exc.holder_pid)
        _fatal(
            "AutoCarta ya está abierta en esta carpeta.\n\n"
            "Cierra la otra ventana antes de abrir una nueva para evitar perder cambios."
        )
        return 2
    except Exception as exc:
        if logger is not None:
            logger.exception("Fallo fatal iniciando AutoCarta")
        _fatal(_format_startup_error(exc))
        return 2
    finally:
        if workspace_lock is not None:
            workspace_lock.release()


if __name__ == "__main__":
    sys.exit(main())
