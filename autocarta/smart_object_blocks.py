"""Bloques Smart Object repetidos (PAQUETE COMIDAS, LEGALES, ...) sin Photoshop.

Fase 1 + Fase 2 (0-PSD y Vista Previa): detecta bloques Smart Object activos en
los maestros, los agrupa entre paginas, guarda reemplazos como PNG con alfa y
los vuelve a pintar dentro de su ``bbox`` en preview/exportacion.

Reglas que respeta este modulo:
  * Regla 1: solo capas activas (``is_layer_active_in_page``); las capas o
    subgrupos ocultos jamas se detectan ni se editan.
  * Regla 4: el JSON de reemplazos guarda SOLO rutas relativas.
  * Regla 5: escrituras atomicas (temporal + ``os.replace``).
  * Regla 7: el reemplazo se pinta dentro de su ``bbox``; cero pixeles fuera.
  * 100% opt-in: sin reemplazos guardados nada cambia en preview/exportacion.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import tempfile
import threading
import unicodedata

import numpy as np
from PIL import Image

from . import safety
from .blueprint.visibility import is_layer_active_in_page
from .db.repository import CatalogRepository

__all__ = [
    "detect_repeated_smart_objects",
    "save_smart_object_replacement",
    "restore_smart_object_replacement",
    "load_page_so_replacements",
    "paste_smart_object_replacements",
]

_PAGE_RE = re.compile(r"^pag\s*\d+", re.I)
_FACE_RE = re.compile(r"^(portada|contraportada|frente|vuelta|reverso|interior)\b", re.I)
_SUPPORTED_EXTS = frozenset({".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".psd"})
_FULL_COVER_RATIO = 0.75
_THUMB_MAX_WIDTH = 360
_JSON_VERSION = 1

_JSON_CACHE: dict[str, tuple] = {}
_JSON_LOCK = threading.Lock()
_STORE_LOCK = threading.Lock()
_DOC_CACHE: dict[tuple, object] = {}
_DOC_LOCK = threading.Lock()
_THUMB_CACHE: dict[tuple, str] = {}
_THUMB_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# Utilidades de rutas / JSON / imagenes                                       #
# --------------------------------------------------------------------------- #

def _safe_component(value, limit: int = 60) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode()
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._-")
    return text[:limit].strip("._-") or "item"


def _group_filename(group_key: str) -> str:
    digest = hashlib.sha256(str(group_key).encode("utf-8")).hexdigest()[:10]
    return "%s_%s.png" % (_safe_component(group_key), digest)


def _json_path(workspace_dir: str, brand_code: str) -> str:
    return os.path.join(os.path.abspath(workspace_dir), "data", "so_replacements",
                        _safe_component(brand_code) + ".json")


def _read_json_cached(path: str) -> dict:
    st = os.stat(path)
    key = (st.st_mtime_ns, st.st_size)
    with _JSON_LOCK:
        cached = _JSON_CACHE.get(path)
    if cached is not None and cached[0] == key:
        return cached[1]
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        data = {}
    with _JSON_LOCK:
        _JSON_CACHE[path] = (key, data)
        if len(_JSON_CACHE) > 32:
            _JSON_CACHE.pop(next(iter(_JSON_CACHE)))
    return data


def _atomic_write_json(path: str, payload: dict) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".so-replacements-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _atomic_write_png(image: Image.Image, path: str) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".so-replacement-", suffix=".tmp")
    os.close(fd)
    try:
        image.save(tmp, format="PNG")
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _png_data_uri(image: Image.Image, max_width: int = _THUMB_MAX_WIDTH) -> str:
    if image.width > max_width > 0:
        height = max(1, int(round(image.height * max_width / float(image.width))))
        image = image.resize((max_width, height), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _file_data_uri(path: str) -> str:
    try:
        with Image.open(path) as image:
            image.load()
            return _png_data_uri(image.convert("RGBA"))
    except Exception:
        return ""


# --------------------------------------------------------------------------- #
# Miniaturas reales desde el TIFF/PSD maestro                                 #
# --------------------------------------------------------------------------- #

def _open_doc(source: str):
    """LayeredDocument con cache corta; el parseo de estructura tarda ~150 ms."""
    try:
        st = os.stat(source)
    except OSError:
        return None
    key = (os.path.normcase(os.path.abspath(source)), st.st_mtime_ns, st.st_size)
    with _DOC_LOCK:
        doc = _DOC_CACHE.get(key)
    if doc is not None:
        return doc
    try:
        from .exporter import native_compositor as NC
        doc = NC.open_layered_document(source)
    except Exception:
        return None
    with _DOC_LOCK:
        _DOC_CACHE.clear()
        _DOC_CACHE[key] = doc
    return doc


def _layer_thumbnail_uri(source: str, layer_index: int) -> str:
    """Extrae la imagen real de una capa del maestro a un PNG base64 pequeno.

    TIFF MVC: ``decode_channel_bytes`` ya usa el endianness correcto de la
    tabla de largos RLE por fila (``isd_reversed_fourcc`` -> ``fe="<"``).
    Si el archivo esta corrupto o la capa no existe devuelve ``""``.
    """
    if not source or layer_index is None:
        return ""
    cache_key = (os.path.normcase(os.path.abspath(source)), int(layer_index))
    try:
        st = os.stat(source)
        cache_key = (cache_key[0], st.st_mtime_ns, st.st_size, int(layer_index))
    except OSError:
        return ""
    with _THUMB_LOCK:
        cached = _THUMB_CACHE.get(cache_key)
    if cached is not None:
        return cached
    uri = ""
    try:
        doc = _open_doc(source)
        if doc is None:
            raise RuntimeError("documento no disponible")
        from .exporter import native_compositor as NC
        rec = next((r for r in doc.records if int(r.get("index", -1)) == int(layer_index)), None)
        if rec is None:
            raise RuntimeError("capa no encontrada")
        with open(doc.path, "rb") as handle:
            pixels = NC._build_layer_pixels(handle, doc, rec)
        if pixels is None:
            raise RuntimeError("capa sin pixeles")
        color, alpha, _top, _left = pixels
        color = np.clip(np.asarray(color, dtype=np.float32), 0.0, 1.0)
        alpha = np.clip(np.asarray(alpha, dtype=np.float32), 0.0, 1.0)[..., None]
        if color.ndim != 3 or color.shape[2] < 3:
            gray = color[..., :1] if color.ndim == 3 else color[..., None]
            rgb = np.repeat(gray, 3, axis=2)
        elif color.shape[2] >= 4:  # CMYK interno = 1 - tinta
            rgb = color[..., 0:3] * color[..., 3:4]
        else:
            rgb = color[..., 0:3]
        rgb = rgb * alpha + (1.0 - alpha)
        image = Image.fromarray(np.rint(rgb * 255.0).astype(np.uint8), mode="RGB")
        uri = _png_data_uri(image)
    except Exception:
        uri = ""
    with _THUMB_LOCK:
        _THUMB_CACHE[cache_key] = uri
        if len(_THUMB_CACHE) > 128:
            _THUMB_CACHE.pop(next(iter(_THUMB_CACHE)))
    return uri


# --------------------------------------------------------------------------- #
# Deteccion                                                                   #
# --------------------------------------------------------------------------- #

def _norm(text) -> str:
    value = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _page_name(layer: dict) -> str:
    parts = [part.strip() for part in str(layer.get("path") or "").split(" / ") if part.strip()]
    for part in parts:
        if _PAGE_RE.match(part):
            return part
    for part in parts:
        if _FACE_RE.match(part):
            return part
    return parts[0] if parts else "(sin pagina)"


def _page_sort_key(label):
    match = re.search(r"\d+", str(label or ""))
    return (0, int(match.group())) if match else (1, 0)


def _same_page_label(a, b) -> bool:
    """Compara etiquetas de pagina tolerando ceros ('Pag 03' vs 'Pag 3')."""
    if str(a).strip().casefold() == str(b).strip().casefold():
        return True
    ma = re.search(r"\d+", str(a or ""))
    mb = re.search(r"\d+", str(b or ""))
    return bool(ma and mb and int(ma.group()) == int(mb.group()))


def _bbox_dict(bbox) -> dict:
    out = {}
    for key in ("top", "left", "bottom", "right"):
        try:
            value = (bbox or {}).get(key)
            out[key] = int(round(float(value))) if value is not None else None
        except (TypeError, ValueError):
            out[key] = None
    return out


def _bbox_size(bbox) -> tuple[int, int]:
    try:
        return (max(0, int(bbox["right"]) - int(bbox["left"])),
                max(0, int(bbox["bottom"]) - int(bbox["top"])))
    except (KeyError, TypeError, ValueError):
        return (0, 0)


def _masters_root(workspace_dir: str) -> str:
    config_path = os.path.join(workspace_dir, "config.json")
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
        value = str((config or {}).get("masters_root") or "").strip()
    except (OSError, ValueError):
        return ""
    if value and not os.path.isabs(value):
        value = os.path.join(workspace_dir, value)
    return value


def _existing_master(values) -> str | None:
    for value in values:
        if not value:
            continue
        candidate = os.path.abspath(os.path.expanduser(str(value)))
        if (os.path.isfile(candidate)
                and os.path.splitext(candidate)[1].lower() in (".tif", ".tiff", ".psd", ".psb")):
            return candidate
    return None


def _source_for_row(row, db_dir: str, workspace_dir: str, masters_root: str,
                    compiled_dir: str):
    from . import workspace as ws

    resolved = ws.resolve_template_path(dict(row), masters_root or None)
    direct = _existing_master([resolved.get("path")])
    if direct:
        return direct
    try:
        meta = json.loads(row["metadata_json"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}

    def candidates(value, bases):
        if not value:
            return []
        raw = str(value).strip()
        if not raw:
            return []
        return [raw] if os.path.isabs(raw) else [os.path.join(b, raw) for b in bases if b]

    bases = [db_dir, workspace_dir, masters_root, compiled_dir]
    values = []
    for key in ("file_path", "rel_path", "file_name"):
        try:
            values.extend(candidates(row[key], bases))
        except (KeyError, IndexError, TypeError):
            pass
    values.extend(candidates(meta.get("source_path"), bases))
    values.extend(candidates(meta.get("source"), bases))
    direct = _existing_master(values)
    if direct:
        return direct

    manifest_path = None
    for candidate in candidates(meta.get("compiled_manifest"),
                                [compiled_dir, db_dir, workspace_dir]):
        candidate = os.path.abspath(candidate)
        if os.path.isdir(candidate):
            candidate = os.path.join(candidate, "manifest.json")
        if os.path.isfile(candidate):
            manifest_path = candidate
            break
    if not manifest_path:
        return None
    try:
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError):
        return None
    source_values = [manifest.get("source")]
    template_meta = manifest.get("template") or {}
    if isinstance(template_meta, dict):
        source_values.append(template_meta.get("file_path"))
    manifest_dir = os.path.dirname(manifest_path)
    values = []
    for value in source_values:
        values.extend(candidates(value, [manifest_dir, compiled_dir, workspace_dir, db_dir]))
    return _existing_master(values)


def _smart_objects_by_path(inspected: dict) -> dict:
    index = {}
    for entry in inspected.get("smart_objects") or []:
        if isinstance(entry, dict):
            index.setdefault(str(entry.get("path") or ""), []).append(entry)
    return index


def _so_entry_for_layer(layer: dict, so_index: dict):
    entries = so_index.get(str(layer.get("path") or "")) or []
    name = str(layer.get("name") or "")
    for entry in entries:
        if str(entry.get("layer_name") or "") == name:
            return entry
    return entries[0] if entries else None


def _is_external(entry, so) -> bool:
    for source in (entry or {}, so or {}):
        if source.get("linked") is True or str(source.get("source") or "").lower() == "external":
            return True
    return False


def _linked_records(entry) -> dict:
    entry = entry or {}
    return {
        "linked": True,
        "linked_filename": entry.get("linked_filename"),
        "linked_full_path": entry.get("linked_full_path"),
        "linked_rel_path": entry.get("linked_rel_path"),
    }


def _replacement_groups(workspace_dir: str, brand_code: str) -> dict:
    path = _json_path(workspace_dir, brand_code)
    if not os.path.isfile(path):
        return {}
    try:
        data = _read_json_cached(path)
    except (OSError, ValueError):
        return {}
    groups = data.get("groups")
    return groups if isinstance(groups, dict) else {}


def detect_repeated_smart_objects(db_path: str, brand_code: str,
                                  category_code: str | None = None,
                                  menu_type: str | None = None,
                                  compiled_root: str | None = None,
                                  workspace_dir: str | None = None) -> dict:
    """Detecta bloques Smart Object activos repetidos en las plantillas de una marca."""
    result: dict = {"ok": False, "groups": []}
    try:
        repo = CatalogRepository.open_readonly(str(db_path))
    except Exception as exc:
        result["error"] = str(exc)
        return result
    try:
        from .inspector import tiff_psd_inspector as inspector

        conn = repo.conn
        brand = conn.execute(
            "SELECT id FROM brands WHERE code=? COLLATE NOCASE"
            " OR lower(name)=lower(?) LIMIT 1",
            (brand_code, brand_code),
        ).fetchone()
        if brand is None:
            result["error"] = "marca no encontrada: %s" % brand_code
            return result
        brand_id = int(brand["id"])
        brand_uses_variants = conn.execute(
            "SELECT 1 FROM templates WHERE brand_id=? AND variant_id IS NOT NULL LIMIT 1",
            (brand_id,),
        ).fetchone() is not None
        variant_id = None
        if category_code:
            variant = conn.execute(
                "SELECT id FROM variants WHERE brand_id=?"
                " AND (code=? COLLATE NOCASE OR lower(name)=lower(?)) LIMIT 1",
                (brand_id, category_code, category_code),
            ).fetchone()
            variant_id = int(variant["id"]) if variant else None
            if brand_uses_variants and variant_id is None:
                result["error"] = "variante no encontrada: %s" % category_code
                return result

        template_sql = "SELECT * FROM templates WHERE brand_id=?"
        params: list = [brand_id]
        if menu_type:
            template_sql += " AND LOWER(menu_type)=LOWER(?)"
            params.append(menu_type)
        if brand_uses_variants:
            if variant_id is not None:
                template_sql += " AND variant_id=?"
                params.append(variant_id)
        elif variant_id is not None:
            template_sql += " AND variant_id IS NULL"
        template_sql += " ORDER BY id"
        templates = conn.execute(template_sql, params).fetchall()

        db_abs = os.path.abspath(str(db_path))
        db_dir = os.path.dirname(db_abs)
        ws_dir = (os.path.abspath(workspace_dir) if workspace_dir else
                  (os.path.dirname(db_dir) if os.path.basename(db_dir).lower() == "data"
                   else db_dir))
        compiled_dir = os.path.abspath(str(compiled_root)) if compiled_root else os.path.join(
            ws_dir, "compiled")
        masters_root = _masters_root(ws_dir)
        replacements = _replacement_groups(ws_dir, brand_code)

        template_sources = []
        for row in templates:
            source = _source_for_row(row, db_dir, ws_dir, masters_root, compiled_dir)
            if source:
                template_sources.append((row, source))
        if not template_sources:
            result.update(ok=True, groups=[])
            return result

        inspected_cache: dict[str, dict] = {}

        def inspect_source(source: str) -> dict:
            if source in inspected_cache:
                return inspected_cache[source]
            try:
                try:
                    data = inspector.inspect_file(source, include_linked=True)
                except TypeError:
                    data = inspector.inspect_file(source)
            except Exception:
                data = {}
            inspected_cache[source] = data if isinstance(data, dict) else {}
            return inspected_cache[source]

        occurrences: list[dict] = []
        seen = set()
        for row, source in template_sources:
            inspected = inspect_source(source)
            groups = inspected.get("groups") or []
            so_index = _smart_objects_by_path(inspected)
            doc_w = float(inspected.get("width") or 0)
            doc_h = float(inspected.get("height") or 0)
            doc_area = doc_w * doc_h
            dpi = float(inspected.get("dpi") or 300.0)
            for fallback, layer in enumerate(inspected.get("layers") or []):
                if not isinstance(layer, dict) or not is_layer_active_in_page(layer, groups):
                    continue
                so = layer.get("smart_object") if isinstance(layer.get("smart_object"), dict) else None
                entry = _so_entry_for_layer(layer, so_index)
                if so is None and entry is None:
                    continue
                bbox = _bbox_dict(layer.get("bbox"))
                width, height = _bbox_size(bbox)
                if width <= 0 or height <= 0:
                    continue
                if doc_area > 0 and (width * height) >= _FULL_COVER_RATIO * doc_area:
                    continue
                layer_index = layer.get("index", fallback)
                template_id = int(row["id"])
                page = _page_name(layer)
                dedupe = (template_id, page, layer_index)
                if dedupe in seen:
                    continue
                seen.add(dedupe)
                so_id = str((so or {}).get("id") or (entry or {}).get("id") or "")
                occurrences.append({
                    "template_id": template_id,
                    "page_name": page,
                    "layer_index": int(layer_index),
                    "layer_path": str(layer.get("path") or ""),
                    "bbox": bbox,
                    "smart_object_id": so_id,
                    "name": str(layer.get("name") or (entry or {}).get("layer_name") or ""),
                    "width_px": width,
                    "height_px": height,
                    # Espacio real del bbox: el maestro a resolucion completa. El
                    # fondo compilado suele estar reducido (preview_scale), asi que
                    # el recorte debe reescalarse contra estas medidas, no contra
                    # el ancho del manifest.
                    "doc_width": int(round(doc_w)) if doc_w > 0 else None,
                    "doc_height": int(round(doc_h)) if doc_h > 0 else None,
                    "dpi": dpi or 300.0,
                    "external": _is_external(entry, so),
                    "linked_filename": str((entry or {}).get("linked_filename")
                                           or (so or {}).get("linked_filename") or ""),
                    "_source": source,
                    "_entry": entry or {},
                })

        grouped: dict[str, list[dict]] = {}
        for occ in occurrences:
            # Agrupa por nombre + tamano (no por UUID): el mismo bloque repetido
            # suele tener UUID distinto en cada maestro y partirse en dos
            # tarjetas confundia al reemplazar. El archivo enlazado desempata
            # bloques homonimos que en realidad son arte distinto.
            key = "shape:%s|%dx%d" % (
                _norm(occ["name"]) or "smart object",
                int(round(occ["width_px"] / 4.0)) * 4,
                int(round(occ["height_px"] / 4.0)) * 4,
            )
            if occ["external"] and occ["linked_filename"]:
                key += "|" + (_norm(occ["linked_filename"]) or "externo")
            grouped.setdefault(key, []).append(occ)

        dirs = [os.path.dirname(source) for source in inspected_cache]
        if compiled_dir:
            dirs.append(compiled_dir)
        dirs.append(ws_dir)

        groups_out = []
        for group_key, items in grouped.items():
            pages = sorted({item["page_name"] for item in items}, key=_page_sort_key)
            external_items = [item for item in items if item["external"]]
            source_kind = "external" if external_items else "embedded"
            missing = False
            linked_rec = {}
            if external_items:
                linked_rec = _linked_records(external_items[0]["_entry"])
                from .globals_link import _linked_exists
                missing = not _linked_exists(linked_rec, dirs)
            saved = replacements.get(group_key) if isinstance(replacements, dict) else None
            saved_rel = str((saved or {}).get("rel_path") or "") if isinstance(saved, dict) else ""
            saved_abs = os.path.join(ws_dir, saved_rel.replace("/", os.sep)) if saved_rel else ""
            has_replacement = (bool(saved_abs) and os.path.isfile(saved_abs)
                               and safety.is_within(saved_abs, ws_dir))
            if len(pages) < 2 and not missing and not has_replacement:
                continue
            if has_replacement:
                status = "replaced"
            elif source_kind == "external":
                status = "linked_missing" if missing else "linked_ok"
            else:
                status = "embedded"
            first = items[0]
            width, height = first["width_px"], first["height_px"]
            dpi = float(first.get("dpi") or 300.0) or 300.0
            thumb = ""
            for item in items:
                thumb = _layer_thumbnail_uri(item["_source"], item["layer_index"])
                if thumb:
                    break
            groups_out.append({
                "group_key": group_key,
                "name": first["name"],
                "source": source_kind,
                "status": status,
                "linked_filename": first["linked_filename"] if external_items else "",
                "width_px": int(width),
                "height_px": int(height),
                "width_mm": round(width / dpi * 25.4, 2),
                "height_mm": round(height / dpi * 25.4, 2),
                "thumbnail_data_uri": thumb,
                "replacement_data_uri": _file_data_uri(saved_abs) if has_replacement else "",
                "replacement_rel_path": saved_rel if has_replacement else "",
                "pages": pages,
                "occurrence_count": len(items),
                "occurrences": [{
                    "template_id": item["template_id"],
                    "page_name": item["page_name"],
                    "layer_index": item["layer_index"],
                    "layer_path": item["layer_path"],
                    "bbox": item["bbox"],
                    "smart_object_id": item["smart_object_id"],
                    "doc_width": item["doc_width"],
                    "doc_height": item["doc_height"],
                } for item in items],
            })
        groups_out.sort(key=lambda g: (
            _page_sort_key(g["pages"][0]) if g["pages"] else (1, 0),
            g["name"].casefold()))
        result.update(ok=True, groups=groups_out)
    except Exception as exc:
        result = {"ok": False, "error": str(exc), "groups": []}
    finally:
        repo.close()
    return result


# --------------------------------------------------------------------------- #
# Guardar / restaurar reemplazos                                              #
# --------------------------------------------------------------------------- #

def _clean_occurrence(occ: dict) -> dict:
    """Solo datos portables: jamas una ruta absoluta del maestro en el JSON."""
    try:
        template_id = int(occ.get("template_id"))
    except (TypeError, ValueError):
        template_id = None
    try:
        layer_index = int(occ.get("layer_index"))
    except (TypeError, ValueError):
        layer_index = None

    def _dim(value):
        try:
            number = int(round(float(value)))
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    return {
        "template_id": template_id,
        "page_name": str(occ.get("page_name") or ""),
        "layer_index": layer_index,
        "layer_path": str(occ.get("layer_path") or ""),
        "bbox": _bbox_dict(occ.get("bbox")),
        "smart_object_id": str(occ.get("smart_object_id") or ""),
        "doc_width": _dim(occ.get("doc_width")),
        "doc_height": _dim(occ.get("doc_height")),
    }


def save_smart_object_replacement(workspace_dir: str, brand_code: str, group_key: str,
                                  source_image_path: str, occurrences: list[dict]) -> dict:
    """Guarda una copia PNG normalizada y registra el grupo con rutas relativas."""
    workspace = os.path.abspath(str(workspace_dir))
    source = os.path.abspath(str(source_image_path or ""))
    if not os.path.isfile(source):
        return {"ok": False, "error": "imagen no encontrada: %s" % source_image_path}
    if os.path.splitext(source)[1].lower() not in _SUPPORTED_EXTS:
        return {"ok": False, "error": "extension no soportada: %s" % os.path.splitext(source)[1]}
    try:
        with Image.open(source) as image:
            image.load()
            normalized = image.convert("RGBA")
    except Exception as exc:
        return {"ok": False, "error": "imagen no legible: %s" % exc}
    brand = _safe_component(brand_code)
    dest = os.path.join(workspace, "so_replacements", brand, _group_filename(group_key))
    rel_path = "so_replacements/%s/%s" % (brand, os.path.basename(dest))
    cleaned = [_clean_occurrence(occ) for occ in (occurrences or [])
               if isinstance(occ, dict)]
    if not cleaned:
        return {"ok": False,
                "error": "El bloque no tiene ubicaciones para reemplazar."}
    try:
        # Serializa el ciclo read-modify-write del JSON: dos reemplazos
        # simultaneos (dos tarjetas) no pueden pisarse la entrada.
        with _STORE_LOCK:
            safety.assert_safe_write_path(dest, [workspace])
            _atomic_write_png(normalized, dest)
            json_path = _json_path(workspace, brand_code)
            payload = {}
            if os.path.isfile(json_path):
                try:
                    payload = _read_json_cached(json_path)
                except (OSError, ValueError):
                    payload = {}
            groups = payload.get("groups")
            if not isinstance(groups, dict):
                groups = {}
            groups[str(group_key)] = {"rel_path": rel_path, "occurrences": cleaned}
            _atomic_write_json(json_path, {"version": _JSON_VERSION, "groups": groups})
    except safety.SafetyViolationError as exc:
        return {"ok": False, "error": str(exc)}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "group_key": str(group_key), "rel_path": rel_path,
            "occurrences_count": len(cleaned)}


def restore_smart_object_replacement(workspace_dir: str, brand_code: str,
                                     group_key: str) -> dict:
    """Quita el grupo del JSON (atomico) y borra su PNG dentro del workspace."""
    workspace = os.path.abspath(str(workspace_dir))
    json_path = _json_path(workspace, brand_code)
    removed = False
    try:
        with _STORE_LOCK:
            entry = {}
            if os.path.isfile(json_path):
                data = _read_json_cached(json_path)
                groups = data.get("groups")
                if isinstance(groups, dict) and str(group_key) in groups:
                    entry = groups.pop(str(group_key)) or {}
                    _atomic_write_json(json_path, {"version": _JSON_VERSION, "groups": groups})
                    removed = True
            rel_path = str((entry or {}).get("rel_path") or "")
            if rel_path:
                image_path = os.path.join(workspace, rel_path.replace("/", os.sep))
                if os.path.isfile(image_path):
                    safety.assert_safe_delete_path(image_path, workspace)
                    os.remove(image_path)
                    removed = True
    except safety.SafetyViolationError as exc:
        return {"ok": False, "error": str(exc)}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "group_key": str(group_key), "removed": bool(removed)}


def load_page_so_replacements(workspace_dir: str | None, brand_code: str | None,
                              template_id: int, page_name: str) -> list[dict]:
    """Reemplazos de una pagina. Fast-path: si no hay JSON devuelve [] al instante."""
    if not workspace_dir or not brand_code:
        return []
    path = _json_path(os.path.abspath(str(workspace_dir)), str(brand_code))
    if not os.path.isfile(path):
        return []
    try:
        data = _read_json_cached(path)
    except (OSError, ValueError):
        return []
    groups = data.get("groups")
    if not isinstance(groups, dict):
        return []
    try:
        wanted_template = int(template_id)
    except (TypeError, ValueError):
        wanted_template = None
    workspace = os.path.abspath(str(workspace_dir))
    out = []
    for group_key, entry in groups.items():
        if not isinstance(entry, dict):
            continue
        rel_path = str(entry.get("rel_path") or "")
        if not rel_path:
            continue
        image_path = os.path.join(workspace, rel_path.replace("/", os.sep))
        if not os.path.isfile(image_path) or not safety.is_within(image_path, workspace):
            continue
        for occ in entry.get("occurrences") or []:
            if not isinstance(occ, dict):
                continue
            try:
                occ_template = int(occ.get("template_id"))
            except (TypeError, ValueError):
                occ_template = None
            if wanted_template is not None and occ_template != wanted_template:
                continue
            if not _same_page_label(occ.get("page_name"), page_name):
                continue
            out.append({
                "group_key": group_key,
                "image_path": image_path,
                "layer_index": occ.get("layer_index"),
                "layer_path": str(occ.get("layer_path") or ""),
                "bbox": occ.get("bbox") or {},
                "doc_width": occ.get("doc_width"),
                "doc_height": occ.get("doc_height"),
            })
    return out


# --------------------------------------------------------------------------- #
# Pintado en preview / exportacion                                            #
# --------------------------------------------------------------------------- #

def _scaled_rect(bbox: dict, canvas_width: float, canvas_height: float,
                 arr_width: int, arr_height: int) -> tuple[int, int, int, int] | None:
    try:
        left = float(bbox["left"])
        top = float(bbox["top"])
        right = float(bbox["right"])
        bottom = float(bbox["bottom"])
    except (KeyError, TypeError, ValueError):
        return None
    if canvas_width <= 0 or canvas_height <= 0:
        return None
    sx = arr_width / float(canvas_width)
    sy = arr_height / float(canvas_height)
    x0 = max(0, int(round(left * sx)))
    y0 = max(0, int(round(top * sy)))
    x1 = min(arr_width, int(round(right * sx)))
    y1 = min(arr_height, int(round(bottom * sy)))
    if x1 <= x0 or y1 <= y0:
        return None
    return (y0, y1, x0, x1)


def _sample_border(arr: np.ndarray, rect: tuple[int, int, int, int], pad: int = 2) -> np.ndarray:
    """Color de papel limpio alrededor del bbox (mediana del anillo exterior)."""
    y0, y1, x0, x1 = rect
    h, w = arr.shape[:2]
    bands = []
    ty0, ty1 = max(0, y0 - pad), max(0, y0)
    by0, by1 = min(h, y1), min(h, y1 + pad)
    lx0, lx1 = max(0, x0 - pad), max(0, x0)
    rx0, rx1 = min(w, x1), min(w, x1 + pad)
    if ty1 > ty0:
        bands.append(arr[ty0:ty1, max(0, x0 - pad):min(w, x1 + pad)])
    if by1 > by0:
        bands.append(arr[by0:by1, max(0, x0 - pad):min(w, x1 + pad)])
    if lx1 > lx0:
        bands.append(arr[y0:y1, lx0:lx1])
    if rx1 > rx0:
        bands.append(arr[y0:y1, rx0:rx1])
    samples = [band.reshape(-1, band.shape[2]) for band in bands if band.size]
    if not samples:
        fill = 0 if arr.shape[2] >= 4 else 255
        return np.full(arr.shape[2], fill, dtype=np.uint8)
    stacked = np.concatenate(samples, axis=0)
    return np.rint(np.median(stacked, axis=0)).astype(np.uint8)


def paste_smart_object_replacements(arr: np.ndarray, replacements: list[dict] | None,
                                    canvas_width: float | None = None,
                                    canvas_height: float | None = None,
                                    dst_icc: bytes | None = None) -> list[tuple]:
    """Pinta cada reemplazo dentro de su ``bbox`` (relacion de aspecto intacta).

    ``arr`` puede ser RGB ``(H,W,3)`` o CMYK ``(H,W,4)`` uint8. Devuelve los
    rectangulos ``(y0,y1,x0,x1)`` tocados. Un archivo corrupto o faltante se
    ignora sin romper el render y sin tocar un solo pixel fuera del bbox.

    ``canvas_width/height`` son el espacio del bbox cuando el reemplazo no trae
    ``doc_width/doc_height``. Los reemplazos guardados por deteccion SIEMPRE los
    traen (espacio del maestro a resolucion completa): el fondo compilado puede
    estar reducido y el bbox debe reescalarse contra el maestro, no contra el
    manifest.
    """
    if not replacements or arr is None or arr.ndim != 3:
        return []
    height, width = int(arr.shape[0]), int(arr.shape[1])
    cw = float(canvas_width or width)
    ch = float(canvas_height or height)
    is_cmyk = arr.shape[2] >= 4
    touched = []
    for rep in replacements:
        if not isinstance(rep, dict):
            continue
        try:
            src_w = float(rep.get("doc_width") or 0.0) or cw
            src_h = float(rep.get("doc_height") or 0.0) or ch
        except (TypeError, ValueError):
            src_w, src_h = cw, ch
        rect = _scaled_rect(rep.get("bbox") or {}, src_w, src_h, width, height)
        if rect is None:
            continue
        path = rep.get("image_path") or rep.get("path") or ""
        if not path or not os.path.isfile(str(path)):
            continue
        y0, y1, x0, x1 = rect
        box_w, box_h = x1 - x0, y1 - y0
        try:
            with Image.open(str(path)) as image:
                image.load()
                rgba = image.convert("RGBA")
                scale = min(box_w / float(max(1, rgba.width)),
                            box_h / float(max(1, rgba.height)))
                new_w = max(1, int(round(rgba.width * scale)))
                new_h = max(1, int(round(rgba.height * scale)))
                resized = rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)
                pixels = np.asarray(resized, dtype=np.uint8)
        except Exception:
            continue
        alpha = pixels[..., 3].astype(np.float32)[..., None] / 255.0
        rgb = pixels[..., :3]
        if is_cmyk:
            try:
                from .exporter import icc_profiles as IP
                cmyk_im, _name = IP.rgb_to_cmyk(Image.fromarray(rgb, mode="RGB"),
                                                src_icc=None, dst_icc=dst_icc)
                art = np.asarray(cmyk_im, dtype=np.uint8)
            except Exception:
                art = np.asarray(Image.fromarray(rgb, mode="RGB").convert("CMYK"),
                                 dtype=np.uint8)
            if art.ndim != 3 or art.shape[2] < 4:
                continue
            art = art[..., :4]
        else:
            art = rgb
        px = x0 + max(0, (box_w - new_w)) // 2
        py = y0 + max(0, (box_h - new_h)) // 2
        end_x = min(x1, px + art.shape[1])
        end_y = min(y1, py + art.shape[0])
        if end_x <= px or end_y <= py:
            continue
        # Transparencia o margenes: primero se pinta el papel limpio muestreado
        # alrededor del bbox para que no asome el arte viejo del bloque.
        if float(alpha.min()) < 1.0 or new_w < box_w or new_h < box_h:
            arr[y0:y1, x0:x1] = _sample_border(arr, rect)
        art = art[:end_y - py, :end_x - px]
        fade = alpha[:end_y - py, :end_x - px]
        target = arr[py:end_y, px:end_x].astype(np.float32)
        blended = target * (1.0 - fade) + art.astype(np.float32) * fade
        arr[py:end_y, px:end_x] = np.rint(np.clip(blended, 0, 255)).astype(np.uint8)
        touched.append(rect)
    return touched
