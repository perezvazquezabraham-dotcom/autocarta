"""CLI unificado de exportacion Fase 3/4 (0% Photoshop para la via rapida).

Subcomandos:
  export-fast        Exporta JPGs + JPGs de cambios + PDF CMYK multi-pagina +
                     TIFFs CMYK desde un manifest.json compilado y la DB de
                     precios, con validacion automatica post-exportacion.
  export-photoshop   Corrida real con Photoshop: compila fondos, aplica
                     reemplazos validados, reviews y TIFF editable certificado.
  compile            Solo compila los fondos congelados CMYK + manifest.json
                     de una plantilla (requiere Photoshop).
  rescan             Re-escanea una plantilla preservando confirmaciones
                     manuales e ignorados (solo lectura del maestro).
  validate           Valida un export_report.json ya generado con
                     post_validator (conteo de paginas, CMYK, ICC, DPI).

Ejemplos:
  python -m autocarta.cli_export export-fast \
      --manifest out/phase3/compiled/comidas_1_5/manifest.json \
      --db out/phase2/mvc_bound.sqlite --out-dir out/phase4b/comidas_1_5_fast \
      --icc FOGRA39 --highlight-changes
  python -m autocarta.cli_export rescan --db out/phase2/mvc_bound.sqlite --template-id 2
  python -m autocarta.cli_export validate \
      --report out/phase4b/comidas_1_5_fast/comidas_1_5_export_report.json \
      --expected-pages 5 --icc FOGRA39
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=1, default=str))


def _check_cli_license(db_path: str | None) -> dict | None:
    from . import licensing
    ws = None
    if db_path:
        abs_db = os.path.abspath(str(db_path))
        if os.path.basename(os.path.dirname(abs_db)).lower() == "data":
            ws = os.path.dirname(os.path.dirname(abs_db))
    if licensing.is_license_required(ws) and not licensing.get_license_status(ws).get("active"):
        return {"ok": False, "license_required": True,
                "error": "AutoCarta requiere una licencia activa para exportar por CLI."}
    return None


def cmd_export_fast(args) -> int:
    blocked = _check_cli_license(args.db)
    if blocked is not None:
        _print_json(blocked)
        return 2
    from .exporter import standalone_exporter as SE
    from .exporter import post_validator as PV
    target = None if args.icc == "original" else args.icc
    opts = SE.ExportOptions(
        target_icc_profile=target,
        highlight_changes=args.highlight_changes,
        export_print_pdf=not args.no_pdf,
        export_flat_tiff=not args.no_tiff,
        ascii_arrow=True)
    rep = SE.export_from_manifest(args.manifest, args.db, args.out_dir, opts)
    expected_icc = None if args.icc == "original" else args.icc
    val = PV.validate_export_bundle(rep, rep.pages, expected_icc_contains=expected_icc)
    val_path = os.path.join(rep.out_dir, rep.slug + "_validation.json")
    with open(val_path, "w", encoding="utf-8") as f:
        json.dump(val, f, ensure_ascii=False, indent=1)
    _print_json({
        "ok": bool(rep.ok and val["ok"]),
        "command": "export-fast",
        "pages": rep.pages,
        "prices_changed": rep.prices_changed,
        "prices_skipped": rep.prices_skipped,
        "icc_source": rep.icc_source,
        "icc_final": rep.icc_final,
        "total_s": rep.total_s,
        "timings": rep.timings,
        "out_dir": rep.out_dir,
        "report": os.path.join(rep.out_dir, rep.slug + "_export_report.json"),
        "validation": {"ok": val["ok"], "errors": val["errors"], "path": val_path},
    })
    return 0 if rep.ok and val["ok"] else 1


def cmd_export_photoshop(args) -> int:
    blocked = _check_cli_license(args.db)
    if blocked is not None:
        _print_json(blocked)
        return 2
    from .blueprint.store import BlueprintStore
    from .exporter.photoshop_exporter import export_updated_tiff
    store = BlueprintStore(args.db)
    try:
        template = store.load_blueprint(args.template_id)["template"]
    finally:
        store.close()
    report = export_updated_tiff(
        template["file_path"], args.db, args.template_id, args.out_dir,
        compiled_dir=args.compile_dir,
        actions={"clean_legacy_groups": bool(args.clean_legacy)})
    summary = {k: report.get(k) for k in
               ("ok", "error", "out_dir", "compiled_dir", "manifest_path",
                "job_layers", "ready_updates", "stages", "edited_layers")}
    if report.get("verification"):
        summary["prices"] = {k: report["verification"]["prices"][k]
                             for k in ("bound", "verified", "changed", "unchanged")}
    _print_json(summary)
    return 0 if report.get("ok") else 1


def cmd_compile(args) -> int:
    blocked = _check_cli_license(args.db)
    if blocked is not None:
        _print_json(blocked)
        return 2
    from .blueprint.store import BlueprintStore
    from .exporter import template_compiler as TC
    store = BlueprintStore(args.db)
    try:
        bp = store.load_blueprint(args.template_id)
    finally:
        store.close()
    res = TC.compile_template_with_photoshop(
        bp["template"]["file_path"], bp, args.out_dir)
    _print_json({"ok": True, "command": "compile",
                 "template_id": args.template_id,
                 "manifest_path": res["manifest_path"],
                 "compiled_pages": res["ps_result"].get("compiled_pages"),
                 "out_dir": os.path.abspath(args.out_dir)})
    return 0


def cmd_rescan(args) -> int:
    from .blueprint.rescan import rescan_template
    res = rescan_template(args.db, args.template_id, source_path=args.source)
    _print_json(res)
    return 0 if res.get("ok") else 1


def cmd_validate(args) -> int:
    from .exporter import post_validator as PV
    with open(args.report, encoding="utf-8") as f:
        report = json.load(f)
    res = PV.validate_export_bundle(report, args.expected_pages,
                                    expected_icc_contains=args.icc)
    _print_json({"ok": res["ok"], "command": "validate",
                 "report": os.path.abspath(args.report),
                 "expected_pages": args.expected_pages,
                 "checks": [{"check": c["check"], "ok": c["ok"]} for c in res["checks"]],
                 "errors": res["errors"]})
    return 0 if res["ok"] else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="autocarta.cli_export",
        description="CLI unificado de exportacion y re-escaneo (Fase 3/4)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("export-fast", help="exportacion rapida sin Photoshop desde manifest.json")
    p.add_argument("--manifest", required=True, help="manifest.json compilado (o job plano heredado)")
    p.add_argument("--db", required=True, help="SQLite con catalogo y precios (mvc_bound.sqlite)")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--icc", choices=("FOGRA39", "original"), default="FOGRA39",
                   help="perfil destino: FOGRA39 (default, imprenta) u original del maestro")
    p.add_argument("--highlight-changes", action="store_true",
                   help="genera JPGs _cambios con recuadros y etiquetas $old -> $new")
    p.add_argument("--no-pdf", action="store_true", help="omite el PDF CMYK multi-pagina")
    p.add_argument("--no-tiff", action="store_true", help="omite los TIFFs CMYK por pagina")
    p.set_defaults(fn=cmd_export_fast)

    p = sub.add_parser("export-photoshop", help="corrida real con Photoshop (compila+edita+certifica)")
    p.add_argument("--db", required=True)
    p.add_argument("--template-id", type=int, required=True)
    p.add_argument("--out-dir", required=True)
    p.add_argument("--compile-dir", default=None,
                   help="directorio de fondos compilados (default: <out-dir>/compiled)")
    p.add_argument("--clean-legacy", action="store_true",
                   help="elimina grupos Viejo/ANTIGUOS en la copia editable")
    p.set_defaults(fn=cmd_export_photoshop)

    p = sub.add_parser("compile", help="compila fondos CMYK + manifest.json (requiere Photoshop)")
    p.add_argument("--db", required=True)
    p.add_argument("--template-id", type=int, required=True)
    p.add_argument("--out-dir", required=True)
    p.set_defaults(fn=cmd_compile)

    p = sub.add_parser("rescan", help="re-escaneo preservando confirmaciones manuales")
    p.add_argument("--db", required=True)
    p.add_argument("--template-id", type=int, required=True)
    p.add_argument("--source", default=None, help="ruta alternativa del maestro (default: file_path)")
    p.set_defaults(fn=cmd_rescan)

    p = sub.add_parser("validate", help="valida un export_report.json con post_validator")
    p.add_argument("--report", required=True)
    p.add_argument("--expected-pages", type=int, required=True)
    p.add_argument("--icc", default=None, help="nombre ICC esperado (p. ej. FOGRA39)")
    p.set_defaults(fn=cmd_validate)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
