"""Visor HTML de inspección humana de exportes (dev-only).

Genera ``VISUAL_REVIEW.html`` con la carta real (Carta Hospitales-CPR
Impares de la copia local ``01_AUTOCARTA_APP``) exportada en una copia
desechable temporal en 4 escenarios —Original, +59 %, +90 % y +100 %—
para que el diseñador compare página por página, haga zoom y marque
«se ve bien» / «tiene detalle». Jamás toca la app local ni los maestros:
todo el trabajo ocurre dentro de ``IsolatedWorkspace`` (temporal).
"""
from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import sqlite3
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path

try:  # ejecución como paquete (-m tools.empirical_eval.gallery)
    from .cases import find_local_app_dir, resolve_real_app_targets
    from .schema import REPO_ROOT, atomic_write_json, atomic_write_text, rel_path
except ImportError:  # respaldo ejecutando el archivo suelto
    from tools.empirical_eval.cases import find_local_app_dir, resolve_real_app_targets
    from tools.empirical_eval.schema import (
        REPO_ROOT,
        atomic_write_json,
        atomic_write_text,
        rel_path,
    )

DEFAULT_OUT_DIR = REPO_ROOT / "out" / "empirical_eval" / "visual_review"


# --------------------------------------------------------------------------- #
# Utilidades pequeñas                                                          #
# --------------------------------------------------------------------------- #
def _fmt_price(value) -> str:
    try:
        dec = Decimal(str(value).strip().replace("$", "").replace(",", ""))
    except (InvalidOperation, ValueError, AttributeError):
        return "$%s" % value
    if dec == dec.to_integral_value():
        return "$%d" % int(dec)
    text = format(dec.normalize(), "f")
    return "$%s" % text


def _page_number(name: str, idx: int) -> int:
    m = re.search(r"(\d+)\s*$", str(name or ""))
    return int(m.group(1)) if m else idx + 1


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", str(text or "").casefold()).strip("_")
    return cleaned or "carta"


def _scenario_key(percent: int) -> str:
    return "original" if percent == 0 else "mas%d" % percent


def _scenario_label(percent: int) -> str:
    return "Original" if percent == 0 else "+%d %%" % percent


def _pick_target(source: Path) -> dict:
    targets = resolve_real_app_targets(source)
    if not targets:
        raise RuntimeError("la copia local no tiene plantillas legibles")
    for target in targets:
        blob = " ".join(
            str(target.get(k) or "")
            for k in ("template_name", "name", "manifest_path", "brand_code")
        ).casefold()
        if "hospitales" in blob:
            return target
    for target in targets:
        if target.get("manifest_path"):
            return target
    return targets[0]


def _resolve_manifest_path(source: Path, target: dict) -> Path:
    """``manifest.json`` real en ``compiled/`` (el ``rel_path`` de la plantilla
    puede apuntar al TIF maestro, que existe junto a la app)."""
    raw = target.get("manifest_path")
    if raw:
        candidate = Path(str(raw))
        if candidate.is_file() and candidate.suffix.casefold() == ".json":
            return candidate
    template_id = target.get("template_id")
    compiled = source / "compiled"
    hits = sorted(compiled.rglob("manifest.json")) if compiled.is_dir() else []
    for path in hits:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if template_id is not None and (data.get("template") or {}).get("id") == template_id:
            return path
    if hits:
        return hits[0]
    raise FileNotFoundError("no se encontró manifest.json compilado en la copia local")


def _variant_code(db_path: Path, variant_id) -> str:
    if variant_id is None:
        return ""
    conn = sqlite3.connect("file:%s?mode=ro" % db_path.resolve().as_posix(), uri=True)
    try:
        row = conn.execute(
            "SELECT code FROM variants WHERE id=?", (int(variant_id),)
        ).fetchone()
        return str(row[0]) if row else ""
    finally:
        conn.close()


def _norm_label(value) -> str:
    return " ".join(str(value or "").casefold().split())


def _price_page_map(
    db_path: Path, product_page: dict[int, str], section_to_key: dict[str, str]
) -> dict[int, str]:
    """product_price_id -> clave de página.

    Vía principal: ``products.section`` (guarda «Pag N»); respaldo: slots.
    (Los ``product_id`` de slots y de precios no siempre coinciden.)
    """
    conn = sqlite3.connect("file:%s?mode=ro" % db_path.resolve().as_posix(), uri=True)
    try:
        mapping: dict[int, str] = {}
        for r in conn.execute(
            "SELECT pp.id, pp.product_id, p.section FROM product_prices pp"
            " JOIN products p ON p.id = pp.product_id"
        ):
            key = section_to_key.get(_norm_label(r[2])) or product_page.get(int(r[1]))
            if key:
                mapping[int(r[0])] = key
        return mapping
    finally:
        conn.close()


