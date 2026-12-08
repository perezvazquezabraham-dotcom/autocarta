"""Compositor nativo 0% Photoshop para PSD, PSB y Layered TIFF (CMYK / RGB).

Renderiza paginas individuales (grupos ``Pag N`` / raiz) directamente desde los
canales binarios, mascaras, formas vectoriales, modos de fusion, efectos de
capa (``lfx2``/``lmfx``) y capas de ajuste del archivo original, usando
exclusivamente NumPy + OpenCV (C++) + Pillow — sin instalar Photoshop ni
cargar el archivo completo en RAM (funciona en TIFF/PSB de 2.7+ GB).

Convencion interna de color:
  * En Photoshop, los canales de capa CMYK se almacenan en polaridad aditiva
    (255 = blanco / 0% tinta, 0 = 100% tinta), igual que RGB. Todas las
    formulas de mezcla (Multiply, Screen, Overlay, Luminosity, Divide, etc.)
    operan en ``[0.0 .. 1.0]`` en esta polaridad, y al guardar el TIFF CMYK
    de salida (Photometric=5) se invierte ``ink = 255 - composed``.
"""
from __future__ import annotations

import gc
import io
import math
import os
import re
import struct
import threading
import zlib
from collections import OrderedDict, deque
from functools import lru_cache
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageCms

from autocarta.inspector import tiff_psd_inspector as INSP

Image.MAX_IMAGE_PIXELS = None

# Version del compositor nativo de fondos (compartida con onboarding/bridge
# sin forzar el import pesado de onboarding+openpyxl en la primera vista previa).
COMPOSITOR_VERSION = 2

__all__ = [
    "COMPOSITOR_VERSION",
    "LayeredDocument",
    "open_layered_document",
    "render_page_native",
    "render_pages_preview_parallel",
    "save_cmyk_tiff",
]

# Claves extra necesarias para composicion (ademas de las del inspector)
_COMP_EXTRA_KEYS = {
    "luni", "lsct", "lsdk", "iOpa", "clbl", "infx", "knko",
    "lfx2", "lmfx", "lrFX",
    "SoCo", "GdFl", "vscg", "vstk", "vsms", "vmsk", "vogk",
    "brit", "CgEd", "levl", "curv", "hue2", "hue ", "nvrt", "selc", "vibr",
    "blnc", "blwh", "thrs", "post", "expA",
    "TySh", "artb", "artd",
}
_ADJUSTMENT_KEYS = {
    "brit", "CgEd", "levl", "curv", "hue2", "hue ", "nvrt", "selc",
    "vibr", "blnc", "blwh", "thrs", "post", "expA",
}


def _read_desc_spec(f: io.BytesIO, e: str, rev: bool) -> dict:
    """Lee un ActionDescriptor Adobe siguiendo la especificacion exacta (classID = n bytes ASCII)."""
    INSP._unicode_str(f, e)  # descriptor name (UTF-16)
    INSP._oskey(f, e, rev)   # classID (4cc if n==0 else n ASCII bytes)
    count = INSP._unpack(f, "I", e)[0]
    out: dict[str, Any] = {}
    for _ in range(count):
        key = INSP._oskey(f, e, rev)
        typ = INSP._fourcc(f, rev)
        out[key] = _read_desc_val(f, e, rev, typ)
    return out


def _read_desc_val(f: io.BytesIO, e: str, rev: bool, typ: str) -> Any:
    if typ == "TEXT":
        return INSP._unicode_str(f, e)
    if typ == "long":
        return INSP._unpack(f, "i", e)[0]
    if typ == "comp":
        return INSP._unpack(f, "q", e)[0]
    if typ == "doub":
        return INSP._unpack(f, "d", e)[0]
    if typ == "bool":
        return bool(INSP._unpack(f, "B", e)[0])
    if typ == "enum":
        return {"type": INSP._oskey(f, e, rev), "value": INSP._oskey(f, e, rev)}
    if typ in ("Objc", "GlbO"):
        return _read_desc_spec(f, e, rev)
    if typ == "VlLs":
        m = INSP._unpack(f, "I", e)[0]
        return [_read_desc_val(f, e, rev, INSP._fourcc(f, rev)) for _ in range(m)]
    if typ == "UntF":
        return {"unit": INSP._fourcc(f, rev), "value": INSP._unpack(f, "d", e)[0]}
    if typ in ("tdta", "alis", "Pth "):
        n = INSP._unpack(f, "I", e)[0]
        return f.read(n)
    if typ == "obj ":
        return INSP._read_reference(f, e, rev)
    if typ in ("GlbC", "type"):
        return {"name": INSP._unicode_str(f, e), "classid": INSP._oskey(f, e, rev)}
    raise ValueError(f"descriptor type {typ!r}")


def _parse_desc_block(block: bytes, e: str, rev: bool, offsets=(4, 0, 8, 12)) -> dict | None:
    """Prueba offsets tipicos (tras version=16) con el lector de descriptor exacto."""
    for off in offsets:
        if off + 8 > len(block):
            continue
        try:
            bio = io.BytesIO(block)
            bio.seek(off)
            d = _read_desc_spec(bio, e, rev)
            if isinstance(d, dict) and d:
                return d
        except Exception:
            continue
    # Fallback con endianness opuesto (p.ej. bloques BE dentro de ISD LE)
    alt_e = ">" if e == "<" else "<"
    for off in offsets:
        if off + 8 > len(block):
            continue
        try:
            bio = io.BytesIO(block)
            bio.seek(off)
            d = _read_desc_spec(bio, alt_e, not rev)
            if isinstance(d, dict) and d:
                return d
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# Helpers binarios y decodificacion de canales (Raw / PackBits C / ZIP / ZIP+P)
# ---------------------------------------------------------------------------

def _decode_packbits_per_row(body: bytes, h: int, w: int, wide: bool, fe: str,
                             bps: int = 8) -> np.ndarray:
    """Fallback fila por fila de PackBits RLE (tolerante a padding por fila)."""
    bytes_per_row = w * (2 if bps == 16 else 1)
    rc_fmt = (fe + ("I" if wide else "H") * h)
    hdr_sz = h * (4 if wide else 2)
    row_counts = struct.unpack_from(rc_fmt, body, 0)
    pos = hdr_sz
    out = bytearray(h * bytes_per_row)
    dst = 0
    blen = len(body)
    for rc in row_counts:
        end = min(blen, pos + rc)
        row_end = dst + bytes_per_row
        p = pos
        while p < end and dst < row_end:
            n = body[p]
            p += 1
            if n < 128:
                cnt = min(n + 1, end - p, row_end - dst)
                out[dst:dst + cnt] = body[p:p + cnt]
                p += n + 1
                dst += cnt
            elif n > 128:
                if p >= end:
                    break
                cnt = min(257 - n, row_end - dst)
                out[dst:dst + cnt] = bytes((body[p],)) * cnt
                p += 1
                dst += cnt
        dst = row_end
        pos = end
    if bps == 16:
        arr16 = np.frombuffer(out, dtype=">u2").reshape(h, w)
        return (arr16 >> 8).astype(np.uint8)
    return np.frombuffer(out, dtype=np.uint8).reshape(h, w)


def decode_channel_bytes(raw_bytes: bytes, h: int, w: int, wide: bool,
                         fe: str, bps: int = 8) -> np.ndarray:
    """Decodifica un canal binario PSD/PSB/TIFF a ``uint8 (h, w)``."""
    if h <= 0 or w <= 0 or len(raw_bytes) < 2:
        return np.zeros((max(0, h), max(0, w)), dtype=np.uint8)
    comp = struct.unpack_from(fe + "H", raw_bytes, 0)[0]
    body = raw_bytes[2:]
    bpx = 2 if bps == 16 else 1

    if comp == 0:  # Raw
        expected = h * w * bpx
        if len(body) < expected:
            buf = body + b"\x00" * (expected - len(body))
        else:
            buf = body[:expected]
        if bps == 16:
            return (np.frombuffer(buf, dtype=">u2").reshape(h, w) >> 8).astype(np.uint8)
        return np.frombuffer(buf, dtype=np.uint8).reshape(h, w).copy()

    if comp == 1:  # PackBits RLE
        hdr_sz = h * (4 if wide else 2)
        if bps == 8 and len(body) > hdr_sz:
            try:
                # Decodificador PackBits en C dentro de Pillow (~100x mas rapido)
                im = Image.frombytes("L", (w, h), body[hdr_sz:], "packbits", "L")
                arr = np.frombuffer(im.tobytes(), dtype=np.uint8)
                if arr.size == h * w:
                    return arr.reshape(h, w)
            except Exception:
                pass
        return _decode_packbits_per_row(body, h, w, wide, fe, bps=bps)

    if comp in (2, 3):  # ZIP / ZIP + horizontal prediction
        raw = zlib.decompress(body)
        if bps == 16:
            arr = np.frombuffer(raw[:h * w * 2], dtype=">u2").reshape(h, w)
            if comp == 3:
                arr = np.cumsum(arr.astype(np.uint32), axis=1, dtype=np.uint32).astype(np.uint16)
            return (arr >> 8).astype(np.uint8)
        arr = np.frombuffer(raw[:h * w], dtype=np.uint8).reshape(h, w)
        if comp == 3:
            arr = (np.cumsum(arr.astype(np.uint16), axis=1) & 0xFF).astype(np.uint8)
        return arr

    # Compresion desconocida -> fallback seguro
    return np.zeros((h, w), dtype=np.uint8)


# ---------------------------------------------------------------------------
# Color helpers (conversion de descriptores Adobe a [0..1] aditivo-blanco)
# ---------------------------------------------------------------------------

def _descriptor_color_to_doc(clr: dict | None, n_ch: int) -> np.ndarray:
    """Convierte un color Adobe (CMYK/RGB/Gray/Lab) a vector ``float32 (n_ch,)``
    en el espacio interno del documento (CMYK: 1-ink; RGB: rgb/255)."""
    if not isinstance(clr, dict):
        return np.zeros(n_ch, dtype=np.float32) if n_ch == 3 else np.zeros(4, dtype=np.float32)

    space = clr.get("space")
    if not space:
        if "Cyn " in clr or "Cyn" in clr:
            space = "CMYK"
            clr = {
                "space": "CMYK",
                "C": clr.get("Cyn ", clr.get("Cyn", 0.0)),
                "M": clr.get("Mgnt", 0.0),
                "Y": clr.get("Ylw ", clr.get("Ylw", 0.0)),
                "K": clr.get("Blck", 0.0),
            }
        elif "Rd  " in clr or "R" in clr:
            space = "RGB"
            clr = {
                "space": "RGB",
                "R": clr.get("Rd  ", clr.get("R", 0.0)),
                "G": clr.get("Grn ", clr.get("G", 0.0)),
                "B": clr.get("Bl  ", clr.get("B", 0.0)),
            }
        elif "Gry " in clr or "K" in clr:
            space = "Gray"
            clr = {"space": "Gray", "K": clr.get("Gry ", clr.get("K", 0.0))}

    def _f(v, default=0.0):
        if isinstance(v, dict) and "value" in v:
            v = v["value"]
        try:
            return float(v)
        except (TypeError, ValueError):
            return float(default)

    if space == "CMYK":
        c = np.clip(_f(clr.get("C")) / 100.0, 0.0, 1.0)
        m = np.clip(_f(clr.get("M")) / 100.0, 0.0, 1.0)
        y = np.clip(_f(clr.get("Y")) / 100.0, 0.0, 1.0)
        k = np.clip(_f(clr.get("K")) / 100.0, 0.0, 1.0)
        if n_ch == 4:
            return np.array([1.0 - c, 1.0 - m, 1.0 - y, 1.0 - k], dtype=np.float32)
        # CMYK -> RGB aproximado
        r = (1.0 - c) * (1.0 - k)
        g = (1.0 - m) * (1.0 - k)
        b = (1.0 - y) * (1.0 - k)
        if n_ch == 1:
            return np.array([0.299 * r + 0.587 * g + 0.114 * b], dtype=np.float32)
        return np.array([r, g, b], dtype=np.float32)

    if space == "RGB":
        r = np.clip(_f(clr.get("R")) / 255.0, 0.0, 1.0)
        g = np.clip(_f(clr.get("G")) / 255.0, 0.0, 1.0)
        b = np.clip(_f(clr.get("B")) / 255.0, 0.0, 1.0)
        if n_ch == 3:
            return np.array([r, g, b], dtype=np.float32)
        if n_ch == 1:
            return np.array([0.299 * r + 0.587 * g + 0.114 * b], dtype=np.float32)
        # RGB -> CMYK aditivo-blanco (UCR basico consistente con Photoshop)
        k = 1.0 - max(r, g, b)
        if k >= 0.9999:
            return np.array([1.0, 1.0, 1.0, 0.0], dtype=np.float32)
        c = (1.0 - r - k) / (1.0 - k)
        m = (1.0 - g - k) / (1.0 - k)
        y = (1.0 - b - k) / (1.0 - k)
        return np.array([1.0 - c, 1.0 - m, 1.0 - y, 1.0 - k], dtype=np.float32)

    if space == "Gray":
        # En Adobe Gray descriptor, Gry es porcentaje de negro (0=blanco, 100=negro)
        k = np.clip(_f(clr.get("K")) / 100.0, 0.0, 1.0)
        if n_ch == 4:
            return np.array([1.0, 1.0, 1.0, 1.0 - k], dtype=np.float32)
        v = 1.0 - k
        return np.full(n_ch, v, dtype=np.float32)

    if space == "Lab":
        L = _f(clr.get("L"), 50.0)
        a = _f(clr.get("a"), 0.0)
        b_v = _f(clr.get("b"), 0.0)
        lab_px = np.array([[[
            np.clip(L * 255.0 / 100.0, 0, 255),
            np.clip(a + 128.0, 0, 255),
            np.clip(b_v + 128.0, 0, 255),
        ]]], dtype=np.uint8)
        rgb = cv2.cvtColor(lab_px, cv2.COLOR_Lab2RGB)[0, 0]
        return _descriptor_color_to_doc(
            {"space": "RGB", "R": float(rgb[0]), "G": float(rgb[1]), "B": float(rgb[2])},
            n_ch,
        )

    return np.zeros(n_ch, dtype=np.float32)


def _extract_unit_float(v: Any, default: float = 0.0) -> float:
    if isinstance(v, dict) and "value" in v:
        v = v["value"]
    try:
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _extract_fill_color(block: bytes) -> dict | None:
    for off in (0, 4, 8, 12, 16):
        parsed = INSP._desc_from_block(block, off)
        if parsed and isinstance(parsed[0], dict):
            desc = parsed[0]
            clr = INSP._color_from_desc(desc)
            if clr:
                return clr
    return None


def _extract_gradient(block: bytes) -> dict | None:
    for off in (0, 4, 8, 12, 16):
        parsed = INSP._desc_from_block(block, off)
        if parsed and isinstance(parsed[0], dict):
            desc = parsed[0]
            if "Grad" in desc or "Angl" in desc or "Type" in desc:
                return desc
    return None


def _extract_lfx2_full(block: bytes, fe: str = ">", rev: bool = False) -> dict | None:
    """Extrae TODOS los parametros de ``lfx2``/``lmfx`` (incl. FrFX, GrFl, ebbl)."""
    desc = _parse_desc_block(block, fe, rev, offsets=(8, 4, 0))
    if not desc:
        parsed = INSP._desc_from_block(block, 4) or INSP._desc_from_block(block, 0)
        desc = parsed[0] if parsed else None
    if not desc:
        return None
    master = desc.get("masterFXSwitch")
    scale = _extract_unit_float(desc.get("Scl "), 100.0)
    global_angle = _extract_unit_float(desc.get("gblA"), 120.0)
    effects = []

    def _collect(key: str, val: dict):
        en = val.get("enab", val.get("enabled"))
        if en is False:
            return
        if en is None and not val:
            return
        p = {}
        for k in ("Sz  ", "Opct", "Dstn", "blur", "Ckmt", "Angl", "Sftn", "Nose",
                  "Inpr", "Lghn", "lagl", "uglg", "Lald", "sdOp", "hglO",
                  "layerConceals", "Rvrs", "Algn", "Scl ", "Overprint"):
            if k in val:
                raw_v = val[k]
                if isinstance(raw_v, bool):
                    p[k.strip()] = raw_v
                else:
                    p[k.strip()] = _extract_unit_float(raw_v)
        for ek in ("Md  ", "Styl", "PntT", "GlwT", "glwS", "bvlS", "bvlT",
                   "bvlD", "hglM", "sdwM", "Type"):
            ev = val.get(ek)
            if isinstance(ev, dict) and ev.get("value"):
                p[ek.strip()] = str(ev["value"]).strip()
        for ck, outk in (("Clr ", "color"), ("hglC", "highlight_color"),
                         ("sdwC", "shadow_color")):
            c = INSP._color_from_desc(val.get(ck, {}))
            if c:
                p[outk] = c
        if isinstance(val.get("Grad"), dict):
            p["Grad"] = val["Grad"]
        effects.append({"key": key, "enabled": True, "params": p})

    fx_keys = ("DrSh", "IrSh", "OrGl", "IrGl", "SoFi", "GrFl", "FrFX", "ebbl")
    for k in fx_keys:
        v = desc.get(k)
        if isinstance(v, dict):
            _collect(k, v)
        multi = desc.get(k + "Multi")
        if isinstance(multi, list):
            for item in multi:
                if isinstance(item, dict):
                    _collect(k, item)
    return {
        "masterFXSwitch": True if master is None else bool(master),
        "scale": scale,
        "global_angle": global_angle,
        "effects": effects,
    }


