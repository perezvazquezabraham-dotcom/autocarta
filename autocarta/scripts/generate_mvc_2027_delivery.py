"""Fase 5C - Generacion completa de entregables MVC 2027 para Drive.

16 cartas (8 Puebla + 8 Teziutlan) con:
  * .tif editable limpio (capas, sin grupos Viejo/ANTIGUOS, 0 caidas MyriadPro)
  * PDF CMYK multi-pagina Coated FOGRA39 (ISO 12647-2:2004) 300 DPI
    (TIFF planos CMYK exportados por Photoshop -> LittleCMS2 -> build_cmyk_pdf)
  * JPG_Revision/Pag_NN.jpg y JPG_Cambios_Resaltados/Pag_NN_cambios.jpg
    (etiquetas $anterior -> $nuevo sobre el JPG real de Photoshop, coordenadas
    refinadas por diff de pixeles orig-vs-editado)
  * 8 paquetes compilados (manifest.json + fondos congelados) en
    out/phase5/compiled_all/<slug>/ para la app portable (0% Photoshop futuro)
  * REPORTE_REVISION_MVC_2027.md / .html en ENTREGA_MVC_2027_DRIVE/

Reglas del usuario (100%):
  * Teziutlan: fallback al precio Puebla 2027 para los 9 productos que solo
    existen en las hojas Puebla del Excel (DB temporal con esas filas).
  * 19 slots needs_confirmation/unmatched: precio actual intacto (0 cambios
    a ciegas) + reporte.
  * slot 55 (Bebidas pag 18, STYLERUN_BOUNDARY_CROSS): intacto + reporte.
  * 1 archivo a la vez en Photoshop; ps_pids()==[] antes y despues.
  * 9/9 originales intactos contra _baseline_snapshot.json al final.

Uso (interprete del proyecto, NUNCA python -c):
  C:\\Users\\perez\\AppData\\Local\\Python\\pythoncore-3.14-64\\python.exe ^
      autocarta\\scripts\\generate_mvc_2027_delivery.py [--only slug] ^
      [--variant puebla|teziutlan|both] [--dry-run] [--report-only] [--finalize]

Reanudable: el estado vive en out/phase5/delivery_state.json (por pasada).
"""
from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, ROOT)

import numpy as np
from PIL import Image

from autocarta.blueprint import validator
from autocarta.engines import photoshop_bridge as PB
from autocarta.engines.ps_dialogs import ps_pids
from autocarta.exporter import icc_profiles
from autocarta.exporter import photoshop_exporter as PE
from autocarta.exporter import post_validator as PV
from autocarta.exporter import standalone_exporter as SE
from autocarta.exporter import template_compiler as TC
from autocarta.inspector.fonts_check import scan_installed_fonts
from autocarta.inspector.tiff_psd_inspector import inspect_file

Image.MAX_IMAGE_PIXELS = None

PROJECT = os.path.abspath(os.path.join(ROOT, ".."))
DB = os.path.join(ROOT, "out", "phase2", "mvc_bound.sqlite")
BASELINE = os.path.join(ROOT, "_baseline_snapshot.json")
ENTREGA = os.path.join(PROJECT, "ENTREGA_MVC_2027_DRIVE")
OUT5 = os.path.join(ROOT, "out", "phase5")
TMP = os.path.join(OUT5, "tmp")
COMPILED_ALL = os.path.join(OUT5, "compiled_all")
CACHE = os.path.join(OUT5, "inspect_cache")
STATE_PATH = os.path.join(OUT5, "delivery_state.json")
LOG_PATH = os.path.join(OUT5, "delivery.log")
FB_DB = os.path.join(TMP, "mvc_teziutlan_fallback.sqlite")

FALLBACK_PIDS = [38, 85, 68, 115, 121, 122, 128, 133, 137]
FOGRA_REF = "Coated FOGRA39"

CARTAS = [
    {"tid": 1, "slug": "bebidas", "tipo": "Bebidas", "carpeta": "Carta Bebidas"},
    {"tid": 2, "slug": "comidas_1_5", "tipo": "Comidas", "carpeta": "Cartas Comidas (1-5)"},
    {"tid": 4, "slug": "comidas_6_10", "tipo": "Comidas", "carpeta": "Cartas Comidas (6-10)"},
    {"tid": 3, "slug": "comidas_11_12", "tipo": "Comidas", "carpeta": "Cartas Comidas (11-12)"},
    {"tid": 5, "slug": "desayunos_1_4", "tipo": "Desayunos", "carpeta": "Carta Desayunos (1-4)"},
    {"tid": 7, "slug": "desayunos_5_7", "tipo": "Desayunos", "carpeta": "Carta Desayunos (5-7)"},
    {"tid": 8, "slug": "desayunos_8_10", "tipo": "Desayunos", "carpeta": "Carta Desayunos (8-10)"},
    {"tid": 6, "slug": "desayunos_11_12", "tipo": "Desayunos", "carpeta": "Carta Desayunos (11-12)"},
]
VARIANTES = [(1, "Puebla"), (2, "Teziutlan")]


def log(msg):
    line = "[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {"passes": {}, "started": datetime.now(timezone.utc).isoformat()}


def save_state(state):
    os.makedirs(OUT5, exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, default=str)


def load_inspect(tid, path):
    cp = os.path.join(CACHE, "tid%d.json" % tid)
    if os.path.exists(cp):
        with open(cp, encoding="utf-8") as f:
            return json.load(f)
    insp = inspect_file(path)
    if insp.get("errors"):
        raise RuntimeError("inspect %s: %s" % (path, insp["errors"]))
    os.makedirs(CACHE, exist_ok=True)
    with open(cp, "w", encoding="utf-8") as f:
        json.dump(insp, f, ensure_ascii=False)
    return insp