def _product_page_map(manifest: dict, page_keys: dict[str, str]) -> dict[int, str]:
    """product_id -> clave de página, según los slots del manifest."""
    mapping: dict[int, str] = {}
    for page in manifest.get("pages") or []:
        key = page_keys.get(str(page.get("name") or "")) or _slugify(
            str(page.get("slug") or page.get("name") or ""))
        for layer in page.get("price_layers") or []:
            for slot in layer.get("slots") or []:
                pid = slot.get("product_id")
                if pid is not None:
                    mapping.setdefault(int(pid), key)
    return mapping


def _overflow_counts(result: dict, price_to_page: dict[int, str]) -> tuple[dict[str, int], dict[str, int]]:
    """(avisos, bloqueantes) por clave de página desde ``detect_catalog_overflows``."""
    overflow: dict[str, int] = {}
    blocking: dict[str, int] = {}
    for item in result.get("items") or []:
        if not isinstance(item, dict):
            continue
        ppid = item.get("product_price_id") or item.get("price_id")
        page_key = price_to_page.get(int(ppid)) if ppid is not None else None
        if page_key is None:
            continue
        overflow[page_key] = overflow.get(page_key, 0) + 1
        is_blocking = bool(
            item.get("blocking") or item.get("is_blocking")
            or str(item.get("severity") or "").casefold() == "error"
        )
        if is_blocking:
            blocking[page_key] = blocking.get(page_key, 0) + 1
    return overflow, blocking


