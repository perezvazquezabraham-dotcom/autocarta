"""Live preview sub-segundo + guias de alineacion desde el manifest compilado.

El preview reutiliza el motor calibrado ``standalone_exporter`` (fuente TTF real,
color/alineacion y DropShadow del maestro) pero renderiza sobre una copia
reducida del fondo CMYK en cache, de modo que un cambio de precio se refleja en
< 300 ms sin abrir Photoshop ni puertos de red.

``get_page_guides`` deriva ejes X de las columnas de precio y la baseline Y de
cada fila/slot para sincronizar la hoja de precios con la carta.
"""
from __future__ import annotations

import base64
import copy
import io
import json
import os
import sqlite3
import threading
import time
from decimal import Decimal

import numpy as np
from PIL import Image

from autocarta import links_model
from autocarta.blueprint.store import BlueprintStore
from autocarta.blueprint.validator import plan_updates
from autocarta.engines.text_edit import adjust_ranges
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE

DEFAULT_MAX_HEIGHT = 1100


class PreviewCache:
    """Cache en memoria de manifests y fondos reducidos (CMYK + sRGB)."""

    def __init__(self, max_entries: int = 16):
        self.max_entries = max_entries
        self._manifests: dict = {}
        self._backgrounds: dict = {}
        self._lock = threading.RLock()

    def _evict(self, store: dict):
        while len(store) > self.max_entries:
            store.pop(next(iter(store)))

    def manifest(self, manifest_path: str) -> dict:
        path = os.path.abspath(str(manifest_path))
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
        with self._lock:
            cached = self._manifests.get(key)
        if cached is not None:
            return cached
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        with self._lock:
            self._manifests = {k: v for k, v in self._manifests.items() if k[0] != path}
            self._manifests[key] = data
            self._evict(self._manifests)
        return data

    def background(self, bg_path: str, max_height: int = DEFAULT_MAX_HEIGHT) -> dict:
        path = os.path.abspath(str(bg_path))
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size, int(max_height))
        with self._lock:
            cached = self._backgrounds.get(key)
        if cached is not None:
            return cached

        with Image.open(path) as im:
            orig_w, orig_h = im.size
            icc = im.info.get("icc_profile")
            if not icc:
                raise ValueError("fondo sin perfil ICC: %s" % path)
            if max_height and orig_h > max_height:
                scale = max_height / float(orig_h)
                size = (max(1, int(round(orig_w * scale))), int(max_height))
                small = im.convert("CMYK").resize(size, Image.LANCZOS)
            else:
                scale = 1.0
                small = im.convert("CMYK").copy()

        arr = np.asarray(small).copy()
        srgb = IP.cmyk_to_srgb(Image.fromarray(arr, mode="CMYK"), icc)
        entry = {"cmyk": arr, "icc": icc, "srgb": srgb,
                 "width": arr.shape[1], "height": arr.shape[0],
                 "orig_width": orig_w, "orig_height": orig_h, "scale": scale,
                 "path": path}
        with self._lock:
            self._backgrounds = {k: v for k, v in self._backgrounds.items()
                                 if k[0] != path or k[3] != key[3]}
            self._backgrounds[key] = entry
            self._evict(self._backgrounds)
        return entry


_CACHE = PreviewCache()


def _page(manifest: dict, page_slug: str) -> dict | None:
    wanted = str(page_slug or "").strip().lower()
    pages = manifest.get("pages") or []
    for page in pages:
        for field in ("slug", "name"):
            value = str(page.get(field) or "").strip().lower()
            if value and value == wanted:
                return page
    digits = "".join(ch for ch in wanted if ch.isdigit())
    if digits:
        for page in pages:
            name_digits = "".join(ch for ch in str(page.get("name") or "") if ch.isdigit())
            if name_digits == digits:
                return page
    return None


def _bg_path(manifest_path: str, manifest: dict, page: dict) -> str:
    base = os.path.dirname(os.path.abspath(manifest_path))
    bg = page.get("background_path") or page.get("background") or ""
    if os.path.isabs(str(bg)):
        return str(bg)
    return os.path.join(base, str(bg))