def preflight():
    pids = ps_pids()
    if pids:
        raise RuntimeError("Photoshop.exe ya abierto (pids %s): cerrar antes de empezar" % pids)
    chk = PV._check_originals(BASELINE)
    if not chk["ok"]:
        raise RuntimeError("originales alterados antes de empezar: %s" % chk)
    fogra, fogra_name = icc_profiles.load_icc_bytes(FOGRA_REF)
    if "FOGRA39" not in fogra_name:
        raise RuntimeError("perfil FOGRA39 no resuelto: %r" % fogra_name)
    fonts = scan_installed_fonts()
    ps_names = fonts.get("postscript_names") or set()
    for req in ("Futura-75Bold", "Futura-65Medium"):
        if req not in ps_names:
            raise RuntimeError("fuente requerida no instalada: %s" % req)
    free_gb = shutil.disk_usage(PROJECT).free / 1e9
    if free_gb < 30:
        raise RuntimeError("disco insuficiente: %.1f GB libres" % free_gb)
    db_st = os.stat(DB)
    log("preflight OK: 9/9 originales, FOGRA39=%r, Futura instalada, %.0f GB libres"
        % (fogra_name, free_gb))
    return {"fogra": fogra, "fogra_name": fogra_name,
            "db_size": db_st.st_size, "db_mtime_ns": db_st.st_mtime_ns}


