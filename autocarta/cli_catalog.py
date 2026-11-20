"""CLI del catálogo de precios (Fase 1).

Uso:
    python -m autocarta.cli_catalog import <xlsx> --db <db> --brand MVC [--preview]
        [--out-report <md/json> ...] [--rounding <regla>]
    python -m autocarta.cli_catalog bulk --db <db> [--brand MVC] [--variant Puebla]
        [--menu comidas] [--section SOPAS] [--ids 1 2 3] (--percent 5 | --fixed 10)
        [--dry-run] [--rounding <regla>]
    python -m autocarta.cli_catalog rollback --db <db> --batch-id <id>
    python -m autocarta.cli_catalog export-summary --db <db> --out <json/md>
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from .db.repository import CatalogRepository
from .excel.importer import apply_import, preview_import
from .pricing import DEFAULT_RULE, RULES


def _write_report(report, path: str):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if path.lower().endswith(".json"):
        text = json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
    else:
        text = report.to_markdown()
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(f"Reporte escrito: {path}")


def _cmd_import(args) -> int:
    t0 = time.perf_counter()
    if args.preview:
        report = preview_import(args.xlsx, args.db, brand=args.brand,
                                rounding_rule=args.rounding)
    else:
        report = apply_import(args.xlsx, args.db, brand=args.brand,
                              rounding_rule=args.rounding)
    elapsed = time.perf_counter() - t0
    print(f"{'PREVIEW' if args.preview else 'Import aplicado'} en {elapsed:.3f} s "
          f"(regla: {report.rounding_rule})")
    for sheet, n in report.sheet_counts.items():
        print(f"  {sheet}: {n} productos")
    counts = report.counts()
    print(f"Total: {sum(report.sheet_counts.values())} productos | "
          + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    if report.batch_id is not None:
        print(f"Batch: {report.batch_id}")
    for path in args.out_report or []:
        _write_report(report, path)
    return 0


def _cmd_bulk(args) -> int:
    if args.percent is None and args.fixed is None:
        print("error: especifica --percent o --fixed", file=sys.stderr)
        return 2
    filter_spec = {k: v for k, v in (("brand", args.brand), ("variant", args.variant),
                                     ("menu", args.menu), ("section", args.section),
                                     ("ids", args.ids)) if v is not None}
    repo = CatalogRepository(args.db)
    try:
        if args.percent is not None:
            report = repo.bulk_adjust_percent(filter_spec, args.percent,
                                              rounding_rule=args.rounding, dry_run=args.dry_run)
        else:
            report = repo.bulk_adjust_fixed(filter_spec, args.fixed,
                                            rounding_rule=args.rounding, dry_run=args.dry_run)
    finally:
        repo.close()
    mode = "DRY-RUN" if args.dry_run else "APLICADO"
    print(f"Ajuste masivo ({mode}): {report['changed']} cambios de {report['matched']} filtrados")
    for c in report["changes"]:
        print(f"  [{c['variant']}/{c['menu']}] {c['name']}: {c['old_price']} -> {c['new_price']}")
    if report["batch_id"] is not None:
        print(f"Batch: {report['batch_id']}")
    return 0


def _cmd_rollback(args) -> int:
    repo = CatalogRepository(args.db)
    try:
        rb_id = repo.rollback_batch(args.batch_id)
    finally:
        repo.close()
    print(f"Batch {args.batch_id} revertido atómicamente (batch de rollback: {rb_id})")
    return 0


def _summary_markdown(summary: dict) -> str:
    lines = ["# Resumen del catálogo", ""]
    t = summary["totals"]
    lines.append(f"- Productos: {t['products']} | Precios: {t['prices']} "
                 f"(activos: {t['active_prices']}) | Batches: {t['batches']}")
    lines.append("")
    lines.append("| Marca | Variante | Carta | Productos | Activos | Mín | Máx | Promedio |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for r in summary["per_menu"]:
        avg = f"{r['avg_price']:.2f}" if r["avg_price"] is not None else "—"
        mn = f"{r['min_price']:g}" if r["min_price"] is not None else "—"
        mx = f"{r['max_price']:g}" if r["max_price"] is not None else "—"
        lines.append(f"| {r['brand']} | {r['variant']} | {r['menu_type']} | {r['total_products']} "
                     f"| {r['active_products']} | {mn} | {mx} | {avg} |")
    lines.append("")
    lines.append("## Batches")
    lines.append("")
    lines.append("| id | tipo | descripción | cambios | revertido |")
    lines.append("|---|---|---|---|---|")
    for b in summary["batches"]:
        rb = b["rolled_back_at"] or "—"
        lines.append(f"| {b['id']} | {b['source_type']} | {b['description']} "
                     f"| {b['changes']} | {rb} |")
    lines.append("")
    return "\n".join(lines)


def _cmd_export_summary(args) -> int:
    repo = CatalogRepository(args.db)
    try:
        summary = repo.export_summary()
    finally:
        repo.close()
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    if args.out.lower().endswith(".md"):
        text = _summary_markdown(summary)
    else:
        text = json.dumps(summary, ensure_ascii=False, indent=2)
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(text)
    t = summary["totals"]
    print(f"Resumen escrito: {args.out} "
          f"({t['products']} productos, {t['active_prices']} precios activos, {t['batches']} batches)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autocarta.cli_catalog",
                                     description="Catálogo local de precios (Fase 1)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("import", help="Importar Excel de precios")
    p.add_argument("xlsx")
    p.add_argument("--db", required=True)
    p.add_argument("--brand", default="MVC")
    p.add_argument("--preview", action="store_true", help="solo lectura, no escribe en la BD")
    p.add_argument("--out-report", action="append", default=None,
                   help="archivo de salida .md o .json (repetible)")
    p.add_argument("--rounding", default=None, choices=list(RULES))
    p.set_defaults(func=_cmd_import)

    p = sub.add_parser("bulk", help="Ajuste masivo de precios (+%% o +$)")
    p.add_argument("--db", required=True)
    p.add_argument("--brand", default=None)
    p.add_argument("--variant", default=None)
    p.add_argument("--menu", default=None)
    p.add_argument("--section", default=None)
    p.add_argument("--ids", nargs="+", type=int, default=None)
    p.add_argument("--percent", type=float, default=None)
    p.add_argument("--fixed", type=float, default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--rounding", default=DEFAULT_RULE, choices=list(RULES))
    p.set_defaults(func=_cmd_bulk)

    p = sub.add_parser("rollback", help="Revertir un batch atómicamente")
    p.add_argument("--db", required=True)
    p.add_argument("--batch-id", type=int, required=True)
    p.set_defaults(func=_cmd_rollback)

    p = sub.add_parser("export-summary", help="Exportar resumen del catálogo")
    p.add_argument("--db", required=True)
    p.add_argument("--out", required=True)
    p.set_defaults(func=_cmd_export_summary)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
