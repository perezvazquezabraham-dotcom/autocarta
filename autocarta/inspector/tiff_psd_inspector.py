"""Inspector de solo lectura para Layered TIFF (.tif/.tiff), PSD (v1) y PSB (v2).

Diseno de memoria/rendimiento:
  * Nunca se cargan los canales de pixeles rasterizados en RAM. Se hace seek
    sobre los datos de imagen de cada capa usando ``channel_data_length``.
  * Solo se leen encabezados TIFF/IFD, el bloque ImageSourceData (tag 37724),
    registros de capa, metadatos (luni/lsct), texto (TySh/EngineData), efectos
    (lfx2/lmfx/lrFX) y Smart Objects / enlaces (SoLd/SoLE/PlLd/lnk2/lnkE).

Nota sobre el byte-order real de los TIFF de MVC (verificado empiricamente):
  * El "framing" Photoshop dentro de ImageSourceData va en LITTLE-ENDIAN con los
    FourCC (8BIM, claves de bloque, blend mode) invertidos byte a byte ('MIB8',
    'ryaL', 'mron'...). Las longitudes son enteros LE de 4 bytes.
  * Los registros de capa (bbox, canales, flags, nombre Pascal) son LE.
  * luni = contador LE + texto UTF-16LE. lsct = tipo LE + FourCC invertidos.
  * lfx2/lmfx/SoLd/PlLd/lnk2/lnkE = descriptores LE con FourCC invertidos y
    cadenas UTF-16LE.
  * TySh es la excepcion: version+transform LE, pero el descriptor de texto
    (Txt /EngineData) va en BIG-ENDIAN con FourCC normales y UTF-16BE.
  * En .psd/.psb normales todo es BIG-ENDIAN con FourCC normales.

El inspector detecta el modo (reversed/LE vs normal/BE) y parsea cada bloque en
su endian correcto, de forma determinista.
"""

from __future__ import annotations

import copy
import hashlib
import json
import pickle
import os
import re
import struct
import tempfile
import threading
import time

# ---------------------------------------------------------------------------
# Utilidades de memoria (Windows, stdlib via ctypes; fallback portable)
# ---------------------------------------------------------------------------

def peak_memory_mb() -> float:
    """Pico de working set del proceso en MB (solo lectura, sin dependencias)."""
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        handle = k32.GetCurrentProcess()
        try:
            psapi = ctypes.windll.psapi
        except OSError:
            psapi = k32
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            return pmc.PeakWorkingSetSize / (1024.0 * 1024.0)
    except Exception:
        pass
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except Exception:
        return -1.0


# ---------------------------------------------------------------------------
# Tokens con pinta de precio (regex determinista)
# ---------------------------------------------------------------------------

PRICE_RE = re.compile(
    r"\+\s*\$\s*\d+(?:[.,]\d+)?"      # +$79
    r"|\$\s*\d+(?:[.,]\d+)?"           # $125
    r"|\+\s*\d+(?:[.,]\d+)?"           # +79
    r"|\bIND\b"                        # IND (indeterminado)
    r"|\b\d{2,6}(?:[.,]\d+)?\b"        # 145, 125.50
)


def find_price_tokens(text: str) -> list:
    out = []
    for m in PRICE_RE.finditer(text):
        out.append({"start": m.start(), "end": m.end(), "text": m.group(0)})
    return out


# ---------------------------------------------------------------------------
# Parser de EngineData (sintaxis PostScript/PDF de Adobe)
# ---------------------------------------------------------------------------

_WS_BYTES = frozenset((0x20, 0x09, 0x0A, 0x0D, 0x0C))
_DELIM_BYTES = _WS_BYTES | frozenset((0x28, 0x29, 0x3C, 0x3E, 0x5B, 0x5D,
                                     0x7B, 0x7D, 0x2F, 0x25))
_INTEGER_RE = re.compile(r"[+-]?\d+")


class EngineDataParser:
    """Parser robusto del diccionario Adobe EngineData (bytes -> dict)."""

    def __init__(self, data: bytes):
        if isinstance(data, str):
            data = data.encode("latin1")
        self.s = data
        self.i = 0
        self.n = len(data)

    def parse(self) -> dict:
        self._ws()
        val = self._value()
        return val if isinstance(val, dict) else {"_root": val}

    # -- helpers de bajo nivel ------------------------------------------------
    def _ws(self):
        s, n = self.s, self.n
        i = self.i
        ws = _WS_BYTES
        while i < n:
            c = s[i]
            if c in ws:
                i += 1
            elif c == 0x25:  # % comentario hasta fin de linea
                while i < n and s[i] not in (0x0A, 0x0D):
                    i += 1
            else:
                break
        self.i = i
        return i

    def _peek(self) -> int:
        return self.s[self.i] if self.i < self.n else -1

    def _value(self):
        i = self._ws()
        s, n = self.s, self.n
        c = s[i] if i < n else -1
        if c == -1:
            return None
        if c == 0x3C and i + 1 < n and s[i + 1] == 0x3C:  # <<
            return self._dict()
        if c == 0x5B:  # [
            return self._array()
        if c == 0x28:  # (
            return self._string()
        if c == 0x2F:  # /name  (clave suelta -> la consume el dict)
            return self._name()
        return self._token()

    def _name(self) -> str:
        s, n = self.s, self.n
        assert s[self.i] == 0x2F
        i = self.i + 1
        start = i
        delims = _DELIM_BYTES
        while i < n:
            if s[i] in delims:
                break
            i += 1
        self.i = i
        return s[start:i].decode("latin1")

    def _dict(self) -> dict:
        self.i += 2  # <<
        out = {}
        s, n = self.s, self.n
        while True:
            i = self._ws()
            c = s[i] if i < n else -1
            if c == -1:
                break
            if c == 0x3E and i + 1 < n and s[i + 1] == 0x3E:
                self.i = i + 2
                break
            if c != 0x2F:
                # token inesperado: intentar recuperacion saltando un valor
                self._value()
                continue
            key = self._name()
            val = self._value()
            out[key] = val
        return out

    def _array(self) -> list:
        self.i += 1  # [
        out = []
        s, n = self.s, self.n
        while True:
            i = self._ws()
            c = s[i] if i < n else -1
            if c == -1:
                break
            if c == 0x5D:  # ]
                self.i = i + 1
                break
            out.append(self._value())
        return out

    def _string(self) -> str:
        s, n = self.s, self.n
        i = self.i + 1  # (
        buf = bytearray()
        append = buf.append
        depth = 1
        while i < n:
            c = s[i]
            i += 1
            if c == 0x5C:  # backslash
                if i >= n:
                    break
                e = s[i]
                i += 1
                if e == 0x6E:
                    append(0x0A)
                elif e == 0x72:
                    append(0x0D)
                elif e == 0x74:
                    append(0x09)
                elif e == 0x62:
                    append(0x08)
                elif e == 0x66:
                    append(0x0C)
                elif e in (0x28, 0x29, 0x5C):
                    append(e)
                elif 0x30 <= e <= 0x37:  # octal \ddd
                    oct_ = chr(e)
                    for _ in range(2):
                        if i < n and 0x30 <= s[i] <= 0x37:
                            oct_ += chr(s[i])
                            i += 1
                        else:
                            break
                    append(int(oct_, 8) & 0xFF)
                elif e in (0x0A, 0x0D):  # continuacion de linea
                    if e == 0x0D and i < n and s[i] == 0x0A:
                        i += 1
                else:
                    append(e)
            elif c == 0x28:
                depth += 1
                append(c)
            elif c == 0x29:
                depth -= 1
                if depth == 0:
                    break
                append(c)
            else:
                append(c)
        self.i = i
        raw = bytes(buf)
        if raw[:2] == b"\xfe\xff":
            return raw[2:].decode("utf-16-be", "replace")
        if raw[:2] == b"\xff\xfe":
            return raw[2:].decode("utf-16-le", "replace")
        # Texto UTF-16BE sin BOM (heuristica: muchos bytes 0x00 intercalados)
        if len(raw) >= 2 and len(raw) % 2 == 0 and raw[1:2] == b"\x00" and raw[0] != 0:
            try:
                return raw.decode("utf-16-be")
            except UnicodeDecodeError:
                pass
        return raw.decode("latin1")

    def _token(self):
        s, n = self.s, self.n
        i = start = self.i
        delims = _DELIM_BYTES
        while i < n:
            if s[i] in delims:
                break
            i += 1
        self.i = i
        tok = s[start:i].decode("latin1")
        if tok == "true":
            return True
        if tok == "false":
            return False
        if tok == "null":
            return None
        try:
            if _INTEGER_RE.fullmatch(tok):
                return int(tok)
            return float(tok)
        except ValueError:
            return tok


