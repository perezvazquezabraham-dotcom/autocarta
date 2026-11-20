"""Compilador de plantillas (Fase 3, Subtarea 3B).

Identifica las paginas vigentes de una carta (grupos ``Pag N`` / raiz no legacy),
construye el JOB de compilacion para ``batch_update.jsx`` y genera el
``manifest.json`` autosuficiente que consume el motor rapido 0% Photoshop
(``standalone_exporter.py``): fondos congelados CMYK + geometria/estilos/slots
de cada capa de precio.

No crea ni sobrescribe ``autocarta/exporter/__init__.py`` (otro subagente).
"""

from __future__ import annotations

import json
import os
import re

from autocarta.engines import photoshop_bridge as PB
from autocarta.inspector.tiff_psd_inspector import inspect_file

BATCH_JSX = os.path.join(PB.JSX_DIR, "batch_update.jsx")

_PAG_RE = re.compile(r"^pag\s*(\d+)", re.IGNORECASE)
_LEGACY_RE = re.compile(r"viejo|antiguos", re.IGNORECASE)


def page_sort_key(name: str):
    """Orden natural: Pag 1, Pag 2, ..., Pag 10 (no lexico)."""
    m = _PAG_RE.match((name or "").strip())
    if m:
        return (0, int(m.group(1)), name)
    return (1, 0, name)


def is_legacy_name(name: str) -> bool:
    return bool(_LEGACY_RE.search(name or ""))


def page_slug(name: str) -> str:
    return re.sub(r"\s+", "", (name or "").strip()).lower()


def identify_pages(inspect_result: dict) -> list:
    """Paginas vigentes = grupos raiz ``Pag N`` + raiz no Viejo/ANTIGUOS."""
    names, seen = [], set()
    for g in inspect_result.get("groups") or []:
        if " / " in g.get("path", ""):
            continue
        nm = g.get("name") or ""
        if not nm or nm in seen:
            continue
        if _PAG_RE.match(nm.strip()) or not is_legacy_name(nm):
            seen.add(nm)
            names.append(nm)
    return sorted(names, key=page_sort_key)


def _layer_by_path(inspect_result: dict, path: str):
    hits = [l for l in inspect_result.get("layers") or [] if l.get("path") == path]
    return hits[0] if len(hits) == 1 else None


def price_layer_specs(inspect_result: dict, blueprint: dict, page_name: str) -> list:
    """Capas de precio del blueprint en una pagina (1 spec por capa fisica).

    Dedupe por ``layer_index`` (no por ruta): varias capas pueden compartir
    ruta (p. ej. 4 capas "$125"); cada una necesita su spec para ocultarse al
    congelar el fondo y para llevar sus propios slots en el manifest.
    Orden ascendente por indice = orden del inspector (bottom-to-top).
    """
    layers_by_index = {l["index"]: l for l in inspect_result.get("layers") or []}
    specs, seen = [], set()
    for slot in blueprint.get("slots") or []:
        page = slot.get("page_name") or (slot.get("layer_path") or "").split(" / ")[0]
        if page != page_name:
            continue
        li = slot.get("layer_index")
        if li in seen:
            continue
        layer = layers_by_index.get(li)
        if layer is None:
            continue
        seen.add(li)
        specs.append({
            "layer_path": layer["path"],
            "layer_name": slot.get("layer_name"),
            "layer_index": li,
            "match_text": (layer.get("text") or {}).get("text"),
        })
    specs.sort(key=lambda s: s["layer_index"])
    return specs


def _collect_font_names(inspect_result: dict, layer_paths: set) -> list:
    names, seen = [], set()
    for layer in inspect_result.get("text_layers") or []:
        if layer.get("path") not in layer_paths:
            continue
        eng = (layer.get("text") or {}).get("engine") or {}
        for sr in eng.get("style_runs") or []:
            fn = sr.get("font_name")
            if fn and fn not in seen:
                seen.add(fn)
                names.append(fn)
        for fs in eng.get("font_set") or []:
            fn = fs.get("Name") if isinstance(fs, dict) else None
            if fn and fn not in seen:
                seen.add(fn)
                names.append(fn)
    return names


