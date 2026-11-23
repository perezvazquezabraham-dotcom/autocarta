"""Guardia de seguridad de AutoCarta Portable (Fase 5A).

Garantias duras y verificables para la PC de la oficina (sin admin):

* Cero escrituras fuera de la carpeta portable (``allowed_roots``).
* Cero escrituras en rutas de sistema (Windows, Program Files, ProgramData,
  System32) y cero danos a archivos maestros protegidos.
* Borrado permitido UNICAMENTE dentro de la carpeta portable de la app.
* Backups de SQLite con ``sqlite3.Connection.backup`` y rotacion acotada.
* Deteccion de Photoshop en SOLO LECTURA (nunca mata procesos ajenos).

Este modulo no importa ``socket`` ni ``http.server`` ni escribe en el
registro de Windows: es filesystem puro + sqlite3.
"""
from __future__ import annotations

import ctypes
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

__all__ = [
    "SafetyViolationError",
    "canonical_path",
    "is_same_file_or_path",
    "assert_not_master_file",
    "is_within",
    "assert_safe_write_path",
    "assert_safe_delete_path",
    "auto_backup_db",
    "detect_photoshop_installations",
]


class SafetyViolationError(RuntimeError):
    """Una operacion de archivo viola las guardas de seguridad portables."""


_SYSTEM_ROOTS = (
    r"C:\Windows",
    r"C:\Program Files",
    r"C:\Program Files (x86)",
    r"C:\ProgramData",
)
_SYSTEM_COMPONENTS = {"system32", "syswow64"}
_BACKUP_PREFIX = "autocarta_db_"
_BACKUP_SUFFIX = ".sqlite"


def _win_long_path(path: str) -> str:
    """Resuelve nombres cortos 8.3 de Windows (p. ej. MAESTR~1\\ORIGIN~1.TIF) a su ruta larga."""
    if os.name != "nt" or not path:
        return path
    try:
        fn = ctypes.windll.kernel32.GetLongPathNameW
        buf_len = fn(path, None, 0)
        if buf_len > 0:
            buf = ctypes.create_unicode_buffer(buf_len + 1)
            out_len = fn(path, buf, buf_len + 1)
            if out_len > 0:
                return buf.value
    except Exception:
        pass
    return path


def _strip_win_trailing_dots_spaces(path: str) -> str:
    """En NTFS, los espacios y puntos finales en un nombre se ignoran ('a.tif.' == 'a.tif')."""
    if os.name != "nt" or not path:
        return path
    drive, tail = os.path.splitdrive(path)
    leading = tail.startswith(os.sep) or tail.startswith("/")
    parts = [p for p in re.split(r"[\\/]+", tail) if p]
    cleaned = []
    for p in parts:
        if p in (".", ".."):
            cleaned.append(p)
        else:
            s = p.rstrip(" .")
            cleaned.append(s if s else p)
    prefix = drive + (os.sep if leading else "")
    return os.path.join(prefix, *cleaned) if cleaned else (prefix or path)


def canonical_path(path) -> str:
    """Normaliza una ruta resolviendo symlinks, junctions, rutas cortas 8.3, mayúsculas y puntos finales."""
    raw = os.path.abspath(str(path))
    if os.name == "nt":
        raw = _strip_win_trailing_dots_spaces(raw)
        if os.path.exists(raw):
            resolved = _win_long_path(os.path.realpath(raw))
        else:
            tail_parts: list[str] = []
            cur = raw
            while cur and not os.path.exists(cur):
                parent, leaf = os.path.split(cur)
                if not leaf or parent == cur:
                    break
                tail_parts.append(leaf)
                cur = parent
            base = _win_long_path(os.path.realpath(cur)) if cur and os.path.exists(cur) else cur
            resolved = os.path.join(base, *reversed(tail_parts)) if tail_parts else base
        resolved = _strip_win_trailing_dots_spaces(resolved)
    else:
        resolved = os.path.realpath(raw)
    return os.path.normcase(os.path.normpath(resolved))


def is_same_file_or_path(path_a, path_b) -> bool:
    """``True`` si dos rutas apuntan al mismo archivo (exacto, mayúsculas, 8.3, symlink, hardlink)."""
    if not path_a or not path_b:
        return False
    sa, sb = str(path_a).strip(), str(path_b).strip()
    if not sa or not sb:
        return False
    try:
        if os.path.exists(sa) and os.path.exists(sb) and os.path.samefile(sa, sb):
            return True
    except OSError:
        pass
    try:
        if canonical_path(sa) == canonical_path(sb):
            return True
    except (OSError, ValueError):
        pass
    try:
        ra = os.path.normcase(os.path.realpath(os.path.abspath(sa)))
        rb = os.path.normcase(os.path.realpath(os.path.abspath(sb)))
        if ra == rb:
            return True
    except (OSError, ValueError):
        pass
    return False


