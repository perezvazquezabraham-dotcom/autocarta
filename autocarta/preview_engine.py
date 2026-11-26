"""Live preview sub-15ms + guias de alineacion desde el manifest compilado.

El preview reutiliza el motor calibrado ``standalone_exporter`` (fuente TTF real,
color/alineacion y DropShadow del maestro) pero renderiza sobre una copia
reducida del fondo CMYK en cache con composicion parcial dirty-rect CMYK->sRGB,
cache de perfiles/transforms LittleCMS2, codificacion JPEG C++ (cv2.imencode)
y pre-calentamiento predictivo de paginas adyacentes en segundo plano.

``get_page_guides`` deriva ejes X de las columnas de precio y la baseline Y de
cada fila/slot para sincronizar la hoja de precios con la carta.
"""
from __future__ import annotations

import base64
from concurrent.futures import Future, ThreadPoolExecutor
import copy
import io
import json
import os
import sqlite3
import threading
import time
from decimal import Decimal

import cv2
import numpy as np
from PIL import Image

from autocarta import links_model
from autocarta.blueprint.store import BlueprintStore
from autocarta.blueprint.validator import plan_updates
from autocarta.engines import standalone_renderer as SR
from autocarta.engines.text_edit import adjust_ranges, apply_replacements
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE
from autocarta.inspector import fonts_check

DEFAULT_MAX_HEIGHT = 1100
JPEG_QUALITY = 88

# Pre-inicializar el codificador JPEG de OpenCV en C++ al importar el modulo.
cv2.imencode(".jpg", np.zeros((2, 2, 3), dtype=np.uint8), [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])

# --------------------------------------------------------------------------- #
# Aceleracion transparente de SE.resolve_font_path, SE._line_masks y tracking #
# de dirty-rects en SR._paste_alpha (100% thread-safe).                       #
# --------------------------------------------------------------------------- #
_ENGINE_LOCK = threading.RLock()
_FONT_PATH_CACHE: dict[str, str] = {}
_ORIG_RESOLVE_FONT_PATH = SE.resolve_font_path


def _cached_resolve_font_path(font_name: str) -> str:
    with _ENGINE_LOCK:
        cached = _FONT_PATH_CACHE.get(font_name)
    if cached is not None:
        return cached
    resolved = _ORIG_RESOLVE_FONT_PATH(font_name)
    with _ENGINE_LOCK:
        _FONT_PATH_CACHE[font_name] = resolved
    return resolved


SE.resolve_font_path = _cached_resolve_font_path

_LINE_MASKS_CACHE: dict[tuple, tuple] = {}
_LINE_MASKS_MAX = 512
_LINE_MASKS_OBJECT_CACHE: dict[tuple, tuple] = {}
_ORIG_LINE_MASKS = SE._line_masks


def _cached_line_masks(chars: list, max_size: float):
    object_key = (id(chars), round(float(max_size), 3))
    with _ENGINE_LOCK:
        object_cached = _LINE_MASKS_OBJECT_CACHE.get(object_key)
    if object_cached is not None and object_cached[0] is chars:
        return object_cached[1]
    try:
        key = (
            tuple(
                (
                    c["ch"],
                    id(c["font"]),
                    round(float(c["adv"]), 3),
                    tuple(float(v) for v in c["fill"]),
                    c["run"],
                )
                for c in chars
            ),
            round(float(max_size), 3),
        )
    except Exception:
        return _ORIG_LINE_MASKS(chars, max_size)
    with _ENGINE_LOCK:
        cached = _LINE_MASKS_CACHE.get(key)
        if cached is not None:
            with _ENGINE_LOCK:
                if len(_LINE_MASKS_OBJECT_CACHE) >= _LINE_MASKS_MAX:
                    _LINE_MASKS_OBJECT_CACHE.pop(next(iter(_LINE_MASKS_OBJECT_CACHE)))
                _LINE_MASKS_OBJECT_CACHE[object_key] = (chars, cached)
            return cached
    res = _ORIG_LINE_MASKS(chars, max_size)
    with _ENGINE_LOCK:
        if len(_LINE_MASKS_CACHE) >= _LINE_MASKS_MAX:
            _LINE_MASKS_CACHE.pop(next(iter(_LINE_MASKS_CACHE)))
        _LINE_MASKS_CACHE[key] = res
        if len(_LINE_MASKS_OBJECT_CACHE) >= _LINE_MASKS_MAX:
            _LINE_MASKS_OBJECT_CACHE.pop(next(iter(_LINE_MASKS_OBJECT_CACHE)))
        _LINE_MASKS_OBJECT_CACHE[object_key] = (chars, res)
    return res


SE._line_masks = _cached_line_masks

_DIRTY_TLS = threading.local()
_ORIG_PASTE_ALPHA = SR._paste_alpha


def _tracked_paste_alpha(region: np.ndarray, mask: np.ndarray, x0: int, y0: int,
                         color: np.ndarray):
    h, w = mask.shape
    H, W = region.shape[:2]
    sx0, sy0 = max(0, x0), max(0, y0)
    sx1, sy1 = min(W, x0 + w), min(H, y0 + h)
    if sx1 <= sx0 or sy1 <= sy0:
        return
    target = getattr(_DIRTY_TLS, "target_arr", None)
    if target is region:
        rects = getattr(_DIRTY_TLS, "rects", None)
        if rects is not None:
            rects.append((sy0, sy1, sx0, sx1))
    alpha = mask[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0][..., None]
    target = region[sy0:sy1, sx0:sx1].astype(np.float64)
    np.multiply(target, 1.0 - alpha, out=target)
    target += color * alpha
    np.clip(target, 0, 255, out=target)
    region[sy0:sy1, sx0:sx1] = target.astype(np.uint8)


SR._paste_alpha = _tracked_paste_alpha


def _db_signature(db_path: str) -> tuple:
    """Firma ultrarrapida (<0.15 ms) de SQLite sin dejar descriptores abiertos."""
    apath = os.path.abspath(str(db_path))
    try:
        st = os.stat(apath)
        with open(apath, "rb") as fh:
            fh.seek(24)
            hdr = fh.read(16)
        wal_path = apath + "-wal"
        wal_sig = None
        if os.path.exists(wal_path):
            wst = os.stat(wal_path)
            wal_sig = (wst.st_mtime_ns, wst.st_size)
        return (apath, st.st_mtime_ns, st.st_size, hdr, wal_sig)
    except OSError:
        return (apath, None, None, b"", None)


