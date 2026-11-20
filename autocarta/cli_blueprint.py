"""CLI de Fase 2: build / validate / confirm de blueprints de precio.

Ejemplos:
  python -m autocarta.cli_blueprint build --inventory out/phase0_inventory.json \
      --db out/phase2/mvc_bound.sqlite --brand MVC --variant Puebla --out-dir out/phase2
  python -m autocarta.cli_blueprint validate --db out/phase2/mvc_bound.sqlite \
      --inventory out/phase0_inventory.json --out out/phase2/validation_report.json
  python -m autocarta.cli_blueprint confirm --db out/phase2/mvc_bound.sqlite \
      --slot-id 12 --product-id 76
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

from .blueprint import (BlueprintStore, build_file_blueprint, load_catalog,
                        validate_blueprint_against_document)

_MENU_HINTS = (("bebida", "bebidas"), ("comida", "comidas"), ("desayuno", "desayunos"))


def _menu_type(file_entry: dict) -> str:
    hay = (file_entry.get("file") or "").lower()
    for hint, menu in _MENU_HINTS:
        if hint in hay:
            return menu
    return "comidas"


def _load_inventory(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _template_meta(file_entry: dict, brand_id: int, variant_id: int, menu: str) -> dict:
    return {
        "brand_id": brand_id, "variant_id": variant_id, "menu_type": menu,
        "name": file_entry.get("filename"), "file_path": file_entry.get("file"),
        "metadata_json": {
            "width": file_entry.get("width"), "height": file_entry.get("height"),
            "dpi": file_entry.get("dpi"), "color_mode": file_entry.get("color_mode"),
            "icc_profile_name": file_entry.get("icc_profile_name"),
            "size_bytes": file_entry.get("size_bytes"),
            "layer_count": file_entry.get("layer_count"),
            "text_layer_count": file_entry.get("text_layer_count"),
            "page_groups": sorted({g.get("name") for g in file_entry.get("groups") or []
                                   if (g.get("name") or "").lower().startswith("pag")}),
        },
    }


def cmd_build(args) -> int:
    inv = _load_inventory(args.inventory)
    if not os.path.exists(args.db):
        catalog_src = args.catalog
        if catalog_src is None:
            guess = os.path.join(os.path.dirname(os.path.abspath(args.inventory)),
                                 "phase1", "mvc_catalog.sqlite")
            catalog_src = guess if os.path.exists(guess) else None
        if catalog_src and os.path.exists(catalog_src):
            os.makedirs(os.path.dirname(os.path.abspath(args.db)), exist_ok=True)
            shutil.copyfile(catalog_src, args.db)
            print(f"[build] catalogo copiado: {catalog_src} -> {args.db}")
        else:
            print("[build] ERROR: --db no existe y no hay catalogo que copiar "
                  "(usa --catalog)", file=sys.stderr)
            return 2
    catalog = load_catalog(args.db, args.brand, args.variant)
    store = BlueprintStore(args.db)
    os.makedirs(args.out_dir, exist_ok=True)
    report = ["# Fase 2 - Reporte de emparejamiento (100% determinista, 0% IA)", "",
              f"Marca: {args.brand} | Variante: {args.variant} | "
              f"ignore_legacy={not args.include_legacy}", ""]
    table = ["| Archivo | Precios | Auto | Confirm | Needs conf. | Unmatched | Ignored | % auto | % auto (en Excel) |",
             "|---|---|---|---|---|---|---|---|---|"]
    details, all_slots = [], []
    val_rows = []
    totals = {"total": 0, "auto_matched": 0, "needs_confirmation": 0,
              "unmatched": 0, "ignored": 0, "in_excel": 0, "auto_in_excel": 0}
    template_ids = []
    for fe in inv.get("files", []):
        menu = _menu_type(fe)
        bp = build_file_blueprint(fe, catalog, menu,
                                  ignore_legacy=not args.include_legacy)
        tid = store.save_blueprint(_template_meta(fe, catalog["brand_id"],
                                                  catalog["variant_id"], menu),
                                   bp["slots"])
        template_ids.append(tid)
        st = bp["stats"]
        for k in totals:
            totals[k] += st.get(k, 0)
        all_slots.extend(bp["slots"])
        table.append(f"| {fe.get('filename')} | {st['active']} | {st['auto_matched']} | "
                     f"{st['confirmed']} | {st['needs_confirmation']} | {st['unmatched']} | "
                     f"{st['ignored']} | {st['pct_auto_total']}% | {st['pct_auto_excel']}% |")
        details.append(_file_detail(fe, bp, st))
        vrep = validate_blueprint_against_document({"slots": bp["slots"]}, fe)
        val_rows.append((fe.get("filename"), vrep))
    active = totals["total"] - totals["ignored"]
    auto = totals["auto_matched"]
    pct = round(100.0 * auto / active, 2) if active else 0.0
    pct_excel = round(100.0 * totals["auto_in_excel"] / totals["in_excel"], 2) \
        if totals["in_excel"] else 0.0
    report += [f"## Totales globales ({len(template_ids)} archivos)", "",
               f"- Slots activos: **{active}** (ignorados: {totals['ignored']})",
               f"- auto_matched: **{auto}** ({pct}% del total vigente)",
               f"- needs_confirmation: {totals['needs_confirmation']} | "
               f"unmatched: {totals['unmatched']}",
               f"- Precios con producto en el Excel (proxy: candidato >= 0.60 o vinculado): "
               f"**{totals['in_excel']}** -> auto **{totals['auto_in_excel']}** "
               f"(**{pct_excel}%**)", ""]
    report += ["## Tabla por archivo", ""] + table + [""]
    report += ["## Validacion de seguridad (documento intacto)", "",
               "Solo `auto_matched`/`confirmed` son elegibles; cualquier desfase bloquea el slot.", ""]
    for fname, vrep in val_rows:
        report.append(f"- {fname}: {vrep['valid']} validos, {len(vrep['blocked'])} bloqueados, "
                      f"{len(vrep['unconfirmed'])} sin confirmar")
        for b in vrep["blocked"]:
            report.append(f"  - BLOCKED slot {b['slot_id']}: `{b['code']}` — {b['detail']}")
    report += ["", "Detalle completo: `validation_report.json` (CLI `validate`).", ""]
    report += details
    md_path = os.path.join(args.out_dir, "phase2_matching_report.md")
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(report))
    json_path = os.path.join(args.out_dir, "mvc_blueprints.json")
    store.export_blueprint_json(json_path, template_ids)
    store.close()
    print(f"[build] {len(template_ids)} blueprints, {active} slots activos, "
          f"{auto} auto ({pct}% total / {pct_excel}% en Excel)")
    print(f"[build] {json_path}")
    print(f"[build] {md_path}")
    return 0


def _file_detail(fe: dict, bp: dict, st: dict) -> str:
    out = [f"## {fe.get('filename')}", "",
           f"- menu_type inferido: {_menu_type(fe)} | capas legacy omitidas: "
           f"{len(bp['legacy_skipped'])}"]
    if bp["legacy_skipped"]:
        out.append("  - " + "\n  - ".join(bp["legacy_skipped"]))
    for w in bp["warnings"]:
        out.append(f"- AVISO: {w}")
    out += ["", "### Casos needs_confirmation / unmatched", ""]
    cases = [s for s in bp["slots"] if s["status"] in ("needs_confirmation", "unmatched")]
    if not cases:
        out.append("(ninguno)")
    for s in cases:
        cands = "; ".join(
            f"{c['canonical_name']} [{c['menu_type']}/{c['section'] or '-'}] "
            f"{c['confidence']:.2f} ({c['price_signal']})"
            for c in s["candidates_json"][:3]) or "sin candidatos"
        out.append(f"- `{s['slot_key']}` p.{s['page_name']} capa `{s['layer_path']}` "
                   f"linea {s['line_index']}: **{s['original_token']}** "
                   f"platillo={s['matched_dish_text'] or '(sin platillo)'} -> "
                   f"**{s['status']}** (conf {s['confidence']:.2f}). "
                   f"{s.get('unmatched_reason') or ''} Top: {cands}")
    out += ["", "### Muestra de emparejamientos automaticos", ""]
    autos = [s for s in bp["slots"] if s["status"] == "auto_matched"]
    focus = [s for s in autos if s["page_name"] in ("Pag 3", "Pag 10")] or autos[:8]
    for s in focus[:14]:
        out.append(f"- p.{s['page_name']} `{s['matched_dish_text']}` "
                   f"{s['original_token']} -> product_id={s['product_id']} "
                   f"({s['candidates_json'][0]['canonical_name'] if s['candidates_json'] else '?'}) "
                   f"conf={s['confidence']:.2f} {'inline' if s['is_inline'] else 'columna/bloque'}")
    inline = [s for s in bp["slots"] if s["is_inline"]]
    if inline:
        out += ["", "### Extraccion inline (precio en el mismo renglon que el platillo)", ""]
        for s in inline:
            out.append(f"- p.{s['page_name']} `{s['matched_dish_text']}` "
                       f"{s['original_token']} (span [{s['token_start']}:{s['token_end']}], "
                       f"numero [{s['amount_start']}:{s['amount_end']}]) -> "
                       f"{s['status']} conf={s['confidence']:.2f}")
    out.append("")
    return "\n".join(out)


def cmd_validate(args) -> int:
    inv = _load_inventory(args.inventory)
    by_file = {fe.get("file"): fe for fe in inv.get("files", [])}
    store = BlueprintStore(args.db)
    reports = []
    for t in store.list_templates():
        bp = store.load_blueprint(t["id"])
        fe = by_file.get(t["file_path"])
        if fe is None:
            reports.append({"template_id": t["id"], "file": t["file_path"],
                            "error": "archivo no presente en el inventario"})
            continue
        reports.append(validate_blueprint_against_document(bp, fe))
    store.close()
    summary = {"templates": len(reports),
               "valid": sum(r.get("valid", 0) for r in reports),
               "blocked": sum(len(r.get("blocked", [])) for r in reports),
               "unconfirmed": sum(len(r.get("unconfirmed", [])) for r in reports),
               "reports": reports}
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=1)
    print(f"[validate] {summary['valid']} slots validos, {summary['blocked']} bloqueados, "
          f"{summary['unconfirmed']} sin confirmar -> {args.out}")
    return 0


def cmd_confirm(args) -> int:
    store = BlueprintStore(args.db)
    slot = store.confirm_slot(args.slot_id, args.product_id, args.price_label)
    store.close()
    print(f"[confirm] slot {slot['id']} ({slot['slot_key']}) -> "
          f"product_id={slot['product_id']} label={slot['price_label']} "
          f"status={slot['status']}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="autocarta.cli_blueprint")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="construye blueprints desde el inventario Fase 0")
    b.add_argument("--inventory", required=True)
    b.add_argument("--db", required=True)
    b.add_argument("--brand", required=True)
    b.add_argument("--variant", required=True)
    b.add_argument("--out-dir", required=True)
    b.add_argument("--catalog", default=None,
                   help="catalogo Fase 1 a copiar si --db no existe")
    b.add_argument("--include-legacy", action="store_true",
                   help="no filtrar grupos Viejo/ANTIGUOS (por defecto se ignoran)")
    b.set_defaults(fn=cmd_build)
    v = sub.add_parser("validate", help="valida blueprints contra el inventario real")
    v.add_argument("--db", required=True)
    v.add_argument("--inventory", required=True)
    v.add_argument("--out", required=True)
    v.set_defaults(fn=cmd_validate)
    c = sub.add_parser("confirm", help="confirmacion manual de un slot")
    c.add_argument("--db", required=True)
    c.add_argument("--slot-id", type=int, required=True)
    c.add_argument("--product-id", type=int, required=True)
    c.add_argument("--price-label", default="default")
    c.set_defaults(fn=cmd_confirm)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