def build_compile_job(inspect_result: dict, blueprint: dict, out_compiled_dir: str,
                      export_originals: bool = False, out_dir: str | None = None,
                      installed_fonts: dict | None = None) -> dict:
    """JOB de compilacion (fondos congelados de TODAS las paginas vigentes)."""
    out_compiled_dir = os.path.abspath(out_compiled_dir)
    if out_dir is None:
        out_dir = os.path.join(os.path.dirname(out_compiled_dir), "ps")
    pages = []
    price_paths = set()
    for name in identify_pages(inspect_result):
        specs = price_layer_specs(inspect_result, blueprint, name)
        price_paths.update(s["layer_path"] for s in specs)
        pages.append({"name": name, "slug": page_slug(name), "price_layer_specs": specs})
    font_map = PB.build_font_map(_collect_font_names(inspect_result, price_paths),
                                 installed_fonts=installed_fonts)
    return {
        "source": PB.fwd(inspect_result["file"]),
        "out_dir": PB.fwd(out_dir),
        "compiled_dir": PB.fwd(out_compiled_dir),
        "pages": pages,
        "font_map": font_map,
        "layers": [],
        "actions": {
            "compile_backgrounds": True,
            "export_originals": bool(export_originals),
            "apply_edits": False,
            "export_review_jpg": False,
            "export_print_pdf": False,
            "save_editable_tiff": False,
            "clean_legacy_groups": True,
        },
    }


def _slot_manifest_entry(slot: dict) -> dict:
    keep = ("id", "slot_key", "page_name", "layer_index", "layer_path", "layer_name",
            "layer_visible", "is_inline", "line_index", "token_start", "token_end",
            "amount_start", "amount_end", "prefix", "original_token", "original_amount",
            "suffix", "expected_line_context", "product_id", "price_label",
            "confidence", "status", "matched_dish_text", "dish_layer_path")
    return {k: slot.get(k) for k in keep}


def _background_info(path: str, fallback: dict) -> dict:
    try:
        info = inspect_file(path)
        if info.get("errors"):
            raise ValueError("; ".join(info["errors"]))
        return {k: info.get(k) for k in
                ("width", "height", "dpi", "color_mode", "icc_profile_name", "icc_profile_bytes")}
    except Exception:
        return {k: fallback.get(k) for k in
                ("width", "height", "dpi", "color_mode", "icc_profile_name", "icc_profile_bytes")}


