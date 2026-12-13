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
import time

from autocarta.engines import photoshop_bridge as PB
from autocarta.inspector.tiff_psd_inspector import inspect_file
from autocarta.blueprint.visibility import is_layer_active_in_page

BATCH_JSX = os.path.join(PB.JSX_DIR, "batch_update.jsx")

_PAG_RE = re.compile(r"^p[aá]g(?:\.|ina)?\s*(\d+)(?:\b|$)", re.IGNORECASE)
_FACE_RE = re.compile(r"^(frente|reverso)(?:\s*(\d+))?(?:\b|$)", re.IGNORECASE)
_LEGACY_RE = re.compile(r"viejo|antiguos", re.IGNORECASE)
_DECOR_RE = re.compile(
    r"^(?:background|fondo|fondos|logo|logotipo|title|t[ií]tulo|sub\s*title|"
    r"subt[ií]tulo|header|footer|decoraci[oó]n|elementos?|elements?|"
    r"images?|im[aá]genes|fotos?|iconos?|icons?|frame|marco|border)\s*\d*$",
    re.IGNORECASE,
)


def is_decor_section_name(name: str) -> bool:
    return bool(_DECOR_RE.fullmatch((name or "").strip()))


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


# Carta plana (p. ej. Marea): sin grupos raiz "Pag N" ni subgrupos de pagina,
# pero con capas en la raiz. Mismo convenio que onboarding._group_pages:
# nombre canonico "Página 1", page_root ausente y slug "pag1".
FLAT_PAGE_NAME = "Página 1"


def is_flat_page_name(name: str) -> bool:
    return (name or "").strip() == FLAT_PAGE_NAME


def document_has_page_groups(inspect_result: dict) -> bool:
    for g in (inspect_result or {}).get("groups") or []:
        parts = [p.strip() for p in (g.get("path") or "").split(" / ") if p.strip()]
        if not parts or is_legacy_name(parts[0]):
            continue
        cand = parts[1] if len(parts) == 2 else (parts[0] if len(parts) == 1 else "")
        if cand and (_PAG_RE.match(cand) or _FACE_RE.match(cand)):
            return True
    return False


def is_flat_document(inspect_result: dict) -> bool:
    return not document_has_page_groups(inspect_result or {})


def _has_flat_root_layers(inspect_result: dict) -> bool:
    layers = list(inspect_result.get("text_layers") or []) \
        + list(inspect_result.get("layers") or [])
    for layer in layers:
        if " / " in (layer.get("path") or ""):
            continue
        if layer.get("visible") is False:
            continue
        return True
    return False


