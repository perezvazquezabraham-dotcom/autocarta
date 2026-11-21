"""Entry point de AutoCarta Portable (Edge WebView2 nativo, 0 puertos, 0 admin).

Uso:
    python -m autocarta.desktop_main --workspace <carpeta_portable> --db <sqlite>

Lanza la interfaz comercial moderna en Edge WebView2 mediante ``pywebview``
conectada directamente a ``AutoCartaBridge`` (sin servidores HTTP ni puertos).
"""
from __future__ import annotations

import argparse
import os
import sys


def base_dir() -> str:
    """Junto al ejecutable si esta congelado; raiz del proyecto si es codigo fuente."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def resolve_paths(workspace=None, db=None) -> tuple[str, str]:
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
        if not frozen:
            candidates.append(os.path.join(base, "out", "phase2", "mvc_bound.sqlite"))
        db_path = next((c for c in candidates if os.path.isfile(c)), candidates[0])
    return ws, db_path


def resolve_compiled_root(ws: str, compiled=None) -> str:
    if compiled:
        return os.path.abspath(compiled)
    base = base_dir()
    frozen = getattr(sys, "frozen", False)
    comp_candidates = [os.path.join(ws, "compiled")]
    if not frozen:
        comp_candidates.append(os.path.join(base, "out", "phase5", "compiled_all"))
    return next((c for c in comp_candidates if os.path.isdir(c)), comp_candidates[0])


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
    args = parser.parse_args(argv)

    ws, db_path = resolve_paths(args.workspace, args.db)
    compiled_root = resolve_compiled_root(ws, args.compiled)
    try:
        ensure_db(db_path)
        from autocarta.webview_app import launch_webview_app
        return launch_webview_app(
            workspace_dir=ws,
            db_path=db_path,
            compiled_root=compiled_root,
            debug=args.debug,
        )
    except Exception as exc:
        _fatal(f"No se pudo iniciar AutoCarta:\n{exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
