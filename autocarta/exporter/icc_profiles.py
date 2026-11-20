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

from PIL import Image, ImageCms

from autocarta.inspector.tiff_psd_inspector import read_tiff_ifd0, _read_tag_data

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROJECT_ICC_DIR = os.path.join(ROOT, "autocarta", "assets", "icc")
SYSTEM_ICC_DIR = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                              "System32", "spool", "drivers", "color")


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
    """Perfiles locales del proyecto + sistema (nombre, ruta, espacio, bytes)."""
    out = []
    for source, directory in (("project", PROJECT_ICC_DIR), ("system", SYSTEM_ICC_DIR)):
        if not os.path.isdir(directory):
            continue
        for fn in sorted(os.listdir(directory)):
            if not fn.lower().endswith((".icc", ".icm")):
                continue
            path = os.path.join(directory, fn)
            try:
                with open(path, "rb") as f:
                    data = f.read()
                name = icc_name(data) or os.path.splitext(fn)[0]
                space = icc_color_space(data)
            except OSError:
                continue
            out.append({"name": name, "path": path, "file": fn,
                        "color_space": space, "bytes": len(data), "source": source})
    return out


def load_icc_bytes(profile_ref: str | bytes) -> tuple[bytes, str]:
    """Acepta bytes crudos, ruta .icc/.icm o nombre parcial (ej. 'FOGRA39')."""
    if isinstance(profile_ref, (bytes, bytearray)):
        data = bytes(profile_ref)
        return data, icc_name(data)
    ref = os.path.expanduser(str(profile_ref))
    if os.path.isfile(ref):
        with open(ref, "rb") as f:
            data = f.read()
        return data, icc_name(data)
    needle = ref.lower()
    cands = [p for p in list_available_profiles()
             if needle in p["name"].lower() or needle in p["file"].lower()]
    if not cands:
        raise FileNotFoundError("perfil ICC no encontrado: %r" % profile_ref)
    project = [p for p in cands if p["source"] == "project"]
    if project:
        cands = project
    if len(cands) > 1:
        raise ValueError("perfil ICC ambiguo %r: %s"
                         % (profile_ref, [p["path"] for p in cands]))
    with open(cands[0]["path"], "rb") as f:
        data = f.read()
    return data, cands[0]["name"]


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