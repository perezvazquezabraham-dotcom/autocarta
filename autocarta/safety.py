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
import json
import os
import re
import sqlite3
import tempfile
import time
from collections import deque
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

__all__ = [
    "SafetyViolationError",
    "WorkspaceAlreadyOpenError",
    "WorkspaceInstanceLock",
    "acquire_workspace_lock",
    "canonical_path",
    "is_same_file_or_path",
    "assert_not_master_file",
    "is_within",
    "assert_safe_write_path",
    "assert_safe_delete_path",
    "auto_backup_db",
    "detect_photoshop_installations",
    "clear_photoshop_detection_cache",
]


class SafetyViolationError(RuntimeError):
    """Una operacion de archivo viola las guardas de seguridad portables."""


class WorkspaceAlreadyOpenError(RuntimeError):
    """Otra instancia de AutoCarta ya tiene bloqueado el workspace."""

    def __init__(self, lock_path: str, holder_pid: int | None = None):
        self.lock_path = str(lock_path)
        self.holder_pid = holder_pid
        holder = f" (PID {holder_pid})" if holder_pid is not None else ""
        super().__init__(f"AutoCarta ya está abierta en esta carpeta: {self.lock_path}{holder}")


class WorkspaceInstanceLock:
    """Bloqueo exclusivo por workspace que el sistema operativo libera al morir."""

    def __init__(self, workspace_root: str):
        workspace = os.path.abspath(os.path.realpath(os.fspath(workspace_root)))
        data_dir = os.path.join(workspace, "data")
        os.makedirs(data_dir, exist_ok=True)
        self.lock_path = os.path.join(data_dir, ".autocarta.lock")
        self._file = None

    @staticmethod
    def _read_holder_pid(lock_path: str) -> int | None:
        try:
            with open(lock_path, "rb") as fh:
                if os.name == "nt":
                    fh.seek(1)
                    raw = b"{" + fh.read()
                else:
                    raw = fh.read()
            data = json.loads(raw.decode("utf-8"))
            pid = data.get("pid")
            return pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None
        except (OSError, ValueError, TypeError, UnicodeError, AttributeError):
            return None

    @staticmethod
    def _unlock(fh) -> None:
        with suppress(OSError):
            fh.seek(0)
            if os.name == "nt":
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def acquire(self) -> WorkspaceInstanceLock:
        if self._file is not None:
            return self
        payload = json.dumps(
            {"pid": os.getpid(), "started_at": datetime.now(timezone.utc).isoformat()},
            separators=(",", ":"),
        ).encode("utf-8")
        fh = open(self.lock_path, "a+b")
        locked = False
        try:
            if os.name == "nt":
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    with suppress(OSError):
                        os.write(fh.fileno(), payload)
                        os.fsync(fh.fileno())
            fh.seek(0)
            try:
                if os.name == "nt":
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise WorkspaceAlreadyOpenError(
                    self.lock_path, self._read_holder_pid(self.lock_path)
                ) from exc
            locked = True
            fh.seek(0)
            fh.truncate(0)
            fh.write(payload)
            fh.flush()
        except WorkspaceAlreadyOpenError:
            with suppress(OSError):
                fh.close()
            raise
        except Exception:
            if locked:
                self._unlock(fh)
            with suppress(OSError):
                fh.close()
            raise
        self._file = fh
        return self

    def release(self) -> None:
        fh = self._file
        if fh is None:
            return
        self._file = None
        self._unlock(fh)
        with suppress(OSError):
            fh.close()

    def __enter__(self) -> WorkspaceInstanceLock:
        return self.acquire()

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self.release()
        return False


def acquire_workspace_lock(workspace_root: str) -> WorkspaceInstanceLock:
    return WorkspaceInstanceLock(workspace_root).acquire()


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
        if is_same_file_or_path(target, prot) or target == pn or is_within(target, pn):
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


