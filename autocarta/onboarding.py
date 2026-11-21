"""Onboarding universal sin Excel y exportador/importador de maestro Excel.

* ``import_new_design_file``: inspecciona un PSD/PSB/TIFF en solo lectura y
  puebla el catalogo SQLite (marca, categoria, plantilla, platillos, precios y
  slots de blueprint) sin necesitar ningun Excel previo.
* ``export_excel_from_catalog``: escribe un maestro .xlsx limpio desde SQLite.
* ``preview_excel_columns`` / ``import_universal_excel``: leen cualquier Excel
  arbitrario, previsualizan columnas y aplican precios por nombre fuzzy.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import struct
import tempfile
from collections import OrderedDict
from decimal import Decimal, InvalidOperation

import numpy as np
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter, column_index_from_string
from PIL import Image

from autocarta.blueprint import matcher as _matcher
from autocarta.blueprint.store import (_BOOL_FIELDS, _JSON_FIELDS, _SLOT_FIELDS)
from autocarta.blueprint.tokens import extract_price_tokens
from autocarta.blueprint.visibility import is_layer_active_in_page
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as _icc
from autocarta.inspector.tiff_psd_inspector import inspect_file

_SUPPORTED = (".psd", ".psb", ".tif", ".tiff")
_PAGE_RE = re.compile(r"^pag\s*(\d+)", re.IGNORECASE)
_GENERIC_GROUP_RE = re.compile(r"^(grupo|group|capa|layer)\s*\d*$", re.IGNORECASE)
_JUNK_LABEL_WORDS = frozenset({
    "ind", "paq", "pza", "pzas", "pz", "precio", "precios",
    "mxn", "ml", "gr", "g", "kg", "oz", "lt", "l", "cc",
})
_MATCH_THRESHOLD = 0.82


def _is_junk_text(text: str, *, for_heading: bool = False) -> bool:
    """Filtra basura tipica de disenos reales (lineas de puros precios o IND/PAQ)."""
    clean = _clean(text)
    if not clean:
        return True
    tokens = extract_price_tokens(clean)
    if for_heading and tokens:
        return True
    if len(tokens) >= 2:
        return True
    stripped = re.sub(r"\+?\s*\$\s*[\d.,]+", " ", clean)
    words = [w.strip(".,;:/-()").lower() for w in stripped.split()]
    words = [w for w in words if any(ch.isalpha() for ch in w)]
    if not words:
        return True
    meaningful = [w for w in words if w not in _JUNK_LABEL_WORDS and len(w) >= 2]
    return len(meaningful) == 0

_HDR_FILL = PatternFill(fill_type="solid", start_color="43695B", end_color="43695B")
_SEC_FILL = PatternFill(fill_type="solid", start_color="E8F0ED", end_color="E8F0ED")
_HDR_FONT = Font(color="FFFFFF", bold=True)
_SEC_FONT = Font(bold=True, color="43695B")
_CURRENCY = '$#,##0'


# --------------------------------------------------------------------------- #
# Utilidades pequenas                                                          #
# --------------------------------------------------------------------------- #
def _clean(value) -> str:
    if value is None:
        return ""
    return " ".join(str(value).replace("\xa0", " ").split())


def _price_value(value):
    """Decimal desde numero o texto sucio (``$1,250``, ``+ $90``, ``145 IND``)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float, Decimal)):
            dec = Decimal(str(value))
        else:
            txt = _clean(value).replace("$", "").replace("+", "")
            txt = txt.replace(",", "").replace("MXN", "").strip()
            m = re.search(r"-?\d+(?:\.\d+)?", txt)
            if not m:
                return None
            dec = Decimal(m.group(0))
        return dec if dec.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _price_str(value) -> str | None:
    return None if value is None else str(value)


def _first_segment(layer: dict) -> str:
    return (layer.get("path") or "").split(" / ")[0].strip()


def _has_visible_price(layer: dict, groups: list) -> bool:
    text = ((layer.get("text") or {}).get("text") or "")
    return bool(extract_price_tokens(text)) and is_layer_active_in_page(layer, groups)


def _infer_menu_type(file_path: str) -> str:
    name = os.path.basename(str(file_path)).lower()
    for key in ("desayuno", "comida", "bebida"):
        if key in name:
            return key + "s" if not key.endswith("s") else key
    return "general"


def _derive_brand_code(brand_name, file_path, conn) -> str:
    existing = {str(r[0]).lower(): str(r[0]) for r in conn.execute("SELECT code FROM brands")}
    if brand_name:
        key = str(brand_name).strip().lower()
        if key in existing:
            return existing[key]
        code = re.sub(r"[^A-Za-z0-9]", "", str(brand_name)).upper()[:8]
    else:
        stem = os.path.splitext(os.path.basename(str(file_path)))[0]
        code = re.sub(r"[^A-Za-z0-9]", "", stem.split()[0] if stem.split() else "").upper()[:8]
    code = code or "NEW"
    return existing.get(code.lower(), code)


