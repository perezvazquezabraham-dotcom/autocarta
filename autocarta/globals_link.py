"""Complementos enlazados globales y seguridad ante Smart Objects externos.

Un complemento recurrente (``Hazlo paquete``, ``Cambia tu cafe a lechero``, ...)
se detecta en multiples paginas y se edita una sola vez para todas ellas.
Si el complemento vive en un Smart Object enlazado externo cuyo archivo no
esta en esta PC, se marca ``editable=False`` y se bloquea su edicion.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from .db.repository import CatalogRepository
from .pricing import round_price, to_decimal

_ADDON_RE = re.compile(r"(hazlo\s+paquete|cambia\s+tu|\bagrega\b|\bextra\b|\bcomplemento\b)", re.I)
_PLUS_RE = re.compile(r"\+\s*\$")
_PRICE_TOKEN_RE = re.compile(r"\+?\s*\$\s*[\d.,]+")
_GLOBAL_MARK_RE = re.compile(r"\b(global|enlazad[oa]|complemento|linked)\b", re.I)
_GLOBAL_LABELS = {"global", "complemento", "linked", "enlazado", "paquete"}
_GLOBAL_NOTICE_RE = re.compile(
    r"\b(?:hazlo\s+paquete|paquete|incluyen\s+iva|iva|propina|"
    r"alimentos\s+crudos|precios\s+en|sujeto\s+a|gramaje|"
    r"bebidas\s+alcoholicas|abuso\s+en\s+el\s+consumo)\b",
    re.I,
)
_SO_KEYS = ("lnk2", "lnkE", "SoLd", "SoLE", "PlLd")
_EXTERNAL_KINDS = ("liFE", "liFA", "lnk2", "lnkE", "external")
_LINK_KEYS = ("linked_filename", "linked_rel_path", "linked_full_path", "linked_file")


def _norm(text) -> str:
    if not text:
        return ""
    value = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    value = _PRICE_TOKEN_RE.sub(" ", value)
    value = re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()
    return re.sub(r"\s+", " ", value)


def _display_name(raw) -> str:
    text = str(raw or "")
    text = re.sub(r"^\s*\+?\s*\$\s*[\d.,]+\s*", "", text)
    text = re.sub(r"\s*\+?\s*\$\s*[\d.,]+\s*$", "", text)
    return text.strip(" \t/-\u00b7") or str(raw or "").strip()


def _price_label(value) -> str:
    label = str(value or "default").strip().lower()
    return label or "default"


def _is_addon(name_norm: str, prefix: str = "", label: str = "default") -> bool:
    if not name_norm:
        return False
    if _PLUS_RE.search(str(prefix or "")):
        return True
    if _price_label(label) in _GLOBAL_LABELS:
        return True
    return bool(_ADDON_RE.search(name_norm))


def _is_marked_global(text) -> bool:
    return bool(_GLOBAL_MARK_RE.search(str(text or "")))


def _sorted_unique(values):
    return sorted({v for v in values if v is not None})


def _page_label_sort_key(label):
    text = str(label or "")
    match = re.search(r"\d+", text)
    if match:
        return (0, int(match.group()), _norm(text))
    return (1, 0, _norm(text))


def _candidate(name_norm, display_name, portion, label):
    return {
        "name_norm": name_norm,
        "display_name": display_name,
        "portion": portion,
        "price_label": label,
        "product_ids": set(),
        "product_price_ids": set(),
        "page_keys": set(),
        "page_labels": set(),
        "page_names": set(),
        "template_ids": set(),
        "slot_texts": set(),
        "slot_ids": set(),
        "occurrences": 0,
        "global_marked": False,
    }


def _looks_like_so(node: dict) -> bool:
    if any(k in node for k in _LINK_KEYS):
        return True
    if node.get("linked") is True or str(node.get("source", "")).lower() == "external":
        return True
    if str(node.get("kind", "")).lower() in _EXTERNAL_KINDS:
        return True
    if any(k in node for k in _SO_KEYS):
        return True
    so = node.get("smart_object")
    if isinstance(so, dict) and (so.get("linked_hint") or any(k in so for k in ("block", "id", "type", "lnk2", "lnkE"))):
        return True
    if isinstance(so, str) and so.strip():
        return True
    return False


def _collect_so_records(node, base_dir=None, depth=0):
    out = []
    if depth > 24:
        return out
    if isinstance(node, dict):
        if _looks_like_so(node):
            rec = dict(node)
            if base_dir and not rec.get("_base_dir"):
                rec["_base_dir"] = base_dir
            out.append(rec)
        for value in node.values():
            if isinstance(value, (dict, list)):
                out.extend(_collect_so_records(value, base_dir, depth + 1))
    elif isinstance(node, list):
        for value in node:
            out.extend(_collect_so_records(value, base_dir, depth + 1))
    return out


def _is_external(rec) -> bool:
    if rec.get("embedded") is True or rec.get("linked") is False:
        return False
    if rec.get("linked") is True or str(rec.get("source", "")).lower() == "external":
        return True
    if str(rec.get("kind", "")).lower() in _EXTERNAL_KINDS:
        return True
    if any(k in rec for k in _LINK_KEYS):
        return True
    if any(k in rec for k in ("lnk2", "lnkE")):
        return True
    so = rec.get("smart_object")
    if isinstance(so, dict):
        if so.get("linked") is True or str(so.get("source", "")).lower() == "external":
            return True
        if so.get("linked_hint"):
            return True
        if any(k in so for k in ("lnk2", "lnkE")):
            return True
    if isinstance(so, str) and so.strip():
        return True
    return False


def _so_filename(rec) -> str | None:
    so = rec.get("smart_object")
    if isinstance(so, str) and so.strip():
        return os.path.basename(so.strip().replace("\\", "/"))
    values = [rec.get(key) for key in ("linked_filename", "filename", "source_filename")]
    if isinstance(so, dict):
        values.extend(so.get(key) for key in ("linked_filename", "filename", "source_filename"))
    for key in ("lnk2", "lnkE", "SoLd", "SoLE", "PlLd"):
        block = rec.get(key)
        if isinstance(block, dict):
            values.extend(block.get(k) for k in ("filename", "fullPath", "relPath", "full_path", "rel_path"))
    for key in ("linked_file", "linked_rel_path", "linked_full_path"):
        value = rec.get(key)
        if isinstance(value, str) and value.strip():
            values.append(value.strip().replace("\\", "/"))
    for value in values:
        if isinstance(value, str) and value.strip():
            name = os.path.basename(value.strip().replace("\\", "/"))
            if name and name not in (".", ".."):
                return name
    return None


def _so_paths(rec):
    paths = []
    for key in ("linked_full_path", "linked_file", "linked_rel_path"):
        value = rec.get(key)
        if isinstance(value, str) and value.strip():
            paths.append(value.strip())
    so = rec.get("smart_object")
    if isinstance(so, dict):
        for key in ("linked_full_path", "linked_rel_path", "linked_file"):
            value = so.get(key)
            if isinstance(value, str) and value.strip():
                paths.append(value.strip())
    for key in ("lnk2", "lnkE", "SoLd", "SoLE", "PlLd"):
        block = rec.get(key)
        if isinstance(block, dict):
            for sub in ("fullPath", "relPath", "full_path", "rel_path"):
                value = block.get(sub)
                if isinstance(value, str) and value.strip():
                    paths.append(value.strip())
    return paths


def _matches_targets(rec, targets) -> bool:
    names = [rec.get(k) for k in ("layer_name", "name", "layer_path", "path", "display_name",
                                  "group_key", "description", "linked_filename", "filename")]
    so = rec.get("smart_object")
    if isinstance(so, dict):
        names.append(so.get("name"))
        names.append(so.get("layer_name"))
    name_norms = {_norm(v) for v in names if v}
    for name in name_norms:
        if not name:
            continue
        for target in targets:
            if not target:
                continue
            if target == name or target in name or name in target:
                return True
            a, b = set(target.split()), set(name.split())
            if a and b and len(a & b) / len(a | b) >= 0.6:
                return True
    return False


def _search_dirs(compiled_root, meta_dirs, db_path) -> list[str]:
    dirs = []
    for value in [compiled_root] + list(meta_dirs or ()):
        if value and os.path.isdir(str(value)):
            dirs.append(os.path.abspath(str(value)))
    if db_path and db_path != ":memory:":
        parent = os.path.dirname(os.path.abspath(str(db_path)))
        if parent:
            dirs.append(parent)
    return list(dict.fromkeys(dirs))


def _file_url_to_path(value: str) -> str:
    """Convierte URIs ``file:///...`` de Photoshop a ruta local y decodifica ``%20``."""
    text = str(value or "").strip()
    if not text.lower().startswith("file:"):
        return text
    from urllib.parse import unquote, urlsplit
    parsed = urlsplit(text)
    path = unquote(parsed.path or "")
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        path = "//" + parsed.netloc + path
    if os.name == "nt" and re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return path.replace("/", os.sep)


