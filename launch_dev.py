"""Lanzador de desarrollo sin consola usando el runtime PSF (pywebview 6.2)."""
import os
import sys

REPO = os.path.dirname(os.path.abspath(__file__))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from autocarta.desktop_main import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
