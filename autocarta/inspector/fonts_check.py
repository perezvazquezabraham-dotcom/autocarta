"""Comprobacion de fuentes instaladas en Windows (solo lectura).

Escanea C:\\Windows\\Fonts y %LOCALAPPDATA%\\Microsoft\\Windows\\Fonts, mas el
registro (HKLM/HKCU ...\\CurrentVersion\\Fonts), parsea la tabla 'name' de los
archivos TTF/OTF/TTC para obtener el nombre PostScript (nameID 6) y la familia
(nameID 1/16), y cruza los nombres usados por las cartas.
"""

from __future__ import annotations

import os
import re
import struct

_FONT_EXTS = {".ttf", ".otf", ".ttc", ".otc"}


def _decode_name(raw: bytes, platform: int, encoding: int) -> str:
    if platform == 3 or (platform == 0):
        return raw.decode("utf-16-be", "replace")
    if platform == 1:
        try:
            return raw.decode("mac_roman")
        except (UnicodeDecodeError, LookupError):
            return raw.decode("latin1", "replace")
    return raw.decode("latin1", "replace")


def _parse_name_table(data: bytes, off: int) -> dict:
    out = {}
    try:
        fmt, count, stroff = struct.unpack_from(">HHH", data, off)
        base = off + stroff
        for i in range(count):
            ro = off + 6 + i * 12
            plat, enc, lang, nid, length, so = struct.unpack_from(">HHHHHH", data, ro)
            if nid not in (1, 2, 4, 6, 16, 17):
                continue
            raw = data[base + so:base + so + length]
            txt = _decode_name(raw, plat, enc).strip()
            if not txt:
                continue
            # preferir Windows (3) sobre Mac (1)
            if nid not in out or plat == 3:
                out[nid] = txt
    except Exception:
        pass
    return out


def _parse_sfnt(data: bytes, off: int) -> dict:
    info = {"postscript": None, "family": None, "typo_family": None,
            "subfamily": None, "typo_subfamily": None, "full": None}
    try:
        num = struct.unpack_from(">H", data, off + 4)[0]
        name_off = None
        for i in range(num):
            ro = off + 12 + i * 16
            tag = data[ro:ro + 4]
            if tag == b"name":
                name_off = struct.unpack_from(">I", data, ro + 8)[0]
                break
        if name_off is None:
            return info
        names = _parse_name_table(data, name_off)
        info["postscript"] = names.get(6)
        info["family"] = names.get(1)
        info["typo_family"] = names.get(16)
        info["subfamily"] = names.get(2)
        info["typo_subfamily"] = names.get(17)
        info["full"] = names.get(4)
    except Exception:
        pass
    return info


def parse_font_file(path: str) -> list:
    """Devuelve lista de infos de fuentes (una por fuente en un TTC)."""
    try:
        with open(path, "rb") as f:
            head = f.read(12)
            if len(head) < 12:
                return []
            tag = head[:4]
            if tag == b"ttcf":
                num = struct.unpack_from(">I", head, 8)[0]
                f.seek(12)
                offsets = struct.unpack(">" + "I" * num, f.read(4 * num))
                f.seek(0)
                data = f.read()
                return [_parse_sfnt(data, o) for o in offsets]
            f.seek(0)
            data = f.read()
            return [_parse_sfnt(data, 0)]
    except Exception:
        return []


