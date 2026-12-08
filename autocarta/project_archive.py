"""Archivos portátiles de proyecto ``.autocarta``.

Un ``.autocarta`` es un ZIP estándar con ``project.json`` (esquema
``autocarta_project_v1``) y una carpeta ``compiled/`` con los manifests y fondos
de las plantillas de una sola marca. Ningún artefacto contiene rutas absolutas
de la máquina: ``templates.file_path`` se guarda como basename y
``compiled_manifest`` como ruta relativa al propio archivo.

La exportación es de solo lectura sobre la BD de origen y atómica en disco;
la importación crea una marca NUEVA con IDs remapeados en una sola transacción
``BEGIN IMMEDIATE`` (nunca sobrescribe una marca existente por defecto).
"""
from __future__ import annotations

import json
import ntpath
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile

from .db.schema import init_db
from .links_model import ensure_links_table

FORMAT = "autocarta_project_v1"
EXTENSION = ".autocarta"
DRIVE_PATH_RE = re.compile(r"(?:^|[\\/])[A-Za-z]:")
_PATH_TOKEN_RE = re.compile(
    r"[A-Za-z]:[\\/](?:[^\\/:*?\"<>|\r\n]+[\\/])*[^\\/:*?\"<>|\r\n]*")
_IMAGE_EXTS = (".tif", ".tiff", ".jpg", ".jpeg", ".png")
_MAX_HISTORY_PER_PRICE = 20

_LINKS_TABLE = "price_link_groups"


class ArchiveError(ValueError):
    """Archivo ``.autocarta`` inválido, inseguro o incompleto."""


def _basename(path) -> str:
    return ntpath.basename(str(path or ""))


def _scrub_string(text: str) -> str:
    return _PATH_TOKEN_RE.sub(lambda m: _basename(m.group(0)), text)


def _scrub(obj):
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_scrub(v) for v in obj]
    if isinstance(obj, str):
        # Columnas como metadata_json/before_state/after_state llegan aquí
        # como texto JSON. Escanearlas con regex rompía los escapes de barras
        # invertidas de rutas absolutas e invalidaba el JSON al importar;
        # se parsean y se vuelven a serializar.
        stripped = obj.lstrip()
        if stripped[:1] in ("{", "["):
            try:
                parsed = json.loads(obj)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                return _dump(_scrub(parsed))
        return _scrub_string(obj)
    return obj


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _as_dict(value) -> dict:
    if isinstance(value, dict):
        return dict(value)
    try:
        parsed = json.loads(value or "{}")
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _connect_readonly(db_path) -> sqlite3.Connection:
    uri = "file:%s?mode=ro" % str(db_path).replace("\\", "/")
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _rows(conn, sql: str, params=()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params)]


def _one(conn, sql: str, params=()) -> dict | None:
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row is not None else None


def _table_names(conn) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}


def _placeholders(values) -> str:
    return ",".join("?" for _ in values)


def _slug_dir(name) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(name or "")).strip("_").lower() or "import"


def _inside_root(path, root) -> bool:
    try:
        real = os.path.normcase(os.path.realpath(str(path)))
        base = os.path.normcase(os.path.realpath(str(root)))
        return bool(real) and real != base and os.path.commonpath([real, base]) == base
    except (OSError, ValueError):
        return False


def _manifest_dir(raw, compiled_root) -> str | None:
    """Carpeta real del paquete compilado referido por ``compiled_manifest``."""
    raw = str(raw or "").strip()
    if not raw or not compiled_root:
        return None
    base = raw if os.path.isabs(raw) else os.path.join(str(compiled_root), raw)
    return os.path.dirname(os.path.abspath(base))


