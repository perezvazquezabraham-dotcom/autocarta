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
from autocarta.blueprint.visibility import is_layer_active_in_page

BATCH_JSX = os.path.join(PB.JSX_DIR, "batch_update.jsx")

_PAG_RE = re.compile(r"^p[aá]g(?:\.|ina)?\s*(\d+)(?:\b|$)", re.IGNORECASE)
_FACE_RE = re.compile(r"^(frente|reverso)(?:\s*(\d+))?(?:\b|$)", re.IGNORECASE)
_LEGACY_RE = re.compile(r"viejo|antiguos", re.IGNORECASE)


def page_sort_key(name: str):
    """Orden natural: Pag/Pagina N, Frente, Reverso, luego otros roots."""
    nm = (name or "").strip()
    m = _PAG_RE.match(nm)
    if m:
        return (0, int(m.group(1)), 0, nm)
    m = _FACE_RE.match(nm)
    if m:
        face_order = 0 if m.group(1).lower() == "frente" else 1
        num = int(m.group(2)) if m.group(2) else 0
        return (1, face_order, num, nm)
    return (2, 0, 0, nm)


def is_legacy_name(name: str) -> bool:
    return bool(_LEGACY_RE.search(name or ""))


def page_slug(name: str) -> str:
    return re.sub(r"\s+", "", (name or "").strip()).lower()


def delivery_page_slug(name: str) -> str:
    """Slug uniforme de entrega: ``Pag 1``..``Pag 14`` -> ``pag01``..``pag14``."""
    nm = (name or "").strip()
    m = _PAG_RE.match(nm)
    if m:
        return "pag%02d" % int(m.group(1))
    return page_slug(name)


def identify_pages(inspect_result: dict, page_folders=None) -> list:
    """Paginas vigentes = grupos raiz no legacy, o los ``page_folders`` explicitos."""
    groups = inspect_result.get("groups") or []
    explicit = isinstance(page_folders, (list, tuple)) and len(page_folders) > 0
    roots, seen = [], set()
    for g in groups:
        if " / " in g.get("path", ""):
            continue
        nm = g.get("name") or ""
        if not nm or nm in seen:
            continue
        if _PAG_RE.match(nm.strip()) or not is_legacy_name(nm):
            seen.add(nm)
            roots.append(nm)
    names = roots
    if any(_PAG_RE.match(n.strip()) for n in roots):
        # Ya hay paginas en la raiz: descartar fondos y carpetas ocultas vacias
        # ("Fondo", "Desayunos "), conservando Pag N, Frente/Reverso y grupos
        # raiz visibles con contenido (p. ej. "Cara A").
        if not explicit:
            group_meta = {
                (g.get("name") or ""): g for g in groups
                if " / " not in g.get("path", "")
            }
            layer_roots = {
                (l.get("path") or "").split(" / ")[0]
                for l in (inspect_result.get("text_layers") or inspect_result.get("layers") or [])
                if l.get("path")
            }

            def _keep_root(nm: str) -> bool:
                st = nm.strip()
                if _PAG_RE.match(st) or _FACE_RE.match(st):
                    return True
                if st.lower() in ("fondo", "background", "bg"):
                    return False
                g = group_meta.get(nm) or {}
                if g.get("visible") is False and nm not in layer_roots:
                    return False
                return True

            names = [n for n in roots if _keep_root(n)]
    else:
        nested = []
        for g in groups:
            parts = g.get("path", "").split(" / ")
            if len(parts) != 2 or is_legacy_name(parts[0]):
                continue
            nm = parts[1].strip()
            if not _PAG_RE.match(nm) or nm in seen:
                continue
            seen.add(nm)
            nested.append(nm)
        if nested:
            names = nested
    if explicit:
        return [n for n in page_folders if n in seen]
    return sorted(names, key=page_sort_key)