def _color_info(fill: dict) -> dict:
    """Normaliza FillColor/StrokeColor conservando Type y Values exactos."""
    if not isinstance(fill, dict):
        return {}
    typ = fill.get("Type")
    values = fill.get("Values")
    info = {"Type": typ, "Values": values}
    if isinstance(values, list):
        n = len(values)
        if n >= 4:
            info["space"] = "CMYK"
        elif n == 3:
            info["space"] = "RGB"
        elif n == 1:
            info["space"] = "Gray"
        else:
            info["space"] = "Unknown(%d)" % n
    return info


JUSTIFICATION = {0: "left", 1: "right", 2: "center", 3: "justify",
                 4: "justifyAll", 5: "justifyFull"}


def parse_engine_data(raw: bytes) -> dict:
    """Extrae texto, FontSet, StyleRuns y ParagraphRuns de un blob EngineData."""
    result = {
        "text": "",
        "font_set": [],
        "style_runs": [],
        "paragraph_runs": [],
        "price_tokens": [],
        "engine_ok": False,
    }
    try:
        doc = EngineDataParser(raw).parse()
    except Exception as exc:  # pragma: no cover - tolerancia
        result["error"] = "parse: %r" % exc
        return result

    ed = doc.get("EngineDict", doc)
    editor = ed.get("Editor", {}) if isinstance(ed, dict) else {}
    text = editor.get("Text", "")
    if not isinstance(text, str):
        text = str(text)
    result["text"] = text
    result["engine_ok"] = True

    # Geometria del contenedor de texto (Point Text = 0, Area/Box Text = 1).
    rendered = ed.get("Rendered", {}) if isinstance(ed, dict) else {}
    shapes = rendered.get("Shapes", {}) if isinstance(rendered, dict) else {}
    children = shapes.get("Children", []) if isinstance(shapes, dict) else []
    sh0 = (children[0] if isinstance(children, (list, tuple)) and children
           and isinstance(children[0], dict) else {})
    shape_type = sh0.get("ShapeType")
    if isinstance(shape_type, int) and not isinstance(shape_type, bool):
        result["shape_type"] = shape_type
    cookie = sh0.get("Cookie", {})
    photo = cookie.get("Photoshop", {}) if isinstance(cookie, dict) else {}
    box_bounds = photo.get("BoxBounds") if isinstance(photo, dict) else None
    if (isinstance(box_bounds, (list, tuple)) and len(box_bounds) == 4
            and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                    for v in box_bounds)):
        result["box_bounds"] = [float(v) for v in box_bounds]

    # FontSet (ResourceDict o DocumentResources)
    font_set = []
    for holder in (doc.get("ResourceDict", {}), doc.get("DocumentResources", {}), ed):
        if isinstance(holder, dict) and "FontSet" in holder:
            fs = holder["FontSet"]
            if isinstance(fs, list):
                for f in fs:
                    if isinstance(f, dict):
                        font_set.append({
                            "Name": f.get("Name"),
                            "Script": f.get("Script"),
                            "FontType": f.get("FontType"),
                            "Synthetic": f.get("Synthetic"),
                        })
                    else:
                        font_set.append({"Name": f})
            break
    result["font_set"] = font_set

    def font_name(idx):
        if isinstance(idx, int) and 0 <= idx < len(font_set):
            return font_set[idx].get("Name")
        return None

    # StyleRun
    style = ed.get("StyleRun", {}) if isinstance(ed, dict) else {}
    run_array = style.get("RunArray", []) if isinstance(style, dict) else []
    run_lengths = style.get("RunLengthArray", []) if isinstance(style, dict) else []
    pos = 0
    for k, run in enumerate(run_array):
        length = run_lengths[k] if k < len(run_lengths) else 0
        if not isinstance(length, int):
            length = 0
        start, end = pos, pos + length
        pos = end
        ss = {}
        if isinstance(run, dict):
            sheet = run.get("StyleSheet", {})
            if isinstance(sheet, dict):
                ss = sheet.get("StyleSheetData", {}) or {}
        font_idx = ss.get("Font")
        info = {
            "index": k,
            "start": start,
            "end": end,
            "substring": text[start:end],
            "font_index": font_idx,
            "font_name": font_name(font_idx),
            "font_size": ss.get("FontSize"),
            "fill_color": _color_info(ss.get("FillColor", {})),
            "stroke_color": _color_info(ss.get("StrokeColor", {})),
            "tracking": ss.get("Tracking"),
            "leading": ss.get("Leading"),
            "auto_leading": ss.get("AutoLeading"),
            "faux_bold": ss.get("FauxBold"),
            "faux_italic": ss.get("FauxItalic"),
            "horizontal_scale": ss.get("HorizontalScale"),
            "vertical_scale": ss.get("VerticalScale"),
            "baseline_shift": ss.get("BaselineShift"),
            "underline": ss.get("Underline"),
            "strikethrough": ss.get("Strikethrough"),
            "font_caps": ss.get("FontCaps"),
        }
        result["style_runs"].append(info)

    # ParagraphRun
    para = ed.get("ParagraphRun", {}) if isinstance(ed, dict) else {}
    p_array = para.get("RunArray", []) if isinstance(para, dict) else []
    p_lengths = para.get("RunLengthArray", []) if isinstance(para, dict) else []
    pos = 0
    for k, run in enumerate(p_array):
        length = p_lengths[k] if k < len(p_lengths) else 0
        if not isinstance(length, int):
            length = 0
        start, end = pos, pos + length
        pos = end
        just = None
        space_before = None
        space_after = None
        if isinstance(run, dict):
            sheet = run.get("ParagraphSheet", {})
            if isinstance(sheet, dict):
                props = sheet.get("Properties", {})
                if isinstance(props, dict):
                    just = props.get("Justification")
                    space_before = props.get("SpaceBefore")
                    space_after = props.get("SpaceAfter")
        pr_entry = {
            "index": k,
            "start": start,
            "end": end,
            "justification": JUSTIFICATION.get(just, just),
            "justification_code": just,
        }
        if isinstance(space_before, (int, float)) and space_before != 0:
            pr_entry["space_before"] = float(space_before)
        if isinstance(space_after, (int, float)) and space_after != 0:
            pr_entry["space_after"] = float(space_after)
        result["paragraph_runs"].append(pr_entry)

    result["price_tokens"] = find_price_tokens(text)
    return result


# ---------------------------------------------------------------------------
# Lectura binaria de bajo nivel (streaming sobre el archivo, sin cargar pixeles)
# ---------------------------------------------------------------------------

PSD_LONG_KEYS = {b"LMsk", b"Lr16", b"Lr32", b"Layr", b"Mt16", b"Mt32", b"Mtrn",
                 b"Alph", b"FMsk", b"lnk2", b"FEid", b"FXid", b"PxSD", b"cinf"}


def _unpack(f, fmt, endian):
    size = struct.calcsize(endian + fmt)
    data = f.read(size)
    if len(data) < size:
        raise EOFError("short read (%d<%d)" % (len(data), size))
    return struct.unpack(endian + fmt, data)


def _fourcc(f, rev):
    b = f.read(4)
    if len(b) < 4:
        raise EOFError("fourcc")
    return (b[::-1] if rev else b).decode("latin1")


def _u32(f, e):
    return _unpack(f, "I", e)[0]


def _read_pascal(f, e, pad=4):
    n = _unpack(f, "B", e)[0]
    raw = f.read(n)
    if pad:
        rem = (pad - (1 + n) % pad) % pad
        f.seek(rem, 1)
    return raw.decode("latin1", "replace")


def _unicode_str(f, e):
    n = _unpack(f, "I", e)[0]
    if n == 0:
        return ""
    enc = "utf-16-be" if e == ">" else "utf-16-le"
    return f.read(n * 2).decode(enc, "replace")


def _oskey(f, e, rev):
    n = _unpack(f, "I", e)[0]
    if n == 0:
        return _fourcc(f, rev)
    return f.read(n).decode("latin1", "replace")


def _classid(f, e, rev):
    n = _unpack(f, "I", e)[0]
    if n == 0:
        return _fourcc(f, rev)
    raw = f.read(n * 2)
    enc = "utf-16-be" if e == ">" else "utf-16-le"
    # Quirk Photoshop: classIDs ASCII guardados como bytes crudos (p.ej. 'bounds')
    if all(32 <= b < 127 for b in raw):
        return raw.decode("latin1")
    return raw.decode(enc, "replace")


def read_descriptor(f, e, rev):
    """Lee un ActionDescriptor Adobe completo -> dict."""
    _unicode_str(f, e)          # nombre del descriptor (se ignora)
    _classid(f, e, rev)         # classID
    count = _unpack(f, "I", e)[0]
    out = {}
    for _ in range(count):
        key = _oskey(f, e, rev)
        typ = _fourcc(f, rev)
        out[key] = read_value(f, e, rev, typ)
    return out