def _to_decimal(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    text = str(value).strip().replace("$", "").replace(",", "")
    return Decimal(text)


def _scale_calibration(cal: dict, f: float) -> dict:
    if not cal:
        return {}
    out = {}
    for key, value in cal.items():
        if key in ("first_baseline_dy", "left_dx", "center_dx", "right_dx"):
            out[key] = float(value) * f
        elif key == "baseline_deltas":
            out[key] = [float(v) * f for v in value]
        elif key == "drop_shadow" and isinstance(value, dict):
            shadow = dict(value)
            for k in ("spread_px", "sigma_px"):
                if shadow.get(k) is not None:
                    shadow[k] = float(shadow[k]) * f
            out[key] = shadow
        elif key == "rendered_lines":
            out[key] = value
    return out


def _scale_layer(pl: dict, update: dict, f: float, font_ratio: float) -> dict:
    bbox = pl.get("bbox") or {}
    transform = list(pl.get("transform") or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0])
    transform[4] = float(transform[4]) * f
    transform[5] = float(transform[5]) * f
    return {
        "id": pl.get("layer_path"),
        "index": pl.get("layer_index"),
        "layer_path": pl.get("layer_path"),
        "layer_name": pl.get("layer_name"),
        "bbox": {k: int(round(float(bbox[k]) * f))
                for k in ("top", "bottom", "left", "right") if bbox.get(k) is not None},
        "transform": transform,
        "match_text": pl.get("text") or "",
        "style_runs": pl.get("style_runs") or [],
        "paragraph_runs": pl.get("paragraph_runs") or [],
        "effects": pl.get("effects"),
        "new_text": update.get("new_text") or pl.get("text") or "",
        "replacements": update.get("replacements") or [],
        "calibration": _scale_calibration(pl.get("calibration") or {}, f),
        "size_ratio": float(font_ratio) * f,
    }


def _load_prices(db_path: str, variant_id: int, overrides: dict | None) -> dict:
    prices = SE._load_db_prices(db_path, variant_id)
    if not overrides:
        return prices
    repo = BlueprintStore(db_path)
    try:
        for key, value in overrides.items():
            product_id = None
            price_label = "default"
            probe = str(key)
            if probe.startswith("product:"):
                product_id = int(probe.split(":", 1)[1])
            elif probe.startswith("price:"):
                row = repo.conn.execute(
                    "SELECT product_id, price_label FROM product_prices WHERE id=?",
                    (int(probe.split(":", 1)[1]),)).fetchone()
                if row:
                    product_id, price_label = row["product_id"], row["price_label"]
            elif probe.startswith("slot:"):
                row = repo.conn.execute(
                    "SELECT product_id, price_label FROM blueprint_slots WHERE slot_key=?",
                    (probe.split(":", 1)[1],)).fetchone()
                if row:
                    product_id, price_label = row["product_id"], row["price_label"]
            elif isinstance(key, tuple) and len(key) == 2:
                product_id, price_label = int(key[0]), str(key[1])
            else:
                try:
                    numeric = int(probe)
                except ValueError:
                    row = repo.conn.execute(
                        "SELECT product_id, price_label FROM blueprint_slots WHERE slot_key=?",
                        (probe,)).fetchone()
                    if row:
                        product_id, price_label = row["product_id"], row["price_label"]
                else:
                    row = repo.conn.execute(
                        "SELECT id FROM products WHERE id=?", (numeric,)).fetchone()
                    if row:
                        product_id = numeric
                    else:
                        row = repo.conn.execute(
                            "SELECT product_id, price_label FROM product_prices WHERE id=?",
                            (numeric,)).fetchone()
                        if row:
                            product_id, price_label = row["product_id"], row["price_label"]
            if product_id is not None:
                prices[(product_id, price_label)] = _to_decimal(value)
    finally:
        repo.close()
    return prices


