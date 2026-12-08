"""Portabilidad del workspace AutoCarta (Fase B).

Separacion workspace / codigo: la BD, ``config.json``, ``compiled/``,
``exports/``, ``backups/`` y ``logs/`` viven en la carpeta portable; el codigo
nunca guarda rutas absolutas de la maquina en artefactos distribuibles.

Provee:
* ``rebind_masters_folder`` / ``resolve_template_path``: vinculo de maestros
  .tif/.psd por ``file_name`` + ``rel_path`` contra un ``masters_root`` local
  (guardado en ``config.json`` de la PC, nunca en la BD distribuible).
* ``sanitize_db_for_distribution`` / ``sanitize_compiled_dir_for_distribution``:
  copias limpias sin rutas ``[A-Za-z]:\\`` ni ``[A-Za-z]:/``.
* ``backup_workspace_zip`` / ``restore_workspace_zip``: respaldo/restore 1-clic
  de BD + config + manifests (sin TIFFs pesados salvo que se pidan).
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from . import safety
from .db import migrations

__all__ = [
    "DRIVE_PATH_RE",
    "find_workspace_db",
    "resolve_template_path",
    "rebind_masters_folder",
    "sanitize_db_for_distribution",
    "sanitize_compiled_dir_for_distribution",
    "backup_workspace_zip",
    "restore_workspace_zip",
]

DRIVE_PATH_RE = re.compile(r"[A-Za-z]:[\\/]")
# Token de ruta Windows completa (segmentos con caracteres validos de nombre).
_PATH_TOKEN_RE = re.compile(
    r"[A-Za-z]:[\\/](?:[^\\/:*?\"<>|\r\n]+[\\/])*[^\\/:*?\"<>|\r\n]*")
_MASTER_EXTS = {".tif", ".tiff", ".psd", ".psb", ".ai"}


def _basename(path) -> str:
    import ntpath
    return ntpath.basename(str(path or ""))


def _isfile(path) -> bool:
    try:
        return bool(path) and os.path.isfile(path)
    except (OSError, ValueError):
        return False


def _scrub_string(text: str) -> str:
    """Sustituye cada ruta absoluta con letra de unidad por su basename."""
    return _PATH_TOKEN_RE.sub(lambda m: _basename(m.group(0)), text)


def _scrub_obj(obj):
    if isinstance(obj, dict):
        return {k: _scrub_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_obj(v) for v in obj]
    if isinstance(obj, str):
        return _scrub_string(obj)
    return obj


def _scrub_text_value(value: str) -> str:
    """Limpia una columna TEXT: JSON estructurado o texto plano con rutas."""
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        return _scrub_string(value)
    if isinstance(parsed, (dict, list)):
        return json.dumps(_scrub_obj(parsed), ensure_ascii=False)
    return _scrub_string(value)


def _is_relative_path(value: str) -> bool:
    v = str(value or "").strip()
    return bool(v) and not DRIVE_PATH_RE.search(v) and not os.path.isabs(v) \
        and not v.startswith(("/", "\\"))


def find_workspace_db(workspace_dir):
    """Primera BD existente del workspace (autocarta.sqlite, mvc_bound.sqlite)."""
    ws = os.path.abspath(str(workspace_dir))
    for name in ("autocarta.sqlite", "mvc_bound.sqlite"):
        cand = os.path.join(ws, "data", name)
        if os.path.isfile(cand):
            return cand
    return None


def _row_get(row, key):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


# --------------------------------------------------------------------------- #
# Vinculo de maestros (rebind) y resolucion pura de rutas                      # # --------------------------------------------------------------------------- #

def resolve_template_path(template_row, masters_root=None) -> dict:
    """Resuelve el maestro de una plantilla SIN escribir nada y sin explotar.

    Orden: ``masters_root + rel_path`` -> busqueda recursiva de ``file_name``
    bajo ``masters_root`` (case-insensitive) -> ``file_path`` heredado (solo si
    existe). Devuelve ``{"path", "exists", "status": "linked"|"missing"}``.
    Una unidad inexistente (p. ej. una unidad desmontada sin disco) jamas lanza.
    """
    rel = str(_row_get(template_row, "rel_path") or "").strip()
    file_path = str(_row_get(template_row, "file_path") or "").strip()
    file_name = str(_row_get(template_row, "file_name") or "").strip()
    if not file_name:
        file_name = _basename(file_path) or _basename(_row_get(template_row, "name"))
    root = str(masters_root).strip() if masters_root else ""

    first_candidate = ""
    if root and rel:
        cand = os.path.join(root, rel.replace("/", os.sep))
        first_candidate = cand
        if _isfile(cand):
            return {"path": cand, "exists": True, "status": "linked"}
    if root and file_name and os.path.isdir(root):
        target = file_name.lower()
        for base, dirs, files in os.walk(root):
            dirs.sort()
            for fn in sorted(files):
                if fn.lower() == target:
                    cand = os.path.join(base, fn)
                    return {"path": cand, "exists": True, "status": "linked"}
    if _isfile(file_path):
        return {"path": file_path, "exists": True, "status": "linked"}
    return {"path": first_candidate or file_path, "exists": False,
            "status": "missing"}


def rebind_masters_folder(db_path, masters_root, workspace_dir=None) -> dict:
    """Re-vincula las plantillas contra una carpeta local de maestros.

    Escanea ``masters_root`` recursivamente (.tif/.tiff/.psd/.psb/.ai), casa por
    ``file_name`` (case-insensitive) y guarda ``rel_path`` (relativo, con
    ``/``) en SQLite. ``masters_root`` se guarda en el ``config.json`` de la
    PC (workspace), NUNCA en la BD distribuible.
    """
    db_path = os.path.abspath(str(db_path))
    root = os.path.abspath(str(masters_root))
    if not os.path.isdir(root):
        raise FileNotFoundError("Carpeta de maestros inexistente: %s" % masters_root)
    if workspace_dir is None:
        workspace_dir = os.path.dirname(os.path.dirname(db_path))
    ws = os.path.abspath(str(workspace_dir))

    index = {}
    scanned = 0
    for base, dirs, files in os.walk(root):
        dirs.sort()
        for fn in sorted(files):
            if os.path.splitext(fn)[1].lower() not in _MASTER_EXTS:
                continue
            scanned += 1
            rel = os.path.relpath(os.path.join(base, fn), root).replace("\\", "/")
            index.setdefault(fn.lower(), []).append(rel)
    for rels in index.values():
        rels.sort(key=lambda r: (r.count("/"), r))

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        migrations.migrate(conn)
        rows = conn.execute("SELECT * FROM templates ORDER BY id").fetchall()
        results = []
        matched = 0
        for r in rows:
            fname = str(r["file_name"] or "").strip() or \
                _basename(r["file_path"]) or _basename(r["name"])
            rels = index.get(fname.lower()) if fname else None
            if rels:
                conn.execute("UPDATE templates SET file_name=?, rel_path=? WHERE id=?",
                             (fname, rels[0], r["id"]))
                matched += 1
                status = "linked"
                rel_out = rels[0]
            else:
                status = "missing"
                rel_out = r["rel_path"]
            results.append({"id": r["id"], "name": r["name"], "file_name": fname,
                            "rel_path": rel_out, "status": status})
        conn.commit()
    finally:
        conn.close()

    cfg_path = os.path.join(ws, "config.json")
    safety.assert_safe_write_path(cfg_path, [ws])
    cfg = {}
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                cfg = loaded
        except (OSError, ValueError):
            pass
    cfg["masters_root"] = root
    os.makedirs(ws, exist_ok=True)
    tmp = cfg_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, cfg_path)

    return {"ok": matched == len(rows), "masters_root": root,
            "scanned_files": scanned, "matched": matched,
            "missing": [t["name"] for t in results if t["status"] == "missing"],
            "templates": results, "config_path": cfg_path}


# --------------------------------------------------------------------------- #
# Sanitizacion para distribucion                                               # # --------------------------------------------------------------------------- #

def sanitize_db_for_distribution(src_db, dst_db) -> dict:
    """Copia limpia de la BD para el paquete portable (sqlite3.backup).

    * Migra la copia a v2 (rellena ``file_name``) SIN respaldo intermedio.
    * ``templates.file_path`` queda vacio; ``file_name``/``rel_path`` relativos
      se conservan.
    * Cualquier ruta con letra de unidad en columnas TEXT (incluido
      ``change_batches.metadata_json``) se sustituye por su basename.
    * Verifica al final que no queda NINGUNA ruta absoluta.
    """
    src_db = os.path.abspath(str(src_db))
    dst_db = os.path.abspath(str(dst_db))
    if not os.path.isfile(src_db):
        raise FileNotFoundError("BD origen inexistente: %s" % src_db)
    os.makedirs(os.path.dirname(dst_db), exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(dst_db + suffix):
            os.remove(dst_db + suffix)
    src = sqlite3.connect(Path(src_db).as_uri() + "?mode=ro", uri=True)
    dst = sqlite3.connect(dst_db)
    scrubbed = 0
    cleared = 0
    try:
        src.backup(dst)
        migrations.migrate(dst, make_backup=False)
        dst.execute("PRAGMA journal_mode=DELETE")
        tables = [r[0] for r in dst.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for table in tables:
            cols = [r[1] for r in dst.execute("PRAGMA table_info(%s)" % table)]
            rows = dst.execute("SELECT rowid, * FROM %s" % table).fetchall()
            for row in rows:
                rid = row[0]
                for col, val in zip(cols, row[1:]):
                    if not isinstance(val, str):
                        continue
                    if table == "templates" and col == "file_path":
                        if val != "":
                            dst.execute("UPDATE templates SET file_path='' WHERE rowid=?",
                                        (rid,))
                            cleared += 1
                        continue
                    if table == "templates" and col == "rel_path":
                        if val and not _is_relative_path(val):
                            dst.execute("UPDATE templates SET rel_path='' WHERE rowid=?",
                                        (rid,))
                            scrubbed += 1
                        continue
                    if DRIVE_PATH_RE.search(val):
                        dst.execute("UPDATE %s SET %s=? WHERE rowid=?" % (table, col),
                                    (_scrub_text_value(val), rid))
                        scrubbed += 1
        dst.commit()
        dst.execute("VACUUM")
        check = dst.execute("PRAGMA quick_check").fetchone()[0]
        if check != "ok":
            raise RuntimeError("BD sanitizada corrupta: %s" % dst_db)
        hits = []
        for table in tables:
            cols = [r[1] for r in dst.execute("PRAGMA table_info(%s)" % table)]
            for row in dst.execute("SELECT * FROM %s" % table):
                for col, val in zip(cols, row):
                    if isinstance(val, str) and DRIVE_PATH_RE.search(val):
                        hits.append("%s.%s" % (table, col))
        if hits:
            raise RuntimeError("Rutas absolutas restantes en BD sanitizada: %s"
                               % sorted(set(hits)))
        version = migrations.get_schema_version(dst)
    finally:
        dst.close()
        src.close()
    return {"dst_db": dst_db, "schema_version": version,
            "templates_cleared": cleared, "values_scrubbed": scrubbed}


def _sanitize_manifest(manifest: dict, package_dir: str) -> dict:
    data = dict(manifest)
    source = data.pop("source", None)
    if source and not data.get("source_name"):
        data["source_name"] = _basename(source)
    data.pop("compiled_dir", None)
    tpl = data.get("template")
    if isinstance(tpl, dict):
        tpl = dict(tpl)
        fp = tpl.pop("file_path", None)
        if fp and not tpl.get("file_name"):
            tpl["file_name"] = _basename(fp)
        data["template"] = tpl
    pages = []
    for page in data.get("pages") or []:
        page = dict(page)
        bg = page.get("background") or _basename(page.get("background_path") or "")
        page.pop("background_path", None)
        if bg:
            page["background"] = _basename(bg)
            page["background_exists"] = os.path.isfile(
                os.path.join(package_dir, page["background"]))
        pages.append(page)
    if pages:
        data["pages"] = pages
    cleaned = _scrub_obj(data)
    return cleaned if isinstance(cleaned, dict) else data


def sanitize_compiled_dir_for_distribution(src_compiled_dir, dst_compiled_dir) -> dict:
    """Copia los paquetes compilados y reescribe cada ``manifest.json`` portable.

    ``background`` queda puramente relativo (``pag13_bg_cmyk.tif``); se eliminan
    ``background_path``, ``compiled_dir``, ``source`` y ``template.file_path``
    absolutos (conservando ``source_name`` / ``file_name``). Construye en un
    staging temporal y hace reemplazo atomico del directorio destino.
    """
    src = os.path.abspath(str(src_compiled_dir))
    dst = os.path.abspath(str(dst_compiled_dir))
    if not os.path.isdir(src):
        raise FileNotFoundError("Directorio compilado inexistente: %s" % src)
    staging = dst + ".tmp"
    if os.path.exists(staging):
        shutil.rmtree(staging)
    os.makedirs(staging)
    packages = []
    try:
        for name in sorted(os.listdir(src)):
            sdir = os.path.join(src, name)
            man = os.path.join(sdir, "manifest.json")
            if not os.path.isdir(sdir) or not os.path.isfile(man):
                continue
            ddir = os.path.join(staging, name)
            shutil.copytree(sdir, ddir)
            with open(man, encoding="utf-8") as fh:
                manifest = json.load(fh)
            clean = _sanitize_manifest(manifest, ddir)
            tmp = os.path.join(ddir, "manifest.json.tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(clean, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, os.path.join(ddir, "manifest.json"))
            packages.append(name)
        if os.path.exists(dst):
            shutil.rmtree(dst)
        os.rename(staging, dst)
    except Exception:
        if os.path.exists(staging):
            shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"dst_compiled_dir": dst, "packages": packages,
            "manifests_rewritten": len(packages)}


# --------------------------------------------------------------------------- #
# Respaldo / restore 1-clic del workspace (sin TIFFs pesados por defecto)      # # --------------------------------------------------------------------------- #

def backup_workspace_zip(workspace_dir, out_zip, include_tiffs: bool = False) -> dict:
    """Respalda BD + config.json + compiled/*/manifest.json en un .zip.

    La BD se copia con ``sqlite3.backup`` (consistente aun con WAL activo).
    Los TIFFs/PSD pesados NO se incluyen salvo ``include_tiffs=True``.
    """
    ws = os.path.abspath(str(workspace_dir))
    out_zip = os.path.abspath(str(out_zip))
    entries = []
    os.makedirs(os.path.dirname(out_zip), exist_ok=True)
    tmp_zip = out_zip + ".tmp"
    with tempfile.TemporaryDirectory(prefix="autocarta_bkp_") as tmp:
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            db = find_workspace_db(ws)
            if db:
                snap = os.path.join(tmp, "db.sqlite")
                src = sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True)
                dst = sqlite3.connect(snap)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
                    src.close()
                arc = "data/" + os.path.basename(db)
                zf.write(snap, arc)
                entries.append(arc)
            cfg = os.path.join(ws, "config.json")
            if os.path.isfile(cfg):
                zf.write(cfg, "config.json")
                entries.append("config.json")
            for man in sorted(glob.glob(os.path.join(ws, "compiled", "**", "manifest.json"),
                                        recursive=True)):
                arc = os.path.relpath(man, ws).replace("\\", "/")
                zf.write(man, arc)
                entries.append(arc)
            if include_tiffs:
                for pat in ("*.tif", "*.tiff", "*.psd"):
                    for big in sorted(glob.glob(os.path.join(ws, "compiled", "**", pat),
                                                recursive=True)):
                        arc = os.path.relpath(big, ws).replace("\\", "/")
                        zf.write(big, arc)
                        entries.append(arc)
    os.replace(tmp_zip, out_zip)
    return {"zip": out_zip, "entries": entries, "include_tiffs": include_tiffs}


def restore_workspace_zip(zip_path, workspace_dir) -> dict:
    """Restaura un respaldo de ``backup_workspace_zip`` sobre el workspace.

    Solo acepta entradas relativas conocidas (data/*.sqlite, config.json,
    compiled/...); rechaza zip-slip (``..``, rutas absolutas, unidades).
    Cierra la app antes de restaurar la BD para no pisar conexiones abiertas.
    """
    zip_path = os.path.abspath(str(zip_path))
    ws = os.path.abspath(str(workspace_dir))
    os.makedirs(ws, exist_ok=True)
    restored, skipped = [], []
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            parts = name.split("/")
            allowed = (name == "config.json"
                       or (len(parts) == 2 and parts[0] == "data"
                           and name.endswith(".sqlite"))
                       or (parts[0] == "compiled" and len(parts) >= 2
                           and (name.endswith("manifest.json")
                                or name.lower().endswith((".tif", ".tiff", ".psd")))))
            if (not allowed or name.startswith("/") or ".." in parts
                    or DRIVE_PATH_RE.search(name)):
                skipped.append(info.filename)
                continue
            target = os.path.join(ws, name.replace("/", os.sep))
            safety.assert_safe_write_path(target, [ws])
            os.makedirs(os.path.dirname(target), exist_ok=True)
            tmp = target + ".restore.tmp"
            with zf.open(info) as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.replace(tmp, target)
            restored.append(name)
    return {"restored": restored, "skipped": skipped, "workspace": ws}