class PreviewCache:
    """Cache en memoria de manifests, fondos CMYK/sRGB por perfil ICC, geometrias y planes DB."""

    def __init__(self, max_entries: int = 24):
        self.max_entries = max_entries
        self._manifests: dict = {}
        self._backgrounds: dict = {}
        self._geometries: dict = {}
        self._db_Catalog: dict = {}
        self._link_overrides: dict = {}
        self._font_overrides: dict = {}
        self._dish_columns: dict = {}
        self._applied_pages: dict = {}
        self._guides: dict = {}
        self._lock = threading.RLock()

    def _evict(self, store: dict, limit: int | None = None):
        max_len = limit or self.max_entries
        while len(store) > max_len:
            store.pop(next(iter(store)))

    def manifest_with_key(self, manifest_path: str) -> tuple[tuple, dict]:
        path = os.path.abspath(str(manifest_path))
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
        with self._lock:
            cached = self._manifests.get(key)
        if cached is not None:
            return key, cached
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        with self._lock:
            self._manifests = {k: v for k, v in self._manifests.items() if k[0] != path}
            self._manifests[key] = data
            self._evict(self._manifests)
        return key, data

    def manifest(self, manifest_path: str) -> dict:
        _key, data = self.manifest_with_key(manifest_path)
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
            orig_mode = im.mode
            raw_icc = im.info.get("icc_profile")
            if orig_mode == "CMYK" and not raw_icc:
                raise ValueError("fondo sin perfil ICC: %s" % path)
            if max_height and orig_h > max_height:
                scale = max_height / float(orig_h)
                size = (max(1, int(round(orig_w * scale))), int(max_height))
                resized = im.resize(size, Image.LANCZOS)
            else:
                scale = 1.0
                resized = im.copy()

        if orig_mode == "CMYK":
            small = resized
            if IP.icc_color_space(raw_icc) == "CMYK":
                icc = bytes(raw_icc)
            else:
                icc, _ = IP.load_icc_bytes("Coated FOGRA39")
            arr = np.asarray(small).copy()
            srgb_im = IP.cmyk_to_srgb(Image.fromarray(arr, mode="CMYK"), icc)
            srgb_arr = np.asarray(srgb_im).copy()
            color_mode = "CMYK"
        else:
            # Maestro RGB: conservar los pixeles RGB y convertir a sRGB DIRECTAMENTE
            # (sin round-trip RGB->CMYK->sRGB, que deslavaba la saturacion).
            arr = np.asarray(resized.convert("RGB"), dtype=np.uint8).copy()
            icc = (bytes(raw_icc) if raw_icc and IP.icc_color_space(raw_icc) == "RGB"
                   else IP.get_srgb_icc_bytes())
            srgb_arr = IP.rgb_patch_to_srgb_array(arr, icc, None)
            srgb_im = Image.fromarray(srgb_arr, mode="RGB")
            color_mode = "RGB"
        src_digest = IP._profile_digest(icc)
        entry = {
            "key": key,
            "cmyk": arr,
            "icc": icc,
            "icc_digest": src_digest,
            "color_mode": color_mode,
            "srgb": srgb_im,
            "srgb_arr": srgb_arr,
            "srgb_by_icc": {src_digest: srgb_arr},
            "dish_layouts": {},
            "width": arr.shape[1],
            "height": arr.shape[0],
            "orig_width": orig_w,
            "orig_height": orig_h,
            "scale": scale,
            "path": path,
        }
        with self._lock:
            self._backgrounds = {
                k: v for k, v in self._backgrounds.items()
                if k[0] != path or k[3] != key[3]
            }
            self._backgrounds[key] = entry
            self._evict(self._backgrounds)
        return entry

    def background_srgb_array(self, bg_entry: dict, target_icc: bytes | None) -> np.ndarray:
        """Devuelve el fondo sRGB uint8 pre-convertido para el perfil ICC dado."""
        if target_icc is None:
            return bg_entry["srgb_arr"]
        dst_digest = IP._profile_digest(target_icc)
        if dst_digest == bg_entry.get("icc_digest") and bytes(target_icc) == bytes(bg_entry["icc"]):
            return bg_entry["srgb_arr"]
        srgb_map = bg_entry.setdefault("srgb_by_icc", {})
        with self._lock:
            cached = srgb_map.get(dst_digest)
        if cached is not None:
            return cached
        converted = (
            IP.rgb_patch_to_srgb_array(bg_entry["cmyk"], bg_entry["icc"], target_icc)
            if bg_entry.get("color_mode") == "RGB"
            else IP.cmyk_patch_to_srgb_array(bg_entry["cmyk"], bg_entry["icc"], target_icc)
        )
        with self._lock:
            srgb_map[dst_digest] = converted
        return converted

    def db_snapshot(self, db_path: str, db_sig: tuple, template_id: int | None,
                    variant_id: int) -> dict:
        """Carga y cachea precios, slots y tablas de resolucion en una sola conexion SQLite."""
        key = (db_sig, int(template_id) if template_id is not None else None, int(variant_id))
        with self._lock:
            cached = self._db_Catalog.get(key)
        if cached is not None:
            return cached

        prices = SE._load_db_prices(db_path, int(variant_id))
        slots = None
        product_ids: set[int] = set()
        price_map: dict[int, tuple[int, str]] = {}
        slot_map: dict[str, tuple[int, str]] = {}

        store = BlueprintStore(db_path)
        try:
            if template_id is not None:
                try:
                    slots = store.load_blueprint(int(template_id))["slots"]
                except ValueError:
                    slots = None
            for row in store.conn.execute("SELECT id FROM products"):
                product_ids.add(int(row["id"]))
            for row in store.conn.execute("SELECT id, product_id, price_label FROM product_prices"):
                price_map[int(row["id"])] = (int(row["product_id"]), str(row["price_label"]))
            for row in store.conn.execute(
                "SELECT slot_key, product_id, price_label FROM blueprint_slots WHERE product_id IS NOT NULL"
            ):
                slot_map[str(row["slot_key"])] = (int(row["product_id"]), str(row["price_label"] or "default"))
        finally:
            store.close()

        snap = {
            "prices": prices,
            "slots": slots,
            "product_ids": product_ids,
            "price_map": price_map,
            "slot_map": slot_map,
        }
        with self._lock:
            self._db_Catalog[key] = snap
            self._evict(self._db_Catalog, limit=32)
        return snap

    def font_overrides(self, db_path: str, db_sig: tuple) -> dict:
        """Overrides de fuentes cacheados por la firma de la BD (0 lecturas)."""
        with self._lock:
            cached = self._font_overrides.get(db_sig)
        if cached is not None:
            return cached
        try:
            overrides = fonts_check.load_font_overrides(db_path)
        except Exception:
            overrides = {}
        with self._lock:
            self._font_overrides[db_sig] = overrides
            self._evict(self._font_overrides, limit=16)
        return overrides

    def dish_columns(self, key: tuple, compute) -> dict:
        """Banda X de platos por pagina: re-escanea el fondo solo una vez."""
        with self._lock:
            cached = self._dish_columns.get(key)
        if cached is not None:
            return cached
        out = compute()
        with self._lock:
            self._dish_columns[key] = out
            self._evict(self._dish_columns, limit=32)
        return out


_CACHE = PreviewCache()


def _manifest_with_template_override(manifest_path: str,
                                     template_id_override: int | None = None):
    manifest_key, manifest = _CACHE.manifest_with_key(manifest_path)
    if template_id_override is None:
        return manifest_key, manifest
    template_id = int(template_id_override)
    cloned = dict(manifest)
    cloned["template"] = dict(manifest.get("template") or {})
    cloned["template"]["id"] = template_id
    return manifest_key + (template_id,), cloned


def invalidate_font_overrides_cache() -> None:
    with _CACHE._lock:
        _CACHE._font_overrides.clear()

# --------------------------------------------------------------------------- #
# Pre-warmer predictivo en segundo plano (1 solo worker acotado, thread-safe) #
# --------------------------------------------------------------------------- #
_PREWARM_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="autocarta-prewarm")
_PREWARM_LOCK = threading.Lock()
_PREWARM_PENDING: set[tuple] = set()
_PREWARM_DONE: set[tuple] = set()
_PREWARM_LAST_FUTURE: Future | None = None