def _plan(manifest_path: str, manifest: dict, page: dict, db_path: str,
          variant_id: int, overrides: dict | None) -> dict:
    tpl = manifest.get("template") or {}
    store = BlueprintStore(db_path)
    try:
        slots = None
        if tpl.get("id") is not None:
            try:
                slots = store.load_blueprint(int(tpl["id"]))["slots"]
            except ValueError:
                slots = None
    finally:
        store.close()
    if slots is None:
        slots = []
        for p in manifest.get("pages") or []:
            for pl in p.get("price_layers") or []:
                slots.extend(pl.get("slots") or [])
    if variant_id is not None:
        tpl = dict(tpl)
        tpl["variant_id"] = int(variant_id)
    prices = _load_prices(db_path, int(variant_id), overrides)

    layers = []
    for p in manifest.get("pages") or []:
        for pl in p.get("price_layers") or []:
            layers.append({
                "index": pl.get("layer_index"), "path": pl.get("layer_path"),
                "name": pl.get("layer_name"), "visible": pl.get("visible"),
                "text": {"text": pl.get("text") or "",
                         "engine": {"style_runs": pl.get("style_runs") or [],
                                    "paragraph_runs": pl.get("paragraph_runs") or []}}})
    return plan_updates({"template": tpl, "slots": slots}, prices, {"layers": layers})


def _saved_link_calibration(manifest: dict, page: dict, db_path: str) -> dict:
    """Overrides de ligas guardados, indexados por layer_index de precio."""
    template_id = (manifest.get("template") or {}).get("id")
    slug = page.get("slug") or page.get("name")
    if template_id is None or not slug:
        return {}
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_link_groups'"
        ).fetchone()
        if not exists:
            return {}
        groups = links_model.load_link_groups(conn, int(template_id), str(slug))
    except Exception:
        return {}
    finally:
        if conn is not None:
            conn.close()
    out = {}
    for group in groups:
        if not group.pairs:
            continue
        pair = group.pairs[0]
        out[int(pair.price_layer_index)] = {
            "dx": float(pair.dx_offset or 0.0),
            "dy": float(pair.dy_offset or 0.0),
            "spacing": float(group.spacing_delta_px or 0.0),
            "baseline_deltas": [float(d) for d in (group.price_baseline_deltas or [])],
        }
    return out


def _apply_saved_link_calibration(manifest: dict, page: dict, db_path: str,
                                  page_slug: str):
    """Clona el manifest en memoria y aplica las ligas guardadas al preview.

    Nunca muta el manifest en cache: cada render trabaja sobre una copia.
    """
    overrides = _saved_link_calibration(manifest, page, db_path)
    if not overrides:
        return manifest, page
    manifest = copy.deepcopy(manifest)
    page = _page(manifest, page_slug) or page
    page_w = int(manifest.get("width")
                 or (page.get("background_info") or {}).get("width") or 1)
    page_h = int(manifest.get("height")
                 or (page.get("background_info") or {}).get("height") or 1)
    for layer in page.get("price_layers") or []:
        delta = overrides.get(int(layer.get("layer_index")))
        if delta is None:
            continue
        cal = dict(layer.get("calibration") or {})
        bbox = layer.get("bbox") or {}
        transform = layer.get("transform") or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        ty = float(transform[5])
        left = float(bbox.get("left") or 0.0)
        right = float(bbox.get("right") or page_w)
        dx = max(-left, min(page_w - right, delta["dx"]))
        dy = max(10.0 - ty, min(page_h - ty - 10.0, delta["dy"]))
        if dx:
            for key in ("left_dx", "center_dx", "right_dx"):
                if key in cal:
                    cal[key] = float(cal[key]) + dx
            if not any(key in cal for key in ("left_dx", "center_dx", "right_dx")):
                cal["left_dx"] = dx
        base_ratio = _page_base_ratio(manifest, page)
        geom = price_layer_geometry(layer, base_ratio)
        if geom is not None and (dy or delta.get("spacing")):
            base_first_dy = float(geom["y0"]) - ty
            ys = [float(geom["baselines"][k]) for k in sorted(geom["baselines"])]
            base_deltas = [ys[i + 1] - ys[i] for i in range(len(ys) - 1)]
            spacing = float(delta.get("spacing") or 0.0)
            deltas = [d + spacing for d in base_deltas]
            room = max(1.0, page_h - (ty + base_first_dy + dy) - 10.0)
            total = sum(deltas)
            if total > room:
                deltas = [d * room / total for d in deltas]
            cal["first_baseline_dy"] = base_first_dy + dy
            cal["baseline_deltas"] = [max(1.0, d) for d in deltas]
        else:
            if dy or "first_baseline_dy" in cal:
                cal["first_baseline_dy"] = float(cal.get("first_baseline_dy") or 0.0) + dy
        layer["calibration"] = cal
    return manifest, page