def _remove_stale_compiled(compiled_root, old_dirs, rel_map) -> int:
    """Borra paquetes de la marca sobrescrita que el archivo no repuso."""
    root = os.path.abspath(str(compiled_root)) if compiled_root else ""
    if not root or not old_dirs:
        return 0
    new_dirs = {
        os.path.normcase(os.path.realpath(os.path.join(root, os.path.dirname(rel))))
        for rel in (rel_map or {}).values()
    }
    removed = 0
    for old in sorted(old_dirs, key=len):
        if not old or not os.path.isdir(old) or not _inside_root(old, root):
            continue
        real = os.path.normcase(os.path.realpath(old))
        if real in new_dirs or any(new.startswith(real + os.sep) for new in new_dirs):
            continue
        shutil.rmtree(old, ignore_errors=True)
        if not os.path.isdir(old):
            removed += 1
    return removed


def _manifest_template_id(manifest) -> int | None:
    if not isinstance(manifest, dict):
        return None
    tpl = manifest.get("template")
    raw = manifest.get("template_id")
    if raw is None and isinstance(tpl, dict):
        raw = tpl.get("id")
    try:
        return int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _latest_history(conn, price_ids) -> list[dict]:
    if not price_ids:
        return []
    sql = ("SELECT * FROM price_history WHERE product_price_id IN (%s) "
           "ORDER BY id DESC" % _placeholders(price_ids))
    counts: dict[int, int] = {}
    out = []
    for row in _rows(conn, sql, price_ids):
        pid = row["product_price_id"]
        if counts.get(pid, 0) >= _MAX_HISTORY_PER_PRICE:
            continue
        counts[pid] = counts.get(pid, 0) + 1
        out.append(row)
    out.reverse()
    return out


def _read_manifest(path) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _collect_compiled_packages(compiled_root, templates) -> list[dict]:
    """Empareja cada plantilla con su paquete compilado (manifest.json)."""
    root = os.path.abspath(str(compiled_root)) if compiled_root else ""
    index: dict[str, tuple[str, dict]] = {}
    if root and os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            path = os.path.join(root, name, "manifest.json")
            data = _read_manifest(path)
            if data is not None:
                index[name] = (os.path.dirname(path), data)
    by_id = {}
    for name, (_dir, data) in index.items():
        tid = _manifest_template_id(data)
        if tid is not None:
            by_id.setdefault(tid, name)

    packages = []
    seen_dirs = set()
    used_arc_names = set()

    def _unique_arc_name(raw_name: str) -> str:
        base = re.sub(r"[^A-Za-z0-9_-]+", "_", str(raw_name or "")).strip("_") or "tpl"
        cand, idx = base, 2
        while cand in used_arc_names:
            cand = "%s_%d" % (base, idx)
            idx += 1
        used_arc_names.add(cand)
        return cand

    for tpl in templates:
        meta = _as_dict(tpl.get("metadata_json"))
        hint = str(meta.get("compiled_manifest") or "").strip()
        src_dir = None
        preferred_name = None
        if hint and root:
            hint_norm = hint.replace("/", os.sep).replace("\\", os.sep)
            direct_candidates = [hint_norm] if os.path.isabs(hint_norm) else [
                os.path.join(root, hint_norm),
                os.path.join(root, hint_norm, "manifest.json"),
            ]
            for cand in direct_candidates:
                if os.path.isfile(cand) and _read_manifest(cand) is not None:
                    src_dir = os.path.abspath(os.path.dirname(cand))
                    preferred_name = os.path.basename(src_dir)
                    break
        if src_dir is None and hint:
            candidate = ntpath.basename(ntpath.dirname(hint.replace("/", "\\")))
            if candidate not in index:
                candidate = ntpath.basename(hint.replace("/", "\\"))
            if candidate in index:
                src_dir = os.path.abspath(index[candidate][0])
                preferred_name = candidate
        if src_dir is None:
            fallback = by_id.get(tpl.get("id"))
            if fallback and fallback in index:
                src_dir = os.path.abspath(index[fallback][0])
                preferred_name = fallback
        if src_dir and src_dir not in seen_dirs:
            seen_dirs.add(src_dir)
            packages.append({"dir": _unique_arc_name(preferred_name or str(tpl["id"])),
                             "template_id": tpl["id"],
                             "src": src_dir})
    packages.sort(key=lambda p: p["dir"])
    return packages