def _linked_exists(rec, dirs) -> bool:
    filename = _so_filename(rec)
    declared = [_file_url_to_path(value) for value in _so_paths(rec)]
    for value in declared:
        if os.path.isfile(value):
            return True
    for base in dirs:
        for value in declared:
            candidate = value if os.path.isabs(value) else os.path.join(base, value)
            if os.path.isfile(candidate):
                return True
        if filename:
            for depth in range(3):
                pattern = os.path.join(base, *(["*"] * depth), filename)
                for candidate in glob.glob(pattern):
                    if os.path.isfile(candidate):
                        return True
    return False


def _classify_link(candidate, group_key, meta_dirs, db_path, compiled_root, layer_records):
    records = []
    if layer_records:
        if isinstance(layer_records, dict):
            for key in ("smart_objects", "linked_files", "layers", "layer_records"):
                value = layer_records.get(key)
                if isinstance(value, list):
                    records.extend(_collect_so_records(value, compiled_root))
            records.extend(_collect_so_records(layer_records, compiled_root))
        elif isinstance(layer_records, list):
            records.extend(_collect_so_records(layer_records, compiled_root))
    manifest_dirs = list(dict.fromkeys(
        os.path.abspath(str(value)) for value in meta_dirs or ()
        if value and os.path.isdir(str(value))))
    for base in manifest_dirs:
        path = os.path.join(base, "manifest.json")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
        except (OSError, ValueError):
            continue
        records.extend(_collect_so_records(manifest, base))
    dirs = _search_dirs(compiled_root, meta_dirs, db_path)
    targets = {candidate["name_norm"], _norm(candidate["display_name"]), _norm(group_key)}
    targets |= {_norm(text) for text in candidate["slot_texts"]}
    targets.discard("")
    matched = [rec for rec in records if _matches_targets(rec, targets)]
    if not matched:
        return "editable_linked_text", True, None
    external = [rec for rec in matched if _is_external(rec)]
    if not external:
        return "editable_linked_text", True, None
    missing = []
    for rec in external:
        if _linked_exists(rec, dirs):
            continue
        filename = _so_filename(rec) or "<desconocido>"
        if filename not in missing:
            missing.append(filename)
    if missing:
        return ("external_smart_object_missing", False,
                "Archivo enlazado externo no encontrado en esta PC: %s" % missing[0])
    return "external_smart_object_present", True, None