def read_value(f, e, rev, typ):
    if typ == "TEXT":
        return _unicode_str(f, e)
    if typ == "long":
        return _unpack(f, "i", e)[0]
    if typ == "comp":
        return _unpack(f, "q", e)[0]
    if typ == "doub":
        return _unpack(f, "d", e)[0]
    if typ == "bool":
        return _unpack(f, "B", e)[0]
    if typ == "enum":
        return {"type": _oskey(f, e, rev), "value": _oskey(f, e, rev)}
    if typ in ("Objc", "GlbO"):
        return read_descriptor(f, e, rev)
    if typ == "VlLs":
        m = _unpack(f, "I", e)[0]
        arr = []
        for _ in range(m):
            it = _fourcc(f, rev)
            arr.append(read_value(f, e, rev, it))
        return arr
    if typ == "UntF":
        return {"unit": _fourcc(f, rev), "value": _unpack(f, "d", e)[0]}
    if typ in ("tdta", "alis"):
        n = _unpack(f, "I", e)[0]
        return f.read(n)
    if typ == "obj ":
        return _read_reference(f, e, rev)
    if typ in ("GlbC", "type"):
        return {"name": _unicode_str(f, e), "classid": _oskey(f, e, rev)}
    raise ValueError("descriptor type %r" % typ)


def _read_reference(f, e, rev):
    n = _unpack(f, "I", e)[0]
    items = []
    for _ in range(n):
        t = _fourcc(f, rev)
        if t in ("prop", "Clss"):
            items.append((_unicode_str(f, e), _oskey(f, e, rev)))
        elif t == "Enmr":
            items.append((_unicode_str(f, e), _oskey(f, e, rev), _oskey(f, e, rev)))
        elif t == "rele":
            items.append((_unicode_str(f, e), _oskey(f, e, rev), _unpack(f, "i", e)[0]))
        elif t in ("Idnt", "indx"):
            items.append(_unpack(f, "i", e)[0])
        elif t == "name":
            items.append((_unicode_str(f, e), _unicode_str(f, e)))
        else:
            raise ValueError("reference type %r" % t)
    return {"_reference": items}


def _desc_endianness(block: bytes, anchor: int):
    """Detecta endian de un descriptor buscando version==16 en el anchor."""
    if len(block) >= anchor + 4:
        seg = block[anchor:anchor + 4]
        if struct.unpack(">I", seg)[0] == 16:
            return ">"
        if struct.unpack("<I", seg)[0] == 16:
            return "<"
    return None


def _desc_from_block(block: bytes, anchor: int):
    """Parsea un descriptor dentro de un bloque; devuelve (dict, endian) o None."""
    import io
    e = _desc_endianness(block, anchor)
    if e is None:
        # buscar el anchor de version 16 en cualquier posicion razonable
        for cand in (b"\x00\x00\x00\x10", b"\x10\x00\x00\x00"):
            idx = block.find(cand)
            if 0 <= idx <= 64:
                e = ">" if cand == b"\x00\x00\x00\x10" else "<"
                anchor = idx
                break
    if e is None:
        return None
    rev = e == "<"
    f = io.BytesIO(block)
    f.seek(anchor + 4)
    try:
        return read_descriptor(f, e, rev), e
    except Exception:
        return None


# ---------------------------------------------------------------------------
# TIFF / BigTIFF: tags del IFD0
# ---------------------------------------------------------------------------

_TIFF_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4,
                   10: 8, 11: 4, 12: 8, 13: 4, 16: 8, 17: 8, 18: 8}


def read_tiff_ifd0(f):
    """Devuelve (tags, endian, bigtiff). tags: tag -> (type, count, value/offset)."""
    f.seek(0)
    header = f.read(8)
    if len(header) < 8:
        raise ValueError("TIFF header corto")
    byte_order = header[:2]
    if byte_order == b"II":
        e = "<"
    elif byte_order == b"MM":
        e = ">"
    else:
        raise ValueError("no es TIFF (magic de byte order invalido)")
    magic = struct.unpack(e + "H", header[2:4])[0]
    if magic == 42:
        bigtiff = False
        ifd_off = struct.unpack(e + "I", header[4:8])[0]
    elif magic == 43:
        bigtiff = True
        ext = f.read(8)
        offsize = struct.unpack(e + "H", ext[0:2])[0]
        if offsize != 8:
            raise ValueError("BigTIFF offset size != 8")
        ifd_off = struct.unpack(e + "Q", ext[4:8])[0]
    else:
        raise ValueError("magic TIFF desconocido: %d" % magic)

    f.seek(ifd_off)
    if bigtiff:
        n = struct.unpack(e + "Q", f.read(8))[0]
    else:
        n = struct.unpack(e + "H", f.read(2))[0]
    tags = {}
    entry_size = 20 if bigtiff else 12
    inline_max = 8 if bigtiff else 4
    for _ in range(n):
        entry = f.read(entry_size)
        if len(entry) < entry_size:
            break
        tag, typ = struct.unpack(e + "HH", entry[0:4])
        if bigtiff:
            count = struct.unpack(e + "Q", entry[4:12])[0]
            valbytes = entry[12:20]
        else:
            count = struct.unpack(e + "I", entry[4:8])[0]
            valbytes = entry[8:12]
        tsize = _TIFF_TYPE_SIZE.get(typ, 1)
        total = tsize * count
        if total <= inline_max:
            value = _decode_tag_value(valbytes[:total], typ, count, e)
        else:
            offset = struct.unpack(e + ("Q" if bigtiff else "I"), valbytes)[0]
            value = offset  # offset a los datos (se leen bajo demanda)
        tags[tag] = (typ, count, value)
    return tags, e, bigtiff


def _decode_tag_value(raw, typ, count, e):
    if typ == 2:
        return raw.rstrip(b"\x00").decode("latin1", "replace")
    if typ in (1, 6, 7):
        return list(raw) if count > 1 else raw[0]
    fmt = {3: "H", 4: "I", 8: "h", 9: "i", 11: "f", 12: "d",
           16: "Q", 17: "q"}.get(typ)
    if fmt:
        vals = struct.unpack(e + fmt * count, raw[:struct.calcsize(e + fmt * count)])
        return list(vals) if count > 1 else vals[0]
    if typ in (5, 10):
        out = []
        for i in range(count):
            num, den = struct.unpack(e + ("II" if typ == 5 else "ii"), raw[i * 8:i * 8 + 8])
            out.append((num, den))
        return out if count > 1 else out[0]
    return raw


def _read_tag_data(f, tags, tag, e, bigtiff, max_bytes=8 * 1024 * 1024):
    """Lee los datos de un tag (inline u offset). Limita tamano por seguridad."""
    if tag not in tags:
        return None
    typ, count, value = tags[tag]
    tsize = _TIFF_TYPE_SIZE.get(typ, 1)
    total = tsize * count
    inline_max = 8 if bigtiff else 4
    if total <= inline_max:
        # reconstruir bytes inline
        if isinstance(value, (list, tuple)):
            return None
        return None
    if not isinstance(value, int):
        return None
    if total > max_bytes:
        return None
    pos = f.tell()
    f.seek(value)
    data = f.read(total)
    f.seek(pos)
    return data


def _resolution(tags, tag, e):
    if tag not in tags:
        return None
    typ, count, value = tags[tag]
    if isinstance(value, tuple) and len(value) == 2:
        num, den = value
        return num / den if den else None
    return None


def _read_rational_tag(f, tags, tag, e, bigtiff):
    if tag not in tags:
        return None
    typ, count, value = tags[tag]
    if isinstance(value, tuple) and len(value) == 2:
        num, den = value
        return num / den if den else None
    data = _read_tag_data(f, tags, tag, e, bigtiff)
    if data and len(data) >= 8:
        num, den = struct.unpack(e + "II", data[:8])
        return num / den if den else None
    return None


def read_psd_icc_resource(f, start: int, end: int) -> bytes:
    """Lee el recurso 1039 (perfil ICC) de la seccion de recursos de un PSD."""
    pos = start
    while pos + 12 <= end:
        f.seek(pos)
        if f.read(4) != b"8BIM":
            break
        rid = struct.unpack(">H", f.read(2))[0]
        nlen = f.read(1)[0]
        name_size = nlen + 1
        if name_size % 2:
            name_size += 1
        f.seek(name_size, 1)
        sz = struct.unpack(">I", f.read(4))[0]
        data_off = f.tell()
        if rid == 1039 and 0 < sz < 16 * 1024 * 1024:
            return f.read(sz)
        pos = data_off + sz + (sz % 2)
    return b""