def _background_names(manifest) -> set[str]:
    names = set()
    for page in (manifest.get("pages") or []) if isinstance(manifest, dict) else []:
        if not isinstance(page, dict):
            continue
        for key in ("background", "background_path", "background_name"):
            value = page.get(key)
            if value:
                names.add(_basename(value))
    return {n for n in names if n}


def _clean_manifest(manifest) -> dict:
    clean = _scrub(dict(manifest))
    source = clean.pop("source", None)
    if source and not clean.get("source_name"):
        clean["source_name"] = _basename(source)
    clean.pop("compiled_dir", None)
    tpl = clean.get("template")
    if isinstance(tpl, dict):
        tpl = dict(tpl)
        file_path = tpl.pop("file_path", None)
        if file_path and not tpl.get("file_name"):
            tpl["file_name"] = _basename(file_path)
        clean["template"] = tpl
    pages = []
    for page in clean.get("pages") or []:
        if not isinstance(page, dict):
            continue
        page = dict(page)
        background_path = page.pop("background_path", None)
        background = page.get("background") or _basename(background_path or "")
        if background:
            page["background"] = _basename(background)
        pages.append(page)
    if pages:
        clean["pages"] = pages
    return clean


def export_project_archive(db_path: str, compiled_root: str, brand_code: str,
                           dest_path: str) -> dict:
    """Exporta una marca a ``dest_path`` (se añade ``.autocarta`` si falta)."""
    final_path = str(dest_path)
    if not final_path.lower().endswith(EXTENSION):
        final_path += EXTENSION

    conn = _connect_readonly(db_path)
    try:
        brand = _one(conn, "SELECT * FROM brands WHERE LOWER(code)=LOWER(?)",
                     (str(brand_code),))
        if brand is None:
            raise ArchiveError("Marca no encontrada: %s" % brand_code)
        bid = brand["id"]
        variants = _rows(conn, "SELECT * FROM variants WHERE brand_id=? ORDER BY id", (bid,))
        vids = [r["id"] for r in variants]
        menus = (_rows(conn, "SELECT * FROM menus WHERE variant_id IN (%s) ORDER BY id"
                       % _placeholders(vids), vids) if vids else [])
        templates = _rows(conn, "SELECT * FROM templates WHERE brand_id=? ORDER BY id", (bid,))
        tids = [r["id"] for r in templates]
        products = _rows(conn, "SELECT * FROM products WHERE brand_id=? ORDER BY id", (bid,))
        pids = [r["id"] for r in products]
        prices = (_rows(conn, "SELECT * FROM product_prices WHERE product_id IN (%s) "
                        "ORDER BY id" % _placeholders(pids), pids) if pids else [])
        price_ids = [r["id"] for r in prices]
        bindings = (_rows(conn, "SELECT * FROM price_bindings WHERE template_id IN (%s) "
                          "ORDER BY id" % _placeholders(tids), tids) if tids else [])
        slots = (_rows(conn, "SELECT * FROM blueprint_slots WHERE template_id IN (%s) "
                       "ORDER BY id" % _placeholders(tids), tids) if tids else [])
        tables = _table_names(conn)
        links = (_rows(conn, "SELECT * FROM %s WHERE template_id IN (%s) ORDER BY group_id"
                       % (_LINKS_TABLE, _placeholders(tids)), tids)
                 if tids and _LINKS_TABLE in tables else [])
        history = _latest_history(conn, price_ids)
        batch_ids = sorted({r["batch_id"] for r in history if r.get("batch_id") is not None})
        batches = (_rows(conn, "SELECT * FROM change_batches WHERE id IN (%s) ORDER BY id"
                         % _placeholders(batch_ids), batch_ids) if batch_ids else [])

        packages = _collect_compiled_packages(compiled_root, templates)
        by_template = {p["template_id"]: p for p in packages}
        for tpl in templates:
            tpl["file_path"] = _basename(tpl.get("file_path"))
            meta = _as_dict(tpl.get("metadata_json"))
            meta.pop("compiled_manifest", None)
            pkg = by_template.get(tpl["id"])
            if pkg:
                meta["compiled_manifest"] = "compiled/%s/manifest.json" % pkg["dir"]
            tpl["metadata_json"] = _dump(_scrub(meta))

        project = {
            "format": FORMAT,
            "source_brand_code": brand["code"],
            "brand": brand,
            "variants": variants,
            "menus": menus,
            "templates": templates,
            "products": products,
            "product_prices": prices,
            "price_bindings": bindings,
            "blueprint_slots": slots,
            "price_link_groups": links,
            "change_batches": batches,
            "price_history": history,
            "compiled_packages": [
                {"dir": p["dir"], "template_id": p["template_id"],
                 "manifest": "compiled/%s/manifest.json" % p["dir"]}
                for p in packages
            ],
        }
        project = _scrub(project)
    finally:
        conn.close()

    parent = os.path.dirname(os.path.abspath(final_path))
    os.makedirs(parent, exist_ok=True)
    tmp_zip = final_path + ".tmp"
    try:
        with tempfile.TemporaryDirectory(prefix="autocarta_export_") as staging:
            with open(os.path.join(staging, "project.json"), "w", encoding="utf-8") as fh:
                json.dump(project, fh, ensure_ascii=False, sort_keys=True, indent=1)
            for pkg in packages:
                src_dir = pkg["src"]
                if not os.path.isdir(src_dir):
                    continue
                manifest = _read_manifest(os.path.join(src_dir, "manifest.json")) or {}
                dst_dir = os.path.join(staging, "compiled", pkg["dir"])
                os.makedirs(dst_dir, exist_ok=True)
                with open(os.path.join(dst_dir, "manifest.json"), "w",
                          encoding="utf-8") as fh:
                    json.dump(_clean_manifest(manifest), fh, ensure_ascii=False,
                              sort_keys=True, indent=1)
                wanted = _background_names(manifest)
                for name in sorted(os.listdir(src_dir)):
                    if name == "manifest.json" or not os.path.isfile(
                            os.path.join(src_dir, name)):
                        continue
                    if name in wanted or name.lower().endswith(_IMAGE_EXTS):
                        shutil.copy2(os.path.join(src_dir, name),
                                     os.path.join(dst_dir, name))
            with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
                for folder, dirs, files in os.walk(staging):
                    dirs.sort()
                    for name in sorted(files):
                        full = os.path.join(folder, name)
                        arc = os.path.relpath(full, staging).replace("\\", "/")
                        zf.write(full, arc)
        os.replace(tmp_zip, final_path)
    except Exception:
        if os.path.exists(tmp_zip):
            os.remove(tmp_zip)
        raise

    return {
        "ok": True,
        "path": final_path,
        "brand_code": brand["code"],
        "brand_name": brand["name"],
        "templates": len(templates),
        "products": len(products),
        "size_bytes": os.path.getsize(final_path),
    }