def build_manifest_from_existing_backgrounds(inspect_result: dict, blueprint: dict,
                                             backgrounds_dir: str,
                                             font_map: dict | None = None) -> dict:
    """Manifest autosuficiente a partir de fondos ya compilados (sin Photoshop).

    ``backgrounds_dir`` contiene ``<slug>_bg_cmyk.tif`` por pagina. Si un fondo
    no puede inspeccionarse (p. ej. pruebas unitarias con archivos dummy), se
    heredan los metadatos del documento fuente.
    """
    backgrounds_dir = os.path.abspath(backgrounds_dir)
    tpl = blueprint.get("template") or {}
    meta = tpl.get("metadata_json") or {}
    fallback = {
        "width": inspect_result.get("width") or meta.get("width"),
        "height": inspect_result.get("height") or meta.get("height"),
        "dpi": inspect_result.get("dpi") or meta.get("dpi"),
        "color_mode": inspect_result.get("color_mode") or meta.get("color_mode"),
        "icc_profile_name": inspect_result.get("icc_profile_name") or meta.get("icc_profile_name"),
        "icc_profile_bytes": inspect_result.get("icc_profile_bytes"),
    }
    slots_by_index = {}
    for slot in blueprint.get("slots") or []:
        slots_by_index.setdefault(slot.get("layer_index"), []).append(slot)
    layers_by_index = {l["index"]: l for l in inspect_result.get("layers") or []}

    pages = []
    for name in identify_pages(inspect_result):
        slug = page_slug(name)
        bg_name = slug + "_bg_cmyk.tif"
        bg_path = os.path.join(backgrounds_dir, bg_name)
        price_layers = []
        for spec in price_layer_specs(inspect_result, blueprint, name):
            layer = layers_by_index.get(spec["layer_index"])
            if layer is None:
                continue
            text = layer.get("text") or {}
            eng = text.get("engine") or {}
            price_layers.append({
                "layer_path": layer["path"],
                "layer_name": layer.get("name"),
                "layer_index": layer.get("index"),
                "visible": layer.get("visible"),
                "effective_visible": layer.get("effective_visible"),
                "bbox": layer.get("bbox"),
                "transform": text.get("transform"),
                "text": text.get("text"),
                "style_runs": eng.get("style_runs"),
                "paragraph_runs": eng.get("paragraph_runs"),
                "font_set": eng.get("font_set"),
                "effects": layer.get("effects"),
                "effects_legacy": layer.get("effects_legacy"),
                "ancestor_group_effects": layer.get("ancestor_group_effects"),
                "slots": [_slot_manifest_entry(s) for s in slots_by_index.get(layer["index"], [])],
            })
        pages.append({
            "name": name,
            "slug": slug,
            "background": bg_name,
            "background_path": PB.fwd(bg_path),
            "background_exists": os.path.exists(bg_path),
            "background_info": _background_info(bg_path, fallback),
            "price_layers": price_layers,
        })

    return {
        "manifest_version": 1,
        "generated_by": "autocarta.exporter.template_compiler",
        "template": {k: tpl.get(k) for k in
                     ("id", "name", "file_path", "brand_id", "variant_id", "menu_type")},
        "source": PB.fwd(inspect_result["file"]),
        "width": fallback["width"],
        "height": fallback["height"],
        "dpi": fallback["dpi"],
        "color_mode": fallback["color_mode"],
        "icc_profile_name": fallback["icc_profile_name"],
        "compiled_dir": PB.fwd(backgrounds_dir),
        "fonts_used": inspect_result.get("fonts_used") or {},
        "font_map": font_map or {},
        "pages": pages,
    }


def write_manifest(manifest: dict, out_compiled_dir: str) -> str:
    os.makedirs(out_compiled_dir, exist_ok=True)
    path = os.path.join(out_compiled_dir, "manifest.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    return path


def compile_template_with_photoshop(source_tif: str, blueprint: dict, out_compiled_dir: str,
                                    inspect_result: dict | None = None,
                                    out_dir: str | None = None,
                                    export_originals: bool = False,
                                    actions: dict | None = None,
                                    timeout_s: float = 900.0) -> dict:
    """Compila los fondos congelados CMYK de TODAS las paginas + manifest.json.

    Con ``actions`` puede combinarse con edicion/exports (p. ej.
    ``apply_edits=True`` + ``layers`` inyectados por el exportador).
    """
    source_tif = os.path.abspath(source_tif)
    if inspect_result is None:
        inspect_result = inspect_file(source_tif)
    job = build_compile_job(inspect_result, blueprint, out_compiled_dir,
                            export_originals=export_originals, out_dir=out_dir)
    if actions:
        job["actions"].update(actions)
    os.makedirs(out_compiled_dir, exist_ok=True)
    sentinel = os.path.join(job["out_dir"], "ps_batch_result.json")
    res = PB.run_photoshop_job(job, job["out_dir"], timeout_s=timeout_s,
                               script_path=BATCH_JSX, sentinel_path=sentinel)
    runner = res.get("runner") or {}
    if not res.get("ok") or runner.get("status") != "ok":
        raise RuntimeError("compilacion Photoshop fallida: %s (runner=%s)"
                           % (res.get("error"), runner.get("status")))
    for entry in res.get("compiled_pages") or []:
        if not os.path.exists(entry["background"]):
            raise RuntimeError("fondo no generado: %s" % entry["background"])
    manifest = build_manifest_from_existing_backgrounds(
        inspect_result, blueprint, out_compiled_dir, font_map=job.get("font_map"))
    manifest_path = write_manifest(manifest, out_compiled_dir)
    return {"job": job, "ps_result": res, "manifest": manifest, "manifest_path": manifest_path}