def _group_pages(inspect_result: dict) -> list:
    """``[(pagina, [layers], root), ...]`` segun regla de agrupado inteligente."""
    groups = inspect_result.get("groups") or []
    layers = [l for l in (inspect_result.get("layers") or []) if l.get("text")]

    roots = []
    for g in groups:
        path = _clean(g.get("path"))
        if path and " / " not in path and path not in roots:
            roots.append(path)
    for l in layers:
        first = _first_segment(l)
        if first and " / " in (l.get("path") or "") and first not in roots:
            roots.append(first)

    pag_roots = [n for n in roots if _PAGE_RE.match(n)]
    if pag_roots:
        pages = []
        for root in pag_roots:
            num = _PAGE_RE.match(root).group(1)
            pages.append(("Pag %d" % int(num),
                          [l for l in layers if _first_segment(l) == root], root))
        return pages

    root_visible = {n: bool(next((g.get("visible", True) for g in groups
                                  if _clean(g.get("path")) == n), True))
                    for n in roots}
    artboard_roots = [n for n in roots
                      if root_visible[n] and any(_has_visible_price(l, groups)
                                                 for l in layers
                                                 if _first_segment(l) == n)]
    if artboard_roots:
        pages = [(n, [l for l in layers if _first_segment(l) == n], n)
                 for n in artboard_roots]
        loose = [l for l in layers if _first_segment(l) not in artboard_roots]
        if loose:
            pages.append(("Página 1", loose, None))
        return pages

    return [("Página 1", layers, None)]


def _layer_active(layer: dict, groups: list, page_root) -> bool:
    """Visibilidad efectiva; el root solo se exime si es grupo de pagina."""
    if not is_layer_active_in_page(layer, groups):
        return False
    if page_root is None:
        first = _first_segment(layer)
        if first:
            for g in groups:
                if _clean(g.get("path")) == first:
                    return bool(g.get("visible", True))
    return True


def _heading_info(layers: list) -> list:
    out = []
    for l in layers:
        try:
            recs = _matcher.line_records(l)
        except Exception:
            continue
        if not _matcher._is_heading_layer(l, recs):
            continue
        for r in recs:
            txt = _clean(r.get("text"))
            if txt and not _is_junk_text(txt, for_heading=True):
                out.append({"text": txt, "bbox": l.get("bbox") or {}})
    return out


def _section_for(path: str, bbox: dict, headings: list, page_name: str) -> str:
    parts = [_clean(p) for p in (path or "").split(" / ")]
    for seg in parts[1:-1]:
        if seg and not _GENERIC_GROUP_RE.match(seg):
            return seg
    best = None
    top = (bbox or {}).get("top", 0)
    for h in headings:
        hb = h["bbox"]
        if not hb or hb.get("bottom", 0) > top + 10:
            continue
        ox = max(0, min(hb.get("right", 0), (bbox or {}).get("right", 0))
                 - max(hb.get("left", 0), (bbox or {}).get("left", 0)))
        if ox > 0 and (best is None or hb.get("bottom", 0) > best["bbox"].get("bottom", 0)):
            best = h
    return best["text"] if best else page_name


def _save_template_and_slots(conn, template: dict, slots: list) -> int:
    """Upsert de plantilla + slots en la MISMA conexion (transaccion atomica)."""
    import json
    from datetime import datetime, timezone

    def now():
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    row = conn.execute("SELECT id FROM templates WHERE file_path=? AND variant_id IS ?",
                       (template["file_path"], template["variant_id"])).fetchone()
    meta = json.dumps(template.get("metadata_json") or {}, ensure_ascii=False)
    if row:
        tid = row["id"]
        conn.execute("UPDATE templates SET brand_id=?, menu_type=?, name=?, "
                     "file_name=?, rel_path=?, metadata_json=? WHERE id=?",
                     (template["brand_id"], template["menu_type"], template["name"],
                      template["file_name"], template["rel_path"], meta, tid))
        conn.execute("DELETE FROM blueprint_slots WHERE template_id=?", (tid,))
    else:
        cur = conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_path,"
            "file_name,rel_path,metadata_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (template["brand_id"], template["variant_id"], template["menu_type"],
             template["name"], template["file_path"], template["file_name"],
             template["rel_path"], meta, now()))
        tid = cur.lastrowid
    for s in slots:
        vals = []
        for f in _SLOT_FIELDS:
            v = s.get(f)
            if f in _JSON_FIELDS:
                v = json.dumps(v or {}, ensure_ascii=False)
            elif f in _BOOL_FIELDS:
                v = int(bool(v))
            vals.append(v)
        conn.execute(
            "INSERT INTO blueprint_slots(template_id," + ",".join(_SLOT_FIELDS) +
            ",updated_at) VALUES(?," + ",".join("?" * len(_SLOT_FIELDS)) + ",?)",
            [tid] + vals + [now()])
    return tid