def assert_not_master_file(target_path, master_paths) -> None:
    """Lanza ``SafetyViolationError`` si ``target_path`` coincide con algún archivo maestro."""
    if not target_path:
        return
    for master in master_paths or ():
        if master and is_same_file_or_path(target_path, master):
            raise SafetyViolationError(
                f"Operación bloqueada: el destino sobrescribiría el archivo maestro original: {master}"
            )


def _norm(path) -> str:
    return canonical_path(path)


def is_within(path, allowed_root) -> bool:
    """``True`` si ``path`` (realpath) esta dentro de ``allowed_root``.

    Usa ``os.path.realpath`` + ``os.path.commonpath``; unidades distintas
    (ValueError de commonpath) devuelven ``False`` en lugar de explotar.
    """
    try:
        if not str(path).strip() or not str(allowed_root).strip():
            return False
        p, r = _norm(path), _norm(allowed_root)
        return os.path.commonpath([p, r]) == r
    except (ValueError, TypeError):
        return False


def _is_system_path(path) -> bool:
    n = _norm(path)
    for root in _SYSTEM_ROOTS:
        if is_within(n, root):
            return True
    parts = re.split(r"[\\/]+", n)
    return any(p in _SYSTEM_COMPONENTS for p in parts)


def assert_safe_write_path(target_path, allowed_roots, protected_paths=()) -> str:
    """Valida un destino de escritura; devuelve la ruta real normalizada.

    Lanza ``SafetyViolationError`` si el destino:
      * coincide con (o vive dentro de) un archivo/carpeta maestro protegido,
      * apunta a una ruta de sistema (Windows / Program Files / ProgramData /
        System32),
      * o no esta estrictamente dentro de alguno de los ``allowed_roots``.
    """
    target = _norm(target_path)
    for prot in protected_paths or ():
        pn = _norm(prot)
        if target == pn or is_within(target, pn):
            raise SafetyViolationError(
                f"Escritura bloqueada: el destino toca un maestro protegido: {prot}")
    if _is_system_path(target):
        raise SafetyViolationError(
            f"Escritura bloqueada: ruta de sistema prohibida: {target_path}")
    roots = list(allowed_roots or ())
    if not roots or not any(is_within(target, r) for r in roots):
        raise SafetyViolationError(
            f"Escritura bloqueada: {target_path} esta fuera de las carpetas "
            f"permitidas ({', '.join(str(r) for r in roots) or 'ninguna'})")
    return target


def assert_safe_delete_path(target_path, app_workspace_dir) -> str:
    """Solo permite borrar temporales/backups DENTRO de la carpeta portable.

    Nunca fuera de ``app_workspace_dir`` y nunca la propia carpeta raiz.
    """
    target, workspace = _norm(target_path), _norm(app_workspace_dir)
    if target == workspace:
        raise SafetyViolationError(
            "Borrado bloqueado: no se puede borrar la carpeta portable completa")
    if not is_within(target, workspace):
        raise SafetyViolationError(
            f"Borrado bloqueado: {target_path} esta fuera de la carpeta "
            f"portable de la app ({app_workspace_dir})")
    return target


