"""Retirado: el portable comercial se construye con ``build_portable_psf.py``."""
from __future__ import annotations

import sys


def main() -> int:
    print(
        "ERROR: este empaquetador fue retirado y no genera AutoCarta.exe. "
        "Usa autocarta/scripts/build_portable_psf.py para construir el portable "
        "con Python Embeddable oficial firmado por PSF y Edge WebView2.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