def _validate_zip(zf: zipfile.ZipFile) -> list[str]:
    names = []
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        parts = [p for p in name.split("/") if p not in ("", ".")]
        if (not parts or name.startswith(("/", "\\"))
                or DRIVE_PATH_RE.search(name) or ".." in parts):
            raise ArchiveError("Entrada insegura en el archivo: %s" % info.filename)
        if not info.is_dir():
            names.append(name)
    if "project.json" not in names:
        raise ArchiveError("Falta project.json en el archivo")
    return names


def _extract_compiled(zf, names, compiled_root, base_name, template_map,
                      packages) -> dict:
    if not packages:
        return {}
    root = os.path.abspath(str(compiled_root)) if compiled_root else ""
    if not root:
        return {}
    os.makedirs(root, exist_ok=True)
    slug = _slug_dir(base_name)
    candidate, n = slug, 2
    while os.path.exists(os.path.join(root, candidate)):
        candidate = "%s_%d" % (slug, n)
        n += 1
    target_root = os.path.join(root, candidate)
    os.makedirs(target_root)
    rel_map: dict[int, str] = {}
    try:
        for pkg in packages:
            prefix = "compiled/%s/" % pkg["dir"]
            members = [name for name in names if name.startswith(prefix)]
            if not members:
                continue
            dst_dir = os.path.join(target_root, pkg["dir"])
            os.makedirs(dst_dir, exist_ok=True)
            for name in members:
                rel = name[len(prefix):]
                rel_parts = [p for p in rel.split("/") if p not in ("", ".")]
                if not rel or ".." in rel_parts:
                    continue
                target = os.path.join(dst_dir, rel.replace("/", os.sep))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                tmp = target + ".tmp"
                with zf.open(name) as src, open(tmp, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.replace(tmp, target)
            manifest_path = os.path.join(dst_dir, "manifest.json")
            manifest = _scrub(_read_manifest(manifest_path))
            if manifest is None:
                continue
            old_tid = pkg.get("template_id")
            if old_tid is None:
                old_tid = _manifest_template_id(manifest)
            new_tid = template_map.get(old_tid)
            if new_tid is not None:
                if isinstance(manifest.get("template"), dict):
                    manifest["template"]["id"] = new_tid
                if "template_id" in manifest:
                    manifest["template_id"] = new_tid
            pages = []
            for page in manifest.get("pages") or []:
                if not isinstance(page, dict):
                    continue
                page = dict(page)
                bg = _basename(page.get("background") or "")
                if bg:
                    page["background"] = bg
                    page["background_path"] = bg
                else:
                    page.pop("background_path", None)
                pages.append(page)
            if pages:
                manifest["pages"] = pages
            tmp = manifest_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(manifest, fh, ensure_ascii=False, sort_keys=True, indent=1)
            os.replace(tmp, manifest_path)
            if old_tid is not None and new_tid is not None:
                rel_map[old_tid] = "%s/%s/manifest.json" % (candidate, pkg["dir"])
    except Exception:
        shutil.rmtree(target_root, ignore_errors=True)
        raise
    return rel_map


def _copy_row(conn, table, row, cache: dict, **overrides):
    if table not in cache:
        cache[table] = [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)]
    values = dict(row)
    values.update(overrides)
    cols = [c for c in cache[table] if c != "id" and c in values]
    sql = "INSERT INTO %s (%s) VALUES (%s)" % (
        table, ",".join(cols), _placeholders(cols))
    return conn.execute(sql, [values[c] for c in cols]).lastrowid


