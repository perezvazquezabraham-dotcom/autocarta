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
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
import copy
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
from decimal import Decimal
from urllib.parse import quote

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
_PREVIEW_CACHE_VERSION = 1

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
        fk = getattr(SE, "_font_cache_key", None)
        key = (
            tuple(
                (
                    c["ch"],
                    fk(c["font"]) if fk is not None else id(c["font"]),
                    round(float(c["adv"]), 3),
                    round(float(c.get("h_scale") or 1.0), 4),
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

_LAYOUT_RUNS_CACHE: dict[tuple, tuple] = {}
_LAYOUT_RUNS_OBJECT_CACHE: dict[tuple, tuple] = {}
_ORIG_LAYOUT_RUNS_KEY = SE._layout_runs_key


def _cached_layout_runs_key(sr: list, pr: list) -> tuple:
    object_key = (id(sr), id(pr))
    with _ENGINE_LOCK:
        object_cached = _LAYOUT_RUNS_OBJECT_CACHE.get(object_key)
    if object_cached is not None and object_cached[0] is sr and object_cached[1] is pr:
        return object_cached[2]
    try:
        key = (
            tuple((run.get("from"), run.get("to"), run.get("index"),
                   run.get("font_name"), run.get("font_size"), run.get("font_caps"),
                   run.get("horizontal_scale"), run.get("tracking"), run.get("leading"),
                   run.get("auto_leading"), run.get("baseline_shift"),
                   (run.get("fill_color") or {}).get("Type"),
                   tuple((run.get("fill_color") or {}).get("Values") or ())) for run in sr),
            tuple((run.get("from"), run.get("to"), run.get("justification"),
                   run.get("justification_code"), run.get("space_after"),
                   run.get("space_before")) for run in pr),
        )
    except Exception:
        return _ORIG_LAYOUT_RUNS_KEY(sr, pr)
    with _ENGINE_LOCK:
        cached = _LAYOUT_RUNS_CACHE.get(key)
    if cached is None:
        cached = _ORIG_LAYOUT_RUNS_KEY(sr, pr)
        with _ENGINE_LOCK:
            if len(_LAYOUT_RUNS_CACHE) >= 512:
                _LAYOUT_RUNS_CACHE.pop(next(iter(_LAYOUT_RUNS_CACHE)))
            _LAYOUT_RUNS_CACHE[key] = cached
    with _ENGINE_LOCK:
        if len(_LAYOUT_RUNS_OBJECT_CACHE) >= 128:
            _LAYOUT_RUNS_OBJECT_CACHE.pop(next(iter(_LAYOUT_RUNS_OBJECT_CACHE)))
        _LAYOUT_RUNS_OBJECT_CACHE[object_key] = (sr, pr, cached)
    return cached


SE._layout_runs_key = _cached_layout_runs_key

_ORIG_SHADOW_MARGIN = SE._shadow_layer_margin


def _preview_shadow_margin(layer: dict) -> int:
    if not layer.get("_preview_tight_shadow"):
        return _ORIG_SHADOW_MARGIN(layer)
    shadow = SE._shadow_params(SE._norm_layer(layer), layer.get("calibration") or {})
    if shadow is None:
        return _ORIG_SHADOW_MARGIN(layer)
    offset = max(abs(float(shadow.get("dx", 0.0) or 0.0)),
                 abs(float(shadow.get("dy", 0.0) or 0.0)))
    return int(np.ceil(shadow["spread_px"] + 4.0 * shadow["sigma_px"] + offset)) + 4


SE._shadow_layer_margin = _preview_shadow_margin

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
        self._renders: OrderedDict = OrderedDict()
        self._canvases: OrderedDict = OrderedDict()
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

    def _read_disk_background(self, png_path: str, raw_path: str,
                              size: tuple[int, int]):
        try:
            arr = np.load(raw_path, allow_pickle=False)
            with Image.open(png_path) as im:
                if im.size != size or im.mode != "RGB":
                    return None
                srgb_arr = np.asarray(im, dtype=np.uint8).copy()
            if (arr.dtype != np.uint8 or arr.ndim != 3
                    or arr.shape[2] not in (3, 4)
                    or arr.shape[:2] != srgb_arr.shape[:2]):
                return None
            return arr, srgb_arr
        except (OSError, ValueError, EOFError):
            return None

    def _write_disk_background(self, png_path: str, raw_path: str,
                               arr: np.ndarray, srgb_arr: np.ndarray) -> None:
        cache_dir = os.path.dirname(png_path)
        tmp_png = tmp_raw = None
        try:
            os.makedirs(cache_dir, exist_ok=True)
            fd, tmp_png = tempfile.mkstemp(prefix="preview_", suffix=".tmp", dir=cache_dir)
            os.close(fd)
            fd, tmp_raw = tempfile.mkstemp(prefix="preview_", suffix=".tmp", dir=cache_dir)
            os.close(fd)
            Image.fromarray(srgb_arr, mode="RGB").save(
                tmp_png, format="PNG", compress_level=1)
            with open(tmp_raw, "wb") as fh:
                np.save(fh, arr, allow_pickle=False)
            os.replace(tmp_png, png_path)
            os.replace(tmp_raw, raw_path)
        except Exception:
            pass
        finally:
            for tmp in (tmp_png, tmp_raw):
                if tmp:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass

    def background(self, bg_path: str, max_height: int = DEFAULT_MAX_HEIGHT) -> dict:
        path = os.path.realpath(os.path.abspath(str(bg_path)))
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size, int(max_height))
        with self._lock:
            cached = self._backgrounds.get(key)
        if cached is not None:
            return cached

        cached_arrays = None
        with Image.open(path) as im:
            orig_w, orig_h = im.size
            orig_mode = im.mode
            raw_icc = im.info.get("icc_profile")
            icc_assumed = False
            if orig_mode == "CMYK" and not raw_icc:
                # compiled/ viejo sin perfil: FOGRA39 permite ver/exportar sin reimportar.
                raw_icc, _icc_name, icc_assumed = SE._ensure_cmyk_icc(None)
            if max_height and orig_h > max_height:
                scale = max_height / float(orig_h)
                size = (max(1, int(round(orig_w * scale))), int(max_height))
            else:
                scale = 1.0
                size = (orig_w, orig_h)

            if orig_mode == "CMYK":
                color_mode = "CMYK"
                icc = (bytes(raw_icc) if raw_icc and IP.icc_color_space(raw_icc) == "CMYK"
                       else IP.load_icc_bytes("Coated FOGRA39")[0])
            else:
                color_mode = "RGB"
                icc = (bytes(raw_icc) if raw_icc and IP.icc_color_space(raw_icc) == "RGB"
                       else IP.get_srgb_icc_bytes())

            cache_hash = hashlib.sha256()
            cache_hash.update(os.path.normcase(path).encode("utf-8"))
            cache_hash.update(repr((st.st_mtime_ns, st.st_size, size,
                                    _PREVIEW_CACHE_VERSION)).encode("ascii"))
            cache_hash.update(icc)
            stem = "bg_%dx%d_%s_v%d" % (
                size[0], size[1], cache_hash.hexdigest()[:32], _PREVIEW_CACHE_VERSION)
            cache_dir = os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(),
                                     "AutoCarta", "cache", "preview_bg_v%d" % _PREVIEW_CACHE_VERSION)
            png_path = os.path.join(cache_dir, stem + ".png")
            raw_path = os.path.join(cache_dir, stem + ".npy")
            _tmp_norm = os.path.normcase(os.path.realpath(tempfile.gettempdir()))
            _use_disk_cache = (
                "pytest-of-" not in os.path.normcase(path)
                and not os.path.normcase(path).startswith(_tmp_norm + os.sep)
            )
            cached_arrays = (
                self._read_disk_background(png_path, raw_path, size)
                if _use_disk_cache else None
            )
            if cached_arrays is None:
                resized = im.resize(size, Image.LANCZOS) if size != (orig_w, orig_h) else im.copy()

        if cached_arrays is None:
            if orig_mode == "CMYK":
                arr = np.asarray(resized).copy()
                srgb_im = IP.cmyk_to_srgb(Image.fromarray(arr, mode="CMYK"), icc)
                srgb_arr = np.asarray(srgb_im).copy()
            else:
                # Maestro RGB: conservar los pixeles RGB y convertir a sRGB DIRECTAMENTE
                # (sin round-trip RGB->CMYK->sRGB, que deslavaba la saturacion).
                arr = np.asarray(resized.convert("RGB"), dtype=np.uint8).copy()
                srgb_arr = IP.rgb_patch_to_srgb_array(arr, icc, None)
                srgb_im = Image.fromarray(srgb_arr, mode="RGB")
            if _use_disk_cache:
                self._write_disk_background(png_path, raw_path, arr, srgb_arr)
        else:
            arr, srgb_arr = cached_arrays
            srgb_im = Image.fromarray(srgb_arr, mode="RGB")
        src_digest = IP._profile_digest(icc)
        entry = {
            "key": key,
            "cmyk": arr,
            "icc": icc,
            "icc_digest": src_digest,
            "icc_assumed": bool(icc_assumed),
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

    def get_render(self, key: tuple) -> dict | None:
        with self._lock:
            cached = self._renders.get(key)
            if cached is not None:
                self._renders.move_to_end(key)
        return cached

    def put_render(self, key: tuple, result: dict) -> None:
        with self._lock:
            self._renders[key] = result
            self._renders.move_to_end(key)
            self._evict(self._renders)

    def get_canvas(self, key: tuple) -> dict | None:
        with self._lock:
            cached = self._canvases.get(key)
            if cached is not None:
                self._canvases.move_to_end(key)
        return cached

    def put_canvas(self, key: tuple, canvas: dict) -> None:
        with self._lock:
            self._canvases[key] = canvas
            self._canvases.move_to_end(key)
            self._evict(self._canvases)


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
            for k in ("spread_px", "sigma_px", "dx", "dy"):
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


def _state_digest(value) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.blake2b(raw, digest_size=16).hexdigest()


def _file_key(path: str) -> tuple:
    st = os.stat(path)
    return (os.path.realpath(os.path.abspath(path)), st.st_mtime_ns, st.st_size)


def _preview_connection(db_path: str) -> sqlite3.Connection:
    if str(db_path) == ":memory:":
        conn = sqlite3.connect(":memory:")
    else:
        uri = "file:%s?mode=ro" % quote(os.path.abspath(str(db_path)).replace("\\", "/"), safe="/:")
        conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _page_snapshot(db_path: str, manifest_key: tuple, manifest: dict, page: dict,
                   variant_id: int, price_overrides: dict | None,
                   bg_key: tuple, db_conn: sqlite3.Connection | None = None) -> dict:
    """Lee solo slots, precios, textos y ligas de esta página/variante."""
    template_id = (manifest.get("template") or {}).get("id")
    layer_indices = sorted({int(pl["layer_index"]) for pl in page.get("price_layers") or []
                            if pl.get("layer_index") is not None})
    marks = ",".join("?" for _ in layer_indices)
    conn = db_conn if db_conn is not None else _preview_connection(db_path)
    # Foto única y consistente: si la conexión está en autocommit, todos los
    # SELECT de esta página van en una misma transacción de lectura. Si el
    # llamador ya trae una transacción abierta, se respeta tal cual.
    _started_read_tx = False
    if not getattr(conn, "in_transaction", False):
        try:
            conn.execute("BEGIN")
            _started_read_tx = True
        except Exception:
            _started_read_tx = False
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN"
            " ('blueprint_slots','price_link_groups','portion_edits','font_overrides')")}
        slots = None
        if template_id is not None and "blueprint_slots" in tables and layer_indices:
            template_exists = conn.execute(
                "SELECT 1 FROM templates WHERE id=?", (int(template_id),)).fetchone()
            if template_exists is not None:
                slots = []
                for row in conn.execute(
                        "SELECT * FROM blueprint_slots WHERE template_id=? AND layer_index IN (%s)"
                        " ORDER BY id" % marks, [int(template_id), *layer_indices]):
                    slot = dict(row)
                    for field in ("candidates_json", "bbox_json"):
                        slot[field] = json.loads(slot[field]) if slot[field] else {}
                    for field in ("layer_visible", "is_inline"):
                        slot[field] = bool(slot[field])
                    slots.append(slot)
        if slots is None:
            slots = [copy.deepcopy(slot) for pl in page.get("price_layers") or []
                     for slot in (pl.get("slots") or [])]

        product_ids = sorted({int(slot["product_id"]) for slot in slots
                              if slot.get("product_id") is not None})
        price_rows = []
        for start in range(0, len(product_ids), 800):
            chunk = product_ids[start:start + 800]
            price_marks = ",".join("?" for _ in chunk)
            price_rows.extend(dict(row) for row in conn.execute(
                "SELECT id,product_id,variant_id,price_label,final_price,current_price,"
                "active_in_variant FROM product_prices WHERE variant_id=? AND product_id IN (%s)"
                % price_marks, [int(variant_id), *chunk]))
        prices = {}
        price_map = {}
        for row in price_rows:
            key = (int(row["product_id"]), str(row["price_label"] or "default"))
            price_map[int(row["id"])] = key
            value = row["final_price"] or row["current_price"]
            if row["active_in_variant"] and value is not None:
                prices[key] = Decimal(str(value))
        slot_map = {str(slot["slot_key"]): (int(slot["product_id"]),
                                           str(slot.get("price_label") or "default"))
                    for slot in slots if slot.get("product_id") is not None}
        snap = {"prices": prices, "slots": slots, "product_ids": set(product_ids),
                "price_map": price_map, "slot_map": slot_map}
        effective_prices = _apply_overrides_from_snap(prices, price_overrides, snap)

        slug = str(page.get("slug") or page.get("name") or "")
        link_payloads = []
        groups = []
        if template_id is not None and "price_link_groups" in tables:
            for row in conn.execute(
                    "SELECT payload_json FROM price_link_groups WHERE template_id=? AND page_slug=?"
                    " ORDER BY group_id", (int(template_id), slug)):
                payload = json.loads(row[0])
                link_payloads.append(payload)
                try:
                    groups.append(links_model._group_from_dict(payload))
                except Exception:
                    pass

        portion_fixes = []
        if template_id is not None and "portion_edits" in tables and layer_indices:
            for row in conn.execute(
                    "SELECT id,page_name,layer_index,layer_path,token_start,token_end,"
                    "original_text,new_text FROM portion_edits WHERE template_id=? AND layer_index IN (%s)"
                    " ORDER BY layer_index,token_start,id" % marks,
                    [int(template_id), *layer_indices]):
                portion_fixes.append({
                    "id": "portion:%d" % int(row["id"]), "kind": "portion_edit",
                    "template_id": int(template_id), "page_name": row["page_name"] or "",
                    "layer_index": int(row["layer_index"]),
                    "layer_path": row["layer_path"] or "", "start": int(row["token_start"]),
                    "end": int(row["token_end"]), "old": row["original_text"],
                    "new": row["new_text"],
                })

        used_fonts = sorted({str(run.get("font_name") or run.get("font"))
                             for pl in page.get("price_layers") or []
                             for run in (pl.get("style_runs") or [])
                             if run.get("font_name") or run.get("font")})
        font_overrides = {}
        font_resolution = []
        if used_fonts and "font_overrides" in tables:
            # Tabla completa (pocas filas): el override pudo guardarse con o sin
            # prefijo subset ("ABCDEF+") y no casaría por igualdad exacta en SQL.
            all_overrides = {}
            for row in conn.execute(
                    "SELECT source_font,target_postscript,target_family,target_style,"
                    "rule_broken,updated_at FROM font_overrides ORDER BY source_font"):
                all_overrides[str(row["source_font"])] = {
                    "source_font": str(row["source_font"]),
                    "target_postscript": str(row["target_postscript"]),
                    "target_family": row["target_family"], "target_style": row["target_style"],
                    "rule_broken": bool(row["rule_broken"]), "updated_at": row["updated_at"],
                }
            for font in used_fonts:
                target = fonts_check.resolve_font_override(font, all_overrides)
                if target:
                    font_resolution.append(
                        [fonts_check._strip_subset(str(font)), target])
            if font_resolution:
                font_overrides = all_overrides
        font_resolution.sort()
    finally:
        if _started_read_tx:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        if db_conn is None:
            conn.close()

    static_state = {"manifest": manifest_key, "background": bg_key, "slots": slots,
                    "layout_moves": link_payloads, "text_fixes": portion_fixes,
                    "font_overrides": font_resolution}
    static_hash = _state_digest(static_state)
    price_state = sorted((product, label, str(value))
                         for (product, label), value in effective_prices.items())
    page_hash = _state_digest({"static": static_hash, "prices": price_state})
    return {"snapshot": snap, "prices": effective_prices, "static_hash": static_hash,
            "page_hash": page_hash, "link_overrides": _link_overrides_from_groups(groups),
            "portion_fixes": portion_fixes, "font_overrides": font_overrides}