def _extract_adjustment(key: str, block: bytes, fe: str, rev: bool = False) -> dict | None:
    """Parsea capas de ajuste comunes (brit, CgEd, levl, curv, hue2, nvrt, selc, vibr, blnc, blwh)."""
    if key == "nvrt":
        return {"type": "nvrt"}
    if key == "CgEd":
        d = _parse_desc_block(block, fe, rev, offsets=(4, 0, 8))
        if d:
            return {
                "type": "brit",
                "brightness": _extract_unit_float(d.get("Brgh"), 0.0),
                "contrast": _extract_unit_float(d.get("Cntr"), 0.0),
                "legacy": bool(d.get("useLegacy", False)),
            }
        return None
    if key == "brit" and len(block) >= 8:
        b_be, c_be = struct.unpack_from(">hh", block, 0)
        b_le, c_le = struct.unpack_from("<hh", block, 0)
        if abs(b_be) <= 150 and abs(c_be) <= 150:
            br, ct = b_be, c_be
        else:
            br, ct = b_le, c_le
        return {"type": "brit", "brightness": float(br), "contrast": float(ct), "legacy": True}
    if key == "levl" and len(block) >= 22:
        # 2 bytes version + 29 records of 5 uint16 (in_floor, in_ceil, out_floor, out_ceil, gamma*100)
        recs = []
        off = 2
        for ch_idx in range(min(5, (len(block) - 2) // 10)):
            in_lo, in_hi, out_lo, out_hi, gam = struct.unpack_from(">HHHHH", block, off)
            off += 10
            recs.append((in_lo, in_hi, out_lo, out_hi, max(10, gam) / 100.0))
        return {"type": "levl", "records": recs}
    if key == "curv" and len(block) >= 8:
        try:
            ver, = struct.unpack_from(">H", block, 0)
            # version 1 or 4: count/bitmap
            off = 2
            if ver == 4:
                count, = struct.unpack_from(">I", block, off)
                off += 4
                curves = {}
                for _ in range(min(count, 8)):
                    ch_id, pt_cnt = struct.unpack_from(">HH", block, off)
                    off += 4
                    pts = []
                    for _p in range(pt_cnt):
                        y_v, x_v = struct.unpack_from(">HH", block, off)
                        off += 4
                        pts.append((x_v, y_v))
                    curves[ch_id] = pts
                return {"type": "curv", "curves": curves}
            else:
                bitmap, = struct.unpack_from(">I", block, off)
                off += 4
                curves = {}
                for bit in range(16):
                    if bitmap & (1 << bit):
                        if off + 2 > len(block):
                            break
                        pt_cnt, = struct.unpack_from(">H", block, off)
                        off += 2
                        pts = []
                        for _p in range(pt_cnt):
                            if off + 4 > len(block):
                                break
                            y_v, x_v = struct.unpack_from(">HH", block, off)
                            off += 4
                            pts.append((x_v, y_v))
                        curves[bit] = pts
                return {"type": "curv", "curves": curves}
        except Exception:
            return None
    if key == "hue2" and len(block) >= 10:
        try:
            ver, colorize = struct.unpack_from(">HB", block, 0)
            # 1 byte pad + 3 int16 colorization (H, S, L) + 3 int16 master (H, S, L)
            c_h, c_s, c_l = struct.unpack_from(">hhh", block, 4)
            m_h, m_s, m_l = struct.unpack_from(">hhh", block, 10)
            return {
                "type": "hue2",
                "colorize": bool(colorize),
                "colorize_hsl": (c_h, c_s, c_l),
                "master_hsl": (m_h, m_s, m_l),
            }
        except Exception:
            return None
    if key == "vibr":
        parsed = INSP._desc_from_block(block, 4) or INSP._desc_from_block(block, 0)
        if parsed:
            d = parsed[0]
            return {
                "type": "vibr",
                "vibrance": _extract_unit_float(d.get("vibrance"), 0.0),
                "saturation": _extract_unit_float(d.get("Strt"), 0.0),
            }
    if key == "thrs" and len(block) >= 2:
        lvl, = struct.unpack_from(">H", block, 0)
        return {"type": "thrs", "level": int(lvl)}
    if key == "post" and len(block) >= 2:
        lvls, = struct.unpack_from(">H", block, 0)
        return {"type": "post", "levels": max(2, int(lvls))}
    if key == "expA" and len(block) >= 14:
        _ver, exp, offset, gamma = struct.unpack_from(">Hfff", block, 0)
        return {"type": "expA", "exposure": exp, "offset": offset, "gamma": gamma}
    return {"type": key}


# ---------------------------------------------------------------------------
# Vector Mask (vsms / vmsk) & Vector Stroke (vstk)
# ---------------------------------------------------------------------------

def _fixed_8_24(val: int) -> float:
    return float(val) / 16777216.0


def parse_vector_mask(raw: bytes, rev: bool = False) -> dict | None:
    """Parsea un bloque ``vsms`` / ``vmsk`` en subpaths Bezier normalizados."""
    if not raw or len(raw) < 8:
        return None
    # En ISD invertido los campos de header de vsms van en LE, pero los path records
    # (26 bytes cada uno) en Photoshop pueden ir en BE o LE; detectamos por selector!
    ver_be, flags_be = struct.unpack_from(">II", raw, 0)
    ver_le, flags_le = struct.unpack_from("<II", raw, 0)
    if ver_be == 3:
        e_hdr = ">"
        flags = flags_be
    elif ver_le == 3:
        e_hdr = "<"
        flags = flags_le
    else:
        e_hdr = "<" if rev else ">"
        flags = flags_le if rev else flags_be

    data = raw[8:]
    n_rec = len(data) // 26
    if n_rec == 0:
        return None

    # Detecta endianness de los registros de path de 26 bytes
    sel_be = struct.unpack_from(">H", data, 0)[0]
    sel_le = struct.unpack_from("<H", data, 0)[0]
    if sel_be in (0, 3, 6, 7, 8) and sel_le not in (0, 3, 6, 7, 8):
        pe = ">"
    elif sel_le in (0, 3, 6, 7, 8) and sel_be not in (0, 3, 6, 7, 8):
        pe = "<"
    else:
        pe = e_hdr

    subpaths = []
    initial_fill_all = False
    i = 0
    while i < n_rec:
        off = i * 26
        sel = struct.unpack_from(pe + "H", data, off)[0]
        if sel == 8:
            val = struct.unpack_from(pe + "H", data, off + 2)[0]
            initial_fill_all = bool(val)
            i += 1
        elif sel in (0, 3):
            closed = (sel == 0)
            count = struct.unpack_from(pe + "H", data, off + 2)[0]
            op = struct.unpack_from(pe + "H", data, off + 4)[0]
            knots = []
            i += 1
            for _ in range(count):
                if i >= n_rec:
                    break
                koff = i * 26
                ksel = struct.unpack_from(pe + "H", data, koff)[0]
                if ksel not in (1, 2, 4, 5):
                    break
                y0, x0, y1, x1, y2, x2 = struct.unpack_from(pe + "iiiiii", data, koff + 2)
                knots.append((
                    (_fixed_8_24(x0), _fixed_8_24(y0)),  # in control
                    (_fixed_8_24(x1), _fixed_8_24(y1)),  # anchor
                    (_fixed_8_24(x2), _fixed_8_24(y2)),  # out control
                ))
                i += 1
            if knots:
                subpaths.append({"closed": closed, "op": op, "knots": knots})
        else:
            i += 1

    return {
        "invert": bool(flags & 1),
        "not_link": bool(flags & 2),
        "disable": bool(flags & 4),
        "initial_fill_all": initial_fill_all,
        "subpaths": subpaths,
    }


def _sample_bezier_subpath(knots: list, closed: bool, doc_w: int, doc_h: int) -> np.ndarray:
    """Muestrea un subpath Bezier cubico a un poligono de puntos ``float32 (M, 2)``."""
    pts = []
    n = len(knots)
    seg_count = n if closed else max(0, n - 1)
    for idx in range(seg_count):
        _, a0, out0 = knots[idx]
        in1, a1, _ = knots[(idx + 1) % n]
        p0 = (a0[0] * doc_w, a0[1] * doc_h)
        c1 = (out0[0] * doc_w, out0[1] * doc_h)
        c2 = (in1[0] * doc_w, in1[1] * doc_h)
        p3 = (a1[0] * doc_w, a1[1] * doc_h)
        # Linea recta si controles coinciden con anclas
        if (abs(c1[0] - p0[0]) < 0.05 and abs(c1[1] - p0[1]) < 0.05
                and abs(c2[0] - p3[0]) < 0.05 and abs(c2[1] - p3[1]) < 0.05):
            pts.append(p0)
        else:
            chord = math.hypot(p3[0] - p0[0], p3[1] - p0[1])
            steps = int(max(6, min(48, chord / 4.0)))
            for s in range(steps):
                t = s / float(steps)
                u = 1.0 - t
                x = u * u * u * p0[0] + 3 * u * u * t * c1[0] + 3 * u * t * t * c2[0] + t * t * t * p3[0]
                y = u * u * u * p0[1] + 3 * u * u * t * c1[1] + 3 * u * t * t * c2[1] + t * t * t * p3[1]
                pts.append((x, y))
    if not closed and n > 0:
        a_last = knots[-1][1]
        pts.append((a_last[0] * doc_w, a_last[1] * doc_h))
    if not pts:
        return np.zeros((0, 2), dtype=np.float32)
    return np.asarray(pts, dtype=np.float32)


def _rasterize_vector_mask_with_full_bounds(
    vmask: dict, doc_w: int, doc_h: int,
    clip_rows: tuple[int, int] | None = None,
) -> tuple[np.ndarray, tuple[int, int, int, int], tuple[int, int]]:
    """Rasteriza ``vmask`` devolviendo ``(alpha, (top, left, bottom, right), (full_top, full_bottom))``.

    ``clip_rows`` limita la rasterizacion a esas filas del documento (bandas): el
    ROI devuelto es la interseccion y el resultado es identico al recorte del ROI
    completo (OpenCV rellena por pixel, sin dependencia entre filas).
    """
    if not vmask or vmask.get("disable"):
        return np.zeros((0, 0), dtype=np.float32), (0, 0, 0, 0), (0, 0)
    subpaths = vmask.get("subpaths") or []
    if not subpaths:
        return np.zeros((0, 0), dtype=np.float32), (0, 0, 0, 0), (0, 0)

    polys = []
    min_x, min_y = doc_w, doc_h
    max_x, max_y = 0, 0
    for sp in subpaths:
        poly = _sample_bezier_subpath(sp["knots"], sp["closed"], doc_w, doc_h)
        if poly.shape[0] < 3:
            continue
        polys.append((sp, poly))
        min_x = min(min_x, int(math.floor(poly[:, 0].min())) - 2)
        min_y = min(min_y, int(math.floor(poly[:, 1].min())) - 2)
        max_x = max(max_x, int(math.ceil(poly[:, 0].max())) + 2)
        max_y = max(max_y, int(math.ceil(poly[:, 1].max())) + 2)

    if not polys:
        return np.zeros((0, 0), dtype=np.float32), (0, 0, 0, 0), (0, 0)

    invert = bool(vmask.get("invert")) or bool(vmask.get("initial_fill_all"))
    if invert:
        top, left, bottom, right = 0, 0, doc_h, doc_w
    else:
        left = max(0, min_x)
        top = max(0, min_y)
        right = min(doc_w, max_x)
        bottom = min(doc_h, max_y)
    if bottom <= top or right <= left:
        return np.zeros((0, 0), dtype=np.float32), (0, 0, 0, 0), (0, 0)

    # El rasterizado AA de OpenCV no es invariante al trasladar el poligono si el
    # ROI lo recorta: se dibuja sobre el ROI completo del poligono (igual que sin
    # bandas) y se devuelven solo las filas pedidas.
    full_top, full_bottom = top, bottom
    if clip_rows is not None:
        top = max(top, int(clip_rows[0]))
        bottom = min(bottom, int(clip_rows[1]))
        if bottom <= top:
            return np.zeros((0, 0), dtype=np.float32), (0, 0, 0, 0), (full_top, full_bottom)

    rh, rw = full_bottom - full_top, right - left
    mask = np.full((rh, rw), 255 if vmask.get("initial_fill_all") else 0, dtype=np.uint8)
    shift = np.array([[left, full_top]], dtype=np.float32)

    for idx, (sp, poly) in enumerate(polys):
        op = sp.get("op", 1)
        # Primer subpath con initial_fill_all=False siempre combina (op 1 o 0)
        pts_i = np.round((poly - shift) * 16.0).astype(np.int32)
        sub_m = np.zeros((rh, rw), dtype=np.uint8)
        cv2.fillPoly(sub_m, [pts_i], 255, lineType=cv2.LINE_AA, shift=4)
        if idx == 0 and not vmask.get("initial_fill_all"):
            mask = sub_m
        elif op == 0:  # exclude / xor
            mask = cv2.bitwise_xor(mask, sub_m)
        elif op == 2:  # subtract
            mask = np.minimum(mask, 255 - sub_m)
        elif op == 3:  # intersect
            mask = np.minimum(mask, sub_m)
        else:  # 1 = combine / union
            mask = np.maximum(mask, sub_m)

    if vmask.get("invert"):
        mask = 255 - mask
    if clip_rows is not None:
        mask = mask[top - full_top:bottom - full_top]
    out = mask.astype(np.float32)
    out /= 255.0
    return out, (top, left, bottom, right), (full_top, full_bottom)


def rasterize_vector_mask(
    vmask: dict, doc_w: int, doc_h: int,
    clip_rows: tuple[int, int] | None = None,
) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """Rasteriza ``vmask`` devolviendo ``(alpha_float32_roi, (top, left, bottom, right))``."""
    out, bounds, _full_v = _rasterize_vector_mask_with_full_bounds(
        vmask, doc_w, doc_h, clip_rows=clip_rows,
    )
    return out, bounds


def rasterize_vector_stroke_paths(
    vmask: dict, doc_w: int, doc_h: int, sw_px: float, scale: float = 1.0,
    clip_rows: tuple[int, int] | None = None,
) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """Rasteriza el trazo vectorial directo de subpaths abiertos o cerrados (incluye lineas de 2 puntos).

    Usa polilineas anti-aliased con supersampling 2x para respetar ``closed=False``
    sin cerrar artificialmente lineas abiertas ni producir bordes dentados.
    """
    if not vmask or vmask.get("disable") or sw_px <= 0.05:
        return np.zeros((0, 0), dtype=np.float32), (0, 0, 0, 0)
    subpaths = vmask.get("subpaths") or []
    if not subpaths:
        return np.zeros((0, 0), dtype=np.float32), (0, 0, 0, 0)

    out_w = max(1, int(round(doc_w * scale))) if scale < 0.9999 else doc_w
    out_h = max(1, int(round(doc_h * scale))) if scale < 0.9999 else doc_h
    pad = int(math.ceil(sw_px)) + 3

    polylines = []
    min_x, min_y = out_w, out_h
    max_x, max_y = 0, 0
    for sp in subpaths:
        closed = bool(sp.get("closed", True))
        poly = _sample_bezier_subpath(sp["knots"], closed, doc_w, doc_h)
        if poly.shape[0] < 2:
            continue
        if scale < 0.9999:
            poly = poly * np.float32(scale)
        polylines.append((closed, poly))
        min_x = min(min_x, int(math.floor(poly[:, 0].min())) - pad)
        min_y = min(min_y, int(math.floor(poly[:, 1].min())) - pad)
        max_x = max(max_x, int(math.ceil(poly[:, 0].max())) + pad)
        max_y = max(max_y, int(math.ceil(poly[:, 1].max())) + pad)

    if not polylines:
        return np.zeros((0, 0), dtype=np.float32), (0, 0, 0, 0)

    left = max(0, min_x)
    top = max(0, min_y)
    right = min(out_w, max_x)
    bottom = min(out_h, max_y)
    if bottom <= top or right <= left:
        return np.zeros((0, 0), dtype=np.float32), (0, 0, 0, 0)

    # Igual que la mascara vectorial: se dibuja el ROI completo (sin recorte, que
    # alteraria el AA) y se devuelven solo las filas pedidas.
    full_top, full_bottom = top, bottom
    if clip_rows is not None:
        top = max(top, int(clip_rows[0]))
        bottom = min(bottom, int(clip_rows[1]))
        if bottom <= top:
            return np.zeros((0, 0), dtype=np.float32), (0, 0, 0, 0)

    rh, rw = full_bottom - full_top, right - left
    ss = 2
    hi = np.zeros((rh * ss, rw * ss), dtype=np.uint8)
    shift = np.array([[left, full_top]], dtype=np.float32)
    thick = max(1, int(round(sw_px * ss)))
    for closed, poly in polylines:
        pts_i = np.round((poly - shift) * float(ss * 16)).astype(np.int32)
        cv2.polylines(hi, [pts_i], isClosed=closed, color=255,
                      thickness=thick, lineType=cv2.LINE_AA, shift=4)
    lo = cv2.resize(hi, (rw, rh), interpolation=cv2.INTER_AREA)
    if clip_rows is not None:
        lo = lo[top - full_top:bottom - full_top]
    return lo.astype(np.float32) / 255.0, (top, left, bottom, right)


# ---------------------------------------------------------------------------
# Modos de fusion Photoshop (vectorizados en NumPy [0..1])
# ---------------------------------------------------------------------------

def _lum_rgb(c: np.ndarray) -> np.ndarray:
    return 0.30 * c[..., 0] + 0.59 * c[..., 1] + 0.11 * c[..., 2]


def _clip_color_rgb(c: np.ndarray) -> np.ndarray:
    l = _lum_rgb(c)[..., None]
    n = c.min(axis=-1, keepdims=True)
    x = c.max(axis=-1, keepdims=True)
    out = c.copy()
    lo = n < 0.0
    if np.any(lo):
        denom = np.where(l - n > 1e-6, l - n, 1.0)
        out = np.where(lo, l + ((out - l) * l) / denom, out)
    hi = x > 1.0
    if np.any(hi):
        denom = np.where(x - l > 1e-6, x - l, 1.0)
        out = np.where(hi, l + ((out - l) * (1.0 - l)) / denom, out)
    return np.clip(out, 0.0, 1.0)


def _set_lum_rgb(c: np.ndarray, l: np.ndarray) -> np.ndarray:
    d = l[..., None] - _lum_rgb(c)[..., None]
    return _clip_color_rgb(c + d)


def _sat_rgb(c: np.ndarray) -> np.ndarray:
    return c.max(axis=-1) - c.min(axis=-1)


def _set_sat_rgb(c: np.ndarray, s: np.ndarray) -> np.ndarray:
    cmin = c.min(axis=-1, keepdims=True)
    cmax = c.max(axis=-1, keepdims=True)
    cur_s = cmax - cmin
    scale = np.where(cur_s > 1e-6, s[..., None] / np.where(cur_s > 1e-6, cur_s, 1.0), 0.0)
    return np.where(cur_s > 1e-6, (c - cmin) * scale, 0.0)


def _blend_hsl(dst: np.ndarray, src: np.ndarray, mode: str) -> np.ndarray:
    """Modos HSL no separables (hue/sat/colr/lum) tanto en RGB como en CMYK."""
    n_ch = dst.shape[-1]
    if n_ch == 4:
        # En CMYK aditivo-blanco: (C_inv, M_inv, Y_inv) * K_inv ~ RGB lineal
        dk = np.clip(dst[..., 3:4], 1e-5, 1.0)
        sk = np.clip(src[..., 3:4], 1e-5, 1.0)
        d_rgb = dst[..., :3] * dk
        s_rgb = src[..., :3] * sk
        res_rgb = _blend_hsl(d_rgb, s_rgb, mode)
        # Reproyecta conservando el canal K del destino o origen segun el modo
        out_k = sk if mode == "lum" else dk
        out_cmy = np.clip(res_rgb / np.maximum(out_k, 1e-4), 0.0, 1.0)
        return np.concatenate([out_cmy, out_k], axis=-1)
    if n_ch != 3:
        return src
    if mode == "lum":
        return _set_lum_rgb(dst, _lum_rgb(src))
    if mode == "colr":
        return _set_lum_rgb(src, _lum_rgb(dst))
    if mode == "sat":
        return _set_lum_rgb(_set_sat_rgb(dst, _sat_rgb(src)), _lum_rgb(dst))
    if mode == "hue":
        return _set_lum_rgb(_set_sat_rgb(src, _sat_rgb(dst)), _lum_rgb(dst))
    return src


def blend_colors(dst: np.ndarray, src: np.ndarray, mode: str) -> np.ndarray:
    """Aplica el modo de fusion Photoshop ``mode`` sobre ``dst, src in [0..1]``."""
    m = (mode or "norm").strip()
    if m in ("norm", "pass", "diss"):
        return src
    if m == "mul":
        return dst * src
    if m == "scrn":
        return 1.0 - (1.0 - dst) * (1.0 - src)
    if m == "over":
        return np.where(dst <= 0.5, 2.0 * dst * src, 1.0 - 2.0 * (1.0 - dst) * (1.0 - src))
    if m == "hLit":
        return np.where(src <= 0.5, 2.0 * dst * src, 1.0 - 2.0 * (1.0 - dst) * (1.0 - src))
    if m == "sLit":
        d_f = np.where(dst <= 0.25, ((16.0 * dst - 12.0) * dst + 4.0) * dst, np.sqrt(np.maximum(dst, 0.0)))
        return np.where(
            src <= 0.5,
            dst - (1.0 - 2.0 * src) * dst * (1.0 - dst),
            dst + (2.0 * src - 1.0) * (d_f - dst),
        )
    if m == "dark":
        return np.minimum(dst, src)
    if m == "lite":
        return np.maximum(dst, src)
    if m == "lbrn":
        return np.clip(dst + src - 1.0, 0.0, 1.0)
    if m == "lddg":
        return np.clip(dst + src, 0.0, 1.0)
    if m == "div":  # Color Dodge
        return np.where(src >= 1.0 - 1e-6, 1.0, np.clip(dst / np.maximum(1.0 - src, 1e-6), 0.0, 1.0))
    if m == "idiv":  # Color Burn
        return np.where(src <= 1e-6, 0.0, np.clip(1.0 - (1.0 - dst) / np.maximum(src, 1e-6), 0.0, 1.0))
    if m == "fdiv":  # Divide
        return np.where(src <= 1e-6, 1.0, np.clip(dst / np.maximum(src, 1e-6), 0.0, 1.0))
    if m == "fsub":  # Subtract
        return np.clip(dst - src, 0.0, 1.0)
    if m == "diff":
        return np.abs(dst - src)
    if m == "smud":  # Exclusion
        return dst + src - 2.0 * dst * src
    if m == "vLit":
        lo = np.where(src <= 1e-6, 0.0, np.clip(1.0 - (1.0 - dst) / np.maximum(2.0 * src, 1e-6), 0.0, 1.0))
        hi = np.where(src >= 1.0 - 1e-6, 1.0, np.clip(dst / np.maximum(2.0 * (1.0 - src), 1e-6), 0.0, 1.0))
        return np.where(src <= 0.5, lo, hi)
    if m == "lLit":
        return np.clip(dst + 2.0 * src - 1.0, 0.0, 1.0)
    if m == "pLit":
        return np.where(src <= 0.5, np.minimum(dst, 2.0 * src), np.maximum(dst, 2.0 * src - 1.0))
    if m == "hMix":
        return np.where(dst + src >= 1.0, 1.0, 0.0)
    if m in ("dkCl", "lgCl"):
        if dst.shape[-1] == 4:
            dl = _lum_rgb(dst[..., :3] * dst[..., 3:4])
            sl = _lum_rgb(src[..., :3] * src[..., 3:4])
        elif dst.shape[-1] == 3:
            dl = _lum_rgb(dst)
            sl = _lum_rgb(src)
        else:
            dl, sl = dst[..., 0], src[..., 0]
        cond = (sl < dl)[..., None] if m == "dkCl" else (sl > dl)[..., None]
        return np.where(cond, src, dst)
    if m in ("hue", "sat", "colr", "lum"):
        return _blend_hsl(dst, src, m)
    return src


_ONE32 = np.float32(1.0)
_OPAQUE = 0.9999


def composite_over(canvas_c: np.ndarray, canvas_a: np.ndarray,
                   src_c: np.ndarray, src_a: np.ndarray,
                   top: int, left: int, mode: str = "norm") -> None:
    """Mezcla ``(src_c, src_a)`` sobre ``(canvas_c, canvas_a)`` en ``(top, left)``.

    Rutas rapidas: fuente 100% opaca (copia directa), lienzo 100% opaco (lerp
    in-place float32 sin divisiones, valido para cualquier modo de fusion) y
    Porter-Duff general en float32.
    """
    if src_c.size == 0 or src_a.size == 0:
        return
    ch, cw = canvas_c.shape[:2]
    sh, sw = src_c.shape[:2]

    y0 = max(0, top)
    x0 = max(0, left)
    y1 = min(ch, top + sh)
    x1 = min(cw, left + sw)
    if y1 <= y0 or x1 <= x0:
        return

    sy0, sx0 = y0 - top, x0 - left
    sy1, sx1 = sy0 + (y1 - y0), sx0 + (x1 - x0)

    roi_h = y1 - y0
    roi_w = x1 - x0
    is_norm = (mode or "norm") in ("norm", "pass", "diss")
    # Procesa en franjas horizontales cuando el ROI es grande para evitar picos de varios GB en float32
    strip_h = 256 if (roi_h * roi_w > 500_000) else roi_h
    for off_y in range(0, roi_h, strip_h):
        dy0 = y0 + off_y
        dy1 = min(y1, dy0 + strip_h)
        ly0 = sy0 + off_y
        ly1 = ly0 + (dy1 - dy0)

        sa = src_a[ly0:ly1, sx0:sx1]
        sa_max = float(sa.max())
        if sa_max <= 1e-6:
            continue
        sa_min = float(sa.min())
        if sa_max > 1.0 or sa_min < 0.0:
            sa = np.clip(sa, 0.0, 1.0)

        sc = src_c[ly0:ly1, sx0:sx1]
        dc = canvas_c[dy0:dy1, x0:x1]

        if is_norm and sa_min >= _OPAQUE:
            # Fast Path A: la fuente tapa por completo -> copia directa, alfa = 1
            dc[...] = sc
            canvas_a[dy0:dy1, x0:x1] = _ONE32
            continue

        da = canvas_a[dy0:dy1, x0:x1]
        da_min = float(da.min())
        if da_min >= _OPAQUE:
            # Fast Path B: lienzo opaco -> lerp in-place float32 sin divisiones
            sa32 = sa if sa.dtype == np.float32 else sa.astype(np.float32)
            sc32 = sc if sc.dtype == np.float32 else sc.astype(np.float32)
            if is_norm:
                diff = sc32 - dc
            else:
                diff = blend_colors(dc, sc32, mode)
                if diff is sc32:  # blend desconocido devuelve el origen: no mutarlo
                    diff = sc32 - dc
                else:
                    diff -= dc
            diff *= sa32[..., None]
            dc += diff
            continue
        if is_norm:
            if float(da.max()) <= 1e-6:
                # Fast Path C0: lienzo vacio -> pintar la fuente (respeta pixeles con sa=0)
                if sa_min <= 1e-6:
                    dc[...] = np.where(sa[..., None] > 1e-6, sc, dc)
                else:
                    dc[...] = sc
                da[...] = sa
                continue

        sa32 = sa if sa.dtype == np.float32 else sa.astype(np.float32)
        sc32 = sc if sc.dtype == np.float32 else sc.astype(np.float32)
        one = _ONE32
        da3 = da[..., None]
        sa3 = sa32[..., None]
        one_minus_sa = one - sa32
        out_a = sa32 + da * one_minus_sa
        if is_norm:
            # W3C con blend normal se reduce a: num = sa*sc + (1-sa)*da*dc
            num = sa3 * sc32 + (one_minus_sa * da)[..., None] * dc
        else:
            blended = blend_colors(dc, sc32, mode)
            num = sa3 * ((one - da3) * sc32 + da3 * blended) + (one - sa3) * da3 * dc
        safe_a = np.maximum(out_a, 1e-6)[..., None]
        out_c = num
        np.divide(out_c, safe_a, out=out_c)
        np.clip(out_c, 0.0, 1.0, out=out_c)
        np.copyto(dc, out_c, where=out_a[..., None] > 1e-6)
        da[...] = out_a


# ---------------------------------------------------------------------------
# Efectos de capa Photoshop (lfx2/lmfx) en OpenCV C++ + NumPy
# ---------------------------------------------------------------------------

def _blur_alpha(alpha: np.ndarray, size_px: float, spread_pct: float = 0.0) -> np.ndarray:
    """Blur + spread/choke estilo Photoshop (OpenCV C++ GaussianBlur + dilate)."""
    out = alpha.astype(np.float32, copy=True)
    if size_px <= 0.25:
        return out
    spread = np.clip(spread_pct / 100.0, 0.0, 1.0)
    if spread > 0.01:
        r_dil = max(1, int(round(size_px * spread * 0.5)))
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r_dil + 1, 2 * r_dil + 1))
        out = cv2.dilate(out, k)
    eff_blur = size_px * (1.0 - 0.85 * spread)
    sigma = max(0.3, eff_blur * 0.42)
    if eff_blur > 0.25:
        ksize = int(math.ceil(sigma * 3.0)) * 2 + 1
        out = cv2.GaussianBlur(out, (ksize, ksize), sigmaX=sigma, sigmaY=sigma,
                               borderType=cv2.BORDER_CONSTANT)
    return np.clip(out, 0.0, 1.0)


