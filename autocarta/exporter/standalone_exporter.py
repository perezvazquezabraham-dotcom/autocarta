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

from concurrent.futures import ThreadPoolExecutor
import copy
import hashlib
import io
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import threading
import time
import weakref
from urllib.parse import quote
import zlib
from collections import OrderedDict
import dataclasses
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

_EXPORT_LOCK = threading.RLock()
_EXPORT_WORKERS = min(8, max(1, os.cpu_count() or 4))
_PAGE_EXPORT_WORKERS = min(4, max(1, os.cpu_count() or 2))
_EXPORT_POOL = ThreadPoolExecutor(max_workers=_EXPORT_WORKERS, thread_name_prefix="autocarta-export")
_TEXT_RENDER_LOCK = threading.Lock()

# Las fuentes viven por hilo (_FONT_TLS): un FreeTypeFont compartido entre
# los workers no es seguro. _FONT_CACHE queda como legado limpiable por
# _installed(); _FONT_CACHE_GEN invalida los cache por hilo al reescanear.
_FONT_CACHE: dict = {}
_FONT_CACHE_GEN = 0
_FONT_CACHE_MAX_PER_THREAD = 256
_FONT_TLS = threading.local()
_INSTALLED_FONTS: dict | None = None
_INSTALLED_FONTS_ID: int | None = None
_RESOLVED_FONT_CACHE: dict[str, str] = {}
_MISSING_FONT_CACHE: set[str] = set()
_FALLBACK_FONT_PATH: str | None = None

_GLYPH_ADV_CACHE: OrderedDict = OrderedDict()
_GLYPH_ADV_MAX = 20_000
_GLYPH_KERN_CACHE: OrderedDict = OrderedDict()
_GLYPH_KERN_MAX = 20_000
_GLYPH_MASK_CACHE: OrderedDict = OrderedDict()
_GLYPH_MASK_MAX = 20_000
_FILL_ARRAY_CACHE: OrderedDict = OrderedDict()
_FILL_ARRAY_MAX = 2_048
_LINE_MASKS_CACHE: dict[tuple, tuple] = {}
_LINE_MASKS_MAX = 1024
_LINE_LAYOUT_CACHE: dict[tuple, dict] = {}
_LINE_LAYOUT_MAX = 2048
_VISUAL_LINES_CACHE: dict[tuple, tuple] = {}
_VISUAL_LINES_MAX = 512
_LAYOUT_RUNS_KEY_CACHE: dict[tuple, tuple] = {}
_LAYOUT_RUNS_KEY_MAX = 64
_RENDER_PLAN_CACHE: dict[tuple, tuple] = {}
_RENDER_PLAN_MAX = 128
_SEG_BBOX_CACHE: dict[int, tuple[weakref.ReferenceType, tuple | None]] = {}
_RENDER_DIRTY_TLS = threading.local()
logger = logging.getLogger(__name__)


def _estimate_cache_entry_bytes(obj, _seen=None) -> int:
    """Bytes retenidos por arrays/bytes dentro de `obj` (sin doble conteo)."""
    if _seen is None:
        _seen = set()
    oid = id(obj)
    if oid in _seen:
        return 0
    if isinstance(obj, np.ndarray):
        _seen.add(oid)
        return int(obj.nbytes)
    if isinstance(obj, (bytes, bytearray)):
        _seen.add(oid)
        return len(obj)
    if isinstance(obj, dict):
        _seen.add(oid)
        return sum(_estimate_cache_entry_bytes(v, _seen) for v in obj.values())
    if isinstance(obj, (list, tuple, set, frozenset)):
        _seen.add(oid)
        return sum(_estimate_cache_entry_bytes(v, _seen) for v in obj)
    return 0


def _font_glyph_key(font) -> tuple:
    # id() solo no basta: al liberarse una fuente su id se reutiliza en otro
    # hilo, asi que la clave lleva la identidad descriptiva de la cara.
    return (id(font), getattr(font, "path", None), getattr(font, "size", None),
            getattr(font, "_autocarta_axes", None))


def _cache_get(cache, key):
    with _EXPORT_LOCK:
        value = cache.get(key)
        if value is not None:
            cache.move_to_end(key)
        return value


def _cache_put(cache, key, value, max_entries):
    with _EXPORT_LOCK:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_entries:
            cache.popitem(last=False)
    return value

# Un precio (`$ 103`, `+ $ 229`, `IND $128 / PAQ $197`) es atomico: nunca
# partir el simbolo del numero.
_PRICE_TOKEN_RE = re.compile(r"[+-]?[ \t]*[$€][ \t]*\d+(?:[.,]\d+)?")


_ATOMIC_LABEL_RE = re.compile(
    r"^(?:IND(?:IVIDUAL)?|PAQ(?:UETE)?|COMBO|HAZLO\s+PAQUETE|S/PQ|C/PQ|"
    r"CH(?:ICO)?|MED(?:IANO)?|GDE|GRANDE|VASO|JARRA|COPA|BOTELLA|EXTRA|\+)*$",
    re.IGNORECASE,
)


def _is_atomic_price_line(line: str) -> bool:
    """Linea de puros precios/etiquetas (`IND $128 / PAQ $197`, `COMBO +$79`).

    Estas lineas NUNCA se envuelven: al editar un precio a 4 digitos deben
    encogerse en la MISMA linea. Partirlas empuja los renglones de abajo y
    desalinea toda la columna de precios contra los nombres de los platos.
    Una linea de plato (`$10 Comida con pollo` o `ENSALADA CESAR CON POLLO $145`)
    NO es atomica y debe envolver normal en Area Text.
    """
    s = (line or "").strip()
    if not s:
        return False
    parts = s.split("/")
    if len(parts) > 1 and any(not p.strip() for p in parts):
        return False
    for part in parts:
        p = part.strip()
        tokens = list(_PRICE_TOKEN_RE.finditer(p))
        if not tokens or p[tokens[-1].end():].strip():
            return False
        rest = re.sub(r"\s+", " ", _PRICE_TOKEN_RE.sub("", p)).strip(" .:-+")
        if not rest:
            continue
        if any(ch.isdigit() or ch.islower() for ch in rest):
            return False
        if not _ATOMIC_LABEL_RE.fullmatch(rest):
            return False
    return True


_RENDERED_PAGE_CACHE: OrderedDict = OrderedDict()
_RENDERED_PAGE_CACHE_MAX = 16
_RENDERED_PAGE_MAX = _RENDERED_PAGE_CACHE_MAX
_RENDERED_PAGE_CACHE_MAX_BYTES = 512 * 1024 * 1024
_FONT_OVERRIDES_CACHE: dict[tuple, dict] = {}


def _rendered_page_cache_total_bytes() -> int:
    # Un solo `seen` para todo el cache: el bg_entry compartido entre paginas
    # cuenta una sola vez (es la RAM real retenida).
    seen: set = set()
    return sum(_estimate_cache_entry_bytes(entry, seen)
               for entry in _RENDERED_PAGE_CACHE.values())


def _get_rendered_page_cache(key):
    with _EXPORT_LOCK:
        entry = _RENDERED_PAGE_CACHE.get(key)
        if entry is not None:
            _RENDERED_PAGE_CACHE.move_to_end(key)
        return entry


def _put_rendered_page_cache(key, entry) -> bool:
    # Una pagina sola sobre el presupuesto nunca se pincha en RAM.
    if _estimate_cache_entry_bytes(entry) > _RENDERED_PAGE_CACHE_MAX_BYTES:
        with _EXPORT_LOCK:
            _RENDERED_PAGE_CACHE.pop(key, None)
        return False
    with _EXPORT_LOCK:
        _RENDERED_PAGE_CACHE[key] = entry
        _RENDERED_PAGE_CACHE.move_to_end(key)
        while _RENDERED_PAGE_CACHE and (
                len(_RENDERED_PAGE_CACHE) > _RENDERED_PAGE_CACHE_MAX
                or _rendered_page_cache_total_bytes() > _RENDERED_PAGE_CACHE_MAX_BYTES):
            _RENDERED_PAGE_CACHE.popitem(last=False)
        return key in _RENDERED_PAGE_CACHE


def invalidate_font_overrides_cache() -> None:
    with _EXPORT_LOCK:
        _FONT_OVERRIDES_CACHE.clear()


def _load_font_overrides_cached(db_path: str) -> dict:
    """Overrides cacheados por firma de BD (sin vuelcar a SQLite por pagina)."""
    apath = os.path.abspath(str(db_path))
    try:
        st = os.stat(apath)
        sig = (apath, st.st_mtime_ns, st.st_size)
        wal = apath + "-wal"
        if os.path.exists(wal):
            wst = os.stat(wal)
            sig += (wst.st_mtime_ns, wst.st_size)
    except OSError:
        sig = (apath,)
    with _EXPORT_LOCK:
        cached = _FONT_OVERRIDES_CACHE.get(sig)
        if cached is not None:
            return cached
    try:
        overrides = fonts_check.load_font_overrides(db_path)
    except Exception:
        overrides = {}
    with _EXPORT_LOCK:
        _FONT_OVERRIDES_CACHE[sig] = overrides
        if len(_FONT_OVERRIDES_CACHE) > 16:
            _FONT_OVERRIDES_CACHE.pop(next(iter(_FONT_OVERRIDES_CACHE)))
    return overrides

_JUST_BY_CODE = {0: "left", 1: "right", 2: "center"}