def _do_prewarm(manifest_path: str, page_slug: str, icc_profile: str | None,
                max_height: int, db_path: str | None = None,
                variant_id: int | None = None) -> dict:
    warmed_pages = []
    warmed_iccs = []
    try:
        target_icc = None
        if icc_profile and str(icc_profile).strip().casefold() not in ("", "original", "none"):
            target_icc, _ = IP.load_icc_bytes(icc_profile)
        manifest = _CACHE.manifest(manifest_path)
        pages = manifest.get("pages") or []
        cur_page = _page(manifest, page_slug)
        if cur_page is None:
            return {"ok": False, "warmed_pages": [], "warmed_iccs": []}
        cur_idx = next((i for i, p in enumerate(pages) if p is cur_page), -1)

        # 1. Pre-calentar paginas adyacentes (page + 1, page - 1)
        adj_indices = []
        if cur_idx >= 0:
            if cur_idx + 1 < len(pages):
                adj_indices.append(cur_idx + 1)
            if cur_idx - 1 >= 0:
                adj_indices.append(cur_idx - 1)
        for idx in adj_indices:
            adj_page = pages[idx]
            adj_slug = str(adj_page.get("slug") or adj_page.get("name") or idx)
            bg_path = _bg_path(manifest_path, manifest, adj_page)
            if os.path.isfile(bg_path):
                bg_entry = _CACHE.background(bg_path, max_height)
                if target_icc is not None:
                    _CACHE.background_srgb_array(bg_entry, target_icc)
                f = float(bg_entry["scale"])
                base_ratio = _page_base_ratio(manifest, adj_page)
                for pl in adj_page.get("price_layers") or []:
                    if pl.get("visible") is False:
                        continue
                    try:
                        price_layer_geometry(pl, base_ratio)
                        cal = pl.get("calibration") or {}
                        font_ratio = float(cal.get("size_ratio") or base_ratio)
                        scaled = SE._norm_layer(_scale_layer(pl, {}, f, font_ratio))
                        tr = scaled["transform"]
                        sc_val = float(np.hypot(tr[0], tr[1])) or 1.0
                        sr = adjust_ranges(
                            [{"from": r["start"], "to": r["end"], **r}
                             for r in scaled.get("style_runs") or []], [])
                        pr = adjust_ranges(
                            [{"from": r["start"], "to": r["end"], **r}
                             for r in scaled.get("paragraph_runs") or []], [])
                        lines = (scaled.get("new_text") or "").split("\r")
                        ls = 0
                        for ln in lines:
                            if ln != "":
                                chars, _adv, max_sz, _just = SE._line_layout(
                                    ln, ls, sr, pr, sc_val, float(scaled["size_ratio"])
                                )
                                SE._line_masks(chars, max_sz)
                            ls += len(ln) + 1
                    except Exception:
                        pass
                warmed_pages.append(adj_slug)

        # 2. Pre-calentar transforms LittleCMS2 para los 5 perfiles curados
        cur_bg_path = _bg_path(manifest_path, manifest, cur_page)
        if os.path.isfile(cur_bg_path):
            cur_bg = _CACHE.background(cur_bg_path, max_height)
            src_icc = cur_bg["icc"]
            for prof in IP.list_available_profiles():
                if prof.get("exists"):
                    dst_bytes, _ = IP.load_icc_bytes(prof["id"])
                    if (IP.icc_color_space(src_icc) == "CMYK"
                            and IP._profile_digest(src_icc) != IP._profile_digest(dst_bytes)):
                        IP._get_cmyk_to_cmyk_transform(src_icc, dst_bytes)
                    IP._get_cmyk_to_srgb_transform(dst_bytes)
                    warmed_iccs.append(prof["id"])
    except Exception:
        pass
    return {"ok": True, "warmed_pages": warmed_pages, "warmed_iccs": warmed_iccs}


def prewarm_adjacent_pages(manifest_path: str, page_slug: str,
                           icc_profile: str | None = None,
                           max_height: int = DEFAULT_MAX_HEIGHT,
                           blocking: bool = False,
                           db_path: str | None = None,
                           variant_id: int | None = None) -> Future | dict | None:
    """Pre-calienta en background (o sincronicamente si blocking=True) las paginas N±1."""
    global _PREWARM_LAST_FUTURE
    apath = os.path.abspath(str(manifest_path))
    norm_slug = str(page_slug or "").strip().lower()
    norm_icc = str(icc_profile or "").strip().casefold()
    try:
        manifest = _CACHE.manifest(apath)
        signatures = [os.stat(apath)]
        for page in manifest.get("pages") or []:
            bg_path = _bg_path(apath, manifest, page)
            try:
                signatures.append(os.stat(bg_path))
            except OSError:
                signatures.append(None)
        fingerprint = tuple((st.st_mtime_ns, st.st_size) if st is not None else None
                            for st in signatures)
    except Exception:
        fingerprint = None
    task_key = (apath, norm_slug, norm_icc, int(max_height), fingerprint)
    if blocking:
        return _do_prewarm(apath, norm_slug, icc_profile, int(max_height),
                           db_path=db_path, variant_id=variant_id)

    with _PREWARM_LOCK:
        if task_key in _PREWARM_DONE:
            return None
        if task_key in _PREWARM_PENDING:
            return _PREWARM_LAST_FUTURE
        _PREWARM_PENDING.add(task_key)

    def _runner():
        try:
            result = _do_prewarm(apath, norm_slug, icc_profile, int(max_height),
                                 db_path=db_path, variant_id=variant_id)
            with _PREWARM_LOCK:
                if result.get("ok"):
                    _PREWARM_DONE.add(task_key)
                    if len(_PREWARM_DONE) > 64:
                        _PREWARM_DONE.pop(next(iter(_PREWARM_DONE)))
            return result
        finally:
            with _PREWARM_LOCK:
                _PREWARM_PENDING.discard(task_key)

    try:
        fut = _PREWARM_EXECUTOR.submit(_runner)
        with _PREWARM_LOCK:
            _PREWARM_LAST_FUTURE = fut
        return fut
    except RuntimeError:
        with _PREWARM_LOCK:
            _PREWARM_PENDING.discard(task_key)
        return None


def wait_prewarm(timeout: float = 5.0) -> bool:
    """Espera a que concluya la tarea de pre-calentamiento en curso (util en tests)."""
    with _PREWARM_LOCK:
        fut = _PREWARM_LAST_FUTURE
    if fut is None:
        return True
    try:
        fut.result(timeout=timeout)
        return True
    except Exception:
        return False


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


def page_dimensions(manifest: dict, page: dict,
                    manifest_path: str | None = None) -> tuple[int, int]:
    info = page.get("background_info") or {}
    try:
        width = int(info.get("width") or manifest.get("width") or 0)
    except (TypeError, ValueError):
        width = 0
    try:
        height = int(info.get("height") or manifest.get("height") or 0)
    except (TypeError, ValueError):
        height = 0
    if (width <= 0 or height <= 0) and manifest_path:
        bg_path = _bg_path(manifest_path, manifest, page)
        if os.path.isfile(bg_path):
            with Image.open(bg_path) as image:
                image_width, image_height = image.size
            width = width if width > 0 else int(image_width)
            height = height if height > 0 else int(image_height)
    return max(1, width), max(1, height)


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
        elif key in ("line_dx_offsets", "line_dy_offsets"):
            out[key] = {int(k): float(v) * f for k, v in (value or {}).items()}
        elif key == "baseline_deltas":
            out[key] = [float(v) * f for v in value]
        elif key == "drop_shadow" and isinstance(value, dict):
            shadow = dict(value)
            for k in ("spread_px", "sigma_px"):
                if shadow.get(k) is not None:
                    shadow[k] = float(shadow[k]) * f
            out[key] = shadow
        elif key in ("rendered_lines", "anchor"):
            out[key] = value
    return out