def _remap_id(value, mapping):
    """Remapea un id escalar; ``None``/vacío y valores no numéricos quedan igual."""
    if value is None or value == "":
        return value
    try:
        key = int(value)
    except (TypeError, ValueError):
        return value
    return mapping.get(key, value)


def _remap_ids(obj, maps: dict):
    """Remapea recursivamente las claves de id conocidas (listas incluidas)."""
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            mapping = maps.get(key)
            if mapping is None:
                out[key] = _remap_ids(value, maps)
            elif isinstance(value, list):
                out[key] = [_remap_id(item, mapping) for item in value]
            else:
                out[key] = _remap_id(value, mapping)
        return out
    if isinstance(obj, list):
        return [_remap_ids(item, maps) for item in obj]
    return obj


def _remap_json(text, maps) -> str | None:
    """Remapea los ids de un JSON de estado conservando el resto de campos."""
    if not text:
        return text
    obj = _as_dict(text)
    if not obj:
        return text
    return _dump(_scrub(_remap_ids(obj, maps)))


def _remap_payload(text, template_map, slot_map) -> str:
    obj = _as_dict(text)
    if not obj:
        return text or "{}"
    if "template_id" in obj:
        old = obj["template_id"]
        obj["template_id"] = template_map.get(old, old)
    for pair in obj.get("pairs") or []:
        if isinstance(pair, dict) and "slot_id" in pair:
            old = pair["slot_id"]
            pair["slot_id"] = slot_map.get(old, old)
    return _dump(obj)