# --- Busqueda acotada de Photoshop portatil ---------------------------------
# Presupuesto estricto para no frenar ``get_bootstrap()``: nada de subprocesos,
# solo ``os.scandir`` con tope de profundidad, carpetas y tiempo.
_PORTABLE_MAX_DEPTH = 3
_PORTABLE_MAX_DIRS = 400
_PORTABLE_MAX_SECONDS = 1.2
_PORTABLE_CACHE_TTL_S = 60.0
_PORTABLE_EMPTY_CACHE_TTL_S = 3.0
_PORTABLE_DISK_CACHE_TTL_S = 6.0 * 60.0 * 60.0
_PORTABLE_DISK_CACHE_NAME = "photoshop_portable_v1.json"
_PORTABLE_IGNORED_DIRS = frozenset({
    "windows", "program files", "program files (x86)", "programdata", "appdata",
    ".git", "node_modules", "$recycle.bin", "system volume information",
    "out", "compiled", "runtime", "backups", "exports", "entregas",
})
_PORTABLE_PRIORITY_WORDS = (
    "photoshop", "adobe", "onedrive", "portable", "programas", "apps",
    "diseno", "diseño", "descargas", "downloads", "herramientas", "tools",
)
# Clave -> (marca de tiempo monotona, rutas de Photoshop.exe encontradas).
_PORTABLE_PS_CACHE: dict[str, tuple[float, list[str]]] = {}
# Clave -> (marca de tiempo monotona, raices existentes) para no repetir isdir.
_PORTABLE_ROOTS_CACHE: dict[str, tuple[float, list[str]]] = {}
_PHOTOSHOP_RESULT_CACHE: dict[tuple[str, ...], tuple[float, list[dict]]] = {}
_PHOTOSHOP_RESULT_TTL_S = 5.0


def _portable_disk_cache_paths() -> list[str]:
    local = os.environ.get("LOCALAPPDATA")
    roots = [local, tempfile.gettempdir()] if local else [tempfile.gettempdir()]
    return list(dict.fromkeys(
        os.path.abspath(os.path.join(root, "AutoCarta", "cache", _PORTABLE_DISK_CACHE_NAME))
        for root in roots))


def clear_photoshop_detection_cache() -> None:
    """Vacia la cache del escaneo portatil (util en pruebas o tras mover carpetas)."""
    _PORTABLE_PS_CACHE.clear()
    _PORTABLE_ROOTS_CACHE.clear()
    _PHOTOSHOP_RESULT_CACHE.clear()
    try:
        paths = _portable_disk_cache_paths()
    except (OSError, ValueError):
        paths = []
    for path in paths:
        with suppress(OSError):
            os.remove(path)


def _portable_scan_drives(workspace_dir=None) -> list[str]:
    """Unidades fijas o removibles existentes, empezando por la del workspace."""
    letters: list[str] = []
    if workspace_dir:
        drive, _ = os.path.splitdrive(os.path.abspath(str(workspace_dir)))
        if drive:
            letters.append(drive.upper())
    for letter in ("C:", "D:", "E:", "F:"):
        if letter not in letters:
            letters.append(letter)
    usable: list[str] = []
    for drive in letters:
        try:
            if not os.path.isdir(drive + os.sep):
                continue
            if os.name == "nt":
                kind = ctypes.windll.kernel32.GetDriveTypeW(drive + "\\")
                if kind not in (2, 3):  # DRIVE_REMOVABLE, DRIVE_FIXED
                    continue
        except Exception:
            continue
        usable.append(drive)
    return usable


def _portable_search_roots(workspace_dir=None) -> list[str]:
    """Raices razonables, existentes y sin duplicados, cacheadas por proceso."""
    key = os.path.normcase(os.path.abspath(str(workspace_dir))) if workspace_dir else ""
    cached = _PORTABLE_ROOTS_CACHE.get(key)
    now = time.monotonic()
    if cached:
        ttl = _PORTABLE_CACHE_TTL_S if cached[1] else _PORTABLE_EMPTY_CACHE_TTL_S
        if now - cached[0] < ttl:
            return list(cached[1])
    roots = _build_portable_roots(workspace_dir)
    _PORTABLE_ROOTS_CACHE[key] = (time.monotonic(), list(roots))
    return roots


def _build_portable_roots(workspace_dir=None) -> list[str]:
    roots: list[str] = []
    seen: set[str] = set()

    def add(path) -> None:
        if not path:
            return
        try:
            abspath = os.path.abspath(str(path))
        except (OSError, ValueError):
            return
        if not os.path.isdir(abspath):
            return
        key = os.path.normcase(abspath)
        if key in seen:
            return
        seen.add(key)
        roots.append(abspath)

    if workspace_dir:
        try:
            ws = os.path.abspath(str(workspace_dir))
        except (OSError, ValueError):
            ws = ""
        if ws:
            add(ws)
            add(os.path.dirname(ws))
            add(os.path.dirname(os.path.dirname(ws)))

    for drive in _portable_scan_drives(workspace_dir):
        for sub in ("Descargas", "Downloads", "Portable", "Programas", "Adobe"):
            add(os.path.join(drive + os.sep, sub))

    for var in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        add(os.environ.get(var))

    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    if home:
        for sub in ("Downloads", "Descargas", "Desktop", "Escritorio",
                    "Documents", "Documentos"):
            add(os.path.join(home, sub))
        add(home)

    return roots


