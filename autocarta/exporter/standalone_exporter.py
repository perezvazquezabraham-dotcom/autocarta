"""Exportador rapido 0% Photoshop, generico para plantillas de 1..N paginas.

Lee un ``manifest.json`` con fondos congelados CMYK por pagina, los metadatos
del inspector (style_runs / paragraph_runs / transform / bbox / effects lfx2)
y el plan de cambios de ``autocarta.blueprint.validator.plan_updates``.
Renderiza las capas de precio (columna o inline, multiples StyleRuns por
linea, DropShadow Normal/Multiply) sobre el fondo CMYK uint8 y exporta:

  * JPGs de revision sRGB fieles (``<slug>_Pag_NN.jpg``) y, con
    ``highlight_changes``, ``<slug>_Pag_NN_cambios.jpg`` con recuadros
    semitransparentes y etiquetas ``$old -> $new``.
  * PDF CMYK multi-pagina ``<slug>_imprenta_CMYK.pdf`` (/ICCBased /N 4,
    perfil ICC compartido como unico objeto stream, FlateDecode, MediaBox
    en puntos exactos). Nunca convierte a RGB.
  * TIFF CMYK 8-bit por canal, 300 DPI, LZW, ICC incrustado (original o
    convertido al perfil destino via LittleCMS2).

Seguridad: jamas escribe fuera de ``out_dir``; bloquea si ``out_dir`` apunta
a un archivo maestro o vive dentro del directorio de los originales.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import sqlite3
import time
import zlib
from dataclasses import dataclass, field
from decimal import Decimal

import numpy as np
import cv2
from PIL import Image, ImageDraw, ImageFont

from autocarta import links_model
from autocarta.engines import standalone_renderer as SR
from autocarta.engines.text_edit import apply_replacements, adjust_ranges
from autocarta.inspector import fonts_check
from autocarta.blueprint.store import BlueprintStore
from autocarta.blueprint.validator import plan_updates
from . import icc_profiles

Image.MAX_IMAGE_PIXELS = None

_FONT_CACHE: dict = {}
_INSTALLED_FONTS: dict | None = None
_JUST_BY_CODE = {0: "left", 1: "right", 2: "center"}


def _installed() -> dict:
    global _INSTALLED_FONTS
    if _INSTALLED_FONTS is None:
        _INSTALLED_FONTS = fonts_check.scan_installed_fonts()
    return _INSTALLED_FONTS


def resolve_font_path(font_name: str) -> str:
    return SR.resolve_font_path(font_name, _installed())


_FONT_FALLBACK_STATE: dict = {"allowed": False, "used": set()}


def _fallback_font_path() -> str:
    def key(value) -> str:
        return "".join(ch for ch in str(value or "").lower() if ch.isalnum())

    fonts = _installed().get("fonts") or []
    for wanted in ("Arial", "Segoe UI", "Calibri", "Liberation Sans", "DejaVu Sans"):
        needle = key(wanted)
        for entry in fonts:
            names = [entry.get(k) for k in ("postscript", "family", "typo_family", "full")]
            if any(needle and needle in key(name) for name in names):
                path = entry.get("file")
                if path and os.path.isfile(path):
                    return path
    for entry in fonts:
        path = entry.get("file")
        if path and os.path.isfile(path) and os.path.splitext(path)[1].lower() in (".ttf", ".otf"):
            return path
    raise FileNotFoundError("ninguna fuente instalada para respaldo JPG")


def _resolve_font_for_render(font_name: str) -> str:
    try:
        return resolve_font_path(font_name)
    except FileNotFoundError:
        state = _FONT_FALLBACK_STATE
        if not state.get("allowed"):
            raise
        state.setdefault("used", set()).add(str(font_name))
        return _fallback_font_path()


def _font(path: str, size: float) -> ImageFont.FreeTypeFont:
    key = (path, round(float(size), 2))
    f = _FONT_CACHE.get(key)
    if f is None:
        f = ImageFont.truetype(path, key[1])
        _FONT_CACHE[key] = f
    return f


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "carta"


def _page_number(page: dict, fallback: int) -> int:
    m = re.search(r"(\d+)", str(page.get("page") or page.get("name") or ""))
    return int(m.group(1)) if m else fallback


def _norm_layer(layer: dict) -> dict:
    """Acepta formato job.json (plano) o del inspector (text.engine anidado)."""
    eng = (layer.get("text") or {}).get("engine") or {}
    out = dict(layer)
    out["style_runs"] = layer.get("style_runs") or eng.get("style_runs") or []
    out["paragraph_runs"] = layer.get("paragraph_runs") or eng.get("paragraph_runs") or []
    out["transform"] = layer.get("transform") or (layer.get("text") or {}).get("transform") \
        or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
    out["original_text"] = layer.get("match_text") or (layer.get("text") or {}).get("text") or ""
    return out


def _run_at(runs: list, i: int) -> dict:
    for r in runs:
        if r["from"] <= i < r["to"]:
            return r
    return runs[-1]


def _any_installed_font_path(sr: list) -> str:
    for r in sr:
        try:
            return _resolve_font_for_render(r["font_name"])
        except FileNotFoundError:
            continue
    raise FileNotFoundError("ninguna fuente de la capa esta instalada")


def _line_layout(line: str, ls: int, sr: list, pr: list,
                 scale: float, size_ratio: float):
    chars = []
    x = 0.0
    max_size = 0.0
    for k, ch in enumerate(line):
        run = _run_at(sr, ls + k)
        size = float(run["font_size"]) * size_ratio * scale
        try:
            fpath = _resolve_font_for_render(run["font_name"])
        except FileNotFoundError:
            # runs de solo whitespace (p. ej. MyriadPro en "\r \r") sin fuente
            # instalada: el avance del espacio no dibuja glifos visibles.
            if ch not in " \t":
                raise
            fpath = _any_installed_font_path(sr)
        font = _font(fpath, size)
        tracking = float(run.get("tracking") or 0) / 1000.0 * size
        adv = font.getlength(ch) + tracking
        fill = np.array([int(round(v * 255)) for v in run["fill_color"]["Values"][1:5]],
                        dtype=np.float64)
        chars.append({"ch": ch, "font": font, "adv": adv, "fill": fill,
                      "run": run.get("index", 0), "gi": ls + k})
        x += adv
        max_size = max(max_size, size)
    just = "left"
    for p in pr:
        if p["from"] <= ls < p["to"]:
            just = p.get("justification") or _JUST_BY_CODE.get(p.get("justification_code", 0), "left")
            break
    return chars, x, max_size, just


def _line_masks(chars: list, max_size: float):
    """Mascara union + mascaras por StyleRun (multi-color en la misma linea)."""
    pad_x = 30
    baseline_y = int(max_size * 1.3) + 5
    w = int(sum(c["adv"] for c in chars)) + 2 * pad_x
    h = int(max_size * 2.4) + 20
    full = Image.new("L", (w, h), 0)
    seg_ims: dict = {}
    boxes = []
    x = 0.0
    for c in chars:
        core, off = c["font"].getmask2(c["ch"], mode="L", anchor="ls")
        m = Image.frombytes("L", core.size, bytes(core))
        px = int(round(x)) + pad_x
        py = baseline_y + off[1]
        full.paste(m, (px, py))
        seg = seg_ims.get(c["run"])
        if seg is None:
            seg = seg_ims[c["run"]] = Image.new("L", (w, h), 0)
        seg.paste(m, (px, py))
        boxes.append((x + off[0], py, x + off[0] + core.size[0], py + core.size[1]))
        x += c["adv"]
    segments = []
    seen = []
    for c in chars:
        if c["run"] not in seen:
            seen.append(c["run"])
            segments.append((c["fill"], np.asarray(seg_ims[c["run"]]).astype(np.float64) / 255.0))
    return (np.asarray(full).astype(np.float64) / 255.0, segments, x,
            baseline_y, pad_x, boxes)


def _first_line_ink(lines: list, offsets: list, idx: int, sr: list, pr: list,
                    scale: float, size_ratio: float) -> dict | None:
    """Extremos tight de la tinta de la linea (relativos a baseline/lapiz)."""
    chars, _adv, max_size, just = _line_layout(lines[idx], offsets[idx], sr, pr,
                                               scale, size_ratio)
    mask, _seg, adv, baseline_y, pad_x, _boxes = _line_masks(chars, max_size)
    ink = mask > 0.5
    rows = np.nonzero(ink.any(axis=1))[0]
    cols = np.nonzero(ink.any(axis=0))[0]
    if rows.size == 0 or cols.size == 0:
        return None
    return {
        "top": int(rows.min()) - baseline_y,
        "bottom": int(rows.max()) + 1 - baseline_y,
        "minx": int(cols.min()) - pad_x,
        "maxx": int(cols.max()) + 1 - pad_x,
        "adv": adv,
        "just": just,
    }


def _fallback_first_dy(lines: list, offsets: list, idx: int, sr: list, pr: list,
                       scale: float, size_ratio: float, first_size: float,
                       ty: float, bb: dict) -> float:
    """Baseline sin calibracion: punto = ``ty``; caja = glifo tope en ``bbox.top``.

    El modelo antiguo (``0.7325 * size``) solo valia para texto de caja; en texto
    de punto (``ty`` ya es la baseline) desplazaba ~45 px hacia abajo.
    """
    top = bb.get("top") if bb else None
    if top is None:
        return 0.7325 * first_size
    if (ty - float(top)) >= 0.45 * first_size:
        return 0.0
    try:
        m = _first_line_ink(lines, offsets, idx, sr, pr, scale, size_ratio)
        if m:
            return -float(m["top"])
    except Exception:
        pass
    return 0.9 * first_size


def _shadow_params(layer: dict, cal: dict) -> dict | None:
    fx = layer.get("effects") or {}
    if fx.get("masterFXSwitch") is False:
        return None
    dr = next((e for e in fx.get("effects", [])
               if e.get("key") == "DrSh" and e.get("enabled")), None)
    if dr is None:
        return None
    p = dr.get("params") or {}
    sc = cal.get("drop_shadow") or {}
    blur = float((p.get("blur") or {}).get("value", 0.0))
    md = p.get("Md")
    if isinstance(md, dict):
        md = md.get("value")
    clr = (p.get("Clr") or {}).get("Values")
    color = sc.get("color_cmyk")
    if color is None:
        color = [int(round(v * 255)) for v in clr[1:5]] if clr else [59, 60, 83, 0]
    return {
        "opacity": float(sc.get("opacity", float((p.get("Opct") or {}).get("value", 75.0)) / 100.0)),
        "spread_px": float(sc.get("spread_px", blur * 0.52)),
        "sigma_px": float(sc.get("sigma_px", max(1.0, blur * 0.19))),
        "color_cmyk": np.array(color, dtype=np.float64),
        "blend": sc.get("blend") or ("multiply" if md in ("Mltp", "Multiply") else "normal"),
    }


def render_layer(arr: np.ndarray, layer: dict, size_ratio: float = 1.0,
                 ascii_arrow: bool = False) -> list:
    """Pinta una capa de precio (columna o inline) sobre arr CMYK uint8.

    Devuelve las regiones de cambio [{box, label, slot_key}] para el
    resaltado de cambios. Soporta multiples StyleRuns por linea, alineacion
    left/center/right desde paragraph_runs y DropShadow Normal/Multiply.
    Con ``ascii_arrow`` la etiqueta usa ``$old -> $new`` (ASCII, sin glifo
    faltante en Futura); el recuadro cubre el token completo (prefijo ``$``
    y sufijo incluidos).
    """
    layer = _norm_layer(layer)
    reps = layer.get("replacements") or []
    text = layer.get("new_text") or apply_replacements(layer["original_text"], reps)
    sr = adjust_ranges([{"from": r["start"], "to": r["end"], **r}
                        for r in layer["style_runs"]], reps, clamp_crossings=True)
    pr = adjust_ranges([{"from": r["start"], "to": r["end"], **r}
                        for r in layer["paragraph_runs"]], reps, clamp_crossings=True)
    tr = layer["transform"]
    scale = float(np.hypot(tr[0], tr[1])) or 1.0
    tx, ty = float(tr[4]), float(tr[5])
    bb = layer["bbox"]
    cal = layer.get("calibration") or {}

    lines = text.split("\r")
    offsets, ls = [], 0
    for ln in lines:
        offsets.append(ls)
        ls += len(ln) + 1
    non_empty = [i for i, ln in enumerate(lines) if ln != ""]
    if not non_empty:
        return []
    # lineas que el raster del maestro realmente compone (texto que desborda)
    rendered_lines = cal.get("rendered_lines")
    if rendered_lines:
        non_empty = non_empty[:int(rendered_lines)]
        if not non_empty:
            return []
    first_run = _run_at(sr, offsets[non_empty[0]])
    first_size = float(first_run["font_size"]) * size_ratio * scale
    first_dy = cal.get("first_baseline_dy")
    if first_dy is None:
        first_dy = _fallback_first_dy(lines, offsets, non_empty[0], sr, pr,
                                      scale, size_ratio, first_size, ty, bb)
    y0 = ty + float(first_dy)

    deltas = cal.get("baseline_deltas")
    baselines = {}
    if deltas and len(non_empty) == len(deltas) + 1:
        acc = y0
        for k, i in enumerate(non_empty):
            baselines[i] = acc
            if k < len(deltas):
                acc += float(deltas[k])
    else:
        y = y0
        for i, ln in enumerate(lines):
            baselines[i] = y
            probe = offsets[i] + max(0, len(ln) - 1)
            run = _run_at(sr, probe)
            lead = float(run.get("leading") or 0.0)
            if run.get("auto_leading") or lead <= 0:
                lead = 1.2 * float(run["font_size"])
            y += lead * size_ratio * scale

    rendered = []
    for i in non_empty:
        chars, adv, max_size, just = _line_layout(lines[i], offsets[i], sr, pr, scale, size_ratio)
        mask, segments, adv, baseline_y, pad_x, boxes = _line_masks(chars, max_size)
        anchor = cal.get("anchor") or just
        if anchor == "center":
            dx = float(cal.get("center_dx", (bb["left"] + bb["right"]) / 2.0 - tx))
            x_pen = tx + dx - adv / 2.0
        elif anchor == "right":
            dx = float(cal.get("right_dx", bb["right"] - tx))
            x_pen = tx + dx - adv
        else:
            x_pen = tx + float(cal.get("left_dx", 0.0))
        rendered.append({"i": i, "ls": offsets[i], "mask": mask, "segments": segments,
                         "x_pen": x_pen, "y": baselines[i], "baseline_y": baseline_y,
                         "pad_x": pad_x, "boxes": boxes, "chars": chars})

    regions = []
    for rep in reps:
        prefix = rep.get("prefix", "")
        suffix = rep.get("suffix", "")
        shift = sum(len(r2["new"]) - (r2["end"] - r2["start"])
                    for r2 in reps if r2["end"] <= rep["start"])
        s = rep["start"] + shift - len(prefix)
        e = rep["start"] + shift + len(rep["new"]) + len(suffix)
        rbox = None
        for r in rendered:
            for c, bx in zip(r["chars"], r["boxes"]):
                if s <= c["gi"] < e:
                    abs_box = (r["x_pen"] + bx[0], r["y"] - r["baseline_y"] + bx[1],
                               r["x_pen"] + bx[2], r["y"] - r["baseline_y"] + bx[3])
                    rbox = abs_box if rbox is None else (
                        min(rbox[0], abs_box[0]), min(rbox[1], abs_box[1]),
                        max(rbox[2], abs_box[2]), max(rbox[3], abs_box[3]))
        if rbox is not None:
            pad = 8
            box = (int(rbox[0]) - pad, int(rbox[1]) - pad,
                   int(rbox[2]) + pad, int(rbox[3]) + pad)
            arrow = " -> " if ascii_arrow else " → "
            regions.append({"box": box,
                            "label": "%s%s%s%s%s" % (prefix, rep["old"], arrow, prefix, rep["new"]),
                            "slot_key": rep.get("slot_key")})

    sc = _shadow_params(layer, cal)
    if sc is not None:
        m = SR.layer_margin(layer)
        t0, t1 = max(0, bb["top"] - m), min(arr.shape[0], bb["bottom"] + m)
        l0, l1 = max(0, bb["left"] - m), min(arr.shape[1], bb["right"] + m)
        if t1 > t0 and l1 > l0:
            alpha = np.zeros((t1 - t0, l1 - l0), dtype=np.float64)
            for r in rendered:
                x0 = int(round(r["x_pen"])) - r["pad_x"] - l0
                y0 = int(round(r["y"])) - r["baseline_y"] - t0
                h, w = r["mask"].shape
                sx0, sy0 = max(0, x0), max(0, y0)
                sx1, sy1 = min(l1 - l0, x0 + w), min(t1 - t0, y0 + h)
                if sx1 > sx0 and sy1 > sy0:
                    alpha[sy0:sy1, sx0:sx1] = np.maximum(
                        alpha[sy0:sy1, sx0:sx1],
                        r["mask"][sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0])
            k = max(1, int(round(sc["spread_px"])))
            kern = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * k + 1, 2 * k + 1))
            spread = cv2.dilate((alpha * 255).astype(np.uint8), kern).astype(np.float64) / 255.0
            a = sc["opacity"] * cv2.GaussianBlur(spread, (0, 0), sc["sigma_px"])
            region = arr[t0:t1, l0:l1]
            reg = region.astype(np.float64)
            if sc["blend"] == "multiply":
                blended = reg * (sc["color_cmyk"] / 255.0)
            else:
                blended = np.broadcast_to(sc["color_cmyk"], reg.shape)
            region[:] = np.clip(reg * (1 - a[..., None]) + blended * a[..., None],
                                0, 255).astype(np.uint8)
            for r in rendered:
                x0 = int(round(r["x_pen"])) - r["pad_x"] - l0
                y0 = int(round(r["y"])) - r["baseline_y"] - t0
                for fill, seg in r["segments"]:
                    SR._paste_alpha(region, seg, x0, y0, fill)
            return regions

    for r in rendered:
        x0 = int(round(r["x_pen"])) - r["pad_x"]
        y0 = int(round(r["y"])) - r["baseline_y"]
        for fill, seg in r["segments"]:
            SR._paste_alpha(arr, seg, x0, y0, fill)
    return regions


def _rects_overlap(a, b, pad: int = 2) -> bool:
    return not (a[2] + pad <= b[0] or b[2] + pad <= a[0]
                or a[3] + pad <= b[1] or b[3] + pad <= a[1])


def _region_has_ink(arr: np.ndarray, rect, thresh: float = 40.0,
                    frac: float = 0.015) -> bool:
    """True si la region ya contiene texto/grafico del fondo (p. ej. PRECIO)."""
    H, W = arr.shape[:2]
    l, t, r, b = rect
    reg = arr[max(0, t):min(H, b), max(0, l):min(W, r)]
    if reg.size == 0:
        return False
    lum = reg.mean(axis=2)
    return float((np.abs(lum - np.median(lum)) > thresh).mean()) > frac


def draw_change_highlights(rgb: Image.Image, regions: list) -> tuple[Image.Image, list]:
    """Recuadro semitransparente amarillo/naranja + borde magenta y etiqueta.

    La etiqueta se coloca arriba de la cajita; si pisa el borde superior,
    el encabezado PRECIO (u otro contenido del fondo), otra etiqueta u otro
    recuadro de cambio, se mueve a la derecha/izquierda (o abajo) sin
    solapamientos y siempre dentro de los limites de la imagen.
    """
    overlay = Image.new("RGBA", rgb.size, (0, 0, 0, 0))
    dr = ImageDraw.Draw(overlay)
    font = ImageFont.load_default(size=30)
    W, H = rgb.size
    arr = np.asarray(rgb)
    drawn = []
    placed = []
    all_boxes = [r["box"] for r in regions]
    for r in regions:
        l, t, rt, b = r["box"]
        dr.rectangle([l, t, rt, b], fill=(255, 190, 0, 70),
                     outline=(230, 0, 90, 255), width=3)
        label = r["label"]
        cw = int(font.getlength(label)) + 16
        ch = 44
        xc = max(4, min(l, W - cw - 4))
        yc = max(4, min(t, H - ch - 4))
        candidates = [(xc, t - ch - 6), (rt + 8, yc),
                      (l - cw - 8, yc), (xc, b + 6)]
        rect = None
        for ci, (x, y) in enumerate(candidates):
            if x < 4 or y < 4 or x + cw > W - 4 or y + ch > H - 4:
                continue
            cand = (x, y, x + cw, y + ch)
            if any(_rects_overlap(cand, p) for p in placed + all_boxes):
                continue
            if ci == 0 and _region_has_ink(arr, cand):
                continue
            rect = cand
            break
        if rect is None:
            rect = (xc, max(4, min(t - ch - 6, H - ch - 4)),
                    xc + cw, max(4, min(t - ch - 6, H - ch - 4)) + ch)
        x, y = rect[0], rect[1]
        dr.rectangle([x, y, x + cw, y + ch], fill=(255, 255, 255, 235),
                     outline=(230, 0, 90, 255), width=2)
        dr.text((x + 8, y + 6), label, font=font, fill=(160, 0, 60, 255))
        placed.append(rect)
        drawn.append({"box": r["box"], "label_rect": rect, "label": label})
    out = Image.alpha_composite(rgb.convert("RGBA"), overlay).convert("RGB")
    return out, drawn


def build_cmyk_pdf(path: str, pages: list, iccs: list,
                   streams: list | None = None) -> dict:
    """PDF multi-pagina CMYK /ICCBased /N 4 con ICC compartido (sin duplicar).

    ``pages``: [(arr_cmyk_uint8, dpi)], ``iccs``: bytes ICC por pagina (se
    deduplican: perfiles identicos comparten un unico objeto stream).
    ``streams``: streams Flate ya comprimidos (reutilizacion entre PDFs).
    """
    n = len(pages)
    if n == 0 or len(iccs) != n:
        raise ValueError("paginas/perfiles ICC invalidos")
    icc_ids: dict = {}
    icc_objs: list = []
    for icc in iccs:
        if icc not in icc_ids:
            icc_ids[icc] = 3 + 3 * n + len(icc_objs)
            icc_objs.append(icc)
    kids = " ".join("%d 0 R" % (3 + 3 * i) for i in range(n))
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            ("<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, n)).encode("ascii")]
    infos = []
    out_streams = []
    for i, (arr, dpi) in enumerate(pages):
        h, w = arr.shape[:2]
        pw, ph = w * 72.0 / dpi, h * 72.0 / dpi
        page_id, img_id, cont_id = 3 + 3 * i, 4 + 3 * i, 5 + 3 * i
        objs.append(("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.4f %.4f] "
                     "/Resources << /XObject << /Im0 %d 0 R >> >> /Contents %d 0 R >>"
                     % (pw, ph, img_id, cont_id)).encode("ascii"))
        stream = streams[i] if streams is not None else zlib.compress(arr.tobytes(), 4)
        out_streams.append(stream)
        objs.append(("<< /Type /XObject /Subtype /Image /Width %d /Height %d "
                     "/ColorSpace [/ICCBased %d 0 R] /BitsPerComponent 8 "
                     "/Filter /FlateDecode /Length %d >>\nstream\n"
                     % (w, h, icc_ids[iccs[i]], len(stream))).encode("ascii")
                    + stream + b"\nendstream")
        content = ("q %.4f 0 0 %.4f 0 0 cm /Im0 Do Q" % (pw, ph)).encode("ascii")
        objs.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
        infos.append({"page": i + 1, "width_pt": pw, "height_pt": ph,
                      "width_px": w, "height_px": h, "stream_bytes": len(stream)})
    for icc in icc_objs:
        comp = zlib.compress(icc, 6)
        objs.append(b"<< /N 4 /Alternate /DeviceCMYK /Filter /FlateDecode /Length %d >>\nstream\n"
                    % len(comp) + comp + b"\nendstream")
    out = io.BytesIO()
    out.write(b"%PDF-1.6\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(out.tell())
        out.write(("%d 0 obj\n" % i).encode("ascii") + body + b"\nendobj\n")
    xref = out.tell()
    out.write(("xref\n0 %d\n" % (len(objs) + 1)).encode("ascii"))
    out.write(b"0000000000 65535 f \n")
    for off in offsets:
        out.write(("%010d 00000 n \n" % off).encode("ascii"))
    out.write(("trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
               % (len(objs) + 1, xref)).encode("ascii"))
    with open(path, "wb") as f:
        f.write(out.getvalue())
    return {"pages": n, "icc_objects": len(icc_objs), "bytes": len(out.getvalue()),
            "page_info": infos, "streams": out_streams}


@dataclass
class ExportOptions:
    export_review_jpg: bool = True
    highlight_changes: bool = True
    export_print_pdf: bool = True
    per_page_pdf: bool = False
    export_flat_tiff: bool = True
    jpg_quality: int = 92
    target_icc_profile: str | bytes | None = None
    size_ratio: float = 1.0
    ascii_arrow: bool = False
    allow_font_fallback: bool = False
    temp_background_dirs: list = field(default_factory=list)
    preserve_page_order: bool = False


@dataclass
class ExportReport:
    ok: bool
    slug: str
    out_dir: str
    pages: int
    files: list = field(default_factory=list)
    prices_changed: int = 0
    prices_skipped: int = 0
    icc_source: str = ""
    icc_final: str = ""
    timings: dict = field(default_factory=dict)
    total_s: float = 0.0
    highlight_regions: dict = field(default_factory=dict)
    page_size_px: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def _same_or_subpath(parent: str, child: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(parent), os.path.abspath(child)]) == os.path.abspath(parent)
    except ValueError:
        return False


def _guard_out_dir(out_dir: str, protected_files: list, protected_dirs: list) -> str:
    out = os.path.abspath(out_dir)
    if os.path.isfile(out):
        raise ValueError("out_dir apunta a un archivo (maestro?): %s" % out)
    for p in protected_files:
        if p and _same_or_subpath(out, p):
            raise ValueError("out_dir contiene un archivo maestro: %s" % p)
    for base in protected_dirs:
        if base and _same_or_subpath(base, out):
            raise ValueError("out_dir dentro del directorio maestro: %s" % base)
    return out


def export_manifest(manifest: dict | str, out_dir: str,
                    options: ExportOptions | None = None) -> ExportReport:
    global _FONT_FALLBACK_STATE
    previous = _FONT_FALLBACK_STATE
    opts = options or ExportOptions()
    _FONT_FALLBACK_STATE = {
        "allowed": bool(opts.allow_font_fallback and not opts.export_print_pdf
                        and not opts.export_flat_tiff),
        "used": set(),
    }
    try:
        return _export_manifest_impl(manifest, out_dir, options)
    finally:
        _FONT_FALLBACK_STATE = previous


def _export_manifest_impl(manifest: dict | str, out_dir: str,
                          options: ExportOptions | None = None) -> ExportReport:
    t_total = time.perf_counter()
    if isinstance(manifest, str):
        with open(manifest, encoding="utf-8") as f:
            manifest = json.load(f)
    opts = options or ExportOptions()
    stages = {k: 0.0 for k in ("load_bg_s", "render_s", "icc_convert_s",
                               "export_tiff_s", "export_jpg_s", "highlight_s",
                               "export_pdf_s")}

    def tick(key, t0):
        stages[key] = round(stages[key] + time.perf_counter() - t0, 3)

    pages = (list(manifest["pages"]) if opts.preserve_page_order
             else sorted(manifest["pages"], key=lambda p: _page_number(p, 0)))
    extra = list(manifest.get("protected_paths") or [])
    protected_files = [manifest.get("source")] + [p["background"] for p in pages] + extra
    temp_dirs = [os.path.abspath(d) for d in (opts.temp_background_dirs or [])]
    if temp_dirs:
        protected_files = [p for p in protected_files
                           if p and not any(_same_or_subpath(d, p) for d in temp_dirs)]
    protected_dirs = ([os.path.dirname(manifest["source"])] if manifest.get("source") else []) \
        + [p for p in extra if os.path.isdir(p)]
    out = _guard_out_dir(out_dir, protected_files, protected_dirs)
    os.makedirs(out, exist_ok=True)
    slug = manifest.get("slug") or _slugify(
        os.path.splitext(os.path.basename(manifest.get("source") or "carta"))[0])

    dst_icc = dst_name = None
    if opts.target_icc_profile is not None:
        dst_icc, dst_name = icc_profiles.load_icc_bytes(opts.target_icc_profile)

    files, pdf_pages, pdf_iccs = [], [], []
    regions_by_page: dict = {}
    prices_changed = 0
    icc_source_name = icc_final_name = ""
    page_size = []
    cache: dict = {}

    for idx, page in enumerate(pages, start=1):
        num = _page_number(page, idx)
        tag = "%s_Pag_%02d" % (slug, num)
        bg_path = page["background"]
        layers = [_norm_layer(L) for L in page.get("layers") or []]
        ratio = float(page.get("size_ratio") or manifest.get("size_ratio") or opts.size_ratio)
        key = (os.path.abspath(bg_path), os.stat(bg_path).st_mtime_ns,
               os.stat(bg_path).st_size,
               json.dumps(layers, sort_keys=True, ensure_ascii=False), ratio,
               dst_name)
        if key in cache:
            arr_final, icc_final, regions, changed, dpi, w, h = cache[key]
        else:
            t = time.perf_counter()
            bg_im = Image.open(bg_path)
            if bg_im.mode != "CMYK":
                raise ValueError("fondo no CMYK: %s (%s)" % (bg_path, bg_im.mode))
            arr = np.asarray(bg_im).copy()
            src_icc = bg_im.info.get("icc_profile")
            if not src_icc:
                raise ValueError("fondo sin perfil ICC: %s" % bg_path)
            dpi = float(page.get("dpi") or (bg_im.info.get("dpi") or (300.0,))[0])
            h, w = arr.shape[:2]
            icc_source_name = icc_profiles.icc_name(src_icc)
            tick("load_bg_s", t)

            t = time.perf_counter()
            if any(L.get("dish_move") for L in layers):
                bg_cmyk = arr.copy()
                for L in layers:
                    dm = L.get("dish_move")
                    if dm:
                        layout = _dish_ink_layout(
                            bg_cmyk, dm["baselines"], float(dm["font_px"]),
                            1.0, float(dm["price_left_px"])
                        )
                        if layout:
                            _move_dish_with_price(
                                arr, bg_cmyk, layout, dm["shifts"], float(dm["dx"])
                            )
            regions = []
            changed = 0
            for L in layers:
                lr = float(L.get("size_ratio") or ratio)
                regions.extend(render_layer(arr, L, lr, ascii_arrow=opts.ascii_arrow))
                changed += len(L.get("replacements") or [])
            tick("render_s", t)

            t = time.perf_counter()
            im = Image.fromarray(arr, mode="CMYK")
            im.info["icc_profile"] = src_icc
            im.info["dpi"] = (dpi, dpi)
            if dst_icc is not None:
                im = icc_profiles.convert_cmyk_profile(im, src_icc, dst_icc)
                arr_final = np.asarray(im).copy()
                icc_final = dst_icc
            else:
                arr_final, icc_final = arr, src_icc
            tick("icc_convert_s", t)
            cache[key] = (arr_final, icc_final, regions, changed, dpi, w, h)

        icc_final_name = icc_profiles.icc_name(icc_final)
        prices_changed += changed
        page_size.append([w, h])
        final_im = Image.fromarray(arr_final, mode="CMYK")
        final_im.info["icc_profile"] = icc_final
        final_im.info["dpi"] = (dpi, dpi)

        if opts.export_flat_tiff:
            t = time.perf_counter()
            p = os.path.join(out, tag + "_CMYK.tif")
            final_im.save(p, compression="tiff_lzw", dpi=(dpi, dpi), icc_profile=icc_final)
            files.append({"type": "flat_tiff", "path": p, "page": num,
                          "width_px": w, "height_px": h})
            tick("export_tiff_s", t)

        rgb = None
        if opts.export_review_jpg or opts.highlight_changes:
            t = time.perf_counter()
            rgb = icc_profiles.cmyk_to_srgb(final_im, icc_final)
            if opts.export_review_jpg:
                p = os.path.join(out, tag + ".jpg")
                rgb.save(p, quality=opts.jpg_quality, subsampling=0,
                         icc_profile=rgb.info.get("icc_profile"))
                files.append({"type": "review_jpg", "path": p, "page": num,
                              "width_px": w, "height_px": h})
            tick("export_jpg_s", t)

        if opts.highlight_changes:
            t = time.perf_counter()
            hl, drawn = draw_change_highlights(rgb, regions)
            p = os.path.join(out, tag + "_cambios.jpg")
            hl.save(p, quality=opts.jpg_quality, subsampling=0,
                    icc_profile=rgb.info.get("icc_profile"))
            files.append({"type": "changes_jpg", "path": p, "page": num,
                          "width_px": w, "height_px": h})
            regions_by_page[str(num)] = drawn
            tick("highlight_s", t)

        if opts.export_print_pdf:
            pdf_pages.append((arr_final, dpi))
            pdf_iccs.append(icc_final)

    if opts.export_print_pdf:
        t = time.perf_counter()
        p = os.path.join(out, slug + "_imprenta_CMYK.pdf")
        info = build_cmyk_pdf(p, pdf_pages, pdf_iccs)
        files.append({"type": "print_pdf", "path": p, "pages": info["pages"],
                      "icc_objects": info["icc_objects"]})
        if opts.per_page_pdf:
            for j, ((arr, dpi), icc, pi) in enumerate(zip(pdf_pages, pdf_iccs, info["page_info"])):
                pp = os.path.join(out, "%s_Pag_%02d_imprenta_CMYK.pdf" % (slug, pi["page"]))
                build_cmyk_pdf(pp, [(arr, dpi)], [icc], streams=[info["streams"][j]])
                files.append({"type": "print_pdf_page", "path": pp, "page": pi["page"],
                              "width_px": pi["width_px"], "height_px": pi["height_px"]})
        tick("export_pdf_s", t)

    for f in files:
        if os.path.commonpath([out, os.path.abspath(f["path"])]) != out:
            raise ValueError("salida fuera de out_dir: %s" % f["path"])

    summary = manifest.get("plan_summary") or {}
    skipped = sum(len(summary[k]) if isinstance(summary.get(k), list)
                  else int(summary.get(k) or 0)
                  for k in ("unchanged", "blocked", "unconfirmed"))
    total = round(time.perf_counter() - t_total, 3)
    used_fonts = sorted(_FONT_FALLBACK_STATE.get("used") or set())
    report_warnings = (
        ["JPG de revisión generado con fuente de respaldo para: %s"
         % ", ".join(used_fonts)] if used_fonts else []
    )
    report = ExportReport(
        ok=True, slug=slug, out_dir=out, pages=len(pages), files=files,
        prices_changed=prices_changed, prices_skipped=skipped,
        icc_source=icc_source_name, icc_final=icc_final_name,
        timings=stages, total_s=total, highlight_regions=regions_by_page,
        page_size_px=page_size, warnings=report_warnings)
    with open(os.path.join(out, slug + "_export_report.json"), "w", encoding="utf-8") as f:
        json.dump(report.to_dict(), f, ensure_ascii=False, indent=1)
    return report


# --------------------------------------------------------------------------- #
# Soporte nativo del manifest.json de template_compiler (manifest_version 1)  #
# --------------------------------------------------------------------------- #
# Geometria verificada contra el render real de Photoshop de esta plantilla
# (JPGs de revision de out/phase3/ps/comidas_1_5/jpg): con size_ratio 1.0 el
# modelo generico (transform + justificacion + first_baseline_dy 0.7325)
# alinea los glifos con IoU 0.82-0.97 y shift <= 1 px. Solo el interlineado
# real difiere del modelo auto-leading (leading manual por parrafo en el
# maestro, no extraido por el inspector): se captura con baseline_deltas
# empiricos. Clave: (basename del maestro, layer_index). Capas sin entrada
# usan el modelo generico completo.
_MANIFEST_CALIBRATION = {
    ("Cartas Comidas 2027-MVC (1-5).tif", 10): {
        "baseline_deltas": [125.0, 173.0, 178.0],
        "drop_shadow": {"opacity": 0.12, "spread_px": 30.0, "sigma_px": 22.8,
                        "color_cmyk": [59, 60, 83, 0], "blend": "normal"}},
    ("Cartas Comidas 2027-MVC (1-5).tif", 24): {
        "baseline_deltas": [150.0, 150.0, 150.0, 152.0]},
    ("Cartas Comidas 2027-MVC (1-5).tif", 41): {
        "baseline_deltas": [175.0, 175.0, 177.0]},
    ("Cartas Comidas 2027-MVC (1-5).tif", 43): {
        "left_dx": -1.0, "baseline_deltas": [125.0, 125.0, 170.0]},
    ("Cartas Comidas 2027-MVC (1-5).tif", 66): {
        "center_dx": 93.2,
        "baseline_deltas": [175.0, 125.0, 86.0, 86.0, 178.0, 175.0]},
    ("Cartas Comidas 2027-MVC (1-5).tif", 86): {
        "left_dx": -1.0, "baseline_deltas": [177.0, 275.0]},
}


def _price_layer_geometry(pl: dict, base_ratio: float = 1.0,
                          cal_override: dict | None = None) -> dict | None:
    """Baselines exactas (px pagina 300 DPI) y tamano de fuente de una capa de precio."""
    try:
        cal = cal_override if cal_override is not None else (pl.get("calibration") or {})
        size_ratio = float(cal.get("size_ratio") or pl.get("size_ratio") or base_ratio)
        raw_text = pl.get("text")
        if isinstance(raw_text, dict):
            layer = _norm_layer(pl)
            text = layer.get("new_text") or layer.get("original_text") or ""
        else:
            layer = _norm_layer({k: v for k, v in pl.items() if k != "text"})
            text = str(raw_text or pl.get("new_text") or pl.get("match_text") or "")
        tr = layer["transform"]
        scale = float(np.hypot(tr[0], tr[1])) or 1.0
        ty = float(tr[5])
        bb = layer.get("bbox") or {}
        lines = text.split("\r")
        offsets, ls = [], 0
        for ln in lines:
            offsets.append(ls)
            ls += len(ln) + 1
        non_empty = [i for i, ln in enumerate(lines) if ln != ""]
        rendered_lines = cal.get("rendered_lines")
        if rendered_lines:
            non_empty = non_empty[:int(rendered_lines)]
        if not non_empty:
            return None
        sr = adjust_ranges(
            [{"from": r["start"], "to": r["end"], **r}
             for r in layer.get("style_runs") or []], [])
        pr = adjust_ranges(
            [{"from": r["start"], "to": r["end"], **r}
             for r in layer.get("paragraph_runs") or []], [])
        first_run = _run_at(sr, offsets[non_empty[0]])
        font_px = float(first_run["font_size"]) * size_ratio * scale
        first_dy = cal.get("first_baseline_dy")
        if first_dy is None:
            first_dy = _fallback_first_dy(lines, offsets, non_empty[0], sr, pr,
                                          scale, size_ratio, font_px, ty, bb)
        y0 = ty + float(first_dy)
        deltas = cal.get("baseline_deltas")
        baselines = {}
        if deltas and len(non_empty) == len(deltas) + 1:
            acc = y0
            for k, i in enumerate(non_empty):
                baselines[i] = acc
                if k < len(deltas):
                    acc += float(deltas[k])
        else:
            y = y0
            for i, ln in enumerate(lines):
                baselines[i] = y
                probe = offsets[i] + max(0, len(ln) - 1)
                run = _run_at(sr, probe)
                lead = float(run.get("leading") or 0.0)
                if run.get("auto_leading") or lead <= 0:
                    lead = 1.2 * float(run["font_size"])
                y += lead * size_ratio * scale
        baselines = {k: v for k, v in baselines.items() if k in non_empty}
        return {"baselines": baselines, "font_px": font_px, "y0": y0}
    except Exception:
        return None


def _dish_ink_layout(arr: np.ndarray, baselines: list[float], font_px: float,
                     f: float, price_left_px: float) -> dict | None:
    """Mide tira de tinta por plato y banda X del plato, a la izquierda del precio."""
    if not baselines or font_px <= 0:
        return None
    h, w = arr.shape[:2]
    ink = arr.astype(np.float64).mean(axis=2)
    paper = float(np.median(ink))
    dark = ink > max(70.0, paper + 55.0)
    x_right = int(min(w - 1, max(1, price_left_px * f - max(3.0, 10.0 * f))))
    if x_right < 2:
        return None
    font_view = font_px * f
    margin_y = max(2, int(round(0.05 * font_view)))
    rows = []
    for y_full in baselines:
        yc = float(y_full) * f
        wy0 = int(max(0, round(yc - 1.35 * font_view)))
        wy1 = int(min(h, round(yc + 0.9 * font_view)))
        if wy1 <= wy0:
            return None
        counts = dark[wy0:wy1, :x_right].sum(axis=1)
        bands = []
        in_band = False
        start = 0
        for i, count in enumerate(counts):
            if count > 1 and not in_band:
                in_band, start = True, i
            elif count <= 1 and in_band:
                in_band = False
                bands.append((start, i - 1))
        if in_band:
            bands.append((start, len(counts) - 1))
        if not bands:
            return None
        target = yc - 0.15 * font_view
        band = min(bands, key=lambda b: min(abs(wy0 + b[0] - target),
                                            abs(wy0 + b[1] - target),
                                            0 if b[0] <= target - wy0 <= b[1] else 1e9))
        rows.append((max(0, wy0 + band[0] - margin_y),
                     min(h, wy0 + band[1] + margin_y + 1)))
    block0 = min(r[0] for r in rows)
    block1 = max(r[1] for r in rows)
    col_counts = dark[block0:block1, :x_right].sum(axis=0)
    ink_cols = np.nonzero(col_counts > 0)[0]
    if ink_cols.size == 0:
        return None
    gap_limit = max(8, int(round(0.85 * font_view)))
    x1 = int(ink_cols[-1])
    x0 = int(ink_cols[0])
    for i in range(len(ink_cols) - 1, 0, -1):
        if ink_cols[i] - ink_cols[i - 1] > gap_limit:
            x0 = int(ink_cols[i])
            break
    margin_x = max(3, int(round(0.08 * font_view)))
    return {"rows": rows, "block": (block0, block1),
            "x0": max(0, x0 - margin_x), "x1": min(x_right, x1 + margin_x)}


def _move_dish_with_price(arr: np.ndarray, bg_cmyk: np.ndarray, layout: dict,
                          shifts: list[float], dx_view: float) -> tuple[int, int, int, int] | None:
    """Borra el bloque de plato y reestampa cada fila con el desplazamiento del precio."""
    h, w = arr.shape[:2]
    block0, block1 = layout["block"]
    x0, x1 = layout["x0"], layout["x1"]
    if x1 <= x0:
        return None
    int_shifts = tuple(int(round(s)) for s in shifts)
    int_dx = int(round(dx_view))
    strips = [bg_cmyk[y0:y1, x0:x1].copy() for y0, y1 in layout["rows"]]

    sample = 3
    paper_samples = []
    for ya, yb in ((block0 - sample, block0), (block1, block1 + sample)):
        ya, yb = max(0, ya), min(h, yb)
        if yb > ya:
            paper_samples.append(arr[ya:yb, x0:x1].reshape(-1, 4))
    for xa, xb in ((x0 - sample, x0), (x1, x1 + sample)):
        xa, xb = max(0, xa), min(w, xb)
        if xb > xa:
            paper_samples.append(arr[block0:block1, xa:xb].reshape(-1, 4))
    paper_color = (np.median(np.concatenate(paper_samples), axis=0)
                   if paper_samples else np.median(bg_cmyk, axis=(0, 1)))
    ramp = (np.arange(x1 - x0)[:, None] / max(1, x1 - x0 - 1))
    for y in range(block0, block1):
        left = arr[y, max(0, x0 - sample):x0]
        right = arr[y, x1:min(w, x1 + sample)]
        lcolor = np.median(left, axis=0) if left.size else paper_color
        rcolor = np.median(right, axis=0) if right.size else paper_color
        arr[y, x0:x1] = np.clip(
            lcolor[None, :] + (rcolor - lcolor)[None, :] * ramp,
            0, 255).astype(np.uint8)

    dy0, dy1, dx0, dx1 = block0, block1, x0, x1
    for strip, (y0, _y1), sh in zip(strips, layout["rows"], int_shifts):
        ty0 = y0 + sh
        tx0 = x0 + int_dx
        ty0 = max(0, min(h - strip.shape[0], ty0))
        tx0 = max(0, min(w - strip.shape[1], tx0))
        ty1 = ty0 + strip.shape[0]
        tx1 = tx0 + strip.shape[1]
        arr[ty0:ty1, tx0:tx1] = strip
        dy0 = min(dy0, ty0)
        dy1 = max(dy1, ty1)
        dx0 = min(dx0, tx0)
        dx1 = max(dx1, tx1)
    return (max(0, dy0), min(h, dy1), max(0, dx0), min(w, dx1))


def _load_saved_link_overrides(manifest: dict, page: dict, db_path: str) -> dict:
    """Lee overrides de price_link_groups para (template_id, page_slug) sin mutar la DB."""
    if not db_path or not os.path.isfile(db_path):
        return {}
    tpl = manifest.get("template") or {}
    tpl_id = tpl.get("id") if tpl.get("id") is not None else manifest.get("template_id")
    tid_cands = []
    if tpl_id is not None:
        try:
            tid_cands.append(int(tpl_id))
        except (TypeError, ValueError):
            pass
    if 0 not in tid_cands:
        tid_cands.append(0)

    slug_cands = []
    for s in (page.get("slug"), page.get("name"),
              re.sub(r"\s+", "", str(page.get("name") or "").lower()),
              _slugify(str(page.get("name") or ""))):
        if s and str(s) not in slug_cands:
            slug_cands.append(str(s))
    if not slug_cands:
        return {}

    conn = None
    groups = []
    try:
        conn = sqlite3.connect(db_path)
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_link_groups'"
        ).fetchone()
        if not exists:
            return {}
        for tid_cand in tid_cands:
            for slug_cand in slug_cands:
                rows = conn.execute(
                    "SELECT payload_json FROM price_link_groups "
                    "WHERE template_id=? AND page_slug=? ORDER BY group_id",
                    (int(tid_cand), str(slug_cand)),
                ).fetchall()
                if rows:
                    groups = [links_model._group_from_dict(json.loads(r[0])) for r in rows]
                    break
            if groups:
                break
    except Exception:
        return {}
    finally:
        if conn is not None:
            conn.close()

    if not groups:
        return {}

    visible_indices = [
        int(pl.get("layer_index"))
        for pl in (page.get("price_layers") or [])
        if pl.get("visible") is not False and pl.get("expected_visible") is not False
        and pl.get("layer_index") is not None
    ]
    out = {}
    for group in groups:
        if not group.pairs:
            continue
        ordered_pairs = sorted(group.pairs, key=lambda p: (p.line_index, p.slot_id))
        head = ordered_pairs[0]
        layer_idx = int(head.price_layer_index)
        if layer_idx not in visible_indices:
            parts = str(group.group_id or "").rsplit(":", 1)
            if len(parts) == 2:
                try:
                    cand_idx = int(parts[1])
                    if cand_idx in visible_indices:
                        layer_idx = cand_idx
                except ValueError:
                    pass
            if layer_idx not in visible_indices and len(visible_indices) == 1:
                layer_idx = visible_indices[0]

        spacing = float(group.spacing_delta_px or 0.0)
        dx = float(head.dx_offset or 0.0)
        if dx == 0.0:
            for p in ordered_pairs:
                if p.dx_offset:
                    dx = float(p.dx_offset)
                    break
        dy = float(head.dy_offset or 0.0) - float(head.line_index or 0) * spacing
        if dy == 0.0:
            for p in ordered_pairs:
                cand_dy = float(p.dy_offset or 0.0) - float(p.line_index or 0) * spacing
                if cand_dy != 0.0:
                    dy = cand_dy
                    break
        b_deltas = [float(d) for d in (group.price_baseline_deltas or [])]
        out[layer_idx] = {
            "dx": dx,
            "dy": dy,
            "spacing": spacing,
            "baseline_deltas": b_deltas,
        }
    return out


def _load_db_prices(db_path: str, variant_id: int) -> dict:
    """{(product_id, price_label): Decimal} activos de la variante (solo lectura)."""
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT product_id, price_label, final_price, current_price "
            "FROM product_prices WHERE variant_id=? AND active_in_variant=1",
            (variant_id,)).fetchall()
    finally:
        conn.close()
    prices = {}
    for r in rows:
        value = r["final_price"] or r["current_price"]
        if value is not None:
            prices[(r["product_id"], r["price_label"])] = Decimal(str(value))
    return prices


def export_from_manifest(manifest_path: str | dict, db_path: str, out_dir: str,
                         options: ExportOptions | None = None) -> ExportReport:
    """Exportacion rapida 0% Photoshop desde el ``manifest.json`` compilado.

    Acepta el formato nativo de ``template_compiler`` (``manifest_version: 1``:
    ``pages[].background_path`` + ``pages[].price_layers[]`` con ``slots``) y
    tambien el formato plano heredado de ``export_manifest``. Los precios se
    toman de ``db_path`` (``final_price`` activo de la variante de la
    plantilla); los slots del blueprint vigente en la DB (confirmaciones
    manuales incluidas) tienen prioridad sobre el snapshot del manifest.

    Reglas de visibilidad: una capa de precio se renderiza solo si su
    ``visible`` propio es verdadero. ``effective_visible`` refleja el estado
    guardado del maestro (p. ej. solo ``Pag 3`` visible al guardar); la
    compilacion fuerza cada pagina visible, por lo que no se usa para
    descartar capas. La capa oculta ``+$79 Convierte...`` (visible=false)
    nunca se renderiza.

    Cada ``StyleRun`` conserva su ``FillColor`` CMYK exacto por pagina
    (letra blanca en ``Pag 2 SOPAS``, oscura en ``Pag 3 ENSALADAS``, etc.).
    """
    if isinstance(manifest_path, dict):
        manifest = copy.deepcopy(manifest_path)
    else:
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
    pages = manifest.get("pages") or []
    is_v1 = manifest.get("manifest_version") == 1 or any(
        "price_layers" in p for p in pages)
    if not is_v1:
        return export_manifest(manifest, out_dir, options)
    opts = options if options is not None else ExportOptions(ascii_arrow=True)
    if not os.path.isfile(db_path):
        raise FileNotFoundError("db no existe: %s" % db_path)
    tpl = manifest.get("template") or {}
    store = BlueprintStore(db_path)
    try:
        variant_id = tpl.get("variant_id")
        if variant_id is None and tpl.get("id") is not None:
            row = store.conn.execute("SELECT variant_id FROM templates WHERE id=?",
                                     (tpl["id"],)).fetchone()
            variant_id = row["variant_id"] if row else None
        if variant_id is None:
            raise ValueError("manifest sin variant_id y sin plantilla en la db")
        prices = _load_db_prices(db_path, variant_id)
        db_slots = None
        if tpl.get("id") is not None:
            try:
                db_slots = store.load_blueprint(tpl["id"])["slots"]
            except ValueError:
                db_slots = None
    finally:
        store.close()

    insp_layers, manifest_slots = [], []
    for page in pages:
        for L in page.get("price_layers") or []:
            text = L.get("text") or ""
            insp_layers.append({
                "path": L.get("layer_path"), "index": L.get("layer_index"),
                "name": L.get("layer_name"), "visible": L.get("visible"),
                "text": {"text": text,
                         "engine": {"style_runs": L.get("style_runs") or []}}})
            for s in L.get("slots") or []:
                s2 = dict(s)
                s2.setdefault("layer_text_sha256",
                              hashlib.sha256(text.encode("utf-8")).hexdigest())
                manifest_slots.append(s2)
    slots = db_slots if db_slots is not None else manifest_slots
    inspect_result = {"file": manifest.get("source"), "layers": insp_layers}
    plan = plan_updates({"slots": slots}, prices, inspect_result)
    ready_by_index = {u["layer_index"]: u for u in plan["ready_updates"]}

    src_base = os.path.basename(manifest.get("source") or tpl.get("file_path")
                                or tpl.get("source_name") or "")
    if isinstance(manifest_path, str):
        base_dir = os.path.dirname(os.path.abspath(manifest_path))
    else:
        base_dir = manifest.get("compiled_dir") or ""
    compiled_dir = base_dir or manifest.get("compiled_dir") or ""
    legacy_pages = []
    for page in pages:
        bg = None
        if page.get("background") and base_dir:
            cand = os.path.join(base_dir, page["background"])
            if os.path.isfile(cand):
                bg = cand
        if bg is None:
            bg = page.get("background_path") or os.path.join(
                compiled_dir, page.get("background") or "")
        link_overrides = _load_saved_link_overrides(manifest, page, db_path)
        page_w = int(manifest.get("width")
                     or (page.get("background_info") or {}).get("width") or 1)
        page_h = int(manifest.get("height")
                     or (page.get("background_info") or {}).get("height") or 1)
        base_ratio = float(page.get("size_ratio") or manifest.get("size_ratio")
                           or (page.get("background_info") or {}).get("size_ratio")
                           or opts.size_ratio or 1.0)
        layers = []
        for L in page.get("price_layers") or []:
            if L.get("visible") is False or L.get("expected_visible") is False:
                continue
            u = ready_by_index.get(L.get("layer_index")) or {}
            d = {"id": L.get("layer_path"), "index": L.get("layer_index"),
                 "bbox": copy.deepcopy(L.get("bbox")),
                 "transform": list(L.get("transform") or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]),
                 "match_text": L.get("text") or "",
                 "style_runs": copy.deepcopy(L.get("style_runs") or []),
                 "paragraph_runs": copy.deepcopy(L.get("paragraph_runs") or []),
                 "effects": copy.deepcopy(L.get("effects")),
                 "replacements": u.get("replacements") or [],
                 "new_text": u.get("new_text") or L.get("text") or ""}
            cal = L.get("calibration") or _MANIFEST_CALIBRATION.get(
                (src_base, L.get("layer_index")))
            edited = any(str(r.get("old")) != str(r.get("new"))
                         for r in u.get("replacements") or [])
            if cal and edited and cal.get("rerender"):
                # Photoshop recompone con la fuente instalada: glifos nominales
                merged = {k: cal[k] for k in ("baseline_deltas", "rendered_lines",
                                              "drop_shadow") if k in cal}
                merged.update(cal["rerender"])
                cal = merged
            if cal:
                cal = copy.deepcopy(cal)
                d["calibration"] = cal
                if cal.get("size_ratio"):
                    d["size_ratio"] = float(cal["size_ratio"])

            delta = link_overrides.get(int(L.get("layer_index"))) if link_overrides else None
            if delta is not None:
                orig_cal = copy.deepcopy(d.get("calibration") or {})
                orig_bdeltas = [float(v) for v in (orig_cal.get("baseline_deltas") or [])]
                raw_dx = float(delta.get("dx") or 0.0)
                raw_dy = float(delta.get("dy") or 0.0)
                spacing = float(delta.get("spacing") or 0.0)
                b_deltas = [float(v) for v in (delta.get("baseline_deltas") or [])]
                custom_bdeltas = (
                    b_deltas
                    if (not raw_dx and not raw_dy and not spacing
                        and b_deltas and all(v > 0.0 for v in b_deltas)
                        and b_deltas != orig_bdeltas)
                    else None
                )
                if raw_dx != 0.0 or raw_dy != 0.0 or spacing != 0.0 or custom_bdeltas is not None:
                    cal_work = copy.deepcopy(orig_cal)
                    bbox = L.get("bbox") or {}
                    transform = L.get("transform") or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
                    tx, ty = float(transform[4]), float(transform[5])
                    left = float(bbox.get("left") or 0.0)
                    right = float(bbox.get("right") or page_w)
                    dx = max(-left, min(page_w - right, raw_dx))
                    dy = max(10.0 - ty, min(page_h - ty - 10.0, raw_dy))
                    geom0 = _price_layer_geometry(L, base_ratio, cal_override=orig_cal)
                    if dx:
                        has_dx_key = any(
                            key in cal_work for key in ("left_dx", "center_dx", "right_dx")
                        )
                        for key in ("left_dx", "center_dx", "right_dx"):
                            if key in cal_work:
                                cal_work[key] = float(cal_work[key]) + dx
                        if not has_dx_key:
                            cal_work["left_dx"] = dx
                            if bbox.get("left") is not None and bbox.get("right") is not None:
                                cal_work["center_dx"] = (
                                    (float(bbox["left"]) + float(bbox["right"])) / 2.0 - tx + dx
                                )
                                cal_work["right_dx"] = float(bbox["right"]) - tx + dx
                    if geom0 is not None and (dy or spacing or custom_bdeltas is not None):
                        base_first_dy = float(geom0["y0"]) - ty
                        ys = [float(geom0["baselines"][k]) for k in sorted(geom0["baselines"])]
                        base_deltas = [ys[i + 1] - ys[i] for i in range(len(ys) - 1)]
                        if custom_bdeltas is not None and len(custom_bdeltas) == len(base_deltas):
                            deltas = [float(v) for v in custom_bdeltas]
                        else:
                            deltas = [bd + spacing for bd in base_deltas]
                        room = max(1.0, page_h - (ty + base_first_dy + dy) - 10.0)
                        total = sum(deltas)
                        if total > room:
                            deltas = [bd * room / total for bd in deltas]
                        cal_work["first_baseline_dy"] = base_first_dy + dy
                        cal_work["baseline_deltas"] = [max(1.0, bd) for bd in deltas]
                    else:
                        if dy or "first_baseline_dy" in cal_work:
                            cal_work["first_baseline_dy"] = (
                                float(cal_work.get("first_baseline_dy") or 0.0) + dy
                            )
                    d["calibration"] = cal_work
                    geom1 = _price_layer_geometry(L, base_ratio, cal_override=cal_work)
                    if geom0 and geom1:
                        keys = [
                            k for k in sorted(set(geom0["baselines"]) | set(geom1["baselines"]))
                            if k in geom0["baselines"]
                        ]
                        y1 = geom1["y0"]
                        shifts = [
                            float(geom1["baselines"].get(k, y1)) - float(geom0["baselines"][k])
                            for k in keys
                        ]
                        baselines = [float(geom0["baselines"][k]) for k in keys]
                        d["dish_move"] = {
                            "baselines": baselines,
                            "font_px": float(geom0["font_px"]),
                            "price_left_px": left,
                            "shifts": shifts,
                            "dx": dx,
                        }
                        if d.get("bbox"):
                            min_sh = min([0.0] + shifts)
                            max_sh = max([0.0] + shifts)
                            bb_new = dict(d["bbox"])
                            if bb_new.get("top") is not None:
                                bb_new["top"] = int(round(float(bb_new["top"]) + min_sh))
                            if bb_new.get("bottom") is not None:
                                bb_new["bottom"] = int(round(float(bb_new["bottom"]) + max_sh))
                            if bb_new.get("left") is not None:
                                bb_new["left"] = int(round(float(bb_new["left"]) + min(0.0, dx)))
                            if bb_new.get("right") is not None:
                                bb_new["right"] = int(round(float(bb_new["right"]) + max(0.0, dx)))
                            d["bbox"] = bb_new
            layers.append(d)
        legacy_pages.append({"page": page.get("name"), "name": page.get("name"),
                             "background": bg, "layers": layers,
                             "dpi": (page.get("background_info") or {}).get("dpi")})
    slug = manifest.get("slug") or (
        os.path.basename(compiled_dir.rstrip("/\\")) if compiled_dir else "") or \
        _slugify(os.path.splitext(src_base or "carta")[0])
    legacy = {"source": manifest.get("source"), "slug": slug,
              "size_ratio": opts.size_ratio,
              "plan_summary": {k: plan[k] for k in ("unchanged", "blocked", "unconfirmed")},
              "pages": legacy_pages}
    return export_manifest(legacy, out_dir, opts)