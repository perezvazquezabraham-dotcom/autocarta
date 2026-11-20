"""CLI para lanzar el servidor local de AutoCarta (Fase 4).

Ejemplo:
  python -m autocarta.cli_ui --db out/phase2/mvc_bound.sqlite --port 8765 [--no-browser]
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser

from .ui.api import create_server


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="autocarta.cli_ui",
        description="Arranca la interfaz web local de AutoCarta en http://127.0.0.1:<port>",
    )
    ap.add_argument(
        "--db",
        default=os.path.join("out", "phase2", "mvc_bound.sqlite"),
        help="Ruta a la base de datos SQLite del catálogo/blueprints",
    )
    ap.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Puerto TCP local (127.0.0.1). Usa 0 para puerto efímero.",
    )
    ap.add_argument(
        "--no-browser",
        action="store_true",
        help="No abrir automáticamente el navegador al iniciar.",
    )
    ap.add_argument(
        "--check-only",
        action="store_true",
        help="Levanta el servidor en 127.0.0.1, verifica salud y termina inmediatamente.",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    db_path = os.path.abspath(args.db)
    if not os.path.exists(db_path):
        print(f"[cli_ui] ERROR: No existe la base de datos en {db_path}", file=sys.stderr)
        return 2

    server = create_server(db_path, host="127.0.0.1", port=args.port)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/"
    print(f"[AutoCarta UI] Servidor local en {url}")
    print(f"[AutoCarta UI] Base de datos: {db_path}")

    if args.check_only:
        server.server_close()
        return 0

    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[AutoCarta UI] Servidor detenido.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