def _smart_object_warnings(inspect_result: dict, file_path: str) -> list:
    warnings = []
    base = os.path.dirname(os.path.abspath(file_path))
    for so in inspect_result.get("smart_objects") or []:
        if not so.get("linked"):
            continue
        candidates = [so.get("linked_full_path"), so.get("linked_rel_path"),
                      so.get("linked_filename")]
        resolved = [c for c in candidates if c]
        found = any(os.path.isfile(os.path.abspath(c if os.path.isabs(c) else
                                                    os.path.join(base, c)))
                    for c in resolved)
        if not found:
            label = so.get("linked_filename") or so.get("layer_name") or "(sin nombre)"
            warnings.append("Smart Object externo '%s' no existe en disco" % label)
    return warnings


# --------------------------------------------------------------------------- #
# Vista previa automatica al importar (manifest compilado o extractor TIFF)    #
# --------------------------------------------------------------------------- #
_PREVIEW_MAX_PX = 1600


def _file_slug(path) -> str:
    stem = os.path.splitext(os.path.basename(str(path)))[0]
    slug = "_".join(re.sub(r"[^a-z0-9]+", " ", _clean(stem).lower()).split())
    return slug or "carta"


def _iter_manifests(compiled_root):
    root = os.path.abspath(str(compiled_root))
    if not os.path.isdir(root):
        return
    for base, dirs, files in os.walk(root):
        dirs.sort()
        if "manifest.json" not in files:
            continue
        path = os.path.join(base, "manifest.json")
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            yield path, data