def page_slug(name: str) -> str:
    nm = (name or "").strip()
    m = _PAG_RE.match(nm)
    if m:
        # Mismo slug que onboarding._page_slug: "Página 1"/"Pag 01" -> "pag1".
        return "pag%d" % int(m.group(1))
    return re.sub(r"\s+", "", nm).lower()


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
                if is_decor_section_name(st):
                    return False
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
        else:
            non_decor = [n for n in roots if not is_decor_section_name(n)]
            if non_decor:
                names = non_decor
    if not names and not explicit and is_flat_document(inspect_result) \
            and _has_flat_root_layers(inspect_result):
        # Carta plana sin grupos raiz de pagina: una sola pagina canonica.
        return [FLAT_PAGE_NAME]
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
    from autocarta.blueprint import validator as _val
    layers_by_index = {l["index"]: l for l in inspect_result.get("layers") or []}
    groups = inspect_result.get("groups") or []
    # Carta plana: los slots de capas raiz no traen "Página 1" como page_name
    # usable (su ruta empieza en la propia capa); en un documento sin grupos
    # de pagina pertenecen a la unica pagina plana.
    flat_doc = is_flat_document(inspect_result) and is_flat_page_name(page_name)
    specs, seen = [], set()
    for slot in blueprint.get("slots") or []:
        page = _slot_page(slot)
        if not _same_page_name(page, page_name):
            if not (flat_doc and not _PAG_RE.match(page)
                    and not _FACE_RE.match(page)):
                continue
        layer, _how = _val._find_layer(slot, inspect_result)
        if layer is None:
            cand = layers_by_index.get(slot.get("layer_index"))
            if cand is not None and (not slot.get("layer_path")
                                     or cand.get("path") == slot.get("layer_path")):
                layer = cand
        if layer is None or not is_layer_active_in_page(layer, groups):
            continue
        li = layer.get("index")
        if li in seen:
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
    flat_doc = is_flat_document(inspect_result)
    for name in identify_pages(inspect_result, page_folders=page_folders):
        specs = price_layer_specs(inspect_result, blueprint, name)
        price_paths.update(s["layer_path"] for s in specs)
        page = {"name": name, "slug": page_slug(name), "price_layer_specs": specs}
        if flat_doc and is_flat_page_name(name):
            page["is_flat_page"] = True
        pages.append(page)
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
        # np.array copia una sola vez; asarray().copy() duplicaba el buffer completo.
        return np.array(im)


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
    return lines, offsets, [i for i, ln in enumerate(lines) if ln.strip()]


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
    # Espacios finales invisibles no tienen tinta y no deben inflar `adv`
    # ni corromper `center_dx`/`right_dx` (p. ej. "$102" + 59 espacios en pag 18).
    vis_line = line.rstrip(" \t")
    chars, _adv, max_size, just = SE._line_layout(vis_line, ls, sr, pr, scale, size_ratio)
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


def _diff_max_channel(orig, bg):
    """``max_canal |orig - bg|`` por franjas: evita el diff CMYK completo en RAM."""
    import numpy as np
    h, w = orig.shape[:2]
    dmax = np.empty((h, w), dtype=np.uint8)
    for y0 in range(0, h, 512):
        y1 = min(h, y0 + 512)
        o = orig[y0:y1].astype(np.int16)
        b = bg[y0:y1].astype(np.int16)
        np.subtract(o, b, out=o)
        np.abs(o, out=o)
        dmax[y0:y1] = o.max(axis=2)
        del o, b
    return dmax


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
    dmax = _diff_max_channel(orig, bg)
    del orig, bg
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
            entry = {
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
            }
            if eng.get("shape_type") is not None:
                entry["shape_type"] = eng["shape_type"]
            if eng.get("box_bounds") is not None:
                entry["box_bounds"] = eng["box_bounds"]
            price_layers.append(entry)
        if os.path.exists(orig_path) and os.path.exists(bg_path):
            calibration = calibrate_layer_baselines(orig_path, bg_path, price_layers)
            for pl in price_layers:
                cal = calibration.get(pl["layer_index"])
                if cal:
                    pl["calibration"] = cal
        page_entry = {
            "name": name,
            "slug": slug,
            "background": bg_name,
            "background_exists": os.path.exists(bg_path),
            "background_info": _background_info(bg_path, fallback),
            "price_layers": price_layers,
        }
        if is_flat_document(inspect_result) and is_flat_page_name(name):
            # Sin page_root (como onboarding single_flat) y marca explicita.
            page_entry["is_flat_page"] = True
        pages.append(page_entry)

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
    return _write_manifest_atomic(manifest, out_compiled_dir)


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
    if not (res.get("compiled_pages") or []):
        raise RuntimeError(
            "compilacion Photoshop sin paginas: no se genero ningun fondo "
            "(compiled_pages vacio); manifiesto existente intacto")
    for entry in res.get("compiled_pages") or []:
        if not os.path.exists(entry["background"]):
            raise RuntimeError("fondo no generado: %s" % entry["background"])
    manifest = build_manifest_from_existing_backgrounds(
        inspect_result, blueprint, out_compiled_dir, font_map=job.get("font_map"))
    if not manifest.get("pages"):
        raise RuntimeError(
            "compilacion Photoshop sin paginas en el manifiesto; "
            "manifiesto existente intacto")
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
        del bg_arr
        compiled_pages.append({"name": name, "slug": slug, "background": bg_path})

        if orig_arr is not None:
            orig_path = os.path.join(out_compiled_dir, slug + "_orig_cmyk.tif")
            NC.save_cmyk_tiff(
                orig_arr, orig_path, color_mode=doc.color_mode, dpi=doc.dpi, icc_profile=doc.icc_profile
            )
            del orig_arr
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

    if not manifest.get("pages"):
        raise RuntimeError(
            "compilacion nativa sin paginas en el manifiesto; "
            "manifiesto existente intacto")
    manifest_path = write_manifest(manifest, out_compiled_dir)
    return {
        "engine": "native",
        "compiled_pages": compiled_pages,
        "manifest": manifest,
        "manifest_path": manifest_path,
    }


