"""Entry point de AutoCarta Portable (tkinter nativo, 0 puertos, 0 admin).

Uso:
    python -m autocarta.desktop_main --workspace <carpeta_portable> --db <sqlite>

Compatible con PyInstaller (``sys.frozen`` / ``sys._MEIPASS``): en modo
congelado y sin argumentos la carpeta portable es la del propio .exe
(``data/``, ``compiled/``, ``exports/``, ``backups/``, ``config.json`` viven
junto al ejecutable, nunca dentro de ``_MEIPASS``). Si no existe BD se crea
una vacia con el esquema completo, lista para usarse con doble clic.
"""
from __future__ import annotations

import argparse
import os
import sys


def base_dir() -> str:
    """Junto al .exe si esta congelado; raiz del proyecto si es codigo fuente."""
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
        candidates = [os.path.join(ws, "data", "autocarta.sqlite"),
                      os.path.join(ws, "data", "mvc_bound.sqlite")]
        if not frozen:
            candidates.append(os.path.join(base, "out", "phase2", "mvc_bound.sqlite"))
        db_path = next((c for c in candidates if os.path.isfile(c)), candidates[0])
    return ws, db_path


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
    """Error visible incluso sin consola (exe windowed): dialogo tkinter."""
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("AutoCarta Portable", msg)
        root.destroy()
    except Exception:
        print(msg, file=sys.stderr)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="autocarta.desktop_main",
        description="AutoCarta Portable: app de escritorio nativa (sin puertos).")
    parser.add_argument("--workspace", default=None,
                        help="Carpeta portable (data/, compiled/, exports/, backups/, config.json)")
    parser.add_argument("--db", default=None, help="Ruta a la BD SQLite del catalogo")
    args = parser.parse_args(argv)
    ws, db_path = resolve_paths(args.workspace, args.db)
    try:
        ensure_db(db_path)
        from autocarta.desktop.app import AutoCartaApp, DesktopController
        controller = DesktopController(db_path, ws)
        app = AutoCartaApp(controller)
    except Exception as exc:
        _fatal(f"No se pudo iniciar AutoCarta:\n{exc}")
        return 2
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