def _slot_page(slot: dict) -> str:
    """Pagina de un slot, tolerando rutas anidadas ``Parent / Pag N``."""
    pn = (slot.get("page_name") or "").strip()
    if pn:
        parts = pn.split(" / ")
        if len(parts) >= 2 and _PAG_RE.match(parts[1].strip()):
            return parts[1].strip()
        return pn
    parts = (slot.get("layer_path") or "").split(" / ")
    if len(parts) >= 2 and _PAG_RE.match(parts[1].strip()):
        return parts[1].strip()
    return parts[0] if parts else ""


def _layer_by_path(inspect_result: dict, path: str):
    hits = [l for l in inspect_result.get("layers") or [] if l.get("path") == path]
    return hits[0] if len(hits) == 1 else None


def _same_page_name(a: str, b: str) -> bool:
    """Iguala 'Pag 1' y 'Pag 01' (o distintas mayusculas/espacios)."""
    if a == b:
        return True
    sa, sb = (a or "").strip(), (b or "").strip()
    if sa.lower() == sb.lower():
        return True
    ma, mb = _PAG_RE.match(sa), _PAG_RE.match(sb)
    if ma and mb:
        return int(ma.group(1)) == int(mb.group(1))
    return False


def price_layer_specs(inspect_result: dict, blueprint: dict, page_name: str) -> list:
    """Capas de precio ACTIVAS del blueprint en una pagina (1 spec por capa fisica).

    Dedupe por ``layer_index`` (no por ruta): varias capas pueden compartir
    ruta (p. ej. 4 capas "$125"); cada una necesita su spec para ocultarse al
    congelar el fondo y para llevar sus propios slots en el manifest.
    Las capas ocultas (``is_layer_active_in_page`` falso) se excluyen: jamas se
    ocultan, activan ni renderizan.
    Orden ascendente por indice = orden del inspector (bottom-to-top).
    """
    layers_by_index = {l["index"]: l for l in inspect_result.get("layers") or []}
    groups = inspect_result.get("groups") or []
    specs, seen = [], set()
    for slot in blueprint.get("slots") or []:
        page = _slot_page(slot)
        if not _same_page_name(page, page_name):
            continue
        li = slot.get("layer_index")
        if li in seen:
            continue
        layer = layers_by_index.get(li)
        if layer is None or not is_layer_active_in_page(layer, groups):
            continue
        seen.add(li)
        specs.append({
            "layer_path": layer["path"],
            "layer_name": slot.get("layer_name"),
            "layer_index": li,
            "match_text": (layer.get("text") or {}).get("text"),
            "expected_visible": True,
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
    tpl = blueprint.get("template") or {}
    meta = tpl.get("metadata_json")
    if not isinstance(meta, dict):
        meta = blueprint.get("metadata") or {}
    page_folders = meta.get("page_folders")
    pages = []
    price_paths = set()
    for name in identify_pages(inspect_result, page_folders=page_folders):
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


def _load_cmyk(path: str):
    import numpy as np
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    with Image.open(path) as im:
        im.load()
        if im.mode != "CMYK":
            raise ValueError("no CMYK: %s (%s)" % (path, im.mode))
        return np.asarray(im).copy()


def _row_bands(on_rows, expected: int) -> list:
    """Agrupa filas con tinta en bandas (lineas) y fusiona hasta `expected`."""
    bands, start = [], None
    for i, lit in enumerate(on_rows):
        if lit and start is None:
            start = i
        elif not lit and start is not None:
            bands.append([start, i])
            start = None
    if start is not None:
        bands.append([start, len(on_rows)])
    bands = [b for b in bands if b[1] - b[0] >= 2]
    while len(bands) > expected:
        gaps = [bands[k + 1][0] - bands[k][1] for k in range(len(bands) - 1)]
        k = gaps.index(min(gaps))
        bands[k][1] = bands[k + 1][1]
        del bands[k + 1]
    return bands


def _text_lines(text: str):
    lines = (text or "").split("\r")
    offsets, pos = [], 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln) + 1
    return lines, offsets, [i for i, ln in enumerate(lines) if ln]


def _calib_runs(layer: dict):
    # runs sin rango (fixtures antiguas) se omiten: se usa el modelo de respaldo
    sr = [{"from": r["start"], "to": r["end"], **r}
          for r in layer.get("style_runs") or []
          if "start" in r and "end" in r]
    pr = [{"from": r["start"], "to": r["end"], **r}
          for r in layer.get("paragraph_runs") or []
          if "start" in r and "end" in r]
    return sr, pr


def _line_ink_metrics(line: str, ls: int, sr: list, pr: list,
                      scale: float, size_ratio: float):
    """Metricas tight de la tinta real de una linea (alpha del render, no caja
    del glifo), relativas a la baseline y al origen del lapiz."""
    import numpy as np
    from autocarta.exporter import standalone_exporter as SE
    chars, _adv, max_size, just = SE._line_layout(line, ls, sr, pr, scale, size_ratio)
    mask, _seg, adv, baseline_y, pad_x, _boxes = SE._line_masks(chars, max_size)
    ink = mask > 0.5
    rows = np.nonzero(ink.any(axis=1))[0]
    cols = np.nonzero(ink.any(axis=0))[0]
    if rows.size == 0 or cols.size == 0:
        return None
    return {
        "adv": adv,
        "just": just,
        "top": int(rows.min()) - baseline_y,
        "bottom": int(rows.max()) + 1 - baseline_y,
        "minx": int(cols.min()) - pad_x,
        "maxx": int(cols.max()) + 1 - pad_x,
    }


def _fit_size_ratio(line: str, ls: int, sr: list, pr: list, scale: float,
                    obs_h: float, lo: float = 0.85, hi: float = 1.25):
    """Ajusta ``size_ratio`` para que la altura tight FreeType == tinta real."""
    if not sr or obs_h <= 0:
        return None, None

    def measure(r):
        try:
            return _line_ink_metrics(line, ls, sr, pr, scale, r)
        except Exception:
            return None

    base = measure(1.0)
    if not base or base["bottom"] <= base["top"]:
        return None, None
    ratio = min(hi, max(lo, obs_h / float(base["bottom"] - base["top"])))
    cur = measure(ratio)
    for _ in range(4):
        if not cur or cur["bottom"] <= cur["top"]:
            break
        h = cur["bottom"] - cur["top"]
        if h == obs_h:
            break
        ratio = min(hi, max(lo, ratio * obs_h / float(h)))
        cur = measure(ratio)
    return round(ratio, 4), cur


def calibrate_layer_baselines(orig_cmyk: str, bg_cmyk: str, price_layers: list,
                              threshold: int = 24) -> dict:
    """Auto-calibra TODA capa de precio activa (1..N lineas) contra el raster real.

    ``orig_cmyk`` = render de la pagina con los precios; ``bg_cmyk`` = el mismo
    render con las capas activas ocultas. La tinta del diff aisla cada linea
    (se umbraliza alto para descartar el halo del DropShadow) y se ajusta:

    * ``size_ratio``: altura tight FreeType == altura de tinta medida (el raster
      original suele ser ~12 % mas alto que la Futura instalada).
    * ``first_baseline_dy``: baseline real de la linea 0 relativa a ``transform``
      (descontando el descenso FreeType exacto de sus glifos).
    * ``baseline_deltas``: separacion entre baselines consecutivas (lineas vacias
      incluidas, como en el raster).
    * ``anchor`` + ``left_dx``/``center_dx``/``right_dx``: ancla horizontal segun
      la justificacion, medida contra los bordes de tinta.

    ``rerender`` guarda el modelo equivalente cuando Photoshop vuelve a componer
    la capa con la fuente instalada (texto cambiado): mismo tamano nominal,
    glifos mas bajos y baseline derivada del bbox. ``rendered_lines`` recorta
    lineas que el raster del maestro no muestra (texto que desborda la caja).

    Devuelve ``{layer_index: calibracion}``; si no hay fuente/metricas o medidas
    absurdas, la capa se omite y conserva el modelo generico.
    """
    import numpy as np
    try:
        orig, bg = _load_cmyk(orig_cmyk), _load_cmyk(bg_cmyk)
    except Exception:
        return {}
    if orig.shape != bg.shape:
        return {}
    diff = np.maximum(orig, bg) - np.minimum(orig, bg)
    dmax = diff.max(axis=2)
    del diff
    out = {}
    pad = 2
    for L in price_layers or []:
        text = L.get("text") or ""
        lines, offsets, non_empty = _text_lines(text)
        n_lines = len(non_empty)
        bbox, tr = L.get("bbox"), L.get("transform")
        if n_lines < 1 or not bbox or not tr or len(tr) < 6:
            continue
        top = max(0, int(bbox.get("top", 0)) - pad)
        left = max(0, int(bbox.get("left", 0)) - pad)
        bottom = min(dmax.shape[0], int(bbox.get("bottom", 0)) + pad)
        right = min(dmax.shape[1], int(bbox.get("right", 0)) + pad)
        if bottom <= top or right <= left:
            continue
        region = dmax[top:bottom, left:right]
        positive = region[region > threshold]
        if positive.size < 20:
            continue
        # alto umbral: mide el nucleo del glifo, no la pluma del DropShadow
        core = max(threshold, int(round(0.6 * float(np.percentile(positive, 99)))))
        mask = region > core
        rows = mask.any(axis=1)
        bands = _row_bands(rows, n_lines)
        if not bands:
            continue
        obs = [(top + b[0], top + b[1] - 1) for b in bands]
        used = non_empty[:len(bands)] if len(bands) < n_lines else non_empty
        sr, pr = _calib_runs(L)
        scale = float(np.hypot(tr[0], tr[1])) or 1.0
        tx, ty = float(tr[4]), float(tr[5])
        obs_h = obs[0][1] - obs[0][0] + 1
        ratio, m0 = _fit_size_ratio(lines[used[0]], offsets[used[0]], sr, pr,
                                    scale, obs_h)
        if ratio is None or m0 is None:
            # sin metricas: modelo antiguo (baseline = fondo de tinta)
            bottoms = [b[1] for b in obs]
            out[L.get("layer_index")] = {
                "first_baseline_dy": round(float(bottoms[0] - ty), 2),
                "baseline_deltas": [round(float(bottoms[k] - bottoms[k - 1]), 2)
                                    for k in range(1, len(bottoms))],
            }
            continue
        baselines, metas = [], []
        for k, li in enumerate(used):
            try:
                mt = _line_ink_metrics(lines[li], offsets[li], sr, pr, scale, ratio)
            except Exception:
                mt = None
            if not mt:
                break
            baselines.append(obs[k][1] + 1 - mt["bottom"])
            metas.append(mt)
        if len(baselines) != len(used):
            continue
        first_dy = baselines[0] - ty
        deltas = [baselines[k] - baselines[k - 1] for k in range(1, len(baselines))]
        nominal = float(next((r.get("font_size") for r in L.get("style_runs") or []
                              if r.get("font_size")), 0.0)) * scale
        if nominal > 0 and (not -2.0 * nominal < first_dy < 6.0 * nominal
                            or any(not 0.2 * nominal < d < 8.0 * nominal
                                   for d in deltas)):
            continue
        # bordes horizontales de la linea 0 (dentro de su banda)
        band0 = mask[bands[0][0]:bands[0][1], :]
        cols = np.nonzero(band0.any(axis=0))[0]
        if cols.size == 0:
            continue
        obs_left, obs_right = left + int(cols.min()), left + int(cols.max())
        justs = {m["just"] for m in metas}
        just = m0["just"] if len(justs) == 1 else None
        gcx = (m0["minx"] + m0["maxx"]) / 2.0
        cal = {
            "size_ratio": ratio,
            "first_baseline_dy": round(float(first_dy), 2),
            "baseline_deltas": [round(float(d), 2) for d in deltas],
        }
        obs_cx = (obs_left + obs_right) / 2.0
        if just == "center":
            cal["anchor"] = "center"
            cal["center_dx"] = round(obs_cx - tx + m0["adv"] / 2.0 - gcx, 2)
        elif just == "right":
            cal["anchor"] = "right"
            cal["right_dx"] = round(obs_left - tx - m0["minx"] + m0["adv"], 2)
        elif just == "left":
            cal["anchor"] = "left"
            dx = obs_left - tx - m0["minx"]
            # una sola linea con ancho de fuente distinto: centra la tinta para
            # no dejar el centroide desplazado media diferencia de ancho
            if (len(used) == 1
                    and abs((m0["maxx"] - m0["minx"]) - (obs_right - obs_left + 1)) > 1.5):
                dx = obs_cx - tx - gcx
            cal["left_dx"] = round(dx, 2)
        if len(used) < n_lines:
            cal["rendered_lines"] = len(used)
        # modelo para re-render en Photoshop (fuente instalada, tamano nominal).
        # Photoshop coloca la primera baseline del texto de caja a 0.7325 cuerpos
        # del borde superior del marco; el punto ya tiene la baseline en `ty`.
        box_text = bool(bbox.get("top") is not None
                        and (ty - float(bbox["top"])) < 0.45 * nominal)
        rer_dy = 0.7325 * nominal if box_text else 0.0
        cal["rerender"] = {
            "size_ratio": 1.0,
            "first_baseline_dy": round(float(rer_dy), 2),
        }
        if "rendered_lines" in cal:
            cal["rerender"]["rendered_lines"] = cal["rendered_lines"]
        out[L.get("layer_index")] = cal
    return out


def build_manifest_from_existing_backgrounds(inspect_result: dict, blueprint: dict,
                                             backgrounds_dir: str,
                                             font_map: dict | None = None) -> dict:
    """Manifest autosuficiente a partir de fondos ya compilados (sin Photoshop).

    ``backgrounds_dir`` contiene ``<slug>_bg_cmyk.tif`` por pagina. Si un fondo
    no puede inspeccionarse (p. ej. pruebas unitarias con archivos dummy), se
    heredan los metadatos del documento fuente.

    El manifest es 100% portable: ``background`` es relativo al propio
    manifest y no se guardan rutas absolutas de la maquina (``source``,
    ``compiled_dir``, ``background_path`` ni ``template.file_path``).
    Si existe ``<slug>_orig_cmyk.tif`` junto al fondo, se auto-calibran las
    lineas base reales de cada capa multi-linea (diff orig - bg).
    """
    backgrounds_dir = os.path.abspath(backgrounds_dir)
    tpl = blueprint.get("template") or {}
    meta = tpl.get("metadata_json")
    if not isinstance(meta, dict):
        meta = blueprint.get("metadata") or {}
    page_folders = meta.get("page_folders")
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
    for name in identify_pages(inspect_result, page_folders=page_folders):
        slug = page_slug(name)
        bg_name = slug + "_bg_cmyk.tif"
        bg_path = os.path.join(backgrounds_dir, bg_name)
        orig_path = os.path.join(backgrounds_dir, slug + "_orig_cmyk.tif")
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
        if os.path.exists(orig_path) and os.path.exists(bg_path):
            calibration = calibrate_layer_baselines(orig_path, bg_path, price_layers)
            for pl in price_layers:
                cal = calibration.get(pl["layer_index"])
                if cal:
                    pl["calibration"] = cal
        pages.append({
            "name": name,
            "slug": slug,
            "background": bg_name,
            "background_exists": os.path.exists(bg_path),
            "background_info": _background_info(bg_path, fallback),
            "price_layers": price_layers,
        })

    template = {k: tpl.get(k) for k in
                ("id", "name", "brand_id", "variant_id", "menu_type")}
    template["source_name"] = os.path.basename(inspect_result.get("file") or tpl.get("file_path") or "")
    return {
        "manifest_version": 1,
        "generated_by": "autocarta.exporter.template_compiler",
        "template": template,
        "width": fallback["width"],
        "height": fallback["height"],
        "dpi": fallback["dpi"],
        "color_mode": fallback["color_mode"],
        "icc_profile_name": fallback["icc_profile_name"],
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


def compile_template_native(source_file: str, blueprint: dict, out_compiled_dir: str,
                            inspect_result: dict | None = None,
                            calibrate_baselines: bool = True,
                            keep_originals: bool = False) -> dict:
    """Compila los fondos congelados CMYK de TODAS las paginas 100% SIN Photoshop.

    Usa ``native_compositor`` (NumPy + OpenCV C++ + Pillow) para renderizar cada
    grupo de pagina ocultando unicamente las capas de precio activas, opcionalmente
    genera ``<slug>_orig_cmyk.tif`` temporal para auto-calibrar baselines exactas
    y escribe el mismo ``manifest.json`` portable que el compilador de Photoshop.
    """
    from autocarta.exporter import native_compositor as NC

    source_file = os.path.abspath(source_file)
    if inspect_result is None:
        inspect_result = inspect_file(source_file)
    out_compiled_dir = os.path.abspath(out_compiled_dir)
    os.makedirs(out_compiled_dir, exist_ok=True)

    tpl = blueprint.get("template") or {}
    meta = tpl.get("metadata_json")
    if not isinstance(meta, dict):
        meta = blueprint.get("metadata") or {}
    page_folders = meta.get("page_folders")
    page_names = identify_pages(inspect_result, page_folders=page_folders)
    all_page_set = set(page_names)

    doc = NC.open_layered_document(source_file)
    compiled_pages = []
    price_paths: set[str] = set()
    temp_orig_paths: list[str] = []

    for name in page_names:
        slug = page_slug(name)
        specs = price_layer_specs(inspect_result, blueprint, name)
        price_paths.update(s["layer_path"] for s in specs)
        hide_indices = {int(s["layer_index"]) for s in specs if s.get("layer_index") is not None}

        bg_arr, orig_arr = NC.render_page_bg_and_orig_native(
            doc,
            page_name=name,
            all_page_names=all_page_set,
            hide_layer_indices=hide_indices,
            also_render_orig=bool(calibrate_baselines and hide_indices),
        )
        bg_path = os.path.join(out_compiled_dir, slug + "_bg_cmyk.tif")
        NC.save_cmyk_tiff(
            bg_arr, bg_path, color_mode=doc.color_mode, dpi=doc.dpi, icc_profile=doc.icc_profile
        )
        compiled_pages.append({"name": name, "slug": slug, "background": bg_path})

        if orig_arr is not None:
            orig_path = os.path.join(out_compiled_dir, slug + "_orig_cmyk.tif")
            NC.save_cmyk_tiff(
                orig_arr, orig_path, color_mode=doc.color_mode, dpi=doc.dpi, icc_profile=doc.icc_profile
            )
            if not keep_originals:
                temp_orig_paths.append(orig_path)

    font_map = PB.build_font_map(_collect_font_names(inspect_result, price_paths))
    try:
        manifest = build_manifest_from_existing_backgrounds(
            inspect_result, blueprint, out_compiled_dir, font_map=font_map
        )
        manifest["generated_by"] = "autocarta.exporter.native_compositor"
    finally:
        for opath in temp_orig_paths:
            try:
                if os.path.exists(opath):
                    os.remove(opath)
            except OSError:
                pass

    manifest_path = write_manifest(manifest, out_compiled_dir)
    return {
        "engine": "native",
        "compiled_pages": compiled_pages,
        "manifest": manifest,
        "manifest_path": manifest_path,
    }