def _fx_blend_name(ps_enum: str | None, default: str = "norm") -> str:
    mapping = {
        "Nrml": "norm", "Mltp": "mul", "Scrn": "scrn", "Ovrl": "over",
        "SftL": "sLit", "HrdL": "hLit", "Drkn": "dark", "Lghn": "lite",
        "CDdg": "div", "CBrn": "idiv", "linearBurn": "lbrn", "linearDodge": "lddg",
        "Dfrn": "diff", "Xclu": "smud", "H   ": "hue", "Strt": "sat",
        "Clr ": "colr", "Lmns": "lum", "divide": "fdiv", "blendDivide": "fdiv",
        "subtract": "fsub", "darkerColor": "dkCl", "lighterColor": "lgCl",
    }
    return mapping.get((ps_enum or "").strip(), mapping.get(ps_enum or "", default))


def _render_gradient_array(grad_desc: dict, h: int, w: int, angle_deg: float,
                           n_ch: int, reverse: bool = False,
                           origin_y: int = 0, full_h: int | None = None) -> np.ndarray:
    """Genera un gradiente lineal simple en el espacio del documento.

    ``origin_y``/``full_h`` permiten renderizar solo un bloque de filas de un
    gradiente mas alto conservando exactamente sus valores (bandas).
    """
    stops_raw = (grad_desc or {}).get("Clrs") or []
    stops = []
    for st in stops_raw:
        if not isinstance(st, dict):
            continue
        loc = _extract_unit_float(st.get("Lctn"), 0.0) / 4096.0
        clr = _descriptor_color_to_doc(INSP._color_from_desc(st.get("Clr ", {})), n_ch)
        stops.append((float(np.clip(loc, 0.0, 1.0)), clr))
    if not stops:
        stops = [(0.0, np.zeros(n_ch, dtype=np.float32)), (1.0, np.ones(n_ch, dtype=np.float32))]
    stops.sort(key=lambda x: x[0])
    if reverse:
        stops = [(1.0 - loc, clr) for loc, clr in reversed(stops)]

    rad = math.radians(angle_deg)
    cos_r, sin_r = math.cos(rad), math.sin(rad)
    full_h = h if full_h is None else int(full_h)
    denom_y = max(1.0, full_h - 1.0)
    denom_x = max(1.0, w - 1.0)

    locs = np.array([s[0] for s in stops], dtype=np.float32)
    vals = [np.array([s[1][c] for s in stops], dtype=np.float32) for c in range(n_ch)]
    out = np.empty((h, w, n_ch), dtype=np.float32)
    xx = np.arange(w, dtype=np.float32) / denom_x - 0.5
    block = 256
    for by in range(0, h, block):
        be = min(h, by + block)
        yy = np.arange(origin_y + by, origin_y + be, dtype=np.float32) / denom_y - 0.5
        yn = yy[:, None]
        proj = xx[None, :] * cos_r - yn * sin_r + 0.5
        t = np.clip(proj, 0.0, 1.0)
        for c in range(n_ch):
            out[by:be, :, c] = np.interp(t, locs, vals[c])
    return out


def composite_layer_with_effects(
    canvas_c: np.ndarray,
    canvas_a: np.ndarray,
    src_c: np.ndarray,
    src_a: np.ndarray,
    top: int,
    left: int,
    blend_mode: str,
    opacity: float,
    fill_opacity: float,
    effects: dict | None,
    grad_origin_y: int = 0,
    grad_full_h: int | None = None,
) -> None:
    """Compone una capa junto con todos sus efectos ``lfx2`` activos."""
    n_ch = canvas_c.shape[-1]
    eff_list = []
    global_angle = 120.0
    if isinstance(effects, dict) and effects.get("masterFXSwitch", True):
        eff_list = [fx for fx in (effects.get("effects") or []) if fx.get("enabled", True)]
        global_angle = float(effects.get("global_angle", 120.0))

    if not eff_list:
        composite_over(canvas_c, canvas_a, src_c, src_a * (opacity * fill_opacity), top, left, blend_mode)
        return

    sh, sw = src_a.shape
    if src_a.dtype == np.float32 and float(src_a.min()) >= 0.0 and float(src_a.max()) <= 1.0:
        base_a = src_a
    else:
        base_a = np.clip(src_a, 0.0, 1.0)

    # 1) Efectos DETRAS de la capa: Drop Shadow (DrSh) y Outer Glow (OrGl)
    for fx in eff_list:
        k = fx["key"]
        p = fx.get("params") or {}
        if k == "DrSh":
            dist = float(p.get("Dstn", 0.0))
            blur_sz = float(p.get("blur", 0.0))
            spread = float(p.get("Ckmt", 0.0))
            ang = global_angle if p.get("uglg", True) else float(p.get("lagl", global_angle))
            op = float(p.get("Opct", 75.0)) / 100.0 * opacity
            md = _fx_blend_name(p.get("Md"), "mul")
            clr = _descriptor_color_to_doc(p.get("color"), n_ch)
            rad = math.radians(ang)
            dx = int(round(-math.cos(rad) * dist))
            dy = int(round(math.sin(rad) * dist))
            pad = int(math.ceil(blur_sz * 1.5)) + 4
            padded = cv2.copyMakeBorder(base_a, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0.0)
            sh_a = _blur_alpha(padded, blur_sz, spread)
            del padded
            if p.get("layerConceals", True):
                # Recorta el interior si layerConceals esta activo y fill_opacity < 1
                if fill_opacity < 0.999:
                    orig_pad = cv2.copyMakeBorder(base_a, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0.0)
                    # Desplaza en direccion contraria para coincidir con el canvas
                    sh_h, sh_w = sh_a.shape
                    M = np.float32([[1, 0, -dx], [0, 1, -dy]])
                    aligned = cv2.warpAffine(orig_pad, M, (sh_w, sh_h), borderValue=0.0)
                    del orig_pad
                    sh_a = sh_a * (1.0 - aligned)
                    del aligned
            sh_c = np.broadcast_to(clr[None, None, :], (sh_a.shape[0], sh_a.shape[1], n_ch))
            composite_over(canvas_c, canvas_a, sh_c, sh_a * op, top - pad + dy, left - pad + dx, md)
            del sh_a, sh_c

        elif k == "OrGl":
            blur_sz = float(p.get("blur", 5.0))
            spread = float(p.get("Ckmt", 0.0))
            op = float(p.get("Opct", 75.0)) / 100.0 * opacity
            md = _fx_blend_name(p.get("Md"), "scrn")
            clr = _descriptor_color_to_doc(p.get("color"), n_ch)
            pad = int(math.ceil(blur_sz * 1.5)) + 4
            padded = cv2.copyMakeBorder(base_a, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0.0)
            gl_a = _blur_alpha(padded, blur_sz, spread)
            del padded
            gl_c = np.broadcast_to(clr[None, None, :], (gl_a.shape[0], gl_a.shape[1], n_ch))
            composite_over(canvas_c, canvas_a, gl_c, gl_a * op, top - pad, left - pad, md)
            del gl_a, gl_c

    # 2) Modificaciones SOBRE el relleno de la capa (SoFi, GrFl, IrSh, IrGl, ebbl)
    has_overlay = any(fx["key"] in ("SoFi", "GrFl") for fx in eff_list)
    modifies_fill = any(fx["key"] in ("SoFi", "GrFl", "IrSh", "IrGl", "ebbl") for fx in eff_list)
    layer_c = src_c.copy() if modifies_fill else src_c
    layer_a = base_a * (opacity * fill_opacity)
    if has_overlay and fill_opacity < 0.01:
        # En Photoshop, SoFi/GrFl siguen visibles aunque fill_opacity=0
        layer_a = base_a * opacity

    for fx in eff_list:
        k = fx["key"]
        p = fx.get("params") or {}
        if k == "SoFi":
            op = float(p.get("Opct", 100.0)) / 100.0
            md = _fx_blend_name(p.get("Md"), "norm")
            clr = _descriptor_color_to_doc(p.get("color"), n_ch)
            ov = np.broadcast_to(clr[None, None, :], (sh, sw, n_ch))
            blended = blend_colors(layer_c, ov, md)
            layer_c = layer_c * (1.0 - op) + blended * op
            del blended

        elif k == "GrFl":
            op = float(p.get("Opct", 100.0)) / 100.0
            md = _fx_blend_name(p.get("Md"), "norm")
            ang = float(p.get("Angl", 90.0))
            rev_g = bool(p.get("Rvrs", False))
            grad = _render_gradient_array(
                p.get("Grad"), sh, sw, ang, n_ch, reverse=rev_g,
                origin_y=grad_origin_y, full_h=grad_full_h,
            )
            blended = blend_colors(layer_c, grad, md)
            layer_c = layer_c * (1.0 - op) + blended * op
            del grad, blended

        elif k == "IrSh":
            dist = float(p.get("Dstn", 5.0))
            blur_sz = float(p.get("blur", 5.0))
            choke = float(p.get("Ckmt", 0.0))
            ang = global_angle if p.get("uglg", True) else float(p.get("lagl", global_angle))
            op = float(p.get("Opct", 75.0)) / 100.0
            md = _fx_blend_name(p.get("Md"), "mul")
            clr = _descriptor_color_to_doc(p.get("color"), n_ch)
            rad = math.radians(ang)
            dx = int(round(-math.cos(rad) * dist))
            dy = int(round(math.sin(rad) * dist))
            inv_a = 1.0 - base_a
            M = np.float32([[1, 0, dx], [0, 1, dy]])
            shifted = cv2.warpAffine(inv_a, M, (sw, sh), borderValue=1.0)
            del inv_a
            in_a = _blur_alpha(shifted, blur_sz, choke) * base_a * op
            del shifted
            ov = np.broadcast_to(clr[None, None, :], (sh, sw, n_ch))
            blended = blend_colors(layer_c, ov, md)
            layer_c = layer_c * (1.0 - in_a[..., None]) + blended * in_a[..., None]
            del in_a, blended

        elif k == "IrGl":
            blur_sz = float(p.get("blur", 5.0))
            choke = float(p.get("Ckmt", 0.0))
            op = float(p.get("Opct", 75.0)) / 100.0
            md = _fx_blend_name(p.get("Md"), "scrn")
            clr = _descriptor_color_to_doc(p.get("color"), n_ch)
            in_a = _blur_alpha(1.0 - base_a, blur_sz, choke) * base_a * op
            ov = np.broadcast_to(clr[None, None, :], (sh, sw, n_ch))
            blended = blend_colors(layer_c, ov, md)
            layer_c = layer_c * (1.0 - in_a[..., None]) + blended * in_a[..., None]
            del in_a, blended

        elif k == "ebbl":
            sz = max(1.0, float(p.get("blur", 5.0)))
            ang = global_angle if p.get("uglg", True) else float(p.get("lagl", global_angle))
            alt = float(p.get("Lald", 30.0))
            h_op = float(p.get("hglO", 75.0)) / 100.0
            s_op = float(p.get("sdOp", 75.0)) / 100.0
            h_clr = _descriptor_color_to_doc(p.get("highlight_color") or {"space": "RGB", "R": 255, "G": 255, "B": 255}, n_ch)
            s_clr = _descriptor_color_to_doc(p.get("shadow_color") or {"space": "RGB", "R": 0, "G": 0, "B": 0}, n_ch)
            height_map = _blur_alpha(base_a, sz, 0.0)
            gx = cv2.Sobel(height_map, cv2.CV_32F, 1, 0, ksize=3)
            gy = cv2.Sobel(height_map, cv2.CV_32F, 0, 1, ksize=3)
            del height_map
            lx = math.cos(math.radians(ang)) * math.cos(math.radians(alt))
            ly = -math.sin(math.radians(ang)) * math.cos(math.radians(alt))
            dot = gx * lx + gy * ly
            del gx, gy
            hi_m = np.clip(dot * 2.5, 0.0, 1.0) * base_a * h_op
            sh_m = np.clip(-dot * 2.5, 0.0, 1.0) * base_a * s_op
            del dot
            if float(hi_m.max()) > 1e-4:
                hc = np.broadcast_to(h_clr[None, None, :], (sh, sw, n_ch))
                layer_c = layer_c * (1.0 - hi_m[..., None]) + blend_colors(layer_c, hc, "scrn") * hi_m[..., None]
            del hi_m
            if float(sh_m.max()) > 1e-4:
                sc = np.broadcast_to(s_clr[None, None, :], (sh, sw, n_ch))
                layer_c = layer_c * (1.0 - sh_m[..., None]) + blend_colors(layer_c, sc, "mul") * sh_m[..., None]
            del sh_m

    # Compone la capa principal (ya con SoFi/GrFl/IrSh/IrGl/ebbl)
    composite_over(canvas_c, canvas_a, layer_c, layer_a, top, left, blend_mode)
    if layer_c is not src_c:
        del layer_c

    # 3) Stroke (FrFX) — distancia euclidiana exacta con OpenCV C++
    for fx in eff_list:
        if fx["key"] != "FrFX":
            continue
        p = fx.get("params") or {}
        sz = float(p.get("Sz", 1.0))
        if sz <= 0.1:
            continue
        op = float(p.get("Opct", 100.0)) / 100.0 * opacity
        md = _fx_blend_name(p.get("Md"), "norm")
        styl = p.get("Styl", "OutF")  # OutF=outside, InsF=inside, CtrF=center
        clr = _descriptor_color_to_doc(p.get("color"), n_ch)
        pad = int(math.ceil(sz)) + 3
        padded = cv2.copyMakeBorder(base_a, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0.0)
        bin_fg = (padded >= 0.5).astype(np.uint8)
        bin_bg = (1 - bin_fg).astype(np.uint8)
        dist_out = cv2.distanceTransform(bin_bg, cv2.DIST_L2, 5)
        dist_in = cv2.distanceTransform(bin_fg, cv2.DIST_L2, 5)
        del bin_bg, bin_fg

        if styl == "InsF":
            st_a = np.clip(sz + 0.5 - dist_in, 0.0, 1.0) * padded
        elif styl == "CtrF":
            half = sz * 0.5
            out_part = np.clip(half + 0.5 - dist_out, 0.0, 1.0) * (1.0 - padded)
            in_part = np.clip(half + 0.5 - dist_in, 0.0, 1.0) * padded
            st_a = np.clip(out_part + in_part, 0.0, 1.0)
            del out_part, in_part
        else:  # OutF
            st_a = np.clip(sz + 0.5 - dist_out, 0.0, 1.0) * (1.0 - padded)
        del dist_out, dist_in, padded

        st_c = np.broadcast_to(clr[None, None, :], (st_a.shape[0], st_a.shape[1], n_ch))
        composite_over(canvas_c, canvas_a, st_c, st_a * op, top - pad, left - pad, md)
        del st_a, st_c