def _portable_keyword_dir(name: str) -> bool:
    low = name.lower()
    return any(word in low for word in _PORTABLE_PRIORITY_WORDS)


def _scan_portable_photoshop(roots) -> list[str]:
    """BFS acotado: encuentra ``Photoshop.exe`` directo dentro de las carpetas visitadas."""
    found: list[str] = []
    deadline = time.monotonic() + _PORTABLE_MAX_SECONDS
    seen_dirs: set[str] = set()
    dirs_left = _PORTABLE_MAX_DIRS

    # shortcut: el presupuesto se comparte entre raices; una raiz lenta puede
    # agotarlo. Subir max_dirs o repartirlo por raiz si aparece un equipo con
    # Descargas gigantes y Photoshop en otra unidad.
    for root in roots:
        if dirs_left <= 0 or time.monotonic() >= deadline:
            break
        root_key = os.path.normcase(root)
        if root_key in seen_dirs:
            continue
        seen_dirs.add(root_key)
        queue: deque[tuple[str, int]] = deque([(root, 0)])
        while queue and dirs_left > 0 and time.monotonic() < deadline:
            folder, depth = queue.popleft()
            dirs_left -= 1
            try:
                if os.path.isfile(os.path.join(folder, "Photoshop.exe")):
                    found.append(os.path.join(folder, "Photoshop.exe"))
                    continue
            except OSError:
                pass
            if depth >= _PORTABLE_MAX_DEPTH:
                continue
            try:
                with os.scandir(folder) as entries:
                    subdirs: list[tuple[str, str]] = []
                    for entry in entries:
                        try:
                            if not entry.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        if entry.name.lower() in _PORTABLE_IGNORED_DIRS:
                            continue
                        subdirs.append((entry.name, entry.path))
            except OSError:
                continue
            if depth == 0:
                chosen = subdirs  # cualquier subcarpeta directa de la raiz
            else:
                chosen = [s for s in subdirs if _portable_keyword_dir(s[0])]
                if not chosen and depth == 1 and len(subdirs) <= 12:
                    chosen = subdirs  # pocas carpetas: bajar a buscar palabras clave
            for _name, path in chosen:
                key = os.path.normcase(path)
                if key in seen_dirs:
                    continue
                seen_dirs.add(key)
                queue.append((path, depth + 1))
    return found