# --------------------------------------------------------------------------- #
# Compilacion rapida bajo demanda (una pagina) y paralela (multipagina)        #
# --------------------------------------------------------------------------- #

def _write_manifest_atomic(manifest: dict, out_compiled_dir: str) -> str:
    os.makedirs(out_compiled_dir, exist_ok=True)
    path = os.path.join(out_compiled_dir, "manifest.json")
    if not isinstance(manifest, dict):
        raise ValueError("manifest invalido: se esperaba un objeto JSON")
    pages = manifest.get("pages")
    if pages is not None and not isinstance(pages, list):
        raise ValueError("manifest invalido: 'pages' debe ser una lista")
    if not pages and os.path.isfile(path):
        # Nunca destruir un manifiesto valido (>=1 pagina) con uno de 0 paginas.
        try:
            with open(path, encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = None
        existing_pages = existing.get("pages") if isinstance(existing, dict) else None
        if isinstance(existing_pages, list) and len(existing_pages) >= 1:
            raise ValueError(
                "se niega a sobrescribir el manifiesto existente valido con "
                "%d paginas con un manifiesto de 0 paginas" % len(existing_pages))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return path


def _manifest_page_by_slug(manifest: dict, slug_target: str):
    for page in manifest.get("pages") or []:
        if page.get("slug") == slug_target:
            return page
        if page_slug(page.get("name") or "") == slug_target:
            return page
    return None


def _preview_scale_for(doc, max_dim: int) -> float:
    long_side = max(int(doc.width or 0), int(doc.height or 0))
    if int(max_dim or 0) > 0 and long_side > int(max_dim):
        return float(int(max_dim)) / float(long_side)
    return 1.0


def _page_roots(manifest: dict, inspect_result: dict | None) -> set:
    roots = manifest.get("all_page_roots")
    if roots:
        return {str(r) for r in roots}
    roots = {str(p.get("page_root") or p.get("name"))
             for p in manifest.get("pages") or [] if p.get("page_root") or p.get("name")}
    if not roots and inspect_result:
        roots = set(identify_pages(inspect_result))
    return roots


def _page_hide_indices(page: dict, inspect_result, blueprint, page_name: str) -> set:
    idx = {int(pl["layer_index"]) for pl in page.get("price_layers") or []
           if pl.get("layer_index") is not None}
    if inspect_result and blueprint:
        try:
            idx.update(int(s["layer_index"])
                       for s in price_layer_specs(inspect_result, blueprint, page_name)
                       if s.get("layer_index") is not None)
        except Exception:
            pass
    return idx


def _native_page_name(page: dict, doc, NC, roots: set, single_page: bool) -> str | None:
    page_name = page.get("page_root") or page.get("name") or page.get("slug") or ""
    if single_page and not page.get("page_root"):
        _, matched = NC._find_page_nodes(doc.tree, page_name, roots)
        if matched is False:
            return None
    return page_name


def _scale_calibration_dict(cal: dict, factor: float) -> dict:
    """Escala las métricas en píxeles de ``calibration`` al nuevo ``preview_scale``."""
    out = dict(cal)
    for key in ("first_baseline_dy", "left_dx", "right_dx"):
        if out.get(key) is not None:
            out[key] = round(float(out[key]) * factor, 4)
    if isinstance(out.get("baseline_deltas"), (list, tuple)):
        out["baseline_deltas"] = [round(float(v) * factor, 4)
                                  for v in out["baseline_deltas"]]
    if isinstance(out.get("rerender"), dict):
        rr = dict(out["rerender"])
        if rr.get("first_baseline_dy") is not None:
            rr["first_baseline_dy"] = round(float(rr["first_baseline_dy"]) * factor, 4)
        out["rerender"] = rr
    if isinstance(out.get("drop_shadow"), dict):
        ds = dict(out["drop_shadow"])
        for k in ("spread_px", "sigma_px", "dx", "dy"):
            if ds.get(k) is not None:
                ds[k] = round(float(ds[k]) * factor, 4)
        out["drop_shadow"] = ds
    return out


def _rescale_price_layers(price_layers: list, old_scale: float, new_scale: float) -> list:
    old = float(old_scale or 1.0) or 1.0
    same_scale = abs(old - float(new_scale)) < 1e-9
    factor = 1.0 if same_scale else (float(new_scale) / old)
    out = []
    for pl in price_layers or []:
        pl = dict(pl)
        # shape_type/box_bounds pasan intactos: box_bounds va en coords locales
        # pre-transform (el factor ya vive en `transform`), igual que font_size.
        # El fondo recien compilado tiene las capas de precio ocultas (fondo limpio),
        # por lo que SIEMPRE se deben pintar los precios encima sin inpainting.
        pl["composite_inpaint"] = False
        if not same_scale:
            bb = pl.get("bbox")
            if isinstance(bb, dict):
                pl["bbox"] = {k: (None if bb.get(k) is None
                                  else int(round(float(bb[k]) * factor)))
                              for k in ("top", "left", "bottom", "right")}
            tr = pl.get("transform")
            if isinstance(tr, (list, tuple)) and len(tr) >= 6:
                # style_runs[].font_size queda intacto: el tamano lo aporta la escala
                # del transform (hypot(tr[0], tr[1])), igual que en onboarding.
                pl["transform"] = [round(float(tr[i]) * factor, 6) for i in range(4)] + [
                    round(float(tr[i]) * factor, 4) for i in (4, 5)]
            cal = pl.get("calibration")
            if isinstance(cal, dict) and cal:
                pl["calibration"] = _scale_calibration_dict(cal, factor)
        out.append(pl)
    return out


def _detect_anchor_from_alpha(alpha) -> str | None:
    """Deduce la alineacion horizontal real a partir de la tinta rasterizada.

    Photoshop a veces guarda ``Justification=0`` (left) pero rasteriza todas las
    lineas pegadas al borde derecho. Se comparan los bordes de cada banda de
    tinta: si el borde derecho no varia pero el izquierdo si, es ``right``.
    Devuelve ``"right"``, ``"center"`` o ``None`` (izquierda/ambiguo).
    """
    import numpy as np

    a = np.asarray(alpha)
    if a.ndim != 2 or a.size == 0:
        return None
    rows = (a > 20).any(axis=1)
    bands: list[list[int]] = []
    for y in np.nonzero(rows)[0].tolist():
        # fusiona huecos de 1-2 px entre lineas de una misma banda
        if bands and y - bands[-1][1] <= 3:
            bands[-1][1] = y
        else:
            bands.append([y, y])
    bands = [b for b in bands if b[1] - b[0] + 1 >= 4]
    if len(bands) < 2:
        return None
    ls, rs, cs, ws = [], [], [], []
    for y0, y1 in bands:
        cols = np.nonzero((a[y0:y1 + 1] > 20).any(axis=0))[0]
        if cols.size == 0:
            continue
        xl, xr = int(cols.min()), int(cols.max())
        ls.append(xl)
        rs.append(xr)
        cs.append((xl + xr) / 2.0)
        ws.append(xr - xl + 1)
    if len(ls) < 2:
        return None
    if max(ws) - min(ws) < 20:
        return None  # todas las lineas miden casi lo mismo: ambiguo
    l_spread = max(ls) - min(ls)
    r_spread = max(rs) - min(rs)
    c_spread = max(cs) - min(cs)
    tol = max(6.0, 0.03 * max(ws))
    if r_spread <= tol and l_spread >= max(20.0, 3.0 * r_spread):
        return "right"
    if (c_spread <= tol
            and l_spread >= max(15.0, 2.5 * c_spread)
            and r_spread >= max(15.0, 2.5 * c_spread)):
        return "center"
    return None


def _infer_raster_anchor(doc, f, layer_index: int) -> str | None:
    """Ancla real de una capa leyendo su canal alfa (``-1``) del documento."""
    try:
        rec = doc.records[layer_index]
        if rec.get("index") != layer_index:
            rec = next(r for r in doc.records if r.get("index") == layer_index)
        bb = rec.get("bbox") or {}
        h = int(bb.get("bottom", 0)) - int(bb.get("top", 0))
        w = int(bb.get("right", 0)) - int(bb.get("left", 0))
        if h <= 0 or w <= 0:
            return None
        alpha = doc.read_channel(f, rec, -1, h, w)
        if alpha is None:
            return None
        return _detect_anchor_from_alpha(alpha)
    except Exception:
        return None


def _refresh_engine_fields(page: dict, inspect_result: dict) -> None:
    """Re-sincroniza paragraph_runs/shape_type/box_bounds con el inspector."""
    layers = {int(l["index"]): l for l in inspect_result.get("layers") or []
              if l.get("index") is not None}
    for pl in page.get("price_layers") or []:
        li = pl.get("layer_index")
        layer = layers.get(int(li)) if li is not None else None
        if layer is None:
            continue
        eng = (layer.get("text") or {}).get("engine") or {}
        for key in ("paragraph_runs", "shape_type", "box_bounds"):
            if eng.get(key) is not None:
                pl[key] = eng[key]


def _apply_raster_anchors(page: dict, doc, rf) -> None:
    """Fija ``calibration.anchor`` con la alineacion real del raster."""
    if doc is None:
        return
    for pl in page.get("price_layers") or []:
        li = pl.get("layer_index")
        cal = pl.get("calibration")
        if li is None or (isinstance(cal, dict) and cal.get("anchor")):
            continue
        justs = {str((r or {}).get("justification") or "").lower()
                 for r in pl.get("paragraph_runs") or []}
        if justs & {"right", "center"}:
            continue
        detected = _infer_raster_anchor(doc, rf, int(li))
        if detected in ("right", "center"):
            if not isinstance(cal, dict):
                cal = pl["calibration"] = {}
            cal["anchor"] = detected


def _aligned_price_layers(page: dict, inspect_result, blueprint, manifest: dict,
                          new_scale: float) -> list:
    """price_layers con bbox/transform alineados al nuevo ``preview_scale``."""
    name = page.get("name") or ""
    if inspect_result and blueprint:
        try:
            from autocarta.onboarding import _build_price_layers_for_page
            layers_by_index = {int(l["index"]): l
                               for l in inspect_result.get("layers") or []
                               if l.get("index") is not None}
            p_slots = [s for s in blueprint.get("slots") or []
                       if s.get("page_name") == name]
            return _build_price_layers_for_page(
                p_slots, layers_by_index, float(new_scale), clean_background=True,
                groups=(inspect_result or {}).get("groups") or [],
            )
        except Exception:
            pass
    old_scale = float((page.get("background_info") or {}).get("preview_scale")
                      or manifest.get("preview_scale") or 1.0)
    return _rescale_price_layers(page.get("price_layers") or [], old_scale, new_scale)


def _updated_page(page: dict, bg_name: str, bg_arr, doc, new_scale: float,
                  preview_dpi: float, manifest: dict, icc_name: str) -> None:
    old_info = page.get("background_info") or {}
    page["background"] = bg_name
    page["background_exists"] = True
    page["shared_background"] = False
    page["compositor_version"] = int(getattr(
        __import__("autocarta.exporter.native_compositor", fromlist=["COMPOSITOR_VERSION"]),
        "COMPOSITOR_VERSION", 2))
    page["background_info"] = {
        "width": int(bg_arr.shape[1]),
        "height": int(bg_arr.shape[0]),
        "dpi": preview_dpi,
        "color_mode": doc.color_mode,
        "icc_profile_name": icc_name,
        "source_dpi": float(old_info.get("source_dpi") or doc.dpi
                            or manifest.get("source_dpi") or 300.0),
        "preview_scale": round(float(new_scale), 6),
    }


def _save_page_bg(NC, bg_arr, out_compiled_dir: str, slug: str, doc,
                  preview_dpi: float) -> str:
    bg_name = slug + "_bg_cmyk.tif"
    bg_path = os.path.join(out_compiled_dir, bg_name)
    NC.save_cmyk_tiff(bg_arr, bg_path, color_mode=doc.color_mode,
                      dpi=preview_dpi, icc_profile=doc.icc_profile)
    return bg_path


def _maybe_finish_preview(manifest: dict) -> bool:
    pages = manifest.get("pages") or []
    if pages and all(p.get("shared_background") is False for p in pages):
        if len({p.get("background") for p in pages}) == len(pages):
            manifest.pop("preview_note", None)
            manifest["generated_by"] = "autocarta.exporter.native_compositor"
            return True
    return False


def compile_single_page_preview_native(source_file: str, blueprint: dict,
                                       out_compiled_dir: str, page_slug_target: str,
                                       inspect_result: dict | None = None,
                                       max_dim: int = 1400) -> dict:
    """Compila SOLO el fondo de una pagina a resolucion de pantalla (rapida).

    Reutiliza el ``manifest.json`` ya escrito por la importacion (fondos
    compartidos o individuales) y recompone unicamente la pagina pedida,
    ocultando sus capas de precio activas. Guarda ``<slug>_bg_cmyk.tif`` y
    actualiza esa pagina en el manifest (escritura atomica).
    """
    from autocarta.exporter import native_compositor as NC

    t0 = time.perf_counter()
    out_compiled_dir = os.path.abspath(out_compiled_dir)
    manifest_path = os.path.join(out_compiled_dir, "manifest.json")
    if not os.path.exists(manifest_path):
        raise FileNotFoundError("manifest.json no existe en %s" % out_compiled_dir)
    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)

    page = _manifest_page_by_slug(manifest, page_slug_target)
    if page is None:
        raise KeyError("pagina '%s' no esta en el manifest" % page_slug_target)

    slug = page.get("slug") or page_slug_target
    page_name = page.get("name") or slug
    all_roots = _page_roots(manifest, inspect_result)
    hide_idx = _page_hide_indices(page, inspect_result, blueprint, page_name)

    doc = NC.open_layered_document(source_file)
    page_name = _native_page_name(
        page, doc, NC, all_roots, len(manifest.get("pages") or []) == 1)
    new_scale = _preview_scale_for(doc, max_dim)
    preview_dpi = round(float(doc.dpi or 300.0) * new_scale, 2)
    bg_arr, _orig = NC.render_page_bg_and_orig_native(
        doc,
        page_name=page_name,
        all_page_names=all_roots,
        hide_layer_indices=hide_idx,
        also_render_orig=False,
        max_dim=max_dim,
    )
    bg_path = _save_page_bg(NC, bg_arr, out_compiled_dir, slug, doc, preview_dpi)

    icc_name = ((page.get("background_info") or {}).get("icc_profile_name")
                or manifest.get("icc_profile_name")
                or (inspect_result or {}).get("icc_profile_name") or "")
    page["price_layers"] = _aligned_price_layers(
        page, inspect_result, blueprint, manifest, new_scale)
    if inspect_result and not blueprint:
        _refresh_engine_fields(page, inspect_result)
    with open(source_file, "rb") as _rf:
        _apply_raster_anchors(page, doc, _rf)
    _updated_page(page, slug + "_bg_cmyk.tif", bg_arr, doc, new_scale,
                  preview_dpi, manifest, icc_name)
    del bg_arr

    all_pages_compiled = _maybe_finish_preview(manifest)
    manifest_path = _write_manifest_atomic(manifest, out_compiled_dir)
    return {
        "ok": True,
        "slug": slug,
        "background": bg_path,
        "manifest_path": manifest_path,
        "all_pages_compiled": bool(all_pages_compiled),
        "elapsed_s": round(time.perf_counter() - t0, 3),
    }