def _change_type(old, new) -> str:
    try:
        before = Decimal(str(old)) if old is not None else None
        after = Decimal(str(new)) if new is not None else None
    except Exception:
        return "unchanged"
    if before is None or after is None:
        return "unchanged"
    if after > before:
        return "increased"
    if after < before:
        return "decreased"
    return "unchanged"


def detect_global_texts(db_path: str, brand_code: str, category_code: str,
                        menu_type: str | None = None,
                        compiled_root: str | None = None) -> dict:
    """Detecta textos repetidos o legales en capas activas de los maestros."""
    result = {"ok": False, "groups": []}
    try:
        repo = CatalogRepository.open_readonly(str(db_path))
    except Exception as exc:
        result["error"] = str(exc)
        return result

    try:
        from autocarta.blueprint.visibility import is_layer_active_in_page
        from autocarta.inspector import tiff_psd_inspector as inspector
        from autocarta import workspace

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
        variant = conn.execute(
            "SELECT id FROM variants WHERE brand_id=?"
            " AND (code=? COLLATE NOCASE OR lower(name)=lower(?)) LIMIT 1",
            (brand_id, category_code, category_code),
        ).fetchone()
        variant_id = int(variant["id"]) if variant else None
        brand_uses_variants = conn.execute(
            "SELECT 1 FROM templates WHERE brand_id=? AND variant_id IS NOT NULL LIMIT 1",
            (brand_id,),
        ).fetchone() is not None
        if brand_uses_variants and variant_id is None:
            result["error"] = "variante no encontrada: %s" % category_code
            return result

        template_sql = "SELECT * FROM templates WHERE brand_id=?"
        params: list = [brand_id]
        if menu_type:
            template_sql += " AND menu_type=?"
            params.append(menu_type)
        if brand_uses_variants:
            template_sql += " AND variant_id=?"
            params.append(variant_id)
        else:
            template_sql += " AND variant_id IS NULL"
        template_sql += " ORDER BY id"
        templates = conn.execute(template_sql, params).fetchall()

        db_path = os.path.abspath(str(db_path))
        db_dir = os.path.dirname(db_path)
        workspace_dir = (os.path.dirname(db_dir)
                         if os.path.basename(db_dir).lower() == "data" else db_dir)
        compiled_dir = os.path.abspath(str(compiled_root)) if compiled_root else os.path.join(
            workspace_dir, "compiled")
        masters_root = ""
        config_path = os.path.join(workspace_dir, "config.json")
        if os.path.isfile(config_path):
            try:
                with open(config_path, "r", encoding="utf-8") as handle:
                    config = json.load(handle)
                if isinstance(config, dict):
                    masters_root = str(config.get("masters_root") or "").strip()
            except (OSError, ValueError):
                pass
        if masters_root and not os.path.isabs(masters_root):
            masters_root = os.path.join(workspace_dir, masters_root)

        def existing_file(values) -> str | None:
            for value in values:
                if not value:
                    continue
                candidate = os.path.abspath(os.path.expanduser(str(value)))
                if (os.path.isfile(candidate)
                        and os.path.splitext(candidate)[1].lower() in (
                            ".tif", ".tiff", ".psd", ".psb")):
                    return candidate
            return None

        def relative_values(value, bases) -> list[str]:
            if not value:
                return []
            raw = str(value).strip()
            if not raw:
                return []
            if os.path.isabs(raw):
                return [raw]
            return [os.path.join(base, raw) for base in bases if base]

        def source_for_template(row) -> str | None:
            lookup_row = dict(row)
            lookup_row["file_path"] = ""
            resolved = workspace.resolve_template_path(lookup_row, masters_root or None)
            direct = existing_file([resolved.get("path")])
            if direct:
                return direct
            try:
                meta = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            bases = [db_dir, workspace_dir, masters_root, compiled_dir]
            values = []
            values.extend(relative_values(row["file_path"], bases))
            values.extend(relative_values(
                row["rel_path"], [masters_root, workspace_dir, db_dir, compiled_dir]))
            values.extend(relative_values(
                row["file_name"], [masters_root, workspace_dir, db_dir, compiled_dir]))
            values.extend(relative_values(meta.get("source_path"), bases))
            values.extend(relative_values(meta.get("source"), bases))
            direct = existing_file(values)
            if direct:
                return direct

            manifest_candidates = relative_values(
                meta.get("compiled_manifest"), [compiled_dir, db_dir, workspace_dir])
            manifest_path = None
            for candidate in manifest_candidates:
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
            if not isinstance(manifest, dict):
                return None
            template_meta = manifest.get("template") or {}
            source_values = [manifest.get("source")]
            if isinstance(template_meta, dict):
                source_values.append(template_meta.get("file_path"))
            manifest_dir = os.path.dirname(manifest_path)
            values = []
            for value in source_values:
                values.extend(relative_values(value, [manifest_dir, compiled_dir,
                                                       workspace_dir, db_dir]))
            return existing_file(values)

        def page_name(layer: dict) -> str:
            parts = [part.strip() for part in str(layer.get("path") or "").split(" / ")
                     if part.strip()]
            for part in parts:
                if re.match(r"^pag\s*\d+", part, re.I):
                    return part
            return parts[0] if parts else "(sin pagina)"

        template_sources = []
        for row in templates:
            source = source_for_template(row)
            if source:
                template_sources.append((row, source))
        paths = list(dict.fromkeys(source for _, source in template_sources))

        def inspect_source(source):
            try:
                try:
                    return inspector.inspect_file(source, include_linked=False)
                except TypeError:
                    # Compatibilidad con inspectores sustitutos de una sola ruta.
                    return inspector.inspect_file(source)
            except Exception:
                return {}

        inspected_cache = {}
        if len(paths) > 1:
            with ThreadPoolExecutor(max_workers=min(6, len(paths))) as pool:
                inspected_cache = dict(zip(paths, pool.map(inspect_source, paths)))
        elif paths:
            inspected_cache[paths[0]] = inspect_source(paths[0])

        grouped = {}
        for row, source in template_sources:
            inspected = inspected_cache[source] or {}
            inspected_groups = inspected.get("groups") or []
            layers = inspected.get("text_layers") or [
                layer for layer in inspected.get("layers") or [] if layer.get("text")]
            for fallback, layer in enumerate(layers):
                if not isinstance(layer, dict) or not is_layer_active_in_page(
                        layer, inspected_groups):
                    continue
                text_data = layer.get("text")
                raw = text_data.get("text") if isinstance(text_data, dict) else text_data
                raw = str(raw or "")
                if not raw.strip():
                    continue
                name = _norm(raw)
                if not name or not re.search(r"[a-z]", name):
                    continue
                words = name.split()
                if len(words) == 1 and len(name) < 10:
                    continue
                page = page_name(layer)
                group = grouped.setdefault(name, {
                    "name": name,
                    "text": raw,
                    "pages": set(),
                    "occurrences": [],
                })
                group["pages"].add(page)
                group["occurrences"].append({
                    "template_id": int(row["id"]),
                    "page_name": page,
                    "layer_index": layer.get("index", fallback),
                    "layer_path": str(layer.get("path") or ""),
                    "start": 0,
                    "end": len(raw),
                    "old": raw,
                })

        groups = []
        for group in grouped.values():
            pages = sorted(group["pages"], key=_page_label_sort_key)
            notice = bool(_GLOBAL_NOTICE_RE.search(group["name"]))
            if len(pages) < 2 and not notice:
                continue
            raw = group["text"]
            promo = bool(re.search(r"\b(?:paquete|hazlo)\b", group["name"])
                         or _PLUS_RE.search(raw))
            groups.append({
                "group_key": hashlib.sha256(group["name"].encode("utf-8")).hexdigest()[:12],
                "text": raw,
                "preview": re.sub(r"\s+", " ", raw).strip(),
                "category": "promo" if promo else ("legal" if notice else "repetido"),
                "page_count": len(pages),
                "pages": pages,
                "occurrences": group["occurrences"],
            })
        groups.sort(key=lambda item: (
            _page_label_sort_key(item["pages"][0]), item["preview"].casefold()))
        result.update(ok=True, groups=groups)
    finally:
        repo.close()
    return result