def _scale_layer(pl: dict, update: dict, f: float, font_ratio: float) -> dict:
    bbox = pl.get("bbox") or {}
    transform = list(pl.get("transform") or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0])
    transform[4] = float(transform[4]) * f
    transform[5] = float(transform[5]) * f
    out = {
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
    # box_bounds va en coords locales pre-transform: no se escala (igual que
    # font_size), lo escala el transform; shape_type es solo el tipo de caja.
    for key in ("shape_type", "box_bounds"):
        if pl.get(key) is not None:
            out[key] = pl[key]
    return out


def _apply_overrides_from_snap(base_prices: dict, overrides: dict | None,
                               snap: dict) -> dict:
    if not overrides:
        return base_prices
    prices = dict(base_prices)
    product_ids = snap["product_ids"]
    price_map = snap["price_map"]
    slot_map = snap["slot_map"]
    for key, value in overrides.items():
        product_id = None
        price_label = "default"
        if isinstance(key, tuple) and len(key) == 2:
            product_id, price_label = int(key[0]), str(key[1])
        else:
            probe = str(key)
            if probe.startswith("product:"):
                product_id = int(probe.split(":", 1)[1])
            elif probe.startswith("price:"):
                hit = price_map.get(int(probe.split(":", 1)[1]))
                if hit:
                    product_id, price_label = hit
            elif probe.startswith("slot:"):
                hit = slot_map.get(probe.split(":", 1)[1])
                if hit:
                    product_id, price_label = hit
            else:
                try:
                    numeric = int(probe)
                except ValueError:
                    hit = slot_map.get(probe)
                    if hit:
                        product_id, price_label = hit
                else:
                    if numeric in product_ids:
                        product_id = numeric
                    else:
                        hit = price_map.get(numeric)
                        if hit:
                            product_id, price_label = hit
        if product_id is not None:
            prices[(product_id, price_label)] = _to_decimal(value)
    return prices


def _load_prices(db_path: str, variant_id: int, overrides: dict | None) -> dict:
    db_sig = _db_signature(db_path)
    snap = _CACHE.db_snapshot(db_path, db_sig, None, int(variant_id))
    return _apply_overrides_from_snap(snap["prices"], overrides, snap)


def _plan(manifest_path: str, manifest: dict, page: dict, db_path: str,
          variant_id: int, overrides: dict | None,
          db_sig: tuple | None = None, page_only: bool = False,
          template_id_override: int | None = None) -> dict:
    tpl = dict(manifest.get("template") or {})
    if template_id_override is not None:
        tpl["id"] = int(template_id_override)
    tpl_id = int(tpl["id"]) if tpl.get("id") is not None else None
    if db_sig is None:
        db_sig = _db_signature(db_path)
    snap = _CACHE.db_snapshot(db_path, db_sig, tpl_id, int(variant_id))
    slots = snap["slots"]
    if slots is None:
        slots = []
        target_pages = [page] if page_only and page is not None else (manifest.get("pages") or [])
        for p in target_pages:
            for pl in p.get("price_layers") or []:
                slots.extend(pl.get("slots") or [])
    elif page_only and page is not None:
        page_layer_indices = {pl.get("layer_index") for pl in page.get("price_layers") or []}
        slots = [s for s in slots if s.get("layer_index") in page_layer_indices]

    if variant_id is not None:
        tpl = dict(tpl)
        tpl["variant_id"] = int(variant_id)
    prices = _apply_overrides_from_snap(snap["prices"], overrides, snap)

    layers = []
    target_pages = [page] if page_only and page is not None else (manifest.get("pages") or [])
    for p in target_pages:
        for pl in p.get("price_layers") or []:
            layers.append({
                "index": pl.get("layer_index"), "path": pl.get("layer_path"),
                "name": pl.get("layer_name"), "visible": pl.get("visible"),
                "text": {"text": pl.get("text") or "",
                         "engine": {"style_runs": pl.get("style_runs") or [],
                                    "paragraph_runs": pl.get("paragraph_runs") or []}}})
    return plan_updates({"template": tpl, "slots": slots}, prices, {"layers": layers})


def _saved_link_calibration(manifest: dict, page: dict, db_path: str,
                            db_sig: tuple | None = None) -> dict:
    """Overrides de ligas guardados, indexados por layer_index de precio."""
    template_id = (manifest.get("template") or {}).get("id")
    slug = page.get("slug") or page.get("name")
    if template_id is None or not slug:
        return {}
    if db_sig is None:
        db_sig = _db_signature(db_path)
    cache_key = (db_sig, int(template_id), str(slug))
    with _CACHE._lock:
        cached = _CACHE._link_overrides.get(cache_key)
    if cached is not None:
        return cached

    conn = None
    try:
        conn = sqlite3.connect(db_path)
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_link_groups'"
        ).fetchone()
        if not exists:
            with _CACHE._lock:
                _CACHE._link_overrides[cache_key] = {}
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
        pair = min(group.pairs, key=lambda p: (p.line_index, p.slot_id))
        out[int(pair.price_layer_index)] = {
            "dx": float(pair.dx_offset or 0.0),
            "dy": links_model.compute_group_dy_base(group),
            "spacing": float(group.spacing_delta_px or 0.0),
            "baseline_deltas": [float(d) for d in (group.price_baseline_deltas or [])],
            "pair_offsets": {
                int(p.line_index): {
                    "dx_dish": float(p.dx_offset),
                    "dy": float(p.dy_offset),
                    "dx_price": float(p.dx_offset) + float(p.price_dx_offset),
                }
                for p in group.pairs
            },
        }
    with _CACHE._lock:
        _CACHE._link_overrides[cache_key] = out
        _CACHE._evict(_CACHE._link_overrides, limit=64)
    return out


def _apply_saved_link_calibration(manifest: dict, page: dict, db_path: str,
                                  page_slug: str,
                                  overrides: dict | None = None):
    """Clona el manifest en memoria y aplica las ligas guardadas al preview.

    Nunca muta el manifest en cache: cada render trabaja sobre una copia.
    """
    if overrides is None:
        overrides = _saved_link_calibration(manifest, page, db_path)
    if not overrides:
        return manifest, page
    pages = list(manifest.get("pages") or [])
    page_index = next((i for i, candidate in enumerate(pages) if candidate is page), -1)
    page = copy.deepcopy(page)
    if page_index >= 0:
        pages[page_index] = page
    manifest = dict(manifest)
    manifest["pages"] = pages
    page_w, page_h = page_dimensions(manifest, page)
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
            has_dx_key = any(
                key in cal for key in ("left_dx", "center_dx", "right_dx")
            )
            for key in ("left_dx", "center_dx", "right_dx"):
                if key in cal:
                    cal[key] = float(cal[key]) + dx
            if not has_dx_key:
                cal["left_dx"] = dx
                cal["center_dx"] = (left + right) / 2.0 - float(transform[4]) + dx
                cal["right_dx"] = right - float(transform[4]) + dx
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
        pair_offsets = delta.get("pair_offsets") or {}
        if pair_offsets:
            spacing = float(delta.get("spacing") or 0.0)
            line_dx, line_dy = {}, {}
            for key, off in pair_offsets.items():
                k = int(key)
                line_dx[k] = float(off.get("dx_price", dx)) - dx
                line_dy[k] = float(off.get("dy", dy)) - (dy + k * spacing)
            if any(line_dx.values()):
                cal["line_dx_offsets"] = line_dx
            if any(line_dy.values()):
                cal["line_dy_offsets"] = line_dy
        layer["calibration"] = cal
    return manifest, page