def _write_manifest_atomic(path: str, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(prefix="manifest_", suffix=".json",
                               dir=os.path.dirname(path))
    os.close(fd)
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _default_cmyk_icc():
    try:
        data, _name = _icc.load_icc_bytes("fogra39")
        return data
    except Exception:
        return None


def _image_dpi(im) -> float:
    dpi = im.info.get("dpi")
    if isinstance(dpi, (tuple, list)) and dpi:
        dpi = dpi[0]
    try:
        value = float(dpi)
    except (TypeError, ValueError):
        return 300.0
    return value if value > 0 else 300.0


def _read_tiff_tag_values(fh, bo: str, typ: int, cnt: int, val_bytes: bytes,
                          is_big: bool):
    """Lee valores escalares/arrays de un tag IFD0 sin tocar tags gigantes."""
    type_sizes = {1: ("B", 1), 2: ("s", 1), 3: ("H", 2), 4: ("I", 4),
                  5: ("II", 8), 7: ("B", 1), 16: ("Q", 8)}
    if typ not in type_sizes:
        return None
    fmt_char, unit = type_sizes[typ]
    total = cnt * unit
    inline_max = 8 if is_big else 4
    if total <= inline_max:
        raw = val_bytes[:total]
    else:
        off_fmt = bo + ("Q" if is_big else "I")
        offset = struct.unpack(off_fmt, val_bytes[:inline_max])[0]
        fh.seek(offset)
        raw = fh.read(total)
        if len(raw) < total:
            return None
    if typ in (1, 7):
        return raw
    if typ == 5:
        vals = struct.unpack(bo + ("II" * cnt), raw)
        return [(vals[2 * k], vals[2 * k + 1]) for k in range(cnt)]
    return list(struct.unpack(bo + (fmt_char * cnt), raw))


def _fast_tiff_preview_extract(file_path: str, max_px: int):
    """Ruta rapida O(max_px) para TIFF Photoshop sin comprimir.

    Evita que Pillow lea el tag 37724 (ImageSourceData, hasta varios GB)
    durante ``Image.open()``. Devuelve ``(PIL.Image, dpi, icc_bytes)`` o
    ``None`` si el TIFF usa compresion/formato no cubierto (fallback Pillow).
    """
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in (".tif", ".tiff"):
        return None
    wanted = {256, 257, 258, 259, 262, 273, 277, 278, 279, 282, 284, 34675}
    try:
        with open(file_path, "rb") as fh:
            hdr = fh.read(16)
            if len(hdr) < 8 or hdr[:2] not in (b"II", b"MM"):
                return None
            bo = "<" if hdr[:2] == b"II" else ">"
            ver = struct.unpack(bo + "H", hdr[2:4])[0]
            if ver not in (42, 43):
                return None
            is_big = ver == 43
            if is_big:
                if len(hdr) < 16:
                    return None
                ifd_off = struct.unpack(bo + "Q", hdr[8:16])[0]
                fh.seek(ifd_off)
                n_raw = fh.read(8)
                if len(n_raw) < 8:
                    return None
                n_entries = struct.unpack(bo + "Q", n_raw)[0]
                entry_size = 20
            else:
                ifd_off = struct.unpack(bo + "I", hdr[4:8])[0]
                fh.seek(ifd_off)
                n_raw = fh.read(2)
                if len(n_raw) < 2:
                    return None
                n_entries = struct.unpack(bo + "H", n_raw)[0]
                entry_size = 12
            if n_entries <= 0 or n_entries > 4096:
                return None
            raw_entries = fh.read(n_entries * entry_size)
            if len(raw_entries) < n_entries * entry_size:
                return None

            tags = {}
            for i in range(n_entries):
                chunk = raw_entries[i * entry_size:(i + 1) * entry_size]
                if is_big:
                    tag, typ, cnt = struct.unpack(bo + "HHQ", chunk[:12])
                    val_bytes = chunk[12:20]
                else:
                    tag, typ, cnt = struct.unpack(bo + "HHI", chunk[:8])
                    val_bytes = chunk[8:12]
                if tag not in wanted:
                    continue
                if tag == 34675 and cnt > 16 * 1024 * 1024:
                    continue
                tags[tag] = _read_tiff_tag_values(fh, bo, typ, cnt, val_bytes, is_big)

            width = (tags.get(256) or [0])[0]
            height = (tags.get(257) or [0])[0]
            compression = (tags.get(259) or [1])[0]
            photometric = (tags.get(262) or [0])[0]
            spp = (tags.get(277) or [0])[0]
            planar = (tags.get(284) or [1])[0]
            bps = tags.get(258) or []
            strip_offsets = tags.get(273) or []
            strip_counts = tags.get(279) or []
            rows_per_strip = (tags.get(278) or [height])[0] or height

            if (compression != 1 or planar != 1 or width <= 0 or height <= 0
                    or not strip_offsets or len(strip_offsets) != len(strip_counts)):
                return None
            if (photometric, spp) not in ((5, 4), (2, 3)):
                return None
            if not bps or any(b != 8 for b in bps[:spp]):
                return None

            dpi = 300.0
            xres = tags.get(282)
            if isinstance(xres, list) and xres and xres[0][1]:
                val = float(xres[0][0]) / float(xres[0][1])
                if val > 0:
                    dpi = val
            icc = tags.get(34675)
            icc_bytes = bytes(icc) if isinstance(icc, (bytes, bytearray)) and icc else None

            scale = min(1.0, float(max_px) / max(width, height))
            new_w = max(1, int(round(width * scale)))
            new_h = max(1, int(round(height * scale)))
            row_bytes_len = width * spp
            x_idx = np.linspace(0, width - 1, new_w).round().astype(np.intp)
            y_idx = np.linspace(0, height - 1, new_h).round().astype(np.intp)

            out = np.empty((new_h, new_w, spp), dtype=np.uint8)
            for out_y, src_y in enumerate(y_idx):
                s_idx = int(src_y) // int(rows_per_strip)
                if s_idx >= len(strip_offsets):
                    return None
                row_in_strip = int(src_y) - s_idx * int(rows_per_strip)
                byte_off = int(strip_offsets[s_idx]) + row_in_strip * row_bytes_len
                if row_in_strip * row_bytes_len + row_bytes_len > int(strip_counts[s_idx]):
                    return None
                fh.seek(byte_off)
                buf = fh.read(row_bytes_len)
                if len(buf) < row_bytes_len:
                    return None
                row = np.frombuffer(buf, dtype=np.uint8).reshape(width, spp)
                out[out_y] = row[x_idx]

            mode = "CMYK" if photometric == 5 else "RGB"
            im = Image.fromarray(out, mode=mode)
            return im, dpi, scale, icc_bytes
    except Exception:
        return None


def _extract_preview_background(file_path: str, out_dir: str) -> dict:
    """Escribe ``pag_01_bg.tif`` (CMYK <=1600 px, con ICC) y su geometria."""
    bg_path = os.path.join(out_dir, "pag_01_bg.tif")
    fast = _fast_tiff_preview_extract(file_path, _PREVIEW_MAX_PX)
    if fast is not None:
        image, dpi, scale, icc = fast
        rgb_source = image.mode != "CMYK"
        if rgb_source:
            image = image.convert("CMYK")
        if rgb_source or not icc:
            icc = _default_cmyk_icc()
        new_w, new_h = image.size
    else:
        prev_max = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = None
        try:
            with Image.open(file_path) as im:
                source_mode = im.mode
                dpi = _image_dpi(im)
                width, height = im.size
                scale = min(1.0, float(_PREVIEW_MAX_PX) / max(width, height))
                new_w = max(1, int(round(width * scale)))
                new_h = max(1, int(round(height * scale)))
                icc = im.info.get("icc_profile")
                rgb_source = source_mode not in ("CMYK",)
                image = im.convert("CMYK") if rgb_source else im.copy()
                if rgb_source or not icc:
                    icc = _default_cmyk_icc()
                if scale < 1.0:
                    image = image.resize((new_w, new_h), Image.Resampling.BILINEAR)
        finally:
            Image.MAX_IMAGE_PIXELS = prev_max

    effective_dpi = round(dpi * scale, 4) if scale < 1.0 else dpi
    save_kwargs = {"format": "TIFF", "compression": "tiff_lzw",
                   "dpi": (effective_dpi, effective_dpi)}
    if icc:
        save_kwargs["icc_profile"] = bytes(icc)
    image.save(bg_path, **save_kwargs)
    try:
        icc_name = _icc.icc_name(bytes(icc)) if icc else ""
    except Exception:
        icc_name = ""
    return {"path": bg_path, "width": new_w, "height": new_h,
            "dpi": effective_dpi, "icc_name": icc_name}


def _build_preview_manifest(compiled_root, template_id, file_path, template,
                            meta: dict) -> str | None:
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in (".tif", ".tiff", ".psd", ".psb"):
        return None
    out_dir = os.path.join(os.path.abspath(str(compiled_root)),
                           _file_slug(file_path))
    os.makedirs(out_dir, exist_ok=True)
    info = _extract_preview_background(file_path, out_dir)
    manifest = {
        "manifest_version": 1,
        "generated_by": "autocarta.onboarding",
        "template": {
            "id": int(template_id),
            "name": os.path.basename(file_path),
            "brand_id": template.get("brand_id"),
            "variant_id": template.get("variant_id"),
            "menu_type": template.get("menu_type"),
            "source_name": os.path.basename(file_path),
        },
        "width": info["width"], "height": info["height"], "dpi": info["dpi"],
        "color_mode": "CMYK", "icc_profile_name": info["icc_name"],
        "pages": [{
            "name": "Pag 1", "slug": "pag1",
            "background": os.path.basename(info["path"]),
            "background_exists": True,
            "background_info": {
                "width": info["width"], "height": info["height"],
                "dpi": info["dpi"], "color_mode": "CMYK",
                "icc_profile_name": info["icc_name"],
            },
            "price_layers": [],
        }],
    }
    manifest_path = os.path.join(out_dir, "manifest.json")
    _write_manifest_atomic(manifest_path, manifest)
    meta["compiled_manifest"] = manifest_path
    meta["compiled_pages"] = 1
    return manifest_path


def _attach_preview_manifest(compiled_root, template_id, file_path, template,
                             meta: dict) -> str | None:
    """Vincula (o crea) el paquete compilado del diseno recien importado."""
    if not compiled_root or not os.path.isdir(str(compiled_root)):
        return None
    target = os.path.basename(str(template.get("file_name") or file_path)).casefold()
    for path, data in _iter_manifests(compiled_root):
        tpl = data.get("template") or {}
        names = [tpl.get("source_name"), tpl.get("name")]
        if any(os.path.basename(str(name or "")).casefold() == target
               for name in names if name):
            tpl["id"] = int(template_id)
            data["template"] = tpl
            _write_manifest_atomic(path, data)
            meta["compiled_manifest"] = path
            meta["compiled_pages"] = len(data.get("pages") or [])
            return path
    return _build_preview_manifest(compiled_root, template_id, file_path,
                                   template, meta)


# --------------------------------------------------------------------------- #
# 1. Onboarding sin Excel                                                      #
# --------------------------------------------------------------------------- #
def import_new_design_file(file_path, db_path, brand_name=None, category_name=None,
                           menu_type=None, compiled_root=None) -> dict:
    """Importa un diseno PSD/PSB/TIFF al catalogo SQLite sin archivo Excel."""
    file_path = str(file_path)
    warnings: list = []
    result = {
        "ok": False, "brand_code": None, "category_code": None, "template_id": None,
        "menu_type": None, "pages_detected": 0, "dishes_created": 0,
        "prices_created": 0, "slots_created": 0, "warnings": warnings, "dishes": [],
        "preview_manifest": None,
    }
    if os.path.splitext(file_path)[1].lower() not in _SUPPORTED:
        warnings.append("extension no soportada: %s" % file_path)
        return result

    inspected = inspect_file(file_path)
    warnings.extend(str(w) for w in (inspected.get("warnings") or []))
    warnings.extend("inspector: %s" % w for w in (inspected.get("errors") or []))
    if inspected.get("errors"):
        return result

    groups = inspected.get("groups") or []
    pages = _group_pages(inspected)
    menu_type = _clean(menu_type).lower() if menu_type else _infer_menu_type(file_path)
    category_name = _clean(category_name) or "General"
    filename = os.path.basename(file_path)

    detections: list = []
    sections: list = []
    for page_name, page_layers, page_root in pages:
        active = [l for l in page_layers if _layer_active(l, groups, page_root)]
        if not active:
            continue
        headings = _heading_info(active)
        for h in headings:
            sections.append({"page": page_name, "name": h["text"]})
        cat = {"products": [], "brand_id": 0, "variant_id": 0,
               "brand_code": "NEW", "variant_code": category_name}
        page_warnings: list = []
        slots = _matcher._build_page(page_name, active, cat, menu_type,
                                     page_warnings, [])
        warnings.extend(page_warnings)
        used_paths = set()

        for slot in slots:
            if slot.get("status") == "ignored":
                continue
            dish = _clean(slot.get("matched_dish_text"))
            if not dish:
                continue
            used_paths.add(slot.get("layer_path"))
            used_paths.add(slot.get("dish_layer_path"))
            detections.append({
                "page": page_name,
                "section": _section_for(slot.get("layer_path") or slot.get("dish_layer_path"),
                                        (slot.get("bbox_json") or {}).get("layer_bbox") or {},
                                        headings, page_name),
                "name": dish,
                "price": _price_value(slot.get("original_amount")),
                "slot": slot,
            })

        # PLANILLAS SIN PRECIOS: capturar titulos de seccion/platillo igualmente.
        for l in active:
            if (l.get("path") in used_paths) or not l.get("text"):
                continue
            try:
                recs = _matcher.line_records(l)
            except Exception:
                continue
            if _matcher._is_heading_layer(l, recs):
                continue
            for t in _matcher._titles_of(recs):
                dish = _clean(t.get("text"))
                if not dish or _is_junk_text(dish):
                    continue
                detections.append({
                    "page": page_name,
                    "section": _section_for(l.get("path"), l.get("bbox") or {},
                                            headings, page_name),
                    "name": dish, "price": None, "slot": None,
                })

    warnings.extend(_smart_object_warnings(inspected, file_path))

    repo = CatalogRepository(db_path)
    try:
        conn = repo.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            brand_code = _derive_brand_code(brand_name, file_path, conn)
            brand_id = repo.ensure_brand(brand_code, _clean(brand_name) or brand_code)
            variant_id = repo.ensure_variant(brand_id, category_name, category_name)
            template = {
                "brand_id": brand_id, "variant_id": variant_id,
                "menu_type": menu_type, "name": filename,
                "file_path": os.path.abspath(file_path),
                "file_name": filename, "rel_path": filename,
                "metadata_json": {"source_file": filename,
                                  "pages": [p[0] for p in pages],
                                  "sections": sections,
                                  "format": inspected.get("format")},
            }

            # Prepara slots con sus datos geometricos ya calculados por el matcher.
            prepared, occ = [], {}
            by_detection = []
            for det in detections:
                portion = _matcher._card_portion(det["name"])
                key = (det["section"], _matcher.normalize_name(det["name"]))
                prod, created = repo.get_or_create_product(
                    brand_id, menu_type, det["section"],
                    _matcher.normalize_name(det["name"]), det["name"], portion)
                if created:
                    result["dishes_created"] += 1

                if det["price"] is not None:
                    existing = repo.get_price(prod["id"], variant_id, "default")
                    if existing is None:
                        repo.insert_price(prod["id"], variant_id, "default",
                                          current_price=_price_str(det["price"]),
                                          final_price=_price_str(det["price"]))
                        result["prices_created"] += 1
                    else:
                        repo.update_price(existing["id"],
                                          current_price=_price_str(det["price"]),
                                          final_price=_price_str(det["price"]))

                slot = dict(det["slot"]) if det["slot"] else None
                if slot:
                    slot["page_name"] = det["page"]
                    slot["matched_dish_text"] = det["name"]
                    slot["product_id"] = prod["id"]
                    slot["status"] = "auto_matched"
                    sk = slot["layer_path"]
                    h = hashlib.sha1(sk.encode("utf-8")).hexdigest()[:12]
                    n = occ.get(sk, 0)
                    occ[sk] = n + 1
                    slot["slot_key"] = "%s::%s::%d" % (det["page"], h, n)
                    prepared.append(slot)

                by_detection.append({
                    "name": det["name"], "section": det["section"],
                    "page": det["page"],
                    "price": _price_str(det["price"]), "product_id": prod["id"],
                })

            template_id = _save_template_and_slots(conn, template, prepared)
            try:
                preview_manifest = _attach_preview_manifest(
                    compiled_root, template_id, file_path, template,
                    template["metadata_json"])
                if preview_manifest:
                    conn.execute(
                        "UPDATE templates SET metadata_json=? WHERE id=?",
                        (json.dumps(template["metadata_json"], ensure_ascii=False),
                         template_id))
            except Exception as exc:
                preview_manifest = None
                warnings.append("vista previa no vinculada: %s" % exc)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        repo.close()

    result.update({
        "ok": True, "brand_code": brand_code, "category_code": category_name,
        "template_id": template_id, "menu_type": menu_type,
        "pages_detected": len([p for p in pages if p[1]]),
        "slots_created": len(prepared), "sections": sections,
        "dishes": by_detection, "preview_manifest": preview_manifest,
    })
    return result


# --------------------------------------------------------------------------- #
# 2. Exportador de maestro Excel                                               #
# --------------------------------------------------------------------------- #
def _safe_sheet_name(name: str) -> str:
    clean = re.sub(r"[\\/*?:\[\]]", "_", _clean(name) or "Hoja")[:31]
    return clean or "Hoja"


def export_excel_from_catalog(db_path, brand_code, out_xlsx_path,
                              category_codes=None, menu_type=None) -> dict:
    """Escribe un .xlsx maestro desde SQLite (temp + reemplazo atomico)."""
    db_path = str(db_path)
    if not os.path.isfile(db_path):
        return {"ok": False, "path": str(out_xlsx_path), "sheets": [],
                "rows_written": 0, "error": "base de datos no existe"}
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        variants = [str(r[0]) for r in conn.execute(
            "SELECT v.code FROM variants v JOIN brands b ON b.id=v.brand_id "
            "WHERE b.code=? ORDER BY v.id", (brand_code,))]
        if category_codes:
            wanted = set(str(c) for c in category_codes)
            variants = [v for v in variants if v in wanted]

        rows = conn.execute(
            "SELECT p.menu_type, p.section, p.display_name, p.canonical_name, p.portion, "
            "v.code AS variant, pp.current_price, pp.final_price "
            "FROM products p JOIN product_prices pp ON pp.product_id=p.id "
            "JOIN variants v ON v.id=pp.variant_id JOIN brands b ON b.id=p.brand_id "
            "WHERE b.code=? AND pp.active_in_variant=1 "
            "ORDER BY p.menu_type, p.section, p.canonical_name, v.id",
            (brand_code,)).fetchall()
    finally:
        conn.close()

    data = OrderedDict()
    for r in rows:
        if menu_type and r["menu_type"] != menu_type:
            continue
        variant = r["variant"]
        if category_codes and variant not in set(str(c) for c in category_codes):
            continue
        m = data.setdefault(r["menu_type"] or "general", OrderedDict())
        s = m.setdefault(r["section"] or "", OrderedDict())
        key = r["canonical_name"]
        entry = s.setdefault(key, {"name": r["display_name"], "portion": r["portion"],
                                   "actual": None, "prices": {}})
        if entry["actual"] is None:
            entry["actual"] = _price_value(r["current_price"])
        final = _price_value(r["final_price"])
        if final is not None or variant not in entry["prices"]:
            entry["prices"][variant] = final

    wb = Workbook()
    wb.remove(wb.active)
    sheet_names = []
    rows_written = 0
    if not data:
        data["Catalogo"] = OrderedDict()

    for menu in sorted(data):
        ws = wb.create_sheet(_safe_sheet_name(menu))
        sheet_names.append(ws.title)
        headers = ["Platillo", "Porción", "Actual"] + variants
        ws.append(headers)
        for cell in ws[1]:
            cell.fill = _HDR_FILL
            cell.font = _HDR_FONT
            cell.alignment = Alignment(vertical="center")
        ws.row_dimensions[1].height = 20
        ws.freeze_panes = "A2"

        for section in sorted(data[menu]):
            products = data[menu][section]
            if section:
                ws.append([section] + [None] * (len(headers) - 1))
                sc = ws.cell(row=ws.max_row, column=1)
                sc.fill = _SEC_FILL
                sc.font = _SEC_FONT
            for key in sorted(products):
                p = products[key]
                values = [p["name"], p["portion"],
                          float(p["actual"]) if p["actual"] is not None else None]
                for v in variants:
                    val = p["prices"].get(v)
                    values.append(float(val) if val is not None else None)
                ws.append(values)
                rows_written += 1
                for col in range(3, len(headers) + 1):
                    ws.cell(row=ws.max_row, column=col).number_format = _CURRENCY

        for col, header in enumerate(headers, start=1):
            width = max(len(str(header)) + 2, 14 if col >= 3 else 24)
            ws.column_dimensions[get_column_letter(col)].width = width

    out_path = os.path.abspath(out_xlsx_path)
    out_dir = os.path.dirname(out_path)
    os.makedirs(out_dir or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="onboarding_", suffix=".xlsx", dir=out_dir)
    os.close(fd)
    try:
        wb.save(tmp)
        os.replace(tmp, out_path)
    finally:
        wb.close()
        if os.path.exists(tmp):
            os.remove(tmp)
    return {"ok": True, "path": out_path, "sheets": sheet_names,
            "rows_written": rows_written}


# --------------------------------------------------------------------------- #
# 3. Excel arbitrario: preview + importacion universal                         #
# --------------------------------------------------------------------------- #
def _header_index(rows: list) -> int:
    for i, row in enumerate(rows[:20]):
        nonempty = [c for c in row if _clean(c)]
        if len(nonempty) < 2:
            continue
        if any(isinstance(c, (int, float, Decimal)) and not isinstance(c, bool)
               for c in nonempty):
            continue
        if all(isinstance(c, str) for c in nonempty):
            return i
    return 0


def preview_excel_columns(xlsx_path, sheet_name=None) -> dict:
    """Devuelve hojas, fila de encabezado, columnas y 5 filas de muestra."""
    wb = load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        sheets = list(wb.sheetnames)
        if not sheets:
            return {"ok": False, "sheets": [], "error": "libro sin hojas"}
        target = sheet_name if sheet_name in sheets else sheets[0]
        rows = [tuple(r) for r in wb[target].iter_rows(max_row=30, values_only=True)]
    finally:
        wb.close()
    hdr_idx = _header_index(rows)
    header = rows[hdr_idx] if hdr_idx < len(rows) else ()
    width = max([len(header)] + [len(r) for r in rows]) if rows else 0
    columns = [{"index": j, "letter": get_column_letter(j + 1),
                "name": _clean(header[j]) or get_column_letter(j + 1)}
               for j in range(width)]
    samples = []
    for r in rows[hdr_idx + 1:hdr_idx + 6]:
        cells = list(r[:width])
        samples.append(cells + [None] * (width - len(cells)))
    return {"ok": True, "sheets": sheets, "sheet_name": target,
            "header_row": hdr_idx + 1, "columns": columns, "samples": samples}


def _resolve_column(value, header: tuple) -> int:
    if isinstance(value, bool):
        raise ValueError("columna invalida: %r" % value)
    if isinstance(value, int):
        return value
    text = _clean(value)
    if re.fullmatch(r"[A-Za-z]{1,3}", text):
        return column_index_from_string(text.upper()) - 1
    if text.isdigit():
        return int(text)
    norm = _matcher.normalize_name(text)
    for i, cell in enumerate(header):
        if _matcher.normalize_name(_clean(cell)) == norm:
            return i
    raise ValueError("columna no encontrada: %r" % value)


def _catalog_rows(repo: CatalogRepository, brand_code, category_code, menu_type) -> list:
    brand = repo.get_brand(brand_code)
    if brand is None:
        raise ValueError("marca no existe: %s" % brand_code)
    variant = repo.get_variant(brand["id"], category_code)
    if variant is None:
        raise ValueError("categoria no existe: %s" % category_code)
    sql = ("SELECT p.id, p.canonical_name, p.display_name, p.menu_type, p.section, "
           "pp.id AS price_id, pp.current_price, pp.final_price "
           "FROM products p JOIN product_prices pp ON pp.product_id=p.id "
           "WHERE p.brand_id=? AND pp.variant_id=? AND pp.active_in_variant=1")
    params = [brand["id"], variant["id"]]
    if menu_type:
        sql += " AND p.menu_type=?"
        params.append(menu_type)
    out, seen = [], set()
    for r in repo.conn.execute(sql + " ORDER BY p.id", params):
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        d = dict(r)
        d["norm"] = _matcher.normalize_name(r["canonical_name"])
        out.append(d)
    return out


def import_universal_excel(xlsx_path, db_path, brand_code, category_code,
                           name_col, price_col, sheet_name=None, menu_type=None,
                           dry_run=True) -> dict:
    """Mapea columnas arbitrarias al catalogo por nombre fuzzy y aplica precios."""
    preview = preview_excel_columns(xlsx_path, sheet_name)
    if not preview.get("ok"):
        return {"ok": False, "error": preview.get("error")}
    target = preview["sheet_name"]
    wb = load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        rows = [tuple(r) for r in wb[target].iter_rows(values_only=True)]
    finally:
        wb.close()
    hdr_idx = preview["header_row"] - 1
    header = rows[hdr_idx] if hdr_idx < len(rows) else ()
    try:
        ni = _resolve_column(name_col, header)
        pi = _resolve_column(price_col, header)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    report = {
        "ok": True, "dry_run": bool(dry_run), "sheet_name": target,
        "name_col": ni, "price_col": pi, "matched": 0,
        "changed": [], "unchanged": [], "unmatched": [], "skipped": 0,
        "batch_id": None,
    }
    repo = CatalogRepository(db_path)
    try:
        try:
            catalog = _catalog_rows(repo, brand_code, category_code, menu_type)
        except ValueError as exc:
            report["ok"] = False
            report["error"] = str(exc)
            return report

        changes = []
        for excel_row, row in enumerate(rows[hdr_idx + 1:], start=hdr_idx + 2):
            name = _clean(row[ni]) if ni < len(row) else ""
            price = _price_value(row[pi]) if pi < len(row) else None
            if not name or price is None:
                report["skipped"] += 1
                continue
            norm = _matcher.normalize_name(name)
            best, best_sim = None, 0.0
            for prod in catalog:
                sim = _matcher.name_similarity(norm, prod["norm"])
                if sim > best_sim:
                    best, best_sim = prod, sim
            if best is None or best_sim < _MATCH_THRESHOLD:
                report["unmatched"].append({"excel_row": excel_row,
                                            "excel_name": name, "price": _price_str(price),
                                            "similarity": round(best_sim, 4)})
                continue
            report["matched"] += 1
            old = _price_value(best["final_price"] or best["current_price"])
            entry = {
                "excel_row": excel_row,
                "excel_name": name, "catalog_name": best["display_name"],
                "product_id": best["id"], "price_id": best["price_id"],
                "old_price": _price_str(old), "new_price": _price_str(price),
                "similarity": round(best_sim, 4),
            }
            if old is None or abs(price - old) >= Decimal("0.005"):
                report["changed"].append(entry)
                changes.append(entry)
            else:
                report["unchanged"].append(entry)

        if changes and not dry_run:
            conn = repo.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                batch_id = repo.create_batch(
                    "universal_excel_import", "Importación Excel universal",
                    {"file": str(xlsx_path), "brand": brand_code,
                     "category": category_code, "sheet": target})
                for c in changes:
                    before = conn.execute("SELECT * FROM product_prices WHERE id=?",
                                          (c["price_id"],)).fetchone()
                    before = dict(before) if before else None
                    repo.update_price(c["price_id"], current_price=c["new_price"],
                                      final_price=c["new_price"])
                    after = dict(conn.execute(
                        "SELECT * FROM product_prices WHERE id=?",
                        (c["price_id"],)).fetchone())
                    old = _price_value(c["old_price"])
                    new = _price_value(c["new_price"])
                    kind = ("increased" if old is not None and new > old else
                            "decreased" if old is not None and new < old else "unchanged")
                    repo.record_history(batch_id, c["price_id"], before, after, kind)
                conn.commit()
                report["batch_id"] = batch_id
            except Exception:
                conn.rollback()
                raise
    finally:
        repo.close()
    return report