def detect_global_complements(db_path, brand_code, category_code, menu_type=None,
                              compiled_root=None, layer_records=None) -> dict:
    """Detecta complementos recurrentes y su estado de enlace externo (solo lectura)."""
    result = {"ok": False, "groups": [], "excluded_product_ids": [],
              "excluded_product_price_ids": []}
    try:
        repo = CatalogRepository.open_readonly(str(db_path))
    except Exception as exc:
        result["error"] = str(exc)
        return result
    try:
        conn = repo.conn
        brand = conn.execute("SELECT id FROM brands WHERE code=?", (brand_code,)).fetchone()
        if brand is None:
            result["error"] = "marca no encontrada: %s" % brand_code
            return result
        brand_id = brand["id"]
        variant = conn.execute(
            "SELECT id, code, name FROM variants WHERE brand_id=?"
            " AND (code=? OR lower(name)=lower(?))",
            (brand_id, category_code, category_code)).fetchone()
        variant_id = variant["id"] if variant else None
        brand_uses_variants = conn.execute(
            "SELECT 1 FROM templates WHERE brand_id=? AND variant_id IS NOT NULL LIMIT 1",
            (brand_id,)).fetchone() is not None
        product_sql = "SELECT * FROM products WHERE brand_id=?"
        product_params = [brand_id]
        if menu_type:
            product_sql += " AND menu_type=?"
            product_params.append(menu_type)
        products = conn.execute(product_sql, product_params).fetchall()
        price_sql = ("SELECT pp.* FROM product_prices pp"
                     " JOIN products p ON p.id=pp.product_id WHERE p.brand_id=?")
        price_params = [brand_id]
        if menu_type:
            price_sql += " AND p.menu_type=?"
            price_params.append(menu_type)
        prices = conn.execute(price_sql, price_params).fetchall()
        prices_by_product = {}
        for row in prices:
            prices_by_product.setdefault(row["product_id"], []).append(row)
        prices_by_id = {row["id"]: row for row in prices}
        slot_sql = ("SELECT s.*, t.name AS template_name FROM blueprint_slots s"
                    " JOIN templates t ON t.id=s.template_id WHERE t.brand_id=?")
        slot_params = [brand_id]
        if menu_type:
            slot_sql += " AND t.menu_type=?"
            slot_params.append(menu_type)
        if variant_id is not None:
            if brand_uses_variants:
                slot_sql += " AND t.variant_id=?"
                slot_params.append(variant_id)
            else:
                slot_sql += " AND t.variant_id IS NULL"
        slots = conn.execute(slot_sql, slot_params).fetchall()
        slots_by_product = {}
        for slot in slots:
            if slot["product_id"]:
                slots_by_product.setdefault(slot["product_id"], []).append(slot)
        slot_norm_index = {}
        for slot in slots:
            key = _norm(slot["matched_dish_text"])
            if key:
                slot_norm_index.setdefault(key, []).append(slot)
        candidates = {}

        def page_info(slot):
            key = (slot["template_id"], slot["page_name"])
            name = slot["template_name"] or ("plantilla %s" % slot["template_id"])
            label = "%s: %s" % (name, slot["page_name"] or "(sin pagina)")
            return key, label

        def register(slot, cand):
            if slot["id"] in cand["slot_ids"]:
                return
            cand["slot_ids"].add(slot["id"])
            key, label = page_info(slot)
            cand["page_keys"].add(key)
            cand["page_labels"].add(label)
            if slot["page_name"]:
                cand["page_names"].add(slot["page_name"])
            cand["template_ids"].add(slot["template_id"])
            for value in (slot["matched_dish_text"], slot["layer_name"], slot["original_token"]):
                if value:
                    cand["slot_texts"].add(str(value))
            cand["occurrences"] += 1

        for product in products:
            labels = {_price_label(row["price_label"]) for row in prices_by_product.get(product["id"], ())}
            label = sorted(labels)[0] if labels else "default"
            named = product["display_name"] or product["canonical_name"]
            name = _norm(named)
            marked = _is_marked_global(product["notes"])
            if not (name and (_is_addon(name, label=label) or marked)):
                continue
            key = (name, label)
            cand = candidates.setdefault(
                key, _candidate(name, _display_name(named), product["portion"], label))
            cand["global_marked"] |= marked
            cand["product_ids"].add(product["id"])
            for row in prices_by_product.get(product["id"], ()):
                if variant_id is None or row["variant_id"] == variant_id:
                    cand["product_price_ids"].add(row["id"])
            for slot in slots_by_product.get(product["id"], ()):
                register(slot, cand)
            for slot in slot_norm_index.get(name, ()):
                if not slot["product_id"]:
                    register(slot, cand)

        for slot in slots:
            raw = slot["matched_dish_text"] or slot["layer_name"] or slot["original_token"]
            name = _norm(raw)
            label = _price_label(slot["price_label"])
            if not _is_addon(name, slot["prefix"] or "", label):
                continue
            key = (name, label)
            cand = candidates.setdefault(
                key, _candidate(name, _display_name(raw), None, label))
            register(slot, cand)
            cand["global_marked"] |= _is_marked_global(slot["candidates_json"])
            if slot["product_id"]:
                cand["product_ids"].add(slot["product_id"])

        template_sql = ("SELECT id, variant_id, metadata_json FROM templates"
                        " WHERE brand_id=?")
        template_params = [brand_id]
        if menu_type:
            template_sql += " AND menu_type=?"
            template_params.append(menu_type)
        if variant_id is not None:
            if brand_uses_variants:
                template_sql += " AND variant_id=?"
                template_params.append(variant_id)
            else:
                template_sql += " AND variant_id IS NULL"
        template_rows = conn.execute(template_sql, template_params).fetchall()
        allowed_template_ids = {int(row["id"]) for row in template_rows}
        meta_dirs = []
        db_dir = (os.path.dirname(os.path.abspath(str(db_path)))
                  if db_path and db_path != ":memory:" else "")
        for row in template_rows:
            try:
                meta = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            raw = meta.get("compiled_manifest")
            if not isinstance(raw, str) or not raw.strip():
                continue
            path_candidates = [raw] if os.path.isabs(raw) else [
                os.path.join(compiled_root, raw) if compiled_root else raw,
                os.path.join(db_dir, raw) if db_dir else raw,
            ]
            resolved = next((os.path.abspath(c) for c in path_candidates
                             if os.path.isfile(c) or os.path.isdir(c)), None)
            if resolved:
                meta_dirs.append(resolved if os.path.isdir(resolved)
                                 else os.path.dirname(resolved))
        if compiled_root and os.path.isdir(str(compiled_root)):
            for root, _dirs, files in os.walk(str(compiled_root)):
                if "manifest.json" not in files:
                    continue
                try:
                    with open(os.path.join(root, "manifest.json"), "r", encoding="utf-8") as handle:
                        manifest = json.load(handle)
                except (OSError, ValueError):
                    continue
                try:
                    manifest_template_id = int((manifest.get("template") or {}).get("id"))
                except (TypeError, ValueError):
                    continue
                if manifest_template_id in allowed_template_ids:
                    meta_dirs.append(os.path.abspath(root))
        meta_dirs = list(dict.fromkeys(meta_dirs))

        groups = []
        excluded_products = set()
        excluded_prices = set()
        for (name, label), cand in sorted(candidates.items()):
            page_labels = sorted(cand["page_names"], key=_page_label_sort_key)
            page_count = len(page_labels)
            if not (page_count >= 2 or cand["occurrences"] >= 2 or cand["global_marked"]):
                continue
            product_ids = _sorted_unique(cand["product_ids"])
            price_ids = _sorted_unique(cand["product_price_ids"])
            excluded_products.update(product_ids)
            excluded_prices.update(price_ids)
            first_price = prices_by_id.get(price_ids[0]) if price_ids else None
            group_key = "%s|%s" % (name, label)
            link_status, editable, warning = _classify_link(
                cand, group_key, meta_dirs, str(db_path), compiled_root, layer_records)
            groups.append({
                "group_key": group_key,
                "display_name": cand["display_name"],
                "portion": cand["portion"],
                "current_price": first_price["current_price"] if first_price else None,
                "active_price": first_price["final_price"] if first_price else None,
                "pages": _sorted_unique(cand["page_labels"]),
                "page_labels": page_labels,
                "page_count": page_count,
                "variant_code": variant["code"] if variant else None,
                "product_ids": product_ids,
                "product_price_ids": price_ids,
                "link_status": link_status,
                "editable": editable,
                "warning": warning,
            })
        result.update(ok=True, groups=groups,
                      excluded_product_ids=_sorted_unique(excluded_products),
                      excluded_product_price_ids=_sorted_unique(excluded_prices))
    finally:
        repo.close()
    return result


