"""CLI: python -m autocarta.cli_inspect <ruta_archivo_o_carpeta> --out-dir <dir>

Genera phase0_inventory.json (detalle completo) y phase0_summary.md (resumen en
espanol). Solo lectura: nunca modifica los archivos de datos originales.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from .inspector import inspect_file
from .inspector.fonts_check import check_fonts, scan_installed_fonts
from .inspector.tiff_psd_inspector import peak_memory_mb

_EXTS = {".tif", ".tiff", ".psd", ".psb"}
_SKIP_DIRS = {"autocarta", ".venv", "__pycache__", ".git", "out", "node_modules"}


def collect_files(path: str) -> list:
    path = os.path.abspath(path)
    if os.path.isfile(path):
        return [path]
    files = []
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for fn in filenames:
            if os.path.splitext(fn)[1].lower() in _EXTS:
                files.append(os.path.join(dirpath, fn))
    return sorted(files)


def _fmt_color(c):
    if not c:
        return "?"
    sp = c.get("space", "?")
    vals = c.get("Values")
    if vals is not None:
        return "%s Type=%s Values=%s" % (sp, c.get("Type"), vals)
    if sp == "CMYK":
        return "CMYK C=%s M=%s Y=%s K=%s" % (c.get("C"), c.get("M"), c.get("Y"), c.get("K"))
    return sp


def _effects_line(effects):
    if not effects:
        return "sin efectos"
    parts = []
    for e in effects.get("effects", []):
        state = "ON" if e.get("enabled") else "off"
        parts.append("%s[%s]" % (e["name"], state))
    master = effects.get("masterFXSwitch")
    return "masterFX=%s %s" % (master, ", ".join(parts) if parts else "(vacio)")


def build_summary(results: list, fonts_report: dict, total_seconds: float,
                  peak_mb: float, out_dir: str) -> str:
    L = []
    A = L.append
    A("# Fase 0 - Inventario tecnico de cartas (Hito 0.1)")
    A("")
    A("Inspector de solo lectura para Layered TIFF / PSD / PSB. Ningun archivo original fue modificado.")
    A("")
    A("## Metricas globales")
    A("")
    A("- Archivos procesados: **%d**" % len(results))
    ok = sum(1 for r in results if not r.get("errors"))
    A("- Sin errores: **%d / %d**" % (ok, len(results)))
    A("- Tiempo total de analisis: **%.2f s**" % total_seconds)
    A("- Pico de memoria del proceso: **%.1f MB** (no se cargan pixeles en RAM)" % peak_mb)
    total_bytes = sum(r.get("size_bytes", 0) for r in results)
    skipped = sum(r.get("channel_bytes_skipped", 0) for r in results)
    A("- Tamano total de archivos: **%.2f GB**" % (total_bytes / 1e9))
    A("- Bytes de canales de imagen saltados (seek): **%.2f GB**" % (skipped / 1e9))
    A("")

    A("## Estructura por archivo")
    A("")
    for r in results:
        A("### %s" % r["filename"])
        A("")
        A("- Formato: %s | Endian TIFF: %s | Dimensiones: %s x %s px" % (
            r.get("format"), r.get("tiff_endian", "-"), r.get("width"), r.get("height")))
        A("- Modo de color: **%s** | Bits/muestra: %s | Samples/pixel: %s" % (
            r.get("color_mode"), r.get("bits_per_sample"), r.get("samples_per_pixel")))
        A("- DPI: **%s** (X=%s, Y=%s, unidad=%s)" % (
            r.get("dpi"), r.get("x_resolution"), r.get("y_resolution"), r.get("resolution_unit")))
        A("- Perfil ICC: **%s** (%s bytes)" % (r.get("icc_profile_name"), r.get("icc_profile_bytes")))
        A("- Software: %s" % r.get("software"))
        A("- Capas: %d | Capas de texto: %d | Grupos: %d" % (
            r.get("layer_count", 0), r.get("text_layer_count", 0), len(r.get("groups", []))))
        A("- Tiempo: %.3f s | Canales saltados: %.1f MB" % (
            r.get("stats", {}).get("seconds", 0), r.get("channel_bytes_skipped", 0) / 1e6))
        if r.get("errors"):
            A("- ERRORES: %s" % r["errors"])
        if r.get("warnings"):
            A("- Avisos: %s" % r["warnings"])
        vis = [g for g in r.get("groups", []) if g.get("visible")]
        hid = [g for g in r.get("groups", []) if not g.get("visible")]
        A("- Grupos visibles (%d): %s" % (len(vis), ", ".join(g["path"] for g in vis) or "-"))
        A("- Grupos ocultos (%d): %s" % (len(hid), ", ".join(g["path"] for g in hid) or "-"))
        tl_vis = sum(1 for t in r.get("text_layers", []) if t.get("visible"))
        tl_hid = sum(1 for t in r.get("text_layers", []) if not t.get("visible"))
        A("- Capas de texto visibles: %d | ocultas: %d" % (tl_vis, tl_hid))
        A("")

    A("## Fuentes (instaladas vs faltantes en Windows)")
    A("")
    A("- Fuentes instaladas detectadas en el sistema: %d" % fonts_report.get("installed_font_count", 0))
    A("- Usadas en las cartas e INSTALADAS (%d): %s" % (
        len(fonts_report["installed"]), ", ".join(fonts_report["installed"]) or "-"))
    A("- Usadas en las cartas y FALTANTES (%d): %s" % (
        len(fonts_report["missing"]), ", ".join(fonts_report["missing"]) or "-"))
    A("")
    A("| Fuente usada | Estado | Coincidencia | Via |")
    A("|---|---|---|---|")
    for name, d in fonts_report["details"].items():
        A("| %s | %s | %s | %s |" % (
            name, "INSTALADA" if d["installed"] else "FALTA",
            d.get("matched_name") or "-", d.get("matched_by") or "-"))
    A("")

    A("## Efectos de capa en texto y grupos padre")
    A("")
    eff_counter = {}
    text_with_effects = 0
    for r in results:
        for t in r.get("text_layers", []):
            ef = t.get("effects")
            if ef and ef.get("effects"):
                text_with_effects += 1
                for e in ef["effects"]:
                    if e.get("enabled"):
                        eff_counter[e["name"]] = eff_counter.get(e["name"], 0) + 1
    A("- Capas de texto con efectos habilitados: %d" % text_with_effects)
    A("- Efectos habilitados en texto (conteo): %s" % (
        ", ".join("%s=%d" % kv for kv in sorted(eff_counter.items())) or "-"))
    A("")
    A("Ejemplos de efectos en capas de texto:")
    shown = 0
    for r in results:
        for t in r.get("text_layers", []):
            if t.get("effects") and t["effects"].get("effects") and shown < 6:
                A("- `%s` -> %s" % (t["name"][:50], _effects_line(t["effects"])))
                shown += 1
    A("")
    A("Efectos en grupos padre que contienen texto:")
    gshown = 0
    for r in results:
        for g in r.get("groups", []):
            if g.get("effects") and g["effects"].get("effects") and gshown < 8:
                A("- `%s` -> %s" % (g["path"], _effects_line(g["effects"])))
                gshown += 1
    if gshown == 0:
        A("- (ningun grupo padre tiene efectos de capa; en estas cartas los efectos")
        A("  viven en las capas de texto/figura individuales, no en los grupos)")
    A("")
    legacy = sum(1 for r in results for t in r.get("text_layers", []) if t.get("effects_legacy"))
    A("- Capas de texto con efectos legacy `lrFX` (ademas de `lfx2`): %d" % legacy)
    A("")

    A("## Smart Objects / archivos enlazados")
    A("")
    ext_all = []
    emb_all = []
    for r in results:
        for so in r.get("smart_objects", []):
            if so.get("linked"):
                ext_all.append((r["filename"], so))
            elif so.get("embedded"):
                emb_all.append((r["filename"], so))
    A("- Smart Objects ENLAZADOS (externos): **%d**" % len(ext_all))
    for fn, so in ext_all:
        A("  - [%s] capa `%s` (visible=%s) -> **%s**" % (
            fn, so["layer_name"], so["visible"], so.get("linked_filename")))
        if so.get("linked_full_path"):
            A("    - ruta: %s" % so["linked_full_path"])
    A("- Smart Objects EMBEBIDOS: **%d**" % len(emb_all))
    emb_names = {}
    for fn, so in emb_all:
        nm = so.get("linked_filename") or "(sin nombre)"
        emb_names[nm] = emb_names.get(nm, 0) + 1
    for nm, c in sorted(emb_names.items()):
        A("  - %s (x%d)" % (nm, c))
    A("")

    A("## Ejemplos reales de texto con precios y multiples StyleRuns")
    A("")
    examples = 0
    for r in results:
        for t in r.get("text_layers", []):
            eng = t["text"].get("engine") or {}
            runs = eng.get("style_runs", [])
            prices = eng.get("price_tokens", [])
            if prices and len(runs) >= 2 and examples < 4:
                examples += 1
                A("### Ejemplo %d - %s (`%s`)" % (examples, r["filename"], t["name"][:50]))
                A("")
                A("- Ruta: %s | visible=%s" % (t.get("path"), t["visible"]))
                txt = t["text"]["text"].replace("\r", "\\r").replace("\n", "\\n")
                A("- Texto: `%s`" % txt[:200])
                A("- Tokens de precio: %s" % ", ".join(
                    "`%s`[%d:%d]" % (p["text"], p["start"], p["end"]) for p in prices[:10]))
                A("- StyleRuns (%d):" % len(runs))
                A("")
                A("| # | [start:end] | subcadena | fuente | tam | color | tracking |")
                A("|---|---|---|---|---|---|---|")
                for sr in runs[:12]:
                    sub = sr["substring"].replace("\r", "\\r").replace("\n", "\\n").replace("|", "/")
                    A("| %d | [%d:%d] | `%s` | %s | %s | %s | %s |" % (
                        sr["index"], sr["start"], sr["end"], sub[:40],
                        sr.get("font_name"), sr.get("font_size"),
                        _fmt_color(sr.get("fill_color")), sr.get("tracking")))
                A("")
    if examples == 0:
        A("(no se encontraron ejemplos con precios y multiples runs)")
        A("")

    A("## Anomalias y casos borde detectados")
    A("")
    iccs = {}
    for r in results:
        ic = r.get("icc_profile_name") or "(sin ICC)"
        iccs.setdefault(ic, []).append(r["filename"])
    if len(iccs) > 1:
        A("- Perfiles ICC DISTINTOS entre archivos (no todos son Coated FOGRA39):")
        for ic, fns in iccs.items():
            A("  - %s -> %d archivo(s)" % (ic, len(fns)))
    A("- Quirk de byte-order: ImageSourceData con FourCC invertidos ('MIB8') y framing")
    A("  little-endian, pero descriptores de texto TySh en big-endian (Photoshop CC 2019).")
    A("- FillColor de texto: Type=2 con arrays de 5 componentes; se conservan Type y Values")
    A("  exactos (p. ej. [1.0, 0.0817, 0.07419, 0.1499, 0.0]).")
    A("- La regex de precios tambien captura numeros sueltos (p. ej. volumenes '355 ml');")
    A("  los precios monetarios reales llevan prefijo '$' o '+'.")
    if fonts_report["missing"]:
        A("- Fuentes faltantes: %s." % ", ".join(fonts_report["missing"]))
        A("  'AdobeInvisFont' es la fuente invisible de Adobe (ausencia esperada);")
        A("  'MyriadPro-Regular' no esta instalada (se usa en saltos de linea de precios).")
    A("- 'Futura-Bold' figura instalada via familia+peso: el sistema tiene 'Futura-75Bold'")
    A("  (nomenclatura de fundicion distinta al nombre PostScript de Adobe).")
    hid_total = sum(1 for r in results for g in r.get("groups", []) if not g.get("visible"))
    A("- %d grupos/paginas OCULTOS en total (p. ej. 'Viejo', 'ANTIGUOS', paginas no vigentes);" % hid_total)
    A("  el motor de actualizacion debe decidir si tambien actualiza el contenido oculto.")
    A("")

    A("## Notas tecnicas")
    A("")
    A("- Los TIFF de MVC usan ImageSourceData (tag 37724) con FourCC invertidos y framing")
    A("  little-endian; los descriptores de texto TySh van en big-endian. El inspector detecta")
    A("  y parsea cada region en su endian correcto (ver `isd_reversed_fourcc`).")
    A("- Los datos de canal de cada capa se saltan por seek usando `channel_data_length`;")
    A("  solo se leen encabezados, metadatos, texto, efectos y enlaces.")
    A("")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Inspector de solo lectura TIFF/PSD/PSB (Fase 0)")
    ap.add_argument("path", help="archivo o carpeta a inspeccionar")
    ap.add_argument("--out-dir", default=None, help="directorio de salida (default: ./out)")
    args = ap.parse_args(argv)

    files = collect_files(args.path)
    if not files:
        print("No se encontraron archivos .tif/.tiff/.psd/.psb en %s" % args.path)
        return 1
    out_dir = os.path.abspath(args.out_dir or os.path.join(os.getcwd(), "out"))
    os.makedirs(out_dir, exist_ok=True)

    print("Inspeccionando %d archivo(s)..." % len(files))
    results = []
    t0 = time.perf_counter()
    for p in files:
        r = inspect_file(p)
        results.append(r)
        print("  [%s] %s | capas=%d texto=%d grupos=%d | %.3fs | err=%s" % (
            r.get("format"), r["filename"], r.get("layer_count", 0),
            r.get("text_layer_count", 0), len(r.get("groups", [])),
            r.get("stats", {}).get("seconds", 0), r.get("errors") or "no"))
    total_seconds = time.perf_counter() - t0

    used = {}
    for r in results:
        for nm, c in r.get("fonts_used", {}).items():
            used[nm] = used.get(nm, 0) + c
    installed = scan_installed_fonts()
    fonts_report = check_fonts(used, installed)
    peak_mb = peak_memory_mb()

    inventory = {
        "phase": "0.1",
        "generated_by": "autocarta.cli_inspect",
        "total_seconds": round(total_seconds, 3),
        "peak_memory_mb": round(peak_mb, 2),
        "file_count": len(results),
        "files_ok": sum(1 for r in results if not r.get("errors")),
        "fonts": fonts_report,
        "files": results,
    }
    json_path = os.path.join(out_dir, "phase0_inventory.json")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(inventory, fh, ensure_ascii=False, indent=1, default=str)
    md = build_summary(results, fonts_report, total_seconds, peak_mb, out_dir)
    md_path = os.path.join(out_dir, "phase0_summary.md")
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(md)

    print("")
    print("Total: %.2f s | pico memoria: %.1f MB | OK %d/%d" % (
        total_seconds, peak_mb, inventory["files_ok"], len(results)))
    print("Fuentes instaladas: %s" % ", ".join(fonts_report["installed"]))
    print("Fuentes faltantes: %s" % ", ".join(fonts_report["missing"]))
    print("Inventario: %s" % json_path)
    print("Resumen:    %s" % md_path)
    return 0 if inventory["files_ok"] == len(results) else 2


if __name__ == "__main__":
    sys.exit(main())
