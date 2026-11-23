"""Generador PRIVADO de claves offline de AutoCarta (NO se incluye en el .zip portable).

Uso rápido:
    # Generar banco completo listo para subir a Google Drive (.txt):
    python autocarta/scripts/keygen_private.py --bank "F:\\Descargas\\Documentos\\03-Auto-Carta\\CLAVES_AUTOCARTA_PRIVADO.txt"

    # Generar claves puntuales:
    python autocarta/scripts/keygen_private.py --tier EVAL --days 15 --count 5
    python autocarta/scripts/keygen_private.py --tier FULL --days 365 --count 3
    python autocarta/scripts/keygen_private.py --tier PERM --count 2
"""
from __future__ import annotations

import argparse
import datetime
import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from autocarta import licensing


def write_default_bank(out_path: str) -> str:
    today = datetime.date.today()
    sections = [
        ("PRUEBA RÁPIDA — 7 DÍAS (para demos o amigos)", "EVAL", 7, 10),
        ("PRUEBA EXTENDIDA — 15 DÍAS", "EVAL", 15, 10),
        ("EVALUACIÓN / MES — 30 DÍAS", "FULL", 30, 10),
        ("TRIMESTRAL — 90 DÍAS", "FULL", 90, 5),
        ("ANUAL — 365 DÍAS", "FULL", 365, 5),
        ("PERMANENTE — SIN VENCIMIENTO (uso interno / confianza)", "PERM", None, 3),
    ]
    lines = [
        "======================================================================",
        "  AUTOCARTA — BANCO PRIVADO DE CLAVES DE ACTIVACIÓN (OFFLINE)",
        f"  Generado el: {today.isoformat()}",
        "  CONFIDENCIAL: sube este .txt a tu Drive privado; NO lo incluyas en el .zip",
        "======================================================================",
        "",
        "Cómo entregar una clave desde tu celular / Drive:",
        "  1. Copia una clave sin marcar [ ] de la vigencia que quieras.",
        "  2. Mándasela por WhatsApp junto con AutoCarta_Limpio_Desde0.zip.",
        "  3. Marca [x] con el nombre de la persona y fecha para llevar control.",
        "",
    ]
    seen: set[str] = set()
    for title, tier, days, count in sections:
        if tier == "PERM":
            exp_note = "Sin fecha de vencimiento"
        else:
            exp_date = (today + datetime.timedelta(days=days)).isoformat()
            exp_note = f"Vence el {exp_date}"
        lines.append(f"--- {title} ({exp_note}) ---")
        for i in range(1, count + 1):
            while True:
                k = licensing.generate_key(tier=tier, days=days, today=today)
                if k not in seen:
                    seen.add(k)
                    break
            lines.append(f"  [ ] {i:02d}. {k}   | Asignada a: ")
        lines.append("")

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    return out_path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Generador privado de claves offline AutoCarta")
    ap.add_argument("--bank", default=None, help="Ruta del .txt para generar el banco completo de claves")
    ap.add_argument("--tier", choices=("EVAL", "FULL", "PERM"), default="EVAL")
    ap.add_argument("--days", type=int, default=15)
    ap.add_argument("--count", type=int, default=5)
    args = ap.parse_args(argv)

    if args.bank:
        p = write_default_bank(args.bank)
        print(f"Banco generado: {p}")
        return 0

    for _ in range(max(1, args.count)):
        print(licensing.generate_key(tier=args.tier, days=args.days))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
