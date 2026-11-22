"""Comprobacion de fuentes instaladas en Windows (solo lectura).

Escanea C:\\Windows\\Fonts y %LOCALAPPDATA%\\Microsoft\\Windows\\Fonts, mas el
registro (HKLM/HKCU ...\\CurrentVersion\\Fonts), parsea la tabla 'name' de los
archivos TTF/OTF/TTC para obtener el nombre PostScript (nameID 6) y la familia
(nameID 1/16), y cruza los nombres usados por las cartas.
"""

from __future__ import annotations

import os
import re
import sqlite3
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


_STYLE_FALLBACK_ORDER = (
    "Bold", "Regular", "Medium", "SemiBold", "ExtraBold", "Black",
    "Light", "Thin", "ExtraLight", "Bold Italic", "Medium Italic", "Italic",
)


def map_fonts_to_family(source_fonts: list, target_family: str,
                        installed: dict | None = None) -> dict:
    """Mapea cada fuente origen al mismo peso/cursiva dentro de una familia destino."""
    if installed is None:
        installed = scan_installed_fonts()
    families = list_installed_font_families(installed)
    family = str(target_family or "")
    target = families.get(family) or {}
    if not target:
        for cand, styles in families.items():
            if str(cand).casefold() == family.casefold():
                family, target = cand, styles
                break
    available = sorted(target)
    mappings, missing = [], []
    for source in source_fonts or []:
        source = str(source)
        info = classify_font_style(source)
        key = info["style_key"]
        hit = target.get(key)
        if hit is not None:
            mappings.append({
                "source_font": source, "style_key": key,
                "matched": True, "target_postscript": hit.get("postscript"),
                "target_style": key, "warning": None, "rule_broken": False,
                "fallback_style": None, "fallback_postscript": None,
            })
            continue
        fallback_style = next((s for s in _STYLE_FALLBACK_ORDER if s in target),
                              available[0] if available else None)
        fallback = target.get(fallback_style) if fallback_style else None
        mappings.append({
            "source_font": source, "style_key": key,
            "matched": False, "target_postscript": None,
            "target_style": None,
            "warning": "La familia %s no tiene estilo %s" % (family, key),
            "rule_broken": True,
            "fallback_style": fallback_style,
            "fallback_postscript": (fallback or {}).get("postscript"),
        })
        missing.append(key)
    return {"target_family": family, "mappings": mappings,
            "missing_styles": missing, "available_styles": available}


_FONT_OVERRIDES_TABLE = "font_overrides"


def ensure_font_overrides_table(conn) -> None:
    """Crea la tabla de overrides de fuentes de forma idempotente."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS %s ("
        "source_font TEXT PRIMARY KEY, "
        "target_postscript TEXT NOT NULL, "
        "target_family TEXT, "
        "target_style TEXT, "
        "rule_broken INTEGER NOT NULL DEFAULT 0, "
        "updated_at TEXT)" % _FONT_OVERRIDES_TABLE
    )
    conn.commit()


def _font_override_from_row(row) -> dict:
    return {
        "source_font": str(row[0]),
        "target_postscript": str(row[1]),
        "target_family": row[2],
        "target_style": row[3],
        "rule_broken": bool(row[4]),
        "updated_at": row[5],
    }


def _load_font_overrides_from_conn(conn) -> dict:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (_FONT_OVERRIDES_TABLE,),
    ).fetchone()
    if not exists:
        return {}
    rows = conn.execute(
        "SELECT source_font, target_postscript, target_family, target_style, "
        "rule_broken, updated_at FROM %s ORDER BY source_font" % _FONT_OVERRIDES_TABLE
    ).fetchall()
    return {str(row[0]): _font_override_from_row(row) for row in rows}


def load_font_overrides(db_path_or_conn) -> dict:
    """Carga los overrides desde una BD en modo solo lectura; tabla ausente -> {}."""
    if isinstance(db_path_or_conn, sqlite3.Connection):
        return _load_font_overrides_from_conn(db_path_or_conn)
    path = str(db_path_or_conn or "")
    if not path or not os.path.isfile(path):
        return {}
    from urllib.parse import quote
    uri = "file:" + quote(os.path.abspath(path).replace("\\", "/"), safe="/:") + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        return _load_font_overrides_from_conn(conn)
    except Exception:
        return {}
    finally:
        conn.close()


def save_font_overrides(conn, overrides: dict) -> dict:
    """Guarda/reemplaza overrides; valor None o sin PostScript elimina la clave."""
    from datetime import datetime
    ensure_font_overrides_table(conn)
    now = datetime.now().isoformat(timespec="seconds")
    for key, value in (overrides or {}).items():
        source = str(key)
        target = value.get("target_postscript") if isinstance(value, dict) else value
        if value is None or not str(target or "").strip():
            conn.execute(
                "DELETE FROM %s WHERE source_font=?" % _FONT_OVERRIDES_TABLE, (source,))
            continue
        conn.execute(
            "INSERT OR REPLACE INTO %s (source_font, target_postscript, target_family, "
            "target_style, rule_broken, updated_at) VALUES (?, ?, ?, ?, ?, ?)"
            % _FONT_OVERRIDES_TABLE,
            (source, str(target),
             str(value.get("target_family") or "") if isinstance(value, dict) else "",
             str(value.get("target_style") or "") if isinstance(value, dict) else "",
             int(bool(value.get("rule_broken"))) if isinstance(value, dict) else 0,
             now),
        )
    conn.commit()
    return _load_font_overrides_from_conn(conn)


def reset_font_overrides(conn, source_font: str | None = None) -> dict:
    """Borra un override o todos; devuelve los restantes."""
    ensure_font_overrides_table(conn)
    if source_font is None:
        conn.execute("DELETE FROM %s" % _FONT_OVERRIDES_TABLE)
    else:
        conn.execute(
            "DELETE FROM %s WHERE source_font=?" % _FONT_OVERRIDES_TABLE,
            (str(source_font),))
    conn.commit()
    return _load_font_overrides_from_conn(conn)


def resolve_font_override(font_name, overrides: dict) -> str | None:
    """PostScript destino para un nombre de fuente (acepta prefijo subset)."""
    if not overrides or not font_name:
        return None
    clean = _strip_subset(str(font_name))
    for key in (str(font_name), clean):
        entry = overrides.get(key)
        if entry:
            target = entry.get("target_postscript") if isinstance(entry, dict) else entry
            if target:
                return str(target)
    for key, entry in overrides.items():
        if _strip_subset(str(key)) == clean:
            target = entry.get("target_postscript") if isinstance(entry, dict) else entry
            if target:
                return str(target)
    return None


def apply_font_overrides_to_runs(style_runs: list, overrides: dict) -> list:
    """Devuelve copias de los style_runs con ``font_name`` sustituido."""
    if not overrides:
        return list(style_runs or [])
    out = []
    for run in style_runs or []:
        target = resolve_font_override(run.get("font_name"), overrides)
        if target:
            run = dict(run)
            run["font_name"] = target
        out.append(run)
    return out