# --------------------------------------------------------------------------- #
# Generación de escenarios                                                    #
# --------------------------------------------------------------------------- #
def generate_stress_gallery(
    out_dir: Path | None = None,
    percents: tuple[int, ...] = (59, 90, 100),
    max_pages: int = 7,
    app_dir: Path | None = None,
) -> dict:
    """Exporta Hospitales (Original y cada % ) y genera el visor HTML."""
    started = time.perf_counter()
    out = Path(out_dir) if out_dir is not None else DEFAULT_OUT_DIR
    img_dir = out / "img"
    img_dir.mkdir(parents=True, exist_ok=True)

    source = find_local_app_dir(Path(app_dir) if app_dir else None)
    if source is None:
        raise FileNotFoundError(
            "No se encontró la copia local de la app (01_AUTOCARTA_APP); "
            "pasa app_dir explícito para generar el visor.")
    target = _pick_target(source)
    src_manifest = _resolve_manifest_path(source, target)
    manifest = json.loads(src_manifest.read_text(encoding="utf-8-sig"))
    slug = _slugify(re.sub(r"_t\d+$", "", src_manifest.parent.name))
    compiled_slug = src_manifest.parent.name
    brand_code = str(target.get("brand_code") or "")
    variant_code = _variant_code(
        source / "data" / "autocarta.sqlite", target.get("variant_id"))
    template_id = target.get("template_id")

    pages_src = (manifest.get("pages") or [])[:max(1, int(max_pages))]
    pages_info: list[dict] = []
    page_keys: dict[str, str] = {}
    for idx, page in enumerate(pages_src):
        name = str(page.get("name") or ("Pag %d" % (idx + 1)))
        key = _slugify(str(page.get("slug") or name))
        page_keys[name] = key
        pages_info.append(
            {"key": key, "name": name, "number": _page_number(name, idx)})
    if not pages_info:
        raise RuntimeError("el manifest de Hospitales no tiene páginas")

    scenario_percents = [0] + [int(p) for p in percents if int(p) != 0]
    scenarios = [
        {"key": _scenario_key(p), "label": _scenario_label(p), "percent": p}
        for p in scenario_percents
    ]
    # page_key -> scenario_key -> metadata de la tarjeta
    cards: dict[str, dict[str, dict]] = {
        pg["key"]: {} for pg in pages_info
    }
    scenario_totals: dict[str, dict] = {}

    from tools.qa_harness.bridge_harness import IsolatedWorkspace

    with IsolatedWorkspace(str(source), compiled_slugs=[compiled_slug],
                           worker_name="stress_gallery") as ws:
        ws_dir = Path(ws)
        ws_db = ws_dir / "data" / "autocarta.sqlite"
        ws_compiled = ws_dir / "compiled" / compiled_slug
        ws_manifest = ws_compiled / "manifest.json"
        pristine_db = ws_db.read_bytes()
        product_page = _product_page_map(manifest, page_keys)
        section_to_key = {_norm_label(pg["name"]): pg["key"] for pg in pages_info}
        price_to_page = _price_page_map(ws_db, product_page, section_to_key)

        export_manifest_path = ws_manifest
        if len(manifest.get("pages") or []) > len(pages_info):
            pruned = dict(manifest)
            pruned["pages"] = pages_src
            export_manifest_path = ws_compiled / "manifest_gallery.json"
            atomic_write_json(export_manifest_path, pruned)

        from autocarta.db.repository import CatalogRepository
        from autocarta.exporter.standalone_exporter import (
            ExportOptions,
            export_from_manifest,
        )

        opts = ExportOptions(
            export_review_jpg=True, highlight_changes=False,
            export_print_pdf=False, export_flat_tiff=False,
            write_report_json=False)

        for scen in scenarios:
            percent = scen["percent"]
            skey = scen["key"]
            print("[gallery] escenario %s …" % scen["label"], flush=True)
            ws_db.write_bytes(pristine_db)  # cada escenario parte del original

            changed_by_page: dict[str, list[str]] = {
                pg["key"]: [] for pg in pages_info}
            changed_total = 0
            if percent != 0:
                repo = CatalogRepository(str(ws_db))
                try:
                    report_adj = repo.bulk_adjust_percent(
                        {"brand": brand_code, "variant": variant_code}, percent)
                finally:
                    repo.close()
                changed_total = int(report_adj.get("changed") or 0)
                for change in report_adj.get("changes") or []:
                    page_key = section_to_key.get(
                        _norm_label(change.get("section"))) or price_to_page.get(
                        int(change.get("product_price_id") or -1))
                    if page_key in changed_by_page:
                        sample = "%s → %s" % (
                            _fmt_price(change.get("old_price")),
                            _fmt_price(change.get("new_price")))
                        changed_by_page[page_key].append(sample)

            overflow_total = 0
            blocking_total = 0
            overflow_by_page: dict[str, int] = {}
            blocking_by_page: dict[str, int] = {}
            try:
                from autocarta.overflow_check import detect_catalog_overflows

                ovf = detect_catalog_overflows(
                    str(ws_db), brand_code, variant_code,
                    template_ids=[int(template_id)] if template_id else None,
                    compiled_root=str(ws_dir / "compiled"))
                overflow_total = int(ovf.get("overflow_count") or 0)
                blocking_total = int(ovf.get("blocking_overflow_count") or 0)
                overflow_by_page, blocking_by_page = _overflow_counts(
                    ovf, price_to_page)
            except Exception as exc:  # el visor sigue; el aviso queda en el resumen
                print("[gallery] aviso: desborde no medido en %s (%s)"
                      % (scen["label"], exc), flush=True)

            exp_out = ws_dir / "exports" / skey
            exp_out.mkdir(parents=True, exist_ok=True)
            report = export_from_manifest(
                str(export_manifest_path), str(ws_db), str(exp_out), opts)
            files = report.to_dict().get("files") or []
            jpg_by_num: dict[int, dict] = {}
            jpg_ordered: list[Path] = []
            for entry in files:
                if not isinstance(entry, dict) or entry.get("type") != "review_jpg":
                    continue
                path = Path(str(entry.get("path") or ""))
                if path.is_file():
                    jpg_ordered.append(path)
                    if entry.get("page") is not None:
                        jpg_by_num[int(entry["page"])] = entry

            for idx, pg in enumerate(pages_info):
                entry = jpg_by_num.get(pg["number"])
                src_img = Path(str(entry["path"])) if entry else (
                    jpg_ordered[idx] if idx < len(jpg_ordered) else None)
                if src_img is None or not src_img.is_file():
                    cards[pg["key"]][skey] = {
                        "img": "", "changed": len(changed_by_page[pg["key"]]),
                        "overflow": overflow_by_page.get(pg["key"], 0),
                        "blocking": blocking_by_page.get(pg["key"], 0),
                        "samples": changed_by_page[pg["key"]][:3],
                        "width": 0, "height": 0,
                    }
                    continue
                dest = img_dir / ("%s_%s_%s.jpg" % (slug, skey, pg["key"]))
                shutil.copy2(src_img, dest)
                cards[pg["key"]][skey] = {
                    "img": "img/%s" % dest.name,
                    "changed": len(changed_by_page[pg["key"]]),
                    "overflow": overflow_by_page.get(pg["key"], 0),
                    "blocking": blocking_by_page.get(pg["key"], 0),
                    "samples": changed_by_page[pg["key"]][:3],
                    "width": int((entry or {}).get("width_px") or 0),
                    "height": int((entry or {}).get("height_px") or 0),
                }
            scenario_totals[skey] = {
                "label": scen["label"], "percent": percent,
                "changed": changed_total,
                "overflow": overflow_total, "blocking": blocking_total,
                "export_ok": bool(getattr(report, "ok", False)),
                "warnings": [
                    str(w).replace(str(ws_dir), ".").replace(str(source), ".")
                    .replace(str(REPO_ROOT), ".")
                    for w in (getattr(report, "warnings", []) or [])][:5],
            }

    data = {
        "card": str(
            (manifest.get("template") or {}).get("name")
            or target.get("template_name") or "Carta Hospitales-CPR (Impares)"),
        "brand_code": brand_code,
        "variant_code": variant_code,
        "scenarios": scenarios,
        "pages": [
            {"key": pg["key"], "name": pg["name"], "number": pg["number"],
             "cards": cards[pg["key"]]}
            for pg in pages_info
        ],
        "scenario_totals": scenario_totals,
    }
    html_text = _render_html(data)
    html_path = out / "VISUAL_REVIEW.html"
    atomic_write_text(html_path, html_text)
    meta_path = out / "gallery_meta.json"
    atomic_write_json(meta_path, {
        "card": data["card"], "scenarios": scenarios,
        "scenario_totals": scenario_totals,
        "pages": [
            {"page": pg["name"], "key": pg["key"], "cards": cards[pg["key"]]}
            for pg in pages_info
        ],
        "images": sum(
            1 for pg in pages_info for c in cards[pg["key"]].values() if c["img"]),
    })

    duration = round(time.perf_counter() - started, 2)
    images = sum(
        1 for pg in pages_info for c in cards[pg["key"]].values() if c["img"])
    return {
        "ok": True,
        "html": rel_path(html_path),
        "meta": rel_path(meta_path),
        "out_dir": rel_path(out),
        "images": images,
        "pages": len(pages_info),
        "scenarios": [s["label"] for s in scenarios],
        "card": data["card"],
        "duration_s": duration,
    }