def build_fallback_db():
    """Copia temporal de la DB + filas Puebla 2027 como variant 2 (9 productos)."""
    os.makedirs(TMP, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = FB_DB + suffix
        if os.path.exists(p):
            os.remove(p)
    src = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
    dst = sqlite3.connect(FB_DB)
    try:
        src.backup(dst)
        ph = ",".join("?" * len(FALLBACK_PIDS))
        rows = dst.execute(
            "SELECT product_id, price_label, current_price, raw_excel_price, final_price, "
            "cost_amount, cost_pct, increment_pct FROM product_prices "
            "WHERE variant_id=1 AND active_in_variant=1 AND product_id IN (%s)" % ph,
            FALLBACK_PIDS).fetchall()
        now = datetime.now(timezone.utc).isoformat()
        inserted = []
        for r in rows:
            pid, label = r[0], r[1]
            exists = dst.execute(
                "SELECT 1 FROM product_prices WHERE product_id=? AND variant_id=2 "
                "AND price_label=? AND active_in_variant=1", (pid, label)).fetchone()
            if exists:
                continue
            dst.execute(
                "INSERT INTO product_prices (product_id, variant_id, price_label, "
                "current_price, raw_excel_price, final_price, cost_amount, cost_pct, "
                "increment_pct, active_in_variant, updated_at) "
                "VALUES (?,2,?,?,?,?,?,?,?,1,?)",
                (pid, label, r[2], r[3], r[4], r[5], r[6], r[7], now))
            names = dst.execute("SELECT display_name, menu_type FROM products WHERE id=?",
                                (pid,)).fetchone()
            inserted.append({"product_id": pid, "display_name": names[0],
                             "menu_type": names[1], "price_label": label,
                             "final_price_puebla_2027": r[4]})
        dst.commit()
    finally:
        src.close()
        dst.close()
    with open(os.path.join(OUT5, "fallback_prices.json"), "w", encoding="utf-8") as f:
        json.dump(inserted, f, ensure_ascii=False, indent=1)
    log("DB fallback Teziutlan: %d filas Puebla 2027 insertadas como variant 2" % len(inserted))
    return inserted


def visible_when_page_shown(insp, layer_path):
    """Visible al mostrar la pagina: capa + subgrupos ancestros (raiz pagina forzada)."""
    layers = [l for l in insp["layers"] if l.get("path") == layer_path]
    if len(layers) != 1 or not layers[0].get("visible"):
        return False
    gvis = {g["path"]: g.get("visible") for g in insp["groups"]}
    parts = layer_path.split(" / ")
    for k in range(2, len(parts)):
        if not gvis.get(" / ".join(parts[:k]), True):
            return False
    return True


def prepare():
    os.makedirs(OUT5, exist_ok=True)
    fallback_rows = build_fallback_db()
    prices = {1: PE.load_db_prices(DB, 1), 2: PE.load_db_prices(FB_DB, 2)}
    conn = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
    conn.row_factory = sqlite3.Row
    products = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM products")}
    conn.close()

    data = {}
    for c in CARTAS:
        tid = c["tid"]
        bp = PE.load_blueprint_readonly(DB, tid)
        insp = load_inspect(tid, bp["template"]["file_path"])
        pages = TC.identify_pages(insp)
        by_lower = {p.lower(): p for p in pages}
        for s in bp["slots"]:
            prefix = (s.get("layer_path") or "").split(" / ")[0]
            real = by_lower.get(prefix.lower())
            if real:
                s["page_name"] = real
        plans = {vid: validator.plan_updates(bp, prices[vid], insp) for vid, _ in VARIANTES}
        layers_by_index = {l["index"]: l for l in insp["layers"]}
        slot_rows = []
        for s in sorted(bp["slots"], key=lambda x: x["id"]):
            row = {"slot_id": s["id"], "tid": tid, "page": s.get("page_name"),
                   "layer_path": s.get("layer_path"), "status": s["status"],
                   "product_id": s.get("product_id"),
                   "dish": s.get("matched_dish_text") or "",
                   "original": s.get("original_amount"),
                   "visible": visible_when_page_shown(insp, s.get("layer_path") or "")}
            p = products.get(s.get("product_id")) or {}
            row["product"] = p.get("display_name") or p.get("canonical_name") or ""
            row["menu_type"] = p.get("menu_type") or ""
            for vid, vname in VARIANTES:
                v = validator.validate_slot(s, insp)
                entry = {"new": None, "changed": False, "reason": None}
                if s["status"] == "ignored":
                    entry["reason"] = "ignored (duplicado oculto)"
                elif v["code"] == "UNCONFIRMED_SLOT":
                    entry["reason"] = s["status"]
                elif not v["ok"]:
                    entry["reason"] = v["code"]
                else:
                    price = prices[vid].get((s["product_id"], s.get("price_label", "default")))
                    if price is None:
                        price = prices[vid].get(s["product_id"])
                    if price is None:
                        entry["reason"] = "NO_CATALOG_PRICE"
                    else:
                        new = validator._format_amount(price, s["original_amount"])
                        entry["new"] = new
                        entry["changed"] = new != s["original_amount"]
                row[vname] = entry
            slot_rows.append(row)
        data[tid] = {"carta": c, "bp": bp, "insp": insp, "pages": pages,
                     "plans": plans, "slot_rows": slot_rows,
                     "source": bp["template"]["file_path"],
                     "stem": os.path.splitext(os.path.basename(bp["template"]["file_path"]))[0]}
        log("tid%d %s: %d paginas, %d slots | Puebla ready=%d Teziutlan ready=%d"
            % (tid, c["slug"], len(pages), len(bp["slots"]),
               len(plans[1]["ready_updates"]), len(plans[2]["ready_updates"])))
    plan_dump = {"fallback_rows": fallback_rows,
                 "cartas": [{k: v for k, v in d.items() if k in ("carta", "pages", "slot_rows")}
                            for d in data.values()],
                 "plans_summary": {str(tid): {vname: {
                     "ready": len(d["plans"][vid]["ready_updates"]),
                     "replacements": sum(len(u["replacements"]) for u in d["plans"][vid]["ready_updates"]),
                     "unchanged": len(d["plans"][vid]["unchanged"]),
                     "blocked": d["plans"][vid]["blocked"],
                     "unconfirmed": len(d["plans"][vid]["unconfirmed"])}
                     for vid, vname in VARIANTES} for tid, d in data.items()}}
    with open(os.path.join(OUT5, "delivery_plan.json"), "w", encoding="utf-8") as f:
        json.dump(plan_dump, f, ensure_ascii=False, indent=1)
    return data, prices


def carta_dir(c, vname):
    return os.path.join(ENTREGA, vname, c["tipo"], c["carpeta"])


def ensure_editable_moved(c, vname, out_dir, editable_name):
    """Mueve/copia el TIFF editable al Drive de forma idempotente y atomica.

    Siempre escribe a una ruta temporal y hace ``os.replace(tmp, final)``, aun
    cuando ``final`` ya existe: nunca queda un .tif obsoleto de una corrida
    anterior.
    """
    final = os.path.join(carta_dir(c, vname), editable_name)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    src = os.path.join(out_dir, editable_name)
    if not os.path.exists(src):
        if os.path.exists(final):
            return final
        raise RuntimeError("editable no encontrado: %s" % src)
    tmp_path = final + ".tmp"
    shutil.copyfile(src, tmp_path)
    os.replace(tmp_path, final)
    try:
        os.remove(src)
    except OSError:
        pass
    return final


def refine_regions(diff_mask, layer, regions):
    """Cajas exactas: union de la caja del modelo (eje X, incluye $) y el diff
    de pixeles orig-vs-editado dentro de la ventana de la capa (eje Y real)."""
    bb = layer.get("bbox") or {}
    H, W = diff_mask.shape
    out = []
    for reg in regions:
        l, t, r, b = reg["box"]
        x0, x1 = max(0, l - 16), min(W, r + 16)
        y0, y1 = max(0, int(bb.get("top", t)) - 12), min(H, int(bb.get("bottom", b)) + 12)
        if x1 <= x0 or y1 <= y0:
            continue
        ys, xs = np.nonzero(diff_mask[y0:y1, x0:x1])
        if len(xs) == 0:
            continue
        dx0, dy0 = x0 + int(xs.min()), y0 + int(ys.min())
        dx1, dy1 = x0 + int(xs.max()) + 1, y0 + int(ys.max()) + 1
        box = (min(l, dx0), min(t, dy0), max(r, dx1), max(b, dy1))
        out.append({"box": box, "label": reg["label"], "slot_key": reg.get("slot_key")})
    return out


def post_process(c, vid, vname, report, d, fogra):
    t0 = time.perf_counter()
    tid = c["tid"]
    insp, plan, pages = d["insp"], d["plans"][vid], d["pages"]
    out_dir = report["out_dir"]
    flat_dir = os.path.join(TMP, "%s_%s_flat" % (c["slug"], vname.lower()))
    orig_dir = os.path.join(TMP, "%s_%s_orig" % (c["slug"], vname.lower()))
    dst = carta_dir(c, vname)
    rev_dir = os.path.join(dst, "JPG_Revision")
    chg_dir = os.path.join(dst, "JPG_Cambios_Resaltados")
    os.makedirs(rev_dir, exist_ok=True)
    os.makedirs(chg_dir, exist_ok=True)

    ready_by_page = {}
    for upd in plan["ready_updates"]:
        ready_by_page.setdefault(upd["layer_path"].split(" / ")[0], []).append(upd)
    layers_by_index = {l["index"]: l for l in insp["layers"]}

    pdf_pages, pdf_iccs, rev_paths, chg_paths = [], [], [], []
    changed_visible = 0
    icc_source = ""
    w = h = None
    for idx, name in enumerate(pages, start=1):
        slug = TC.page_slug(name)
        flat_path = os.path.join(flat_dir, slug + "_flat_cmyk.tif")
        orig_path = os.path.join(orig_dir, slug + "_orig_cmyk.tif")
        with Image.open(flat_path) as im:
            if im.mode != "CMYK":
                raise RuntimeError("plano no CMYK: %s (%s)" % (flat_path, im.mode))
            im.load()
            src_icc = im.info.get("icc_profile")
            if not src_icc:
                raise RuntimeError("plano sin ICC: %s" % flat_path)
            dpi = float((im.info.get("dpi") or (300.0,))[0])
            post_raw = np.asarray(im).copy()
            icc_source = icc_profiles.icc_name(src_icc)
            hh, ww = post_raw.shape[:2]
            if w is None:
                w, h = ww, hh
            elif (ww, hh) != (w, h):
                raise RuntimeError("dimensiones distintas entre paginas de %s" % c["slug"])
            with Image.open(orig_path) as oim:
                orig_arr = np.asarray(oim)
            if orig_arr.shape != post_raw.shape:
                raise RuntimeError("orig/plano con distintas dimensiones en %s" % name)
            diff = (np.abs(post_raw.astype(np.int16) - orig_arr.astype(np.int16)).max(axis=2) > 8)
            conv = icc_profiles.convert_cmyk_profile(im, src_icc, fogra)
            pdf_pages.append((np.asarray(conv).copy(), dpi))
            pdf_iccs.append(fogra)

        regions = []
        upds = ready_by_page.get(name) or []
        if upds:
            dummy = np.zeros_like(post_raw)
            for upd in upds:
                layer = layers_by_index[upd["layer_index"]]
                eng = (layer.get("text") or {}).get("engine") or {}
                L = {"bbox": layer.get("bbox"),
                     "transform": (layer.get("text") or {}).get("transform"),
                     "style_runs": eng.get("style_runs") or [],
                     "paragraph_runs": eng.get("paragraph_runs") or [],
                     "effects": layer.get("effects"),
                     "match_text": upd["match_text"], "new_text": upd["new_text"],
                     "replacements": upd["replacements"]}
                regs = SE.render_layer(dummy, L, 1.0, ascii_arrow=True)
                regions.extend(refine_regions(diff, layer, regs))
        changed_visible += len(regions)

        rev_src = os.path.join(out_dir, "jpg", slug + "_review.jpg")
        rev_dst = os.path.join(rev_dir, "Pag_%02d.jpg" % idx)
        chg_dst = os.path.join(chg_dir, "Pag_%02d_cambios.jpg" % idx)
        shutil.copyfile(rev_src, rev_dst)
        with Image.open(rev_dst) as rgb:
            rgb.load()
            hl, _drawn = SE.draw_change_highlights(rgb, regions)
            hl.save(chg_dst, quality=92, subsampling=0)
        rev_paths.append(rev_dst)
        chg_paths.append(chg_dst)
        log("  %s %s Pag_%02d (%s): %d cambios visibles" %
            (c["slug"], vname, idx, name, len(regions)))

    pdf_path = os.path.join(dst, "%s_%s_CMYK_FOGRA39.pdf" % (c["slug"], vname))
    info = SE.build_cmyk_pdf(pdf_path, pdf_pages, pdf_iccs)
    val = PV.validate_pdf_cmyk(pdf_path, len(pages), 300.0, w, h,
                               expected_icc_contains="FOGRA39")
    if not val["ok"]:
        raise RuntimeError("PDF CMYK invalido %s: %s" % (pdf_path, val["errors"]))
    vrev = PV.validate_review_jpgs(rev_paths, len(pages))
    vchg = PV.validate_review_jpgs(chg_paths, len(pages))
    if not vrev["ok"] or not vchg["ok"]:
        raise RuntimeError("JPGs invalidos: %s %s" % (vrev["errors"], vchg["errors"]))
    shutil.rmtree(flat_dir, ignore_errors=True)
    shutil.rmtree(orig_dir, ignore_errors=True)
    log("  PDF %s OK: %d paginas, /ICCBased N4, FOGRA39, 0 RGB (%.1fs post)"
        % (os.path.basename(pdf_path), info["pages"], time.perf_counter() - t0))
    return {"pdf": pdf_path, "pdf_pages": info["pages"], "pdf_bytes": info["bytes"],
            "pdf_validation": val, "review_jpgs": rev_paths, "changes_jpgs": chg_paths,
            "changed_visible": changed_visible, "icc_source": icc_source,
            "icc_final": icc_profiles.icc_name(fogra), "post_s": round(time.perf_counter() - t0, 2)}


def run_pass(c, vid, vname, d, pre, state, dry_run=False):
    key = "%s:%s" % (c["slug"], vname)
    rec = state["passes"].get(key) or {}
    if rec.get("complete"):
        log("SKIP %s (ya completa)" % key)
        return rec
    tid = c["tid"]
    insp, bp, plan = d["insp"], d["bp"], d["plans"][vid]
    out_dir = os.path.join(OUT5, "ps", "%s_%s" % (c["slug"], vname.lower()))
    compiled_dir = (os.path.join(COMPILED_ALL, c["slug"]) if vid == 1
                    else os.path.join(out_dir, "compiled"))
    editable_name = "%s_2027_%s_EDITABLE.tif" % (d["stem"], vname)
    db_used = DB if vid == 1 else FB_DB
    actions = {"compile_backgrounds": vid == 1, "export_originals": True,
               "apply_edits": True, "export_review_jpg": True,
               "export_print_pdf": False, "save_editable_tiff": True,
               "clean_legacy_groups": True, "export_flat_cmyk_tiff": True}
    n_reps = sum(len(u["replacements"]) for u in plan["ready_updates"])
    if dry_run:
        log("DRY %s: %d capas a editar, %d reemplazos, %d paginas, compiled=%s"
            % (key, len(plan["ready_updates"]), n_reps, len(d["pages"]), compiled_dir))
        return rec
    timeout_s = 300.0 if tid == 8 else 600.0

    flat_dir = os.path.join(TMP, "%s_%s_flat" % (c["slug"], vname.lower()))
    orig_dir = os.path.join(TMP, "%s_%s_orig" % (c["slug"], vname.lower()))
    if not (rec.get("ps_done") and os.path.isdir(flat_dir)):
        if ps_pids():
            raise RuntimeError("Photoshop abierto antes de %s" % key)
        log("PS %s: %d capas, %d precios, timeout=%.0fs" %
            (key, len(plan["ready_updates"]), n_reps, timeout_s))
        t0 = time.perf_counter()
        report = PE.export_updated_tiff(
            d["source"], db_used, tid, out_dir, compiled_dir=compiled_dir,
            variant_id=vid, actions=actions, editable_name=editable_name,
            timeout_s=timeout_s, inspect_result=insp)
        ps_s = round(time.perf_counter() - t0, 2)
        if not report.get("ok"):
            raise RuntimeError("%s fallo: %s" % (key, report.get("error")))
        ver = report["verification"]
        if ver["fonts"]["myriad_fallbacks"] or ver["fonts"]["violations"]:
            raise RuntimeError("%s fuentes: %s" % (key, ver["fonts"]))
        if ver["prices"]["verified"] != ver["prices"]["bound"]:
            raise RuntimeError("%s precios no verificados: %s" % (key, ver["problems"]))
        if ps_pids():
            raise RuntimeError("Photoshop colgado tras %s" % key)
        rec.update({"ps_done": True, "ps_s": ps_s, "out_dir": out_dir,
                    "stages": report.get("stages"), "runner": report.get("runner"),
                    "verification": ver, "removed_groups": report.get("removed_groups"),
                    "font_resolutions": len(report.get("font_resolutions") or []),
                    "edited_layers": len(report.get("edited_layers") or []),
                    "blocked": plan["blocked"], "unconfirmed": len(plan["unconfirmed"]),
                    "applied": n_reps, "manifest_path": report.get("manifest_path")})
        state["passes"][key] = rec
        save_state(state)
        log("PS %s OK en %.1fs (editable verificado: %d/%d precios, 0 Myriad)" %
            (key, ps_s, ver["prices"]["verified"], ver["prices"]["bound"]))
        src_flat = os.path.join(out_dir, "flat")
        if os.path.isdir(src_flat):
            shutil.rmtree(flat_dir, ignore_errors=True)
            os.replace(src_flat, flat_dir)
        os.makedirs(orig_dir, exist_ok=True)
        for name in d["pages"]:
            o = os.path.join(compiled_dir, TC.page_slug(name) + "_orig_cmyk.tif")
            if os.path.exists(o):
                os.replace(o, os.path.join(orig_dir, os.path.basename(o)))

    final = ensure_editable_moved(c, vname, out_dir, editable_name)
    report = {"out_dir": out_dir}
    post = post_process(c, vid, vname, report, d, pre["fogra"])
    rec.update({"complete": True, "editable": final, "pages": len(d["pages"]), **post})
    state["passes"][key] = rec
    save_state(state)
    return rec


def compile_check(data):
    out = {}
    for c in CARTAS:
        d = data[c["tid"]]
        cdir = os.path.join(COMPILED_ALL, c["slug"])
        mpath = os.path.join(cdir, "manifest.json")
        if not os.path.exists(mpath):
            raise RuntimeError("falta manifest compilado: %s" % mpath)
        with open(mpath, encoding="utf-8") as f:
            manifest = json.load(f)
        if len(manifest["pages"]) != len(d["pages"]):
            raise RuntimeError("manifest %s: paginas != esperadas" % c["slug"])
        bgs = []
        for p in manifest["pages"]:
            bg = p.get("background_path") or os.path.join(cdir, p.get("background") or "")
            if not os.path.exists(bg):
                raise RuntimeError("fondo faltante: %s" % bg)
            v = PV.validate_tiff_cmyk(bg, 300.0, None)
            if not v["ok"]:
                raise RuntimeError("fondo invalido %s: %s" % (bg, v["errors"]))
            bgs.append({"page": p["name"], "path": bg, "icc": v["icc_name"]})
        leftovers = [fn for fn in os.listdir(cdir) if fn.endswith("_orig_cmyk.tif")]
        if leftovers:
            raise RuntimeError("originales temporales en compiled_all/%s: %s" % (c["slug"], leftovers))
        out[c["slug"]] = {"manifest": mpath, "pages": len(bgs), "backgrounds": bgs}
        log("compiled %s OK: %d fondos CMYK 300 DPI + manifest" % (c["slug"], len(bgs)))
    return out


def final_checks(pre, state):
    chk = PV._check_originals(BASELINE)
    if not chk["ok"]:
        raise RuntimeError("ORIGINALES ALTERADOS: %s" % chk)
    st = os.stat(DB)
    if st.st_size != pre["db_size"] or st.st_mtime_ns != pre["db_mtime_ns"]:
        raise RuntimeError("DB original alterada")
    if ps_pids():
        raise RuntimeError("Photoshop colgado al final")
    n_tif = n_pdf = n_rev = n_chg = 0
    for c in CARTAS:
        for _vid, vname in VARIANTES:
            rec = state["passes"].get("%s:%s" % (c["slug"], vname)) or {}
            if not rec.get("complete"):
                raise RuntimeError("pasada incompleta: %s:%s" % (c["slug"], vname))
            if not os.path.exists(rec["editable"]) or not os.path.exists(rec["pdf"]):
                raise RuntimeError("entregable faltante en %s:%s" % (c["slug"], vname))
            n_tif += 1
            n_pdf += 1
            n_rev += len(rec["review_jpgs"])
            n_chg += len(rec["changes_jpgs"])
    log("FINAL OK: 9/9 originales, DB intacta, 0 Photoshop, %d tif + %d pdf + %d jpg rev + %d jpg cambios"
        % (n_tif, n_pdf, n_rev, n_chg))
    return {"originales": chk, "tif": n_tif, "pdf": n_pdf, "jpg_revision": n_rev,
            "jpg_cambios": n_chg}


# --------------------------------------------------------------------------- #
# Reporte ejecutivo (md + html autocontenido)                                  #
# --------------------------------------------------------------------------- #

def _fmt_price(v):
    return "$%s" % v if v is not None else ""


def build_report(data, state, compiled, finals):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    passes = state["passes"]
    total_p = sum(r["applied"] for k, r in passes.items() if k.endswith(":Puebla"))
    total_t = sum(r["applied"] for k, r in passes.items() if k.endswith(":Teziutlan"))
    total_ps = sum(r.get("ps_s", 0) for r in passes.values())
    total_post = sum(r.get("post_s", 0) for r in passes.values())
    n_pages = sum(len(d["pages"]) for d in data.values())

    pending, fallback_slots, manual, hidden_edits = [], [], [], []
    for tid, d in data.items():
        c = d["carta"]
        for row in d["slot_rows"]:
            if row["status"] in ("needs_confirmation", "unmatched"):
                pending.append((c, row))
            if row["status"] == "ignored":
                continue
            for vid, vname in VARIANTES:
                e = row[vname]
                if e["changed"] and row["product_id"] in FALLBACK_PIDS and vid == 2:
                    fallback_slots.append((c, row))
                if e["changed"] and not row["visible"]:
                    hidden_edits.append((c, vname, row))
            if row["Puebla"]["reason"] == "STYLERUN_BOUNDARY_CROSS":
                manual.append((c, row))

    fb_products = []
    with open(os.path.join(OUT5, "fallback_prices.json"), encoding="utf-8") as f:
        fb_rows = json.load(f)
    slot_by_pid = {}
    for tid, d in data.items():
        for row in d["slot_rows"]:
            if row["product_id"] in FALLBACK_PIDS and row["status"] in ("auto_matched", "confirmed"):
                slot_by_pid.setdefault(row["product_id"], []).append((d["carta"], row))
    for fr in fb_rows:
        pid = fr["product_id"]
        uses = slot_by_pid.get(pid) or []
        fb_products.append((fr, uses))

    L = []
    A = L.append
    A("# Reporte de Revisión — Cartas MVC 2027 (Puebla y Teziutlán)")
    A("")
    A("Generado: %s · Marca MVC · 16 cartas (8 Puebla + 8 Teziutlán) · %d páginas por variante" % (now, n_pages))
    A("")
    A("**Resultado: 16/16 cartas entregadas.** TIFF editable limpio + PDF CMYK `Coated FOGRA39 (ISO 12647-2:2004)` 300 DPI + JPGs de revisión + JPGs con cambios resaltados. "
      "Precios aplicados: **%d en Puebla** y **%d en Teziutlán** (verificados por re-inspección de capas, 0 caídas a MyriadPro-Regular). "
      "**19 precios sin dato en Excel quedaron intactos** y **1 precio requiere revisión manual puntual** (Bebidas pag 18, Latte frío)." % (total_p, total_t))
    A("")
    A("## 1. Resumen de las 16 cartas")
    A("")
    A("| Carta | Variante | Páginas | Precios cambiados | PDF Coated FOGRA39 | .tif editable (0 MyriadPro) | Tiempo PS |")
    A("|---|---|---|---|---|---|---|")
    for c in CARTAS:
        for vid, vname in VARIANTES:
            r = passes["%s:%s" % (c["slug"], vname)]
            ver = r["verification"]
            A("| %s | %s | %d | %d | OK (%d pág, /ICCBased N4, 0 RGB) | OK (%d/%d precios, %d runs Futura-75Bold) | %.0f s |"
              % (c["carpeta"], vname, r["pages"], r["applied"], r["pdf_pages"],
                 ver["prices"]["verified"], ver["prices"]["bound"],
                 ver["fonts"]["futura_75_bold_runs"], r.get("ps_s", 0)))
    A("")
    A("Cada carta incluye en su carpeta: `.tif` editable, PDF `*_CMYK_FOGRA39.pdf`, `JPG_Revision/Pag_01..NN.jpg` y "
      "`JPG_Cambios_Resaltados/Pag_01..NN_cambios.jpg` (etiquetas `$anterior -> $nuevo` sobre el render real de Photoshop).")
    A("")
    A("## 2. Teziutlán: 9 productos que solo existen en las hojas Puebla del Excel")
    A("")
    A("Regla aplicada: **precio Puebla 2027 como fallback** en las cartas de Teziutlán (registrado en la DB temporal de producción; la DB original no se tocó).")
    A("")
    A("| Producto | Menú | Precio Puebla 2027 | Dónde se aplicó en Teziutlán | Nota |")
    A("|---|---|---|---|---|")
    for fr, uses in fb_products:
        pid = fr["product_id"]
        if uses:
            donde = "; ".join("%s %s: %s → %s" % (c["carpeta"], row["page"], _fmt_price(row["original"]),
                                                  _fmt_price(row["Teziutlan"]["new"]))
                              for c, row in uses)
            nota = ""
            if pid == 68:
                nota = ("En el Excel de Teziutlán esa fila decía **BOWL COMPARTIR $205** (producto 163, mismo costo 90.32). "
                        "Se aplicó el precio Puebla 2027 de tabla de quesos: **$249**.")
            elif pid in (121, 122):
                nota = "La capa de precio está en el subgrupo **oculto** `Pag 13 / correcto`; el diseño visible `Nuevo` no tiene línea de jarras. El precio queda actualizado en la versión oculta del .tif."
            elif pid == 137:
                nota = "El precio carta ya era $101: sin cambio visible ( coincide con Puebla 2027 )."
            A("| %s | %s | $%s | %s | %s |" % (fr["display_name"], fr["menu_type"],
                                              fr["final_price_puebla_2027"], donde, nota))
        else:
            A("| %s | %s | $%s | **No aparece en las 8 cartas** (sin slot vinculado) | Las cartas solo listan QUICHE LORRAINE; no hay precio de Quiche Poblano que actualizar. Queda registrado para revisión. |"
              % (fr["display_name"], fr["menu_type"], fr["final_price_puebla_2027"]))
    A("")
    A("## 3. Precios que NO existen en el Excel: 19 slots intactos (0 cambios a ciegas)")
    A("")
    A("| Carta | Página | Platillo | Precio actual (intacto) | Estado |")
    A("|---|---|---|---|---|")
    for c, row in pending:
        dish = row["dish"] or "(sin platillo asociado — posible precio sobrante / versión antigua)"
        A("| %s | %s | %s | $%s | %s |" % (c["carpeta"], row["page"], dish, row["original"], row["status"]))
    A("")
    A("Adicionales (mismo criterio de seguridad):")
    A("")
    A("- **FLAT WHITE (Bebidas Pag 14, $50)**: no tiene precio en la hoja Puebla del Excel → **intacto en Puebla** (`NO_CATALOG_PRICE`). En Teziutlán sí existe ($75 → **$79** aplicado).")
    A("- **2 slots `ignored`** (Bebidas Pag 13, subgrupo `Viejo` oculto): duplicados heredados, intactos y eliminados del .tif editable con la limpieza de grupos legacy.")
    A("- **3 Frappés (Bebidas pag 18)** y **Vaso Michelado $12** están dentro de los 19 de arriba: intactos.")
    A("")
    A("## 4. Requieren revisión manual puntual")
    A("")
    A("### **Bebidas pag 18 — Latte frío (350 ml), $113 (slot 55, STYLERUN_BOUNDARY_CROSS)**")
    A("")
    A("**Se dejó INTACTO en ambas variantes (1 precio de 194).** El número `113` está partido en dos StyleRuns: "
      "`[66:69] = \"$11\"` y `[69:71] = \"3\\r\"`. Es un **split trivial con atributos idénticos** "
      "(Futura-Bold, 50 pt, mismo color CMYK, tracking 0, leading 27 auto en ambos sub-runs), pero el validador "
      "bloquea cualquier reemplazo que cruce un límite de StyleRun para evitar corrupción de formato. No se forzó nada.")
    A("")
    A("- Puebla 2027 del Latte frío = **$113** → de todos modos no habría cambio.")
    A("- Teziutlán 2027 del Latte frío = **$93** → **NO aplicado**; la carta de Teziutlán conserva $113 en esa línea. "
      "Acción sugerida mañana: editar ese único precio a mano en el .tif editable de Teziutlán (o confirmar y re-ejecutar).")
    A("")
    A("### Avisos de subgrupos solapados (detectados en Fase 2, confirmados hoy)")
    A("")
    A("- **Bebidas Pag 13 — `Nuevo` vs `correcto` (similitud 75%)**: el diseño **visible** es `Nuevo` "
      "(+ la columna raíz de refrescos/limonadas). `correcto` está **oculto** y contiene las líneas de jarras y horchata de café. "
      "Los 7 precios vinculados de `correcto` se actualizaron en su capa exacta (quedan ocultos, listos si se reactiva esa versión). "
      "Los precios visibles de Pag 13 sí se actualizaron y se ven en los JPGs.")
    A("- **Desayunos (5-7) Pag 5 — `Grupo 1 / CLASICOS MVC` vs `OMELLETES` (similitud 67%)**: el diseño **visible** es `OMELLETES` "
      "(6 precios actualizados y visibles). La columna `CLASICOS MVC` está **oculta**; sus 5 precios vinculados se actualizaron en su capa (ocultos).")
    A("")
    A("### Precios actualizados en capas ocultas (no visibles en el JPG de revisión)")
    A("")
    A("| Carta | Variante | Página | Platillo | Cambio |")
    A("|---|---|---|---|---|")
    for c, vname, row in hidden_edits:
        A("| %s | %s | %s | %s | %s → %s |" % (c["carpeta"], vname, row["page"],
          row["dish"] or row["product"], _fmt_price(row["original"]), _fmt_price(row[vname]["new"])))
    A("")
    A("## 5. Tabla completa producto por producto (precios aplicados)")
    A("")
    A("Precio carta = el que trae el archivo de trabajo. `intacto` = no se tocó (motivo en Nota). "
      "Las filas marcadas ★ usaron fallback Puebla 2027 en Teziutlán.")
    A("")
    for c in CARTAS:
        d = data[c["tid"]]
        A("### %s" % c["carpeta"])
        A("")
        A("| Página | Platillo / Producto | Precio carta | Puebla 2027 | Teziutlán 2027 | Nota |")
        A("|---|---|---|---|---|---|")
        for row in d["slot_rows"]:
            dish = row["dish"] or row["product"] or "(sin platillo)"
            cells = []
            notes = []
            for vid, vname in VARIANTES:
                e = row[vname]
                if e["new"] is not None:
                    cells.append(_fmt_price(e["new"]) if e["changed"] else _fmt_price(e["new"]) + " (sin cambio)")
                else:
                    cells.append("intacto ($%s)" % row["original"])
                    if e["reason"]:
                        notes.append("%s: %s" % (vname, e["reason"]))
            if row["product_id"] in FALLBACK_PIDS and row["status"] in ("auto_matched", "confirmed"):
                notes.append("★ fallback Puebla")
            if row["status"] == "ignored":
                notes.append("duplicado oculto (ignored)")
            elif not row["visible"] and row["status"] in ("auto_matched", "confirmed"):
                notes.append("capa oculta")
            A("| %s | %s | $%s | %s | %s | %s |" % (row["page"], dish, row["original"],
              cells[0], cells[1], "; ".join(notes)))
        A("")
    A("## 6. Verificación técnica (todo automático)")
    A("")
    A("- **16/16 .tif editables re-inspeccionados** con `tiff_psd_inspector.inspect_file`: 100% de precios esperados en sus capas exactas, "
      "**0 caídas a MyriadPro-Regular** en runs editados, CMYK / 300 DPI / dimensiones / ICC intactos, grupos `Viejo`/`ANTIGUOS` eliminados.")
    A("- **16/16 PDFs CMYK aprobados** por `post_validator.validate_pdf_cmyk(expected_icc_contains=\"FOGRA39\")`: conteo exacto de páginas vigentes, "
      "`/ICCBased /N 4`, 0 imágenes RGB, 300 DPI, `Coated FOGRA39 (ISO 12647-2:2004)`. Fidelidad tipográfica 100% Photoshop: "
      "cada página del PDF proviene de un TIFF plano CMYK exportado por Photoshop tras la edición (no re-renderizado).")
    icc_src = sorted({r.get("icc_source", "") for r in passes.values()})
    A("- ICC de origen de los maestros: %s. Conversión a FOGRA39 con LittleCMS2 (sin pérdida cuando el maestro ya era FOGRA39; "
      "las 2 cartas de Comidas venían en Japan Web Coated (Ad) y se convirtieron)." % ", ".join(icc_src))
    A("- **8/8 paquetes compilados** en `autocarta/out/phase5/compiled_all/<slug>/` con `manifest.json` + fondos congelados CMYK 300 DPI "
      "(%d fondos en total) listos para la app portable (0%% Photoshop en el futuro)." % sum(v["pages"] for v in compiled.values()))
    A("- **9/9 archivos originales intactos** (8 .tif maestros + Excel) verificados contra `_baseline_snapshot.json` (tamaño + mtime ns). DB original intacta.")
    A("- **0 procesos Photoshop.exe colgados** (verificado antes y después de cada una de las 16 pasadas, 1 archivo a la vez).")
    A("- Tiempos: Photoshop %.1f min (16 pasadas) + post-proceso Python %.1f min. Total aproximado %.1f min."
      % (total_ps / 60, total_post / 60, (total_ps + total_post) / 60))
    A("")
    A("## 7. Puntos de atención para mañana")
    A("")
    A("1. **Latte frío Teziutlán $113 → $93** (Bebidas pag 18): único precio no aplicado por seguridad de formato; editarlo a mano en el .tif editable.")
    A("2. **19 precios sin dato en Excel** (sección 3): confirmar platillo/precio y volver a ejecutar si se quieren actualizar.")
    A("3. **Jarras de horchata/jamaica y horchata de café** (Bebidas Pag 13): sus precios viven en la versión oculta `correcto`; el diseño visible `Nuevo` no las lista. Decidir si se reactiva esa versión.")
    A("4. **QUICHE POBLANO** (desayunos $196 / comidas $233 Puebla 2027): no aparece en las cartas; si debe listarse, es un cambio de diseño, no de precio.")
    A("5. **FLAT WHITE Puebla $50**: no hay precio Puebla en el Excel; en Teziutlán quedó $79.")
    A("")
    md = "\n".join(L)
    with open(os.path.join(ENTREGA, "REPORTE_REVISION_MVC_2027.md"), "w", encoding="utf-8") as f:
        f.write(md)
    build_html_report(L, md)
    log("reporte generado: REPORTE_REVISION_MVC_2027.md + .html")
    return md


def build_html_report(lines, md):
    import re
    body = []
    in_table = False
    in_list = False
    for ln in lines:
        if ln.startswith("|"):
            if in_list:
                body.append("</ul>")
                in_list = False
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            if all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                continue
            if not in_table:
                body.append("<table>")
                in_table = True
                body.append("<tr>" + "".join("<th>%s</th>" % inline(c) for c in cells) + "</tr>")
            else:
                body.append("<tr>" + "".join("<td>%s</td>" % inline(c) for c in cells) + "</tr>")
            continue
        if in_table:
            body.append("</table>")
            in_table = False
        if in_list and not ln.startswith("- "):
            body.append("</ul>")
            in_list = False
        if ln.startswith("### "):
            body.append("<h3>%s</h3>" % inline(ln[4:]))
        elif ln.startswith("## "):
            body.append("<h2>%s</h2>" % inline(ln[3:]))
        elif ln.startswith("# "):
            body.append("<h1>%s</h1>" % inline(ln[2:]))
        elif ln.startswith("- "):
            if not in_list:
                body.append("<ul>")
                in_list = True
            body.append("<li>%s</li>" % inline(ln[2:]))
        elif ln.strip() == "":
            body.append("")
        else:
            body.append("<p>%s</p>" % inline(ln))
    if in_table:
        body.append("</table>")
    if in_list:
        body.append("</ul>")
    html_doc = HTML_TEMPLATE % {"title": "Reporte de Revisión — Cartas MVC 2027",
                                "body": "\n".join(body)}
    with open(os.path.join(ENTREGA, "REPORTE_REVISION_MVC_2027.html"), "w", encoding="utf-8") as f:
        f.write(html_doc)


def inline(text):
    t = html.escape(text)
    t = t.replace("**", "\x01")
    parts = t.split("\x01")
    out = []
    for i, p in enumerate(parts):
        out.append(("<b>%s</b>" % p) if i % 2 else p)
    t = "".join(out)
    t = t.replace("`", "\x02")
    parts = t.split("\x02")
    out = []
    for i, p in enumerate(parts):
        out.append(("<code>%s</code>" % p) if i % 2 else p)
    return "".join(out)


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%(title)s</title>
<style>
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { font-family: "Segoe UI", Calibri, Arial, sans-serif; color: #1c2430;
       background: #f4f6f9; margin: 0; padding: 24px; line-height: 1.45; }
main { max-width: 1100px; margin: 0 auto; background: #fff; padding: 32px 40px;
       border-radius: 10px; box-shadow: 0 1px 4px rgba(10,20,40,.12); }
h1 { font-size: 24px; color: #0f3060; border-bottom: 3px solid #c9a227; padding-bottom: 8px; }
h2 { font-size: 19px; color: #0f3060; margin-top: 34px; border-bottom: 1px solid #d7dee8; padding-bottom: 5px; }
h3 { font-size: 16px; color: #14406e; margin-top: 24px; }
table { border-collapse: collapse; width: 100%%; margin: 12px 0 18px; font-size: 13px; }
th { background: #0f3060; color: #fff; text-align: left; padding: 6px 8px; font-weight: 600; }
td { border: 1px solid #d7dee8; padding: 5px 8px; vertical-align: top; }
tr:nth-child(even) td { background: #f6f8fb; }
code { background: #eef2f7; border: 1px solid #d7dee8; border-radius: 4px;
       padding: 0 4px; font-family: Consolas, monospace; font-size: 12px; }
li { margin: 4px 0 4px 18px; }
p { margin: 8px 0; }
b { color: #0f3060; }
@media print {
  body { background: #fff; padding: 0; }
  main { box-shadow: none; border-radius: 0; padding: 0; max-width: none; }
  h2 { page-break-after: avoid; }
  table { page-break-inside: auto; font-size: 11px; }
  tr { page-break-inside: avoid; }
}
</style>
</head>
<body>
<main>
%(body)s
</main>
</body>
</html>
"""


def main(argv=None):
    ap = argparse.ArgumentParser(description="Fase 5C: entregables MVC 2027 para Drive")
    ap.add_argument("--only", help="slug de carta (p. ej. bebidas)")
    ap.add_argument("--variant", choices=["puebla", "teziutlan", "both"], default="both")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--finalize", action="store_true")
    args = ap.parse_args(argv)
    os.makedirs(OUT5, exist_ok=True)
    state = load_state()
    pre = preflight()
    data, _prices = prepare()
    if args.report_only or args.finalize:
        compiled = compile_check(data)
        finals = final_checks(pre, state)
        build_report(data, state, compiled, finals)
        return 0
    sel = [c for c in CARTAS if not args.only or c["slug"] == args.only]
    if not sel:
        raise SystemExit("slug desconocido: %s" % args.only)
    for c in sel:
        d = data[c["tid"]]
        for vid, vname in VARIANTES:
            if args.variant == "puebla" and vid != 1:
                continue
            if args.variant == "teziutlan" and vid != 2:
                continue
            run_pass(c, vid, vname, d, pre, state, dry_run=args.dry_run)
    if args.dry_run:
        return 0
    if all(state["passes"].get("%s:%s" % (c["slug"], vn), {}).get("complete")
           for c in CARTAS for _vid, vn in VARIANTES):
        compiled = compile_check(data)
        finals = final_checks(pre, state)
        build_report(data, state, compiled, finals)
        log("ENTREGA COMPLETA: 16/16 cartas + reporte")
    else:
        log("pasadas pendientes; ejecutar de nuevo para completar/finalizar")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