def import_project_archive(db_path: str, compiled_root: str, archive_path: str,
                           overwrite: bool = False) -> dict:
    """Importa un ``.autocarta`` creando una marca nueva (nunca destruye la original)."""
    with zipfile.ZipFile(archive_path) as zf:
        names = _validate_zip(zf)
        try:
            project = json.loads(zf.read("project.json").decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ArchiveError("project.json no es JSON válido") from exc
        if not isinstance(project, dict) or project.get("format") != FORMAT:
            raise ArchiveError("Formato de proyecto no soportado")
        brand_in = project.get("brand") or {}
        if not brand_in.get("code"):
            raise ArchiveError("project.json sin marca")

        db_dir = os.path.dirname(os.path.abspath(db_path))
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        if compiled_root:
            os.makedirs(os.path.abspath(compiled_root), exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            init_db(conn)
            ensure_links_table(conn)
            old_code, old_name = str(brand_in["code"]), str(brand_in.get("name") or "")
            cache: dict[str, list[str]] = {}
            old_compiled_dirs: set[str] = set()
            rel_map: dict[int, str] = {}
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Dentro de la transacción para cerrar la ventana TOCTOU con overwrite.
                existing = _one(conn, "SELECT * FROM brands WHERE LOWER(code)=LOWER(?)",
                                (old_code,))
                if existing and overwrite:
                    tables = _table_names(conn)
                    old_tids = [int(r["id"]) for r in conn.execute(
                        "SELECT id FROM templates WHERE brand_id=?", (existing["id"],))]
                    if old_tids and "portion_edits" in tables:
                        conn.execute("DELETE FROM portion_edits WHERE template_id IN (%s)"
                                     % _placeholders(old_tids), old_tids)
                    for trow in conn.execute(
                            "SELECT metadata_json FROM templates WHERE brand_id=?",
                            (existing["id"],)):
                        manifest_dir = _manifest_dir(
                            _as_dict(trow["metadata_json"]).get("compiled_manifest"),
                            compiled_root)
                        if manifest_dir:
                            old_compiled_dirs.add(manifest_dir)
                    if compiled_root:
                        old_compiled_dirs.add(os.path.join(
                            os.path.abspath(str(compiled_root)),
                            _slug_dir(existing.get("code") or old_code)))
                    conn.execute("DELETE FROM price_history WHERE product_price_id IN "
                                 "(SELECT pp.id FROM product_prices pp "
                                 "JOIN products p ON p.id=pp.product_id WHERE p.brand_id=?)",
                                 (existing["id"],))
                    conn.execute("DELETE FROM %s WHERE template_id IN "
                                 "(SELECT id FROM templates WHERE brand_id=?)"
                                 % _LINKS_TABLE, (existing["id"],))
                    conn.execute("DELETE FROM brands WHERE id=?", (existing["id"],))
                    existing = None
                new_code, new_name = old_code, old_name
                if existing:
                    n = 2
                    while _one(conn, "SELECT 1 AS x FROM brands WHERE LOWER(code)=LOWER(?)",
                               ("%s_%d" % (old_code, n),)):
                        n += 1
                    new_code = "%s_%d" % (old_code, n)
                    new_name = "%s (copia)" % old_name
                brand_id = _copy_row(conn, "brands", brand_in, cache,
                                     code=new_code, name=new_name)
                variant_map = {}
                for row in project.get("variants") or []:
                    variant_map[row["id"]] = _copy_row(
                        conn, "variants", row, cache, brand_id=brand_id)
                template_map = {}
                for row in project.get("templates") or []:
                    meta = _as_dict(row.get("metadata_json"))
                    meta.pop("compiled_manifest", None)
                    template_map[row["id"]] = _copy_row(
                        conn, "templates", row, cache, brand_id=brand_id,
                        variant_id=variant_map.get(row.get("variant_id")),
                        metadata_json=_dump(_scrub(meta)))

                packages = project.get("compiled_packages") or []
                rel_map = _extract_compiled(zf, names, compiled_root, new_code,
                                            template_map, packages)
                for row in project.get("templates") or []:
                    meta = _as_dict(row.get("metadata_json"))
                    rel = rel_map.get(row["id"])
                    if rel:
                        meta["compiled_manifest"] = rel
                    conn.execute("UPDATE templates SET metadata_json=? WHERE id=?",
                                 (_dump(_scrub(meta)), template_map[row["id"]]))

                for row in project.get("menus") or []:
                    _copy_row(conn, "menus", row, cache,
                              variant_id=variant_map.get(row.get("variant_id")))
                product_map = {}
                for row in project.get("products") or []:
                    product_map[row["id"]] = _copy_row(
                        conn, "products", row, cache, brand_id=brand_id)
                price_map = {}
                for row in project.get("product_prices") or []:
                    price_map[row["id"]] = _copy_row(
                        conn, "product_prices", row, cache,
                        product_id=product_map.get(row.get("product_id")),
                        variant_id=variant_map.get(row.get("variant_id")))
                batch_map = {}
                for row in project.get("change_batches") or []:
                    batch_map[row["id"]] = _copy_row(conn, "change_batches", row, cache)
                slot_map = {}
                for row in project.get("blueprint_slots") or []:
                    slot_map[row["id"]] = _copy_row(
                        conn, "blueprint_slots", row, cache,
                        template_id=template_map.get(row.get("template_id")),
                        product_id=product_map.get(row.get("product_id")))
                state_maps = {
                    "id": price_map,
                    "batch_id": batch_map,
                    "product_price_id": price_map,
                    "product_id": product_map,
                    "variant_id": variant_map,
                    "brand_id": {brand_in.get("id"): brand_id},
                    "template_id": template_map,
                    "slot_id": slot_map,
                }
                for row in project.get("price_history") or []:
                    _copy_row(conn, "price_history", row, cache,
                              batch_id=batch_map.get(row.get("batch_id")),
                              product_price_id=price_map.get(row.get("product_price_id")),
                              before_state=_remap_json(row.get("before_state"), state_maps),
                              after_state=_remap_json(row.get("after_state"), state_maps))
                for row in project.get("price_bindings") or []:
                    _copy_row(conn, "price_bindings", row, cache,
                              template_id=template_map.get(row.get("template_id")),
                              product_id=product_map.get(row.get("product_id")))
                for row in project.get("price_link_groups") or []:
                    _copy_row(conn, _LINKS_TABLE, row, cache,
                              template_id=template_map.get(row.get("template_id")),
                              payload_json=_remap_payload(
                                  row.get("payload_json"), template_map, slot_map))
                metadata_maps = {
                    "batch_id": batch_map,
                    "rolled_back_batch_id": batch_map,
                    "product_price_id": price_map,
                    "product_price_ids": price_map,
                    "product_id": product_map,
                    "variant_id": variant_map,
                    "brand_id": {brand_in.get("id"): brand_id},
                    "template_id": template_map,
                    "slot_id": slot_map,
                }
                for row in project.get("change_batches") or []:
                    meta = _scrub(_remap_ids(_as_dict(row.get("metadata_json")),
                                             metadata_maps))
                    conn.execute("UPDATE change_batches SET metadata_json=? WHERE id=?",
                                 (_dump(meta), batch_map[row["id"]]))
                conn.commit()
                try:
                    _remove_stale_compiled(compiled_root, old_compiled_dirs, rel_map)
                except Exception:
                    pass
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()

    return {
        "ok": True,
        "brand_code": new_code,
        "brand_name": new_name,
        "templates_imported": len(project.get("templates") or []),
        "products_imported": len(project.get("products") or []),
    }