def icc_profile_name(data: bytes):
    """Extrae el nombre legible del perfil ICC (tag 'desc' o 'mluc')."""
    if not data or len(data) < 132:
        return None
    try:
        count = struct.unpack(">I", data[128:132])[0]
        for i in range(count):
            base = 132 + i * 12
            sig = data[base:base + 4]
            off = struct.unpack(">I", data[base + 4:base + 8])[0]
            size = struct.unpack(">I", data[base + 8:base + 12])[0]
            if sig == b"desc":
                # 'desc' + reserved + ASCII count + string
                if data[off:off + 4] == b"desc":
                    n = struct.unpack(">I", data[off + 8:off + 12])[0]
                    return data[off + 12:off + 12 + n].rstrip(b"\x00").decode("latin1", "replace")
            elif sig == b"mluc":
                if data[off:off + 4] == b"mluc":
                    nrec = struct.unpack(">I", data[off + 8:off + 12])[0]
                    recsize = struct.unpack(">I", data[off + 12:off + 16])[0]
                    for r in range(nrec):
                        rb = off + 16 + r * recsize
                        strlen = struct.unpack(">I", data[rb + 4:rb + 8])[0]
                        stroff = struct.unpack(">I", data[rb + 8:rb + 12])[0]
                        s = data[off + stroff:off + stroff + strlen]
                        txt = s.decode("utf-16-be", "replace").rstrip("\x00")
                        if txt:
                            return txt
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------------
# ImageSourceData (tag 37724): walker de bloques 8BIM / 8B64
# ---------------------------------------------------------------------------

def walk_8bim_blocks(f, start, end, rev, e):
    """Recorre bloques 8BIM/8B64 en [start, end). Devuelve {key: (off, len)}."""
    blocks = {}
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        sig_raw = f.read(4)
        if sig_raw in (b"MIB8",):
            r, lenbytes = True, 4
        elif sig_raw == b"46B8":
            r, lenbytes = True, 8
        elif sig_raw == b"8BIM":
            r, lenbytes = False, 4
        elif sig_raw == b"8B64":
            r, lenbytes = False, 8
        else:
            break
        key_raw = f.read(4)
        key = (key_raw[::-1] if r else key_raw).decode("latin1")
        le = "<" if r else ">"
        ln = struct.unpack(le + ("Q" if lenbytes == 8 else "I"), f.read(lenbytes))[0]
        content_off = f.tell()
        blocks[key] = (content_off, ln)
        nxt = content_off + ln
        if nxt >= end:
            break
        # padding: algunos writers TIFF alinean bloques ISD a 8 bytes y dejan
        # mas de 4 bytes de relleno. Buscar la siguiente firma en una ventana.
        pos = None
        for pp in range(0, 16):
            if nxt + pp + 4 > end:
                break
            f.seek(nxt + pp)
            if f.read(4) in (b"MIB8", b"46B8", b"8BIM", b"8B64"):
                pos = nxt + pp
                break
        if pos is None:
            pos = nxt + (4 - ln % 4) % 4
    return blocks


def detect_isd_reversal(f, offset, length):
    """Devuelve (reversed, start, wide_channels).

    El head puede ser '...Data Block\x00' o variantes como
    '...Data V0002\x00'; en ambos la firma 8BIM/MIB8 empieza tras el NUL.
    Las variantes sin 'Block' usan longitudes de canal de 8 bytes (PSB).
    """
    f.seek(offset)
    head = f.read(64)
    prefix = b"Adobe Photoshop Document Data "
    wide = head.startswith(prefix) and not head.startswith(prefix + b"Block\x00")
    if head.startswith(prefix):
        nul = head.find(b"\x00", len(prefix))
        if nul < 0:
            nul = len(prefix) + 5
        sig = head[nul + 1:nul + 5]
        start = offset + nul + 1
    else:
        sig = head[0:4]
        start = offset
    if sig in (b"MIB8", b"46B8"):
        return True, start, wide
    if sig in (b"8BIM", b"8B64"):
        return False, start, wide
    return None, start, wide


# ---------------------------------------------------------------------------
# TySh: capa de texto (extraccion robusta por marcadores + EngineData)
# ---------------------------------------------------------------------------

def extract_tysh(block: bytes) -> dict:
    res = {"version": None, "transform": None, "text": "", "engine_raw": None}
    if len(block) < 56:
        return res
    ver_le = struct.unpack_from("<H", block, 0)[0]
    ver_be = struct.unpack_from(">H", block, 0)[0]
    res["version"] = ver_le if ver_le in (1, 2) else ver_be
    tf_le = struct.unpack_from("<6d", block, 2)
    tf_be = struct.unpack_from(">6d", block, 2)

    def sane(tf):
        return all(abs(x) < 1e7 for x in tf) and abs(tf[0]) > 1e-6

    res["transform"] = list(tf_le if sane(tf_le) else tf_be)
    if struct.unpack_from(">I", block, 52)[0] == 16:
        e = ">"
    elif struct.unpack_from("<I", block, 52)[0] == 16:
        e = "<"
    else:
        e = ">"
    rev = e == "<"
    enc = "utf-16-be" if e == ">" else "utf-16-le"
    ed_key = b"EngineData"[::-1] if rev else b"EngineData"
    tdta = b"tdta"[::-1] if rev else b"tdta"
    txt_key = b"Txt "[::-1] if rev else b"Txt "
    text_t = b"TEXT"[::-1] if rev else b"TEXT"
    idx = block.find(ed_key + tdta)
    if idx >= 0:
        lo = idx + len(ed_key) + 4
        if lo + 4 <= len(block):
            ln = struct.unpack_from(e + "I", block, lo)[0]
            if lo + 4 + ln <= len(block):
                res["engine_raw"] = block[lo + 4:lo + 4 + ln]
    j = block.find(txt_key + text_t)
    if j >= 0:
        lo = j + 8
        if lo + 4 <= len(block):
            cnt = struct.unpack_from(e + "I", block, lo)[0]
            if cnt < 1_000_000 and lo + 4 + cnt * 2 <= len(block):
                res["text"] = block[lo + 4:lo + 4 + cnt * 2].decode(enc, "replace")
    return res


# ---------------------------------------------------------------------------
# Efectos de capa (lfx2 / lmfx / lrFX)
# ---------------------------------------------------------------------------

EFFECT_NAMES = {
    "FrFX": "Stroke", "frameFX": "Stroke", "frameFXMulti": "Stroke",
    "DrSh": "DropShadow", "dropShadow": "DropShadow", "dropShadowMulti": "DropShadow",
    "IrSh": "InnerShadow", "innerShadow": "InnerShadow", "innerShadowMulti": "InnerShadow",
    "OrGl": "OuterGlow", "outerGlow": "OuterGlow",
    "IrGl": "InnerGlow", "innerGlow": "InnerGlow",
    "SoFi": "ColorOverlay", "solidFill": "ColorOverlay", "solidFillMulti": "ColorOverlay",
    "GrFl": "GradientOverlay", "gradientFill": "GradientOverlay", "gradientFillMulti": "GradientOverlay",
    "Ptrn": "PatternOverlay", "patternFill": "PatternOverlay",
    "ebbl": "BevelEmboss", "bevelEmboss": "BevelEmboss",
    "ChFX": "ChromeFX", "chromeFX": "ChromeFX",
}


def _unit_value(v):
    if isinstance(v, dict) and "value" in v:
        return {"value": v["value"], "unit": v.get("unit")}
    return v


def _color_from_desc(d):
    if not isinstance(d, dict):
        return None
    if "Cyn " in d or "Cyn" in d:
        g = lambda k: d.get(k + " ", d.get(k))
        return {"space": "CMYK", "C": g("Cyn"), "M": g("Mgnt"),
                "Y": g("Ylw"), "K": g("Blck")}
    if "Rd  " in d:
        return {"space": "RGB", "R": d.get("Rd  "), "G": d.get("Grn "), "B": d.get("Bl  ")}
    if "Lmnc" in d:
        return {"space": "Lab", "L": d.get("Lmnc"), "a": d.get("A   "), "b": d.get("B   ")}
    if "Gry " in d:
        return {"space": "Gray", "K": d.get("Gry ")}
    if "Clr " in d and isinstance(d["Clr "], dict):
        return _color_from_desc(d["Clr "])
    return None


def _effect_params(val):
    params = {}
    for k in ("Sz  ", "Opct", "Dstn", "blur", "Ckmt", "Angl", "Sftn", "Nose", "AntA",
              "Inpr", "Lghn", "useShape", "useTexture", "lagl", "uglg"):
        if k in val:
            params[k.strip()] = _unit_value(val[k])
    clr = _color_from_desc(val.get("Clr ", {}))
    if clr:
        params["color"] = clr
    md = val.get("Md  ")
    if isinstance(md, dict) and md.get("value"):
        params["blend_mode"] = md["value"]
    if "Grad" in val:
        params["gradient"] = True
    return params