def price_layer_geometry(pl: dict, base_ratio: float = 1.0) -> dict | None:
    """Baselines exactas (px pagina) y tamano de fuente de una capa de precio.

    Reproduce el calculo de ``standalone_exporter.render_layer`` para que el
    overlay y el preview coincidan con la tinta realmente renderizada.
    """
    try:
        cal = pl.get("calibration") or {}
        font_ratio = float(cal.get("size_ratio") or base_ratio)
        layer = SE._norm_layer(_scale_layer(pl, {}, 1.0, font_ratio))
        tr = layer["transform"]
        scale = float(np.hypot(tr[0], tr[1])) or 1.0
        ty = float(tr[5])
        bb = layer["bbox"]
        cal = layer.get("calibration") or {}
        lines = (layer.get("new_text") or "").split("\r")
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
        first_run = SE._run_at(sr, offsets[non_empty[0]])
        font_px = float(first_run["font_size"]) * float(layer["size_ratio"]) * scale
        first_dy = cal.get("first_baseline_dy")
        if first_dy is None:
            first_dy = SE._fallback_first_dy(lines, offsets, non_empty[0], sr, pr,
                                              scale, float(layer["size_ratio"]),
                                              font_px, ty, bb)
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
                run = SE._run_at(sr, probe)
                lead = float(run.get("leading") or 0.0)
                if run.get("auto_leading") or lead <= 0:
                    lead = 1.2 * float(run["font_size"])
                y += lead * float(layer["size_ratio"]) * scale
        baselines = {k: v for k, v in baselines.items() if k in non_empty}
        return {"baselines": baselines, "font_px": font_px, "y0": y0}
    except Exception:
        return None


def _page_base_ratio(manifest: dict, page: dict) -> float:
    return float(page.get("size_ratio") or manifest.get("size_ratio")
                 or (page.get("background_info") or {}).get("size_ratio") or 1.0)


def page_price_geometry(manifest: dict, page: dict, db_path: str,
                        page_slug: str) -> dict:
    """Geometria por capa de precio con las ligas guardadas ya aplicadas."""
    applied_manifest, applied_page = _apply_saved_link_calibration(
        manifest, page, db_path, page_slug)
    base_ratio = _page_base_ratio(applied_manifest, applied_page)
    out = {}
    for pl in applied_page.get("price_layers") or []:
        geom = price_layer_geometry(pl, base_ratio)
        if geom is not None:
            out[int(pl.get("layer_index"))] = geom
    return out


def _dish_ink_layout(arr: np.ndarray, baselines: list[float], font_px: float,
                     f: float, price_left_px: float) -> dict | None:
    """Mide tira de tinta por plato y banda X del plato, a la izquierda del precio."""
    if not baselines or font_px <= 0:
        return None
    h, w = arr.shape[:2]
    ink = arr.astype(np.float64).mean(axis=2)
    paper = float(np.median(ink))
    dark = ink > max(70.0, paper + 55.0)
    x_right = int(min(w - 1, max(1, price_left_px - max(3.0, 10.0 * f))))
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