def _geom_cache_key(pl: dict, base_ratio: float) -> tuple:
    cal = pl.get("calibration") or {}
    bbox = pl.get("bbox") or {}
    return (
        pl.get("layer_index"),
        pl.get("layer_path"),
        pl.get("text") or "",
        round(float(base_ratio), 6),
        tuple(float(v) for v in (pl.get("transform") or ())),
        (bbox.get("top"), bbox.get("bottom"), bbox.get("left"), bbox.get("right")),
        cal.get("size_ratio"),
        cal.get("first_baseline_dy"),
        tuple(float(v) for v in (cal.get("baseline_deltas") or ())),
        tuple(sorted((int(k), float(v)) for k, v in
                     (cal.get("line_dx_offsets") or {}).items())),
        tuple(sorted((int(k), float(v)) for k, v in
                     (cal.get("line_dy_offsets") or {}).items())),
        cal.get("rendered_lines"),
        json.dumps(pl.get("style_runs") or [], sort_keys=True, ensure_ascii=False),
        json.dumps(pl.get("paragraph_runs") or [], sort_keys=True, ensure_ascii=False),
    )


def price_layer_geometry(pl: dict, base_ratio: float = 1.0) -> dict | None:
    """Geometria compartida con el exportador para que Ligas y preview no diverjan."""
    try:
        gkey = _geom_cache_key(pl, base_ratio)
        with _CACHE._lock:
            cached = _CACHE._geometries.get(gkey)
        if cached is not None:
            return cached
        res = SE._price_layer_geometry(pl, base_ratio)
        if res is not None:
            with _CACHE._lock:
                _CACHE._geometries[gkey] = res
                _CACHE._evict(_CACHE._geometries, limit=128)
        return res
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
                     f: float, price_left_px: float,
                     bg_entry: dict | None = None) -> dict | None:
    """Mide tira de tinta por plato y banda X del plato, a la izquierda del precio."""
    if not baselines or font_px <= 0:
        return None
    cache_key = None
    if bg_entry is not None:
        cache_key = (
            tuple(round(float(b), 2) for b in baselines),
            round(float(font_px), 2),
            round(float(f), 6),
            round(float(price_left_px), 2),
        )
        with _CACHE._lock:
            cached = bg_entry.get("dish_layouts", {}).get(cache_key)
        if cached is not None:
            return cached

    h, w = arr.shape[:2]
    dark = bg_entry.get("_dark_mask") if bg_entry is not None else None
    if dark is None:
        ink = arr.astype(np.float64).mean(axis=2)
        paper = float(np.median(ink))
        dark = ink > max(70.0, paper + 55.0)
        if bg_entry is not None:
            with _CACHE._lock:
                bg_entry["_dark_mask"] = dark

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
    res = {"rows": rows, "block": (block0, block1),
           "x0": max(0, x0 - margin_x), "x1": min(x_right, x1 + margin_x)}
    if bg_entry is not None and cache_key is not None:
        with _CACHE._lock:
            bg_entry.setdefault("dish_layouts", {})[cache_key] = res
    return res


def page_dish_columns(manifest_path: str, manifest: dict, page: dict,
                       db_path: str) -> dict:
    """Banda X ajustada del texto de plato (px pagina), por capa de precio."""
    manifest_key, _ = _CACHE.manifest_with_key(manifest_path)
    template_id = (manifest.get("template") or {}).get("id")
    cache_key = (manifest_key, int(template_id) if template_id is not None else None,
                 str(page.get("slug") or page.get("name") or ""))

    def compute():
        try:
            bg_path = _bg_path(manifest_path, manifest, page)
            if not os.path.isfile(bg_path):
                return {}
            bg = _CACHE.background(bg_path)
            f = float(bg["scale"])
            base_ratio = _page_base_ratio(manifest, page)
            out = {}
            for pl in page.get("price_layers") or []:
                bbox = pl.get("bbox") or {}
                left = float(bbox.get("left") or 0.0)
                right = float(bbox.get("right") if bbox.get("right") is not None else left)
                if links_model.is_integrated_price_layer(pl):
                    out[int(pl.get("layer_index"))] = (left, right)
                    continue
                geom = price_layer_geometry(pl, base_ratio)
                if not geom:
                    continue
                baselines = [float(v) for _k, v in sorted(geom["baselines"].items())]
                layout = _dish_ink_layout(bg["cmyk"], baselines, geom["font_px"], f,
                                          left, bg_entry=bg)
                if layout:
                    out[int(pl.get("layer_index"))] = (layout["x0"] / f, layout["x1"] / f)
            return out
        except Exception:
            return {}

    return _CACHE.dish_columns(cache_key, compute)