def extract_lfx2(block: bytes):
    parsed = _desc_from_block(block, 4)
    if not parsed:
        parsed = _desc_from_block(block, 0)
    if not parsed:
        return None
    desc, e = parsed
    master = desc.get("masterFXSwitch")
    effects = []
    for key, val in desc.items():
        if key in EFFECT_NAMES and isinstance(val, dict):
            en = val.get("enab", val.get("enabled"))
            effects.append({
                "key": key,
                "name": EFFECT_NAMES[key],
                "enabled": bool(en) if en is not None else None,
                "params": _effect_params(val),
            })
    return {
        "masterFXSwitch": bool(master) if master is not None else None,
        "effects": effects,
        "scale": _unit_value(desc.get("Scl ")),
    }


def extract_lrFX(block: bytes, e, rev):
    import io
    f = io.BytesIO(block)
    try:
        ver = _unpack(f, "H", e)[0]
        count = _unpack(f, "H", e)[0]
    except Exception:
        return None
    effects = []
    for _ in range(count):
        try:
            sig = _fourcc(f, rev)
            key = _fourcc(f, rev)
            size = _unpack(f, "I", e)[0]
            ever = _unpack(f, "I", e)[0]
            data = f.read(size)
        except Exception:
            break
        eff = {"key": key, "version": ever, "enabled": None}
        try:
            if key in ("dsdw", "isdw") and len(data) > 30:
                eff["enabled"] = bool(data[30])
                eff["blur"] = struct.unpack(e + "H", data[0:2])[0]
                eff["distance"] = struct.unpack(e + "I", data[8:12])[0]
                eff["opacity"] = data[32] if len(data) > 32 else None
            elif key in ("oglw", "iglw") and len(data) > 22:
                eff["enabled"] = bool(data[22])
                eff["blur"] = struct.unpack(e + "H", data[0:2])[0]
            elif key == "sofi" and len(data) > 18:
                eff["enabled"] = bool(data[18])
        except Exception:
            pass
        effects.append(eff)
    return {"version": ver, "effects": effects}


# ---------------------------------------------------------------------------
# Smart Objects (SoLd / SoLE / PlLd)
# ---------------------------------------------------------------------------