def auto_backup_db(db_path, backups_dir, max_backups: int = 20) -> str:
    """Copia segura de SQLite con ``Connection.backup`` dentro de ``backups_dir``.

    Rota unicamente los backups antiguos de ``backups_dir`` (nunca toca nada
    fuera). Devuelve la ruta del backup nuevo. Pensado para llamarse ANTES de
    cada importacion de Excel o edicion masiva.
    """
    db = os.path.abspath(str(db_path))
    if not os.path.isfile(db):
        raise FileNotFoundError(f"BD inexistente para respaldar: {db_path}")
    bdir = os.path.abspath(str(backups_dir))
    if _is_system_path(bdir):
        raise SafetyViolationError(
            f"Backups bloqueados: carpeta de sistema prohibida: {backups_dir}")
    os.makedirs(bdir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    dest_path = os.path.join(bdir, f"{_BACKUP_PREFIX}{stamp}{_BACKUP_SUFFIX}")
    src = sqlite3.connect(Path(db).as_uri() + "?mode=ro", uri=True)
    dst = sqlite3.connect(dest_path)
    try:
        src.backup(dst)
        check = dst.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        dst.close()
        src.close()
    if check != "ok":
        assert_safe_delete_path(dest_path, bdir)
        os.remove(dest_path)
        raise SafetyViolationError(f"Backup corrupto descartado: {dest_path}")
    if max_backups is not None and max_backups > 0:
        existing = sorted(
            f for f in os.listdir(bdir)
            if f.startswith(_BACKUP_PREFIX) and f.endswith(_BACKUP_SUFFIX))
        while len(existing) > max_backups:
            oldest = os.path.join(bdir, existing.pop(0))
            assert_safe_delete_path(oldest, bdir)
            os.remove(oldest)
    return dest_path


def _year_from_name(name: str):
    m = re.search(r"(20\d{2})", name)
    return int(m.group(1)) if m else None


def _configured_photoshop_exe(workspace_dir=None) -> str:
    """Lee ``photoshop_exe`` guardado por el usuario en ``<workspace>/config.json``."""
    if not workspace_dir:
        return ""
    cfg_path = os.path.join(os.path.abspath(str(workspace_dir)), "config.json")
    if not os.path.isfile(cfg_path):
        return ""
    try:
        import json
        with open(cfg_path, encoding="utf-8") as fh:
            data = json.load(fh)
        val = str((data or {}).get("photoshop_exe") or "").strip().strip('"')
        return val
    except Exception:
        return ""


def detect_photoshop_installations(workspace_dir=None) -> list[dict]:
    """Busca instalaciones de Adobe Photoshop en SOLO LECTURA.

    Orden de preferencia:
      1. Variable ``AUTOCARTA_PHOTOSHOP_EXE`` (eleccion explicita del usuario).
      2. ``photoshop_exe`` guardado en ``<workspace>/config.json`` (boton Ubicar).
      3. ``Adobe Photoshop CC 2019`` en ``C:\\Program Files\\Adobe\\``.
      4. Anos 2020..2026 en orden ascendente.
      5. Registro de Windows / ruta detectada por ``photoshop_bridge``.

    Nunca lanza ni mata procesos: solo ``os.listdir`` / ``os.path.isfile``.
    """
    results: list[dict] = []
    seen: set[str] = set()

    def add(name, exe, source):
        exe = os.path.abspath(str(exe))
        key = os.path.normcase(exe)
        if key in seen:
            return
        seen.add(key)
        results.append({
            "name": name, "exe_path": exe, "year": _year_from_name(name),
            "source": source, "exists": os.path.isfile(exe),
        })

    env_exe = os.environ.get("AUTOCARTA_PHOTOSHOP_EXE")
    if env_exe:
        env_exe = env_exe.strip().strip('"')
    if env_exe:
        add(os.path.basename(os.path.dirname(env_exe)) or "Photoshop (env)",
            env_exe, "env")

    cfg_exe = _configured_photoshop_exe(workspace_dir)
    if cfg_exe:
        add(os.path.basename(os.path.dirname(cfg_exe)) or "Photoshop (configurado)",
            cfg_exe, "config")

    for base in (os.environ.get("ProgramFiles") or r"C:\Program Files",
                 os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"):
        adobe_dir = os.path.join(base, "Adobe")
        if not os.path.isdir(adobe_dir):
            continue
        try:
            entries = sorted(os.listdir(adobe_dir))
        except OSError:
            entries = []
        for entry in entries:
            if "photoshop" not in entry.lower():
                continue
            exe = os.path.join(adobe_dir, entry, "Photoshop.exe")
            if os.path.isfile(exe):
                add(entry, exe, "program_files")

    try:
        from autocarta.engines.photoshop_bridge import _discover_photoshop_exe, PS_EXE
        for cand in (PS_EXE, _discover_photoshop_exe(workspace_dir)):
            if cand and os.path.isfile(cand):
                add(os.path.basename(os.path.dirname(cand)) or "Photoshop",
                    cand, "registry")
    except Exception:
        pass

    def rank(item):
        if item["source"] == "env":
            return (0, 0, item["name"])
        if item["source"] == "config":
            return (1, 0, item["name"])
        if item["source"] == "registry":
            return (3, item["year"] or 9999, item["name"])
        if item["year"] == 2019:
            return (2, 0, item["name"])
        return (2, item["year"] or 9999, item["name"])

    results.sort(key=rank)
    return results