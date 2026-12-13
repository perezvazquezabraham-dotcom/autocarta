"""Plan de publicación reversible de exportaciones (A0 + A1).

``build_publish_plan`` construye el inventario de movimientos desde el
staging hacia el destino: con más de una plantilla en el mismo directorio
y nombre personalizado, inserta el slug de la plantilla
(``<custom>_<slug>_Pag_01.jpg``) para que dos cartas no se pisen; con una
sola plantilla conserva el nombre limpio (``<custom>_Pag_01.jpg``). Toda
colisión de destinos (sin distinguir mayúsculas en Windows) aborta antes
de tocar el destino.

``publish_plan_reversible`` publica con respaldo previo de cada archivo
reemplazado; si cualquier movimiento falla, restaura lo ya movido en
orden inverso y el destino queda tal como estaba. Si restaurar también
falla, conserva los respaldos de lo no restaurado, escribe un journal
``RECOVERY_NEEDED`` y reporta exactamente qué quedó sin restaurar.
Nunca borra reportes ajenos (``*_export_report.json``) que ya existían
en el destino: solo se mueven los archivos registrados en el plan.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import unicodedata
import uuid
from dataclasses import dataclass, field

__all__ = [
    "PublishPlanError",
    "PublishMove",
    "build_publish_plan",
    "validate_staging_contract",
    "publish_plan_reversible",
]

_SUFFIX_RE = re.compile(r"(_Pag_.*|_imprenta_.*|_export_report\.json)$", re.I)
_STEM_SUFFIX_RE = re.compile(r"(_Pag_.*|_imprenta_.*|_export_report)$", re.I)


class PublishPlanError(ValueError):
    """El plan es inválido o la publicación no pudo completarse.

    Con ``recovery_needed=True`` la restauración quedó incompleta:
    ``unrestored_files``/``failed_restores`` lista (``dst_path``,
    ``backup_path``, ``error``) lo que no se pudo restaurar, y
    ``backup_dir``/``backup_dirs``/``journal_paths`` apuntan a los
    respaldos conservados y al journal ``RECOVERY_NEEDED``.
    """

    def __init__(self, *args, recovery_needed=False, unrestored_files=None,
                 failed_restores=None, backup_dir=None, backup_dirs=None,
                 restored_files=None, journal_paths=None, **kwargs):
        super().__init__(*args)
        self.unrestored_files = list(unrestored_files or [])
        self.failed_restores = list(failed_restores or self.unrestored_files)
        self.recovery_needed = bool(recovery_needed) or bool(self.unrestored_files)
        self.restored_files = list(restored_files or [])
        self.journal_paths = list(journal_paths or [])
        dirs = [str(d) for d in (backup_dirs or []) if d]
        if backup_dir and str(backup_dir) not in dirs:
            dirs.insert(0, str(backup_dir))
        if not dirs and self.unrestored_files:
            first = self.unrestored_files[0]
            bp = first.get("backup_path") if isinstance(first, dict) else ""
            if bp:
                dirs = [os.path.dirname(str(bp))]
        self.backup_dirs = dirs
        self.backup_dir = (str(backup_dir) if backup_dir
                            else (dirs[0] if dirs else None))
        for key, value in kwargs.items():
            setattr(self, key, value)


@dataclass
class PublishMove:
    src_path: str
    dst_path: str
    template_id: object = None
    template_slug: str = ""
    file_type: str = ""
    item: object = field(default=None, repr=False)

    def __iter__(self):
        yield self.src_path
        yield self.dst_path
        yield self.template_id
        yield self.template_slug
        yield self.file_type


def _norm_key(path) -> str:
    return os.path.normcase(os.path.abspath(str(path))).casefold()


def _slugify(value) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = text.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")[:80].rstrip("_")


def _sanitize_filename(name: str, default: str = "carta") -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "").strip())
    text = re.sub(r"\.{2,}", "", text).strip(" .")
    return text or default


def _derived_slug(base: str) -> str:
    stem = os.path.splitext(base)[0]
    return _STEM_SUFFIX_RE.sub("", stem)


def _entry_fields(entry):
    """(src, dst_explicito, template_id, template_slug, file_type, item)."""
    if isinstance(entry, PublishMove):
        return (entry.src_path, entry.dst_path, entry.template_id,
                entry.template_slug, entry.file_type, entry)
    if isinstance(entry, dict):
        src = entry.get("src_path") or entry.get("path") or entry.get("src") or ""
        dst = (entry.get("dst_path") or entry.get("destination")
               or entry.get("dst") or "")
        tid = entry.get("template_id")
        slug = entry.get("template_slug") or entry.get("slug") or ""
        ftype = entry.get("type") or entry.get("file_type") or ""
        return src, dst, tid, slug, ftype, entry
    if isinstance(entry, (tuple, list)):
        vals = list(entry) + [None] * 5
        return vals[0] or "", vals[1] or "", vals[2], vals[3] or "", vals[4] or "", entry
    src = getattr(entry, "src_path", None) or getattr(entry, "path", None) or ""
    dst = getattr(entry, "dst_path", None) or getattr(entry, "dst", None) or ""
    return (src, dst, getattr(entry, "template_id", None),
            getattr(entry, "template_slug", "") or getattr(entry, "slug", "") or "",
            getattr(entry, "type", "") or getattr(entry, "file_type", "") or "",
            entry)


def build_publish_plan(files, staging_dir=None, export_parent=None, *,
                       dest_dir=None, custom_stem="", custom_filename="",
                       template_slugs=None):
    """Inventario de movimientos staging -> destino, sin tocar disco.

    Lanza :class:`PublishPlanError` si dos orígenes apuntarían al mismo
    destino (sin distinguir mayúsculas en Windows) o si un mismo origen
    va a dos destinos distintos.
    """
    dest_root = dest_dir or export_parent
    if not dest_root:
        raise PublishPlanError(
            "Falta la carpeta destino: no se puede armar el plan de publicación.")
    dest_root = os.path.abspath(str(dest_root))
    records = []
    for entry in list(files or []):
        src, dst_explicit, tid, slug, ftype, item = _entry_fields(entry)
        if template_slugs and tid is not None and not slug:
            slug = template_slugs.get(tid) or template_slugs.get(str(tid)) or ""
        src_abs = os.path.abspath(str(src)) if src else ""
        base = os.path.basename(src_abs)
        records.append({
            "src": src_abs, "dst_explicit": dst_explicit,
            "template_id": tid, "template_slug": str(slug or ""),
            "file_type": str(ftype or ""), "item": item, "base": base,
        })
    if staging_dir is None and records:
        staging_dir = os.path.commonpath([r["src"] for r in records if r["src"]])
    staging_abs = os.path.abspath(str(staging_dir)) if staging_dir else ""

    for rec in records:
        derived = (rec["template_slug"] or _derived_slug(rec["base"])
                   or (("tpl%s" % rec["template_id"])
                       if rec["template_id"] is not None else ""))
        rec["derived_slug"] = derived
        if rec["file_type"] == "changes_xlsx":
            rec["identity"] = None
        elif rec["template_id"] is not None:
            rec["identity"] = ("id", str(rec["template_id"]))
        elif derived:
            rec["identity"] = ("slug", _slugify(derived))
        else:
            rec["identity"] = None
        if rec["dst_explicit"]:
            rec["rel_dir"] = os.path.dirname(os.path.abspath(str(rec["dst_explicit"])))
            rec["dst_dir_key"] = _norm_key(rec["rel_dir"])
        else:
            rel = (os.path.relpath(rec["src"], staging_abs)
                   if staging_abs and rec["src"] else rec["base"])
            if rel == ".." or rel.startswith(".." + os.sep):
                rel = rec["base"]
            rec["rel"] = rel
            rec["rel_dir"] = os.path.join(dest_root, os.path.dirname(rel))
            rec["dst_dir_key"] = _norm_key(rec["rel_dir"])

    identities_by_dir: dict[str, set] = {}
    slug_ids_by_dir: dict[tuple[str, str], set] = {}
    for rec in records:
        if rec["identity"] is None:
            continue
        identities_by_dir.setdefault(rec["dst_dir_key"], set()).add(rec["identity"])
        slug_key = (rec["dst_dir_key"], _slugify(rec["derived_slug"] or "item"))
        slug_ids_by_dir.setdefault(slug_key, set()).add(rec["identity"])
    multi_dirs = {k for k, v in identities_by_dir.items() if len(v) > 1}

    def _slug_token(rec) -> str:
        base_slug = _slugify(rec["derived_slug"]) or "item"
        if len(slug_ids_by_dir.get((rec["dst_dir_key"], base_slug)) or ()) > 1:
            extra = (str(rec["template_id"]) if rec["template_id"] is not None
                     else base_slug)
            return "%s_%s" % (base_slug, _slugify(extra) or "item")
        return base_slug

    moves = []
    for rec in records:
        if rec["dst_explicit"]:
            dst = os.path.abspath(str(rec["dst_explicit"]))
        else:
            rel = rec.get("rel") or rec["base"]
            rel_dir = os.path.dirname(rel)
            base = rec["base"]
            custom_raw = os.path.basename(str(custom_filename or "")).strip()
            stem = (str(custom_stem or "").strip()
                    or (_sanitize_filename(os.path.splitext(custom_raw)[0], "")
                        if custom_raw else ""))
            if stem:
                match = _SUFFIX_RE.search(base)
                suffix = match.group(1) if match else "_" + base
                if rec["dst_dir_key"] in multi_dirs and rec["identity"] is not None:
                    new_name = "%s_%s%s" % (stem, _slug_token(rec), suffix)
                elif len(records) == 1 and custom_raw:
                    new_name = _sanitize_filename(custom_raw, "carta")
                    new_stem, given_ext = os.path.splitext(new_name)
                    ext = os.path.splitext(base)[1]
                    if given_ext.lower() != ext.lower():
                        new_name = (_sanitize_filename(new_stem, stem)) + ext
                else:
                    new_name = stem + suffix
            else:
                new_name = base
            dst = os.path.join(dest_root, rel_dir, new_name)
        moves.append(PublishMove(
            src_path=rec["src"], dst_path=os.path.abspath(dst),
            template_id=rec["template_id"],
            template_slug=rec["derived_slug"], file_type=rec["file_type"],
            item=rec["item"]))

    by_dst: dict[str, list] = {}
    by_src: dict[str, list] = {}
    for move in moves:
        by_dst.setdefault(_norm_key(move.dst_path), []).append(move)
        by_src.setdefault(_norm_key(move.src_path), []).append(move)
    collisions = []
    for group in by_dst.values():
        if len(group) > 1:
            srcs = "», «".join(m.src_path for m in group)
            collisions.append(
                "«%s» recibiría tanto «%s»" % (group[0].dst_path, srcs))
    for group in by_src.values():
        dsts = {m.dst_path for m in group}
        if len(group) > 1 and len({_norm_key(d) for d in dsts}) > 1:
            dsts_txt = "», «".join(sorted(dsts))
            collisions.append(
                "«%s» iría a dos destinos: «%s»" % (group[0].src_path, dsts_txt))
    if collisions:
        raise PublishPlanError(
            "Colisión de destinos al publicar: %s. "
            "No se movió ningún archivo." % "; ".join(collisions))
    return moves


def validate_staging_contract(plan, *, staging_dir=None, missing_formats=(),
                              requested_types=None, require_xlsx=False,
                              expected_counts=None):
    """Valida el staging antes del primer movimiento. Devuelve dict con
    ``ok``/``errors``/``missing_formats``; nunca toca el destino."""
    moves = list(plan or [])
    errors = []
    seen_dst: dict[str, object] = {}
    seen_src: dict[str, object] = {}
    present_types: set[str] = set()
    counts: dict[str, set] = {}
    for move in moves:
        src = (move.get("src_path") if isinstance(move, dict)
               else getattr(move, "src_path", None)) or ""
        dst = (move.get("dst_path") if isinstance(move, dict)
               else getattr(move, "dst_path", None)) or ""
        ftype = (move.get("file_type") or move.get("type") if isinstance(move, dict)
                 else getattr(move, "file_type", "") or getattr(move, "type", "")) or ""
        if not src or not os.path.isfile(src):
            errors.append("Falta el archivo en staging: %s" % (src or "(sin ruta)"))
        elif os.path.getsize(src) <= 0:
            errors.append("El archivo en staging está vacío: %s"
                          % os.path.basename(str(src)))
        dk, sk = _norm_key(dst) if dst else "", _norm_key(src) if src else ""
        if dk and dk in seen_dst:
            errors.append(
                "Colisión en staging: «%s» y «%s» apuntarían al mismo destino «%s»"
                % (seen_dst[dk], src, dst))
        elif dk:
            seen_dst[dk] = src
        if sk and sk in seen_src and seen_src[sk] != dst:
            errors.append(
                "Colisión en staging: «%s» iría a dos destinos («%s» y «%s»)"
                % (src, seen_src[sk], dst))
        elif sk:
            seen_src[sk] = dst
        if ftype:
            present_types.add(str(ftype))
            if dk:
                counts.setdefault(str(ftype), set()).add(dk)
    missing = []
    for item in (missing_formats or []):
        if item not in missing:
            missing.append(item)
    requested = []
    if isinstance(requested_types, dict):
        _requested_items = list(requested_types.items())
    else:
        _requested_items = list(requested_types or [])
    for req in _requested_items:
        if isinstance(req, (tuple, list)) and len(req) >= 2:
            requested.append((str(req[0]), str(req[1])))
        elif isinstance(req, dict):
            requested.append((str(req.get("format") or req.get("name") or ""),
                              str(req.get("type") or req.get("file_type") or "")))
        else:
            requested.append((str(req), str(req)))
    if not moves:
        _expected_total = 0
        if isinstance(expected_counts, dict):
            for _value in expected_counts.values():
                try:
                    _expected_total += int(_value)
                except (TypeError, ValueError):
                    _expected_total += 1
        elif expected_counts is not None:
            try:
                _expected_total = int(expected_counts)
            except (TypeError, ValueError):
                _expected_total = 0
        if _expected_total > 0 or _requested_items or require_xlsx:
            errors.append(
                "Plan de publicación vacío: se esperaban archivos en el "
                "staging y no hay ninguno; no se publica nada.")
    for fmt_name, ftype in requested:
        if ftype not in present_types and fmt_name not in missing:
            missing.append(fmt_name)
    for fmt_name in missing:
        errors.append(
            "Formato solicitado no generado: %s; revisa el motor de "
            "exportación y vuelve a intentarlo." % fmt_name)
    if require_xlsx and "changes_xlsx" not in present_types:
        errors.append(
            "No se generó el Excel de cambios solicitado (changes_xlsx); "
            "no se publica ningún archivo hasta que el lote esté completo.")
    if isinstance(expected_counts, dict):
        for ftype, expected in expected_counts.items():
            actual = len(counts.get(str(ftype), set()))
            try:
                expected_int = int(expected)
            except (TypeError, ValueError):
                errors.append(
                    "Conteo esperado inválido para %s: %r." % (ftype, expected))
                continue
            if actual != expected_int:
                errors.append(
                    "Conteo inconsistente para %s: se esperaban %s archivo(s) "
                    "y hay %s en el staging." % (ftype, expected, actual))
    elif expected_counts is not None:
        try:
            expected_total = int(expected_counts)
        except (TypeError, ValueError):
            expected_total = None
        if expected_total is None:
            errors.append(
                "Conteo esperado inválido: %r." % (expected_counts,))
        elif len(moves) != expected_total:
            errors.append(
                "Conteo inconsistente: se esperaban %s archivo(s) y hay %s "
                "en el staging." % (expected_total, len(moves)))
    return {"ok": not errors, "errors": errors, "missing_formats": missing}


def publish_plan_reversible(plan, *, staging_dir=None):
    """Publica todos los movimientos; si uno falla, revierte todo.

    Respalda cada destino reemplazado en ``._autocarta_rollback_<token>``
    junto a su carpeta durante la corrida. Al éxito elimina respaldos y
    el staging; ante un fallo restaura los originales y borra lo creado,
    sin tocar ningún otro archivo del destino. Si restaurar también
    falla, conserva los respaldos no restaurados con journal
    ``RECOVERY_NEEDED`` y lanza :class:`PublishPlanError` con
    ``recovery_needed=True`` y ``unrestored_files`` detallados.
    """
    moves = list(plan or [])
    token = uuid.uuid4().hex[:12]
    backup_dirs: set[str] = set()
    done = []

    def _backup_dir(parent: str) -> str:
        path = os.path.join(parent, "._autocarta_rollback_%s" % token)
        os.makedirs(path, exist_ok=True)
        backup_dirs.add(path)
        return path

    def _cleanup_backups():
        for path in backup_dirs:
            shutil.rmtree(path, ignore_errors=True)

    def _cleanup_restored_copies(restored):
        # Solo respaldos de archivos ya restaurados (vía copy2); jamás
        # los respaldos de archivos sin restaurar.
        for entry in restored:
            backup = entry.get("backup_path") or ""
            if backup and os.path.isfile(backup):
                try:
                    os.remove(backup)
                except OSError:
                    continue

    def _write_recovery_journal(unrestored, restored, original_exc):
        journal_dirs = []
        for entry in unrestored:
            backup = entry.get("backup_path") or ""
            bdir = os.path.dirname(backup) if backup else ""
            if bdir and bdir not in journal_dirs:
                journal_dirs.append(bdir)
        for path in sorted(backup_dirs):
            if path not in journal_dirs:
                journal_dirs.append(path)
        if not journal_dirs:
            for entry in unrestored:
                parent = os.path.dirname(entry.get("dst_path") or "")
                if parent:
                    bdir = os.path.join(
                        parent, "._autocarta_rollback_%s" % token)
                    backup_dirs.add(bdir)
                    if bdir not in journal_dirs:
                        journal_dirs.append(bdir)
        payload = {
            "state": "RECOVERY_NEEDED",
            "status": "RECOVERY_NEEDED",
            "token": token,
            "error": str(original_exc),
            "unrestored_files": unrestored,
            "failed_restores": unrestored,
            "restored_files": restored,
            "backup_dirs": sorted(backup_dirs),
        }
        written = []
        for bdir in journal_dirs:
            try:
                os.makedirs(bdir, exist_ok=True)
                target = os.path.join(bdir, "RECOVERY_NEEDED.json")
                with open(target, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False,
                              indent=2, sort_keys=True)
                    fh.write("\n")
                written.append(target)
            except OSError as jexc:
                payload.setdefault("journal_errors", []).append(
                    "%s: %s" % (bdir, jexc))
        payload["journal_paths"] = written
        return written

    def _rollback():
        restored = []
        unrestored = []
        for move, replaced, backup in reversed(done):
            dst = move.dst_path
            if replaced:
                if not backup or not os.path.isfile(backup):
                    unrestored.append({
                        "dst_path": dst, "destination": dst,
                        "backup_path": backup or "",
                        "error": "respaldo no disponible o no encontrado",
                    })
                    continue
                last_error = None
                ok = False
                try:
                    os.replace(backup, dst)
                    ok = os.path.isfile(dst)
                    if not ok:
                        last_error = OSError(
                            "la restauración no dejó el archivo destino")
                except OSError as exc:
                    last_error = exc
                    # Reintentos breves por copy2 ante locks transitorios
                    # (antivirus/Explorador); el respaldo queda intacto
                    # hasta verificar que el destino restauró.
                    for delay in (0.05, 0.1):
                        time.sleep(delay)
                        try:
                            shutil.copy2(backup, dst)
                            if (os.path.isfile(dst) and os.path.getsize(dst)
                                    == os.path.getsize(backup)):
                                ok = True
                                break
                            last_error = OSError(
                                "verificación de restauración fallida: "
                                "tamaño destino != respaldo")
                        except OSError as copy_exc:
                            last_error = copy_exc
                if ok:
                    restored.append({
                        "dst_path": dst, "destination": dst,
                        "backup_path": backup,
                    })
                else:
                    unrestored.append({
                        "dst_path": dst, "destination": dst,
                        "backup_path": backup,
                        "error": (str(last_error) if last_error
                                  else "error desconocido al restaurar"),
                    })
            else:
                last_error = None
                ok = False
                for attempt in range(3):
                    try:
                        os.remove(dst)
                        ok = True
                        break
                    except FileNotFoundError:
                        ok = True
                        break
                    except OSError as exc:
                        last_error = exc
                        if attempt < 2:
                            time.sleep(0.05 * (attempt + 1))
                if ok:
                    restored.append({
                        "dst_path": dst, "destination": dst,
                        "backup_path": backup or "",
                    })
                else:
                    unrestored.append({
                        "dst_path": dst, "destination": dst,
                        "backup_path": backup or "",
                        "error": (str(last_error) if last_error else
                                  "error desconocido al retirar el archivo creado"),
                    })
        return restored, unrestored

    try:
        for move in moves:
            src = os.path.abspath(str(move.src_path))
            dst = os.path.abspath(str(move.dst_path))
            parent = os.path.dirname(dst)
            if parent:
                os.makedirs(parent, exist_ok=True)
            replaced = os.path.lexists(dst)
            backup = None
            if replaced:
                backup = os.path.join(_backup_dir(parent), os.path.basename(dst))
                shutil.copy2(dst, backup)
            os.replace(src, dst)
            done.append((move, replaced, backup))
    except Exception as exc:
        restored, unrestored = _rollback()
        if unrestored:
            _cleanup_restored_copies(restored)
            journal_paths = _write_recovery_journal(unrestored, restored, exc)
            first_backup = unrestored[0].get("backup_path") or ""
            backup_dir = (os.path.dirname(first_backup) if first_backup
                          else (sorted(backup_dirs)[0] if backup_dirs else ""))
            details = "; ".join(
                "«%s» (respaldo: «%s»: %s)" % (
                    item.get("dst_path", ""),
                    item.get("backup_path") or "(sin respaldo)",
                    item.get("error", ""))
                for item in unrestored)
            if journal_paths:
                journal_txt = " (journal de recuperación: %s)" % "; ".join(
                    "«%s»" % p for p in journal_paths)
            else:
                journal_txt = (" (no se pudo escribir el journal "
                               "RECOVERY_NEEDED; conserva los respaldos "
                               "igualmente)")
            msg = (
                "No se pudo publicar la exportación y la restauración "
                "quedó incompleta (RECOVERY_NEEDED): no se pudo restaurar "
                "%s. La carpeta destino quedó modificada parcialmente y "
                "la recuperación está pendiente de restauración. Los "
                "respaldos de los archivos sin restaurar quedaron "
                "conservados intactos en «%s»%s para recuperación "
                "posterior; conserva esa carpeta de respaldos hasta "
                "recuperarla (detalle del fallo original: %s)."
                % (details, backup_dir or "(ver journal)", journal_txt, exc))
            raise PublishPlanError(
                msg, recovery_needed=True, unrestored_files=unrestored,
                failed_restores=unrestored, backup_dir=backup_dir or None,
                backup_dirs=sorted(backup_dirs), restored_files=restored,
                journal_paths=journal_paths) from exc
        _cleanup_backups()
        raise PublishPlanError(
            "No se pudo publicar la exportación y se restauró la carpeta "
            "destino tal como estaba; no se modificó la carpeta destino "
            "(%s)." % exc, recovery_needed=False, restored_files=restored,
            unrestored_files=[], failed_restores=[]) from exc

    _cleanup_backups()
    if staging_dir:
        staging_abs = os.path.abspath(str(staging_dir))
        prefix = staging_abs + os.sep
        if os.path.isdir(staging_abs) and not any(
                os.path.abspath(str(m.dst_path)).startswith(prefix) for m in moves):
            shutil.rmtree(staging_abs, ignore_errors=True)
    return {
        "ok": True,
        "created": [m.dst_path for m, r, _b in done if not r],
        "replaced": [{"src_path": m.src_path, "dst_path": m.dst_path,
                      "backup_name": os.path.basename(b) if b else ""}
                     for m, r, b in done if r],
        "moves": [{"src_path": m.src_path, "dst_path": m.dst_path,
                   "template_id": m.template_id,
                   "template_slug": m.template_slug,
                   "file_type": m.file_type} for m, _r, _b in done],
    }
