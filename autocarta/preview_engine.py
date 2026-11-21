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
    for layer in page.get("price_layers") or []:
        delta = overrides.get(int(layer.get("layer_index")))
        if delta is None:
            continue
        cal = dict(layer.get("calibration") or {})
        dx, dy = delta["dx"], delta["dy"]
        if dx:
            for key in ("left_dx", "center_dx", "right_dx"):
                if key in cal:
                    cal[key] = float(cal[key]) + dx
            if not any(key in cal for key in ("left_dx", "center_dx", "right_dx")):
                cal["left_dx"] = dx
        if dy or "first_baseline_dy" in cal:
            cal["first_baseline_dy"] = float(cal.get("first_baseline_dy") or 0.0) + dy
        if delta["baseline_deltas"]:
            cal["baseline_deltas"] = delta["baseline_deltas"]
        layer["calibration"] = cal
    return manifest, page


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
            base_ratio = float(page.get("size_ratio")
                               or manifest.get("size_ratio")
                               or (page.get("background_info") or {}).get("size_ratio")
                               or 1.0)
            for pl in page_layers:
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