def _font_dirs_signature() -> list[tuple[str, int | None]]:
    dirs = [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Fonts")]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(os.path.join(local, "Microsoft", "Windows", "Fonts"))
    sig = []
    for d in dirs:
        try:
            sig.append((d, os.stat(d).st_mtime_ns))
        except OSError:
            sig.append((d, None))
    return sig


_INSTALLED_FONTS_SIG = None
_RESOLVED_FONT_SPEC_CACHE: dict[str, tuple[str, tuple[float, ...] | None]] = {}


def _installed() -> dict:
    global _INSTALLED_FONTS, _INSTALLED_FONTS_SIG, _FONT_CACHE_GEN
    sig = fonts_check.fast_fonts_signature()
    if _INSTALLED_FONTS is not None and _INSTALLED_FONTS_SIG == sig:
        return _INSTALLED_FONTS
    with _EXPORT_LOCK:
        if _INSTALLED_FONTS is not None and _INSTALLED_FONTS_SIG == sig:
            return _INSTALLED_FONTS
        scanned = fonts_check.scan_installed_fonts()
        _INSTALLED_FONTS = scanned
        _INSTALLED_FONTS_SIG = sig
        _RESOLVED_FONT_CACHE.clear()
        _RESOLVED_FONT_SPEC_CACHE.clear()
        _MISSING_FONT_CACHE.clear()
        _FONT_CACHE.clear()
        _FONT_CACHE_GEN += 1  # invalida los cache de fuentes por hilo
        return _INSTALLED_FONTS


def resolve_font_spec(font_name: str) -> tuple[str, tuple[float, ...] | None]:
    global _INSTALLED_FONTS_ID
    inst = _installed()
    with _EXPORT_LOCK:
        if _INSTALLED_FONTS_ID != id(inst):
            _INSTALLED_FONTS_ID = id(inst)
            _RESOLVED_FONT_CACHE.clear()
            _RESOLVED_FONT_SPEC_CACHE.clear()
            _MISSING_FONT_CACHE.clear()
        cached = _RESOLVED_FONT_SPEC_CACHE.get(font_name)
        if cached is not None:
            return cached
        if font_name in _MISSING_FONT_CACHE:
            raise FileNotFoundError("fuente no instalada: %s" % font_name)
    try:
        path, axes = SR.resolve_font_spec(font_name, inst)
    except FileNotFoundError:
        with _EXPORT_LOCK:
            _MISSING_FONT_CACHE.add(font_name)
        raise
    spec = (path, tuple(axes) if axes else None)
    with _EXPORT_LOCK:
        _RESOLVED_FONT_CACHE[font_name] = path
        _RESOLVED_FONT_SPEC_CACHE[font_name] = spec
    return spec


def resolve_font_path(font_name: str) -> str:
    return resolve_font_spec(font_name)[0]


_FONT_FALLBACK_STATE = threading.local()


def _font_fallback_state() -> dict:
    """Estado por hilo: exportaciones concurrentes no se contaminan (M7)."""
    state = getattr(_FONT_FALLBACK_STATE, "state", None)
    if state is None:
        state = {"allowed": False, "used": set()}
        _FONT_FALLBACK_STATE.state = state
    return state


def _fallback_font_path() -> str:
    global _FALLBACK_FONT_PATH
    if _FALLBACK_FONT_PATH and os.path.isfile(_FALLBACK_FONT_PATH):
        return _FALLBACK_FONT_PATH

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
                    _FALLBACK_FONT_PATH = path
                    return path
    for entry in fonts:
        path = entry.get("file")
        if path and os.path.isfile(path) and os.path.splitext(path)[1].lower() in (".ttf", ".otf"):
            _FALLBACK_FONT_PATH = path
            return path
    raise FileNotFoundError("ninguna fuente instalada para respaldo JPG")


def _resolve_font_spec_for_render(font_name: str) -> tuple[str, tuple[float, ...] | None]:
    if _resolve_font_for_render is not _DEFAULT_RESOLVE_FONT_FOR_RENDER:
        return (_resolve_font_for_render(font_name), None)
    try:
        return resolve_font_spec(font_name)
    except FileNotFoundError:
        state = _font_fallback_state()
        if not state.get("allowed"):
            raise
        state.setdefault("used", set()).add(str(font_name))
        return (_fallback_font_path(), None)


def _resolve_font_for_render(font_name: str) -> str:
    return _resolve_font_spec_for_render(font_name)[0]


_DEFAULT_RESOLVE_FONT_FOR_RENDER = _resolve_font_for_render


def _font(path: str, size: float, variation_axes: tuple[float, ...] | list[float] | None = None) -> ImageFont.FreeTypeFont:
    # Cache por hilo: dos workers nunca comparten el mismo FreeTypeFont.
    axes_key = tuple(variation_axes) if variation_axes else None
    key = (path, round(float(size), 2), axes_key)
    cache = getattr(_FONT_TLS, "cache", None)
    if cache is None or getattr(_FONT_TLS, "gen", None) != _FONT_CACHE_GEN:
        cache = OrderedDict()
        _FONT_TLS.cache = cache
        _FONT_TLS.gen = _FONT_CACHE_GEN
    f = cache.get(key)
    if f is not None:
        cache.move_to_end(key)
        return f
    f = ImageFont.truetype(path, key[1])
    if axes_key:
        try:
            f.set_variation_by_axes(list(axes_key))
        except Exception:
            pass
    try:
        f._autocarta_axes = axes_key
    except Exception:
        pass
    cache[key] = f
    while len(cache) > _FONT_CACHE_MAX_PER_THREAD:
        cache.popitem(last=False)
    return f


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "carta"


def _page_number(page: dict, fallback: int) -> int:
    m = re.search(r"(\d+)", str(page.get("page") or page.get("name") or ""))
    return int(m.group(1)) if m else fallback


def _norm_layer(layer: dict) -> dict:
    """Acepta formato job.json (plano) o del inspector (text.engine anidado)."""
    raw_text = layer.get("text")
    eng = raw_text.get("engine") if isinstance(raw_text, dict) else {}
    out = dict(layer)
    raw_runs = layer.get("style_runs") or eng.get("style_runs") or []
    # En PSDs externos (p.ej. BrandPacks), los runs subsecuentes pueden traer
    # font_size=None heredando el tamaño del run previo/inicial.
    first_fs = next(
        (float(r["font_size"]) for r in raw_runs if r.get("font_size") is not None),
        12.0,
    )
    norm_runs = []
    last_fs = first_fs
    for r in raw_runs:
        if r.get("font_size") is None:
            rc = dict(r)
            rc["font_size"] = last_fs
            norm_runs.append(rc)
        else:
            last_fs = float(r["font_size"])
            norm_runs.append(r)
    out["style_runs"] = norm_runs
    out["paragraph_runs"] = layer.get("paragraph_runs") or eng.get("paragraph_runs") or []
    out["transform"] = layer.get("transform") or (
        raw_text.get("transform") if isinstance(raw_text, dict) else None
    ) or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
    if isinstance(raw_text, dict):
        raw_text = raw_text.get("text")
    out["original_text"] = (layer.get("original_text") or layer.get("match_text")
                            or raw_text or "")
    # Point Text (0) nunca hace word-wrap; Area Text (1) usa el ancho real de la caja.
    st = layer.get("shape_type")
    out["shape_type"] = st if st is not None else eng.get("shape_type")
    bnd = layer.get("box_bounds")
    out["box_bounds"] = bnd if bnd is not None else eng.get("box_bounds")
    return out


def _run_at(runs: list, i: int) -> dict:
    for r in runs:
        # Los parrafos vacios tienen from == to: su offset exacto es su rango.
        if r["from"] <= i < r["to"] or r["from"] == r["to"] == i:
            return r
    # En un hueco entre runs manda el anterior, nunca el ultimo parrafo lejano.
    for r in reversed(runs):
        if r["from"] <= i:
            return r
    return runs[0]


def _any_installed_font_path(sr: list) -> str:
    for r in sr:
        try:
            return _resolve_font_for_render(r["font_name"])
        except FileNotFoundError:
            continue
    raise FileNotFoundError("ninguna fuente de la capa esta instalada")


def _fill_color_to_cmyk(fill_color: dict) -> np.ndarray:
    """Convierte FillColor de EngineData (CMYK Type=2, RGB Type=1 o Gray Type=0) a CMYK [0..255]."""
    raw = (fill_color or {}).get("Values") or ()
    ctype = (fill_color or {}).get("Type")
    vals = tuple(float(v) for v in raw[1:5])
    key = (ctype, vals)
    cached = _cache_get(_FILL_ARRAY_CACHE, key)
    if cached is not None:
        return cached
    if len(vals) == 4:
        arr = np.array([int(round(max(0.0, min(1.0, v)) * 255)) for v in vals], dtype=np.float64)
    elif len(vals) == 3:
        # Conversion CMYK directa (no ICC): _adapt_color_for_arr es su inversa
        # exacta, asi la tinta RGB conserva su color fiel en lienzos de 3 canales
        # en vez de pasar RGB->CMYK->RGB y salir opaca.
        rf, gf, bf = (max(0.0, min(1.0, v)) for v in vals)
        k = 1.0 - max(rf, gf, bf)
        if k >= 0.9999:
            c, m, y = 0.0, 0.0, 0.0
        else:
            c = (1.0 - rf - k) / (1.0 - k)
            m = (1.0 - gf - k) / (1.0 - k)
            y = (1.0 - bf - k) / (1.0 - k)
        arr = np.array([round(v * 255) for v in (c, m, y, k)], dtype=np.float64)
    elif len(vals) == 1:
        k = int(round((1.0 - max(0.0, min(1.0, vals[0]))) * 255))
        arr = np.array([0.0, 0.0, 0.0, float(k)], dtype=np.float64)
    else:
        arr = np.array([0.0, 0.0, 0.0, 255.0], dtype=np.float64)
    _cache_put(_FILL_ARRAY_CACHE, key, arr, _FILL_ARRAY_MAX)
    return arr


def _layout_runs_key(sr: list, pr: list) -> tuple:
    cache_key = (id(sr), id(pr))
    with _EXPORT_LOCK:
        cached = _LAYOUT_RUNS_KEY_CACHE.get(cache_key)
    if (cached is not None and cached[0] is sr and cached[1] is pr
            and cached[2] == sr and cached[3] == pr):
        return cached[4]
    style = tuple(
        (
            run.get("from"), run.get("to"), run.get("index"),
            run.get("font_name"), run.get("font_size"), run.get("font_caps"),
            run.get("horizontal_scale"), run.get("tracking"),
            run.get("leading"), run.get("auto_leading"), run.get("baseline_shift"),
            (run.get("fill_color") or {}).get("Type"),
            tuple((run.get("fill_color") or {}).get("Values") or ()),
        )
        for run in sr
    )
    paragraph = tuple(
        (
            run.get("from"), run.get("to"), run.get("justification"),
            run.get("justification_code"), run.get("space_after"), run.get("space_before"),
        )
        for run in pr
    )
    result = (style, paragraph)
    with _EXPORT_LOCK:
        if len(_LAYOUT_RUNS_KEY_CACHE) >= _LAYOUT_RUNS_KEY_MAX:
            _LAYOUT_RUNS_KEY_CACHE.pop(next(iter(_LAYOUT_RUNS_KEY_CACHE)))
        _LAYOUT_RUNS_KEY_CACHE[cache_key] = (
            sr, pr, copy.deepcopy(sr), copy.deepcopy(pr), result,
        )
    return result


def _line_layout(line: str, ls: int, sr: list, pr: list,
                 scale: float, size_ratio: float):
    # FreeType comparte estado interno: una sola fuente a la vez entre paginas.
    with _TEXT_RENDER_LOCK:
        return _line_layout_unlocked(line, ls, sr, pr, scale, size_ratio)


def _line_layout_unlocked(line: str, ls: int, sr: list, pr: list,
                          scale: float, size_ratio: float):
    try:
        cache_key = (
            line, int(ls), _layout_runs_key(sr, pr),
            round(float(scale), 6), round(float(size_ratio), 6),
            # Un layout medido con fuente de respaldo (Arial) no puede salir a
            # imprenta: el modo entra en la clave para no reusar el del JPG.
            bool(_font_fallback_state().get("allowed")),
        )
    except (TypeError, ValueError):
        cache_key = None
    if cache_key is not None:
        with _EXPORT_LOCK:
            cached = _LINE_LAYOUT_CACHE.get(cache_key)
        if cached is not None:
            # Un layout medido con Arial debe seguir avisando aunque venga de cache.
            if cached["used_fonts"]:
                _font_fallback_state().setdefault("used", set()).update(
                    cached["used_fonts"])
            return cached["result"]
    fallback_before = set(_font_fallback_state().get("used") or ())
    chars = []
    x = 0.0
    max_size = 0.0
    factor = size_ratio * scale
    prev_ch = ""
    prev_font = None
    prev_h = 1.0
    prev_g_len = 0.0
    for k, ch in enumerate(line):
        gi = ls + k
        run = _run_at(sr, gi)
        if run.get("font_caps") == 2:
            ch = ch.upper()
        h_scale = float(run.get("horizontal_scale") or 1.0)
        size = float(run["font_size"]) * factor
        faxes = None
        try:
            fpath, faxes = _resolve_font_spec_for_render(run["font_name"])
        except FileNotFoundError:
            fn_low = str(run.get("font_name") or "").lower()
            if ch in " \t":
                fpath = _any_installed_font_path(sr)
            elif fn_low.startswith("myriadpro") and not ch.isalnum():
                _any_installed_font_path(sr)
                fpath = _fallback_font_path()
            else:
                raise
        font = _font(fpath, size, faxes)
        tracking = float(run.get("tracking") or 0) / 1000.0 * size
        gkey = (_font_glyph_key(font), ch)
        g_len = _cache_get(_GLYPH_ADV_CACHE, gkey)
        if g_len is None:
            g_len = font.getlength(ch)
            _cache_put(_GLYPH_ADV_CACHE, gkey, g_len, _GLYPH_ADV_MAX)
        adv = (g_len + tracking) * h_scale
        if prev_font is font and prev_h == h_scale:
            kkey = (_font_glyph_key(font), prev_ch, ch)
            kern = _cache_get(_GLYPH_KERN_CACHE, kkey)
            if kern is None:
                kern = font.getlength(prev_ch + ch) - prev_g_len - g_len
                _cache_put(_GLYPH_KERN_CACHE, kkey, kern, _GLYPH_KERN_MAX)
            if kern:
                chars[-1]["adv"] += kern * h_scale
                x += kern * h_scale
        fill = _fill_color_to_cmyk(run.get("fill_color") or {})
        chars.append({"ch": ch, "font": font, "adv": adv, "fill": fill,
                      "run": run.get("index", 0), "gi": gi,
                      "h_scale": float(h_scale)})
        x += adv
        prev_ch, prev_font, prev_h, prev_g_len = ch, font, h_scale, g_len
        if size > max_size:
            max_size = size
    just = "left"
    for p in pr:
        if p["from"] <= ls < p["to"]:
            just = p.get("justification") or _JUST_BY_CODE.get(p.get("justification_code", 0), "left")
            break
    result = (chars, x, max_size, just)
    used_fonts = tuple(sorted(
        set(_font_fallback_state().get("used") or ()) - fallback_before))
    if cache_key is not None:
        with _EXPORT_LOCK:
            if len(_LINE_LAYOUT_CACHE) >= _LINE_LAYOUT_MAX:
                _LINE_LAYOUT_CACHE.pop(next(iter(_LINE_LAYOUT_CACHE)))
            _LINE_LAYOUT_CACHE[cache_key] = {"result": result,
                                             "used_fonts": used_fonts}
    return result


def _line_masks(chars: list, max_size: float):
    """Mascara union + mascaras por StyleRun (multi-color en la misma linea)."""
    with _TEXT_RENDER_LOCK:
        return _line_masks_unlocked(chars, max_size)


def _seg_bbox(seg: np.ndarray) -> tuple[int, int, int, int] | None:
    """BBox tight validando el array: un id reutilizado nunca hereda otro bbox."""
    sid = id(seg)
    with _EXPORT_LOCK:
        cached = _SEG_BBOX_CACHE.get(sid)
        if cached is not None and cached[0]() is seg:
            return cached[1]
        nz_r = np.nonzero(seg.any(axis=1))[0]
        if nz_r.size == 0:
            bbox = None
        else:
            r0, r1 = int(nz_r[0]), int(nz_r[-1]) + 1
            nz_c = np.nonzero(seg[r0:r1].any(axis=0))[0]
            bbox = (r0, r1, int(nz_c[0]), int(nz_c[-1]) + 1)
        _SEG_BBOX_CACHE[sid] = (weakref.ref(seg), bbox)
        return bbox


def _line_masks_unlocked(chars: list, max_size: float):
    try:
        mkey = (
            tuple((c["ch"], _font_glyph_key(c["font"]), round(float(c["adv"]), 4),
                   round(float(c.get("h_scale") or 1.0), 4),
                   tuple(float(v) for v in c["fill"]), c["run"]) for c in chars),
            round(float(max_size), 4),
        )
    except Exception:
        mkey = None
    if mkey is not None:
        with _EXPORT_LOCK:
            cached = _LINE_MASKS_CACHE.get(mkey)
        if cached is not None:
            return cached

    pad_x = 30
    baseline_y = int(max_size * 1.3) + 5
    w = int(sum(c["adv"] for c in chars)) + 2 * pad_x
    h = int(max_size * 2.4) + 20
    run_order = []
    run_fills = {}
    for c in chars:
        r = c["run"]
        if r not in run_fills:
            run_order.append(r)
            run_fills[r] = c["fill"]
    single_run = len(run_order) == 1
    full = np.zeros((h, w), dtype=np.uint8)
    seg_ims: dict = ({run_order[0]: full} if single_run
                     else {r: np.zeros((h, w), dtype=np.uint8) for r in run_order})
    boxes = []
    x = 0.0
    for c in chars:
        h_scale = float(c.get("h_scale") or 1.0)
        h_key = round(h_scale, 4)
        gkey = (_font_glyph_key(c["font"]), c["ch"], h_key)
        gm = _cache_get(_GLYPH_MASK_CACHE, gkey)
        if gm is None:
            core, off = c["font"].getmask2(c["ch"], mode="L", anchor="ls")
            m = Image.frombytes("L", core.size, bytes(core))
            if abs(h_scale - 1.0) > 0.01 and m.width > 0 and m.height > 0:
                new_w = max(1, int(round(m.width * h_scale)))
                m = m.resize((new_w, m.height), Image.Resampling.LANCZOS)
                off = (int(round(off[0] * h_scale)), off[1])
            gm = (m, off, m.size)
            _cache_put(_GLYPH_MASK_CACHE, gkey, gm, _GLYPH_MASK_MAX)
        else:
            m, off, _cs = gm
        px = int(round(x + off[0])) + pad_x
        py = baseline_y + off[1]
        gm_arr = np.asarray(m)
        gh, gw = gm_arr.shape[:2]
        sx0, sy0 = max(0, px), max(0, py)
        sx1, sy1 = min(w, px + gw), min(h, py + gh)
        if sx1 > sx0 and sy1 > sy0:
            sub = gm_arr[sy0 - py:sy1 - py, sx0 - px:sx1 - px]
            tgt = full[sy0:sy1, sx0:sx1]
            np.maximum(tgt, sub, out=tgt)
            if not single_run:
                seg = seg_ims[c["run"]][sy0:sy1, sx0:sx1]
                np.maximum(seg, sub, out=seg)
        boxes.append((x + off[0], py, x + off[0] + gm[2][0], py + gm[2][1]))
        x += c["adv"]
    full_arr = full.astype(np.float64) / 255.0
    if single_run:
        segments = [(run_fills[run_order[0]], full_arr)]
    else:
        segments = [(run_fills[r], seg_ims[r].astype(np.float64) / 255.0)
                    for r in run_order]
    with _EXPORT_LOCK:
        for _fill, seg_arr in segments:
            _seg_bbox(seg_arr)
        res = (full_arr, segments, x, baseline_y, pad_x, boxes)
        if mkey is not None:
            if len(_LINE_MASKS_CACHE) >= _LINE_MASKS_MAX:
                old_k = next(iter(_LINE_MASKS_CACHE))
                old_val = _LINE_MASKS_CACHE.pop(old_k, None)
                if old_val:
                    for _f, s_arr in old_val[1]:
                        _SEG_BBOX_CACHE.pop(id(s_arr), None)
            _LINE_MASKS_CACHE[mkey] = res
    return res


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
                       ty: float, bb: dict, leading_empty: bool = False) -> float:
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
            # Saltos ``\r`` iniciales: ``ty`` queda arriba de la linea visible.
            # Anclar la tinta del primer renglon visible a ``bbox.top``.
            if leading_empty and ty < float(top):
                return (float(top) - ty) - float(m["top"])
            return -float(m["top"])
    except Exception:
        pass
    return 0.9 * first_size


def _fx_num(val, default: float = 0.0) -> float:
    """Valor numerico de un parametro de efecto (dict ``{"value": ...}`` o numero)."""
    if isinstance(val, dict):
        val = val.get("value", default)
    try:
        return float(val)
    except (TypeError, ValueError):
        return float(default)


def _adapt_color_for_arr(cmyk4: np.ndarray, n_ch: int) -> np.ndarray:
    """Adapta un color CMYK [0..255] a los canales reales del lienzo (4/3/1)."""
    arr = np.asarray(cmyk4, dtype=np.float64).reshape(-1)
    if n_ch == 4 or arr.size != 4:
        return arr
    c, m, y, k = (float(v) / 255.0 for v in arr[:4])
    if n_ch == 3:
        return np.array([255.0 * (1 - c) * (1 - k),
                         255.0 * (1 - m) * (1 - k),
                         255.0 * (1 - y) * (1 - k)], dtype=np.float64)
    if n_ch == 1:
        r, g, b = (1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k)
        return np.array([255.0 * (0.299 * r + 0.587 * g + 0.114 * b)],
                        dtype=np.float64)
    return arr[:n_ch]


def _shadow_layer_margin(layer: dict) -> int:
    """Margen de DropShadow sin asumir que ``blur`` es ``{"value": ...}``."""
    blur = 0.0
    dist = 0.0
    for eff in (layer.get("effects") or {}).get("effects", []):
        if eff.get("key") == "DrSh" and eff.get("enabled"):
            params = eff.get("params") or {}
            blur = _fx_num(params.get("blur"), 0.0)
            dist = max(dist, _fx_num(params.get("Dstn"), 0.0))
    margin = 20 if blur <= 0 else max(20, int(blur * 1.5) + 20)
    if dist > 0:
        margin += int(math.ceil(dist))
    return margin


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
    blur = _fx_num(p.get("blur"), 0.0)
    # Escalar blur/spread del 300 DPI original a la resolucion actual de la capa (p. ej. vista previa)
    tr = layer.get("transform") or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
    try:
        layer_scale = (float(tr[0]) ** 2 + float(tr[1]) ** 2) ** 0.5
    except (TypeError, ValueError, IndexError):
        layer_scale = 1.0
    blur_scale = layer_scale if (0.05 <= layer_scale < 0.999) else 1.0
    blur_eff = blur * blur_scale
    # Desplazamiento Photoshop: dx=-cos(ang)*dist, dy=sin(ang)*dist (misma
    # convencion que native_compositor); ang = global si uglg, si no lagl.
    dist = _fx_num(p.get("Dstn"), 0.0) * blur_scale
    dx = dy = 0.0
    if dist > 0:
        global_ang = _fx_num(fx.get("global_angle", fx.get("gblA", 120.0)), 120.0)
        use_global = p.get("uglg", True)
        if isinstance(use_global, dict):
            use_global = use_global.get("value", True)
        ang = global_ang if use_global else _fx_num(p.get("lagl"), global_ang)
        rad = math.radians(ang)
        dx = -math.cos(rad) * dist
        dy = math.sin(rad) * dist
    if sc.get("dx") is not None:
        dx = _fx_num(sc.get("dx"), dx)
    if sc.get("dy") is not None:
        dy = _fx_num(sc.get("dy"), dy)
    md = p.get("Md") or p.get("blend_mode")
    if isinstance(md, dict):
        md = md.get("value")
    clr = (p.get("Clr") or {}).get("Values")
    p_color = p.get("color") if isinstance(p.get("color"), dict) else None
    color = sc.get("color_cmyk")
    if color is None:
        if clr:
            color = _fill_color_to_cmyk(p.get("Clr")).tolist()
        elif p_color:
            sp = str(p_color.get("space") or "").upper()
            if sp == "CMYK":
                color = [
                    round(float(p_color.get("C", 0.0)) * 2.55, 2),
                    round(float(p_color.get("M", 0.0)) * 2.55, 2),
                    round(float(p_color.get("Y", 0.0)) * 2.55, 2),
                    round(float(p_color.get("K", 0.0)) * 2.55, 2),
                ]
            elif sp == "RGB":
                color = _fill_color_to_cmyk({
                    "Type": 1,
                    "Values": [
                        1.0,
                        float(p_color.get("R", 0.0)) / 255.0,
                        float(p_color.get("G", 0.0)) / 255.0,
                        float(p_color.get("B", 0.0)) / 255.0,
                    ],
                }).tolist()
            elif sp == "GRAY":
                k_val = float(p_color.get("K", p_color.get("G", 100.0)))
                color = [0.0, 0.0, 0.0, round(k_val * 2.55, 2)]
        if color is None:
            color = [59, 60, 83, 0]
    return {
        "opacity": float(sc.get("opacity", _fx_num(p.get("Opct"), 75.0) / 100.0)),
        "spread_px": float(sc.get("spread_px", blur_eff * 0.52)),
        "sigma_px": float(sc.get("sigma_px", max(1.0, blur_eff * 0.19))),
        "color_cmyk": np.array(color, dtype=np.float64),
        "blend": sc.get("blend") or ("multiply" if md in ("Mltp", "Multiply") else "normal"),
        "dx": float(dx),
        "dy": float(dy),
    }