def page_dish_columns(manifest_path: str, manifest: dict, page: dict,
                      db_path: str) -> dict:
    """Banda X ajustada del texto de plato (px pagina), por capa de precio."""
    try:
        bg_path = _bg_path(manifest_path, manifest, page)
        if not os.path.isfile(bg_path):
            return {}
        bg = _CACHE.background(bg_path)
        f = float(bg["scale"])
        base_ratio = _page_base_ratio(manifest, page)
        out = {}
        for pl in page.get("price_layers") or []:
            geom = price_layer_geometry(pl, base_ratio)
            if not geom:
                continue
            baselines = [float(v) for _k, v in sorted(geom["baselines"].items())]
            left = float((pl.get("bbox") or {}).get("left") or 0.0)
            layout = _dish_ink_layout(bg["cmyk"], baselines, geom["font_px"], f, left)
            if layout:
                out[int(pl.get("layer_index"))] = (layout["x0"] / f, layout["x1"] / f)
        return out
    except Exception:
        return {}


def _move_dish_with_price(arr: np.ndarray, bg_cmyk: np.ndarray, layout: dict,
                          shifts: list[float], dx_view: float) -> None:
    """Borra el bloque de plato y reestampa cada fila con el desplazamiento del precio."""
    h, w = arr.shape[:2]
    block0, block1 = layout["block"]
    x0, x1 = layout["x0"], layout["x1"]
    if x1 <= x0:
        return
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
    for y in range(block0, block1):
        left = arr[y, max(0, x0 - sample):x0]
        right = arr[y, x1:min(w, x1 + sample)]
        lcolor = np.median(left, axis=0) if left.size else paper_color
        rcolor = np.median(right, axis=0) if right.size else paper_color
        span = max(1, x1 - x0 - 1)
        arr[y, x0:x1] = np.clip(
            lcolor[None, :] + (rcolor - lcolor)[None, :]
            * (np.arange(x1 - x0)[:, None] / span), 0, 255).astype(np.uint8)
    for strip, (y0, _y1), shift in zip(strips, layout["rows"], shifts):
        sh = int(round(shift))
        ty0 = y0 + sh
        tx0 = x0 + int(round(dx_view))
        ty0 = max(0, min(h - strip.shape[0], ty0))
        tx0 = max(0, min(w - strip.shape[1], tx0))
        arr[ty0:ty0 + strip.shape[0], tx0:tx0 + strip.shape[1]] = strip


