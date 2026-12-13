"""Comprobacion de fuentes instaladas en Windows (solo lectura).

Escanea C:\\Windows\\Fonts y %LOCALAPPDATA%\\Microsoft\\Windows\\Fonts, mas el
registro (HKLM/HKCU ...\\CurrentVersion\\Fonts), parsea la tabla 'name' de los
archivos TTF/OTF/TTC para obtener el nombre PostScript (nameID 6) y la familia
(nameID 1/16), y cruza los nombres usados por las cartas.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import sqlite3
import struct
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

_FONT_EXTS = {".ttf", ".otf", ".ttc", ".otc"}
_FONTS_CACHE_VERSION = 2
_FONTS_CACHE_LOCK = threading.RLock()
_FONTS_CACHE: dict[tuple, dict] = {}
_DIR_SIG_POOL: ThreadPoolExecutor | None = None
_FROZEN_SIG_TLS = threading.local()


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


def _parse_fvar_instances(data: bytes, fvar_off: int, names: dict, base_info: dict) -> list[dict]:
    """Extrae las instancias nombradas de una fuente variable (tabla OpenType fvar)."""
    out = []
    try:
        maj, _minv, axes_off, _res, axis_cnt, axis_sz, inst_cnt, inst_sz = struct.unpack_from(
            ">HHHHHHHH", data, fvar_off
        )
        if maj != 1 or axis_cnt == 0 or inst_cnt == 0 or axis_sz < 20 or inst_sz < (4 + 4 * axis_cnt):
            return out
        inst_base = fvar_off + axes_off + axis_cnt * axis_sz
        has_ps = inst_sz >= (4 + 4 * axis_cnt + 2)
        fam = base_info.get("typo_family") or base_info.get("family") or ""
        base_ps = str(base_info.get("postscript") or "")
        fam_ps = re.sub(r"[^A-Za-z0-9]+", "", fam) or (base_ps.split("-", 1)[0] if base_ps else "")
        seen_ps = set()
        for j in range(inst_cnt):
            io = inst_base + j * inst_sz
            if io + inst_sz > len(data):
                break
            sub_id, _flags = struct.unpack_from(">HH", data, io)
            coords = [
                round(v / 65536.0, 4)
                for v in struct.unpack_from(">" + "i" * axis_cnt, data, io + 4)
            ]
            ps_id = struct.unpack_from(">H", data, io + 4 + 4 * axis_cnt)[0] if has_ps else 0xFFFF
            sub = str(names.get(sub_id) or "").strip()
            fvar_ps = str(names.get(ps_id) or "").strip() if ps_id != 0xFFFF else ""
            if not sub and not fvar_ps:
                continue
            sub_ps = re.sub(r"[^A-Za-z0-9]+", "", sub)
            canonical_ps = f"{fam_ps}-{sub_ps}" if (fam_ps and sub_ps) else (fvar_ps or base_ps)
            if not canonical_ps:
                continue
            key = canonical_ps.lower()
            if key in seen_ps:
                continue
            seen_ps.add(key)
            alt_ps = fvar_ps if (fvar_ps and fvar_ps.lower() != key) else None
            out.append({
                "postscript": canonical_ps,
                "alt_postscript": alt_ps,
                "family": base_info.get("family") or fam or None,
                "typo_family": base_info.get("typo_family") or fam or None,
                "subfamily": sub or base_info.get("subfamily"),
                "typo_subfamily": sub or base_info.get("typo_subfamily"),
                "full": (f"{fam} {sub}".strip() if (fam and sub) else (base_info.get("full") or canonical_ps)),
                "variation_axes": coords,
                "variation_name": sub or None,
            })
    except Exception:
        return []
    return out


def _parse_sfnt(data: bytes, off: int) -> list[dict]:
    info = {"postscript": None, "family": None, "typo_family": None,
            "subfamily": None, "typo_subfamily": None, "full": None}
    try:
        num = struct.unpack_from(">H", data, off + 4)[0]
        name_off = None
        fvar_off = None
        for i in range(num):
            ro = off + 12 + i * 16
            tag = data[ro:ro + 4]
            if tag == b"name":
                name_off = struct.unpack_from(">I", data, ro + 8)[0]
            elif tag == b"fvar":
                fvar_off = struct.unpack_from(">I", data, ro + 8)[0]
        if name_off is None:
            return [info]
        names = _parse_name_table(data, name_off)
        info["postscript"] = names.get(6)
        info["family"] = names.get(1)
        info["typo_family"] = names.get(16)
        info["subfamily"] = names.get(2)
        info["typo_subfamily"] = names.get(17)
        info["full"] = names.get(4)
        if fvar_off is not None:
            instances = _parse_fvar_instances(data, fvar_off, names, info)
            if instances:
                inst_ps_low = {str(x.get("postscript") or "").lower() for x in instances}
                base_ps_low = str(info.get("postscript") or "").lower()
                if base_ps_low and base_ps_low not in inst_ps_low:
                    return [info] + instances
                return instances
    except Exception:
        pass
    return [info]


def parse_font_file(path: str) -> list:
    """Devuelve lista de infos de fuentes (una por cara en TTC o instancia fvar)."""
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
                out = []
                for o in offsets:
                    out.extend(_parse_sfnt(data, o))
                return out
            f.seek(0)
            data = f.read()
            return _parse_sfnt(data, 0)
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


_DEFAULT_PARSE_FONT_FILE = parse_font_file
_DEFAULT_LISTDIR = os.listdir
_DEFAULT_REGISTRY_FONTS = _registry_fonts


def _registry_cache_signature() -> tuple:
    if _registry_fonts is not _DEFAULT_REGISTRY_FONTS:
        raw = json.dumps(_registry_fonts(), sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), default=str)
        return ("values", hashlib.sha256(raw.encode("utf-8")).hexdigest())
    try:
        import winreg
    except ImportError:
        return (None, None)
    # QueryInfoKey: nº de valores + fecha de última escritura de la clave.
    # Enumerar nombres/valores costaría varios ms en cada hit de preview;
    # Windows actualiza esa fecha al añadir/quitar/cambiar cualquier valor,
    # así que instalar o re-apuntar una fuente sí cambia la firma (<0.1 ms).
    signature = []
    sub = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(root, sub) as key:
                info = winreg.QueryInfoKey(key)
                signature.append((int(info[1]), int(info[2])))
        except OSError:
            signature.append(None)
    return tuple(signature)


def _one_fonts_dir_signature(directory: str) -> tuple:
    suffixes = tuple(_FONT_EXTS)
    items = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if not (name.endswith(suffixes)
                        or name.lower().endswith(suffixes)):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                items.append((name, st.st_size, st.st_mtime_ns))
    except OSError:
        pass
    return (os.path.normcase(os.path.abspath(directory)),
            len(items), tuple(items))


def _fonts_dirs_signature(dirs: list[str]) -> tuple:
    # Huella por archivo (nombre+tamaño+mtime_ns) como tuplas: los agregados
    # solos colisionan cuando se reemplaza un archivo por otro de igual
    # tamaño con el mismo mtime. Sin hash ni ordenación: hashear y ordenar
    # ~800 entradas costaba ~1 ms en cada hit de preview; el orden del FS es
    # estable sin cambios y, si variara, solo habría una revalidación de
    # caché de más, nunca un falso acierto. Con varias carpetas se escanean
    # en paralelo (pool perezoso y persistente): ~2.3 -> ~1.7 ms.
    global _DIR_SIG_POOL
    dirs = list(dirs)
    if len(dirs) < 3:
        return tuple(_one_fonts_dir_signature(d) for d in dirs)
    if _DIR_SIG_POOL is None:
        with _FONTS_CACHE_LOCK:
            if _DIR_SIG_POOL is None:
                _DIR_SIG_POOL = ThreadPoolExecutor(max_workers=4)
    return tuple(_DIR_SIG_POOL.map(_one_fonts_dir_signature, dirs))


def fast_fonts_signature() -> tuple:
    """Firma rápida de fuentes: huella por archivo + registro.

    La huella por archivo (nombre+tamaño+``mtime_ns`` vía ``os.scandir``)
    detecta también sobrescribir un ``.ttf/.otf`` in-place, que no mueve el
    ``mtime`` de la carpeta. Sigue siendo rápida (unos pocos ms).
    """
    frozen = getattr(_FROZEN_SIG_TLS, "value", None)
    if frozen is not None:
        return frozen
    return (_fonts_dirs_signature(_base_font_dirs()), _registry_cache_signature())


@contextmanager
def frozen_fonts_signature():
    """Foto de la firma para una operación (p. ej. un render de preview).

    Dentro de la operación, ``fast_fonts_signature()`` devuelve la foto sin
    reescanear (un render la consulta una vez por fuente: ~7 escaneos serían
    ~10 ms extra). Al salir se descarta: la siguiente operación recalcula y
    detecta cualquier cambio in-place entre operaciones.
    """
    depth = getattr(_FROZEN_SIG_TLS, "depth", 0)
    if depth == 0:
        _FROZEN_SIG_TLS.value = fast_fonts_signature()
    _FROZEN_SIG_TLS.depth = depth + 1
    try:
        yield _FROZEN_SIG_TLS.value
    finally:
        if depth == 0:
            _FROZEN_SIG_TLS.depth = 0
            _FROZEN_SIG_TLS.value = None
        else:
            _FROZEN_SIG_TLS.depth = depth


def _fonts_cache_path() -> str:
    local = os.environ.get("LOCALAPPDATA")
    base = local if local else tempfile.gettempdir()
    return os.path.join(base, "AutoCarta", "cache", "fonts_index_v2.json")


def _copy_fonts_result(result: dict) -> dict:
    copied = dict(result)
    copied["fonts"] = [dict(font) for font in result["fonts"]]
    copied["postscript_names"] = set(result["postscript_names"])
    copied["families"] = set(result["families"])
    copied["registry"] = dict(result["registry"])
    copied["directories"] = list(result["directories"])
    return copied


def _load_fonts_disk_cache(path: str, signature: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        if (not isinstance(payload, dict)
                or payload.get("version") != _FONTS_CACHE_VERSION
                or payload.get("signature") != signature):
            return None
        data = payload.get("result")
        if (not isinstance(data, dict)
                or not isinstance(data.get("fonts"), list)
                or not all(isinstance(font, dict) for font in data["fonts"])
                or not isinstance(data.get("postscript_names"), list)
                or not isinstance(data.get("families"), list)
                or not isinstance(data.get("registry"), dict)
                or not isinstance(data.get("directories"), list)):
            return None
        restored = dict(data)
        restored["postscript_names"] = set(data["postscript_names"])
        restored["families"] = set(data["families"])
        return restored
    except (OSError, TypeError, ValueError):
        return None


def _write_fonts_disk_cache(path: str, signature: str, result: dict) -> None:
    tmp_path = None
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cached = dict(result)
        cached["postscript_names"] = sorted(result["postscript_names"])
        cached["families"] = sorted(result["families"])
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=os.path.dirname(path),
            prefix="fonts_index_v1.", suffix=".tmp", delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump({"version": _FONTS_CACHE_VERSION, "signature": signature,
                       "result": cached}, fh, ensure_ascii=False,
                      separators=(",", ":"))
        os.replace(tmp_path, path)
    except (OSError, TypeError, ValueError):
        pass
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _base_font_dirs() -> list[str]:
    """Carpetas de fuentes fijas: sistema, usuario y Adobe."""
    dirs = [os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Fonts")]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(os.path.join(local, "Microsoft", "Windows", "Fonts"))
        dirs.append(os.path.join(local, "Adobe", "Fonts"))
    roaming = os.environ.get("APPDATA")
    if roaming:
        dirs.append(os.path.join(roaming, "Adobe", "CoreSync", "plugins", "livetype", "r"))
    for root in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        dirs.append(os.path.join(root, "Common Files", "Adobe", "Fonts"))
    return dirs


def _font_dirs() -> list[str]:
    """_base_font_dirs + las carpetas Required de cada Photoshop instalado."""
    dirs = _base_font_dirs()
    for root in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        for pattern in ("Required/Fonts", "Required/PDFL/Resource/Fonts"):
            dirs.extend(sorted(glob.glob(os.path.join(
                root, "Adobe", "Adobe Photoshop*", *pattern.split("/")))))
    seen, out = set(), []
    for directory in dirs:
        key = os.path.normcase(os.path.abspath(directory))
        if key not in seen:
            seen.add(key)
            out.append(directory)
    return out


def scan_installed_fonts() -> dict:
    dirs = _font_dirs()
    signature = (tuple(dirs), _fonts_dirs_signature(dirs), _registry_cache_signature())
    signature_text = json.dumps(signature, ensure_ascii=False, separators=(",", ":"))
    ram_key = (signature, parse_font_file, os.listdir, _registry_fonts)
    cache_path = _fonts_cache_path()
    use_disk_cache = (
        parse_font_file is _DEFAULT_PARSE_FONT_FILE
        and os.listdir is _DEFAULT_LISTDIR
        and _registry_fonts is _DEFAULT_REGISTRY_FONTS
    )

    with _FONTS_CACHE_LOCK:
        cached = _FONTS_CACHE.get(ram_key)
        if cached is not None:
            return _copy_fonts_result(cached)
        if use_disk_cache:
            cached = _load_fonts_disk_cache(cache_path, signature_text)
            if cached is not None:
                _FONTS_CACHE[ram_key] = cached
                return _copy_fonts_result(cached)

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
                    alt_ps = info.get("alt_postscript")
                    fam = info.get("family")
                    tfam = info.get("typo_family")
                    if ps:
                        postscript.add(ps)
                    if alt_ps:
                        postscript.add(alt_ps)
                    if fam:
                        families.add(fam)
                    if tfam:
                        families.add(tfam)
                    entry = {"file": path, "postscript": ps, "family": fam,
                             "typo_family": tfam, "full": info.get("full"),
                             "subfamily": info.get("subfamily"),
                             "typo_subfamily": info.get("typo_subfamily")}
                    if alt_ps:
                        entry["alt_postscript"] = alt_ps
                    if info.get("variation_axes"):
                        entry["variation_axes"] = list(info["variation_axes"])
                    if info.get("variation_name"):
                        entry["variation_name"] = info["variation_name"]
                    fonts.append(entry)
        reg = _registry_fonts()
        result = {"fonts": fonts, "postscript_names": postscript, "families": families,
                  "registry": reg, "directories": dirs}
        _FONTS_CACHE[ram_key] = result
        if use_disk_cache:
            _write_fonts_disk_cache(cache_path, signature_text, result)
        return _copy_fonts_result(result)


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


def find_font_override(font_name, overrides: dict) -> dict | None:
    """Entrada de override para un nombre, tolerando subset/capitalizacion/guiones."""
    if not overrides or not font_name:
        return None
    raw = str(font_name)
    clean = _strip_subset(raw)
    for key in (raw, clean):
        entry = overrides.get(key)
        if entry:
            return entry
    wanted = _norm(clean)
    low = clean.lower()
    for key, entry in overrides.items():
        skey = _strip_subset(str(key))
        if skey == clean or skey.lower() == low or (wanted and _norm(skey) == wanted):
            return entry
    return None


def resolve_font_override(font_name, overrides: dict) -> str | None:
    """PostScript destino para un nombre de fuente (acepta prefijo subset)."""
    entry = find_font_override(font_name, overrides)
    if not entry:
        return None
    target = entry.get("target_postscript") if isinstance(entry, dict) else entry
    return str(target) if target else None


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