def _stroke_params(layer: dict, size_ratio: float = 1.0) -> dict | None:
    """Parametros del contorno de capa (``FrFX`` / ``Stroke``), o None."""
    fx = layer.get("effects") or {}
    if fx.get("masterFXSwitch") is False:
        return None
    st = next((e for e in fx.get("effects", [])
               if e.get("enabled")
               and (e.get("key") == "FrFX" or e.get("name") == "Stroke")), None)
    if st is None:
        return None
    p = st.get("params") or {}
    p_color = p.get("color") if isinstance(p.get("color"), dict) else None
    color = None
    if p_color:
        sp = str(p_color.get("space") or "").upper()
        if sp == "CMYK":
            color = [
                round(float(p_color.get("C", 0.0)) * 2.55, 2),
                round(float(p_color.get("M", 0.0)) * 2.55, 2),
                round(float(p_color.get("Y", 0.0)) * 2.55, 2),
                round(float(p_color.get("K", 0.0)) * 2.55, 2),
            ]
        elif sp == "RGB":
            color = _fill_color_to_cmyk({
                "Type": 1,
                "Values": [
                    1.0,
                    float(p_color.get("R", 0.0)) / 255.0,
                    float(p_color.get("G", 0.0)) / 255.0,
                    float(p_color.get("B", 0.0)) / 255.0,
                ],
            }).tolist()
        elif sp == "GRAY":
            k_val = float(p_color.get("K", p_color.get("G", 100.0)))
            color = [0.0, 0.0, 0.0, round(k_val * 2.55, 2)]
    if color is None:
        color = [0.0, 0.0, 0.0, 0.0]  # blanco (contorno tipico sobre foto oscura)
    # Mismo factor que _shadow_params (solo re-escala en previews reducidas) mas
    # size_ratio, que es donde vive el factor de escala real del viewport.
    tr = layer.get("transform") or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
    try:
        layer_scale = (float(tr[0]) ** 2 + float(tr[1]) ** 2) ** 0.5
    except (TypeError, ValueError, IndexError):
        layer_scale = 1.0
    s = (layer_scale if (0.05 <= layer_scale < 0.999) else 1.0) * size_ratio
    return {
        "opacity": _fx_num(p.get("Opct"), 100.0) / 100.0,
        "size_px": _fx_num(p.get("Sz"), 0.0) * s,
        "color_cmyk": np.array(color, dtype=np.float64),
    }


def _line_advance(piece: str, ls: int, sr: list, pr: list,
                  scale: float, size_ratio: float) -> tuple[float, float]:
    """Avance y tamano maximo de un fragmento, sin construir mascaras.

    Los espacios al final no pintan tinta: jamas cuentan como avance visible
    (un precio ``'$102' + 59 espacios`` mide solo ``'$102'``). ``ls`` no cambia:
    los indices globales de style/paragraph runs siguen exactos.
    """
    piece = piece.rstrip(" \t")
    if not piece:
        return 0.0, 0.0
    _chars, adv, max_size, _just = _line_layout(piece, ls, sr, pr, scale, size_ratio)
    return adv, max_size


def _wrap_piece_offsets(line: str, ls: int, sr: list, pr: list,
                        scale: float, size_ratio: float, box_w: float) -> list:
    """Indices [start, end] de sub-lineas contiguas que caben en ``box_w``.

    Cada fragmento es un substring del texto original: su ``gi`` global sigue
    siendo ``ls + indice_local``, por lo que style_runs/paragraph_runs y los
    recuadros de replacements no se desalinean.
    """
    spans = []
    pos = 0
    for m in re.finditer(r"\S+", line):
        spans.append((pos, m.end()))
        pos = m.end()
    if pos < len(line):
        spans.append((pos, len(line)))
    if not spans:
        return [(0, len(line))]
    chars, _tot_adv, _max_s, _just = _line_layout(line, ls, sr, pr, scale, size_ratio)
    advs = [c["adv"] for c in chars]
    out = []
    cur_start, cur_end = spans[0]
    for start, end in spans[1:]:
        adv = 0.0
        for a in advs[cur_start:end]:
            adv += a
        if adv > box_w * 1.03:
            out.append((cur_start, cur_end))
            cur_start, cur_end = start, end
        else:
            cur_end = end
    out.append((cur_start, cur_end))
    return out


def _visual_lines(lines: list, offsets: list, sr: list, pr: list,
                  scale: float, size_ratio: float, box_w: float = 0.0,
                  wrap: bool = True) -> list:
    """Lineas visuales (con word-wrap) y sus avances/tamanos reales."""
    out = []
    for i, raw_line in enumerate(lines):
        # Los espacios al final no pintan: se ignoran para medir y para envolver
        # (un relleno de 59 espacios no debe crear renglones fantasma ni encoger
        # la capa). ``ls`` conserva el offset exacto de cada renglon.
        line = raw_line.rstrip(" \t")
        if not line:
            continue
        ls = offsets[i]
        adv, max_size = _line_advance(line, ls, sr, pr, scale, size_ratio)
        pieces = [(0, len(line))]
        if (wrap and box_w > 0 and adv > box_w * 1.03 and " " in line
                and not _is_atomic_price_line(line)):
            pieces = _wrap_piece_offsets(line, ls, sr, pr, scale, size_ratio, box_w)
        for start, end in pieces:
            piece = line[start:end]
            p_adv, p_max = ((adv, max_size) if len(pieces) == 1 else
                            _line_advance(piece, ls + start, sr, pr, scale, size_ratio))
            out.append({"text": piece, "ls": ls + start, "line": i,
                        "adv": p_adv, "max_size": p_max})
    return out


def _limit_rendered_hard_lines(vlines: list, rendered_lines) -> list:
    """Recorta a los primeros N renglones DUROS visibles, sin partir wrap.

    ``rendered_lines`` lo mide la calibracion sobre el raster del maestro: cuenta
    renglones con tinta, no piezas de word-wrap. Cortar por pieza
    (``vlines[:rendered_lines]``) decapitaba la 2a/3a linea de un parrafo
    envuelto y podia tirar precios reales.
    """
    if not rendered_lines:
        return vlines
    limit = int(rendered_lines)
    kept, seen = [], []
    for v in vlines:
        li = v.get("line", 0)
        if li not in seen:
            if len(seen) >= limit:
                break
            seen.append(li)
        kept.append(v)
    return kept


def _fit_layer_visual_lines(lines: list, offsets: list, sr: list, pr: list,
                            scale: float, size_ratio: float, box_w: float,
                            wrap: bool, edited: bool, rendered_lines=None,
                            original_text: str | None = None,
                            clip_w: float = 0.0,
                            shrink_to_fit: bool = False):
    # Regla del dueño: NUNCA cambiar el tamaño de letra por falta de ancho de
    # caja salvo petición explícita (shrink_to_fit=True). Por defecto el fit
    # queda en 1.0 y la caja de dibujo se expande siguiendo la alineación.
    try:
        cache_key = (
            tuple(lines), tuple(offsets), _layout_runs_key(sr, pr),
            round(float(scale), 6), round(float(size_ratio), 6),
            round(float(box_w), 6), bool(wrap), bool(edited), rendered_lines,
            original_text, round(float(clip_w), 6), bool(shrink_to_fit),
        )
    except (TypeError, ValueError):
        cache_key = None
    if cache_key is not None:
        with _EXPORT_LOCK:
            cached = _VISUAL_LINES_CACHE.get(cache_key)
        if cached is not None:
            return cached
    vlines = _visual_lines(lines, offsets, sr, pr, scale, size_ratio, box_w, wrap)
    vlines = _limit_rendered_hard_lines(vlines, rendered_lines)
    if not shrink_to_fit or not edited or box_w <= 0 or not vlines:
        for v in vlines:
            v["fit"] = 1.0
        result = (1.0, vlines)
    else:
        orig_lines = original_text.split("\r") if original_text is not None else None
        orig_offsets = []
        if orig_lines is not None:
            pos = 0
            for ln in orig_lines:
                orig_offsets.append(pos)
                pos += len(ln) + 1
        # El ancho REAL de recorte manda: ``box_bounds`` puede ser mas ancho que
        # el bbox de tinta y ``_contain_fitted_ink`` recorta a ese bbox. Ajustar
        # al marco mas ancho rebanaba el ultimo digito de ``$1050``/``$1299``.
        eff_w = float(box_w)
        if clip_w and float(clip_w) > 0:
            eff_w = min(eff_w, float(clip_w)) if eff_w > 0 else float(clip_w)
        fit_ratio = 1.0
        for v in vlines:
            adv = float(v["adv"])
            frac = 1.0
            if eff_w > 0 and adv > eff_w * 1.02:
                li = int(v.get("line", 0))
                orig_adv = 0.0
                unchanged = False
                new_line = (lines[li].rstrip(" \t") if li < len(lines) else "")
                if orig_lines is not None and 0 <= li < len(orig_lines):
                    orig_line = orig_lines[li].rstrip(" \t")
                    unchanged = orig_line == new_line
                    if orig_line:
                        orig_adv = _line_advance(
                            orig_line, orig_offsets[li], sr, pr, scale, size_ratio)[0]
                # Nunca encoger por una linea intacta. En Area Text la caja es
                # un marco real: si el maestro ya la desbordaba, tampoco se
                # encoge. En Point Text se conserva el fit historico al bbox.
                limit = (max(eff_w * 1.02, orig_adv * 1.02) if wrap
                         else eff_w * 1.02)
                if not unchanged and adv > limit:
                    frac = max(0.05, min(1.0, (eff_w * 0.96) / adv))
            v["fit"] = frac
            fit_ratio = min(fit_ratio, frac)
        result = (fit_ratio, vlines) if fit_ratio < 1.0 else (1.0, vlines)
    if cache_key is not None:
        with _EXPORT_LOCK:
            if len(_VISUAL_LINES_CACHE) >= _VISUAL_LINES_MAX:
                _VISUAL_LINES_CACHE.pop(next(iter(_VISUAL_LINES_CACHE)))
            _VISUAL_LINES_CACHE[cache_key] = result
    return result


def _line_step(next_line: dict, sr: list, scale: float, size_ratio: float) -> float:
    """Salto de baseline hacia ``next_line`` usando SU leading (no el anterior).

    Con varios ``style_runs`` en la misma linea (p. ej. ``$47 (30 g)`` con el
    ``(30 g)`` a menor tamano) Photoshop usa el paso MAYOR de todos los runs que
    la traslapan; mirar solo el ultimo caracter colapsaba el interlineado.
    """
    ls = next_line["ls"]
    text = next_line["text"]
    if text:
        runs = [r for r in sr if r.get("from", 0) < ls + len(text)
                and r.get("to", 0) > ls] or [_run_at(sr, ls + len(text) - 1)]
    else:
        runs = [_run_at(sr, ls)]
    has_text = bool(text.strip())
    steps = []
    for run in runs:
        lead = float(run.get("leading") or 0.0)
        size = float(run["font_size"]) * size_ratio * scale
        # En Photoshop, auto_leading=True ignora el campo leading residual de TySh
        # (p. ej. 125 pt viejo en capas con texto de 62.5 pt) y usa 120% del font_size.
        if run.get("auto_leading") or lead <= 0:
            steps.append(1.20 * size)
        elif run.get("auto_leading") is False:
            lead_px = lead * size_ratio * scale
            # Lineas con texto visible: piso mayor para no cortar la mitad de las
            # letras del renglon siguiente; saltos \r espaciadores conservan 0.60.
            steps.append(max(lead_px, (0.78 if has_text else 0.60) * size))
        else:
            steps.append(max(lead * size_ratio * scale, 1.05 * size))
    return max(steps) if steps else 0.0


def _assign_baselines(vlines: list, sr: list, y0: float, scale: float,
                      size_ratio: float, deltas=None, lines=None,
                      offsets=None, bbox=None, pr=None) -> list:
    baselines = []
    acc = y0
    # 1) Match exacto: deltas calibrados 1:1 contra estas mismas lineas visuales.
    visual_deltas = bool(deltas) and len(deltas) == len(vlines) - 1
    # 2) Area Text envuelto: la calibracion conto renglones DUROS (o bandas del
    #    raster original sin wrap). Se mapea cada delta al primer renglon visual
    #    de su renglon duro, y las piezas extra del wrap avanzan con su leading.
    hard_map = None
    if deltas and not visual_deltas and lines is not None:
        hard_order = []
        for v in vlines:
            li = v.get("line", 0)
            if not hard_order or hard_order[-1] != li:
                hard_order.append(li)
        if len(deltas) == len(hard_order) - 1:
            hard_map = {hard_order[0]: y0}
            b = y0
            for k, d in enumerate(deltas):
                b += float(d)
                hard_map[hard_order[k + 1]] = b
    bsh0 = 0.0
    if not visual_deltas and hard_map is None and vlines:
        r0 = _run_at(sr, vlines[0]["ls"] + max(0, len(vlines[0]["text"]) - 1))
        # El fit encoge el glifo para caber a lo ancho; la baseline es vertical
        # y NO debe moverse: se mide siempre con el tamano nominal.
        bsh0 = float(r0.get("baseline_shift") or 0.0) * size_ratio * scale
    extra = 0.0
    line_start = None
    prev_line = None
    for idx, vline in enumerate(vlines):
        li = vline.get("line", idx)
        if visual_deltas:
            baselines.append(acc)
        elif hard_map is not None:
            if li != prev_line:
                if prev_line is not None and line_start is not None:
                    # El wrap de un parrafo empuja hacia abajo a los siguientes,
                    # como el reflow real de Photoshop.
                    extra += baselines[-1] - line_start
                b = hard_map.get(li, (baselines[-1] if baselines else y0)) + extra
                line_start = b
            else:
                b = baselines[-1] + _line_step(vline, sr, scale, size_ratio)
            baselines.append(b)
        else:
            r_cur = _run_at(sr, vline["ls"] + max(0, len(vline["text"]) - 1))
            bsh = float(r_cur.get("baseline_shift") or 0.0) * size_ratio * scale
            baselines.append(acc - (bsh - bsh0))
        if idx + 1 >= len(vlines):
            prev_line = li
            continue
        if visual_deltas:
            acc += float(deltas[idx])
        elif hard_map is not None:
            pass
        else:
            li_a = vline.get("line", idx)
            li_b = vlines[idx + 1].get("line", idx + 1)
            if pr and offsets is not None and li_b > li_a:
                for p_idx in range(li_a, li_b):
                    if p_idx + 1 < len(offsets):
                        rp_prev = _run_at(pr, offsets[p_idx])
                        rp_next = _run_at(pr, offsets[p_idx + 1])
                        sa = float(rp_prev.get("space_after") or 0.0) * size_ratio * scale
                        sb = float(rp_next.get("space_before") or 0.0) * size_ratio * scale
                        acc += sa + sb
            if lines is not None and offsets is not None and li_b > li_a + 1:
                for k in range(li_a + 1, li_b):
                    acc += _line_step({"text": "", "ls": offsets[k], "line": k},
                                      sr, scale, size_ratio)
            acc += _line_step(vlines[idx + 1], sr, scale, size_ratio)
        prev_line = li
    if not visual_deltas and hard_map is None and bbox and len(vlines) >= 2:
        bb_bottom = bbox.get("bottom")
        bb_top = bbox.get("top")
        last_size = float(vlines[-1].get("max_size") or 0.0)
        if (bb_bottom is not None and bb_top is not None and last_size > 0
                and float(bb_bottom) > float(bb_top)):
            sim_span = baselines[-1] - baselines[0]
            target_span = (float(bb_bottom) - 0.05 * last_size) - baselines[0]
            if sim_span > 1.0 and target_span > 1.0:
                k_fit = target_span / sim_span
                if 0.70 <= k_fit <= 1.45:
                    baselines = [y0 + (b - y0) * k_fit for b in baselines]
    return baselines


def _inpaint_composite_bbox(arr: np.ndarray, bbox: dict, pad: int = 2) -> tuple[int, int, int, int] | None:
    """Limpia el texto original pintado en un composite no compilado usando el color de borde."""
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


def _validate_layer_fonts(layer: dict) -> None:
    """Verifica que las fuentes de la capa existan (o activa el fallback JPG si esta permitido)."""
    sr = [{"from": r.get("start", r.get("from", 0)),
           "to": r.get("end", r.get("to", 0)), **r}
          for r in (layer.get("style_runs") or [])]
    text = layer.get("new_text") or layer.get("match_text") or layer.get("original_text") or ""
    for run in sr:
        fn = run.get("font_name")
        if not fn:
            continue
        try:
            _resolve_font_for_render(fn)
        except FileNotFoundError:
            sub = run.get("substring")
            if sub is None:
                s, e = int(run.get("from") or 0), int(run.get("to") or 0)
                sub = text[s:e]
            sub_str = str(sub or "")
            fn_low = str(fn).lower()
            if sub_str and all(ch in " \t\r\n" for ch in sub_str):
                _any_installed_font_path(sr)
            elif fn_low.startswith("myriadpro") and sub_str and not any(ch.isalnum() for ch in sub_str):
                _any_installed_font_path(sr)
            else:
                raise