def render_page_preview(manifest_path: str, db_path: str, variant_id: int,
                        page_slug: str, price_overrides: dict | None = None,
                        highlight_changes: bool = False,
                        max_height: int = DEFAULT_MAX_HEIGHT,
                        icc_profile: str | None = None) -> dict:
    """Renderiza una pagina real con los precios actualizados, como JPEG sRGB.

    Con ``icc_profile`` se aplica soft-proofing CMYK real: la imagen CMYK se
    convierte al perfil de impresion destino (BPC) y luego a sRGB con ese perfil.
    """
    try:
        target_icc = None
        icc_profile_applied = "Original"
        if icc_profile and str(icc_profile).strip().casefold() not in ("", "original", "none"):
            target_icc, icc_profile_applied = IP.load_icc_bytes(icc_profile)
        manifest = _CACHE.manifest(manifest_path)
        page = _page(manifest, page_slug)
        if page is None:
            return {"ok": False, "error": "pagina no encontrada: %s" % page_slug}
        orig_page = page
        overrides = _saved_link_calibration(manifest, page, db_path)
        manifest, page = _apply_saved_link_calibration(manifest, page, db_path, page_slug)
        bg_path = _bg_path(manifest_path, manifest, page)
        if not os.path.isfile(bg_path):
            return {"ok": False, "error": "fondo compilado faltante: %s" % bg_path}
        bg = _CACHE.background(bg_path, max_height)
        plan = _plan(manifest_path, manifest, page, db_path, variant_id, price_overrides)
        ready = {u["layer_index"]: u for u in plan.get("ready_updates") or []}
        page_layers = [pl for pl in page.get("price_layers") or []
                       if pl.get("visible") is not False
                       and pl.get("layer_index") in ready]
        changed = sum(len(ready[pl["layer_index"]].get("replacements") or [])
                      for pl in page_layers)
        t0 = time.perf_counter()
        regions = []
        if not page_layers and target_icc is None:
            rgb = bg["srgb"].copy()
        else:
            arr = bg["cmyk"].copy()
            f = float(bg["scale"])
            base_ratio = _page_base_ratio(manifest, page)
            page_w = int(manifest.get("width")
                         or (page.get("background_info") or {}).get("width") or 1)
            for pl in page_layers:
                delta = overrides.get(int(pl.get("layer_index")))
                if delta:
                    orig_pl = next(
                        (p for p in orig_page.get("price_layers") or []
                         if int(p.get("layer_index")) == int(pl.get("layer_index"))), pl)
                    geom0 = price_layer_geometry(orig_pl, base_ratio)
                    geom1 = price_layer_geometry(pl, base_ratio)
                    if geom0 and geom1:
                        keys = [k for k in sorted(set(geom0["baselines"])
                                                  | set(geom1["baselines"]))
                                if k in geom0["baselines"]]
                        y0 = geom0["y0"]
                        y1 = geom1["y0"]
                        shifts = [(float(geom1["baselines"].get(k, y1))
                                   - float(geom0["baselines"][k])) * f
                                  for k in keys]
                        baselines = [float(geom0["baselines"][k]) for k in keys]
                        bb0 = orig_pl.get("bbox") or {}
                        left0 = float(bb0.get("left") or 0.0)
                        right0 = float(bb0.get("right") or page_w)
                        dx_view = max(-left0, min(page_w - right0, delta["dx"])) * f
                        layout = _dish_ink_layout(bg["cmyk"], baselines,
                                                  geom0["font_px"], f, left0)
                        if layout:
                            _move_dish_with_price(arr, bg["cmyk"], layout, shifts, dx_view)
                update = ready[pl["layer_index"]]
                cal = pl.get("calibration") or {}
                font_ratio = float(cal.get("size_ratio") or base_ratio)
                layer = _scale_layer(pl, update, f, font_ratio)
                regions.extend(SE.render_layer(arr, layer, layer["size_ratio"]))
            im = Image.fromarray(arr, mode="CMYK")
            im.info["icc_profile"] = bg["icc"]
            if target_icc is not None:
                im = IP.convert_cmyk_profile(im, bg["icc"], target_icc)
                rgb = IP.cmyk_to_srgb(im, target_icc)
            else:
                rgb = IP.cmyk_to_srgb(im, bg["icc"])
            if highlight_changes and regions:
                rgb, _drawn = SE.draw_change_highlights(rgb, regions)

        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=90, optimize=False)
        data = buf.getvalue()
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "ok": True,
            "image_data_uri": "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii"),
            "width": int(rgb.size[0]),
            "height": int(rgb.size[1]),
            "orig_width": int(bg["orig_width"]),
            "orig_height": int(bg["orig_height"]),
            "render_ms": elapsed_ms,
            "changed_count": int(changed),
            "icc_profile_applied": icc_profile_applied,
        }
    except Exception as exc:  # la UI siempre recibe un dict
        return {"ok": False, "error": str(exc)}


def _cluster(values: list, tolerance: float) -> list:
    groups = []
    for value in sorted(values):
        if groups and abs(value - groups[-1][-1]) <= tolerance:
            groups[-1].append(value)
        else:
            groups.append([value])
    return groups


def _median(values: list) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0