_GUID_RE = re.compile(rb"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                      rb"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _find_guid(block: bytes):
    m = _GUID_RE.search(block)
    if m:
        return m.group(0).decode("latin1")
    for enc in ("utf-16-le", "utf-16-be"):
        txt = block.decode(enc, "ignore")
        mm = re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                       r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", txt)
        if mm:
            return mm.group(0)
    return None


def extract_smart_object(block: bytes, kind: str):
    info = {"block": kind, "id": None, "type": None, "linked_hint": None,
            "descriptor_keys": []}
    parsed = None
    for anchor in (8, 0, 4, 12, 16):
        parsed = _desc_from_block(block, anchor)
        if parsed:
            break
    if parsed:
        desc, e = parsed
        info["descriptor_keys"] = list(desc.keys())
        idnt = desc.get("Idnt")
        if isinstance(idnt, str):
            info["id"] = idnt.strip("\x00")
        typ = desc.get("Type")
        if isinstance(typ, dict):
            info["type"] = typ.get("value")
        for k in desc:
            if k.lower().startswith("lnk"):
                info["linked_hint"] = k
    if not info["id"]:
        info["id"] = _find_guid(block)
    return info


# ---------------------------------------------------------------------------
# Enlaces lnk2 / lnkE (streaming por chunks, sin cargar datos embebidos)
# ---------------------------------------------------------------------------

def _parse_link_header(f, e, rev, enc):
    ver = _unpack(f, "I", e)[0]
    idlen = _unpack(f, "B", e)[0]
    idb = f.read(idlen).decode("latin1")
    fnc = _unpack(f, "I", e)[0]
    fn = f.read(fnc * 2).decode(enc, "replace").rstrip("\x00")
    ft = _fourcc(f, rev)
    cr = _fourcc(f, rev)
    fsz = _unpack(f, "Q", e)[0]
    hof = _unpack(f, "B", e)[0]
    return ver, idb, fn, ft, cr, fsz, hof


def _link_paths(f, e, rev, enc, end):
    hdr_end = f.tell()
    reg = f.read(min(16384, max(0, end - hdr_end)))
    out = {"full_path": None, "rel_path": None}
    for keyname, field in (("fullPath", "full_path"), ("relPath", "rel_path")):
        kk = keyname.encode("latin1")
        idx = reg.find(kk)
        if idx >= 0:
            to = idx + len(kk)
            tt = reg[to:to + 4]
            if tt in (b"TEXT", b"TXET") and to + 8 <= len(reg):
                cc = struct.unpack_from(e + "I", reg, to + 4)[0]
                if cc < 4096 and to + 8 + cc * 2 <= len(reg):
                    out[field] = reg[to + 8:to + 8 + cc * 2].decode(enc, "replace").rstrip("\x00")
    return out


def parse_linked_layers(f, offset, length, rev):
    """Parsea lnk2/lnkE saltando los datos embebidos por seek (sin cargarlos).

    Cada entrada: [length u64][kind 4cc][version u32][id pascal][filename unicode]
    [filetype][creator][filesize u64][hasopen u8][descriptor?][filedata?].
    Las entradas se alinean a 4 bytes; se avanza con align4(o + 8 + length).
    """
    e = "<" if rev else ">"
    enc = "utf-16-le" if rev else "utf-16-be"
    end = offset + length
    kinds = ("liFD", "liFE", "liFA")
    entries = []
    o = offset
    while o + 12 <= end:
        f.seek(o)
        raw_len = f.read(8)
        if len(raw_len) < 8:
            break
        ln = struct.unpack(e + "Q", raw_len)[0]
        kind_raw = f.read(4)
        kind = (kind_raw[::-1] if rev else kind_raw).decode("latin1")
        if kind not in kinds or ln > length:
            break
        try:
            ver, idb, fn, ft, cr, fsz, hof = _parse_link_header(f, e, rev, enc)
        except Exception:
            break
        if ver > 100 or len(idb) > 200 or fsz > length:
            break
        entry = {"kind": kind, "version": ver, "id": idb, "filename": fn,
                 "filetype": ft, "creator": cr, "filesize": fsz,
                 "embedded": kind == "liFD", "full_path": None, "rel_path": None}
        if kind in ("liFE", "liFA") and hof:
            try:
                entry.update(_link_paths(f, e, rev, enc, end))
            except Exception:
                pass
        entries.append(entry)
        o = (o + 8 + ln + 3) & ~3
    if not entries:
        entries = _scan_linked_layers(f, offset, length, rev)
    return entries


def _scan_linked_layers(f, offset, length, rev):
    """Fallback: escaneo por chunks con validacion (solo si el secuencial falla)."""
    e = "<" if rev else ">"
    enc = "utf-16-le" if rev else "utf-16-be"
    markers = [(k[::-1] if rev else k) for k in (b"liFD", b"liFE", b"liFA")]
    end = offset + length
    found = []
    chunk = 4 * 1024 * 1024
    overlap = 64
    pos = offset
    while pos < end:
        f.seek(pos)
        readlen = min(chunk, end - pos)
        data = f.read(readlen)
        if not data:
            break
        for mk in markers:
            s = 0
            while True:
                idx = data.find(mk, s)
                if idx < 0:
                    break
                found.append(pos + idx)
                s = idx + 1
        if readlen < chunk:
            break
        pos += readlen - overlap
    found.sort()
    entries = []
    seen = set()
    for ko in found:
        if ko in seen or ko + 16 > end:
            continue
        f.seek(ko)
        kind_raw = f.read(4)
        kind = (kind_raw[::-1] if rev else kind_raw).decode("latin1")
        try:
            ver, idb, fn, ft, cr, fsz, hof = _parse_link_header(f, e, rev, enc)
        except Exception:
            continue
        if ver > 100 or len(idb) > 200 or fsz > length:
            continue
        if not re.fullmatch(r"[0-9a-fA-F-]{8,}", idb):
            continue
        entry = {"kind": kind, "version": ver, "id": idb, "filename": fn,
                 "filetype": ft, "creator": cr, "filesize": fsz,
                 "embedded": kind == "liFD", "full_path": None, "rel_path": None}
        if kind in ("liFE", "liFA") and hof:
            try:
                entry.update(_link_paths(f, e, rev, enc, end))
            except Exception:
                pass
        entries.append(entry)
        seen.add(ko)
    return entries


# ---------------------------------------------------------------------------
# Registros de capa + metadatos (sin leer datos de canal)
# ---------------------------------------------------------------------------

_MAX_BLOCK = 8 * 1024 * 1024
_INTERESTING = {"luni", "lsct", "lsdk", "TySh", "lfx2", "lmfx", "lrFX",
                "SoLd", "SoLE", "PlLd", "artb", "artd"}


def _normalize_artboard_rect(rect: dict | None) -> dict | None:
    """Normaliza coordenadas de un artboard asegurando ints y width/height positivos."""
    if not isinstance(rect, dict):
        return None

    def _val(d, keys):
        for k in keys:
            if k in d:
                v = d[k]
                if isinstance(v, dict) and "value" in v:
                    v = v["value"]
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return float(v)
        return None

    top = _val(rect, ("Top ", "Top", "top"))
    left = _val(rect, ("Left", "left"))
    bottom = _val(rect, ("Btom", "Btm ", "Bottom", "bottom"))
    right = _val(rect, ("Rght", "Right", "right"))
    if top is None or left is None or bottom is None or right is None:
        return None
    t_i = int(round(top))
    l_i = int(round(left))
    b_i = int(round(bottom))
    r_i = int(round(right))
    if b_i < t_i:
        t_i, b_i = b_i, t_i
    if r_i < l_i:
        l_i, r_i = r_i, l_i
    w_i = max(1, r_i - l_i)
    h_i = max(1, b_i - t_i)
    return {
        "top": t_i,
        "left": l_i,
        "bottom": b_i,
        "right": r_i,
        "width": w_i,
        "height": h_i,
    }


def _rect_from_artboard_desc(desc: dict | None) -> dict | None:
    if not isinstance(desc, dict):
        return None
    cand = desc.get("artboardRect")
    if isinstance(cand, dict):
        norm = _normalize_artboard_rect(cand)
        if norm is not None:
            return norm
    norm = _normalize_artboard_rect(desc)
    if norm is not None:
        return norm
    ab_list = desc.get("artboardList")
    if isinstance(ab_list, list):
        for item in ab_list:
            if isinstance(item, dict):
                norm = _rect_from_artboard_desc(item)
                if norm is not None:
                    return norm
    return None


def extract_artboard_rect(block: bytes, e: str = ">", rev: bool = False) -> dict | None:
    """Decodifica un bloque artb/artd (4 bytes version int32 + descriptor Action Manager)."""
    import io
    if not block or len(block) < 16:
        return None
    alt_e = "<" if e == ">" else ">"
    for off, endian, is_rev in (
        (4, e, rev),
        (8, e, rev),
        (0, e, rev),
        (4, alt_e, not rev),
        (8, alt_e, not rev),
    ):
        if len(block) <= off:
            continue
        try:
            f = io.BytesIO(block)
            f.seek(off)
            desc = read_descriptor(f, endian, is_rev)
            rect = _rect_from_artboard_desc(desc)
            if rect is not None:
                return rect
        except Exception:
            pass
    for anchor in (0, 4, 8):
        try:
            parsed = _desc_from_block(block, anchor)
            if parsed:
                rect = _rect_from_artboard_desc(parsed[0])
                if rect is not None:
                    return rect
        except Exception:
            pass
    return None


def parse_layer_records(f, offset, psb, e, rev):
    """Parsea los registros de capa. NO lee los datos de imagen de los canales."""
    f.seek(offset)
    layer_count = _unpack(f, "h", e)[0]
    n = abs(layer_count)
    rec_start = offset + 2
    if n == 0:
        # Variante 'V0002': el bloque Layr anteponde 4 bytes al numero de capas.
        try:
            f.seek(offset + 4)
            cand = _unpack(f, "h", e)[0]
            if cand:
                box = _unpack(f, "iiii", e)
                if (box[2] >= box[0] and box[3] >= box[1]
                        and all(abs(v) < 10_000_000 for v in box)):
                    n = abs(cand)
                    rec_start = offset + 6
        except Exception:
            pass
    f.seek(rec_start)
    records = []
    channel_bytes_skipped = 0
    for i in range(n):
        top, left, bottom, right = _unpack(f, "iiii", e)
        nch = _unpack(f, "H", e)[0]
        channels = []
        for _ in range(nch):
            cid = _unpack(f, "h", e)[0]
            clen = _unpack(f, "Q" if psb else "I", e)[0]
            channels.append({"id": cid, "length": clen})
            channel_bytes_skipped += clen
        blend_sig = _fourcc(f, rev)
        blend_key = _fourcc(f, rev)
        opacity, clipping, flags, filler = _unpack(f, "BBBB", e)
        extra_len = _unpack(f, "I", e)[0]
        extra_end = f.tell() + extra_len
        mask_len = _unpack(f, "I", e)[0]
        f.seek(mask_len, 1)
        blend_len = _unpack(f, "I", e)[0]
        f.seek(blend_len, 1)
        pascal_name = _read_pascal(f, e, pad=4)

        rec = {
            "index": i,
            "pascal_name": pascal_name,
            "name": pascal_name,
            "bbox": {"top": top, "left": left, "bottom": bottom, "right": right},
            "channel_count": nch,
            "channels": channels,
            "blend_mode": blend_key.strip(),
            "opacity": opacity,
            "clipping": clipping,
            "flags": flags,
            "visible": not bool(flags & 2),
            "lsct_type": None,
            "lsct_subtype": None,
            "name_unicode": None,
            "text": None,
            "effects": None,
            "effects_legacy": None,
            "smart_object": None,
            "artboard_rect": None,
            "addinfo_keys": [],
        }
        while f.tell() < extra_end:
            sig = _fourcc(f, rev)
            if sig not in ("8BIM", "8B64"):
                break
            key = _fourcc(f, rev)
            if psb and key.encode("latin1") in PSD_LONG_KEYS:
                ln = _unpack(f, "Q", e)[0]
            else:
                ln = _unpack(f, "I", e)[0]
            co = f.tell()
            rec["addinfo_keys"].append(key)
            if key in _INTERESTING and ln <= _MAX_BLOCK:
                content = f.read(ln)
                _apply_addinfo(rec, key, content, e, rev)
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
        if rec["name_unicode"]:
            rec["name"] = rec["name_unicode"]
        records.append(rec)
    return records, channel_bytes_skipped


def _apply_addinfo(rec, key, content, e, rev):
    enc = "utf-16-le" if e == "<" else "utf-16-be"
    if key == "luni":
        if len(content) >= 4:
            cnt = struct.unpack(e + "I", content[:4])[0]
            if cnt * 2 + 4 <= len(content):
                rec["name_unicode"] = content[4:4 + cnt * 2].decode(enc, "replace").rstrip("\x00")
    elif key in ("lsct", "lsdk"):
        if len(content) >= 4:
            rec["lsct_type"] = struct.unpack(e + "I", content[:4])[0]
            if len(content) >= 16:
                rec["lsct_subtype"] = struct.unpack(e + "I", content[12:16])[0]
    elif key == "TySh":
        ty = extract_tysh(content)
        text = ty["text"]
        engine = parse_engine_data(ty["engine_raw"]) if ty["engine_raw"] else None
        if engine and engine.get("text"):
            text = engine["text"]
        rec["text"] = {
            "version": ty["version"],
            "transform": ty["transform"],
            "text": text,
            "engine": engine,
        }
    elif key in ("lfx2", "lmfx"):
        rec["effects"] = extract_lfx2(content)
    elif key == "lrFX":
        rec["effects_legacy"] = extract_lrFX(content, e, rev)
    elif key in ("SoLd", "SoLE", "PlLd"):
        rec["smart_object"] = extract_smart_object(content, key)
    elif key in ("artb", "artd"):
        rect = extract_artboard_rect(content, e, rev)
        if rect is not None:
            rec["artboard_rect"] = rect


# ---------------------------------------------------------------------------
# Reconstruccion de grupos (lsct/lsdk, orden bottom-to-top de Photoshop)
# ---------------------------------------------------------------------------

def build_group_tree(records):
    root = {"name": None, "kind": "root", "visible": True, "children": []}
    stack = [root]
    groups = []
    for rec in records:
        t = rec.get("lsct_type")
        if t == 3:  # bounding divider "</Layer group>": abre grupo
            frame = {"name": None, "kind": "group", "visible": True,
                     "children": [], "open": None, "folder_index": None,
                     "divider_index": rec["index"]}
            ab_rect = _normalize_artboard_rect(rec.get("artboard_rect"))
            if ab_rect is not None:
                frame["is_artboard"] = True
                frame["artboard_rect"] = ab_rect
            stack[-1]["children"].append(frame)
            stack.append(frame)
        elif t in (1, 2):  # folder: cierra grupo y le pone nombre/visibilidad
            if len(stack) > 1:
                frame = stack.pop()
                frame["name"] = rec["name"]
                frame["visible"] = rec["visible"]
                frame["open"] = (t == 1)
                frame["folder_index"] = rec["index"]
                ab_rect = _normalize_artboard_rect(rec.get("artboard_rect"))
                if ab_rect is not None:
                    frame["is_artboard"] = True
                    frame["artboard_rect"] = ab_rect
                groups.append(frame)
            else:
                rec["is_group_folder"] = True
                stack[-1]["children"].append(rec)
        else:
            stack[-1]["children"].append(rec)
    return root, groups


def _walk_tree(node, path, out_groups, out_layers, ancestor_visible):
    for child in node["children"]:
        if child.get("kind") == "group":
            name = child.get("name") or "(grupo sin nombre)"
            gpath = (path + " / " + name) if path else name
            vis = bool(child.get("visible"))
            eff = ancestor_visible and vis
            g_entry = {
                "name": name,
                "path": gpath,
                "visible": vis,
                "effective_visible": eff,
                "open": child.get("open"),
                "folder_index": child.get("folder_index"),
                "layer_count": _count_layers(child),
            }
            if child.get("is_artboard") and child.get("artboard_rect"):
                g_entry["is_artboard"] = True
                g_entry["artboard_rect"] = dict(child["artboard_rect"])
            out_groups.append(g_entry)
            _walk_tree(child, gpath, out_groups, out_layers, eff)
        else:
            rec = child
            lpath = (path + " / " + rec["name"]) if path else rec["name"]
            rec["path"] = lpath
            rec["effective_visible"] = ancestor_visible and rec["visible"]
            out_layers.append(rec)


def _collect_sorted_artboards(out_groups: list) -> list:
    """Extrae todos los grupos artboard ordenados visualmente (top-to-bottom, left-to-right)."""
    raw = []
    for g in out_groups:
        if not g.get("is_artboard") or not g.get("artboard_rect"):
            continue
        rect = _normalize_artboard_rect(g["artboard_rect"])
        if rect is None:
            continue
        raw.append({
            "name": g.get("name"),
            "path": g.get("path"),
            "index": g.get("folder_index"),
            "visible": bool(g.get("effective_visible", g.get("visible", True))),
            "rect": rect,
        })
    if len(raw) <= 1:
        return raw
    by_top = sorted(
        raw,
        key=lambda a: (
            a["rect"]["top"],
            a["rect"]["left"],
            a["index"] if a["index"] is not None else 0,
        ),
    )
    rows = []
    for ab in by_top:
        top = ab["rect"]["top"]
        h = max(1, ab["rect"]["height"])
        placed = False
        for row in rows:
            tol = max(10, int(0.5 * min(row["height"], h)))
            if abs(top - row["top"]) <= tol:
                row["items"].append(ab)
                placed = True
                break
        if not placed:
            rows.append({"top": top, "height": h, "items": [ab]})
    ordered = []
    for row in rows:
        row["items"].sort(
            key=lambda a: (
                a["rect"]["left"],
                a["rect"]["top"],
                a["index"] if a["index"] is not None else 0,
            )
        )
        ordered.extend(row["items"])
    return ordered


def _count_layers(node):
    c = 0
    for ch in node["children"]:
        if ch.get("kind") == "group":
            c += _count_layers(ch)
        else:
            c += 1
    return c


# ---------------------------------------------------------------------------
# Orquestacion: inspect_file
# ---------------------------------------------------------------------------

CACHE_SCHEMA_VERSION = 2
_INSPECT_CACHE = {}
_INSPECT_CACHE_LOCK = threading.Lock()
_INSPECT_CACHE_MAX_ENTRIES = 32


def _inspect_cache_paths(key):
    roots = []
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        roots.append(os.path.join(local_appdata, "AutoCarta", "cache", "inspect_v1"))
    temp_root = os.path.join(tempfile.gettempdir(), "AutoCarta", "cache", "inspect_v1")
    if temp_root not in roots:
        roots.append(temp_root)
    digest = hashlib.sha256(json.dumps(key, separators=(",", ":")).encode("utf-8")).hexdigest()
    return [os.path.join(root, digest + ".json") for root in roots]


def _read_inspect_cache(key):
    for cache_path in _inspect_cache_paths(key):
        try:
            with open(cache_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("key") != list(key):
            continue
        result = payload.get("result")
        if isinstance(result, dict):
            return result
    return None


def _write_inspect_cache(key, result):
    envelope = {"key": list(key), "result": result}
    try:
        payload = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return
    for cache_path in _inspect_cache_paths(key):
        temp_path = None
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=os.path.dirname(cache_path),
                    prefix=os.path.basename(cache_path) + ".", suffix=".tmp",
                    delete=False) as handle:
                temp_path = handle.name
                handle.write(payload)
            os.replace(temp_path, cache_path)
            return
        except OSError:
            pass
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass


def _load_inspect_cache(key):
    with _INSPECT_CACHE_LOCK:
        blob = _INSPECT_CACHE.get(key)
    if blob is not None:
        return pickle.loads(blob)
    cached = _read_inspect_cache(key)
    if cached is None:
        return None
    blob = pickle.dumps(cached, protocol=pickle.HIGHEST_PROTOCOL)
    with _INSPECT_CACHE_LOCK:
        _INSPECT_CACHE.setdefault(key, blob)
        while len(_INSPECT_CACHE) > _INSPECT_CACHE_MAX_ENTRIES:
            _INSPECT_CACHE.pop(next(iter(_INSPECT_CACHE)))
    return cached


def _store_inspect_cache(key, result):
    clean = {k: v for k, v in result.items() if k != "stats"}
    blob = pickle.dumps(clean, protocol=pickle.HIGHEST_PROTOCOL)
    with _INSPECT_CACHE_LOCK:
        _INSPECT_CACHE[key] = blob
        while len(_INSPECT_CACHE) > _INSPECT_CACHE_MAX_ENTRIES:
            _INSPECT_CACHE.pop(next(iter(_INSPECT_CACHE)))
    _write_inspect_cache(key, clean)


_PHOTOMETRIC = {0: "WhiteIsZero", 1: "BlackIsZero", 2: "RGB", 3: "Palette",
                4: "TransparencyMask", 5: "CMYK", 6: "YCbCr", 8: "CIELab",
                9: "ICCLab", 10: "ITULab", 32803: "CFA", 34892: "LinearRaw"}


def _tag_scalar(tags, tag):
    if tag not in tags:
        return None
    typ, count, value = tags[tag]
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _parse_photoshop_region(f, blocks, rev, e, psb_hint, result, include_linked=True):
    """Procesa bloques Layr/Lr16/Lr32/lnk2/lnkE de una region Photoshop."""
    layers = []
    channel_skipped = 0
    linked = []
    layer_block = None
    for k in ("Layr", "Lr16", "Lr32"):
        if k in blocks:
            layer_block = k
            break
    if layer_block:
        off, ln = blocks[layer_block]
        psb = layer_block in ("Lr16", "Lr32") or psb_hint
        try:
            recs, skipped = parse_layer_records(f, off, psb, e, rev)
            layers.extend(recs)
            channel_skipped += skipped
            result["layer_block"] = layer_block
        except Exception as exc:
            result["errors"].append("layer_records: %r" % exc)
    if include_linked:
        for k in ("lnk2", "lnkE"):
            if k in blocks:
                off, ln = blocks[k]
                try:
                    linked.extend(parse_linked_layers(f, off, ln, rev))
                except Exception as exc:
                    result["errors"].append("%s: %r" % (k, exc))
    return layers, channel_skipped, linked


def inspect_file(path, *, include_linked: bool = True):
    started = time.perf_counter()
    path = os.path.abspath(path)
    stat = os.stat(path)
    key = (os.path.realpath(path), stat.st_mtime_ns, stat.st_size,
           bool(include_linked), CACHE_SCHEMA_VERSION)
    result = _load_inspect_cache(key)
    if result is None:
        result = _inspect_file_uncached(path, include_linked=bool(include_linked))
        _store_inspect_cache(key, result)
    result["file"] = path
    result["filename"] = os.path.basename(path)
    result["stats"] = {
        "seconds": round(time.perf_counter() - started, 3),
        "peak_memory_mb": round(peak_memory_mb(), 2),
    }
    return result


def _inspect_file_uncached(path, include_linked=True):
    result = {
        "file": path,
        "filename": os.path.basename(path),
        "size_bytes": os.path.getsize(path),
        "errors": [],
        "warnings": [],
    }
    ext = os.path.splitext(path)[1].lower()
    layers = []
    channel_skipped = 0
    linked = []
    try:
        with open(path, "rb", buffering=1024 * 1024) as f:
            if ext in (".tif", ".tiff"):
                tags, e, bigtiff = read_tiff_ifd0(f)
                result["format"] = "BigTIFF" if bigtiff else "TIFF"
                result["tiff_endian"] = "little" if e == "<" else "big"
                result["width"] = _tag_scalar(tags, 256)
                result["height"] = _tag_scalar(tags, 257)
                bps_data = _read_tag_data(f, tags, 258, e, bigtiff)
                if bps_data:
                    cnt = tags[258][1]
                    result["bits_per_sample"] = list(struct.unpack(e + "H" * cnt, bps_data[:cnt * 2]))
                else:
                    result["bits_per_sample"] = _tag_scalar(tags, 258)
                photo = _tag_scalar(tags, 262)
                result["photometric"] = photo
                result["color_mode"] = _PHOTOMETRIC.get(photo, str(photo))
                result["samples_per_pixel"] = _tag_scalar(tags, 277)
                xres = _read_rational_tag(f, tags, 282, e, bigtiff)
                yres = _read_rational_tag(f, tags, 283, e, bigtiff)
                resunit = _tag_scalar(tags, 296)
                result["resolution_unit"] = {2: "inch", 3: "cm"}.get(resunit, resunit)
                result["x_resolution"] = xres
                result["y_resolution"] = yres
                if xres and resunit == 3:
                    result["dpi"] = round(xres * 2.54, 2)
                else:
                    result["dpi"] = round(xres, 2) if xres else None
                sw = _read_tag_data(f, tags, 305, e, bigtiff)
                result["software"] = sw.rstrip(b"\x00").decode("latin1", "replace") if sw else None
                icc = _read_tag_data(f, tags, 34675, e, bigtiff)
                result["icc_profile_bytes"] = len(icc) if icc else 0
                result["icc_profile_name"] = icc_profile_name(icc) if icc else None
                if 37724 in tags:
                    typ, cnt, isd_off = tags[37724]
                    rev, start, wide = detect_isd_reversal(f, isd_off, cnt)
                    if rev is None:
                        result["warnings"].append("ImageSourceData: firma no reconocida")
                        rev = False
                    result["isd_reversed_fourcc"] = rev
                    fe = "<" if rev else ">"
                    blocks = walk_8bim_blocks(f, start, isd_off + cnt, rev, fe)
                    result["isd_blocks"] = {k: v[1] for k, v in blocks.items()}
                    layers, channel_skipped, linked = _parse_photoshop_region(
                        f, blocks, rev, fe, wide, result, include_linked=include_linked)
                else:
                    result["warnings"].append("sin ImageSourceData (tag 37724)")
            elif ext in (".psd", ".psb"):
                psb = ext == ".psb"
                result["format"] = "PSB" if psb else "PSD"
                hdr = f.read(26)
                if hdr[:4] not in (b"8BPS", b"8BIM"):
                    raise ValueError("firma PSD invalida")
                version = struct.unpack(">H", hdr[4:6])[0]
                channels = struct.unpack(">H", hdr[12:14])[0]
                height = struct.unpack(">I", hdr[14:18])[0]
                width = struct.unpack(">I", hdr[18:22])[0]
                depth = struct.unpack(">H", hdr[22:24])[0]
                mode = struct.unpack(">H", hdr[24:26])[0]
                result.update({"width": width, "height": height,
                               "bits_per_sample": depth, "samples_per_pixel": channels,
                               "color_mode": {0: "Bitmap", 1: "Grayscale", 2: "Indexed",
                                              3: "RGB", 4: "CMYK", 7: "Multichannel",
                                              8: "Duotone", 9: "Lab"}.get(mode, str(mode)),
                               "psd_version": version})
                e, rev = ">", False
                cm_len = struct.unpack(">I", f.read(4))[0]
                f.seek(cm_len, 1)
                ir_len = struct.unpack(">I", f.read(4))[0]
                ir_start = f.tell()
                ir_blocks = walk_8bim_blocks(f, ir_start, ir_start + ir_len, rev, e)
                icc = read_psd_icc_resource(f, ir_start, ir_start + ir_len)
                result["icc_profile_bytes"] = len(icc) if icc else 0
                result["icc_profile_name"] = icc_profile_name(icc) if icc else None
                f.seek(ir_start + ir_len)
                lm_len = struct.unpack(">Q" if psb else ">I", f.read(8 if psb else 4))[0]
                lm_start = f.tell()
                lm_end = lm_start + lm_len
                li_len = struct.unpack(">Q" if psb else ">I", f.read(8 if psb else 4))[0]
                li_start = f.tell()
                if li_len > 0:
                    try:
                        recs, skipped = parse_layer_records(f, li_start, psb, e, rev)
                        layers.extend(recs)
                        channel_skipped += skipped
                        result["layer_block"] = "Lr16" if psb else "Layr"
                    except Exception as exc:
                        result["errors"].append("layer_records: %r" % exc)
                f.seek(lm_end)
                # additional info a nivel documento (lnk2/lnkE, etc.)
                tail_blocks = walk_8bim_blocks(f, f.tell(), lm_end + 1024 * 1024, rev, e)
                all_blocks = dict(ir_blocks)
                all_blocks.update(tail_blocks)
                if include_linked:
                    for k in ("lnk2", "lnkE"):
                        if k in all_blocks:
                            off, ln = all_blocks[k]
                            try:
                                linked.extend(parse_linked_layers(f, off, ln, rev))
                            except Exception as exc:
                                result["errors"].append("%s: %r" % (k, exc))
                result["isd_blocks"] = {k: v[1] for k, v in ir_blocks.items()}
            else:
                raise ValueError("extension no soportada: %s" % ext)
    except Exception as exc:
        result["errors"].append("fatal: %r" % exc)

    if result.get("color_mode") == "CMYK" and not result.get("icc_profile_bytes"):
        result["warnings"].append(
            "Maestro CMYK sin perfil ICC embebido; se asumirá Coated FOGRA39 "
            "para vista previa y exportación.")

    # Arbol de grupos + rutas
    root, group_frames = build_group_tree(layers)
    out_groups, out_layers = [], []
    _walk_tree(root, "", out_groups, out_layers, True)

    rec_by_index = {r["index"]: r for r in layers}
    for g in out_groups:
        fi = g.get("folder_index")
        fr = rec_by_index.get(fi) if fi is not None else None
        g["effects"] = fr.get("effects") if fr else None
        g["effects_legacy"] = fr.get("effects_legacy") if fr else None
    groups_by_path = {g["path"]: g for g in out_groups}
    for r in out_layers:
        if r.get("text"):
            path = r.get("path", "")
            ancestors = []
            parts = path.split(" / ")
            for k in range(1, len(parts)):
                gp = " / ".join(parts[:k])
                g = groups_by_path.get(gp)
                if g and (g.get("effects") or g.get("effects_legacy")):
                    ancestors.append({"path": gp, "effects": g.get("effects"),
                                      "effects_legacy": g.get("effects_legacy")})
            r["ancestor_group_effects"] = ancestors

    text_layers = [r for r in out_layers if r.get("text")]
    smart_objects = []
    linked_by_id = {l["id"]: l for l in linked if l.get("id")}
    for r in out_layers:
        so = r.get("smart_object")
        if so:
            lid = so.get("id")
            match = linked_by_id.get(lid)
            is_external = bool(match and match.get("kind") in ("liFE", "liFA"))
            entry = {
                "layer_name": r["name"],
                "path": r.get("path"),
                "visible": r["visible"],
                "effective_visible": r.get("effective_visible"),
                "block": so["block"],
                "id": lid,
                "type": so.get("type"),
                "linked": is_external,
                "embedded": not is_external,
                "source": "external" if is_external else ("embedded" if match else "unknown"),
                "linked_filename": match["filename"] if match else None,
                "linked_full_path": match["full_path"] if is_external else None,
                "linked_rel_path": match["rel_path"] if is_external else None,
                "linked_filetype": match["filetype"] if match else None,
                "linked_filesize": match["filesize"] if match else None,
            }
            smart_objects.append(entry)

    fonts_used = {}
    for r in text_layers:
        eng = r["text"].get("engine") or {}
        for fs in eng.get("font_set", []):
            nm = fs.get("Name")
            if nm:
                fonts_used.setdefault(nm, 0)
                fonts_used[nm] += 1

    result["groups"] = out_groups
    result["artboards"] = _collect_sorted_artboards(out_groups)
    result["layer_count"] = len(out_layers)
    result["text_layer_count"] = len(text_layers)
    result["layers"] = out_layers
    result["text_layers"] = text_layers
    result["smart_objects"] = smart_objects
    result["linked_files"] = linked
    result["fonts_used"] = fonts_used
    result["channel_bytes_skipped"] = channel_skipped
    return result


class Inspector:
    """Fachada orientada a objetos sobre inspect_file."""

    def __init__(self, path):
        self.path = path
        self._result = None

    def run(self):
        if self._result is None:
            self._result = inspect_file(self.path)
        return self._result
