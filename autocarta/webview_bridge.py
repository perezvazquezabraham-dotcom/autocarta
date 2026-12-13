"""Puente JS-API unico para el frontend WebView2 (Fase C).

Todo se comunica por ``pywebview`` ``js_api``: sin puertos TCP, sin
``http.server`` y sin procesos de red. Cada metodo devuelve un dict
JSON-serializable ``{ok, ...}`` y nunca lanza excepciones hacia JavaScript.

Terminologia de dominio: **brands** (marcas), **categories** (variantes de
precio: Puebla / Teziutlan / Unidades Grandes / ..., tabla ``variants``),
**menus** (desayunos / comidas / bebidas) y **templates/pages** (cartas
compiladas).
"""
from __future__ import annotations

import importlib
import logging
import os
import re
import sys
import threading
import time
import unicodedata
from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from functools import wraps

from autocarta.pricing import DEFAULT_RULE, RULES, round_price, to_decimal

logger = logging.getLogger("autocarta.bridge")
_LINKS_HISTORY_LIMIT = 50

# Claves de ``config.json`` que son estado DEL PROYECTO (no de la máquina):
# viajan con snapshots/checkpoint de sesión y se restauran reemplazando.
# Todo lo demás (photoshop_exe, masters_root, ui_state, licencia...) es
# preferencia de esta PC y NUNCA se toca al restaurar una versión.
PROJECT_STATE_CONFIG_KEYS = ("global_text_edits", "linked_complements")


class _LazyModule:
    __slots__ = ("_module_name", "_global_name")

    def __init__(self, module_name: str, global_name: str):
        self._module_name = module_name
        self._global_name = global_name

    def __getattr__(self, attribute):
        module = importlib.import_module(self._module_name)
        globals()[self._global_name] = module
        return getattr(module, attribute)

    def __setattr__(self, attribute, value):
        if attribute in ("_module_name", "_global_name"):
            object.__setattr__(self, attribute, value)
            return
        module = importlib.import_module(self._module_name)
        globals()[self._global_name] = module
        setattr(module, attribute, value)


branding = _LazyModule("autocarta.branding", "branding")
doctor = _LazyModule("autocarta.doctor", "doctor")
json = _LazyModule("json", "json")
re = _LazyModule("re", "re")
sqlite3 = _LazyModule("sqlite3", "sqlite3")
links_model = _LazyModule("autocarta.links_model", "links_model")
portion_edit = _LazyModule("autocarta.portion_edit", "portion_edit")
preview_engine = _LazyModule("autocarta.preview_engine", "preview_engine")
project_archive = _LazyModule("autocarta.project_archive", "project_archive")
safety = _LazyModule("autocarta.safety", "safety")
spreadsheet = _LazyModule("autocarta.spreadsheet", "spreadsheet")
workspace = _LazyModule("autocarta.workspace", "workspace")
IP = _LazyModule("autocarta.exporter.icc_profiles", "IP")
SE = _LazyModule("autocarta.exporter.standalone_exporter", "SE")
fonts_check = _LazyModule("autocarta.inspector.fonts_check", "fonts_check")


def __getattr__(name):
    if name == "CatalogRepository":
        from autocarta.db.repository import CatalogRepository as repository

        globals()[name] = repository
        return repository
    raise AttributeError(name)


def _external_cache_dir(workspace_dir: str, name: str):
    import tempfile

    workspace = os.path.normcase(os.path.realpath(str(workspace_dir)))
    local = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    candidates = [
        os.path.join(local, "AutoCarta", name),
        os.path.join(tempfile.gettempdir(), "AutoCarta_" + name),
    ]
    for candidate in candidates:
        candidate = os.path.abspath(candidate)
        try:
            if os.path.commonpath((workspace, os.path.normcase(os.path.realpath(candidate)))) == workspace:
                continue
            os.makedirs(candidate, exist_ok=True)
            with tempfile.TemporaryFile(dir=candidate):
                pass
            return candidate
        except (OSError, ValueError):
            continue
    return None


def _dir_size_bytes(path: str) -> int:
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


def _prune_fullres_cache(cache_base: str, max_bytes: int = 1_500_000_000,
                         keep_dir: str | None = None) -> dict:
    """LRU de ``fullres_v3``: borra las subcarpetas más viejas hasta caber."""
    import shutil

    base = os.path.realpath(str(cache_base or ""))
    if not base or not os.path.isdir(base):
        return {"ok": True, "removed_dirs": 0, "freed_bytes": 0, "total_bytes": 0}
    keep = os.path.normcase(os.path.realpath(keep_dir)) if keep_dir else ""
    base_key = os.path.normcase(base)
    entries, total = [], 0
    for name in os.listdir(base):
        path = os.path.join(base, name)
        if not os.path.isdir(path) or os.path.islink(path):
            continue
        real = os.path.normcase(os.path.realpath(path))
        if os.path.dirname(real) != base_key:
            continue
        size = _dir_size_bytes(path)
        total += size
        if keep and real == keep:
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0.0
        entries.append((mtime, path, size))
    removed = freed = 0
    for _mtime, path, size in sorted(entries):
        if total <= int(max_bytes):
            break
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.isdir(path):
            removed += 1
            freed += size
            total -= size
    return {"ok": True, "removed_dirs": removed, "freed_bytes": freed,
            "total_bytes": total}


def _sqlite_readonly(path: str):
    from pathlib import Path

    return sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)


_UNSET = object()


def _friendly_error(exc: Exception) -> str:
    """Traduce excepciones técnicas crudas a español claro para la interfaz."""
    import zipfile

    logger.debug("Error técnico: %s", exc)
    msg = str(exc).strip()
    normalized = _norm(msg)
    if any(token in normalized for token in (
        "out_dir apunta a un archivo",
        "out_dir contiene un archivo maestro",
        "out_dir dentro del directorio maestro",
        "salida fuera de out_dir",
    )):
        return (
            "La carpeta de salida no es válida o está dentro de la carpeta de archivos "
            "maestros. Elige otra carpeta y vuelve a exportar."
        )
    if "db no existe" in normalized or "manifest sin variant_id" in normalized:
        return "Falta información de la carta. Vuelve a importarla antes de continuar."
    if "valor numerico invalido" in normalized or "formula invalida" in normalized:
        return "El número o la fórmula no son válidos. Revisa el valor e inténtalo de nuevo."
    if ("fuente no instalada" in normalized
            or "ninguna fuente instalada" in normalized
            or "ninguna fuente de la capa" in normalized):
        font_name = msg.split(":", 1)[1].strip() if ":" in msg else ""
        if font_name:
            return (
                f"Falta instalar la fuente '{font_name}' para exportar con fidelidad de imprenta. "
                "Instálala o usa «Reemplazar fuentes» y vuelve a exportar."
            )
        return (
            "Falta instalar una fuente para exportar con fidelidad de imprenta. "
            "Instálala o usa «Reemplazar fuentes» y vuelve a exportar."
        )
    if isinstance(exc, zipfile.BadZipFile):
        return "El archivo está dañado o no tiene un formato válido."
    if isinstance(exc, FileNotFoundError):
        return "No se encontró el archivo indicado. Verifica que exista y no haya sido movido."
    if isinstance(exc, PermissionError):
        return (
            "No se puede acceder al archivo (puede estar abierto en Excel u otro programa). "
            "Ciérralo e inténtalo de nuevo."
        )
    if isinstance(exc, InvalidOperation):
        return "Valor numérico inválido."
    if isinstance(exc, KeyError):
        return "Faltan datos obligatorios para completar la operación."
    if isinstance(exc, sqlite3.IntegrityError):
        if "foreign key" in msg.lower():
            return "Referencia de datos inconsistente al guardar en la base de datos."
        return "Conflicto de datos duplicados al guardar en la base de datos."
    if isinstance(exc, (sqlite3.OperationalError, sqlite3.ProgrammingError)):
        return "Error al acceder a la base de datos local. Inténtalo de nuevo."
    if isinstance(exc, (TypeError, AttributeError)):
        return "Los datos recibidos no tienen el formato esperado."
    if isinstance(exc, (IndexError, ZeroDivisionError)):
        return "Ocurrió un problema al procesar los datos. Revisa la información e inténtalo de nuevo."
    if any(token in normalized for token in (
        "foreign key",
        "unique constraint",
        "sqlite",
        "badzipfile",
        "file is not a zip file",
        "[errno",
        "permissionerror",
        "traceback",
        "keyerror",
        "typeerror",
        "attributeerror",
        "indexerror",
        "zerodivisionerror",
        "invalid literal for int()",
        "object has no attribute",
        "object is not iterable",
        "int() argument must be",
        "no such file or directory",
        "division by zero",
        "list index out of range",
    )):
        return "Ocurrió un problema al procesar la información. Inténtalo de nuevo."
    return msg or "Ocurrió un error inesperado."


def _guard(func):
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        try:
            return func(self, *args, **kwargs)
        except Exception as exc:
            if not isinstance(exc, ValueError):
                logger.warning("Error en %s: %s", func.__name__, exc)
            return {"ok": False, "error": _friendly_error(exc)}
    return wrapper


def _require_license(func):
    """Frontera Sandbox Demo: sin licencia activa solo se permite el trabajo
    local (editar precios, importar el diseño propio, auditoría/preview y
    exportar JPG/PDF con marca). Todo lo que saca datos limpios de la app
    (proyecto, Excel, ZIP, snapshot exportable) o destruye trabajo
    (borrados, restauraciones, limpieza) exige licencia activa, sin bypass.
    """
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        gate = self._check_license_gate()
        if gate is not None:
            return gate
        return func(self, *args, **kwargs)
    return wrapper


def _links_locked(func):
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        with self._links_lock:
            return func(self, *args, **kwargs)
    return wrapper


def _norm(text) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", str(text or ""))
                   if not unicodedata.combining(ch)).casefold().strip()


def _canonical_product_name(value) -> str:
    """Nombre canónico normalizado (sin acentos, minúsculas, espacios colapsados)."""
    return " ".join(_norm(value).split())


def _overflow_block_message(item: dict) -> str:
    product = item.get("product_name") or item.get("display_name") or "platillo sin nombre"
    slot_id = item.get("slot_id")
    slot_key = str(item.get("slot_key") or "").strip()
    slot = f"slot {slot_id}" if slot_id is not None else (slot_key or "sin posición")
    ratio = float(item.get("fit_ratio") or 0.0)
    return (
        "Exportación bloqueada: el platillo '%s' (%s) tiene un precio que no cabe "
        "en su caja y quedaría ilegible al reducirlo (ajuste %.0f%%). %s"
        % (product, slot, ratio * 100.0, str(item.get("reason") or "").strip())
    )


_WINDOWS_RESERVED_NAMES = frozenset({"con", "prn", "aux", "nul"} | {
    f"{prefix}{number}" for prefix in ("com", "lpt") for number in range(1, 10)
})


def _slug(text) -> str:
    normalized = re.sub(r"^[a-z]:", "", _norm(text))
    slug = re.sub(r"[^a-z0-9]+", "_", normalized).strip("_")[:80].rstrip("_")
    if not slug:
        return "item"
    return "_" + slug if slug in _WINDOWS_RESERVED_NAMES else slug


def _sanitize_filename(name: str, default: str = "carta") -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "").strip())
    text = re.sub(r"\.{2,}", "", text).strip(" .")
    if text.split(".", 1)[0].rstrip(" .").casefold() in _WINDOWS_RESERVED_NAMES:
        text = "_" + text
    if len(text) > 120:
        stem, ext = os.path.splitext(text)
        if ext and len(ext) < 120:
            text = stem[:120 - len(ext)].rstrip(" .") + ext
        else:
            text = text[:120].rstrip(" .")
    return text or default


_MENU_FOLDER_LABELS = {
    "desayunos": "Desayunos", "comidas": "Comidas", "bebidas": "Bebidas",
    "cenas": "Cenas", "postres": "Postres", "vinos": "Vinos", "kids": "Kids",
}

_MENU_HINTS = (
    ("desayuno", "desayunos"), ("comida", "comidas"), ("almuerzo", "comidas"),
    ("bebida", "bebidas"), ("barra", "bebidas"), ("coctel", "bebidas"),
    ("cocteleria", "bebidas"),
    ("cena", "cenas"), ("postre", "postres"), ("vino", "vinos"),
    ("kids", "kids"), ("infantil", "kids"),
)


def _menu_folder_label(menu_type: str) -> str:
    key = _slug(menu_type or "general")
    return _MENU_FOLDER_LABELS.get(key, key.replace("_", " ").title())


def _infer_menu_type_from_text(text) -> str | None:
    low = _norm(text)
    for hint, menu in _MENU_HINTS:
        if re.search(r"\b" + re.escape(_norm(hint)) + r"s?\b", low):
            return menu
    return None


_ARCHIVE_DIR_RE = re.compile(
    r"^[\d_\-\s]*(?:respaldos?|backups?|viejos?|anteriores?|entregas?|copias?)"
    r"[\d_\-\s]*$",
    re.IGNORECASE,
)


def _is_archive_dir(name) -> bool:
    """Carpeta de respaldo/entrega: no es ciudad, sucursal ni canal."""
    return bool(_ARCHIVE_DIR_RE.match(_norm(name).strip()))


# Subcarpetas de salida/archivo que nunca son fuente al escanear un proyecto.
_SKIP_SCAN_DIRS = frozenset({
    "out", "output", "compiled", "compiled_all", "entregas", "entrega",
    "export", "exports", "exportados", "build", "dist", "tmp", "temp",
    "__pycache__", ".git", "node_modules",
    "obsoletos", "obsoleto", "old", "viejos", "viejo", "antiguos", "antiguo",
    "archivo", "archivo_viejo", "backups", "backup", "respaldos", "respaldo",
    "_respaldos", "_backup", "_old", "trash", "papelera", "descartados",
})

# Archivos que genera AutoCarta: no se re-importan como diseños del cliente.
_SKIP_SCAN_FILE_RE = re.compile(r"_(?:bg_cmyk|flat)\.tiff?$|_preview\.png$",
                                re.IGNORECASE)

# Ruido de desarrollo: se poda y no se reporta al usuario.
_SILENT_SCAN_DIRS = frozenset({"__pycache__", "node_modules"})


def _is_output_dir(name) -> bool:
    """Carpeta de salida, archivo o basura: se poda al escanear."""
    key = _norm(name).strip()
    if not key or key.startswith("."):
        return True
    return key in _SKIP_SCAN_DIRS or _is_archive_dir(key)


_MASTER_FILE_EXTS = (".tif", ".tiff", ".psd", ".psb", ".ai")
_SCAN_FILE_EXTS = _MASTER_FILE_EXTS + (".xlsx",)


def _folder_has_designs(path) -> bool:
    """¿La carpeta podada tenía diseños/Excel? Solo para avisar al usuario."""
    for _base, _dirs, names in os.walk(path):
        for name in names:
            low = name.lower()
            if low.endswith(_SCAN_FILE_EXTS) and not low.startswith(("resumen_cambios", "~$", ".")):
                return True
    return False


def _master_stem_key(value) -> str:
    """Nombre comparable sin acentos, sufijos (_editable, -copia) ni separadores."""
    stem = os.path.splitext(os.path.basename(str(value or "")))[0]
    stem = re.sub(r"(?:[\s_-]+(?:editable|copia|copy))+$", "", _norm(stem))
    return re.sub(r"[^a-z0-9]+", "", stem)


def _variant_from_rel(rel) -> str | None:
    """Ciudad/sucursal = carpeta mas profunda que NO sea canal (Comidas, Bebidas...).

    Permite importar Puebla/ + Teziutlan/ como variantes distintas al elegir la
    carpeta padre; si los archivos cuelgan directo de la raiz o solo de Comidas/
    devuelve None para conservar el comportamiento anterior (variante General).
    """
    parts = [p for p in os.path.dirname(str(rel or "")).split(os.sep) if p]
    for part in reversed(parts):
        if _is_archive_dir(part) or _infer_menu_type_from_text(part):
            continue
        return part
    return None


def _page_parity(page: dict, idx: int) -> str:
    text = str(page.get("name") or page.get("slug") or "")
    match = re.search(r"(\d+)", text)
    if match:
        return "Impares" if int(match.group(1)) % 2 == 1 else "Pares"
    low = text.lower()
    if "frente" in low:
        return "Impares"
    if "reverso" in low:
        return "Pares"
    return "Impares" if idx % 2 == 1 else "Pares"


def _page_sort_key(page: dict):
    text = str(page.get("name") or page.get("slug") or "")
    match = re.search(r"(\d+)", text)
    num = int(match.group(1)) if match else 0
    face = 1 if "reverso" in text.lower() else 0
    return (num, face, text)


def _page_number(text) -> int | None:
    match = re.search(r"\bpag(?:\.|ina)?\s*(\d+)\b", _norm(text))
    return int(match.group(1)) if match else None


_GENERIC_SECTION_RE = re.compile(
    r"^(?:nuevo|nueva|nuevos|nuevas|copia|copy|grupo|group|capa|layer|"
    r"precios|platos|texto|textos|cambios|actualizado|actualizados|"
    r"temp|final|corregido)\s*\d*$",
    re.IGNORECASE,
)


def _display_section(section, page_name) -> str:
    clean = str(section or "").strip()
    page_clean = str(page_name or "").strip()
    if re.search(r"[$€]|\bIND\b.*\$", clean, re.IGNORECASE):
        return page_clean
    if page_clean and _GENERIC_SECTION_RE.fullmatch(clean):
        return page_clean
    return clean


def _name_parity(text) -> str | None:
    low = str(text or "").lower()
    if "impar" in low:
        return "Impares"
    if "reverso" in low or "par" in low:
        return "Pares"
    return None


def _decimal(value, default=None):
    try:
        return Decimal(str(value).strip().replace("$", "").replace(",", ""))
    except (InvalidOperation, ValueError, TypeError):
        return default


def _fmt_price(value) -> str:
    text = format(to_decimal(value), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _delta_pct(new, old):
    old = _decimal(old)
    if old is None or old == 0:
        return None
    return _fmt_price((_decimal(new) - old) / old * Decimal(100))


def _bbox_json(record):
    try:
        data = json.loads(record.get("bbox_json") or "{}")
    except (ValueError, TypeError, AttributeError):
        data = {}
    return data if isinstance(data, dict) else {}


def _slot_visual_y(record):
    """Y top-to-bottom del slot: bbox de calibracion o, si falta, line_index."""
    line_index = record.get("line_index")
    fallback = float(line_index) if line_index is not None else 0.0
    bj = _bbox_json(record)
    for key in ("line_y", "line_top"):
        if bj.get(key) is not None:
            try:
                return float(bj[key])
            except (TypeError, ValueError):
                pass
    layer = bj.get("layer_bbox") or {}
    if layer.get("top") is not None:
        try:
            return float(layer["top"])
        except (TypeError, ValueError):
            pass
    return fallback


def _slot_visual_xy(record):
    """(x, top_y) del slot en la pagina para ordenar secciones por bandas y columnas."""
    bj = _bbox_json(record)
    layer = bj.get("layer_bbox") or {}
    x_val = None
    for src, key in ((layer, "left"), (bj, "line_left"), (bj, "left")):
        if src.get(key) is not None:
            try:
                x_val = float(src[key])
                break
            except (TypeError, ValueError):
                pass
    top_y = None
    for src, key in ((layer, "top"), (bj, "line_top"), (bj, "line_y")):
        if src.get(key) is not None:
            try:
                top_y = float(src[key])
                break
            except (TypeError, ValueError):
                pass
    if top_y is None:
        top_y = _slot_visual_y(record)
    return (x_val if x_val is not None else float("inf"), top_y)


def _order_page_slots(slots):
    """Orden espacial unico de una pagina: columna izquierda arriba->abajo
    y luego columna derecha (``blueprint.spatial_order``).

    Reemplaza el orden solo por ``line_y`` (que intercalaba columnas) y la
    agrupacion por secciones/bandas: las columnas se detectan por huecos
    en x, nunca con corte ciego en ``ancho / 2``.
    """
    from autocarta.blueprint.spatial_order import compute_page_visual_order

    return compute_page_visual_order(list(slots))


def _median(values):
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0


def _norm_box(bbox, width, height):
    """Caja top/left/bottom/right -> {x,y,w,h} normalizado 0..1."""
    if not isinstance(bbox, dict) or not bbox:
        return {"x": 0.0, "y": 0.0, "w": 0.0, "h": 0.0}
    try:
        left = float(bbox.get("left") or 0.0)
        top = float(bbox.get("top") or 0.0)
        right = float(bbox.get("right") if bbox.get("right") is not None else left)
        bottom = float(bbox.get("bottom") if bbox.get("bottom") is not None else top)
    except (TypeError, ValueError):
        return {"x": 0.0, "y": 0.0, "w": 0.0, "h": 0.0}
    def clamp(value):
        return round(min(1.0, max(0.0, value)), 6)
    return {
        "x": clamp(left / width), "y": clamp(top / height),
        "w": clamp(max(0.0, right - left) / width),
        "h": clamp(max(0.0, bottom - top) / height),
    }


def _editable_blocked_warning(template_name, planned) -> str | None:
    """Aviso claro cuando plan_updates deja precios fuera del editable."""
    blocked = list((planned or {}).get("blocked") or [])
    unconfirmed = list((planned or {}).get("unconfirmed") or [])
    total = len(blocked) + len(unconfirmed)
    if not total:
        return None
    no_price_n = sum(1 for item in blocked
                     if item.get("code") == "NO_CATALOG_PRICE")
    layer_n = len(blocked) - no_price_n
    reasons = []
    if unconfirmed:
        reasons.append("%d sin confirmar" % len(unconfirmed))
    if no_price_n:
        reasons.append("%d sin precio en la carta" % no_price_n)
    if layer_n:
        reasons.append("%d con la capa o el texto desalineado" % layer_n)
    return ("%s: %d precio(s) no se aplicaron al editable (%s); esas capas "
            "conservan los precios viejos. Revisa la Vista previa y corrige los "
            "avisos antes de imprimir."
            % (template_name, total, ", ".join(reasons) or "capa bloqueada"))


def _bbox_deltas(pairs, attr):
    ordered = sorted(pairs, key=lambda p: (p.line_index, p.slot_id))
    tops = []
    for pair in ordered:
        bbox = getattr(pair, attr) or {}
        if bbox.get("top") is not None:
            try:
                tops.append(float(bbox["top"]))
            except (TypeError, ValueError):
                pass
    return [round(tops[i] - tops[i - 1], 4) for i in range(1, len(tops))]


def _set_group_price_dy(group, target_px: float):
    """Sube/baja solo los precios de una liga (los platillos no se mueven)."""
    setter = getattr(links_model, "set_group_price_dy", None)
    if setter is not None:
        return setter(group, float(target_px))
    if not group.pairs or not hasattr(group.pairs[0], "price_dy_offset"):
        return group
    from dataclasses import replace

    pairs = [replace(pair, price_dy_offset=float(target_px)) for pair in group.pairs]
    return replace(group, pairs=pairs)


def _is_relative_formula(expr) -> bool:
    text = str(expr or "").strip()
    return text.endswith("%") or text.startswith(("+", "-"))


def _evaluate(value, base=None):
    """Formula via ``spreadsheet.evaluate_formula`` si existe; si no, decimal."""
    text = str(value).strip()
    try:
        from autocarta import spreadsheet
        fn = getattr(spreadsheet, "evaluate_formula", None)
    except ImportError:
        fn = None
    if fn is None:
        parsed = _decimal(text)
        if parsed is None:
            raise ValueError("El número no es válido.")
        return parsed
    context = {}
    if base is not None:
        context = {"current_price": str(base), "base_price": str(base),
                   "active_price": str(base), "final_price": str(base)}
    try:
        result = fn(text, context)
    except TypeError:
        result = fn(text)
    if isinstance(result, dict):
        if not result.get("ok", True):
            raise ValueError("La fórmula no es válida.")
        result = result.get("value")
    return to_decimal(result)


def _insert_snapshot_row(conn, table: str, row: dict) -> None:
    """Reinserta una fila tal cual se guardó en el snapshot de un batch."""
    cols = list(row)
    conn.execute(
        "INSERT OR REPLACE INTO %s(%s) VALUES(%s)"
        % (table, ",".join(cols), ",".join("?" * len(cols))),
        [row[c] for c in cols])


def _batch_stamp(value) -> datetime:
    """``rolled_back_at`` comparable: ISO con o sin zona y con o sin microsegundos."""
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _latest_undone_batch(conn, repo, brand_id=None):
    """Lote a rehacer: el revertido más recientemente (LIFO real, no id mayor).

    Ordenar con ``datetime(rolled_back_at)`` perdía los microsegundos y atoraba
    el Redo cuando varios Undo caían en el mismo segundo.
    """
    rows = conn.execute(
        "SELECT * FROM change_batches WHERE rolled_back_at IS NOT NULL"
        " AND source_type!='rollback'").fetchall()
    if brand_id is not None:
        rows = [r for r in rows if repo.batch_brand_id(int(r["id"])) == brand_id]
    if not rows:
        return None
    stamps = {_batch_stamp(r["rolled_back_at"]) for r in rows}
    if len(stamps) == len(rows):
        return max(rows, key=lambda r: (_batch_stamp(r["rolled_back_at"]), int(r["id"])))
    # Empate de timestamps (BD vieja con resolución de segundos): el batch de
    # rollback que marcó cada Undo sí tiene id creciente.
    ranks: dict[int, int] = {}
    for rb in conn.execute(
            "SELECT id, metadata_json FROM change_batches"
            " WHERE source_type='rollback' ORDER BY id DESC"):
        try:
            meta = json.loads(rb["metadata_json"] or "{}")
            target = int(meta.get("rolled_back_batch_id"))
        except (ValueError, TypeError):
            continue
        ranks.setdefault(target, int(rb["id"]))
    return max(rows, key=lambda r: (_batch_stamp(r["rolled_back_at"]),
                                    ranks.get(int(r["id"]), 0), int(r["id"])))


class AutoCartaBridge:
    """API JS consumida por ``window.pywebview.api``."""

    def __init__(self, workspace_dir: str | None = None, db_path: str | None = None,
                 compiled_root: str | None = None, exports_root: str | None = None,
                 window=None, initial_archive: str | None = None):
        if workspace_dir:
            ws = os.path.abspath(str(workspace_dir))
        elif db_path:
            parent = os.path.dirname(os.path.abspath(str(db_path)))
            ws = os.path.dirname(parent) if os.path.basename(parent).lower() == "data" else parent
        else:
            ws = os.getcwd()
        self.workspace_dir = ws
        if db_path:
            self.db_path = os.path.abspath(str(db_path))
        else:
            self.db_path = workspace.find_workspace_db(ws) or os.path.join(
                ws, "data", "autocarta.sqlite")
        self.compiled_root = os.path.abspath(str(compiled_root)) if compiled_root \
            else os.path.join(ws, "compiled")
        self.exports_root = os.path.abspath(str(exports_root)) if exports_root \
            else os.path.join(ws, "exports")
        # Mantener la ventana en atributo privado para evitar que pywebview
        # recorra window.native (WinForms/CoreWebView2) al generar el puente JS.
        self._window = None
        if window is not None:
            self._attach_window(window)
        candidate_archive = os.path.abspath(str(initial_archive)) if initial_archive else None
        self.initial_archive = (candidate_archive
                                if candidate_archive and os.path.isfile(candidate_archive)
                                else None)
        self._pending_archive = self.initial_archive
        self._allow_close = False
        self._session_dirty = False
        self._links_lock = threading.RLock()
        self._links_history = {}
        self._analysis_lock = threading.Lock()
        self._dialog_lock = threading.Lock()
        self._analysis_jobs = {}
        self._bg_compile_guard = threading.Lock()
        self._bg_compile_locks = {}
        self._bg_compile_inflight = set()
        self._import_progress = {"active": False, "current": 0, "total": 0, "file": "", "message": ""}
        self._export_progress_lock = threading.Lock()
        self._export_cancel_event = threading.Event()
        self._export_progress: dict = {"active": False, "percent": 0, "message": "",
                                       "current": 0, "total": 0, "cancelled": False}
        self._thumb_cache = {}
        self._page_link_cache = {}
        self._stale_bg_skipped = set()
        self._manifest_cache = {}
        # En pytest se cierra por llamada: Windows no puede borrar temporales
        # con SQLite abierto. La app sí mantiene las conexiones calientes.
        self._hot_connections = "PYTEST_CURRENT_TEST" not in os.environ
        self._edit_repo = None
        self._edit_repo_identity = None
        self._edit_repo_lock = threading.RLock()
        self._preview_repo = None
        self._preview_repo_identity = None
        self._preview_repo_lock = threading.RLock()
        self._closed = False
        self._prerender_lock = threading.Lock()
        self._prerender_inflight: dict = {}
        self._prerender_warmed: set = set()
        self._session_checkpoint_path = None
        self._snapshot_session_start()
        try:
            cfg_ps = str((self._settings() or {}).get("photoshop_exe") or "").strip()
            if cfg_ps and os.path.isfile(cfg_ps):
                from autocarta.engines import photoshop_bridge as _pb
                _pb.set_configured_photoshop_exe(cfg_ps)
        except Exception:
            pass
        if self._hot_connections and os.path.isfile(self.db_path):
            self._edit_repository()

    # ------------------------------------------------------------------ #
    # Helpers                                                             #
    # ------------------------------------------------------------------ #
    def _attach_window(self, window) -> None:
        """Asocia la ventana pywebview sin exponerla al introspector de js_api."""
        if window is not None:
            try:
                window._serializable = False
            except Exception:
                pass
        self._window = window

    def _get_window(self):
        return self._window if self._window is not None else self.__dict__.get("window")

    def _mark_dirty(self, reason: str = "") -> None:
        """Marca la sesión con cambios sin guardar (para descartar/guardar)."""
        self._session_dirty = True

    def _project_state_companion_path(self, sqlite_path: str) -> str:
        return "%s.project_state.json" % sqlite_path

    def _save_project_state_companion(self, sqlite_path: str) -> bool:
        """Guarda las claves de proyecto de config.json junto a un respaldo SQLite."""
        path = self._project_state_companion_path(sqlite_path)
        try:
            settings = self._settings()
            payload = {key: deepcopy(settings[key])
                       for key in PROJECT_STATE_CONFIG_KEYS if key in settings}
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            return True
        except Exception:
            logger.debug("No se pudo guardar el estado de proyecto", exc_info=True)
            try:
                if os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
            return False

    def _restore_project_state_companion(self, sqlite_path: str) -> bool:
        """Restaura SOLO las claves de proyecto; las de máquina quedan intactas.

        Reemplazo completo (no el merge de ``_save_settings``): si una clave
        de la lista blanca no estaba en la versión, se elimina de config.json.
        Sin archivo compañero (snapshots viejos) no toca nada y no falla.
        """
        path = self._project_state_companion_path(sqlite_path)
        if not os.path.isfile(path):
            return False
        try:
            with open(path, encoding="utf-8") as fh:
                payload = json.load(fh)
            if not isinstance(payload, dict):
                return False
        except (OSError, ValueError):
            logger.debug("Compañero de proyecto ilegible: %s", path)
            return False
        data = self._settings()
        for key in PROJECT_STATE_CONFIG_KEYS:
            if key in payload:
                data[key] = deepcopy(payload[key])
            else:
                data.pop(key, None)
        try:
            os.makedirs(self.workspace_dir, exist_ok=True)
            cfg_path = os.path.join(self.workspace_dir, "config.json")
            tmp = cfg_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, cfg_path)
            return True
        except OSError:
            logger.debug("No se pudo restaurar el estado de proyecto", exc_info=True)
            return False

    def _pending_art_ops_rows(self, brand_id=None, template_ids=None,
                              status: str = "pending") -> list:
        """Filas de la cola duradera desde una conexión nueva (solo lectura)."""
        from autocarta.db import art_ops

        if self.db_path != ":memory:" and not os.path.isfile(self.db_path):
            return []
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return art_ops.list_pending_art_ops(
                conn, brand_id=brand_id, template_ids=template_ids, status=status)
        finally:
            conn.close()

    def _snapshot_session_start(self) -> None:
        """Respaldo rápido y silencioso del estado inicial de la sesión."""
        path = os.path.join(self.workspace_dir, "backups", "_session_start.sqlite")
        self._session_checkpoint_path = path
        if not os.path.isfile(self.db_path):
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            src = _sqlite_readonly(self.db_path)
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            os.replace(tmp, path)
            self._save_project_state_companion(path)
        except Exception:
            pass

    def _restore_session_checkpoint(self, src_path: str) -> None:
        """Restaura el checkpoint sobre la BD activa sin tocar procesos ajenos."""
        src = _sqlite_readonly(src_path)
        dst = sqlite3.connect(self.db_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        for suffix in ("-wal", "-shm"):
            side = self.db_path + suffix
            if os.path.isfile(side):
                try:
                    os.remove(side)
                except OSError:
                    pass
        self._restore_project_state_companion(src_path)

    def _repo(self) -> CatalogRepository:
        from autocarta.db.repository import CatalogRepository

        if getattr(self, "_hot_connections", False) and self.db_path != ":memory:":
            self._edit_repository()
        return CatalogRepository(self.db_path)

    def _read_repo(self) -> CatalogRepository:
        from autocarta.db.repository import CatalogRepository

        if self.db_path == ":memory:" or not os.path.isfile(self.db_path):
            return self._repo()
        return CatalogRepository.open_readonly(self.db_path)

    def _db_identity(self) -> tuple:
        if self.db_path == ":memory:":
            return (self.db_path,)
        try:
            st = os.stat(self.db_path)
            return (os.path.realpath(self.db_path), st.st_dev, st.st_ino)
        except OSError:
            return (os.path.realpath(self.db_path), None, None)

    def _edit_repository(self) -> CatalogRepository:
        from autocarta.db.repository import CatalogRepository

        if not getattr(self, "_hot_connections", False):
            return CatalogRepository(self.db_path)
        identity = self._db_identity()
        with self._edit_repo_lock:
            if self._edit_repo is None or self._edit_repo_identity != identity:
                if self._edit_repo is not None:
                    self._checkpoint_and_close(self._edit_repo)
                self._edit_repo = CatalogRepository(
                    self.db_path, check_same_thread=False)
                # Umbral sano por defecto (1000 páginas): con 0 el -wal crece
                # toda la sesión y copiar solo el .sqlite perdería cambios.
                self._edit_repo.conn.execute("PRAGMA wal_autocheckpoint=1000")
                # Prepara las páginas del historial para que la primera edición
                # no pague la asignación de disco; no deja filas ni cambia IDs.
                try:
                    conn = self._edit_repo.conn
                    conn.execute("BEGIN IMMEDIATE")
                    seq = dict(conn.execute(
                        "SELECT name,seq FROM sqlite_sequence WHERE name IN"
                        " ('change_batches','price_history')"))
                    price_id = conn.execute("SELECT id FROM product_prices LIMIT 1").fetchone()
                    if price_id is not None:
                        batch_id = conn.execute(
                            "INSERT INTO change_batches(source_type,description,created_at)"
                            " VALUES('warmup','warmup','1970-01-01T00:00:00+00:00')").lastrowid
                        conn.execute(
                            "INSERT INTO price_history(batch_id,product_price_id,change_type,created_at)"
                            " VALUES(?,?,'unchanged','1970-01-01T00:00:00+00:00')",
                            (batch_id, price_id[0]))
                        conn.execute("DELETE FROM price_history WHERE batch_id=?", (batch_id,))
                        conn.execute("DELETE FROM change_batches WHERE id=?", (batch_id,))
                        for name in ("change_batches", "price_history"):
                            if name in seq:
                                conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name=?",
                                             (seq[name], name))
                            else:
                                conn.execute("DELETE FROM sqlite_sequence WHERE name=?", (name,))
                    conn.commit()
                except Exception:
                    self._edit_repo.conn.rollback()
                self._edit_repo_identity = identity
            return self._edit_repo

    def _preview_repository(self) -> CatalogRepository:
        from autocarta.db.repository import CatalogRepository

        if not getattr(self, "_hot_connections", False):
            return self._read_repo()
        identity = self._db_identity()
        with self._preview_repo_lock:
            if self._preview_repo is None or self._preview_repo_identity != identity:
                if self._preview_repo is not None:
                    self._preview_repo.close()
                self._preview_repo = CatalogRepository.open_readonly(
                    self.db_path, check_same_thread=False)
                self._preview_repo_identity = identity
            return self._preview_repo

    @contextmanager
    def _edit_connection(self):
        lock = getattr(self, "_edit_repo_lock", None)
        if lock is None:
            lock = self._edit_repo_lock = threading.RLock()
        with lock:
            repo = self._edit_repository()
            try:
                yield repo
            finally:
                if not getattr(self, "_hot_connections", False):
                    repo.close()

    @contextmanager
    def _preview_connection(self):
        lock = getattr(self, "_preview_repo_lock", None)
        if lock is None:
            lock = self._preview_repo_lock = threading.RLock()
        with lock:
            repo = self._preview_repository()
            try:
                yield repo
            finally:
                if not getattr(self, "_hot_connections", False):
                    repo.close()

    @staticmethod
    def _checkpoint_and_close(repo) -> None:
        # PASSIVE: vuelca el WAL a la BD principal sin bloquear lectores. Es el
        # respaldo de seguridad ante una copia solo del .sqlite tras cerrar.
        try:
            repo.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except Exception:
            pass
        repo.close()

    def close(self) -> None:
        # v1.25.1-C: marcar cerrado y esperar brevemente al pre-render para
        # que ningun hilo toque una BD recien cerrada tras el cierre.
        self._closed = True
        _threads = list(getattr(self, "_prerender_inflight", {}).values())
        _deadline = time.monotonic() + 2.0
        for _thread in _threads:
            _remaining = _deadline - time.monotonic()
            if _remaining <= 0:
                break
            try:
                _thread.join(timeout=_remaining)
            except RuntimeError:
                pass
        with self._edit_repo_lock:
            if self._edit_repo is not None:
                self._checkpoint_and_close(self._edit_repo)
                self._edit_repo = None
        with self._preview_repo_lock:
            if self._preview_repo is not None:
                self._preview_repo.close()
                self._preview_repo = None

    def _brand(self, repo, code):
        needle = _norm(code)
        for row in repo.conn.execute("SELECT * FROM brands ORDER BY id"):
            if _norm(row["code"]) == needle or _norm(row["name"]) == needle:
                return row
        return None

    def _variant(self, repo, brand_id, code):
        needle = _norm(code)
        for row in repo.conn.execute(
                "SELECT * FROM variants WHERE brand_id=? ORDER BY id", (brand_id,)):
            if _norm(row["code"]) == needle or _norm(row["name"]) == needle:
                return row
        return None

    def _sync_target(self, brand_code=None, variant=None) -> tuple:
        """Resuelve (brand_id, variant_id, brand_code, variant_name) de la BD."""
        repo = self._repo()
        try:
            brand = self._brand(repo, brand_code) if brand_code else None
            if brand is None:
                brand = repo.conn.execute(
                    "SELECT * FROM brands ORDER BY id LIMIT 1").fetchone()
            if brand is None:
                raise ValueError("Todavía no hay ninguna marca creada.")
            brand_id = int(brand["id"])
            if isinstance(variant, int):
                row = repo.conn.execute(
                    "SELECT * FROM variants WHERE id=? AND brand_id=?",
                    (variant, brand_id)).fetchone()
                if row is None:
                    raise ValueError("variante inexistente: %s" % variant)
            elif variant:
                row = self._variant(repo, brand_id, variant)
                if row is None:
                    raise ValueError("variante inexistente: %s" % variant)
            else:
                row = repo.conn.execute(
                    "SELECT * FROM variants WHERE brand_id=? ORDER BY id LIMIT 1",
                    (brand_id,)).fetchone()
            if row is None:
                raise ValueError("Esta marca todavía no tiene lista de precios.")
            return (brand_id, int(row["id"]), str(brand["code"] or ""),
                    str(row["name"] or ""))
        finally:
            repo.close()

    def _template_row(self, repo, template_id):
        row = repo.conn.execute("SELECT * FROM templates WHERE id=?",
                                (int(template_id),)).fetchone()
        if row is None:
            raise ValueError("plantilla inexistente: %s" % template_id)
        return row

    def _settings(self):
        path = os.path.join(self.workspace_dir, "config.json")
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        return {}

    def _save_settings(self, patch: dict) -> dict:
        data = self._settings()
        if isinstance(patch, dict):
            for key, value in patch.items():
                if isinstance(value, dict) and isinstance(data.get(key), dict):
                    merged = dict(data[key])
                    merged.update(value)
                    data[key] = merged
                else:
                    data[key] = value
        os.makedirs(self.workspace_dir, exist_ok=True)
        path = os.path.join(self.workspace_dir, "config.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return data

    def _resolve_render_engine(self, explicit_engine: str | None = None,
                               check_running: bool = True) -> dict:
        """Preferencia guardada + deteccion real de Photoshop (instalado o portatil)."""
        pref = str(explicit_engine or self._settings().get("render_engine") or "auto").strip().lower()
        if pref not in ("auto", "photoshop", "native"):
            pref = "auto"
        try:
            installs = [i for i in safety.detect_photoshop_installations(self.workspace_dir)
                        if i.get("exists")]
        except Exception:
            installs = []
        ps_running = False
        if check_running:
            try:
                from autocarta.engines import ps_dialogs
                ps_running = bool(ps_dialogs.ps_pids())
            except Exception:
                ps_running = False
        if pref == "native":
            effective = "native"
        elif pref == "photoshop":
            effective = "photoshop"
        else:
            effective = "photoshop" if installs else "native"
        return {
            "render_engine": pref,
            "effective_engine": effective,
            "photoshop_available": bool(installs),
            "photoshop_exe": installs[0]["exe_path"] if installs else "",
            "photoshop_running": ps_running,
        }

    @_guard
    def get_render_engine_status(self) -> dict:
        return {"ok": True, **self._resolve_render_engine()}

    @_guard
    def set_render_engine(self, engine: str) -> dict:
        eng = str(engine or "").strip().lower()
        if eng not in ("auto", "photoshop", "native"):
            return {"ok": False,
                    "error": "Elige un motor válido: Automático, Photoshop o Sin Photoshop."}
        self._save_settings({"render_engine": eng})
        return self.get_render_engine_status()

    @_guard
    def save_ui_state(self, state_patch: dict) -> dict:
        """Persiste en config.json local el último estado de trabajo (nunca en SQLite)."""
        allowed = (
            "brand_code", "category_code", "menu", "template_id",
            "page_slug", "icc_profile", "view", "last_export_dir",
            "preview_split_pct", "skip_home_on_start",
        )
        clean = {}
        if isinstance(state_patch, dict):
            for k in allowed:
                if k in state_patch and state_patch[k] is not None:
                    if k == "preview_split_pct":
                        try:
                            val = float(state_patch[k])
                            if 20.0 <= val <= 80.0:
                                clean[k] = round(val, 2)
                        except (TypeError, ValueError):
                            pass
                    elif k == "skip_home_on_start":
                        clean[k] = bool(state_patch[k])
                    else:
                        clean[k] = state_patch[k]
        patch = {"ui_state": clean}
        bcode = str(clean.get("brand_code") or "").strip()
        if bcode:
            existing = self._settings().get("recent_projects")
            recents = [r for r in existing if isinstance(r, dict)] if isinstance(existing, list) else []
            key = _norm(bcode)
            prev = next((r for r in recents if _norm(r.get("brand_code")) == key), {})
            entry = {
                "brand_code": bcode,
                "opened_at": datetime.now().isoformat(timespec="seconds"),
                "menu": clean.get("menu") or prev.get("menu"),
                "category_code": clean.get("category_code") or prev.get("category_code"),
                "page_slug": clean.get("page_slug") or prev.get("page_slug"),
            }
            recents = [entry] + [r for r in recents if _norm(r.get("brand_code")) != key]
            patch["recent_projects"] = recents[:12]
        saved = self._save_settings(patch)
        return {"ok": True, "ui_state": saved.get("ui_state") or {}}

    def _render_project_thumb(self, manifest_entry: dict | None) -> str | None:
        """Miniatura sRGB ligera (JPEG base64, solo lectura) de la primera página compilada."""
        if not manifest_entry:
            return None
        mpath = manifest_entry.get("path") or ""
        pages = (manifest_entry.get("manifest") or {}).get("pages") or []
        if not pages:
            return None
        mdir = os.path.dirname(os.path.abspath(mpath)) if mpath else self.compiled_root
        bg_path = None
        for page in pages:
            raw = page.get("background_path") or page.get("background") or ""
            if not raw:
                continue
            cand = raw if os.path.isabs(raw) else os.path.join(mdir, raw)
            if os.path.isfile(cand):
                bg_path = os.path.abspath(cand)
                break
        if not bg_path:
            return None
        try:
            st = os.stat(bg_path)
        except OSError:
            return None
        thumb_size = (340, 460)
        cache_key = (bg_path, st.st_mtime_ns, st.st_size, thumb_size)
        cached = self._thumb_cache.get(cache_key)
        if cached:
            return cached

        import hashlib

        digest = hashlib.sha1(repr((
            os.path.normcase(bg_path), st.st_mtime_ns, st.st_size, thumb_size,
        )).encode("utf-8")).hexdigest()
        disk_paths = []

        def read_cached(path):
            try:
                with open(path, "rb") as fh:
                    jpeg = fh.read()
                if jpeg.startswith(b"\xff\xd8") and jpeg.endswith(b"\xff\xd9"):
                    import base64

                    return "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
            except OSError:
                pass
            return None

        cache_dir = os.path.join(self.compiled_root, "_thumbs")
        try:
            os.makedirs(cache_dir, exist_ok=True)
            disk_paths.append(os.path.join(cache_dir, digest + ".jpg"))
        except OSError:
            pass
        uri = read_cached(disk_paths[0]) if disk_paths else None
        if uri is None:
            # Conserva el cache externo anterior para instalaciones existentes.
            cache_dir = _external_cache_dir(self.workspace_dir, "thumb_cache")
            if cache_dir:
                disk_path = os.path.join(cache_dir, digest + ".jpg")
                disk_paths.append(disk_path)
                uri = read_cached(disk_path)
        if uri is not None:
            self._thumb_cache[cache_key] = uri
            return uri

        try:
            import base64
            import io
            from PIL import Image

            with Image.open(bg_path) as im:
                if im.mode == "RGB":
                    im.draft("RGB", (340, 460))
                im.load()
                thumb = im.copy()
            thumb.thumbnail((340, 460), Image.Resampling.LANCZOS)
            if thumb.mode == "CMYK":
                icc_bytes = thumb.info.get("icc_profile") or b""
                if not icc_bytes:
                    try:
                        icc_bytes, _ = IP.load_icc_bytes("Coated FOGRA39")
                    except Exception:
                        icc_bytes = b""
                if icc_bytes:
                    thumb = IP.cmyk_to_srgb(thumb, icc_bytes)
                else:
                    thumb = thumb.convert("RGB")
            elif thumb.mode != "RGB":
                thumb = thumb.convert("RGB")
            buf = io.BytesIO()
            thumb.save(buf, format="JPEG", quality=80, optimize=True)
            jpeg = buf.getvalue()
            uri = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
            self._thumb_cache[cache_key] = uri
            if disk_paths:
                import uuid

                for disk_path in disk_paths:
                    tmp = disk_path + ".%s.tmp" % uuid.uuid4().hex
                    try:
                        with open(tmp, "wb") as fh:
                            fh.write(jpeg)
                        os.replace(tmp, disk_path)
                    except OSError:
                        try:
                            os.remove(tmp)
                        except OSError:
                            pass
            return uri
        except Exception:
            return None

    def _build_recent_projects(self, limit: int = 5, compiled_by_tid: dict | None = None) -> dict:
        """Lista los proyectos (marcas) más recientes con métricas y miniatura real."""
        limit = max(1, min(int(limit or 5), 50))
        if compiled_by_tid is None:
            compiled_by_tid = {}
            for entry in self._manifests():
                tid = (entry["manifest"].get("template") or {}).get("id")
                if tid is not None:
                    compiled_by_tid[int(tid)] = entry

        settings = self._settings()
        saved_recents = settings.get("recent_projects")
        saved_list = [r for r in saved_recents if isinstance(r, dict)] if isinstance(saved_recents, list) else []
        recent_rank = {}
        recent_meta = {}
        for idx, item in enumerate(saved_list):
            key = _norm(item.get("brand_code"))
            if key and key not in recent_rank:
                recent_rank[key] = idx
                recent_meta[key] = item

        repo = self._repo()
        try:
            conn = repo.conn
            brands = [dict(r) for r in conn.execute("SELECT * FROM brands ORDER BY id")]
            variants_by_brand = {}
            for r in conn.execute("SELECT brand_id, code, name FROM variants ORDER BY id"):
                variants_by_brand.setdefault(int(r["brand_id"]), []).append(
                    {"code": r["code"], "name": r["name"] or r["code"]}
                )
            tpls_by_brand = {}
            for r in conn.execute(
                "SELECT id, brand_id, menu_type, created_at FROM templates ORDER BY id"
            ):
                tpls_by_brand.setdefault(int(r["brand_id"]), []).append(dict(r))

            prod_stats = {}
            for r in conn.execute(
                "SELECT brand_id, COUNT(*) AS cnt, MAX(updated_at) AS last_upd"
                " FROM products GROUP BY brand_id"
            ):
                prod_stats[int(r["brand_id"])] = {
                    "count": int(r["cnt"] or 0),
                    "last_upd": r["last_upd"],
                }

            edited_stats = {}
            for r in conn.execute(
                "SELECT p.brand_id,"
                " SUM(CASE WHEN pp.final_price IS NOT NULL AND pp.current_price IS NOT NULL"
                "          AND pp.final_price != pp.current_price THEN 1 ELSE 0 END) AS edited,"
                " MAX(pp.updated_at) AS last_upd"
                " FROM product_prices pp JOIN products p ON p.id=pp.product_id"
                " GROUP BY p.brand_id"
            ):
                edited_stats[int(r["brand_id"])] = {
                    "edited": int(r["edited"] or 0),
                    "last_upd": r["last_upd"],
                }
        finally:
            repo.close()

        rows = []
        for b in brands:
            bid = int(b["id"])
            code = b["code"]
            key = _norm(code)
            tpls = tpls_by_brand.get(bid, [])
            menus = []
            page_count = 0
            thumb_entry = None
            last_db_ts = b.get("updated_at") or b.get("created_at") or ""
            for t in tpls:
                mt = (t.get("menu_type") or "").strip().lower()
                if mt and mt not in menus:
                    menus.append(mt)
                ts = t.get("updated_at") or t.get("created_at") or ""
                if ts > last_db_ts:
                    last_db_ts = ts
                ent = compiled_by_tid.get(int(t["id"]))
                if ent:
                    pages = ent["manifest"].get("pages") or []
                    page_count += len(pages)
                    if thumb_entry is None and pages:
                        thumb_entry = ent
            ps = prod_stats.get(bid, {})
            es = edited_stats.get(bid, {})
            for ts in (ps.get("last_upd") or "", es.get("last_upd") or ""):
                if ts > last_db_ts:
                    last_db_ts = ts
            rm = recent_meta.get(key) or {}
            opened_at = rm.get("opened_at") or last_db_ts or None
            rows.append({
                "brand_id": bid,
                "brand_code": code,
                "brand_name": b.get("name") or code,
                "template_count": len(tpls),
                "page_count": page_count,
                "product_count": ps.get("count", 0),
                "edited_count": es.get("edited", 0),
                "menus": menus,
                "categories": variants_by_brand.get(bid, []),
                "opened_at": opened_at,
                "last_menu": rm.get("menu"),
                "last_category": rm.get("category_code"),
                "last_page_slug": rm.get("page_slug"),
                "_rank": recent_rank.get(key, 10**6),
                "_sort_ts": opened_at or "",
                "_thumb_entry": thumb_entry,
            })

        rows.sort(key=lambda r: (r["_rank"], "" if r["_rank"] < 10**6 else "z",
                                 "" if not r["_sort_ts"] else "0"))
        # Orden secundario: sin rank en config.json, más reciente por timestamp SQLite primero
        ranked = [r for r in rows if r["_rank"] < 10**6]
        ranked.sort(key=lambda r: r["_rank"])
        unranked = [r for r in rows if r["_rank"] >= 10**6]
        unranked.sort(key=lambda r: (r["_sort_ts"], r["brand_id"]), reverse=True)
        ordered = (ranked + unranked)[:limit]

        projects = []
        for r in ordered:
            thumb_uri = self._render_project_thumb(r.pop("_thumb_entry", None))
            r.pop("_rank", None)
            r.pop("_sort_ts", None)
            r["thumb_data_uri"] = thumb_uri
            projects.append(r)
        return {"ok": True, "projects": projects, "total_brands": len(brands)}

    @_guard
    def list_recent_projects(self, limit: int = 5) -> dict:
        """Devuelve hasta `limit` proyectos recientes con miniatura y métricas."""
        return self._build_recent_projects(limit=limit)

    def _manifests(self) -> list:
        entries, seen = [], set()

        def add(path):
            raw = str(path or "").strip()
            if not raw:
                return
            candidates = [raw] if os.path.isabs(raw) else [
                os.path.join(self.compiled_root, raw),
                os.path.join(self.workspace_dir, raw),
            ]
            resolved = next((os.path.abspath(c) for c in candidates if os.path.isfile(c)), None)
            if not resolved or resolved in seen:
                return
            data, error, _local_paths = doctor._load_manifest(resolved)
            if error is not None:
                return
            seen.add(resolved)
            entries.append({"path": resolved, "manifest": data})

        repo = self._read_repo()
        try:
            for row in repo.conn.execute("SELECT metadata_json FROM templates"):
                try:
                    meta = json.loads(row["metadata_json"] or "{}")
                except ValueError:
                    meta = {}
                if meta.get("compiled_manifest"):
                    add(meta["compiled_manifest"])
        finally:
            repo.close()

        default_root = os.path.abspath(os.path.join(self.workspace_dir, "compiled"))
        if os.path.normcase(os.path.abspath(self.compiled_root)) == os.path.normcase(default_root):
            for cached in doctor._compiled_manifest_data(self.workspace_dir):
                path = cached["path"]
                if path not in seen and cached["data"] is not None:
                    seen.add(path)
                    entries.append({"path": path, "manifest": cached["data"]})
        elif os.path.isdir(self.compiled_root):
            for base, dirs, files in os.walk(self.compiled_root):
                dirs.sort()
                if "manifest.json" in files:
                    add(os.path.join(base, "manifest.json"))
        return entries

    @staticmethod
    def _manifest_matches_row_by_name(data: dict, row) -> bool:
        tpl = (data or {}).get("template") or {}
        m_names = {
            str(tpl.get("name") or "").strip().lower(),
            os.path.basename(str(tpl.get("file_path") or "")).strip().lower(),
        } - {""}
        r_names = {
            str((row["name"] if "name" in row.keys() else "") or "").strip().lower(),
            str((row["file_name"] if "file_name" in row.keys() else "") or "").strip().lower(),
            os.path.basename(str((row["file_path"] if "file_path" in row.keys() else "") or "")).strip().lower(),
        } - {""}
        return bool(m_names & r_names)

    @staticmethod
    def _manifest_template_id(data: dict) -> int | None:
        value = (data.get("template") or {}).get("id")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _rebind_manifest_tid(data: dict, tid: int, variant_id=None) -> dict:
        same_tid = AutoCartaBridge._manifest_template_id(data) == int(tid)
        cur_vid = (data.get("template") or {}).get("variant_id")
        want_vid = int(variant_id) if variant_id is not None else cur_vid
        if same_tid and cur_vid == want_vid:
            return data
        cloned = dict(data)
        tpl = dict(data.get("template") or {})
        tpl["id"] = int(tid)
        if want_vid is not None:
            tpl["variant_id"] = want_vid
        cloned["template"] = tpl
        return cloned

    def _persist_rebound_manifest(self, path: str, data: dict, tid: int,
                                  variant_id=None) -> dict:
        import tempfile

        rebound = self._rebind_manifest_tid(data, tid, variant_id=variant_id)
        if rebound is data:
            return data
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                    "w", encoding="utf-8", dir=os.path.dirname(path),
                    prefix=".manifest-", suffix=".tmp", delete=False) as fh:
                tmp_path = fh.name
                json.dump(rebound, fh, ensure_ascii=False, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
        except OSError:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return rebound
        self._invalidate_preview_cache(path)
        return rebound

    def _own_compiled_manifests(self, tid: int) -> list:
        """Manifests en carpetas `<slug>_t<id>`: copia propia de esta plantilla.

        Dos sucursales con el mismo nombre de archivo comparten `<slug>`, asi
        que la segunda se guarda en `<slug>_t<id>` (ver
        `onboarding.compiled_template_dir`).
        """
        suffix = "_t%d" % int(tid)
        found = []
        try:
            names = sorted(os.listdir(self.compiled_root))
        except OSError:
            return found
        for name in names:
            if not name.endswith(suffix):
                continue
            path = os.path.join(self.compiled_root, name, "manifest.json")
            if not os.path.isfile(path):
                continue
            data, error, _local_paths = doctor._load_manifest(path)
            if error is None and self._manifest_template_id(data) == int(tid):
                found.append({"path": path, "manifest": data})
        return found

    def _find_manifest(self, template_id, repo=None, row=None):
        tid = int(template_id)
        cache_key = (tid, os.path.realpath(self.db_path))
        cached = getattr(self, "_manifest_cache", {}).get(cache_key)
        owns_repo = repo is None
        if owns_repo:
            repo = self._read_repo()
        active_tids: set[int] = set()
        try:
            if row is None:
                row = self._template_row(repo, tid)
            if cached is not None:
                meta_json, row_vid, path, file_sig, data = cached
                if (meta_json == row["metadata_json"] and row_vid == row["variant_id"]
                        and os.path.isfile(path)):
                    st = os.stat(path)
                    if file_sig == (st.st_mtime_ns, st.st_size):
                        return path, data
            active_tids = {
                int(r["id"])
                for r in repo.conn.execute("SELECT id FROM templates").fetchall()
            }
            try:
                meta = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            raw = meta.get("compiled_manifest") if isinstance(meta, dict) else None
        except Exception:
            raw = None
        finally:
            if owns_repo:
                repo.close()
        row_vid = (row["variant_id"] if (row is not None and "variant_id" in row.keys()) else None)

        def remember(path, data):
            if row is not None:
                try:
                    st = os.stat(path)
                    if not hasattr(self, "_manifest_cache"):
                        self._manifest_cache = {}
                    self._manifest_cache[cache_key] = (
                        row["metadata_json"], row_vid, path, (st.st_mtime_ns, st.st_size), data)
                except OSError:
                    pass
            return path, data

        if raw:
            candidates = [str(raw)] if os.path.isabs(str(raw)) else [
                os.path.join(self.compiled_root, str(raw)),
                os.path.join(self.workspace_dir, str(raw)),
            ]
            resolved = next((os.path.abspath(p) for p in candidates if os.path.isfile(p)), None)
            if resolved:
                data, error, _local_paths = doctor._load_manifest(resolved)
                if error is None:
                    m_tid = self._manifest_template_id(data)
                    if m_tid == tid:
                        if row_vid is not None:
                            cur_vid = (data.get("template") or {}).get("variant_id")
                            if cur_vid != int(row_vid):
                                data = self._persist_rebound_manifest(
                                    resolved, data, tid, variant_id=row_vid)
                        return remember(resolved, data)
                    if (row is not None and m_tid not in active_tids
                            and self._manifest_matches_row_by_name(data, row)):
                        rebound = self._persist_rebound_manifest(
                            resolved, data, tid, variant_id=row_vid)
                        return remember(resolved, rebound)
        # Primero la copia propia `<slug>_t<id>` (sucursales homonimas), luego
        # el resto de manifests del workspace.
        entries = self._own_compiled_manifests(tid) + self._manifests()
        tid_matches = [
            entry for entry in entries
            if self._manifest_template_id(entry["manifest"]) == tid
        ]
        if tid_matches:
            chosen = None
            if row is not None:
                chosen = next(
                    (e for e in tid_matches
                     if self._manifest_matches_row_by_name(e["manifest"], row)),
                    None,
                )
            if chosen is None:
                chosen = tid_matches[0]
            if row_vid is not None:
                cur_vid = (chosen["manifest"].get("template") or {}).get("variant_id")
                if cur_vid != int(row_vid):
                    rebound = self._persist_rebound_manifest(
                        chosen["path"], chosen["manifest"], tid,
                        variant_id=row_vid)
                    return remember(chosen["path"], rebound)
            return remember(chosen["path"], chosen["manifest"])
        if row is not None:
            for entry in entries:
                m_tid = self._manifest_template_id(entry["manifest"])
                if (m_tid not in active_tids
                        and self._manifest_matches_row_by_name(entry["manifest"], row)):
                    rebound = self._persist_rebound_manifest(
                        entry["path"], entry["manifest"], tid,
                        variant_id=row_vid)
                    return remember(entry["path"], rebound)
        return None, None

    @staticmethod
    def _manifest_page(manifest: dict, page_slug: str):
        """Pagina del manifest por slug o nombre (incluye 'Pag N' por digitos)."""
        wanted = _norm(page_slug)
        digits = "".join(ch for ch in wanted if ch.isdigit())
        pages = manifest.get("pages") or []
        for page in pages:
            if any(_norm(page.get(key)) == wanted for key in ("slug", "name")
                   if page.get(key)):
                return page
        if digits:
            for page in pages:
                name_digits = "".join(ch for ch in str(page.get("name") or "")
                                      if ch.isdigit())
                if name_digits == digits:
                    return page
        return None

    def _page_compositor_stale(self, manifest: dict, page_slug: str) -> bool:
        """True si el fondo de la pagina lo genero un compositor anterior.

        Solo aplica a paquetes multipagina: ahi el aislamiento entre paginas
        invalida los fondos viejos. Un paquete de una sola pagina no cambia.
        """
        if len(manifest.get("pages") or []) <= 1:
            return False
        target = self._manifest_page(manifest, page_slug)
        if target is None:
            return False
        from autocarta.exporter.native_compositor import COMPOSITOR_VERSION
        version = (target.get("compositor_version")
                   or manifest.get("compositor_version") or 0)
        try:
            return int(version) < int(COMPOSITOR_VERSION)
        except (TypeError, ValueError):
            return True

    def _manifest_needs_page_compile(self, manifest: dict, page_slug: str) -> bool:
        """True si el paquete es multipagina y la pagina aun usa un fondo compartido."""
        pages = manifest.get("pages") or []
        if len(pages) <= 1:
            return False
        target = self._manifest_page(manifest, page_slug)
        if target is None:
            return False
        if target.get("shared_background") is True:
            return True
        if manifest.get("generated_by") != "autocarta.onboarding":
            return False
        bg = os.path.basename(str(target.get("background") or ""))
        if not bg:
            return False
        shared = sum(1 for page in pages
                     if os.path.basename(str(page.get("background") or "")) == bg)
        return shared >= 2

    def _invalidate_preview_cache(self, manifest_path: str) -> None:
        try:
            getattr(self, "_page_link_cache", {}).clear()
            path = os.path.abspath(str(manifest_path))
            doctor._invalidate_manifest(path)
            self._manifest_cache = {
                key: value for key, value in getattr(self, "_manifest_cache", {}).items()
                if os.path.realpath(value[2]) != os.path.realpath(path)}
            cache = preview_engine._CACHE
            with cache._lock:
                cache._manifests = {k: v for k, v in cache._manifests.items() if k[0] != path}
                cache._applied_pages = {
                    k: v for k, v in cache._applied_pages.items() if k[0][0] != path}
                compiled_dir = os.path.realpath(os.path.dirname(path))
                cache._renders = type(cache._renders)(
                    (k, v) for k, v in cache._renders.items() if k[0] != compiled_dir)
                cache._canvases = type(cache._canvases)(
                    (k, v) for k, v in cache._canvases.items() if k[0] != compiled_dir)
                # Guias y geometrias salen del manifest viejo: si no se tiran, la
                # vista previa queda desalineada despues de recompilar.
                if hasattr(cache, "_guides"):
                    cache._guides = {}
                if hasattr(cache, "_geometries"):
                    cache._geometries = {}
        except Exception:
            pass

    def _get_template_lock(self, tid: int) -> threading.Lock:
        tid = int(tid)
        with self._bg_compile_guard:
            lock = self._bg_compile_locks.get(tid)
            if lock is None:
                lock = threading.Lock()
                self._bg_compile_locks[tid] = lock
            return lock

    def _precompile_remaining_pages_async(self, tid: int, master_path: str,
                                          out_dir: str, skip_slug: str | None = None):
        tid = int(tid)
        with self._bg_compile_guard:
            if tid in self._bg_compile_inflight:
                return None
            self._bg_compile_inflight.add(tid)

        def _worker():
            try:
                from autocarta.exporter import photoshop_exporter as PE
                from autocarta.exporter import template_compiler as TC
                with self._get_template_lock(tid):
                    blueprint = PE.load_blueprint_readonly(self.db_path, tid)
                    skip = {str(skip_slug)} if skip_slug else None
                    TC.compile_template_preview_native_fast(
                        master_path, blueprint, out_dir, max_dim=1400, skip_slugs=skip)
                    mpath, _manifest = self._find_manifest(tid)
                    if mpath:
                        self._invalidate_preview_cache(mpath)
            except Exception:
                logger.warning("precompilado de fondos en segundo plano fallo (plantilla %s)",
                               tid, exc_info=True)
            finally:
                with self._bg_compile_guard:
                    self._bg_compile_inflight.discard(tid)

        thread = threading.Thread(target=_worker,
                                  name="autocarta-bgcompile-%s" % tid, daemon=True)
        thread.start()
        return thread

    def _prerender_state(self):
        lock = getattr(self, "_prerender_lock", None)
        if lock is None:
            lock = self._prerender_lock = threading.Lock()
            self._prerender_inflight = {}
            self._prerender_warmed = set()
        return lock, self._prerender_inflight, self._prerender_warmed

    def _prerender_first_page_async(self, template_id, category_code=None,
                                    page_slug=None, variant_id=None):
        """Calienta en segundo plano la primera pagina al abrir la plantilla.

        Resuelve manifiesto/variante en el hilo llamante y en el hilo solo
        llama a ``render_page_preview`` (que abre su propia conexion), asi
        ``close()`` puede esperar brevemente sin dejar hilos sobre una BD
        cerrada. Devuelve el hilo lanzado o None si ya estaba en curso o
        la primera pagina ya se calento para esta firma del manifiesto.
        """
        if getattr(self, "_closed", False):
            return None
        lock, inflight, warmed = self._prerender_state()
        try:
            tid = int(template_id)
            path, manifest = self._find_manifest(tid)
            if not path or not manifest:
                return None
            pages = manifest.get("pages") or []
            if not pages:
                return None
            first = pages[0]
            slug = str(page_slug or first.get("slug") or first.get("name") or "")
            if not slug:
                return None
            vid = variant_id
            if vid is None:
                repo = self._repo()
                try:
                    trow = self._template_row(repo, tid)
                    if category_code:
                        var = self._variant(repo, trow["brand_id"], category_code)
                        vid = var["id"] if var is not None else trow["variant_id"]
                    else:
                        vid = trow["variant_id"]
                finally:
                    repo.close()
            if vid is None:
                return None
            vid = int(vid)
            try:
                st = os.stat(path)
                sig = (tid, slug, vid, st.st_mtime_ns, st.st_size)
            except OSError:
                sig = (tid, slug, vid)
            with lock:
                if sig in warmed:
                    return None
                existing = inflight.get(tid)
                if existing is not None and existing.is_alive():
                    return existing
        except Exception:
            logger.debug("No se pudo preparar el pre-render de la primera pagina",
                         exc_info=True)
            return None

        def _worker():
            try:
                if getattr(self, "_closed", False):
                    return
                try:
                    self._ensure_page_preview_background(tid, slug, path, manifest)
                except Exception:
                    logger.debug("Fondo previo al pre-render no listo (plantilla %s)",
                                 tid, exc_info=True)
                if getattr(self, "_closed", False):
                    return
                preview_engine.render_page_preview(
                    path, self.db_path, vid, slug, template_id_override=tid)
                with lock:
                    warmed.add(sig)
            except Exception:
                logger.debug("Pre-render de primera pagina fallo (plantilla %s)",
                             tid, exc_info=True)
            finally:
                with lock:
                    inflight.pop(tid, None)

        thread = threading.Thread(target=_worker,
                                  name="autocarta-prerender-%s" % tid, daemon=True)
        with lock:
            inflight[int(tid)] = thread
        thread.start()
        return thread

    @staticmethod
    def _background_skip_key(manifest_path: str):
        """Firma del manifest para no reintentar la recompilacion en cada refresco."""
        try:
            st = os.stat(manifest_path)
        except OSError:
            return None
        return (os.path.realpath(manifest_path), st.st_mtime_ns, st.st_size)

    def _ensure_page_preview_background(self, tid: int, page_slug: str,
                                        manifest_path: str | None = None,
                                        manifest: dict | None = None) -> bool:
        """Prepara el fondo real de una pagina antes de la vista previa (sin bloquear mucho).

        Recompila una sola vez las paginas con fondo compartido y las que
        genero un compositor anterior (aislamiento de paginas + ICC actuales).
        """
        try:
            if manifest_path is None or manifest is None:
                manifest_path, manifest = self._find_manifest(tid)
            if not manifest_path or not manifest:
                return False
            shared = self._manifest_needs_page_compile(manifest, page_slug)
            stale = not shared and self._page_compositor_stale(manifest, page_slug)
            if not shared and not stale:
                return False
            skip_key = self._background_skip_key(manifest_path) if stale else None
            if skip_key is not None and skip_key in self._stale_bg_skipped:
                return False
            from autocarta.exporter import photoshop_exporter as PE
            repo = self._repo()
            try:
                trow = self._template_row(repo, tid)
                master = workspace.resolve_template_path(
                    trow, self._settings().get("masters_root"))
            finally:
                repo.close()
            master_path = str(master.get("path") or "")
            supported = (bool(master.get("exists"))
                         and os.path.splitext(master_path)[1].lower()
                         in (".tif", ".tiff", ".psd", ".psb"))
            if not supported:
                if skip_key is not None:
                    # Sin maestro en disco (paquete portable): conservar el fondo
                    # actual sin reintentar en cada refresco.
                    self._stale_bg_skipped.add(skip_key)
                return False
            out_dir = os.path.dirname(os.path.abspath(manifest_path))
            with self._get_template_lock(tid):
                _mpath, current = self._find_manifest(tid)
                if not current or not (
                        self._manifest_needs_page_compile(current, page_slug)
                        or self._page_compositor_stale(current, page_slug)):
                    return False
                from autocarta.exporter import template_compiler as TC
                blueprint = PE.load_blueprint_readonly(self.db_path, int(tid))
                TC.compile_single_page_preview_native(
                    master_path, blueprint, out_dir, str(page_slug), max_dim=1400)
                # Sella la version para que esta pagina no se vuelva a compilar.
                from autocarta import onboarding as _onb
                _onb.stamp_compositor_version(manifest_path, str(page_slug))
                self._invalidate_preview_cache(manifest_path)
            if shared:
                self._precompile_remaining_pages_async(
                    int(tid), master_path, out_dir, skip_slug=str(page_slug))
            return True
        except Exception:
            logger.warning("no se pudo preparar el fondo real de la pagina %s (plantilla %s)",
                           page_slug, tid, exc_info=True)
            return False

    def _page_map(self, repo, brand_id, menu=None, variant_id: int | None = None):
        """product_id -> pagina + posicion visual real (arriba -> abajo).

        Usa el ``visual_order`` guardado (calculado con
        ``blueprint.spatial_order`` al guardar/rellenar); si la BD aun no
        lo tiene, lo calcula en vivo con el mismo algoritmo por columnas.
        Nunca ordena solo por ``line_y`` (intercalaba columnas).
        """
        bp_cols = {r[1] for r in repo.conn.execute(
            "PRAGMA table_info(blueprint_slots)")}
        vo_expr = "bs.visual_order" if "visual_order" in bp_cols else "NULL"
        sql = ("SELECT t.id AS template_id, t.menu_type, bs.product_id, bs.price_label,"
               " bs.page_name, bs.id AS slot_id, bs.slot_key, bs.line_index,"
               " bs.layer_index, bs.bbox_json, " + vo_expr + " AS visual_order, p.section"
               " FROM blueprint_slots bs JOIN templates t ON t.id=bs.template_id"
               " LEFT JOIN products p ON p.id=bs.product_id"
               " WHERE bs.product_id IS NOT NULL AND (t.brand_id=? OR t.brand_id IS NULL)")
        params = [brand_id]
        if menu:
            sql += " AND t.menu_type=?"
            params.append(menu)
        if variant_id is not None:
            sql += " AND (t.variant_id=? OR t.variant_id IS NULL)"
            params.append(int(variant_id))
            sql += " ORDER BY (t.variant_id IS NULL), t.id, bs.id"
        else:
            sql += " ORDER BY t.id, bs.id"
        rows = [dict(r) for r in repo.conn.execute(sql, params)]

        per_page = {}
        for row in rows:
            per_page.setdefault((row["template_id"], row["page_name"]), []).append(row)
        rank = {}
        for slots in per_page.values():
            if slots and all(s.get("visual_order") is not None for s in slots):
                for slot in slots:
                    rank[int(slot["slot_id"])] = int(slot["visual_order"])
            else:
                for order, slot in enumerate(_order_page_slots(slots), start=1):
                    rank[int(slot["slot_id"])] = order

        mapping = {}
        for row in rows:
            product_id = row["product_id"]
            if product_id in mapping and (product_id, row["price_label"]) in mapping:
                continue
            line = row["line_index"]
            page_name = row["page_name"]
            page = {
                "template_id": row["template_id"],
                "page_name": page_name,
                "page_number": _page_number(page_name),
                "page_slug": re.sub(r"[^a-z0-9]+", "", _norm(page_name)) or None,
                "menu_type": row["menu_type"],
                "slot_id": int(row["slot_id"]),
                "slot_key": row["slot_key"],
                "slot_line_index": int(line) if line is not None else None,
                "visual_y": _slot_visual_y(row),
                "visual_order": rank[int(row["slot_id"])],
                "layer_index": row["layer_index"],
            }
            mapping.setdefault((product_id, row["price_label"]), page)
            mapping.setdefault(product_id, page)
        return mapping

    def _serialize(self, record, price_map, page_map, variant_code):
        final = record["final_price"]
        compare = price_map.get((record["product_id"], record["price_label"]))
        delta = None
        if final is not None and compare is not None:
            delta = str(_decimal(final, Decimal("0")) - compare)
        page = (page_map.get((record["product_id"], record["price_label"]))
                or page_map.get(record["product_id"]) or {})
        slot_line_index = page.get("slot_line_index")
        visual_y = page.get("visual_y")
        section = record["section"] or ""
        display_section = _display_section(section, page.get("page_name"))
        return {
            "row_index": None,
            "product_price_id": record["product_price_id"],
            "product_id": record["product_id"],
            "brand_code": record.get("brand_code"),
            "category_code": variant_code,
            "price_label": record["price_label"],
            "display_name": record["display_name"],
            "portion": record["portion"],
            "section": section,
            "section_clean": display_section,
            "display_section": display_section,
            "menu_type": record["menu_type"],
            "page_name": page.get("page_name"),
            "page_number": page.get("page_number"),
            "page_slug": page.get("page_slug"),
            "template_id": page.get("template_id"),
            "slot_id": page.get("slot_id"),
            "slot_line_index": slot_line_index,
            "visual_y": visual_y if visual_y is not None else slot_line_index,
            "visual_order": page.get("visual_order"),
            "base_price": record["current_price"],
            "active_price": final,
            "compare_price": None if compare is None else str(compare),
            "delta": delta,
            "active": bool(record["active_in_variant"]),
        }

    def _row_by_id(self, repo, product_price_id, page_map=None):
        row = repo.conn.execute(
            "SELECT pp.id AS product_price_id, pp.product_id, pp.price_label,"
            " pp.current_price, pp.final_price, pp.active_in_variant,"
            " p.display_name, p.portion, p.section, p.menu_type,"
            " v.code AS variant_code, b.code AS brand_code"
            " FROM product_prices pp JOIN products p ON p.id=pp.product_id"
            " JOIN variants v ON v.id=pp.variant_id JOIN brands b ON b.id=p.brand_id"
            " WHERE pp.id=?", (int(product_price_id),)).fetchone()
        if row is None:
            return None
        pages = page_map if page_map is not None else {}
        return self._serialize(dict(row), {}, pages, row["variant_code"])

    def _backup_db(self, label: str) -> str:
        out_dir = os.path.join(self.workspace_dir, "backups")
        os.makedirs(out_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        path = os.path.join(out_dir, "%s_%s.sqlite" % (stamp, _slug(label)))
        tmp = path + ".tmp"
        src = _sqlite_readonly(self.db_path)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.replace(tmp, path)
        return path

    # ------------------------------------------------------------------ #
    # Bootstrap / catalogo                                                #
    # ------------------------------------------------------------------ #
    @_guard
    def consume_initial_archive(self) -> dict:
        """Abre una sola vez el ``.autocarta`` recibido por doble clic / CLI."""
        pending = self._pending_archive
        self._pending_archive = None
        if not pending:
            return {"ok": True, "archive": None, "brand_code": None}
        if not os.path.isfile(pending):
            return {"ok": False, "archive": pending, "brand_code": None,
                    "error": "No se encontró el proyecto: %s" % pending}
        result = self.import_project_file(pending)
        return {"ok": bool(result.get("ok")), "archive": pending,
                "brand_code": result.get("brand_code"),
                "brand_name": result.get("brand_name"),
                "unlinked_masters": result.get("unlinked_masters") or [],
                "error": result.get("error")}

    @_guard
    def get_bootstrap(self) -> dict:
        from autocarta import __version__ as app_version

        archive_open = self.consume_initial_archive()
        pending_art_ops: list = []
        repo = self._repo()
        try:
            brands = [dict(r) for r in repo.conn.execute("SELECT * FROM brands ORDER BY id")]
            variants = [dict(r) for r in repo.conn.execute("SELECT * FROM variants ORDER BY id")]

            _MENU_ORDER = {"desayunos": 0, "comidas": 1, "bebidas": 2, "cenas": 3, "postres": 4}

            def _sort_menus(items):
                uniq = list(dict.fromkeys(str(m).strip() for m in items if str(m or "").strip()))
                return sorted(uniq, key=lambda m: (_MENU_ORDER.get(m.lower(), 50), m.lower()))

            menus_by_brand = {}
            for r in repo.conn.execute(
                "SELECT DISTINCT brand_id, menu_type FROM products"
                " WHERE menu_type IS NOT NULL AND menu_type!=''"
                " UNION SELECT DISTINCT brand_id, menu_type FROM templates"
                " WHERE menu_type IS NOT NULL AND menu_type!=''"
            ):
                menus_by_brand.setdefault(str(r["brand_id"]), []).append(r["menu_type"])
            menus_by_brand = {k: _sort_menus(v) for k, v in menus_by_brand.items()}
            all_menus = _sort_menus(m for lst in menus_by_brand.values() for m in lst)
            templates = []
            entries = self._manifests()
            entries_by_path = {}
            entries_by_tid = {}
            compiled = {}
            for entry in entries:
                epath = entry.get("path")
                if epath:
                    entries_by_path[os.path.realpath(epath)] = entry
                tid = (entry["manifest"].get("template") or {}).get("id")
                if tid is not None:
                    entries_by_tid.setdefault(int(tid), []).append(entry)
            tpl_rows = repo.conn.execute("SELECT * FROM templates ORDER BY id").fetchall()
            active_tids = {int(r["id"]) for r in tpl_rows}
            for row in tpl_rows:
                item = dict(row)
                try:
                    meta = json.loads(item.get("metadata_json") or "{}")
                    if not isinstance(meta, dict):
                        meta = {}
                except ValueError:
                    meta = {}
                row_tid = int(row["id"])
                entry = None
                raw_manifest = meta.get("compiled_manifest")
                if raw_manifest:
                    cand_paths = [str(raw_manifest)] if os.path.isabs(str(raw_manifest)) else [
                        os.path.join(self.compiled_root, str(raw_manifest)),
                        os.path.join(self.workspace_dir, str(raw_manifest)),
                    ]
                    resolved_manifest = next(
                        (os.path.realpath(p) for p in cand_paths if os.path.isfile(p)),
                        None,
                    )
                    if resolved_manifest and resolved_manifest in entries_by_path:
                        cand = entries_by_path[resolved_manifest]
                        m_tid = (cand["manifest"].get("template") or {}).get("id")
                        if m_tid == row_tid:
                            entry = cand
                        elif (m_tid not in active_tids
                                and self._manifest_matches_row_by_name(cand["manifest"], row)):
                            rebound = self._persist_rebound_manifest(
                                cand["path"], cand["manifest"], row_tid,
                                variant_id=row["variant_id"])
                            entry = {"path": cand["path"], "manifest": rebound}
                if entry is None:
                    tid_cands = entries_by_tid.get(row_tid, [])
                    if tid_cands:
                        entry = next(
                            (c for c in tid_cands
                             if self._manifest_matches_row_by_name(c["manifest"], row)),
                            None,
                        )
                        if entry is None and len(tid_cands) == 1:
                            entry = tid_cands[0]
                if entry is None:
                    for cand in entries:
                        m_tid = (cand["manifest"].get("template") or {}).get("id")
                        if (m_tid not in active_tids
                                and self._manifest_matches_row_by_name(cand["manifest"], row)):
                            rebound = self._persist_rebound_manifest(
                                cand["path"], cand["manifest"], row_tid,
                                variant_id=row["variant_id"])
                            entry = {
                                "path": cand["path"],
                                "manifest": rebound,
                            }
                            break
                if entry is not None and row["variant_id"] is not None:
                    cur_vid = (entry["manifest"].get("template") or {}).get("variant_id")
                    if cur_vid != int(row["variant_id"]):
                        rebound = self._persist_rebound_manifest(
                            entry["path"], entry["manifest"], row_tid,
                            variant_id=row["variant_id"])
                        entry = {"path": entry["path"], "manifest": rebound}
                if entry is not None:
                    compiled[row_tid] = entry
                item["compiled"] = entry is not None
                item["compiled_manifest"] = entry["path"] if entry else None
                item["compiled_pages"] = len(entry["manifest"].get("pages") or []) if entry else 0
                item["language"] = meta.get("language") or "es"
                item["currency"] = meta.get("currency") or "MXN"
                item["structure"] = meta.get("structure") or "pag_folders"
                item["shared_prices_from"] = meta.get("shared_prices_from")
                item.pop("metadata_json", None)
                templates.append(item)
            try:
                from autocarta.db import art_ops as _art_ops

                pending_art_ops = _art_ops.list_pending_art_ops(repo.conn)
            except Exception:
                pending_art_ops = []
        finally:
            repo.close()

        categories = {}
        for variant in variants:
            categories.setdefault(variant["brand_id"], []).append(variant)
        active_brand = brands[0] if brands else None
        try:
            doc = doctor.run_doctor(self.workspace_dir, db_path=self.db_path, fast=True)
            doctor_summary = {"ok": doc["ok"], "errors": doc["errors"],
                              "warnings": doc["warnings"], "counts": doc["counts"]}
        except Exception as exc:
            doctor_summary = {"ok": False, "errors": [_friendly_error(exc)],
                              "warnings": [], "counts": {}}

        render_engine_info = self._resolve_render_engine(check_running=False)
        photoshop_available = bool(render_engine_info.get("photoshop_available"))

        settings = self._settings()
        recents = self._build_recent_projects(limit=5, compiled_by_tid=compiled)
        ui_state = dict(settings.get("ui_state") or {})
        opened_brand = archive_open.get("brand_code") if archive_open.get("ok") else None
        if opened_brand:
            ui_state["brand_code"] = opened_brand
        logger.info(
            "get_bootstrap listo: marcas=%d plantillas=%d motor=%s",
            len(brands), len(templates), render_engine_info.get("effective_engine", "auto"),
        )
        return {
            "ok": True,
            "app_version": app_version,
            "photoshop_available": photoshop_available,
            "branding": branding.load_branding(self.workspace_dir),
            "brands": brands,
            "active_brand": (next((b for b in brands
                                   if _norm(b.get("code")) == _norm(opened_brand)), active_brand)
                             if opened_brand else active_brand),
            "initial_brand_code": opened_brand,
            "open_editor": bool(opened_brand),
            "archive_opened": archive_open if archive_open.get("archive") else None,
            "categories": categories.get(active_brand["id"], []) if active_brand else [],
            "categories_by_brand": {str(k): v for k, v in categories.items()},
            "menus": (menus_by_brand.get(str(active_brand["id"])) if active_brand else None)
                     or all_menus or ["desayunos", "comidas", "bebidas"],
            "menus_by_brand": menus_by_brand,
            "templates": templates,
            "recent_projects": recents.get("projects") or [],
            "total_brands": recents.get("total_brands", len(brands)),
            "doctor": doctor_summary,
            "license": self.get_license_status(),
            "pending_art_ops": pending_art_ops,
            "settings": settings,
            "ui_state": settings.get("ui_state") or {},
            "workspace": self.workspace_dir,
            "db_path": self.db_path,
            "icc_profiles": IP.list_available_profiles(),
            "render_engine": render_engine_info,
        }

    # ------------------------------------------------------------------ #
    # Licenciamiento offline por clave firmada (0 internet, 0 admin)     #
    # ------------------------------------------------------------------ #
    def _check_license_gate(self) -> dict | None:
        from autocarta import licensing
        st = licensing.get_license_status(self.workspace_dir)
        if st.get("required") and not st.get("active"):
            return {
                "ok": False,
                "license_required": True,
                "license_status": st.get("status"),
                "error": st.get("error") or "Activa tu licencia de AutoCarta para continuar.",
            }
        return None

    @_guard
    def get_license_status(self) -> dict:
        from autocarta import licensing
        return licensing.get_license_status(self.workspace_dir)

    @_guard
    def activate_license(self, key_str: str) -> dict:
        from autocarta import licensing
        return licensing.activate_license(self.workspace_dir, key_str)

    @_guard
    def deactivate_license(self) -> dict:
        from autocarta import licensing
        return licensing.deactivate_license(self.workspace_dir)

    @_guard
    def list_icc_profiles(self) -> dict:
        """Los 5 perfiles CMYK curados para soft-proofing en el preview."""
        profiles = IP.list_available_profiles()
        return {"ok": True, "count": len(profiles),
                "icc_profiles": profiles, "profiles": profiles}

    @_guard
    def rename_product(self, product_id: int, new_name: str) -> dict:
        """Actualiza el nombre de un platillo (p. ej. al aceptar una corrección ortográfica)."""
        cleaned = str(new_name or "").strip()
        if not cleaned:
            return {"ok": False, "error": "El nombre del platillo no puede estar vacío"}
        new_canonical = _canonical_product_name(cleaned) or cleaned
        repo = self._repo()
        try:
            conn = repo.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT id, display_name, canonical_name FROM products WHERE id=?",
                    (int(product_id),),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return {"ok": False, "error": f"Platillo inexistente: {product_id}"}
                old_name = row["display_name"]
                old_canonical = row["canonical_name"]
                batch_id = repo.create_batch(
                    "rename", f"Renombrar platillo: {old_name} → {cleaned}",
                    {"product_id": int(product_id), "old_name": old_name,
                     "old_canonical": old_canonical,
                     "new_name": cleaned, "new_canonical": new_canonical})
                conn.execute(
                    "UPDATE products SET display_name=?, canonical_name=?, updated_at=datetime('now') WHERE id=?",
                    (cleaned, new_canonical, int(product_id)),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            self._session_dirty = True
            return {"ok": True, "batch_id": batch_id, "product_id": int(product_id),
                    "old_name": old_name, "new_name": cleaned}
        finally:
            repo.close()

    @_guard
    def add_product(self, brand_code: str, menu: str, display_name: str, price=None,
                    section: str | None = None, portion: str | None = None) -> dict:
        """Alta segura de producto desde la hoja: mismo nombre y precio en todas las variantes."""
        code = str(brand_code or "").strip()
        cleaned = str(display_name or "").strip()
        menu_type = str(menu or "").strip()
        if not code:
            return {"ok": False, "error": "La marca no puede estar vacía"}
        if not cleaned:
            return {"ok": False, "error": "El nombre del platillo no puede estar vacío"}
        if not menu_type:
            return {"ok": False, "error": "El menú no puede estar vacío"}
        repo = self._repo()
        try:
            conn = repo.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                brand = self._brand(repo, code)
                if brand is None:
                    conn.rollback()
                    return {"ok": False, "error": "marca inexistente: %s" % code}
                variants = conn.execute(
                    "SELECT id FROM variants WHERE brand_id=? ORDER BY id", (brand["id"],)
                ).fetchall()
                if not variants:
                    conn.rollback()
                    return {"ok": False, "error": "La marca no tiene variantes de precio"}
                raw_price = _decimal(price)
                final_price = "0" if raw_price is None else _fmt_price(raw_price)
                batch_id = repo.create_batch(
                    "product_create", "Alta de producto desde hoja: %s" % cleaned,
                    {"brand_code": brand["code"], "menu": menu_type,
                     "section": section or "General", "price": final_price})
                cur = conn.execute(
                    "INSERT INTO products(brand_id,menu_type,section,canonical_name,"
                    "display_name,portion,created_at,updated_at)"
                    " VALUES(?,?,?,?,?,?,datetime('now'),datetime('now'))",
                    (brand["id"], menu_type, section or "General", cleaned, cleaned,
                     portion or ""))
                pid = int(cur.lastrowid)
                for variant in variants:
                    price_id = repo.insert_price(
                        pid, variant["id"], "default", active=1,
                        current_price=final_price, raw_excel_price=final_price,
                        final_price=final_price)
                    after = dict(repo.get_price(pid, variant["id"], "default"))
                    repo.record_history(batch_id, price_id, None, after, "added",
                                        product_created=True)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            self._session_dirty = True
            return {"ok": True, "product_id": pid, "display_name": cleaned}
        finally:
            repo.close()

    @_guard
    @_require_license
    def delete_product(self, product_id: int) -> dict:
        """Baja física y auditable de un platillo y todo su historial de precios."""
        pid = int(product_id)
        self._backup_db("pre_delete_product")
        repo = self._repo()
        try:
            conn = repo.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                product = conn.execute(
                    "SELECT id, display_name FROM products WHERE id=?", (pid,)
                ).fetchone()
                if product is None:
                    conn.rollback()
                    return {"ok": False, "error": "producto inexistente: %s" % pid}
                tables = self._table_names(conn)
                batch_id = repo.create_batch(
                    "product_delete", "Baja de producto: %s" % product["display_name"],
                    {"product_id": pid, "display_name": product["display_name"]})
                conn.execute(
                    "DELETE FROM price_history WHERE product_price_id IN"
                    " (SELECT id FROM product_prices WHERE product_id=?)", (pid,))
                if "price_bindings" in tables:
                    conn.execute("DELETE FROM price_bindings WHERE product_id=?", (pid,))
                conn.execute("DELETE FROM blueprint_slots WHERE product_id=?", (pid,))
                conn.execute("DELETE FROM product_prices WHERE product_id=?", (pid,))
                conn.execute("DELETE FROM products WHERE id=?", (pid,))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            self._session_dirty = True
            return {"ok": True, "deleted_product_id": pid}
        finally:
            repo.close()

    @_guard
    @_require_license
    def delete_price_option(self, product_id: int, price_label: str) -> dict:
        """Baja de una sola opción de precio (p. ej. ``opcion_2``), sin tocar el platillo."""
        pid = int(product_id)
        label = str(price_label or "").strip()
        if not label or label.lower() == "default":
            return {"ok": False,
                    "error": "Usa eliminar platillo para borrar la fila principal."}
        repo = self._repo()
        try:
            conn = repo.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                product = conn.execute(
                    "SELECT id, display_name FROM products WHERE id=?", (pid,)).fetchone()
                if product is None:
                    conn.rollback()
                    return {"ok": False, "error": "producto inexistente: %s" % pid}
                has_bindings = "price_bindings" in self._table_names(conn)
                # Snapshot completo ANTES de borrar: el undo/redo reconstruye filas exactas.
                # Se lee ya con el lock tomado para que el snapshot no quede viejo.
                pp_rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM product_prices WHERE product_id=?"
                    " AND lower(price_label)=lower(?) ORDER BY id", (pid, label))]
                if not pp_rows:
                    conn.rollback()
                    return {"ok": False, "error": "No se encontró esa opción de precio."}
                ids = [int(r["id"]) for r in pp_rows]
                marks = ",".join("?" * len(ids))
                hist_rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM price_history WHERE product_price_id IN (%s)"
                    " ORDER BY id" % marks, ids)]
                slot_rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM blueprint_slots WHERE product_id=?"
                    " AND lower(price_label)=lower(?) ORDER BY id", (pid, label))]
                bind_rows = []
                if has_bindings:
                    bind_rows = [dict(r) for r in conn.execute(
                        "SELECT * FROM price_bindings WHERE product_id=?"
                        " AND lower(price_label)=lower(?) ORDER BY id", (pid, label))]
                batch_id = repo.create_batch(
                    "price_option_delete",
                    "Eliminar opción %s: %s" % (label, product["display_name"]),
                    {"kind": "price_option_delete", "product_id": pid,
                     "price_label": label,
                     "snapshot": {"product_prices": pp_rows,
                                  "price_history": hist_rows,
                                  "blueprint_slots": slot_rows,
                                  "price_bindings": bind_rows}})
                conn.execute(
                    "DELETE FROM price_history WHERE product_price_id IN (%s)" % marks, ids)
                if has_bindings:
                    conn.execute(
                        "DELETE FROM price_bindings WHERE product_id=?"
                        " AND lower(price_label)=lower(?)", (pid, label))
                conn.execute(
                    "DELETE FROM blueprint_slots WHERE product_id=?"
                    " AND lower(price_label)=lower(?)", (pid, label))
                conn.execute(
                    "DELETE FROM product_prices WHERE id IN (%s)" % marks, ids)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            self._session_dirty = True
            return {"ok": True, "batch_id": batch_id, "product_id": pid,
                    "price_label": label, "deleted_prices": len(pp_rows)}
        finally:
            repo.close()

    @_guard
    def preview_unify_variants(self, brand_code: str, menu_type: str,
                               source_variant_code: str | None = None,
                               target_variant_code: str | None = None) -> dict:
        """Sugiere unificaciones de platillos sin modificar la base de datos."""
        from autocarta.db.unify_variants import suggest_variant_unifications

        return suggest_variant_unifications(
            self.db_path, self.compiled_root, brand_code, menu_type,
            source_variant_code, target_variant_code,
        )

    @_guard
    def apply_unify_variants(self, brand_code: str, menu_type: str, pairs: list) -> dict:
        """Unifica los pares elegidos y conserva los textos de cada variante."""
        from autocarta.db.unify_variants import apply_variant_unifications

        result = apply_variant_unifications(self.db_path, pairs)
        if result.get("merged_count", 0) > 0:
            self._session_dirty = True
        return result

    @_guard
    def rename_category(self, brand_code: str, category_code: str, new_name: str) -> dict:
        """Renombra una columna de la hoja (variante) sin tocar su codigo."""
        cleaned = str(new_name or "").strip()
        if not cleaned:
            return {"ok": False, "error": "El nombre de la columna no puede estar vacío"}
        repo = self._repo()
        try:
            conn = repo.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                brand = self._brand(repo, brand_code)
                if brand is None:
                    conn.rollback()
                    return {"ok": False, "error": "marca inexistente: %s" % brand_code}
                variant = self._variant(repo, brand["id"], category_code)
                if variant is None:
                    conn.rollback()
                    return {"ok": False, "error": "categoria inexistente: %s" % category_code}
                needle = _norm(cleaned)
                for row in conn.execute(
                        "SELECT id, name FROM variants WHERE brand_id=? ORDER BY id",
                        (brand["id"],)):
                    if int(row["id"]) != int(variant["id"]) and _norm(row["name"]) == needle:
                        conn.rollback()
                        return {"ok": False,
                                "error": "Ya existe una columna con ese nombre: %s" % row["name"]}
                conn.execute("UPDATE variants SET name=? WHERE id=?",
                             (cleaned, variant["id"]))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            self._session_dirty = True
            return {"ok": True, "category": {"id": int(variant["id"]),
                                             "code": variant["code"], "name": cleaned}}
        finally:
            repo.close()

    @_guard
    @_require_license
    def delete_category(self, brand_code: str, category_code: str) -> dict:
        """Baja de una columna de precios preservando las plantillas de la marca."""
        repo = self._repo()
        try:
            conn = repo.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                brand = self._brand(repo, brand_code)
                if brand is None:
                    conn.rollback()
                    return {"ok": False, "error": "marca inexistente: %s" % brand_code}
                variant = self._variant(repo, brand["id"], category_code)
                if variant is None:
                    conn.rollback()
                    return {"ok": False, "error": "categoria inexistente: %s" % category_code}
                variants = conn.execute(
                    "SELECT id FROM variants WHERE brand_id=? ORDER BY id",
                    (brand["id"],)).fetchall()
                if len(variants) <= 1:
                    conn.rollback()
                    return {"ok": False, "error": "No puedes eliminar la única columna de precios"}
                remaining = [r for r in variants if int(r["id"]) != int(variant["id"])]
                conn.execute(
                    "DELETE FROM price_history WHERE product_price_id IN"
                    " (SELECT id FROM product_prices WHERE variant_id=?)", (variant["id"],))
                conn.execute("DELETE FROM product_prices WHERE variant_id=?", (variant["id"],))
                conn.execute("DELETE FROM menus WHERE variant_id=?", (variant["id"],))
                conn.execute("UPDATE templates SET variant_id=? WHERE variant_id=?",
                             (remaining[0]["id"], variant["id"]))
                conn.execute("DELETE FROM variants WHERE id=?", (variant["id"],))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            self._session_dirty = True
            return {"ok": True, "deleted_code": variant["code"]}
        finally:
            repo.close()

    @_guard
    def list_sheet_rows(self, brand_code: str, category_code: str, menu: str | None = None,
                        compare_category_code: str | None = None,
                        query: str | None = None) -> dict:
        repo = self._repo()
        try:
            brand = self._brand(repo, brand_code)
            if brand is None:
                return {"ok": False, "error": "marca inexistente: %s" % brand_code}
            variant = self._variant(repo, brand["id"], category_code)
            if variant is None:
                return {"ok": False, "error": "categoria inexistente: %s" % category_code}
            compare = self._variant(repo, brand["id"], compare_category_code) \
                if compare_category_code else None

            sql = ("SELECT pp.id AS product_price_id, pp.product_id, pp.price_label,"
                   " pp.current_price, pp.final_price, pp.active_in_variant,"
                   " p.display_name, p.portion, p.section, p.menu_type,"
                   " v.code AS variant_code, b.code AS brand_code"
                   " FROM product_prices pp JOIN products p ON p.id=pp.product_id"
                   " JOIN variants v ON v.id=pp.variant_id JOIN brands b ON b.id=p.brand_id"
                   " WHERE pp.variant_id=? AND p.brand_id=?")
            params = [variant["id"], brand["id"]]
            if menu and _norm(menu) not in ("all", "todas", "todos"):
                sql += " AND p.menu_type=?"
                params.append(menu)
            sql += " ORDER BY p.menu_type, p.section, p.display_name, pp.id"
            records = [dict(r) for r in repo.conn.execute(sql, params)]

            compare_prices = {}
            if compare is not None:
                compare_prices = {
                    (r["product_id"], r["price_label"]): _decimal(r["final_price"])
                    for r in repo.conn.execute(
                        "SELECT product_id, price_label, final_price FROM product_prices"
                        " WHERE variant_id=?", (compare["id"],))}

            page_map = self._page_map(repo, brand["id"], menu if menu and _norm(menu)
                                      not in ("all", "todas", "todos") else None,
                                      variant_id=int(variant["id"]))
            try:
                has_portions = repo.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='portion_edits'"
                ).fetchone()
                portion_counts = {
                    int(row["product_id"]): int(row["n"])
                    for row in repo.conn.execute(
                        "SELECT product_id, COUNT(*) AS n FROM portion_edits GROUP BY product_id"
                    )
                } if has_portions else {}
            except Exception:
                portion_counts = {}
            needle = _norm(query)
            items = []
            for record in records:
                item = self._serialize(record, compare_prices, page_map, variant["code"])
                item["portion_edited_count"] = int(
                    portion_counts.get(int(record["product_id"]), 0))
                if needle:
                    hay = _norm(" ".join(str(item[k] or "") for k in
                                         ("display_name", "section", "portion",
                                          "active_price", "base_price")))
                    if needle not in hay:
                        continue
                items.append(item)
            # Pagina en orden natural (1, 2, ..., 10, 11, 13; nunca alfabetico
            # Pag 1, Pag 11, Pag 3) y dentro de la pagina el orden espacial.
            from autocarta.blueprint.spatial_order import natural_page_sort_key

            items.sort(key=lambda item: (
                str(item.get("menu_type") or "").lower(),
                natural_page_sort_key(str(item.get("page_name") or "")),
                item["visual_order"] if item["visual_order"] is not None else 999999,
                str(item.get("display_name") or "").lower(),
                item.get("price_label") or "",
                int(item["product_price_id"]),
            ))
            for row_index, item in enumerate(items):
                item["row_index"] = row_index

            return {"ok": True, "brand_code": brand["code"],
                    "category_code": variant["code"], "menu": menu,
                    "compare_category_code": compare["code"] if compare else None,
                    "count": len(items), "rows": items}
        finally:
            repo.close()

    @_guard
    def list_dish_portions(self, brand_code: str, category_code: str,
                           product_id: int) -> dict:
        brand_id = None
        variant_id = None
        repo = self._repo()
        try:
            brand = self._brand(repo, brand_code)
            if brand is not None:
                brand_id = int(brand["id"])
                if category_code:
                    try:
                        variant = self._variant(repo, brand_id, category_code)
                        if variant is not None:
                            variant_id = int(variant["id"])
                    except Exception:
                        variant_id = None
        finally:
            repo.close()

        def _manifest_lookup(tid):
            return self._find_manifest(tid)

        def _source_lookup(tid):
            repo2 = self._repo()
            try:
                trow = self._template_row(repo2, tid)
                return workspace.resolve_template_path(
                    trow, self._settings().get("masters_root"))
            finally:
                repo2.close()

        return portion_edit.list_dish_portions(
            self.db_path, _manifest_lookup, int(product_id), brand_id=brand_id,
            source_path_lookup_fn=_source_lookup, variant_id=variant_id)

    @_guard
    def save_portion_edit(self, payload: dict) -> dict:
        result = portion_edit.save_portion_edit(self.db_path, payload or {})
        if result.get("ok"):
            self._session_dirty = True
        return result

    @_guard
    def reset_dish_portions(self, brand_code: str, product_id: int) -> dict:
        result = portion_edit.reset_dish_portions(self.db_path, int(product_id))
        if result.get("ok"):
            self._session_dirty = True
        return result

    @_guard
    def edit_cell(self, product_id, variant_id=None, raw_value=_UNSET, light=False, from_base=False) -> dict:
        # Forma nueva: (product_id, variant_id, raw_value, light=False).
        # La forma anterior (product_price_id, valor, regla) sigue para la UI.
        legacy = raw_value is _UNSET or not isinstance(variant_id, int)
        if legacy:
            price_id = int(product_id)
            value = variant_id
            rule = raw_value if raw_value is not _UNSET else None
            rule = rule or "none"
            if rule not in RULES:
                raise ValueError("regla de redondeo desconocida: %s" % rule)
            update = {"product_price_id": price_id}
        else:
            price_id = None
            value = raw_value
            rule = "none"
            update = {"product_id": int(product_id), "variant_id": int(variant_id)}

        def resolve(row):
            _fin = _decimal(row["final_price"])
            base = _fin if _fin is not None else _decimal(row["current_price"])
            eval_base = base
            if from_base and _is_relative_formula(value):
                _cur = _decimal(row["current_price"])
                eval_base = _cur if _cur is not None else _decimal(row["final_price"])
            if eval_base is None:
                raise ValueError("precio vacio")
            return _evaluate(value, eval_base)

        update["price_resolver"] = resolve
        with self._edit_connection() as repo:
            report = repo.apply_manual_prices(
                [update], note="Edicion manual desde hoja de precios",
                rounding_rule=rule, source_type="manual",
                metadata={"light": bool(light)}, record_unchanged=legacy)
            result = report["results"][0]
            old_price = result["old_price"]
            new_price = result["new_price"]
            payload = {
                "ok": True,
                "product_id": result["product_id"],
                "variant_id": result["variant_id"],
                "price_cents": int(_decimal(new_price) * 100),
                "formatted": _fmt_price(new_price),
                "old_price_cents": (None if old_price is None
                                    else int(_decimal(old_price) * 100)),
                "old_formatted": None if old_price is None else _fmt_price(old_price),
                "changed": result["changed"],
                "batch_id": report["batch_id"],
            }
            if legacy:
                payload.update({"product_price_id": result["product_price_id"],
                                "old_price": old_price, "new_price": new_price,
                                "change_type": result["change_type"]})
            if not light:
                brand_id = repo.conn.execute(
                    "SELECT brand_id FROM products WHERE id=?", (result["product_id"],)
                ).fetchone()["brand_id"]
                page_map = self._page_map(repo, brand_id, None,
                                          variant_id=result["variant_id"])
                payload["row"] = self._row_by_id(repo, result["product_price_id"], page_map)
            if result["changed"]:
                self._session_dirty = True
            return payload

    @_guard
    def apply_cell_updates(self, updates, note="Fórmula Hoja") -> dict:
        if updates is None:
            updates = []
        if not isinstance(updates, (list, tuple)):
            return {"ok": False, "error": "Formato de cambios inválido."}

        def _parse_int_id(raw_val) -> int:
            if raw_val is None or isinstance(raw_val, bool):
                raise ValueError("Identificador numérico inválido.")
            try:
                val = int(raw_val)
            except (TypeError, ValueError):
                raise ValueError("Identificador numérico inválido.")
            if val <= 0:
                raise ValueError("Identificador numérico inválido.")
            return val

        prepared = []
        for item in updates:
            if not isinstance(item, dict):
                raise ValueError("Formato de cambio inválido.")
            ppid = item.get("product_price_id")
            if ppid is not None and str(ppid).strip() != "":
                target = {"product_price_id": _parse_int_id(ppid)}
            else:
                if "product_id" not in item or "variant_id" not in item:
                    raise ValueError("Falta identificar el producto o la lista de precios.")
                target = {
                    "product_id": _parse_int_id(item.get("product_id")),
                    "variant_id": _parse_int_id(item.get("variant_id")),
                }
            if item.get("price_cents") is not None:
                raw_cents = item["price_cents"]
                if isinstance(raw_cents, bool):
                    raise ValueError("price_cents invalido")
                cents = _decimal(raw_cents)
                if cents is None or not cents.is_finite():
                    raise ValueError("price_cents invalido")
                if cents != cents.to_integral_value():
                    raise ValueError("price_cents debe ser un entero")
                if cents < 0:
                    raise ValueError("El precio no puede ser negativo.")
                update = {**target, "new_price": cents / 100}
            else:
                value = item.get("raw_value")
                if value is None or isinstance(value, bool):
                    raise ValueError("raw_value o price_cents requerido")

                def resolve(row, raw=value):
                    _fin = _decimal(row["final_price"])
                    base = _fin if _fin is not None else _decimal(row["current_price"])
                    if base is None:
                        raise ValueError("precio vacio")
                    return _evaluate(raw, base)

                update = {**target, "price_resolver": resolve}
            prepared.append(update)

        with self._edit_connection() as repo:
            report = repo.apply_manual_prices(
                prepared, note=note or "Fórmula Hoja", rounding_rule="none",
                source_type="sheet_formula")
            results = [{
                "product_price_id": item["product_price_id"],
                "product_id": item["product_id"],
                "variant_id": item["variant_id"],
                "price_cents": int(_decimal(item["new_price"]) * 100),
                "formatted": _fmt_price(item["new_price"]),
                "old_price_cents": (None if item["old_price"] is None
                                    else int(_decimal(item["old_price"]) * 100)),
                "changed": item["changed"],
            } for item in report["results"]]
            if any(item["changed"] for item in report["results"]):
                self._session_dirty = True
            return {"ok": True, "batch_id": report["batch_id"],
                    "updated_count": len(results), "results": results}

    def _bulk_rows(self, repo, price_ids):
        ids = []
        for value in price_ids or []:
            try:
                pid = int(value)
            except (TypeError, ValueError):
                continue
            if pid not in ids:
                ids.append(pid)
        rows = {}
        if ids:
            marks = ",".join("?" for _ in ids)
            for row in repo.conn.execute(
                    "SELECT * FROM product_prices WHERE id IN (%s)" % marks, ids):
                rows[int(row["id"])] = row
        return ids, rows

    @_guard
    def bulk_edit_cells(self, product_price_ids: list, value_or_formula,
                        rule: str | None = None, from_base: bool = False) -> dict:
        if rule is not None and rule not in RULES:
            return {"ok": False, "error": "regla de redondeo desconocida: %s" % rule}
        is_round = value_or_formula is None or str(value_or_formula).strip() == "__round__"
        effective_rule = rule or (DEFAULT_RULE if is_round else "none")
        repo = self._repo()
        try:
            # M1: filas y cálculo dentro del lock; el before_state sale vigente.
            repo.conn.execute("BEGIN IMMEDIATE")
            try:
                ids, rows = self._bulk_rows(repo, product_price_ids)
                items, errors = [], []
                for pid in ids:
                    row = rows.get(pid)
                    if row is None:
                        errors.append({"product_price_id": pid, "error": "precio inexistente"})
                        continue
                    _fin = _decimal(row["final_price"])
                    prev_price = _fin if _fin is not None else _decimal(row["current_price"])
                    if prev_price is None:
                        errors.append({"product_price_id": pid, "error": "precio vacio"})
                        continue
                    base = prev_price
                    eval_base = base
                    if from_base and _is_relative_formula(value_or_formula):
                        _cur = _decimal(row["current_price"])
                        eval_base = _cur if _cur is not None else _decimal(row["final_price"])
                    try:
                        if is_round:
                            new_price = round_price(base, effective_rule)
                        else:
                            new_price = _evaluate(value_or_formula, eval_base)
                            if new_price < 0:
                                raise ValueError("el precio no puede ser negativo")
                            new_price = round_price(new_price, effective_rule)
                    except Exception as exc:
                        errors.append({"product_price_id": pid,
                                       "error": _friendly_error(exc)})
                        continue
                    if new_price != prev_price:
                        items.append({"product_price_id": pid, "old_price": _fmt_price(prev_price),
                                      "new_price": _fmt_price(new_price)})
                batch_id = None
                if items:
                    batch_id = repo.create_batch(
                        "bulk_edit", "Edicion masiva de %d celdas" % len(items),
                        {"product_price_ids": [i["product_price_id"] for i in items],
                         "value": str(value_or_formula), "rule": effective_rule})
                    for item in items:
                        pid = item["product_price_id"]
                        before = dict(rows[pid])
                        repo.update_price(pid, final_price=Decimal(item["new_price"]))
                        after = dict(repo.conn.execute(
                            "SELECT * FROM product_prices WHERE id=?", (pid,)).fetchone())
                        repo.record_history(batch_id, pid, before, after,
                                            "increased"
                                            if Decimal(item["new_price"]) > Decimal(item["old_price"])
                                            else "decreased")
                repo.conn.commit()
            except Exception:
                repo.conn.rollback()
                raise
            self._session_dirty = True
            return {"ok": True, "batch_id": batch_id, "applied": len(ids) - len(errors),
                    "changed": len(items), "items": items, "errors": errors}
        finally:
            repo.close()

    @_guard
    def fill_down_cells(self, source_expr: str, target_price_ids: list,
                        rule: str | None = None) -> dict:
        if rule is not None and rule not in RULES:
            return {"ok": False, "error": "regla de redondeo desconocida: %s" % rule}
        effective_rule = rule or "none"
        repo = self._repo()
        try:
            # M1: leer filas y planear dentro del lock para no pisar cambios ajenos.
            repo.conn.execute("BEGIN IMMEDIATE")
            try:
                ids, rows = self._bulk_rows(repo, target_price_ids)
                missing = [pid for pid in ids if pid not in rows]
                target_rows = []
                for position, pid in enumerate(pid for pid in ids if pid in rows):
                    row = rows[pid]
                    price = _decimal(row["final_price"])
                    if price is None:
                        price = _decimal(row["current_price"])
                    target_rows.append({
                        "row_index": position, "product_price_id": pid,
                        "final_price": None if price is None else _fmt_price(price),
                        "current_price": row["current_price"],
                        "base_price": row["current_price"],
                    })
                plan = spreadsheet.plan_fill_down(source_expr, target_rows, 0, None,
                                                  effective_rule)
                items = []
                errors = []
                for failure in plan["errors"]:
                    idx = failure.get("row_index")
                    pid = target_rows[idx]["product_price_id"] \
                        if isinstance(idx, int) and 0 <= idx < len(target_rows) else None
                    errors.append({"product_price_id": pid, "error": failure.get("error")})
                for pid in missing:
                    errors.append({"product_price_id": pid, "error": "precio inexistente"})
                for item in plan["items"]:
                    if not item["valid"]:
                        continue
                    if Decimal(item["new_price"]) == Decimal(item["old_price"]):
                        continue
                    row_ref = rows.get(item["product_price_id"])
                    items.append({"product_price_id": item["product_price_id"],
                                  "old_price": _fmt_price(item["old_price"]),
                                  "base_price": None if row_ref is None else row_ref["current_price"],
                                  "new_price": _fmt_price(item["new_price"]),
                                  "formula": item["formula"]})
                batch_id = None
                if items:
                    batch_id = repo.create_batch(
                        "fill_down", "Rellenar hacia abajo (%d celdas)" % len(items),
                        {"source_expr": source_expr, "rule": effective_rule,
                         "product_price_ids": [i["product_price_id"] for i in items]})
                    for item in items:
                        pid = item["product_price_id"]
                        before = dict(rows[pid])
                        repo.update_price(pid, final_price=Decimal(item["new_price"]))
                        after = dict(repo.conn.execute(
                            "SELECT * FROM product_prices WHERE id=?", (pid,)).fetchone())
                        repo.record_history(batch_id, pid, before, after,
                                            "increased"
                                            if Decimal(item["new_price"]) > Decimal(item["old_price"])
                                            else "decreased")
                repo.conn.commit()
            except Exception:
                repo.conn.rollback()
                raise
            self._session_dirty = True
            return {"ok": True, "batch_id": batch_id,
                    "applied": sum(1 for item in plan["items"] if item["valid"]),
                    "items": items, "errors": errors}
        finally:
            repo.close()

    @_guard
    def preview_formula_live(self, expr: str, base_price, current_price=None,
                             rule: str | None = None) -> dict:
        if rule is not None and rule not in RULES:
            return {"ok": False, "value": None, "formatted": None, "delta": None,
                    "delta_pct": None, "error": "regla de redondeo desconocida: %s" % rule}
        base = _decimal(base_price)
        reference = _decimal(current_price) if current_price is not None else base
        if base is None:
            return {"ok": False, "value": None, "formatted": None, "delta": None,
                    "delta_pct": None, "error": "precio base invalido"}
        context = {"current_price": _fmt_price(base), "base_price": _fmt_price(base),
                   "active_price": _fmt_price(base), "final_price": _fmt_price(base)}
        effective_rule = rule or "none"
        result = spreadsheet.evaluate_formula(expr, context, [context], effective_rule)
        if not result.get("ok"):
            return {"ok": False, "value": None, "formatted": None, "delta": None,
                    "delta_pct": None, "error": result.get("error")}
        value = result["value"]
        if effective_rule != "none":
            value = round_price(value, effective_rule)
        delta = None if reference is None else value - reference
        return {"ok": True, "value": _fmt_price(value), "formatted": _fmt_price(value),
                "delta": None if delta is None else _fmt_price(delta),
                "delta_pct": None if reference is None else _delta_pct(value, reference),
                "error": None}

    @_guard
    def preview_paste(self, raw_text: str, brand_code: str, category_code: str,
                      menu: str | None = None, start_row: int = 0) -> dict:
        rows = self.list_sheet_rows(brand_code, category_code, menu=menu)
        if not rows.get("ok"):
            return rows
        items = rows["rows"]
        start = max(0, int(start_row or 0))
        raw_lines = [line for line in str(raw_text or "").splitlines() if line.strip()]
        if any("\t" in line for line in raw_lines):
            target_rows = [dict(item, final_price=item["active_price"],
                                current_price=item["base_price"]) for item in items]
            plan = spreadsheet.plan_clipboard_paste(raw_text, target_rows, start)
            by_id = {int(item["product_price_id"]): item for item in items}
            matches, errors = [], []
            for item in plan["matched"]:
                source = by_id.get(int(item["product_price_id"])) or {}
                matches.append({
                    "row_index": source.get("row_index"),
                    "product_price_id": int(item["product_price_id"]),
                    "product_id": source.get("product_id"),
                    "display_name": item.get("display_name") or source.get("display_name"),
                    "old_price": _fmt_price(item["old_price"]),
                    "new_price": _fmt_price(item["new_price"]),
                    "delta": _fmt_price(item["delta"]),
                    "match_type": item.get("match_type"),
                    "valid": True,
                })
            for item in plan["unmatched"]:
                matches.append({"row_index": None, "product_price_id": None,
                                "display_name": item.get("name"),
                                "valid": False, "error": item.get("reason")})
                errors.append("%s: %s" % (item.get("name") or "fila", item.get("reason")))
            for warning in plan["warnings"]:
                errors.append(warning)
            return {"ok": True, "count": len(matches),
                    "valid_count": sum(1 for m in matches if m.get("valid")),
                    "matches": matches, "errors": errors,
                    "mode": plan["mode"], "warnings": plan["warnings"]}
        matches, errors = [], []
        line_no = 0
        for raw in str(raw_text or "").splitlines():
            if not raw.strip():
                continue
            line_no += 1
            cells = [c.strip() for c in raw.split("\t")]
            value = next((c for c in reversed(cells) if c != ""), "")
            index = start + line_no - 1
            if index >= len(items):
                errors.append("fila %d: no hay producto en la hoja" % (index + 1))
                continue
            row = items[index]
            try:
                new_price = _evaluate(value, _decimal(row["active_price"]))
                matches.append({
                    "row_index": row["row_index"],
                    "product_price_id": row["product_price_id"],
                    "product_id": row["product_id"],
                    "display_name": row["display_name"],
                    "old_price": row["active_price"],
                    "new_price": str(new_price),
                    "delta": str(new_price - (_decimal(row["active_price"]) or Decimal("0"))),
                    "valid": True,
                })
            except Exception as exc:
                friendly = _friendly_error(exc)
                matches.append({"row_index": row["row_index"],
                                "product_price_id": row["product_price_id"],
                                "display_name": row["display_name"],
                                "valid": False, "error": friendly})
                errors.append("fila %d: %s" % (index + 1, friendly))
        return {"ok": True, "count": len(matches),
                "valid_count": sum(1 for m in matches if m.get("valid")),
                "matches": matches, "errors": errors}

    @_guard
    def apply_paste(self, matches, rounding_rule="none") -> dict:
        if not isinstance(matches, list):
            raise ValueError("matches debe ser una lista")
        rule = rounding_rule if (rounding_rule in RULES
                                 and rounding_rule != "none") else None
        backup = self._backup_db("pre_paste")
        repo = self._repo()
        applied = []
        try:
            repo.conn.execute("BEGIN IMMEDIATE")
            batch_id = repo.create_batch(
                "paste", "Pegado desde hoja de precios",
                {"source": "webview_paste", "count": len(matches),
                 "rounding_rule": rounding_rule or "none",
                 "backup": os.path.basename(backup)})
            for match in matches:
                if not isinstance(match, dict) or not match.get("valid", True):
                    continue
                price_id = match.get("product_price_id")
                if price_id is None:
                    continue
                new_price = _decimal(match.get("new_price"))
                if new_price is None:
                    continue
                if rule is not None:
                    new_price = round_price(new_price, rule)
                before = repo.conn.execute(
                    "SELECT * FROM product_prices WHERE id=?", (int(price_id),)).fetchone()
                if before is None:
                    continue
                before = dict(before)
                repo.update_price(int(price_id), final_price=new_price)
                after = dict(repo.conn.execute(
                    "SELECT * FROM product_prices WHERE id=?", (int(price_id),)).fetchone())
                change = "unchanged"
                old = _decimal(before["final_price"])
                if old is not None and new_price > old:
                    change = "increased"
                elif old is not None and new_price < old:
                    change = "decreased"
                repo.record_history(batch_id, int(price_id), before, after, change)
                applied.append({"product_price_id": int(price_id),
                                "old_price": before["final_price"],
                                "new_price": str(new_price)})
            repo.conn.commit()
        except Exception:
            repo.conn.rollback()
            raise
        finally:
            repo.close()
        if applied:
            self._session_dirty = True
        return {"ok": True, "batch_id": batch_id, "applied": len(applied),
                "rounding_rule": rounding_rule or "none",
                "backup_path": backup, "changes": applied}

    @_guard
    def bulk_adjust(self, brand_code: str, category_code: str, menu: str, mode: str,
                    amount, rule: str | None = None, dry_run: bool = True) -> dict:
        repo = self._repo()
        try:
            brand = self._brand(repo, brand_code)
            variant = self._variant(repo, brand["id"], category_code) if brand else None
            if brand is None or variant is None:
                return {"ok": False, "error": "marca/categoria inexistente"}
            rule = rule or DEFAULT_RULE
            if rule not in RULES:
                raise ValueError("regla de redondeo desconocida: %s" % rule)
            mode = str(mode or "percent").lower()
            if mode not in ("percent", "fixed"):
                raise ValueError("mode debe ser 'percent' o 'fixed'")
            value = Decimal(str(amount).strip().replace("%", ""))
            filter_spec = {"brand": brand["code"], "variant": variant["code"]}
            if menu and _norm(menu) not in ("all", "todas", "todos"):
                filter_spec["menu"] = menu
            if mode == "percent":
                report = repo.bulk_adjust_percent(filter_spec, value,
                                                  rounding_rule=rule,
                                                  dry_run=bool(dry_run))
            else:
                report = repo.bulk_adjust_fixed(filter_spec, value,
                                                rounding_rule=rule,
                                                dry_run=bool(dry_run))
            return {"ok": True, "mode": mode, "amount": str(value), **report}
        finally:
            repo.close()

    @_guard
    def undo_last_batch(self, brand_id=None) -> dict:
        from autocarta.db.repository import utcnow_iso

        repo = self._repo()
        try:
            conn = repo.conn
            brand_id = None if brand_id is None else int(brand_id)
            # M1: seleccionar y revertir bajo el mismo lock; si no, otro escritor
            # puede revertir el mismo batch entre la lectura y la escritura.
            conn.execute("BEGIN IMMEDIATE")
            try:
                if brand_id is None:
                    row = conn.execute(
                        "SELECT * FROM change_batches WHERE rolled_back_at IS NULL"
                        " AND source_type!='rollback' ORDER BY id DESC LIMIT 1").fetchone()
                else:
                    row = next((c for c in conn.execute(
                        "SELECT * FROM change_batches WHERE rolled_back_at IS NULL"
                        " AND source_type!='rollback' ORDER BY id DESC")
                        if repo.batch_brand_id(int(c["id"])) == brand_id), None)
                if row is None:
                    conn.rollback()
                    return {"ok": True, "rolled_back": None,
                            "message": "No hay cambios pendientes de revertir"}
                batch_id = int(row["id"])
                if row["source_type"] == "price_option_delete":
                    try:
                        meta = json.loads(row["metadata_json"] or "{}")
                    except (ValueError, TypeError):
                        meta = {}
                    snapshot = meta.get("snapshot") or {}
                    for key, table in (("product_prices", "product_prices"),
                                       ("price_history", "price_history"),
                                       ("blueprint_slots", "blueprint_slots"),
                                       ("price_bindings", "price_bindings")):
                        for saved in snapshot.get(key) or []:
                            _insert_snapshot_row(conn, table, saved)
                    conn.execute(
                        "UPDATE change_batches SET rolled_back_at=? WHERE id=?",
                        (utcnow_iso(), batch_id))
                    conn.commit()
                    self._session_dirty = True
                    return {"ok": True, "rolled_back": batch_id,
                            "kind": "price_option_delete",
                            "product_id": meta.get("product_id"),
                            "price_label": meta.get("price_label"),
                            "restored_prices": len(snapshot.get("product_prices") or [])}
                if row["source_type"] == "rename":
                    try:
                        meta = json.loads(row["metadata_json"] or "{}")
                    except (ValueError, TypeError):
                        meta = {}
                    pid = int(meta.get("product_id"))
                    old_name = meta.get("old_name")
                    old_canonical = meta.get("old_canonical") or _canonical_product_name(old_name) or old_name
                    conn.execute(
                        "UPDATE products SET display_name=?, canonical_name=?,"
                        " updated_at=datetime('now') WHERE id=?",
                        (old_name, old_canonical, pid))
                    repo.create_batch("rollback", f"Rollback del batch {batch_id}",
                                      {"rolled_back_batch_id": batch_id, "kind": "rename",
                                       "product_id": pid, "old_name": old_name,
                                       "new_name": meta.get("new_name")})
                    conn.execute(
                        "UPDATE change_batches SET rolled_back_at=? WHERE id=?",
                        (utcnow_iso(), batch_id))
                    conn.commit()
                    return {"ok": True, "rolled_back": batch_id, "kind": "rename",
                            "product_id": pid, "restored_name": old_name}
                conn.rollback()
            except Exception:
                conn.rollback()
                raise
            # rollback_batch revalida el batch dentro de su propio BEGIN IMMEDIATE.
            rollback_id = repo.rollback_batch(batch_id)
            return {"ok": True, "rolled_back": batch_id,
                    "rollback_batch_id": rollback_id, "kind": "prices"}
        finally:
            repo.close()

    @_guard
    def redo_last_batch(self, brand_id=None) -> dict:
        from autocarta.db.repository import utcnow_iso

        repo = self._repo()
        try:
            conn = repo.conn
            brand_id = None if brand_id is None else int(brand_id)
            # M1: el batch y sus entradas se leen con el lock tomado.
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = _latest_undone_batch(conn, repo, brand_id)
                if row is None:
                    conn.rollback()
                    return {"ok": True, "redone": None,
                            "message": "No hay cambios para rehacer"}
                batch_id = int(row["id"])
                if brand_id is None:
                    newer = conn.execute(
                        "SELECT 1 FROM change_batches WHERE id>?"
                        " AND source_type!='rollback'"
                        " AND rolled_back_at IS NULL LIMIT 1", (batch_id,)).fetchone()
                else:
                    newer = next((c for c in conn.execute(
                        "SELECT id FROM change_batches WHERE id>?"
                        " AND source_type!='rollback'"
                        " AND rolled_back_at IS NULL ORDER BY id DESC", (batch_id,))
                        if repo.batch_brand_id(int(c["id"])) == brand_id), None)
                if newer is not None:
                    conn.rollback()
                    return {"ok": True, "redone": None,
                            "message": "No hay cambios para rehacer"}
                try:
                    meta = json.loads(row["metadata_json"] or "{}")
                except (ValueError, TypeError):
                    meta = {}
                deleted_products_by_id = {
                    int(p["id"]): p for p in (meta.get("deleted_products") or [])
                    if isinstance(p, dict) and p.get("id") is not None
                }
                if row["source_type"] == "rename":
                    pid = int(meta.get("product_id"))
                    new_name = meta.get("new_name")
                    new_canonical = meta.get("new_canonical") or _canonical_product_name(new_name) or new_name
                    cur = conn.execute(
                        "UPDATE products SET display_name=?, canonical_name=?,"
                        " updated_at=datetime('now') WHERE id=?",
                        (new_name, new_canonical, pid))
                    if cur.rowcount == 0:
                        conn.rollback()
                        return {"ok": False, "error": f"Platillo inexistente: {pid}"}
                    conn.execute(
                        "UPDATE change_batches SET rolled_back_at=NULL WHERE id=?", (batch_id,))
                    conn.commit()
                    return {"ok": True, "redone": batch_id, "kind": "rename",
                            "product_id": pid, "new_name": new_name}
                if row["source_type"] == "price_option_delete":
                    snapshot = meta.get("snapshot") or {}
                    ids = [int(r["id"]) for r in snapshot.get("product_prices") or []]
                    pid = int(meta.get("product_id"))
                    label = meta.get("price_label") or ""
                    if not ids:
                        conn.rollback()
                        return {"ok": False,
                                "error": "No se puede rehacer la eliminación porque falta información guardada de la carta."}
                    marks = ",".join("?" * len(ids))
                    conn.execute(
                        "DELETE FROM price_history WHERE product_price_id IN (%s)" % marks,
                        ids)
                    if "price_bindings" in self._table_names(conn):
                        conn.execute(
                            "DELETE FROM price_bindings WHERE product_id=?"
                            " AND lower(price_label)=lower(?)", (pid, label))
                    conn.execute(
                        "DELETE FROM blueprint_slots WHERE product_id=?"
                        " AND lower(price_label)=lower(?)", (pid, label))
                    conn.execute(
                        "DELETE FROM product_prices WHERE id IN (%s)" % marks, ids)
                    conn.execute(
                        "UPDATE change_batches SET rolled_back_at=NULL WHERE id=?",
                        (batch_id,))
                    conn.commit()
                    self._session_dirty = True
                    return {"ok": True, "redone": batch_id, "kind": "price_option_delete",
                            "product_id": pid, "price_label": label, "count": len(ids)}

                entries = conn.execute(
                    "SELECT * FROM price_history WHERE batch_id=? ORDER BY id",
                    (batch_id,)).fetchall()
                count = 0
                for entry in entries:
                    after = json.loads(entry["after_state"]) if entry["after_state"] else None
                    if not after:
                        continue
                    pid = entry["product_price_id"]
                    prod_id = after.get("product_id")
                    exists = conn.execute(
                        "SELECT id FROM product_prices WHERE id=?", (pid,)).fetchone()
                    if exists:
                        # Restaura el estado completo: si current_price/raw_excel_price
                        # quedan viejos, el siguiente Undo detecta conflicto y falla.
                        conn.execute(
                            "UPDATE product_prices SET current_price=?, raw_excel_price=?,"
                            " final_price=?, cost_amount=?, cost_pct=?, increment_pct=?,"
                            " active_in_variant=?, updated_at=? WHERE id=?",
                            (after.get("current_price"), after.get("raw_excel_price"),
                             after.get("final_price"), after.get("cost_amount"),
                             after.get("cost_pct"), after.get("increment_pct"),
                             after.get("active_in_variant"),
                             after.get("updated_at") or utcnow_iso(), pid))
                    else:
                        if prod_id is not None and conn.execute(
                                "SELECT 1 FROM products WHERE id=?", (prod_id,)).fetchone() is None:
                            prod_row = deleted_products_by_id.get(int(prod_id))
                            if prod_row is not None:
                                # El Undo borró el platillo recién creado: se
                                # reinserta tal cual antes de sus precios (FK).
                                _insert_snapshot_row(conn, "products", prod_row)
                        conn.execute(
                            "INSERT INTO product_prices(id,product_id,variant_id,price_label,"
                            "current_price,raw_excel_price,final_price,cost_amount,cost_pct,"
                            "increment_pct,active_in_variant,updated_at)"
                            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (pid, after["product_id"], after["variant_id"],
                             after["price_label"], after["current_price"],
                             after["raw_excel_price"], after["final_price"],
                             after["cost_amount"], after["cost_pct"],
                             after["increment_pct"], after["active_in_variant"],
                             after["updated_at"]))
                    if prod_id is not None:
                        if int(after.get("active_in_variant") or 0) == 1:
                            conn.execute(
                                "UPDATE products SET is_active=1 WHERE id=? AND is_active=0",
                                (prod_id,))
                        else:
                            still_on = conn.execute(
                                "SELECT 1 FROM product_prices WHERE product_id=?"
                                " AND active_in_variant=1 LIMIT 1",
                                (prod_id,)).fetchone()
                            if still_on is None:
                                conn.execute(
                                    "UPDATE products SET is_active=0 WHERE id=?",
                                    (prod_id,))
                    count += 1
                conn.execute(
                    "UPDATE change_batches SET rolled_back_at=NULL WHERE id=?", (batch_id,))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return {"ok": True, "redone": batch_id, "kind": "prices", "count": count}
        finally:
            repo.close()

    @_guard
    def list_history(self) -> dict:
        repo = self._repo()
        try:
            items = []
            for row in repo.conn.execute(
                    "SELECT cb.*, (SELECT COUNT(*) FROM price_history h"
                    " WHERE h.batch_id=cb.id) changes FROM change_batches cb"
                    " ORDER BY cb.id DESC"):
                item = dict(row)
                try:
                    item["metadata"] = json.loads(item.get("metadata_json") or "{}")
                except ValueError:
                    item["metadata"] = {}
                item["can_rollback"] = (item["rolled_back_at"] is None
                                        and item["source_type"] != "rollback")
                items.append(item)
            return {"ok": True, "count": len(items), "items": items}
        finally:
            repo.close()

    # ------------------------------------------------------------------ #
    # Templates / preview                                                 #
    # ------------------------------------------------------------------ #
    @_guard
    def get_template_pages(self, template_id) -> dict:
        path, manifest = self._find_manifest(template_id)
        if path is None:
            return {"ok": False, "error": "plantilla sin paquete compilado: %s" % template_id}
        pages = []
        for index, page in enumerate(manifest.get("pages") or [], start=1):
            info = page.get("background_info") or {}
            width, height = preview_engine.page_dimensions(manifest, page, path)
            pages.append({
                "index": index,
                "name": page.get("name"),
                "slug": page.get("slug"),
                "width": width,
                "height": height,
                "dpi": info.get("dpi") or manifest.get("dpi"),
                "source_dpi": (page.get("source_dpi") or info.get("source_dpi")
                               or manifest.get("source_dpi")),
                "source_width": (page.get("source_width") or info.get("source_width")
                                 or manifest.get("source_width")),
                "source_height": (page.get("source_height") or info.get("source_height")
                                  or manifest.get("source_height")),
                "color_mode": (info.get("color_mode") or page.get("color_mode")
                               or manifest.get("color_mode") or "CMYK"),
                "price_layers": len(page.get("price_layers") or []),
            })
        # Velocidad #3: al abrir la plantilla se calienta la 1ª pagina en
        # segundo plano para que la espera ocurra mientras se ve la lista.
        try:
            self._prerender_first_page_async(int(template_id))
        except Exception:
            pass
        return {"ok": True, "template_id": int(template_id),
                "template_name": (manifest.get("template") or {}).get("name"),
                "manifest_path": path, "pages": pages, "count": len(pages)}

    @_guard
    def render_preview(self, template_id, category_code: str, page_slug: str,
                       highlight_changes: bool = False,
                       icc_profile: str | None = None,
                       show_original: bool = False) -> dict:
        with self._preview_connection() as repo:
            tpl = self._template_row(repo, template_id)
            path, manifest = self._find_manifest(template_id, repo=repo, row=tpl)
            if path is None:
                return {"ok": False, "error": "plantilla sin paquete compilado: %s" % template_id}
            variant = self._variant(repo, tpl["brand_id"], category_code)
            if variant is None:
                return {"ok": False, "error": "categoria inexistente: %s" % category_code}
            variant_id = variant["id"]
        self._ensure_page_preview_background(
            int(template_id), str(page_slug), path, manifest)
        with self._preview_connection() as repo:
            return preview_engine.render_page_preview(
                path, self.db_path, variant_id, page_slug,
                highlight_changes=bool(highlight_changes), icc_profile=icc_profile,
                show_original=bool(show_original), template_id_override=int(template_id),
                db_conn=repo.conn if getattr(self, "_hot_connections", False) else None)

    @_guard
    def get_guides(self, template_id, page_slug: str) -> dict:
        path, manifest = self._find_manifest(template_id)
        if path is None:
            return {"ok": False, "error": "plantilla sin paquete compilado: %s" % template_id}
        # Guías sobre el fondo real de ESTA pagina: sin esto Pag 2..N se medían
        # contra el fondo compartido (el de Pag 1) y las guías caían corridas.
        self._ensure_page_preview_background(
            int(template_id), str(page_slug), path, manifest)
        return preview_engine.get_page_guides(
            path, page_slug, self.db_path, template_id_override=int(template_id))

    # ------------------------------------------------------------------ #
    # Ligas plato <-> precio (Fase D)                                      #
    # ------------------------------------------------------------------ #
    def _link_page_info(self, template_id, page_slug):
        _path, manifest = self._find_manifest(template_id)
        if _path is None:
            raise ValueError("plantilla sin paquete compilado: %s" % template_id)
        wanted = _norm(page_slug)
        wanted_digits = "".join(ch for ch in wanted if ch.isdigit())
        page = None
        for candidate in manifest.get("pages") or []:
            names = [candidate.get("slug"), candidate.get("name")]
            if any(_norm(name) == wanted for name in names if name):
                page = candidate
                break
        if page is None and wanted_digits:
            for candidate in manifest.get("pages") or []:
                digits = "".join(ch for ch in str(candidate.get("name") or "")
                                 if ch.isdigit())
                if digits == wanted_digits:
                    page = candidate
                    break
        if page is None:
            raise ValueError("pagina no encontrada: %s" % page_slug)
        return manifest, page

    @staticmethod
    def _link_slot_info(conn, slot_ids, template_id=None, page_name=None):
        info = {}
        if slot_ids:
            marks = ",".join("?" for _ in slot_ids)
            if template_id is not None:
                rows = conn.execute(
                    "SELECT bs.id, bs.product_id, bs.layer_index, bs.line_index, bs.bbox_json,"
                    " p.display_name FROM blueprint_slots bs"
                    " LEFT JOIN products p ON p.id=bs.product_id"
                    " WHERE bs.template_id=? AND bs.id IN (%s)" % marks,
                    [int(template_id)] + list(slot_ids)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT bs.id, bs.product_id, bs.layer_index, bs.line_index, bs.bbox_json,"
                    " p.display_name FROM blueprint_slots bs"
                    " LEFT JOIN products p ON p.id=bs.product_id"
                    " WHERE bs.id IN (%s)" % marks, list(slot_ids)).fetchall()
            for row in rows:
                info[int(row["id"])] = {
                    "slot_db_id": int(row["id"]),
                    "product_id": row["product_id"],
                    "display_name": row["display_name"],
                    "line_index": row["line_index"],
                    "bbox_json": row["bbox_json"],
                }
        # Respaldo determinista por (template_id, page_name, layer_index, line_index)
        # cuando los slots del manifest tienen id=None (cartas recien importadas).
        if template_id is not None and page_name:
            rows2 = conn.execute(
                "SELECT bs.id, bs.product_id, bs.layer_index, bs.line_index, bs.bbox_json,"
                " p.display_name FROM blueprint_slots bs"
                " LEFT JOIN products p ON p.id=bs.product_id"
                " WHERE bs.template_id=? AND bs.page_name=?",
                (int(template_id), str(page_name))).fetchall()
            by_pos = {}
            for row in rows2:
                if row["layer_index"] is None or row["line_index"] is None:
                    continue
                by_pos[(int(row["layer_index"]), int(row["line_index"]))] = {
                    "slot_db_id": int(row["id"]),
                    "product_id": row["product_id"],
                    "display_name": row["display_name"],
                    "line_index": row["line_index"],
                    "bbox_json": row["bbox_json"],
                }
            if by_pos:
                info["_by_pos"] = by_pos
        return info

    @staticmethod
    def _enrich_link_group(group, slot_info, manifest=None, page=None):
        """Da geometria por linea a una liga recien construida del manifest."""
        from dataclasses import replace

        bg_info = (page or {}).get("background_info") or {}
        try:
            pscale = float(bg_info.get("preview_scale") or 1.0)
        except (TypeError, ValueError):
            pscale = 1.0
        if pscale <= 0.0:
            pscale = 1.0

        # Geometria real en el espacio de coordenadas del manifest (evita mezclar
        # coordenadas 300 DPI de blueprint_slots con manifests compilados a 1400 px).
        geom_by_layer = {}
        price_layers = {}
        if manifest is not None and page is not None:
            price_layers = {
                int(pl["layer_index"]): pl for pl in page.get("price_layers") or []
                if pl.get("layer_index") is not None
            }
            try:
                base_ratio = preview_engine._page_base_ratio(manifest, page)
                for li, pl in price_layers.items():
                    g = preview_engine.price_layer_geometry(pl, base_ratio)
                    if g:
                        geom_by_layer[li] = g
            except Exception:
                pass

        by_pos = slot_info.get("_by_pos") or {}

        def _edge(src, key, mult=1.0):
            value = (src or {}).get(key)
            if value is None:
                return None
            try:
                return float(value) * mult
            except (TypeError, ValueError):
                return None

        bbox_scale = pscale if pscale < 0.999 else 1.0
        pairs_per_layer = {}
        for pair in group.pairs:
            key = int(pair.price_layer_index)
            pairs_per_layer[key] = pairs_per_layer.get(key, 0) + 1
        # (top, bottom, baseline, font_px, top_es_de_capa)
        spans = []
        for pair in group.pairs:
            record = (slot_info.get(int(pair.slot_id))
                      or by_pos.get((int(pair.price_layer_index), int(pair.line_index)))
                      or {})
            geom = geom_by_layer.get(int(pair.price_layer_index)) or {}
            baseline = (geom.get("baselines") or {}).get(int(pair.line_index))
            font_px = 0.0
            if baseline is not None:
                try:
                    font_px = float(geom.get("font_px") or 0.0)
                except (TypeError, ValueError):
                    font_px = 0.0
            if baseline is not None and font_px > 0.0:
                spans.append((None, None, float(baseline), font_px, False))
                continue
            # Sin geom: line_y / line_top / bbox de capa son BORDE SUPERIOR, nunca el
            # centro de la linea (restar media linea desplazaba la caja hacia arriba).
            bj = _bbox_json(record)
            lb = bj.get("layer_bbox") or {}
            top = _edge(bj, "line_y", bbox_scale)
            top_is_layer = False
            if top is None:
                top = _edge(bj, "line_top", bbox_scale)
                top_is_layer = top is not None
            if top is None:
                top = _edge(lb, "top", bbox_scale)
                top_is_layer = top is not None
            if top is None:
                top = _edge(pair.price_bbox, "top")
                top_is_layer = top is not None
            if top is None:
                top = float(pair.line_index) * (75.0 * pscale)
            bottom = _edge(pair.price_bbox, "bottom")
            if bottom is None:
                bottom = _edge(bj, "line_bottom", bbox_scale)
            if bottom is None:
                bottom = _edge(lb, "bottom", bbox_scale)
            spans.append((top, bottom, None, 0.0, top_is_layer))
        ref_ys = sorted(span[2] if span[2] is not None else span[0] for span in spans)
        diffs = [ref_ys[i] - ref_ys[i - 1]
                 for i in range(1, len(ref_ys)) if ref_ys[i] > ref_ys[i - 1]]
        line_h = _median(diffs) if diffs else (75.0 * pscale)

        pairs = []
        for pair, span in zip(group.pairs, spans):
            top, bottom, baseline, font_px, top_is_layer = span
            record = (slot_info.get(int(pair.slot_id))
                      or by_pos.get((int(pair.price_layer_index), int(pair.line_index)))
                      or {})
            layer = pair.price_bbox or {}
            if not layer:
                lb = _bbox_json(record).get("layer_bbox") or {}
                if lb and pscale < 0.999:
                    layer = {k: float(v) * pscale for k, v in lb.items() if v is not None}
                else:
                    layer = lb
            try:
                left = float(layer.get("left") or 0.0)
                right = float(layer.get("right") if layer.get("right") is not None
                              else left + 100.0 * pscale)
            except (TypeError, ValueError):
                left, right = 0.0, 100.0 * pscale
            if baseline is not None:
                box_top = baseline - 0.80 * font_px
                box_bottom = baseline + 0.16 * font_px
            else:
                box_top = float(top)
                if top_is_layer:
                    box_top += float(pair.line_index) * line_h
                single_line = pairs_per_layer.get(int(pair.price_layer_index), 1) <= 1
                if (bottom is not None and single_line
                        and 0.0 < float(bottom) - box_top <= 2.2 * line_h):
                    box_bottom = float(bottom)
                else:
                    box_bottom = box_top + line_h
            price_bbox = {"top": round(box_top, 2),
                          "bottom": round(box_bottom, 2),
                          "left": round(left, 2), "right": round(right, 2)}
            layer = price_layers.get(int(pair.price_layer_index)) or {}
            if links_model.is_integrated_price_layer(layer, pair):
                dish_left, dish_right = left, right
            else:
                dish_left = max(0.0, left - 600.0 * pscale)
                try:
                    page_width = float(bg_info.get("width")
                                       or (manifest or {}).get("width") or 0.0)
                except (TypeError, ValueError):
                    page_width = 0.0
                if page_width > 0.0 and left >= page_width * 0.5:
                    dish_left = max(dish_left, page_width * 0.5)
                # Margen mínimo a la izquierda del precio: pegado (gap 0) se leía
                # como falsa colisión de 0 px en el overlay de ligas.
                dish_right = max(dish_left + 1.0, left - 4.0)
            dish_bbox = {"top": price_bbox["top"], "bottom": price_bbox["bottom"],
                         "left": round(dish_left, 2), "right": round(dish_right, 2)}
            fresh_label = str(record.get("display_name") or pair.dish_label or "")
            pairs.append(replace(pair, dish_label=fresh_label,
                                 dish_bbox=dish_bbox, price_bbox=price_bbox))

        price_base = [float(d) for d in (group.price_baseline_deltas or [])]
        dish_base = [float(d) for d in (group.dish_baseline_deltas or [])]
        return replace(
            group, pairs=pairs,
            price_baseline_deltas=price_base if any(price_base)
            else _bbox_deltas(pairs, "price_bbox"),
            dish_baseline_deltas=dish_base if any(dish_base)
            else _bbox_deltas(pairs, "dish_bbox"),
        )

    @staticmethod
    def _link_history_key(template_id, page_slug):
        return int(template_id), str(page_slug)

    def _link_history_flags(self, template_id, page_slug):
        history = getattr(self, "_links_history", {}).get(
            self._link_history_key(template_id, page_slug)) or {}
        return bool(history.get("undo")), bool(history.get("redo"))

    def _record_link_move(self, group):
        self._page_link_cache.clear()
        key = self._link_history_key(group.template_id, group.page_slug)
        repo = self._read_repo()
        try:
            snapshot = links_model.snapshot_link_groups(
                repo.conn, group.template_id, group.page_slug)
        finally:
            repo.close()
        history = self._links_history.setdefault(key, {"undo": [], "redo": []})
        history["redo"].clear()
        history["undo"].append(snapshot)
        del history["undo"][:-_LINKS_HISTORY_LIMIT]

    def _effective_link_groups(self, template_id, page_slug):
        from dataclasses import replace

        manifest, page = self._link_page_info(template_id, page_slug)
        tid = int((manifest.get("template") or {}).get("id") or template_id)
        slug = str(page.get("slug") or page.get("name") or page_slug)
        built = [replace(group, template_id=tid, page_slug=slug)
                 for group in links_model.build_link_groups_from_manifest(page)]
        slot_ids = [pair.slot_id for group in built for pair in group.pairs]
        repo = self._read_repo()
        try:
            slot_info = self._link_slot_info(
                repo.conn, slot_ids, template_id=tid, page_name=page.get("name"),
            )
            saved = {group.group_id: group
                     for group in links_model.load_link_groups(repo.conn, tid, slug)}
        finally:
            repo.close()
        groups = [saved.get(group.group_id)
                  or self._enrich_link_group(group, slot_info, manifest=manifest, page=page)
                  for group in built]
        return manifest, page, groups, slot_info

    @staticmethod
    def _link_group_by_id(groups, group_id):
        needle = str(group_id)
        return next((group for group in groups if str(group.group_id) == needle), None)

    def _serialize_link_payload(self, manifest, page, groups, slot_info,
                                geometry=None, dish_columns=None, manifest_path=None):
        width, height = preview_engine.page_dimensions(manifest, page, manifest_path)
        geometry, dish_columns = geometry or {}, dish_columns or {}
        by_pos = slot_info.get("_by_pos") or {}
        price_layers = {
            int(pl["layer_index"]): pl for pl in page.get("price_layers") or []
            if pl.get("layer_index") is not None
        }
        payload_groups, all_collisions = [], []
        head_dx = head_dy = head_spacing = 0.0
        for index, group in enumerate(groups):
            collisions = links_model.detect_collisions(group)
            all_collisions.extend(collisions)
            pairs = []
            for pair in sorted(group.pairs, key=lambda p: (p.line_index, p.slot_id)):
                record = (slot_info.get(int(pair.slot_id))
                          or by_pos.get((int(pair.price_layer_index), int(pair.line_index)))
                          or {})
                geom = geometry.get(int(pair.price_layer_index)) or {}
                y_k = (geom.get("baselines") or {}).get(int(pair.line_index))
                font_px = float(geom.get("font_px") or 0.0)
                if y_k is None or font_px <= 0:
                    top = float(pair.price_bbox.get("top") or 0.0) if pair.price_bbox else 0.0
                    bottom = top
                    if pair.price_bbox and pair.price_bbox.get("bottom") is not None:
                        bottom = float(pair.price_bbox["bottom"])
                    y_k, box_top, box_bottom = (top + bottom) / 2.0, top, bottom
                else:
                    box_top = y_k - 0.80 * font_px
                    box_bottom = y_k + 0.16 * font_px
                price_x = dict(pair.price_bbox or {})
                layer = price_layers.get(int(pair.price_layer_index)) or {}
                if links_model.is_integrated_price_layer(layer, pair):
                    dish_x = dict(price_x)
                else:
                    dish_x = dict(pair.dish_bbox or {})
                    measured = dish_columns.get(int(pair.price_layer_index))
                    if measured:
                        pair_dx = float(pair.dx_offset)
                        m_left = measured[0] + pair_dx
                        m_right = measured[1] + pair_dx
                        p_left = price_x.get("left")
                        if p_left is not None:
                            m_right = min(m_right, float(p_left) - 2.0)
                        if m_right > m_left + 4.0:
                            dish_x["left"] = m_left
                            dish_x["right"] = m_right
                    else:
                        # Sin medida de tinta: acotar la caja del plato a su
                        # columna para que no se pegue al precio ni invada la
                        # columna vecina.
                        try:
                            p_left = float(price_x.get("left"))
                        except (TypeError, ValueError):
                            p_left = None
                        if p_left is not None:
                            try:
                                right = min(float(dish_x.get("right")), p_left - 2.0)
                            except (TypeError, ValueError):
                                right = p_left - 2.0
                            try:
                                left = float(dish_x.get("left"))
                            except (TypeError, ValueError):
                                left = None
                            if left is None or right - left <= 4.0:
                                left = max(0.0, right - 0.45 * max(p_left, 1.0))
                            dish_x["left"], dish_x["right"] = left, right
                price_box = dict(price_x, top=box_top, bottom=box_bottom)
                # El platillo conserva su Y: price_dy solo mueve la columna de precios.
                price_dy = float(getattr(pair, "price_dy_offset", 0.0) or 0.0)
                dish_box = dict(dish_x, top=box_top - price_dy,
                                bottom=box_bottom - price_dy)
                pairs.append({
                    "pair_key": f"{group.group_id}::{pair.slot_id}",
                    "slot_id": pair.slot_id,
                    "slot_db_id": record.get("slot_db_id") or record.get("id"),
                    "product_id": record.get("product_id"),
                    "display_name": record.get("display_name") or pair.dish_label,
                    "line_index": pair.line_index,
                    "locked": bool(pair.locked),
                    "dish_box": _norm_box(dish_box, width, height),
                    "price_box": _norm_box(price_box, width, height),
                    "baseline_y": round(float(y_k) / height, 6),
                    "dx_offset": round(float(pair.dx_offset), 4),
                    "dy_offset": round(float(pair.dy_offset), 4),
                    "price_dx_offset": round(float(pair.price_dx_offset), 4),
                    "price_dy_offset": round(
                        float(getattr(pair, "price_dy_offset", 0.0) or 0.0), 4),
                    "dish_layer_index": pair.dish_layer_index,
                    "price_layer_index": pair.price_layer_index,
                })
            dx = float(group.pairs[0].dx_offset) if group.pairs else 0.0
            dy = float(group.pairs[0].dy_offset) if group.pairs else 0.0
            spacing = float(group.spacing_delta_px or 0.0)
            if index == 0:
                head_dx, head_dy, head_spacing = dx, dy, spacing
            payload_groups.append({
                "group_id": group.group_id,
                "template_id": group.template_id,
                "page_slug": group.page_slug,
                "dx": round(dx, 4), "dy": round(dy, 4),
                "spacing_delta_px": round(spacing, 4),
                "dish_baseline_deltas": list(group.dish_baseline_deltas),
                "price_baseline_deltas": list(group.price_baseline_deltas),
                "collisions": collisions,
                "pairs": pairs,
                "count": len(pairs),
            })
        template_id = int((manifest.get("template") or {}).get("id") or 0)
        page_slug = page.get("slug") or page.get("name")
        can_undo, can_redo = self._link_history_flags(template_id, page_slug)
        return {
            "ok": True,
            "template_id": template_id,
            "page_slug": page_slug,
            "can_undo": can_undo,
            "can_redo": can_redo,
            "page_name": page.get("name"),
            "width": width, "height": height,
            "dx": round(head_dx, 4), "dy": round(head_dy, 4),
            "spacing_delta_px": round(head_spacing, 4),
            "collisions": all_collisions,
            "groups": payload_groups,
            "link_groups": payload_groups,
            "count": len(payload_groups),
        }

    @_guard
    @_links_locked
    def get_page_link_groups(self, template_id, page_slug: str) -> dict:
        """Ligas de una pagina con cajas normalizadas para el overlay JS."""
        tid = int(template_id)
        # Firma completa (BD + WAL con mtime): recortarla a solo el tamaño del
        # WAL servía datos viejos tras una edición que no cambiaba su tamaño.
        db_sig = preview_engine._db_signature(self.db_path)
        history = self._links_history.get(self._link_history_key(tid, page_slug)) or {}

        def make_cache_key(path):
            if not path:
                return None
            try:
                st = os.stat(path)
            except OSError:
                return None
            return (
                tid, str(page_slug), db_sig,
                (os.path.realpath(path), st.st_mtime_ns, st.st_size),
                (len(history.get("undo") or []), len(history.get("redo") or [])),
            )

        manifest_key = (tid, os.path.realpath(self.db_path))
        manifest_cached = getattr(self, "_manifest_cache", {}).get(manifest_key)
        path = manifest_cached[2] if manifest_cached else None
        cache_key = make_cache_key(path)
        if cache_key is not None:
            cached = self._page_link_cache.get(cache_key)
            if cached is not None:
                return deepcopy(cached)
        manifest, page, groups, slot_info = self._effective_link_groups(
            template_id, page_slug)
        manifest_cached = getattr(self, "_manifest_cache", {}).get(manifest_key)
        path = manifest_cached[2] if manifest_cached else None
        if path is None:
            path, _manifest = self._find_manifest(template_id)
        cache_key = make_cache_key(path)
        geometry = preview_engine.page_price_geometry(
            manifest, page, self.db_path, page_slug)
        dish_columns = preview_engine.page_dish_columns(
            path, manifest, page, self.db_path) if path else {}
        payload = self._serialize_link_payload(
            manifest, page, groups, slot_info, geometry, dish_columns,
            manifest_path=path)
        if cache_key is not None:
            if len(self._page_link_cache) >= 128:
                self._page_link_cache.clear()
            self._page_link_cache[cache_key] = payload
        return deepcopy(payload)

    @_guard
    @_links_locked
    def align_prices_to_dishes(self, template_id, page_slug: str) -> dict:
        """Sube/baja los precios justo al ras de la base de las letras del platillo."""
        tid = int(template_id)
        path, _manifest = self._find_manifest(tid)
        if path is None:
            return {"ok": False, "error": "plantilla sin paquete compilado: %s" % tid}
        # Medir contra el fondo real de esta pagina, no contra el compartido.
        self._ensure_page_preview_background(tid, str(page_slug), path)
        manifest, page, groups, _slot_info = self._effective_link_groups(
            tid, page_slug)
        cached = getattr(self, "_manifest_cache", {}).get(
            (tid, os.path.realpath(self.db_path)))
        if cached is not None:
            path = cached[2]
        if not path:
            path, _manifest = self._find_manifest(tid)
        # Manifest y pagina SIN calibracion: se mide contra el arte real.
        deltas = preview_engine.measure_dish_price_baseline_deltas(
            path, manifest, page, self.db_path)
        changed = []
        for group in groups:
            if not group.pairs:
                continue
            head = min(group.pairs, key=lambda p: (p.line_index, p.slot_id))
            delta = deltas.get(int(head.price_layer_index))
            if delta is None or abs(float(delta)) < 0.8:
                continue
            current = float(getattr(head, "price_dy_offset", 0.0) or 0.0)
            if abs(float(delta) - current) <= 0.35:
                continue
            moved = _set_group_price_dy(group, delta)
            if moved is group:
                continue
            changed.append(moved)
        delta_map = {str(k): round(float(v), 3) for k, v in deltas.items()}
        if not changed:
            payload = self.get_page_link_groups(tid, page_slug)
            payload["aligned_layers"] = 0
            payload["already_aligned"] = True
            payload["deltas"] = delta_map
            return payload
        self._record_link_move(changed[0])
        repo = self._repo()
        try:
            for group in changed:
                links_model.save_link_group(repo.conn, group)
        finally:
            repo.close()
        # El preview y las guias de esta pagina se leen del fondo + calibracion.
        cache = preview_engine._CACHE
        with cache._lock:
            cache._link_overrides = {}
            cache._applied_pages = {}
            cache._guides = {}
        self._session_dirty = True
        payload = self.get_page_link_groups(tid, page_slug)
        payload["aligned_layers"] = len(changed)
        payload["already_aligned"] = False
        payload["deltas"] = delta_map
        return payload

    @_guard
    @_links_locked
    def move_link_group(self, template_id, page_slug: str, group_id: str,
                        delta_x_px: float = 0.0, delta_y_px: float = 0.0,
                        move_price_with_x: bool = True) -> dict:
        """Mueve plato y precio juntos; ``delta_x_price`` liga la columna."""
        from dataclasses import replace

        _manifest, _page, groups, _slot_info = self._effective_link_groups(
            template_id, page_slug)
        group = self._link_group_by_id(groups, group_id)
        if group is None:
            return {"ok": False, "error": "grupo de ligas inexistente: %s" % group_id}
        dx, dy = float(delta_x_px), float(delta_y_px)
        for pair in list(group.pairs):
            group = links_model.apply_linked_move(
                group, pair.slot_id, delta_y=dy,
                delta_x_price=dx if move_price_with_x else 0.0)
        if dx:
            moved = []
            for pair in group.pairs:
                dish = dict(pair.dish_bbox)
                for key in ("left", "right"):
                    if key in dish:
                        dish[key] = float(dish[key]) + dx
                moved.append(replace(pair, dish_bbox=dish))
            group = replace(group, pairs=moved)
        self._record_link_move(group)
        repo = self._repo()
        try:
            links_model.save_link_group(repo.conn, group)
        finally:
            repo.close()
        self._session_dirty = True
        return self.get_page_link_groups(template_id, page_slug)

    @_guard
    @_links_locked
    def adjust_link_group_spacing(self, template_id, page_slug: str, group_id: str,
                                  delta_spacing_px: float = 0.0) -> dict:
        """Distribuye ``k * delta`` en las lineas k de ambas columnas (0 drift)."""
        _manifest, _page, groups, _slot_info = self._effective_link_groups(
            template_id, page_slug)
        group = self._link_group_by_id(groups, group_id)
        if group is None:
            return {"ok": False, "error": "grupo de ligas inexistente: %s" % group_id}
        result = links_model.apply_group_spacing(group, float(delta_spacing_px))
        self._record_link_move(result["group"])
        repo = self._repo()
        try:
            links_model.save_link_group(repo.conn, result["group"])
        finally:
            repo.close()
        self._session_dirty = True
        payload = self.get_page_link_groups(template_id, page_slug)
        payload["spacing_result"] = {key: value for key, value in result.items()
                                     if key != "group"}
        return payload

    @_guard
    @_links_locked
    def reset_link_group(self, template_id, page_slug: str, group_id: str) -> dict:
        """Borra el override guardado y devuelve la liga en su estado original."""
        _manifest, _page, groups, _slot_info = self._effective_link_groups(
            template_id, page_slug)
        group = self._link_group_by_id(groups, group_id)
        if group is None:
            return {"ok": False, "error": "grupo de ligas inexistente: %s" % group_id}
        self._record_link_move(group)
        repo = self._repo()
        try:
            links_model.ensure_links_table(repo.conn)
            repo.conn.execute(
                "DELETE FROM price_link_groups WHERE template_id=? AND page_slug=?"
                " AND group_id=?",
                (int(group.template_id), group.page_slug, str(group_id)))
            repo.conn.commit()
        finally:
            repo.close()
        self._session_dirty = True
        return self.get_page_link_groups(template_id, page_slug)

    def _step_link_history(self, template_id, page_slug, redo):
        manifest, page, _groups, _slot_info = self._effective_link_groups(
            template_id, page_slug)
        tid = int((manifest.get("template") or {}).get("id") or template_id)
        slug = str(page.get("slug") or page.get("name") or page_slug)
        key = self._link_history_key(tid, slug)
        history = self._links_history.get(key) or {"undo": [], "redo": []}
        source = history["redo" if redo else "undo"]
        destination = history["undo" if redo else "redo"]
        if not source:
            payload = self.get_page_link_groups(tid, slug)
            payload["redone" if redo else "undone"] = False
            return payload
        repo = self._read_repo()
        try:
            current = links_model.snapshot_link_groups(repo.conn, tid, slug)
        finally:
            repo.close()
        state = source[-1]
        repo = self._repo()
        try:
            links_model.restore_link_groups(repo.conn, tid, slug, state)
        finally:
            repo.close()
        source.pop()
        destination.append(current)
        if len(destination) > _LINKS_HISTORY_LIMIT:
            del destination[:-_LINKS_HISTORY_LIMIT]
        self._links_history[key] = history
        self._page_link_cache.clear()
        self._session_dirty = True
        payload = self.get_page_link_groups(tid, slug)
        payload["redone" if redo else "undone"] = True
        return payload

    @_guard
    @_links_locked
    def undo_link_move(self, template_id: int, page_slug: str) -> dict:
        return self._step_link_history(template_id, page_slug, redo=False)

    @_guard
    @_links_locked
    def redo_link_move(self, template_id: int, page_slug: str) -> dict:
        return self._step_link_history(template_id, page_slug, redo=True)

    # ------------------------------------------------------------------ #
    # Movimiento individual plato / precio dentro de una liga              #
    # ------------------------------------------------------------------ #
    def _link_group_and_slot(self, template_id, page_slug, group_id, slot_id):
        _m, _p, groups, _si = self._effective_link_groups(template_id, page_slug)
        group = self._link_group_by_id(groups, group_id)
        if group is None:
            return None, "grupo de ligas inexistente: %s" % group_id
        if not any(int(p.slot_id) == int(slot_id) for p in group.pairs):
            return None, "la posición de liga indicada no existe."
        return group, None

    def _save_group_and_payload(self, group, template_id, page_slug):
        self._record_link_move(group)
        repo = self._repo()
        try:
            links_model.save_link_group(repo.conn, group)
        finally:
            repo.close()
        self._session_dirty = True
        return self.get_page_link_groups(template_id, page_slug)

    @_guard
    @_links_locked
    def move_link_pair(self, template_id, page_slug: str, group_id: str, slot_id: int,
                       delta_x_px: float = 0.0, delta_y_px: float = 0.0,
                       move_price_with_x: bool = True) -> dict:
        group, error = self._link_group_and_slot(template_id, page_slug, group_id, slot_id)
        if error:
            return {"ok": False, "error": error}
        group = links_model.apply_pair_move(
            group, int(slot_id), float(delta_x_px), float(delta_y_px),
            bool(move_price_with_x))
        return self._save_group_and_payload(group, template_id, page_slug)

    @_guard
    @_links_locked
    def move_link_price_x(self, template_id, page_slug: str, group_id: str, slot_id: int,
                          delta_x_px: float = 0.0) -> dict:
        group, error = self._link_group_and_slot(template_id, page_slug, group_id, slot_id)
        if error:
            return {"ok": False, "error": error}
        group = links_model.apply_price_x_move(group, int(slot_id), float(delta_x_px))
        return self._save_group_and_payload(group, template_id, page_slug)

    @_guard
    @_links_locked
    def set_link_pair_offsets(self, template_id, page_slug: str, group_id: str, slot_id: int,
                              dx_px: float, dy_px: float, price_dx_px: float) -> dict:
        group, error = self._link_group_and_slot(template_id, page_slug, group_id, slot_id)
        if error:
            return {"ok": False, "error": error}
        group = links_model.set_pair_offsets(
            group, int(slot_id), float(dx_px), float(dy_px), float(price_dx_px))
        return self._save_group_and_payload(group, template_id, page_slug)

    @_guard
    @_links_locked
    def align_link_group(self, template_id, page_slug: str, group_id: str,
                         target: str = "prices_x", anchor_slot_id=None) -> dict:
        _m, _p, groups, _si = self._effective_link_groups(template_id, page_slug)
        group = self._link_group_by_id(groups, group_id)
        if group is None:
            return {"ok": False, "error": "grupo de ligas inexistente: %s" % group_id}
        if anchor_slot_id is not None and not any(
                int(p.slot_id) == int(anchor_slot_id) for p in group.pairs):
            return {"ok": False, "error": "la posición de ancla indicada no existe."}
        anchor = int(anchor_slot_id) if anchor_slot_id is not None else None
        group = links_model.align_group(group, str(target or "prices_x"), anchor)
        return self._save_group_and_payload(group, template_id, page_slug)

    @_guard
    @_links_locked
    def reset_link_pair(self, template_id, page_slug: str, group_id: str, slot_id: int) -> dict:
        group, error = self._link_group_and_slot(template_id, page_slug, group_id, slot_id)
        if error:
            return {"ok": False, "error": error}
        group = links_model.reset_pair(group, int(slot_id))
        return self._save_group_and_payload(group, template_id, page_slug)

    # ------------------------------------------------------------------ #
    # Reemplazo de fuentes estilo Photoshop (familia + peso)               #
    # ------------------------------------------------------------------ #
    @_guard
    def get_project_fonts_and_installed(self, template_id=None) -> dict:
        installed = fonts_check.scan_installed_fonts()
        families = fonts_check.list_installed_font_families(installed)
        overrides = fonts_check.load_font_overrides(self.db_path)
        wanted = None if template_id is None else int(template_id)
        counts: dict[str, dict] = {}
        for entry in self._manifests():
            manifest = entry["manifest"]
            tid = int((manifest.get("template") or {}).get("id") or 0)
            if wanted is not None and tid != wanted:
                continue
            for page in manifest.get("pages") or []:
                for pl in page.get("price_layers") or []:
                    names = {str(r["font_name"])
                             for r in (pl.get("style_runs") or []) if r.get("font_name")}
                    if not names:
                        # Capas sin style_runs: la fuente vive solo en price_layer.font_name
                        # (si se ignora, el modal la oculta y bloquea la exportacion).
                        fn = pl.get("font_name")
                        if fn:
                            names = {str(fn)}
                    for name in names:
                        rec = counts.setdefault(name, {"layer_count": 0, "template_ids": set()})
                        rec["layer_count"] += 1
                        rec["template_ids"].add(tid)
        details = fonts_check.check_fonts(list(counts), installed)["details"]
        override_targets = {}
        for name in counts:
            target = fonts_check.resolve_font_override(name, overrides)
            if target:
                override_targets[name] = target
        target_details = (fonts_check.check_fonts(
            sorted(set(override_targets.values())), installed)["details"]
            if override_targets else {})
        used_fonts = []
        for name in sorted(counts):
            info = fonts_check.classify_font_style(name)
            det = details.get(name) or {}
            target = override_targets.get(name)
            target_installed = bool((target_details.get(target) or {}).get("installed"))
            used_fonts.append({
                "source_font": name,
                "family_base": info["family_base"],
                "weight": info["weight"],
                "italic": bool(info["italic"]),
                "style_key": info["style_key"],
                "installed": bool(det.get("installed")),
                "effective_installed": bool(det.get("installed")) or target_installed,
                "matched_name": det.get("matched_name"),
                "override": fonts_check.find_font_override(name, overrides),
                "template_ids": sorted(counts[name]["template_ids"]),
                "layer_count": int(counts[name]["layer_count"]),
            })
        installed_families = []
        for family in sorted(families):
            styles = {}
            for style, data in sorted((families[family] or {}).items()):
                styles[style] = {
                    "postscript": data.get("postscript"),
                    "weight": data.get("weight"),
                    "italic": bool(data.get("italic")),
                    "subfamily": data.get("subfamily"),
                }
            installed_families.append({"family": family, "styles": styles})
        return {"ok": True, "used_fonts": used_fonts,
                "installed_families": installed_families, "overrides": overrides}

    @_guard
    def preview_font_family_mapping(self, source_fonts: list, target_family: str) -> dict:
        res = fonts_check.map_fonts_to_family(list(source_fonts or []),
                                              str(target_family or ""))
        return {"ok": True, **res}

    @_guard
    def save_font_overrides(self, overrides: dict, template_id=None) -> dict:
        overrides = overrides or {}
        installed = fonts_check.scan_installed_fonts()
        validated = {}
        applied_count = 0
        for key, value in overrides.items():
            target = value.get("target_postscript") if isinstance(value, dict) else value
            if value is None or not str(target or "").strip():
                # None / cadena vacía = quitar ese reemplazo puntual.
                validated[str(key)] = None
                applied_count += 1
                continue
            det = fonts_check.check_fonts([str(target)], installed)["details"].get(
                str(target)) or {}
            if not det.get("installed"):
                return {"ok": False, "error": "fuente destino no instalada: %s" % target}
            validated[str(key)] = value
            applied_count += 1
        conn = sqlite3.connect(self.db_path)
        try:
            saved = fonts_check.save_font_overrides(conn, validated)
        finally:
            conn.close()
        preview_engine.invalidate_font_overrides_cache()
        SE.invalidate_font_overrides_cache()
        self._session_dirty = True
        return {"ok": True, "overrides": saved, "count": len(saved),
                "applied_count": applied_count}

    @_guard
    def reset_font_overrides(self, source_font=None, template_id=None) -> dict:
        conn = sqlite3.connect(self.db_path)
        try:
            remaining = fonts_check.reset_font_overrides(conn, source_font)
        finally:
            conn.close()
        preview_engine.invalidate_font_overrides_cache()
        SE.invalidate_font_overrides_cache()
        self._session_dirty = True
        return {"ok": True, "overrides": remaining}

    # ------------------------------------------------------------------ #
    # Export (solo formato; el motor interno es invisible al usuario)     #
    # ------------------------------------------------------------------ #
    @_guard
    def compile_template_backgrounds(self, template_id: int, engine: str = "auto") -> dict:
        """Compila los fondos reales de cada página (Photoshop si está disponible, nativo si no)."""
        from autocarta.exporter import photoshop_exporter as PE
        from autocarta.exporter import template_compiler as TC

        eng = str(engine or "auto").strip().lower()
        st = self._resolve_render_engine(None if eng in ("auto", "native_fast") else eng)
        used_engine = "native_fast" if eng == "native_fast" else st["effective_engine"]
        warning = None
        use_native_fast = bool(
            eng == "native_fast" or (
                eng == "auto" and (
                    st["photoshop_running"]
                    or (st["render_engine"] == "auto" and not st["photoshop_available"])
                )))
        if use_native_fast:
            used_engine = "native_fast"
            warning = ("Photoshop estaba abierto: se prepararon las vistas reales con el "
                       "motor rápido interno." if st["photoshop_running"] else
                       "Photoshop no está instalado: se prepararon las vistas reales con el "
                       "motor rápido interno.")
        elif used_engine == "photoshop":
            if not st["photoshop_available"]:
                return {"ok": False,
                        "error": ("Photoshop no está instalado ni configurado. Si tienes "
                                  "Photoshop portátil, selecciona Photoshop.exe en Ajustes.")}
            if st["photoshop_running"]:
                return {"ok": False,
                        "error": ("Cierra Photoshop antes de compilar los fondos por página: "
                                  "compilar con Photoshop abierto interrumpe tu trabajo y "
                                  "arriesga la fidelidad de imprenta. También puedes cambiar "
                                  "el motor a 'Sin Photoshop' en Ajustes.")}

        tid = int(template_id)
        repo = self._repo()
        try:
            trow = self._template_row(repo, tid)
            master = workspace.resolve_template_path(
                trow, self._settings().get("masters_root"))
        finally:
            repo.close()
        if not master.get("exists"):
            return {"ok": False, "error": "El archivo maestro de la plantilla no está vinculado"}
        master_path = str(master["path"] or "")
        if os.path.splitext(master_path)[1].lower() not in (".tif", ".tiff", ".psd", ".psb"):
            return {"ok": False, "error": "El maestro debe ser .tif, .tiff, .psd o .psb"}

        with self._get_template_lock(tid):
            blueprint = PE.load_blueprint_readonly(self.db_path, tid)
            from autocarta import onboarding as _onb
            out_dir = _onb.compiled_template_dir(
                self.compiled_root, _slug(trow["name"] or str(tid)), tid)

            if use_native_fast:
                result = TC.compile_template_preview_native_fast(
                    master_path, blueprint, out_dir, max_dim=1400)
            elif used_engine == "photoshop":
                from autocarta.engines import photoshop_bridge as _pb
                _pb.set_configured_photoshop_exe(st["photoshop_exe"])
                result = TC.compile_template_with_photoshop(master_path, blueprint, out_dir)
            else:
                result = TC.compile_template_native(master_path, blueprint, out_dir)

            manifest_path = result.get("manifest_path")
            if manifest_path and os.path.isfile(manifest_path):
                try:
                    with open(manifest_path, encoding="utf-8") as fh:
                        mdata = json.load(fh)
                    if isinstance(mdata, dict):
                        mdata["compiled_with"] = used_engine
                        tmp_manifest = manifest_path + ".tmp"
                        with open(tmp_manifest, "w", encoding="utf-8") as fh:
                            json.dump(mdata, fh, ensure_ascii=False, indent=2)
                        os.replace(tmp_manifest, manifest_path)
                except (OSError, ValueError):
                    pass

            rel = os.path.relpath(result["manifest_path"], self.compiled_root).replace(os.sep, "/")

            repo = self._repo()
            try:
                meta_row = self._template_row(repo, tid)
                try:
                    meta = json.loads(meta_row["metadata_json"] or "{}")
                except ValueError:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                meta["compiled_manifest"] = rel
                repo.conn.execute(
                    "UPDATE templates SET metadata_json=? WHERE id=?",
                    (json.dumps(meta, ensure_ascii=False), tid))
                repo.conn.commit()
            finally:
                repo.close()
        pages = ((result.get("manifest") or {}).get("pages")
                 or result.get("compiled_pages") or result.get("pages") or [])
        logger.info(
            "compile_template_backgrounds: engine=%s photoshop_exe=%s template_id=%s pages=%d",
            used_engine, st.get("photoshop_exe") if used_engine == "photoshop" else "",
            tid, len(pages))
        self._session_dirty = True
        payload = {"ok": True, "template_id": tid, "pages_compiled": len(pages),
                   "engine": used_engine}
        if warning:
            payload["warning"] = warning
        # Tras compilar, calentar la 1ª pagina para la primera vista previa.
        try:
            self._prerender_first_page_async(tid)
        except Exception:
            pass
        return payload

    def _missing_master_rows(self, tpl_rows) -> list[dict]:
        """Plantillas cuyo maestro (.tif/.psd) no existe en esta PC."""
        masters_root = str(self._settings().get("masters_root") or "").strip()
        missing = []
        for row in tpl_rows or []:
            file_path = str(row["file_path"] or "").strip()
            if file_path and os.path.isfile(file_path):
                continue
            rel_path = str(row["rel_path"] or "").strip()
            if masters_root and rel_path and os.path.isfile(
                    os.path.join(masters_root, rel_path.replace("/", os.sep))):
                continue
            expected = (str(row["file_name"] or "").strip()
                        or os.path.basename(file_path))
            missing.append({"template_id": int(row["id"]),
                            "name": str(row["name"] or ""),
                            "file_name": expected})
        return missing

    def _missing_fonts_from_names(self, font_names,
                                  photoshop_exe: str | None = None) -> list[str]:
        """Fuentes de ``font_names`` sin instalar (con empaquetadas y overrides aplicados)."""
        def _nslug(value: str) -> str:
            return "".join(ch for ch in str(value or "").strip().lower() if ch.isalnum())

        font_names = [str(fn) for fn in (font_names or []) if fn]
        if not font_names:
            return []
        bundled_fonts: set[str] = set()
        if photoshop_exe and os.path.isfile(photoshop_exe):
            ps_dir = os.path.dirname(os.path.abspath(photoshop_exe))
            for sub in ("Required/PDFL/Resource/Fonts", "Required/Fonts"):
                fdir = os.path.join(ps_dir, *sub.split("/"))
                if not os.path.isdir(fdir):
                    continue
                try:
                    names = os.listdir(fdir)
                except OSError:
                    continue
                for name in names:
                    stem, ext = os.path.splitext(name)
                    if ext.lower() in (".otf", ".ttf"):
                        bundled_fonts.add(_nslug(stem))
        try:
            font_overrides = fonts_check.load_font_overrides(self.db_path)
            # Se verifica el destino del override (subset/capitalizacion incluidos)
            # y se reporta el nombre ORIGINAL del PSD si de verdad falta.
            effective_fonts = []
            source_of = {}
            for fn in font_names:
                target = fonts_check.resolve_font_override(fn, font_overrides) or fn
                source_of.setdefault(target, fn)
                if target not in effective_fonts:
                    effective_fonts.append(target)
            fchk = fonts_check.check_fonts(effective_fonts)
            missing = [source_of.get(m, m) for m in (fchk.get("missing") or [])]
            if bundled_fonts:
                missing = [m for m in missing if _nslug(m) not in bundled_fonts]
            return missing
        except Exception:
            logger.exception("No se pudieron verificar las fuentes requeridas para exportar")
            missing = [fn for fn in font_names if _nslug(fn) not in bundled_fonts]
            return sorted(set(missing), key=str.casefold)

    def _collect_missing_fonts(self, tpl_rows, wanted_slugs: set[str] | None = None,
                               photoshop_exe: str | None = None) -> list[str]:
        """Devuelve la lista exacta (sin truncar) de fuentes sin instalar usadas en precios."""
        def _nslug(value: str) -> str:
            return "".join(ch for ch in str(value or "").strip().lower() if ch.isalnum())

        used_price_fonts: list[str] = []
        for trow in tpl_rows or []:
            tid = int(trow["id"])
            _path, manifest = self._find_manifest(tid)
            if not manifest:
                continue
            mpages = manifest.get("pages") or []
            if wanted_slugs:
                mpages = [
                    p for p in mpages
                    if _nslug(p.get("slug")) in wanted_slugs
                    or _nslug(p.get("name")) in wanted_slugs
                ]
            for mp in mpages:
                for pl in (mp.get("price_layers") or []):
                    raw_text = pl.get("text") or pl.get("raw_text") or ""
                    has_text = isinstance(raw_text, str) and bool(raw_text)
                    runs = pl.get("style_runs") or []
                    if runs:
                        for sr in runs:
                            if has_text:
                                s = sr.get("start")
                                e = sr.get("end")
                                if s is None or e is None:
                                    s = sr.get("from")
                                    e = sr.get("to")
                                if (isinstance(s, int) and isinstance(e, int)
                                        and 0 <= s < e <= len(raw_text)
                                        and not raw_text[s:e].strip()):
                                    continue
                            fn = sr.get("font_name")
                            if fn and fn not in used_price_fonts:
                                used_price_fonts.append(str(fn))
                    else:
                        fn = pl.get("font_name")
                        if fn and fn not in used_price_fonts:
                            used_price_fonts.append(str(fn))
        return self._missing_fonts_from_names(used_price_fonts, photoshop_exe)

    def _collect_missing_text_fonts(self, tpl_rows,
                                    photoshop_exe: str | None = None) -> list[str]:
        """Fuentes de títulos/descripciones sin instalar; solo avisa, nunca bloquea.

        Se apoya en ``fonts_used`` que el compilador ya dejó en el manifiesto: no
        relee el PSD/PSB (evita minutos y RAM en maestros gigantes). El manifiesto
        no separa fuentes por página, así que el aviso es por carta completa.
        """
        def _nslug(value: str) -> str:
            return "".join(ch for ch in str(value or "").strip().lower() if ch.isalnum())

        text_fonts: list[str] = []
        price_slugs: set[str] = set()
        for trow in tpl_rows or []:
            _path, manifest = self._find_manifest(int(trow["id"]))
            if not manifest:
                continue
            for name in (manifest.get("fonts_used") or {}):
                if name and str(name) not in text_fonts:
                    text_fonts.append(str(name))
            for mp in manifest.get("pages") or []:
                for pl in (mp.get("price_layers") or []):
                    names = [sr.get("font_name") for sr in (pl.get("style_runs") or [])]
                    names.append(pl.get("font_name"))
                    price_slugs.update(_nslug(n) for n in names if n)
        # Las fuentes de precio ya tienen su propio bloqueo: aquí solo las demás.
        candidates = [fn for fn in text_fonts if _nslug(fn) not in price_slugs]
        return self._missing_fonts_from_names(candidates, photoshop_exe)

    def _collect_catalog_overflows(self, tpl_rows, category_code: str) -> dict:
        from autocarta import overflow_check
        grouped: dict[str, list[int]] = {}
        repo = self._repo()
        try:
            for trow in tpl_rows or []:
                row = repo.conn.execute(
                    "SELECT code FROM brands WHERE id=?", (int(trow["brand_id"]),)
                ).fetchone()
                if row is not None:
                    grouped.setdefault(str(row["code"]), []).append(int(trow["id"]))
        finally:
            repo.close()
        result = {"ok": True, "items": [], "blocking_items": []}
        for brand_code, tids in grouped.items():
            report = overflow_check.detect_catalog_overflows(
                self.db_path, brand_code, category_code,
                template_ids=tids, compiled_root=self.compiled_root,
            )
            if not report.get("ok"):
                result["ok"] = False
            result["items"].extend(report.get("items") or [])
            result["blocking_items"].extend(report.get("blocking_items") or [])
        result["overflow_count"] = len(result["items"])
        result["blocking_overflow_count"] = len(result["blocking_items"])
        return result

    def _collect_protected_masters(self, tpl_rows=None) -> list[str]:
        """Reúne todas las rutas de archivos maestros registrados para impedir sobrescritura."""
        masters: list[str] = []
        masters_root = self._settings().get("masters_root")

        def _add(p):
            if p and str(p).strip():
                sp = str(p).strip()
                if sp not in masters:
                    masters.append(sp)

        repo = self._repo()
        try:
            all_rows = repo.conn.execute("SELECT * FROM templates").fetchall()
        except Exception:
            all_rows = list(tpl_rows or [])
        finally:
            repo.close()

        for trow in all_rows:
            fp = trow["file_path"] if "file_path" in trow.keys() else None
            _add(fp)
            try:
                resolved = workspace.resolve_template_path(trow, masters_root)
                _add(resolved.get("path"))
            except Exception:
                pass
            try:
                _p, manifest = self._find_manifest(int(trow["id"]))
                if manifest:
                    _add(manifest.get("source"))
                    tpl_meta = manifest.get("template") or {}
                    _add(tpl_meta.get("file_path"))
            except Exception:
                pass
        return masters

    # ------------------------------------------------------------------ #
    # Progreso real y cancelacion segura de exportacion (UX-01)           #
    # ------------------------------------------------------------------ #
    def _set_export_progress(self, active: bool, percent: int, message: str,
                             current: int = 0, total: int = 0,
                             cancelled: bool = False) -> None:
        with self._export_progress_lock:
            self._export_progress = {
                "active": bool(active), "percent": int(percent),
                "message": str(message), "current": int(current),
                "total": int(total), "cancelled": bool(cancelled)}

    @_guard
    def get_export_progress(self) -> dict:
        with self._export_progress_lock:
            return {"ok": True, **dict(self._export_progress)}

    @_guard
    def cancel_export(self) -> dict:
        self._export_cancel_event.set()
        with self._export_progress_lock:
            if self._export_progress.get("active"):
                self._export_progress["cancelled"] = True
                self._export_progress["message"] = "Cancelando exportación…"
        return {"ok": True, "cancelling": True}

    @_guard
    def export_formats(self, template_ids, category_code: str,
                       formats: dict | None = None,
                       icc_profile: str = "Coated FOGRA39",
                       output_dir: str | None = None,
                       output_file: str | None = None) -> dict:
        """Exporta con progreso real y cancelacion segura.

        El cuerpo vive en ``_export_formats_impl``; este envoltorio limpia la
        señal de cancelacion al entrar y garantiza en ``finally`` que el
        progreso nunca quede en ``active=True`` (conservando el ultimo
        percent/mensaje/cancelled legible para la UI).
        """
        self._export_cancel_event.clear()
        try:
            return self._export_formats_impl(
                template_ids, category_code, formats=formats,
                icc_profile=icc_profile, output_dir=output_dir,
                output_file=output_file)
        finally:
            with self._export_progress_lock:
                self._export_progress["active"] = False

    def _export_formats_impl(self, template_ids, category_code: str,
                             formats: dict | None = None,
                             icc_profile: str = "Coated FOGRA39",
                             output_dir: str | None = None,
                             output_file: str | None = None) -> dict:
        import inspect
        import shutil

        demo_requested = bool((formats or {}).get("demo_mode"))
        want_editable_early = bool((formats or {}).get("tif_editable", False))
        demo_watermark = False
        gate = self._check_license_gate()
        if gate is not None:
            if demo_requested and not want_editable_early:
                demo_watermark = True
            else:
                return gate
        from autocarta.exporter import photoshop_exporter as PE
        from autocarta.exporter import post_validator as PV
        from autocarta.exporter import standalone_exporter as SE

        eng_st = self._resolve_render_engine()
        formats = dict(formats or {})
        raw_text_fixes = formats.get("text_fixes") or []
        if not isinstance(raw_text_fixes, list):
            raw_text_fixes = []
        raw_dish_removals = formats.get("dish_removals") or []
        if not isinstance(raw_dish_removals, list):
            raw_dish_removals = []
        organize_by_menu = bool(formats.get("organize_by_menu", False))
        odd_even_mode = str(formats.get("odd_even_mode") or "default").strip().lower()
        if odd_even_mode not in ("default", "separate", "interleave"):
            odd_even_mode = "default"
        want_jpg = bool(formats.get("jpg", True))
        allow_font_fallback_jpg = bool(formats.get("allow_font_fallback_jpg", False))
        force_missing_fonts = bool(formats.get("force_missing_fonts", False))
        want_highlight = bool(formats.get("highlight_changes", False))
        want_pdf = bool(formats.get("pdf_cmyk", True))
        want_editable = bool(formats.get("tif_editable", False))
        quick_jpg = want_jpg and not want_pdf and not want_editable
        want_changes_xlsx = bool(formats.get("include_changes_xlsx", False))
        want_open_folder = bool(formats.get("open_folder", False))
        # Opciones de preimpresión del PDF (sangrado, marcas, compresión, PDF por página)
        try:
            bleed_mm = float(formats.get("bleed_mm") or 0.0)
        except (TypeError, ValueError):
            bleed_mm = 0.0
        bleed_mm = max(0.0, min(15.0, bleed_mm))
        bleed_mode = str(formats.get("bleed_mode") or "extend").strip().lower()
        if bleed_mode not in ("extend", "included"):
            bleed_mode = "extend"
        pdf_compression = str(formats.get("pdf_compression") or "flate").strip().lower()
        if pdf_compression not in ("flate", "jpeg"):
            pdf_compression = "flate"
        pdf_options = {
            "bleed_mm": bleed_mm,
            "bleed_mode": bleed_mode,
            "crop_marks": bool(formats.get("crop_marks", False)),
            "registration_marks": bool(formats.get("registration_marks", False)),
            "page_info": bool(formats.get("page_info", False)),
            "compression": pdf_compression,
        }
        per_page_pdf = bool(formats.get("per_page_pdf", False))
        output_file = output_file or formats.get("output_file")
        custom_filename = formats.get("custom_filename")
        if output_file and str(output_file).strip():
            output_file = os.path.abspath(str(output_file).strip())
            chosen_output_dir = os.path.dirname(output_file)
            custom_filename = os.path.basename(output_file)
        else:
            output_file = None
            chosen_output_dir = output_dir if output_dir is not None else formats.get("output_dir")
        user_output = bool(chosen_output_dir is not None and str(chosen_output_dir).strip())
        flat_output = formats.get("flat_output")
        if flat_output is None:
            # P2: carpeta elegida sin flat explícito -> subcarpeta con
            # fecha/hora. Solo "Guardar como" (output_file exacto) va plano.
            flat_output = bool(output_file and str(output_file).strip())
        no_timestamp = bool(user_output and flat_output)
        if not (want_jpg or want_highlight or want_pdf or want_editable):
            return {"ok": False, "error": "Selecciona al menos un formato de salida"}

        if isinstance(template_ids, (int, str)):
            template_ids = [template_ids]
        template_ids = [int(t) for t in template_ids or []]
        if not template_ids:
            return {"ok": False, "error": "Selecciona al menos una carta para exportar."}

        repo = self._repo()
        try:
            tpl_rows = [self._template_row(repo, tid) for tid in template_ids]
            brand = self._brand(repo, repo.conn.execute(
                "SELECT code FROM brands WHERE id=?",
                (tpl_rows[0]["brand_id"],)).fetchone()["code"])
            tpl_variants = {}
            for trow in tpl_rows:
                variant = self._variant(repo, trow["brand_id"], category_code)
                if variant is None:
                    return {"ok": False, "error": "categoria inexistente: %s" % category_code}
                tpl_variants[int(trow["id"])] = variant
            brand_code_by_id = {int(row["id"]): str(row["code"]) for row in repo.conn.execute(
                "SELECT id, code FROM brands WHERE id IN (%s)"
                % ",".join("?" for _ in tpl_rows),
                [r["brand_id"] for r in tpl_rows])}
            brand_codes = sorted(brand_code_by_id.values())
        finally:
            repo.close()

        # A2 + v1.25.1-C: cola duradera fusionada con el payload. La BD
        # manda para lo de otras plantillas, pero cada exportacion parte
        # del maestro original intacto: una correccion de texto ya aplicada
        # debe reenviarse al motor en la 2ª, 3ª... exportacion o el titulo
        # corregido se revierte. Solo las que venian pending pueden pasar
        # a applied (abajo se filtran las candidatas); las aplicadas se
        # reenvian sin reactivarlas. dish_addition conserva su contrato A2.
        from autocarta.db import art_ops as _art_ops

        _pending_by_tid: dict | None = {}
        _active_text_by_tid: dict = {}
        _merged_text_payloads: list = []
        _merged_removal_payloads: list = []
        _pending_snapshot_rows: list = []
        _template_id_set = {int(t) for t in template_ids}
        _brand_by_tid = {int(r["id"]): int(r["brand_id"]) for r in tpl_rows}
        try:
            _conn = sqlite3.connect(self.db_path)
            _conn.row_factory = sqlite3.Row
            try:
                _art_ops.ensure_pending_art_ops_table(_conn)
                _pending_rows = _art_ops.list_pending_art_ops(
                    _conn, template_ids=template_ids, status="pending")
                _applied_rows = _art_ops.list_pending_art_ops(
                    _conn, template_ids=template_ids, status="applied")
                _applied_dedupes = {r["dedupe_key"] for r in _applied_rows}
                _applied_text_by_dedupe = {
                    r["dedupe_key"]: r for r in _applied_rows
                    if r["op_type"] == "text_fix"
                    and (r.get("payload") or {}).get("kind") != "dish_addition"}
                _explicit_applied_text: dict = {}
                _seen_dedupes = {r["dedupe_key"] for r in _pending_rows}
                _new_ops = []
                for _op_type, _items in (("text_fix", raw_text_fixes),
                                         ("dish_removal", raw_dish_removals)):
                    for _item in _items or []:
                        if not isinstance(_item, dict):
                            continue
                        _raw_tid = _item.get("template_id")
                        if _raw_tid is None:
                            # Sin plantilla: solo se atribuye si se exporta una.
                            if len(template_ids) != 1:
                                continue
                            _tid_res = int(template_ids[0])
                        else:
                            try:
                                _tid_res = int(_raw_tid)
                            except (TypeError, ValueError):
                                continue
                            if _tid_res not in _template_id_set:
                                continue
                        _dedupe = _art_ops.make_dedupe_key(
                            _op_type, _item, _tid_res)
                        if _dedupe in _applied_dedupes:
                            # No descartar un text_fix explicito por ya
                            # aplicado: manda su payload (p. ej. el "new"
                            # vigente) y se reenvia con el op_id aplicado,
                            # sin reactivarlo a pending.
                            _applied_row = _applied_text_by_dedupe.get(_dedupe)
                            if _applied_row is not None:
                                _explicit_applied_text[_dedupe] = {
                                    **_item, "template_id": _tid_res,
                                    "op_id": _applied_row["op_id"]}
                            continue
                        if _dedupe in _seen_dedupes:
                            continue
                        _seen_dedupes.add(_dedupe)
                        _new_ops.append({
                            "op_type": _op_type,
                            "payload": {**_item, "template_id": _tid_res},
                            "brand_id": _brand_by_tid.get(_tid_res),
                            "variant_id": (int(tpl_variants[_tid_res]["id"])
                                           if _tid_res in tpl_variants else None),
                        })
                if _new_ops:
                    _art_ops.enqueue_pending_art_ops(_conn, _new_ops)
                    _conn.commit()
                    _pending_rows = _art_ops.list_pending_art_ops(
                        _conn, template_ids=template_ids, status="pending")
            finally:
                _conn.close()
            _pending_snapshot_rows = list(_pending_rows)
            for _row in _pending_rows:
                _t = _row.get("template_id")
                if _t is None and len(template_ids) == 1:
                    _t = int(template_ids[0])
                if _t is None or int(_t) not in _template_id_set:
                    continue
                _payload = dict(_row.get("payload") or {})
                _payload["op_id"] = _row["op_id"]
                _pending_by_tid.setdefault(int(_t), []).append(_row)
                if _row["op_type"] == "text_fix":
                    _active_text_by_tid.setdefault(int(_t), []).append(_payload)
                    _merged_text_payloads.append(_payload)
                elif _row["op_type"] == "dish_removal":
                    _merged_removal_payloads.append(_payload)
            # Aplicadas de texto vigentes: se reenvian desde el maestro
            # original (salvo payload explicito, que prevalece arriba).
            for _row in _applied_rows:
                if _row["op_type"] != "text_fix":
                    continue
                if (_row.get("payload") or {}).get("kind") == "dish_addition":
                    continue
                _t = _row.get("template_id")
                if _t is None and len(template_ids) == 1:
                    _t = int(template_ids[0])
                if _t is None or int(_t) not in _template_id_set:
                    continue
                _payload = dict(
                    _explicit_applied_text.get(_row.get("dedupe_key"))
                    or _row.get("payload") or {})
                _payload["op_id"] = _row["op_id"]
                if _payload.get("template_id") is None:
                    _payload["template_id"] = int(_t)
                _active_text_by_tid.setdefault(int(_t), []).append(_payload)
                _merged_text_payloads.append(_payload)
        except Exception:
            logger.debug("No se pudo cargar la cola de arte para exportar",
                         exc_info=True)
            _pending_by_tid = None
            _active_text_by_tid = {}

        warnings = []
        if demo_watermark:
            warnings.append(
                "Modo Demo: exportación generada con marca de agua. "
                "Activa tu licencia para exportar sin marca.")
        if len(brand_codes) > 1:
            warnings.append("Las plantillas pertenecen a marcas distintas: %s"
                            % ", ".join(brand_codes))

        total_tpls = len(tpl_rows)
        self._set_export_progress(True, 5, "Preparando exportación…", 0, total_tpls)

        try:
            doc = doctor.run_doctor(self.workspace_dir, db_path=self.db_path)
        except Exception as exc:
            doc = {"ok": False, "errors": [_friendly_error(exc)],
                   "warnings": [], "counts": {}}
        warnings.extend(doc.get("warnings") or [])

        # --- Trazabilidad del motor: cero fallback silencioso ---
        render_pref = eng_st["render_engine"]
        ps_available = bool(eng_st["photoshop_available"])
        ps_running = bool(eng_st["photoshop_running"])
        engines_used: list[str] = []
        engines_by_template: dict[str, str] = {}
        # El editable puede exportarse con Photoshop abierto (keep_open); la
        # compilación de fondos multipágina sí exige cerrar la sesión.
        needs_photoshop_compile = False
        if not want_editable:
            for trow in tpl_rows:
                try:
                    _p, _man = self._find_manifest(int(trow["id"]))
                except Exception:
                    _p, _man = None, None
                if (_p and _man and _man.get("generated_by") == "autocarta.onboarding"
                        and len(_man.get("pages") or []) > 1):
                    needs_photoshop_compile = True
                    break
        needs_photoshop = bool(want_editable or needs_photoshop_compile)
        try:
            ps_accepts_keep_open = "keep_open" in inspect.signature(
                PE.export_updated_tiff).parameters
        except (TypeError, ValueError):
            ps_accepts_keep_open = False
        if want_editable and ps_available and ps_accepts_keep_open:
            # keep_open reutiliza la sesion abierta: el aviso del doctor que
            # pide cerrarlo contradice una exportacion que funciona abierto.
            warnings[:] = [w for w in warnings
                           if not ("EN EJECUCION" in str(w).upper()
                                   and "ANTES DE EXPORTAR" in str(w).upper())]

        def _engine_summary() -> dict:
            if "photoshop" in engines_used:
                used = "photoshop"
            elif "native_editable" in engines_used or "native" in engines_used:
                used = "native"
            else:
                used = "standalone"
            return {"engine_used": used,
                    "engines_used": sorted(set(engines_used)),
                    "engines_by_template": dict(engines_by_template),
                    "photoshop_exe": eng_st.get("photoshop_exe") or ""}

        def _engine_block(msg: str) -> dict:
            return {"ok": False, "blocked": True, "engine_used": "none",
                    "engines_used": [], "engines_by_template": {},
                    "photoshop_exe": eng_st.get("photoshop_exe") or "",
                    "error": msg, "errors": [msg], "warnings": warnings,
                    "out_dir": None, "files": [], "qa_ok": False,
                    "elapsed_s": 0.0, "doctor": doc}

        if render_pref == "photoshop" and not ps_available:
            return _engine_block(
                "El motor seleccionado es Photoshop pero no se detectó ninguna instalación "
                "(ni portátil). Ubica Photoshop.exe en Ajustes o cambia el motor a "
                "'Sin Photoshop'.")
        if needs_photoshop and ps_running and not (
                want_editable and ps_available and ps_accepts_keep_open):
            if render_pref == "photoshop":
                return _engine_block(
                    "El motor seleccionado es Photoshop y está abierto. Cierra Photoshop "
                    "para exportar el archivo editable o compilar los fondos con fidelidad "
                    "de imprenta.")
            if render_pref == "auto" and ps_available:
                return _engine_block(
                    "Photoshop está abierto y esta exportación lo necesita para garantizar "
                    "la fidelidad de imprenta. Cierra Photoshop para continuar, o cambia el "
                    "motor a 'Sin Photoshop' en Ajustes.")
        if render_pref == "auto" and not ps_available and needs_photoshop:
            warnings.append(
                "Photoshop no detectado: se usó el motor nativo de respaldo (aproximado)")
            engines_used.append("native")
            for trow in tpl_rows:
                engines_by_template[str(int(trow["id"]))] = "native"

        logger.info(
            "export_formats inicio: engine_used=%s render_engine_pref=%s photoshop_exe=%s "
            "out_dir=%s", "pending", render_pref, eng_st.get("photoshop_exe") or "",
            chosen_output_dir or "")

        protected_masters = self._collect_protected_masters(tpl_rows)
        if output_file:
            try:
                safety.assert_not_master_file(output_file, protected_masters)
            except safety.SafetyViolationError as sexc:
                msg = str(sexc)
                return {
                    "ok": False, "blocked": True, "error": msg, "errors": [msg],
                    "warnings": warnings, "out_dir": None, "files": [],
                    "qa_ok": False, "elapsed_s": 0.0, "doctor": doc,
                    "engine_used": "none", "engines_used": [],
                    "engines_by_template": dict(engines_by_template),
                    "photoshop_exe": eng_st.get("photoshop_exe") or "",
                }

        # Escudo de carpeta de maestros: impide escribir exportaciones dentro
        # de masters_root o en la carpeta exacta de cualquier archivo maestro.
        target_export_dir = os.path.dirname(output_file) if output_file else (
            os.path.abspath(str(chosen_output_dir).strip())
            if chosen_output_dir and str(chosen_output_dir).strip() else None
        )
        if target_export_dir:
            # O1: canonical_path cubre junctions/symlinks/8.3, no solo texto.
            norm_target = safety.canonical_path(target_export_dir)
            blocked_reason = None
            cfg_masters_root = str(self._settings().get("masters_root") or "").strip()
            if cfg_masters_root:
                norm_mroot = safety.canonical_path(cfg_masters_root)
                try:
                    if os.path.commonpath([norm_target, norm_mroot]) == norm_mroot:
                        blocked_reason = (
                            "Exportación bloqueada: no se permite exportar dentro de la carpeta "
                            "de archivos maestros (%s). Elige otra carpeta de salida."
                            % os.path.basename(norm_mroot)
                        )
                except ValueError:
                    pass
            if not blocked_reason:
                for mp in protected_masters:
                    if not mp or not str(mp).strip():
                        continue
                    norm_mdir = safety.canonical_path(
                        os.path.dirname(str(mp).strip()))
                    if norm_target == norm_mdir:
                        blocked_reason = (
                            "Exportación bloqueada: la carpeta elegida contiene archivos "
                            "maestros protegidos (%s). Elige otra carpeta de salida."
                            % os.path.basename(norm_mdir)
                        )
                        break
            if blocked_reason:
                return {
                    "ok": False, "blocked": True, "error": blocked_reason,
                    "errors": [blocked_reason], "warnings": warnings,
                    "out_dir": None, "files": [], "qa_ok": False, "elapsed_s": 0.0,
                    "doctor": doc, "engine_used": "none", "engines_used": [],
                    "engines_by_template": dict(engines_by_template),
                    "photoshop_exe": eng_st.get("photoshop_exe") or "",
                }

        def _norm_slug(value: str) -> str:
            return "".join(ch for ch in str(value or "").strip().lower() if ch.isalnum())

        wanted_slugs = formats.get("page_slugs")
        wanted_set = {_norm_slug(s) for s in wanted_slugs if _norm_slug(s)} \
            if isinstance(wanted_slugs, (list, tuple)) and wanted_slugs else set()
        slug_check, pages_matched = False, False

        allow_fallback_here = bool(
            allow_font_fallback_jpg and want_jpg and not want_pdf and not want_editable
        )
        use_photoshop_editable = False
        if want_editable:
            if (eng_st["effective_engine"] == "photoshop"
                    and eng_st["photoshop_available"]
                    and (not eng_st["photoshop_running"] or ps_accepts_keep_open)):
                use_photoshop_editable = True
                from autocarta.engines import photoshop_bridge as _pb
                _pb.set_configured_photoshop_exe(eng_st["photoshop_exe"])
            elif eng_st["render_engine"] == "native":
                warnings.append(
                    "Motor nativo seleccionado: el archivo editable se generó sin Photoshop."
                )
            elif eng_st["photoshop_available"] and eng_st["photoshop_running"]:
                warnings.append(
                    "Photoshop está abierto: el archivo editable se generó sin Photoshop."
                )
        if use_photoshop_editable and eng_st["photoshop_running"]:
            warnings.append(
                "Photoshop está abierto: se exportó el editable sin cerrar tu sesión (keep_open)."
            )
        _warn_fixes = (_merged_text_payloads if _pending_by_tid is not None
                       else raw_text_fixes)
        _warn_removals = (_merged_removal_payloads if _pending_by_tid is not None
                          else raw_dish_removals)
        if not use_photoshop_editable and (_warn_fixes or _warn_removals):
            if _pending_by_tid is None:
                export_tids = {str(int(r["id"])) for r in tpl_rows}

                def _targets_export(items):
                    return [it for it in items if isinstance(it, dict)
                            and (it.get("template_id") is None
                                 or str(it.get("template_id")) in export_tids)]

                n_text = len(_targets_export(raw_text_fixes))
                n_rem = len(_targets_export(raw_dish_removals))
            else:
                n_text = len(_warn_fixes)
                n_rem = len(_warn_removals)
            if n_text or n_rem:
                partes = []
                if n_text:
                    partes.append("%d corrección(es) de texto" % n_text)
                if n_rem:
                    partes.append("%d baja(s) de platillo" % n_rem)
                warnings.append(
                    "Tienes %s del Revisor aprobadas que solo se aplican al exportar "
                    "TIF editable (Photoshop); en PDF/JPG 0-PSD no se aplicaron."
                    % " y ".join(partes))
        self._set_export_progress(True, 10, "Verificando archivos y fuentes…",
                                  0, total_tpls)
        missing_fonts = self._collect_missing_fonts(
            tpl_rows, wanted_set or None,
            photoshop_exe=eng_st.get("photoshop_exe") if use_photoshop_editable else None)
        title_missing_fonts = [
            fn for fn in self._collect_missing_text_fonts(
                tpl_rows,
                photoshop_exe=eng_st.get("photoshop_exe") if use_photoshop_editable else None)
            if fn not in missing_fonts
        ]
        if title_missing_fonts:
            warnings.append(
                "Fuente de texto (no precio) no instalada en Windows: %s. "
                "Windows la sustituirá al exportar títulos/descripciones; "
                "los precios no se ven afectados."
                % ", ".join(title_missing_fonts))
        font_fallback_forced = bool(missing_fonts and force_missing_fonts)
        if font_fallback_forced:
            warnings.append(
                "Exportación forzada bajo tu propio riesgo: falta(n) la(s) fuente(s) %s; "
                "Windows o Photoshop pueden sustituirlas y desbordar los precios."
                % ", ".join(missing_fonts))
        if missing_fonts and not allow_fallback_here and not force_missing_fonts:
            fonts_label = ", ".join(missing_fonts)
            msg = (
                "Exportación bloqueada: falta instalar la(s) fuente(s) %s en Windows "
                "(sin ellas Windows sustituye por Arial, el texto se desborda y puede cortar "
                "dígitos de precios). Instálalas o usa 'Reemplazar fuentes...' antes de exportar."
                % fonts_label
            )
            return {
                "ok": False, "blocked": True, "missing_fonts": missing_fonts,
                "title_missing_fonts": title_missing_fonts,
                "error": msg, "errors": [msg], "warnings": warnings,
                "out_dir": None, "files": [], "qa_ok": False,
                "elapsed_s": 0.0, "doctor": doc,
                "engine_used": "none", "engines_used": [],
                "engines_by_template": dict(engines_by_template),
                "photoshop_exe": eng_st.get("photoshop_exe") or "",
            }

        try:
            overflow_report = self._collect_catalog_overflows(tpl_rows, category_code)
        except Exception:
            logger.exception("No se pudieron verificar los desbordamientos tipográficos")
            overflow_report = {"ok": False, "overflow_count": 0, "blocking_items": []}
        overflow_count = int(overflow_report.get("overflow_count") or 0)
        blocking_overflow_items = list(overflow_report.get("blocking_items") or [])
        if overflow_count:
            warnings.append("%d posible(s) desbordamiento(s) tipográfico(s)" % overflow_count)
        if blocking_overflow_items:
            blocking_errors = [_overflow_block_message(item) for item in blocking_overflow_items]
            blocked = _engine_block("; ".join(blocking_errors))
            blocked.update({
                "can_export": False,
                "blocking_errors": blocking_errors,
                "blocking_overflow_count": len(blocking_overflow_items),
                "blocking_overflow_items": blocking_overflow_items,
                "overflow_count": overflow_count,
            })
            return blocked

        export_parent = self.exports_root
        if chosen_output_dir is not None and str(chosen_output_dir).strip():
            candidate_dir = os.path.abspath(str(chosen_output_dir).strip())
            if os.path.isfile(candidate_dir):
                return {"ok": False, "error": "La ruta de salida apunta a un archivo, elige una carpeta"}
            os.makedirs(candidate_dir, exist_ok=True)
            export_parent = candidate_dir

        # Formato corto y legible (p. ej. 2026-12-13_1130); la colisión de
        # minuto se resuelve con sufijo incremental abajo.
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
        base_name = "%s_%s_%s" % (stamp, _slug(brand["code"] if brand else "marca"),
                                  _slug(category_code))
        if no_timestamp:
            out_dir = export_parent
            staging = os.path.join(export_parent, ".autocarta_export_%s.tmp" % stamp)
            suffix = 1
            while os.path.exists(staging):
                suffix += 1
                staging = os.path.join(export_parent,
                                       ".autocarta_export_%s_%d.tmp" % (stamp, suffix))
        else:
            out_dir = os.path.join(export_parent, base_name)
            suffix = 1
            while os.path.exists(out_dir) or os.path.exists(out_dir + ".tmp"):
                suffix += 1
                out_dir = os.path.join(export_parent, "%s_%d" % (base_name, suffix))
            staging = out_dir + ".tmp"
        os.makedirs(staging, exist_ok=True)

        t0 = time.perf_counter()
        files, errors, reports = [], [], []
        ps_produced_by_tid: dict[int, dict] = {}
        prepared = []
        fullres_dirs = []

        def _export_cancelled_result(current: int = 0) -> dict:
            # Cancelacion segura: se borra lo temporal y NO se toca el destino.
            shutil.rmtree(staging, ignore_errors=True)
            for _fd in fullres_dirs:
                shutil.rmtree(_fd, ignore_errors=True)
            self._set_export_progress(False, 0, "Exportación cancelada",
                                      current, total_tpls, cancelled=True)
            return {"ok": False, "cancelled": True,
                    "error": "Exportación cancelada por el usuario.",
                    "errors": ["Exportación cancelada por el usuario."],
                    "warnings": warnings, "out_dir": None, "files": [],
                    "qa_ok": False,
                    "elapsed_s": round(time.perf_counter() - t0, 3),
                    "doctor": doc, **_engine_summary()}

        def _clone(value):
            return json.loads(json.dumps(value))

        def _run_export(data, out_path, item, temp_dirs, preserve=False):
            opts_kwargs = dict(
                export_review_jpg=want_jpg,
                highlight_changes=want_highlight,
                export_print_pdf=want_pdf,
                export_flat_tiff=False,
                jpg_quality=92,
                ascii_arrow=True,
                target_icc_profile=None
                if _norm(icc_profile) in ("", "original", "none") else icc_profile,
                allow_font_fallback=(allow_font_fallback_jpg and want_jpg
                                     and not want_pdf and not want_editable),
                temp_background_dirs=temp_dirs,
                preserve_page_order=preserve or odd_even_mode == "interleave",
            )
            # Resiliencia: solo se pasan las opciones que el exportador soporta hoy.
            try:
                _opt_params = inspect.signature(SE.ExportOptions).parameters
            except (TypeError, ValueError):
                _opt_params = {}
            if "per_page_pdf" in _opt_params:
                opts_kwargs["per_page_pdf"] = per_page_pdf
            if "pdf_options" in _opt_params:
                opts_kwargs["pdf_options"] = dict(pdf_options)
            if "force_missing_fonts" in _opt_params:
                opts_kwargs["force_missing_fonts"] = font_fallback_forced
            if "demo_watermark" in _opt_params:
                opts_kwargs["demo_watermark"] = demo_watermark
            if user_output:
                try:
                    if "write_report_json" in inspect.signature(SE.ExportOptions).parameters:
                        opts_kwargs["write_report_json"] = False
                except (TypeError, ValueError):
                    pass
            opts = SE.ExportOptions(**opts_kwargs)
            trow = item["trow"]
            try:
                _export_kwargs = {}
                try:
                    _callee_params = inspect.signature(
                        SE.export_from_manifest).parameters
                except (TypeError, ValueError):
                    _callee_params = {}
                if "pdf_options" in _callee_params:
                    _export_kwargs["pdf_options"] = dict(pdf_options)
                if "per_page_pdf" in _callee_params:
                    _export_kwargs["per_page_pdf"] = per_page_pdf
                report = SE.export_from_manifest(
                    data, self.db_path, out_path, opts, **_export_kwargs)
                reports.append(("standalone", trow, report, data))
                engines_used.append("standalone")
                _ps_prod = ps_produced_by_tid.get(int(trow["id"])) or {}
                _skip_types = set()
                if _ps_prod.get("jpg"):
                    _skip_types.add("review_jpg")
                if _ps_prod.get("pdf"):
                    _skip_types.add("print_pdf")
                files.extend(f for f in report.files
                             if f.get("type") not in _skip_types)
                warnings.extend(getattr(report, "warnings", []) or [])
                # A3: omitidas del standalone siempre visibles, aunque el
                # reporte no las haya metido ya en sus warnings.
                for _sf in (getattr(report, "text_fixes_skipped", None) or []):
                    if isinstance(_sf, dict):
                        _text_fixes_skipped_total.append(_sf)
                        _msg = ("Correccion de texto omitida: id=%s motivo=%s; no se aplico en "
                                "ningun formato generado." % (_sf.get("id"), _sf.get("reason")))
                        if _msg not in warnings:
                            warnings.append(_msg)
            except FileNotFoundError as fexc:
                raw_msg = str(fexc)
                if "fuente no instalada:" in raw_msg.lower():
                    fname = raw_msg.split(":", 1)[-1].strip()
                    errors.append(
                        "Falta instalar la fuente '%s' en Windows para exportar '%s' con fidelidad de imprenta. "
                        "Instálala (doble clic en su archivo .ttf/.otf) y vuelve a exportar."
                        % (fname, trow["name"])
                    )
                else:
                    errors.append("%s: %s" % (trow["name"], _friendly_error(fexc)))
            except Exception as texc:
                errors.append("%s: %s" % (trow["name"], _friendly_error(texc)))

        text_fixes_applied_total: list[dict] = []
        _text_fixes_skipped_total: list[dict] = []
        _ps_qa_files: list[dict] = []
        dish_removals_applied_total = 0
        _applied_candidate_ids: list[str] = []
        ps_total = 0
        ps_seen = 0
        was_ps_open = False
        if use_photoshop_editable:
            for _trow in tpl_rows:
                if workspace.resolve_template_path(
                        _trow, self._settings().get("masters_root")).get("exists"):
                    ps_total += 1
            from autocarta.engines import photoshop_bridge as _ps_bridge
            # keep_open se garantiza siempre que Photoshop ya estaba abierto,
            # aunque el sondeo falle justo ahora.
            was_ps_open = bool(ps_running or getattr(
                _ps_bridge, "is_photoshop_running", lambda: False)())
        try:
            for idx, trow in enumerate(tpl_rows):
                if self._export_cancel_event.is_set():
                    return _export_cancelled_result(idx)
                _pct = 15 + (65 * idx // total_tpls if total_tpls else 0)
                self._set_export_progress(
                    True, _pct,
                    "Carta %d de %d · %s…" % (idx + 1, total_tpls, trow["name"]),
                    idx + 1, total_tpls)
                tid = int(trow["id"])
                if _pending_by_tid is not None:
                    # Textos: pending + aplicadas vigentes (maestro original).
                    tpl_fixes = [dict(_pf)
                                 for _pf in _active_text_by_tid.get(tid, [])]
                    tpl_removals = []
                    for _prow in _pending_by_tid.get(tid, []):
                        if _prow["op_type"] == "dish_removal":
                            _ppayload = dict(_prow.get("payload") or {})
                            _ppayload["op_id"] = _prow["op_id"]
                            tpl_removals.append(_ppayload)
                else:
                    tpl_fixes = [f for f in raw_text_fixes
                                 if isinstance(f, dict)
                                 and f.get("template_id") in (None, tid, str(tid))]
                try:
                    seen = {(f.get("layer_index"), f.get("start"), f.get("end"),
                             f.get("old"), f.get("new")) for f in tpl_fixes}
                    for fix in portion_edit.load_portion_text_fixes(self.db_path, tid):
                        key = (fix.get("layer_index"), fix.get("start"), fix.get("end"),
                               fix.get("old"), fix.get("new"))
                        if key not in seen:
                            seen.add(key)
                            tpl_fixes.append(fix)
                    template_brand_code = brand_code_by_id.get(int(trow["brand_id"]), "")
                    for fix in self._load_global_text_fixes(template_brand_code, tid):
                        key = (fix.get("layer_index"), fix.get("start"), fix.get("end"),
                               fix.get("old"), fix.get("new"))
                        if key not in seen:
                            seen.add(key)
                            tpl_fixes.append(fix)
                except Exception:
                    pass
                if _pending_by_tid is None:
                    tpl_removals = [r for r in raw_dish_removals
                                    if isinstance(r, dict)
                                    and r.get("template_id") in (None, tid, str(tid))]
                base_out = (os.path.join(staging, _menu_folder_label(trow["menu_type"]))
                            if organize_by_menu else staging)
                os.makedirs(base_out, exist_ok=True)
                path, manifest = self._find_manifest(tid)
                if path is None and not want_editable:
                    errors.append("%s: sin paquete compilado" % trow["name"])
                    continue
                if want_editable:
                    master = workspace.resolve_template_path(
                        trow, self._settings().get("masters_root"))
                    if not master.get("exists"):
                        errors.append("%s: maestro no vinculado" % trow["name"])
                        continue
                    compiled_dir = os.path.dirname(path) if path else os.path.join(
                        self.compiled_root, _slug(trow["name"]))
                    editable_out = base_out
                    if odd_even_mode == "separate":
                        parity = _name_parity(trow["name"])
                        if parity:
                            editable_out = os.path.join(base_out, parity)
                    os.makedirs(editable_out, exist_ok=True)
                    if use_photoshop_editable:
                        has_compiled = bool(
                            compiled_dir and os.path.isfile(os.path.join(compiled_dir, "manifest.json"))
                        )
                        need_compile_bg = (not has_compiled) or bool(tpl_fixes) or bool(tpl_removals)
                        ps_kwargs = {}
                        if ps_accepts_keep_open:
                            # Deja Photoshop abierto entre archivos del lote; el último cierra.
                            ps_kwargs["keep_open"] = bool(
                                was_ps_open or ps_seen < ps_total - 1)
                        ps_seen += 1
                        report = PE.export_updated_tiff(
                            master["path"], self.db_path, tid, editable_out,
                            compiled_dir=compiled_dir,
                            icc_profile=icc_profile,
                            variant_id=tpl_variants[tid]["id"],
                            actions={"compile_backgrounds": need_compile_bg,
                                     "save_editable_tiff": True,
                                     "clean_legacy_groups": True,
                                     "export_review_jpg": want_jpg and not wanted_set,
                                     "export_print_pdf": want_pdf and not wanted_set,
                                      "apply_edits": True,
                                      "export_originals": False},
                            text_fixes=tpl_fixes or None,
                            dish_removals=tpl_removals or None,
                            **ps_kwargs)
                        reports.append(("photoshop", trow, report))
                        # A1: Photoshop recompila fondos/manifiesto en esta
                        # corrida; recargar el manifiesto fresco de disco en
                        # vez de seguir con el cargado antes de compilar.
                        try:
                            _manifest_path = report.get("manifest_path")
                            if _manifest_path and os.path.isfile(str(_manifest_path)):
                                with open(str(_manifest_path), encoding="utf-8") as _fh:
                                    manifest = json.load(_fh)
                                path = str(_manifest_path)
                            else:
                                _fresh_path, _fresh_manifest = self._find_manifest(tid)
                                if _fresh_manifest is not None:
                                    path, manifest = _fresh_path, _fresh_manifest
                        except Exception:
                            logger.debug("No se pudo recargar el manifiesto tras compilar %s",
                                         trow["name"], exc_info=True)
                        # A2: candidatas a applied SOLO si el exportador las
                        # aplicó de verdad (por ids) y nunca si las omitió.
                        _skipped_now = [s for s in (report.get("text_fixes_skipped") or [])
                                        if isinstance(s, dict)]
                        _text_fixes_skipped_total.extend(_skipped_now)
                        _skipped_op_ids = {str(s["op_id"]) for s in _skipped_now
                                           if s.get("op_id")}
                        _skipped_fix_ids = {str(s["id"]) for s in _skipped_now
                                            if s.get("id")}
                        for _sf in _skipped_now:
                            _wmsg = ("Corrección de texto omitida: id=%s motivo=%s; "
                                     "quedó pendiente y no se marcó como aplicada."
                                     % (_sf.get("id"), _sf.get("reason")))
                            if _wmsg not in warnings:
                                warnings.append(_wmsg)
                        _applied_entries = report.get("text_fixes_applied_ids")
                        _applied_op_ids, _applied_fix_ids = set(), set()
                        if isinstance(_applied_entries, list):
                            for _ae in _applied_entries:
                                if isinstance(_ae, dict):
                                    if _ae.get("op_id"):
                                        _applied_op_ids.add(str(_ae["op_id"]))
                                    if _ae.get("id"):
                                        _applied_fix_ids.add(str(_ae["id"]))
                                elif _ae:
                                    _applied_fix_ids.add(str(_ae))
                        _applied_count = report.get("text_fixes_applied")
                        _applied_list_ids = set()
                        if isinstance(_applied_count, list):
                            for _ae in _applied_count:
                                if isinstance(_ae, dict):
                                    if _ae.get("op_id"):
                                        _applied_list_ids.add(str(_ae["op_id"]))
                                    if _ae.get("id"):
                                        _applied_list_ids.add(str(_ae["id"]))
                                elif _ae:
                                    _applied_list_ids.add(str(_ae))

                        def _fix_was_applied(op_id, fix_id):
                            if str(op_id) in _skipped_op_ids:
                                return False
                            if fix_id and str(fix_id) in _skipped_fix_ids:
                                return False
                            if isinstance(_applied_entries, list):
                                return (str(op_id) in _applied_op_ids
                                        or (fix_id and str(fix_id) in _applied_fix_ids))
                            if isinstance(_applied_count, bool):
                                return True
                            if isinstance(_applied_count, int):
                                return _applied_count > 0
                            if isinstance(_applied_count, list) and _applied_count:
                                return (str(op_id) in _applied_list_ids
                                        or (fix_id and str(fix_id) in _applied_list_ids))
                            # Reporte legado sin ids ni conteo: compatibilidad
                            # con dobles/fakes que no distinguen aplicadas.
                            return True

                        _pend_rows = (_pending_by_tid or {}).get(tid, [])
                        _candidate_ops = [
                            (r["op_id"], r["op_type"],
                             (r.get("payload") or {}).get("id"))
                            for r in _pend_rows]
                        if not _candidate_ops:
                            _candidate_ops = [
                                (str(f["op_id"]), "text_fix", f.get("id"))
                                for f in tpl_fixes
                                if isinstance(f, dict) and f.get("op_id")]
                            _candidate_ops += [
                                (str(f["op_id"]), "dish_removal", f.get("id"))
                                for f in tpl_removals
                                if isinstance(f, dict) and f.get("op_id")]
                        for _op_id, _op_type, _fix_id in _candidate_ops:
                            if _op_type == "text_fix":
                                if _fix_was_applied(_op_id, _fix_id):
                                    _applied_candidate_ids.append(_op_id)
                            elif str(_op_id) not in _skipped_op_ids:
                                _applied_candidate_ids.append(_op_id)
                        warnings.extend(report.get("warnings") or [])
                        engines_used.append("photoshop")
                        engines_by_template[str(tid)] = "photoshop"
                        if isinstance(report.get("text_fixes_applied"), list):
                            text_fixes_applied_total.extend(report["text_fixes_applied"])
                        elif isinstance(_applied_entries, list):
                            text_fixes_applied_total.extend(_applied_entries)
                        _drs = report.get("dish_removals_summary")
                        if isinstance(_drs, dict):
                            dish_removals_applied_total += (
                                int(_drs.get("mvc_removed") or 0)
                                + int(_drs.get("mvp_hidden") or 0))
                        if report.get("editable_tiff"):
                            files.append({"type": "editable_tiff",
                                          "path": report["editable_tiff"]})
                        _ps_jpg = _ps_pdf = False
                        _qa_jpgs, _qa_pdfs = [], []
                        if want_jpg:
                            jpg_dir = os.path.join(editable_out, "jpg")
                            if os.path.isdir(jpg_dir):
                                known_j = {
                                    os.path.normcase(os.path.abspath(str(f.get("path") or "")))
                                    for f in files if f.get("path")
                                }
                                for name in sorted(os.listdir(jpg_dir)):
                                    full = os.path.join(jpg_dir, name)
                                    norm_full = os.path.normcase(os.path.abspath(full))
                                    if (name.lower().endswith(".jpg")
                                            and os.path.isfile(full) and norm_full not in known_j):
                                        known_j.add(norm_full)
                                        files.append({"type": "review_jpg", "path": full})
                                        _qa_jpgs.append(full)
                                        _ps_jpg = True
                        if want_pdf:
                            pdf_dir = os.path.join(editable_out, "pdf")
                            if os.path.isdir(pdf_dir):
                                known_p = {
                                    os.path.normcase(os.path.abspath(str(f.get("path") or "")))
                                    for f in files if f.get("path")
                                }
                                for name in sorted(os.listdir(pdf_dir)):
                                    full = os.path.join(pdf_dir, name)
                                    norm_full = os.path.normcase(os.path.abspath(full))
                                    if (name.lower().endswith(".pdf")
                                            and os.path.isfile(full) and norm_full not in known_p):
                                        known_p.add(norm_full)
                                        files.append({"type": "print_pdf", "path": full})
                                        _qa_pdfs.append(full)
                                        _ps_pdf = True
                        ps_produced_by_tid[tid] = {"jpg": _ps_jpg, "pdf": _ps_pdf}
                        if _qa_jpgs or _qa_pdfs:
                            _ps_qa_files.append({"tid": tid, "jpgs": _qa_jpgs,
                                                 "pdfs": _qa_pdfs})
                        if not (want_jpg or want_pdf) or path is None:
                            continue
                        if ((not want_jpg or _ps_jpg)
                                and (not want_pdf or _ps_pdf)):
                            continue
                        # Photoshop no produjo algun formato pedido (p. ej.
                        # pagina plana sin grupos: el JSX no genera reviews):
                        # cae al standalone de abajo; _run_export deduplica
                        # por tipo si PS si produjo el otro formato.
                    else:
                        # Motor nativo: parcheo quirúrgico de capas de texto TySh
                        from autocarta.blueprint import validator as _val
                        from autocarta.exporter import native_editable_writer as _new
                        from autocarta.inspector import tiff_psd_inspector as _insp
                        bp = PE.load_blueprint_readonly(self.db_path, tid)
                        prices_map = PE.load_db_prices(
                            self.db_path, tpl_variants[tid]["id"]
                        )
                        insp_m = _insp.inspect_file(master["path"])
                        planned = _val.plan_updates(bp, prices_map, insp_m)
                        src_stem, src_ext = os.path.splitext(os.path.basename(master["path"]))
                        dst_editable = os.path.join(
                            editable_out,
                            "%s_%s_EDITABLE%s" % (
                                _sanitize_filename(src_stem),
                                _slug(category_code),
                                src_ext or ".tif",
                            ),
                        )
                        def _collides_master(candidate: str) -> bool:
                            rel_cand = os.path.relpath(candidate, staging)
                            final_cand = os.path.join(export_parent, rel_cand)
                            return any(
                                safety.is_same_file_or_path(candidate, m)
                                or safety.is_same_file_or_path(final_cand, m)
                                for m in protected_masters + [master["path"]]
                            )

                        while _collides_master(dst_editable):
                            stem, ext = os.path.splitext(dst_editable)
                            dst_editable = stem + "_EDITABLE" + ext
                        nres = _new.export_editable_native(
                            master["path"], dst_editable, planned.get("ready_updates") or [], verify=True
                        )
                        # Nunca callar precios que no entraron al editable: el PSD/TIF
                        # saldria con precios viejos y el usuario no se enteraria.
                        blocked_warning = _editable_blocked_warning(
                            trow["name"], planned)
                        if blocked_warning:
                            warnings.append(blocked_warning)
                        link_layout = PE.build_link_layout_moves(insp_m, bp, self.db_path)
                        native_warnings = list(link_layout.get("warnings") or [])
                        for move in link_layout.get("layout_moves") or []:
                            message = (
                                "Página %s, capa %s: los movimientos de ligas no se aplican "
                                "al editable nativo; solo se ven en JPG/PDF."
                                % (move.get("page_name") or "sin página",
                                   move.get("layer_path") or move.get("layer_index"))
                            )
                            if message not in native_warnings:
                                native_warnings.append(message)
                        nres["warnings"] = native_warnings
                        warnings.extend(native_warnings)
                        # A3: el editable nativo no aplica correcciones de
                        # porción/título ni bajas; avisar, nunca callar.
                        if tpl_fixes or tpl_removals:
                            warnings.append(
                                "%s: el editable nativo no aplica correcciones de "
                                "porción/título ni bajas del Revisor "
                                "(%d corrección(es), %d baja(s)); quedaron "
                                "pendientes para el TIF editable con Photoshop."
                                % (trow["name"], len(tpl_fixes), len(tpl_removals)))
                        reports.append(("native_editable", trow, nres))
                        engines_used.append("native_editable")
                        files.append({"type": "editable_tiff", "path": nres["path"]})
                        if not (want_jpg or want_pdf) or path is None:
                            continue

                data = json.loads(json.dumps(manifest))
                _origin = str(data.get("compiled_with") or "").strip().lower()
                if _origin in ("photoshop", "native") and str(tid) not in engines_by_template:
                    engines_by_template[str(tid)] = _origin
                base = os.path.dirname(path)
                data["compiled_dir"] = base
                data.setdefault("template", {})["variant_id"] = tpl_variants[tid]["id"]
                uncompiled_multipage = (
                    not want_editable
                    and data.get("generated_by") == "autocarta.onboarding"
                    and len(data.get("pages") or []) > 1
                )
                if uncompiled_multipage:
                    if (eng_st["effective_engine"] == "photoshop"
                            and eng_st["photoshop_available"]
                            and not eng_st["photoshop_running"]
                            and not demo_watermark):
                        master_ps = workspace.resolve_template_path(
                            trow, self._settings().get("masters_root"))
                        if master_ps.get("exists"):
                            try:
                                from autocarta.engines import photoshop_bridge as _pb
                                from autocarta.exporter import template_compiler as _tc
                                _pb.set_configured_photoshop_exe(eng_st["photoshop_exe"])
                                bp_ps = PE.load_blueprint_readonly(self.db_path, tid)
                                cres = _tc.compile_template_with_photoshop(
                                    master_ps["path"], bp_ps, base)
                                data = json.loads(json.dumps(cres.get("manifest") or {}))
                                data["compiled_dir"] = base
                                data.setdefault("template", {})["variant_id"] = \
                                    tpl_variants[tid]["id"]
                                data["compiled_with"] = "photoshop"
                                engines_used.append("photoshop")
                                engines_by_template[str(tid)] = "photoshop"
                            except Exception as exc:
                                logger.debug("No se pudo compilar %s con Photoshop: %s",
                                              trow["name"], exc)
                                warnings.append(
                                    "%s: no se pudo compilar con Photoshop; se exporta "
                                    "con el motor nativo." % trow["name"])
                                engines_used.append("native")
                                engines_by_template[str(tid)] = "native"
                    elif eng_st["render_engine"] == "native" and eng_st["photoshop_available"]:
                        warnings.append(
                            "%s: motor nativo seleccionado; los fondos se generan sin Photoshop."
                            % trow["name"])
                if wanted_set:
                    slug_check = True
                    if not data.get("all_page_roots"):
                        data["all_page_roots"] = [
                            str(p.get("page_root") or p.get("name") or "")
                            for p in (data.get("pages") or [])
                            if (p.get("page_root") or p.get("name"))
                        ]
                    filtered_pages = [
                        p for p in (data.get("pages") or [])
                        if _norm_slug(p.get("slug")) in wanted_set
                        or _norm_slug(p.get("name")) in wanted_set
                    ]
                    if not filtered_pages:
                        warnings.append("%s: ninguna página coincide con el rango seleccionado"
                                        % trow["name"])
                        continue
                    data["pages"] = filtered_pages
                    pages_matched = True
                for page in data.get("pages") or []:
                    bg = page.get("background") or page.get("background_path") or ""
                    page["background_path"] = bg if os.path.isabs(str(bg)) \
                        else os.path.join(base, str(bg))
                fullres_dir = None
                fullres_manifest = None
                fullres_is_persistent = False
                needs_fullres = (
                    (
                        data.get("generated_by") == "autocarta.onboarding"
                        and float(data.get("dpi") or 300.0) < 250.0
                    )
                    or (
                        data.get("generated_by") == "autocarta.exporter.native_compositor"
                        and float(data.get("preview_scale") or 1.0) < 0.999
                    )
                    or bool(data.get("preview_only"))
                    or any(
                        isinstance(p, dict) and (
                            float((p.get("background_info") or {}).get("preview_scale") or 1.0) < 0.999
                            or float((p.get("background_info") or {}).get("dpi") or 300.0) < 250.0
                        )
                        for p in (data.get("pages") or [])
                    )
                )
                if needs_fullres and not want_editable:
                    master = workspace.resolve_template_path(
                        trow, self._settings().get("masters_root"))
                    if master.get("exists"):
                        from autocarta import onboarding as _onb
                        import hashlib as _hl
                        import tempfile as _tf
                        m_real = os.path.normcase(os.path.realpath(master["path"]))
                        t_root = os.path.normcase(os.path.realpath(_tf.gettempdir()))
                        use_persistent_fullres = (
                            "pytest-of-" not in m_real
                            and not m_real.startswith(t_root + os.sep)
                        )
                        if use_persistent_fullres:
                            mode_tag = "q2400" if quick_jpg else "full300"
                            f_hash = _hl.sha1(f"{m_real}|{mode_tag}".encode("utf-8")).hexdigest()[:20]
                            cache_base = os.path.join(
                                os.environ.get("LOCALAPPDATA") or _tf.gettempdir(),
                                "AutoCarta", "cache", "fullres_v3",
                            )
                            fullres_dir = os.path.join(cache_base, f"tpl_{tid}_{mode_tag}_{f_hash}")
                            fullres_is_persistent = True
                        else:
                            fullres_dir = os.path.join(staging, "_fullres_%d" % tid)
                            fullres_is_persistent = False
                        try:
                            fullres_kwargs = {"max_dim": 2400, "fast_jpg": True} \
                                if quick_jpg else {}
                            fullres_manifest = _onb.build_fullres_export_manifest(
                                data, master["path"], fullres_dir, **fullres_kwargs)
                        except Exception as exc:
                            logger.debug("No se pudo preparar exportación 300 DPI para %s: %s",
                                          trow["name"], exc)
                            warnings.append(
                                "%s: no se pudo preparar la exportación a 300 DPI; "
                                "se usará la calidad disponible." % trow["name"])
                        if fullres_is_persistent:
                            try:
                                _prune_fullres_cache(os.path.dirname(fullres_dir),
                                                     keep_dir=fullres_dir)
                            except Exception:
                                logger.debug("No se pudo podar la caché fullres_v3",
                                             exc_info=True)
                export_manifest_data = fullres_manifest or data
                if fullres_dir and not fullres_is_persistent:
                    fullres_dirs.append(fullres_dir)
                prepared.append({"trow": trow, "tid": tid,
                                 "data": export_manifest_data, "base_out": base_out,
                                 "fullres_dir": None if fullres_is_persistent else fullres_dir})

            if self._export_cancel_event.is_set():
                return _export_cancelled_result(total_tpls)
            self._set_export_progress(True, 82, "Generando archivos de salida…",
                                      total_tpls, total_tpls)
            if odd_even_mode == "interleave":
                groups, order = {}, []
                for item in prepared:
                    key = _slug(item["trow"]["menu_type"] or "general")
                    if key not in groups:
                        groups[key] = []
                        order.append(key)
                    groups[key].append(item)
                for key in order:
                    group = groups[key]
                    base_out = group[0]["base_out"]
                    temp_dirs = [it["fullres_dir"] for it in group if it["fullres_dir"]]
                    if len(group) >= 2:
                        combined = _clone(group[0]["data"])
                        pages = []
                        for item in group:
                            pages.extend(_clone(item["data"].get("pages") or []))
                        pages.sort(key=_page_sort_key)
                        for page in pages:
                            if page.get("background_path"):
                                page["background"] = page["background_path"]
                        combined["pages"] = pages
                        combined["slug"] = key
                        combined.setdefault("template", {})["variant_id"] = \
                            tpl_variants[int(group[0]["trow"]["id"])]["id"]
                        _run_export(combined, base_out, group[0], temp_dirs, preserve=True)
                    else:
                        item = group[0]
                        single = _clone(item["data"])
                        single["pages"] = sorted(single.get("pages") or [],
                                                 key=_page_sort_key)
                        _run_export(single, base_out, item, temp_dirs, preserve=True)
            else:
                for item in prepared:
                    data = item["data"]
                    temp_dirs = [item["fullres_dir"]] if item["fullres_dir"] else []
                    if odd_even_mode == "separate":
                        buckets = {"Impares": [], "Pares": []}
                        for idx, page in enumerate(data.get("pages") or [], start=1):
                            buckets[_page_parity(page, idx)].append(_clone(page))
                        for parity in ("Impares", "Pares"):
                            if not buckets[parity]:
                                continue
                            part = _clone(data)
                            part["pages"] = buckets[parity]
                            part["slug"] = "%s_%s" % (
                                _slug(part.get("slug") or item["trow"]["name"]),
                                parity.lower())
                            _run_export(part, os.path.join(item["base_out"], parity),
                                        item, temp_dirs)
                    else:
                        _run_export(data, item["base_out"], item, temp_dirs)
        except Exception as exc:
            errors.append(_friendly_error(exc))
        finally:
            for fullres_dir in fullres_dirs:
                shutil.rmtree(fullres_dir, ignore_errors=True)

        if slug_check and not pages_matched:
            shutil.rmtree(staging, ignore_errors=True)
            return {"ok": False, "error": "Ninguna página coincide con el rango seleccionado",
                    "out_dir": None, "files": [], "qa_ok": False,
                    "elapsed_s": round(time.perf_counter() - t0, 3),
                    "errors": errors, "warnings": warnings, "doctor": doc,
                    **_engine_summary()}

        if errors:
            shutil.rmtree(staging, ignore_errors=True)
            return {"ok": False, "error": "; ".join(errors), "out_dir": None,
                    "files": [], "qa_ok": False,
                    "elapsed_s": round(time.perf_counter() - t0, 3),
                    "errors": errors, "warnings": warnings, "doctor": doc,
                    **_engine_summary()}

        if self._export_cancel_event.is_set():
            return _export_cancelled_result(total_tpls)
        self._set_export_progress(True, 88, "Verificando calidad de salida…",
                                  total_tpls, total_tpls)
        qa_ok, qa_errors = True, []

        def _qa_expected_icc():
            if _norm(icc_profile) in ("", "original", "none"):
                return None
            if "fogra39" in _norm(icc_profile):
                return "FOGRA39"
            if "fogra51" in _norm(icc_profile):
                return "FOGRA51"
            if "gracol" in _norm(icc_profile):
                return "GRACoL"
            if "swop" in _norm(icc_profile):
                return "SWOP"
            if "japan" in _norm(icc_profile):
                return "Japan"
            return str(icc_profile).split("(")[0].strip().split()[-1]

        for entry in reports:
            _engine = entry[0]
            trow = entry[1]
            report = entry[2]
            mdata = entry[3] if len(entry) > 3 else {}
            report_ok = (report.get("ok") if isinstance(report, dict)
                         else getattr(report, "ok", True))
            if not report_ok:
                qa_ok = False
                detail = (report.get("error") if isinstance(report, dict)
                          else getattr(report, "error", None))
                qa_errors.append("%s: %s" % (trow["name"], detail or "verificacion fallida"))
            if _engine == "standalone":
                jpgs = [f["path"] for f in report.files if f["type"] == "review_jpg"]
                if jpgs and want_jpg:
                    res = PV.validate_review_jpgs(jpgs, report.pages)
                    if not res["ok"]:
                        qa_ok = False
                        qa_errors.extend(res["errors"])
                manifest_dpi = float(mdata.get("dpi") or 300.0)
                if manifest_dpi < 250.0:
                    warnings.append(
                        "%s: generado a ~%d DPI (vista rápida sin compilar en Photoshop; compila para 300 DPI de imprenta)"
                        % (trow["name"], int(round(manifest_dpi)))
                    )
                for f in report.files:
                    if f["type"] == "print_pdf" and want_pdf:
                        res = PV.validate_pdf_cmyk(
                            f["path"], report.pages,
                            expected_dpi=300.0 if manifest_dpi >= 250.0 else manifest_dpi,
                            expected_icc_contains=_qa_expected_icc())
                        if not res["ok"]:
                            qa_ok = False
                            qa_errors.extend(res["errors"])
                    elif f["type"] == "print_pdf_page" and want_pdf:
                        res = PV.validate_pdf_cmyk(
                            f["path"], 1,
                            expected_dpi=300.0 if manifest_dpi >= 250.0 else manifest_dpi,
                            expected_icc_contains=_qa_expected_icc())
                        if not res["ok"]:
                            qa_ok = False
                            qa_errors.extend(res["errors"])
            elif _engine == "photoshop":
                # P3: los JPG/PDF que produjo Photoshop también se validan.
                for _qa in _ps_qa_files:
                    if _qa["tid"] != int(trow["id"]):
                        continue
                    _qa_pages, _qa_dpi = 0, 300.0
                    try:
                        _qmp, _qmm = self._find_manifest(int(trow["id"]))
                        if _qmm:
                            _qa_pages = len(_qmm.get("pages") or [])
                            _qa_dpi = float(_qmm.get("dpi") or 300.0)
                    except Exception:
                        pass
                    if _qa["jpgs"] and want_jpg:
                        res = PV.validate_review_jpgs(
                            _qa["jpgs"], _qa_pages or len(_qa["jpgs"]))
                        if not res["ok"]:
                            qa_ok = False
                            qa_errors.extend(res["errors"])
                    for _pdf_path in _qa["pdfs"]:
                        if want_pdf:
                            res = PV.validate_pdf_cmyk(
                                _pdf_path, _qa_pages or 1,
                                expected_dpi=300.0 if _qa_dpi >= 250.0 else _qa_dpi,
                                expected_icc_contains=_qa_expected_icc())
                            if not res["ok"]:
                                qa_ok = False
                                qa_errors.extend(res["errors"])
            # native_editable no genera JPG/PDF propios: los produce el
            # standalone de la misma plantilla y ya quedaron validados.
        if qa_errors:
            errors.extend(qa_errors)
            shutil.rmtree(staging, ignore_errors=True)
            return {"ok": False, "error": "; ".join(errors), "out_dir": None,
                    "files": [], "qa_ok": False,
                    "elapsed_s": round(time.perf_counter() - t0, 3),
                    "errors": errors, "warnings": warnings, "doctor": doc,
                    **_engine_summary()}

        if want_changes_xlsx and brand is not None and not demo_watermark:
            try:
                from autocarta import onboarding as _onb
                xlsx_path = os.path.join(staging, "Resumen_Cambios.xlsx")
                xres = _onb.export_changes_summary_xlsx(
                    self.db_path, brand["code"], category_code, xlsx_path,
                    template_ids=template_ids,
                )
                if xres.get("ok") and os.path.isfile(xlsx_path):
                    files.append({"type": "changes_xlsx", "path": xlsx_path})
            except Exception as exc:
                logger.debug("No se pudo generar el resumen de cambios en Excel: %s", exc)
                warnings.append(
                    "No se pudo generar el resumen de cambios en Excel; "
                    "la exportación se detendrá antes de publicar.")

        # Ultimo checkpoint: si cancelaron aqui, no se mueve ni se sobrescribe
        # ningun archivo final; todo quedo solo en `staging`.
        if self._export_cancel_event.is_set():
            return _export_cancelled_result(total_tpls)
        self._set_export_progress(True, 95, "Guardando archivos finales…",
                                  total_tpls, total_tpls)
        # Guarda de contrato ANTES de publicar (Incidencia A + A1): formato
        # pedido sin archivo real en staging (incluido el XLSX de cambios)
        # aborta sin tocar el destino ni escribir la Hoja de Entrega.
        from autocarta.exporter.publish_plan import (
            PublishPlanError, build_publish_plan, publish_plan_reversible,
            validate_staging_contract)
        _requested_types = []
        if want_jpg:
            _requested_types.append(("jpg", "review_jpg"))
        if want_pdf:
            _requested_types.append(
                ("pdf_cmyk", "print_pdf_page" if per_page_pdf else "print_pdf"))
        if want_editable:
            _requested_types.append(("tif_editable", "editable_tiff"))
        if want_changes_xlsx and not demo_watermark:
            _requested_types.append(("include_changes_xlsx", "changes_xlsx"))
        _present_types = set()
        for _f in files:
            _fp = str(_f.get("path") or "")
            if _fp and os.path.isfile(_fp) and os.path.getsize(_fp) > 0:
                _present_types.add(_f.get("type"))
        missing_formats = [fmt for fmt, ftype in _requested_types
                           if ftype not in _present_types]

        def _publish_abort(msg: str, blocked: bool = False, exc=None) -> dict:
            shutil.rmtree(staging, ignore_errors=True)
            if msg not in errors:
                errors.append(msg)
            # P1: si el rollback quedó incompleto, propagar recuperación
            # tal cual (sin enmascarar el mensaje honesto del error).
            return {"ok": False, "blocked": blocked,
                    "error": "; ".join(errors), "out_dir": None,
                    "files": [], "qa_ok": False,
                    "elapsed_s": round(time.perf_counter() - t0, 3),
                    "errors": errors, "warnings": warnings,
                    "missing_formats": missing_formats,
                    "recovery_needed": bool(getattr(exc, "recovery_needed", False)),
                    "unrestored_files": list(getattr(exc, "unrestored_files", []) or []),
                    "failed_restores": list(getattr(exc, "failed_restores", []) or []),
                    "backup_dir": getattr(exc, "backup_dir", None),
                    "backup_dirs": list(getattr(exc, "backup_dirs", []) or []),
                    "journal_paths": list(getattr(exc, "journal_paths", []) or []),
                    "print_readiness": None, "delivery_sheet": None,
                    "brand_codes": brand_codes, "missing_fonts": list(missing_fonts),
                    "title_missing_fonts": list(title_missing_fonts),
                    "font_fallback_forced": font_fallback_forced,
                    "doctor": doc, **_engine_summary()}

        # Plantilla de cada archivo: reportes (standalone/PS/nativo) y, como
        # respaldo, el prefijo del nombre contra los slugs de las plantillas.
        _file_tpl = {}
        for _entry in reports:
            _trow_e = _entry[1]
            _rep = _entry[2]
            _slug_rep = (_rep.get("slug") if isinstance(_rep, dict)
                         else getattr(_rep, "slug", ""))
            _rfiles = ((_rep.get("files") if isinstance(_rep, dict)
                        else getattr(_rep, "files", [])) or [])
            for _rf in _rfiles:
                if isinstance(_rf, dict) and _rf.get("path"):
                    _k = os.path.normcase(os.path.abspath(str(_rf["path"])))
                    _file_tpl[_k] = (int(_trow_e["id"]), str(_slug_rep or ""))
            if isinstance(_rep, dict) and _rep.get("editable_tiff"):
                _k = os.path.normcase(os.path.abspath(str(_rep["editable_tiff"])))
                _file_tpl.setdefault(_k, (int(_trow_e["id"]), ""))
        _slug_to_tid: dict[str, set] = {}
        for _trow_e in tpl_rows:
            _cands = {_slug(_trow_e["name"])}
            try:
                _mp, _mm = self._find_manifest(int(_trow_e["id"]))
                if _mm and _mm.get("slug"):
                    _cands.add(_slug(str(_mm["slug"])))
            except Exception:
                pass
            for _c in _cands:
                _slug_to_tid.setdefault(_c.casefold(), set()).add(int(_trow_e["id"]))

        def _enriched(item):
            enriched = dict(item)
            src = str(item.get("path") or "")
            key = os.path.normcase(os.path.abspath(src)) if src else ""
            if key in _file_tpl:
                enriched["template_id"], enriched["template_slug"] = _file_tpl[key]
            if not enriched.get("template_slug"):
                stem = os.path.splitext(os.path.basename(src))[0]
                derived = re.sub(r"(_Pag_.*|_imprenta_.*|_export_report)$", "",
                                 stem, flags=re.I)
                enriched["template_slug"] = derived
                if enriched.get("template_id") is None:
                    _match = _slug_to_tid.get(_slug(derived).casefold())
                    if _match and len(_match) == 1:
                        enriched["template_id"] = next(iter(_match))
            return enriched

        custom_raw = os.path.basename(str(custom_filename or "")).strip()
        custom_stem = ""
        if custom_raw:
            custom_stem = _sanitize_filename(
                os.path.splitext(custom_raw)[0] or custom_raw, "carta")
        _dest_root = export_parent if no_timestamp else out_dir
        try:
            publish_plan = build_publish_plan(
                [_enriched(f) for f in files], staging, _dest_root,
                custom_stem=custom_stem if no_timestamp else "",
                custom_filename=custom_raw if no_timestamp else "")
        except PublishPlanError as exc:
            return _publish_abort(str(exc), exc=exc)
        # P3: conteos esperados reales desde los manifiestos (páginas x
        # formatos pedidos), no solo presencia >=1 por tipo. En modos
        # impar/par e interleave el PDF se parte/combina: solo conteos
        # deterministas (editable/XLSX).
        _expected_counts: dict[str, int] = {}
        _total_pages = 0
        _tpls_with_manifest = 0
        try:
            for _trow_e in tpl_rows:
                _ep, _em = self._find_manifest(int(_trow_e["id"]))
                if not _em:
                    continue
                _epages = list(_em.get("pages") or [])
                if wanted_set:
                    _epages = [p for p in _epages
                               if _norm_slug(p.get("slug")) in wanted_set
                               or _norm_slug(p.get("name")) in wanted_set]
                _total_pages += len(_epages)
                _tpls_with_manifest += 1
        except Exception:
            logger.debug("No se pudieron contar páginas para el contrato de staging",
                         exc_info=True)
        if odd_even_mode == "default":
            if want_jpg and _total_pages:
                _expected_counts["review_jpg"] = _total_pages
            if want_pdf:
                if per_page_pdf:
                    if _total_pages:
                        _expected_counts["print_pdf_page"] = _total_pages
                elif _tpls_with_manifest:
                    _expected_counts["print_pdf"] = _tpls_with_manifest
        if want_editable:
            _expected_counts["editable_tiff"] = len(tpl_rows)
        if want_changes_xlsx and not demo_watermark:
            _expected_counts["changes_xlsx"] = 1
        _contract = validate_staging_contract(
            publish_plan, staging_dir=staging,
            missing_formats=missing_formats,
            requested_types=_requested_types,
            expected_counts=_expected_counts or None)
        if not _contract["ok"]:
            return _publish_abort("; ".join(_contract["errors"]))
        if no_timestamp:
            for _move in publish_plan:
                try:
                    safety.assert_not_master_file(_move.dst_path, protected_masters)
                except safety.SafetyViolationError as sexc:
                    return _publish_abort(str(sexc), blocked=True)
            try:
                publish_plan_reversible(publish_plan, staging_dir=staging)
            except PublishPlanError as exc:
                return _publish_abort(str(exc), exc=exc)
            for _item, _move in zip(files, publish_plan):
                _item["path"] = _move.dst_path
            file_list = []
            for item in files:
                path = os.path.abspath(str(item["path"]))
                file_list.append({**{k: v for k, v in item.items() if k != "path"},
                                  "path": path,
                                  "size": os.path.getsize(path) if os.path.isfile(path) else 0,
                                  "exists": os.path.isfile(path)})
        else:
            os.replace(staging, out_dir)
            staging_abs = os.path.abspath(staging)
            file_list = []
            for item in files:
                path = os.path.abspath(str(item["path"]))
                if path.startswith(staging_abs):
                    path = os.path.join(out_dir, path[len(staging_abs):].lstrip("\\/"))
                file_list.append({**{k: v for k, v in item.items() if k != "path"},
                                  "path": path,
                                  "size": os.path.getsize(path) if os.path.isfile(path) else 0,
                                  "exists": os.path.isfile(path)})
            if not file_list:
                for base, dirs, names in os.walk(out_dir):
                    for name in sorted(names):
                        full = os.path.join(base, name)
                        if name.lower().endswith((".jpg", ".jpeg", ".pdf", ".tif", ".tiff")):
                            file_list.append({"type": "file", "path": full,
                                              "size": os.path.getsize(full), "exists": True})
        # Sin rutas duplicadas como archivos distintos (conteo y Hoja limpios).
        _seen_paths, _unique_files = set(), []
        for _f in file_list:
            _k = os.path.normcase(os.path.abspath(str(_f.get("path") or "")))
            if _k and _k not in _seen_paths:
                _seen_paths.add(_k)
                _unique_files.append(_f)
        file_list = _unique_files
        if not file_list or any(not f["exists"] or not f["size"] for f in file_list):
            qa_ok = False
            errors.append("archivos de salida faltantes o vacios")

        font_resolutions = []
        for entry in reports:
            report = entry[2]
            if isinstance(report, dict):
                font_resolutions.extend(report.get("font_resolutions") or [])

        engine_summary = _engine_summary()

        # Fase 2 (Auditoría): «Listo para imprenta» vs «PDF para revisión»
        # página por página sobre el PDF ya movido a su sitio final, y Hoja
        # de Entrega junto a los archivos. Nunca cambia ok_final ni suma
        # entradas a file_list (los tests cuentan files[] tal cual).
        print_readiness = None
        delivery_sheet = None
        _pdf_entries = [f for f in file_list
                        if f.get("type") == "print_pdf"
                        and f.get("exists") and f.get("size")]
        if not _pdf_entries:
            _pdf_entries = [f for f in file_list
                            if f.get("type") == "print_pdf_page"
                            and f.get("exists") and f.get("size")]
        if _pdf_entries:
            try:
                from autocarta.exporter.print_readiness import (
                    evaluate_pdf_print_readiness, write_delivery_sheet)
                _expected_icc = str(icc_profile or "Coated FOGRA39").split("(")[0].strip() \
                    or "Coated FOGRA39"
                _results = []
                for _f in _pdf_entries:
                    try:
                        _results.append(evaluate_pdf_print_readiness(
                            _f["path"], expected_icc=_expected_icc))
                    except Exception:
                        logger.debug("No se pudo evaluar la imprenta de %s",
                                     os.path.basename(str(_f.get("path") or "")),
                                     exc_info=True)
                        _results.append({
                            "pdf_name": os.path.basename(str(_f.get("path") or "")),
                            "tier": "review_only",
                            "label": "PDF para revisión (no imprenta)",
                            "min_effective_dpi": 0.0, "min_dpi": 250.0,
                            "expected_icc": _expected_icc,
                            "failing_pages": [{"page": 0, "width_pt": 0.0,
                                               "height_pt": 0.0,
                                               "effective_dpi": 0.0,
                                               "is_cmyk": False, "ok": False,
                                               "issue": "PDF ilegible: no se pudo "
                                                        "verificar la imprenta; "
                                                        "compila desde el maestro "
                                                        "y vuelve a exportar"}],
                            "pages": []})
                if len(_results) == 1:
                    print_readiness = _results[0]
                else:
                    _all_pages = []
                    _all_failing = []
                    for _r in _results:
                        for _p in _r.get("pages") or []:
                            _all_pages.append({**_p, "pdf_name": _r.get("pdf_name")})
                        for _p in _r.get("failing_pages") or []:
                            _all_failing.append({**_p, "pdf_name": _r.get("pdf_name")})
                    _ready = bool(_all_pages) and all(
                        r.get("tier") == "print_ready" for r in _results)
                    print_readiness = {
                        "pdf_name": "",
                        "tier": "print_ready" if _ready else "review_only",
                        "label": ("Listo para imprenta" if _ready
                                  else "PDF para revisión (no imprenta)"),
                        "min_effective_dpi": min(
                            (float(r.get("min_effective_dpi") or 0.0)
                             for r in _results), default=0.0),
                        "min_dpi": 250.0, "expected_icc": _expected_icc,
                        "failing_pages": _all_failing, "pages": _all_pages,
                        "pdfs": _results}
                _failing_issues = [str(p.get("issue") or "")
                                   for p in (print_readiness.get("failing_pages") or [])
                                   if p.get("issue")]
                if print_readiness.get("tier") != "print_ready":
                    for _issue in _failing_issues:
                        if _issue not in warnings:
                            warnings.append(_issue)
                # La Hoja solo se escribe con la entrega ya publicada y sana:
                # si qa_ok falla o falta un formato, no hay resumen que entregar.
                if (file_list and out_dir and os.path.isdir(out_dir)
                        and qa_ok and not errors and not missing_formats):
                    try:
                        from autocarta import __version__ as _app_version
                    except Exception:
                        _app_version = ""
                    _sheet_pages = [
                        "Pág. %s" % p.get("page")
                        for p in (print_readiness.get("pages") or [])]
                    if not _sheet_pages:
                        _sheet_pages = [str(r["name"]) for r in tpl_rows]
                    try:
                        delivery_sheet = write_delivery_sheet(
                            out_dir,
                            version=str(_app_version),
                            brand=(str(brand["code"]) if brand else
                                   ", ".join(brand_codes)),
                            category=str(category_code),
                            pages=_sheet_pages,
                            engine=str(engine_summary.get("engine_used") or ""),
                            icc_profile=str(icc_profile or ""),
                            files=file_list,
                            warnings=list(warnings),
                            batch_id=None,
                            excel_source=str(formats.get("excel_source") or ""),
                            print_readiness=print_readiness)
                    except Exception:
                        logger.debug("No se pudo escribir la Hoja de Entrega",
                                     exc_info=True)
                        delivery_sheet = None
            except Exception:
                logger.debug("No se pudo calcular el estado de imprenta",
                             exc_info=True)
                print_readiness = None
                delivery_sheet = None

        if not user_output and os.path.isdir(out_dir):
            try:
                out_abs = os.path.abspath(out_dir) + os.sep
                rel_files = sorted(
                    os.path.relpath(f["path"], out_dir).replace(os.sep, "/")
                    for f in file_list
                    if os.path.abspath(str(f["path"])).startswith(out_abs))
                meta = {"engine_used": engine_summary["engine_used"],
                        "engines_used": engine_summary["engines_used"],
                        "engines_by_template": engine_summary["engines_by_template"],
                        "render_engine_pref": render_pref,
                        "photoshop_exe": engine_summary["photoshop_exe"],
                        "timestamp": datetime.now().isoformat(timespec="seconds"),
                        "files": rel_files}
                meta_path = os.path.join(out_dir, "export_metadata.json")
                tmp_meta = meta_path + ".tmp"
                with open(tmp_meta, "w", encoding="utf-8") as fh:
                    json.dump(meta, fh, ensure_ascii=False, indent=2)
                os.replace(tmp_meta, meta_path)
            except OSError:
                pass
        logger.info(
            "export_formats fin: engine_used=%s render_engine_pref=%s photoshop_exe=%s "
            "archivos=%d out_dir=%s", engine_summary["engine_used"], render_pref,
            engine_summary["photoshop_exe"], len(file_list), out_dir)

        ok_final = qa_ok and not errors
        opened_folder = False
        if ok_final and chosen_output_dir and str(chosen_output_dir).strip():
            try:
                self._save_settings({"ui_state": {"last_export_dir": os.path.abspath(str(chosen_output_dir).strip())}})
            except Exception:
                pass
        if ok_final and want_open_folder:
            opened_folder = bool(self._open_dir_in_os(out_dir))
        # A2: solo con la entrega ya publicada se marcan aplicadas las ops
        # de las plantillas exportadas que Photoshop aplicó en esta corrida.
        applied_art_op_ids: list[str] = []
        if ok_final and _applied_candidate_ids:
            try:
                _conn = sqlite3.connect(self.db_path)
                _conn.row_factory = sqlite3.Row
                try:
                    _still_pending = {
                        r["op_id"] for r in _art_ops.list_pending_art_ops(
                            _conn, status="pending")}
                    _want_applied = [i for i in _applied_candidate_ids
                                     if i in _still_pending]
                    _art_ops.mark_art_ops_applied(_conn, _want_applied)
                    _conn.commit()
                    applied_art_op_ids = _want_applied
                finally:
                    _conn.close()
            except Exception:
                logger.debug("No se pudo marcar aplicadas las ops de arte",
                             exc_info=True)
                applied_art_op_ids = []
        try:
            _remaining_art_ops = self._pending_art_ops_rows()
        except Exception:
            _remaining_art_ops = [
                r for r in _pending_snapshot_rows
                if r["op_id"] not in set(applied_art_op_ids)]
        if ok_final:
            self._session_dirty = False
            self._snapshot_session_start()

        self._set_export_progress(
            False, 100,
            "Exportación completada" if ok_final
            else "Exportación finalizada con errores",
            total_tpls, total_tpls)
        return {"ok": ok_final, "out_dir": out_dir, "files": file_list,
                "qa_ok": qa_ok, "opened_folder": opened_folder,
                "demo_mode": demo_watermark,
                "error": None if ok_final else "; ".join(errors),
                "elapsed_s": round(time.perf_counter() - t0, 3),
                "errors": errors, "warnings": warnings,
                "missing_formats": missing_formats,
                "brand_codes": brand_codes,
                "missing_fonts": list(missing_fonts),
                "title_missing_fonts": list(title_missing_fonts),
                "font_fallback_forced": font_fallback_forced,
                "font_resolutions": font_resolutions,
                "text_fixes_applied": text_fixes_applied_total,
                "text_fixes_skipped": _text_fixes_skipped_total,
                "dish_removals_applied": dish_removals_applied_total,
                "applied_art_op_ids": applied_art_op_ids,
                "remaining_art_ops": _remaining_art_ops,
                "pending_art_ops": _remaining_art_ops,
                "print_readiness": print_readiness,
                "delivery_sheet": delivery_sheet,
                **engine_summary,
                "doctor": {"ok": doc.get("ok"),
                           "errors": doc.get("errors"),
                           "warnings": doc.get("warnings")}}

    _AUDIT_CACHE_MAX = 24
    _AUDIT_BIG_MASTER_BYTES = 100 * 1024 * 1024

    def _audit_cache(self):
        cache = getattr(self, "_audit_inspect_cache", None)
        if cache is None:
            cache = self._audit_inspect_cache = OrderedDict()
        lock = getattr(self, "_audit_inspect_lock", None)
        if lock is None:
            lock = self._audit_inspect_lock = threading.Lock()
        return cache

    def _audit_cache_get(self, key):
        cache = self._audit_cache()
        with self._audit_inspect_lock:
            data = cache.get(key)
            if data is not None:
                cache.move_to_end(key)  # LRU: lo recién usado se conserva
            return data

    def _audit_cache_put(self, key, data):
        cache = self._audit_cache()
        with self._audit_inspect_lock:
            cache[key] = data
            cache.move_to_end(key)
            while len(cache) > self._AUDIT_CACHE_MAX:
                cache.popitem(last=False)

    def _inspect_audit_templates(self, tpl_rows) -> dict:
        """Inspecciona los maestros del Revisor con RAM acotada.

        La caché LRU guarda 24 inspecciones (antes crecía sin límite) y un maestro
        de más de 100 MB limita el lote a 2 hilos: abrir 6 PSB/TIF de 1-2.5 GB a
        la vez terminaba en MemoryError.
        """
        from autocarta.inspector.tiff_psd_inspector import inspect_file

        inspect_by_template: dict[int, dict] = {}
        to_inspect: list[tuple[int, str, tuple[str, float]]] = []
        for trow in tpl_rows:
            fp = str(trow["file_path"] or "").strip()
            if not fp:
                continue
            cand = fp if os.path.isabs(fp) else os.path.join(self.workspace_dir, fp)
            if not os.path.isfile(cand):
                continue
            if not cand.lower().endswith((".tif", ".tiff", ".psd", ".psb")):
                continue
            try:
                ckey = (os.path.abspath(cand), os.path.getmtime(cand))
            except OSError:
                continue
            cached = self._audit_cache_get(ckey)
            if cached is not None:
                inspect_by_template[int(trow["id"])] = cached
            else:
                to_inspect.append((int(trow["id"]), cand, ckey))

        if not to_inspect:
            return inspect_by_template

        # Deduplicate identical files across templates and inspect in parallel without linked blobs.
        unique_cands: dict[tuple[str, float], str] = {}
        for _tid, cand, ckey in to_inspect:
            unique_cands.setdefault(ckey, cand)

        def _run_inspect(item):
            ckey, cand = item
            try:
                return ckey, inspect_file(cand, include_linked=False)
            except Exception:
                return ckey, None

        def _is_big(path: str) -> bool:
            try:
                return os.path.getsize(path) > self._AUDIT_BIG_MASTER_BYTES
            except OSError:
                return False

        fresh: dict[tuple[str, float], dict] = {}
        if len(unique_cands) > 1:
            from concurrent.futures import ThreadPoolExecutor
            workers = 2 if any(_is_big(p) for p in unique_cands.values()) else 6
            with ThreadPoolExecutor(max_workers=min(workers, len(unique_cands))) as pool:
                for ckey, data in pool.map(_run_inspect, unique_cands.items()):
                    if data is not None:
                        fresh[ckey] = data
                        self._audit_cache_put(ckey, data)
        else:
            for item in unique_cands.items():
                ckey, data = _run_inspect(item)
                if data is not None:
                    fresh[ckey] = data
                    self._audit_cache_put(ckey, data)

        for tid_i, _cand, ckey in to_inspect:
            data = fresh.get(ckey) or self._audit_cache_get(ckey)
            if data is not None:
                inspect_by_template[tid_i] = data
        return inspect_by_template

    @_guard
    def run_card_audit(self, brand_code: str | None = None,
                       category_code: str | None = None,
                       template_ids=None) -> dict:
        """Revisa la hoja contra las cartas antes de exportar."""
        from autocarta import card_audit

        repo = self._repo()
        try:
            brand = self._brand(repo, brand_code) if brand_code else None
            if brand is None:
                brand = repo.conn.execute(
                    "SELECT * FROM brands ORDER BY id LIMIT 1").fetchone()
            if brand is None:
                return {"ok": False, "error": "Todavía no hay ninguna marca creada."}
            variant = (self._variant(repo, brand["id"], category_code)
                       if category_code else None)
            if variant is None:
                variant = repo.conn.execute(
                    "SELECT * FROM variants WHERE brand_id=? ORDER BY id LIMIT 1",
                    (brand["id"],)).fetchone()
            if variant is None:
                return {"ok": False,
                        "error": "Esta marca todavía no tiene lista de precios."}
            if template_ids is None:
                tpl_rows = list(repo.conn.execute(
                    "SELECT id, file_path FROM templates WHERE brand_id=? ORDER BY id",
                    (brand["id"],)))
                tids = [int(r["id"]) for r in tpl_rows]
            elif isinstance(template_ids, (int, str)):
                tids = [int(template_ids)]
                tpl_rows = list(repo.conn.execute(
                    "SELECT id, file_path FROM templates WHERE id=?",
                    (tids[0],)))
            else:
                tids = [int(t) for t in template_ids]
                if tids:
                    marks = ",".join("?" for _ in tids)
                    tpl_rows = list(repo.conn.execute(
                        f"SELECT id, file_path FROM templates WHERE id IN ({marks})",
                        tuple(tids)))
                else:
                    tpl_rows = []
            brand_id = int(brand["id"])
            variant_id = int(variant["id"])
            brand_code_out = brand["code"]
            category_code_out = variant["code"]
        finally:
            repo.close()

        inspect_by_template = self._inspect_audit_templates(tpl_rows)

        result = dict(card_audit.audit_catalog_vs_cards(
            self.db_path, brand_id, variant_id, template_ids=tids,
            compiled_root=self.compiled_root,
            inspect_by_template=inspect_by_template or None) or {})
        result["brand_code"] = brand_code_out
        result["category_code"] = category_code_out
        return result

    def _resolve_brand_row(self, repo, brand_code: str | None = None):
        """Marca por codigo (mismo patron que ``run_card_audit``) o la primera."""
        brand = self._brand(repo, brand_code) if brand_code else None
        if brand is None:
            brand = repo.conn.execute(
                "SELECT * FROM brands ORDER BY id LIMIT 1").fetchone()
        return brand

    @_guard
    def list_brand_dictionary(self, brand_code: str | None = None) -> dict:
        from autocarta import card_audit

        repo = self._repo()
        try:
            brand = self._resolve_brand_row(repo, brand_code)
            if brand is None:
                return {"ok": False, "error": "Todavía no hay ninguna marca creada."}
            brand_id, code = int(brand["id"]), brand["code"]
        finally:
            repo.close()
        items = card_audit.list_brand_dictionary(self.db_path, brand_id) or []
        return {"ok": True, "brand_code": code, "items": items,
                "words": [i["word"] for i in items]}

    @_guard
    def add_brand_dictionary_word(self, brand_code: str | None, word: str) -> dict:
        from autocarta import card_audit

        repo = self._repo()
        try:
            brand = self._resolve_brand_row(repo, brand_code)
            if brand is None:
                return {"ok": False, "error": "Todavía no hay ninguna marca creada."}
            brand_id, code = int(brand["id"]), brand["code"]
        finally:
            repo.close()
        res = card_audit.add_brand_dictionary_word(
            self.db_path, brand_id, word) or {}
        if res.get("ok"):
            self._audit_cache().clear()
        return {**res, "brand_code": code}

    @_guard
    def remove_brand_dictionary_word(self, brand_code: str | None, word: str) -> dict:
        from autocarta import card_audit

        repo = self._repo()
        try:
            brand = self._resolve_brand_row(repo, brand_code)
            if brand is None:
                return {"ok": False, "error": "Todavía no hay ninguna marca creada."}
            brand_id, code = int(brand["id"]), brand["code"]
        finally:
            repo.close()
        res = card_audit.remove_brand_dictionary_word(
            self.db_path, brand_id, word) or {}
        self._audit_cache().clear()
        return {**res, "brand_code": code}

    @_guard
    def list_removable_dishes(self, brand_code: str | None = None,
                              template_ids=None) -> dict:
        """Lista los platillos que se pueden quitar de las cartas revisadas."""
        repo = self._repo()
        try:
            brand = self._brand(repo, brand_code) if brand_code else None
            if brand is None:
                brand = repo.conn.execute(
                    "SELECT * FROM brands ORDER BY id LIMIT 1").fetchone()
            if brand is None:
                return {"ok": False, "error": "Todavía no hay ninguna marca creada."}
            if template_ids is None:
                tpl_rows = list(repo.conn.execute(
                    "SELECT id, name, file_path FROM templates WHERE brand_id=? ORDER BY id",
                    (brand["id"],)))
            elif isinstance(template_ids, (int, str)):
                tpl_rows = list(repo.conn.execute(
                    "SELECT id, name, file_path FROM templates WHERE id=?",
                    (int(template_ids),)))
            else:
                tids = [int(t) for t in template_ids]
                if tids:
                    marks = ",".join("?" for _ in tids)
                    tpl_rows = list(repo.conn.execute(
                        f"SELECT id, name, file_path FROM templates WHERE id IN ({marks})",
                        tuple(tids)))
                else:
                    tpl_rows = []
            brand_code_out = brand["code"]
        finally:
            repo.close()

        inspect_by_template = self._inspect_audit_templates(tpl_rows)

        if not inspect_by_template:
            return {"ok": True, "brand_code": brand_code_out, "dishes": [],
                    "templates_inspected": 0,
                    "hint": "Importa tus cartas TIFF/PSD/PSB para poder quitar "
                            "platillos desde aquí."}

        from autocarta import dish_removal
        dishes: list[dict] = []
        for trow in tpl_rows:
            tid = int(trow["id"])
            insp = inspect_by_template.get(tid)
            if insp is None:
                continue
            try:
                dishes.extend(dish_removal.list_removable_dishes(
                    insp, template_id=tid,
                    template_name=str(trow["name"] or "")) or [])
            except Exception:
                continue
        return {"ok": True, "brand_code": brand_code_out, "dishes": dishes,
                "templates_inspected": len(inspect_by_template)}

    @_guard
    def get_export_preflight(self, template_ids, category_code: str,
                             page_slugs=None,
                             icc_profile: str = "Coated FOGRA39",
                             formats: dict | None = None) -> dict:
        """Resumen rápido de preflight (solo lectura) antes de exportar."""
        if isinstance(icc_profile, dict):
            formats, icc_profile = icc_profile, "Coated FOGRA39"
        formats = dict(formats or {})
        force_missing_fonts = bool(formats.get("force_missing_fonts", False))
        want_editable = bool(formats.get("tif_editable", False))
        if isinstance(template_ids, (int, str)):
            template_ids = [template_ids]
        tids = [int(t) for t in (template_ids or [])]
        if not tids:
            return {"ok": False, "error": "Sin plantillas seleccionadas"}

        def _nslug(value: str) -> str:
            return "".join(ch for ch in str(value or "").strip().lower() if ch.isalnum())

        wanted = {_nslug(s) for s in (page_slugs or []) if _nslug(s)} \
            if isinstance(page_slugs, (list, tuple)) and page_slugs else set()

        repo = self._repo()
        try:
            tpl_rows = [self._template_row(repo, tid) for tid in tids]
            brand_id = int(tpl_rows[0]["brand_id"])
            variant = self._variant(repo, brand_id, category_code)
            if variant is None:
                return {"ok": False, "error": "categoria inexistente: %s" % category_code}
            menus = sorted({str(r["menu_type"] or "") for r in tpl_rows if r["menu_type"]})

            pages_count = 0
            compiled_count = 0
            missing_compiled = []
            uncompiled_multipage = []
            detected_dpi = None
            used_price_fonts = []
            for trow in tpl_rows:
                tid = int(trow["id"])
                path, manifest = self._find_manifest(tid)
                if path is None or not manifest:
                    missing_compiled.append(trow["name"])
                    continue
                compiled_count += 1
                if (manifest.get("generated_by") == "autocarta.onboarding"
                        and len(manifest.get("pages") or []) > 1):
                    uncompiled_multipage.append(trow["name"])
                if detected_dpi is None:
                    raw_dpi = manifest.get("dpi")
                    if raw_dpi:
                        try:
                            detected_dpi = int(round(float(raw_dpi)))
                        except (TypeError, ValueError):
                            pass
                    if manifest.get("generated_by") in (
                        "autocarta.onboarding",
                        "autocarta.exporter.native_compositor",
                    ):
                        master = workspace.resolve_template_path(
                            trow, self._settings().get("masters_root"))
                        if master.get("exists"):
                            src_dpi = float(manifest.get("source_dpi") or 0.0)
                            detected_dpi = (int(round(src_dpi)) if src_dpi >= 250.0
                                            else 300)
                mpages = manifest.get("pages") or []
                if wanted:
                    mpages = [
                        p for p in mpages
                        if _nslug(p.get("slug")) in wanted or _nslug(p.get("name")) in wanted
                    ]
                pages_count += len(mpages)
                for mp in mpages:
                    for pl in (mp.get("price_layers") or []):
                        for sr in (pl.get("style_runs") or []):
                            fn = sr.get("font_name")
                            if fn and fn not in used_price_fonts:
                                used_price_fonts.append(fn)

            ph_tids = ",".join("?" for _ in tids)
            linked_pids = {
                int(r["product_id"])
                for r in repo.conn.execute(
                    f"SELECT DISTINCT product_id FROM blueprint_slots"
                    f" WHERE template_id IN ({ph_tids}) AND product_id IS NOT NULL",
                    tids,
                )
            }
            prod_sql = (
                "SELECT pp.product_id, pp.current_price, pp.final_price"
                " FROM product_prices pp JOIN products p ON p.id=pp.product_id"
                " WHERE pp.variant_id=? AND p.brand_id=?"
            )
            prod_params = [variant["id"], brand_id]
            if menus:
                ph_m = ",".join("?" for _ in menus)
                prod_sql += f" AND p.menu_type IN ({ph_m})"
                prod_params.extend(menus)
            price_rows = repo.conn.execute(prod_sql, prod_params).fetchall()
            total_products = len(price_rows)
            changed_prices = 0
            unlinked_products = 0
            for pr in price_rows:
                cur = _decimal(pr["current_price"])
                fin = _decimal(pr["final_price"])
                if cur is not None and fin is not None and fin != cur:
                    changed_prices += 1
                if int(pr["product_id"]) not in linked_pids:
                    unlinked_products += 1

            active_links = 0
            has_plg = repo.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_link_groups'"
            ).fetchone()
            if has_plg:
                for row in repo.conn.execute(
                    f"SELECT payload_json FROM price_link_groups WHERE template_id IN ({ph_tids})",
                    tids,
                ):
                    try:
                        pl = json.loads(row["payload_json"] or "{}")
                    except ValueError:
                        continue
                    pairs = pl.get("pairs") or []
                    if (
                        abs(float(pl.get("spacing_delta_px") or 0.0)) > 0.01
                        or any(
                            abs(float(p.get("dx_offset") or 0.0)) > 0.01
                            or abs(float(p.get("dy_offset") or 0.0)) > 0.01
                            or abs(float(p.get("price_dy_offset") or 0.0)) > 0.01
                            for p in pairs
                        )
                    ):
                        active_links += 1
        finally:
            repo.close()

        overflow_count = 0
        overflow_items = []
        blocking_overflow_items = []
        try:
            ov = self._collect_catalog_overflows(tpl_rows, category_code)
            overflow_count = int(ov.get("overflow_count") or 0)
            overflow_items = list(ov.get("items") or [])[:20]
            blocking_overflow_items = list(ov.get("blocking_items") or [])
        except Exception:
            logger.exception("No se pudieron verificar los desbordamientos tipográficos")

        photoshop_exe = None
        if want_editable:
            eng_st = self._resolve_render_engine()
            if (eng_st.get("effective_engine") == "photoshop"
                    and eng_st.get("photoshop_available")
                    and not eng_st.get("photoshop_running")):
                photoshop_exe = eng_st.get("photoshop_exe") or None
        missing_fonts = self._collect_missing_fonts(
            tpl_rows, wanted or None, photoshop_exe=photoshop_exe)
        title_missing_fonts = [
            fn for fn in self._collect_missing_text_fonts(
                tpl_rows, photoshop_exe=photoshop_exe)
            if fn not in missing_fonts
        ]
        blocking_errors = [] if force_missing_fonts else [
            "Exportación bloqueada: falta instalar la fuente '%s' en Windows "
            "(sin ella el texto puede desbordarse y cortar dígitos de precios)."
            % fn
            for fn in missing_fonts
        ]
        blocking_errors.extend(
            _overflow_block_message(item) for item in blocking_overflow_items
        )

        pf_warnings = []
        unlinked_masters = self._missing_master_rows(tpl_rows)
        if missing_compiled:
            pf_warnings.append("Sin compilar: %s" % ", ".join(missing_compiled[:3]))
        if missing_fonts:
            if force_missing_fonts:
                pf_warnings.append(
                    "Exportarás bajo tu propio riesgo sin la(s) fuente(s): %s"
                    % ", ".join(missing_fonts))
            else:
                pf_warnings.append("Fuentes sin instalar: %s" % ", ".join(missing_fonts))
        if title_missing_fonts:
            pf_warnings.append(
                "Fuente(s) de texto (no precio) sin instalar: %s "
                "(se sustituirán títulos/descripciones; los precios no se ven afectados)"
                % ", ".join(title_missing_fonts))
        if unlinked_products:
            pf_warnings.append("%d platillo(s) sin vínculo en la carta" % unlinked_products)
        if overflow_count:
            pf_warnings.append("%d posible(s) desbordamiento(s) tipográfico(s)" % overflow_count)
        if uncompiled_multipage:
            pf_warnings.append(
                "%d carta(s) multipágina en vista rápida (1 fondo compartido); compila fondos en Photoshop o exporta TIF editable para fondos individuales"
                % len(uncompiled_multipage)
            )

        return {
            "ok": True,
            "blocked": bool(blocking_errors),
            "can_export": not bool(blocking_errors),
            "blocking_errors": blocking_errors,
            "templates_count": len(tids),
            "compiled_templates": compiled_count,
            "missing_compiled_templates": missing_compiled,
            "uncompiled_multipage_count": len(uncompiled_multipage),
            "uncompiled_multipage_templates": uncompiled_multipage,
            "missing_fonts": missing_fonts,
            "title_missing_fonts": title_missing_fonts,
            "unlinked_masters": unlinked_masters,
            "has_unlinked_masters": bool(unlinked_masters),
            "can_force_missing_fonts": bool(missing_fonts),
            "force_missing_fonts": force_missing_fonts,
            "required_fonts": sorted(used_price_fonts),
            "pages_count": pages_count,
            "total_products": total_products,
            "changed_prices_count": changed_prices,
            "unlinked_products_count": unlinked_products,
            "overflow_count": overflow_count,
            "overflow_items": overflow_items,
            "blocking_overflow_count": len(blocking_overflow_items),
            "blocking_overflow_items": blocking_overflow_items,
            "active_links_groups_count": active_links,
            "icc_profile": icc_profile or "Coated FOGRA39",
            "dpi": detected_dpi or 300,
            "color_mode": "CMYK",
            "last_export_dir": (self._settings().get("ui_state") or {}).get("last_export_dir"),
            "warnings": pf_warnings,
        }

    @_guard
    def check_price_overflows(self, brand_code: str, category_code: str,
                              menu: str | None = None,
                              template_ids=None) -> dict:
        """Detecta posibles desbordamientos tipográficos (salto de dígitos o texto largo)."""
        from autocarta import overflow_check
        menu_arg = None if not menu or _norm(menu) in ("all", "todas", "todos") else menu
        tids = [int(t) for t in template_ids] if isinstance(template_ids, (list, tuple)) else None
        return overflow_check.detect_catalog_overflows(
            self.db_path, brand_code, category_code,
            menu_type=menu_arg, template_ids=tids,
            compiled_root=self.compiled_root,
        )

    # ------------------------------------------------------------------ #
    # Instantáneas con nombre (Versiones locales en snapshots/)           #
    # ------------------------------------------------------------------ #
    def _snapshots_dir(self) -> str:
        d = os.path.join(self.workspace_dir, "snapshots")
        os.makedirs(d, exist_ok=True)
        return d

    def _snapshots_index_path(self) -> str:
        return os.path.join(self._snapshots_dir(), "index.json")

    def _load_snapshots_index(self) -> list:
        path = self._snapshots_index_path()
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, list):
                    return data
            except (OSError, ValueError):
                pass
        return []

    def _save_snapshots_index(self, items: list) -> None:
        path = self._snapshots_index_path()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(items, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    @_guard
    def list_named_snapshots(self) -> dict:
        sdir = self._snapshots_dir()
        items = []
        for entry in self._load_snapshots_index():
            fpath = os.path.join(sdir, entry.get("file") or "")
            if os.path.isfile(fpath):
                items.append({**entry, "size_kb": round(os.path.getsize(fpath) / 1024.0, 1)})
        items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return {"ok": True, "count": len(items), "items": items}

    @_guard
    @_require_license
    def save_named_snapshot(self, name: str, note: str = "") -> dict:
        import uuid

        clean_name = str(name or "").strip()
        if not clean_name:
            return {"ok": False, "error": "Escribe un nombre para la versión"}
        sdir = self._snapshots_dir()
        snap_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
        fname = f"{snap_id}_{_slug(clean_name)[:40]}.sqlite"
        dest = os.path.join(sdir, fname)
        tmp = dest + ".tmp"
        src = _sqlite_readonly(self.db_path)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.replace(tmp, dest)
        self._save_project_state_companion(dest)
        entry = {
            "id": snap_id,
            "name": clean_name,
            "note": str(note or "").strip(),
            "file": fname,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "size_kb": round(os.path.getsize(dest) / 1024.0, 1),
        }
        items = self._load_snapshots_index()
        items.append(entry)
        self._save_snapshots_index(items)
        return {"ok": True, "snapshot": entry}

    @_guard
    def confirm_app_close(self, save_version_name: str | None = None,
                          discard_changes: bool = False) -> dict:
        """Cierre confirmado: guarda una versión, descarta la sesión y cierra la ventana."""
        cp = self._session_checkpoint_path
        if discard_changes:
            if cp and os.path.isfile(cp):
                self._restore_session_checkpoint(cp)
            self._session_dirty = False
        else:
            name = str(save_version_name or "").strip()
            if name:
                saved = self.save_named_snapshot(name)
                if not saved.get("ok"):
                    return saved
        if cp and os.path.isfile(cp):
            try:
                os.remove(cp)
            except OSError:
                pass
        self._allow_close = True
        win = self._get_window()
        if win is not None:
            try:
                threading.Timer(0.05, win.destroy).start()
            except Exception:
                pass
        return {"ok": True, "discarded": bool(discard_changes)}

    @_guard
    @_require_license
    def restore_named_snapshot(self, snapshot_id: str) -> dict:
        sid = str(snapshot_id or "").strip()
        items = self._load_snapshots_index()
        match = next((x for x in items if str(x.get("id")) == sid), None)
        if match is None:
            return {"ok": False, "error": "Versión no encontrada"}
        src_path = os.path.join(self._snapshots_dir(), match["file"])
        if not os.path.isfile(src_path):
            return {"ok": False, "error": "Archivo de versión faltante"}
        # Verificar integridad antes de restaurar
        chk_conn = _sqlite_readonly(src_path)
        try:
            chk = chk_conn.execute("PRAGMA integrity_check").fetchone()
            if not chk or str(chk[0]).lower() != "ok":
                return {"ok": False, "error": "La versión guardada está dañada"}
        finally:
            chk_conn.close()
        # Respaldo automático antes de sobrescribir la BD activa
        backup_path = self._backup_db("pre_restore_" + sid)
        src = _sqlite_readonly(src_path)
        dst = sqlite3.connect(self.db_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        project_state_restored = self._restore_project_state_companion(src_path)
        return {"ok": True, "restored": match, "backup_path": backup_path,
                "project_state_restored": project_state_restored}

    @_guard
    @_require_license
    def delete_named_snapshot(self, snapshot_id: str) -> dict:
        sid = str(snapshot_id or "").strip()
        items = self._load_snapshots_index()
        kept = []
        removed = None
        for entry in items:
            if str(entry.get("id")) == sid:
                removed = entry
            else:
                kept.append(entry)
        if removed is None:
            return {"ok": False, "error": "Versión no encontrada"}
        fpath = os.path.join(self._snapshots_dir(), removed.get("file") or "")
        if os.path.isfile(fpath):
            os.remove(fpath)
        companion = self._project_state_companion_path(fpath)
        if os.path.isfile(companion):
            try:
                os.remove(companion)
            except OSError:
                pass
        self._save_snapshots_index(kept)
        return {"ok": True, "deleted_id": sid}

    @_guard
    def create_variant_from_existing(self, brand_code: str, new_name: str,
                                     source_category_code: str | None = None,
                                     pct_adjust: float = 0.0,
                                     rounding_rule: str = "none") -> dict:
        """Crea una sucursal/tarifa/canal/temporada y opcionalmente clona precios con %."""
        clean_name = str(new_name or "").strip()
        if not clean_name:
            return {"ok": False, "error": "Escribe un nombre para la sucursal, canal o temporada"}
        rule_aliases = {"integer": "nearest", "entero": "nearest", "mvc": "psychological_mvc"}
        rounding_rule = rule_aliases.get(str(rounding_rule or "none").strip().lower(), str(rounding_rule or "none").strip())
        if rounding_rule not in RULES:
            return {"ok": False, "error": "Regla de redondeo desconocida: %s" % rounding_rule}
        try:
            pct_dec = Decimal(str(pct_adjust or 0))
        except (InvalidOperation, ValueError):
            return {"ok": False, "error": "Porcentaje inválido: %s" % pct_adjust}

        repo = self._repo()
        try:
            conn = repo.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                brand = self._brand(repo, brand_code)
                if brand is None:
                    conn.rollback()
                    return {"ok": False, "error": "marca inexistente: %s" % brand_code}
                existing = self._variant(repo, brand["id"], clean_name)
                if existing is not None:
                    conn.rollback()
                    return {"ok": False, "error": "Ya existe la tarifa '%s'" % clean_name}

                source_var = self._variant(repo, brand["id"], source_category_code) \
                    if source_category_code else None
                new_var_id = repo.ensure_variant(brand["id"], clean_name, clean_name)
                cloned = 0
                batch_id = None
                if source_var is not None:
                    factor = Decimal("1") + (pct_dec / Decimal("100"))
                    src_rows = conn.execute(
                        "SELECT * FROM product_prices WHERE variant_id=?",
                        (source_var["id"],),
                    ).fetchall()
                    batch_id = repo.create_batch(
                        "variant_clone",
                        f"Nueva tarifa '{clean_name}' desde '{source_var['name']}' ({pct_dec:+}%)",
                        {
                            "brand_code": brand["code"],
                            "source_variant": source_var["code"],
                            "new_variant": clean_name,
                            "pct_adjust": str(pct_dec),
                            "rounding_rule": rounding_rule,
                        },
                    )
                    for r in src_rows:
                        base_dec = _decimal(r["final_price"])
                        if base_dec is None:
                            base_dec = _decimal(r["current_price"])
                        if base_dec is None:
                            new_val = None
                        else:
                            raw_new = base_dec * factor
                            new_val = round_price(raw_new, rounding_rule)
                        new_str = None if new_val is None else _fmt_price(new_val)
                        base_str = None if base_dec is None else _fmt_price(base_dec)
                        repo.insert_price(
                            r["product_id"], new_var_id, r["price_label"],
                            current_price=base_str,
                            raw_excel_price=new_str,
                            final_price=new_str,
                            active=r["active_in_variant"],
                        )
                        cloned += 1
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return {
                "ok": True,
                "brand_code": brand["code"],
                "variant": {"id": new_var_id, "brand_id": brand["id"],
                            "code": clean_name, "name": clean_name},
                "cloned_prices": cloned,
                "pct_adjust": float(pct_dec),
                "batch_id": batch_id,
            }
        finally:
            repo.close()

    # ------------------------------------------------------------------ #
    # Ciclo de vida de cartas y marcas                                    #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _table_names(conn) -> set:
        return {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}

    @staticmethod
    def _inside_root(path, root) -> bool:
        try:
            real = os.path.normcase(os.path.realpath(str(path)))
            base = os.path.normcase(os.path.realpath(str(root)))
            return bool(real) and real != base and os.path.commonpath([real, base]) == base
        except (OSError, ValueError):
            return False

    def _fullres_cache_root(self) -> str:
        import tempfile as _tf

        return os.path.join(os.environ.get("LOCALAPPDATA") or _tf.gettempdir(),
                            "AutoCarta", "cache", "fullres_v3")

    def _compiled_dir_candidates(self, template_ids) -> list[str]:
        """Carpetas compiled/ que usan esas plantillas (manifiesto y slug)."""
        out: list[str] = []
        repo = self._read_repo()
        try:
            for tid in template_ids or []:
                row = repo.conn.execute(
                    "SELECT id, name, variant_id, metadata_json FROM templates WHERE id=?",
                    (int(tid),)).fetchone()
                if row is None:
                    continue
                try:
                    path, _man = self._find_manifest(int(tid), repo=repo, row=row)
                except Exception:
                    path = None
                if path:
                    out.append(os.path.dirname(path))
                out.append(os.path.join(self.compiled_root, _slug(row["name"])))
        except Exception:
            logger.debug("No se pudieron reunir carpetas compiladas candidatas", exc_info=True)
        finally:
            repo.close()
        return out

    def _referenced_compiled_dirs(self) -> set[str]:
        """Carpetas compiled/ que alguna plantilla de la BD sigue usando."""
        refs: set[str] = set()
        repo = self._read_repo()
        try:
            rows = [dict(r) for r in repo.conn.execute(
                "SELECT id, name, variant_id, metadata_json FROM templates")]
        finally:
            repo.close()
        for row in rows:
            try:
                meta = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            raw = str((meta or {}).get("compiled_manifest") or "").strip() \
                if isinstance(meta, dict) else ""
            if raw:
                base = raw if os.path.isabs(raw) else os.path.join(self.compiled_root, raw)
                refs.add(os.path.normcase(os.path.realpath(
                    os.path.dirname(os.path.abspath(base)))))
            try:
                path, _man = self._find_manifest(int(row["id"]), row=row)
            except Exception:
                path = None
            if path:
                refs.add(os.path.normcase(os.path.realpath(os.path.dirname(path))))
            refs.add(os.path.normcase(os.path.realpath(
                os.path.join(self.compiled_root, _slug(row["name"])))))
        return refs

    def _delete_orphan_compiled_dirs(self, candidates) -> int:
        """Borra solo carpetas candidatas que ya nadie referencia (nunca las activas)."""
        import shutil as _shutil

        if not candidates:
            return 0
        try:
            referenced = self._referenced_compiled_dirs()
        except Exception:
            logger.debug("No se pudo verificar qué compiled/ siguen activos", exc_info=True)
            return 0
        removed = 0
        for candidate in candidates:
            if not candidate or not os.path.isdir(candidate):
                continue
            if not self._inside_root(candidate, self.compiled_root):
                continue
            real = os.path.normcase(os.path.realpath(candidate))
            if real in referenced or any(ref.startswith(real + os.sep) for ref in referenced):
                continue
            _shutil.rmtree(candidate, ignore_errors=True)
            if not os.path.isdir(candidate):
                removed += 1
        return removed

    def _orphan_compiled_dirs(self) -> list[str]:
        """Subcarpetas de compiled/ sin plantilla que las use (respeta carpetas padre)."""
        root = self.compiled_root
        if not os.path.isdir(root):
            return []
        referenced = self._referenced_compiled_dirs()
        orphans = []
        for name in sorted(os.listdir(root)):
            path = os.path.join(root, name)
            if not os.path.isdir(path) or not self._inside_root(path, root):
                continue
            real = os.path.normcase(os.path.realpath(path))
            if real in referenced or any(ref.startswith(real + os.sep) for ref in referenced):
                continue
            orphans.append(path)
        return orphans

    @_guard
    def get_cache_stats(self) -> dict:
        """Tamaño de lo que se puede liberar sin tocar cartas activas."""
        orphan_dirs = self._orphan_compiled_dirs()
        orphan_bytes = sum(_dir_size_bytes(path) for path in orphan_dirs)
        cache_root = self._fullres_cache_root()
        fullres_dirs = []
        if os.path.isdir(cache_root):
            fullres_dirs = [os.path.join(cache_root, name)
                            for name in sorted(os.listdir(cache_root))
                            if os.path.isdir(os.path.join(cache_root, name))]
        fullres_bytes = sum(_dir_size_bytes(path) for path in fullres_dirs)
        mb = lambda value: round(value / (1024.0 * 1024.0), 2)
        total = orphan_bytes + fullres_bytes
        return {"ok": True,
                "orphan_compiled_count": len(orphan_dirs),
                "orphan_compiled_bytes": orphan_bytes,
                "orphan_compiled_mb": mb(orphan_bytes),
                "fullres_cache_count": len(fullres_dirs),
                "fullres_cache_bytes": fullres_bytes,
                "fullres_cache_mb": mb(fullres_bytes),
                "total_reclaimable_bytes": total,
                "total_reclaimable_mb": mb(total)}

    @_guard
    @_require_license
    def cleanup_caches(self) -> dict:
        """Libera compiled/ huérfanos y la caché fullres_v3; jamás cartas activas."""
        import shutil as _shutil

        removed_compiled = freed = 0
        for path in self._orphan_compiled_dirs():
            size = _dir_size_bytes(path)
            _shutil.rmtree(path, ignore_errors=True)
            if not os.path.isdir(path):
                removed_compiled += 1
                freed += size
        removed_fullres = 0
        cache_root = self._fullres_cache_root()
        if os.path.isdir(cache_root):
            for name in sorted(os.listdir(cache_root)):
                path = os.path.join(cache_root, name)
                if not os.path.isdir(path):
                    continue
                size = _dir_size_bytes(path)
                _shutil.rmtree(path, ignore_errors=True)
                if not os.path.isdir(path):
                    removed_fullres += 1
                    freed += size
        return {"ok": True, "removed_compiled_dirs": removed_compiled,
                "removed_fullres_dirs": removed_fullres, "freed_bytes": freed,
                "freed_mb": round(freed / (1024.0 * 1024.0), 2)}

    def _delete_template_rows(self, conn, template_id: int, remove_orphaned_products: bool = True) -> tuple[int, int, str] | None:
        row = conn.execute("SELECT id, name, brand_id, menu_type FROM templates WHERE id=?",
                           (template_id,)).fetchone()
        if row is None:
            return None
        template_name = row["name"]
        tables = self._table_names(conn)
        if "price_link_groups" in tables:
            conn.execute("DELETE FROM price_link_groups WHERE template_id=?",
                         (template_id,))
        if "export_records" in tables:
            conn.execute("DELETE FROM export_records WHERE template_id=?",
                         (template_id,))
        if "portion_edits" in tables:
            conn.execute("DELETE FROM portion_edits WHERE template_id=?",
                         (template_id,))
        product_ids = [int(r[0]) for r in conn.execute(
            "SELECT DISTINCT product_id FROM blueprint_slots"
            " WHERE template_id=? AND product_id IS NOT NULL", (template_id,))]
        exclusive = [pid for pid in product_ids if not conn.execute(
            "SELECT 1 FROM blueprint_slots WHERE product_id=? AND template_id!=?"
            " LIMIT 1", (pid, template_id)).fetchone()]
        deleted_slots = conn.execute(
            "DELETE FROM blueprint_slots WHERE template_id=?",
            (template_id,)).rowcount
        conn.execute("DELETE FROM templates WHERE id=?", (template_id,))
        if remove_orphaned_products and not exclusive:
            rem_same = conn.execute(
                "SELECT 1 FROM templates WHERE brand_id=? AND menu_type=? LIMIT 1",
                (row["brand_id"], row["menu_type"]),
            ).fetchone()
            if not rem_same:
                exclusive = [int(r[0]) for r in conn.execute(
                    "SELECT p.id FROM products p"
                    " WHERE p.brand_id=? AND p.menu_type=?"
                    " AND NOT EXISTS (SELECT 1 FROM blueprint_slots bs WHERE bs.product_id=p.id)",
                    (row["brand_id"], row["menu_type"]),
                )]
        deleted_products = 0
        if remove_orphaned_products:
            for product_id in exclusive:
                conn.execute(
                    "DELETE FROM price_history WHERE product_price_id IN"
                    " (SELECT id FROM product_prices WHERE product_id=?)",
                    (product_id,))
                conn.execute("DELETE FROM price_bindings WHERE product_id=?",
                             (product_id,))
                conn.execute("DELETE FROM product_prices WHERE product_id=?",
                             (product_id,))
                conn.execute("DELETE FROM products WHERE id=?", (product_id,))
                deleted_products += 1
        return int(deleted_slots), deleted_products, template_name

    def _delete_brand_rows(self, conn, brand_id: int) -> None:
        tables = self._table_names(conn)
        template_ids = [int(r[0]) for r in conn.execute(
            "SELECT id FROM templates WHERE brand_id=?", (brand_id,))]
        if template_ids:
            marks = ",".join("?" for _ in template_ids)
            if "price_link_groups" in tables:
                conn.execute("DELETE FROM price_link_groups WHERE template_id"
                             " IN (%s)" % marks, template_ids)
            if "export_records" in tables:
                conn.execute("DELETE FROM export_records WHERE template_id"
                             " IN (%s)" % marks, template_ids)
            if "portion_edits" in tables:
                conn.execute("DELETE FROM portion_edits WHERE template_id"
                             " IN (%s)" % marks, template_ids)
            conn.execute("DELETE FROM blueprint_slots WHERE template_id"
                         " IN (%s)" % marks, template_ids)
            conn.execute("DELETE FROM price_bindings WHERE template_id"
                         " IN (%s)" % marks, template_ids)
            conn.execute("DELETE FROM templates WHERE id IN (%s)" % marks,
                         template_ids)
        conn.execute(
            "DELETE FROM price_history WHERE product_price_id IN"
            " (SELECT pp.id FROM product_prices pp JOIN products p"
            "  ON p.id=pp.product_id WHERE p.brand_id=?)", (brand_id,))
        conn.execute("DELETE FROM product_prices WHERE product_id IN"
                     " (SELECT id FROM products WHERE brand_id=?)", (brand_id,))
        conn.execute("DELETE FROM products WHERE brand_id=?", (brand_id,))
        conn.execute(
            "DELETE FROM menus WHERE variant_id IN"
            " (SELECT id FROM variants WHERE brand_id=?)", (brand_id,))
        conn.execute("DELETE FROM variants WHERE brand_id=?", (brand_id,))
        conn.execute("DELETE FROM brands WHERE id=?", (brand_id,))

    def _sync_checkpoint_deletion(self, *, brand_id: int | None = None,
                                  template_id: int | None = None,
                                  remove_orphaned_products: bool = True) -> None:
        """Asegura que una eliminación explícita nunca resucite al descartar sesión."""
        if not self._session_dirty:
            self._snapshot_session_start()
            return
        cp = self._session_checkpoint_path
        if not cp or not os.path.isfile(cp):
            return
        conn = None
        try:
            conn = sqlite3.connect(cp)
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            if brand_id is not None:
                self._delete_brand_rows(conn, int(brand_id))
            elif template_id is not None:
                self._delete_template_rows(conn, int(template_id), remove_orphaned_products)
            conn.commit()
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
        finally:
            if conn is not None:
                conn.close()

    @_guard
    @_require_license
    def delete_template(self, template_id: int, remove_orphaned_products: bool = True) -> dict:
        """Elimina una carta y, opcionalmente, sus platillos huerfanos."""
        template_id = int(template_id)
        backup_path = self._backup_db("pre_delete_template")
        # Reunir antes de borrar: después ya no hay fila de la plantilla.
        compiled_candidates = self._compiled_dir_candidates([template_id])
        repo = self._repo()
        try:
            conn = repo.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                deleted = self._delete_template_rows(conn, template_id, remove_orphaned_products)
                if deleted is None:
                    conn.rollback()
                    return {"ok": False, "error": "plantilla inexistente: %s" % template_id}
                deleted_slots, deleted_products, template_name = deleted
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            self._sync_checkpoint_deletion(
                template_id=template_id,
                remove_orphaned_products=remove_orphaned_products,
            )
            try:
                self._delete_orphan_compiled_dirs(compiled_candidates)
            except Exception:
                logger.debug("No se pudieron limpiar carpetas compiladas huérfanas",
                             exc_info=True)
            return {"ok": True, "deleted_template_id": template_id,
                    "template_name": template_name,
                    "deleted_slots": int(deleted_slots),
                    "deleted_products": deleted_products,
                    "backup_path": backup_path}
        finally:
            repo.close()

    @_guard
    @_require_license
    def delete_brand(self, brand_code: str) -> dict:
        """Elimina una marca completa (cartas, precios, platillos y variantes)."""
        backup_path = self._backup_db("pre_delete_brand")
        compiled_candidates: list[str] = []
        try:
            _prepo = self._read_repo()
            try:
                _pbrand = self._brand(_prepo, brand_code)
                _ptids = [int(r["id"]) for r in _prepo.conn.execute(
                    "SELECT id FROM templates WHERE brand_id=?",
                    (_pbrand["id"],))] if _pbrand is not None else []
            finally:
                _prepo.close()
            compiled_candidates = self._compiled_dir_candidates(_ptids)
        except Exception:
            logger.debug("No se pudieron reunir carpetas de la marca a borrar",
                         exc_info=True)
        repo = self._repo()
        try:
            conn = repo.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                brand = self._brand(repo, brand_code)
                if brand is None:
                    conn.rollback()
                    return {"ok": False, "error": "marca inexistente: %s" % brand_code}
                brand_id = int(brand["id"])
                code = brand["code"]
                self._delete_brand_rows(conn, brand_id)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            self._sync_checkpoint_deletion(brand_id=brand_id)
            try:
                self._delete_orphan_compiled_dirs(compiled_candidates)
            except Exception:
                logger.debug("No se pudieron limpiar carpetas compiladas huérfanas",
                             exc_info=True)
            # Quitar marca eliminada de la lista local de proyectos recientes
            try:
                existing = self._settings().get("recent_projects")
                if isinstance(existing, list):
                    pruned = [r for r in existing if isinstance(r, dict)
                              and _norm(r.get("brand_code")) != _norm(code)]
                    if len(pruned) != len(existing):
                        self._save_settings({"recent_projects": pruned})
            except Exception:
                pass
            return {"ok": True, "deleted_brand_code": code,
                    "backup_path": backup_path}
        finally:
            repo.close()

    # ------------------------------------------------------------------ #
    # Diagnostico / respaldo / pickers                                    #
    # ------------------------------------------------------------------ #
    @_guard
    def run_doctor(self) -> dict:
        report = doctor.run_doctor(self.workspace_dir, db_path=self.db_path)
        return {"ok": True, **report}

    @_guard
    def rebind_masters_folder(self, folder_path: str) -> dict:
        return {"ok": True, **workspace.rebind_masters_folder(
            self.db_path, folder_path, self.workspace_dir)}

    @_guard
    def relink_template_masters(self, folder_path: str, brand_id=None,
                                template_ids=None) -> dict:
        """Revincula maestros por nombre exacto (y único) desde una carpeta local."""
        root = os.path.abspath(str(folder_path or "").strip())
        if not root or not os.path.isdir(root):
            return {"ok": False, "error": "Carpeta no encontrada"}
        if isinstance(template_ids, (int, str)):
            template_ids = [template_ids]
        try:
            tids = [int(t) for t in (template_ids or [])]
        except (TypeError, ValueError):
            tids = []

        skip_dirs = {".git", "__pycache__", "node_modules", "exports",
                     "compiled", "backups"}
        by_name: dict[str, list[str]] = {}
        by_stem: dict[str, list[str]] = {}
        for base, dirs, names in os.walk(root):
            dirs[:] = sorted(d for d in dirs
                             if d.lower() not in skip_dirs and not d.startswith("."))
            for name in sorted(names):
                if (name.startswith((".", "~$"))
                        or os.path.splitext(name)[1].lower() not in _MASTER_FILE_EXTS):
                    continue
                full = os.path.join(base, name)
                by_name.setdefault(name.casefold(), []).append(full)
                stem_key = _master_stem_key(name)
                if stem_key:
                    by_stem.setdefault(stem_key, []).append(full)

        repo = self._repo()
        try:
            where, params = [], []
            if brand_id not in (None, ""):
                try:
                    bid = int(brand_id)
                except (TypeError, ValueError):
                    brand = repo.conn.execute(
                        "SELECT id FROM brands WHERE lower(code)=lower(?)",
                        (str(brand_id),)).fetchone()
                    bid = int(brand["id"]) if brand else -1
                where.append("brand_id=?")
                params.append(bid)
            if tids:
                where.append("id IN (%s)" % ",".join("?" for _ in tids))
                params.extend(tids)
            sql = ("SELECT * FROM templates"
                   + (" WHERE " + " AND ".join(where) if where else "")
                   + " ORDER BY id")
            rows = repo.conn.execute(sql, params).fetchall()

            linked, still_missing = [], []
            for row in self._missing_master_rows(rows):
                targets = [row["file_name"],
                           os.path.basename(str(row["file_name"] or "")),
                           row["name"]]
                candidates: list[str] = []
                for target in targets:
                    for key in (str(target or "").casefold(),
                                os.path.basename(str(target or "")).casefold()):
                        candidates = by_name.get(key) or []
                        if candidates:
                            break
                    if candidates:
                        break
                if not candidates:
                    candidates = by_stem.get(
                        _master_stem_key(row["file_name"] or row["name"])) or []
                # Nunca vincular a ciegas: solo si hay exactamente un archivo.
                if len(candidates) == 1:
                    full = os.path.abspath(candidates[0])
                    repo.conn.execute(
                        "UPDATE templates SET file_path=? WHERE id=?",
                        (full, int(row["template_id"])))
                    linked.append({"template_id": row["template_id"],
                                   "name": row["name"], "file_path": full})
                else:
                    still_missing.append({
                        "template_id": row["template_id"],
                        "name": row["name"],
                        "expected": row["file_name"] or row["name"],
                    })
            repo.conn.commit()
        finally:
            repo.close()
        return {"ok": True, "linked": linked, "still_missing": still_missing,
                "linked_count": len(linked), "missing_count": len(still_missing)}

    @_guard
    def pick_photoshop_exe(self) -> dict:
        return self._dialog(
            "file",
            file_types=("Adobe Photoshop (Photoshop.exe)", "Ejecutable (*.exe)"),
            allow_multiple=False,
        )

    @_guard
    def set_photoshop_exe(self, exe_path: str) -> dict:
        cand = os.path.abspath(str(exe_path or "").strip().strip('"'))
        if not cand or not os.path.isfile(cand) or not cand.lower().endswith(".exe"):
            return {"ok": False, "error": "Selecciona un archivo Photoshop.exe válido."}
        self._save_settings({"photoshop_exe": cand})
        from autocarta.engines import photoshop_bridge as _pb
        _pb.set_configured_photoshop_exe(cand)
        return {"ok": True, "photoshop_exe": cand,
                "render_engine": self._resolve_render_engine()}

    @_guard
    def export_diagnostic_zip(self) -> dict:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = os.path.join(self.workspace_dir, "backups",
                           "diagnostico_%s.zip" % stamp)
        result = doctor.export_diagnostic_zip(self.workspace_dir, out, db_path=self.db_path)
        return {"ok": True, "zip": result["zip"], "entries": result["entries"]}

    @_guard
    @_require_license
    def backup_workspace_zip(self) -> dict:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = os.path.join(self.workspace_dir, "backups",
                           "workspace_%s.zip" % stamp)
        result = workspace.backup_workspace_zip(self.workspace_dir, out)
        return {"ok": True, **result}

    def _dialog(self, kind: str, file_types=None, allow_multiple: bool = False,
                directory: str | None = None, save_filename: str | None = None):
        win = self._get_window()
        if win is None:
            return {"ok": False, "error": "No hay una ventana disponible para elegir archivos. Abre AutoCarta en su ventana normal e inténtalo de nuevo."}
        try:
            import webview
        except ImportError:
            return {"ok": False, "error": "No se pudo abrir el selector de archivos. Reinicia AutoCarta e inténtalo de nuevo."}
        dir_arg = str(directory) if directory and os.path.isdir(str(directory)) else ""
        if kind == "folder":
            dialog = getattr(webview, "FOLDER_DIALOG", None)
            if dialog is None:
                dialog = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
            if dialog is None:
                return {"ok": False, "error": "Este equipo no permite elegir carpetas desde AutoCarta. Escribe la ruta manualmente e inténtalo de nuevo."}
            kwargs = {"directory": dir_arg} if dir_arg else {}
        else:
            is_save = kind == "save_file"
            dialog = getattr(webview, "SAVE_DIALOG" if is_save else "OPEN_DIALOG", None)
            if dialog is None:
                dialog = getattr(getattr(webview, "FileDialog", None),
                                 "SAVE" if is_save else "OPEN", None)
            if dialog is None:
                return {"ok": False, "error": "Este equipo no permite elegir archivos desde AutoCarta. Reinicia AutoCarta e inténtalo de nuevo."}
            if is_save:
                kwargs = {
                    "save_filename": str(save_filename or "proyecto.autocarta"),
                    "file_types": file_types or ("Proyecto AutoCarta (*.autocarta)",),
                }
            else:
                kwargs = {
                    "allow_multiple": bool(allow_multiple),
                    "file_types": file_types
                    or ("Excel (*.xlsx;*.xls)", "Todos los archivos (*.*)"),
                }
            if dir_arg:
                kwargs["directory"] = dir_arg
        lock = getattr(self, "_dialog_lock", None)
        if lock is None:
            lock = self._dialog_lock = threading.Lock()
        with lock:
            try:
                win.show()
            except Exception:
                pass
            result = win.create_file_dialog(dialog, **kwargs)
        if not result:
            return {"ok": False, "error": "Selección cancelada."}
        if isinstance(result, (list, tuple)):
            paths = [str(p) for p in result if p]
        else:
            paths = [str(result)]
        if not paths:
            return {"ok": False, "error": "Selección cancelada."}
        return {"ok": True, "path": paths[0], "paths": paths}

    @staticmethod
    def _open_dir_in_os(path: str) -> bool:
        target = os.path.abspath(str(path or ""))
        if not target or not os.path.isdir(target):
            return False
        try:
            if sys.platform == "win32":
                os.startfile(target)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", target])
            else:
                import subprocess
                subprocess.Popen(["xdg-open", target])
            return True
        except Exception:
            return False

    @_guard
    def open_folder(self, path: str) -> dict:
        target = os.path.abspath(str(path or ""))
        if not target or not os.path.isdir(target):
            return {"ok": False, "error": "Carpeta no encontrada"}
        opened = self._open_dir_in_os(target)
        return {"ok": opened, "path": target,
                "error": None if opened else "No se pudo abrir la carpeta"}

    @_guard
    def pick_folder(self, directory: str | None = None) -> dict:
        start_dir = directory or (self._settings().get("ui_state") or {}).get("last_export_dir")
        return self._dialog("folder", directory=start_dir)

    @_guard
    def pick_project_folder(self, directory: str | None = None) -> dict:
        return self.pick_folder(directory=directory)

    @_guard
    def pick_masters_folder(self, directory: str | None = None) -> dict:
        start_dir = (directory or self._settings().get("masters_root")
                     or (self._settings().get("ui_state") or {}).get("last_export_dir"))
        res = self._dialog("folder", directory=start_dir)
        if not res.get("ok") or not res.get("path"):
            return {"ok": False, "cancelled": True}
        return {"ok": True, "path": res["path"]}

    @_guard
    def scan_project_folder(self, folder_path: str) -> dict:
        root = os.path.abspath(str(folder_path or ""))
        if not root or not os.path.isdir(root):
            return {"ok": False, "error": "Carpeta no encontrada"}
        design_exts = (".psd", ".psb", ".tif", ".tiff", ".ai")
        designs, xlsx, variants, skipped_folders = [], [], [], []
        for base, dirs, names in os.walk(root):
            # La raíz elegida se escanea siempre (aunque se llame "obsoletos");
            # solo se podan sus subcarpetas de salida/archivo.
            kept = []
            for name in sorted(dirs):
                full_dir = os.path.join(base, name)
                if not _is_output_dir(name):
                    kept.append(name)
                    continue
                if (not name.startswith(".") and _norm(name) not in _SILENT_SCAN_DIRS
                        and _folder_has_designs(full_dir)):
                    rel_dir = os.path.relpath(full_dir, root)
                    if rel_dir not in skipped_folders:
                        skipped_folders.append(rel_dir)
            dirs[:] = kept
            for name in sorted(names):
                low = name.lower()
                if (low.startswith("~$") or low.startswith(".")
                        or low.endswith((".crdownload", ".tmp"))
                        or _SKIP_SCAN_FILE_RE.search(name)):
                    continue
                full = os.path.join(base, name)
                rel = os.path.relpath(full, root)
                if low.endswith(design_exts):
                    menu_type = None
                    parents = os.path.dirname(rel).split(os.sep)
                    for parent in reversed([p for p in parents if p]):
                        menu_type = _infer_menu_type_from_text(parent)
                        if menu_type:
                            break
                    if not menu_type:
                        menu_type = _infer_menu_type_from_text(os.path.splitext(name)[0])
                    variant_name = _variant_from_rel(rel)
                    if variant_name and variant_name not in variants:
                        variants.append(variant_name)
                    designs.append({
                        "file_path": full, "file_name": name, "rel_path": rel,
                        "menu_type": menu_type or "general",
                        "variant_name": variant_name,
                        "size_mb": round(os.path.getsize(full) / (1024.0 * 1024.0), 2),
                    })
                elif low.endswith(".xlsx") and not low.startswith("resumen_cambios"):
                    variant_name = _variant_from_rel(rel)
                    if variant_name and variant_name not in variants:
                        variants.append(variant_name)
                    xlsx.append({"file_path": full, "file_name": name, "rel_path": rel,
                                 "variant_name": variant_name})
        return {"ok": True, "root": root,
                "suggested_brand": os.path.basename(root.rstrip("\\/")),
                "designs": designs, "xlsx": xlsx, "variants": variants,
                "skipped_folders": skipped_folders,
                "skipped_count": len(skipped_folders)}

    @_guard
    def pick_excel_for_sync(self, brand_code: str | None = None,
                            variant_name: str | None = None) -> dict:
        """Elige un Excel y devuelve sus hojas listas para sincronizar."""
        res = self._dialog("file", file_types=(
            "Excel (*.xlsx;*.xlsm)", "Todos los archivos (*.*)"))
        if not res.get("ok") or not res.get("path"):
            return {"ok": False, "cancelled": True}
        return self.inspect_excel_sync_sheets(
            res["path"], brand_code=brand_code, variant_name=variant_name)

    @_guard
    def inspect_excel_sync_sheets(self, xlsx_path: str,
                                  brand_code: str | None = None,
                                  variant_name: str | None = None) -> dict:
        """Describe las hojas del Excel usando la marca/variante activas."""
        from autocarta import excel_sync

        if not brand_code or not variant_name:
            ui = self._settings().get("ui_state") or {}
            brand_code = brand_code or ui.get("brand_code")
            variant_name = variant_name or ui.get("category_code")
        code_out, name_out = str(brand_code or ""), str(variant_name or "")
        try:
            code_out, resolved = self._sync_target(brand_code, variant_name)[2:]
            name_out = resolved or name_out
        except ValueError:
            pass
        return excel_sync.inspect_excel_sheets(
            str(xlsx_path), brand_code=code_out, active_variant=name_out)

    @_guard
    def preview_excel_sync(self, xlsx_path: str, selected_sheets: list | None = None,
                           brand_code: str | None = None,
                           variant_id: int | None = None) -> dict:
        """Cruza el Excel contra el catálogo de la variante sin modificar nada."""
        from autocarta import excel_sync

        brand_id, vid, _code, _name = self._sync_target(brand_code, variant_id)
        return excel_sync.diff_excel_vs_catalog(
            str(xlsx_path), self.db_path, brand_id, vid,
            selected_sheets=selected_sheets)

    @_guard
    def apply_excel_sync(self, decisions: dict, brand_code: str | None = None,
                         variant_id: int | None = None,
                         ambiguous_resolutions=None,
                         confirm_outliers=None) -> dict:
        """Aplica quitar/agregar/precio en una sola transacción."""
        from autocarta import excel_sync

        brand_id, vid, _code, _name = self._sync_target(brand_code, variant_id)
        payload = dict(decisions) if isinstance(decisions, dict) else {}
        # Aceptar también como kwargs (o dentro de decisions): excel_sync los
        # consume y reporta lo rechazado; aquí solo se propagan sin recortar.
        if ambiguous_resolutions is not None:
            payload["ambiguous_resolutions"] = ambiguous_resolutions
        if confirm_outliers is not None:
            payload["confirm_outliers"] = confirm_outliers
        res = excel_sync.apply_excel_sync_decisions(
            self.db_path, brand_id, vid, payload) or {}
        if res.get("ok"):
            _summary = res.get("summary") or {}
            if (_summary.get("removed") or _summary.get("added")
                    or _summary.get("prices_updated")
                    or res.get("pending_art_ops")):
                self._mark_dirty("excel_sync")
        return {
            "ok": bool(res.get("ok")),
            "error": res.get("error"),
            "summary": res.get("summary") or {},
            # Ola 2A/2B: lo rechazado por extremo/ambiguo llega intacto a UI.
            "rejected_outliers": res.get("rejected_outliers") or [],
            "outliers_rejected_count": res.get(
                "outliers_rejected_count",
                len(res.get("rejected_outliers") or [])),
            "rejected_ambiguous_resolutions": res.get(
                "rejected_ambiguous_resolutions") or [],
            "sheet_meta": res.get("sheet_meta") or {},
            "ambiguous_matches": res.get("ambiguous_matches") or [],
            "excluded_no_price_count": res.get("excluded_no_price_count", 0),
            "dish_removals": res.get("dish_removals") or [],
            "text_fixes": res.get("text_fixes") or [],
            "art_dish_removals": res.get("art_dish_removals")
            or res.get("dish_removals") or [],
            "art_text_fixes": res.get("art_text_fixes")
            or res.get("text_fixes") or [],
            "pending_art_ops": res.get("pending_art_ops") or [],
        }

    @_guard
    def get_pending_art_ops(self, brand_code: str | None = None,
                            template_ids=None) -> dict:
        """Cola duradera de arte pendiente (fuente de verdad para el Revisor)."""
        brand_id = None
        if brand_code:
            repo = self._repo()
            try:
                brand = self._brand(repo, brand_code)
                brand_id = int(brand["id"]) if brand else None
            finally:
                repo.close()
        tids = None
        if template_ids:
            tids = [int(t) for t in template_ids if str(t).strip() != ""]
        rows = self._pending_art_ops_rows(brand_id=brand_id, template_ids=tids)
        return {
            "ok": True,
            "ops": rows,
            "pending_art_ops": rows,
            "text_fixes": [r["payload"] for r in rows
                           if r["op_type"] == "text_fix"],
            "dish_removals": [r["payload"] for r in rows
                              if r["op_type"] == "dish_removal"],
        }

    @_guard
    def replace_pending_art_ops(self, text_fixes=None, dish_removals=None,
                                brand_code: str | None = None) -> dict:
        """Persiste la aprobación manual del Revisor como cola duradera."""
        from autocarta.db import art_ops

        repo = self._repo()
        try:
            conn = repo.conn
            tpl_meta = {}
            for r in conn.execute(
                    "SELECT id, brand_id, variant_id FROM templates"):
                tpl_meta[int(r["id"])] = (r["brand_id"], r["variant_id"])
            brand_id = None
            if brand_code:
                brand = self._brand(repo, brand_code)
                brand_id = int(brand["id"]) if brand else None
            ops = []
            for op_type, items in (("text_fix", text_fixes),
                                   ("dish_removal", dish_removals)):
                for item in items or []:
                    if not isinstance(item, dict):
                        continue
                    try:
                        tid = int(item.get("template_id"))
                    except (TypeError, ValueError):
                        tid = None
                    meta = tpl_meta.get(tid) if tid is not None else None
                    ops.append({
                        "op_type": op_type, "payload": dict(item),
                        "template_id": tid,
                        "brand_id": brand_id or (meta[0] if meta else None),
                        "variant_id": meta[1] if meta else None,
                    })
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = art_ops.replace_pending_art_ops(conn, ops)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            repo.close()
        self._mark_dirty("replace_pending_art_ops")
        return {
            "ok": True,
            "ops": rows,
            "pending_art_ops": rows,
            "text_fixes": [r["payload"] for r in rows
                           if r["op_type"] == "text_fix"],
            "dish_removals": [r["payload"] for r in rows
                              if r["op_type"] == "dish_removal"],
        }

    @_guard
    def pick_excel_file(self) -> dict:
        return self._dialog("file", file_types=("Excel (*.xlsx;*.xls)", "Todos los archivos (*.*)"))

    @_guard
    def pick_project_file(self) -> dict:
        return self._dialog("file", file_types=(
            "Proyecto AutoCarta (*.autocarta)", "Todos los archivos (*.*)"))

    @_guard
    def pick_save_project_file(self, suggested_name: str = "proyecto.autocarta") -> dict:
        return self._dialog("save_file", save_filename=suggested_name,
                            file_types=("Proyecto AutoCarta (*.autocarta)",))

    @_guard
    def pick_save_export_file(self, suggested_name: str = "export",
                              file_type: str = "jpg") -> dict:
        """Diálogo nativo Guardar como… para una exportación de un solo archivo."""
        kind = str(file_type or "jpg").strip().lower()
        if kind == "tiff":
            kind = "tif"
        if kind not in ("jpg", "pdf", "tif"):
            kind = "jpg"
        filters = {
            "jpg": ("Imagen JPG (*.jpg;*.jpeg)",),
            "pdf": ("PDF de imprenta (*.pdf)",),
            "tif": ("TIFF editable (*.tif;*.tiff)",),
        }[kind]
        name = _sanitize_filename(suggested_name, "carta")
        ext = os.path.splitext(name)[1].lower()
        if ext not in (".jpg", ".jpeg", ".pdf", ".tif", ".tiff"):
            name += "." + kind
        res = self._dialog(
            "save_file", save_filename=name, file_types=filters,
            directory=(self._settings().get("ui_state") or {}).get("last_export_dir"))
        if not res.get("ok"):
            return {"ok": False, "error": "cancelado"}
        return {"ok": True, "path": res.get("path")}

    @_guard
    @_require_license
    def export_project_file(self, brand_code: str, dest_path: str | None = None) -> dict:
        """Exporta una marca a un ``.autocarta`` portable (por defecto en exports/)."""
        if not str(dest_path or "").strip():
            dest_path = os.path.join(self.exports_root, "%s.autocarta" % _slug(brand_code))
        return project_archive.export_project_archive(
            self.db_path, self.compiled_root, str(brand_code), str(dest_path))

    @_guard
    @_require_license
    def import_project_file(self, archive_path: str) -> dict:
        """Importa un ``.autocarta`` y lo coloca primero en proyectos recientes."""
        result = project_archive.import_project_archive(
            self.db_path, self.compiled_root, str(archive_path))
        if result.get("ok"):
            try:
                repo = self._repo()
                try:
                    brand = repo.conn.execute(
                        "SELECT id FROM brands WHERE lower(code)=lower(?)",
                        (str(result.get("brand_code") or ""),)).fetchone()
                    rows = (repo.conn.execute(
                        "SELECT * FROM templates WHERE brand_id=? ORDER BY id",
                        (int(brand["id"]),)).fetchall() if brand else [])
                finally:
                    repo.close()
                result["unlinked_masters"] = self._missing_master_rows(rows)
            except Exception:
                logger.exception("No se pudieron listar los maestros sin vincular")
                result.setdefault("unlinked_masters", [])
            try:
                saved = self._settings().get("recent_projects")
                recents = [r for r in saved if isinstance(r, dict)] \
                    if isinstance(saved, list) else []
                key = _norm(result.get("brand_code"))
                entry = {
                    "brand_code": result["brand_code"],
                    "opened_at": datetime.now().isoformat(timespec="seconds"),
                    "name": result.get("brand_name"),
                    "menu": None, "category_code": None, "page_slug": None,
                }
                recents = [entry] + [r for r in recents
                                     if _norm(r.get("brand_code")) != key]
                self._save_settings({"recent_projects": recents[:12]})
            except Exception:
                pass
            self._session_dirty = True
        return result

    @_guard
    def pick_design_file(self) -> dict:
        return self._dialog(
            "file",
            file_types=(
                "Diseños (*.psd;*.psb;*.tif;*.tiff;*.ai)",
                "Photoshop (*.psd;*.psb;*.tif;*.tiff)",
                "Illustrator (*.ai)",
                "Todos los archivos (*.*)",
            ),
        )

    @_guard
    def pick_design_files(self) -> dict:
        """Selector multi-archivo para importar 1..N PSD/PSB/TIF/AI en una tirada."""
        return self._dialog(
            "file",
            allow_multiple=True,
            file_types=(
                "Diseños (*.psd;*.psb;*.tif;*.tiff;*.ai)",
                "Photoshop (*.psd;*.psb;*.tif;*.tiff)",
                "Illustrator (*.ai)",
                "Todos los archivos (*.*)",
            ),
        )

    # ------------------------------------------------------------------ #
    # Complementos enlazados / Ortografía / Onboarding universal / .ai    #
    # ------------------------------------------------------------------ #
    def _linked_complement_keys(self, brand_code: str) -> set:
        data = self._settings().get("linked_complements") or {}
        if not isinstance(data, dict):
            return set()
        needle = _norm(brand_code)
        for key, value in data.items():
            if _norm(key) == needle and isinstance(value, list):
                return {str(k) for k in value}
        return set()

    def _load_global_text_fixes(self, brand_code: str, template_id: int) -> list[dict]:
        data = self._settings().get("global_text_edits") or {}
        if not isinstance(data, dict):
            return []
        brand_key = next((key for key in data if _norm(key) == _norm(brand_code)),
                         str(brand_code))
        groups = data.get(brand_key) or {}
        if not isinstance(groups, dict):
            return []
        fixes = []
        for group_key, edit in groups.items():
            if not isinstance(edit, dict):
                continue
            new_text = edit.get("new_text")
            if not isinstance(new_text, str) or not new_text.strip():
                continue
            for occurrence in edit.get("occurrences") or []:
                if not isinstance(occurrence, dict):
                    continue
                try:
                    if int(occurrence.get("template_id")) != int(template_id):
                        continue
                    layer_index = int(occurrence["layer_index"])
                    start = int(occurrence["start"])
                    end = int(occurrence["end"])
                except (KeyError, TypeError, ValueError):
                    continue
                old = occurrence.get("old")
                if not isinstance(old, str) or not (0 <= start < end <= len(old)):
                    continue
                fixes.append({
                    "id": f"global:{group_key}:{layer_index}:{start}",
                    "kind": "global_text_edit",
                    "template_id": int(template_id),
                    "page_name": str(occurrence.get("page_name") or ""),
                    "layer_index": layer_index,
                    "layer_path": str(occurrence.get("layer_path") or ""),
                    "start": start,
                    "end": end,
                    "old": old,
                    "new": new_text,
                })
        return fixes

    @_guard
    def list_global_texts(self, brand_code: str, category_code: str,
                          menu: str | None = None) -> dict:
        from autocarta import globals_link

        menu_arg = None if not menu or _norm(menu) in ("all", "todas", "todos") else menu
        result = globals_link.detect_global_texts(
            self.db_path, brand_code, category_code,
            menu_type=menu_arg, compiled_root=self.compiled_root,
        )
        data = self._settings().get("global_text_edits") or {}
        if not isinstance(data, dict):
            data = {}
        brand_key = next((key for key in data if _norm(key) == _norm(brand_code)),
                         str(brand_code))
        edits = data.get(brand_key) or {}
        if not isinstance(edits, dict):
            edits = {}
        for group in result.get("groups") or []:
            edit = edits.get(str(group.get("group_key"))) or {}
            group["edited_text"] = edit.get("new_text") if isinstance(edit, dict) else None
        return result

    @_guard
    def save_global_text_edit(self, brand_code: str, group_key: str, new_text: str,
                              occurrences: list) -> dict:
        data = self._settings()
        all_edits = data.get("global_text_edits") or {}
        if not isinstance(all_edits, dict):
            all_edits = {}
        brand_key = next((key for key in all_edits if _norm(key) == _norm(brand_code)),
                         str(brand_code))
        brand_edits = all_edits.get(brand_key) or {}
        if not isinstance(brand_edits, dict):
            brand_edits = {}
        else:
            brand_edits = dict(brand_edits)
        group_key = str(group_key)
        new_text = str(new_text or "")
        first_old = ""
        if isinstance(occurrences, list) and occurrences and isinstance(occurrences[0], dict):
            first_old = str(occurrences[0].get("old") or "")
        deleted = not new_text.strip() or new_text == first_old
        safe_occurrences = []
        if deleted:
            was_saved = group_key in brand_edits
            brand_edits.pop(group_key, None)
        else:
            local_path_re = re.compile(r"(?i)(?:[a-z]:[\\/]|\\\\)[^\r\n\"']*")

            def portable(value) -> str:
                return local_path_re.sub("", str(value or ""))

            safe_occurrences = []
            for occurrence in occurrences if isinstance(occurrences, list) else []:
                if not isinstance(occurrence, dict):
                    continue
                try:
                    template_id = int(occurrence["template_id"])
                    layer_index = int(occurrence["layer_index"])
                    start = max(0, int(occurrence.get("start") or 0))
                    old = portable(occurrence.get("old"))
                    end = int(occurrence.get("end", len(old)))
                except (KeyError, TypeError, ValueError):
                    continue
                if end < start:
                    continue
                layer_path = portable(occurrence.get("layer_path"))
                if local_path_re.search(str(occurrence.get("layer_path") or "")):
                    layer_path = ""
                safe_occurrences.append({
                    "template_id": template_id,
                    "page_name": portable(occurrence.get("page_name")),
                    "layer_index": layer_index,
                    "layer_path": layer_path,
                    "start": start,
                    "end": end,
                    "old": old,
                })
            new_text = portable(new_text)
            brand_edits[group_key] = {
                "new_text": new_text,
                "occurrences": safe_occurrences,
            }
            was_saved = True
        all_edits[brand_key] = brand_edits
        self._save_settings({"global_text_edits": all_edits})
        if was_saved:
            self._session_dirty = True
        return {"ok": True, "group_key": group_key, "deleted": deleted,
                "edited_text": None if deleted else new_text,
                "occurrence_count": len(safe_occurrences) if not deleted else 0}

    @_guard
    def list_global_complements(self, brand_code: str, category_code: str,
                                menu: str | None = None) -> dict:
        from autocarta import globals_link
        menu_arg = None if not menu or _norm(menu) in ("all", "todas", "todos") else menu
        result = globals_link.detect_global_complements(
            self.db_path, brand_code, category_code,
            menu_type=menu_arg, compiled_root=self.compiled_root,
        )
        linked = self._linked_complement_keys(brand_code)
        for group in result.get("groups") or []:
            group["linked"] = str(group.get("group_key")) in linked
        return result

    @_guard
    def get_global_complements(self, brand_code: str, category_code: str,
                               menu: str | None = None) -> dict:
        return self.list_global_complements(brand_code, category_code, menu=menu)

    @_guard
    def set_global_complement_linked(self, brand_code: str, key: str,
                                     linked: bool) -> dict:
        data = self._settings().get("linked_complements") or {}
        if not isinstance(data, dict):
            data = {}
        brand_key = next((k for k in data if _norm(k) == _norm(brand_code)),
                         str(brand_code))
        keys = [str(k) for k in (data.get(brand_key) or [])]
        key = str(key)
        if bool(linked):
            if key not in keys:
                keys.append(key)
        else:
            keys = [k for k in keys if k != key]
        data[brand_key] = keys
        self._save_settings({"linked_complements": data})
        return {"ok": True, "linked": bool(linked), "key": key}

    @_guard
    def update_global_complement_price(self, group_key: str, brand_code: str,
                                       category_code: str, new_price,
                                       menu: str | None = None,
                                       rounding_rule: str = "none") -> dict:
        from autocarta import globals_link
        if str(group_key) not in self._linked_complement_keys(brand_code):
            return {"ok": False, "reason": "complemento no enlazado",
                    "group_key": group_key, "updated_count": 0,
                    "linked": False}
        menu_arg = None if not menu or _norm(menu) in ("all", "todas", "todos") else menu
        return globals_link.update_global_complement_price(
            self.db_path, group_key, brand_code, category_code, new_price,
            menu_type=menu_arg, rounding_rule=rounding_rule or "none",
            compiled_root=self.compiled_root,
        )

    @_guard
    def check_dish_spelling(self, rows: list) -> dict:
        from autocarta import spellcheck
        if not isinstance(rows, list):
            return {"ok": True, "total": 0, "flagged_count": 0, "by_product_id": {}}
        catalog_names = []
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % self.db_path, uri=True)
            try:
                catalog_names = [r[0] for r in conn.execute(
                    "SELECT display_name FROM products WHERE display_name IS NOT NULL")]
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        report = spellcheck.check_dish_batch(rows, name_key="display_name",
                                             catalog_vocab=catalog_names)
        by_pid = {}
        for idx, res in (report.get("by_index") or {}).items():
            try:
                pid = rows[int(idx)].get("product_id")
            except (IndexError, ValueError, AttributeError):
                pid = None
            if pid is not None:
                by_pid[pid] = res
        return {
            "ok": True,
            "total": report.get("total", len(rows)),
            "flagged_count": report.get("flagged_count", 0),
            "by_product_id": by_pid,
        }

    @_guard
    def preview_excel_columns(self, xlsx_path: str, sheet_name: str | None = None) -> dict:
        from autocarta import onboarding
        return onboarding.preview_excel_columns(xlsx_path, sheet_name=sheet_name)

    @staticmethod
    def _excel_price_options(columns) -> list:
        options = []
        for col in columns or []:
            if not isinstance(col, dict):
                continue
            name = str(col.get("name") or "")
            if re.search(r"precio|price", name, re.I):
                options.append({"name": name, "letter": str(col.get("letter") or "")})
        return options

    @staticmethod
    def _normalize_excel_price_options(options) -> list:
        """Acepta strings u objetos {name|label|column, letter, index}."""
        out = []
        for opt in options or []:
            if isinstance(opt, str):
                if opt.strip():
                    out.append({"name": opt.strip(), "letter": "", "index": None})
                continue
            if not isinstance(opt, dict):
                continue
            name = str(opt.get("name") or opt.get("label") or opt.get("column")
                       or opt.get("letter") or "").strip()
            if not name:
                continue
            out.append({"name": name, "letter": str(opt.get("letter") or ""),
                        "index": opt.get("index")})
        return out

    @staticmethod
    def _pick_excel_price_col(options) -> str:
        """Recomienda 'Precio final' si existe; si no, la ultima columna de precio."""
        named = [o for o in (options or [])
                 if isinstance(o, dict) and (o.get("name") or o.get("label"))]

        def _name(opt):
            return str(opt.get("name") or opt.get("label"))

        for opt in named:
            if re.search(r"\bfinal\b", _name(opt), re.I):
                return _name(opt)
        if named:
            return _name(named[-1])
        for opt in options or []:
            if isinstance(opt, dict) and opt.get("index") is not None:
                return str(opt.get("index"))
        return ""

    def _variant_name_map(self, brand_code) -> dict:
        """code de variante -> nombre visible, para etiquetar hojas del Excel."""
        out = {}
        if not brand_code:
            return out
        try:
            conn = sqlite3.connect(self.db_path)
            try:
                rows = conn.execute(
                    "SELECT v.code, v.name FROM variants v"
                    " JOIN brands b ON b.id=v.brand_id"
                    " WHERE lower(b.code)=lower(?)", (str(brand_code),)).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return out
        for code, name in rows:
            if code:
                out[str(code).lower()] = str(name or code)
        return out

    def _enrich_excel_import_sheets(self, res: dict, xlsx_path: str,
                                    brand_code=None) -> dict:
        """Completa opciones/recomendación de columna y nombre visible de sucursal."""
        from autocarta import onboarding

        if not isinstance(res, dict) or not res.get("ok"):
            return res
        sheets = res.get("sheets")
        if not isinstance(sheets, list):
            return res
        variant_names = self._variant_name_map(brand_code)
        for sheet in sheets:
            if not isinstance(sheet, dict):
                continue
            options = self._normalize_excel_price_options(sheet.get("price_col_options"))
            if not options:
                try:
                    pv = onboarding.preview_excel_columns(
                        xlsx_path, sheet.get("sheet_name") or sheet.get("sheet"))
                except Exception:  # noqa: BLE001 - la inspección nunca debe tumbar la UI
                    pv = {}
                options = self._excel_price_options(pv.get("columns"))
            sheet["price_col_options"] = options
            names = [str(o.get("name")) for o in options]
            rec = sheet.get("recommended_price_col")
            if isinstance(rec, dict):
                rec = rec.get("name") or rec.get("label") or rec.get("letter") or ""
            rec = str(rec or "").strip()
            if not rec or rec not in names:
                label = str(sheet.get("price_col_label") or "").strip()
                rec = label if label in names else self._pick_excel_price_col(options)
            sheet["recommended_price_col"] = rec
            code = str(sheet.get("matched_variant") or "").strip()
            display = variant_names.get(code.lower()) if code else ""
            if display:
                sheet["matched_variant_name"] = display
        return res

    @_guard
    def inspect_excel_for_import(self, xlsx_path: str, brand_code=None,
                                 variant_name=None) -> dict:
        """Hojas del Excel de precios con sucursal detectada y columnas candidatas."""
        from autocarta import onboarding

        fn = getattr(onboarding, "inspect_excel_for_import", None)
        if callable(fn):
            try:
                res = fn(str(xlsx_path), self.db_path,
                         brand_code or "", variant_name or "")
            except TypeError:
                res = fn(str(xlsx_path), self.db_path)
        else:
            # Fallback mientras onboarding no expone la función: reusa el
            # inspector de excel_sync (row_count + sucursal + selección).
            from autocarta import excel_sync

            res = excel_sync.inspect_excel_sheets(
                str(xlsx_path), brand_code=brand_code or "",
                active_variant=variant_name or "")
        return self._enrich_excel_import_sheets(res, str(xlsx_path), brand_code)

    @_guard
    def import_universal_excel(self, xlsx_path: str, brand_code: str, category_code: str,
                               name_col: str, price_col: str,
                               sheet_name: str | None = None,
                               menu: str | None = None, dry_run: bool = True,
                               all_sheets: bool = True,
                               package_price_col=None, family_col=None,
                               selected_sheets=None, rounding_rule=None) -> dict:
        import inspect

        from autocarta import onboarding
        menu_arg = None if not menu or _norm(menu) in ("all", "todas", "todos") else menu
        kwargs = dict(sheet_name=sheet_name, menu_type=menu_arg, dry_run=bool(dry_run))
        supported = inspect.signature(onboarding.import_universal_excel).parameters
        if "all_sheets" in supported:
            kwargs["all_sheets"] = bool(all_sheets)
        if "package_price_col" in supported:
            kwargs["package_price_col"] = package_price_col
        if "family_col" in supported:
            kwargs["family_col"] = family_col
        if "selected_sheets" in supported and selected_sheets:
            kwargs["selected_sheets"] = [str(s) for s in selected_sheets if str(s or "").strip()]
        if "rounding_rule" in supported and rounding_rule is not None:
            kwargs["rounding_rule"] = rounding_rule
        res = onboarding.import_universal_excel(
            xlsx_path, self.db_path, brand_code, category_code,
            name_col, price_col, **kwargs)
        if not dry_run and res.get("ok"):
            self._session_dirty = True
        return res

    @_guard
    def import_new_design_file(self, file_path: str, brand_name: str | None = None,
                               category_name: str | None = None,
                               menu_type: str | None = None) -> dict:
        from autocarta import onboarding
        return onboarding.import_new_design_file(
            file_path, self.db_path,
            brand_name=brand_name, category_name=category_name, menu_type=menu_type,
            compiled_root=self.compiled_root,
        )

    @staticmethod
    def _public_analysis_item(item: dict) -> dict:
        public = {k: v for k, v in item.items() if not str(k).startswith("_")}
        for key, default in (("needs_layer_question", False),
                             ("suggested_page_mode", None),
                             ("root_folders", [])):
            public.setdefault(key, default)
        return public

    @_guard
    def start_design_analysis(self, file_paths) -> dict:
        """Lanza análisis en segundo plano de 1..N archivos PSD/PSB/TIF/AI."""
        import uuid

        if isinstance(file_paths, str):
            file_paths = [file_paths]
        paths = [os.path.abspath(str(p)) for p in (file_paths or []) if str(p or "").strip()]
        if not paths:
            return {"ok": False, "error": "Selecciona al menos un archivo de diseño"}

        job_id = uuid.uuid4().hex[:12]
        items = [{
            "index": idx,
            "file_path": p,
            "file_name": os.path.basename(p),
            "size_mb": round(os.path.getsize(p) / 1e6, 2) if os.path.isfile(p) else 0.0,
            "status": "pending",
            "format": os.path.splitext(p)[1].lstrip(".").upper(),
            "structure": None,
            "pages_count": 0,
            "dishes_count": 0,
            "prices_count": 0,
            "multi_price_dishes": 0,
            "suggested_menu": "general",
            "suggested_language": "es",
            "suggested_currency": "MXN",
            "needs_layer_question": False,
            "suggested_page_mode": None,
            "root_folders": [],
            "warnings": [],
            "error": None,
        } for idx, p in enumerate(paths)]

        job = {
            "job_id": job_id,
            "status": "running",
            "total": len(items),
            "completed": 0,
            "items": items,
            "done_event": threading.Event(),
        }
        with self._analysis_lock:
            self._analysis_jobs[job_id] = job

        def _worker():
            from autocarta import onboarding
            for idx, path in enumerate(paths):
                with self._analysis_lock:
                    job["items"][idx]["status"] = "analyzing"
                try:
                    info = onboarding.analyze_design_file(path)
                    with self._analysis_lock:
                        cur = job["items"][idx]
                        cur.update({
                            "status": "done" if info.get("ok") else "error",
                            "format": info.get("format") or cur["format"],
                            "structure": info.get("structure"),
                            "pages_count": int(info.get("pages_count") or 0),
                            "pages": info.get("pages") or [],
                            "dishes_count": int(info.get("dishes_count") or 0),
                            "prices_count": int(info.get("prices_count") or 0),
                            "multi_price_dishes": int(info.get("multi_price_dishes") or 0),
                            "suggested_menu": info.get("suggested_menu") or "general",
                            "suggested_language": info.get("suggested_language") or "es",
                            "suggested_currency": info.get("suggested_currency") or "MXN",
                            "needs_layer_question": bool(info.get("needs_layer_question")),
                            "suggested_page_mode": info.get("suggested_page_mode"),
                            "root_folders": list(info.get("root_folders") or []),
                            "warnings": list(info.get("warnings") or []),
                            "error": info.get("error"),
                            "_inspected": info.get("_inspected"),
                        })
                        job["completed"] += 1
                except Exception as exc:
                    with self._analysis_lock:
                        job["items"][idx]["status"] = "error"
                        job["items"][idx]["error"] = _friendly_error(exc)
                        job["completed"] += 1
            with self._analysis_lock:
                job["status"] = "done"
            job["done_event"].set()

        t = threading.Thread(target=_worker, name=f"autocarta-analyze-{job_id}", daemon=True)
        t.start()
        return {
            "ok": True,
            "job_id": job_id,
            "status": "running",
            "total": len(items),
            "completed": 0,
            "items": [self._public_analysis_item(i) for i in items],
        }

    @_guard
    def get_design_analysis(self, job_id: str) -> dict:
        with self._analysis_lock:
            job = self._analysis_jobs.get(str(job_id or ""))
            if job is None:
                return {"ok": False, "error": "Trabajo de análisis no encontrado"}
            return {
                "ok": True,
                "job_id": job["job_id"],
                "status": job["status"],
                "total": job["total"],
                "completed": job["completed"],
                "items": [self._public_analysis_item(i) for i in job["items"]],
            }

    @_guard
    def get_import_progress(self) -> dict:
        """Devuelve el progreso en vivo del lote de importación en curso."""
        return {"ok": True, **dict(self._import_progress or {})}

    def _import_health_from_results(self, results) -> dict:
        """Resumen de salud del lote con los datos ya disponibles tras importar."""
        repo = self._read_repo()
        templates = []
        try:
            for res in results or []:
                if not (res.get("ok") and res.get("template_id") is not None):
                    continue
                tid = int(res["template_id"])
                try:
                    trow = self._template_row(repo, tid)
                except Exception:
                    continue
                templates.append((res, tid, trow))
            unmatched = 0
            if templates:
                marks = ",".join("?" for _ in templates)
                row = repo.conn.execute(
                    "SELECT COUNT(*) AS n FROM blueprint_slots WHERE status='unmatched'"
                    " AND template_id IN (%s)" % marks,
                    [tid for _res, tid, _trow in templates]).fetchone()
                unmatched = int((row["n"] if row is not None else 0) or 0)
        finally:
            repo.close()

        missing_fonts: list[str] = []
        # Fuentes sin instalar: solo las de precios (las que cortan digitos).
        if templates:
            try:
                missing_fonts = self._collect_missing_fonts(
                    [trow for _res, _tid, trow in templates])
            except Exception:
                logger.exception("No se pudieron revisar fuentes en la salud de importación")

        pages_without_prices = 0
        icc_assumed = 0
        low_dpi = 0
        shared_bg_pages = 0
        for _res, tid, _trow in templates:
            try:
                _path, manifest = self._find_manifest(tid)
            except Exception:
                manifest = None
            if not manifest:
                continue
            pages = manifest.get("pages") or []
            pages_without_prices += sum(
                1 for page in pages if not (page.get("price_layers") or []))
            shared_bg_pages += sum(1 for page in pages if page.get("shared_background"))
            if manifest.get("icc_assumed"):
                icc_assumed += 1
            dpis = []
            for page in pages:
                dpi = (page.get("background_info") or {}).get("source_dpi")
                if dpi is not None:
                    try:
                        dpis.append(float(dpi))
                    except (TypeError, ValueError):
                        pass
            if manifest.get("source_dpi") is not None:
                try:
                    dpis.append(float(manifest["source_dpi"]))
                except (TypeError, ValueError):
                    pass
            if dpis and min(dpis) < 150.0:
                low_dpi += 1

        items: list[dict] = []

        def add(severity, code, title, detail):
            items.append({"severity": severity, "code": code,
                          "title": title, "detail": detail})

        if missing_fonts:
            shown = ", ".join(missing_fonts[:6])
            if len(missing_fonts) > 6:
                shown += " y %d más" % (len(missing_fonts) - 6)
            add("warn", "missing_fonts",
                "Falta 1 fuente en esta PC"
                if len(missing_fonts) == 1
                else "Faltan %d fuentes en esta PC" % len(missing_fonts),
                "Windows la cambia por Arial y un precio puede salir cortado. "
                "Instálala antes de exportar: %s." % shown
                if len(missing_fonts) == 1
                else "Windows las cambia por Arial y un precio puede salir cortado. "
                "Instálalas antes de exportar: %s." % shown)
        if unmatched:
            add("warn", "unmatched_prices",
                "%d precio%s del arte no se pudo identificar"
                % (unmatched, "" if unmatched == 1 else "s"),
                "Esos precios no se actualizarán al exportar. Revisa la lista de "
                "platillos contra la vista previa y vuelve a emparejar.")
        if pages_without_prices:
            add("info", "pages_without_prices",
                "%d página%s sin precios"
                % (pages_without_prices, "" if pages_without_prices == 1 else "s"),
                "Se importaron como arte (portada o página decorativa). Si alguna "
                "debería llevar precios, revisa el análisis del archivo.")
        if icc_assumed:
            add("info", "icc_assumed",
                "Color asumido: el archivo no traía perfil ICC",
                "Se usó Coated FOGRA39. Si tienes el maestro original con su "
                "perfil, impórtalo otra vez para imprimir con el color exacto.")
        if low_dpi:
            add("warn", "low_dpi",
                "%d archivo%s a baja resolución"
                % (low_dpi, "" if low_dpi == 1 else "s"),
                "Al imprimir puede verse borroso. Lo ideal son 300 ppp.")
        if shared_bg_pages:
            add("info", "shared_background_pages",
                "%d página%s comparten el mismo fondo"
                % (shared_bg_pages, "" if shared_bg_pages == 1 else "s"),
                "La vista previa usa un fondo compartido; al exportar se genera "
                "el fondo real de cada página.")
        seen = set()
        for res in results or []:
            for message in res.get("warnings") or []:
                text = str(message or "").strip()
                if not text or text in seen:
                    continue
                if "sin perfil ICC" in text or "0 precios detectados" in text:
                    continue
                seen.add(text)
                add("warn", "import_warning",
                    "Aviso en %s" % (res.get("file_name") or "el archivo"), text)

        warn_count = sum(1 for item in items if item["severity"] == "warn")
        if warn_count:
            summary = "Importada con %d aviso%s importante%s" % (
                warn_count, "" if warn_count == 1 else "s",
                "" if warn_count == 1 else "s")
        else:
            summary = "Todo listo para trabajar"
        return {
            "status": "warn" if warn_count else "ok",
            "summary": summary,
            "items": items,
            "counts": {
                "missing_fonts": len(missing_fonts),
                "unmatched_prices": unmatched,
                "pages_without_prices": pages_without_prices,
                "icc_assumed": icc_assumed,
                "low_dpi": low_dpi,
                "shared_background_pages": shared_bg_pages,
            },
        }

    def _build_import_health(self, results) -> dict:
        """Usa el resumen de onboarding si existe; si no, lo arma aquí mismo."""
        from autocarta import onboarding
        builder = getattr(onboarding, "build_import_health_summary", None)
        if callable(builder):
            try:
                health = builder(list(results or []))
                if (isinstance(health, dict)
                        and health.get("status") in ("ok", "warn")
                        and isinstance(health.get("items"), list)
                        and isinstance(health.get("counts"), dict)):
                    return health
            except Exception:
                logger.exception("build_import_health_summary falló; se usa el resumen local")
        return self._import_health_from_results(results)

    @_guard
    def commit_design_import_batch(self, job_id: str | None, config: dict) -> dict:
        """Importa un lote de 1..N diseños usando el análisis cacheado + respuestas del usuario."""
        from autocarta import onboarding
        cfg = dict(config or {})
        cache_by_path = {}
        if job_id:
            with self._analysis_lock:
                job = self._analysis_jobs.get(str(job_id))
            if job is not None:
                job["done_event"].wait(timeout=180.0)
                with self._analysis_lock:
                    for it in job["items"]:
                        if it.get("_inspected") is not None:
                            cache_by_path[os.path.abspath(it["file_path"])] = it["_inspected"]

        brand_name = str(cfg.get("brand_name") or "").strip() or None
        primary_cat = str(cfg.get("primary_category") or "General").strip() or "General"
        extra_cats = cfg.get("extra_categories") or []
        currency = str(cfg.get("currency") or "MXN").strip().upper() or "MXN"
        files_cfg = list(cfg.get("files") or [])
        if not files_cfg:
            return {"ok": False, "error": "No hay archivos en el lote de importación"}

        # Importar primero idiomas principales (sin vínculo), luego secundarios enlazados (ej. EN -> ES)
        indexed = list(enumerate(files_cfg))
        primary_entries = [x for x in indexed if not x[1].get("share_prices_with_menu")
                           and not x[1].get("share_prices_from_template_id")]
        linked_entries = [x for x in indexed if x[1].get("share_prices_with_menu")
                          or x[1].get("share_prices_from_template_id")]

        ordered = primary_entries + linked_entries
        imported_by_menu = {}
        imported_variants = []
        results = []
        warnings = []
        total_dishes = total_prices = total_slots = 0
        brand_code = None

        total_files = len(ordered)
        self._import_progress = {
            "active": True, "current": 0, "total": total_files,
            "file": "", "message": "Preparando importación…",
        }
        try:
            for step_i, (orig_idx, entry) in enumerate(ordered, start=1):
                fpath = os.path.abspath(str(entry.get("file_path") or ""))
                fname = os.path.basename(fpath)
                self._import_progress = {
                    "active": True, "current": step_i, "total": total_files,
                    "file": fname,
                    "message": "Importando %d/%d: %s…" % (step_i, total_files, fname),
                }
                menu_type = str(entry.get("menu_type") or "").strip().lower() or None
                language = str(entry.get("language") or "es").strip().lower() or "es"
                # Cada sucursal/ciudad es su propia variante; sin variant_name -> General.
                cat = str(entry.get("variant_name") or "").strip() or primary_cat
                share_tid = entry.get("share_prices_from_template_id")
                if not share_tid and entry.get("share_prices_with_menu"):
                    share_tid = imported_by_menu.get(
                        (cat, str(entry["share_prices_with_menu"]).strip().lower())
                    )

                res = onboarding.import_new_design_file(
                    fpath, self.db_path,
                    brand_name=brand_name,
                    category_name=cat,
                    menu_type=menu_type,
                    compiled_root=self.compiled_root,
                    inspected_cache=cache_by_path.get(fpath),
                    extra_categories=extra_cats if not share_tid else None,
                    language=language,
                    currency=currency,
                    share_prices_from_template_id=share_tid,
                    page_mode=entry.get("page_mode"),
                    page_folders=entry.get("page_folders"),
                )
                results.append({"index": orig_idx, "file_name": fname, **res})
                warnings.extend(res.get("warnings") or [])
                if res.get("ok") and res.get("template_id") is not None:
                    brand_code = brand_code or res.get("brand_code")
                    if cat not in imported_variants:
                        imported_variants.append(cat)
                    if not share_tid and res.get("menu_type"):
                        imported_by_menu.setdefault(
                            (cat, str(res["menu_type"]).lower()), res["template_id"])
                    total_dishes += int(res.get("dishes_created") or 0)
                    total_prices += int(res.get("prices_created") or 0)
                    total_slots += int(res.get("slots_created") or 0)
                    if not share_tid and int(res.get("prices_created") or 0) == 0 and int(res.get("slots_created") or 0) == 0:
                        warnings.append("%s: 0 precios detectados (¿es portada?)" % fname)
        finally:
            self._import_progress = {"active": False, "current": total_files, "total": total_files, "file": "", "message": ""}

        ok_count = sum(1 for r in results if r.get("ok") and r.get("template_id") is not None)
        self._session_dirty = True
        return {
            "ok": ok_count > 0,
            "brand_code": brand_code,
            "primary_category": imported_variants[0] if imported_variants else primary_cat,
            "variants": imported_variants,
            "templates_imported": ok_count,
            "total_files": len(results),
            "total_dishes": total_dishes,
            "total_prices": total_prices,
            "total_slots": total_slots,
            "results": results,
            "warnings": warnings,
            "health": self._build_import_health(results),
        }

    @_guard
    @_require_license
    def export_excel_from_catalog(self, brand_code: str, menu: str | None = None) -> dict:
        from autocarta import onboarding
        os.makedirs(self.exports_root, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        fname = f"Excel_Maestro_{_slug(brand_code)}_{stamp}.xlsx"
        out_path = os.path.join(self.exports_root, fname)
        menu_arg = None if not menu or _norm(menu) in ("all", "todas", "todos") else menu
        return onboarding.export_excel_from_catalog(
            self.db_path, brand_code, out_path, menu_type=menu_arg,
        )