def _plan(manifest_path: str, manifest: dict, page: dict, db_path: str,
          variant_id: int, overrides: dict | None,
          db_sig: tuple | None = None, page_only: bool = False,
          template_id_override: int | None = None, snap: dict | None = None,
          prices: dict | None = None) -> dict:
    tpl = dict(manifest.get("template") or {})
    if template_id_override is not None:
        tpl["id"] = int(template_id_override)
    tpl_id = int(tpl["id"]) if tpl.get("id") is not None else None
    if snap is None:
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
    if prices is None:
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


def _link_overrides_from_groups(groups) -> dict:
    out = {}
    for group in groups:
        if not group.pairs:
            continue
        pair = min(group.pairs, key=lambda p: (p.line_index, p.slot_id))
        out[int(pair.price_layer_index)] = {
            "dx": float(pair.dx_offset or 0.0),
            "dy": links_model.compute_group_dy_base(group),
            # La columna de precios puede subir/bajar sola (platillos quietos).
            "price_dy": float(getattr(pair, "price_dy_offset", 0.0) or 0.0),
            "spacing": float(group.spacing_delta_px or 0.0),
            "baseline_deltas": [float(d) for d in (group.price_baseline_deltas or [])],
            "pair_offsets": {
                int(p.line_index): {
                    "dx_dish": float(p.dx_offset),
                    "dy": float(p.dy_offset),
                    "dy_price": float(p.dy_offset)
                    + float(getattr(p, "price_dy_offset", 0.0) or 0.0),
                    "dx_price": float(p.dx_offset) + float(p.price_dx_offset),
                }
                for p in group.pairs
            },
        }
    return out