def _layer_text_and_ranges(layer: dict):
    reps = layer.get("replacements") or []
    text = (layer["new_text"] if layer.get("new_text") is not None
            else apply_replacements(layer["original_text"], reps))
    sr = adjust_ranges([{"from": r["start"], "to": r["end"], **r}
                        for r in layer["style_runs"]], reps, clamp_crossings=True)
    pr = adjust_ranges([{"from": r["start"], "to": r["end"], **r}
                        for r in layer["paragraph_runs"]], reps, clamp_crossings=True)
    return text, sr, pr


def _layer_box_width(layer: dict, scale: float, size_ratio: float) -> float:
    bb = layer.get("bbox") or {}
    box_w = (float(bb["right"]) - float(bb["left"])
             if bb.get("right") is not None and bb.get("left") is not None else 0.0)
    box_bounds = layer.get("box_bounds")
    if (layer.get("shape_type") == 1 and isinstance(box_bounds, (list, tuple))
            and len(box_bounds) >= 4):
        box_w = max(box_w, abs(float(box_bounds[2]) - float(box_bounds[0]))
                    * scale * size_ratio)
    return max(0.0, box_w)


def _contain_fitted_ink(rendered: list, bb: dict) -> None:
    left, right = float(bb["left"]), float(bb["right"])
    if right <= left:
        return
    for line in rendered:
        mask = line["mask"]
        cols = np.flatnonzero(mask.any(axis=0))
        if cols.size:
            origin = int(round(line["x_pen"])) - line["pad_x"]
            ink_left, ink_right = origin + int(cols[0]), origin + int(cols[-1]) + 1
            if ink_right - ink_left <= right - left:
                if ink_left < left:
                    line["x_pen"] += left - ink_left
                elif ink_right > right:
                    line["x_pen"] -= ink_right - right
        origin = int(round(line["x_pen"])) - line["pad_x"]
        width = mask.shape[1]
        start = max(0, min(width, int(np.ceil(left)) - origin))
        end = max(start, min(width, int(np.ceil(right)) - origin))
        if start == 0 and end == width:
            continue
        clipped = []
        for fill, seg in line["segments"]:
            part = seg.copy()
            part[:, :start] = 0
            part[:, end:] = 0
            clipped.append((fill, part))
        line["segments"] = clipped
        if len(clipped) == 1:
            line["mask"] = clipped[0][1]
        else:
            full = mask.copy()
            full[:, :start] = 0
            full[:, end:] = 0
            line["mask"] = full


def render_layer(arr: np.ndarray, layer: dict, size_ratio: float = 1.0,
                  ascii_arrow: bool = False,
                  shrink_to_fit: bool = False) -> list:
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
    text, sr, pr = _layer_text_and_ranges(layer)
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
    rendered_lines = cal.get("rendered_lines")
    deltas = cal.get("baseline_deltas")
    box_w = _layer_box_width(layer, scale, size_ratio)
    clip_w = 0.0
    if bb.get("right") is not None and bb.get("left") is not None:
        clip_w = max(0.0, float(bb["right"]) - float(bb["left"]))
    allow_wrap = layer.get("shape_type") != 0
    fit_ratio, vlines = _fit_layer_visual_lines(
        lines, offsets, sr, pr, scale, size_ratio, box_w,
        wrap=allow_wrap,
        edited=text != layer["original_text"],
        rendered_lines=rendered_lines,
        original_text=layer["original_text"],
        clip_w=clip_w,
        shrink_to_fit=shrink_to_fit,
    )
    effective_size_ratio = size_ratio * fit_ratio
    if not vlines:
        return []
    first = vlines[0]
    first_run = _run_at(sr, first["ls"])
    first_size = float(first_run["font_size"]) * size_ratio * scale
    first_dy = cal.get("first_baseline_dy")
    if first_dy is None:
        first_dy = _fallback_first_dy([lines[first["line"]]],
                                      [offsets[first["line"]]], 0, sr, pr,
                                      scale, size_ratio, first_size, ty, bb,
                                      leading_empty=first["line"] > 0)
    y0 = ty + float(first_dy)
    baselines = _assign_baselines(vlines, sr, y0, scale, size_ratio, deltas,
                                  lines=lines, offsets=offsets, bbox=bb, pr=pr)
    line_dx = cal.get("line_dx_offsets") or {}
    line_dy = cal.get("line_dy_offsets") or {}
    if line_dy:
        baselines = [
            b + float(line_dy.get(vlines[i]["line"], line_dy.get(str(vlines[i]["line"]), 0)) or 0)
            for i, b in enumerate(baselines)
        ]

    # Lineas fuera de la caja (o sobrantes bajo el bbox) que Photoshop recorta:
    # no se dibujan, aunque la calibracion traiga rendered_lines/deltas.
    bottom_limits = []
    if (bb.get("bottom") is not None and bb.get("top") is not None
            and float(bb["bottom"]) > float(bb["top"])):
        bottom_limits.append(float(bb["bottom"]))
    box_bounds = layer.get("box_bounds")
    if (layer.get("shape_type") == 1 and isinstance(box_bounds, (list, tuple))
            and len(box_bounds) >= 4):
        bottom_limits.append(
            ty + abs(float(box_bounds[3]) - float(box_bounds[1])) * scale * size_ratio)
    clip_to_box = bool(rendered_lines) or layer.get("shape_type") == 1
    if bottom_limits and (clip_to_box or len(vlines) >= 3):
        limit = min(bottom_limits)
        keep = [k for k, v in enumerate(vlines)
                if baselines[k] <= limit + 0.35 * v["max_size"]]
        if keep:
            vlines = [vlines[k] for k in keep]
            baselines = [baselines[k] for k in keep]

    sc = _shadow_params(layer, cal)
    st = _stroke_params(layer, effective_size_ratio)
    plan_key = None
    if deltas and fit_ratio == 1.0 and sc is None and st is None:
        plan_key = (
            text, _layout_runs_key(sr, pr), round(float(scale), 6),
            round(float(effective_size_ratio), 6),
            tuple(float(d) for d in deltas),
            tuple(sorted((int(k), float(v)) for k, v in line_dx.items())),
            tuple(sorted((int(k), float(v)) for k, v in line_dy.items())),
            cal.get("anchor"), rendered_lines,
            float(bb["right"]) - float(bb["left"]),
            float(bb["bottom"]) - float(bb["top"]),
        )
    cached_plan = None
    if plan_key is not None:
        with _EXPORT_LOCK:
            cached_plan = _RENDER_PLAN_CACHE.get(plan_key)
    if cached_plan is not None:
        first_vline = vlines[0]
        chars, adv, _max_size, just = _line_layout(
            first_vline["text"], first_vline["ls"], sr, pr, scale, effective_size_ratio)
        anchor = cal.get("anchor") or just
        if anchor == "center":
            dx = float(cal.get("center_dx", (bb["left"] + bb["right"]) / 2.0 - tx))
            origin_x = tx + dx - adv / 2.0
        elif anchor == "right":
            dx = float(cal.get("right_dx", bb["right"] - tx))
            origin_x = tx + dx - adv
        else:
            origin_x = tx + float(cal.get("left_dx", 0.0))
        li = first_vline["line"]
        origin_x += float(line_dx.get(li, line_dx.get(str(li), 0)) or 0)
        origin_y = baselines[0]
        rendered = [dict(record, x_pen=origin_x + rel_x, y=origin_y + rel_y)
                    for rel_x, rel_y, record in cached_plan]
    else:
        rendered = []
        for idx, vline in enumerate(vlines):
            v_ratio = size_ratio * float(vline.get("fit") or 1.0)
            chars, adv, max_size, just = _line_layout(
                vline["text"], vline["ls"], sr, pr, scale, v_ratio)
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
            if line_dx:
                li = vline["line"]
                x_pen += float(line_dx.get(li, line_dx.get(str(li), 0)) or 0)
            rendered.append({"i": idx, "ls": vline["ls"], "mask": mask,
                             "segments": segments, "x_pen": x_pen, "y": baselines[idx],
                             "baseline_y": baseline_y, "pad_x": pad_x,
                             "boxes": boxes, "chars": chars})
        if fit_ratio < 1.0:
            # Solo se reposicionan/recortan las lineas realmente encogidas: una
            # linea intacta que ya desbordaba el bbox no debe perder tinta.
            _contain_fitted_ink(
                [r for r in rendered
                 if float(vlines[r["i"]].get("fit") or 1.0) < 1.0], bb)
        if plan_key is not None:
            origin_x = rendered[0]["x_pen"]
            origin_y = rendered[0]["y"]
            cached_plan = tuple(
                (record["x_pen"] - origin_x, record["y"] - origin_y, record)
                for record in rendered
            )
            with _EXPORT_LOCK:
                if len(_RENDER_PLAN_CACHE) >= _RENDER_PLAN_MAX:
                    _RENDER_PLAN_CACHE.pop(next(iter(_RENDER_PLAN_CACHE)))
                _RENDER_PLAN_CACHE[plan_key] = cached_plan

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
            # La etiqueta es solo revision: si 'old' viene ausente, se rotula
            # solo el texto nuevo en vez de abortar el render ya pintado.
            old_text = rep.get("old")
            if old_text is None:
                label = "%s%s" % (prefix, rep.get("new", ""))
            else:
                label = "%s%s%s%s%s" % (prefix, old_text, arrow, prefix,
                                        rep.get("new", ""))
            regions.append({"box": box,
                            "label": label,
                            "slot_key": rep.get("slot_key")})

    dirty_list = getattr(_RENDER_DIRTY_TLS, "rects", None) \
        if getattr(_RENDER_DIRTY_TLS, "target_arr", None) is arr else None

    if sc is not None or st is not None:
        m = _shadow_layer_margin(layer)
        if st is not None:
            m = max(m, int(np.ceil(st["size_px"])) + 4)
        t0, t1 = max(0, bb["top"] - m), min(arr.shape[0], bb["bottom"] + m)
        l0, l1 = max(0, bb["left"] - m), min(arr.shape[1], bb["right"] + m)
        if rendered and fit_ratio == 1.0:
            # Sin encoger, la tinta puede salir del bbox viejo: la región de
            # sombra/trazo (y su dirty-rect) debe cubrir la caja expandida.
            ix0 = min(int(round(r["x_pen"])) - r["pad_x"] for r in rendered)
            ix1 = max(int(round(r["x_pen"])) - r["pad_x"] + r["mask"].shape[1]
                      for r in rendered)
            iy0 = min(int(round(r["y"])) - r["baseline_y"] for r in rendered)
            iy1 = max(int(round(r["y"])) - r["baseline_y"] + r["mask"].shape[0]
                      for r in rendered)
            l0, l1 = min(l0, max(0, ix0 - m)), max(l1, min(arr.shape[1], ix1 + m))
            t0, t1 = min(t0, max(0, iy0 - m)), max(t1, min(arr.shape[0], iy1 + m))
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
            region = arr[t0:t1, l0:l1]
            if sc is not None:
                k = max(1, int(round(sc["spread_px"])))
                kern = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * k + 1, 2 * k + 1))
                spread = cv2.dilate((alpha * 255).astype(np.uint8), kern).astype(np.float64) / 255.0
                a = sc["opacity"] * cv2.GaussianBlur(spread, (0, 0), sc["sigma_px"])
                sdx = float(sc.get("dx", 0.0) or 0.0)
                sdy = float(sc.get("dy", 0.0) or 0.0)
                if abs(sdx) > 1e-3 or abs(sdy) > 1e-3:
                    shift_m = np.float32([[1, 0, sdx], [0, 1, sdy]])
                    a = cv2.warpAffine(a, shift_m, (a.shape[1], a.shape[0]),
                                       borderMode=cv2.BORDER_CONSTANT,
                                       borderValue=0.0)
                if fit_ratio < 1.0:
                    cx0 = max(0, int(np.ceil(bb["left"])) - l0)
                    cx1 = max(cx0, min(a.shape[1], int(np.ceil(bb["right"])) - l0))
                    a[:, :cx0] = 0
                    a[:, cx1:] = 0
                reg = region.astype(np.float64)
                shadow_color = _adapt_color_for_arr(sc["color_cmyk"], region.shape[2])
                if sc["blend"] == "multiply":
                    if region.shape[2] == 4:
                        # CMYK: 0=papel blanco, 255=100% tinta; Multiply = screen
                        # en espacio de tinta (si no, la sombra desaparece en
                        # papel blanco y borra C/M/Y a blanco sobre color).
                        blended = 255.0 - (255.0 - reg) * (255.0 - shadow_color) / 255.0
                    else:
                        blended = reg * (shadow_color / 255.0)
                else:
                    blended = np.broadcast_to(shadow_color, reg.shape)
                region[:] = np.clip(reg * (1 - a[..., None]) + blended * a[..., None],
                                    0, 255).astype(np.uint8)
            if st is not None:
                # Distancia euclidiana exacta con supersampling 2x: borde circular
                # liso y antialiased, sin dientes de sierra del dilate MORPH_ELLIPSE.
                ah, aw = alpha.shape
                a2 = cv2.resize(alpha.astype(np.float32), (aw * 2, ah * 2),
                                interpolation=cv2.INTER_LINEAR)
                fg2 = (a2 >= 0.45).astype(np.uint8)
                dist2 = cv2.distanceTransform(1 - fg2, cv2.DIST_L2,
                                              cv2.DIST_MASK_PRECISE)
                r2 = max(0.5, float(st["size_px"]) * 2.0)
                stroke2 = np.maximum(np.clip(r2 + 0.5 - dist2, 0.0, 1.0), a2)
                stroke = cv2.resize(stroke2, (aw, ah),
                                    interpolation=cv2.INTER_AREA).astype(np.float64)
                if fit_ratio < 1.0:
                    cx0 = max(0, int(np.ceil(bb["left"])) - l0)
                    cx1 = max(cx0, min(stroke.shape[1], int(np.ceil(bb["right"])) - l0))
                    stroke[:, :cx0] = 0
                    stroke[:, cx1:] = 0
                reg = region.astype(np.float64)
                stroke_color = _adapt_color_for_arr(st["color_cmyk"], region.shape[2])
                sa = st["opacity"] * stroke
                region[:] = np.clip(reg * (1 - sa[..., None])
                                    + stroke_color * sa[..., None],
                                    0, 255).astype(np.uint8)
            for r in rendered:
                x0 = int(round(r["x_pen"])) - r["pad_x"] - l0
                y0 = int(round(r["y"])) - r["baseline_y"] - t0
                for fill, seg in r["segments"]:
                    tb = _seg_bbox(seg)
                    if tb is None:
                        continue
                    r0, r1, c0, c1 = tb
                    ink = _adapt_color_for_arr(fill, region.shape[2])
                    SR._paste_alpha(region, seg[r0:r1, c0:c1], x0 + c0, y0 + r0, ink)
            if dirty_list is not None:
                dirty_list.append((t0, t1, l0, l1))
            return regions

    H_arr, W_arr = arr.shape[:2]
    for r in rendered:
        x0 = int(round(r["x_pen"])) - r["pad_x"]
        y0 = int(round(r["y"])) - r["baseline_y"]
        for fill, seg in r["segments"]:
            tb = _seg_bbox(seg)
            if tb is None:
                continue
            r0, r1, c0, c1 = tb
            px0, py0 = x0 + c0, y0 + r0
            sub_seg = seg[r0:r1, c0:c1]
            SR._paste_alpha(arr, sub_seg, px0, py0,
                            _adapt_color_for_arr(fill, arr.shape[2]))
            if dirty_list is not None:
                sh, sw = sub_seg.shape
                sy0, sx0 = max(0, py0), max(0, px0)
                sy1, sx1 = min(H_arr, py0 + sh), min(W_arr, px0 + sw)
                if sy1 > sy0 and sx1 > sx0:
                    dirty_list.append((sy0, sy1, sx0, sx1))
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


def _compress_pdf_page_stream(arr: np.ndarray) -> bytes:
    return zlib.compress(np.ascontiguousarray(arr), 1)


def _merge_dirty_boxes(rects: list[tuple[int, int, int, int]],
                       h: int, w: int, pad: int = 16) -> list[tuple[int, int, int, int]]:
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