def _portable_photoshop_exes(roots) -> list[str]:
    """Cache por proceso y disco; en disco solo reverifica los EXE encontrados."""
    normalized_roots = [os.path.normcase(os.path.abspath(r)) for r in roots]
    key = "|".join(normalized_roots)
    cached = _PORTABLE_PS_CACHE.get(key)
    now = time.monotonic()
    if cached:
        ttl = _PORTABLE_CACHE_TTL_S if cached[1] else _PORTABLE_EMPTY_CACHE_TTL_S
        if now - cached[0] < ttl:
            return list(cached[1])

    # Las raices de pruebas no deben compartir resultados con el usuario real.
    try:
        temp_root = os.path.normcase(os.path.abspath(tempfile.gettempdir()))
    except (OSError, ValueError):
        temp_root = ""
    disk_cache = (bool(temp_root) and not os.environ.get("PYTEST_CURRENT_TEST") and not any(
        root == temp_root or root.startswith(temp_root + os.sep)
        for root in normalized_roots))
    if disk_cache:
        try:
            cache_paths = _portable_disk_cache_paths()
        except (OSError, ValueError):
            cache_paths = []
        for cache_path in cache_paths:
            try:
                with open(cache_path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if not isinstance(data, dict) or data.get("roots") != key:
                    continue
                exes = data.get("exes")
                saved_at = float(data["saved_at"])
                age = time.time() - saved_at
                if (not isinstance(exes, list)
                        or not all(isinstance(exe, str) for exe in exes)
                        or not 0.0 <= age < _PORTABLE_DISK_CACHE_TTL_S
                        or not all(os.path.isfile(exe) for exe in exes)):
                    continue
                _PORTABLE_PS_CACHE[key] = (time.monotonic(), list(exes))
                return list(exes)
            except (OSError, ValueError, TypeError, KeyError):
                continue

    exes = _scan_portable_photoshop(roots)
    _PORTABLE_PS_CACHE[key] = (time.monotonic(), list(exes))
    if disk_cache:
        payload = {"roots": key, "saved_at": time.time(), "exes": list(exes)}
        for cache_path in cache_paths:
            tmp_path = None
            try:
                os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                with tempfile.NamedTemporaryFile(
                        "w", encoding="utf-8", dir=os.path.dirname(cache_path),
                        prefix=".photoshop-portable-", suffix=".tmp", delete=False) as fh:
                    tmp_path = fh.name
                    json.dump(payload, fh, ensure_ascii=False)
                os.replace(tmp_path, cache_path)
                break
            except (OSError, ValueError, TypeError):
                if tmp_path:
                    with suppress(OSError):
                        os.remove(tmp_path)
    return exes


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
      1. ``photoshop_exe`` guardado en ``<workspace>/config.json`` (boton Ubicar).
      2. Variable ``AUTOCARTA_PHOTOSHOP_EXE`` (eleccion explicita del usuario).
      3. Instalaciones estandar (Program Files, registro de Windows).
      4. Busqueda portatil acotada y rapida (sin variables ni rutas fijas): BFS
         con tope de profundidad (3), carpetas (400) y tiempo (0.35 s), sin
         seguir symlinks y con cache por proceso. Cubre ``Descargas``,
         ``Downloads``, ``Portable``, OneDrive y el perfil del usuario.

    Nunca lanza subprocesos ni mata procesos: solo ``os.scandir`` /
    ``os.path.isfile`` y una cache en memoria.
    """
    results: list[dict] = []
    seen: set[str] = set()
    cfg_exe = _configured_photoshop_exe(workspace_dir)
    env_exe = (os.environ.get("AUTOCARTA_PHOTOSHOP_EXE") or "").strip().strip('"')
    cache_key = (
        os.path.normcase(os.path.abspath(str(workspace_dir))) if workspace_dir else "",
        cfg_exe,
        env_exe,
        os.environ.get("ProgramFiles") or "",
        os.environ.get("ProgramFiles(x86)") or "",
    )
    cached = _PHOTOSHOP_RESULT_CACHE.get(cache_key)
    if cached and time.monotonic() - cached[0] < _PHOTOSHOP_RESULT_TTL_S:
        stale = [item for item in cached[1]
                 if item.get("exists") and not os.path.isfile(item["exe_path"])]
        if stale:
            _PHOTOSHOP_RESULT_CACHE.pop(cache_key, None)
            if any(item.get("source") == "portable" for item in stale):
                _PORTABLE_PS_CACHE.clear()
        else:
            return [dict(item) for item in cached[1]]

    def add(name, exe, source):
        exe = os.path.abspath(str(exe))
        try:
            key = canonical_path(exe)
        except (OSError, ValueError):
            key = os.path.normcase(exe)
        if key in seen:
            return
        seen.add(key)
        results.append({
            "name": name, "exe_path": exe, "year": _year_from_name(name),
            "source": source, "exists": os.path.isfile(exe),
        })

    if cfg_exe:
        add(os.path.basename(os.path.dirname(cfg_exe)) or "Photoshop (configurado)",
            cfg_exe, "config")

    if env_exe:
        add(os.path.basename(os.path.dirname(env_exe)) or "Photoshop (env)",
            env_exe, "env")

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

    # Busqueda portatil acotada: Descargas/Downloads/Portable/OneDrive/perfil.
    # El resultado se cachea por proceso para que las llamadas siguientes sean
    # instantaneas y nunca frenen el arranque de la app.
    try:
        for exe in _portable_photoshop_exes(_portable_search_roots(workspace_dir)):
            add(os.path.basename(os.path.dirname(exe)) or "Photoshop", exe, "portable")
    except Exception:
        pass

    def rank(item):
        if item["source"] == "config":
            return (0, 0, item["name"])
        if item["source"] == "env":
            return (1, 0, item["name"])
        if item["source"] == "registry":
            return (3, item["year"] or 9999, item["name"])
        if item["year"] == 2019:
            return (2, 0, item["name"])
        return (2, item["year"] or 9999, item["name"])

    results.sort(key=rank)
    _PHOTOSHOP_RESULT_CACHE[cache_key] = (time.monotonic(), [dict(item) for item in results])
    return results