def update_global_complement_price(db_path, group_key, brand_code, category_code, new_price,
                                   menu_type=None, rounding_rule="none", compiled_root=None,
                                   layer_records=None) -> dict:
    """Actualiza todas las paginas de un complemento enlazado en un solo batch."""
    result = {"ok": False, "batch_id": None, "group_key": group_key, "updated_count": 0,
              "pages_affected": [], "old_prices": {}, "new_price": None, "editable": None}
    detected = detect_global_complements(db_path, brand_code, category_code, menu_type,
                                        compiled_root, layer_records)
    if not detected.get("ok"):
        result["error"] = detected.get("error", "no se pudo inspeccionar el catalogo")
        return result
    group = next((g for g in detected["groups"] if g["group_key"] == group_key), None)
    if group is None:
        result["reason"] = "grupo no encontrado"
        return result
    result["editable"] = group["editable"]
    if not group["editable"]:
        result["reason"] = "complemento enlazado externo no editable"
        result["warning"] = group["warning"]
        result["link_status"] = group["link_status"]
        return result
    price_ids = group["product_price_ids"]
    if not price_ids:
        result["reason"] = "sin precios vinculados en el catalogo"
        return result
    try:
        final = round_price(to_decimal(new_price), rounding_rule)
    except Exception as exc:
        result["error"] = str(exc)
        return result
    repo = CatalogRepository(str(db_path))
    try:
        conn = repo.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            batch_id = repo.create_batch(
                "global_complement",
                "Complemento enlazado: %s" % group["display_name"],
                {"group_key": group_key, "brand_code": brand_code,
                 "category_code": category_code, "menu_type": menu_type,
                 "rounding_rule": rounding_rule, "requested_price": str(final)})
            old_prices = {}
            for price_id in price_ids:
                row = conn.execute("SELECT * FROM product_prices WHERE id=?", (price_id,)).fetchone()
                if row is None:
                    continue
                before = dict(row)
                old_prices[str(price_id)] = before["final_price"]
                repo.update_price(price_id, final_price=final)
                after = dict(conn.execute(
                    "SELECT * FROM product_prices WHERE id=?", (price_id,)).fetchone())
                repo.record_history(batch_id, price_id, before, after,
                                    _change_type(before["final_price"], str(final)))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        repo.close()
    result.update(ok=True, batch_id=batch_id, updated_count=len(old_prices),
                  pages_affected=group["pages"], old_prices=old_prices, new_price=str(final))
    return result