def _saved_link_calibration(manifest: dict, page: dict, db_path: str,
                            db_sig: tuple | None = None, groups=None) -> dict:
    """Overrides de ligas guardados, indexados por layer_index de precio."""
    template_id = (manifest.get("template") or {}).get("id")
    slug = page.get("slug") or page.get("name")
    if template_id is None or not slug:
        return {}
    if groups is not None:
        return _link_overrides_from_groups(groups)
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
    out = _link_overrides_from_groups(groups)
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
                # ``dy`` mueve platillo y precio; ``dy_price`` solo el precio.
                line_dy[k] = (float(off.get("dy_price", off.get("dy", dy)))
                              - (dy + k * spacing))
            if any(line_dx.values()):
                cal["line_dx_offsets"] = line_dx
            if any(line_dy.values()):
                cal["line_dy_offsets"] = line_dy
        layer["calibration"] = cal
    return manifest, page


def _geom_cache_key(pl: dict, base_ratio: float,
                    shrink_to_fit: bool = False) -> tuple:
    cal = pl.get("calibration") or {}
    bbox = pl.get("bbox") or {}
    box_bounds = pl.get("box_bounds")
    reps = pl.get("replacements") or ()
    return (
        pl.get("layer_index"),
        pl.get("layer_path"),
        pl.get("text") or "",
        pl.get("new_text"),
        pl.get("shape_type"),
        tuple(float(v) for v in box_bounds) if isinstance(box_bounds, (list, tuple)) else None,
        pl.get("size_ratio"),
        tuple((r.get("start"), r.get("end"), r.get("new")) for r in reps if isinstance(r, dict)),
        bool(shrink_to_fit),
        round(float(base_ratio), 6),
        tuple(float(v) for v in (pl.get("transform") or ())),
        (bbox.get("top"), bbox.get("bottom"), bbox.get("left"), bbox.get("right")),
        cal.get("size_ratio"),
        cal.get("first_baseline_dy"),
        cal.get("anchor"),
        cal.get("left_dx"),
        cal.get("center_dx"),
        cal.get("right_dx"),
        tuple(float(v) for v in (cal.get("baseline_deltas") or ())),
        tuple(sorted((int(k), float(v)) for k, v in
                     (cal.get("line_dx_offsets") or {}).items())),
        tuple(sorted((int(k), float(v)) for k, v in
                     (cal.get("line_dy_offsets") or {}).items())),
        cal.get("rendered_lines"),
        json.dumps(pl.get("style_runs") or [], sort_keys=True, ensure_ascii=False),
        json.dumps(pl.get("paragraph_runs") or [], sort_keys=True, ensure_ascii=False),
    )