def _registry_fonts() -> dict:
    out = {}
    try:
        import winreg
    except ImportError:
        return out
    roots = [(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
             (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts")]
    for root, sub in roots:
        try:
            with winreg.OpenKey(root, sub) as k:
                i = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(k, i)
                    except OSError:
                        break
                    out[name] = value
                    i += 1
        except OSError:
            continue
    return out


def scan_installed_fonts() -> dict:
    dirs = [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Fonts")]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(os.path.join(local, "Microsoft", "Windows", "Fonts"))
    fonts = []
    postscript = set()
    families = set()
    seen_files = set()
    for d in dirs:
        if not os.path.isdir(d):
            continue
        for fn in os.listdir(d):
            ext = os.path.splitext(fn)[1].lower()
            if ext not in _FONT_EXTS:
                continue
            path = os.path.join(d, fn)
            rp = os.path.normcase(os.path.abspath(path))
            if rp in seen_files:
                continue
            seen_files.add(rp)
            for info in parse_font_file(path):
                ps = info.get("postscript")
                fam = info.get("family")
                tfam = info.get("typo_family")
                if ps:
                    postscript.add(ps)
                if fam:
                    families.add(fam)
                if tfam:
                    families.add(tfam)
                fonts.append({"file": path, "postscript": ps, "family": fam,
                              "typo_family": tfam, "full": info.get("full"),
                              "subfamily": info.get("subfamily"),
                              "typo_subfamily": info.get("typo_subfamily")})
    reg = _registry_fonts()
    return {"fonts": fonts, "postscript_names": postscript, "families": families,
            "registry": reg, "directories": dirs}


def _strip_subset(name: str) -> str:
    if len(name) > 7 and name[6] == "+" and name[:6].isalpha() and name[:6].isupper():
        return name[7:]
    return name


def _norm(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


def check_fonts(used_names, installed: dict | None = None) -> dict:
    """Cruza nombres PostScript/familia usados contra las fuentes instaladas."""
    if installed is None:
        installed = scan_installed_fonts()
    ps_set = installed["postscript_names"]
    fam_set = installed["families"]
    ps_norm = {_norm(_strip_subset(p)): p for p in ps_set}
    fam_norm = {_norm(f): f for f in fam_set}
    ps_lower = {p.lower(): p for p in ps_set}
    fam_lower = {f.lower(): f for f in fam_set}

    details = {}
    installed_list = []
    missing_list = []
    for name in sorted(used_names):
        clean = _strip_subset(name)
        n = _norm(clean)
        matched = None
        by = None
        if clean.lower() in ps_lower:
            matched, by = ps_lower[clean.lower()], "postscript"
        elif n in ps_norm:
            matched, by = ps_norm[n], "postscript-normalized"
        elif clean.lower() in fam_lower:
            matched, by = fam_lower[clean.lower()], "family"
        elif n in fam_norm:
            matched, by = fam_norm[n], "family-normalized"
        else:
            # nombre de familia estilo 'Futura' -> cualquier PS que empiece por el
            cands = [p for p in ps_set if n and _norm(_strip_subset(p)).startswith(n)]
            if cands:
                matched, by = sorted(cands)[0], "family-prefix"
        if matched is None:
            # familia + peso: 'Futura-Bold' vs instalado 'Futura-75Bold' (familia Futura)
            styles = {"regular", "bold", "italic", "medium", "light", "black",
                      "heavy", "book", "roman", "semibold", "extrabold", "thin",
                      "bolditalic", "mediumitalic", "oblique", "condensed"}
            parts = clean.rsplit("-", 1)
            if len(parts) == 2 and parts[1].lower() in styles:
                base, style = parts[0], parts[1].lower()
                basen = _norm(base)
                cands = []
                for f in installed["fonts"]:
                    famn = _norm(f.get("family") or "")
                    ps = f.get("postscript") or ""
                    if famn == basen and style in ps.lower():
                        cands.append(ps)
                if cands:
                    matched, by = sorted(cands)[0], "family+weight"
        details[name] = {"installed": matched is not None, "matched_by": by,
                         "matched_name": matched}
        if matched is not None:
            installed_list.append(name)
        else:
            missing_list.append(name)
    return {"installed": installed_list, "missing": missing_list, "details": details,
            "installed_font_count": len(installed["fonts"])}


_WEIGHT_PATTERNS = [
    ("ExtraLight", ("extralight", "ultralight", "extlt", "ultlt")),
    ("ExtraBold", ("extrabold", "ultrabold", "extbd", "ultbd")),
    ("SemiBold", ("semibold", "demibold", "sembd", "demibd")),
    ("Black", ("black", "heavy", "ultra")),
    ("Thin", ("thin", "hairline")),
    ("Light", ("light",)),
    ("Medium", ("medium",)),
    ("Bold", ("bold",)),
    ("Regular", ("regular", "book", "roman", "normal")),
]
_TENS_WEIGHT = {25: "Thin", 35: "Thin", 45: "Light", 55: "Regular",
                65: "Medium", 75: "Bold", 85: "ExtraBold", 95: "Black"}


def _style_probe(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def classify_font_style(postscript, subfamily=None, full=None) -> dict:
    """Clasifica un nombre PostScript en familia/peso/cursiva (estilo Photoshop)."""
    ps = _strip_subset(str(postscript or "").strip())
    sub = str(subfamily or "").strip()
    fname = str(full or "").strip()
    if "-" in ps:
        family_base, stem = ps.split("-", 1)
        family_base, stem = family_base.strip(), stem.strip()
    else:
        family_base, stem = ps, ""
    if not family_base and fname:
        family_base = fname
        if sub and family_base.lower().endswith(sub.lower()):
            family_base = family_base[:-len(sub)].strip()
    probe = _style_probe(" ".join(x for x in (stem, sub, fname) if x))
    italic = any(tok in probe for tok in ("italic", "oblique")) or probe.endswith("it")

    weight = None
    m = re.search(r"(?:^|[^0-9])([2-9][0-9])(?:[^0-9]|$)", stem)
    if m:
        weight = _TENS_WEIGHT.get(int(m.group(1)))
    if weight is None:
        for label, needles in _WEIGHT_PATTERNS:
            if any(n in probe for n in needles):
                weight = label
                break
    weight = weight or "Regular"
    style_key = weight if not italic else (
        "Italic" if weight == "Regular" else f"{weight} Italic")
    return {"family_base": family_base, "weight": weight,
            "italic": italic, "style_key": style_key}


def list_installed_font_families(installed: dict | None = None) -> dict:
    """Agrupa las fuentes instaladas por familia -> {style_key: datos}."""
    if installed is None:
        installed = scan_installed_fonts()
    families = {}
    for font in installed.get("fonts") or []:
        ps = font.get("postscript")
        info = classify_font_style(
            ps, font.get("subfamily") or font.get("typo_subfamily"), font.get("full"))
        family = info["family_base"] or font.get("family") or font.get("typo_family")
        if not family:
            continue
        bucket = families.setdefault(family, {})
        key = info["style_key"]
        if key in bucket and bucket[key]["postscript"] != ps:
            key = f"{key} [{ps or 'sin PostScript'}]"
        bucket[key] = {
            "postscript": ps,
            "file": font.get("file"),
            "weight": info["weight"],
            "italic": info["italic"],
            "subfamily": font.get("subfamily") or font.get("typo_subfamily"),
        }
    return families