def _atomic_write_bytes(path: str, data: bytes) -> str:
    """Escribe a temporal en la misma carpeta y hace os.replace (AGENTS.md 5)."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".autocarta_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def _atomic_save_image(im: Image.Image, path: str, **save_kwargs) -> str:
    fmt = save_kwargs.pop("format", None) or Image.registered_extensions().get(
        os.path.splitext(path)[1].lower())
    buf = io.BytesIO()
    im.save(buf, format=fmt, **save_kwargs)
    return _atomic_write_bytes(path, buf.getvalue())


_MM_TO_PT = 72.0 / 25.4
_PDF_SLUG_MM = 10.0  # margen blanco extra fuera del BleedBox cuando hay marcas


def normalize_pdf_options(pdf_options: dict | None) -> dict:
    """Opciones de preimprenta saneadas (nunca lanza: valores raros -> default)."""
    raw = dict(pdf_options or {})
    try:
        bleed_mm = float(raw.get("bleed_mm") or 0.0)
    except (TypeError, ValueError):
        bleed_mm = 0.0
    bleed_mm = min(15.0, max(0.0, bleed_mm))
    mode = str(raw.get("bleed_mode") or "extend").strip().lower()
    comp = str(raw.get("compression") or "flate").strip().lower()
    return {"bleed_mm": bleed_mm,
            "bleed_mode": mode if mode in ("extend", "included") else "extend",
            "crop_marks": bool(raw.get("crop_marks")),
            "registration_marks": bool(raw.get("registration_marks")),
            "page_info": bool(raw.get("page_info")),
            "compression": comp if comp in ("flate", "jpeg") else "flate"}


def _pdf_box_str(box) -> str:
    return "%.4f %.4f %.4f %.4f" % tuple(box)


def _pdf_escape(text) -> str:
    s = str(text).encode("latin-1", "replace").decode("latin-1")
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf_page_layout(arr: np.ndarray, dpi: float, opt: dict) -> dict:
    """Cajas PDF (pt) y rect de la imagen CMYK para una pagina."""
    h, w = arr.shape[:2]
    art_w, art_h = w * 72.0 / dpi, h * 72.0 / dpi
    bleed_pt = opt["bleed_mm"] * _MM_TO_PT
    has_marks = opt["crop_marks"] or opt["registration_marks"] or opt["page_info"]
    slug = _PDF_SLUG_MM * _MM_TO_PT if has_marks else 0.0
    if opt["bleed_mode"] == "included":
        # el arte ya trae el sangrado: el TrimBox se recorta hacia dentro
        bleed_pt = max(0.0, min(bleed_pt, (art_w - 10.0) / 2.0, (art_h - 10.0) / 2.0))
        img = arr
        media_w, media_h = art_w + 2 * slug, art_h + 2 * slug
        bleed = [slug, slug, slug + art_w, slug + art_h]
        trim = [slug + bleed_pt, slug + bleed_pt,
                slug + art_w - bleed_pt, slug + art_h - bleed_pt]
        place = [slug, slug, art_w, art_h]
    else:
        bleed_px = int(opt["bleed_mm"] * dpi / 25.4 + 0.5) if bleed_pt > 0 else 0
        img = (np.pad(arr, ((bleed_px, bleed_px), (bleed_px, bleed_px), (0, 0)),
                      mode="edge") if bleed_px > 0 else arr)
        media_w = art_w + 2 * bleed_pt + 2 * slug
        media_h = art_h + 2 * bleed_pt + 2 * slug
        trim = [bleed_pt + slug, bleed_pt + slug,
                bleed_pt + slug + art_w, bleed_pt + slug + art_h]
        bleed = [slug, slug, slug + art_w + 2 * bleed_pt, slug + art_h + 2 * bleed_pt]
        place = [slug, slug, art_w + 2 * bleed_pt, art_h + 2 * bleed_pt]
    return {"arr": img, "art_w": art_w, "art_h": art_h,
            "bleed_pt": bleed_pt, "slug_pt": slug,
            "media": (media_w, media_h), "trim": trim,
            "bleed": bleed, "place": place}


def _pdf_crop_mark_ops(trim: list, bleed_pt: float) -> list:
    """8 lineas de corte (0.25 pt) que apuntan a las esquinas del TrimBox."""
    x0, y0, x1, y1 = trim
    off = max(bleed_pt + 2.0 * _MM_TO_PT, 3.0 * _MM_TO_PT)
    ln = 6.0 * _MM_TO_PT
    ops = ["1 1 1 1 K 0.25 w 0 J"]
    for cx, hdir in ((x0, -1.0), (x1, 1.0)):
        for cy, vdir in ((y0, -1.0), (y1, 1.0)):
            ops.append("%.4f %.4f m %.4f %.4f l S"
                       % (cx + hdir * off, cy, cx + hdir * (off + ln), cy))
            ops.append("%.4f %.4f m %.4f %.4f l S"
                       % (cx, cy + vdir * off, cx, cy + vdir * (off + ln)))
    return ops


def _pdf_registration_ops(media: tuple, bleed: list) -> list:
    """4 dianas de registro (cruz 10 pt + circulo r=3 pt) en los margenes."""
    mw, mh = media
    bx0, by0, bx1, by1 = bleed
    k, r, arm = 0.5522847498, 3.0, 5.0
    centers = [(mw / 2.0, (by1 + mh) / 2.0), (mw / 2.0, by0 / 2.0),
               (bx0 / 2.0, mh / 2.0), ((bx1 + mw) / 2.0, mh / 2.0)]
    ops = ["1 1 1 1 K 0.25 w"]
    for cx, cy in centers:
        c = r * k
        ops.append("%.4f %.4f m %.4f %.4f l S" % (cx - arm, cy, cx + arm, cy))
        ops.append("%.4f %.4f m %.4f %.4f l S" % (cx, cy - arm, cx, cy + arm))
        ops.append(("%.4f %.4f m %.4f %.4f %.4f %.4f %.4f %.4f c "
                    "%.4f %.4f %.4f %.4f %.4f %.4f c "
                    "%.4f %.4f %.4f %.4f %.4f %.4f c "
                    "%.4f %.4f %.4f %.4f %.4f %.4f c S")
                   % (cx + r, cy,
                      cx + r, cy + c, cx + c, cy + r, cx, cy + r,
                      cx - c, cy + r, cx - r, cy + c, cx - r, cy,
                      cx - r, cy - c, cx - c, cy - r, cx, cy - r,
                      cx + c, cy - r, cx + r, cy - c, cx + r, cy))
    return ops


def _pdf_page_content(lay: dict, opt: dict, label: str,
                      page_no: int, total: int, icc_label: str) -> bytes:
    """Content stream: imagen + marcas vectoriales en negro de registro."""
    px, py, pwid, phei = lay["place"]
    ops = ["q %.4f 0 0 %.4f %.4f %.4f cm /Im0 Do Q" % (pwid, phei, px, py)]
    if opt["crop_marks"]:
        ops.extend(_pdf_crop_mark_ops(lay["trim"], lay["bleed_pt"]))
    if opt["registration_marks"]:
        ops.extend(_pdf_registration_ops(lay["media"], lay["bleed"]))
    if opt["page_info"]:
        trim_w_mm = (lay["trim"][2] - lay["trim"][0]) / _MM_TO_PT
        trim_h_mm = (lay["trim"][3] - lay["trim"][1]) / _MM_TO_PT
        text = "%s | Pag %d/%d | %s | %.1fx%.1f mm" % (
            label or "AutoCarta", page_no, total, icc_label or "CMYK", trim_w_mm, trim_h_mm)
        ops.append("BT /F1 6 Tf 1 1 1 1 k %.4f 4.0000 Td (%s) Tj ET"
                   % (lay["trim"][0] + 10.0, _pdf_escape(text)))
    return "\n".join(ops).encode("latin-1")


def _pdf_image_stream(arr: np.ndarray, opt: dict) -> bytes:
    if opt["compression"] == "jpeg":
        buf = io.BytesIO()
        Image.fromarray(np.ascontiguousarray(arr), mode="CMYK").save(
            buf, format="JPEG", quality=95, subsampling=0)
        return buf.getvalue()
    return _compress_pdf_page_stream(arr)


def build_cmyk_pdf(path: str, pages: list, iccs: list,
                   streams: list | None = None,
                   pdf_options: dict | None = None,
                   doc_title: str = "") -> dict:
    """PDF multi-pagina CMYK /ICCBased /N 4 con ICC compartido (sin duplicar).

    ``pages``: [(arr_cmyk_uint8, dpi)], ``iccs``: bytes ICC por pagina (se
    deduplican: perfiles identicos comparten un unico objeto stream).
    ``streams``: streams Flate ya comprimidos (reutilizacion entre PDFs).
    ``pdf_options``: sangrado, marcas de corte/registro, slug y compresion;
    ``None`` = PDF simple (MediaBox == BleedBox == TrimBox).
    """
    n = len(pages)
    if n == 0 or len(iccs) != n:
        raise ValueError("paginas/perfiles ICC invalidos")
    opt = normalize_pdf_options(pdf_options)
    layouts = [_pdf_page_layout(arr, float(dpi), opt) for arr, dpi in pages]
    icc_ids: dict = {}
    icc_objs: list = []
    for icc in iccs:
        if icc not in icc_ids:
            icc_ids[icc] = 3 + 3 * n + len(icc_objs)
            icc_objs.append(icc)
    next_id = 3 + 3 * n + len(icc_objs)
    font_id = None
    if opt["page_info"]:
        font_id = next_id
        next_id += 1
    info_id = next_id

    kids = " ".join("%d 0 R" % (3 + 3 * i) for i in range(n))
    catalog = ("<< /Type /Catalog /Pages 2 0 R /OutputIntents [<< /Type /OutputIntent "
               "/S /GTS_PDFX /OutputConditionIdentifier (%s) "
               "/RegistryName (http://www.color.org) /DestOutputProfile %d 0 R >>] >>"
               % (_pdf_escape(icc_profiles.icc_name(icc_objs[0]) or "CMYK"),
                  icc_ids[icc_objs[0]])).encode("latin-1")
    objs = [catalog,
            ("<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, n)).encode("ascii")]

    # streams: solo se reutiliza Flate cuando la imagen no cambio de tamano
    out_streams: list = [None] * n
    todo: list = []
    for i, lay in enumerate(layouts):
        if (opt["compression"] == "flate" and streams is not None
                and i < len(streams) and streams[i] is not None
                and lay["arr"] is pages[i][0]):
            out_streams[i] = streams[i]
        else:
            todo.append(i)
    if len(todo) > 1 and _EXPORT_WORKERS > 1:
        comp_map = dict(zip(todo, _EXPORT_POOL.map(
            lambda idx: _pdf_image_stream(layouts[idx]["arr"], opt), todo)))
        for idx, data in comp_map.items():
            out_streams[idx] = data
    else:
        for idx in todo:
            out_streams[idx] = _pdf_image_stream(layouts[idx]["arr"], opt)

    infos = []
    for i, lay in enumerate(layouts):
        ph, pw = lay["arr"].shape[:2]
        media_w, media_h = lay["media"]
        img_id, cont_id = 4 + 3 * i, 5 + 3 * i
        res = "<< /XObject << /Im0 %d 0 R >>" % img_id
        if font_id is not None:
            res += " /Font << /F1 %d 0 R >>" % font_id
        res += " >>"
        objs.append(("<< /Type /Page /Parent 2 0 R "
                     "/MediaBox [0 0 %.4f %.4f] /CropBox [0 0 %.4f %.4f] "
                     "/BleedBox [%s] /TrimBox [%s] "
                     "/Resources %s /Contents %d 0 R >>"
                     % (media_w, media_h, media_w, media_h,
                        _pdf_box_str(lay["bleed"]), _pdf_box_str(lay["trim"]),
                        res, cont_id)).encode("ascii"))
        stream = out_streams[i]
        if opt["compression"] == "jpeg":
            # Pillow escribe CMYK JPEG invertido (convencion Adobe): /Decode lo endereza
            objs.append(("<< /Type /XObject /Subtype /Image /Width %d /Height %d "
                         "/ColorSpace [/ICCBased %d 0 R] /BitsPerComponent 8 "
                         "/Filter /DCTDecode /Decode [1 0 1 0 1 0 1 0] "
                         "/Length %d >>\nstream\n"
                         % (pw, ph, icc_ids[iccs[i]], len(stream))).encode("ascii")
                        + stream + b"\nendstream")
        else:
            objs.append(("<< /Type /XObject /Subtype /Image /Width %d /Height %d "
                         "/ColorSpace [/ICCBased %d 0 R] /BitsPerComponent 8 "
                         "/Filter /FlateDecode /Length %d >>\nstream\n"
                         % (pw, ph, icc_ids[iccs[i]], len(stream))).encode("ascii")
                        + stream + b"\nendstream")
        content = _pdf_page_content(lay, opt, doc_title, i + 1, n,
                                    icc_profiles.icc_name(iccs[i]))
        objs.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
        infos.append({"page": i + 1, "width_pt": lay["art_w"], "height_pt": lay["art_h"],
                      "media_width_pt": media_w, "media_height_pt": media_h,
                      "width_px": pw, "height_px": ph, "stream_bytes": len(stream)})
    for icc in icc_objs:
        comp = zlib.compress(icc, 6)
        objs.append(b"<< /N 4 /Alternate /DeviceCMYK /Filter /FlateDecode /Length %d >>\nstream\n"
                    % len(comp) + comp + b"\nendstream")
    if font_id is not None:
        objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
                    b"/Encoding /WinAnsiEncoding >>")
    info_dict = (b"<< /Producer (AutoCarta) /Creator (AutoCarta Prepress)"
                 + (b" /Title (" + _pdf_escape(doc_title).encode("latin-1") + b")"
                    if doc_title else b"") + b" >>")
    objs.append(info_dict)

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
    out.write(("trailer\n<< /Size %d /Root 1 0 R /Info %d 0 R >>\nstartxref\n%d\n%%%%EOF\n"
               % (len(objs) + 1, info_id, xref)).encode("ascii"))
    buf = out.getvalue()
    _atomic_write_bytes(path, buf)
    return {"pages": n, "icc_objects": len(icc_objs), "bytes": len(buf),
            "page_info": infos, "streams": out_streams}


def _apply_demo_watermark(arr: np.ndarray) -> np.ndarray:
    """Marca de agua diagonal ``DEMO · AUTOCARTA`` (nunca rompe la exportacion).

    CMYK (0=papel blanco, 255=tinta): mezcla hacia una tinta magenta/gris
    apagada; RGB: hacia un gris rojizo apagado. Alpha ~28%: visible sobre
    paginas claras y oscuras sin tapar el contenido. Devuelve una copia.
    """
    src = np.asarray(arr)
    if src.size == 0 or src.ndim < 2:
        return np.array(src, copy=True)
    if src.ndim == 2:
        out = np.clip(src, 0, 255).astype(np.uint8, copy=True).reshape(
            src.shape[0], src.shape[1], 1)
        target = np.array([128.0], dtype=np.float32)
    else:
        channels = int(src.shape[-1])
        if channels == 4:
            target = np.array([15.0, 110.0, 0.0, 75.0], dtype=np.float32)
        elif channels == 3:
            target = np.array([190.0, 90.0, 90.0], dtype=np.float32)
        elif channels == 1:
            target = np.array([128.0], dtype=np.float32)
        else:
            return np.array(src, copy=True)
        out = np.clip(src, 0, 255).astype(np.uint8, copy=True)
    h, w = int(out.shape[0]), int(out.shape[1])
    if h == 0 or w == 0:
        return out.reshape(src.shape) if src.ndim == 2 else out
    text = "DEMO \u00b7 AUTOCARTA"
    font_size = int(max(14, min(90, max(24, w // 14))))
    try:
        font = ImageFont.load_default(size=font_size)
    except TypeError:
        font = ImageFont.load_default()
    probe = ImageDraw.Draw(Image.new("L", (1, 1)))
    try:
        bbox = probe.textbbox((0, 0), text, font=font)
    except Exception:
        bbox = probe.textbbox((0, 0), text)
    pad = max(6, font_size // 3)
    tile_w = max(1, int(bbox[2] - bbox[0]) + 2 * pad)
    tile_h = max(1, int(bbox[3] - bbox[1]) + 2 * pad)
    tile = Image.new("L", (tile_w, tile_h), 0)
    ImageDraw.Draw(tile).text(
        (pad - bbox[0], pad - bbox[1]), text, fill=255, font=font)
    rotated = tile.rotate(30, expand=True, fillcolor=0)
    mask = Image.new("L", (w, h), 0)
    mask.paste(rotated, ((w - rotated.width) // 2, (h - rotated.height) // 2), rotated)
    step_x = max(20, rotated.width * 3 // 4)
    step_y = max(20, rotated.height * 3 // 2)
    for yy in range(-rotated.height, h, step_y):
        for xx in range(-rotated.width, w, step_x):
            mask.paste(rotated, (xx, yy), rotated)
    alpha = (np.asarray(mask, dtype=np.float32) / 255.0 * 0.28)[..., None]
    blended = out.astype(np.float32) * (1.0 - alpha) + target * alpha
    result = np.clip(np.rint(blended), 0, 255).astype(np.uint8)
    return result.reshape(src.shape) if src.ndim == 2 else result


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
    force_missing_fonts: bool = False
    temp_background_dirs: list = field(default_factory=list)
    preserve_page_order: bool = False
    write_report_json: bool = True
    pdf_options: dict | None = None
    demo_watermark: bool = False
    # Regla del dueño: el tamaño de letra jamás se reduce por falta de ancho
    # de caja (la caja se expande); solo con shrink_to_fit=True explícito.
    shrink_to_fit: bool = False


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
    # Correcciones de texto (porciones) aplicadas/omitidas: nunca silencio.
    text_fixes_applied: int = 0
    text_fixes_applied_ids: list = field(default_factory=list)
    text_fixes_skipped: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def _same_or_subpath(parent: str, child: str) -> bool:
    from autocarta import safety
    try:
        p = safety.canonical_path(parent)
        c = safety.canonical_path(child)
        return os.path.commonpath([p, c]) == p
    except ValueError:
        return False


def _guard_out_dir(out_dir: str, protected_files: list, protected_dirs: list) -> str:
    from autocarta import safety
    out = os.path.abspath(out_dir)
    if os.path.isfile(out):
        raise ValueError("out_dir apunta a un archivo (maestro?): %s" % out)
    for p in protected_files:
        if p and (safety.is_same_file_or_path(out, p) or _same_or_subpath(out, p)):
            raise ValueError("out_dir contiene un archivo maestro: %s" % p)
    for base in protected_dirs:
        if base and _same_or_subpath(base, out):
            raise ValueError("out_dir dentro del directorio maestro: %s" % base)
    return out


def _ensure_cmyk_icc(raw_icc: bytes | None) -> tuple[bytes, str, bool]:
    """Perfil CMYK garantizado: conserva el real o asume Coated FOGRA39.

    Un ``compiled/`` viejo sin perfil embebido se renderiza con FOGRA39 en vez
    de abortar la página; el llamador reporta ``assumed``.
    """
    if raw_icc and icc_profiles.icc_color_space(raw_icc) == "CMYK":
        return bytes(raw_icc), icc_profiles.icc_name(bytes(raw_icc)), False
    ensure = getattr(icc_profiles, "ensure_cmyk_icc", None)
    if callable(ensure):
        return ensure(raw_icc)
    icc, name = icc_profiles.load_icc_bytes("Coated FOGRA39")
    return icc, name, True


def _cmyk_background_for_export(bg_entry: dict, dst_icc: bytes) -> tuple[dict, bytes]:
    rgb_arr = bg_entry["cmyk"]
    is_rgb = (bg_entry.get("color_mode") == "RGB"
              or (rgb_arr.ndim == 3 and rgb_arr.shape[-1] == 3))
    if not is_rgb:
        return bg_entry, bytes(bg_entry["icc"])
    dst_digest = icc_profiles._profile_digest(dst_icc)
    cmyk_map = bg_entry.setdefault("rgb_to_cmyk_by_dst", {})
    converted = cmyk_map.get(dst_digest)
    if converted is None:
        cmyk_im, cmyk_icc = icc_profiles.rgb_to_cmyk(
            Image.fromarray(rgb_arr, mode="RGB"),
            src_icc=bg_entry.get("icc"), dst_icc=dst_icc,
        )
        converted = (np.asarray(cmyk_im).copy(), bytes(cmyk_icc))
        cmyk_map[dst_digest] = converted
    cmyk_arr, cmyk_icc = converted
    export_entry = dict(bg_entry)
    export_entry.update({
        "cmyk": cmyk_arr,
        "icc": cmyk_icc,
        "icc_digest": icc_profiles._profile_digest(cmyk_icc),
        "icc_name": icc_profiles.icc_name(cmyk_icc),
        "color_mode": "CMYK",
        "cmyk_by_dst": {},
        "srgb_by_dst": {},
    })
    return export_entry, cmyk_icc


def _font_fallback_mode(opts: ExportOptions) -> str:
    """strict: fuentes reales; fallback: solo JPG de revisión; forced: riesgo aceptado."""
    if opts.force_missing_fonts:
        return "forced"
    if opts.allow_font_fallback and not opts.export_print_pdf and not opts.export_flat_tiff:
        return "fallback"
    return "strict"


def export_manifest(manifest: dict | str, out_dir: str,
                    options: ExportOptions | None = None,
                    pdf_options: dict | None = None,
                    doc_title: str = "") -> ExportReport:
    previous = getattr(_FONT_FALLBACK_STATE, "state", None)
    opts = options or ExportOptions()
    _FONT_FALLBACK_STATE.state = {
        "allowed": _font_fallback_mode(opts) != "strict",
        "used": set(),
    }
    try:
        return _export_manifest_impl(manifest, out_dir, options,
                                     pdf_options=pdf_options, doc_title=doc_title)
    finally:
        _FONT_FALLBACK_STATE.state = previous


def _export_manifest_impl(manifest: dict | str, out_dir: str,
                          options: ExportOptions | None = None,
                          pdf_options: dict | None = None,
                          doc_title: str = "") -> ExportReport:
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

    dst_icc = dst_name = dst_digest = None
    if opts.target_icc_profile is not None:
        dst_icc, dst_name = icc_profiles.load_icc_bytes(opts.target_icc_profile)
        dst_digest = icc_profiles._profile_digest(dst_icc)

    files, pdf_pages, pdf_iccs, pdf_streams = [], [], [], []
    pdf_page_entries = []
    regions_by_page: dict = {}
    prices_changed = 0
    icc_source_name = icc_final_name = ""
    icc_assumed_any = False
    low_dpi_values = set()
    page_size = []
    srgb_icc_bytes = icc_profiles.get_srgb_icc_bytes()

    allowed_font_fallback = bool(
        opts.force_missing_fonts
        or (opts.allow_font_fallback and not opts.export_print_pdf and not opts.export_flat_tiff)
    )
    fallback_mode = _font_fallback_mode(opts)

    def _page_identity(page):
        bg_path = page["background"]
        bg_key = page.get("_bg_key")
        in_mem_arr = page.get("_bg_array")
        in_mem_icc = page.get("_bg_icc")
        inline_arr = np.asarray(in_mem_arr) if in_mem_arr is not None else None
        use_in_mem_arr = inline_arr is not None and (
            in_mem_icc is not None or (inline_arr.ndim == 3 and inline_arr.shape[-1] == 3)
        )
        layers = [_norm_layer(L) for L in page.get("layers") or []]
        ratio = float(page.get("size_ratio") or manifest.get("size_ratio") or opts.size_ratio)
        page_dpi = float(page.get("dpi") or 300.0)
        if use_in_mem_arr:
            bg_id = ("mem", id(in_mem_arr),
                     icc_profiles._profile_digest(in_mem_icc) if in_mem_icc else None,
                     page_dpi)
        elif bg_key:
            bg_id = ("key", str(bg_key), page_dpi)
        else:
            st_bg = os.stat(bg_path)
            bg_id = ("file", os.path.abspath(bg_path), st_bg.st_mtime_ns, st_bg.st_size, page_dpi)
        page_cache_key = (
            bg_id,
            json.dumps(layers, sort_keys=True, ensure_ascii=False),
            round(ratio, 6),
            dst_digest,
            bool(opts.ascii_arrow),
            # Una pagina Demo NUNCA comparte cache con una licenciada.
            bool(opts.demo_watermark),
            # Un render con fuente de respaldo (Arial) NUNCA puede compartir entrada
            # de cache con un export estricto de imprenta: se etiqueta el modo al final.
            fallback_mode,
        )
        return (page_cache_key, bg_path, bg_key, in_mem_arr, in_mem_icc,
                inline_arr, use_in_mem_arr, layers, ratio)

    def _prepare_page(idx, page, identity):
        previous_fallback = getattr(_FONT_FALLBACK_STATE, "state", None)
        _FONT_FALLBACK_STATE.state = {"allowed": allowed_font_fallback, "used": set()}
        page_stages = {k: 0.0 for k in stages}
        icc_assumed_page = False

        def page_tick(key, t0):
            page_stages[key] = round(page_stages[key] + time.perf_counter() - t0, 3)

        try:
            num = _page_number(page, idx)
            tag = "%s_Pag_%02d" % (slug, num)
            (page_cache_key, bg_path, bg_key, in_mem_arr, in_mem_icc,
             inline_arr, use_in_mem_arr, layers, ratio) = identity
            p_entry = _get_rendered_page_cache(page_cache_key)

            if p_entry is not None:
                if not allowed_font_fallback:
                    # Preflight estricto: ni siquiera una página cacheada sale a
                    # imprenta sin confirmar que TODAS sus fuentes existen.
                    for L in layers:
                        _validate_layer_fonts(L)
                arr_final = p_entry["arr_final"]
                icc_final = p_entry["icc_final"]
                icc_source_name = p_entry["icc_source_name"]
                regions = p_entry["regions"]
                changed = p_entry["changed"]
                dpi = p_entry["dpi"]
                w, h = p_entry["w"], p_entry["h"]
                bg_entry = p_entry["bg_entry"]
                merged_dirty = p_entry["merged_dirty"]
                icc_assumed_page = bool(p_entry.get("icc_assumed"))
                if p_entry.get("used_fonts"):
                    _font_fallback_state().setdefault("used", set()).update(p_entry["used_fonts"])
            else:
                t = time.perf_counter()
                bg_entry = None
                if use_in_mem_arr:
                    dpi = float(page.get("dpi") or 300.0)
                    rgb_arr = inline_arr
                    if rgb_arr.ndim == 3 and rgb_arr.shape[-1] == 3:
                        icc_source_name = (icc_profiles.icc_name(in_mem_icc) if in_mem_icc
                                           else icc_profiles.icc_name(srgb_icc_bytes))
                        rgb_dst_icc = dst_icc
                        if rgb_dst_icc is None:
                            rgb_dst_icc, _ = icc_profiles.load_icc_bytes("Coated FOGRA39")
                        cmyk_im, src_icc = icc_profiles.rgb_to_cmyk(
                            Image.fromarray(rgb_arr, mode="RGB"),
                            src_icc=in_mem_icc, dst_icc=rgb_dst_icc,
                        )
                        base_bg_arr = np.asarray(cmyk_im).copy()
                        bg_entry = {
                            "cmyk": base_bg_arr, "icc": src_icc,
                            "icc_name": icc_profiles.icc_name(src_icc), "dpi": dpi,
                            "color_mode": "CMYK", "cmyk_by_dst": {}, "srgb_by_dst": {},
                        }
                    else:
                        if not in_mem_icc:
                            src_icc, icc_src_name, icc_assumed_page = _ensure_cmyk_icc(None)
                            icc_source_name = icc_src_name
                        else:
                            src_icc = bytes(in_mem_icc)
                            icc_source_name = icc_profiles.icc_name(src_icc)
                        bg_entry = icc_profiles.register_memory_background(
                            "inline_%d_%d" % (id(in_mem_arr), len(src_icc)),
                            None, rgb_arr.copy(), src_icc, dpi, icc_source_name,
                        )
                else:
                    bg_entry = icc_profiles.get_memory_background(bg_key, bg_path)
                    if bg_entry is None:
                        with Image.open(bg_path) as bg_im:
                            bg_mode = bg_im.mode
                            raw_icc = bg_im.info.get("icc_profile")
                            dpi = float(page.get("dpi") or (bg_im.info.get("dpi") or (300.0,))[0])
                            if bg_mode == "CMYK":
                                if not raw_icc:
                                    raw_icc, icc_src_name, icc_assumed_page = \
                                        _ensure_cmyk_icc(None)
                                    icc_source_name = icc_src_name
                                src_icc = bytes(raw_icc)
                                raw_bg_arr = np.asarray(bg_im).copy()
                                color_mode = "CMYK"
                            else:
                                if bg_mode in ("RGBA", "LA", "PA"):
                                    rgb_im = Image.alpha_composite(
                                        Image.new("RGBA", bg_im.size, (255, 255, 255)),
                                        bg_im.convert("RGBA"),
                                    ).convert("RGB")
                                else:
                                    rgb_im = bg_im.convert("RGB")
                                raw_bg_arr = np.asarray(rgb_im).copy()
                                src_icc = bytes(raw_icc) if raw_icc else srgb_icc_bytes
                                color_mode = "RGB"
                        icc_source_name = icc_profiles.icc_name(src_icc)
                        eff_key = str(bg_key or ("%s|%d|%d" % (
                            os.path.abspath(bg_path), os.stat(bg_path).st_mtime_ns, os.stat(bg_path).st_size)))
                        bg_entry = icc_profiles.register_memory_background(
                            eff_key, bg_path, raw_bg_arr, src_icc, dpi, icc_source_name,
                        )
                        bg_entry["color_mode"] = color_mode
                        if icc_assumed_page:
                            bg_entry["icc_assumed"] = True
                    else:
                        src_icc = bg_entry["icc"]
                        icc_assumed_page = bool(bg_entry.get("icc_assumed"))
                        dpi = float(page.get("dpi") or bg_entry["dpi"] or 300.0)
                        icc_source_name = bg_entry["icc_name"] or icc_profiles.icc_name(src_icc)

                if (bg_entry.get("color_mode") == "RGB"
                        or (bg_entry["cmyk"].ndim == 3 and bg_entry["cmyk"].shape[-1] == 3)):
                    rgb_dst_icc = dst_icc
                    if rgb_dst_icc is None:
                        rgb_dst_icc, _ = icc_profiles.load_icc_bytes("Coated FOGRA39")
                    bg_entry, src_icc = _cmyk_background_for_export(bg_entry, rgb_dst_icc)
                base_bg_arr = bg_entry["cmyk"]
                arr = base_bg_arr.copy()
                h, w = arr.shape[:2]
                page_tick("load_bg_s", t)

                t = time.perf_counter()
                dirty_rects: list[tuple[int, int, int, int]] = []
                if any(L.get("dish_move") for L in layers):
                    bg_cmyk = base_bg_arr
                    for L in layers:
                        dm = L.get("dish_move")
                        if dm:
                            layout = _dish_ink_layout(
                                bg_cmyk, dm["baselines"], float(dm["font_px"]),
                                1.0, float(dm["price_left_px"]),
                                x_right_px=dm.get("price_right_px")
                            )
                            if layout:
                                moved_box = _move_dish_with_price(
                                    arr, bg_cmyk, layout, dm["shifts"],
                                    dm.get("dx_views", dm["dx"]), safe_mode=True
                                )
                                if moved_box is not None:
                                    dirty_rects.append(moved_box)
                regions = []
                changed = 0
                prev_target = getattr(_RENDER_DIRTY_TLS, "target_arr", None)
                prev_rects = getattr(_RENDER_DIRTY_TLS, "rects", None)
                _RENDER_DIRTY_TLS.target_arr = arr
                _RENDER_DIRTY_TLS.rects = dirty_rects
                try:
                    for L in layers:
                        if L.get("composite_inpaint"):
                            has_edits = any(
                                str(r.get("old")) != str(r.get("new"))
                                for r in (L.get("replacements") or [])
                            )
                            if not has_edits and not L.get("dish_move") and not L.get("link_overridden") and not L.get("font_overridden"):
                                _validate_layer_fonts(L)
                                continue
                            if L.get("inpaint_bbox") or L.get("bbox"):
                                inp_box = _inpaint_composite_bbox(arr, L.get("inpaint_bbox") or L["bbox"])
                                if inp_box is not None:
                                    dirty_rects.append(inp_box)
                        lr = float(L.get("size_ratio") or ratio)
                        regions.extend(render_layer(
                            arr, L, lr, ascii_arrow=opts.ascii_arrow,
                            shrink_to_fit=opts.shrink_to_fit))
                        changed += len(L.get("replacements") or [])
                finally:
                    _RENDER_DIRTY_TLS.target_arr = prev_target
                    _RENDER_DIRTY_TLS.rects = prev_rects
                merged_dirty = _merge_dirty_boxes(dirty_rects, h, w)
                page_tick("render_s", t)

                t = time.perf_counter()
                if dst_icc is not None and not icc_profiles.same_profile(src_icc, dst_icc):
                    cmyk_map = bg_entry.setdefault("cmyk_by_dst", {})
                    bg_dst = cmyk_map.get(dst_digest)
                    if bg_dst is None:
                        bg_dst = icc_profiles.convert_cmyk_array(base_bg_arr, src_icc, dst_icc)
                        cmyk_map[dst_digest] = bg_dst
                    arr_final = bg_dst.copy()
                    for y0, y1, x0, x1 in merged_dirty:
                        arr_final[y0:y1, x0:x1] = icc_profiles.convert_cmyk_array(
                            arr[y0:y1, x0:x1], src_icc, dst_icc
                        )
                    icc_final = dst_icc
                else:
                    arr_final, icc_final = arr, (dst_icc if dst_icc is not None else src_icc)
                page_tick("icc_convert_s", t)

                p_entry = {
                    "arr_final": arr_final,
                    "icc_final": icc_final,
                    "icc_source_name": icc_source_name,
                    "regions": regions,
                    "changed": changed,
                    "dpi": dpi,
                    "source_dpi": float(page.get("source_dpi")
                                       or (page.get("background_info") or {}).get("source_dpi")
                                       or dpi),
                    "w": w,
                    "h": h,
                    "bg_entry": bg_entry,
                    "merged_dirty": merged_dirty,
                    "rgb_arr": None,
                    "pdf_stream": None,
                    "used_fonts": tuple(sorted(_font_fallback_state().get("used") or ())),
                    "icc_assumed": bool(icc_assumed_page),
                }
                _put_rendered_page_cache(page_cache_key, p_entry)

            icc_final_name = icc_profiles.icc_name(icc_final)
            rgb_arr = None
            if opts.export_review_jpg or opts.highlight_changes:
                t = time.perf_counter()
                rgb_arr = p_entry.get("rgb_arr")
                if rgb_arr is None:
                    final_digest = icc_profiles._profile_digest(icc_final)
                    srgb_map = bg_entry.setdefault("srgb_by_dst", {})
                    bg_srgb = srgb_map.get(final_digest)
                    if bg_srgb is None:
                        base_cmyk_for_srgb = (
                            bg_entry["cmyk"]
                            if icc_profiles.same_profile(bg_entry["icc"], icc_final)
                            else bg_entry.get("cmyk_by_dst", {}).get(
                                final_digest,
                                icc_profiles.convert_cmyk_array(bg_entry["cmyk"], bg_entry["icc"], icc_final),
                            )
                        )
                        bg_srgb = icc_profiles.cmyk_array_to_srgb_array(base_cmyk_for_srgb, icc_final)
                        srgb_map[final_digest] = bg_srgb
                    rgb_arr = bg_srgb.copy()
                    for y0, y1, x0, x1 in merged_dirty:
                        rgb_arr[y0:y1, x0:x1] = icc_profiles.cmyk_array_to_srgb_array(
                            arr_final[y0:y1, x0:x1], icc_final
                        )
                    p_entry["rgb_arr"] = rgb_arr
                page_tick("export_jpg_s", t)

            return {
                "num": num, "tag": tag, "p_entry": p_entry,
                "arr_final": arr_final, "icc_final": icc_final,
                "icc_source_name": icc_source_name, "icc_final_name": icc_final_name,
                "regions": regions, "changed": changed, "dpi": dpi,
                "w": w, "h": h, "rgb_arr": rgb_arr,
                "used_fonts": set(_font_fallback_state().get("used") or ()),
                "icc_assumed": bool(icc_assumed_page),
                "stages": page_stages,
            }
        finally:
            _FONT_FALLBACK_STATE.state = previous_fallback

    jobs = list(enumerate(pages, start=1))
    identities = {idx: _page_identity(page) for idx, page in jobs}
    unique_jobs = []
    unique_index = {}
    first_idx_by_key = {}
    for job in jobs:
        key = identities[job[0]][0]
        if key not in unique_index:
            unique_index[key] = len(unique_jobs)
            first_idx_by_key[key] = job[0]
            unique_jobs.append(job)
    workers = min(_PAGE_EXPORT_WORKERS, len(unique_jobs))
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers,
                                thread_name_prefix="autocarta-page") as ex:
            prepared_unique = list(ex.map(
                lambda job: _prepare_page(job[0], job[1], identities[job[0]]),
                unique_jobs,
            ))
    else:
        prepared_unique = [
            _prepare_page(job[0], job[1], identities[job[0]]) for job in unique_jobs
        ]
    prepared_pages = []
    for idx, page in jobs:
        key = identities[idx][0]
        prepared = dict(prepared_unique[unique_index[key]])
        prepared["num"] = _page_number(page, idx)
        prepared["tag"] = "%s_Pag_%02d" % (slug, prepared["num"])
        if idx != first_idx_by_key[key]:
            prepared["stages"] = {k: 0.0 for k in stages}
        prepared_pages.append(prepared)

    def _write_page(prepared):
        write_stages = {k: 0.0 for k in stages}
        page_files = []
        region_entry = None
        num = prepared["num"]
        tag = prepared["tag"]
        w, h = prepared["w"], prepared["h"]
        dpi_val = int(round(prepared["dpi"]))

        def write_tick(key, t0):
            write_stages[key] = round(write_stages[key] + time.perf_counter() - t0, 3)

        if opts.export_flat_tiff:
            t = time.perf_counter()
            tiff_arr = (_apply_demo_watermark(prepared["arr_final"])
                        if opts.demo_watermark else prepared["arr_final"])
            final_im = Image.fromarray(tiff_arr, mode="CMYK")
            final_im.info["icc_profile"] = prepared["icc_final"]
            final_im.info["dpi"] = (prepared["dpi"], prepared["dpi"])
            p = os.path.join(out, tag + "_CMYK.tif")
            _atomic_save_image(final_im, p, compression="tiff_lzw",
                               dpi=(prepared["dpi"], prepared["dpi"]),
                               icc_profile=prepared["icc_final"])
            page_files.append({"type": "flat_tiff", "path": p, "page": num,
                               "width_px": w, "height_px": h})
            write_tick("export_tiff_s", t)

        rgb = None
        if opts.export_review_jpg or opts.highlight_changes:
            t = time.perf_counter()
            rgb_src = prepared["rgb_arr"]
            if opts.demo_watermark:
                rgb_src = _apply_demo_watermark(rgb_src)
            rgb = Image.fromarray(rgb_src, mode="RGB")
            rgb.info["icc_profile"] = srgb_icc_bytes
            rgb.info["dpi"] = (prepared["dpi"], prepared["dpi"])
            if opts.export_review_jpg:
                p = os.path.join(out, tag + ".jpg")
                _atomic_save_image(rgb, p, quality=opts.jpg_quality, subsampling=0,
                                   dpi=(dpi_val, dpi_val),
                                   icc_profile=srgb_icc_bytes)
                page_files.append({"type": "review_jpg", "path": p, "page": num,
                                   "width_px": w, "height_px": h})
            write_tick("export_jpg_s", t)

        if opts.highlight_changes:
            t = time.perf_counter()
            hl, drawn = draw_change_highlights(rgb, prepared["regions"])
            p = os.path.join(out, tag + "_cambios.jpg")
            _atomic_save_image(hl, p, quality=opts.jpg_quality, subsampling=0,
                               dpi=(dpi_val, dpi_val),
                               icc_profile=srgb_icc_bytes)
            page_files.append({"type": "changes_jpg", "path": p, "page": num,
                               "width_px": w, "height_px": h})
            region_entry = (str(num), drawn)
            write_tick("highlight_s", t)
        return {"files": page_files, "region": region_entry, "stages": write_stages}

    if (len(prepared_pages) > 1
            and (opts.export_flat_tiff or opts.export_review_jpg or opts.highlight_changes)):
        with ThreadPoolExecutor(max_workers=min(_PAGE_EXPORT_WORKERS, len(prepared_pages)),
                                thread_name_prefix="autocarta-write") as ex:
            written_pages = list(ex.map(_write_page, prepared_pages))
    else:
        written_pages = [_write_page(prepared) for prepared in prepared_pages]

    for prepared, written in zip(prepared_pages, written_pages):
        for key, elapsed in prepared["stages"].items():
            stages[key] = round(stages[key] + elapsed, 3)
        for key, elapsed in written["stages"].items():
            stages[key] = round(stages[key] + elapsed, 3)
        files.extend(written["files"])
        if written["region"] is not None:
            regions_by_page[written["region"][0]] = written["region"][1]
        _font_fallback_state().setdefault("used", set()).update(prepared["used_fonts"])
        num = prepared["num"]
        p_entry = prepared["p_entry"]
        arr_final = prepared["arr_final"]
        icc_final = prepared["icc_final"]
        icc_source_name = prepared["icc_source_name"]
        icc_final_name = prepared["icc_final_name"]
        changed = prepared["changed"]
        dpi = prepared["dpi"]
        w, h = prepared["w"], prepared["h"]
        prices_changed += changed
        page_size.append([w, h])
        icc_assumed_any = icc_assumed_any or bool(prepared.get("icc_assumed"))
        source_dpi = float(prepared.get("source_dpi") or dpi or 300.0)
        if source_dpi < 150.0:
            low_dpi_values.add(source_dpi)

        if opts.export_print_pdf:
            pdf_arr = (_apply_demo_watermark(arr_final)
                       if opts.demo_watermark else arr_final)
            pdf_pages.append((pdf_arr, dpi))
            pdf_iccs.append(icc_final)
            pdf_streams.append(p_entry.get("pdf_stream"))
            pdf_page_entries.append(p_entry)

    if opts.export_print_pdf:
        t = time.perf_counter()
        eff_pdf_options = pdf_options if pdf_options is not None else opts.pdf_options
        eff_doc_title = doc_title or str(manifest.get("doc_title") or slug)
        p = os.path.join(out, slug + "_imprenta_CMYK.pdf")
        info = build_cmyk_pdf(p, pdf_pages, pdf_iccs, streams=pdf_streams,
                              pdf_options=eff_pdf_options,
                              doc_title=eff_doc_title)
        pdf_opt = normalize_pdf_options(eff_pdf_options)
        reusable = (pdf_opt["compression"] == "flate"
                    and not (pdf_opt["bleed_mode"] == "extend" and pdf_opt["bleed_mm"] > 0))
        if reusable:
            for pe, st_bytes in zip(pdf_page_entries, info["streams"]):
                if pe.get("pdf_stream") is None:
                    pe["pdf_stream"] = st_bytes
        files.append({"type": "print_pdf", "path": p, "pages": info["pages"],
                      "icc_objects": info["icc_objects"]})
        if opts.per_page_pdf:
            for j, ((arr, dpi), icc, pi) in enumerate(zip(pdf_pages, pdf_iccs, info["page_info"])):
                pp = os.path.join(out, "%s_Pag_%02d_imprenta_CMYK.pdf" % (slug, pi["page"]))
                build_cmyk_pdf(pp, [(arr, dpi)], [icc], streams=[info["streams"][j]],
                               pdf_options=eff_pdf_options,
                               doc_title=eff_doc_title)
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
    used_fonts = sorted(_font_fallback_state().get("used") or set())
    report_warnings = []
    if used_fonts:
        if opts.force_missing_fonts:
            report_warnings.append(
                "Exportado bajo riesgo del usuario con fuente de respaldo para: %s"
                % ", ".join(used_fonts))
        else:
            report_warnings.append(
                "JPG de revisión generado con fuente de respaldo para: %s"
                % ", ".join(used_fonts))
    if icc_assumed_any:
        report_warnings.append(
            "Fondo sin perfil ICC: se asumió Coated FOGRA39 (ISO 12647-2:2004).")
    if low_dpi_values:
        dpi_text = ", ".join("%g" % v for v in sorted(low_dpi_values))
        report_warnings.append(
            "El archivo original está a %s DPI (baja resolución para imprenta); "
            "revisa el tamaño físico del PDF antes de imprimir." % dpi_text)
    # Fixes omitidos (p. ej. porcion en capa de platillo que no es price_layer):
    # visibles en warnings y en el reporte, para todos los formatos generados.
    tf_skipped = [dict(s) for s in (summary.get("text_fixes_skipped") or [])
                  if isinstance(s, dict)]
    for sf in tf_skipped:
        report_warnings.append(
            "Correccion de texto omitida: id=%s motivo=%s; no se aplico en "
            "ningun formato generado." % (sf.get("id"), sf.get("reason")))
    tf_applied_raw = summary.get("text_fixes_applied", 0)
    tf_applied = (len(tf_applied_raw) if isinstance(tf_applied_raw, list)
                  else int(tf_applied_raw or 0))
    tf_applied_ids = list(summary.get("text_fixes_applied_ids") or [])
    report = ExportReport(
        ok=True, slug=slug, out_dir=out, pages=len(pages), files=files,
        prices_changed=prices_changed, prices_skipped=skipped,
        icc_source=icc_source_name, icc_final=icc_final_name,
        timings=stages, total_s=total, highlight_regions=regions_by_page,
        page_size_px=page_size, warnings=report_warnings,
        text_fixes_applied=tf_applied, text_fixes_applied_ids=tf_applied_ids,
        text_fixes_skipped=tf_skipped)
    if opts.write_report_json:
        payload = json.dumps(report.to_dict(), ensure_ascii=False, indent=1).encode("utf-8")
        _atomic_write_bytes(os.path.join(out, slug + "_export_report.json"), payload)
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


def _scale_manifest_calibration(cal: dict, transform) -> dict:
    """Escala la calibración de ``_MANIFEST_CALIBRATION`` (px de 300 DPI) al
    tamaño real de la capa.

    Un manifiesto compilado desde un render de revisión trae la misma capa con
    ``transform`` escalado (p. ej. 0.338655 a 1000 px de ancho). Sin escalar,
    un interlineado físico de 173 px se aplica como 173 px de capa y los precios
    se abren 3x en vez de moverse lo que pidió el diseñador.
    ``drop_shadow`` no se toca: ya lo escala ``_shadow_params``.
    """
    if not cal:
        return cal
    try:
        tr = transform or (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
        f = float(np.hypot(float(tr[0]), float(tr[1]))) or 1.0
    except (TypeError, ValueError, IndexError):
        return cal
    if abs(f - 1.0) < 0.01:
        return cal
    out = copy.deepcopy(cal)
    for key in ("left_dx", "center_dx", "right_dx", "first_baseline_dy"):
        if out.get(key) is not None:
            out[key] = float(out[key]) * f
    if out.get("baseline_deltas"):
        out["baseline_deltas"] = [float(v) * f for v in out["baseline_deltas"]]
    return out


def _price_layer_geometry(pl: dict, base_ratio: float = 1.0,
                          cal_override: dict | None = None,
                          allow_font_fallback: bool = False,
                          shrink_to_fit: bool = False) -> dict | None:
    """Baselines exactas (px pagina 300 DPI) y tamano de fuente de una capa de precio.

    ``allow_font_fallback`` lo usa SOLO la vista previa (overlays/ligas): la
    geometria debe salir aunque la fuente no este instalada en Windows. El
    estado se restaura en ``finally`` (thread-local) y jamas toca imprenta.
    """
    fb_state = _font_fallback_state() if allow_font_fallback else None
    prev_allowed = fb_state.get("allowed") if fb_state is not None else None
    if fb_state is not None:
        fb_state["allowed"] = True
    try:
        cal = cal_override if cal_override is not None else (pl.get("calibration") or {})
        size_ratio = float(cal.get("size_ratio") or pl.get("size_ratio") or base_ratio)
        layer = _norm_layer(pl)
        text, sr, pr = _layer_text_and_ranges(layer)
        tr = layer["transform"]
        scale = float(np.hypot(tr[0], tr[1])) or 1.0
        ty = float(tr[5])
        bb = layer.get("bbox") or {}
        lines = text.split("\r")
        offsets, ls = [], 0
        for ln in lines:
            offsets.append(ls)
            ls += len(ln) + 1
        rendered_lines = cal.get("rendered_lines")
        deltas = cal.get("baseline_deltas")
        box_w = _layer_box_width(layer, scale, size_ratio)
        clip_w = 0.0
        if bb.get("right") is not None and bb.get("left") is not None:
            clip_w = max(0.0, float(bb["right"]) - float(bb["left"]))
        fit_ratio, vlines = _fit_layer_visual_lines(
            lines, offsets, sr, pr, scale, size_ratio, box_w,
            wrap=layer.get("shape_type") != 0,
            edited=text != layer["original_text"],
            rendered_lines=rendered_lines,
            original_text=layer["original_text"],
            clip_w=clip_w,
            shrink_to_fit=shrink_to_fit,
        )
        if not vlines:
            return None
        first = vlines[0]
        first_run = _run_at(sr, first["ls"])
        first_ratio = float(first.get("fit") or 1.0)
        font_px = float(first_run["font_size"]) * size_ratio * first_ratio * scale
        first_dy = cal.get("first_baseline_dy")
        if first_dy is None:
            first_dy = _fallback_first_dy([lines[first["line"]]],
                                          [offsets[first["line"]]], 0, sr, pr,
                                          scale, size_ratio, font_px, ty, bb,
                                          leading_empty=first["line"] > 0)
        y0 = ty + float(first_dy)
        ys = _assign_baselines(vlines, sr, y0, scale, size_ratio, deltas,
                               lines=lines, offsets=offsets, bbox=bb, pr=pr)
        line_dy = cal.get("line_dy_offsets") or {}
        if line_dy:
            ys = [
                y + float(line_dy.get(vlines[k]["line"], line_dy.get(str(vlines[k]["line"]), 0)) or 0)
                for k, y in enumerate(ys)
            ]
        baselines: dict = {}
        for k, y in enumerate(ys):
            # El primer renglon visual de cada renglon duro es su baseline real.
            baselines.setdefault(vlines[k]["line"], y)
        return {"baselines": baselines,
                "font_px": font_px, "y0": y0, "fit_ratio": fit_ratio}
    except Exception:
        return None
    finally:
        if fb_state is not None:
            fb_state["allowed"] = prev_allowed


def _dish_ink_layout(arr: np.ndarray, baselines: list[float], font_px: float,
                     f: float, price_left_px: float,
                     x_right_px: float | None = None) -> dict | None:
    """Mide tira de tinta por plato y banda X del plato, a la izquierda del precio.

    ``x_right_px`` extiende el bloque hasta el borde derecho del precio para
    mover también la cola de la descripción que corre por debajo de él.
    """
    if not baselines or font_px <= 0:
        return None
    h, w = arr.shape[:2]
    ink = arr.astype(np.float64).mean(axis=2)
    price_left_view = float(price_left_px) * float(f)
    if (x_right_px is not None
            and float(x_right_px) > float(price_left_px)):
        x_limit_view = float(x_right_px) * float(f)
    else:
        x_limit_view = price_left_view - max(3.0, 10.0 * f)
    x_right = int(min(w - 1, max(1, x_limit_view)))
    if x_right < 2:
        return None
    font_view = font_px * f
    # Tinta = cualquier pixel LEJOS del papel, sea mas oscuro (texto negro en
    # papel crema) o mas claro (texto blanco en pagina negra). El modelo viejo
    # `ink > paper + 55` asumia texto siempre mas oscuro y dejaba quietos los
    # platillos blancos de las paginas oscuras.
    band_y0 = int(max(0, round(min(baselines) * f - 1.5 * font_view)))
    band_y1 = int(min(h, round(max(baselines) * f + 2.5 * font_view)))
    band_slice = ink[band_y0:max(band_y0 + 1, band_y1), :x_right]
    paper = float(np.median(band_slice)) if band_slice.size else float(np.median(ink))
    ink_mask = np.abs(ink - paper) > 55.0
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
            return None
        # Zona X del texto: primer bloque de columnas con tinta a la izquierda del
        # precio, para que una foto a la derecha no fabrique bandas falsas.
        col_ink = ink_mask[wy0:max_y, :x_right].sum(axis=0)
        ink_cols = np.nonzero(col_ink > 1)[0]
        if ink_cols.size == 0:
            return None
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
            return None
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
    block0 = min(r[0] for r in rows)
    block1 = max(r[1] for r in rows)
    col_counts = ink_mask[block0:block1, :x_right].sum(axis=0)
    ink_cols = np.nonzero(col_counts > 0)[0]
    if ink_cols.size == 0:
        return None
    x1 = int(ink_cols[-1])
    x0 = int(ink_cols[0])
    for i in range(len(ink_cols) - 1, 0, -1):
        if ink_cols[i] - ink_cols[i - 1] > gap_limit:
            x0 = int(ink_cols[i])
            break
    margin_x = max(3, int(round(0.08 * font_view)))
    return {"rows": rows, "block": (block0, block1), "gap": gap_limit,
            "x0": max(0, x0 - margin_x), "x1": min(x_right, x1 + margin_x)}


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
                          safe_mode: bool = False) -> tuple[int, int, int, int] | None:
    """Borra SOLO las filas de plato movidas y las reestampa con su desplazamiento.

    ``safe_mode`` (producción): recorta cada fila a su propio texto, no toca
    filas con foto/textura y pega únicamente tinta, nunca cajas opacas. El modo
    heredado (tests exactos) pega la tira completa.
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
    moved_indices = [
        k for k in range(len(layout["rows"]))
        if (k < len(int_shifts) and int_shifts[k] != 0) or int_dxs[k] != 0
    ]
    if not moved_indices:
        return None
    rows = layout["rows"]
    row_ends = [x1] * len(rows)
    if safe_mode:
        # La banda X global puede llegar hasta una foto (el hueco entre el texto
        # y la jarra es menor al límite de gap). Se recorta fila por fila y se
        # salta cualquier fila que siga siendo foto.
        y_top = max(0, min(int(r[0]) for r in rows))
        y_bot = min(h, max(int(r[1]) for r in rows))
        lum = arr[y_top:y_bot, x0:x1].astype(np.float32).mean(axis=2)
        # Contraste en AMBOS sentidos: texto oscuro sobre papel claro o texto
        # claro sobre pagina oscura. Solo "mas oscuro que el papel" dejaba
        # filas blancas de paginas negras sin recortar.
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
    strips = [bg_cmyk[y0:y1, x0:x1].copy() for y0, y1 in rows]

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

    # Borrar SOLO las bandas de filas que realmente se movieron para conservar
    # intactos platillos quietos, descripciones y fotografías de fondo.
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
            continue

        spacing = float(group.spacing_delta_px or 0.0)
        pair_offsets = {
            int(p.line_index): {
                "dx_dish": float(p.dx_offset),
                "dy": float(p.dy_offset),
                "dy_price": float(p.dy_offset) + float(p.price_dy_offset),
                "dx_price": float(p.dx_offset) + float(p.price_dx_offset),
            }
            for p in group.pairs
        }
        dx = float(head.dx_offset or 0.0)
        dy = links_model.compute_group_dy_base(group)
        b_deltas = [float(d) for d in (group.price_baseline_deltas or [])]
        out[layer_idx] = {
            "dx": dx,
            "dy": dy,
            "spacing": spacing,
            "baseline_deltas": b_deltas,
            "pair_offsets": pair_offsets,
        }
    return out


