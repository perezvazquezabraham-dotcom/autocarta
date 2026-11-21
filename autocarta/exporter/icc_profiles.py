"""Gestor local de perfiles ICC (0% Photoshop, solo lectura sobre maestros).

Descubre perfiles en ``autocarta/assets/icc/`` (cache del proyecto) y en
``C:\\Windows\\System32\\spool\\drivers\\color`` (solo lectura), extrae el tag
TIFF 34675 de los maestros MVC sin tocarlos y convierte CMYK->CMYK / CMYK->sRGB
con LittleCMS2 (PIL.ImageCms) usando compensacion de punto negro.
"""
from __future__ import annotations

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
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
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
_ICC_NAME_CACHE: dict[tuple, str] = {}
_CMS_PROFILE_CACHE: dict[tuple, ImageCms.ImageCmsProfile] = {}
_CMS_TRANSFORM_CACHE: dict[tuple, ImageCms.ImageCmsTransform] = {}
_SRGB_PROFILE: ImageCms.ImageCmsProfile | None = None
_FILE_BYTES_CACHE: dict[tuple, tuple[bytes, str, str]] = {}
_CURATED_LIST_CACHE: tuple[tuple | None, list[dict] | None] = (None, None)
_DISCOVER_CACHE: tuple[tuple | None, list[dict] | None] = (None, None)
_REF_LOOKUP_CACHE: dict[tuple, tuple[bytes, str]] = {}


def _profile_digest(icc: bytes) -> tuple:
    b = bytes(icc)
    return (len(b), hash(b), b[:32], b[-32:])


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


def _get_cmyk_to_cmyk_transform(
    src_icc: bytes,
    dst_icc: bytes,
    intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC,
    flags: int = ImageCms.Flags.BLACKPOINTCOMPENSATION,
) -> ImageCms.ImageCmsTransform:
    key = ("CMYK->CMYK", _profile_digest(src_icc), _profile_digest(dst_icc), int(intent), int(flags))
    with _ICC_LOCK:
        xform = _CMS_TRANSFORM_CACHE.get(key)
        if xform is None:
            src_prof = _get_cms_profile(src_icc)
            dst_prof = _get_cms_profile(dst_icc)
            xform = ImageCms.buildTransform(
                src_prof, dst_prof, "CMYK", "CMYK",
                renderingIntent=intent, flags=flags,
            )
            _CMS_TRANSFORM_CACHE[key] = xform
        return xform


def _get_cmyk_to_srgb_transform(
    src_icc: bytes,
    intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC,
    flags: int = ImageCms.Flags.BLACKPOINTCOMPENSATION,
) -> ImageCms.ImageCmsTransform:
    key = ("CMYK->RGB", _profile_digest(src_icc), int(intent), int(flags))
    with _ICC_LOCK:
        xform = _CMS_TRANSFORM_CACHE.get(key)
        if xform is None:
            src_prof = _get_cms_profile(src_icc)
            dst_prof = _get_srgb_profile()
            xform = ImageCms.buildTransform(
                src_prof, dst_prof, "CMYK", "RGB",
                renderingIntent=intent, flags=flags,
            )
            _CMS_TRANSFORM_CACHE[key] = xform
        return xform


def _resolve_file(filename: str) -> str | None:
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
    if os.path.isfile(ref):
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


def _apply_cms_transform(im: Image.Image, xform: ImageCms.ImageCmsTransform,
                         in_place: bool = False) -> Image.Image:
    """Aplica un ImageCmsTransform en C evitando re-serializar output_profile.tobytes()."""
    im.load()
    if in_place and im.mode == xform.output_mode:
        xform.transform.apply(im.getim(), im.getim())
        return im
    out = Image.new(xform.output_mode, im.size)
    xform.transform.apply(im.getim(), out.getim())
    return out


def convert_cmyk_profile(img_cmyk: Image.Image, src_icc: bytes, dst_icc: bytes,
                         intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC) -> Image.Image:
    """CMYK->CMYK con LittleCMS2 + BPC; identidad sin perdida si src == dst."""
    if img_cmyk.mode != "CMYK":
        raise ValueError("se esperaba imagen CMYK, modo=%s" % img_cmyk.mode)
    if _profile_digest(src_icc) == _profile_digest(dst_icc) and bytes(src_icc) == bytes(dst_icc):
        out = img_cmyk.copy()
        out.info = dict(img_cmyk.info)
        out.info["icc_profile"] = bytes(src_icc)
        return out
    xform = _get_cmyk_to_cmyk_transform(
        src_icc, dst_icc, intent=intent,
        flags=ImageCms.Flags.BLACKPOINTCOMPENSATION,
    )
    with _ICC_LOCK:
        out = _apply_cms_transform(img_cmyk, xform, in_place=False)
    out.info["icc_profile"] = bytes(dst_icc)
    out.info["dpi"] = img_cmyk.info.get("dpi", (300.0, 300.0))
    return out


def cmyk_to_srgb(img_cmyk: Image.Image, src_icc: bytes) -> Image.Image:
    """Vista previa JPG fiel en pantalla (sRGB via LittleCMS2 + BPC)."""
    xform = _get_cmyk_to_srgb_transform(
        src_icc,
        intent=ImageCms.Intent.RELATIVE_COLORIMETRIC,
        flags=ImageCms.Flags.BLACKPOINTCOMPENSATION,
    )
    with _ICC_LOCK:
        return _apply_cms_transform(img_cmyk, xform, in_place=False)


def cmyk_patch_to_srgb_array(
    cmyk_arr: np.ndarray,
    src_icc: bytes,
    target_icc: bytes | None = None,
) -> np.ndarray:
    """Convierte un parche o frame CMYK uint8 a RGB uint8 usando transforms cacheados."""
    im = Image.fromarray(cmyk_arr, mode="CMYK")
    if target_icc is not None:
        if _profile_digest(src_icc) != _profile_digest(target_icc) or bytes(src_icc) != bytes(target_icc):
            xform_cmyk = _get_cmyk_to_cmyk_transform(src_icc, target_icc)
            with _ICC_LOCK:
                im = _apply_cms_transform(im, xform_cmyk, in_place=False)
        xform_srgb = _get_cmyk_to_srgb_transform(target_icc)
    else:
        xform_srgb = _get_cmyk_to_srgb_transform(src_icc)
    with _ICC_LOCK:
        rgb_im = _apply_cms_transform(im, xform_srgb, in_place=False)
    return np.asarray(rgb_im)