"""Entry point de AutoCarta Portable (Edge WebView2 nativo, 0 puertos, 0 admin).

Uso:
    python -m autocarta.desktop_main --workspace <carpeta_portable> --db <sqlite>

Lanza la interfaz comercial moderna en Edge WebView2 mediante ``pywebview``
conectada directamente a ``AutoCartaBridge`` (sin servidores HTTP ni puertos).
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys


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


def register_autocarta_association(workspace_dir: str) -> bool:
    """Asocia ``.autocarta`` al lanzador portable en HKCU (0 admin, 0 UAC)."""
    try:
        if sys.platform != "win32":
            return False
        launcher = os.path.join(os.path.abspath(str(workspace_dir)), "AutoCarta.cmd")
        if not os.path.isfile(launcher):
            return False
        import winreg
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
    compiled_root = resolve_compiled_root(ws, args.compiled)
    initial_archive = None
    if args.archive:
        candidate = os.path.abspath(str(args.archive))
        if candidate.lower().endswith(".autocarta") and os.path.isfile(candidate):
            initial_archive = candidate
    try:
        register_autocarta_association(ws)
        seed_dev_workspace(ws, db_path, compiled_root)
        ensure_db(db_path)
        from autocarta.webview_app import launch_webview_app
        return launch_webview_app(
            workspace_dir=ws,
            db_path=db_path,
            compiled_root=compiled_root,
            debug=args.debug,
            initial_archive=initial_archive,
        )
    except Exception as exc:
        _fatal(f"No se pudo iniciar AutoCarta:\n{exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