def _move_dish_with_price(arr: np.ndarray, bg_cmyk: np.ndarray, layout: dict,
                          shifts: list[float], dx_view,
                          bg_entry: dict | None = None) -> tuple[int, int, int, int] | None:
    """Borra el bloque de plato y reestampa cada fila con el desplazamiento del precio.

    Devuelve el dirty-rect (y0, y1, x0, x1) modificado en ``arr``.
    """
    h, w = arr.shape[:2]
    block0, block1 = layout["block"]
    x0, x1 = layout["x0"], layout["x1"]
    if x1 <= x0:
        return None
    int_shifts = tuple(int(round(s)) for s in shifts)
    if isinstance(dx_view, (list, tuple)):
        int_dxs = tuple(int(round(dx_view[k] if k < len(dx_view) else 0))
                        for k in range(len(layout["rows"])))
    else:
        int_dxs = (int(round(dx_view)),) * len(layout["rows"])
    moved_indices = [k for k in range(len(layout["rows"]))
                     if (k < len(int_shifts) and int_shifts[k] != 0) or int_dxs[k] != 0]
    if not moved_indices:
        return None
    rows_key = tuple(layout["rows"])
    move_key = (block0, block1, x0, x1, rows_key, int_shifts, int_dxs)
    if bg_entry is not None:
        with _CACHE._lock:
            cached_move = bg_entry.get("_dish_moves", {}).get(move_key)
        if cached_move is not None:
            r_y0, r_y1, r_x0, r_x1, patch = cached_move
            arr[r_y0:r_y1, r_x0:r_x1] = patch
            return (r_y0, r_y1, r_x0, r_x1)

    strips = [bg_cmyk[y0:y1, x0:x1].copy() for y0, y1 in layout["rows"]]
    sample = 3
    n_ch = arr.shape[2]
    paper_samples = []
    for ya, yb in ((block0 - sample, block0), (block1, block1 + sample)):
        ya, yb = max(0, ya), min(h, yb)
        if yb > ya:
            paper_samples.append(arr[ya:yb, x0:x1].reshape(-1, n_ch))
    for xa, xb in ((x0 - sample, x0), (x1, x1 + sample)):
        xa, xb = max(0, xa), min(w, xb)
        if xb > xa:
            paper_samples.append(arr[block0:block1, xa:xb].reshape(-1, n_ch))
    paper_color = (np.median(np.concatenate(paper_samples), axis=0)
                   if paper_samples else np.median(bg_cmyk, axis=(0, 1)))
    ramp = (np.arange(x1 - x0)[:, None] / max(1, x1 - x0 - 1))

    # Borrar SOLO las bandas de filas que realmente se movieron, conservando
    # intactos los platillos quietos y las descripciones intermedias.
    dy0, dy1, dx0, dx1 = h, 0, x0, x1
    for k in moved_indices:
        ry0, ry1 = layout["rows"][k]
        ry0_c, ry1_c = max(0, ry0), min(h, ry1)
        for y in range(ry0_c, ry1_c):
            left = bg_cmyk[y, max(0, x0 - sample):x0]
            right = bg_cmyk[y, x1:min(w, x1 + sample)]
            lcolor = np.median(left, axis=0) if left.size else paper_color
            rcolor = np.median(right, axis=0) if right.size else paper_color
            arr[y, x0:x1] = np.clip(
                lcolor[None, :] + (rcolor - lcolor)[None, :] * ramp,
                0, 255).astype(np.uint8)
        dy0 = min(dy0, ry0_c)
        dy1 = max(dy1, ry1_c)

    for k in moved_indices:
        strip = strips[k]
        y0, _y1 = layout["rows"][k]
        sh = int_shifts[k] if k < len(int_shifts) else 0
        idx_dx = int_dxs[k]
        ty0 = y0 + sh
        tx0 = x0 + idx_dx
        ty0 = max(0, min(h - strip.shape[0], ty0))
        tx0 = max(0, min(w - strip.shape[1], tx0))
        ty1 = ty0 + strip.shape[0]
        tx1 = tx0 + strip.shape[1]
        arr[ty0:ty1, tx0:tx1] = strip
        dy0 = min(dy0, ty0)
        dy1 = max(dy1, ty1)
        dx0 = min(dx0, tx0)
        dx1 = max(dx1, tx1)
    r_y0, r_y1, r_x0, r_x1 = max(0, dy0), min(h, dy1), max(0, dx0), min(w, dx1)
    if bg_entry is not None:
        with _CACHE._lock:
            moves = bg_entry.setdefault("_dish_moves", {})
            if len(moves) >= 16:
                moves.pop(next(iter(moves)))
            moves[move_key] = (r_y0, r_y1, r_x0, r_x1, arr[r_y0:r_y1, r_x0:r_x1].copy())
    return (r_y0, r_y1, r_x0, r_x1)


def _merge_dirty_rects(rects: list[tuple[int, int, int, int]],
                       h: int, w: int, pad: int = 24) -> list[tuple[int, int, int, int]]:
    """Agrupa rectangulos sucios cercanos o solapados para minimizar llamadas LittleCMS2."""
    boxes = []
    for y0, y1, x0, x1 in rects:
        cy0, cy1 = max(0, int(y0)), min(h, int(y1))
        cx0, cx1 = max(0, int(x0)), min(w, int(x1))
        if cy1 > cy0 and cx1 > cx0:
            boxes.append((cy0, cy1, cx0, cx1))
    if len(boxes) <= 1:
        return boxes
    merged = True
    while merged and len(boxes) > 1:
        merged = False
        out = []
        used = [False] * len(boxes)
        for i in range(len(boxes)):
            if used[i]:
                continue
            ay0, ay1, ax0, ax1 = boxes[i]
            for j in range(i + 1, len(boxes)):
                if used[j]:
                    continue
                by0, by1, bx0, bx1 = boxes[j]
                if not (ay1 + pad < by0 or by1 + pad < ay0 or ax1 + pad < bx0 or bx1 + pad < ax0):
                    ay0, ay1 = min(ay0, by0), max(ay1, by1)
                    ax0, ax1 = min(ax0, bx0), max(ax1, bx1)
                    used[j] = True
                    merged = True
            out.append((ay0, ay1, ax0, ax1))
        boxes = out
    return boxes


def _encode_jpeg_base64(rgb_arr: np.ndarray, quality: int = JPEG_QUALITY) -> str:
    """Codifica un array RGB uint8 a JPEG base64 con OpenCV C++ (libjpeg-turbo)."""
    bgr = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2BGR)
    ok, enc = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:
        buf = io.BytesIO()
        Image.fromarray(rgb_arr, mode="RGB").save(buf, format="JPEG", quality=quality, optimize=False)
        raw = buf.getvalue()
    else:
        raw = enc.tobytes()
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")


_FALLBACK_FONT_CACHE: list[str | None] = []


def _preview_fallback_font_name() -> str | None:
    """Devuelve una fuente instalada segura para fallback visual SOLO en vista previa."""
    if _FALLBACK_FONT_CACHE:
        return _FALLBACK_FONT_CACHE[0]
    from autocarta.inspector import fonts_check
    installed = fonts_check.scan_installed_fonts()
    for candidate in ("Arial-BoldMT", "ArialMT", "SegoeUI-Bold", "SegoeUI",
                      "Futura-75Bold", "Calibri-Bold", "Verdana-Bold"):
        try:
            SR.resolve_font_path(candidate, installed)
            _FALLBACK_FONT_CACHE.append(candidate)
            return candidate
        except Exception:
            continue
    for item in installed.get("fonts") or []:
        ps = item.get("postscript")
        if ps:
            _FALLBACK_FONT_CACHE.append(ps)
            return ps
    _FALLBACK_FONT_CACHE.append(None)
    return None


def _layer_with_fallback_fonts(layer: dict, fallback_font: str) -> tuple[dict, list[str]]:
    from autocarta.inspector import fonts_check
    installed = fonts_check.scan_installed_fonts()
    missing = []
    new_runs = []
    for sr in layer.get("style_runs") or []:
        sr_copy = dict(sr)
        fn = sr_copy.get("font_name")
        if fn:
            try:
                SR.resolve_font_path(fn, installed)
            except Exception:
                if fn not in missing:
                    missing.append(fn)
                sr_copy["font_name"] = fallback_font
        new_runs.append(sr_copy)
    cloned = dict(layer)
    cloned["style_runs"] = new_runs
    return cloned, missing


def _inpaint_composite_bbox(arr: np.ndarray, bbox: dict, pad: int = 2) -> tuple[int, int, int, int] | None:
    """Limpia el precio original pintado en un composite no compilado usando el color de borde."""
    h, w = arr.shape[:2]
    y0 = max(0, int(round(float(bbox.get("top") or 0))) - pad)
    y1 = min(h, int(round(float(bbox.get("bottom") or 0))) + pad)
    x0 = max(0, int(round(float(bbox.get("left") or 0))) - pad)
    x1 = min(w, int(round(float(bbox.get("right") or 0))) + pad)
    if y1 <= y0 or x1 <= x0:
        return None
    samples = []
    by0, by1 = max(0, y0 - 4), min(h, y1 + 4)
    bx0, bx1 = max(0, x0 - 4), min(w, x1 + 4)
    if by0 < y0:
        samples.append(arr[by0:y0, bx0:bx1].reshape(-1, arr.shape[2]))
    if y1 < by1:
        samples.append(arr[y1:by1, bx0:bx1].reshape(-1, arr.shape[2]))
    if bx0 < x0:
        samples.append(arr[y0:y1, bx0:x0].reshape(-1, arr.shape[2]))
    if x1 < bx1:
        samples.append(arr[y0:y1, x1:bx1].reshape(-1, arr.shape[2]))
    if samples:
        ring = np.concatenate(samples, axis=0)
        fill = np.median(ring, axis=0).astype(arr.dtype)
    else:
        overall = np.median(arr.reshape(-1, arr.shape[2]), axis=0).astype(arr.dtype)
        if not np.any(overall):
            return None
        fill = overall
    arr[y0:y1, x0:x1] = fill
    return (y0, y1, x0, x1)