def price_layer_geometry(pl: dict, base_ratio: float = 1.0,
                         shrink_to_fit: bool = False) -> dict | None:
    """Geometria compartida con el exportador para que Ligas y preview no diverjan."""
    try:
        gkey = _geom_cache_key(pl, base_ratio, shrink_to_fit)
        with _CACHE._lock:
            cached = _CACHE._geometries.get(gkey)
        if cached is not None:
            return cached
        res = SE._price_layer_geometry(
            pl, base_ratio, shrink_to_fit=shrink_to_fit)
        if res is None:
            # Fuente no instalada en Windows: la geometria de overlays NO puede
            # vaciarse (selection rects desfasados). El respaldo se limita a esta
            # llamada; el export estricto de imprenta sigue intacto.
            res = SE._price_layer_geometry(
                pl, base_ratio, allow_font_fallback=True,
                shrink_to_fit=shrink_to_fit)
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
                     bg_entry: dict | None = None,
                     x_left_px: float = 0.0,
                     x_right_px: float | None = None) -> dict | None:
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
            round(float(x_left_px), 2),
            round(float(x_right_px), 2) if x_right_px is not None else 0.0,
        )
        with _CACHE._lock:
            cached = bg_entry.get("dish_layouts", {}).get(cache_key)
        if cached is not None:
            return cached

    h, w = arr.shape[:2]
    ink = bg_entry.get("_ink_mean") if bg_entry is not None else None
    if ink is None:
        ink = arr.astype(np.float32).mean(axis=2)
        if bg_entry is not None:
            with _CACHE._lock:
                bg_entry["_ink_mean"] = ink

    price_left_view = float(price_left_px) * float(f)
    if (x_right_px is not None
            and float(x_right_px) > float(price_left_px)):
        x_limit_view = float(x_right_px) * float(f)
    else:
        x_limit_view = price_left_view - max(3.0, 10.0 * f)
    x_right = int(min(w - 1, max(1, x_limit_view)))
    if x_right < 2:
        return None
    x_left_min = int(max(0, round(float(x_left_px) * float(f)))) if x_left_px > 0 else 0
    if x_right <= x_left_min + 2:
        x_left_min = 0
    font_view = font_px * f
    # Mediana local de la banda donde viven estos platillos: una página con mitad
    # superior oscura (texto claro) y mitad inferior clara (foto) engañaba a la
    # mediana global y marcaba todo el fondo oscuro como tinta hasta x=0.
    band_y0 = int(max(0, round(min(baselines) * f - 1.5 * font_view)))
    band_y1 = int(min(h, round(max(baselines) * f + 2.5 * font_view)))
    band_slice = ink[band_y0:max(band_y0 + 1, band_y1), x_left_min:x_right]
    paper = float(np.median(band_slice)) if band_slice.size else float(np.median(ink))
    # Tinta = pixel LEJOS del papel en cualquier direccion: texto oscuro sobre
    # papel crema o texto blanco sobre pagina negra. El umbral direccional
    # (`ink < paper - 45` / `ink > paper + 55`) dejaba quietos los platillos
    # blancos de las paginas oscuras.
    ink_mask = np.abs(ink - paper) > 45.0
    margin_y = max(2, int(round(0.05 * font_view)))
    gap_limit = max(8, int(round(0.85 * font_view)))
    lead_limit = 0.95 * font_view
    rows = []
    for idx, y_full in enumerate(baselines):
        yc = float(y_full) * f
        wy0 = int(max(0, round(yc - 1.25 * font_view)))
        if rows:
            wy0 = max(wy0, rows[-1][1])  # nunca encima del fondo de la fila anterior
        if idx + 1 < len(baselines):
            max_y = int(min(h, round(float(baselines[idx + 1]) * f - 1.15 * font_view)))
        else:
            max_y = int(min(h, round(yc + 3.2 * font_view)))
        if max_y <= wy0:
            max_y = int(min(h, round(yc + 0.9 * font_view)))
        if max_y <= wy0:
            continue
        # Zona X del texto: bloque de columnas con tinta a la izquierda del
        # precio dentro de su columna, para no mezclar columnas ni fotos.
        col_ink = ink_mask[wy0:max_y, x_left_min:x_right].sum(axis=0)
        ink_cols = np.nonzero(col_ink > 1)[0] + x_left_min
        if ink_cols.size == 0:
            # Fila sin tinta en la ventana (el precio puede ir desfasado de la
            # línea del platillo): se salta, nunca anula toda la columna.
            continue
        xa, xb = int(ink_cols[0]), int(ink_cols[0])
        for c in ink_cols[1:]:
            if int(c) - xb > gap_limit:
                break
            xb = int(c)
        counts = ink_mask[wy0:max_y, xa:xb + 1].sum(axis=1)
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
            continue
        target = yc - 0.15 * font_view
        k0 = min(range(len(bands)),
                 key=lambda i: min(abs(wy0 + bands[i][0] - target),
                                   abs(wy0 + bands[i][1] - target),
                                   0 if bands[i][0] <= target - wy0 <= bands[i][1] else 1e9))
        last = bands[k0]
        # Baja por las líneas de descripción del plato mientras el interlineado sea
        # normal; el primer hueco grande corta (ni fotos ni la fila siguiente).
        for nxt in bands[k0 + 1:]:
            if nxt[0] - last[1] - 1 > lead_limit:
                break
            last = nxt
        rows.append((max(0, wy0 + bands[k0][0] - margin_y),
                     min(h, wy0 + last[1] + margin_y + 1)))
    if not rows:
        return None
    block0 = min(r[0] for r in rows)
    block1 = max(r[1] for r in rows)
    col_counts = ink_mask[block0:block1, x_left_min:x_right].sum(axis=0)
    ink_cols = np.nonzero(col_counts > 0)[0] + x_left_min
    if ink_cols.size == 0:
        return None
    x1 = int(ink_cols[-1])
    x0 = int(ink_cols[0])
    for i in range(len(ink_cols) - 1, 0, -1):
        if ink_cols[i] - ink_cols[i - 1] > gap_limit:
            x0 = int(ink_cols[i])
            break
    # Marco/foto/regla pegada a x=0: cruza la banda del renglón y no deja hueco,
    # así que x0 quedaba en 0 aunque el texto empiece dentro del margen. Un
    # borde es una astilla (pocos px de ancho o de alto); el texto tiene columnas
    # altas y un bloque ancho. Se recorta solo cuando el borde es la astilla.
    edge_limit = max(2, int(0.015 * w))
    if x_left_min == 0 and x0 <= edge_limit:
        strong = col_counts >= max(2, int(round(0.30 * font_view)))
        min_run = max(4, int(round(0.55 * font_view)))
        i = 0
        while i < strong.size:
            if not strong[i]:
                i += 1
                continue
            j = i
            while j + 1 < strong.size and strong[j + 1]:
                j += 1
            if j - i + 1 >= min_run:
                if i > x0:
                    x0 = i
                break
            i = j + 1
    margin_x = max(3, int(round(0.08 * font_view)))
    res = {"rows": rows, "block": (block0, block1), "gap": gap_limit,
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
            all_pls = list(page.get("price_layers") or [])
            for pl in all_pls:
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
                # Solo las líneas de los slots activos: las líneas de texto
                # desbordado (ocultas o tapadas por el arte) no son platillos.
                slot_lines = {
                    int(slot.get("line_index")) for slot in (pl.get("slots") or [])
                    if slot.get("line_index") is not None
                }
                if slot_lines:
                    active = [float(v) for k, v in sorted(geom["baselines"].items())
                              if int(k) in slot_lines]
                    if active:
                        baselines = active
                # Si existe otra columna de precios estrictamente a la izquierda,
                # acotar el escaneo del plato desde el borde derecho de esa columna.
                x_left_px = 0.0
                for other in all_pls:
                    if other is pl:
                        continue
                    ob = other.get("bbox") or {}
                    o_right = float(ob.get("right") or 0.0)
                    if 0.0 < o_right < left - 40.0:
                        x_left_px = max(x_left_px, o_right + 8.0)
                layout = _dish_ink_layout(bg["cmyk"], baselines, geom["font_px"], f,
                                          left, bg_entry=bg, x_left_px=x_left_px)
                # Una franja de pocos px es una astilla del arte, no el nombre:
                # se descarta para no encoger la caja del platillo.
                min_width = 0.9 * float(geom["font_px"]) * f
                if layout and layout["x1"] - layout["x0"] >= min_width:
                    out[int(pl.get("layer_index"))] = (layout["x0"] / f, layout["x1"] / f)
                else:
                    # Sin texto medible (arte tapado/desbordado): banda de su
                    # columna, nunca la del precio ni la de la columna vecina.
                    right_edge = left - max(3.0, 10.0 * f)
                    if right_edge - x_left_px >= min_width:
                        out[int(pl.get("layer_index"))] = (x_left_px, right_edge)
            return out
        except Exception:
            return {}

    return _CACHE.dish_columns(cache_key, compute)



def _dish_shift_limit(font_px: float) -> float:
    """Tope de desfase creíble al ras: media línea, nunca un renglón entero."""
    return min(12.0, 0.45 * float(font_px))


def _dish_baseline_delta_at(ink: np.ndarray, x0: int, x1: int, y_price: float,
                            font_px: float, f: float) -> float | None:
    """Desfase (px pagina) de la base de las letras del platillo vs el precio.

    ``y_price`` es la baseline del precio en px de pagina; se mide en la banda
    del renglon principal y se ignora la patita de ``p``/``g`` porque la fila
    de la cola tiene mucha menos tinta que el cuerpo de las letras.
    """
    height = ink.shape[0]
    if font_px <= 0 or f <= 0 or x1 - x0 < 3:
        return None
    font_view = font_px * f
    y0 = int(max(0, round((y_price - 1.5 * font_px) * f)))
    y1 = int(min(height, round((y_price + 0.55 * font_px) * f)))
    if y1 - y0 < 3:
        return None
    band = ink[y0:y1, x0:x1]
    paper = float(np.median(band))
    if paper > 90.0:
        mask = band < max(60.0, paper - 45.0)
    else:
        mask = band > max(70.0, paper + 55.0)
    row_ink = mask.sum(axis=1).astype(np.float32)
    peak = float(row_ink.max()) if row_ink.size else 0.0
    if peak < 3:
        return None
    bands = []
    start = None
    for i, value in enumerate(row_ink):
        if value > 1:
            if start is None:
                start = i
        elif start is not None:
            bands.append((start, i - 1))
            start = None
    if start is not None:
        bands.append((start, len(row_ink) - 1))
    # Renglon principal = la banda mas cercana a la linea del precio; una fila
    # vecina (descripcion o renglon siguiente) no debe dictar la base.
    tall = [b for b in bands if b[1] - b[0] + 1 >= 0.30 * font_view]
    if tall:
        bands = tall
    if not bands:
        return None
    target = float(y_price) * f - 0.15 * font_view
    a, b = min(bands, key=lambda ab: min(
        abs(y0 + ab[0] - target), abs(y0 + ab[1] - target),
        0.0 if y0 + ab[0] <= target <= y0 + ab[1] else 1e9))
    threshold = 0.35 * float(row_ink[a:b + 1].max())
    bottom = a
    for i in range(a, b + 1):
        if row_ink[i] >= threshold:
            bottom = i
    # +0.5: centro del pixel de la ultima fila de letras (no su borde).
    return (y0 + bottom + 0.5) / f - float(y_price)


def measure_dish_price_baseline_deltas(manifest_path: str, manifest: dict, page: dict,
                                       db_path: str) -> dict[int, float]:
    """Desfase vertical constante platillo -> precio por capa de precio.

    Mide sobre el fondo compilado SIN el ``price_dy_offset`` guardado. El valor
    devuelto es lo que hay que sumar a la Y del precio para dejarlo al ras de la
    base de las letras (negativo = subir el precio).
    """
    out: dict[int, float] = {}
    try:
        bg_path = _bg_path(manifest_path, manifest, page)
        if not os.path.isfile(bg_path):
            return out
        bg = _CACHE.background(bg_path)
        f = float(bg["scale"])
        if f <= 0:
            return out
        ink = bg.get("_ink_mean")
        if ink is None:
            ink = bg["cmyk"].astype(np.float32).mean(axis=2)
            with _CACHE._lock:
                bg["_ink_mean"] = ink
        height, width = ink.shape[:2]
        columns = page_dish_columns(manifest_path, manifest, page, db_path)
        base_ratio = _page_base_ratio(manifest, page)
        for pl in page.get("price_layers") or []:
            layer_index = pl.get("layer_index")
            if layer_index is None or pl.get("visible") is False:
                continue
            if links_model.is_integrated_price_layer(pl):
                continue
            column = columns.get(int(layer_index))
            if not column:
                continue
            geom = price_layer_geometry(pl, base_ratio)
            if not geom:
                continue
            font_px = float(geom.get("font_px") or 0.0)
            if font_px <= 0:
                continue
            x0 = int(max(0, round(float(column[0]) * f)))
            x1 = int(min(width, round(float(column[1]) * f)))
            deltas = []
            for slot in pl.get("slots") or []:
                try:
                    line_index = int(slot.get("line_index"))
                except (TypeError, ValueError):
                    continue
                y_price = (geom.get("baselines") or {}).get(line_index)
                if y_price is None:
                    continue
                delta = _dish_baseline_delta_at(ink, x0, x1, float(y_price),
                                                font_px, f)
                if delta is None or abs(delta) < 0.8 or abs(delta) > _dish_shift_limit(font_px):
                    continue
                deltas.append(delta)
            if deltas:
                out[int(layer_index)] = round(_median(deltas), 3)
    except Exception:
        return out
    return out


def _row_text_end(mask: np.ndarray, gap: float) -> int:
    """Ancho del bloque de texto de UNA fila: primer hueco mayor que ``gap``."""
    if mask.size == 0:
        return 0
    cols = np.nonzero(mask.sum(axis=0) > 0)[0]
    if cols.size == 0:
        return 0
    for i in range(len(cols) - 1):
        if cols[i + 1] - cols[i] > gap:
            return int(cols[i]) + 1
    return int(cols[-1]) + 4


def _strip_looks_photo(lum: np.ndarray, mid_min: float = 0.15) -> bool:
    """True si la banda es foto/arte y no papel plano con texto.

    En papel plano cada pixel es papel o tinta; una foto aporta muchos medios
    tonos (bordes suaves). Barrer esas filas deja franjas marrones encima de la
    foto, así que ahí solo se mueve el precio.
    """
    if lum.size == 0:
        return False
    delta = np.abs(lum - float(np.median(lum)))
    return float(((delta > 18.0) & (delta < 70.0)).mean()) >= mid_min


def _move_dish_with_price(arr: np.ndarray, bg_cmyk: np.ndarray, layout: dict,
                          shifts: list[float], dx_view,
                          bg_entry: dict | None = None,
                          safe_mode: bool = False) -> tuple[int, int, int, int] | None:
    """Borra el bloque de plato y reestampa cada fila con el desplazamiento del precio.

    ``safe_mode`` (producción): no toca filas con foto/textura y pega únicamente
    tinta, nunca cajas opacas. Devuelve el dirty-rect (y0, y1, x0, x1) tocado.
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
    rows = layout["rows"]
    row_ends = [x1] * len(rows)
    rows_key = tuple(layout["rows"])
    move_key = (block0, block1, x0, x1, rows_key, int_shifts, int_dxs, safe_mode)
    if bg_entry is not None:
        with _CACHE._lock:
            cached_move = bg_entry.get("_dish_moves", {}).get(move_key)
        if cached_move is not None:
            r_y0, r_y1, r_x0, r_x1, patch = cached_move
            arr[r_y0:r_y1, r_x0:r_x1] = patch
            return (r_y0, r_y1, r_x0, r_x1)
    if safe_mode:
        # La banda X global puede llegar hasta una foto (el hueco entre el texto
        # y la jarra es menor al límite de gap). Se recorta fila por fila y se
        # salta cualquier fila que siga siendo foto. Va después del cache: es
        # el paso caro y solo depende del fondo.
        y_top = max(0, min(int(r[0]) for r in rows))
        y_bot = min(h, max(int(r[1]) for r in rows))
        lum = arr[y_top:y_bot, x0:x1].astype(np.float32).mean(axis=2)
        # Contraste en AMBOS sentidos: texto oscuro sobre papel claro o texto
        # claro sobre pagina oscura.
        ink = np.abs(lum - float(np.median(lum))) > 55.0
        gap = max(8.0, 2.0 * float(layout.get("gap") or 0))
        keep = []
        for k in moved_indices:
            a = max(0, int(rows[k][0]) - y_top)
            b = min(y_bot - y_top, int(rows[k][1]) - y_top)
            row_ends[k] = min(x1, x0 + _row_text_end(ink[a:b], gap))
            if row_ends[k] <= x0 or _strip_looks_photo(lum[a:b, :row_ends[k] - x0]):
                continue
            keep.append(k)
        moved_indices = keep
        if not moved_indices:
            return None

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

    # Borrar SOLO las bandas de filas que realmente se movieron, conservando
    # intactos los platillos quietos y las descripciones intermedias.
    paper_lum = float(paper_color.astype(np.float64).mean())
    edge = 8

    def _paper_row(y: int, width: int):
        """Papel real de la misma fila, tomado del margen limpio a la izquierda."""
        strip = bg_cmyk[y, max(0, x0 - edge):x0]
        if strip.size:
            lum = strip.astype(np.float64).mean(axis=1)
            clean = strip[np.abs(lum - paper_lum) <= 15.0]
            if clean.size:
                strip = clean
        if not strip.size:
            return np.repeat(paper_color[None, :], width, axis=0)
        return strip[np.arange(width) % len(strip)]

    dy0, dy1, dx0, dx1 = h, 0, x0, x1
    for k in moved_indices:
        ry0, ry1 = rows[k]
        ry0_c, ry1_c = max(0, ry0), min(h, ry1)
        rx1 = row_ends[k]
        if safe_mode:
            ink_ref = bg_cmyk[ry0_c:ry1_c, x0:rx1].astype(np.float64).mean(axis=2)
            ink_mask = np.abs(ink_ref - paper_lum) > 20.0
            for yy, y in enumerate(range(ry0_c, ry1_c)):
                mask = ink_mask[yy]
                if mask.any():
                    arr[y, x0:rx1][mask] = _paper_row(y, rx1 - x0)[mask]
        else:
            # Modo heredado: solo pruebas exactas; conserva el gradiente original.
            ramp = (np.arange(rx1 - x0)[:, None] / max(1, rx1 - x0 - 1))
            for y in range(ry0_c, ry1_c):
                left = bg_cmyk[y, max(0, x0 - sample):x0]
                right = bg_cmyk[y, rx1:min(w, rx1 + sample)]
                lcolor = np.median(left, axis=0) if left.size else paper_color
                rcolor = np.median(right, axis=0) if right.size else paper_color
                arr[y, x0:rx1] = np.clip(
                    lcolor[None, :] + (rcolor - lcolor)[None, :] * ramp,
                    0, 255).astype(np.uint8)
        dy0 = min(dy0, ry0_c)
        dy1 = max(dy1, ry1_c)

    for k in moved_indices:
        strip = strips[k][:, :row_ends[k] - x0]
        y0, _y1 = rows[k]
        sh = int_shifts[k] if k < len(int_shifts) else 0
        idx_dx = int_dxs[k]
        ty0 = y0 + sh
        tx0 = x0 + idx_dx
        ty0 = max(0, min(h - strip.shape[0], ty0))
        tx0 = max(0, min(w - strip.shape[1], tx0))
        ty1 = ty0 + strip.shape[0]
        tx1 = tx0 + strip.shape[1]
        if safe_mode:
            # Solo tinta: una caja opaca rebanaría renglones vecinos y fotos.
            sl = strip.astype(np.float64).mean(axis=2)
            ink = np.abs(sl - float(np.median(sl))) > 10.0
            if ink.any():
                arr[ty0:ty1, tx0:tx1][ink] = strip[ink]
        else:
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


def _rect_union(rects) -> tuple[int, int, int, int] | None:
    boxes = [rect for rect in rects if rect is not None]
    if not boxes:
        return None
    return (min(r[0] for r in boxes), max(r[1] for r in boxes),
            min(r[2] for r in boxes), max(r[3] for r in boxes))


def _layer_footprint(layer: dict, scale: float, pad: int = 24) -> tuple[int, int, int, int]:
    bbox = layer.get("bbox") or {}
    return (int(float(bbox.get("top") or 0) * scale) - pad,
            int(float(bbox.get("bottom") or 0) * scale) + pad,
            int(float(bbox.get("left") or 0) * scale) - pad,
            int(float(bbox.get("right") or 0) * scale) + pad)


def _rects_intersect(a, b) -> bool:
    return not (a[1] <= b[0] or b[1] <= a[0] or a[3] <= b[2] or b[3] <= a[2])


def _slice_runs(runs: list, start: int, end: int) -> list:
    out = []
    for run in runs:
        left, right = max(start, int(run["from"])), min(end, int(run["to"]))
        if right > left:
            item = dict(run)
            item["from"], item["to"] = left - start, right - start
            out.append(item)
    return out


def _line_window_layers(layer: dict, old_text: str, new_text: str,
                        source_layer: dict, base_ratio: float,
                        scale: float) -> list[dict] | None:
    """Mini-capas con solo el renglón editado y sus vecinos (sombra incluida)."""
    old_lines, new_lines = old_text.split("\r"), new_text.split("\r")
    if len(old_lines) != len(new_lines):
        return None
    changed = [i for i, (old, new) in enumerate(zip(old_lines, new_lines)) if old != new]
    if not changed or len(changed) > 3:
        return None
    geom = price_layer_geometry(source_layer, base_ratio)
    if geom is None or any(i not in geom["baselines"] for i in changed):
        return None
    font_view = float(geom["font_px"]) * scale
    shadow = SE._shadow_params(SE._norm_layer(layer), layer.get("calibration") or {})
    margin = (int(np.ceil(shadow["spread_px"] + 4.0 * shadow["sigma_px"])) + 4
              if shadow is not None else SR.layer_margin(layer))
    radius = margin * 1.5 + font_view * 2.0
    baselines = {i: float(value) * scale for i, value in geom["baselines"].items()}
    start, end = min(changed), max(changed) + 1
    while start > 0 and start - 1 in baselines \
            and abs(baselines[start - 1] - baselines[min(changed)]) <= radius:
        start -= 1
    while end < len(new_lines) and end in baselines \
            and abs(baselines[end] - baselines[max(changed)]) <= radius:
        end += 1
    if any(i not in baselines for i in range(start, end)) or end - start > 16:
        return None

    reps = layer.get("replacements") or []
    style = adjust_ranges([{"from": r["start"], "to": r["end"], **r}
                           for r in layer.get("style_runs") or []], reps, clamp_crossings=True)
    paragraphs = adjust_ranges([{"from": r["start"], "to": r["end"], **r}
                                for r in layer.get("paragraph_runs") or []], reps,
                               clamp_crossings=True)
    text_start = sum(len(line) + 1 for line in new_lines[:start])
    text_end = text_start + sum(len(line) + 1 for line in new_lines[start:end]) - 1
    local_style = _slice_runs(style, text_start, text_end)
    local_paragraphs = _slice_runs(paragraphs, text_start, text_end)
    if not local_style:
        return None
    window_text = "\r".join(new_lines[start:end])
    cal = dict(layer.get("calibration") or {})
    ty = float(layer["transform"][5])
    cal["first_baseline_dy"] = baselines[start] - ty
    cal["baseline_deltas"] = [baselines[i + 1] - baselines[i]
                              for i in range(start, end - 1)]
    cal.pop("rendered_lines", None)
    cal.pop("line_dy_offsets", None)
    original_dx = layer.get("calibration", {}).get("line_dx_offsets") or {}
    cal["line_dx_offsets"] = {
        i - start: float(original_dx.get(i, original_dx.get(str(i), 0.0)) or 0.0)
        for i in range(start, end)
    }
    bbox = dict(layer.get("bbox") or {})
    top_bound = int(np.floor(min(baselines[i] for i in range(start, end))
                             - font_view * 1.5 - 5))
    bot_bound = int(np.ceil(max(baselines[i] for i in range(start, end))
                            + font_view * 1.2 + 20))
    if start > 0 and (start - 1) in baselines:
        safe_top = int(np.ceil(baselines[start - 1] + font_view * 0.35))
        top_bound = max(top_bound, safe_top)
    if end < len(new_lines) and end in baselines:
        safe_bot = int(np.floor(baselines[end] - font_view * 1.15))
        if safe_bot > top_bound:
            bot_bound = min(bot_bound, safe_bot)
    bbox["top"] = top_bound
    bbox["bottom"] = bot_bound
    patch = dict(layer)
    patch.update({"bbox": bbox, "new_text": window_text, "original_text": window_text,
                  "match_text": window_text, "replacements": [], "style_runs": local_style,
                  "paragraph_runs": local_paragraphs, "calibration": cal,
                  "shape_type": 0, "box_bounds": None, "_preview_tight_shadow": True})
    return [patch]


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


def render_page_preview(*args, **kwargs) -> dict:
    # Una sola foto de la firma de fuentes por render (se consulta una vez
    # por fuente resuelta): entre renders se recalcula y detecta cambios.
    with fonts_check.frozen_fonts_signature():
        return _render_page_preview_impl(*args, **kwargs)


def _render_page_preview_impl(manifest_path: str, db_path: str, variant_id: int,
                        page_slug: str, price_overrides: dict | None = None,
                        highlight_changes: bool = False,
                        max_height: int = DEFAULT_MAX_HEIGHT,
                        icc_profile: str | None = None,
                         use_dirty_rects: bool = True,
                         prewarm: bool = True,
                         show_original: bool = False,
                         template_id_override: int | None = None,
                         db_conn: sqlite3.Connection | None = None,
                         shrink_to_fit: bool = False) -> dict:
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

        if show_original:
            highlight_changes = False
        page_key = str(page.get("slug") or page.get("name") or page_slug)
        template_id = ((int(template_id_override) if template_id_override is not None
                        else (manifest.get("template") or {}).get("id")))
        bg_path = _bg_path(manifest_path, manifest, page)
        if not os.path.isfile(bg_path):
            return {"ok": False, "error": "fondo compilado faltante: %s" % bg_path}
        bg_key = _file_key(bg_path)
        if show_original:
            static_hash = _state_digest({"manifest": manifest_key, "background": bg_key})
            page_hash = static_hash
            page_state = None
        else:
            page_state = _page_snapshot(db_path, manifest_key, manifest, page,
                                        int(variant_id), price_overrides, bg_key,
                                        db_conn=db_conn)
            static_hash = page_state["static_hash"]
            page_hash = page_state["page_hash"]
        icc_key = (icc_profile_applied,
                   IP._profile_digest(target_icc) if target_icc is not None else None)
        compiled_dir = os.path.realpath(os.path.dirname(os.path.abspath(manifest_path)))
        fonts_sig = fonts_check.fast_fonts_signature()
        render_key = (compiled_dir, template_id, page_key, int(variant_id), icc_key,
                      bool(show_original), bool(shrink_to_fit),
                      int(max_height), bool(highlight_changes), page_hash, fonts_sig)
        cached_render = _CACHE.get_render(render_key)
        if cached_render is not None:
            result = dict(cached_render)
            result["font_warnings"] = list(cached_render.get("font_warnings") or [])
            result["cache_hit"] = True
            result["render_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return result

        font_overrides = {} if show_original else page_state["font_overrides"]
        overrides = {} if show_original else page_state["link_overrides"]
        if overrides:
            applied_key = (manifest_key, static_hash, page_key)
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
                         price_overrides, page_only=True,
                         template_id_override=template_id_override,
                         snap=page_state["snapshot"], prices=page_state["prices"])
            ready = {u["layer_index"]: u for u in plan.get("ready_updates") or []}
            try:
                portion_fixes = page_state["portion_fixes"]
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
        f = float(bg["scale"])
        canvas_key = (compiled_dir, template_id, page_key, int(variant_id), icc_key,
                      int(max_height), static_hash, fonts_sig)
        cached_canvas = (_CACHE.get_canvas(canvas_key)
                         if not show_original and use_dirty_rects and not highlight_changes
                         else None)
        current_texts = {}
        for pl in page_layers:
            idx = int(pl["layer_index"])
            update = ready.get(idx) or {}
            current_texts[idx] = update.get("new_text") or pl.get("text") or ""
        changed_layers = [idx for idx, text in current_texts.items()
                          if cached_canvas is not None
                          and cached_canvas.get("texts", {}).get(idx) != text]
        fast_rects = []
        fast_layer_rect_map: dict[int, tuple[int, int, int, int]] = {}
        render_layers = page_layers
        rgb_arr = None
        fast_path = False
        if cached_canvas is not None and 1 <= len(changed_layers) <= 3:
            canvas = cached_canvas.get("rgb")
            if canvas is not None and canvas.shape == bg["srgb_arr"].shape:
                rects = []
                for idx in changed_layers:
                    layer = next(pl for pl in page_layers if int(pl["layer_index"]) == idx)
                    previous_rect = cached_canvas.get("rects", {}).get(idx)
                    is_composite = bool(
                        layer.get("composite_inpaint")
                        or (manifest.get("generated_by") == "autocarta.onboarding"
                            and not page_has_own_bg))
                    if previous_rect is None or is_composite:
                        frect = _layer_footprint(layer, f)
                    else:
                        bbox = layer.get("bbox") or {}
                        old_text = cached_canvas.get("texts", {}).get(idx) or ""
                        extra = abs(len(current_texts[idx]) - len(old_text)) * \
                            max(1.0, float(bbox.get("bottom") or 0) - float(bbox.get("top") or 0)) * f
                        # Sin encoger (regla del dueño) el texto crece fuera del
                        # bbox viejo: el rect rápido se expande a ambos lados.
                        frect = (previous_rect[0] - 24 - extra,
                                 previous_rect[1] + 24 + extra,
                                 int(float(bbox.get("left") or 0) * f) - 24 - extra,
                                 int(float(bbox.get("right") or 0) * f) + 24 + extra)
                    rects.append(frect)
                    fast_layer_rect_map[idx] = frect
                fast_rects = _merge_dirty_rects(rects, canvas.shape[0], canvas.shape[1], pad=0)
                if fast_rects:
                    render_layers = []
                    for pl in page_layers:
                        idx = int(pl["layer_index"])
                        if idx in changed_layers:
                            render_layers.append(pl)
                            continue
                        ink_rect = cached_canvas.get("rects", {}).get(idx)
                        probe = ink_rect or _layer_footprint(pl, f)
                        if any(_rects_intersect(probe, rect) for rect in fast_rects):
                            render_layers.append(pl)
                    rgb_arr = canvas.copy()
                    fast_path = True
        if not page_layers:
            bg_srgb_arr = _CACHE.background_srgb_array(bg, target_icc)
            rgb_arr = bg_srgb_arr
        else:
            arr = bg["cmyk"].copy()
            base_ratio = _page_base_ratio(manifest, page)
            page_w, _page_h = page_dimensions(manifest, page, manifest_path)
            dirty_rects: list[tuple[int, int, int, int]] = []
            fast_blit_rects: list[tuple[int, int, int, int]] = []
            layer_rects: dict[int, tuple[int, int, int, int] | None] = {}
            _DIRTY_TLS.target_arr = arr
            _DIRTY_TLS.rects = dirty_rects
            try:
                for pl in render_layers:
                    layer_index = int(pl.get("layer_index"))
                    if not fast_path:
                        price_layer_geometry(pl, base_ratio,
                                             shrink_to_fit=shrink_to_fit)
                    layer_start = len(dirty_rects)
                    delta = overrides.get(layer_index)
                    if delta:
                        orig_pl = next(
                            (p for p in orig_page.get("price_layers") or []
                             if int(p.get("layer_index")) == int(pl.get("layer_index"))), pl)
                        geom0 = price_layer_geometry(
                            orig_pl, base_ratio, shrink_to_fit=shrink_to_fit)
                        geom1 = price_layer_geometry(
                            pl, base_ratio, shrink_to_fit=shrink_to_fit)
                        if geom0 and geom1:
                            keys = [k for k in sorted(set(geom0["baselines"])
                                                      | set(geom1["baselines"]))
                                    if k in geom0["baselines"]]
                            baselines = [float(geom0["baselines"][k]) for k in keys]
                            bb0 = orig_pl.get("bbox") or {}
                            left0 = float(bb0.get("left") or 0.0)
                            right0 = float(bb0.get("right") or page_w)
                            pair_offsets = delta.get("pair_offsets") or {}
                            spacing = float(delta.get("spacing") or 0.0)
                            # Las tiras de platillo solo siguen el ``dy`` de la
                            # liga: ``price_dy`` sube/baja el precio y no debe
                            # mover ni borronear los nombres.
                            shifts = [
                                float((pair_offsets.get(k) or {}).get(
                                    "dy",
                                    float(delta.get("dy") or 0.0) + k * spacing)) * f
                                for k in keys
                            ]
                            dx_views = ([
                                max(-left0, min(page_w - right0,
                                                (pair_offsets.get(k) or {}).get("dx_dish", 0.0))) * f
                                for k in keys
                            ] if pair_offsets else [
                                max(-left0, min(page_w - right0, delta["dx"])) * f
                            ] * len(keys))
                            if not links_model.is_integrated_price_layer(orig_pl):
                                x_left_px = 0.0
                                for other in orig_page.get("price_layers") or []:
                                    if other is orig_pl:
                                        continue
                                    ob = other.get("bbox") or {}
                                    o_right = float(ob.get("right") or 0.0)
                                    if 0.0 < o_right < left0 - 40.0:
                                        x_left_px = max(x_left_px, o_right + 8.0)
                                layout = _dish_ink_layout(bg["cmyk"], baselines,
                                                          geom0["font_px"], f, left0,
                                                          bg_entry=bg, x_left_px=x_left_px,
                                                          x_right_px=(
                                                              right0
                                                              if bb0.get("right") is not None
                                                              else None))
                                if layout:
                                    drect = _move_dish_with_price(
                                        arr, bg["cmyk"], layout, shifts, dx_views,
                                        bg_entry=bg, safe_mode=True
                                    )
                                    if drect is not None:
                                        dirty_rects.append(drect)
                                        if fast_path:
                                            fast_blit_rects.append(drect)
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
                    if any(rep.get("slot_key") for rep in update.get("replacements") or []):
                        # Cada precio ya tiene su caja calibrada: no re-escalar
                        # toda la columna por un solo slot (mantiene el render local).
                        layer["original_text"] = layer["new_text"]
                    if font_overrides:
                        layer["style_runs"] = fonts_check.apply_font_overrides_to_runs(
                            layer["style_runs"], font_overrides)
                    patch_layers = [layer]
                    for patch_layer in patch_layers:
                        if is_composite:
                            d_inpaint = _inpaint_composite_bbox(arr, patch_layer["bbox"])
                            if d_inpaint is not None:
                                dirty_rects.append(d_inpaint)
                        sc = SE._shadow_params(SE._norm_layer(patch_layer),
                                               patch_layer.get("calibration") or {})
                        if sc is not None:
                            m = SE._shadow_layer_margin(patch_layer)
                            bb = patch_layer["bbox"]
                            st0, st1 = max(0, bb["top"] - m), min(arr.shape[0], bb["bottom"] + m)
                            sl0, sl1 = max(0, bb["left"] - m), min(arr.shape[1], bb["right"] + m)
                            if not shrink_to_fit:
                                # Caja expandida (sin encoger): la sombra fuera
                                # del bbox viejo también es zona sucia.
                                _h_px = max(1.0, float(bb["bottom"]) - float(bb["top"]))
                                _grow = int(abs(len(patch_layer.get("new_text") or "")
                                                - len(patch_layer.get("original_text") or ""))
                                            * _h_px) + m
                                sl0, sl1 = max(0, sl0 - _grow), min(arr.shape[1], sl1 + _grow)
                            if st1 > st0 and sl1 > sl0:
                                dirty_rects.append((st0, st1, sl0, sl1))
                        try:
                            regions.extend(SE.render_layer(
                                arr, patch_layer, patch_layer["size_ratio"],
                                shrink_to_fit=shrink_to_fit))
                        except FileNotFoundError:
                            fb_font = _preview_fallback_font_name()
                            if not fb_font:
                                raise
                            fb_layer, missing_fonts = _layer_with_fallback_fonts(
                                patch_layer, fb_font)
                            for mf in missing_fonts:
                                msg = "Fuente '%s' no instalada (mostrando respaldo en vista previa)" % mf
                                if msg not in font_warnings:
                                    font_warnings.append(msg)
                            regions.extend(SE.render_layer(
                                arr, fb_layer, fb_layer["size_ratio"],
                                shrink_to_fit=shrink_to_fit))
                    new_rect = _rect_union(dirty_rects[layer_start:])
                    layer_rects[layer_index] = new_rect
                    if fast_path and layer_index in changed_layers:
                        frect = fast_layer_rect_map.get(layer_index)
                        if frect is not None:
                            fast_blit_rects.append(frect)
                        if new_rect is not None:
                            fast_blit_rects.append(new_rect)
                if fast_path and cached_canvas is not None:
                    for idx in current_texts:
                        if idx not in layer_rects:
                            layer_rects[idx] = cached_canvas.get("rects", {}).get(idx)
            finally:
                _DIRTY_TLS.target_arr = None
                _DIRTY_TLS.rects = None

            patch_conv = (IP.rgb_patch_to_srgb_array
                          if bg.get("color_mode") == "RGB"
                          else IP.cmyk_patch_to_srgb_array)
            if use_dirty_rects:
                bg_srgb_arr = _CACHE.background_srgb_array(bg, target_icc)
                if not fast_path:
                    rgb_arr = bg_srgb_arr.copy()
                merged = (_merge_dirty_rects(fast_blit_rects, arr.shape[0], arr.shape[1], pad=0)
                          if fast_path else
                          _merge_dirty_rects(dirty_rects, arr.shape[0], arr.shape[1]))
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

        if page_layers and not show_original and not highlight_changes:
            _CACHE.put_canvas(canvas_key, {"rgb": rgb_arr, "texts": current_texts,
                                          "rects": layer_rects})
        uri = _encode_jpeg_base64(rgb_arr, quality=JPEG_QUALITY)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        result = {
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
            "cache_hit": False,
            "fast_path": bool(fast_path),
            "icc_assumed": bool(bg.get("icc_assumed")),
        }
        _CACHE.put_render(render_key, {**result, "font_warnings": list(font_warnings)})
        if prewarm:
            prewarm_adjacent_pages(
                manifest_path, page_slug, icc_profile, max_height,
                blocking=False, db_path=db_path, variant_id=variant_id,
            )
        return result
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
        # Bandas X del platillo (medidas sobre el arte original) para que cada
        # guia horizontal cubra su columna y no la del vecino.
        dish_columns = {}
        if db_path:
            try:
                dish_columns = page_dish_columns(
                    manifest_path, manifest, orig_page, db_path)
            except Exception:
                dish_columns = {}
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
            try:
                geom = price_layer_geometry(pl, _page_base_ratio(manifest, page))
            except Exception:
                geom = None
            baselines = (geom or {}).get("baselines") or {}
            # Sin geom (fuente faltante/escala distinta) repartimos una guia por fila
            # dentro del bloque para no colapsar todas al borde inferior.
            n_lines = len(non_empty) or 1
            block_top = float(bbox.get("top") or ty)
            block_bottom = float(bbox.get("bottom") or ty)
            line_step = ((block_bottom - block_top) / n_lines
                         if n_lines > 1 else 0.0)
            for slot in slots:
                line_index = int(slot.get("line_index") or 0)
                if line_index in non_empty:
                    pos = non_empty.index(line_index)
                else:
                    pos = min(len(non_empty) - 1, max(0, line_index)) if non_empty else 0
                baseline = baselines.get(line_index)
                if baseline is None and non_empty:
                    baseline = baselines.get(non_empty[pos])
                if baseline is None:
                    if deltas:
                        baseline = y0 + sum(float(d) for d in deltas[:pos])
                    elif line_step > 0:
                        baseline = block_top + (pos + 0.8) * line_step
                    else:
                        baseline = y0
                    line_dy = cal.get("line_dy_offsets") or {}
                    baseline += float(line_dy.get(line_index, line_dy.get(str(line_index), 0)) or 0)
                if len(slots) == 1 or not deltas:
                    top = float(bbox.get("top") or baseline - font_size * 0.7)
                    bottom = float(bbox.get("bottom") or baseline + font_size * 0.3)
                else:
                    half = (font_size or 62.5) * 0.55
                    top, bottom = baseline - half, baseline + half
                midline = (top + bottom) / 2.0
                pad = max(4.0, 0.25 * float((geom or {}).get("font_px") or 0.0))
                try:
                    layer_key = int(pl.get("layer_index"))
                except (TypeError, ValueError):
                    layer_key = None
                column = dish_columns.get(layer_key) if layer_key is not None else None
                if column:
                    x_start = min(float(column[0]), left) - pad
                    x_end = max(float(column[1]), right) + pad
                else:
                    x_start, x_end = left - pad, right + pad
                x_start = max(0.0, min(float(width), x_start))
                x_end = max(0.0, min(float(width), x_end))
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
                    "y_norm": round(baseline / height, 6),
                    "midline_px": round(midline, 2),
                    "midline_norm": round(midline / height, 6),
                    "top_px": round(top, 2), "bottom_px": round(bottom, 2),
                    "top_norm": round(top / height, 6),
                    "bottom_norm": round(bottom / height, 6),
                    "x_start_norm": round(x_start / width, 6),
                    "x_end_norm": round(x_end / width, 6),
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