# ---------------------------------------------------------------------------
# Capas de ajuste (brit, levl, curv, hue2, nvrt, vibr, thrs, post, expA)
# ---------------------------------------------------------------------------

_MODERN_BC_KNEE = 126.0 / 255.0
_MODERN_BC_SIZE = 256
_MODERN_BC_X = np.linspace(0.0, 1.0, _MODERN_BC_SIZE, dtype=np.float32)


def _modern_brightness_raised(x: np.ndarray, brightness: float) -> np.ndarray:
    b = abs(float(brightness))
    s = 1.375 ** (b / 50.0)
    e = 1.0 / (1.0 + 0.084 * b)
    x0 = min(_MODERN_BC_KNEE / s, 1.0)
    secant = (1.0 - _MODERN_BC_KNEE) / max(1e-6, 1.0 - x0)
    alpha, beta = s / secant, e / secant
    hermite = alpha * alpha + beta * beta <= 9.0
    x = np.clip(x, 0.0, 1.0)
    out = np.minimum(_MODERN_BC_KNEE, s * x)
    mask = x > x0
    if mask.any():
        h = max(1e-6, 1.0 - x0)
        t = np.clip((x[mask] - x0) / h, 0.0, 1.0)
        if hermite:
            t2, t3 = t * t, t * t * t
            y = ((2.0 * t3 - 3.0 * t2 + 1.0) * _MODERN_BC_KNEE
                 + (t3 - 2.0 * t2 + t) * h * s
                 + (-2.0 * t3 + 3.0 * t2)
                 + (t3 - t2) * h * e)
        else:
            y = 1.0 - (1.0 - _MODERN_BC_KNEE) * (1.0 - t) ** alpha
        out[mask] = y
    return np.clip(out, 0.0, 1.0)


def _modern_contrast_curve(v: np.ndarray, contrast: float) -> np.ndarray:
    k = float(contrast) / 128.0
    end, mid = 1.0 - k, 1.0 + k
    v = np.clip(v, 0.0, 1.0)
    t = np.minimum(v, 1.0 - v) * 2.0
    half = (end * 0.5 * (t ** 3 - 2.0 * t ** 2 + t)
            + (-2.0 * t ** 3 + 3.0 * t ** 2) * 0.5
            + mid * 0.5 * (t ** 3 - t ** 2))
    return np.where(v <= 0.5, half, 1.0 - half)


@lru_cache(maxsize=32)
def _modern_brightness_contrast_lut(brightness: float, contrast: float) -> np.ndarray:
    """Curva moderna de Photoshop: brillo y contraste sobre el valor almacenado."""
    x = _MODERN_BC_X.astype(np.float64, copy=False)
    if brightness > 0.0:
        bright = _modern_brightness_raised(x, brightness)
    elif brightness < 0.0:
        fine_x = np.linspace(0.0, 1.0, _MODERN_BC_SIZE * 4, dtype=np.float64)
        fine_y = _modern_brightness_raised(fine_x, -brightness)
        bright = np.interp(x, fine_y, fine_x)
    else:
        bright = x
    return _modern_contrast_curve(bright, contrast).astype(np.float32)


_ADJ_BAND_ROWS = 512


def apply_adjustment_to_canvas(
    canvas_c: np.ndarray,
    canvas_a: np.ndarray,
    adj: dict,
    mask_full: np.ndarray | None,
    opacity: float,
    blend_mode: str,
) -> None:
    """Aplica una capa de ajuste Photoshop directamente al canvas acumulado.

    Procesa en franjas horizontales: los ajustes son punto a punto, asi que el
    resultado es identico al de una sola pasada pero los temporales float32
    quedan acotados a ``_ADJ_BAND_ROWS`` filas.
    """
    atype = adj.get("type")
    if atype not in ("nvrt", "brit", "levl", "curv", "hue2", "vibr", "thrs", "post", "expA"):
        return
    rows = canvas_c.shape[0]
    for y0 in range(0, rows, _ADJ_BAND_ROWS):
        y1 = min(rows, y0 + _ADJ_BAND_ROWS)
        _apply_adjustment_band(
            canvas_c[y0:y1], canvas_a[y0:y1], adj,
            None if mask_full is None else mask_full[y0:y1],
            opacity, blend_mode,
        )


def _apply_adjustment_band(
    canvas_c: np.ndarray,
    canvas_a: np.ndarray,
    adj: dict,
    mask_full: np.ndarray | None,
    opacity: float,
    blend_mode: str,
) -> None:
    atype = adj.get("type")
    src = canvas_c.copy()
    n_ch = src.shape[-1]

    if atype == "nvrt":
        src = 1.0 - src

    elif atype == "brit":
        br = float(adj.get("brightness", 0.0))
        ct = float(adj.get("contrast", 0.0))
        if adj.get("legacy"):
            # Formula clasica Photoshop
            b_shift = br / 255.0
            c_val = ct / 100.0
            slope = (1.0 + c_val) / max(1e-4, 1.0 - c_val) if c_val >= 0 else (1.0 + c_val)
            src = np.clip((src + b_shift - 0.5) * slope + 0.5, 0.0, 1.0)
        else:
            table = _modern_brightness_contrast_lut(float(br), float(ct))
            # El maestro es de 8 bits: cuantizar una vez evita np.interp por pixel.
            for channel in range(src.shape[-1]):
                index = np.clip(np.rint(src[..., channel] * 255.0), 0, 255).astype(np.uint8)
                src[..., channel] = table[index]

    elif atype == "levl":
        recs = adj.get("records") or []
        if recs:
            # Record 0 = composite master
            in_lo, in_hi, out_lo, out_hi, gamma = recs[0]
            il, ih = in_lo / 255.0, max(in_lo + 1, in_hi) / 255.0
            ol, oh = out_lo / 255.0, out_hi / 255.0
            t = np.clip((src - il) / max(1e-5, ih - il), 0.0, 1.0)
            src = np.clip(ol + np.power(t, 1.0 / max(0.05, gamma)) * (oh - ol), 0.0, 1.0)

    elif atype == "curv":
        curves = adj.get("curves") or {}
        if 0 in curves and len(curves[0]) >= 2:
            pts = sorted(curves[0], key=lambda p: p[0])
            xs = np.array([p[0] / 255.0 for p in pts], dtype=np.float32)
            ys = np.array([p[1] / 255.0 for p in pts], dtype=np.float32)
            src = np.interp(src, xs, ys).astype(np.float32)

    elif atype == "hue2":
        mh, ms, ml = adj.get("master_hsl", (0, 0, 0))
        if n_ch >= 3 and (mh or ms or ml):
            rgb = (src[..., :3] * 255.0).astype(np.uint8)
            hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV).astype(np.float32)
            hsv[..., 0] = (hsv[..., 0] + mh * 0.5) % 180.0
            hsv[..., 1] = np.clip(hsv[..., 1] * (1.0 + ms / 100.0), 0.0, 255.0)
            hsv[..., 2] = np.clip(hsv[..., 2] + ml * 2.55, 0.0, 255.0)
            out_rgb = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2RGB).astype(np.float32) / 255.0
            src[..., :3] = out_rgb

    elif atype == "vibr":
        vib = float(adj.get("vibrance", 0.0)) / 100.0
        sat = float(adj.get("saturation", 0.0)) / 100.0
        if n_ch >= 3 and (abs(vib) > 1e-3 or abs(sat) > 1e-3):
            c_sub = src[..., :3]
            mx = c_sub.max(axis=-1, keepdims=True)
            mn = c_sub.min(axis=-1, keepdims=True)
            cur_s = mx - mn
            avg = c_sub.mean(axis=-1, keepdims=True)
            amt = sat + vib * (1.0 - cur_s)
            src[..., :3] = np.clip(avg + (c_sub - avg) * (1.0 + amt), 0.0, 1.0)

    elif atype == "thrs":
        lvl = float(adj.get("level", 128)) / 255.0
        lum = _lum_rgb(src[..., :3]) if n_ch >= 3 else src[..., 0]
        bw = (lum >= lvl).astype(np.float32)[..., None]
        src = np.broadcast_to(bw, src.shape).copy()

    elif atype == "post":
        lvls = max(2, int(adj.get("levels", 4)))
        src = np.round(src * (lvls - 1)) / float(lvls - 1)

    elif atype == "expA":
        exp = float(adj.get("exposure", 0.0))
        off = float(adj.get("offset", 0.0))
        gam = max(0.05, float(adj.get("gamma", 1.0)))
        src = np.clip(np.power(np.clip(src * (2.0 ** exp) + off, 0.0, 1.0), 1.0 / gam), 0.0, 1.0)

    else:
        return

    eff_a = np.full(canvas_a.shape, opacity, dtype=np.float32)
    if mask_full is not None:
        eff_a *= mask_full
    eff_a *= canvas_a
    blended = blend_colors(canvas_c, src, blend_mode)
    a3 = eff_a[..., None]
    canvas_c[:] = np.clip(canvas_c * (1.0 - a3) + blended * a3, 0.0, 1.0)


# ---------------------------------------------------------------------------
# Streaming ZIP (comp 2/3): un descompresor por canal durante un render en bandas
# Sin esto, cada banda reiniciaba ``zlib.decompressobj()`` desde la fila 0
# (20x-40x de descompresion redundante en documentos de 65 MP).
# ---------------------------------------------------------------------------

_zip_tls = threading.local()
_ZIP_RING_ROWS = 96
_ZIP_RING_MAX_BYTES = 16 * 1024 * 1024


class _ZipChannelStream:
    __slots__ = ("dobj", "buf", "next_row", "comp_pos", "rem",
                 "ring", "ring_bytes", "rows_decoded")

    def __init__(self, comp_pos: int, rem: int):
        self.reset(comp_pos, rem)

    def reset(self, comp_pos: int, rem: int) -> None:
        self.dobj = zlib.decompressobj()
        self.buf = bytearray()
        self.next_row = 0
        self.comp_pos = comp_pos
        self.rem = rem
        self.ring: deque = deque()
        self.ring_bytes = 0
        self.rows_decoded = 0


class _ZipStreamPool:
    """Streams ZIP secuenciales por canal, acotados a un ``_render_banded``.

    Se instala en un thread-local (las firmas existentes no cambian) y se
    limpia al terminar el render por bandas: cero fugas de memoria.
    """

    def __init__(self):
        self.streams: dict = {}
        self.stats = {"streams_created": 0, "resets": 0, "rows_decoded": 0}

    def get(self, key, comp_pos: int, rem: int) -> _ZipChannelStream:
        st = self.streams.get(key)
        if st is None:
            st = _ZipChannelStream(comp_pos, rem)
            self.streams[key] = st
            self.stats["streams_created"] += 1
        return st

    def reset_stream(self, st: _ZipChannelStream, comp_pos: int, rem: int) -> None:
        st.reset(comp_pos, rem)
        self.stats["resets"] += 1

    def close(self) -> None:
        self.streams.clear()


# ---------------------------------------------------------------------------
# Lector streaming de documento por capas (TIFF / BigTIFF / PSD / PSB)
# ---------------------------------------------------------------------------

