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


def _resolve_file(filename: str) -> str | None:
    for directory in _icc_search_dirs():
        path = os.path.join(directory, filename)
        if os.path.isfile(path):
            return path
    return None


def icc_name(icc: bytes) -> str:
    try:
        return ImageCms.getProfileDescription(
            ImageCms.ImageCmsProfile(io.BytesIO(icc))).strip()
    except Exception:
        return ""


def icc_color_space(icc: bytes) -> str:
    if len(icc) >= 20:
        return icc[16:20].decode("ascii", "replace").strip()
    return ""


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


def list_available_profiles() -> list[dict]:
    """Los 5 perfiles CMYK curados, en orden (metadatos de UI + legado)."""
    out = []
    for item in CURATED_PROFILES:
        path = _resolve_file(item["file"])
        exists = path is not None
        data = b""
        if exists:
            with open(path, "rb") as fh:
                data = fh.read()
        out.append({
            "id": item["id"], "name": item["name"],
            "short_label": item["short_label"], "description": item["description"],
            "file": item["file"], "exists": exists,
            "path": path or os.path.join(PROJECT_ICC_DIR, item["file"]),
            "color_space": icc_color_space(data), "bytes": len(data),
            "source": "project",
        })
    return out


def _discover_all_profiles() -> list[dict]:
    """Descubrimiento amplio (proyecto + sistema) para nombres arbitrarios."""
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
                with open(path, "rb") as fh:
                    data = fh.read()
                name = icc_name(data) or os.path.splitext(fn)[0]
                space = icc_color_space(data)
            except OSError:
                continue
            out.append({"name": name, "path": path, "file": fn,
                        "color_space": space, "bytes": len(data),
                        "source": "system" if directory == SYSTEM_ICC_DIR else "project"})
    return out


def _read_profile(entry: dict) -> tuple[bytes, str]:
    with open(entry["path"], "rb") as fh:
        return fh.read(), entry["name"]


def load_icc_bytes(profile_ref: str | bytes) -> tuple[bytes, str]:
    """Acepta bytes, ruta .icc/.icm, o id/nombre/etiqueta/nombre parcial."""
    if isinstance(profile_ref, (bytes, bytearray)):
        data = bytes(profile_ref)
        return data, icc_name(data)
    ref = os.path.expanduser(str(profile_ref))
    if os.path.isfile(ref):
        with open(ref, "rb") as fh:
            data = fh.read()
        return data, icc_name(data)
    needle = ref.strip().casefold()
    keys = ("id", "name", "short_label", "file")
    curated = list_available_profiles()
    for entry in curated:
        if any(needle == str(entry[k]).strip().casefold() for k in keys):
            return _read_profile(entry)
    for entry in curated:
        if any(needle in str(entry[k]).casefold()
               for k in keys + ("description",)):
            return _read_profile(entry)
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
    return _read_profile(cands[0])


def convert_cmyk_profile(img_cmyk: Image.Image, src_icc: bytes, dst_icc: bytes,
                         intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC) -> Image.Image:
    """CMYK->CMYK con LittleCMS2 + BPC; identidad sin perdida si src == dst."""
    if img_cmyk.mode != "CMYK":
        raise ValueError("se esperaba imagen CMYK, modo=%s" % img_cmyk.mode)
    if bytes(src_icc) == bytes(dst_icc):
        out = img_cmyk.copy()
        out.info = dict(img_cmyk.info)
        out.info["icc_profile"] = bytes(src_icc)
        return out
    src = ImageCms.ImageCmsProfile(io.BytesIO(src_icc))
    dst = ImageCms.ImageCmsProfile(io.BytesIO(dst_icc))
    out = ImageCms.profileToProfile(img_cmyk, src, dst, renderingIntent=intent,
                                    outputMode="CMYK",
                                    flags=ImageCms.Flags.BLACKPOINTCOMPENSATION)
    out.info["icc_profile"] = bytes(dst_icc)
    out.info["dpi"] = img_cmyk.info.get("dpi", (300.0, 300.0))
    return out


def cmyk_to_srgb(img_cmyk: Image.Image, src_icc: bytes) -> Image.Image:
    """Vista previa JPG fiel en pantalla (sRGB via LittleCMS2 + BPC)."""
    src = ImageCms.ImageCmsProfile(io.BytesIO(src_icc))
    dst = ImageCms.createProfile("sRGB")
    return ImageCms.profileToProfile(img_cmyk, src, dst,
                                     renderingIntent=ImageCms.Intent.RELATIVE_COLORIMETRIC,
                                     outputMode="RGB",
                                     flags=ImageCms.Flags.BLACKPOINTCOMPENSATION)