def _load_db_prices(db_path: str, variant_id: int) -> dict:
    """{(product_id, price_label): Decimal} activos de la variante (solo lectura)."""
    uri = "file:%s?mode=ro" % quote(os.path.abspath(db_path).replace("\\", "/"), safe="/:")
    conn = sqlite3.connect(uri, uri=True)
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


def _calibration_after_edit(cal: dict) -> dict:
    """Calibracion de una capa cuyo texto cambio (Photoshop recompone).

    ``rerender`` manda en las metricas verticales (tamano nominal, baseline
    desde el bbox), pero el ancla horizontal se conserva: ``left_dx``/
    ``center_dx``/``right_dx`` y los offsets por linea son posiciones medidas
    en el raster y no dependen del tamano del glifo. Descartarlas mandaba la
    linea al origen del marco y la corria cientos de px.
    """
    if not (cal and cal.get("rerender")):
        return cal
    merged = {k: cal[k] for k in (
        "baseline_deltas", "rendered_lines", "drop_shadow",
        "anchor", "left_dx", "center_dx", "right_dx",
        "line_dx_offsets", "line_dy_offsets") if k in cal}
    merged.update(cal["rerender"])
    return merged


def _enforce_license_on_options(db_path: str | None, opts: ExportOptions) -> ExportOptions:
    """Defensa en profundidad: en un build con licencia obligatoria y sin
    licencia activa, fuerza la marca Demo aunque el llamador pida limpio.

    En desarrollo (``is_license_required`` False) devuelve ``opts`` intacto.
    """
    from .. import licensing
    ws = None
    if db_path:
        abs_db = os.path.abspath(str(db_path))
        if os.path.basename(os.path.dirname(abs_db)).lower() == "data":
            ws = os.path.dirname(os.path.dirname(abs_db))
    if licensing.is_license_required(ws):
        st = licensing.get_license_status(ws)
        if not st.get("active") and not opts.demo_watermark:
            return dataclasses.replace(opts, demo_watermark=True)
    return opts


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
    if options is not None:
        options = _enforce_license_on_options(db_path, options)
    else:
        options = _enforce_license_on_options(db_path, ExportOptions(ascii_arrow=True))
    if isinstance(manifest_path, dict):
        manifest = manifest_path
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
        variant_id = None
        if tpl.get("id") is not None:
            row = store.conn.execute("SELECT variant_id FROM templates WHERE id=?",
                                     (tpl["id"],)).fetchone()
            if row and row["variant_id"] is not None:
                variant_id = row["variant_id"]
        if variant_id is None:
            variant_id = tpl.get("variant_id")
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
    portion_load_skipped: list = []
    try:
        from autocarta import portion_edit
        from autocarta.card_audit import merge_text_fixes_into_plan
        pfixes = portion_edit.load_portion_text_fixes(db_path, tpl.get("id"))
        if pfixes:
            plan = merge_text_fixes_into_plan(plan, inspect_result, pfixes)
    except Exception as exc:
        logger.warning("No se pudieron cargar porciones editadas para template %s: %s",
                       tpl.get("id"), exc)
        portion_load_skipped = [{
            "id": None, "kind": "portion_edit", "op_id": None,
            "reason": "load_error: %s" % exc}]
    ready_by_index = {u["layer_index"]: u for u in plan["ready_updates"]}
    font_overrides = _load_font_overrides_cached(db_path)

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
                 "shape_type": L.get("shape_type"),
                 "box_bounds": copy.deepcopy(L.get("box_bounds")),
                 "composite_inpaint": bool(
                     L.get("composite_inpaint")
                     or manifest.get("generated_by") == "autocarta.onboarding"
                 ),
                 "replacements": u.get("replacements") or [],
                  "new_text": u.get("new_text") or L.get("text") or ""}
            if font_overrides:
                orig_runs = d["style_runs"]
                new_runs = fonts_check.apply_font_overrides_to_runs(
                    orig_runs, font_overrides)
                d["style_runs"] = new_runs
                if new_runs != orig_runs:
                    d["font_overridden"] = True
            cal = L.get("calibration")
            if not cal:
                cal = _scale_manifest_calibration(
                    _MANIFEST_CALIBRATION.get((src_base, L.get("layer_index"))),
                    L.get("transform"))
            edited = any(str(r.get("old")) != str(r.get("new"))
                         for r in u.get("replacements") or [])
            if cal and edited and cal.get("rerender"):
                cal = _calibration_after_edit(cal)
            if cal:
                cal = copy.deepcopy(cal)
                d["calibration"] = cal
                if cal.get("size_ratio"):
                    d["size_ratio"] = float(cal["size_ratio"])

            delta = link_overrides.get(int(L.get("layer_index"))) if link_overrides else None
            if delta is not None:
                # Las coordenadas de price_link_groups se guardan en espacio de vista previa;
                # en exportacion 300 DPI hay que escalarlas al espacio fullres para no aplastar
                # precios ni desplazar platillos/fotos de fondo.
                link_scale = float(page.get("fullres_scale_from_preview") or 1.0)
                if link_scale <= 0.0:
                    link_scale = 1.0
                orig_cal = copy.deepcopy(d.get("calibration") or {})
                orig_bdeltas = [float(v) for v in (orig_cal.get("baseline_deltas") or [])]
                raw_dx = float(delta.get("dx") or 0.0) * link_scale
                raw_dy = float(delta.get("dy") or 0.0) * link_scale
                spacing = float(delta.get("spacing") or 0.0) * link_scale
                b_deltas = [float(v) * link_scale for v in (delta.get("baseline_deltas") or [])]
                raw_pair_offsets = delta.get("pair_offsets") or {}
                pair_offsets = {
                    k: {
                        "dx_price": float(off.get("dx_price", 0.0)) * link_scale,
                        "dx_dish": float(off.get("dx_dish", 0.0)) * link_scale,
                        "dy": float(off.get("dy", 0.0)) * link_scale,
                        "dy_price": float(
                            off.get("dy_price", off.get("dy", 0.0))
                        ) * link_scale,
                    }
                    for k, off in raw_pair_offsets.items()
                }
                geom0 = _price_layer_geometry(L, base_ratio, cal_override=orig_cal)
                base_deltas_geom = []
                if geom0 is not None and geom0.get("baselines"):
                    _ys0 = [float(geom0["baselines"][k]) for k in sorted(geom0["baselines"])]
                    base_deltas_geom = [_ys0[i + 1] - _ys0[i] for i in range(len(_ys0) - 1)]
                ref_bdeltas = orig_bdeltas if len(orig_bdeltas) == len(b_deltas) else base_deltas_geom
                bdeltas_changed = (
                    bool(b_deltas)
                    and all(v > 0.0 for v in b_deltas)
                    and (
                        len(ref_bdeltas) != len(b_deltas)
                        or any(abs(a - b) >= 0.75 * link_scale for a, b in zip(b_deltas, ref_bdeltas))
                    )
                )
                # `b_deltas` ya incluye el espaciado guardado (apply_group_spacing
                # lo suma); solo se descarta si hay spacing suelto para no
                # aplicarlo dos veces. Un dx/dy NO invalida el interlineado.
                custom_bdeltas = (
                    b_deltas
                    if (not spacing and bdeltas_changed)
                    else None
                )
                individual = any(
                    abs(float(off.get("dx_price", 0.0)) - raw_dx) >= 0.25
                    or abs(float(off.get("dy", 0.0)) - raw_dy) >= 0.25
                    or abs(float(off.get("dy_price", off.get("dy", 0.0))) - raw_dy) >= 0.25
                    or abs(float(off.get("dx_dish", 0.0)) - raw_dx) >= 0.25
                    for off in pair_offsets.values()
                )
                if (abs(raw_dx) >= 0.25 or abs(raw_dy) >= 0.25 or abs(spacing) >= 0.25
                        or custom_bdeltas is not None or individual):
                    cal_work = copy.deepcopy(orig_cal)
                    bbox = L.get("bbox") or {}
                    transform = L.get("transform") or [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
                    tx, ty = float(transform[4]), float(transform[5])
                    left = float(bbox.get("left") or 0.0)
                    right = float(bbox.get("right") or page_w)
                    dx = max(-left, min(page_w - right, raw_dx))
                    dy = max(10.0 - ty, min(page_h - ty - 10.0, raw_dy))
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
                    if pair_offsets:
                        line_dx, line_dy = {}, {}
                        for key, off in pair_offsets.items():
                            k = int(key)
                            line_dx[k] = float(off.get("dx_price", dx)) - dx
                            line_dy[k] = float(
                                off.get("dy_price", off.get("dy", dy))
                            ) - (dy + k * spacing)
                        if any(line_dx.values()):
                            cal_work["line_dx_offsets"] = line_dx
                        if any(line_dy.values()):
                            cal_work["line_dy_offsets"] = line_dy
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
                        # El precio puede alinearse en Y sin mover el plato
                        # (price_dy_offset): las tiras de plato solo siguen "dy".
                        dish_shifts = [
                            s - (float((pair_offsets.get(k) or {}).get("dy_price", 0.0))
                                 - float((pair_offsets.get(k) or {}).get("dy", 0.0)))
                            for s, k in zip(shifts, keys)
                        ]
                        baselines = [float(geom0["baselines"][k]) for k in keys]
                        dx_views = [
                            max(-left, min(page_w - right,
                                           (pair_offsets.get(k) or {}).get("dx_dish", dx)))
                            for k in keys
                        ] if pair_offsets else [dx] * len(keys)
                        d["link_overridden"] = True
                        from autocarta import links_model as _lm
                        # Sólo se barren/reestampan renglones si el diseñador movió
                        # platillos. El redondeo preview→fullres de baseline_deltas
                        # (p. ej. -4 px a 300 DPI) no es un movimiento y no debe
                        # borrar descripciones, reglas ni fotos intactas.
                        dish_move_rounding_tol = max(6.0, 3.0 * link_scale)
                        # raw_dx/raw_dy, no dx/dy: éstos tienen un piso de 10 px
                        # y un recorte de borde que inventarían un movimiento.
                        user_moved_dish = (
                            abs(raw_dx) >= 0.25 or abs(raw_dy) >= 0.25
                            or abs(spacing) >= 0.25
                            or any(abs(v) >= 0.25 for v in dx_views)
                        )
                        if (not _lm.is_integrated_price_layer(L)
                                and (user_moved_dish
                                     or any(abs(s) > dish_move_rounding_tol
                                            for s in dish_shifts))
                                and (any(abs(s) >= 0.5 for s in dish_shifts)
                                     or any(abs(v) >= 0.5 for v in dx_views))):
                            d["dish_move"] = {
                                "baselines": baselines,
                                "font_px": float(geom0["font_px"]),
                                "price_left_px": left,
                                "price_right_px": float(bbox.get("right") or left),
                                "shifts": dish_shifts,
                                "dx": dx,
                                "dx_views": dx_views,
                            }
                        if d.get("bbox"):
                            d["inpaint_bbox"] = copy.deepcopy(d["bbox"])
                            min_sh = min([0.0] + shifts)
                            max_sh = max([0.0] + shifts)
                            all_dx = [0.0, dx] + [
                                float(off.get("dx_price", dx))
                                for off in pair_offsets.values()
                            ]
                            min_dx, max_dx = min(all_dx), max(all_dx)
                            bb_new = dict(d["bbox"])
                            if bb_new.get("top") is not None:
                                bb_new["top"] = int(round(float(bb_new["top"]) + min_sh))
                            if bb_new.get("bottom") is not None:
                                bb_new["bottom"] = int(round(float(bb_new["bottom"]) + max_sh))
                            if bb_new.get("left") is not None:
                                bb_new["left"] = int(round(float(bb_new["left"]) + min_dx))
                            if bb_new.get("right") is not None:
                                bb_new["right"] = int(round(float(bb_new["right"]) + max_dx))
                            d["bbox"] = bb_new
            layers.append(d)
        legacy_page = {"page": page.get("name"), "name": page.get("name"),
                       "background": bg, "layers": layers,
                       "dpi": (page.get("background_info") or {}).get("dpi")}
        for mem_k in ("_bg_key", "_bg_array", "_bg_icc"):
            if page.get(mem_k) is not None:
                legacy_page[mem_k] = page[mem_k]
        legacy_pages.append(legacy_page)
    slug = manifest.get("slug") or (
        os.path.basename(compiled_dir.rstrip("/\\")) if compiled_dir else "") or \
        _slugify(os.path.splitext(src_base or "carta")[0])
    # Fixes de porcion: propagar aplicados Y omitidos (con motivo, p. ej.
    # layer_not_found cuando la capa no es price_layer) en vez de descartarlos.
    tf_skipped = [dict(s) for s in (plan.get("text_fixes_skipped") or [])
                  if isinstance(s, dict)]
    for sf in tf_skipped:
        sf.setdefault("op_id", None)
    tf_skipped.extend(portion_load_skipped)
    tf_applied_ids, _seen_tf = [], set()
    for _upd in plan.get("ready_updates") or []:
        for _rep in _upd.get("replacements") or []:
            _fid = _rep.get("text_fix_id")
            if _fid and _fid not in _seen_tf:
                _seen_tf.add(_fid)
                tf_applied_ids.append({"id": _fid, "op_id": _rep.get("op_id")})
    legacy = {"source": manifest.get("source"), "slug": slug,
              "doc_title": str((manifest.get("template") or {}).get("name") or slug),
              "size_ratio": opts.size_ratio,
              "plan_summary": {
                  "unchanged": plan.get("unchanged"),
                  "blocked": plan.get("blocked"),
                  "unconfirmed": plan.get("unconfirmed"),
                  "text_fixes_applied": int(plan.get("text_fixes_applied", 0) or 0),
                  "text_fixes_applied_ids": tf_applied_ids,
                  "text_fixes_skipped": tf_skipped,
              },
              "pages": legacy_pages}
    return export_manifest(legacy, out_dir, opts)