def _render_pages_parallel(NC, source_file: str, jobs: list, roots: set,
                           max_dim: int, doc):
    """Render paralelo multipagina; si el motor aun no lo trae, cae a secuencial."""
    fn = getattr(NC, "render_pages_preview_parallel", None)
    if callable(fn):
        try:
            return fn(source_file, jobs, roots, max_dim=max_dim, doc=doc)
        except Exception:
            pass
    out = {}
    for job in jobs:
        page_name = job.get("page_name")
        arr, _orig = NC.render_page_bg_and_orig_native(
            doc,
            page_name=page_name,
            all_page_names=roots,
            hide_layer_indices=job["hide_layer_indices"],
            also_render_orig=False,
            max_dim=max_dim,
        )
        key = job.get("key") or job.get("slug") or page_name or ""
        out[key] = arr
    return doc, out


def compile_template_preview_native_fast(source_file: str, blueprint: dict,
                                         out_compiled_dir: str,
                                         inspect_result: dict | None = None,
                                         max_dim: int = 1400,
                                         skip_slugs: set[str] | None = None,
                                         force: bool = False) -> dict:
    """Compila en paralelo los fondos de TODAS las paginas pendientes.

    Salta las paginas de ``skip_slugs`` y (salvo ``force=True``) las que ya
    tengan fondo individual no compartido. Deja el manifest listo para el
    motor rapido (sin ``preview_note``) y escribe cada TIFF y el JSON de forma
    atomica.
    """
    from autocarta.exporter import native_compositor as NC

    t0 = time.perf_counter()
    out_compiled_dir = os.path.abspath(out_compiled_dir)
    manifest_path = os.path.join(out_compiled_dir, "manifest.json")
    if not os.path.exists(manifest_path):
        raise FileNotFoundError("manifest.json no existe en %s" % out_compiled_dir)
    with open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)

    skip = set(skip_slugs or ())
    roots = _page_roots(manifest, inspect_result)
    todo = []
    for page in manifest.get("pages") or []:
        slug = page.get("slug") or page_slug(page.get("name") or "")
        if slug in skip:
            continue
        bg = page.get("background")
        if (not force and page.get("shared_background") is False and bg
                and os.path.exists(os.path.join(out_compiled_dir, bg))):
            # Sanear composite_inpaint obsoleto de versiones anteriores en fondos limpios.
            for pl in page.get("price_layers") or []:
                if pl.get("composite_inpaint"):
                    pl["composite_inpaint"] = False
            continue
        name = page.get("name") or slug
        todo.append({
            "page_name": str(page.get("page_root") or name),
            "slug": slug,
            "name": name,
            "hide_layer_indices": _page_hide_indices(page, inspect_result,
                                                     blueprint, name),
            "page": page,
        })

    compiled = 0
    doc = None
    new_scale = None
    if todo:
        doc = NC.open_layered_document(source_file)
        new_scale = _preview_scale_for(doc, max_dim)
        preview_dpi = round(float(doc.dpi or 300.0) * new_scale, 2)
        jobs = []
        single_page = len(manifest.get("pages") or []) == 1
        for j in todo:
            j["page_name"] = _native_page_name(j["page"], doc, NC, roots, single_page)
            jobs.append({"key": j["slug"], "page_name": j["page_name"],
                         "hide_layer_indices": j["hide_layer_indices"]})
        doc, bg_map = _render_pages_parallel(NC, source_file, jobs, roots, max_dim, doc)
        bg_map = bg_map or {}
        for j in todo:
            page = j["page"]
            bg_arr = bg_map.get(j["slug"])
            if bg_arr is None:
                bg_arr = bg_map.get(j["page_name"])
            if bg_arr is None:
                bg_arr = bg_map.get(j["name"])
            if bg_arr is None:
                bg_arr, _orig = NC.render_page_bg_and_orig_native(
                    doc, page_name=j["page_name"], all_page_names=roots,
                    hide_layer_indices=j["hide_layer_indices"],
                    also_render_orig=False, max_dim=max_dim)
            _save_page_bg(NC, bg_arr, out_compiled_dir, j["slug"], doc, preview_dpi)
            icc_name = ((page.get("background_info") or {}).get("icc_profile_name")
                        or manifest.get("icc_profile_name")
                        or (inspect_result or {}).get("icc_profile_name") or "")
            page["price_layers"] = _aligned_price_layers(
                page, inspect_result, blueprint, manifest, new_scale)
            if inspect_result and not blueprint:
                _refresh_engine_fields(page, inspect_result)
            _updated_page(page, j["slug"] + "_bg_cmyk.tif", bg_arr, doc,
                          new_scale, preview_dpi, manifest, icc_name)
            del bg_arr
            compiled += 1
        with open(source_file, "rb") as _rf:
            for j in todo:
                _apply_raster_anchors(j["page"], doc, _rf)

    # Raiz del manifest: escala/dimensiones de la vista previa y del maestro,
    # para que export_formats detecte previews reducidas sin abrir paginas.
    first_bg: dict = {}
    for _page in manifest.get("pages") or []:
        _bi = _page.get("background_info") if isinstance(_page, dict) else None
        if isinstance(_bi, dict) and _bi:
            first_bg = _bi
            break
    eff_scale = float(new_scale) if new_scale else float(
        first_bg.get("preview_scale") or manifest.get("preview_scale") or 0.0)
    if eff_scale > 0:
        manifest["preview_scale"] = round(float(eff_scale), 6)
    if int(first_bg.get("width") or 0) > 0:
        manifest["width"] = int(first_bg.get("width") or 0)
    if int(first_bg.get("height") or 0) > 0:
        manifest["height"] = int(first_bg.get("height") or 0)
    if doc is not None:
        if int(getattr(doc, "width", 0) or 0) > 0:
            manifest["source_width"] = int(doc.width)
        if int(getattr(doc, "height", 0) or 0) > 0:
            manifest["source_height"] = int(doc.height)
        if float(getattr(doc, "dpi", 0) or 0) > 0:
            manifest["source_dpi"] = float(doc.dpi)
    _maybe_finish_preview(manifest)
    from autocarta.exporter.native_compositor import COMPOSITOR_VERSION
    manifest["generated_by"] = "autocarta.exporter.native_compositor"
    manifest["compositor_version"] = COMPOSITOR_VERSION
    manifest["preview_only"] = True
    manifest.pop("preview_note", None)
    manifest_path = _write_manifest_atomic(manifest, out_compiled_dir)
    return {
        "ok": True,
        "pages_compiled": int(compiled),
        "manifest_path": manifest_path,
        "elapsed_s": round(time.perf_counter() - t0, 3),
    }