# --------------------------------------------------------------------------- #
# HTML autocontenido                                                          #
# --------------------------------------------------------------------------- #
_CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,"Segoe UI",Arial,sans-serif;background:#101216;color:#e8eaf0}
header.top{position:sticky;top:0;z-index:20;background:#16181d;border-bottom:1px solid #2a2e37;padding:14px 20px}
header.top h1{font-size:20px;margin:0 0 4px}
.sub{color:#9aa3b2;font-size:13px;margin:2px 0 10px}
.chips{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}
.chip{background:#1d2027;border:1px solid #2e3340;border-radius:999px;padding:5px 12px;font-size:13px}
.chip b{color:#fff}
.counters{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:6px}
.counters .chip.ok{border-color:#2f6b45}.counters .chip.bad{border-color:#7a3434}.counters .chip.pend{border-color:#5a5322}
button{background:#23262f;color:#e8eaf0;border:1px solid #3a3f4d;border-radius:9px;padding:8px 14px;font-size:14px;cursor:pointer}
button:hover{background:#2c303c}
button.primary{background:#2f6b45;border-color:#2f6b45;color:#fff;font-weight:600}
button.primary:hover{background:#388054}
button.active{background:#3b5bdb;border-color:#3b5bdb;color:#fff}
nav.tabs{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
nav.tabs button .dot{margin-right:6px}
.toolbar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-top:12px}
.toolbar label{font-size:13px;color:#9aa3b2}
select{background:#23262f;color:#e8eaf0;border:1px solid #3a3f4d;border-radius:9px;padding:7px 10px;font-size:14px}
main{padding:18px 20px 40px;max-width:1900px;margin:0 auto}
section.page{display:none}
section.page.visible{display:block}
section.page h2{font-size:18px;margin:4px 0 14px}
.grid{display:grid;gap:16px}
.grid.cols4{grid-template-columns:repeat(4,minmax(0,1fr))}
.grid.cols2{grid-template-columns:repeat(2,minmax(0,1fr))}
@media(max-width:1200px){.grid.cols4{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:640px){.grid.cols4,.grid.cols2{grid-template-columns:minmax(0,1fr)}}
figure.card{margin:0;background:#171a20;border:1px solid #2a2e37;border-radius:14px;overflow:hidden}
figure.card.hidden{display:none}
figure.card img{width:100%;height:auto;display:block;cursor:zoom-in;background:#fff}
.badges{display:flex;flex-wrap:wrap;gap:6px;padding:10px 12px}
.badge{background:#23262f;border:1px solid #3a3f4d;border-radius:999px;padding:3px 10px;font-size:12px}
.badge.scen{font-weight:700;color:#fff;background:#3b5bdb;border-color:#3b5bdb}
.badge.warn{border-color:#7a5a22;color:#f2c94c}
.badge.block{border-color:#7a3434;color:#ff8f8f}
.badge.samples{border-color:#2e4a5a;color:#9fd8f2}
.noimg{padding:60px 10px;text-align:center;color:#9aa3b2;background:#0c0e11}
.verdict{border-top:1px solid #2a2e37;padding:12px;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.verdict button.ok.on{background:#2f6b45;border-color:#2f6b45;color:#fff}
.verdict button.bad.on{background:#a13b3b;border-color:#a13b3b;color:#fff}
textarea.note{flex:1 1 220px;min-height:38px;background:#101216;color:#e8eaf0;border:1px solid #3a3f4d;border-radius:9px;padding:8px 10px;font-family:inherit;font-size:13px;resize:vertical}
#lightbox{position:fixed;inset:0;z-index:50;background:#050608;display:none;flex-direction:column}
#lightbox.open{display:flex}
.lb-bar{display:flex;gap:8px;align-items:center;padding:12px 16px;border-bottom:1px solid #2a2e37;flex-wrap:wrap}
.lb-bar .cap{font-size:14px;color:#cfd6e4;margin-right:auto}
.lb-view{flex:1;overflow:auto;padding:14px}
.lb-view img{background:#fff;cursor:zoom-in;max-width:100%;height:auto;display:block;margin:0 auto}
.lb-view img.z200{max-width:none;width:200%}
footer{color:#7c8595;font-size:12px;padding:0 20px 24px}
"""

_JS = """
(function(){
"use strict";
var DATA = __DATA__;
var KEY = "autocarta_visual_review_v1";
var state = {};
try { state = JSON.parse(localStorage.getItem(KEY) || "{}") || {}; } catch(e) { state = {}; }
function save(){ try { localStorage.setItem(KEY, JSON.stringify(state)); } catch(e){} }
function entry(key){ if(!state[key]) state[key] = {verdict:null, note:""}; return state[key]; }
var pageSections = document.querySelectorAll("section.page");
var tabBtns = document.querySelectorAll("nav.tabs button");
var compareSelect = document.getElementById("compareSelect");
var mode = "grid";

function renderCounters(){
  var ok=0, bad=0, pend=0;
  DATA.pages.forEach(function(p){
    var v = (state[p.key]||{}).verdict;
    if(v==="ok") ok++; else if(v==="review") bad++; else pend++;
  });
  document.getElementById("cntOk").innerHTML = "✅ Bien <b>"+ok+"</b>";
  document.getElementById("cntBad").innerHTML = "❌ Revisar <b>"+bad+"</b>";
  document.getElementById("cntPend").innerHTML = "⏳ Pendiente <b>"+pend+"</b>";
  tabBtns.forEach(function(btn){
    var v = (state[btn.getAttribute("data-page")]||{}).verdict;
    var dot = btn.querySelector(".dot");
    if(dot) dot.textContent = v==="ok" ? "✅" : (v==="review" ? "❌" : "⏳");
  });
}
function applyVerdicts(){
  document.querySelectorAll("section.page").forEach(function(sec){
    var key = sec.getAttribute("data-page");
    var e = entry(key);
    sec.querySelectorAll("[data-verdict]").forEach(function(b){
      b.classList.toggle("on", b.getAttribute("data-verdict")===e.verdict);
    });
    var note = sec.querySelector("textarea.note");
    if(note && note.value !== (e.note||"")) note.value = e.note||"";
  });
  renderCounters();
}
var currentPageKey = null;
function showPage(key){
  currentPageKey = key;
  pageSections.forEach(function(sec){
    sec.classList.toggle("visible", sec.getAttribute("data-page")===key);
  });
  tabBtns.forEach(function(btn){
    btn.classList.toggle("active", btn.getAttribute("data-page")===key);
  });
}
function stepPage(delta){
  if(!pageSections.length) return;
  var keys = Array.prototype.map.call(pageSections, function(s){ return s.getAttribute("data-page"); });
  var idx = keys.indexOf(currentPageKey);
  if(idx < 0) idx = 0;
  var next = Math.max(0, Math.min(keys.length - 1, idx + delta));
  if(next !== idx){
    showPage(keys[next]);
    if(tabBtns[next] && tabBtns[next].scrollIntoView){
      tabBtns[next].scrollIntoView({block:"nearest", inline:"nearest"});
    }
  }
}
function applyMode(){
  document.getElementById("modeGrid").classList.toggle("active", mode==="grid");
  document.getElementById("modeCompare").classList.toggle("active", mode==="compare");
  compareSelect.style.display = mode==="compare" ? "" : "none";
  document.getElementById("compareLabel").style.display = mode==="compare" ? "" : "none";
  var chosen = compareSelect.value;
  document.querySelectorAll("section.page .grid").forEach(function(g){
    g.classList.toggle("cols4", mode==="grid");
    g.classList.toggle("cols2", mode==="compare");
    g.querySelectorAll("figure.card").forEach(function(card){
      var scen = card.getAttribute("data-scenario");
      card.classList.toggle("hidden", mode==="compare" && scen!=="original" && scen!==chosen);
    });
  });
}
tabBtns.forEach(function(btn){
  btn.addEventListener("click", function(){ showPage(btn.getAttribute("data-page")); });
});
document.getElementById("modeGrid").addEventListener("click", function(){ mode="grid"; applyMode(); });
document.getElementById("modeCompare").addEventListener("click", function(){ mode="compare"; applyMode(); });
compareSelect.addEventListener("change", applyMode);

document.querySelectorAll("[data-verdict]").forEach(function(btn){
  btn.addEventListener("click", function(){
    var sec = btn.closest("section.page");
    var e = entry(sec.getAttribute("data-page"));
    var v = btn.getAttribute("data-verdict");
    e.verdict = (e.verdict===v) ? null : v;
    save(); applyVerdicts();
  });
});
document.querySelectorAll("textarea.note").forEach(function(note){
  note.addEventListener("input", function(){
    var sec = note.closest("section.page");
    entry(sec.getAttribute("data-page")).note = note.value;
    save();
  });
});

/* Lightbox con zoom 100% / 200% */
var lb = document.getElementById("lightbox");
var lbImg = document.getElementById("lbImg");
var lbCap = document.getElementById("lbCaption");
var zoom = 100;
function setZoom(z){
  zoom = z;
  lbImg.classList.toggle("z200", z===200);
  document.getElementById("z100").classList.toggle("active", z===100);
  document.getElementById("z200").classList.toggle("active", z===200);
}
function openLb(img){
  lbImg.src = img.getAttribute("data-full") || img.src;
  lbCap.textContent = img.getAttribute("alt") || "";
  setZoom(100);
  lb.classList.add("open");
  document.getElementById("lbView").scrollTop = 0;
  document.getElementById("lbView").scrollLeft = 0;
}
document.querySelectorAll("figure.card img").forEach(function(img){
  img.addEventListener("click", function(){ openLb(img); });
});
lbImg.addEventListener("click", function(){ setZoom(zoom===100 ? 200 : 100); });
document.getElementById("z100").addEventListener("click", function(){ setZoom(100); });
document.getElementById("z200").addEventListener("click", function(){ setZoom(200); });
document.getElementById("lbClose").addEventListener("click", function(){ lb.classList.remove("open"); });
document.addEventListener("keydown", function(ev){
  if(ev.key==="Escape"){ lb.classList.remove("open"); return; }
  if(ev.altKey || ev.ctrlKey || ev.metaKey) return;
  var tag = ev.target && ev.target.tagName ? ev.target.tagName.toUpperCase() : "";
  if(tag==="TEXTAREA" || tag==="INPUT" || tag==="SELECT" || (ev.target && ev.target.isContentEditable)) return;
  if(ev.key==="ArrowRight"){
    if(lb.classList.contains("open") && zoom===200) return;
    ev.preventDefault();
    stepPage(1);
    if(lb.classList.contains("open")){
      var activeImg = document.querySelector('section.page.visible figure.card:not(.hidden) img');
      if(activeImg) openLb(activeImg);
    }
  } else if(ev.key==="ArrowLeft"){
    if(lb.classList.contains("open") && zoom===200) return;
    ev.preventDefault();
    stepPage(-1);
    if(lb.classList.contains("open")){
      var activeImg = document.querySelector('section.page.visible figure.card:not(.hidden) img');
      if(activeImg) openLb(activeImg);
    }
  }
});

/* Exportar revisión (.json) */
document.getElementById("btnExport").addEventListener("click", function(){
  var payload = {
    carta: DATA.card,
    marca: DATA.brand_code,
    variante: DATA.variant_code,
    exportado: new Date().toISOString(),
    paginas: DATA.pages.map(function(p){
      var e = state[p.key] || {verdict:null, note:""};
      return {
        pagina: p.name,
        veredicto: e.verdict==="ok" ? "se ve bien" : (e.verdict==="review" ? "tiene detalle" : null),
        nota: e.note || "",
        escenarios: p.cards
      };
    })
  };
  var blob = new Blob([JSON.stringify(payload, null, 2)], {type:"application/json"});
  var a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "revision_visual_hospitales.json";
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(function(){ URL.revokeObjectURL(a.href); }, 1000);
});

if(pageSections.length) showPage(pageSections[0].getAttribute("data-page"));
applyVerdicts();
applyMode();
})();
"""


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _card_html(page: dict, scen: dict, card: dict) -> str:
    label = "%s · %s" % (page["name"], scen["label"])
    badges = ['<span class="badge scen">%s</span>' % _esc(scen["label"])]
    if scen["percent"] == 0:
        badges.append('<span class="badge">Sin cambios (base)</span>')
    else:
        badges.append(
            '<span class="badge">%d precios cambiados</span>' % int(card.get("changed") or 0))
    overflow = int(card.get("overflow") or 0)
    blocking = int(card.get("blocking") or 0)
    if overflow:
        badges.append(
            '<span class="badge warn">⚠ %d avisos de desborde</span>' % overflow)
    if blocking:
        badges.append(
            '<span class="badge block">⛔ %d bloqueantes</span>' % blocking)
    samples = card.get("samples") or []
    if samples:
        badges.append(
            '<span class="badge samples">%s</span>'
            % _esc(" · ".join(str(s) for s in samples[:3])))
    if card.get("img"):
        img_html = (
            '<img src="%s" data-full="%s" alt="%s — clic para zoom" loading="lazy">'
            % (_esc(card["img"]), _esc(card["img"]), _esc(label)))
    else:
        img_html = '<div class="noimg">⚠ Sin imagen generada para esta página.</div>'
    return (
        '<figure class="card" data-scenario="%s">%s'
        '<div class="badges">%s</div></figure>'
        % (_esc(scen["key"]), img_html, "".join(badges)))


def _render_html(data: dict) -> str:
    scenarios = data["scenarios"]
    pages = data["pages"]
    totals = data.get("scenario_totals") or {}

    chips = []
    for scen in scenarios:
        tot = totals.get(scen["key"]) or {}
        extra = ""
        if scen["percent"] != 0:
            extra = " · %d precios" % int(tot.get("changed") or 0)
            if int(tot.get("overflow") or 0):
                extra += " · ⚠%d" % int(tot["overflow"])
            if int(tot.get("blocking") or 0):
                extra += " · ⛔%d" % int(tot["blocking"])
        chips.append('<span class="chip"><b>%s</b>%s</span>'
                     % (_esc(scen["label"]), _esc(extra)))

    tabs = "".join(
        '<button type="button" data-page="%s"><span class="dot">⏳</span>%s</button>'
        % (_esc(pg["key"]), _esc(pg["name"]))
        for pg in pages)

    compare_options = "".join(
        '<option value="%s">Original vs %s</option>'
        % (_esc(s["key"]), _esc(s["label"]))
        for s in scenarios if s["percent"] != 0)

    sections = []
    for pg in pages:
        cards = "".join(
            _card_html(pg, scen, (pg.get("cards") or {}).get(scen["key"]) or {
                "img": "", "changed": 0, "overflow": 0, "blocking": 0, "samples": []})
            for scen in scenarios)
        sections.append(
            '<section class="page" data-page="%s">'
            '<h2>%s</h2>'
            '<div class="grid cols4">%s</div>'
            '<div class="verdict">'
            '<button type="button" class="ok" data-verdict="ok">✅ Se ve bien</button>'
            '<button type="button" class="bad" data-verdict="review">❌ Tiene detalle</button>'
            '<textarea class="note" placeholder="Nota opcional del diseñador (se guarda sola)…" '
            'aria-label="Nota de %s"></textarea>'
            '</div></section>'
            % (_esc(pg["key"]), _esc(pg["name"]), cards, _esc(pg["name"])))

    data_json = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    js = _JS.replace("__DATA__", data_json)
    return (
        "<!doctype html>\n"
        '<html lang="es">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<title>Revisión visual — %s</title>\n<style>%s</style>\n</head>\n<body>\n"
        '<header class="top">\n'
        "<h1>🔍 Revisión visual de exportes</h1>\n"
        '<p class="sub">%s · Marca %s · Variante %s · %d páginas · '
        "Haz clic en cualquier imagen para verla grande (zoom 100 %% / 200 %%).</p>\n"
        '<div class="chips">%s</div>\n'
        '<div class="counters">'
        '<span class="chip ok" id="cntOk">✅ Bien <b>0</b></span>'
        '<span class="chip bad" id="cntBad">❌ Revisar <b>0</b></span>'
        '<span class="chip pend" id="cntPend">⏳ Pendientes <b>%d</b></span>'
        '<button type="button" class="primary" id="btnExport">'
        "⬇ Exportar revisión (.json)</button></div>\n"
        '<nav class="tabs">%s</nav>\n'
        '<div class="toolbar">'
        '<button type="button" class="active" id="modeGrid">▦ Cuadrícula 4×</button>'
        '<button type="button" id="modeCompare">◐ Comparador 2×</button>'
        '<label for="compareSelect" id="compareLabel">Comparar:</label>'
        '<select id="compareSelect" style="display:none">%s</select>'
        "</div>\n</header>\n"
        "<main>\n%s\n</main>\n"
        '<div id="lightbox" role="dialog" aria-label="Imagen ampliada">'
        '<div class="lb-bar"><span class="cap" id="lbCaption"></span>'
        '<button type="button" id="z100" class="active">100 %%</button>'
        '<button type="button" id="z200">200 %%</button>'
        '<button type="button" id="lbClose">✕ Cerrar (Esc)</button></div>'
        '<div class="lb-view" id="lbView"><img id="lbImg" alt=""></div></div>\n'
        "<footer>Visor de laboratorio (tools/empirical_eval): los exportes se generaron "
        "sobre una copia temporal; la carta original no se tocó. Tus marcas y notas se "
        "guardan en este navegador; usa «Exportar revisión (.json)» para descargarlas.</footer>\n"
        "<script>%s</script>\n</body>\n</html>\n"
        % (
            _esc(data["card"]), _CSS, _esc(data["card"]),
            _esc(data.get("brand_code") or "—"),
            _esc(data.get("variant_code") or "—"), len(pages),
            "".join(chips), len(pages), tabs, compare_options,
            "".join(sections), js,
        ))


# --------------------------------------------------------------------------- #
# Entrada CLI                                                                 #
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gallery",
        description="Visor HTML de inspección humana de exportes (dev-only)")
    parser.add_argument("--out-dir", default=None,
                        help="carpeta de salida (default: out/empirical_eval/visual_review)")
    parser.add_argument("--percents", default="59,90,100",
                        help="porcentajes extra separados por coma (default: 59,90,100)")
    parser.add_argument("--max-pages", type=int, default=7)
    parser.add_argument("--app-dir", default=None,
                        help="ruta a la copia de 01_AUTOCARTA_APP (solo lectura)")
    args = parser.parse_args(argv)

    percents = tuple(
        int(p.strip()) for p in str(args.percents).split(",") if p.strip())
    result = generate_stress_gallery(
        out_dir=Path(args.out_dir) if args.out_dir else None,
        percents=percents,
        max_pages=args.max_pages,
        app_dir=Path(args.app_dir) if args.app_dir else None)
    print("Visor generado en %s" % result["html"])
    print("  Carta: %s | escenarios: %s | páginas: %d | imágenes: %d | %.1f s"
          % (result["card"], ", ".join(result["scenarios"]),
             result["pages"], result["images"], result["duration_s"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