def get_page_guides(manifest_path: str, page_slug: str) -> dict:
    """Guias verticales (columnas X) y horizontales (baseline de cada fila)."""
    try:
        manifest = _CACHE.manifest(manifest_path)
        page = _page(manifest, page_slug)
        if page is None:
            return {"ok": False, "error": "pagina no encontrada: %s" % page_slug}
        width = int(manifest.get("width")
                    or (page.get("background_info") or {}).get("width") or 1)
        height = int(manifest.get("height")
                     or (page.get("background_info") or {}).get("height") or 1)
        tolerance = max(6.0, width * 0.006)

        edges = []
        horizontals = []
        for pl in page.get("price_layers") or []:
            if pl.get("visible") is False:
                continue
            bbox = pl.get("bbox") or {}
            left = bbox.get("left")
            right = bbox.get("right")
            if left is None or right is None:
                continue
            left, right = float(left), float(right)
            for kind, x in (("left", left), ("center", (left + right) / 2.0),
                            ("right", right)):
                edges.append((x, kind, pl))

            slots = pl.get("slots") or []
            cal = pl.get("calibration") or {}
            transform = pl.get("transform") or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
            ty = float(transform[5])
            first_dy = cal.get("first_baseline_dy")
            deltas = cal.get("baseline_deltas") or []
            if first_dy is not None:
                y0 = ty + float(first_dy)
            else:
                y0 = float(bbox.get("bottom") or ty)
            text = str(pl.get("text") or "")
            lines = text.split("\r")
            non_empty = [i for i, line in enumerate(lines) if line != ""]
            font_size = 0.0
            for run in pl.get("style_runs") or []:
                font_size = max(font_size, float(run.get("font_size") or 0.0))
            for slot in slots:
                line_index = int(slot.get("line_index") or 0)
                if line_index in non_empty:
                    pos = non_empty.index(line_index)
                else:
                    pos = min(len(non_empty) - 1, max(0, line_index)) if non_empty else 0
                baseline = y0 + sum(float(d) for d in deltas[:pos])
                if len(slots) == 1 or not deltas:
                    top = float(bbox.get("top") or baseline - font_size * 0.7)
                    bottom = float(bbox.get("bottom") or baseline + font_size * 0.3)
                else:
                    half = (font_size or 62.5) * 0.55
                    top, bottom = baseline - half, baseline + half
                midline = (top + bottom) / 2.0
                horizontals.append({
                    "slot_id": slot.get("id"),
                    "slot_key": slot.get("slot_key"),
                    "product_id": slot.get("product_id"),
                    "page_name": slot.get("page_name") or page.get("name"),
                    "line_index": line_index,
                    "label": slot.get("matched_dish_text") or slot.get("original_token"),
                    "layer_index": pl.get("layer_index"),
                    "layer_name": pl.get("layer_name"),
                    "baseline_px": round(baseline, 2),
                    "baseline_norm": round(baseline / height, 6),
                    "midline_px": round(midline, 2),
                    "midline_norm": round(midline / height, 6),
                    "top_px": round(top, 2), "bottom_px": round(bottom, 2),
                    "top_norm": round(top / height, 6),
                    "bottom_norm": round(bottom / height, 6),
                })

        verticals = []
        for group in _cluster([e[0] for e in edges], tolerance):
            members = [e for e in edges if e[0] in group]
            kinds = sorted({e[1] for e in members})
            x = _median(group)
            names = sorted({e[2].get("layer_name") or e[2].get("layer_path") or ""
                            for e in members})
            verticals.append({
                "x_px": int(round(x)),
                "x_norm": round(x / width, 6),
                "edges": kinds,
                "count": len(members),
                "label": "X: %d px" % int(round(x)),
                "layers": names[:8],
            })
        verticals.sort(key=lambda g: g["x_px"])
        horizontals.sort(key=lambda g: (g["baseline_px"], g.get("slot_id") or 0))

        return {
            "ok": True,
            "page": page.get("name") or page_slug,
            "page_slug": page.get("slug") or page_slug,
            "width": width,
            "height": height,
            "vertical_guides": verticals,
            "horizontal_guides": horizontals,
            "vertical_count": len(verticals),
            "horizontal_count": len(horizontals),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