class LayeredDocument:
    """Indice streaming de capas y canales de un archivo PSD/PSB/Layered-TIFF."""

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        self.width = 0
        self.height = 0
        self.color_mode = "CMYK"
        self.n_color_channels = 4
        self.bps = 8
        self.dpi = 300.0
        self.icc_profile: bytes | None = None
        self.icc_assumed = False
        self.rev = False
        self.fe = ">"
        self.wide = False
        self.records: list[dict] = []
        self.tree: dict = {"name": None, "kind": "root", "visible": True, "children": []}
        self.groups: list[dict] = []
        self._parse_structure()

    def _parse_structure(self) -> None:
        ext = os.path.splitext(self.path)[1].lower()
        with open(self.path, "rb") as f:
            if ext in (".tif", ".tiff"):
                tags, e_tif, bigtiff = INSP.read_tiff_ifd0(f)
                self.width = int(INSP._tag_scalar(tags, 256) or 0)
                self.height = int(INSP._tag_scalar(tags, 257) or 0)
                bps_data = INSP._read_tag_data(f, tags, 258, e_tif, bigtiff)
                if bps_data and len(bps_data) >= 2:
                    self.bps = int(struct.unpack_from(e_tif + "H", bps_data, 0)[0])
                else:
                    self.bps = int(INSP._tag_scalar(tags, 258) or 8)
                photo = INSP._tag_scalar(tags, 262)
                self.color_mode = INSP._PHOTOMETRIC.get(photo, "CMYK")
                self.n_color_channels = 4 if self.color_mode == "CMYK" else (1 if "Gray" in self.color_mode or "Zero" in self.color_mode else 3)
                xres = INSP._read_rational_tag(f, tags, 282, e_tif, bigtiff)
                resunit = INSP._tag_scalar(tags, 296)
                if xres:
                    self.dpi = round(xres * 2.54, 2) if resunit == 3 else round(xres, 2)
                self.icc_profile = INSP._read_tag_data(f, tags, 34675, e_tif, bigtiff)
                self._ensure_cmyk_icc()
                if 37724 not in tags:
                    return
                _typ, cnt, isd_off = tags[37724]
                rev, start, wide = INSP.detect_isd_reversal(f, isd_off, cnt)
                self.rev = bool(rev)
                self.fe = "<" if self.rev else ">"
                self.wide = bool(wide)
                blocks = INSP.walk_8bim_blocks(f, start, isd_off + cnt, self.rev, self.fe)
                layer_block = next((k for k in ("Layr", "Lr16", "Lr32") if k in blocks), None)
                if not layer_block:
                    return
                off, _ln = blocks[layer_block]
                psb = layer_block in ("Lr16", "Lr32") or self.wide
                self.wide = psb
                self.records = self._read_layer_records_with_offsets(f, off, psb, self.fe, self.rev)

            elif ext in (".psd", ".psb"):
                psb = ext == ".psb"
                hdr = f.read(26)
                if hdr[:4] not in (b"8BPS", b"8BIM"):
                    raise ValueError("Firma PSD/PSB invalida")
                self.height = struct.unpack(">I", hdr[14:18])[0]
                self.width = struct.unpack(">I", hdr[18:22])[0]
                self.bps = struct.unpack(">H", hdr[22:24])[0]
                mode = struct.unpack(">H", hdr[24:26])[0]
                self.color_mode = {1: "Grayscale", 3: "RGB", 4: "CMYK"}.get(mode, "RGB")
                self.n_color_channels = 4 if mode == 4 else (1 if mode == 1 else 3)
                self.rev = False
                self.fe = ">"
                self.wide = psb

                cm_len = struct.unpack(">I", f.read(4))[0]
                f.seek(cm_len, 1)
                ir_len = struct.unpack(">I", f.read(4))[0]
                ir_start = f.tell()
                self._extract_psd_resources(f, ir_start, ir_start + ir_len)
                self._ensure_cmyk_icc()
                f.seek(ir_start + ir_len)

                lm_len = struct.unpack(">Q" if psb else ">I", f.read(8 if psb else 4))[0]
                li_len = struct.unpack(">Q" if psb else ">I", f.read(8 if psb else 4))[0]
                li_start = f.tell()
                if li_len > 0:
                    self.records = self._read_layer_records_with_offsets(f, li_start, psb, ">", False)
            else:
                raise ValueError(f"Formato no soportado para composicion nativa: {ext}")

        self.tree, _ = INSP.build_group_tree(self.records)
        out_groups, out_layers = [], []
        INSP._walk_tree(self.tree, "", out_groups, out_layers, True)
        rec_by_idx = {r["index"]: r for r in self.records}
        for g in out_groups:
            fi = g.get("folder_index")
            fr = rec_by_idx.get(fi) if fi is not None else None
            if fr:
                g["blend_mode"] = fr.get("blend_mode", "pass")
                g["opacity"] = fr.get("opacity", 255)
                g["effects"] = fr.get("effects")
                g["mask"] = fr.get("mask")
                g["vector_mask"] = fr.get("vector_mask")
        self.groups = out_groups

    def _ensure_cmyk_icc(self) -> None:
        """Un CMYK sin ICC se asume FOGRA39: nunca pintar sin perfil de impresion."""
        if self.color_mode != "CMYK":
            return
        from autocarta.exporter import icc_profiles
        self.icc_profile, _name, self.icc_assumed = icc_profiles.ensure_cmyk_icc(
            self.icc_profile)

    def _extract_psd_resources(self, f, start: int, end: int) -> None:
        """Lee DPI (resource 1005) y perfil ICC (resource 1039) de PSD/PSB."""
        f.seek(start)
        while f.tell() + 12 <= end:
            sig = f.read(4)
            if sig != b"8BIM":
                break
            rid = struct.unpack(">H", f.read(2))[0]
            nlen = f.read(1)[0]
            f.seek(nlen + (1 if (nlen + 1) % 2 else 0), 1)
            sz = struct.unpack(">I", f.read(4))[0]
            pos = f.tell()
            if rid == 1005 and sz >= 8:
                hres = struct.unpack(">I", f.read(4))[0] / 65536.0
                hunit = struct.unpack(">H", f.read(2))[0]
                if hres > 0:
                    self.dpi = round(hres * 2.54, 2) if hunit == 2 else round(hres, 2)
            elif rid == 1039 and 0 < sz < 16 * 1024 * 1024:
                self.icc_profile = f.read(sz)
            f.seek(pos + sz + (sz % 2))

    def _read_layer_records_with_offsets(self, f, offset: int, psb: bool,
                                         e: str, rev: bool) -> list[dict]:
        """Parsea registros de capa + mascaras + offsets exactos de cada canal."""
        f.seek(offset)
        layer_count = struct.unpack(e + "h", f.read(2))[0]
        n = abs(layer_count)
        rec_start = offset + 2
        if n == 0:
            try:
                f.seek(offset + 4)
                cand = struct.unpack(e + "h", f.read(2))[0]
                if cand:
                    box = struct.unpack(e + "iiii", f.read(16))
                    if box[2] >= box[0] and box[3] >= box[1] and all(abs(v) < 10_000_000 for v in box):
                        n = abs(cand)
                        rec_start = offset + 6
            except Exception:
                pass
        f.seek(rec_start)
        records = []
        enc = "utf-16-le" if e == "<" else "utf-16-be"

        for i in range(n):
            top, left, bottom, right = struct.unpack(e + "iiii", f.read(16))
            nch = struct.unpack(e + "H", f.read(2))[0]
            channels = []
            for _ in range(nch):
                cid = struct.unpack(e + "h", f.read(2))[0]
                clen = struct.unpack(e + ("Q" if psb else "I"), f.read(8 if psb else 4))[0]
                channels.append({"id": cid, "length": clen})
            _blend_sig = INSP._fourcc(f, rev)
            blend_key = INSP._fourcc(f, rev)
            opacity, clipping, flags, _filler = struct.unpack(e + "BBBB", f.read(4))
            extra_len = struct.unpack(e + "I", f.read(4))[0]
            extra_end = f.tell() + extra_len

            # Layer mask data (0, 20, or >=36 bytes)
            mask_len = struct.unpack(e + "I", f.read(4))[0]
            mask_info = None
            if mask_len >= 20:
                mraw = f.read(mask_len)
                mt, ml, mb, mr = struct.unpack_from(e + "iiii", mraw, 0)
                mdef, mflags = struct.unpack_from(e + "BB", mraw, 16)
                mask_info = {
                    "top": mt, "left": ml, "bottom": mb, "right": mr,
                    "default_color": mdef, "flags": mflags,
                    "disabled": bool(mflags & 2), "invert": bool(mflags & 4),
                    "real": None,
                }
                if mask_len >= 36:
                    # En PSD >=36 bytes: real_flags(1), real_bg(1), real_rect(16) en offset 18..36
                    rflags, rdef = struct.unpack_from(e + "BB", mraw, 18)
                    rt, rl, rb, rr = struct.unpack_from(e + "iiii", mraw, 20)
                    mask_info["real"] = {
                        "top": rt, "left": rl, "bottom": rb, "right": rr,
                        "default_color": rdef, "flags": rflags,
                        "disabled": bool(rflags & 2), "invert": bool(rflags & 4),
                    }
            else:
                f.seek(mask_len, 1)

            blend_len = struct.unpack(e + "I", f.read(4))[0]
            f.seek(blend_len, 1)
            pascal_name = INSP._read_pascal(f, e, pad=4)

            rec = {
                "index": i,
                "name": pascal_name,
                "bbox": {"top": top, "left": left, "bottom": bottom, "right": right},
                "channels": channels,
                "channel_offsets": {},
                "blend_mode": blend_key.strip(),
                "opacity": opacity,
                "fill_opacity": 255,
                "clipping": bool(clipping),
                "flags": flags,
                "visible": not bool(flags & 2),
                "mask": mask_info,
                "lsct_type": None,
                "lsct_subtype": None,
                "effects": None,
                "solid_color": None,
                "gradient_fill": None,
                "vector_mask": None,
                "vector_stroke": None,
                "adjustment": None,
                "is_text": False,
                "addinfo_keys": [],
            }

            while f.tell() < extra_end:
                sig = INSP._fourcc(f, rev)
                if sig not in ("8BIM", "8B64"):
                    break
                key = INSP._fourcc(f, rev)
                if psb and key.encode("latin1") in INSP.PSD_LONG_KEYS:
                    ln = struct.unpack(e + "Q", f.read(8))[0]
                else:
                    ln = struct.unpack(e + "I", f.read(4))[0]
                co = f.tell()
                rec["addinfo_keys"].append(key)
                if key in _COMP_EXTRA_KEYS and ln <= 8 * 1024 * 1024:
                    content = f.read(ln)
                    if key == "luni" and len(content) >= 4:
                        cnt = struct.unpack(e + "I", content[:4])[0]
                        if cnt * 2 + 4 <= len(content):
                            rec["name"] = content[4:4 + cnt * 2].decode(enc, "replace").rstrip("\x00")
                    elif key in ("lsct", "lsdk") and len(content) >= 4:
                        rec["lsct_type"] = struct.unpack(e + "I", content[:4])[0]
                        if len(content) >= 16:
                            rec["lsct_subtype"] = struct.unpack(e + "I", content[12:16])[0]
                    elif key == "iOpa" and len(content) >= 1:
                        rec["fill_opacity"] = int(content[0])
                    elif key in ("lfx2", "lmfx"):
                        rec["effects"] = _extract_lfx2_full(content, fe=e, rev=rev)
                    elif key == "SoCo":
                        clr = _extract_fill_color(content)
                        if clr:
                            rec["solid_color"] = clr
                    elif key == "vscg":
                        clr = _extract_fill_color(content)
                        if clr:
                            rec["solid_color"] = clr
                        else:
                            g = _extract_gradient(content)
                            if g:
                                rec["gradient_fill"] = g
                    elif key == "GdFl":
                        g = _extract_gradient(content)
                        if g:
                            rec["gradient_fill"] = g
                    elif key in ("vsms", "vmsk"):
                        rec["vector_mask"] = parse_vector_mask(content, rev=rev)
                    elif key == "vstk":
                        d_stk = _parse_desc_block(content, e, rev, offsets=(4, 0, 8))
                        if d_stk:
                            rec["vector_stroke"] = d_stk
                    elif key == "TySh":
                        rec["is_text"] = True
                    elif key in _ADJUSTMENT_KEYS:
                        adj = _extract_adjustment(key, content, e, rev=rev)
                        if adj:
                            # CgEd (moderno) siempre sobreescribe brit (ceros legacy)
                            if key == "CgEd" or rec.get("adjustment") is None:
                                rec["adjustment"] = adj
                else:
                    f.seek(co + ln)

                nxt = co + ln
                if nxt < extra_end:
                    pad = None
                    for pp in (0, 2, 4):
                        if nxt + pp > extra_end:
                            continue
                        f.seek(nxt + pp)
                        s = f.read(4)
                        s = (s[::-1] if rev else s).decode("latin1")
                        if s in ("8BIM", "8B64") or nxt + pp == extra_end:
                            pad = pp
                            break
                    f.seek(nxt + (pad if pad is not None else (2 - ln % 2) % 2))
                else:
                    f.seek(nxt)
            f.seek(extra_end)
            records.append(rec)

        # Inmediatamente despues de los registros vienen los datos de canal de cada capa
        ch_pos = f.tell()
        for rec in records:
            for ch in rec["channels"]:
                rec["channel_offsets"][ch["id"]] = (ch_pos, ch["length"])
                ch_pos += ch["length"]
        return records

    def read_channel(self, f, rec: dict, cid: int, h: int, w: int) -> np.ndarray | None:
        info = rec["channel_offsets"].get(cid)
        if not info or h <= 0 or w <= 0:
            return None
        off, length = info
        if length <= 2:
            return None
        f.seek(off)
        raw = f.read(length)
        return decode_channel_bytes(raw, h, w, self.wide, self.fe, bps=self.bps)

    def read_channel_cropped(
        self, f, rec: dict, cid: int, h: int, w: int,
        ry0: int, ry1: int, rx0: int, rx1: int,
    ) -> np.ndarray | None:
        """Decodifica en streaming solo el recorte ``[ry0:ry1, rx0:rx1]`` de un canal.

        Evita asignar cientos de MB o varios GB en capas con bbox gigante fuera del canvas
        (p. ej. objetos inteligentes de 15,000+ px o 33,161x51,697 px).
        """
        ry0 = max(0, min(h, int(ry0)))
        ry1 = max(0, min(h, int(ry1)))
        rx0 = max(0, min(w, int(rx0)))
        rx1 = max(0, min(w, int(rx1)))
        rh, rw = ry1 - ry0, rx1 - rx0
        if rh <= 0 or rw <= 0 or h <= 0 or w <= 0:
            return None
        if ry0 == 0 and ry1 == h and rx0 == 0 and rx1 == w and (h * w) <= 16_000_000:
            return self.read_channel(f, rec, cid, h, w)

        info = rec["channel_offsets"].get(cid)
        if not info:
            return None
        off, length = info
        if length <= 2:
            return None

        bpx = 2 if self.bps == 16 else 1
        f.seek(off)
        hdr2 = f.read(2)
        if len(hdr2) < 2:
            return None
        comp = struct.unpack_from(self.fe + "H", hdr2, 0)[0]

        if comp == 0:  # Raw: leer unicamente las filas [ry0:ry1]
            row_bytes = w * bpx
            avail = max(0, length - 2)
            start_b = ry0 * row_bytes
            need_b = rh * row_bytes
            if start_b >= avail:
                return np.zeros((rh, rw), dtype=np.uint8)
            f.seek(off + 2 + start_b)
            chunk = f.read(min(need_b, avail - start_b))
            if len(chunk) < need_b:
                chunk = chunk + b"\x00" * (need_b - len(chunk))
            if self.bps == 16:
                arr16 = np.frombuffer(chunk, dtype=">u2").reshape(rh, w)
                return (arr16[:, rx0:rx1] >> 8).astype(np.uint8)
            return np.frombuffer(chunk, dtype=np.uint8).reshape(rh, w)[:, rx0:rx1].copy()

        if comp == 1:  # PackBits RLE: saltar filas antes de ry0 y decodificar por franjas
            cnt_sz = 4 if self.wide else 2
            hdr_sz = h * cnt_sz
            if length - 2 <= hdr_sz:
                return np.zeros((rh, rw), dtype=np.uint8)
            counts_raw = f.read(hdr_sz)
            if len(counts_raw) < hdr_sz:
                return np.zeros((rh, rw), dtype=np.uint8)
            dt_cnt = (self.fe + "u4") if self.wide else (self.fe + "u2")
            row_lens = np.frombuffer(counts_raw, dtype=dt_cnt)
            skip_bytes = int(row_lens[:ry0].sum())
            data_start = off + 2 + hdr_sz + skip_bytes
            f.seek(data_start)

            if self.bps == 8 and rx1 * 4 <= w and rh >= 32:
                # Fila ancha con recorte estrecho: decodificar cada fila solo hasta rx1.
                # Evita expandir ~10x pixeles fuera del canvas en smart objects gigantes.
                try:
                    out = np.empty((rh, rw), dtype=np.uint8)
                    for r in range(rh):
                        n = int(row_lens[ry0 + r])
                        comp_row = f.read(n)
                        if len(comp_row) < n:
                            raise ValueError("fila PackBits truncada")
                        im = Image.frombytes("L", (rx1, 1), comp_row, "packbits", "L")
                        row_arr = np.frombuffer(im.tobytes(), dtype=np.uint8)
                        if row_arr.size < rx1:
                            raise ValueError("decodificacion PackBits corta")
                        out[r] = row_arr[rx0:rx1]
                    return out
                except Exception:
                    f.seek(data_start)

            out = np.empty((rh, rw), dtype=np.uint8)
            chunk_rows = max(1, min(4096, 8_000_000 // max(1, w * bpx)))
            for r_off in range(0, rh, chunk_rows):
                c_end = min(rh, r_off + chunk_rows)
                c_h = c_end - r_off
                slice_lens = row_lens[ry0 + r_off:ry0 + c_end]
                c_bytes = int(slice_lens.sum())
                comp_data = f.read(c_bytes)
                decoded = None
                if self.bps == 8 and comp_data:
                    try:
                        im = Image.frombytes("L", (w, c_h), comp_data, "packbits", "L")
                        arr = np.frombuffer(im.tobytes(), dtype=np.uint8)
                        if arr.size == c_h * w:
                            decoded = arr.reshape(c_h, w)[:, rx0:rx1]
                    except Exception:
                        decoded = None
                if decoded is None:
                    # Fallback fila por fila para 16-bit o streams irregulares
                    mini_hdr = slice_lens.astype(dt_cnt).tobytes()
                    full_chunk = _decode_packbits_per_row(
                        mini_hdr + comp_data, c_h, w, self.wide, self.fe, bps=self.bps,
                    )
                    decoded = full_chunk[:, rx0:rx1]
                out[r_off:c_end, :] = decoded
            return out

        if comp in (2, 3):  # ZIP / ZIP + prediccion horizontal en streaming
            row_bytes = w * bpx
            out = np.zeros((rh, rw), dtype=np.uint8)

            def _row_into(rb: bytes, out_row: int) -> None:
                if self.bps == 16:
                    row_arr = np.frombuffer(rb, dtype=">u2").copy()
                    if comp == 3:
                        row_arr = np.cumsum(row_arr.astype(np.uint32), dtype=np.uint32).astype(np.uint16)
                    out[out_row, :] = (row_arr[rx0:rx1] >> 8).astype(np.uint8)
                else:
                    row_arr = np.frombuffer(rb, dtype=np.uint8).copy()
                    if comp == 3:
                        row_arr = (np.cumsum(row_arr.astype(np.uint16)) & 0xFF).astype(np.uint8)
                    out[out_row, :] = row_arr[rx0:rx1]

            pool = getattr(_zip_tls, "pool", None)
            if pool is None:
                rem = length - 2
                dobj = zlib.decompressobj()
                buf = bytearray()
                cur_row = 0
                while cur_row < ry1 and (rem > 0 or dobj.unconsumed_tail):
                    if dobj.unconsumed_tail:
                        raw_in = dobj.unconsumed_tail
                    else:
                        take = min(524_288, rem)
                        raw_in = f.read(take)
                        rem -= len(raw_in)
                        if not raw_in:
                            break
                    piece = dobj.decompress(raw_in, max(row_bytes * 16, 1_048_576))
                    if piece:
                        buf.extend(piece)
                    while len(buf) >= row_bytes and cur_row < ry1:
                        if cur_row >= ry0:
                            _row_into(bytes(buf[:row_bytes]), cur_row - ry0)
                        del buf[:row_bytes]
                        cur_row += 1
                return out

            # Con pool activo (render en bandas): reanudar el stream del canal
            # en vez de descomprimir desde la fila 0 en cada banda.
            key = (id(f), off, length, w, h, comp, self.bps)
            st = pool.get(key, off + 2, length - 2)
            if ry0 < st.next_row - len(st.ring):
                # Acceso no monotonico anterior al anillo: reiniciar limpio
                # (mismo resultado bit a bit, solo que mas lento).
                pool.reset_stream(st, off + 2, length - 2)
            for ridx, rbytes in st.ring:
                if ry0 <= ridx < ry1:
                    _row_into(rbytes, ridx - ry0)
            cur_row = st.next_row
            while cur_row < ry1:
                # Primero drenar filas completas que ya quedaron en el buffer
                # de la llamada anterior (el stream puede ir por delante).
                while len(st.buf) >= row_bytes and cur_row < ry1:
                    rb = bytes(st.buf[:row_bytes])
                    del st.buf[:row_bytes]
                    st.ring.append((cur_row, rb))
                    st.ring_bytes += len(rb)
                    while len(st.ring) > 1 and (
                        len(st.ring) > _ZIP_RING_ROWS
                        or st.ring_bytes > _ZIP_RING_MAX_BYTES
                    ):
                        _old_idx, old_rb = st.ring.popleft()
                        st.ring_bytes -= len(old_rb)
                    if cur_row >= ry0:
                        _row_into(rb, cur_row - ry0)
                    cur_row += 1
                    st.next_row = cur_row
                    st.rows_decoded += 1
                    pool.stats["rows_decoded"] += 1
                if cur_row >= ry1 or not (st.rem > 0 or st.dobj.unconsumed_tail):
                    break
                if st.dobj.unconsumed_tail:
                    raw_in = st.dobj.unconsumed_tail
                else:
                    f.seek(st.comp_pos)
                    raw_in = f.read(min(524_288, st.rem))
                    st.rem -= len(raw_in)
                    st.comp_pos += len(raw_in)
                    if not raw_in:
                        break
                piece = st.dobj.decompress(raw_in, max(row_bytes * 16, 1_048_576))
                if piece:
                    st.buf.extend(piece)
            st.next_row = cur_row
            return out

        # Compresion desconocida: fallback seguro
        return np.zeros((rh, rw), dtype=np.uint8)


def open_layered_document(path: str) -> LayeredDocument:
    return LayeredDocument(path)


# ---------------------------------------------------------------------------
# Renderizado por pagina (recorrido recursivo del arbol de grupos)
# ---------------------------------------------------------------------------

def _apply_raster_mask_to_alpha(f, doc: LayeredDocument, rec: dict,
                                alpha: np.ndarray, top: int, left: int) -> np.ndarray:
    """Multiplica ``alpha`` (en ROI ``(top, left, h, w)``) por la mascara raster ``-2`` / ``-3``."""
    minfo = rec.get("mask")
    if not minfo:
        return alpha
    # Preferimos -3 (mascara combinada usuario+vector precalculada por Photoshop) si existe
    use_real = (-3 in rec["channel_offsets"] and minfo.get("real") is not None)
    if use_real:
        m = minfo["real"]
        cid = -3
    else:
        m = minfo
        cid = -2
    if m.get("disabled"):
        return alpha

    mh = m["bottom"] - m["top"]
    mw = m["right"] - m["left"]
    default_val = (1.0 - m["default_color"] / 255.0) if m.get("invert") else (m["default_color"] / 255.0)
    sh, sw = alpha.shape
    m_roi = np.full((sh, sw), default_val, dtype=np.float32)

    if mh > 0 and mw > 0 and cid in rec["channel_offsets"]:
        y0 = max(top, m["top"])
        x0 = max(left, m["left"])
        y1 = min(top + sh, m["bottom"])
        x1 = min(left + sw, m["right"])
        if y1 > y0 and x1 > x0:
            m_u8 = doc.read_channel_cropped(
                f, rec, cid, mh, mw,
                y0 - m["top"], y1 - m["top"],
                x0 - m["left"], x1 - m["left"],
            )
            if m_u8 is not None:
                mf = (1.0 - m_u8.astype(np.float32) / 255.0) if m.get("invert") else (m_u8.astype(np.float32) / 255.0)
                m_roi[y0 - top:y1 - top, x0 - left:x1 - left] = mf
    return alpha * m_roi


def _layer_fx_pad(rec: dict) -> int:
    """Margen en pixeles que los efectos de capa (sombra/resplandor/trazo/bisel) necesitan."""
    fx_obj = rec.get("effects")
    if not isinstance(fx_obj, dict) or not fx_obj.get("masterFXSwitch", True):
        return 0
    pad = 0
    for fx in fx_obj.get("effects") or []:
        if not fx.get("enabled", True):
            continue
        k = fx.get("key")
        p = fx.get("params") or {}
        if k == "DrSh":
            pad = max(pad, int(math.ceil(float(p.get("blur", 0.0)) * 1.5 + abs(float(p.get("Dstn", 0.0))))) + 8)
        elif k == "OrGl":
            pad = max(pad, int(math.ceil(float(p.get("blur", 5.0)) * 1.5)) + 8)
        elif k == "IrSh":
            pad = max(pad, int(math.ceil(float(p.get("blur", 5.0)) * 1.5 + abs(float(p.get("Dstn", 5.0))))) + 8)
        elif k == "IrGl":
            pad = max(pad, int(math.ceil(float(p.get("blur", 5.0)) * 1.5)) + 8)
        elif k == "ebbl":
            pad = max(pad, int(math.ceil(max(1.0, float(p.get("blur", 5.0))) * 1.5)) + 8)
        elif k == "FrFX":
            pad = max(pad, int(math.ceil(float(p.get("Sz", 1.0)))) + 6)
    return pad


def _effects_have_grfl(effects: dict | None) -> bool:
    """True si los efectos activos incluyen un Gradient Overlay (GrFl)."""
    if not isinstance(effects, dict) or not effects.get("masterFXSwitch", True):
        return False
    return any(fx.get("enabled", True) and fx.get("key") == "GrFl" for fx in (effects.get("effects") or []))


def _layer_full_vertical_span(rec: dict, doc: LayeredDocument, fx_pad: int) -> tuple[int, int]:
    """Devuelve ``(full_top, full_bottom)`` sin recorte por banda para efectos posicionales (GrFl)."""
    if rec.get("solid_color") is not None or rec.get("gradient_fill") is not None:
        vm = rec.get("vector_mask")
        has_real_m = (-3 in rec["channel_offsets"] and (rec.get("mask") or {}).get("real"))
        has_user_m = (-2 in rec["channel_offsets"] and rec.get("mask") is not None)
        vstk = rec.get("vector_stroke") or {}
        if vm and not vm.get("disable") and not has_real_m:
            subpaths = vm.get("subpaths") or []
            if any(not sp.get("closed", True) for sp in subpaths) and vstk.get("strokeEnabled"):
                sw_px = _extract_unit_float(vstk.get("strokeStyleLineWidth"), 1.0)
                pad_o = int(math.ceil(sw_px)) + 3
                min_y, max_y = doc.height, 0
                for sp in subpaths:
                    poly = _sample_bezier_subpath(sp["knots"], bool(sp.get("closed", True)), doc.width, doc.height)
                    if poly.shape[0] >= 2:
                        min_y = min(min_y, int(math.floor(poly[:, 1].min())) - pad_o)
                        max_y = max(max_y, int(math.ceil(poly[:, 1].max())) + pad_o)
                return max(0, min_y), min(doc.height, max_y)
            invert = bool(vm.get("invert")) or bool(vm.get("initial_fill_all"))
            if invert:
                ft, fb = 0, doc.height
            else:
                min_y, max_y = doc.height, 0
                for sp in subpaths:
                    poly = _sample_bezier_subpath(sp["knots"], sp["closed"], doc.width, doc.height)
                    if poly.shape[0] >= 3:
                        min_y = min(min_y, int(math.floor(poly[:, 1].min())) - 2)
                        max_y = max(max_y, int(math.ceil(poly[:, 1].max())) + 2)
                ft, fb = max(0, min_y), min(doc.height, max_y)
            if fb > ft and vstk.get("strokeEnabled"):
                sw_px = _extract_unit_float(vstk.get("strokeStyleLineWidth"), 1.0)
                if sw_px > 0.1 and INSP._color_from_desc(vstk.get("strokeStyleContent") or {}):
                    pad = int(math.ceil(sw_px)) + 2
                    return ft - pad, fb + pad
            return ft, fb
        if has_real_m or has_user_m:
            m = rec["mask"]["real"] if has_real_m else rec["mask"]
            default_on = (m["default_color"] > 0) ^ bool(m.get("invert"))
            if default_on:
                return 0, doc.height
            return max(0, m["top"]), min(doc.height, m["bottom"])
        return 0, doc.height
    b = rec["bbox"]
    return max(b["top"], -fx_pad), min(b["bottom"], doc.height + fx_pad)


def _scale_effects(effects: dict | None, scale: float) -> dict | None:
    """Escala radios/distancias de efectos lfx2 para renderizado de vista previa."""
    if not isinstance(effects, dict) or scale >= 0.9999:
        return effects
    eff_list = effects.get("effects")
    if not eff_list:
        return effects
    scaled_list = []
    for fx in eff_list:
        p = dict(fx.get("params") or {})
        for key in ("Dstn", "blur", "Sz"):
            if key in p and p[key] is not None:
                try:
                    p[key] = float(p[key]) * scale
                except (TypeError, ValueError):
                    pass
        scaled_list.append({**fx, "params": p})
    return {**effects, "effects": scaled_list}


def _downscale_layer_roi(
    col: np.ndarray, alpha: np.ndarray, top: int, left: int, scale: float,
) -> tuple[np.ndarray, np.ndarray, int, int] | None:
    if scale >= 0.9999:
        return col, alpha, top, left
    h, w = alpha.shape[:2]
    s_top = int(round(top * scale))
    s_left = int(round(left * scale))
    s_bottom = int(round((top + h) * scale))
    s_right = int(round((left + w) * scale))
    sw = max(1, s_right - s_left)
    sh = max(1, s_bottom - s_top)
    if sw == w and sh == h:
        return col, alpha, s_top, s_left
    col_s = cv2.resize(col, (sw, sh), interpolation=cv2.INTER_AREA)
    if col_s.ndim == 2:
        col_s = col_s[..., None]
    alpha_s = cv2.resize(alpha, (sw, sh), interpolation=cv2.INTER_AREA)
    return col_s.astype(np.float32, copy=False), alpha_s.astype(np.float32, copy=False), s_top, s_left


class _PreviewLayerCache:
    """Cache acotada y thread-safe de pixeles preview de capas compartidas.

    Acotada por entradas y por bytes totales; se crea solo dentro de una
    llamada a ``render_pages_preview_parallel`` y se limpia al salir.
    Guarda copias para que el compositor pueda mutar su copia sin envenenar
    lo cacheado para las demas paginas.
    """

    def __init__(self, max_items: int = 64, max_bytes: int = 256 * 1024 * 1024):
        self.max_items = max(1, int(max_items))
        self.max_bytes = max(1, int(max_bytes))
        self._lock = threading.Lock()
        self._entries: OrderedDict = OrderedDict()
        self._key_locks: dict = {}
        self._bytes = 0
        self.hits = 0
        self.misses = 0

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._key_locks.clear()
            self._bytes = 0

    @staticmethod
    def _copy_built(built):
        col, alpha, top, left = built
        return col.copy(), alpha.copy(), top, left

    def get(self, key):
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            return self._copy_built(item)

    def put(self, key, built) -> None:
        if built is None:
            return
        stored = self._copy_built(built)
        nbytes = stored[0].nbytes + stored[1].nbytes
        if nbytes > self.max_bytes:
            return
        with self._lock:
            old = self._entries.pop(key, None)
            if old is not None:
                self._bytes -= old[0].nbytes + old[1].nbytes
            self._entries[key] = stored
            self._bytes += nbytes
            while len(self._entries) > self.max_items or self._bytes > self.max_bytes:
                _k, evicted = self._entries.popitem(last=False)
                self._bytes -= evicted[0].nbytes + evicted[1].nbytes

    def _lock_for(self, key) -> threading.Lock:
        with self._lock:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def get_or_build(self, key, builder):
        hit = self.get(key)
        if hit is not None:
            return hit
        # Evita la estampida: solo un hilo decodifica esta clave a la vez.
        with self._lock_for(key):
            hit = self.get(key)
            if hit is not None:
                return hit
            with self._lock:
                self.misses += 1
            built = builder()
            if built is not None:
                self.put(key, built)
            return built


def _build_layer_pixels_maybe_cached(
    f, doc, rec, scale, clip_rows, preview_cache, cacheable_indices,
):
    if (
        preview_cache is None
        or cacheable_indices is None
        or scale >= 0.9999
        or clip_rows is not None
        or rec.get("index") not in cacheable_indices
    ):
        return _build_layer_pixels(f, doc, rec, scale=scale, clip_rows=clip_rows)
    key = (rec["index"], round(float(scale), 6))
    return preview_cache.get_or_build(
        key,
        lambda: _build_layer_pixels(f, doc, rec, scale=scale, clip_rows=clip_rows),
    )


def _build_layer_pixels(
    f, doc: LayeredDocument, rec: dict, scale: float = 1.0,
    clip_rows: tuple[int, int] | None = None,
) -> tuple[np.ndarray, np.ndarray, int, int] | None:
    """Construye ``(color_float32, alpha_float32, top, left)`` para una capa.

    ``clip_rows`` (solo a escala 1.0) limita la lectura al bloque de filas pedido
    mas el margen de efectos externos: el ROI devuelto es la interseccion.
    """
    n_ch = doc.n_color_channels
    b = rec["bbox"]
    top, left, bottom, right = b["top"], b["left"], b["bottom"], b["right"]
    h, w = bottom - top, right - left
    clip = clip_rows if (clip_rows is not None and scale >= 0.9999) else None
    band_y0, band_y1 = (0, doc.height) if clip is None else (
        max(0, int(clip[0])), min(doc.height, int(clip[1])))
    fx_pad = _layer_fx_pad(rec)

    # Caso 1: Capa de relleno solido / forma vectorial (SoCo / vscg)
    if rec.get("solid_color") is not None or rec.get("gradient_fill") is not None:
        vm = rec.get("vector_mask")
        has_real_m = (-3 in rec["channel_offsets"] and (rec.get("mask") or {}).get("real"))
        has_user_m = (-2 in rec["channel_offsets"] and rec.get("mask") is not None)
        vstk = rec.get("vector_stroke") or {}
        fill_enabled = vstk.get("fillEnabled", True)

        if vm and not vm.get("disable") and not has_real_m:
            subpaths = vm.get("subpaths") or []
            has_open_sp = any(not sp.get("closed", True) for sp in subpaths)
            # Trazos vectoriales sobre subpaths abiertos (incluye lineas de 2 puntos):
            # se dibujan como polilineas abiertas sin cerrar falsamente el contorno.
            if has_open_sp and vstk.get("strokeEnabled"):
                sw_px = _extract_unit_float(vstk.get("strokeStyleLineWidth"), 1.0)
                if scale < 0.9999:
                    sw_px = max(0.5, sw_px * scale)
                s_op = _extract_unit_float(vstk.get("strokeStyleOpacity"), 100.0) / 100.0
                s_clr_desc = INSP._color_from_desc(vstk.get("strokeStyleContent") or {})
                if sw_px > 0.1 and s_clr_desc:
                    st_a, (st_t, st_l, st_b, st_r) = rasterize_vector_stroke_paths(
                        vm, doc.width, doc.height, sw_px, scale=scale,
                        clip_rows=None if clip is None else (band_y0 - fx_pad, band_y1 + fx_pad),
                    )
                    if st_a.size == 0:
                        return None
                    s_clr = _descriptor_color_to_doc(s_clr_desc, n_ch)
                    sh_st, sw_st = st_b - st_t, st_r - st_l
                    out_c = np.broadcast_to(s_clr[None, None, :], (sh_st, sw_st, n_ch)).copy()
                    out_a = (st_a * s_op).astype(np.float32)
                    if has_user_m:
                        ot = int(round(st_t / scale)) if scale < 0.9999 else st_t
                        ol = int(round(st_l / scale)) if scale < 0.9999 else st_l
                        ob = int(round(st_b / scale)) if scale < 0.9999 else st_b
                        or_ = int(round(st_r / scale)) if scale < 0.9999 else st_r
                        m_full = _apply_raster_mask_to_alpha(
                            f, doc, rec,
                            np.ones((max(1, ob - ot), max(1, or_ - ol)), dtype=np.float32),
                            ot, ol,
                        )
                        if m_full.shape != out_a.shape:
                            m_full = cv2.resize(
                                m_full, (out_a.shape[1], out_a.shape[0]),
                                interpolation=cv2.INTER_AREA,
                            )
                        out_a *= m_full
                    return out_c, out_a, st_t, st_l
            vstk_sw = _extract_unit_float(vstk.get("strokeStyleLineWidth"), 1.0) if vstk.get("strokeEnabled") else 0.0
            vstk_pad = (int(math.ceil(vstk_sw)) + 4) if (clip is not None and vstk.get("strokeEnabled") and vstk_sw > 0.1) else 0
            va, (vt, vl, vb, vr), (full_vt0, full_vb0) = _rasterize_vector_mask_with_full_bounds(
                vm, doc.width, doc.height,
                clip_rows=None if clip is None else (band_y0 - fx_pad - vstk_pad, band_y1 + fx_pad + vstk_pad),
            )
            if va.size == 0:
                return None
            if va.size > 0:
                vh, vw = vb - vt, vr - vl
                orig_vt, orig_vl, orig_vb, orig_vr = vt, vl, vb, vr
                va_sil = None
                if fill_enabled is False:
                    if vstk.get("strokeEnabled"):
                        va_sil = va.copy()
                    va = np.zeros_like(va)
                elif vstk.get("strokeEnabled"):
                    va_sil = va.copy()
                # La mascara de capa (-2) recorta el resultado final (relleno + trazo),
                # no el contorno del vector (para no dibujar un borde falso en el corte).
                user_mask_full = None
                if has_user_m:
                    if not vstk.get("strokeEnabled"):
                        va = _apply_raster_mask_to_alpha(f, doc, rec, va, vt, vl)
                    else:
                        user_mask_full = _apply_raster_mask_to_alpha(
                            f, doc, rec, np.ones((vh, vw), dtype=np.float32), vt, vl
                        )
                # En vista previa, reduce la silueta ANTES de rellenar/trazar (evita
                # asignar buffers float de resolucion completa para un logo pequeno).
                if scale < 0.9999:
                    s_top = int(round(vt * scale))
                    s_left = int(round(vl * scale))
                    s_bottom = int(round(vb * scale))
                    s_right = int(round(vr * scale))
                    vw = max(1, s_right - s_left)
                    vh = max(1, s_bottom - s_top)
                    if va.shape != (vh, vw):
                        va = cv2.resize(va, (vw, vh), interpolation=cv2.INTER_AREA)
                    if va_sil is not None and va_sil.shape != (vh, vw):
                        va_sil = cv2.resize(va_sil, (vw, vh), interpolation=cv2.INTER_AREA)
                    vt, vl = s_top, s_left
                if rec.get("solid_color") is not None:
                    clr = _descriptor_color_to_doc(rec["solid_color"], n_ch)
                    col = np.broadcast_to(clr[None, None, :], (vh, vw, n_ch)).copy()
                else:
                    ang = _extract_unit_float((rec["gradient_fill"] or {}).get("Angl"), 90.0)
                    grad_origin, grad_full_h = (vt - full_vt0, full_vb0 - full_vt0) if clip is not None else (0, vh)
                    col = _render_gradient_array(
                        (rec["gradient_fill"] or {}).get("Grad"), vh, vw, ang, n_ch,
                        reverse=bool((rec["gradient_fill"] or {}).get("Rvrs", False)),
                        origin_y=grad_origin, full_h=grad_full_h,
                    )
                # Vector stroke (vstk) si esta habilitado
                if vstk.get("strokeEnabled"):
                    sw_px = _extract_unit_float(vstk.get("strokeStyleLineWidth"), 1.0)
                    if scale < 0.9999:
                        sw_px = max(0.5, sw_px * scale)
                    s_op = _extract_unit_float(vstk.get("strokeStyleOpacity"), 100.0) / 100.0
                    s_clr_desc = INSP._color_from_desc(vstk.get("strokeStyleContent") or {})
                    if sw_px > 0.1 and s_clr_desc:
                        pad = int(math.ceil(sw_px)) + 2
                        p_a = cv2.copyMakeBorder(va, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0.0)
                        if va_sil is not None:
                            p_sil = cv2.copyMakeBorder(va_sil, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=0.0)
                        else:
                            p_sil = p_a
                        fg = (p_sil >= 0.5).astype(np.uint8)
                        bg = (1 - fg).astype(np.uint8)
                        d_out = cv2.distanceTransform(bg, cv2.DIST_L2, 5)
                        d_in = cv2.distanceTransform(fg, cv2.DIST_L2, 5)
                        half = sw_px * 0.5
                        st_a = np.clip(
                            np.clip(half + 0.5 - d_out, 0.0, 1.0) * (1.0 - p_sil)
                            + np.clip(half + 0.5 - d_in, 0.0, 1.0) * p_sil,
                            0.0, 1.0,
                        ) * s_op
                        s_clr = _descriptor_color_to_doc(s_clr_desc, n_ch)
                        out_c = np.zeros((p_a.shape[0], p_a.shape[1], n_ch), dtype=np.float32)
                        out_c[pad:pad + vh, pad:pad + vw] = col
                        out_a = p_a.copy()
                        st_c = np.broadcast_to(s_clr[None, None, :], out_c.shape)
                        composite_over(out_c, out_a, st_c, st_a, 0, 0, "norm")
                        if has_user_m:
                            pad_orig = int(math.ceil(pad / scale)) if scale < 0.9999 else pad
                            m_full = _apply_raster_mask_to_alpha(
                                f, doc, rec,
                                np.ones(
                                    (orig_vb - orig_vt + 2 * pad_orig, orig_vr - orig_vl + 2 * pad_orig),
                                    dtype=np.float32,
                                ),
                                orig_vt - pad_orig,
                                orig_vl - pad_orig,
                            )
                            if m_full.shape != out_a.shape:
                                m_full = cv2.resize(
                                    m_full, (out_a.shape[1], out_a.shape[0]),
                                    interpolation=cv2.INTER_AREA,
                                )
                            out_a *= m_full
                        out_top = vt - pad
                        out_bot = out_top + out_a.shape[0]
                        if clip is not None:
                            # Si la franja recorto el vector arriba o abajo, recorta las filas
                            # artificiales del borde (donde copyMakeBorder dibujo un trazo falso).
                            keep_t = max(out_top, band_y0 - fx_pad) if orig_vt > full_vt0 else out_top
                            keep_b = min(out_bot, band_y1 + fx_pad) if orig_vb < full_vb0 else out_bot
                            if keep_b <= keep_t:
                                return None
                            if keep_t != out_top or keep_b != out_bot:
                                out_c = out_c[keep_t - out_top:keep_b - out_top]
                                out_a = out_a[keep_t - out_top:keep_b - out_top]
                                out_top = keep_t
                        return out_c, out_a, out_top, vl - pad
                if has_user_m and user_mask_full is not None:
                    if user_mask_full.shape != va.shape:
                        user_mask_full = cv2.resize(
                            user_mask_full, (va.shape[1], va.shape[0]),
                            interpolation=cv2.INTER_AREA,
                        )
                    va = va * user_mask_full
                return col, va, vt, vl

        # Solid/Gradient con mascara raster (-2/-3) o canvas completo
        if has_real_m or has_user_m:
            m = (rec["mask"]["real"] if has_real_m else rec["mask"])
            mt, ml, mb, mr = m["top"], m["left"], m["bottom"], m["right"]
            default_on = (m["default_color"] > 0) ^ bool(m.get("invert"))
            if default_on:
                rt, rl, rb, rr = 0, 0, doc.height, doc.width
            else:
                rt, rl, rb, rr = max(0, mt), max(0, ml), min(doc.height, mb), min(doc.width, mr)
            rt0, rb0 = rt, rb
            if clip is not None:
                rt = max(rt, band_y0 - fx_pad)
                rb = min(rb, band_y1 + fx_pad)
            rh, rw = rb - rt, rr - rl
            if rh <= 0 or rw <= 0:
                return None
            va = _apply_raster_mask_to_alpha(f, doc, rec, np.ones((rh, rw), dtype=np.float32), rt, rl)
            if rec.get("solid_color") is not None:
                clr = _descriptor_color_to_doc(rec["solid_color"], n_ch)
                if scale < 0.9999:
                    s_top = int(round(rt * scale))
                    s_left = int(round(rl * scale))
                    sw = max(1, int(round(rr * scale)) - s_left)
                    sh = max(1, int(round(rb * scale)) - s_top)
                    va = cv2.resize(va, (sw, sh), interpolation=cv2.INTER_AREA)
                    col = np.broadcast_to(clr[None, None, :], (sh, sw, n_ch)).copy()
                    return col, va, s_top, s_left
                col = np.broadcast_to(clr[None, None, :], (rh, rw, n_ch)).copy()
            else:
                ang = _extract_unit_float((rec["gradient_fill"] or {}).get("Angl"), 90.0)
                col = _render_gradient_array(
                    (rec["gradient_fill"] or {}).get("Grad"), rh, rw, ang, n_ch,
                    reverse=bool((rec["gradient_fill"] or {}).get("Rvrs", False)),
                    origin_y=rt - rt0, full_h=rb0 - rt0,
                )
            return _downscale_layer_roi(col, va, rt, rl, scale)

        # Relleno solido/gradiente a pantalla completa sin mascara
        if rec.get("solid_color") is not None:
            if clip is None:
                th = max(1, int(round(doc.height * scale))) if scale < 0.9999 else doc.height
                tw = max(1, int(round(doc.width * scale))) if scale < 0.9999 else doc.width
                fill_top = 0
            else:
                fill_top = max(0, band_y0 - fx_pad)
                th = min(doc.height, band_y1 + fx_pad) - fill_top
                tw = doc.width
            clr = _descriptor_color_to_doc(rec["solid_color"], n_ch)
            col = np.broadcast_to(clr[None, None, :], (th, tw, n_ch)).copy()
            return col, np.ones((th, tw), dtype=np.float32), fill_top, 0
        if rec.get("gradient_fill") is not None:
            if clip is None:
                th = max(1, int(round(doc.height * scale))) if scale < 0.9999 else doc.height
                tw = max(1, int(round(doc.width * scale))) if scale < 0.9999 else doc.width
                fill_top = 0
            else:
                fill_top = max(0, band_y0 - fx_pad)
                th = min(doc.height, band_y1 + fx_pad) - fill_top
                tw = doc.width
            ang = _extract_unit_float((rec["gradient_fill"] or {}).get("Angl"), 90.0)
            col = _render_gradient_array(
                (rec["gradient_fill"] or {}).get("Grad"), th, tw, ang, n_ch,
                reverse=bool((rec["gradient_fill"] or {}).get("Rvrs", False)),
                origin_y=fill_top, full_h=doc.height,
            )
            return col, np.ones((th, tw), dtype=np.float32), fill_top, 0

    # Caso 2: Capa raster / texto cacheado / Smart Object cacheado
    if h <= 0 or w <= 0:
        return None

    # Recorta inmediatamente al canvas (+ margen de efectos externos) ANTES de decodificar
    # canales: evita asignar GB en capas gigantes parcialmente o totalmente fuera del lienzo.
    cy0 = max(top, -fx_pad)
    cx0 = max(left, -fx_pad)
    cy1 = min(bottom, doc.height + fx_pad)
    cx1 = min(right, doc.width + fx_pad)
    if clip is not None:
        cy0 = max(cy0, band_y0 - fx_pad)
        cy1 = min(cy1, band_y1 + fx_pad)
    ch_h, ch_w = cy1 - cy0, cx1 - cx0
    if ch_h <= 0 or ch_w <= 0:
        return None

    ry0, ry1 = cy0 - top, cy1 - top
    rx0, rx1 = cx0 - left, cx1 - left

    downscale_early = scale < 0.9999
    if downscale_early:
        s_top = int(round(cy0 * scale))
        s_left = int(round(cx0 * scale))
        s_bottom = int(round(cy1 * scale))
        s_right = int(round(cx1 * scale))
        out_h = max(1, s_bottom - s_top)
        out_w = max(1, s_right - s_left)
    else:
        s_top, s_left = cy0, cx0
        out_h, out_w = ch_h, ch_w

    def _fit_ch_u8(arr_u8: np.ndarray) -> np.ndarray:
        if downscale_early and (arr_u8.shape[0] != out_h or arr_u8.shape[1] != out_w):
            return cv2.resize(arr_u8, (out_w, out_h), interpolation=cv2.INTER_AREA)
        return arr_u8

    # En modo vista previa (scale < 1), redimensionamos cada canal uint8 al vuelo ANTES
    # de pasar a float32: evita asignar >1 GB por capa en TIFFs 6750x9750 (2.7 GB).
    # El color se llena canal por canal en el buffer final (sin merged/planes extra).
    any_color = False
    if n_ch == 1:
        ch_u8 = doc.read_channel_cropped(f, rec, 0, h, w, ry0, ry1, rx0, rx1)
        if ch_u8 is None:
            return None
        ch_fit = _fit_ch_u8(ch_u8)
        col = np.multiply(ch_fit, np.float32(1.0 / 255.0), dtype=np.float32)[..., None]
        if ch_fit is not ch_u8:
            del ch_fit
        del ch_u8
        any_color = True
    else:
        col = np.empty((out_h, out_w, n_ch), dtype=np.float32)
        for cid in range(n_ch):
            ch_u8 = doc.read_channel_cropped(f, rec, cid, h, w, ry0, ry1, rx0, rx1)
            if ch_u8 is None:
                col[..., cid] = 1.0
                continue
            any_color = True
            ch_fit = _fit_ch_u8(ch_u8)
            np.multiply(ch_fit, np.float32(1.0 / 255.0), out=col[..., cid], dtype=np.float32)
            if ch_fit is not ch_u8:
                del ch_fit
            del ch_u8
    if not any_color:
        return None

    alpha_u8 = doc.read_channel_cropped(f, rec, -1, h, w, ry0, ry1, rx0, rx1)
    if alpha_u8 is not None:
        a_fit = _fit_ch_u8(alpha_u8)
        del alpha_u8
        alpha = np.multiply(a_fit, np.float32(1.0 / 255.0), dtype=np.float32)
        del a_fit
    else:
        alpha = np.ones((out_h, out_w), dtype=np.float32)

    # Mascara raster (-2 / -3) sobre el ROI recortado
    if rec.get("mask") is not None:
        if downscale_early:
            minfo = rec.get("mask") or {}
            use_real_m = (-3 in rec["channel_offsets"] and minfo.get("real") is not None)
            m_desc = minfo["real"] if use_real_m else minfo
            m_cid = -3 if use_real_m else -2
            if not m_desc.get("disabled"):
                def_v = (1.0 - m_desc["default_color"] / 255.0) if m_desc.get("invert") else (m_desc["default_color"] / 255.0)
                m_small = np.full((out_h, out_w), def_v, dtype=np.float32)
                mh_m = m_desc["bottom"] - m_desc["top"]
                mw_m = m_desc["right"] - m_desc["left"]
                if mh_m > 0 and mw_m > 0 and m_cid in rec["channel_offsets"]:
                    my0 = max(cy0, m_desc["top"])
                    mx0 = max(cx0, m_desc["left"])
                    my1 = min(cy1, m_desc["bottom"])
                    mx1 = min(cx1, m_desc["right"])
                    if my1 > my0 and mx1 > mx0:
                        m_u8 = doc.read_channel_cropped(
                            f, rec, m_cid, mh_m, mw_m,
                            my0 - m_desc["top"], my1 - m_desc["top"],
                            mx0 - m_desc["left"], mx1 - m_desc["left"],
                        )
                        if m_u8 is not None:
                            sy0_m = max(0, min(out_h, int(round((my0 - cy0) * scale))))
                            sx0_m = max(0, min(out_w, int(round((mx0 - cx0) * scale))))
                            sy1_m = max(sy0_m + 1, min(out_h, int(round((my1 - cy0) * scale))))
                            sx1_m = max(sx0_m + 1, min(out_w, int(round((mx1 - cx0) * scale))))
                            m_res = cv2.resize(m_u8, (sx1_m - sx0_m, sy1_m - sy0_m), interpolation=cv2.INTER_AREA)
                            del m_u8
                            mf = np.multiply(m_res, np.float32(1.0 / 255.0), dtype=np.float32)
                            if m_desc.get("invert"):
                                mf = 1.0 - mf
                            m_small[sy0_m:sy1_m, sx0_m:sx1_m] = mf
                            del m_res, mf
                alpha *= m_small
                del m_small
        else:
            alpha = _apply_raster_mask_to_alpha(f, doc, rec, alpha, cy0, cx0)

    # Mascara vectorial sin mascara -3 precalculada
    vm = rec.get("vector_mask")
    if vm and not vm.get("disable") and not (-3 in rec["channel_offsets"] and (rec.get("mask") or {}).get("real")):
        va, (vt, vl, vb, vr) = rasterize_vector_mask(
            vm, doc.width, doc.height,
            clip_rows=None if clip is None else (cy0, cy1),
        )
        vm_roi = np.zeros((ch_h, ch_w), dtype=np.float32)
        if va.size > 0:
            y0, x0 = max(cy0, vt), max(cx0, vl)
            y1, x1 = min(cy1, vb), min(cx1, vr)
            if y1 > y0 and x1 > x0:
                vm_roi[y0 - cy0:y1 - cy0, x0 - cx0:x1 - cx0] = va[y0 - vt:y1 - vt, x0 - vl:x1 - vl]
        del va
        if downscale_early and vm_roi.shape != (out_h, out_w):
            vm_roi = cv2.resize(vm_roi, (out_w, out_h), interpolation=cv2.INTER_AREA)
        alpha *= vm_roi
        del vm_roi

    return col, alpha, s_top, s_left


def _build_preview_mask_for_node(
    f, doc: LayeredDocument, rec: dict, scale: float,
    has_rm: bool, has_vm: bool, vm: dict | None,
) -> np.ndarray:
    """Mascara de grupo/ajuste a escala preview sin buffer de resolucion completa.

    Mismo patron ya usado en ``_build_layer_pixels`` para mascaras raster en
    preview: ``default_color`` (invertido si aplica) en todo el lienzo preview
    y solo el bbox propio de la mascara redimensionado a sus coordenadas
    escaladas. La mascara vectorial se rasteriza directamente a ``(tw, th)``
    porque los knots de Photoshop estan normalizados a ``[0..1]``.
    """
    tw = max(1, int(round(doc.width * scale)))
    th = max(1, int(round(doc.height * scale)))
    m = np.ones((th, tw), dtype=np.float32)
    if has_rm:
        minfo = rec.get("mask") or {}
        use_real = (-3 in rec["channel_offsets"] and minfo.get("real") is not None)
        m_desc = minfo["real"] if use_real else minfo
        cid = -3 if use_real else -2
        if not m_desc.get("disabled"):
            default_val = (
                (1.0 - m_desc["default_color"] / 255.0)
                if m_desc.get("invert")
                else (m_desc["default_color"] / 255.0)
            )
            m[...] = default_val
            mh = m_desc["bottom"] - m_desc["top"]
            mw = m_desc["right"] - m_desc["left"]
            if mh > 0 and mw > 0 and cid in rec["channel_offsets"]:
                y0 = max(0, m_desc["top"])
                x0 = max(0, m_desc["left"])
                y1 = min(doc.height, m_desc["bottom"])
                x1 = min(doc.width, m_desc["right"])
                if y1 > y0 and x1 > x0:
                    m_u8 = doc.read_channel_cropped(
                        f, rec, cid, mh, mw,
                        y0 - m_desc["top"], y1 - m_desc["top"],
                        x0 - m_desc["left"], x1 - m_desc["left"],
                    )
                    if m_u8 is not None:
                        sy0 = max(0, min(th, int(round(y0 * scale))))
                        sx0 = max(0, min(tw, int(round(x0 * scale))))
                        sy1 = min(th, max(sy0 + 1, int(round(y1 * scale))))
                        sx1 = min(tw, max(sx0 + 1, int(round(x1 * scale))))
                        if sy1 > sy0 and sx1 > sx0:
                            m_res = cv2.resize(
                                m_u8, (sx1 - sx0, sy1 - sy0),
                                interpolation=cv2.INTER_AREA,
                            )
                            mf = np.multiply(m_res, np.float32(1.0 / 255.0), dtype=np.float32)
                            del m_res
                            if m_desc.get("invert"):
                                mf = 1.0 - mf
                            m[sy0:sy1, sx0:sx1] = mf
                            del mf
                        del m_u8
    if has_vm and not (-3 in rec["channel_offsets"] and (rec.get("mask") or {}).get("real")):
        va, (vt, vl, vb, vr) = rasterize_vector_mask(vm, tw, th)
        if va.size == 0:
            m[...] = 0.0
        else:
            if vt > 0:
                m[:vt] = 0.0
            if vb < th:
                m[vb:] = 0.0
            if vl > 0:
                m[:, :vl] = 0.0
            if vr < tw:
                m[:, vr:] = 0.0
            if vb > vt and vr > vl:
                m[vt:vb, vl:vr] *= va
        del va
    return m


def _build_full_mask_for_node(
    f, doc: LayeredDocument, rec: dict, scale: float = 1.0,
    clip_rows: tuple[int, int] | None = None,
) -> np.ndarray | None:
    """Construye la mascara de un grupo o capa de ajuste.

    Con ``clip_rows`` devuelve solo esas filas (bandas) en vez de la mascara de
    todo el documento: mismo valor por pixel, mucha menos RAM.
    """
    if not rec:
        return None
    has_rm = rec.get("mask") is not None
    vm = rec.get("vector_mask")
    has_vm = bool(vm and not vm.get("disable"))
    if not has_rm and not has_vm:
        return None
    if clip_rows is not None:
        y0 = max(0, int(clip_rows[0]))
        y1 = min(doc.height, int(clip_rows[1]))
    else:
        y0, y1 = 0, doc.height
    if y1 <= y0:
        return None
    if scale < 0.9999 and clip_rows is None:
        return _build_preview_mask_for_node(f, doc, rec, scale, has_rm, has_vm, vm)
    m = np.ones((y1 - y0, doc.width), dtype=np.float32)
    if has_rm:
        m = _apply_raster_mask_to_alpha(f, doc, rec, m, y0, 0)
    if has_vm and not (-3 in rec["channel_offsets"] and (rec.get("mask") or {}).get("real")):
        va, (vt, vl, vb, vr) = rasterize_vector_mask(
            vm, doc.width, doc.height,
            clip_rows=None if clip_rows is None else (y0, y1),
        )
        if va.size == 0:
            m[...] = 0.0
        else:
            # Equivale a m *= full_vm (ceros fuera del bbox), sin el buffer completo.
            if vt > y0:
                m[:min(y1 - y0, vt - y0)] = 0.0
            if vb < y1:
                m[max(0, vb - y0):] = 0.0
            if vl > 0:
                m[:, :vl] = 0.0
            if vr < doc.width:
                m[:, vr:] = 0.0
            yy0, yy1 = max(y0, vt), min(y1, vb)
            if yy1 > yy0:
                m[yy0 - y0:yy1 - y0, vl:vr] *= va[yy0 - vt:yy1 - vt]
        del va
    if scale < 0.9999:
        th = max(1, int(round(doc.height * scale)))
        tw = max(1, int(round(doc.width * scale)))
        m = cv2.resize(m, (tw, th), interpolation=cv2.INTER_AREA).astype(np.float32, copy=False)
    return m


def _group_can_flatten(children: list[dict], rec_by_index: dict[int, dict]) -> bool:
    """True si un grupo en modo 'norm' sin mascara/opacidad/efectos es equivalente a aplanarlo.

    En Photoshop, componer hijos 'norm' en un buffer aislado y luego en 'norm' sobre el lienzo
    es matematicamente identico a componer directo sobre el lienzo mientras ningun descendiente
    visible use un modo de fusion distinto a 'norm'/'pass' ni una capa de ajuste.
    """
    for ch in children:
        if ch.get("kind") == "group":
            if not ch.get("visible", True):
                continue
            frec = rec_by_index.get(ch.get("folder_index"))
            gm = (frec.get("blend_mode") if frec else "pass") or "pass"
            if gm not in ("pass", "norm"):
                return False
            if not _group_can_flatten(ch.get("children") or [], rec_by_index):
                return False
        else:
            if not ch.get("visible", True):
                continue
            if ch.get("adjustment") is not None:
                return False
            bm = ch.get("blend_mode") or "norm"
            if bm not in ("norm", "pass"):
                return False
    return True


def _render_children(
    f,
    doc: LayeredDocument,
    children: list[dict],
    canvas_c: np.ndarray,
    canvas_a: np.ndarray,
    skip_layer_indices: set[int],
    rec_by_index: dict[int, dict],
    scale: float = 1.0,
    origin_y: int = 0,
    preview_cache: _PreviewLayerCache | None = None,
    cacheable_indices: set[int] | None = None,
) -> None:
    """Compone una lista de nodos (bottom-to-top) respetando clipping masks y grupos.

    ``canvas_c``/``canvas_a`` pueden ser una franja horizontal del documento:
    ``origin_y`` es la fila del documento que corresponde a la fila 0 del canvas.
    """
    idx = 0
    n = len(children)
    band_rows = canvas_c.shape[0]
    band_w = canvas_c.shape[1]
    clip = None
    if scale >= 0.9999 and (origin_y != 0 or band_rows != doc.height):
        clip = (origin_y, origin_y + band_rows)
    while idx < n:
        node = children[idx]

        # Grupo / carpeta
        if node.get("kind") == "group":
            idx += 1
            if not node.get("visible", True):
                continue
            frec = rec_by_index.get(node.get("folder_index"))
            g_mode = (frec.get("blend_mode") if frec else "pass") or "pass"
            g_op = (float(frec.get("opacity", 255)) / 255.0) if frec else 1.0
            g_fx = _scale_effects(frec.get("effects") if frec else None, scale)
            has_fx = bool(isinstance(g_fx, dict) and g_fx.get("masterFXSwitch", True) and g_fx.get("effects"))

            # Los efectos del grupo (desenfoque/sombra/trazo) necesitan filas extra
            # alrededor de la franja para no dejar costuras en los bordes de banda.
            g_pad = _layer_fx_pad(frec) if (clip is not None and has_fx and frec) else 0
            sy0 = max(0, origin_y - g_pad) if clip is not None else origin_y
            sy1 = min(doc.height, origin_y + band_rows + g_pad) if clip is not None else origin_y + band_rows
            if clip is not None:
                g_mask = _build_full_mask_for_node(
                    f, doc, frec, scale=scale, clip_rows=(sy0, sy1)) if frec else None
            else:
                g_mask = _build_full_mask_for_node(f, doc, frec, scale=scale) if frec else None

            can_direct = (
                g_op >= 0.999
                and g_mask is None
                and not has_fx
                and (
                    g_mode == "pass"
                    or (g_mode == "norm" and _group_can_flatten(node["children"], rec_by_index))
                )
            )
            if can_direct:
                _render_children(
                    f, doc, node["children"], canvas_c, canvas_a,
                    skip_layer_indices, rec_by_index, scale=scale, origin_y=origin_y,
                    preview_cache=preview_cache, cacheable_indices=cacheable_indices,
                )
            else:
                # Grupo aislado (o Pass Through con opacidad/mascara/efectos)
                sub_h = sy1 - sy0
                if g_mode != "pass" or sub_h != band_rows:
                    sub_c = np.ones((sub_h, band_w, canvas_c.shape[2]), dtype=np.float32)
                    if g_mode == "pass":
                        # Conserva el fondo real dentro de la franja visible; fuera de
                        # ella solo importa la silueta (los efectos leen sub_a).
                        off = origin_y - sy0
                        sub_c[off:off + band_rows] = canvas_c
                else:
                    sub_c = canvas_c.copy()
                sub_a = np.zeros((sub_h, band_w), dtype=np.float32)
                _render_children(
                    f, doc, node["children"], sub_c, sub_a,
                    skip_layer_indices, rec_by_index, scale=scale, origin_y=sy0,
                    preview_cache=preview_cache, cacheable_indices=cacheable_indices,
                )
                if g_mask is not None:
                    sub_a *= g_mask
                    del g_mask
                eff_mode = "norm" if g_mode == "pass" else g_mode
                composite_layer_with_effects(
                    canvas_c, canvas_a, sub_c, sub_a, sy0 - origin_y, 0,
                    eff_mode, g_op, 1.0, g_fx,
                    grad_origin_y=sy0 if clip is not None else 0,
                    grad_full_h=doc.height if clip is not None else None,
                )
                del sub_c, sub_a
            continue

        # Capa normal / ajuste / base de clipping mask
        rec = node
        idx += 1

        # Recolecta posibles capas encadenadas con clipping=True encima de esta base
        clipped_children = []
        while idx < n and children[idx].get("kind") != "group" and children[idx].get("clipping"):
            clipped_children.append(children[idx])
            idx += 1

        if rec["index"] in skip_layer_indices or not rec.get("visible", True):
            continue

        op = float(rec.get("opacity", 255)) / 255.0
        fill_op = float(rec.get("fill_opacity", 255)) / 255.0
        if op <= 1e-5:
            continue

        # Capa de ajuste independiente (no clipped)
        if rec.get("adjustment") is not None and not clipped_children:
            adj_mask = _build_full_mask_for_node(f, doc, rec, scale=scale, clip_rows=clip)
            apply_adjustment_to_canvas(canvas_c, canvas_a, rec["adjustment"], adj_mask, op, rec["blend_mode"])
            continue

        built = _build_layer_pixels_maybe_cached(
            f, doc, rec, scale, clip, preview_cache, cacheable_indices)
        if built is None:
            continue
        col, alpha, top, left = built

        # Si hay capas recortadas encima (clipping mask), componemos sobre el bbox de la base
        if clipped_children:
            bh, bw = alpha.shape
            clip_c = col
            clip_a = np.ones((bh, bw), dtype=np.float32)
            for crec in clipped_children:
                if crec["index"] in skip_layer_indices or not crec.get("visible", True):
                    continue
                c_op = float(crec.get("opacity", 255)) / 255.0
                if c_op <= 1e-5:
                    continue
                if crec.get("adjustment") is not None:
                    # Ajuste recortado a la capa base
                    apply_adjustment_to_canvas(clip_c, clip_a, crec["adjustment"], None, c_op, crec["blend_mode"])
                    continue
                cbuilt = _build_layer_pixels_maybe_cached(
                    f, doc, crec, scale,
                    None if clip is None else (top, top + bh),
                    preview_cache, cacheable_indices,
                )
                if cbuilt is None:
                    continue
                ccol, calpha, ctop, cleft = cbuilt
                composite_over(clip_c, clip_a, ccol, calpha * c_op, ctop - top, cleft - left, crec["blend_mode"])
                del ccol, calpha
            col = clip_c
            del clip_a

        eff_scaled = _scale_effects(rec.get("effects"), scale)
        g_orig_y, g_full_h = 0, None
        if clip is not None and _effects_have_grfl(eff_scaled):
            full_t, full_b = _layer_full_vertical_span(rec, doc, _layer_fx_pad(rec))
            if full_b > full_t:
                g_orig_y = top - full_t
                g_full_h = full_b - full_t

        composite_layer_with_effects(
            canvas_c, canvas_a, col, alpha, top - origin_y, left,
            rec["blend_mode"], op, fill_op, eff_scaled,
            grad_origin_y=g_orig_y, grad_full_h=g_full_h,
        )
        del col, alpha


_PAGE_LAYER_RE = re.compile(r"^p[aá]g\.?\s*(\d+)\b", re.IGNORECASE)
_FACE_PAGE_WORDS = ("portada", "contraportada", "frente", "vuelta")


def _find_page_nodes(tree: dict, page_name: str, all_page_names: set[str]) -> tuple[list[dict], bool]:
    """Selecciona que nodos raiz/subgrupo deben renderizarse para ``page_name``.

    Emula el comportamiento de ``batch_update.jsx``:
      * Capas raiz fuera de grupos de pagina (p.ej. ``Fondo``) se conservan si son visibles.
      * El grupo ``page_name`` se fuerza visible aunque en el archivo este oculto.
      * Los demas grupos de pagina (``all_page_names - {page_name}``) y los grupos
        legacy (``viejo``/``antiguos``) se ocultan.
      * Una capa raiz rasterizada con nombre de pagina (``Pag 6 copia``) solo se
        conserva si es la pagina pedida y no hay grupo editable que la reemplace.
      * Dentro de un contenedor con paginas anidadas, las capas sueltas hermanas
        (flattenings como ``NONNA / 1``) se excluyen salvo fondos compartidos.
    """
    legacy_words = ("viejo", "antiguo", "old", "baja")

    def _is_legacy(nm: str) -> bool:
        low = (nm or "").strip().lower()
        return any(w in low for w in legacy_words)

    def _norm(s) -> str:
        return str(s or "").strip().casefold()

    def _is_background(nm: str) -> bool:
        low = _norm(nm)
        return "fondo" in low or "background" in low

    page_norm = _norm(page_name)
    pages_norm = {_norm(n) for n in (all_page_names or ()) if _norm(n)}
    has_faces = any(n.startswith(w) for n in pages_norm for w in _FACE_PAGE_WORDS)
    target_m = _PAGE_LAYER_RE.search(str(page_name or ""))
    target_num = int(target_m.group(1)) if target_m else None

    def _page_layer(name: str):
        """('num', 6) para 'Pag 6 copia', ('face', 'portada') o None."""
        clean = str(name or "").strip()
        m = _PAGE_LAYER_RE.match(clean)
        if m:
            return ("num", int(m.group(1)))
        low = _norm(clean)
        if has_faces and any(low.startswith(w) for w in _FACE_PAGE_WORDS):
            return ("face", low)
        return None

    def _tree_has_page(children: list[dict], prefix: tuple[str, ...]) -> bool:
        for ch in children:
            if ch.get("kind") != "group":
                continue
            nm = (ch.get("name") or "").strip()
            path = prefix + (nm,)
            if _norm(nm) == page_norm or _norm(" / ".join(path)) == page_norm:
                return True
            if _tree_has_page(ch.get("children") or [], path):
                return True
        return False

    page_group_exists = _tree_has_page(tree["children"], ())

    def _clone_for_page(children: list[dict], prefix: tuple[str, ...],
                        matched_flag: list[bool]) -> tuple[list[dict], bool]:
        out: list[dict] = []
        has_page_group = False
        contributes = False
        for ch in children:
            if ch.get("kind") != "group":
                if prefix == ():
                    info = _page_layer(ch.get("name"))
                    if info is not None:
                        kind, value = info
                        same_page = (value == target_num if kind == "num"
                                     else page_norm == value
                                     or page_norm.endswith("/ " + value))
                        if not same_page or page_group_exists:
                            continue
                out.append(ch)
                continue
            nm = (ch.get("name") or "").strip()
            path = prefix + (nm,)
            nm_norm = _norm(nm)
            full_norm = _norm(" / ".join(path))
            is_page = nm_norm in pages_norm or full_norm in pages_norm
            if nm_norm == page_norm or full_norm == page_norm:
                matched_flag[0] = True
                has_page_group = True
                contributes = True
                cp = dict(ch)
                cp["visible"] = True
                out.append(cp)
            elif is_page or _is_legacy(nm):
                has_page_group = True
                continue
            else:
                sub_match = [False]
                sub_children, sub_has_page = _clone_for_page(ch["children"], path, sub_match)
                if sub_match[0]:
                    matched_flag[0] = True
                    has_page_group = True
                    contributes = True
                    cp = dict(ch)
                    cp["visible"] = True
                    cp["children"] = sub_children
                    out.append(cp)
                elif sub_has_page:
                    # Contenedor de otras paginas: no renderizar el arbol entero.
                    has_page_group = True
                elif ch.get("visible", True):
                    out.append(ch)
        if prefix != () and contributes:
            # Un rasterizado suelto del contenedor (p.ej. 'NONNA / 1') taparia
            # la pagina pedida: solo sobreviven los fondos compartidos.
            out = [n for n in out
                   if n.get("kind") == "group" or _is_background(n.get("name"))]
        return out, has_page_group

    matched = [False]
    selected, _ = _clone_for_page(tree["children"], (), matched)
    return selected, matched[0]


def render_page_native(
    doc: LayeredDocument,
    page_name: str | None = None,
    all_page_names: set[str] | None = None,
    hide_layer_indices: set[int] | None = None,
) -> np.ndarray:
    """Renderiza una pagina a matriz ``uint8`` en espacio CMYK (tinta directa) o RGB.

    Devuelve ``(H, W, 4) uint8`` CMYK (0=blanco, 255=100% tinta) si el documento es
    CMYK, o ``(H, W, 3) uint8`` RGB si el documento es RGB.
    """
    bg_u8, _ = render_page_bg_and_orig_native(
        doc,
        page_name=page_name,
        all_page_names=all_page_names,
        hide_layer_indices=hide_layer_indices,
        also_render_orig=False,
    )
    return bg_u8


def _is_flat_single_page_label(page_name: str) -> bool:
    nm = " ".join(str(page_name or "").replace("\xa0", " ").split()).lower()
    return nm in ("página 1", "pagina 1", "pag 1", "pág 1", "page 1")


_BAND_ROWS = 512
_BAND_MIN_PIXELS = 12_000_000


def render_page_bg_and_orig_native(
    doc: LayeredDocument,
    page_name: str | None = None,
    all_page_names: set[str] | None = None,
    hide_layer_indices: set[int] | None = None,
    also_render_orig: bool = True,
    max_dim: int | None = None,
    collect_garbage: bool = True,
    preview_cache: "_PreviewLayerCache | None" = None,
    cacheable_layer_indices: set[int] | None = None,
) -> tuple[np.ndarray, np.ndarray | None]:
    """Renderiza el fondo limpio (ocultando precios) y opcionalmente ``orig`` en una pasada.

    Reutiliza ``canvas_c``/``canvas_a`` in-place para ``orig`` (sin duplicar memoria) y
    admite ``max_dim`` para generar vistas previas rapidas y ligeras en RAM durante importacion.
    A resolucion completa y documentos grandes renderiza por franjas horizontales
    (``_BAND_ROWS``) para acotar la RAM: mismos pixeles, temporales de banda.
    """
    h, w, n_ch = doc.height, doc.width, doc.n_color_channels
    if h <= 0 or w <= 0:
        raise ValueError(f"Dimensiones invalidas en {doc.path}: {w}x{h}")

    scale = 1.0
    if max_dim and int(max_dim) > 0 and max(h, w) > int(max_dim):
        scale = float(int(max_dim)) / float(max(h, w))
    ch = max(1, int(round(h * scale)))
    cw = max(1, int(round(w * scale)))
    banded = scale >= 0.9999 and (h * w) >= _BAND_MIN_PIXELS

    rec_by_index = {r["index"]: r for r in doc.records}
    skip = set(hide_layer_indices or ())

    if page_name is not None:
        nodes, matched = _find_page_nodes(doc.tree, page_name, set(all_page_names or {page_name}))
        if not matched:
            if _is_flat_single_page_label(page_name):
                # PSD/TIFF de una sola lamina sin grupo "Pag N": el documento
                # completo ES la pagina pedida.
                nodes = doc.tree["children"]
            else:
                raise ValueError("pagina no encontrada: %s" % page_name)
    else:
        nodes = doc.tree["children"]

    out_ch = 3 if (doc.color_mode != "CMYK" and n_ch == 1) else n_ch

    def _to_out(c_arr: np.ndarray, out: np.ndarray | None = None, out_y0: int = 0) -> np.ndarray:
        # Conversion in-place sobre el canvas float32 (se descarta despues): evita
        # duplicar el buffer completo antes de pasar a uint8.
        np.multiply(c_arr, 255.0, out=c_arr)
        np.rint(c_arr, out=c_arr)
        np.clip(c_arr, 0.0, 255.0, out=c_arr)
        u8 = c_arr.astype(np.uint8)
        if doc.color_mode == "CMYK":
            np.invert(u8, out=u8)
        elif n_ch == 1:
            u8 = np.repeat(u8, 3, axis=2)
        if out is not None:
            out[out_y0:out_y0 + u8.shape[0]] = u8
            return out
        return u8

    def _render_banded(f, nodes, skip_idx: set[int], out: np.ndarray) -> None:
        # Los canales ZIP (comp 2/3) conservan su descompresor entre bandas
        # (pool por render via thread-local): O(N) en vez de O(bandas^2).
        pool = _ZipStreamPool()
        _zip_tls.pool = pool
        try:
            for y0 in range(0, h, _BAND_ROWS):
                y1 = min(h, y0 + _BAND_ROWS)
                canvas_c = np.ones((y1 - y0, w, n_ch), dtype=np.float32)
                canvas_a = np.ones((y1 - y0, w), dtype=np.float32)
                _render_children(
                    f, doc, nodes, canvas_c, canvas_a, skip_idx, rec_by_index,
                    scale=1.0, origin_y=y0,
                    preview_cache=preview_cache,
                    cacheable_indices=cacheable_layer_indices,
                )
                _to_out(canvas_c, out, y0)
                del canvas_c, canvas_a
        finally:
            if getattr(_zip_tls, "pool", None) is pool:
                _zip_tls.pool = None
            pool.close()

    with open(doc.path, "rb") as f:
        if banded:
            bg_out = np.empty((h, w, out_ch), dtype=np.uint8)
            _render_banded(f, nodes, skip, bg_out)
            orig_out = None
            if also_render_orig and skip:
                orig_out = np.empty_like(bg_out)
                _render_banded(f, nodes, set(), orig_out)
        else:
            canvas_c = np.ones((ch, cw, n_ch), dtype=np.float32)
            canvas_a = np.ones((ch, cw), dtype=np.float32)
            _render_children(
                f, doc, nodes, canvas_c, canvas_a, skip, rec_by_index, scale=scale,
                preview_cache=preview_cache,
                cacheable_indices=cacheable_layer_indices,
            )
            bg_out = _to_out(canvas_c)
            orig_out = None
            if also_render_orig and skip:
                # Recorrer de nuevo el arbol conserva grupos, clipping y orden real de capas.
                canvas_c = np.ones((ch, cw, n_ch), dtype=np.float32)
                canvas_a = np.ones((ch, cw), dtype=np.float32)
                _render_children(
                    f, doc, nodes, canvas_c, canvas_a, set(), rec_by_index, scale=scale,
                    preview_cache=preview_cache,
                    cacheable_indices=cacheable_layer_indices,
                )
                orig_out = _to_out(canvas_c)
            del canvas_c, canvas_a
    if collect_garbage:
        gc.collect()
    return bg_out, orig_out


def render_pages_preview_parallel(
    file_path: str,
    page_jobs: list[dict],
    all_page_names: set[str],
    max_dim: int = 1400,
    max_workers: int | None = None,
    doc: LayeredDocument | None = None,
) -> tuple[LayeredDocument, dict[str, np.ndarray]]:
    """Renderiza varias paginas en paralelo reutilizando los metadatos del documento.

    ``page_jobs`` es ``[{"page_name": str | None, "hide_layer_indices": set[int]}]``.
    Un ``page_name`` ``None`` renderiza el documento completo; ``key`` o ``slug``
    opcionales definen la clave del resultado.
    Cada hilo abre su propio handle de solo lectura, asi que ``ImagingDecoder``,
    ``cv2.resize`` y NumPy corren en paralelo liberando el GIL.

    Devuelve ``(doc, {key: bg_arr})``.
    """
    if doc is None:
        doc = open_layered_document(file_path)
    if not page_jobs:
        return doc, {}

    pages = set(all_page_names or ())
    workers = int(max_workers) if max_workers else 4
    workers = max(1, min(workers, os.cpu_count() or 2, len(page_jobs)))

    # Capas raiz fuera de grupos de pagina (fondos/marcos/logos compartidos):
    # a escala preview se decodifican/escalan una sola vez entre todas las
    # paginas de esta llamada. Cache acotada y scoped a esta llamada.
    preview_cache = _PreviewLayerCache() if len(page_jobs) >= 2 else None
    cacheable_indices: set[int] | None = None
    if preview_cache is not None:
        pages_norm = {str(p).strip().casefold() for p in pages if str(p).strip()}
        cacheable_indices = set()

        def _collect_shared(node: dict) -> None:
            if node.get("kind") == "group":
                if str(node.get("name") or "").strip().casefold() in pages_norm:
                    return
                for ch in node.get("children") or []:
                    _collect_shared(ch)
                return
            if _PAGE_LAYER_RE.match(str(node.get("name") or "").strip()):
                return
            idx = node.get("index")
            if isinstance(idx, int):
                cacheable_indices.add(idx)

        for _ch in (doc.tree or {}).get("children") or []:
            _collect_shared(_ch)

    def _render_one(job: dict) -> tuple[str, np.ndarray]:
        page_name = job.get("page_name")
        if page_name is not None:
            page_name = str(page_name)
        bg_arr, _ = render_page_bg_and_orig_native(
            doc,
            page_name=page_name,
            all_page_names=pages,
            hide_layer_indices=set(job.get("hide_layer_indices") or ()),
            also_render_orig=False,
            max_dim=max_dim,
            collect_garbage=False,
            preview_cache=preview_cache,
            cacheable_layer_indices=cacheable_indices,
        )
        key = job.get("key") or job.get("slug") or page_name or ""
        return key, bg_arr

    try:
        if workers == 1:
            rendered = [_render_one(job) for job in page_jobs]
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="autocarta-render") as ex:
                futures = [ex.submit(_render_one, job) for job in page_jobs]
                rendered = [fu.result() for fu in futures]
    finally:
        if preview_cache is not None:
            preview_cache.clear()
    return doc, dict(rendered)


def _rgb_to_cmyk_u8(rgb_u8: np.ndarray, icc_bytes: bytes | None = None) -> tuple[np.ndarray, bytes | None]:
    """Convierte RGB uint8 a CMYK uint8 usando FOGRA39 si esta disponible."""
    im_rgb = Image.fromarray(rgb_u8, mode="RGB")
    try:
        from autocarta.exporter import icc_profiles
        cmyk_icc = icc_profiles.load_profile_bytes("Coated FOGRA39")
        if cmyk_icc:
            src_prof = ImageCms.ImageCmsProfile(io.BytesIO(icc_bytes)) if icc_bytes else ImageCms.createProfile("sRGB")
            dst_prof = ImageCms.ImageCmsProfile(io.BytesIO(cmyk_icc))
            im_cmyk = ImageCms.profileToProfile(im_rgb, src_prof, dst_prof, outputMode="CMYK")
            return np.asarray(im_cmyk), cmyk_icc
    except Exception:
        pass
    return np.asarray(im_rgb.convert("CMYK")), None


def save_cmyk_tiff(arr: np.ndarray, out_path: str, color_mode: str = "CMYK",
                   dpi: float = 300.0, icc_profile: bytes | None = None) -> str:
    """Guarda un fondo LZW con DPI y perfil ICC preservado (escritura atomica).

    Los maestros RGB se guardan como TIFF RGB con su perfil original, sin pasar
    por CMYK: ese round-trip deslavaba azules/rojos/naranjas. Los fondos CMYK
    conservan el flujo de conversion de siempre.
    """
    out_path = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    from autocarta.exporter import icc_profiles
    if color_mode == "RGB" and arr.ndim == 3 and arr.shape[-1] == 3:
        im = Image.fromarray(np.asarray(arr, dtype=np.uint8), mode="RGB")
        icc_to_save = icc_profile or icc_profiles.get_srgb_icc_bytes()
    else:
        if color_mode != "CMYK" or arr.shape[-1] != 4:
            cmyk_arr, conv_icc = _rgb_to_cmyk_u8(arr, icc_bytes=icc_profile)
            icc_to_save = conv_icc or icc_profile
        else:
            cmyk_arr = arr
            icc_to_save = icc_profile
        # Nunca escribir un fondo CMYK sin perfil: si falta o no es CMYK, FOGRA39.
        icc_to_save, _icc_name, _icc_assumed = icc_profiles.ensure_cmyk_icc(icc_to_save)
        im = Image.fromarray(cmyk_arr, mode="CMYK")

    save_kw: dict[str, Any] = {
        "compression": "tiff_lzw",
        "dpi": (float(dpi or 300.0), float(dpi or 300.0)),
    }
    if icc_to_save:
        save_kw["icc_profile"] = icc_to_save
    tmp = out_path + ".tmp"
    im.save(tmp, format="TIFF", **save_kw)
    os.replace(tmp, out_path)
    return out_path