def render_page_preview(manifest_path: str, db_path: str, variant_id: int,
                        page_slug: str, price_overrides: dict | None = None,
                        highlight_changes: bool = False,
                        max_height: int = DEFAULT_MAX_HEIGHT,
                        icc_profile: str | None = None,
                         use_dirty_rects: bool = True,
                         prewarm: bool = True,
                         show_original: bool = False,
                         template_id_override: int | None = None) -> dict:
    """Renderiza una pagina real con los precios actualizados, como JPEG sRGB.

    Con ``icc_profile`` se aplica soft-proofing CMYK real: la imagen CMYK se
    convierte al perfil de impresion destino (BPC) y luego a sRGB con ese perfil.
    Con ``use_dirty_rects=True`` (por defecto) convierte por LittleCMS2 solo las
    regiones sucias (precios + platos movidos por Ligas) sobre el fondo sRGB
    cacheado por ``(page, icc_profile)``.
    """
    try:
        t0 = time.perf_counter()
        target_icc = None
        icc_profile_applied = "Original"
        icc_norm = str(icc_profile or "").strip().casefold()
        if icc_norm not in ("", "original", "none", "srgb", "rgb", "adobe rgb", "adobe rgb (1998)"):
            loaded_icc, loaded_name = IP.load_icc_bytes(icc_profile)
            if IP.icc_color_space(loaded_icc) == "CMYK":
                target_icc, icc_profile_applied = loaded_icc, loaded_name

        manifest_key, manifest = _manifest_with_template_override(
            manifest_path, template_id_override)
        page = _page(manifest, page_slug)
        if page is None:
            return {"ok": False, "error": "pagina no encontrada: %s" % page_slug}
        orig_page = page

        db_sig = _db_signature(db_path)
        font_overrides = _CACHE.font_overrides(db_path, db_sig)
        overrides = {} if show_original else _saved_link_calibration(
            manifest, page, db_path, db_sig=db_sig
        )
        if overrides:
            applied_key = (manifest_key, db_sig, str(page.get("slug") or page.get("name") or page_slug))
            with _CACHE._lock:
                cached_applied = _CACHE._applied_pages.get(applied_key)
            if cached_applied is not None:
                manifest, page = cached_applied
            else:
                manifest, page = _apply_saved_link_calibration(
                    manifest, page, db_path, page_slug, overrides=overrides
                )
                with _CACHE._lock:
                    _CACHE._applied_pages[applied_key] = (manifest, page)
                    _CACHE._evict(_CACHE._applied_pages, limit=32)

        bg_path = _bg_path(manifest_path, manifest, page)
        if not os.path.isfile(bg_path):
            return {"ok": False, "error": "fondo compilado faltante: %s" % bg_path}
        bg = _CACHE.background(bg_path, max_height)
        if show_original:
            ready = {
                pl["layer_index"]: {
                    "layer_index": pl["layer_index"],
                    "original_text": pl.get("text") or "",
                    "new_text": pl.get("text") or "",
                    "replacements": [],
                }
                for pl in (page.get("price_layers") or [])
                if pl.get("visible") is not False and pl.get("layer_index") is not None
            }
            highlight_changes = False
        else:
            plan = _plan(manifest_path, manifest, page, db_path, variant_id,
                         price_overrides, db_sig=db_sig, page_only=True,
                         template_id_override=template_id_override)
            ready = {u["layer_index"]: u for u in plan.get("ready_updates") or []}
            try:
                from autocarta import portion_edit as _portion
                tpl_id = (int(template_id_override) if template_id_override is not None
                          else (manifest.get("template") or {}).get("id"))
                portion_fixes = (_portion.load_portion_text_fixes(db_path, tpl_id)
                                 if tpl_id is not None else [])
                by_layer: dict[int, list] = {}
                for fix in portion_fixes:
                    by_layer.setdefault(int(fix["layer_index"]), []).append(fix)
                for pl in page.get("price_layers") or []:
                    if pl.get("layer_index") is None:
                        continue
                    fixes = by_layer.get(int(pl["layer_index"]))
                    if not fixes:
                        continue
                    orig_text = pl.get("text") or ""
                    entry = ready.get(pl["layer_index"])
                    reps = list((entry or {}).get("replacements") or [])
                    for fix in fixes:
                        start, end, old = fix["start"], fix["end"], fix["old"]
                        if not (0 <= start < end <= len(orig_text)) \
                                or orig_text[start:end] != old:
                            continue
                        if any(not (end <= r["start"] or start >= r["end"])
                               for r in reps):
                            continue
                        reps.append({"start": start, "end": end, "old": old,
                                     "new": fix["new"], "kind": fix.get("kind"),
                                     "text_fix_id": fix.get("id")})
                    if not reps:
                        continue
                    try:
                        new_text = apply_replacements(orig_text, reps)
                    except ValueError:
                        continue
                    if entry is None:
                        ready[pl["layer_index"]] = {
                            "layer_index": pl["layer_index"],
                            "layer_path": pl.get("layer_path") or "",
                            "layer_name": pl.get("layer_name") or "",
                            "match_text": orig_text, "new_text": new_text,
                            "replacements": reps, "slot_ids": [],
                            "is_text_fix": True,
                        }
                    else:
                        entry["replacements"] = reps
                        entry["new_text"] = new_text
            except Exception:
                pass
        page_has_own_bg = (page.get("shared_background") is False)
        is_native_clean_bg = (
            manifest.get("generated_by") == "autocarta.exporter.native_compositor"
            and page_has_own_bg
        )
        is_clean_bg_page = (
            manifest.get("generated_by") != "autocarta.onboarding"
            or page_has_own_bg
        )
        page_layers = [
            pl for pl in page.get("price_layers") or []
            if pl.get("visible") is not False
            and (
                pl.get("layer_index") in ready
                or is_native_clean_bg
                or (is_clean_bg_page and not pl.get("composite_inpaint"))
            )
        ]
        changed = sum(len((ready.get(pl["layer_index"]) or {}).get("replacements") or [])
                      for pl in page_layers)

        regions = []
        font_warnings: list[str] = []
        preview_warning = (page.get("preview_warning")
                           or manifest.get("preview_warning")
                           or page.get("preview_note")
                           or (None if page_has_own_bg else manifest.get("preview_note")))
        if preview_warning and preview_warning not in font_warnings:
            font_warnings.append(preview_warning)
        if not page_layers:
            bg_srgb_arr = _CACHE.background_srgb_array(bg, target_icc)
            rgb_arr = bg_srgb_arr
        else:
            arr = bg["cmyk"].copy()
            f = float(bg["scale"])
            base_ratio = _page_base_ratio(manifest, page)
            page_w, _page_h = page_dimensions(manifest, page, manifest_path)
            dirty_rects: list[tuple[int, int, int, int]] = []
            _DIRTY_TLS.target_arr = arr
            _DIRTY_TLS.rects = dirty_rects
            try:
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
                            pair_offsets = delta.get("pair_offsets") or {}
                            dx_views = ([
                                max(-left0, min(page_w - right0,
                                                (pair_offsets.get(k) or {}).get("dx_dish", 0.0))) * f
                                for k in keys
                            ] if pair_offsets else [
                                max(-left0, min(page_w - right0, delta["dx"])) * f
                            ] * len(keys))
                            if not links_model.is_integrated_price_layer(orig_pl):
                                layout = _dish_ink_layout(bg["cmyk"], baselines,
                                                          geom0["font_px"], f, left0,
                                                          bg_entry=bg)
                                if layout:
                                    drect = _move_dish_with_price(
                                        arr, bg["cmyk"], layout, shifts, dx_views, bg_entry=bg
                                    )
                                    if drect is not None:
                                        dirty_rects.append(drect)
                    update = ready.get(pl["layer_index"]) or {
                        "layer_index": pl.get("layer_index"),
                        "new_text": pl.get("text") or "",
                        "replacements": [],
                    }
                    is_composite = (
                        False if is_native_clean_bg else bool(
                            pl.get("composite_inpaint")
                            or (manifest.get("generated_by") == "autocarta.onboarding"
                                and not page_has_own_bg)
                        )
                    )
                    has_font_ov = bool(
                        font_overrides and any(
                            fonts_check.resolve_font_override(
                                sr.get("font_name") or sr.get("font"), font_overrides
                            )
                            for sr in (pl.get("style_runs") or [])
                        )
                    )
                    has_link_ov = bool(delta)
                    if is_composite and not (update.get("replacements") or []) and not has_font_ov and not has_link_ov:
                        # Composite sin cambios en esta capa: conservar tipografia original intacta
                        continue
                    cal = pl.get("calibration") or {}
                    font_ratio = float(cal.get("size_ratio") or base_ratio)
                    layer = _scale_layer(pl, update, f, font_ratio)
                    if font_overrides:
                        layer["style_runs"] = fonts_check.apply_font_overrides_to_runs(
                            layer["style_runs"], font_overrides)
                    if is_composite:
                        d_inpaint = _inpaint_composite_bbox(arr, layer["bbox"])
                        if d_inpaint is not None:
                            dirty_rects.append(d_inpaint)
                    sc = SE._shadow_params(SE._norm_layer(layer), layer.get("calibration") or {})
                    if sc is not None:
                        m = SR.layer_margin(layer)
                        bb = layer["bbox"]
                        st0, st1 = max(0, bb["top"] - m), min(arr.shape[0], bb["bottom"] + m)
                        sl0, sl1 = max(0, bb["left"] - m), min(arr.shape[1], bb["right"] + m)
                        if st1 > st0 and sl1 > sl0:
                            dirty_rects.append((st0, st1, sl0, sl1))
                    try:
                        regions.extend(SE.render_layer(arr, layer, layer["size_ratio"]))
                    except FileNotFoundError:
                        fb_font = _preview_fallback_font_name()
                        if not fb_font:
                            raise
                        fb_layer, missing_fonts = _layer_with_fallback_fonts(layer, fb_font)
                        for mf in missing_fonts:
                            msg = "Fuente '%s' no instalada (mostrando respaldo en vista previa)" % mf
                            if msg not in font_warnings:
                                font_warnings.append(msg)
                        regions.extend(SE.render_layer(arr, fb_layer, fb_layer["size_ratio"]))
            finally:
                _DIRTY_TLS.target_arr = None
                _DIRTY_TLS.rects = None

            patch_conv = (IP.rgb_patch_to_srgb_array
                          if bg.get("color_mode") == "RGB"
                          else IP.cmyk_patch_to_srgb_array)
            if use_dirty_rects:
                bg_srgb_arr = _CACHE.background_srgb_array(bg, target_icc)
                rgb_arr = bg_srgb_arr.copy()
                merged = _merge_dirty_rects(dirty_rects, arr.shape[0], arr.shape[1])
                for ry0, ry1, rx0, rx1 in merged:
                    rgb_arr[ry0:ry1, rx0:rx1] = patch_conv(
                        arr[ry0:ry1, rx0:rx1], bg["icc"], target_icc
                    )
            else:
                rgb_arr = patch_conv(arr, bg["icc"], target_icc)

            if highlight_changes and regions:
                rgb_im = Image.fromarray(rgb_arr, mode="RGB")
                rgb_im, _drawn = SE.draw_change_highlights(rgb_im, regions)
                rgb_arr = np.asarray(rgb_im)

        uri = _encode_jpeg_base64(rgb_arr, quality=JPEG_QUALITY)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if prewarm:
            prewarm_adjacent_pages(
                manifest_path, page_slug, icc_profile, max_height,
                blocking=False, db_path=db_path, variant_id=variant_id,
            )
        return {
            "ok": True,
            "image_data_uri": uri,
            "width": int(rgb_arr.shape[1]),
            "height": int(rgb_arr.shape[0]),
            "orig_width": int(bg["orig_width"]),
            "orig_height": int(bg["orig_height"]),
            "render_ms": elapsed_ms,
            "changed_count": int(changed),
            "icc_profile_applied": icc_profile_applied,
            "font_warnings": font_warnings,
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


def get_page_guides(manifest_path: str, page_slug: str,
                    db_path: str | None = None,
                    template_id_override: int | None = None) -> dict:
    """Guias verticales (columnas X) y horizontales (baseline de cada fila)."""
    try:
        manifest_key, manifest = _manifest_with_template_override(
            manifest_path, template_id_override)
        page = _page(manifest, page_slug)
        if page is None:
            return {"ok": False, "error": "pagina no encontrada: %s" % page_slug}
        orig_page = page
        db_sig = _db_signature(db_path) if db_path else None
        if db_path:
            manifest, page = _apply_saved_link_calibration(
                manifest, page, db_path, page_slug)
        gkey = (manifest_key, db_sig,
                str(page.get("slug") or page.get("name") or page_slug))
        with _CACHE._lock:
            cached = _CACHE._guides.get(gkey)
        if cached is not None:
            return cached

        width, height = page_dimensions(manifest, page, manifest_path)
        tolerance = max(6.0, width * 0.006)
        orig_layers = {
            pl.get("layer_index"): pl for pl in orig_page.get("price_layers") or []
        }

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
            cal = pl.get("calibration") or {}
            orig_cal = (orig_layers.get(pl.get("layer_index")) or {}).get("calibration") or {}
            anchor = str(cal.get("anchor") or "left")
            dx_key = anchor + "_dx"
            if dx_key not in ("left_dx", "center_dx", "right_dx"):
                dx_key = "left_dx"
            dx = float(cal.get(dx_key, orig_cal.get(dx_key, 0.0))) - float(
                orig_cal.get(dx_key, 0.0))
            left, right = left + dx, right + dx
            for kind, x in (("left", left), ("center", (left + right) / 2.0),
                            ("right", right)):
                edges.append((x, kind, pl))

            slots = pl.get("slots") or []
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
                line_dy = cal.get("line_dy_offsets") or {}
                baseline += float(line_dy.get(line_index, line_dy.get(str(line_index), 0)) or 0)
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

        res = {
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
        with _CACHE._lock:
            _CACHE._guides[gkey] = res
            _CACHE._evict(_CACHE._guides, limit=32)
        return res
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
