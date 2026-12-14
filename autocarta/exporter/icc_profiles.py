"""Gestor local de perfiles ICC (0% Photoshop, solo lectura sobre maestros).

Descubre perfiles en ``autocarta/assets/icc/`` (cache del proyecto) y en
``C:\\Windows\\System32\\spool\\drivers\\color`` (solo lectura), extrae el tag
TIFF 34675 de los maestros MVC sin tocarlos y convierte CMYK->CMYK / CMYK->sRGB
con LittleCMS2 (PIL.ImageCms) usando compensacion de punto negro.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import os
import re
import struct
import sys
import threading

import numpy as np
from PIL import Image, ImageCms

from autocarta.inspector.tiff_psd_inspector import read_tiff_ifd0, _read_tag_data

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROJECT_ICC_DIR = os.path.join(ROOT, "autocarta", "assets", "icc")
SYSTEM_ICC_DIR = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                              "System32", "spool", "drivers", "color")

CURATED_PROFILES = (
    {"id": "fogra39", "name": "Coated FOGRA39 (ISO 12647-2:2004)",
     "short_label": "FOGRA39",
     "description": "Offset couché estándar internacional (ISO 12647-2:2004)",
     "file": "Coated_FOGRA39.icc"},
    {"id": "japan_web_coated_ad", "name": "Japan Web Coated (Ad)",
     "short_label": "Japan Web",
     "description": "Prensa rotativa couché (origen Comidas MVC)",
     "file": "Japan_Web_Coated_Ad.icc"},
    {"id": "gracol2006_coated1", "name": "GRACoL 2006 Coated1",
     "short_label": "GRACoL 2006",
     "description": "Estándar comercial Norteamérica/México para fotografía gastronómica",
     "file": "GRACoL2006_Coated1v2.icc"},
    {"id": "swop2006_coated3", "name": "US Web Coated (SWOP) v2",
     "short_label": "SWOP v2",
     "description": "Offset comercial clásico en México/EE.UU.",
     "file": "SWOP2006_Coated3v2.icc"},
    {"id": "pso_coated_v3_fogra51", "name": "PSO Coated v3 (FOGRA51)",
     "short_label": "FOGRA51",
     "description": "Estándar europeo ISO 12647-2:2013 para impresión offset de alta calidad",
     "file": "PSO_Coated_v3_FOGRA51.icc"},
)


def _icc_search_dirs() -> list[str]:
    """Devuelve las carpetas donde puede vivir assets/icc (dev y portable)."""
    dirs = [PROJECT_ICC_DIR]
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    # Portable PSF: una sola copia en <raiz>/assets/icc, junto a runtime/.
    dirs.append(os.path.join(os.path.dirname(exe_dir), "assets", "icc"))
    if getattr(sys, "frozen", False):
        dirs.append(os.path.join(exe_dir, "assets", "icc"))
        dirs.append(os.path.join(exe_dir, "_internal", "autocarta", "assets", "icc"))
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(os.path.join(meipass, "autocarta", "assets", "icc"))
            dirs.append(os.path.join(meipass, "assets", "icc"))
    out, seen = [], set()
    for d in dirs:
        d = os.path.abspath(d)
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


_ICC_LOCK = threading.RLock()
_CMS_APPLY_LOCK = threading.RLock()
_ICC_NAME_CACHE: dict[tuple, str] = {}
_CMS_PROFILE_CACHE: dict[tuple, ImageCms.ImageCmsProfile] = {}
_CMS_TRANSFORM_CACHE: dict[tuple, ImageCms.ImageCmsTransform] = {}
_SRGB_PROFILE: ImageCms.ImageCmsProfile | None = None
_SRGB_ICC_BYTES: bytes | None = None
_FILE_BYTES_CACHE: dict[tuple, tuple[bytes, str, str]] = {}
_CURATED_LIST_CACHE: tuple[tuple | None, list[dict] | None] = (None, None)
_DISCOVER_CACHE: tuple[tuple | None, list[dict] | None] = (None, None)
_REF_LOOKUP_CACHE: dict[tuple, tuple[bytes, str]] = {}

# cmsFLAGS_NOCACHE (0x0040) desactiva el cache de 1 pixel mutable en LittleCMS2.
# Una transform compartida externa solo se aplica bajo _CMS_APPLY_LOCK; las
# transforms por hilo (_get_thread_xform) nunca se comparten entre hilos.
_CMS_FLAGS_NOCACHE = 0x0040
_CMS_WORKERS = min(8, max(1, os.cpu_count() or 4))
_CMS_POOL = ThreadPoolExecutor(max_workers=_CMS_WORKERS, thread_name_prefix="autocarta-cms")
_CMS_PARALLEL_MIN_PIXELS = 400_000
# Cache de transforms por hilo (OPT-01): cada worker aplica su propia instancia.
_CMS_THREAD_LOCAL = threading.local()
_CMS_THREAD_XFORM_MAX = 64
_CMS_BUILD_LOCK = threading.Lock()

# Registro LRU en memoria para handoff instantaneo (0 disco) entre onboarding y exporter
_MEM_BG_CACHE: dict[str, dict] = {}
_MEM_BG_PATH_INDEX: dict[tuple, str] = {}
_MEM_BG_MAX = 8


def _profile_digest(icc: bytes) -> tuple:
    b = bytes(icc)
    return (len(b), hash(b), b[:32], b[-32:])


def same_profile(icc_a: bytes | None, icc_b: bytes | None) -> bool:
    if not icc_a or not icc_b:
        return False
    if icc_a is icc_b:
        return True
    return _profile_digest(icc_a) == _profile_digest(icc_b) and bytes(icc_a) == bytes(icc_b)


def _get_cms_profile(icc: bytes) -> ImageCms.ImageCmsProfile:
    key = _profile_digest(icc)
    with _ICC_LOCK:
        prof = _CMS_PROFILE_CACHE.get(key)
        if prof is None:
            prof = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            _CMS_PROFILE_CACHE[key] = prof
        return prof


def _get_srgb_profile() -> ImageCms.ImageCmsProfile:
    global _SRGB_PROFILE
    with _ICC_LOCK:
        if _SRGB_PROFILE is None:
            _SRGB_PROFILE = ImageCms.createProfile("sRGB")
        return _SRGB_PROFILE


def _get_global_xform(cache_key, build_fn):
    """Cache global compartido (legado): ESA instancia solo se aplica con lock."""
    with _ICC_LOCK:
        xform = _CMS_TRANSFORM_CACHE.get(cache_key)
        if xform is not None:
            return xform
    with _CMS_BUILD_LOCK:
        with _ICC_LOCK:
            xform = _CMS_TRANSFORM_CACHE.get(cache_key)
            if xform is not None:
                return xform
        xform = build_fn()
        with _ICC_LOCK:
            _CMS_TRANSFORM_CACHE[cache_key] = xform
        return xform


def _get_thread_xform(cache_key, build_fn):
    """Transform propia del hilo actual (LRU acotado); segura en paralelo sin lock."""
    cache = getattr(_CMS_THREAD_LOCAL, "xform_cache", None)
    if cache is None:
        cache = {}
        _CMS_THREAD_LOCAL.xform_cache = cache
    xform = cache.pop(cache_key, None)
    if xform is not None:
        cache[cache_key] = xform
        return xform
    with _CMS_BUILD_LOCK:
        xform = build_fn()
    cache[cache_key] = xform
    while len(cache) > _CMS_THREAD_XFORM_MAX:
        cache.pop(next(iter(cache)))
    return xform


def _cmyk_to_cmyk_spec(src_icc: bytes, dst_icc: bytes, intent: int, flags: int):
    eff_flags = int(flags) | _CMS_FLAGS_NOCACHE
    key = ("CMYK->CMYK", _profile_digest(src_icc), _profile_digest(dst_icc),
           int(intent), eff_flags)

    def build() -> ImageCms.ImageCmsTransform:
        return ImageCms.buildTransform(
            _get_cms_profile(src_icc), _get_cms_profile(dst_icc), "CMYK", "CMYK",
            renderingIntent=intent, flags=eff_flags)

    return key, build


def _cmyk_to_srgb_spec(src_icc: bytes, intent: int, flags: int):
    eff_flags = int(flags) | _CMS_FLAGS_NOCACHE
    key = ("CMYK->RGB", _profile_digest(src_icc), int(intent), eff_flags)

    def build() -> ImageCms.ImageCmsTransform:
        return ImageCms.buildTransform(
            _get_cms_profile(src_icc), _get_srgb_profile(), "CMYK", "RGB",
            renderingIntent=intent, flags=eff_flags)

    return key, build


def _rgb_to_cmyk_spec(src_icc: bytes | None, dst_icc: bytes, intent: int, flags: int):
    eff_flags = int(flags) | _CMS_FLAGS_NOCACHE
    src_key = _profile_digest(src_icc) if src_icc else ("sRGB_builtin",)
    key = ("RGB->CMYK", src_key, _profile_digest(dst_icc), int(intent), eff_flags)

    def build() -> ImageCms.ImageCmsTransform:
        return ImageCms.buildTransform(
            _get_cms_profile(src_icc) if src_icc else _get_srgb_profile(),
            _get_cms_profile(dst_icc), "RGB", "CMYK",
            renderingIntent=intent, flags=eff_flags)

    return key, build


def _rgb_to_srgb_spec(src_icc: bytes | None, intent: int, flags: int):
    eff_flags = int(flags) | _CMS_FLAGS_NOCACHE
    src_key = _profile_digest(src_icc) if src_icc else ("sRGB_builtin",)
    key = ("RGB->RGB", src_key, int(intent), eff_flags)

    def build() -> ImageCms.ImageCmsTransform:
        return ImageCms.buildTransformFromOpenProfiles(
            _get_cms_profile(src_icc) if src_icc else _get_srgb_profile(),
            _get_srgb_profile(), "RGB", "RGB",
            renderingIntent=intent, flags=eff_flags)

    return key, build


def get_srgb_icc_bytes() -> bytes:
    global _SRGB_ICC_BYTES
    if _SRGB_ICC_BYTES is not None:
        return _SRGB_ICC_BYTES
    with _ICC_LOCK:
        if _SRGB_ICC_BYTES is None:
            prof = _get_srgb_profile()
            if not isinstance(prof, ImageCms.ImageCmsProfile):
                prof = ImageCms.ImageCmsProfile(prof)
            raw = bytearray(prof.tobytes())
            if len(raw) >= 128:
                # Normalizar DateTimeNumber (24..35) y Profile ID (84..99)
                # para exportación JPG determinista byte-a-byte entre procesos.
                raw[24:36] = struct.pack(">HHHHHH", 2026, 1, 1, 0, 0, 0)
                raw[84:100] = b"\x00" * 16
            _SRGB_ICC_BYTES = bytes(raw)
        return _SRGB_ICC_BYTES


def register_memory_background(
    bg_key: str,
    bg_path: str | None,
    cmyk_arr: np.ndarray,
    icc_bytes: bytes,
    dpi: float,
    icc_name_str: str = "",
) -> dict:
    """Registra un fondo CMYK 300 DPI en RAM para handoff directo a standalone_exporter."""
    icc_b = bytes(icc_bytes)
    with _ICC_LOCK:
        entry = _MEM_BG_CACHE.get(bg_key)
        if (entry is None or entry["cmyk"].shape != cmyk_arr.shape
                or entry.get("icc") != icc_b or entry.get("dpi") != float(dpi)):
            entry = {
                "key": bg_key,
                "cmyk": cmyk_arr,
                "icc": icc_b,
                "icc_digest": _profile_digest(icc_b),
                "icc_name": icc_name_str or icc_name(icc_b),
                "dpi": float(dpi),
                "cmyk_by_dst": {},
                "srgb_by_dst": {},
            }
            if bg_key in _MEM_BG_CACHE:
                _MEM_BG_CACHE.pop(bg_key, None)
            while len(_MEM_BG_CACHE) >= _MEM_BG_MAX:
                old_k = next(iter(_MEM_BG_CACHE))
                _MEM_BG_CACHE.pop(old_k, None)
            _MEM_BG_CACHE[bg_key] = entry
        if bg_path:
            apath = os.path.abspath(bg_path)
            try:
                st = os.stat(apath)
                _MEM_BG_PATH_INDEX[(apath, st.st_mtime_ns, st.st_size)] = bg_key
            except OSError:
                pass
            _MEM_BG_PATH_INDEX[(apath, None, None)] = bg_key
        return entry


def get_memory_background(bg_key: str | None = None, bg_path: str | None = None) -> dict | None:
    """Recupera un fondo CMYK decodificado en memoria por clave logica o ruta."""
    with _ICC_LOCK:
        if bg_key and bg_key in _MEM_BG_CACHE:
            entry = _MEM_BG_CACHE.pop(bg_key)
            _MEM_BG_CACHE[bg_key] = entry
            return entry
        if bg_path:
            apath = os.path.abspath(bg_path)
            try:
                st = os.stat(apath)
                mapped = _MEM_BG_PATH_INDEX.get((apath, st.st_mtime_ns, st.st_size))
                if mapped and mapped in _MEM_BG_CACHE:
                    entry = _MEM_BG_CACHE.pop(mapped)
                    _MEM_BG_CACHE[mapped] = entry
                    return entry
            except OSError:
                pass
            mapped = _MEM_BG_PATH_INDEX.get((apath, None, None))
            if mapped and mapped in _MEM_BG_CACHE:
                entry = _MEM_BG_CACHE.pop(mapped)
                _MEM_BG_CACHE[mapped] = entry
                return entry
    return None


def _get_cmyk_to_cmyk_transform(
    src_icc: bytes,
    dst_icc: bytes,
    intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC,
    flags: int = ImageCms.Flags.BLACKPOINTCOMPENSATION,
) -> ImageCms.ImageCmsTransform:
    key, build = _cmyk_to_cmyk_spec(src_icc, dst_icc, intent, flags)
    return _get_global_xform(key, build)


def _get_cmyk_to_srgb_transform(
    src_icc: bytes,
    intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC,
    flags: int = ImageCms.Flags.BLACKPOINTCOMPENSATION,
) -> ImageCms.ImageCmsTransform:
    key, build = _cmyk_to_srgb_spec(src_icc, intent, flags)
    return _get_global_xform(key, build)


def icc_color_space(icc: bytes | None) -> str:
    """Devuelve el espacio de color del perfil ICC ('CMYK', 'RGB', 'GRAY' o '')."""
    if not icc:
        return ""
    try:
        prof = _get_cms_profile(bytes(icc))
        return str(getattr(prof.profile, "xcolor_space", "") or "").strip().upper()
    except Exception:
        return ""


def _get_rgb_to_cmyk_transform(
    src_icc: bytes | None,
    dst_icc: bytes,
    intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC,
    flags: int = ImageCms.Flags.BLACKPOINTCOMPENSATION,
) -> ImageCms.ImageCmsTransform:
    key, build = _rgb_to_cmyk_spec(src_icc, dst_icc, intent, flags)
    return _get_global_xform(key, build)


def _get_rgb_to_srgb_transform(
    src_icc: bytes | None,
    intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC,
    flags: int = ImageCms.Flags.BLACKPOINTCOMPENSATION,
) -> ImageCms.ImageCmsTransform:
    """RGB->sRGB directo (sin pasar por CMYK); ``src_icc`` None equivale a sRGB."""
    key, build = _rgb_to_srgb_spec(src_icc, intent, flags)
    return _get_global_xform(key, build)


def _has_traversal(ref: str) -> bool:
    return ".." in ref.replace("\\", "/").split("/")


def _within_icc_dirs(path: str) -> bool:
    """H3: contencion estricta contra los directorios ICC permitidos."""
    apath = os.path.abspath(path)
    for directory in _icc_search_dirs() + [SYSTEM_ICC_DIR]:
        base = os.path.abspath(directory)
        try:
            if os.path.commonpath([base, apath]) == base:
                return True
        except ValueError:
            continue
    return False


def _resolve_file(filename: str) -> str | None:
    if _has_traversal(filename) or os.path.basename(filename) != filename:
        return None
    for directory in _icc_search_dirs():
        path = os.path.join(directory, filename)
        if os.path.isfile(path):
            return path
    return None


def icc_name(icc: bytes) -> str:
    if not icc:
        return ""
    key = _profile_digest(icc)
    with _ICC_LOCK:
        cached = _ICC_NAME_CACHE.get(key)
        if cached is not None:
            return cached
        try:
            desc = ImageCms.getProfileDescription(_get_cms_profile(icc)).strip()
        except Exception:
            desc = ""
        _ICC_NAME_CACHE[key] = desc
        return desc


def icc_color_space(icc: bytes) -> str:
    if len(icc) >= 20:
        return icc[16:20].decode("ascii", "replace").strip()
    return ""


def _read_cached_file(path: str) -> tuple[bytes, str, str]:
    apath = os.path.abspath(path)
    st = os.stat(apath)
    key = (apath, st.st_mtime_ns, st.st_size)
    with _ICC_LOCK:
        cached = _FILE_BYTES_CACHE.get(key)
    if cached is not None:
        return cached
    with open(apath, "rb") as fh:
        data = fh.read()
    space = icc_color_space(data)
    name = icc_name(data)
    val = (data, space, name)
    with _ICC_LOCK:
        _FILE_BYTES_CACHE[key] = val
    return val


def extract_icc_bytes(tif_path: str) -> bytes:
    """Extrae el perfil ICC (tag 34675) en modo solo lectura, sin pixeles."""
    with open(tif_path, "rb") as f:
        tags, e, bigtiff = read_tiff_ifd0(f)
        icc = _read_tag_data(f, tags, 34675, e, bigtiff)
    if not icc:
        raise ValueError("sin perfil ICC (tag 34675) en %s" % tif_path)
    declared = struct.unpack(">I", icc[0:4])[0]
    if 128 <= declared <= len(icc):
        icc = icc[:declared]
    return icc


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")


def extract_and_cache_icc(tif_path: str, dest_dir: str | None = None,
                          name: str | None = None) -> str:
    """Extrae el ICC de un .tif maestro (solo lectura) y lo guarda como .icc."""
    icc = extract_icc_bytes(tif_path)
    dest_dir = dest_dir or PROJECT_ICC_DIR
    os.makedirs(dest_dir, exist_ok=True)
    if name is None:
        name = _safe_name(icc_name(icc) or os.path.splitext(os.path.basename(tif_path))[0])
    if _has_traversal(name) or os.path.basename(name) != name:
        raise ValueError("nombre de perfil ICC invalido: %r" % name)
    if not name.lower().endswith((".icc", ".icm")):
        name += ".icc"
    path = os.path.join(dest_dir, name)
    with open(path, "wb") as f:
        f.write(icc)
    return path


def _search_dirs_mtime_key(include_system: bool = False) -> tuple:
    dirs = _icc_search_dirs()
    if include_system:
        dirs = dirs + [SYSTEM_ICC_DIR]
    sig = []
    for d in dirs:
        try:
            st = os.stat(d)
            sig.append((d, st.st_mtime_ns))
        except OSError:
            sig.append((d, None))
    return tuple(sig)


def list_available_profiles() -> list[dict]:
    """Los 5 perfiles CMYK curados, en orden (metadatos de UI + legado)."""
    global _CURATED_LIST_CACHE
    dir_key = _search_dirs_mtime_key(include_system=False)
    with _ICC_LOCK:
        cached_key, cached_list = _CURATED_LIST_CACHE
        if cached_key == dir_key and cached_list is not None:
            return [dict(item) for item in cached_list]

    out = []
    for item in CURATED_PROFILES:
        path = _resolve_file(item["file"])
        exists = path is not None
        space = ""
        nbytes = 0
        if exists:
            data, space, _desc = _read_cached_file(path)
            nbytes = len(data)
        out.append({
            "id": item["id"], "name": item["name"],
            "short_label": item["short_label"], "description": item["description"],
            "file": item["file"], "exists": exists,
            "path": path or os.path.join(PROJECT_ICC_DIR, item["file"]),
            "color_space": space, "bytes": nbytes,
            "source": "project",
        })
    with _ICC_LOCK:
        _CURATED_LIST_CACHE = (dir_key, out)
    return [dict(item) for item in out]


def _discover_all_profiles() -> list[dict]:
    """Descubrimiento amplio (proyecto + sistema) para nombres arbitrarios."""
    global _DISCOVER_CACHE
    dir_key = _search_dirs_mtime_key(include_system=True)
    with _ICC_LOCK:
        cached_key, cached_list = _DISCOVER_CACHE
        if cached_key == dir_key and cached_list is not None:
            return list(cached_list)

    out, seen = [], set()
    for directory in _icc_search_dirs() + [SYSTEM_ICC_DIR]:
        if not os.path.isdir(directory):
            continue
        for fn in sorted(os.listdir(directory)):
            if not fn.lower().endswith((".icc", ".icm")):
                continue
            path = os.path.join(directory, fn)
            if path in seen:
                continue
            seen.add(path)
            try:
                data, space, desc = _read_cached_file(path)
                name = desc or os.path.splitext(fn)[0]
            except OSError:
                continue
            out.append({"name": name, "path": path, "file": fn,
                        "color_space": space, "bytes": len(data),
                        "source": "system" if directory == SYSTEM_ICC_DIR else "project"})
    with _ICC_LOCK:
        _DISCOVER_CACHE = (dir_key, out)
    return list(out)


def _read_profile(entry: dict) -> tuple[bytes, str]:
    data, _space, _desc = _read_cached_file(entry["path"])
    return data, entry["name"]


def load_icc_bytes(profile_ref: str | bytes) -> tuple[bytes, str]:
    """Acepta bytes, ruta .icc/.icm, o id/nombre/etiqueta/nombre parcial."""
    if isinstance(profile_ref, (bytes, bytearray)):
        data = bytes(profile_ref)
        return data, icc_name(data)
    ref = os.path.expanduser(str(profile_ref))
    if _has_traversal(ref):
        raise ValueError("perfil ICC con traversal no permitido: %r" % profile_ref)
    if os.path.isfile(ref):
        if not _within_icc_dirs(ref):
            raise ValueError("perfil ICC fuera de los directorios permitidos: %r" % profile_ref)
        data, _space, desc = _read_cached_file(ref)
        return data, desc
    needle = ref.strip().casefold()
    dir_key = _search_dirs_mtime_key(include_system=False)
    cache_key = (dir_key, needle)
    with _ICC_LOCK:
        cached = _REF_LOOKUP_CACHE.get(cache_key)
        if cached is not None:
            return cached

    keys = ("id", "name", "short_label", "file")
    curated = list_available_profiles()
    for entry in curated:
        if any(needle == str(entry[k]).strip().casefold() for k in keys):
            res = _read_profile(entry)
            with _ICC_LOCK:
                _REF_LOOKUP_CACHE[cache_key] = res
            return res
    for entry in curated:
        if any(needle in str(entry[k]).casefold()
               for k in keys + ("description",)):
            res = _read_profile(entry)
            with _ICC_LOCK:
                _REF_LOOKUP_CACHE[cache_key] = res
            return res
    cands = [p for p in _discover_all_profiles()
             if needle in p["name"].casefold() or needle in p["file"].casefold()]
    if not cands:
        raise FileNotFoundError("perfil ICC no encontrado: %r" % profile_ref)
    project = [p for p in cands if p["source"] == "project"]
    if project:
        cands = project
    if len(cands) > 1:
        raise ValueError("perfil ICC ambiguo %r: %s"
                         % (profile_ref, [p["path"] for p in cands]))
    res = _read_profile(cands[0])
    with _ICC_LOCK:
        _REF_LOOKUP_CACHE[cache_key] = res
    return res


_FOGRA39_BYTES: bytes | None = None
FOGRA39_NAME = "Coated FOGRA39 (ISO 12647-2:2004)"


def _icc_header_valid(icc: bytes) -> bool:
    """Valida cabecera ICC sin LittleCMS (barato y determinista)."""
    if not icc or len(icc) < 128:
        return False
    declared = struct.unpack(">I", icc[0:4])[0]
    return 128 <= declared <= len(icc) and icc[36:40] == b"acsp"


def cmyk_fallback_icc() -> bytes:
    """Bytes del FOGRA39 incluido en el repo (cacheado; <1 ms en tibio)."""
    global _FOGRA39_BYTES
    if _FOGRA39_BYTES is not None:
        return _FOGRA39_BYTES
    with _ICC_LOCK:
        if _FOGRA39_BYTES is None:
            data, _name = load_icc_bytes("Coated FOGRA39")
            _FOGRA39_BYTES = bytes(data)
    return _FOGRA39_BYTES


def ensure_cmyk_icc(icc_bytes: bytes | None) -> tuple[bytes, str, bool]:
    """Garantiza un ICC CMYK: usa el embebido o asume FOGRA39 (``True``)."""
    if icc_bytes:
        data = bytes(icc_bytes)
        if _icc_header_valid(data) and icc_color_space(data) == "CMYK":
            return data, icc_name(data), False
    return cmyk_fallback_icc(), FOGRA39_NAME, True


def _apply_cms_locked(xform: ImageCms.ImageCmsTransform,
                      source: Image.Image, target: Image.Image) -> None:
    # LittleCMS2 comparte buffers internos incluso con cmsFLAGS_NOCACHE.
    with _CMS_APPLY_LOCK:
        xform.transform.apply(source.getim(), target.getim())


def _apply_cms_transform_array(arr: np.ndarray, xform: ImageCms.ImageCmsTransform | None,
                               in_mode: str = "CMYK", *, cache_key=None,
                               build_fn=None) -> np.ndarray:
    """Aplica un transform sobre un numpy array (multi-hilo si es grande).

    Con ``cache_key``/``build_fn`` cada hilo aplica su propia transform sin
    lock; sin ellos se usa la transform compartida bajo ``_CMS_APPLY_LOCK``.
    """
    use_thread_local = cache_key is not None and build_fn is not None
    if (cache_key is None) != (build_fn is None):
        raise ValueError("cache_key y build_fn deben venir juntos")
    if not use_thread_local and xform is None:
        raise ValueError("se requiere xform o cache_key/build_fn")
    h, w = arr.shape[:2]
    if use_thread_local:
        out_mode = _get_thread_xform(cache_key, build_fn).output_mode
    else:
        out_mode = xform.output_mode
    out_ch = 4 if out_mode == "CMYK" else 3

    def _apply_one(sub_im: Image.Image, out_im: Image.Image) -> None:
        if use_thread_local:
            _get_thread_xform(cache_key, build_fn).transform.apply(
                sub_im.getim(), out_im.getim())
        else:
            _apply_cms_locked(xform, sub_im, out_im)

    if h * w < _CMS_PARALLEL_MIN_PIXELS or _CMS_WORKERS <= 1 or h < _CMS_WORKERS * 2:
        sub_im = Image.fromarray(arr, mode=in_mode)
        out_im = Image.new(out_mode, (w, h))
        _apply_one(sub_im, out_im)
        return np.asarray(out_im)

    step = (h + _CMS_WORKERS - 1) // _CMS_WORKERS
    slices = [(y0, min(h, y0 + step)) for y0 in range(0, h, step)]
    out_arr = np.empty((h, w, out_ch), dtype=np.uint8)

    def _run_strip(bounds: tuple[int, int]) -> None:
        y0, y1 = bounds
        sub_im = Image.fromarray(arr[y0:y1], mode=in_mode)
        out_im = Image.new(out_mode, (w, y1 - y0))
        _apply_one(sub_im, out_im)
        out_arr[y0:y1] = np.asarray(out_im)

    list(_CMS_POOL.map(_run_strip, slices))
    return out_arr


def _apply_cms_transform(im: Image.Image, xform: ImageCms.ImageCmsTransform | None,
                         in_place: bool = False, *, cache_key=None,
                         build_fn=None) -> Image.Image:
    """Aplica un transform en C evitando re-serializar output_profile.tobytes()."""
    use_thread_local = cache_key is not None and build_fn is not None
    if (cache_key is None) != (build_fn is None):
        raise ValueError("cache_key y build_fn deben venir juntos")
    if not use_thread_local and xform is None:
        raise ValueError("se requiere xform o cache_key/build_fn")
    im.load()
    w, h = im.size
    if use_thread_local:
        out_mode = _get_thread_xform(cache_key, build_fn).output_mode
    else:
        out_mode = xform.output_mode

    def _apply_one(source: Image.Image, target: Image.Image) -> None:
        if use_thread_local:
            _get_thread_xform(cache_key, build_fn).transform.apply(
                source.getim(), target.getim())
        else:
            _apply_cms_locked(xform, source, target)

    if w * h >= _CMS_PARALLEL_MIN_PIXELS and _CMS_WORKERS > 1 and h >= _CMS_WORKERS * 2:
        arr_out = _apply_cms_transform_array(
            np.asarray(im), xform, in_mode=im.mode,
            cache_key=cache_key, build_fn=build_fn)
        return Image.fromarray(arr_out, mode=out_mode)
    if in_place and im.mode == out_mode:
        _apply_one(im, im)
        return im
    out = Image.new(out_mode, im.size)
    _apply_one(im, out)
    return out


def convert_cmyk_array(cmyk_arr: np.ndarray, src_icc: bytes, dst_icc: bytes,
                       intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC) -> np.ndarray:
    """Convierte un array CMYK uint8 al perfil destino (sin copia si src == dst)."""
    if same_profile(src_icc, dst_icc):
        return cmyk_arr
    key, build = _cmyk_to_cmyk_spec(
        src_icc, dst_icc, intent=intent,
        flags=ImageCms.Flags.BLACKPOINTCOMPENSATION)
    return _apply_cms_transform_array(
        cmyk_arr, None, in_mode="CMYK", cache_key=key, build_fn=build)


def cmyk_array_to_srgb_array(cmyk_arr: np.ndarray, src_icc: bytes,
                             intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC) -> np.ndarray:
    """Convierte un array CMYK uint8 a sRGB uint8 con LittleCMS2 multi-hilo."""
    key, build = _cmyk_to_srgb_spec(
        src_icc, intent=intent,
        flags=ImageCms.Flags.BLACKPOINTCOMPENSATION)
    return _apply_cms_transform_array(
        cmyk_arr, None, in_mode="CMYK", cache_key=key, build_fn=build)


def convert_cmyk_profile(img_cmyk: Image.Image, src_icc: bytes, dst_icc: bytes,
                         intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC) -> Image.Image:
    """CMYK->CMYK con LittleCMS2 + BPC; identidad sin perdida si src == dst."""
    if img_cmyk.mode != "CMYK":
        raise ValueError("se esperaba imagen CMYK, modo=%s" % img_cmyk.mode)
    if same_profile(src_icc, dst_icc):
        out = img_cmyk.copy()
        out.info = dict(img_cmyk.info)
        out.info["icc_profile"] = bytes(src_icc)
        return out
    key, build = _cmyk_to_cmyk_spec(
        src_icc, dst_icc, intent=intent,
        flags=ImageCms.Flags.BLACKPOINTCOMPENSATION)
    out = _apply_cms_transform(img_cmyk, None, in_place=False, cache_key=key, build_fn=build)
    out.info["icc_profile"] = bytes(dst_icc)
    out.info["dpi"] = img_cmyk.info.get("dpi", (300.0, 300.0))
    return out


def cmyk_to_srgb(img_cmyk: Image.Image, src_icc: bytes) -> Image.Image:
    """Vista previa JPG fiel en pantalla (sRGB via LittleCMS2 + BPC)."""
    key, build = _cmyk_to_srgb_spec(
        src_icc,
        intent=ImageCms.Intent.RELATIVE_COLORIMETRIC,
        flags=ImageCms.Flags.BLACKPOINTCOMPENSATION)
    out = _apply_cms_transform(img_cmyk, None, in_place=False, cache_key=key, build_fn=build)
    out.info["icc_profile"] = get_srgb_icc_bytes()
    out.info["dpi"] = img_cmyk.info.get("dpi", (300.0, 300.0))
    return out


def rgb_to_cmyk(
    img_rgb: Image.Image,
    src_icc: bytes | None = None,
    dst_icc: bytes | None = None,
    intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC,
) -> tuple[Image.Image, bytes]:
    """Convierte una imagen RGB (con su perfil ICC RGB o sRGB) a CMYK con LittleCMS2 + BPC."""
    rgb = img_rgb if img_rgb.mode == "RGB" else img_rgb.convert("RGB")
    eff_src = bytes(src_icc) if src_icc and icc_color_space(src_icc) == "RGB" else None
    if dst_icc is not None and icc_color_space(dst_icc) == "CMYK":
        eff_dst = bytes(dst_icc)
    else:
        eff_dst, _ = load_icc_bytes("Coated FOGRA39")
    key, build = _rgb_to_cmyk_spec(
        eff_src, eff_dst, intent=intent,
        flags=ImageCms.Flags.BLACKPOINTCOMPENSATION)
    out = _apply_cms_transform(rgb, None, in_place=False, cache_key=key, build_fn=build)
    out.info["icc_profile"] = eff_dst
    out.info["dpi"] = img_rgb.info.get("dpi", (300.0, 300.0))
    return out, eff_dst


def cmyk_patch_to_srgb_array(
    cmyk_arr: np.ndarray,
    src_icc: bytes,
    target_icc: bytes | None = None,
) -> np.ndarray:
    """Convierte un parche o frame CMYK uint8 a RGB uint8 usando transforms cacheados."""
    arr = cmyk_arr
    eff_icc = src_icc
    if target_icc is not None:
        if not same_profile(src_icc, target_icc):
            arr = convert_cmyk_array(arr, src_icc, target_icc)
        eff_icc = target_icc
    return cmyk_array_to_srgb_array(arr, eff_icc)


def rgb_patch_to_srgb_array(
    rgb_arr: np.ndarray,
    src_icc: bytes | None,
    target_cmyk_icc: bytes | None = None,
) -> np.ndarray:
    """Convierte RGB uint8 a sRGB uint8 sin round-trip por CMYK.

    Sin ``target_cmyk_icc`` (vista previa "Original") convierte el perfil RGB de
    origen a sRGB directamente. Solo con soft-proofing CMYK explicito encadena
    RGB->CMYK->sRGB para respetar el perfil de impresion elegido.
    """
    arr = np.asarray(rgb_arr, dtype=np.uint8)
    src_ok = bool(src_icc) and icc_color_space(src_icc) == "RGB"
    if target_cmyk_icc is not None and icc_color_space(target_cmyk_icc) == "CMYK":
        key, build = _rgb_to_cmyk_spec(
            src_icc if src_ok else None, target_cmyk_icc,
            ImageCms.Intent.RELATIVE_COLORIMETRIC,
            ImageCms.Flags.BLACKPOINTCOMPENSATION)
        cmyk = _apply_cms_transform_array(
            arr, None, in_mode="RGB", cache_key=key, build_fn=build)
        key, build = _cmyk_to_srgb_spec(
            target_cmyk_icc, ImageCms.Intent.RELATIVE_COLORIMETRIC,
            ImageCms.Flags.BLACKPOINTCOMPENSATION)
        return _apply_cms_transform_array(
            cmyk, None, in_mode="CMYK", cache_key=key, build_fn=build)
    if src_ok and not same_profile(src_icc, get_srgb_icc_bytes()):
        key, build = _rgb_to_srgb_spec(
            src_icc, ImageCms.Intent.RELATIVE_COLORIMETRIC,
            ImageCms.Flags.BLACKPOINTCOMPENSATION)
        return _apply_cms_transform_array(
            arr, None, in_mode="RGB", cache_key=key, build_fn=build)
    return arr