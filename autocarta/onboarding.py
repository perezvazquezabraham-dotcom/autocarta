"""Onboarding universal sin Excel y exportador/importador de maestro Excel.

* ``import_new_design_file``: inspecciona un PSD/PSB/TIFF en solo lectura y
  puebla el catalogo SQLite (marca, categoria, plantilla, platillos, precios y
  slots de blueprint) sin necesitar ningun Excel previo.
* ``export_excel_from_catalog``: escribe un maestro .xlsx limpio desde SQLite.
* ``preview_excel_columns`` / ``import_universal_excel``: leen cualquier Excel
  arbitrario, previsualizan columnas y aplican precios por nombre fuzzy.
"""

from __future__ import annotations

import copy
import gc
import hashlib
import json
import logging
import os
import time
import re
import sqlite3
import struct
import tempfile
from collections import OrderedDict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import numpy as np
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter, column_index_from_string
from PIL import Image

from autocarta.bilingual_glossary import bilingual_similarity
from autocarta.blueprint import matcher as _matcher
from autocarta.blueprint.store import (_BOOL_FIELDS, _JSON_FIELDS, _SLOT_FIELDS)
from autocarta.blueprint.tokens import (
    associate_split_decimal_tokens, extract_price_tokens, split_lines,
)
from autocarta.blueprint.visibility import is_layer_active_in_page
from autocarta.db.repository import CatalogRepository
from autocarta.engines import illustrator_bridge
from autocarta.exporter import icc_profiles as _icc
from autocarta.inspector.tiff_psd_inspector import inspect_file as _raw_inspect_file
from autocarta.pricing import RULES, round_price, to_decimal

_SUPPORTED = (".psd", ".psb", ".tif", ".tiff", ".ai")
_ANALYZE_SUPPORTED = (".psd", ".psb", ".tif", ".tiff", ".ai")
_PAGE_RE = re.compile(r"^p[aá]g(?:\.|ina)?\s*(\d+)(?:\b|$)", re.IGNORECASE)
# Roots de pagina con nombre de cara/arte (Photoshop suele ocultarlos como artboards).
_FACE_RE = re.compile(
    r"^(frente|reverso|vuelta|portada|contra\s*portada|interior|"
    r"in[\s-]*side|out[\s-]*side|inside|outside|front(?:\s*side)?|"
    r"back(?:\s*side)?|artboard|mesa\s+de\s+trabajo)(?:\s*(\d+))?(?:\b|$)",
    re.IGNORECASE,
)
_LEGACY_RE = re.compile(r"viejo|antiguos", re.IGNORECASE)
# Carpetas de seccion/decoracion que nunca son una pagina/hoja por si solas.
_DECOR_ROOT_RE = re.compile(
    r"^(?:background|fondo|fondos|logo|logotipo|title|t[ií]tulo|sub\s*title|"
    r"subt[ií]tulo|header|footer|decoraci[oó]n|elementos?|elements?|"
    r"images?|im[aá]genes|fotos?|iconos?|icons?|frame|marco|border)\s*\d*$",
    re.IGNORECASE,
)
_MULTIPAGE_NATIVE_MAX_PAGES = 24
_GENERIC_GROUP_RE = re.compile(
    r"^(grupo|group|capa|layer|precios|platos|texto|textos|text|"
    r"fondo|fondos|background|bg|informaci[oó]n|flores|marco|marcos|"
    r"decoraci[oó]n|elementos|im[aá]genes|fotos|"
    r"nuevo|nueva|nuevos|nuevas|copia|copy|cambios|actualizado|actualizados|"
    r"temp|final|corregido)\s*\d*$",
    re.IGNORECASE,
)
_SECTION_PATH_SKIP_RE = re.compile(
    r"^(?:\d+|menu\s*\d+|contact(?:\s*\d+|\s*text)?|title|"
    r"sub\s*title(?:\s*\d+)?|t[ií�]tulos?(?:\s*\d+)?|"
    r"subt[ií�]tulos?(?:\s*\d+)?|secci[oó�]n(?:\s*\d+)?|"
    r"encabezados?(?:\s*\d+)?|categor[ií�]as?(?:\s*\d+)?|"
    r"main\s+text|text|front\s+side|back\s+side|"
    r"in[\s-]*side|out[\s-]*side)$",
    re.IGNORECASE,
)
_JUNK_LABEL_WORDS = frozenset({
    "ind", "paq", "pza", "pzas", "pz", "precio", "precios",
    "mxn", "ml", "gr", "g", "kg", "oz", "lt", "l", "cc",
    "chico", "chica", "mediano", "mediana", "grande", "individual",
    "paquete", "copa", "botella", "sencillo", "sencilla", "doble", "double",
    "small", "sml", "medium", "large", "lrg",
})
_MATCH_THRESHOLD = 0.82

_MENU_KEYWORDS = (
    ("desayunos", ("desayuno", "breakfast")),
    ("comidas", ("comida", "lunch", "almuerzo")),
    ("cenas", ("cena", "dinner")),
    ("postres", ("postre", "dessert", "dulce")),
    ("vinos", ("vino", "wine", "licor")),
    ("kids", ("kids", "infantil", "ninos", "nino")),
    ("bebidas", ("bebida", "drink", "barra", "coctel", "cocteleria", "cafeteria",
                 "cafe", "jugo", "cheve", "cerveza", "malteada", "refresco",
                 "licor", "mezcal", "tequila", "jarra", "pal calor", "pal frio")),
)

_EN_KEYWORDS_RE = re.compile(
    r"(?:^|[\s_\-./])(?:breakfast|eggs?|pancakes?|sandwich(?:es)?|drinks?|"
    r"salads?|burgers?|chicken|english|en)(?:$|[\s_\-./])",
    re.IGNORECASE,
)
_ES_KEYWORDS_RE = re.compile(
    r"\b(?:desayunos?|comidas?|almuerzos?|bebidas?|cenas?|postres?|vinos?|"
    r"infantil|ninos|huevos?|chilaquiles|enchiladas|tacos|quesadillas|"
    r"ensaladas?|pollo|jugos?|aguas?|sopas?|carnes?)\b",
    re.IGNORECASE,
)

_PRICE_LABEL_PATTERNS = (
    ("chico", re.compile(r"\b(?:chico|chica|small|sml)\b", re.IGNORECASE)),
    ("mediano", re.compile(r"\b(?:mediano|mediana|medium)\b", re.IGNORECASE)),
    ("grande", re.compile(r"\b(?:grande|grde|large|lrg)\b|^\s*l\s*$", re.IGNORECASE)),
    ("individual", re.compile(r"\b(?:individual|ind)\b", re.IGNORECASE)),
    ("paquete", re.compile(r"\b(?:hazlo\s+paquete|paquete|paq|combo|meal|package)\b",
                           re.IGNORECASE)),
    ("copa", re.compile(r"\b(?:copa|glass)\b", re.IGNORECASE)),
    ("botella", re.compile(r"\b(?:botella|bot|bottle)\b", re.IGNORECASE)),
    ("sencillo", re.compile(r"\b(?:sencillo|sencilla|single)\b", re.IGNORECASE)),
    ("doble", re.compile(r"\b(?:doble|double)\b", re.IGNORECASE)),
)
_ALL_LABEL_WORDS_RE = re.compile(
    r"\b(?:hazlo\s+paquete|chico|chica|small|sml|mediano|mediana|medium|"
    r"grande|grde|large|lrg|individual|ind|paquete|paq|combo|meal|package|"
    r"copa|glass|botella|bot|bottle|sencillo|sencilla|single|doble|double)\b\.?",
    re.IGNORECASE,
)
# ``COPA DE`` introduce subplatillos; no es una etiqueta de precio.
_NAME_LABEL_WORDS_RE = re.compile(
    r"\b(?:hazlo\s+paquete|chico|chica|small|sml|mediano|mediana|medium|"
    r"grande|grde|large|lrg|individual|ind|paquete|paq|copa(?!\s+de\b)|glass|"
    r"botella|bot|bottle|sencillo|sencilla|single)\b\.?",
    re.IGNORECASE,
)


def _is_junk_text(text: str, *, for_heading: bool = False) -> bool:
    """Filtra basura tipica de disenos reales (lineas de puros precios o IND/PAQ)."""
    clean = _clean(text)
    if not clean:
        return True
    if re.fullmatch(r"food\s*name\s*\d*", clean, re.IGNORECASE):
        return True
    if _matcher.is_non_dish_text(clean):
        return True
    if re.search(r"lorem\s+ipsum|consectetur|adipiscing", clean, re.IGNORECASE):
        return True
    tokens = extract_price_tokens(clean)
    if for_heading and (tokens or "$" in clean or "€" in clean):
        return True
    if len(tokens) >= 2:
        return True
    stripped = re.sub(r"\+?\s*[$€]\s*[\d.,]+|[\d.,]+\s*[$€]", " ", clean)
    words = [w.strip(".,;:/-()").lower() for w in stripped.split()]
    words = [w for w in words if any(ch.isalpha() for ch in w)]
    if not words:
        return True
    meaningful = [w for w in words if w not in _JUNK_LABEL_WORDS and len(w) >= 2]
    return len(meaningful) == 0

_SECTION_ONLY_RE = re.compile(
    r"^(?:bebidas?|calientes?|fr[ií]as?|postres?|jugos?|antojos?|sopas?|"
    r"desayunos?|para\s+empezar|bebidas?\s+(?:calientes?|fr[ií]as?)|"
    r"jugos?\s+de\s+fruta|de\s+la\s+casa|de\s+la\s+granja|"
    r"antojos?\s+de\s+la\s+sierra|de\s+la|fruta|casa|entradas?|"
    r"especialidades|guarniciones?|platos?\s+fuertes?|saludables|"
    r"take|away|para\s+llevar|"
    r"\d{1,2}\s*(?:am|pm)\s*[-–—]\s*\d{1,2}\s*(?:am|pm))$",
    re.IGNORECASE,
)


def _is_section_only_heading(text: str) -> bool:
    clean = _matcher.strip_accents(_clean(text)).lower()
    return bool(clean and _SECTION_ONLY_RE.fullmatch(clean))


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


# Celda de precio limpia: moneda opcional, "+", miles y decimales. Cualquier
# otra palabra (``10%``, ``2 x 150``, ``150-200``) no es un precio: tomar el
# primer numero que aparezca rompe la carta (``Salmón Roll 211 -> 2``).
_PRICE_TEXT_RE = re.compile(
    r"^[+]?[ \t]*(?:(?:\$|€)[ \t]*)?(?:(?:MXN|USD|EUR)[ \t]*)?"
    r"(?P<num>\d{1,3}(?:\.\d{3})+,\d{1,2}"
    r"|\d{1,3}(?:,\d{3})+(?:\.\d+)?"
    r"|\d+,\d{1,2}"
    r"|\d+(?:\.\d+)?)"
    r"[ \t]*(?:(?:\$|€)[ \t]*)?(?:(?:MXN|USD|EUR))?$",
    re.IGNORECASE,
)


def _price_value(value):
    """Decimal desde un numero o una celda de precio limpia (``$1,250``)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float, Decimal)):
            dec = Decimal(str(value))
        else:
            txt = _clean(value)
            if not txt or txt.startswith(("=", "'=")):
                return None
            match = _PRICE_TEXT_RE.match(txt)
            if not match:
                return None
            num = match.group("num")
            if re.match(r"^\d{1,3}(?:\.\d{3})+,\d{1,2}$", num):
                num = num.replace(".", "").replace(",", ".")
            elif re.match(r"^\d+,\d{1,2}$", num):
                num = num.replace(",", ".")
            else:
                num = num.replace(",", "")
            dec = Decimal(num)
        return dec if dec.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _price_str(value) -> str | None:
    if value is None:
        return None
    try:
        text = format(to_decimal(value), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text or "0"
    except Exception:
        return str(value)


def _first_segment(layer: dict) -> str:
    return (layer.get("path") or "").split(" / ")[0].strip()


def _has_visible_price(layer: dict, groups: list) -> bool:
    text = ((layer.get("text") or {}).get("text") or "")
    return bool(extract_price_tokens(text)) and is_layer_active_in_page(layer, groups)


def _collect_corpus_strings(inspect_result: dict | None) -> list[str]:
    if not isinstance(inspect_result, dict):
        return []
    out = []
    for g in inspect_result.get("groups") or []:
        if g.get("name"):
            out.append(str(g["name"]))
    for l in inspect_result.get("layers") or []:
        if l.get("name"):
            out.append(str(l["name"]))
        txt = ((l.get("text") or {}).get("text") or "")
        if txt:
            out.append(str(txt))
    return out


def _infer_menu_from_text(text) -> str | None:
    name = _matcher.strip_accents(str(text or "")).lower()
    if not name:
        return None
    for menu_code, keys in _MENU_KEYWORDS:
        for key in keys:
            if key in name:
                return menu_code
    return None


def _infer_menu_type(file_path: str, inspect_result: dict | None = None,
                     label: str | None = None) -> str:
    if label:
        hit = _infer_menu_from_text(label)
        if hit:
            return hit
    hit = _infer_menu_from_text(os.path.basename(str(file_path or "")))
    if hit:
        return hit
    if inspect_result:
        corpus = _matcher.strip_accents(" \n ".join(_collect_corpus_strings(inspect_result))).lower()
        scores = {}
        for menu_code, keys in _MENU_KEYWORDS:
            hits = 0
            for key in keys:
                # Tope por palabra: una hoja entera de cafes no debe pesar mas
                # que un menu completo de desayunos/comidas.
                hits += min(len(re.findall(r"\b" + re.escape(key) + r"s?\b", corpus)), 3)
            scores[menu_code] = hits
        best_menu = max(scores, key=lambda m: scores[m])
        best_hits = scores.get(best_menu, 0)
        if best_hits <= 0:
            return "general"
        food_hits = sum(scores.get(m, 0) for m in ("desayunos", "comidas", "cenas"))
        if best_menu == "bebidas" and food_hits and food_hits * 2 >= scores.get("bebidas", 0):
            best_menu = max(("desayunos", "comidas", "cenas", "postres"),
                            key=lambda m: scores.get(m, 0))
        return best_menu
    return "general"


def _resolve_excel_row_menu(xlsx_path: str, sheet_name: str, family_text: str) -> str:
    """Prioriza familia explícita (p. ej. Bebidas/Jarras), luego pestaña, luego archivo."""
    for candidate in (family_text, sheet_name, os.path.basename(str(xlsx_path or ""))):
        hit = _infer_menu_from_text(candidate)
        if hit:
            return hit
    return "general"


def _infer_language(file_path: str, inspect_result: dict | None = None) -> str:
    stem = _matcher.strip_accents(os.path.splitext(os.path.basename(str(file_path or "")))[0]).lower()
    corpus_parts = [stem] + [_matcher.strip_accents(s).lower() for s in _collect_corpus_strings(inspect_result)]
    full_text = " \n ".join(corpus_parts)
    en_hits = len(_EN_KEYWORDS_RE.findall(full_text))
    if re.search(r"(?:^|[_\-\s])en(?:$|[_\-\s])", stem) or "english" in stem:
        en_hits += 2
    es_hits = len(_ES_KEYWORDS_RE.findall(full_text))
    if re.search(r"(?:^|[_\-\s])es(?:$|[_\-\s])", stem) or "espanol" in stem or "carta" in stem:
        es_hits += 2
    if en_hits > 0 and en_hits > es_hits:
        return "en"
    return "es"


def _infer_currency(file_path: str, inspect_result: dict | None = None) -> str:
    parts = [os.path.basename(str(file_path or ""))] + _collect_corpus_strings(inspect_result)
    full_text = " \n ".join(parts)
    if "€" in full_text or re.search(r"\bEUR\b", full_text, re.IGNORECASE):
        return "EUR"
    if re.search(r"\bUSD\b|US\s*\$", full_text, re.IGNORECASE):
        return "USD"
    return "MXN"


def _inspect_ai_as_design(file_path: str) -> dict:
    """Inspecciona un archivo .ai en modo offline y lo adapta al esquema inspect_result."""
    abs_path = os.path.abspath(str(file_path))
    fname = os.path.basename(abs_path)
    try:
        ai_info = illustrator_bridge.inspect_ai_document(abs_path, use_illustrator=False)
    except Exception as exc:
        return {
            "ok": False,
            "requires_illustrator": True,
            "file": abs_path,
            "filename": fname,
            "format": "AI",
            "width": 2480,
            "height": 3508,
            "dpi": 300.0,
            "color_mode": "CMYK",
            "page_count": 0,
            "pages": [],
            "layers": [],
            "text_layers": [],
            "text_frames": [],
            "groups": [{"name": "Pag 1", "path": "Pag 1", "visible": True, "effective_visible": True}],
            "artboards": [],
            "smart_objects": [],
            "warnings": [],
            "errors": [str(exc)],
            "error": str(exc),
        }

    ai_pages = ai_info.get("pages") or []
    if not ai_info.get("ok"):
        first = ai_pages[0] if ai_pages else {}
        error = str(ai_info.get("error") or "fallo inspeccion .ai")
        return {
            "ok": False,
            "requires_illustrator": bool(ai_info.get("requires_illustrator")),
            "file": abs_path,
            "filename": fname,
            "format": "AI",
            "width": int(first.get("width_px") or 2480),
            "height": int(first.get("height_px") or 3508),
            "dpi": 300.0,
            "color_mode": "CMYK",
            "page_count": len(ai_pages),
            "pages": ai_pages,
            "layers": [],
            "text_layers": [],
            "text_frames": [],
            "groups": [{"name": "Pag 1", "path": "Pag 1", "visible": True, "effective_visible": True}],
            "artboards": [],
            "smart_objects": [],
            "warnings": [],
            "errors": [error],
            "error": error,
        }

    first = ai_pages[0] if ai_pages else {}
    doc_w = int(first.get("width_px") or round(float(first.get("width_pt") or 595.28) * 300.0 / 72.0)) or 2480
    doc_h = int(first.get("height_px") or round(float(first.get("height_pt") or 841.89) * 300.0 / 72.0)) or 3508
    groups: list[dict] = []
    layers: list[dict] = []
    layer_idx = 0

    for p_idx, page in enumerate(ai_pages):
        page_name = "Pag %d" % (p_idx + 1)
        groups.append({
            "name": page_name,
            "path": page_name,
            "visible": True,
            "effective_visible": True,
        })
        page_lines = page.get("lines") or []
        seen_paths: dict[str, int] = {}
        for ln in page_lines:
            txt_clean = _clean(ln.get("text"))
            if not txt_clean:
                continue
            bbox = ln.get("bbox")
            font_name = str(ln.get("font_name") or ln.get("font") or "").strip()
            font_size = float(ln.get("font_size") or 0.0)
            if (not isinstance(bbox, dict)
                    or any(bbox.get(key) is None for key in ("left", "top", "right", "bottom"))
                    or not font_name or font_size <= 0):
                continue
            bbox = dict(bbox)
            raw_text = txt_clean + "\r"
            cmyk = list(ln.get("cmyk") or [0.0, 0.0, 0.0, 1.0])
            while len(cmyk) < 4:
                cmyk.append(0.0)
            bold = any(k in font_name.lower() for k in ("bold", "black", "heavy", "extrabold"))
            italic = any(k in font_name.lower() for k in ("italic", "oblique"))
            base_name = txt_clean[:60]
            base_path = "%s / %s" % (page_name, base_name)
            cnt = seen_paths.get(base_path, 0)
            seen_paths[base_path] = cnt + 1
            layer_path = base_path if cnt == 0 else ("%s (%d)" % (base_path, cnt + 1))
            tx = float(bbox.get("left", 0))
            ty = float(bbox.get("top", 0))
            style_runs = [{
                "index": 0,
                "start": 0,
                "end": len(raw_text),
                "substring": raw_text,
                "font_name": font_name,
                "font_size": font_size,
                "leading": round(font_size * 1.2, 3),
                "auto_leading": True,
                "faux_bold": bold,
                "faux_italic": italic,
                "tracking": 0,
                "fill_color": {
                    "Type": 1,
                    "Values": [1.0, float(cmyk[0]), float(cmyk[1]), float(cmyk[2]), float(cmyk[3])],
                    "space": "CMYK",
                },
            }]
            paragraph_runs = [{
                "start": 0,
                "end": len(raw_text),
                "justification": "left",
                "justification_code": 0,
            }]
            font_set = [{"Name": font_name, "Script": 0, "FontType": 1, "Synthetic": 0}]
            layers.append({
                "index": layer_idx,
                "name": base_name,
                "path": layer_path,
                "visible": True,
                "effective_visible": True,
                "bbox": bbox,
                "text": {
                    "transform": [1.0, 0.0, 0.0, 1.0, tx, ty],
                    "text": raw_text,
                    "engine": {
                        "style_runs": style_runs,
                        "paragraph_runs": paragraph_runs,
                        "font_set": font_set,
                    },
                },
            })
            layer_idx += 1

    if not groups:
        groups.append({"name": "Pag 1", "path": "Pag 1", "visible": True, "effective_visible": True})

    return {
        "ok": True,
        "requires_illustrator": False,
        "file": abs_path,
        "filename": fname,
        "format": "AI",
        "width": doc_w,
        "height": doc_h,
        "dpi": 300.0,
        "color_mode": "CMYK",
        "page_count": len(ai_pages),
        "pages": ai_pages,
        "layers": layers,
        "text_layers": list(layers),
        "text_frames": ai_info.get("text_frames") or [],
        "groups": groups,
        "artboards": [],
        "smart_objects": [],
        "warnings": [],
        "errors": [],
    }


def inspect_file(path, *args, **kwargs):
    if os.path.splitext(str(path))[1].lower() == ".ai":
        return _inspect_ai_as_design(path)
    return _raw_inspect_file(path, *args, **kwargs)


def _is_named_page_root(name: str) -> bool:
    nm = _clean(name)
    if not nm or _LEGACY_RE.search(nm):
        return False
    return bool(_PAGE_RE.match(nm) or _FACE_RE.match(nm))


def _is_decor_section_root(name: str) -> bool:
    nm = _clean(name)
    return bool(nm and _DECOR_ROOT_RE.fullmatch(nm))


def _page_root_label(name: str) -> str:
    """Etiqueta estable de un root con nombre: ``Pag N`` normalizado, cara limpia."""
    nm = _clean(name)
    m = _PAGE_RE.match(nm)
    if m:
        return "Pag %d" % int(m.group(1))
    m = _FACE_RE.match(nm)
    if m:
        num = m.group(2)
        return ("%s %d" % (m.group(1), int(num))) if num else m.group(1)
    return nm


def _child_text_layers(parent: str, child: str, layers: list) -> list:
    prefix = "%s / %s" % (parent, child)
    return [l for l in layers
            if l.get("text") and (_clean(l.get("path")) == prefix
                                  or _clean(l.get("path")).startswith(prefix + " / "))]


def _is_full_page_child(parent: str, child: str, layers: list,
                        width: float, height: float) -> bool:
    """Grupo hermano que es una pagina completa (estilo artboard) del menu."""
    texts = _child_text_layers(parent, child, layers)
    if not texts:
        return False
    if not any(extract_price_tokens((l.get("text") or {}).get("text") or "")
               for l in texts):
        return False
    if width <= 0 or height <= 0:
        return False
    prefix = "%s / %s" % (parent, child)
    xs, ys = [], []
    for l in layers:
        path = _clean(l.get("path"))
        if path != prefix and not path.startswith(prefix + " / "):
            continue
        bb = l.get("bbox") or {}
        if not bb:
            continue
        xs.extend((float(bb.get("left", 0)), float(bb.get("right", 0))))
        ys.extend((float(bb.get("top", 0)), float(bb.get("bottom", 0))))
    if not xs or not ys:
        return False
    return ((max(xs) - min(xs)) / width >= 0.65
            and (max(ys) - min(ys)) / height >= 0.65)


def _nested_pag_groups(inspect_result) -> list[tuple[str, str]]:
    """``[(etiqueta, ruta), ...]`` de paginas dentro de contenedores nivel 0.

    Casos:
      * ``Parent / Pag N`` clasico (Bebidas Impares / Pag 11).
      * Menus con secciones anidadas estilo Nonamore: un root visible
        ``NONNA`` con hermanos ocultos ``PORTADA``, ``PIZZA``, ``PASTA``...
        y un borrador oculto ``NONNA FINE`` que debe ignorarse. Las secciones
        hermanas de ``PORTADA``/``CONTRAPORTADA`` cuentan como paginas cuando
        cubren el lienzo y traen precios.
    """
    if not isinstance(inspect_result, dict):
        return []
    groups = inspect_result.get("groups") or []
    layers = inspect_result.get("layers") or []
    depth0 = [_clean(g.get("path")) for g in groups]
    depth0 += [_first_segment(l) for l in layers if " / " in (l.get("path") or "")]
    if any(_is_named_page_root(n) for n in depth0 if n and " / " not in n):
        return []

    children: OrderedDict[str, list] = OrderedDict()
    parent_visible: dict[str, bool] = {}
    for g in groups:
        path = _clean(g.get("path"))
        parts = path.split(" / ") if path else []
        if len(parts) == 1:
            parent_visible[parts[0]] = bool(g.get("visible", True))
            continue
        if len(parts) != 2:
            continue
        parent, child = parts
        if _LEGACY_RE.search(parent) or _LEGACY_RE.search(child):
            continue
        children.setdefault(parent, []).append((child, bool(g.get("visible", True))))

    width = float(inspect_result.get("width") or 0)
    height = float(inspect_result.get("height") or 0)
    candidates = []
    for parent, kids in children.items():
        has_face = any(_FACE_RE.match(child) for child, _vis in kids)
        pages = []
        for child, _vis in kids:
            if _is_decor_section_root(child):
                continue
            if _is_named_page_root(child):
                pages.append(child)
            elif has_face and not _GENERIC_GROUP_RE.fullmatch(child) \
                    and _is_full_page_child(parent, child, layers, width, height):
                pages.append(child)
        if pages:
            candidates.append((parent, pages))
    if not candidates:
        return []
    visible = [c for c in candidates if parent_visible.get(c[0], True)]
    chosen = visible or candidates

    def _face_rank(name: str) -> int:
        m = _FACE_RE.match(name)
        face = (m.group(1) or "").replace(" ", "").lower() if m else ""
        if face in ("portada", "frente"):
            return 0
        if face in ("contraportada", "reverso", "vuelta"):
            return 2
        return 1

    out, seen = [], set()
    for parent, pages in chosen:
        def _page_key(item):
            pos, name = item
            m = _PAGE_RE.match(_clean(name))
            return (_face_rank(name), int(m.group(1)) if m else 0, pos)

        for _pos, child in sorted(enumerate(pages), key=_page_key):
            full = "%s / %s" % (parent, child)
            if full in seen:
                continue
            seen.add(full)
            out.append((_page_root_label(child), full))
    return out


def _detect_structure(inspect_result: dict | None) -> str:
    if not isinstance(inspect_result, dict):
        return "single_page"
    if str(inspect_result.get("format") or "").upper() == "AI":
        return "ai_artboards"
    if inspect_result.get("artboards"):
        return "artboards"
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
    if any(_is_named_page_root(n) for n in roots) or _nested_pag_groups(inspect_result):
        return "pag_folders"
    return "single_page"


def _derive_brand_code(brand_name, file_path, conn) -> str:
    rows = conn.execute("SELECT code, name FROM brands").fetchall()
    by_code = {str(r[0]).strip().lower(): str(r[0]) for r in rows if r[0]}
    by_name = {str(r[1]).strip().lower(): str(r[0]) for r in rows if r[1]}
    raw_label = str(brand_name or "").strip()
    if raw_label:
        key = raw_label.lower()
        if key in by_code:
            return by_code[key]
        if key in by_name:
            return by_name[key]
        base = re.sub(r"[^A-Za-z0-9]", "", raw_label).upper()[:8]
    else:
        stem = os.path.splitext(os.path.basename(str(file_path)))[0].strip()
        if stem.lower() in by_name:
            return by_name[stem.lower()]
        base = re.sub(r"[^A-Za-z0-9]", "", stem.split()[0] if stem.split() else "").upper()[:8]
    base = base or "NEW"
    # Si el prefijo de 8 caracteres ya pertenece a otra marca con distinto nombre
    # (p. ej. dos archivos "Sin título - ..."), crear un código único en lugar de fusionarlos.
    if base.lower() not in by_code:
        return base
    n = 2
    while True:
        cand = f"{base[:max(1, 8 - len(str(n)))]}{n}"
        if cand.lower() not in by_code:
            return cand
        n += 1


def _layer_in_rect(layer: dict, rect: dict | None) -> bool:
    if not isinstance(rect, dict):
        return False
    bbox = layer.get("bbox") or {}
    if bbox and bbox.get("left") is not None and bbox.get("top") is not None:
        cx = 0.5 * (float(bbox.get("left", 0)) + float(bbox.get("right", bbox.get("left", 0))))
        cy = 0.5 * (float(bbox.get("top", 0)) + float(bbox.get("bottom", bbox.get("top", 0))))
        return (rect["left"] <= cx <= rect["right"]) and (rect["top"] <= cy <= rect["bottom"])
    tr = (layer.get("text") or {}).get("transform")
    if isinstance(tr, (list, tuple)) and len(tr) >= 6:
        tx, ty = float(tr[4]), float(tr[5])
        return (rect["left"] <= tx <= rect["right"]) and (rect["top"] <= ty <= rect["bottom"])
    return False


def _inspect_root_folders(inspect_result: dict | None) -> list:
    """Un registro por root top-level (en orden) para la pregunta de capas."""
    if not isinstance(inspect_result, dict):
        return []
    groups = inspect_result.get("groups") or []
    layers = [l for l in (inspect_result.get("layers") or []) if l.get("text")]
    roots, visible = [], {}
    for g in groups:
        path = _clean(g.get("path"))
        if path and " / " not in path and path not in visible:
            visible[path] = bool(g.get("visible", True))
            roots.append(path)
    for l in layers:
        first = _first_segment(l)
        if first and " / " in (l.get("path") or "") and first not in visible:
            visible[first] = True
            roots.append(first)
    out = []
    for name in roots:
        root_layers = [l for l in layers if _first_segment(l) == name]
        text_layers = len(root_layers)
        price_layers = sum(
            1 for l in root_layers
            if extract_price_tokens(((l.get("text") or {}).get("text") or ""))
        )
        is_legacy = bool(_LEGACY_RE.search(name))
        out.append({
            "name": name,
            "visible": bool(visible.get(name, True)),
            "text_layers": text_layers,
            "price_layers": price_layers,
            "is_legacy": is_legacy,
            "default_selected": (not is_legacy) and (price_layers > 0 or text_layers > 0),
        })
    return out


def _group_pages(inspect_result: dict, page_mode=None, page_folders=None) -> list:
    """``[(pagina, [layers], root), ...]`` segun regla de agrupado inteligente."""
    groups = inspect_result.get("groups") or []
    layers = [l for l in (inspect_result.get("layers") or []) if l.get("text")]

    if page_mode == "single_page":
        return [("Página 1", layers, None)]

    artboards = inspect_result.get("artboards") or []
    if artboards and page_mode not in ("single_page", "root_folders"):
        pages = []
        assigned_ids = set()
        ab_entries = []
        for idx, ab in enumerate(artboards, start=1):
            ab_name = _clean(ab.get("name")) or ("Pag %d" % idx)
            ab_path = _clean(ab.get("path")) or ab_name
            ab_root = ab_path.split(" / ")[0].strip()
            ab_layers = []
            for l in layers:
                lpath = _clean(l.get("path"))
                if _first_segment(l) == ab_root or lpath == ab_path or lpath.startswith(ab_path + " / "):
                    ab_layers.append(l)
                    assigned_ids.add(id(l))
            ab_entries.append([ab_name, ab_layers, ab_root, ab.get("rect")])
        for l in layers:
            if id(l) in assigned_ids:
                continue
            for entry in ab_entries:
                if _layer_in_rect(l, entry[3]):
                    entry[1].append(l)
                    assigned_ids.add(id(l))
                    break
        for ab_name, ab_layers, ab_root, _rect in ab_entries:
            pages.append((ab_name, ab_layers, ab_root))
        return pages

    roots = []
    for g in groups:
        path = _clean(g.get("path"))
        if path and " / " not in path and path not in roots:
            roots.append(path)
    for l in layers:
        first = _first_segment(l)
        if first and " / " in (l.get("path") or "") and first not in roots:
            roots.append(first)

    if page_mode == "root_folders":
        if isinstance(page_folders, (list, tuple)) and len(page_folders) > 0:
            allowed = list(page_folders)
        else:
            allowed = [r["name"] for r in _inspect_root_folders(inspect_result)
                       if not r["is_legacy"] and r["text_layers"] > 0]
        pages = [(name, [l for l in layers if _first_segment(l) == name], name)
                 for name in allowed]
        return pages or [("Página 1", layers, None)]

    named_roots = [n for n in roots if _is_named_page_root(n)]
    root_visible = {n: bool(next((g.get("visible", True) for g in groups
                                  if _clean(g.get("path")) == n), True))
                    for n in roots}
    artboard_roots = [n for n in roots
                      if root_visible[n] and not _is_decor_section_root(n)
                      and any(_has_visible_price(l, groups)
                              for l in layers
                              if _first_segment(l) == n)]
    if named_roots:
        extra = [n for n in artboard_roots if n not in named_roots]
        return [(_page_root_label(root),
                 [l for l in layers if _first_segment(l) == root], root)
                for root in named_roots + extra]

    if page_mode != "single_page":
        nested = _nested_pag_groups(inspect_result)
        if nested:
            return [(label,
                     [l for l in layers
                      if _clean(l.get("path")) == full
                      or _clean(l.get("path")).startswith(full + " / ")],
                     full)
                    for label, full in nested]

    if artboard_roots:
        pages = [(n, [l for l in layers if _first_segment(l) == n], n)
                 for n in artboard_roots]
        loose = [l for l in layers if _first_segment(l) not in artboard_roots]
        if loose:
            pages.append(("Página 1", loose, None))
        return pages

    return [("Página 1", layers, None)]


def _layer_active(layer: dict, groups: list, page_root) -> bool:
    """Visibilidad efectiva; un root de pagina explicito se exime aunque este oculto."""
    if not is_layer_active_in_page(layer, groups, page_root=page_root):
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
    records = []
    for l in layers:
        try:
            records.append((l, _matcher.line_records(l)))
        except Exception:
            continue
    body_size = _matcher._document_body_size([r for _l, recs in records for r in recs])
    price_boxes = _matcher._price_boxes(layers)
    for l, recs in records:
        if not _matcher._is_heading_layer(l, recs, body_size, price_boxes):
            continue
        txt = _clean(" ".join(r.get("text") for r in recs if r.get("text")))
        # Sin group_match: un platillo cuyo nombre coincide con su grupo
        # (``Lechero``) no es seccion; solo vocabulario o grupo de titulo.
        if txt and not _is_junk_text(txt, for_heading=True) \
                and _matcher.is_section_heading_text(
                    txt, l.get("path") or "", allow_group_match=False):
            path = l.get("path") or ""
            page_key = _matcher.page_of(path) or _clean(path.split(" / ")[0])
            sizes = [float(r.get("size") or 0) for r in recs
                     if str(r.get("text") or "").strip()]
            out.append({"text": txt, "bbox": l.get("bbox") or {},
                        "page": page_key,
                        "size": max(sizes) if sizes else 0})
    # Titulos partidos en dos capas (``bebidas``+``calientes``,
    # ``DE LA``+``caSA``, ``Jugos``+``fruta``) quedan como un solo heading.
    merged = _matcher._merge_heading_entries(out)
    return [{"text": h["text"], "bbox": h.get("bbox") or {}} for h in merged]


def _section_for(path: str, bbox: dict, headings: list, page_name: str) -> str:
    box = bbox or {}
    top = float(box.get("top", 0) or 0)
    candidates = []
    box_cy = 0.5 * (top + float(box.get("bottom", top) or top))
    for h in headings:
        hb = h.get("bbox") or {}
        if not hb:
            continue
        bottom = float(hb.get("bottom", 0) or 0)
        height = max(1.0, bottom - float(hb.get("top", 0) or 0))
        center = 0.5 * (float(hb.get("top", 0) or 0) + bottom)
        if bottom > top + max(60.0, 0.6 * height) or center > box_cy + 10:
            continue
        overlap = max(0.0, min(float(hb.get("right", 0)), float(box.get("right", 0)))
                      - max(float(hb.get("left", 0)), float(box.get("left", 0))))
        gap = max(float(hb.get("left", 0)) - float(box.get("right", 0)),
                  float(box.get("left", 0)) - float(hb.get("right", 0)), 0.0)
        # Sin rechazo por hueco horizontal: un titulo a todo ancho de pagina
        # tambien aplica a la columna derecha (Hospitales Pag 9/11). El
        # desempate de abajo prefiere el heading con solape de columna.
        candidates.append((bottom, overlap, gap, h))
    if candidates:
        nearest = max(item[0] for item in candidates)
        best = min((item for item in candidates if item[0] >= nearest - 80.0),
                   key=lambda item: (-item[1], item[2]))[3]
        return best["text"]
    parts = [_clean(p) for p in (path or "").split(" / ")]
    for seg in parts[1:-1]:
        if (seg and not _GENERIC_GROUP_RE.match(seg)
                and not _SECTION_PATH_SKIP_RE.fullmatch(seg)
                and not _NON_DISH_PATH_SEG_RE.fullmatch(seg)
                and not _is_junk_text(seg, for_heading=True)):
            return seg
    return _page_root_label(page_name)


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
            warnings.append(
                "Objeto inteligente enlazado faltante ('%s'): es un arte "
                "vinculado desde otro archivo que no está en esta PC (si es un "
                "logo o adorno ignóralo si ya se ve; si contiene precios o falta "
                "en el arte, copia '%s' junto a la carta o en Photoshop usa "
                "Capa > Objeto inteligente > Incrustar)." % (label, label))
    return warnings


# --------------------------------------------------------------------------- #
# Vista previa automatica al importar (manifest compilado o extractor TIFF)    #
# --------------------------------------------------------------------------- #
_PREVIEW_MAX_PX = 1600


def _file_slug(path) -> str:
    stem = os.path.splitext(os.path.basename(str(path)))[0]
    slug = "_".join(re.sub(r"[^a-z0-9]+", " ", _clean(stem).lower()).split())
    return slug or "carta"


def compiled_template_dir(compiled_root, base_slug, template_id) -> str:
    """Carpeta compilada propia de la plantilla, sin pisar a una sucursal homonima.

    Dos sucursales con el mismo nombre de archivo (Puebla/carta.psd y
    Teziutlan/carta.psd) comparten `_file_slug`. Si `compiled/<slug>` ya tiene
    un manifest de OTRA plantilla, se usa `compiled/<slug>_t<id>`.
    """
    root = os.path.abspath(str(compiled_root))
    own = os.path.join(root, str(base_slug))
    try:
        with open(os.path.join(own, "manifest.json"), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        data = None
    try:
        existing_tid = (data.get("template") or {}).get("id")
        existing_tid = int(existing_tid) if existing_tid is not None else None
    except (AttributeError, TypeError, ValueError):
        existing_tid = None
    if existing_tid is not None and existing_tid != int(template_id):
        return os.path.join(root, "%s_t%d" % (base_slug, int(template_id)))
    return own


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


# Version del compositor nativo de fondos. Un manifest/pagina con version menor
# se recompila al abrir la vista previa (aislamiento de paginas + ICC actuales).
from .exporter.native_compositor import COMPOSITOR_VERSION


def stamp_compositor_version(manifest_path: str, page_slug: str | None = None) -> bool:
    """Marca en disco que el fondo lo genero el compositor actual.

    Relee el manifest porque ``compile_single_page_preview_native`` acaba de
    reescribirlo; el guardado es atomico (regla 5).
    """
    try:
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (OSError, ValueError):
        return False
    if not isinstance(manifest, dict):
        return False
    manifest["compositor_version"] = COMPOSITOR_VERSION
    wanted = _clean(page_slug).lower()
    wanted_digits = "".join(ch for ch in wanted if ch.isdigit())
    for page in manifest.get("pages") or []:
        if not isinstance(page, dict):
            continue
        names = {_clean(page.get("slug")).lower(), _clean(page.get("name")).lower()}
        page_digits = "".join(ch for ch in _clean(page.get("name")) if ch.isdigit())
        if wanted and (wanted in names or (wanted_digits and page_digits == wanted_digits)):
            page["compositor_version"] = COMPOSITOR_VERSION
    _write_manifest_atomic(manifest_path, manifest)
    return True


def _source_signature(file_path: str) -> dict:
    """Firma del maestro para invalidar manifests viejos (tamano + mtime)."""
    try:
        st = os.stat(file_path)
    except OSError:
        return {}
    return {"source_size": int(st.st_size), "source_mtime_ns": int(st.st_mtime_ns)}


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


_BLANK_COMPOSITE_WARNING = (
    "Este archivo se guardó en Photoshop con las páginas ocultas o sin "
    "'Maximizar compatibilidad', por lo que no incluye imagen de vista previa. "
    "Tus platillos y precios sí se importaron correctamente."
)


def _is_blank_composite(image: Image.Image) -> bool:
    try:
        w, h = image.size
        if w > 128 or h > 128:
            image = image.resize((min(128, max(1, w)), min(128, max(1, h))),
                                 Image.Resampling.NEAREST)
        arr = np.asarray(image.convert("RGB"), dtype=np.float32)
    except Exception:
        return False
    return bool(arr.size) and float(arr.mean()) > 251.0 and float(arr.std()) < 3.0


def _is_blank_composite_array(arr: np.ndarray, mode: str = "CMYK") -> bool:
    if not arr.size:
        return False
    h, w = arr.shape[:2]
    sy = max(1, h // 128)
    sx = max(1, w // 128)
    sample = np.ascontiguousarray(arr[::sy, ::sx])
    return _is_blank_composite(Image.fromarray(sample, mode=mode))


def _psd_embedded_thumbnail(file_path: str):
    from io import BytesIO
    try:
        with Image.open(file_path) as im:
            raw = im.info.get("thumbnail")
            if isinstance(raw, (bytes, bytearray)) and raw:
                thumb = Image.open(BytesIO(bytes(raw)))
                thumb.load()
                return thumb.copy() if thumb.mode == "CMYK" else thumb.convert("RGB")
    except Exception:
        pass
    return None


def _has_icc_warning(warnings) -> bool:
    return any(("perfil ICC" in str(w)) or ("FOGRA39" in str(w))
               for w in (warnings or []))


def _apply_blank_background_status(manifest: dict, status: dict,
                                   warnings: list | None = None) -> None:
    if not status.get("background_blank"):
        return
    warning = status.get("preview_warning") or _BLANK_COMPOSITE_WARNING
    manifest["background_blank"] = True
    manifest["preview_warning"] = warning
    manifest.setdefault("warnings", []).append(warning)
    if warnings is not None and warning not in warnings:
        warnings.append(warning)


def _load_preview_composite(file_path: str, inspected: dict | None = None,
                            status: dict | None = None):
    """Carga el composite del archivo para generar vistas previas (ruta rapida TIFF o Pillow).

    ``status`` recibe ``background_blank`` / ``preview_warning`` cuando el
    composite extraido es blanco puro (PSD guardado sin vista previa visible).
    """
    fast = _fast_tiff_preview_extract(file_path, _PREVIEW_MAX_PX)
    result = None
    if fast is not None:
        image, dpi, scale, icc = fast
        if image.mode == "CMYK":
            if not icc:
                icc = _default_cmyk_icc()
        elif image.mode != "RGB":
            if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
                rgba = image.convert("RGBA")
                white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                image = Image.alpha_composite(white, rgba).convert("RGB")
            else:
                image = image.convert("RGB")
        result = (image, dpi, scale, icc)

    if result is None:
        prev_max = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = None
        try:
            with Image.open(file_path) as im:
                source_mode = im.mode
                dpi = _image_dpi(im)
                icc = im.info.get("icc_profile")
                if source_mode == "CMYK":
                    image = im.copy()
                    if not icc:
                        icc = _default_cmyk_icc()
                else:
                    if source_mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
                        rgba = im.convert("RGBA")
                        white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                        image = Image.alpha_composite(white, rgba).convert("RGB")
                    else:
                        image = im.convert("RGB")
                result = (image, dpi, 1.0, icc)
        except Exception:
            w = int((inspected or {}).get("width") or 800)
            h = int((inspected or {}).get("height") or 1000)
            dpi = float((inspected or {}).get("dpi") or 300.0)
            if (inspected or {}).get("color_mode") == "RGB":
                image = Image.new("RGB", (max(1, w), max(1, h)), (255, 255, 255))
                icc = None
            else:
                image = Image.new("CMYK", (max(1, w), max(1, h)), (0, 0, 0, 0))
                icc = _default_cmyk_icc()
            result = (image, dpi, 1.0, icc)
        finally:
            Image.MAX_IMAGE_PIXELS = prev_max

    image, dpi, scale, icc = result
    if _is_blank_composite(image):
        thumb = _psd_embedded_thumbnail(file_path)
        if thumb is not None and not _is_blank_composite(thumb):
            image = thumb
        else:
            # Respaldo nativo 0% Photoshop: renderiza capas directamente para .psb,
            # PSD sin 'Maximizar compatibilidad' o archivos guardados con paginas ocultas.
            recovered = _native_render_fallback_composite(file_path, inspected)
            if recovered is not None:
                image, dpi, scale, icc = recovered
            elif status is not None:
                status["background_blank"] = True
                status["preview_warning"] = _BLANK_COMPOSITE_WARNING
    return image, dpi, scale, icc


def _native_render_fallback_composite(file_path: str, inspected: dict | None = None):
    """Renderiza una vista previa real desde las capas binarias cuando el composite
    del archivo falta o esta en blanco (.psb, sin Maximizar compatibilidad, paginas ocultas)."""
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in (".tif", ".tiff", ".psd", ".psb"):
        return None
    try:
        from autocarta.exporter import native_compositor as NC
        doc = NC.open_layered_document(file_path)
        if not doc.records or doc.width <= 0 or doc.height <= 0:
            return None
        arr = NC.render_page_native(doc)
        im = Image.fromarray(arr, mode="CMYK" if doc.color_mode == "CMYK" else "RGB")
        if _is_blank_composite(im):
            # Si todas las paginas/grupos estaban ocultos al guardar, activa el primer grupo no-legacy
            legacy_words = ("viejo", "antiguo", "old", "baja")
            cand_pages = [
                g["name"] for g in (doc.groups or [])
                if " / " not in (g.get("path") or "")
                and g.get("name")
                and not any(w in g["name"].lower() for w in legacy_words)
            ]
            all_set = set(cand_pages)
            for pname in cand_pages:
                arr2 = NC.render_page_native(doc, page_name=pname, all_page_names=all_set)
                im2 = Image.fromarray(arr2, mode="CMYK" if doc.color_mode == "CMYK" else "RGB")
                if not _is_blank_composite(im2):
                    im = im2
                    break
        if _is_blank_composite(im):
            return None
        icc = doc.icc_profile
        if im.mode == "CMYK" and not icc:
            icc = _default_cmyk_icc()
        dpi = float(doc.dpi or (inspected or {}).get("dpi") or 300.0)
        return (im, dpi, 1.0, icc)
    except Exception:
        return None


def _save_preview_cmyk_tif(image: Image.Image, bg_path: str, dpi: float,
                           base_scale: float, icc) -> dict:
    w, h = image.size
    extra_scale = min(1.0, float(_PREVIEW_MAX_PX) / max(w, h))
    if extra_scale < 1.0:
        new_w = max(1, int(round(w * extra_scale)))
        new_h = max(1, int(round(h * extra_scale)))
        image = image.resize((new_w, new_h), Image.Resampling.BILINEAR)
    else:
        new_w, new_h = w, h
    total_scale = base_scale * extra_scale
    effective_dpi = round(dpi * total_scale, 4) if total_scale < 1.0 else dpi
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
            "dpi": effective_dpi, "color_mode": image.mode, "icc_name": icc_name,
            "scale": total_scale,
            "source_dpi": round(float(dpi), 2),
            "source_width": int(round(w / base_scale)) if base_scale else w,
            "source_height": int(round(h / base_scale)) if base_scale else h,
            "preview_scale": float(total_scale)}


def _preview_scale_meta(info: dict) -> dict:
    return {
        "source_dpi": float(info.get("source_dpi") or 300.0),
        "source_width": int(info.get("source_width") or info.get("width") or 0),
        "source_height": int(info.get("source_height") or info.get("height") or 0),
        "preview_scale": float(info.get("scale") or 1.0),
    }


def _extract_preview_background(file_path: str, out_dir: str,
                                 inspected: dict | None = None,
                                 status: dict | None = None) -> dict:
    """Escribe ``pag_01_bg.tif`` (RGB/CMYK <=1600 px, con ICC) y su geometria."""
    bg_path = os.path.join(out_dir, "pag_01_bg.tif")
    image, dpi, base_scale, icc = _load_preview_composite(
        file_path, inspected, status=status)
    return _save_preview_cmyk_tif(image, bg_path, dpi, base_scale, icc)


def _page_slug(page_name: str, idx: int) -> str:
    match = _PAGE_RE.match(_clean(page_name) or "")
    if match:
        return "pag%d" % int(match.group(1))
    return re.sub(r"[^a-z0-9]+", "", (_clean(page_name) or "").lower()) or ("pag%d" % idx)



def _rel_manifest_path(manifest_path: str, compiled_root) -> str:
    abs_manifest = os.path.abspath(str(manifest_path))
    if compiled_root:
        abs_root = os.path.abspath(str(compiled_root))
        try:
            if os.path.commonpath([abs_root, abs_manifest]) == abs_root:
                return os.path.relpath(abs_manifest, abs_root).replace("\\", "/")
        except ValueError:
            pass
    return abs_manifest.replace("\\", "/")


def _normalize_style_runs_for_manifest(runs: list | None, raw_text: str) -> list[dict]:
    if not runs:
        return [{
            "index": 0,
            "start": 0,
            "end": len(raw_text),
            "substring": raw_text,
            "font_name": "ArialMT",
            "font_size": 40.0,
            "leading": 48.0,
            "auto_leading": True,
            "faux_bold": False,
            "faux_italic": False,
            "tracking": 0,
            "fill_color": {"Type": 1, "Values": [1.0, 0.0, 0.0, 0.0, 1.0], "space": "CMYK"},
        }]
    out = []
    for idx, r in enumerate(runs):
        rc = dict(r)
        rc.setdefault("index", idx)
        rc.setdefault("start", 0)
        rc.setdefault("end", len(raw_text))
        rc.setdefault("font_name", "ArialMT")
        rc.setdefault("font_size", 40.0)
        fc = dict(rc.get("fill_color") or {})
        vals = list(fc.get("Values") or [])
        if len(vals) == 4:
            # RGB [alpha, R, G, B] -> CMYK [alpha, C, M, Y, K]
            rv, gv, bv = float(vals[1]), float(vals[2]), float(vals[3])
            kv = 1.0 - max(rv, gv, bv)
            if kv >= 1.0 - 1e-6:
                cmyk_vals = [float(vals[0]), 0.0, 0.0, 0.0, 1.0]
            else:
                denom = 1.0 - kv
                cmyk_vals = [
                    float(vals[0]),
                    round((1.0 - rv - kv) / denom, 4),
                    round((1.0 - gv - kv) / denom, 4),
                    round((1.0 - bv - kv) / denom, 4),
                    round(kv, 4),
                ]
            fc["Values"] = cmyk_vals
            fc["space"] = "CMYK"
        elif len(vals) < 5:
            fc["Values"] = [1.0, 0.0, 0.0, 0.0, 1.0]
            fc["space"] = "CMYK"
        rc["fill_color"] = fc
        out.append(rc)
    return out


def _slot_manifest_dict(slot: dict) -> dict:
    keep = (
        "id", "slot_key", "page_name", "layer_index", "layer_path", "layer_name",
        "layer_visible", "is_inline", "line_index", "token_start", "token_end",
        "amount_start", "amount_end", "prefix", "original_token", "original_amount",
        "detected_amount", "suffix", "expected_line_context", "layer_text_sha256", "product_id",
        "price_label", "confidence", "status", "matched_dish_text", "dish_layer_path",
        "bbox_json",
    )
    return {k: slot.get(k) for k in keep}


def _build_price_layers_for_page(
    page_slots: list[dict],
    layers_by_index: dict[int, dict],
    bg_scale: float,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    clean_background: bool = False,
    groups: list | None = None,
    page_root: str | None = None,
) -> list[dict]:
    if not page_slots:
        return []
    slots_by_layer: OrderedDict[int, list[dict]] = OrderedDict()
    for s in page_slots:
        li = s.get("layer_index")
        if li is None:
            continue
        slots_by_layer.setdefault(int(li), []).append(s)

    price_layers: list[dict] = []
    for li, l_slots in slots_by_layer.items():
        layer = layers_by_index.get(li)
        if layer is None or not is_layer_active_in_page(
                layer, groups or [], page_root=page_root):
            continue
        t_obj = layer.get("text") or {}
        eng = t_obj.get("engine") or {}
        raw_text = str(t_obj.get("text") or "")
        orig_bbox = layer.get("bbox") or {}
        scaled_bbox = {
            "top": int(round((float(orig_bbox.get("top", 0)) - offset_y) * bg_scale)),
            "left": int(round((float(orig_bbox.get("left", 0)) - offset_x) * bg_scale)),
            "bottom": int(round((float(orig_bbox.get("bottom", 0)) - offset_y) * bg_scale)),
            "right": int(round((float(orig_bbox.get("right", 0)) - offset_x) * bg_scale)),
        }
        orig_tr = list(
            t_obj.get("transform")
            or [1.0, 0.0, 0.0, 1.0, float(orig_bbox.get("left", 0)), float(orig_bbox.get("top", 0))]
        )
        if len(orig_tr) < 6:
            orig_tr = [1.0, 0.0, 0.0, 1.0, float(orig_bbox.get("left", 0)), float(orig_bbox.get("top", 0))]
        scaled_tr = [
            round(float(orig_tr[0]) * bg_scale, 6),
            round(float(orig_tr[1]) * bg_scale, 6),
            round(float(orig_tr[2]) * bg_scale, 6),
            round(float(orig_tr[3]) * bg_scale, 6),
            round((float(orig_tr[4]) - offset_x) * bg_scale, 4),
            round((float(orig_tr[5]) - offset_y) * bg_scale, 4),
        ]
        style_runs = _normalize_style_runs_for_manifest(eng.get("style_runs"), raw_text)
        paragraph_runs = list(
            eng.get("paragraph_runs")
            or [{"start": 0, "end": len(raw_text), "justification": "left", "justification_code": 0}]
        )
        font_set = list(eng.get("font_set") or [])
        # shape_type/box_bounds: box_bounds va en coords locales pre-transform,
        # por eso NO se escala (igual que font_size); lo escala el transform.
        shape_type = eng.get("shape_type")
        box_bounds = eng.get("box_bounds")
        pl_entry = {
            "layer_index": int(li),
            "layer_path": layer.get("path"),
            "layer_name": layer.get("name"),
            "visible": True,
            "effective_visible": True,
            "composite_inpaint": (not clean_background),
            "bbox": scaled_bbox,
            "transform": scaled_tr,
            "text": raw_text,
            "style_runs": style_runs,
            "paragraph_runs": paragraph_runs,
            "font_set": font_set,
            "effects": layer.get("effects"),
            "slots": [_slot_manifest_dict(s) for s in l_slots],
        }
        if shape_type is not None:
            pl_entry["shape_type"] = shape_type
        if box_bounds is not None:
            pl_entry["box_bounds"] = box_bounds
        price_layers.append(pl_entry)
    return price_layers


def _rasterize_ai_preview_pages(file_path: str, out_dir: str, inspected: dict | None = None) -> list[dict]:
    """Rasteriza cada pagina/artboard de un .ai en CMYK <= _PREVIEW_MAX_PX con perfil Coated FOGRA39."""
    icc = _default_cmyk_icc()
    infos: list[dict] = []
    try:
        import pymupdf  # type: ignore

        with pymupdf.open(file_path) as doc:
            for idx, page in enumerate(doc, start=1):
                w_pt = max(1.0, float(page.rect.width))
                h_pt = max(1.0, float(page.rect.height))
                w_300 = w_pt * 300.0 / 72.0
                h_300 = h_pt * 300.0 / 72.0
                scale = min(1.0, float(_PREVIEW_MAX_PX) / max(w_300, h_300))
                eff_dpi = 300.0 * scale
                mat = pymupdf.Matrix(eff_dpi / 72.0, eff_dpi / 72.0)
                pix = page.get_pixmap(matrix=mat, colorspace=pymupdf.csCMYK, alpha=False)
                im = Image.frombytes("CMYK", (pix.width, pix.height), pix.samples)
                bg_name = "pag_%02d_bg.tif" % idx
                bg_path = os.path.join(out_dir, bg_name)
                save_kwargs = {
                    "format": "TIFF",
                    "compression": "tiff_lzw",
                    "dpi": (round(eff_dpi, 4), round(eff_dpi, 4)),
                }
                if icc:
                    save_kwargs["icc_profile"] = bytes(icc)
                im.save(bg_path, **save_kwargs)
                try:
                    icc_name = _icc.icc_name(bytes(icc)) if icc else ""
                except Exception:
                    icc_name = ""
                infos.append({
                    "path": bg_path,
                    "width": pix.width,
                    "height": pix.height,
                    "dpi": round(eff_dpi, 4),
                    "color_mode": "CMYK",
                    "icc_name": icc_name,
                    "scale": scale,
                    "source_dpi": 300.0,
                    "source_width": int(round(pix.width / scale)) if scale else pix.width,
                    "source_height": int(round(pix.height / scale)) if scale else pix.height,
                    "preview_scale": float(scale),
                })
    except Exception:
        pass

    if not infos:
        w = int((inspected or {}).get("width") or 800)
        h = int((inspected or {}).get("height") or 1000)
        im = Image.new("CMYK", (max(1, w), max(1, h)), (0, 0, 0, 0))
        bg_path = os.path.join(out_dir, "pag_01_bg.tif")
        infos.append({**_save_preview_cmyk_tif(im, bg_path, 300.0, 1.0, icc),
                      "raster_failed": True})
    return infos


def _build_preview_manifest(compiled_root, template_id, file_path, template,
                            meta: dict, inspected: dict | None = None,
                            prepared_slots: list | None = None,
                            grouped_pages: list | None = None,
                            compile_multipage_native: bool = False,
                            warnings: list | None = None) -> str | None:
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in (".tif", ".tiff", ".psd", ".psb", ".ai"):
        return None
    out_dir = compiled_template_dir(compiled_root, _file_slug(file_path),
                                    template_id)
    os.makedirs(out_dir, exist_ok=True)

    layers_by_index = {
        int(l["index"]): l
        for l in ((inspected or {}).get("layers") or [])
        if l.get("index") is not None
    }
    all_slots = [s for s in (prepared_slots or []) if s.get("layer_index") is not None]

    if ext == ".ai":
        ai_infos = _rasterize_ai_preview_pages(file_path, out_dir, inspected=inspected)
        if any(i.get("raster_failed") for i in ai_infos):
            msg = ("No se pudo rasterizar el .ai: la vista previa quedó vacía. "
                   "Tus platillos y precios sí se importaron.")
            if warnings is not None and msg not in warnings:
                warnings.append(msg)
        manifest_pages = []
        for idx, info in enumerate(ai_infos, start=1):
            p_name = "Pag %d" % idx
            if len(ai_infos) == 1:
                p_slots = all_slots
            else:
                p_slots = [s for s in all_slots if s.get("page_name") == p_name]
            p_layers = _build_price_layers_for_page(
                p_slots, layers_by_index, float(info.get("scale") or 1.0),
                groups=(inspected or {}).get("groups") or [],
            )
            manifest_pages.append({
                "name": p_name,
                "slug": "pag%d" % idx,
                "compositor_version": COMPOSITOR_VERSION,
                "background": os.path.basename(info["path"]),
                "background_exists": True,
                "background_info": {
                    "width": info["width"], "height": info["height"],
                    "dpi": info["dpi"], "color_mode": info["color_mode"],
                    "icc_profile_name": info["icc_name"],
                    "source_dpi": float(info.get("source_dpi") or 300.0),
                },
                "price_layers": p_layers,
            })
        first_info = ai_infos[0]
        color_mode = first_info.get("color_mode") or (inspected or {}).get("color_mode") or "CMYK"
        manifest = {
            "manifest_version": 1,
            "compositor_version": COMPOSITOR_VERSION,
            "generated_by": "autocarta.onboarding",
            **_source_signature(file_path),
            "template": {
                "id": int(template_id),
                "name": os.path.basename(file_path),
                "brand_id": template.get("brand_id"),
                "variant_id": template.get("variant_id"),
                "menu_type": template.get("menu_type"),
                "source_name": os.path.basename(file_path),
            },
            "width": first_info["width"], "height": first_info["height"],
            "dpi": first_info["dpi"],
            "color_mode": color_mode, "icc_profile_name": first_info["icc_name"],
            **_preview_scale_meta(first_info),
            "pages": manifest_pages,
        }
        manifest_path = os.path.join(out_dir, "manifest.json")
        _write_manifest_atomic(manifest_path, manifest)
        meta["compiled_manifest"] = _rel_manifest_path(manifest_path, compiled_root)
        meta["compiled_pages"] = len(manifest_pages)
        return manifest_path

    artboards = [ab for ab in ((inspected or {}).get("artboards") or [])
                 if isinstance(ab.get("rect"), dict)]
    if artboards:
        bg_status: dict = {}
        base_im, dpi, base_scale, icc = _load_preview_composite(
            file_path, inspected, status=bg_status)
        comp_w, comp_h = base_im.size
        manifest_pages = []
        first_info = None
        for idx, ab in enumerate(artboards, start=1):
            rect = ab["rect"]
            x0 = max(0, min(comp_w, int(round(rect["left"] * base_scale))))
            y0 = max(0, min(comp_h, int(round(rect["top"] * base_scale))))
            x1 = max(x0, min(comp_w, int(round(rect["right"] * base_scale))))
            y1 = max(y0, min(comp_h, int(round(rect["bottom"] * base_scale))))
            if x1 > x0 and y1 > y0:
                crop_im = base_im.crop((x0, y0, x1, y1))
            else:
                cw = max(1, int(round(rect.get("width", 100) * base_scale)))
                ch = max(1, int(round(rect.get("height", 100) * base_scale)))
                blank_color = (255, 255, 255) if base_im.mode == "RGB" else (0, 0, 0, 0)
                crop_im = Image.new(base_im.mode, (cw, ch), blank_color)
            bg_name = "pag_%02d_bg.tif" % idx
            bg_path = os.path.join(out_dir, bg_name)
            info = _save_preview_cmyk_tif(crop_im, bg_path, dpi, base_scale, icc)
            if first_info is None:
                first_info = info
            ab_name = _clean(ab.get("name")) or ("Pag %d" % idx)
            if len(artboards) == 1:
                p_slots = all_slots
            else:
                p_slots = [s for s in all_slots if s.get("page_name") in (ab_name, "Pag %d" % idx)]
            p_layers = _build_price_layers_for_page(
                p_slots,
                layers_by_index,
                float(info.get("scale") or 1.0),
                offset_x=float(rect.get("left", 0.0)),
                offset_y=float(rect.get("top", 0.0)),
                groups=(inspected or {}).get("groups") or [],
            )
            manifest_pages.append({
                "name": ab_name,
                "slug": "pag%d" % idx,
                "compositor_version": COMPOSITOR_VERSION,
                "rect": dict(rect),
                "background": os.path.basename(info["path"]),
                "background_exists": True,
                "background_info": {
                    "width": info["width"], "height": info["height"],
                    "dpi": info["dpi"], "color_mode": info["color_mode"],
                    "icc_profile_name": info["icc_name"],
                    "source_dpi": float(info.get("source_dpi") or 300.0),
                },
                "price_layers": p_layers,
            })
        color_mode = first_info.get("color_mode") or (inspected or {}).get("color_mode") or "CMYK"
        manifest = {
            "manifest_version": 1,
            "compositor_version": COMPOSITOR_VERSION,
            "generated_by": "autocarta.onboarding",
            **_source_signature(file_path),
            "template": {
                "id": int(template_id),
                "name": os.path.basename(file_path),
                "brand_id": template.get("brand_id"),
                "variant_id": template.get("variant_id"),
                "menu_type": template.get("menu_type"),
                "source_name": os.path.basename(file_path),
            },
            "width": first_info["width"], "height": first_info["height"],
            "dpi": first_info["dpi"],
            "color_mode": color_mode, "icc_profile_name": first_info["icc_name"],
            **_preview_scale_meta(first_info),
            "pages": manifest_pages,
        }
        _apply_blank_background_status(manifest, bg_status, warnings)
        manifest_path = os.path.join(out_dir, "manifest.json")
        _write_manifest_atomic(manifest_path, manifest)
        meta["compiled_manifest"] = _rel_manifest_path(manifest_path, compiled_root)
        meta["compiled_pages"] = len(manifest_pages)
        return manifest_path

    if grouped_pages is None:
        grouped_pages = _group_pages(inspected) if inspected else []
    use_multi_pages = len(grouped_pages) > 1 and (
        _detect_structure(inspected) == "pag_folders"
        or meta.get("page_mode") == "root_folders"
    )
    if use_multi_pages:
        # Motor nativo 0% Photoshop: si el archivo tiene capas binarias reales,
        # compila automaticamente un fondo limpio por cada pagina a resolucion de vista
        # previa (<=1600 px) para no congelar ni agotar RAM en cartas grandes; al exportar
        # a imprenta se renderizan solo las paginas elegidas a 300 DPI completos.
        native_ok = False
        _onb_log = logging.getLogger("autocarta.onboarding")
        try:
            ext_low = os.path.splitext(file_path)[1].lower()
            if compile_multipage_native and ext_low in (".tif", ".tiff", ".psd", ".psb"):
                from autocarta.exporter import native_compositor as NC
                doc = NC.open_layered_document(file_path)
                if doc.records and doc.width > 0 and doc.height > 0:
                    all_page_roots = {str(pr or pn) for pn, _, pr in grouped_pages}
                    manifest_pages = []
                    used_slugs = set()
                    color_mode = doc.color_mode or (inspected or {}).get("color_mode") or "CMYK"
                    icc_bytes = getattr(doc, "icc_profile", None)
                    icc_name = str((inspected or {}).get("icc_profile_name") or "")
                    icc_assumed = False
                    if str(color_mode).upper() == "CMYK":
                        ensure_icc = getattr(_icc, "ensure_cmyk_icc", None)
                        if callable(ensure_icc):
                            icc_bytes, icc_name, icc_assumed = ensure_icc(icc_bytes)
                        elif not icc_name:
                            icc_name, icc_assumed = "Coated FOGRA39", True
                    elif not icc_name:
                        icc_name = "Coated FOGRA39"
                    dpi_val = float(doc.dpi or (inspected or {}).get("dpi") or 300.0)
                    preview_scale = (
                        float(_PREVIEW_MAX_PX) / float(max(doc.width, doc.height))
                        if max(doc.width, doc.height) > _PREVIEW_MAX_PX else 1.0
                    )
                    preview_dpi = round(dpi_val * preview_scale, 2)
                    preview_w = max(1, int(round(doc.width * preview_scale)))
                    preview_h = max(1, int(round(doc.height * preview_scale)))
                    t_imp0 = time.perf_counter()
                    _onb_log.info(
                        "Compilando vista previa multipagina %s (%dx%d -> %dx%d, %d paginas)",
                        os.path.basename(file_path), doc.width, doc.height,
                        preview_w, preview_h, len(grouped_pages),
                    )
                    page_specs = []
                    for idx, (page_name, _page_layers, page_root) in enumerate(grouped_pages, start=1):
                        p_slots = [s for s in all_slots if s.get("page_name") == page_name]
                        p_layers = _build_price_layers_for_page(
                            p_slots, layers_by_index, preview_scale, clean_background=True,
                            groups=(inspected or {}).get("groups") or [],
                            page_root=str(page_root or page_name),
                        )
                        slug = _page_slug(page_name, idx)
                        base_slug, dup = slug, 2
                        while slug in used_slugs:
                            slug = "%s_%d" % (base_slug, dup)
                            dup += 1
                        used_slugs.add(slug)
                        hide_idx = {int(pl["layer_index"]) for pl in p_layers
                                    if pl.get("layer_index") is not None}
                        page_specs.append({
                            "idx": idx, "page_name": page_name,
                            "page_root": str(page_root or page_name),
                            "slug": slug, "price_layers": p_layers,
                            "hide_idx": hide_idx,
                        })
                    jobs = [{"key": str(spec["idx"]), "page_name": spec["page_root"],
                             "hide_layer_indices": spec["hide_idx"]}
                            for spec in page_specs]
                    rendered: dict[str, np.ndarray] = {}
                    parallel = getattr(NC, "render_pages_preview_parallel", None)
                    if len(jobs) > 1 and callable(parallel):
                        # 3 hilos: ~2x mas rapido y cabe en PCs de oficina (8-16 GB).
                        try:
                            _, rendered = parallel(
                                str(file_path), jobs, all_page_roots,
                                max_dim=_PREVIEW_MAX_PX, max_workers=3, doc=doc)
                        except Exception:  # noqa: BLE001 - cae a secuencial
                            _onb_log.exception(
                                "Fallo render paralelo de vista previa; se usa secuencial")
                            rendered = {}
                    for job in jobs:
                        if job["key"] in rendered:
                            continue
                        bg_arr, _orig_arr = NC.render_page_bg_and_orig_native(
                            doc,
                            page_name=job["page_name"],
                            all_page_names=all_page_roots,
                            hide_layer_indices=job["hide_layer_indices"],
                            also_render_orig=False,
                            max_dim=_PREVIEW_MAX_PX,
                        )
                        rendered[job["key"]] = bg_arr
                    for spec in page_specs:
                        t_p0 = time.perf_counter()
                        bg_arr = rendered[str(spec["idx"])]
                        actual_h, actual_w = int(bg_arr.shape[0]), int(bg_arr.shape[1])
                        bg_name = "%s_bg_cmyk.tif" % spec["slug"]
                        bg_path = os.path.join(out_dir, bg_name)
                        NC.save_cmyk_tiff(
                            bg_arr, bg_path, color_mode=doc.color_mode,
                            dpi=preview_dpi, icc_profile=icc_bytes,
                        )
                        del bg_arr
                        gc.collect()
                        _onb_log.info(
                            "  pagina %d/%d (%s) lista en %.2fs (%dx%d)",
                            spec["idx"], len(grouped_pages), spec["page_name"],
                            time.perf_counter() - t_p0, actual_w, actual_h,
                        )
                        manifest_pages.append({
                            "name": spec["page_name"],
                            "page_root": spec["page_root"],
                            "slug": spec["slug"],
                            "compositor_version": COMPOSITOR_VERSION,
                            "background": bg_name,
                            "background_exists": True,
                            "background_info": {
                                "width": actual_w, "height": actual_h,
                                "dpi": preview_dpi, "color_mode": color_mode,
                                "icc_profile_name": icc_name,
                                "source_dpi": dpi_val,
                                "preview_scale": round(preview_scale, 6),
                            },
                            "price_layers": spec["price_layers"],
                        })
                    _onb_log.info(
                        "Vista previa multipagina %s completada en %.2fs",
                        os.path.basename(file_path), time.perf_counter() - t_imp0,
                    )
                    manifest = {
                        "manifest_version": 1,
                        "compositor_version": COMPOSITOR_VERSION,
                        "generated_by": "autocarta.exporter.native_compositor",
                        **_source_signature(file_path),
                        "template": {
                            "id": int(template_id),
                            "name": os.path.basename(file_path),
                            "brand_id": template.get("brand_id"),
                            "variant_id": template.get("variant_id"),
                            "menu_type": template.get("menu_type"),
                            "source_name": os.path.basename(file_path),
                        },
                        "width": preview_w, "height": preview_h,
                        "source_width": int(doc.width), "source_height": int(doc.height),
                        "dpi": preview_dpi, "source_dpi": dpi_val,
                        "color_mode": color_mode, "icc_profile_name": icc_name,
                        "icc_assumed": bool(icc_assumed),
                        "preview_scale": round(preview_scale, 6),
                        "all_page_roots": sorted(all_page_roots),
                        "pages": manifest_pages,
                    }
                    if icc_assumed:
                        message = ("Maestro CMYK sin perfil ICC embebido; "
                                   "se asumió Coated FOGRA39.")
                        manifest["warnings"] = [message]
                        if warnings is not None and not _has_icc_warning(warnings):
                            warnings.append(message)
                    manifest_path = os.path.join(out_dir, "manifest.json")
                    _write_manifest_atomic(manifest_path, manifest)
                    meta["compiled_manifest"] = _rel_manifest_path(manifest_path, compiled_root)
                    meta["compiled_pages"] = len(manifest_pages)
                    native_ok = True
                    return manifest_path
        except Exception:
            _onb_log.exception("Fallo compilacion nativa de vista previa para %s", file_path)
            native_ok = False

        if not native_ok:
            bg_status: dict = {}
            info = _extract_preview_background(file_path, out_dir,
                                               inspected=inspected, status=bg_status)
            color_mode = info.get("color_mode") or (inspected or {}).get("color_mode") or "CMYK"
            icc_assumed = (str(color_mode).upper() == "CMYK"
                           and not (inspected or {}).get("icc_profile_name"))
            manifest_pages = []
            used_slugs = set()
            for idx, (page_name, _page_layers, _page_root) in enumerate(grouped_pages, start=1):
                p_slots = [s for s in all_slots if s.get("page_name") == page_name]
                p_layers = _build_price_layers_for_page(
                    p_slots, layers_by_index, float(info.get("scale") or 1.0),
                    groups=(inspected or {}).get("groups") or [],
                    page_root=str(_page_root or page_name),
                )
                slug = _page_slug(page_name, idx)
                base_slug, dup = slug, 2
                while slug in used_slugs:
                    slug = "%s_%d" % (base_slug, dup)
                    dup += 1
                used_slugs.add(slug)
                manifest_pages.append({
                    "name": page_name,
                    "page_root": str(_page_root or page_name),
                    "slug": slug,
                    "compositor_version": COMPOSITOR_VERSION,
                    "background": os.path.basename(info["path"]),
                    "background_exists": True,
                    "shared_background": True,
                    "background_info": {
                        "width": info["width"], "height": info["height"],
                        "dpi": info["dpi"], "color_mode": color_mode,
                        "icc_profile_name": info["icc_name"],
                        "source_dpi": float(info.get("source_dpi") or 300.0),
                    },
                    "price_layers": p_layers,
                })
            manifest = {
                "manifest_version": 1,
                "compositor_version": COMPOSITOR_VERSION,
                "generated_by": "autocarta.onboarding",
                **_source_signature(file_path),
                "template": {
                    "id": int(template_id),
                    "name": os.path.basename(file_path),
                    "brand_id": template.get("brand_id"),
                    "variant_id": template.get("variant_id"),
                    "menu_type": template.get("menu_type"),
                    "source_name": os.path.basename(file_path),
                },
                "width": info["width"], "height": info["height"], "dpi": info["dpi"],
                "color_mode": color_mode, "icc_profile_name": info["icc_name"],
                "icc_assumed": bool(icc_assumed),
                **_preview_scale_meta(info),
                "all_page_roots": sorted({str(pr or pn) for pn, _, pr in grouped_pages}),
                "source_width": int((inspected or {}).get("width") or info["width"]),
                "source_height": int((inspected or {}).get("height") or info["height"]),
                "pages": manifest_pages,
                "preview_note": (
                    "Vista rápida: %d páginas comparten el fondo visible."
                    % len(manifest_pages)
                ),
            }
            if len(manifest_pages) > 1 and warnings is not None:
                message = (
                    "Vista previa: %d páginas comparten un solo fondo; "
                    "cada página se compilará a su resolución al exportar."
                    % len(manifest_pages))
                if message not in warnings:
                    warnings.append(message)
            if icc_assumed:
                message = ("Maestro CMYK sin perfil ICC embebido; "
                           "se asumió Coated FOGRA39.")
                manifest.setdefault("warnings", []).append(message)
                if warnings is not None and not _has_icc_warning(warnings):
                    warnings.append(message)
            _apply_blank_background_status(manifest, bg_status, warnings)
            manifest_path = os.path.join(out_dir, "manifest.json")
            _write_manifest_atomic(manifest_path, manifest)
            meta["compiled_manifest"] = _rel_manifest_path(manifest_path, compiled_root)
            meta["compiled_pages"] = len(manifest_pages)
            return manifest_path

    bg_status: dict = {}
    info = _extract_preview_background(file_path, out_dir, inspected=inspected,
                                       status=bg_status)
    color_mode = info.get("color_mode") or (inspected or {}).get("color_mode") or "CMYK"
    p_layers = _build_price_layers_for_page(
        all_slots, layers_by_index, float(info.get("scale") or 1.0),
        groups=(inspected or {}).get("groups") or [],
    )
    single_name = grouped_pages[0][0] if grouped_pages else "Pag 1"
    manifest = {
        "manifest_version": 1,
        "compositor_version": COMPOSITOR_VERSION,
        "generated_by": "autocarta.onboarding",
        **_source_signature(file_path),
        "template": {
            "id": int(template_id),
            "name": os.path.basename(file_path),
            "brand_id": template.get("brand_id"),
            "variant_id": template.get("variant_id"),
            "menu_type": template.get("menu_type"),
            "source_name": os.path.basename(file_path),
        },
        "width": info["width"], "height": info["height"], "dpi": info["dpi"],
        "color_mode": color_mode, "icc_profile_name": info["icc_name"],
        **_preview_scale_meta(info),
        "pages": [{
            "name": single_name, "slug": _page_slug(single_name, 1),
            "compositor_version": COMPOSITOR_VERSION,
            "background": os.path.basename(info["path"]),
            "background_exists": True,
            "background_info": {
                "width": info["width"], "height": info["height"],
                "dpi": info["dpi"], "color_mode": color_mode,
                "icc_profile_name": info["icc_name"],
                "source_dpi": float(info.get("source_dpi") or 300.0),
            },
            "price_layers": p_layers,
        }],
    }
    _apply_blank_background_status(manifest, bg_status, warnings)
    manifest_path = os.path.join(out_dir, "manifest.json")
    _write_manifest_atomic(manifest_path, manifest)
    meta["compiled_manifest"] = _rel_manifest_path(manifest_path, compiled_root)
    meta["compiled_pages"] = 1
    if ext in (".psd", ".psb") and len(manifest["pages"]) == 1:
        try:
            from autocarta.exporter.template_compiler import compile_single_page_preview_native

            compile_single_page_preview_native(
                file_path, {}, out_dir, manifest["pages"][0]["slug"],
                inspect_result=inspected, max_dim=_PREVIEW_MAX_PX,
            )
        except Exception:
            logging.getLogger("autocarta.onboarding").exception(
                "Fallo compilacion nativa de una pagina para %s; se conserva el fondo compuesto",
                file_path,
            )
    return manifest_path


def _scale_price_layers_for_fullres(layers: list | None, k: float) -> list:
    out = copy.deepcopy(layers or [])
    if not out or abs(k - 1.0) < 1e-9:
        return out
    for layer in out:
        bbox = layer.get("bbox")
        if isinstance(bbox, dict):
            for key in ("top", "left", "bottom", "right"):
                if bbox.get(key) is not None:
                    try:
                        bbox[key] = int(round(float(bbox[key]) * k))
                    except (TypeError, ValueError):
                        pass
        tr = layer.get("transform")
        if isinstance(tr, (list, tuple)) and len(tr) >= 6:
            scaled = []
            for value in tr[:6]:
                try:
                    scaled.append(round(float(value) * k, 6))
                except (TypeError, ValueError):
                    scaled.append(value)
            layer["transform"] = scaled + list(tr[6:])
    return out


def _save_fullres_bg(image: Image.Image, path: str, dpi: float, icc,
                     compression=None) -> None:
    kwargs = {"format": "TIFF", "dpi": (dpi, dpi)}
    if compression:
        kwargs["compression"] = compression
    if icc:
        kwargs["icc_profile"] = bytes(icc)
    image.save(path, **kwargs)


class _SkipHeavyTagFile:
    """Wrapper thread-safe por instancia que salta lecturas >16 MB durante Image.open.

    Elimina la necesidad de mutar globalmente ``PIL.ImageFile._safe_read``.
    """

    def __init__(self, fh, max_tag_read: int = 16 * 1024 * 1024):
        self._fh = fh
        self._max = max_tag_read
        self.skip_large = True

    def read(self, size: int = -1) -> bytes:
        if self.skip_large and size > self._max:
            self._fh.seek(size, 1)
            return b""
        return self._fh.read(size)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._fh.seek(offset, whence)

    def tell(self) -> int:
        return self._fh.tell()

    def close(self) -> None:
        self._fh.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def __getattr__(self, name: str):
        return getattr(self._fh, name)


class _WrappedTiffImageContext:
    """Context manager que cierra tanto la imagen PIL como el stream envuelto."""

    def __init__(self, im: Image.Image, wrapper: _SkipHeavyTagFile):
        self._im = im
        self._wrapper = wrapper

    def __enter__(self) -> Image.Image:
        return self._im

    def __exit__(self, *args) -> None:
        try:
            self._im.close()
        finally:
            self._wrapper.close()

    def __getattr__(self, name: str):
        return getattr(self._im, name)


def _open_tiff_skip_heavy_tags(path: str):
    """Abre un TIFF sin cargar el tag 37724 (ImageSourceData) de Photoshop (100% thread-safe)."""
    import warnings

    raw_fh = open(path, "rb")
    wrapper = _SkipHeavyTagFile(raw_fh)
    try:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Possibly corrupt EXIF data")
            im = Image.open(wrapper)
        wrapper.skip_large = False
        return _WrappedTiffImageContext(im, wrapper)
    except Exception:
        wrapper.close()
        raise


def _read_tiff_header_meta(file_path: str) -> dict | None:
    """Lee metadatos del IFD0 en binario (<0.3 ms) sin tocar jamas el tag 37724."""
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in (".tif", ".tiff"):
        return None
    wanted = {256, 257, 258, 259, 262, 273, 277, 278, 279, 282, 284, 296, 317,
              322, 323, 324, 325, 34675}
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

            width = int((tags.get(256) or [0])[0])
            height = int((tags.get(257) or [0])[0])
            if width <= 0 or height <= 0:
                return None
            compression = int((tags.get(259) or [1])[0])
            photometric = int((tags.get(262) or [0])[0])
            spp = int((tags.get(277) or [4 if photometric == 5 else 3])[0])
            planar = int((tags.get(284) or [1])[0])
            predictor = int((tags.get(317) or [1])[0])
            bps = list(tags.get(258) or [8] * spp)
            strip_offsets = list(tags.get(273) or [])
            strip_counts = list(tags.get(279) or [])
            rows_per_strip = int((tags.get(278) or [height])[0] or height)
            tile_offsets = list(tags.get(324) or [])

            dpi = 300.0
            xres = tags.get(282)
            if isinstance(xres, list) and xres and xres[0][1]:
                val = float(xres[0][0]) / float(xres[0][1])
                if val > 0:
                    dpi = val
            res_unit = int((tags.get(296) or [2])[0])
            if res_unit == 3:
                dpi *= 2.54

            icc = tags.get(34675)
            icc_bytes = bytes(icc) if isinstance(icc, (bytes, bytearray)) and icc else None
            return {
                "width": width,
                "height": height,
                "compression": compression,
                "photometric": photometric,
                "spp": spp,
                "planar": planar,
                "predictor": predictor,
                "bps": bps,
                "strip_offsets": strip_offsets,
                "strip_counts": strip_counts,
                "rows_per_strip": rows_per_strip,
                "tiled": bool(tile_offsets),
                "dpi": dpi,
                "icc_bytes": icc_bytes,
            }
    except Exception:
        return None


def _read_tiff_composite_direct(file_path: str, meta: dict | None = None) -> np.ndarray | None:
    """Decodifica directamente strips IFD0 en un numpy array uint8 sin pasar por PIL.Image.open."""
    import zlib

    if meta is None:
        meta = _read_tiff_header_meta(file_path)
    if meta is None or meta.get("tiled"):
        return None
    width = meta["width"]
    height = meta["height"]
    compression = meta["compression"]
    photometric = meta["photometric"]
    spp = meta["spp"]
    planar = meta["planar"]
    predictor = meta["predictor"]
    bps = meta["bps"]
    strip_offsets = meta["strip_offsets"]
    strip_counts = meta["strip_counts"]
    rows_per_strip = meta["rows_per_strip"]

    if planar != 1 or (photometric, spp) not in ((5, 4), (2, 3)):
        return None
    if not bps or any(int(b) != 8 for b in bps[:spp]):
        return None
    if not strip_offsets or len(strip_offsets) != len(strip_counts):
        return None

    row_bytes = width * spp
    total_needed = height * row_bytes

    try:
        if compression == 1:
            arr = np.empty((height, width, spp), dtype=np.uint8)
            with open(file_path, "rb") as fh:
                if len(strip_offsets) == 1:
                    if int(strip_counts[0]) < total_needed:
                        return None
                    fh.seek(int(strip_offsets[0]))
                    nread = fh.readinto(memoryview(arr))
                    if nread is None or nread < total_needed:
                        return None
                else:
                    # Comprobar si todos los strips son contiguos en disco
                    contiguous = True
                    expected_off = int(strip_offsets[0])
                    for s_idx, (off, cnt) in enumerate(zip(strip_offsets, strip_counts)):
                        y0 = s_idx * rows_per_strip
                        if y0 >= height:
                            break
                        y1 = min(height, y0 + rows_per_strip)
                        need = (y1 - y0) * row_bytes
                        if int(off) != expected_off or int(cnt) < need:
                            contiguous = False
                            break
                        expected_off += need
                    if contiguous:
                        fh.seek(int(strip_offsets[0]))
                        nread = fh.readinto(memoryview(arr))
                        if nread is None or nread < total_needed:
                            return None
                    else:
                        for s_idx, (off, cnt) in enumerate(zip(strip_offsets, strip_counts)):
                            y0 = s_idx * rows_per_strip
                            if y0 >= height:
                                break
                            y1 = min(height, y0 + rows_per_strip)
                            need = (y1 - y0) * row_bytes
                            if int(cnt) < need:
                                return None
                            fh.seek(int(off))
                            sub_view = memoryview(arr[y0:y1])
                            nread = fh.readinto(sub_view)
                            if nread is None or nread < need:
                                return None
            return arr

        if compression in (8, 32946):
            arr = np.empty((height, width, spp), dtype=np.uint8)
            with open(file_path, "rb") as fh:
                for s_idx, (off, cnt) in enumerate(zip(strip_offsets, strip_counts)):
                    y0 = s_idx * rows_per_strip
                    if y0 >= height:
                        break
                    y1 = min(height, y0 + rows_per_strip)
                    need = (y1 - y0) * row_bytes
                    fh.seek(int(off))
                    raw = fh.read(int(cnt))
                    dec = zlib.decompress(raw)
                    if len(dec) < need:
                        return None
                    strip_arr = np.frombuffer(dec, dtype=np.uint8, count=need).reshape((y1 - y0, width, spp))
                    if predictor == 2:
                        arr[y0:y1] = np.cumsum(strip_arr, axis=1, dtype=np.uint8)
                    else:
                        arr[y0:y1] = strip_arr
            return arr
    except Exception:
        return None
    return None


def _load_tiff_composite_fast(im0, path: str):
    """Lee el composite de un TIFF CMYK sin comprimir en una sola lectura."""
    arr = _read_tiff_composite_direct(path)
    if arr is not None:
        mode = "CMYK" if arr.shape[2] == 4 else "RGB"
        return Image.fromarray(arr, mode=mode)
    return im0.copy()


def _persistent_bg_cache_dir() -> str:
    d = os.path.join(tempfile.gettempdir(), "autocarta_bg_cache_v1")
    os.makedirs(d, exist_ok=True)
    return d


def _link_or_write_bg_tif(
    arr_cmyk: np.ndarray,
    work_tif_path: str,
    cached_tif_path: str | None,
    dpi: float,
    icc: bytes | None,
) -> None:
    """Crea ``work_tif_path`` en <0.2 ms via hardlink al cache persistente o escritura raw."""
    import shutil

    if cached_tif_path and os.path.isfile(cached_tif_path):
        if os.path.exists(work_tif_path):
            try:
                os.remove(work_tif_path)
            except OSError:
                pass
        try:
            os.link(cached_tif_path, work_tif_path)
            return
        except OSError:
            try:
                shutil.copyfile(cached_tif_path, work_tif_path)
                return
            except OSError:
                pass

    im = Image.fromarray(arr_cmyk, mode="CMYK")
    if cached_tif_path:
        try:
            fd, tmp_p = tempfile.mkstemp(prefix="bg_", suffix=".tif",
                                         dir=os.path.dirname(cached_tif_path))
            os.close(fd)
            _save_fullres_bg(im, tmp_p, dpi, icc, compression=None)
            os.replace(tmp_p, cached_tif_path)
            if os.path.exists(work_tif_path):
                os.remove(work_tif_path)
            try:
                os.link(cached_tif_path, work_tif_path)
                return
            except OSError:
                shutil.copyfile(cached_tif_path, work_tif_path)
                return
        except OSError:
            pass
    _save_fullres_bg(im, work_tif_path, dpi, icc, compression=None)


def _fullres_export_blueprint_sig(manifest: dict, master_path: str,
                                  max_dim: int | None, fast_jpg: bool) -> str | None:
    """Firma estable del blueprint y de las opciones que cambian el fondo."""
    try:
        payload = {
            "manifest": manifest,
            "master": hashlib.sha1(os.path.abspath(master_path).encode("utf-8")).hexdigest(),
            "max_dim": int(max_dim) if max_dim is not None else None,
            "fast_jpg": bool(fast_jpg),
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return hashlib.sha1(raw).hexdigest()


def _load_cached_fullres_export_manifest(work_dir: str, source_mtime_ns: int,
                                         source_size: int, blueprint_sig: str,
                                         page_count: int) -> dict | None:
    """Reutiliza un manifest completo solo si el maestro y todos sus TIFF siguen vigentes."""
    path = os.path.join(work_dir, "manifest.json")
    try:
        with open(path, encoding="utf-8") as fh:
            cached = json.load(fh)
    except (OSError, ValueError):
        return None
    if (not isinstance(cached, dict)
            or cached.get("fullres_cache_version") != 2
            or cached.get("source_mtime_ns") != source_mtime_ns
            or cached.get("source_size") != source_size
            or cached.get("blueprint_sig") != blueprint_sig
            or cached.get("fullres_page_count") != page_count
            or cached.get("full_res_export") is not True
            or float(cached.get("preview_scale") or 0.0) != 1.0):
        return None
    cached_pages = cached.get("pages")
    if not isinstance(cached_pages, list) or len(cached_pages) != page_count:
        return None
    for page in cached_pages:
        if not isinstance(page, dict) or page.get("background_exists") is not True:
            return None
        bg_name = str(page.get("background") or "")
        if not bg_name or os.path.basename(bg_name) != bg_name:
            return None
        bg_path = os.path.join(work_dir, bg_name)
        cached_stat = page.get("_fullres_background_stat")
        try:
            bg_stat = os.stat(bg_path)
            if (bg_stat.st_size <= 0
                    or not isinstance(cached_stat, list) or len(cached_stat) != 2
                    or int(cached_stat[0]) != bg_stat.st_size
                    or int(cached_stat[1]) != bg_stat.st_mtime_ns):
                return None
        except (OSError, TypeError, ValueError):
            return None
        meta = _read_tiff_header_meta(bg_path)
        info = page.get("background_info")
        if meta is None or not isinstance(info, dict):
            return None
        try:
            if (int(info.get("width") or 0) != int(meta["width"])
                    or int(info.get("height") or 0) != int(meta["height"])
                    or abs(float(info.get("dpi") or 0.0) - float(meta["dpi"])) > 0.1):
                return None
        except (TypeError, ValueError):
            return None
        page["background_path"] = bg_path
    return cached


def _cache_fullres_export_manifest(full: dict, work_dir: str, source_mtime_ns: int,
                                   source_size: int, blueprint_sig: str,
                                   page_count: int) -> dict:
    full["fullres_cache_version"] = 2
    full["source_mtime_ns"] = source_mtime_ns
    full["source_size"] = source_size
    full["blueprint_sig"] = blueprint_sig
    full["fullres_page_count"] = page_count
    for page in full.get("pages") or []:
        try:
            bg_stat = os.stat(page["background_path"])
            page["_fullres_background_stat"] = [bg_stat.st_size, bg_stat.st_mtime_ns]
        except (KeyError, OSError, TypeError):
            pass
    try:
        _write_manifest_atomic(os.path.join(work_dir, "manifest.json"), full)
    except (OSError, TypeError, ValueError):
        pass
    return full


def _fullres_export_workers(width: int, height: int, n_jobs: int,
                            cpu_count: int | None = None) -> int:
    """Workers para el export 300 DPI: en documentos grandes, pocos hilos.

    Cada hilo aloca buffers float de resolucion completa (cientos de MB en
    maestros de 25+ MP); 4 en paralelo disparan el pico de RAM.
    """
    workers = min(4, cpu_count or os.cpu_count() or 2, max(1, int(n_jobs)))
    pixels = int(width or 0) * int(height or 0)
    if pixels >= 25_000_000:
        return 1
    if pixels >= 15_000_000:
        return min(workers, 2)
    return workers


def build_fullres_export_manifest(manifest: dict, master_path: str,
                                  work_dir: str, max_dim: int | None = None,
                                  fast_jpg: bool = False) -> dict | None:
    """Reconstruye un manifest 300 DPI desde el maestro sin perdida de nitidez.

    Usa lectura binaria directa de IFD0 (sin parche global en PIL),
    downsampling SIMD ``cv2.resize(..., interpolation=cv2.INTER_AREA)``,
    cache persistente de fondos 300 DPI invalidado por ``(size, mtime_ns, w, h)``
    y handoff directo en memoria hacia ``standalone_exporter``.
    """
    if not isinstance(manifest, dict) or not master_path or not os.path.isfile(master_path):
        return None
    ext = os.path.splitext(master_path)[1].lower()
    if ext not in (".tif", ".tiff", ".psd", ".psb", ".ai"):
        return None
    preview_w = int(manifest.get("width") or 0)
    preview_h = int(manifest.get("height") or 0)
    preview_scale = float(manifest.get("preview_scale") or 0.0)
    first_bg_source_dpi = 0.0
    if preview_w <= 0 or preview_h <= 0 or preview_scale <= 0:
        # Manifests compilados solo depositan escala/dimensiones por pagina.
        for _page in manifest.get("pages") or []:
            _bi = _page.get("background_info") if isinstance(_page, dict) else None
            if not isinstance(_bi, dict):
                continue
            if preview_w <= 0:
                preview_w = int(_bi.get("width") or 0)
            if preview_h <= 0:
                preview_h = int(_bi.get("height") or 0)
            if preview_scale <= 0:
                preview_scale = float(_bi.get("preview_scale") or 0.0)
            first_bg_source_dpi = float(_bi.get("source_dpi") or 0.0)
            if preview_w > 0 and preview_h > 0 and preview_scale > 0:
                break
    if preview_w <= 0 or preview_h <= 0 or preview_scale <= 0:
        return None
    source_dpi = float(manifest.get("source_dpi") or first_bg_source_dpi or 0.0)
    if source_dpi < 50.0:
        source_dpi = 300.0
    full_w = int(manifest.get("source_width") or 0) or int(round(preview_w / preview_scale))
    full_h = int(manifest.get("source_height") or 0) or int(round(preview_h / preview_scale))
    if full_w <= 0 or full_h <= 0:
        return None
    resize_factor = 1.0
    if max_dim and int(max_dim) > 0:
        resize_factor = min(resize_factor, float(int(max_dim)) / max(full_w, full_h))
    if source_dpi > 350.0:
        resize_factor = min(resize_factor, 300.0 / source_dpi)
    full = copy.deepcopy(manifest)
    pages = full.get("pages") or []
    if not pages:
        return None
    try:
        os.makedirs(work_dir, exist_ok=True)
        source_stat = os.stat(master_path)
    except OSError:
        return None
    blueprint_sig = _fullres_export_blueprint_sig(manifest, master_path, max_dim, fast_jpg)
    if blueprint_sig is not None:
        cached = _load_cached_fullres_export_manifest(
            work_dir, source_stat.st_mtime_ns, source_stat.st_size,
            blueprint_sig, len(pages),
        )
        if cached is not None:
            return cached

    import cv2

    is_ai = ext == ".ai"
    artboards = (full.get("structure") == "artboards"
                 or any(isinstance(p.get("rect"), dict) for p in pages))
    full_dpi = 300.0 if is_ai else source_dpi
    icc = _default_cmyk_icc()
    icc_name = str(full.get("icc_profile_name") or "")

    def _downsample_arr(arr: np.ndarray) -> np.ndarray:
        if resize_factor >= 0.9999:
            return arr
        tw = max(1, int(round(arr.shape[1] * resize_factor)))
        th = max(1, int(round(arr.shape[0] * resize_factor)))
        return cv2.resize(arr, (tw, th), interpolation=cv2.INTER_AREA)

    def _set_icc_name():
        nonlocal icc_name
        if icc:
            try:
                icc_name = _icc.icc_name(bytes(icc)) or icc_name
            except Exception:
                pass

    def _page_info(page, bg_name, fw, fh, p_preview_w, p_preview_h, bg_key: str | None = None,
                   color_mode: str | None = None):
        page["background"] = bg_name
        page["background_path"] = os.path.join(work_dir, bg_name)
        page["background_exists"] = True
        if bg_key:
            page["_bg_key"] = bg_key
        bi = page.get("background_info") if isinstance(page.get("background_info"), dict) else {}
        bi.update({"width": int(fw), "height": int(fh), "dpi": round(full_dpi, 2),
                   "color_mode": str(color_mode or bi.get("color_mode") or "CMYK"),
                   "source_dpi": round(full_dpi, 2),
                   "preview_scale": 1.0})
        if icc_name:
            bi["icc_profile_name"] = icc_name
        page["background_info"] = bi
        denom = float(p_preview_w) if p_preview_w else preview_scale * full_w
        k = float(fw) / denom if denom else 1.0
        page["fullres_scale_from_preview"] = round(float(k), 6)
        page["price_layers"] = _scale_price_layers_for_fullres(
            page.get("price_layers"), k)

    native_manifest = (manifest.get("generated_by") == "autocarta.exporter.native_compositor"
                       and ext in (".tif", ".tiff", ".psd", ".psb"))
    # PSD plano de una sola hoja: se renderiza el documento completo a su DPI
    # nativo (no existe grupo "Pag N" que buscar). Los artboards se recortan
    # por su rect y no entran por aquí.
    single_flat = (len(pages) == 1 and not pages[0].get("page_root")
                   and not artboards and ext in (".psd", ".psb"))
    # .psb multipagina: PIL no lee el composite y el IFD0 de TIFF no existe.
    psb_native = (ext == ".psb" and not artboards
                  and (len(pages) > 1 or single_flat))
    use_native = native_manifest or single_flat or psb_native

    def _native_fullres(doc):
        nonlocal resize_factor, full_dpi, icc, icc_name
        doc_dpi = float(doc.dpi or source_dpi or 300.0)
        if doc_dpi > 350.0:
            resize_factor = min(resize_factor, 300.0 / doc_dpi)
        full_dpi = doc_dpi * resize_factor
        target_max_dim = (
            max(1, int(round(max(doc.width, doc.height) * resize_factor)))
            if resize_factor < 0.9999 else None
        )
        all_roots = set(full.get("all_page_roots") or [])
        for p in pages:
            pr = p.get("page_root")
            if pr:
                all_roots.add(str(pr))
        # Defensa en profundidad: aunque el manifest venga filtrado a 1 sola página,
        # detectar TODOS los grupos raíz de página del maestro para que otras páginas
        # visibles en el TIFF/PSD nunca se pinten encima de la página exportada.
        for ch in (getattr(doc, "tree", None) or {}).get("children") or []:
            if ch.get("kind") == "group":
                gname = str(ch.get("name") or "").strip()
                if gname and (_PAGE_RE.match(gname) or _FACE_RE.match(gname)):
                    all_roots.add(gname)
        if doc.icc_profile:
            icc = doc.icc_profile
            _set_icc_name()
        last_w = int(doc.width)
        last_h = int(doc.height)

        def _render_native_page(job):
            idx, page = job
            p_root = page.get("page_root")
            p_root = str(p_root) if p_root else None
            hide_idx = {
                int(pl["layer_index"]) for pl in (page.get("price_layers") or [])
                if pl.get("layer_index") is not None
            }
            bg_arr, _ = NC.render_page_bg_and_orig_native(
                doc,
                page_name=p_root,
                all_page_names=all_roots,
                hide_layer_indices=hide_idx,
                also_render_orig=False,
                max_dim=target_max_dim,
                collect_garbage=False,
            )
            fw, fh = int(bg_arr.shape[1]), int(bg_arr.shape[0])
            bg_name = "full_%s_bg_cmyk.tif" % (page.get("slug") or ("pag_%02d" % (idx + 1)))
            NC.save_cmyk_tiff(
                bg_arr, os.path.join(work_dir, bg_name), color_mode=doc.color_mode,
                dpi=full_dpi, icc_profile=doc.icc_profile,
            )
            return idx, bg_name, fw, fh

        jobs = list(enumerate(pages))
        workers = _fullres_export_workers(doc.width, doc.height, len(jobs))
        if workers > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=workers,
                                    thread_name_prefix="autocarta-fullres") as ex:
                native_results = list(ex.map(_render_native_page, jobs))
        else:
            native_results = [_render_native_page(job) for job in jobs]
        gc.collect()
        for idx, page in enumerate(pages):
            _idx, bg_name, fw, fh = native_results[idx]
            last_w, last_h = fw, fh
            bi = page.get("background_info") or {}
            _page_info(
                page, bg_name, fw, fh,
                int(bi.get("width") or preview_w),
                int(bi.get("height") or preview_h),
                color_mode=doc.color_mode,
            )
        full["width"] = last_w
        full["height"] = last_h
        if resize_factor < 0.9999:
            full["resize_factor"] = round(resize_factor, 6)
        full["dpi"] = round(full_dpi, 2)
        full["source_dpi"] = round(doc_dpi, 2)
        full["preview_scale"] = 1.0
        full["full_res_export"] = True
        return _cache_fullres_export_manifest(
            full, work_dir, source_stat.st_mtime_ns, source_stat.st_size,
            blueprint_sig, len(pages),
        )

    if use_native:
        from autocarta.exporter import native_compositor as NC
        doc = NC.open_layered_document(master_path)
        if doc.records and doc.width > 0 and doc.height > 0:
            return _native_fullres(doc)
        if native_manifest:
            return None

    if is_ai:
        _set_icc_name()
        try:
            import pymupdf  # type: ignore

            with pymupdf.open(master_path) as doc:
                rendered = []
                for page in doc:
                    mat = pymupdf.Matrix(300.0 / 72.0, 300.0 / 72.0)
                    pix = page.get_pixmap(matrix=mat, colorspace=pymupdf.csCMYK, alpha=False)
                    arr_p = np.frombuffer(pix.samples, dtype=np.uint8).reshape((pix.height, pix.width, 4)).copy()
                    if _is_blank_composite_array(arr_p, mode="CMYK"):
                        return None
                    rendered.append(arr_p)
                if len(rendered) != len(pages) and len(rendered) != 1:
                    return None
        except Exception:
            return None
        full_dpi *= resize_factor
        rendered = [_downsample_arr(a) for a in rendered]
        st = os.stat(master_path)
        for idx, page in enumerate(pages):
            arr_p = rendered[idx] if len(rendered) == len(pages) else rendered[0]
            bg_name = "full_pag_%02d_bg.tif" % (idx + 1)
            bg_path = os.path.join(work_dir, bg_name)
            bg_key = "%s|%d|%d|%dx%d|ai_%d" % (
                os.path.abspath(master_path), st.st_mtime_ns, st.st_size,
                arr_p.shape[1], arr_p.shape[0], idx + 1)
            _link_or_write_bg_tif(arr_p, bg_path, None, full_dpi, icc)
            if icc:
                _icc.register_memory_background(bg_key, bg_path, arr_p, icc, full_dpi, icc_name)
            bi = page.get("background_info") or {}
            _page_info(page, bg_name, arr_p.shape[1], arr_p.shape[0],
                       int(bi.get("width") or preview_w),
                       int(bi.get("height") or preview_h),
                       bg_key=bg_key)
        full["width"] = int(rendered[0].shape[1])
        full["height"] = int(rendered[0].shape[0])
    else:
        st = os.stat(master_path)
        abs_master = os.path.abspath(master_path)
        meta = _read_tiff_header_meta(master_path)
        if meta is not None:
            detected_dpi = float(meta["dpi"]) if float(meta["dpi"]) >= 50.0 else 300.0
            if detected_dpi > 350.0:
                resize_factor = min(resize_factor, 300.0 / detected_dpi)
            full_w = max(1, int(round(full_w * resize_factor)))
            full_h = max(1, int(round(full_h * resize_factor)))
            full_dpi = detected_dpi * resize_factor
            rgb_source = meta["photometric"] != 5
            if not rgb_source and meta.get("icc_bytes"):
                icc = meta["icc_bytes"]
            _set_icc_name()

            if not artboards:
                bg_key = "%s|%d|%d|%dx%d|full" % (
                    abs_master, st.st_mtime_ns, st.st_size, full_w, full_h)
                cache_hash = hashlib.sha1(bg_key.encode("utf-8")).hexdigest()[:20]
                cached_tif = os.path.join(_persistent_bg_cache_dir(), "bg_%s.tif" % cache_hash)
                work_tif = os.path.join(work_dir, "full_bg.tif")

                # 1. Hit en memoria (0 ms lectura, 0 ms downsample)
                mem_entry = _icc.get_memory_background(bg_key)
                if mem_entry is not None:
                    arr_down = mem_entry["cmyk"]
                    icc = mem_entry["icc"]
                    _set_icc_name()
                    _link_or_write_bg_tif(arr_down, work_tif, cached_tif, full_dpi, icc)
                    _icc.register_memory_background(bg_key, work_tif, arr_down, icc, full_dpi, icc_name)
                    for page in pages:
                        bi = page.get("background_info") or {}
                        _page_info(page, "full_bg.tif", full_w, full_h,
                                   int(bi.get("width") or preview_w),
                                   int(bi.get("height") or preview_h),
                                   bg_key=bg_key)
                    full["width"] = full_w
                    full["height"] = full_h
                    if resize_factor < 0.9999:
                        full["resize_factor"] = round(resize_factor, 6)
                    full["dpi"] = round(full_dpi, 2)
                    full["source_dpi"] = round(full_dpi, 2)
                    full["preview_scale"] = 1.0
                    full["full_res_export"] = True
                    return _cache_fullres_export_manifest(
                        full, work_dir, source_stat.st_mtime_ns, source_stat.st_size,
                        blueprint_sig, len(pages),
                    )

                # 2. Hit en disco persistente (~15 ms lectura raw, 0 ms downsample)
                if os.path.isfile(cached_tif):
                    cached_arr = _read_tiff_composite_direct(cached_tif)
                    if cached_arr is not None and cached_arr.shape[:2] == (full_h, full_w):
                        _link_or_write_bg_tif(cached_arr, work_tif, cached_tif, full_dpi, icc)
                        if icc:
                            _icc.register_memory_background(bg_key, work_tif, cached_arr, icc, full_dpi, icc_name)
                        for page in pages:
                            bi = page.get("background_info") or {}
                            _page_info(page, "full_bg.tif", full_w, full_h,
                                       int(bi.get("width") or preview_w),
                                       int(bi.get("height") or preview_h),
                                       bg_key=bg_key)
                        full["width"] = full_w
                        full["height"] = full_h
                        if resize_factor < 0.9999:
                            full["resize_factor"] = round(resize_factor, 6)
                        full["dpi"] = round(full_dpi, 2)
                        full["source_dpi"] = round(full_dpi, 2)
                        full["preview_scale"] = 1.0
                        full["full_res_export"] = True
                        return _cache_fullres_export_manifest(
                            full, work_dir, source_stat.st_mtime_ns, source_stat.st_size,
                            blueprint_sig, len(pages),
                        )

        # 3. Cold decode: ruta binaria directa IFD0 o fallback PIL thread-safe
        arr_full = _read_tiff_composite_direct(master_path, meta) if meta is not None else None
        if arr_full is not None:
            rgb_source = arr_full.shape[2] != 4
            if _is_blank_composite_array(arr_full, mode="RGB" if rgb_source else "CMYK"):
                return None
            if rgb_source:
                arr_full = np.asarray(Image.fromarray(arr_full, mode="RGB").convert("CMYK"))
        else:
            prev_max = Image.MAX_IMAGE_PIXELS
            Image.MAX_IMAGE_PIXELS = None
            try:
                with _open_tiff_skip_heavy_tags(master_path) as im0:
                    detected_dpi = _image_dpi(im0)
                    full_dpi = detected_dpi if detected_dpi >= 50.0 else 300.0
                    if full_dpi > 350.0:
                        resize_factor = min(resize_factor, 300.0 / full_dpi)
                    full_w = max(1, int(round(full_w * resize_factor)))
                    full_h = max(1, int(round(full_h * resize_factor)))
                    full_dpi *= resize_factor
                    rgb_source = im0.mode != "CMYK"
                    source_icc = im0.info.get("icc_profile")
                    image = im0.convert("CMYK") if rgb_source else im0.copy()
                if not rgb_source and source_icc:
                    icc = source_icc
                if _is_blank_composite(image):
                    return None
                arr_full = np.asarray(image)
            except Exception:
                return None
            finally:
                Image.MAX_IMAGE_PIXELS = prev_max

        _set_icc_name()
        orig_h, orig_w = arr_full.shape[:2]

        if artboards:
            for idx, page in enumerate(pages, start=1):
                rect = page.get("rect") or {}
                try:
                    x0 = max(0, min(orig_w, int(round(float(rect.get("left", 0))))))
                    y0 = max(0, min(orig_h, int(round(float(rect.get("top", 0))))))
                    x1 = max(x0, min(orig_w, int(round(float(rect.get("right", 0))))))
                    y1 = max(y0, min(orig_h, int(round(float(rect.get("bottom", 0))))))
                except (TypeError, ValueError):
                    x0 = y0 = x1 = y1 = 0
                if x1 > x0 and y1 > y0:
                    crop_arr = np.ascontiguousarray(arr_full[y0:y1, x0:x1])
                else:
                    try:
                        cw = max(1, int(round(float(rect.get("width", 100)))))
                        ch = max(1, int(round(float(rect.get("height", 100)))))
                    except (TypeError, ValueError):
                        cw, ch = 1, 1
                    crop_arr = np.zeros((ch, cw, 4), dtype=np.uint8)
                bg_name = "full_pag_%02d_bg.tif" % idx
                bg_path = os.path.join(work_dir, bg_name)
                crop_down = _downsample_arr(crop_arr)
                ch_d, cw_d = crop_down.shape[:2]
                bg_key = "%s|%d|%d|%dx%d|ab_%d" % (
                    abs_master, st.st_mtime_ns, st.st_size, cw_d, ch_d, idx)
                cache_hash = hashlib.sha1(bg_key.encode("utf-8")).hexdigest()[:20]
                cached_tif = os.path.join(_persistent_bg_cache_dir(), "bg_%s.tif" % cache_hash)
                _link_or_write_bg_tif(crop_down, bg_path, cached_tif, full_dpi, icc)
                if icc:
                    _icc.register_memory_background(bg_key, bg_path, crop_down, icc, full_dpi, icc_name)
                bi = page.get("background_info") or {}
                _page_info(page, bg_name, cw_d, ch_d,
                           int(bi.get("width") or preview_w),
                           int(bi.get("height") or preview_h),
                           bg_key=bg_key)
        else:
            arr_down = _downsample_arr(arr_full)
            full_h, full_w = arr_down.shape[:2]
            bg_key = "%s|%d|%d|%dx%d|full" % (
                abs_master, st.st_mtime_ns, st.st_size, full_w, full_h)
            cache_hash = hashlib.sha1(bg_key.encode("utf-8")).hexdigest()[:20]
            cached_tif = os.path.join(_persistent_bg_cache_dir(), "bg_%s.tif" % cache_hash)
            work_tif = os.path.join(work_dir, "full_bg.tif")
            _link_or_write_bg_tif(arr_down, work_tif, cached_tif, full_dpi, icc)
            if icc:
                _icc.register_memory_background(bg_key, work_tif, arr_down, icc, full_dpi, icc_name)
            for page in pages:
                bi = page.get("background_info") or {}
                _page_info(page, "full_bg.tif", full_w, full_h,
                           int(bi.get("width") or preview_w),
                           int(bi.get("height") or preview_h),
                           bg_key=bg_key)
        full["width"] = full_w
        full["height"] = full_h

    if resize_factor < 0.9999:
        full["resize_factor"] = round(resize_factor, 6)
    full["dpi"] = round(full_dpi, 2)
    full["source_dpi"] = round(full_dpi, 2)
    full["preview_scale"] = 1.0
    full["full_res_export"] = True
    return _cache_fullres_export_manifest(
        full, work_dir, source_stat.st_mtime_ns, source_stat.st_size,
        blueprint_sig, len(pages),
    )


def _attach_preview_manifest(compiled_root, template_id, file_path, template,
                             meta: dict, inspected: dict | None = None,
                             prepared_slots: list | None = None,
                             grouped_pages: list | None = None,
                             active_tids: set | None = None,
                             warnings: list | None = None) -> str | None:
    """Vincula (o crea) el paquete compilado del diseno recien importado."""
    if not compiled_root:
        return None
    os.makedirs(str(compiled_root), exist_ok=True)
    target = os.path.basename(str(template.get("file_name") or file_path)).casefold()
    signature = _source_signature(file_path)
    for path, data in _iter_manifests(compiled_root):
        tpl = data.get("template") or {}
        names = [tpl.get("source_name"), tpl.get("name")]
        if not any(os.path.basename(str(name or "")).casefold() == target
                   for name in names if name):
            continue
        # El manifest es de otra version del maestro: no reusar fondos ni
        # coordenadas viejas. Sin firma completa se regenera.
        if not signature or (
                data.get("source_size") != signature["source_size"]
                or data.get("source_mtime_ns") != signature["source_mtime_ns"]):
            continue
        # No robar la carpeta compilada de otra plantilla viva (mismo nombre de
        # archivo en otra sucursal); solo se adopta un manifest huerfano.
        existing_tid = tpl.get("id")
        if (active_tids is not None and existing_tid is not None
                and int(existing_tid) in active_tids
                and int(existing_tid) != int(template_id)):
            continue
        # Un manifest multipagina con un solo fondo compartido es el bug de
        # vista previa vieja: se recompila por pagina en lugar de adoptarlo.
        if (grouped_pages and len(grouped_pages) > 1
                and any(p.get("shared_background")
                        for p in (data.get("pages") or []))):
            continue
        tpl["id"] = int(template_id)
        data["template"] = tpl
        _write_manifest_atomic(path, data)
        meta["compiled_manifest"] = _rel_manifest_path(path, compiled_root)
        meta["compiled_pages"] = len(data.get("pages") or [])
        return path
    ext = os.path.splitext(str(file_path))[1].lower()
    compile_native = bool(
        grouped_pages and len(grouped_pages) > 1
        and ext in (".tif", ".tiff", ".psd", ".psb")
        and _detect_structure(inspected) == "pag_folders"
    )
    if compile_native and len(grouped_pages) > _MULTIPAGE_NATIVE_MAX_PAGES:
        if warnings is not None:
            warnings.append(
                "El archivo tiene %d páginas; se generó una vista previa rápida "
                "compartida y cada página se compilará al exportar."
                % len(grouped_pages))
        compile_native = False
    return _build_preview_manifest(compiled_root, template_id, file_path,
                                   template, meta, inspected=inspected,
                                   prepared_slots=prepared_slots,
                                   grouped_pages=grouped_pages,
                                   compile_multipage_native=compile_native,
                                   warnings=warnings)


# --------------------------------------------------------------------------- #
# 1. Analisis en background + Onboarding sin Excel                            #
# --------------------------------------------------------------------------- #
def _detect_price_label(text: str) -> str | None:
    clean = _matcher.strip_accents(_clean(text))
    if not clean:
        return None
    matches = []
    for label, pat in _PRICE_LABEL_PATTERNS:
        for m in pat.finditer(clean):
            if label == "doble" and _clean(clean[:m.start()]) \
                    and not _is_junk_text(_clean(clean[:m.start()])):
                # ``DOUBLE BURGER`` es nombre; ``DOBLE`` junto al precio es tamano.
                continue
            matches.append((m.start(), label))
    if matches:
        matches.sort(key=lambda x: x[0])
        return matches[-1][1]
    return None


def _strip_price_labels(text: str) -> str:
    if not text:
        return ""
    # ``DOUBLE`` puede ser parte del nombre ("DOUBLE CHEESE").  Solo se
    # elimina como etiqueta cuando el renglon completo es una porcion.
    stripped = _NAME_LABEL_WORDS_RE.sub(" ", str(text))
    # Quita parentesis vacios '()' pero conserva parentesis balanceados como '(240 g)' o '(2 Pz)'
    stripped = re.sub(r"\(\s*\)", " ", stripped)
    stripped = re.sub(r"^[\s/:,\-|.)]+|[\s/:,\-|(]+$", "", stripped)
    while stripped.endswith(")") and stripped.count(")") > stripped.count("("):
        stripped = stripped[:-1].rstrip(" /:,-|.")
    while stripped.startswith("(") and stripped.count("(") > stripped.count(")"):
        stripped = stripped[1:].lstrip(" /:,-|.")
    return _clean(stripped)


def _resolve_multi_price_line_dish(layer: dict, line_index: int, seg_before_0: str,
                                   line_slots: list, active_layers: list) -> str:
    candidate = _strip_price_labels(seg_before_0)
    if candidate and not _is_junk_text(candidate):
        return candidate

    try:
        recs = _matcher.line_records(layer)
    except Exception:
        recs = []
    if recs and not _matcher._is_heading_layer(layer, recs):
        for r in reversed(recs[:line_index]):
            raw_line = _clean(r.get("text"))
            if not raw_line or extract_price_tokens(raw_line):
                continue
            cleaned = _strip_price_labels(raw_line)
            if cleaned and not _is_junk_text(cleaned):
                return cleaned

    for s in line_slots:
        md = _strip_price_labels(_clean(s.get("matched_dish_text")))
        if md and not _is_junk_text(md):
            return md

    line_y = recs[line_index]["y"] if line_index < len(recs) else None
    if line_y is not None:
        best_title, best_dy = None, 150.0
        for other in active_layers:
            if other.get("index") == layer.get("index") or not other.get("text"):
                continue
            try:
                orecs = _matcher.line_records(other)
            except Exception:
                continue
            if _matcher._is_heading_layer(other, orecs):
                continue
            for r in orecs:
                otxt = _clean(r.get("text"))
                if not otxt or extract_price_tokens(otxt):
                    continue
                cleaned = _strip_price_labels(otxt)
                if not cleaned or _is_junk_text(cleaned):
                    continue
                dy = abs(float(r.get("y", 0.0)) - float(line_y))
                if dy < best_dy:
                    best_dy = dy
                    best_title = cleaned
        if best_title:
            return best_title

    lname = _clean(layer.get("name"))
    if lname and not _GENERIC_GROUP_RE.match(lname):
        no_toks = re.sub(r"\+?\s*\$\s*[\d.,]+", " ", lname)
        cleaned_lname = _strip_price_labels(no_toks)
        if cleaned_lname and not _GENERIC_GROUP_RE.match(cleaned_lname) and not _is_junk_text(cleaned_lname):
            return cleaned_lname

    parts = [_clean(p) for p in (layer.get("path") or "").split(" / ")]
    for seg in reversed(parts[:-1]):
        if seg and not _PAGE_RE.match(seg) and not _GENERIC_GROUP_RE.match(seg):
            return seg

    return "Platillo"


_BRANDING_PATH_SEG_RE = re.compile(r"^(?:logo|logotipo|brand(?:ing)?|marca)$", re.IGNORECASE)
_NON_DISH_PATH_SEG_RE = re.compile(
    r"^(?:title|sub\s*title(?:\s*\d+)?|main\s+text|text|info|phone|address|"
    r"call(?:\s*copy)?|social\s*network|contact(?:\s*\d+|\s*text)?|"
    r"free[\s-]*delivery|delivery|special[\s-]*offer(?:[\s-]*text)?)$",
    re.IGNORECASE,
)
_NON_PRICE_PATH_SEG_RE = re.compile(
    r"^(?:title|sub\s*title(?:\s*\d+)?|main\s+text|phone|address|"
    r"call(?:\s*copy)?|social\s*network|contact(?:\s*\d+|\s*text)?|"
    r"free[\s-]*delivery|delivery|special[\s-]*offer(?:[\s-]*text)?)$",
    re.IGNORECASE,
)


def _is_branding_layer_path(path: str) -> bool:
    parts = [_clean(p) for p in (path or "").split(" / ")]
    return any(_BRANDING_PATH_SEG_RE.match(seg) for seg in parts[:-1] if seg)


def _is_non_dish_layer_path(path: str) -> bool:
    parts = [_clean(p) for p in (path or "").split(" / ")]
    return (_is_branding_layer_path(path)
            or any(_NON_DISH_PATH_SEG_RE.match(seg) for seg in parts[:-1] if seg))


_NOTE_LINE_RE = re.compile(
    r"^(?:acompanad[oa]s?\s+de\b|todos?\s+los?\b|todas?\s+las?\b|"
    r"el\s+gramaje\b|precio\s+por\b)",
    re.IGNORECASE,
)


def _looks_like_note_line(text: str) -> bool:
    """Nota/leyenda de carta (no es un platillo)."""
    clean = _clean(text)
    if not clean:
        return True
    low = _matcher.strip_accents(clean)
    if _NOTE_LINE_RE.match(low) or _matcher.is_legend_text(clean):
        return True
    if re.match(r"^(?:arma\s+tus?|elige\s+tus?|escoge\s+tus?|pregunta\s+por)\b",
                low, re.IGNORECASE):
        # Instruccion de "arma tu platillo", no un producto.
        return True
    return bool(re.search(r"\bincluyen\b", low, re.IGNORECASE))


_PORTION_DESC_RE = re.compile(r"^(?P<title>.*?\([^()]*\d[^()]*\))\s+(?P<tail>.+)$")


def _trim_portion_description(text: str) -> str:
    """Corta una descripcion pegada tras la porcion: 'Latte (350 ml) Taro, ...'."""
    clean = _clean(text)
    m = _PORTION_DESC_RE.match(clean)
    if not m:
        return clean
    tail = m.group("tail")
    if "," in tail or tail.rstrip().endswith("."):
        return _clean(m.group("title"))
    return clean


_DESC_START_RE = re.compile(
    r"^(?:base\s+de\b|con\s+crema\b|normal\s+o\b|dos\s+tazas\b|"
    r"pregunta\s+por\b|caliente\s+o\b|servido\s+con\b|acompa[nñ]ado\b|"
    r"todos?\s+los\b|todas?\s+las\b|incluye\b|el\s+platillo\b|hecho\s+con\b)",
    re.IGNORECASE,
)


def _looks_like_description_line(text: str, font_name: str = "") -> bool:
    clean = _clean(text)
    if not clean:
        return True
    if _looks_like_note_line(clean):
        return True
    fn = (font_name or "").lower()
    if ("italic" in fn or "oblique" in fn) and "bold" not in fn:
        return True
    low = clean.lower()
    if ".." in low or "lorem ipsum" in low or "consectetur" in low or "adipiscing" in low:
        return True
    if low.startswith("with ") or low.startswith("chips +") or low.startswith("kids special"):
        return True
    if _is_section_only_heading(clean):
        return True
    if _DESC_START_RE.match(_matcher.strip_accents(clean)):
        return True
    if len(clean) > 48 or len(clean.split()) >= 7:
        return True
    return False


def _group_name_from_path(path: str) -> str:
    """Ultimo segmento de grupo con nombre util (evita 'Precio ...')."""
    parts = [_clean(p) for p in (path or "").split(" / ")]
    for seg in reversed(parts[:-1]):
        if not seg or _PAGE_RE.match(seg) or _GENERIC_GROUP_RE.match(seg):
            continue
        if re.match(r"^precios?(?:\s|$)", seg, re.IGNORECASE):
            continue
        if _is_non_dish_layer_path(seg) or _matcher.is_non_dish_text(seg) \
                or _matcher.is_section_heading_text(seg, path):
            continue
        return seg
    return ""


def _title_block_join(names: list, recs: list) -> str:
    """Une el titulo partido en renglones consecutivos de UNA misma tarjeta."""
    if not names or len(names) > 4:
        return ""
    if int(names[-1][0]) - int(names[0][0]) != len(names) - 1:
        return ""
    if float(names[-1][2]) - float(names[0][2]) > 250.0:
        return ""
    sizes = [float(r.get("size") or 0.0) for r in recs if r["text"].strip()]
    if not sizes or min(sizes) <= 0 or max(sizes) < min(sizes) * 1.35:
        return ""
    max_size = max(sizes)
    last_y = float(names[-1][2])
    for r in recs:
        if not r["text"].strip() or extract_price_tokens(r["text"]):
            continue
        size = float(r.get("size") or 0.0)
        if size < max_size * 0.75 and float(r.get("y") or 0.0) < last_y + 5.0:
            # Hay descripcion entre los renglones: son dos platillos, no un titulo.
            return ""
    return " ".join(n[1] for n in names)


def _dish_from_layer_name(layer: dict) -> str:
    """Nombre de emergencia desde el nombre/capa, sin precio ni descripcion pegada."""
    name = _clean(layer.get("name"))
    if not name:
        return ""
    text = ((layer.get("text") or {}).get("text") or "")
    first = ""
    for s, e in split_lines(text):
        first = _clean(text[s:e])
        if first:
            break
    if extract_price_tokens(name) or len(name) > 60:
        name = first or name
    if not name or extract_price_tokens(name):
        return ""
    name = _trim_portion_description(_strip_price_labels(name))
    if (_is_junk_text(name) or _looks_like_note_line(name)
            or _matcher.is_section_label_text(name)):
        return ""
    return name


def _resolve_single_price_slot_dish_and_label(
    slot: dict,
    layer: dict,
    active_layers: list[dict],
    layer_by_idx: dict[int, dict],
    headings: list[dict],
) -> tuple[str, str, str]:
    """Resuelve (dish_name, dish_layer_path, price_label) para un slot de 1 precio."""
    raw_dish = _clean(slot.get("matched_dish_text"))
    dish_path = slot.get("dish_layer_path") or ""
    plabel = _clean(slot.get("price_label")) or "default"

    full_text = ((layer.get("text") or {}).get("text") or "")
    lines = split_lines(full_text)
    ln_idx = slot.get("line_index")
    if isinstance(ln_idx, int) and 0 <= ln_idx < len(lines):
        ls, le = lines[ln_idx]
        line_text = full_text[ls:le]
    else:
        ls = 0
        line_text = str(slot.get("expected_line_context") or full_text)

    ts = max(0, int(slot.get("token_start") or 0) - ls)
    te = max(ts, int(slot.get("token_end") or 0) - ls)
    inline_rem = _clean(line_text[:ts] + " " + line_text[te:])
    if inline_rem:
        det_lbl = _detect_price_label(inline_rem)
        if det_lbl:
            plabel = det_lbl
        stripped_inline = _strip_price_labels(inline_rem)
        if stripped_inline and not _is_junk_text(stripped_inline):
            return stripped_inline, (layer.get("path") or ""), plabel
        # El texto inline era solo una etiqueta de tamano (ej. 'SML $8' o 'L $13.50')
        raw_dish = ""
        slot["is_inline"] = False

    heading_texts = {_clean(h.get("text")).lower() for h in (headings or []) if h.get("text")}
    p_bbox = layer.get("bbox") or {}
    p_top = float(p_bbox.get("top") or 0.0)
    p_bottom = float(p_bbox.get("bottom") or p_top)
    p_cy = 0.5 * (p_top + p_bottom)
    p_left = float(p_bbox.get("left") or 0.0)
    p_parent = _matcher.parent_group(layer.get("path") or "")
    # El Y del renglon concreto, no el centro de una columna de 13 precios.
    try:
        p_recs = _matcher.line_records(layer)
    except Exception:
        p_recs = []
    p_line_y = (float(p_recs[ln_idx].get("y") or 0.0)
                if isinstance(ln_idx, int) and 0 <= ln_idx < len(p_recs) else p_cy)

    if raw_dish and not _is_junk_text(raw_dish):
        cleaned_raw = _strip_price_labels(raw_dish)
        if cleaned_raw and not _is_junk_text(cleaned_raw):
            # Verificar si raw_dish vino de una capa multi-linea valida o del mismo subgrupo
            dish_layer = next(
                (l for l in active_layers if l.get("path") == dish_path), None
            )
            if dish_layer is not None:
                d_text = ((dish_layer.get("text") or {}).get("text") or "")
                d_nonempty = [1 for s, e in split_lines(d_text) if d_text[s:e].strip()]
                d_bbox = dish_layer.get("bbox") or {}
                d_cy = 0.5 * (float(d_bbox.get("top") or 0.0) + float(d_bbox.get("bottom") or 0.0))
                d_parent = _matcher.parent_group(dish_path)
                try:
                    d_recs = _matcher.line_records(dish_layer)
                except Exception:
                    d_recs = []
                # Titulo partido ('LASAÑa a la' + 'boloñesa'): usar el nombre completo.
                d_names = _name_like_lines(dish_layer)
                full_title = ""
                if len(d_names) == 1:
                    full_title = d_names[0][1]
                elif 2 <= len(d_names) <= 4:
                    full_title = _title_block_join(d_names, d_recs)
                if full_title:
                    raw_norm = _matcher.normalize_name(cleaned_raw)
                    full_norm = _matcher.normalize_name(full_title)
                    if raw_norm and raw_norm in full_norm and len(full_norm) > len(raw_norm):
                        cleaned_raw = full_title
                p_recs = _matcher.line_records(layer)
                p_y = (float(p_recs[ln_idx].get("y") or 0.0)
                       if isinstance(ln_idx, int) and ln_idx < len(p_recs) else p_cy)
                wanted = _matcher.normalize_name(cleaned_raw)
                matching_y = [float(r.get("y") or 0.0) for r in d_recs
                              if wanted and _matcher.normalize_name(r.get("text")) == wanted]
                if matching_y:
                    d_y = min(matching_y, key=lambda y: abs(y - p_y))
                else:
                    d_y = float((slot.get("bbox_json") or {}).get("line_y") or d_cy)
                same_row = abs(d_y - p_y) <= 95.0
                d_left = float(d_bbox.get("left") or 0.0)
                d_right = float(d_bbox.get("right") or 0.0)
                p_right = float(p_bbox.get("right") or p_left)
                same_column = (
                    d_left < p_right - 10.0
                    and d_right <= p_right + 120.0
                    and (p_left - d_right) <= 1200.0
                )
                # Un platillo que arranca a la derecha del precio pertenece a
                # otra columna, aunque comparta el mismo grupo de Photoshop.
                right_of_price = d_left >= p_right - 10.0
                if len(d_nonempty) >= 2:
                    associated = not right_of_price and (
                        d_parent == p_parent or (same_row and same_column))
                else:
                    associated = not right_of_price and (
                        d_parent == p_parent or abs(d_cy - p_cy) <= 65.0)
                if (not _is_non_dish_layer_path(dish_path)
                        and cleaned_raw.lower() not in heading_texts
                        and associated):
                    return cleaned_raw, dish_path, plabel
                # Un match multilineo lejano suele ser un logo/plantilla, no el platillo.
                raw_dish = ""
                dish_path = ""
            elif not _is_non_dish_layer_path(dish_path) and cleaned_raw.lower() not in heading_texts:
                return cleaned_raw, dish_path, plabel

    # 1b. Titulo en un renglon anterior DENTRO de la misma capa mixta
    #     (MVP: 'PLATO DE FRUTA' / 'JUGOS NATURALES' encima de su precio).
    if isinstance(ln_idx, int) and ln_idx > 0:
        try:
            srecs = _matcher.line_records(layer)
        except Exception:
            srecs = []
        titles = _matcher._mixed_layer_titles(srecs, extract_price_tokens(full_text))
        title = _matcher._title_before(titles, ln_idx) if titles else None
        if title is not None:
            cleaned = _trim_portion_description(
                _strip_price_labels(_clean(title.get("text"))))
            if (cleaned and not _is_junk_text(cleaned)
                    and not _looks_like_note_line(cleaned)
                    and not _matcher.is_section_label_text(cleaned)
                    and not _looks_like_description_line(
                        cleaned, str(title.get("font") or ""))):
                return cleaned, (layer.get("path") or ""), plabel
        base_size = float(srecs[ln_idx].get("size") or 0.0) if ln_idx < len(srecs) else 0.0
        for r in reversed(srecs[:ln_idx]):
            txt = _clean(r.get("text"))
            if not txt or extract_price_tokens(txt):
                continue
            cleaned = _trim_portion_description(_strip_price_labels(txt))
            if (not cleaned or _is_junk_text(cleaned) or _looks_like_note_line(cleaned)
                    or _matcher.is_section_label_text(cleaned)):
                continue
            if _looks_like_description_line(cleaned, str(r.get("font") or "")):
                continue
            if cleaned[0].islower():
                continue
            size = float(r.get("size") or 0.0)
            if base_size and size < base_size * 0.85:
                continue
            return cleaned, (layer.get("path") or ""), plabel

    # 1. Renglon/encabezado de nombre a la misma altura en una capa vecina.
    #     (columnas de nombres: cervezas, guisos; titulos partidos en 2 renglones.)
    line_cands = []
    p_right = float(p_bbox.get("right") or p_left)
    for other in active_layers:
        if other.get("index") == layer.get("index") or not other.get("text"):
            continue
        o_path = other.get("path") or ""
        if _is_non_dish_layer_path(o_path):
            continue
        o_text = ((other.get("text") or {}).get("text") or "")
        if extract_price_tokens(o_text):
            continue
        try:
            o_recs = _matcher.line_records(other)
        except Exception:
            continue
        if _matcher._is_heading_layer(other, o_recs):
            continue
        o_names = _name_like_lines(other)
        if not o_names:
            continue
        o_bbox = other.get("bbox") or {}
        o_left = float(o_bbox.get("left") or 0.0)
        o_right = float(o_bbox.get("right") or o_left)
        if o_left >= p_right - 10.0:
            continue
        gap = max(0.0, p_left - o_right)
        if gap > 600.0:
            continue
        same_parent = _matcher.parent_group(o_path) == p_parent
        # Titulo partido en 2-3 renglones dentro de una misma tarjeta:
        # 'ravioles' / 'fritos(6 pz)' es un solo platillo, no dos filas.
        if 2 <= len(o_names) <= 4:
            joined = _title_block_join(o_names, o_recs)
            if joined:
                y_first = float(o_names[0][2])
                y_last = float(o_names[-1][2])
                if y_first - 60.0 <= p_line_y <= y_last + 60.0:
                    if not (_is_junk_text(joined) or _looks_like_note_line(joined)):
                        dy = abs(0.5 * (y_first + y_last) - p_line_y)
                        line_cands.append((dy - 1.0, gap, 0 if same_parent else 1,
                                           joined, o_path))
                    continue
        for _i, ntext, ny in o_names:
            dy = abs(float(ny) - p_line_y)
            if dy > 90.0:
                continue
            line_cands.append((dy, gap, 0 if same_parent else 1, ntext, o_path))
    if line_cands:
        line_cands.sort(key=lambda item: (item[0], item[2], item[1]))
        return line_cands[0][3], line_cands[0][4], plabel

    # 1b. Buscar en el mismo subgrupo de PSD (p. ej. 'Menu 01 / 01' o 'Back Side / Group 3')
    note_seen = False
    if p_parent:
        siblings = []
        for other in active_layers:
            if other.get("index") == layer.get("index") or not other.get("text"):
                continue
            if _matcher.parent_group(other.get("path") or "") != p_parent:
                continue
            if _is_non_dish_layer_path(other.get("path") or ""):
                continue
            o_text = ((other.get("text") or {}).get("text") or "")
            if extract_price_tokens(o_text):
                continue
            if _looks_like_note_line(o_text):
                note_seen = True
                continue
            try:
                o_recs = _matcher.line_records(other)
            except Exception:
                o_recs = []
            if _decorative_heading(other, o_recs):
                continue
            if _matcher._is_heading_layer(other, o_recs):
                continue
            o_names = _name_like_lines(other)
            if len(o_names) >= 2:
                # Nunca usar el texto completo de una capa con varios platillos.
                continue
            if o_names:
                o_clean = o_names[0][1]
                o_y = float(o_names[0][2])
            else:
                o_clean = ""
                o_y = 0.5 * (float((other.get("bbox") or {}).get("top") or 0.0)
                             + float((other.get("bbox") or {}).get("bottom") or 0.0))
                for r in o_recs:
                    txt = _clean(r.get("text"))
                    if txt and not extract_price_tokens(txt):
                        o_clean = _strip_price_labels(txt)
                        o_y = float(r.get("y") or 0.0)
                        break
            if not o_clean or _is_junk_text(o_clean) or o_clean.lower() in heading_texts:
                continue
            if _looks_like_note_line(o_clean) or _matcher.is_section_label_text(o_clean):
                note_seen = True
                continue
            runs = ((other.get("text") or {}).get("engine") or {}).get("style_runs") or []
            r0 = runs[0] if runs else {}
            fn = str(r0.get("font_name") or "")
            sz = float(r0.get("font_size") or 0.0)
            is_desc = _looks_like_description_line(o_clean, fn)
            o_bbox = other.get("bbox") or {}
            o_left = float(o_bbox.get("left") or 0.0)
            o_right = float(o_bbox.get("right") or o_left)
            p_right = float(p_bbox.get("right") or p_left)
            if o_left >= p_right - 10.0:
                # Nombre a la derecha del precio: es otra columna, no su platillo.
                continue
            dy = abs(o_y - p_line_y)
            # Un precio nunca toma una tarjeta lejana (otra seccion de la pagina).
            if dy > 350.0:
                continue
            col_gap = max(0.0, p_left - o_right)
            siblings.append((is_desc, 0 if col_gap <= 200.0 else 1,
                             dy, -sz, col_gap, o_clean,
                             other.get("path") or ""))
        if siblings:
            siblings.sort(key=lambda item: (item[0], item[1], item[2], item[4], item[3]))
            return siblings[0][5], siblings[0][6], plabel
        if note_seen:
            group_name = _group_name_from_path(layer.get("path") or "")
            if group_name:
                return group_name, (layer.get("path") or ""), plabel

    # 2. Buscar en la misma fila horizontal a la izquierda del precio (plantillas .ai / planas)
    row_cands = []
    for other in active_layers:
        if other.get("index") == layer.get("index") or not other.get("text"):
            continue
        o_path = other.get("path") or ""
        if _is_non_dish_layer_path(o_path):
            continue
        o_text = ((other.get("text") or {}).get("text") or "")
        if extract_price_tokens(o_text):
            continue
        try:
            orecs = _matcher.line_records(other)
        except Exception:
            orecs = []
        if orecs and _matcher._is_heading_layer(other, orecs):
            continue
        o_names = _name_like_lines(other)
        if len(o_names) >= 2:
            continue
        if o_names:
            o_clean = o_names[0][1]
        else:
            o_clean = ""
            for r in orecs:
                txt = _clean(r.get("text"))
                if txt:
                    o_clean = _strip_price_labels(txt)
                    break
        if not o_clean or _is_junk_text(o_clean) or o_clean.lower() in heading_texts:
            continue
        if _looks_like_note_line(o_clean) or _matcher.is_section_label_text(o_clean):
            continue
        runs = ((other.get("text") or {}).get("engine") or {}).get("style_runs") or []
        r0 = runs[0] if runs else {}
        fn = str(r0.get("font_name") or "")
        if _looks_like_description_line(o_clean, fn):
            continue
        o_bbox = other.get("bbox") or {}
        o_left = float(o_bbox.get("left") or 0.0)
        o_right = float(o_bbox.get("right") or o_left)
        o_top = float(o_bbox.get("top") or 0.0)
        o_bottom = float(o_bbox.get("bottom") or o_top)
        o_cy = 0.5 * (o_top + o_bottom)
        if p_left > 0 and o_left >= p_left + 10:
            continue
        dy = min(abs(o_top - p_line_y), abs(o_cy - p_line_y))
        if dy > 95.0:
            continue
        dx = max(0.0, p_left - o_right) if p_left >= o_left else 500.0
        if dx > 1200.0:
            continue
        # Penalizar si hay otro bloque de columnas en medio (dx grande)
        score = dy * 2.5 + dx * 0.15
        row_cands.append((score, dy, dx, o_clean, o_path))
    if row_cands:
        row_cands.sort(key=lambda item: (item[0], item[1], item[2]))
        return row_cands[0][3], row_cands[0][4], plabel

    # 3. Encabezado de seccion inmediato arriba (precio base sin nombre propio,
    #    p. ej. el precio general de 'CHILAQUILES' debajo de su titulo).
    head_best, head_dy = None, 800.0
    for other in active_layers:
        if other.get("index") == layer.get("index") or not other.get("text"):
            continue
        o_path = other.get("path") or ""
        if _is_non_dish_layer_path(o_path):
            continue
        if extract_price_tokens(str((other.get("text") or {}).get("text") or "")):
            continue
        try:
            o_recs = _matcher.line_records(other)
        except Exception:
            continue
        if not o_recs or not _matcher._is_heading_layer(other, o_recs):
            continue
        o_names = _name_like_lines(other)
        if not o_names:
            continue
        cand = o_names[0][1]
        if (_is_junk_text(cand) or _looks_like_note_line(cand)
                or _matcher.is_section_label_text(cand)):
            continue
        o_bottom = float((other.get("bbox") or {}).get("bottom") or 0.0)
        dy = p_line_y - o_bottom
        if -20.0 <= dy <= head_dy:
            head_best, head_dy = (cand, o_path), dy
    if head_best is not None:
        return head_best[0], head_best[1], plabel

    if raw_dish and not _is_junk_text(raw_dish):
        return raw_dish, dish_path, plabel
    group_name = _group_name_from_path(layer.get("path") or "")
    if group_name:
        return group_name, (layer.get("path") or ""), plabel
    return "", dish_path, plabel


_RESUME_DOTS_RE = re.compile(r"\.{3,}")
_GROUP_INTRO_RE = re.compile(r"(?:\b(?:de|del|con|en|para)\s*:?|:\s*)$", re.I)
_GROUP_UNIT_RE = re.compile(
    r"\(\s*\d+(?:[.,]\d+)?\s*(?:mls?|lts?|litros?|grs?|gramos?|kgs?|oz|onzas?|cc)\b[^)]*\)",
    re.I,
)


def _group_intro_prefix(text: str) -> str:
    clean = _clean(text)
    if (not clean or len(clean) > 45 or "..." in clean
            or extract_price_tokens(clean) or not _GROUP_INTRO_RE.search(clean)):
        return ""
    return clean.rstrip().rstrip(":").strip()


def _layer_body_font_size(layer: dict) -> float:
    runs = ((layer.get("text") or {}).get("engine") or {}).get("style_runs") or []
    sizes = sorted(float(r.get("font_size") or 0) for r in runs if (r.get("font_size") or 0) > 0)
    return sizes[len(sizes) // 2] if sizes else 0.0


def _is_price_only_line(text: str) -> bool:
    clean = _clean(text)
    if not clean or not extract_price_tokens(clean):
        return False
    clean = _ALL_LABEL_WORDS_RE.sub(" ", clean)
    return not re.sub(r"[\$€+\d.,\s]", "", clean)


def _decorative_heading(layer: dict, recs: list, body_size: float | None = None) -> bool:
    """Cabecera decorativa: tamano relativo al cuerpo del menu."""
    nonempty = [r for r in recs if r["text"].strip()]
    if not nonempty:
        return True
    if len(nonempty) <= 2 and _matcher._is_heading_layer(layer, recs, body_size):
        return True
    return max(float(r.get("size") or 0) for r in nonempty) >= 100.0


_BOLD_FONT_RE = re.compile(r"bold|black|heavy|semibold|demi|extrabold", re.IGNORECASE)


_TITLE_CONTINUATION_RE = re.compile(
    r"\b(?:de|del|con|en|al|y|o|a\s+la|para)$", re.IGNORECASE)


def _title_continues(text: str) -> bool:
    """Titulo que claramente sigue en el renglon de abajo ('Agua de', 'LASAÑa a la')."""
    return bool(_TITLE_CONTINUATION_RE.search(_clean(text).rstrip(".")))


def _name_like_lines(layer: dict) -> list[tuple[int, str, float]]:
    """Renglones de nombre real de una capa de texto multi-linea.

    Cuando la capa trae jerarquia tipografica (titulo negrita/grande vs
    descripcion regular/pequena) se queda solo con el renglon de titulo.
    """
    try:
        recs = _matcher.line_records(layer)
    except Exception:
        return []
    nonempty = [r for r in recs if r["text"].strip()]
    if not nonempty:
        return []
    sizes = sorted(float(r.get("size") or 0) for r in nonempty if (r.get("size") or 0) > 0)
    med = sizes[len(sizes) // 2] if sizes else 0.0
    max_size = sizes[-1] if sizes else 0.0
    min_size = sizes[0] if sizes else 0.0
    has_size_hierarchy = bool(min_size > 0 and max_size >= min_size * 1.15)
    fonts = [str(r.get("font") or "") for r in nonempty]
    any_bold = any(_BOLD_FONT_RE.search(f) for f in fonts)
    any_regular = any(not _BOLD_FONT_RE.search(f) for f in fonts)
    has_weight_hierarchy = any_bold and any_regular
    has_body_hierarchy = any(
        not re.search(r"light|italic|oblique", f, re.IGNORECASE) for f in fonts
    ) and any(re.search(r"light|italic|oblique", f, re.IGNORECASE) for f in fonts)
    out = []
    out_meta = []  # (ultimo renglon, tamano) para unir titulos partidos
    group_prefix = ""
    group_indented = None
    for r in nonempty:
        line = _clean(r["text"])
        if not line or extract_price_tokens(line):
            continue
        if _looks_like_note_line(line) or _matcher.is_section_label_text(line):
            continue
        intro_prefix = _group_intro_prefix(line)
        if intro_prefix:
            group_prefix = intro_prefix
            group_indented = None
            continue
        # Un encabezado con ':' agrupa a sus hijos. Si vienen indentados
        # ("Jarra (1.75 L) de:" + "\tHorchata") el grupo termina al volver
        # al margen; si la carta los lista sin sangria, se conserva el
        # comportamiento historico de prefijar los renglones siguientes.
        indented = bool(str(r.get("text") or "")[:1].isspace())
        if group_prefix:
            if group_indented is None:
                group_indented = indented
            if group_indented and not indented:
                group_prefix = ""
                group_indented = None
        size = float(r.get("size") or 0)
        font = str(r.get("font") or "")
        bold = bool(_BOLD_FONT_RE.search(font)) or bool(r.get("bold"))
        clear_title = False
        if has_size_hierarchy or has_weight_hierarchy or has_body_hierarchy:
            title_by_size = has_size_hierarchy and max_size > 0 and size >= max_size * 0.88
            title_by_weight = has_weight_hierarchy and bold
            title_by_body = has_body_hierarchy and not re.search(
                r"light|italic|oblique", font, re.IGNORECASE) \
                and max_size > 0 and size >= max_size * 0.88
            if not (title_by_size or title_by_weight or title_by_body):
                continue
            clear_title = True
        elif med and size < med * 0.7:
            continue
        if line[0].islower() and not clear_title:
            continue
        cleaned = _trim_portion_description(
            _strip_price_labels(_RESUME_DOTS_RE.sub(" ", line)))
        if not cleaned or _is_junk_text(cleaned):
            continue
        if not clear_title:
            has_portion = bool(re.search(r"\(\s*\d", line))
            if _looks_like_description_line(cleaned, font):
                continue
            if cleaned.endswith(".") and not has_portion:
                continue
        if group_prefix and (indented or not group_indented):
            prefix_units = {re.sub(r"\s+", "", _matcher.strip_accents(u).casefold())
                            for u in _GROUP_UNIT_RE.findall(group_prefix)}
            line_units = {re.sub(r"\s+", "", _matcher.strip_accents(u).casefold())
                          for u in _GROUP_UNIT_RE.findall(line)}
            if any(unit not in prefix_units for unit in line_units):
                group_prefix = ""
            else:
                prefix_words = _matcher.strip_accents(_clean(group_prefix)).casefold().split()
                line_words = _matcher.strip_accents(_clean(line)).casefold().split()
                if prefix_words and prefix_words[0] not in line_words:
                    cleaned = f"{group_prefix} {cleaned}"
        if (out and int(r["i"]) == out_meta[-1][0] + 1
                and abs(size - out_meta[-1][1]) < 1.0
                and _title_continues(out[-1][1])):
            # 'LASAÑa a la' + 'boloñesa' es un solo nombre partido en dos renglones.
            out[-1] = (out[-1][0], out[-1][1] + " " + cleaned, out[-1][2])
            out_meta[-1] = (int(r["i"]), size)
            continue
        out.append((int(r["i"]), cleaned, float(r.get("y") or 0.0)))
        out_meta.append((int(r["i"]), size))
    return out


def _name_layer_gap(player: dict, nlayer: dict) -> tuple[float, float] | None:
    """``(gap horizontal, dy vertical)`` si la capa de nombres es columna vecina."""
    if nlayer.get("index") == player.get("index"):
        return None
    p_box = player.get("bbox") or {}
    n_box = nlayer.get("bbox") or {}
    p_left = float(p_box.get("left") or 0.0)
    p_right = float(p_box.get("right") or p_left)
    p_top = float(p_box.get("top") or 0.0)
    p_bottom = float(p_box.get("bottom") or p_top)
    n_left = float(n_box.get("left") or 0.0)
    n_right = float(n_box.get("right") or n_left)
    n_top = float(n_box.get("top") or 0.0)
    n_bottom = float(n_box.get("bottom") or n_top)
    if max(p_top, n_top) >= min(p_bottom, n_bottom):
        return None
    if n_right <= p_left:
        gap = p_left - n_right
    elif n_left >= p_right:
        gap = n_left - p_right
    else:
        # Capas vecinas cuyos bbox se solapan en X (caja de texto ancha):
        # siguen siendo columnas distintas si comparten grupo y banda Y.
        gap = 0.0
    if gap > 500.0:
        return None
    p_parent = _matcher.parent_group(player.get("path") or "")
    n_parent = _matcher.parent_group(nlayer.get("path") or "")
    if p_parent and n_parent and p_parent != n_parent:
        # Un nombre de capa puede traer ' / ' dentro (p. ej. 'IND $128 / PAQ $197'),
        # asi que un padre puede ser prefijo valido del otro.
        if not (p_parent.startswith(n_parent + " / ")
                or n_parent.startswith(p_parent + " / ")):
            return None
    return gap, abs(p_top - n_top)


def _best_name_layer_for_price(player: dict, price_lines: list, name_layers: list):
    """Capa de nombres vecina (misma banda vertical y al costado) del precio."""
    best = None
    for nlayer, names in name_layers:
        if len(names) < len(price_lines):
            continue
        prox = _name_layer_gap(player, nlayer)
        if prox is None:
            continue
        first_dy = abs(float(price_lines[0].get("y") or 0.0) - names[0][2])
        score = (prox[0], first_dy)
        if best is None or score < best[0]:
            best = (score, names, nlayer)
    if best is None:
        return None
    return best[1], best[2]


def _median_y_gap(lines: list) -> float:
    ys = sorted(float(line[2]) for line in lines)
    gaps = sorted(b - a for a, b in zip(ys, ys[1:]) if b > a)
    return gaps[len(gaps) // 2] if gaps else 0.0


def _pair_cap(lines: list) -> float:
    gap = _median_y_gap(lines)
    return max(110.0, 1.8 * gap) if gap else 160.0


def _align_names_by_y(price_lines: list, names: list, cap: float) -> dict[int, int]:
    """Alinea precios y nombres por Y real, en orden y sin saltarse huecos.

    A diferencia del ``zip`` por indice, admite capas de nombres con renglones
    de mas (descripciones/encabezados filtrados) y deja sin pareja al precio
    cuyo nombre quede fuera del tope vertical.
    """
    n, m = len(price_lines), len(names)
    if not n or not m:
        return {}
    INF = float("inf")
    dp = [[INF] * (m + 1) for _ in range(n + 1)]
    bk = [[None] * (m + 1) for _ in range(n + 1)]
    dp[0][0] = 0.0
    for i in range(n + 1):
        for j in range(m + 1):
            cur = dp[i][j]
            if cur == INF:
                continue
            if i < n and j < m:
                dy = abs(float(price_lines[i].get("y") or 0.0) - names[j][2])
                if dy <= cap:
                    cost = cur + dy + 0.001 * abs(i - j)
                    if cost < dp[i + 1][j + 1]:
                        dp[i + 1][j + 1] = cost
                        bk[i + 1][j + 1] = ("m", i, j)
            if i < n and cur + cap < dp[i + 1][j]:
                dp[i + 1][j] = cur + cap
                bk[i + 1][j] = ("p", i, j)
            if j < m and cur + cap < dp[i][j + 1]:
                dp[i][j + 1] = cur + cap
                bk[i][j + 1] = ("n", i, j)
    pairs = {}
    i, j = n, m
    while (i, j) != (0, 0):
        step = bk[i][j]
        if step is None:
            break
        kind, pi, nj = step
        if kind == "m":
            pairs[pi] = nj
        i, j = pi, nj
    return pairs


def _stacked_name_lines_for_price(player: dict, name_layers: list):
    """Renglones de 2+ capas de nombres apiladas en la misma columna del precio."""
    candidates = []
    for nlayer, names in name_layers:
        prox = _name_layer_gap(player, nlayer)
        if prox is None:
            continue
        box = nlayer.get("bbox") or {}
        top = float(box.get("top") or 0.0)
        bottom = float(box.get("bottom") or top)
        candidates.append((top, bottom, names, nlayer))
    if len(candidates) < 2:
        return None
    candidates.sort(key=lambda c: (c[0], c[1]))
    # Dos columnas lado a lado no se mezclan: las apiladas comparten columna X.
    lefts = [float((c[3].get("bbox") or {}).get("left") or 0.0) for c in candidates]
    if max(lefts) - min(lefts) > 200.0:
        return None
    # Tampoco se mezclan versiones solapadas (alternativas de la misma pagina).
    for a, b in zip(candidates, candidates[1:]):
        height = min(a[1] - a[0], b[1] - b[0])
        overlap = min(a[1], b[1]) - max(a[0], b[0])
        if height > 0 and overlap > 0.2 * height:
            return None
    pooled = []
    for _top, _bottom, names, nlayer in candidates:
        for _i, text, y in names:
            pooled.append((text, nlayer.get("path") or "", float(y)))
    pooled.sort(key=lambda item: (item[2], item[0]))
    return pooled or None


def _rows_zip_by_index(price_lines: list, names: list) -> bool:
    """Las filas se emparejan 1:1 por orden cuando la primera coincide.

    En muchas cartas el texto del precio esta centrado dentro de su caja y su
    primer renglon cae ~media linea abajo del primer nombre; alinear por Y puro
    desplaza toda la columna un renglon (p. ej. 'SIN ALCOHOL').
    """
    if not price_lines or not names:
        return False
    pitch = _median_y_gap(names) or 100.0
    try:
        first_price = float(price_lines[0].get("y") or 0.0)
        first_name = float(names[0][2])
    except (TypeError, ValueError, IndexError):
        return False
    return abs(first_price - first_name) <= 0.7 * pitch


def _x_overlap_ratio(a: dict, b: dict) -> float:
    left = max(float(a.get("left") or 0.0), float(b.get("left") or 0.0))
    right = min(float(a.get("right") or 0.0), float(b.get("right") or 0.0))
    inter = max(0.0, right - left)
    width = min(float(a.get("right") or 0.0) - float(a.get("left") or 0.0),
                float(b.get("right") or 0.0) - float(b.get("left") or 0.0))
    return inter / width if width > 0 else 0.0


def _price_column_groups(price_layers: list) -> list:
    """Agrupa capas de precio que continuan la MISMA columna vertical.

    Las columnas viejas apiladas encima de la vigente se solapan en Y: esas no
    se agrupan (cada una conserva su propio emparejamiento y se avisa aparte).
    """
    groups = []
    for player, price_lines in sorted(
            price_layers,
            key=lambda item: (min(float(r.get("y") or 0.0) for r in item[1]),
                              item[0].get("index") or 0)):
        box = player.get("bbox") or {}
        top = float(box.get("top") or 0.0)
        bottom = float(box.get("bottom") or top)
        placed = False
        for group in groups:
            gbox = group["box"]
            if _x_overlap_ratio(box, gbox) < 0.6:
                continue
            gtop, gbottom = group["top"], group["bottom"]
            gap = 0.0
            if top >= gbottom:
                gap = top - gbottom
            elif bottom <= gtop:
                gap = gtop - bottom
            else:
                continue  # columnas solapadas: version vieja vs nueva
            if gap > 400.0:
                continue
            group["players"].append((player, price_lines))
            group["top"] = min(gtop, top)
            group["bottom"] = max(gbottom, bottom)
            group["box"] = {"left": min(float(gbox.get("left") or 0.0),
                                        float(box.get("left") or 0.0)),
                            "right": max(float(gbox.get("right") or 0.0),
                                         float(box.get("right") or 0.0)),
                            "top": group["top"], "bottom": group["bottom"]}
            placed = True
            break
        if not placed:
            groups.append({"players": [(player, price_lines)],
                           "top": top, "bottom": bottom, "box": dict(box)})
    return groups


def _parallel_price_name_pairs(active: list[dict]) -> dict[tuple[int, int], tuple[str, str]]:
    """Empareja cada renglon de precio con su renglon de nombre en paralelo.

    Los disenos reales guardan nombres y precios en capas de texto distintas
    con un salto de linea por renglon. Se alinean por indice de renglon y por
    banda horizontal, ignorando cabeceras decorativas de gran tamano. Una
    columna de precios puede cruzar 2+ capas de nombres apiladas (p. ej. un
    subgrupo visible 'Nuevo'); ahi se alinea cada precio por su Y real.
    """
    price_layers = []
    name_layers = []
    records = {}
    for layer in active:
        try:
            records[layer.get("index")] = _matcher.line_records(layer)
        except Exception:
            continue
    body_size = _matcher._document_body_size(
        [r for recs in records.values() for r in recs])
    for layer in active:
        text = ((layer.get("text") or {}).get("text") or "")
        if not text.strip():
            continue
        recs = records.get(layer.get("index")) or []
        if not recs:
            continue
        nonempty = [r for r in recs if r["text"].strip()]
        if not nonempty:
            continue
        price_lines = [r for r in nonempty if _is_price_only_line(r["text"])]
        if price_lines and len(price_lines) >= 0.7 * len(nonempty):
            price_layers.append((layer, price_lines))
            continue
        if extract_price_tokens(text) or _decorative_heading(layer, recs, body_size):
            continue
        names = _name_like_lines(layer)
        if len(names) >= 2:
            name_layers.append((layer, names))

    pairs: dict[tuple[int, int], tuple[str, str]] = {}
    single_groups: dict = {}
    handled: set = set()
    for group in _price_column_groups(price_layers):
        players = group["players"]
        if len(players) >= 2:
            all_lines = []
            owner_by_id = {}
            for player, price_lines in players:
                all_lines.extend(price_lines)
                for r in price_lines:
                    owner_by_id[id(r)] = player
            all_lines.sort(key=lambda r: (float(r.get("y") or 0.0), int(r.get("i") or 0)))
            synthetic = {"bbox": group["box"],
                         "path": players[0][0].get("path") or ""}
            stacked = _stacked_name_lines_for_price(synthetic, name_layers)
            if stacked and len(stacked) >= len(all_lines):
                if _rows_zip_by_index(all_lines, stacked):
                    matched = list(zip(range(len(all_lines)), range(len(all_lines))))
                else:
                    matched = list(_align_names_by_y(
                        all_lines, stacked, _pair_cap(stacked)).items())
                for pi, nj in matched:
                    pline = all_lines[pi]
                    owner = owner_by_id[id(pline)]
                    pairs[(owner.get("index"), int(pline["i"]))] = (
                        stacked[nj][0], stacked[nj][1])
                for player, _lines in players:
                    handled.add(player.get("index"))
    for player, price_lines in price_layers:
        if player.get("index") in handled:
            continue
        best = _best_name_layer_for_price(player, price_lines, name_layers)
        if best is None:
            stacked = _stacked_name_lines_for_price(player, name_layers)
            if stacked:
                if _rows_zip_by_index(price_lines, stacked):
                    matched = list(zip(range(len(price_lines)),
                                       range(min(len(price_lines), len(stacked)))))
                else:
                    matched = list(_align_names_by_y(
                        price_lines, stacked, _pair_cap(stacked)).items())
                for pi, nj in matched:
                    pairs[(player.get("index"), int(price_lines[pi]["i"]))] = (
                        stacked[nj][0], stacked[nj][1])
                continue
            continue
        names, nlayer = best
        if len(price_lines) >= 2:
            if _rows_zip_by_index(price_lines, names):
                matched = list(zip(range(len(price_lines)),
                                   range(min(len(price_lines), len(names)))))
            elif len(names) == len(price_lines):
                matched = list(zip(range(len(price_lines)), range(len(names))))
            else:
                matched = list(_align_names_by_y(
                    price_lines, names, _pair_cap(names)).items())
            for pi, nj in matched:
                pairs[(player.get("index"), int(price_lines[pi]["i"]))] = (
                    names[nj][1], nlayer.get("path") or ""
                )
            continue
        key = nlayer.get("index")
        group = single_groups.setdefault(
            key, {"nlayer": nlayer, "names": names, "players": []})
        group["players"].append((player, price_lines))

    # Varias capas de 1 precio contra una misma capa multi-linea de nombres:
    # emparejar por orden vertical (no repetir el primer nombre en todas).
    for group in single_groups.values():
        players = group["players"]
        names = sorted(group["names"], key=lambda n: (n[2], n[0]))
        if len(players) < 2 or len(names) < len(players):
            continue
        players.sort(key=lambda item: float(
            (item[0].get("bbox") or {}).get("top") or 0.0))
        npath = group["nlayer"].get("path") or ""
        if len(names) == len(players):
            selected = names
        else:
            free = list(names)
            selected = []
            for player, _p in players:
                box = player.get("bbox") or {}
                cy = 0.5 * (float(box.get("top") or 0.0)
                            + float(box.get("bottom") or 0.0))
                name = min(free, key=lambda n: abs(n[2] - cy))
                free.remove(name)
                selected.append(name)
        for (player, price_lines), name in zip(players, selected):
            for pline in price_lines:
                pairs[(player.get("index"), int(pline["i"]))] = (name[1], npath)
    return pairs


def _augment_missing_price_slots(slots: list, active: list, cat: dict,
                                 menu_type: str) -> list:
    """Recupera precios de capas mixtas que el emparejador dejo sin slot."""
    present = {(s.get("layer_index"), s.get("token_start")) for s in slots}
    extra = []
    for layer in active:
        text = ((layer.get("text") or {}).get("text") or "")
        if not text.strip():
            continue
        toks = extract_price_tokens(text)
        if not toks:
            continue
        missing = [t for t in toks
                   if (layer.get("index"), t.get("start")) not in present]
        if not missing:
            continue
        try:
            recs = _matcher.line_records(layer)
        except Exception:
            continue
        pv = {"layer": layer, "recs": recs, "tokens": toks}
        for t in missing:
            extra.append(_matcher._make_slot(
                pv, t, "", "", False, [], None, cat, menu_type, no_dish=True))
    return extra


def _slot_price_line_y(slot: dict, layer: dict) -> float | None:
    """Y real del renglon del precio (nunca el Y del titulo)."""
    bbox_json = slot.get("bbox_json") or {}
    price_y = bbox_json.get("price_y")
    if price_y is not None:
        try:
            return float(price_y)
        except (TypeError, ValueError):
            pass
    try:
        recs = _matcher.line_records(layer)
        ln_idx = slot.get("line_index")
        if isinstance(ln_idx, int) and 0 <= ln_idx < len(recs):
            return float(recs[ln_idx].get("y") or 0.0)
    except Exception:
        pass
    line_y = bbox_json.get("line_y")
    try:
        return float(line_y) if line_y is not None else None
    except (TypeError, ValueError):
        return None


def _slot_is_hidden_overflow(slot: dict, layer: dict) -> bool:
    """Precio debajo del text box visible de Photoshop (recortado, no se ve)."""
    bbox_json = slot.get("bbox_json") or {}
    price_y = bbox_json.get("price_visual_y")
    if price_y is None:
        price_y = _slot_price_line_y(slot, layer)
    else:
        try:
            price_y = float(price_y)
        except (TypeError, ValueError):
            price_y = _slot_price_line_y(slot, layer)
    layer_bbox = bbox_json.get("layer_bbox") or layer.get("bbox") or {}
    bottom = layer_bbox.get("bottom")
    if price_y is None or bottom is None:
        return False
    try:
        if price_y <= float(bottom) + 2.0:
            return False
    except (TypeError, ValueError):
        return False
    # Caja de Area Text (shape_type == 1): el disenador la encogio a proposito
    # y Photoshop no dibuja las lineas que sobran. Aunque la cola recortada
    # incluya nombres o descripciones, nada de eso se ve en la carta.
    eng = (layer.get("text") or {}).get("engine") or {}
    if eng.get("shape_type") == 1 and eng.get("box_bounds"):
        return True
    try:
        recs = _matcher.line_records(layer)
    except Exception:
        return False
    limit = _matcher._visible_line_limit(layer, recs)
    visible = recs if limit is None else recs[:limit]
    nonempty = [r for r in visible if r["text"].strip()]
    return len(nonempty) >= 2 and all(
        _is_price_only_line(r["text"]) for r in nonempty)


def _stacked_price_layer_warning(page_name: str, detections: list) -> str | None:
    """Aviso cuando dos capas visibles de precio se pisan en la misma columna.

    No se descarta nada: puede ser una columna vieja debajo de la vigente y el
    usuario debe decidir cual editar.
    """
    rows = [d for d in detections
            if d.get("price") is not None and d.get("slot")
            and not d.get("placeholder")]
    conflicts = 0
    layers = set()
    for i, a in enumerate(rows):
        sa = a.get("slot") or {}
        ba = (sa.get("bbox_json") or {}).get("layer_bbox") or {}
        ya = _slot_price_line_y(sa, {})
        if ya is None or not ba:
            continue
        for b in rows[i + 1:]:
            sb = b.get("slot") or {}
            if sb.get("layer_index") == sa.get("layer_index"):
                continue
            bb = (sb.get("bbox_json") or {}).get("layer_bbox") or {}
            yb = _slot_price_line_y(sb, {})
            if yb is None or not bb or a.get("price") == b.get("price"):
                continue
            if abs(ya - yb) > 60.0:
                continue
            if abs(float(ba.get("left") or 0.0) - float(bb.get("left") or 0.0)) > 60.0:
                continue
            if abs(float(ba.get("right") or 0.0) - float(bb.get("right") or 0.0)) > 60.0:
                continue
            conflicts += 1
            layers.add(sa.get("layer_index"))
            layers.add(sb.get("layer_index"))
    if not conflicts:
        return None
    nums = ", ".join(str(n) for n in sorted(n for n in layers if n is not None))
    return (f"{page_name}: {conflicts} precio(s) visibles apilados en la misma "
            f"columna con valores distintos (capas {nums}); puede haber una "
            f"version vieja debajo de la vigente: revisar antes de editar.")


def _is_decorative_copy_price(layer: dict, active: list[dict]) -> bool:
    """Precio visible duplicado en un grupo ``copy`` de la misma columna."""
    parent = _matcher.parent_group(layer.get("path") or "")
    if not re.search(r"\bcopy(?:\s*\d+)?$", parent.rsplit(" / ", 1)[-1], re.IGNORECASE):
        return False
    text = str((layer.get("text") or {}).get("text") or "")
    tokens = extract_price_tokens(text)
    if len(tokens) != 1 or not _is_price_only_line(text):
        return False
    box = layer.get("bbox") or {}
    height = max(1.0, float(box.get("bottom", 0)) - float(box.get("top", 0)))
    page = _first_segment(layer)
    for other in active:
        if other.get("index") == layer.get("index") or _first_segment(other) != page:
            continue
        other_text = str((other.get("text") or {}).get("text") or "")
        other_tokens = extract_price_tokens(other_text)
        if len(other_tokens) != 1 or not _is_price_only_line(other_text):
            continue
        if other_tokens[0]["amount_str"] != tokens[0]["amount_str"]:
            continue
        ob = other.get("bbox") or {}
        if abs(float(ob.get("left", 0)) - float(box.get("left", 0))) > max(80.0, height * 2):
            continue
        gap = float(box.get("top", 0)) - float(ob.get("bottom", 0))
        if 0 <= gap <= max(160.0, height * 4):
            return True
    return False


def _slot_price_value(slot: dict):
    return _price_value(slot.get("detected_amount") or slot.get("original_amount"))


def _slot_section_bbox(slot: dict, layer_by_idx: dict) -> dict:
    boxes = [(slot.get("bbox_json") or {}).get("layer_bbox") or {}]
    dish_path = slot.get("dish_layer_path") or ""
    dish = next((l for l in layer_by_idx.values() if l.get("path") == dish_path), None)
    if dish and dish.get("bbox"):
        boxes.append(dish["bbox"])
    if len(boxes) == 1:
        return boxes[0]
    return {
        "left": min(float(b.get("left", 0) or 0) for b in boxes),
        "right": max(float(b.get("right", 0) or 0) for b in boxes),
        "top": min(float(b.get("top", 0) or 0) for b in boxes),
        "bottom": max(float(b.get("bottom", 0) or 0) for b in boxes),
    }


def _placeholder_price_slot(slot: dict, layer: dict, active: list[dict]) -> bool:
    if _matcher.is_placeholder_text(slot.get("matched_dish_text")):
        return True
    parent = _matcher.parent_group(layer.get("path") or "")
    return any(_matcher.parent_group(other.get("path") or "") == parent
               and _matcher.is_placeholder_text((other.get("text") or {}).get("text"))
               for other in active if other.get("index") != layer.get("index"))


def _bbox_iou(a: dict, b: dict) -> float:
    ax1, ay1 = float(a.get("left") or 0), float(a.get("top") or 0)
    ax2, ay2 = float(a.get("right") or 0), float(a.get("bottom") or 0)
    bx1, by1 = float(b.get("left") or 0), float(b.get("top") or 0)
    bx2, by2 = float(b.get("right") or 0), float(b.get("bottom") or 0)
    iw = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    ih = max(0.0, min(ay2, by2) - max(ay1, by1))
    inter = iw * ih
    if inter <= 0:
        return 0.0
    union = ((ax2 - ax1) * (ay2 - ay1)) + ((bx2 - bx1) * (by2 - by1)) - inter
    return inter / union if union > 0 else 0.0


def _boxes_near_identical(a: dict, b: dict) -> bool:
    if not a or not b:
        return False
    if _bbox_iou(a, b) > 0.45:
        return True
    scale = max(float(a.get("right") or 0) - float(a.get("left") or 0),
                float(b.get("right") or 0) - float(b.get("left") or 0),
                float(a.get("bottom") or 0) - float(a.get("top") or 0),
                float(b.get("bottom") or 0) - float(b.get("top") or 0),
                1.0)
    tol = max(25.0, scale * 0.05)
    acx = (float(a.get("left") or 0) + float(a.get("right") or 0)) / 2.0
    acy = (float(a.get("top") or 0) + float(a.get("bottom") or 0)) / 2.0
    bcx = (float(b.get("left") or 0) + float(b.get("right") or 0)) / 2.0
    bcy = (float(b.get("top") or 0) + float(b.get("bottom") or 0)) / 2.0
    return ((acx - bcx) ** 2 + (acy - bcy) ** 2) ** 0.5 <= tol


def _is_duplicate_stacked_detection(a: dict, b: dict) -> bool:
    """Capa gemela apilada: dos capas visibles distintas con el mismo precio y texto/caja.

    En Photoshop es facil dejar dos capas de texto identicas encima (MVP Pag 4:
    ``layer_index`` 32 y 33 con "MOLE DE PANZA $252 (350 ml)"). Deben compartir
    ``price_label`` para que el precio se actualice en ambas y ninguna quede con
    un precio fantasma; el usuario solo ve una fila.
    """
    if a.get("page") != b.get("page"):
        return False
    if a.get("price") is None or a.get("price") != b.get("price"):
        return False
    sa, sb = a.get("slot"), b.get("slot")
    if not sa or not sb:
        return False
    if sa.get("layer_index") == sb.get("layer_index"):
        return False
    ba = (sa.get("bbox_json") or {}).get("layer_bbox") or {}
    bb = (sb.get("bbox_json") or {}).get("layer_bbox") or {}
    if _boxes_near_identical(ba, bb):
        return True
    ta = _clean(sa.get("expected_line_context")).lower()
    tb = _clean(sb.get("expected_line_context")).lower()
    if not ta or ta != tb:
        return False
    # Mismo precio y mismo texto NO bastan: dos filas distintas pueden costar
    # lo mismo (Menu 06: Ceasar y otra fila de $13.50). Deben compartir renglon.
    try:
        overlap = min(float(ba.get("bottom") or 0.0), float(bb.get("bottom") or 0.0)) \
            - max(float(ba.get("top") or 0.0), float(bb.get("top") or 0.0))
    except (TypeError, ValueError):
        return False
    return overlap > 0


def _extract_detections(inspected: dict, pages: list, menu_type: str,
                        category_name: str) -> tuple[list, list, list]:
    """Extrae (detections, sections, warnings) resolviendo lineas multi-precio."""
    groups = inspected.get("groups") or []
    detections: list = []
    sections: list = []
    warnings: list = []
    all_active, seen = [], set()
    for _name, page_layers, page_root in pages:
        for layer in page_layers:
            if layer.get("index") not in seen and _layer_active(layer, groups, page_root):
                all_active.append(layer)
                seen.add(layer.get("index"))
    global_headings = _heading_info(all_active)
    paginated = any(_PAGE_RE.match(_first_segment(layer)) for layer in all_active)

    for page_name, page_layers, page_root in pages:
        active = [l for l in page_layers if _layer_active(l, groups, page_root)]
        if not active:
            continue
        layer_by_idx = {l.get("index"): l for l in active}
        local_headings = _heading_info(active)
        headings = list(local_headings)
        if not paginated and not headings:
            headings = list(global_headings)
        for h in local_headings:
            sections.append({"page": page_name, "name": h["text"]})
        cat = {"products": [], "brand_id": 0, "variant_id": 0,
               "brand_code": "NEW", "variant_code": category_name}
        page_warnings: list = []
        slots = _matcher._build_page(page_name, active, cat, menu_type,
                                     page_warnings, [])
        slots.extend(_augment_missing_price_slots(slots, active, cat, menu_type))
        warnings.extend(page_warnings)
        records = {l.get("index"): _matcher.line_records(l) for l in active}
        split_decimals = associate_split_decimal_tokens(active, records)
        for slot in slots:
            split = split_decimals.get((slot.get("layer_index"), slot.get("token_start")))
            if split:
                # La capa fisica solo tiene "$8"; los ".50" viven aparte. Se
                # conserva la cifra principal para no forzar un reemplazo que
                # desborde una caja de 34 px al exportar sin editar nada.
                slot.setdefault("bbox_json", {})["split_decimal"] = split
        if split_decimals:
            warnings.append(
                f"{page_name}: Hay {len(split_decimals)} precio(s) con centavos en capa "
                "separada (ej. $8 y .50): se conservó la cifra principal para evitar "
                "desbordes")
        used_paths = set()
        decorative_copy_groups = set()
        unnamed_prices = 0
        for slot in slots:
            layer = layer_by_idx.get(slot.get("layer_index")) or {}
            layer_text = str((layer.get("text") or {}).get("text") or "")
            path_parts = [_clean(p) for p in (layer.get("path") or "").split(" / ")]
            if _matcher.is_non_dish_text(layer_text) or any(
                    _NON_PRICE_PATH_SEG_RE.fullmatch(p) for p in path_parts[1:-1]):
                slot["status"] = "ignored"
                slot["product_id"] = None
                slot["unmatched_reason"] = "precio de contacto, promocion o relleno"
                used_paths.add(slot.get("layer_path"))
                continue
            if not _is_decorative_copy_price(layer, active):
                continue
            slot["status"] = "ignored"
            slot["product_id"] = None
            slot["unmatched_reason"] = "precio decorativo duplicado en un grupo copy"
            used_paths.add(slot.get("layer_path"))
            used_paths.add(slot.get("dish_layer_path"))
            decorative_copy_groups.add(_matcher.parent_group(layer.get("path") or ""))
        parallel_pairs = _parallel_price_name_pairs(active)
        for slot in slots:
            pair = parallel_pairs.get(
                (slot.get("layer_index"), slot.get("line_index"))
            )
            if pair:
                slot["matched_dish_text"] = pair[0]
                slot["dish_layer_path"] = pair[1]

        # Agrupar slots activos por (layer_index, line_index) para detectar multi-precio en linea
        by_line: OrderedDict = OrderedDict()
        for slot in slots:
            if slot.get("status") == "ignored":
                continue
            key = (slot.get("layer_index"), slot.get("line_index"))
            by_line.setdefault(key, []).append(slot)

        for (l_idx, ln_idx), line_slots in by_line.items():
            layer = layer_by_idx.get(l_idx) or {}
            line_slots = [s for s in line_slots
                          if not _slot_is_hidden_overflow(s, layer)]
            if not line_slots:
                continue
            if len(line_slots) >= 2:
                line_slots.sort(key=lambda s: int(s.get("token_start") or 0))
                full_text = ((layer.get("text") or {}).get("text") or "")
                lines = split_lines(full_text)
                if isinstance(ln_idx, int) and 0 <= ln_idx < len(lines):
                    ls, le = lines[ln_idx]
                    line_text = full_text[ls:le]
                else:
                    ls = 0
                    line_text = str(line_slots[0].get("expected_line_context") or "")

                seg_before_0 = line_text[:max(0, int(line_slots[0].get("token_start") or 0) - ls)]
                dish = _resolve_multi_price_line_dish(
                    layer, int(ln_idx or 0), seg_before_0, line_slots, active
                )

                raw_labels = []
                for k, slot in enumerate(line_slots):
                    rel_start = max(0, int(slot.get("token_start") or 0) - ls)
                    rel_end = max(rel_start, int(slot.get("token_end") or 0) - ls)
                    prev_end = max(0, int(line_slots[k - 1].get("token_end") or 0) - ls) if k > 0 else 0
                    next_start = (
                        max(rel_end, int(line_slots[k + 1].get("token_start") or 0) - ls)
                        if k + 1 < len(line_slots) else len(line_text)
                    )
                    seg_before = line_text[prev_end:rel_start]
                    seg_after = line_text[rel_end:next_start].split("/")[0]
                    lbl = _detect_price_label(seg_before + " " + str(slot.get("original_token") or ""))
                    if not lbl:
                        lbl = _detect_price_label(seg_after)
                    if not lbl and str(slot.get("prefix") or "").lstrip().startswith("+"):
                        lbl = "paquete" if re.search(r"\bpaq", seg_before, re.IGNORECASE) else None
                    raw_labels.append(lbl)

                used_labels = set()
                for k, slot in enumerate(line_slots):
                    lbl = raw_labels[k]
                    if not lbl:
                        lbl = "default" if (k == 0 and "default" not in used_labels) else ("opcion_%d" % (k + 1))
                    elif lbl in used_labels:
                        lbl = "opcion_%d" % (k + 1)
                    used_labels.add(lbl)
                    slot["matched_dish_text"] = dish
                    slot["price_label"] = lbl
                    used_paths.add(slot.get("layer_path"))
                    used_paths.add(slot.get("dish_layer_path"))
                    detections.append({
                        "page": page_name,
                        "section": _section_for(
                            slot.get("layer_path") or slot.get("dish_layer_path"),
                            _slot_section_bbox(slot, layer_by_idx), headings, page_name),
                        "name": dish,
                        "price": _slot_price_value(slot),
                        "price_label": lbl,
                        "slot": slot,
                        "multi_line": True,
                    })
            else:
                slot = line_slots[0]
                layer = layer_by_idx.get(l_idx) or {}
                if _placeholder_price_slot(slot, layer, active):
                    slot["matched_dish_text"] = ""
                    slot["price_label"] = _clean(slot.get("price_label")) or "default"
                    used_paths.add(slot.get("layer_path"))
                    detections.append({
                        "page": page_name,
                        "section": _section_for(
                            slot.get("layer_path") or "", _slot_section_bbox(slot, layer_by_idx),
                            headings, page_name),
                        "name": "",
                        "price": _slot_price_value(slot),
                        "price_label": slot["price_label"],
                        "slot": slot,
                        "multi_line": False,
                        "placeholder": True,
                    })
                    continue
                dish, dish_path, plabel = _resolve_single_price_slot_dish_and_label(
                    slot, layer, active, layer_by_idx, headings
                )
                unmatched_price = False
                if not dish:
                    raw = _clean(slot.get("matched_dish_text")) or _dish_from_layer_name(layer)
                    if raw and not _is_junk_text(raw):
                        dish = raw
                    else:
                        unnamed_prices += 1
                        dish = "Platillo sin nombre #%d" % unnamed_prices
                    unmatched_price = True
                    slot["unmatched_reason"] = "nombre de platillo no reconocido"
                slot["matched_dish_text"] = dish
                if dish_path:
                    slot["dish_layer_path"] = dish_path
                slot["price_label"] = plabel
                used_paths.add(slot.get("layer_path"))
                used_paths.add(slot.get("dish_layer_path"))
                det = {
                    "page": page_name,
                    "section": _section_for(
                        slot.get("layer_path") or slot.get("dish_layer_path"),
                        _slot_section_bbox(slot, layer_by_idx), headings, page_name),
                    "name": dish,
                    "price": _slot_price_value(slot),
                    "price_label": plabel,
                    "slot": slot,
                    "multi_line": False,
                }
                if unmatched_price:
                    det["unmatched_price"] = True
                detections.append(det)

        # PLANILLAS SIN PRECIOS: capturar titulos de seccion/platillo igualmente.
        page_body_size = _matcher._document_body_size(
            [r for recs in records.values() for r in recs])
        page_price_boxes = _matcher._price_boxes(active)
        for l in active:
            if (l.get("path") in used_paths or not l.get("text")
                    or _is_branding_layer_path(l.get("path") or "")
                    or _is_non_dish_layer_path(l.get("path") or "")
                    or _matcher.parent_group(l.get("path") or "") in decorative_copy_groups):
                continue
            try:
                recs = _matcher.line_records(l)
            except Exception:
                continue
            if _matcher._is_heading_layer(l, recs, page_body_size, page_price_boxes):
                continue
            # Fragmento de titulo de seccion en su propia capa (aunque el
            # tamano no baste para _is_heading_layer): nunca es platillo.
            _whole = _clean(" ".join(r["text"] for r in recs if r["text"].strip()))
            if _whole and _matcher._is_pure_section_norm(
                    _matcher.normalize_name(_whole)):
                continue
            nonempty = [r for r in recs if r["text"].strip()]
            if nonempty and _looks_like_note_line(nonempty[0]["text"]):
                continue
            for t in _matcher._titles_of(recs):
                dish = _clean(t.get("text"))
                if (not dish or _is_junk_text(dish)
                        or _looks_like_note_line(dish)
                        or _is_section_only_heading(dish)):
                    continue
                detections.append({
                    "page": page_name,
                    "section": _section_for(l.get("path"), l.get("bbox") or {},
                                            headings, page_name),
                    "name": dish, "price": None, "price_label": "default",
                    "slot": None, "multi_line": False,
                })

        if unnamed_prices:
            warnings.append(
                f"{page_name}: {unnamed_prices} precio(s) sin nombre de platillo "
                "reconocible; se conservaron como 'Platillo sin nombre' para no perderlos.")

        page_dets = [d for d in detections if d.get("page") == page_name]
        stacked_warning = _stacked_price_layer_warning(page_name, page_dets)
        if stacked_warning:
            warnings.append(stacked_warning)

    # Normalizar price_label por producto: si un platillo tiene solo 1 precio, conserva "default" exacto.
    by_product: OrderedDict = OrderedDict()
    for det in detections:
        if det["price"] is None or det.get("placeholder"):
            continue
        pkey = (det["section"], _matcher.normalize_name(det["name"]))
        by_product.setdefault(pkey, []).append(det)

    for pkey, p_dets in by_product.items():
        if len(p_dets) == 1 and not p_dets[0].get("multi_line"):
            p_dets[0]["price_label"] = "default"
            if p_dets[0]["slot"] is not None:
                p_dets[0]["slot"]["price_label"] = "default"
        else:
            seen_lbls = set()
            for idx, det in enumerate(p_dets):
                twin = next((prev for prev in p_dets[:idx]
                             if _is_duplicate_stacked_detection(prev, det)), None)
                if twin is not None:
                    # Misma capa duplicada: comparte etiqueta, sin fila extra.
                    det["duplicate_slot"] = True
                    lbl = _clean(twin.get("price_label")) or "default"
                    det["price_label"] = lbl
                    if det["slot"] is not None:
                        det["slot"]["price_label"] = lbl
                    continue
                lbl = _clean(det.get("price_label")) or "default"
                if lbl in seen_lbls:
                    lbl = "opcion_%d" % (idx + 1)
                    while lbl in seen_lbls:
                        idx += 1
                        lbl = "opcion_%d" % (idx + 1)
                seen_lbls.add(lbl)
                det["price_label"] = lbl
                if det["slot"] is not None:
                    det["slot"]["price_label"] = lbl

    return detections, sections, warnings


_WARN_NO_PAGES = ("No se detectaron páginas en este archivo "
                  "(puede estar vacío, dañado o en un formato no legible).")
_WARN_NO_TEXT_LAYERS = (
    "No se detectaron capas de texto editables en este archivo "
    "(puede estar aplanado, rasterizado, en objeto inteligente o dañado).")


def _no_prices_warning(inspected: dict | None, pages: list, prices_count: int) -> str | None:
    if prices_count > 0:
        return None
    text_count = sum(len(page_layers) for _name, page_layers, _root in (pages or []))
    if text_count <= 0:
        text_count = len([l for l in ((inspected or {}).get("layers") or [])
                          if l.get("text")])
    if text_count > 0:
        return ("Esta página parece portada o sin precios detectados "
                "(hay %d capas de texto)." % text_count)
    return _WARN_NO_TEXT_LAYERS


def _build_health_stats(detections: list, pages: list, inspected: dict | None,
                        manifest_path: str | None = None) -> dict:
    page_names = [str(name) for name, _layers, _root in (pages or [])]
    page_prices = {name: 0 for name in page_names}
    for det in detections or []:
        if det.get("price") is None or det.get("duplicate_slot"):
            continue
        page = str(det.get("page") or "")
        page_prices[page] = page_prices.get(page, 0) + 1
    split_prices = 0
    for det in detections or []:
        slot = det.get("slot") or {}
        if (slot.get("bbox_json") or {}).get("split_decimal"):
            split_prices += 1
    inspected = inspected or {}
    try:
        dpi = float(inspected.get("dpi") or 0.0)
    except (TypeError, ValueError):
        dpi = 0.0
    low_dpi = 1 if 0.0 < dpi < 250.0 else 0
    cmyk = str(inspected.get("color_mode") or "").upper() == "CMYK"
    icc_assumed = bool(
        cmyk and not inspected.get("icc_profile_name")
        and not inspected.get("icc_profile_bytes"))
    shared_bg = 0
    if manifest_path and os.path.isfile(str(manifest_path)):
        try:
            with open(manifest_path, encoding="utf-8") as fh:
                data = json.load(fh)
            shared_bg = sum(1 for p in (data.get("pages") or [])
                            if p.get("shared_background"))
        except (OSError, ValueError):
            shared_bg = 0
    return {
        "pages": len(page_names),
        "pages_without_prices": sum(1 for n in page_names if page_prices.get(n, 0) <= 0),
        "unmatched_prices": sum(1 for d in detections or [] if d.get("unmatched_price")),
        "split_prices": split_prices,
        "missing_fonts": [],
        "low_dpi": low_dpi,
        "low_dpi_value": round(dpi, 1) if low_dpi else 0.0,
        "icc_assumed": icc_assumed,
        "shared_background_pages": shared_bg,
    }


def build_import_health_summary(analysis_or_result: dict,
                                missing_fonts: list[str] | None = None) -> dict | None:
    """Resumen en español llano de lo que puede fallar al exportar esta carta.

    Acepta el resultado de ``analyze_design_file`` o ``import_new_design_file``.
    Para lotes, el puente web arma su propio resumen con datos de la BD.
    """
    if not isinstance(analysis_or_result, dict):
        return None
    data = analysis_or_result
    stats = data.get("_health_stats") or data.get("health_stats") or {}

    def _int(key, fallback=0):
        try:
            return int(stats.get(key, fallback) or 0)
        except (TypeError, ValueError):
            return fallback

    pages = _int("pages", int(data.get("pages_count") or len(data.get("pages") or []) or 0))
    pages_without_prices = _int("pages_without_prices")
    if not stats and pages and not int(data.get("prices_count") or 0):
        pages_without_prices = pages
    unmatched_prices = _int("unmatched_prices")
    split_prices = _int("split_prices")
    low_dpi = _int("low_dpi")
    low_dpi_value = float(stats.get("low_dpi_value") or 0.0)
    icc_assumed = bool(stats.get("icc_assumed", data.get("icc_assumed", False)))
    shared_bg = _int("shared_background_pages")
    fonts = [str(f) for f in (missing_fonts if missing_fonts is not None
                              else stats.get("missing_fonts")
                              or data.get("missing_fonts") or []) if str(f).strip()]

    items = []
    if pages_without_prices:
        items.append({
            "code": "pages_without_prices",
            "severity": "warn",
            "title": "Páginas sin precios",
            "detail": ("%d de %d páginas no tienen precios detectados "
                       "(pueden ser portadas o arte decorativo)."
                       % (pages_without_prices, pages)),
        })
    if unmatched_prices:
        items.append({
            "code": "unmatched_prices",
            "severity": "warn",
            "title": "Precios sin nombre de platillo",
            "detail": ("%d precio(s) no encontraron un nombre de platillo; "
                       "se conservaron como 'Platillo sin nombre'." % unmatched_prices),
        })
    if split_prices:
        items.append({
            "code": "split_prices",
            "severity": "warn",
            "title": "Centavos en capa separada",
            "detail": ("%d precio(s) tienen los centavos en otra capa; se conservó "
                       "la cifra principal para evitar desbordes." % split_prices),
        })
    if fonts:
        items.append({
            "code": "missing_fonts",
            "severity": "warn",
            "title": "Fuentes sin instalar",
            "detail": ("Faltan estas fuentes: %s. Windows las sustituirá y el "
                       "precio puede desbordarse." % ", ".join(fonts)),
        })
    if low_dpi:
        items.append({
            "code": "low_dpi",
            "severity": "warn",
            "title": "Resolución baja",
            "detail": ("El maestro está a %.0f DPI (menos de 250); la impresión "
                       "puede salir borrosa." % low_dpi_value if low_dpi_value
                       else "El maestro tiene menos de 250 DPI; la impresión "
                            "puede salir borrosa."),
        })
    if icc_assumed:
        items.append({
            "code": "icc_assumed",
            "severity": "info",
            "title": "Perfil de color asumido",
            "detail": ("El maestro CMYK no trae perfil ICC; se asumió "
                       "Coated FOGRA39 para vista previa y exportación."),
        })
    if shared_bg:
        items.append({
            "code": "shared_background_pages",
            "severity": "warn",
            "title": "Páginas con el mismo fondo",
            "detail": ("%d página(s) comparten un solo fondo de vista previa; "
                       "al exportar se compilan por separado." % shared_bg),
        })
    counts = {
        "pages": pages,
        "pages_without_prices": pages_without_prices,
        "unmatched_prices": unmatched_prices,
        "split_prices": split_prices,
        "missing_fonts": len(fonts),
        "low_dpi": low_dpi,
        "icc_assumed": 1 if icc_assumed else 0,
        "shared_background_pages": shared_bg,
    }
    return {"status": "warn" if items else "ok", "items": items, "counts": counts}


def analyze_design_file(file_path) -> dict:
    """Analisis rapido en solo lectura (NO toca SQLite)."""
    file_path = str(file_path)
    ext = os.path.splitext(file_path)[1].lower()
    base_res = {
        "ok": False,
        "file_path": os.path.abspath(file_path),
        "file_name": os.path.basename(file_path),
        "format": ext.lstrip(".").upper(),
        "structure": None,
        "pages_count": 0,
        "pages": [],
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
        "_inspected": None,
    }
    if ext not in _ANALYZE_SUPPORTED:
        msg = "extension no soportada: %s" % file_path
        base_res["warnings"].append(msg)
        base_res["error"] = msg
        return base_res

    inspected = inspect_file(file_path)
    warnings = [str(w) for w in (inspected.get("warnings") or [])]
    warnings.extend("inspector: %s" % w for w in (inspected.get("errors") or []))
    warnings.extend(_smart_object_warnings(inspected, file_path))
    base_res["warnings"] = warnings
    base_res["_inspected"] = inspected
    base_res["format"] = inspected.get("format") or base_res["format"]
    if inspected.get("errors"):
        base_res["error"] = "; ".join(str(e) for e in inspected["errors"])
        return base_res

    structure = _detect_structure(inspected)
    grouped_pages = _group_pages(inspected)
    root_folders = _inspect_root_folders(inspected)
    with_text = [r for r in root_folders if not r["is_legacy"] and r["text_layers"] > 0]
    needs_layer_question = structure == "single_page" and len(with_text) >= 2
    if needs_layer_question:
        suggested_page_mode = ("root_folders"
                               if any(not r["visible"] for r in with_text)
                               else "single_page")
    else:
        suggested_page_mode = None
    artboards = inspected.get("artboards") or []
    pages_meta = []
    if structure == "artboards" and artboards:
        for idx, ab in enumerate(artboards, start=1):
            pages_meta.append({
                "name": _clean(ab.get("name")) or ("Pag %d" % idx),
                "slug": "pag%d" % idx,
                "rect": dict(ab["rect"]) if isinstance(ab.get("rect"), dict) else None,
            })
    else:
        for idx, (p_name, _p_layers, _p_root) in enumerate(grouped_pages, start=1):
            pages_meta.append({
                "name": p_name,
                "slug": "pag%d" % idx,
                "rect": None,
            })

    suggested_menu = _infer_menu_type(file_path, inspected)
    suggested_language = _infer_language(file_path, inspected)
    suggested_currency = _infer_currency(file_path, inspected)
    detections, _sections, det_warnings = _extract_detections(
        inspected, grouped_pages, suggested_menu, "General"
    )
    for w in det_warnings:
        if w not in warnings:
            warnings.append(w)

    priced_vals = [det["price"] for det in detections if det["price"] is not None]
    if priced_vals and all(p == Decimal("0") for p in priced_vals):
        msg_zero = "Precios en $0.00 (plantilla placeholder)"
        if msg_zero not in warnings:
            warnings.append(msg_zero)

    unique_dishes = OrderedDict()
    for det in detections:
        if det.get("placeholder"):
            continue
        key = (det["section"], _matcher.normalize_name(det["name"]))
        unique_dishes.setdefault(key, []).append(det)

    prices_count = sum(1 for det in detections
                       if det["price"] is not None and not det.get("duplicate_slot"))
    if not pages_meta:
        warnings.append(_WARN_NO_PAGES)
    else:
        no_prices = _no_prices_warning(inspected, grouped_pages, prices_count)
        if no_prices and no_prices not in warnings:
            warnings.append(no_prices)
    multi_price_dishes = sum(
        1 for dets in unique_dishes.values()
        if sum(1 for d in dets
               if d["price"] is not None and not d.get("duplicate_slot")) > 1
        or any(d.get("multi_line") for d in dets)
    )

    base_res.update({
        "ok": True,
        "structure": structure,
        "pages_count": len(pages_meta),
        "pages": pages_meta,
        "dishes_count": len(unique_dishes),
        "prices_count": prices_count,
        "multi_price_dishes": multi_price_dishes,
        "suggested_menu": suggested_menu,
        "suggested_language": suggested_language,
        "suggested_currency": suggested_currency,
        "needs_layer_question": needs_layer_question,
        "suggested_page_mode": suggested_page_mode,
        "root_folders": root_folders,
    })
    base_res["_health_stats"] = _build_health_stats(
        detections, grouped_pages, inspected)
    base_res["import_health"] = build_import_health_summary(base_res)
    return base_res


def _parse_extra_category(item) -> tuple[str, Decimal, str] | None:
    if isinstance(item, str):
        name = _clean(item)
        if not name:
            return None
        m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", name)
        pct = Decimal(m.group(1)) if m else Decimal("0")
        return name, pct, "none"
    if isinstance(item, dict):
        name = _clean(
            item.get("name") or item.get("code") or item.get("category") or item.get("title")
        )
        if not name:
            return None
        raw_pct = item.get("pct")
        if raw_pct is None:
            raw_pct = item.get("percent", item.get("pct_adjust", item.get("delta_pct", 0)))
        try:
            pct = Decimal(str(raw_pct or 0))
        except (InvalidOperation, ValueError):
            pct = Decimal("0")
        rounding = _clean(
            item.get("rounding") or item.get("rounding_rule") or item.get("rule") or "none"
        ) or "none"
        if rounding not in RULES:
            rounding = "none"
        return name, pct, rounding
    return None


def _match_shared_template_slots(conn, source_template_id: int,
                                 detections: list) -> list[tuple[int, str] | None]:
    """Empareja detections con los slots del template origen priorizando similitud bilingüe."""
    src_rows = [
        dict(r) for r in conn.execute(
            "SELECT bs.id, bs.page_name, bs.product_id, bs.price_label, "
            "bs.original_amount, bs.line_index, bs.matched_dish_text, "
            "p.display_name, p.canonical_name "
            "FROM blueprint_slots bs "
            "LEFT JOIN products p ON p.id = bs.product_id "
            "WHERE bs.template_id=? AND bs.product_id IS NOT NULL "
            "AND (bs.status IS NULL OR bs.status != 'ignored') ORDER BY bs.id",
            (int(source_template_id),),
        )
    ]
    if not src_rows:
        return [None] * len(detections)

    src_pages: OrderedDict = OrderedDict()
    for r in src_rows:
        src_pages.setdefault(r.get("page_name") or "", []).append(r)
    src_page_list = list(src_pages.values())

    tgt_pages: OrderedDict = OrderedDict()
    for idx, det in enumerate(detections):
        if det["price"] is not None or det["slot"] is not None:
            tgt_pages.setdefault(det["page"], []).append(idx)

    matched: list[tuple[int, str] | None] = [None] * len(detections)
    global_used: set[int] = set()

    def _cand_bilingual_sim(det_name: str, cand: dict) -> float:
        if not det_name:
            return 0.0
        best_s = 0.0
        for field in ("matched_dish_text", "display_name", "canonical_name"):
            c_txt = _clean(cand.get(field))
            if not c_txt:
                continue
            s = max(
                bilingual_similarity(det_name, c_txt),
                _matcher.name_similarity(
                    _matcher.normalize_name(det_name),
                    _matcher.normalize_name(c_txt),
                ),
            )
            if s > best_s:
                best_s = s
        return best_s

    for page_idx, (t_page, det_indices) in enumerate(tgt_pages.items()):
        if t_page in src_pages:
            pool = src_pages[t_page]
        elif page_idx < len(src_page_list):
            pool = src_page_list[page_idx]
        else:
            pool = src_rows

        pool_ids = {c["id"] for c in pool}
        search_cands = list(pool) + [c for c in src_rows if c["id"] not in pool_ids]

        # Fase A: Emparejamiento semántico bilingüe ES <-> EN (independiente del orden)
        bilingual_pairs = []
        for order_idx, det_idx in enumerate(det_indices):
            det = detections[det_idx]
            det_name = _clean(det.get("name"))
            det_price = det["price"]
            det_label = _clean(det.get("price_label")) or "default"
            for cand_idx, cand in enumerate(search_cands):
                if cand["id"] in global_used:
                    continue
                sim = _cand_bilingual_sim(det_name, cand)
                if sim < 0.38:
                    continue
                c_price = _price_value(cand.get("original_amount"))
                c_lbl = _clean(cand.get("price_label")) or "default"
                price_bonus = (
                    0.20 if (det_price is not None and c_price is not None and det_price == c_price)
                    else (-0.08 if (det_price is not None and c_price is not None and det_price != c_price) else 0.0)
                )
                label_bonus = 0.08 if c_lbl == det_label else -0.12
                page_bonus = 0.04 if cand["id"] in pool_ids else 0.0
                tie = -0.0001 * abs(order_idx - cand_idx)
                score = sim + price_bonus + label_bonus + page_bonus + tie
                bilingual_pairs.append((score, sim, det_idx, cand))

        bilingual_pairs.sort(key=lambda item: (-item[0], -item[1]))
        for _score, _sim, det_idx, cand in bilingual_pairs:
            if matched[det_idx] is not None or cand["id"] in global_used:
                continue
            global_used.add(cand["id"])
            matched[det_idx] = (
                int(cand["product_id"]),
                _clean(cand.get("price_label")) or "default",
            )

        # Fase B: Fallback por precio y posición para platillos no resueltos por glosario
        for order_idx, det_idx in enumerate(det_indices):
            if matched[det_idx] is not None:
                continue
            det = detections[det_idx]
            det_price = det["price"]
            det_label = _clean(det.get("price_label")) or "default"
            chosen = None

            # 1. Posicion exacta en la pagina si coincide el precio inicial
            if order_idx < len(pool):
                cand = pool[order_idx]
                if cand["id"] not in global_used:
                    c_price = _price_value(cand.get("original_amount"))
                    if det_price is not None and c_price == det_price:
                        chosen = cand

            # 2. Por (precio inicial, price_label, orden) dentro de la pagina
            if chosen is None and det_price is not None:
                for cand in pool:
                    if cand["id"] in global_used:
                        continue
                    c_price = _price_value(cand.get("original_amount"))
                    c_lbl = _clean(cand.get("price_label")) or "default"
                    if c_price == det_price and c_lbl == det_label:
                        chosen = cand
                        break

            # 3. Por (precio inicial, orden) dentro de la pagina
            if chosen is None and det_price is not None:
                for cand in pool:
                    if cand["id"] in global_used:
                        continue
                    c_price = _price_value(cand.get("original_amount"))
                    if c_price == det_price:
                        chosen = cand
                        break

            # 4. Por (pagina, orden)
            if chosen is None:
                if order_idx < len(pool) and pool[order_idx]["id"] not in global_used:
                    chosen = pool[order_idx]
                else:
                    for cand in pool:
                        if cand["id"] not in global_used:
                            chosen = cand
                            break

            # 5. Fallback en cualquier pagina del template origen
            if chosen is None:
                for cand in src_rows:
                    if cand["id"] not in global_used:
                        chosen = cand
                        break
            if chosen is None and pool:
                chosen = pool[min(order_idx, len(pool) - 1)]

            if chosen is not None:
                global_used.add(chosen["id"])
                matched[det_idx] = (
                    int(chosen["product_id"]),
                    _clean(chosen.get("price_label")) or "default",
                )
    return matched


def import_new_design_file(file_path, db_path, brand_name=None, category_name=None,
                           menu_type=None, compiled_root=None, inspected_cache=None,
                           extra_categories=None, language=None, currency="MXN",
                           share_prices_from_template_id=None,
                           page_mode=None, page_folders=None) -> dict:
    """Importa un diseno PSD/PSB/TIFF al catalogo SQLite sin archivo Excel."""
    file_path = str(file_path)
    warnings: list = []
    result = {
        "ok": False, "brand_code": None, "category_code": None, "template_id": None,
        "menu_type": None, "pages_detected": 0, "dishes_created": 0,
        "prices_created": 0, "slots_created": 0, "warnings": warnings, "dishes": [],
        "preview_manifest": None,
    }
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in _SUPPORTED:
        warnings.append("extension no soportada: %s" % file_path)
        return result

    if isinstance(inspected_cache, dict):
        if "_inspected" in inspected_cache and isinstance(inspected_cache.get("_inspected"), dict):
            inspected = inspected_cache["_inspected"]
        else:
            inspected = inspected_cache
    else:
        inspected = inspect_file(file_path)

    warnings.extend(str(w) for w in (inspected.get("warnings") or []))
    warnings.extend("inspector: %s" % w for w in (inspected.get("errors") or []))
    if inspected.get("errors"):
        return result

    structure = _detect_structure(inspected)
    pages = _group_pages(inspected, page_mode=page_mode, page_folders=page_folders)
    menu_type = _clean(menu_type).lower() if menu_type else _infer_menu_type(file_path, inspected)
    category_name = _clean(category_name) or "General"
    eff_language = _clean(language).lower() if language else _infer_language(file_path, inspected)
    eff_currency = _clean(currency).upper() if currency else _infer_currency(file_path, inspected)
    filename = os.path.basename(file_path)

    detections, sections, det_warnings = _extract_detections(
        inspected, pages, menu_type, category_name
    )
    warnings.extend(det_warnings)
    warnings.extend(_smart_object_warnings(inspected, file_path))
    prices_count = sum(1 for det in detections
                       if det["price"] is not None and not det.get("duplicate_slot"))
    if not pages:
        warnings.append(_WARN_NO_PAGES)
    else:
        no_prices = _no_prices_warning(inspected, pages, prices_count)
        if no_prices and no_prices not in warnings:
            warnings.append(no_prices)
    priced_vals = [det["price"] for det in detections if det["price"] is not None]
    if priced_vals and all(p == Decimal("0") for p in priced_vals):
        msg_zero = "Precios en $0.00 (plantilla placeholder)"
        if msg_zero not in warnings:
            warnings.append(msg_zero)

    repo = CatalogRepository(db_path)
    try:
        conn = repo.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            src_tpl = None
            if share_prices_from_template_id is not None:
                src_tpl = conn.execute(
                    "SELECT * FROM templates WHERE id=?",
                    (int(share_prices_from_template_id),),
                ).fetchone()

            if src_tpl is not None and not brand_name:
                b_row = conn.execute(
                    "SELECT code, name FROM brands WHERE id=?", (src_tpl["brand_id"],)
                ).fetchone()
                brand_code = b_row["code"] if b_row else _derive_brand_code(brand_name, file_path, conn)
                brand_id = int(src_tpl["brand_id"])
            else:
                brand_code = _derive_brand_code(brand_name, file_path, conn)
                brand_id = repo.ensure_brand(brand_code, _clean(brand_name) or brand_code)

            if src_tpl is not None and src_tpl["variant_id"] is not None and category_name == "General":
                variant_id = int(src_tpl["variant_id"])
                v_row = conn.execute(
                    "SELECT code FROM variants WHERE id=?", (variant_id,)
                ).fetchone()
                if v_row:
                    category_name = v_row["code"]
            else:
                # Reusar variante existente sin distinguir acentos/mayusculas:
                # "Teziutlan" y "Teziutlán" son la misma sucursal.
                existing_variant = _find_catalog_variant(repo, brand_id, category_name)
                variant_id = (int(existing_variant["id"]) if existing_variant is not None
                              else repo.ensure_variant(brand_id, category_name, category_name))

            meta_dict = {
                "source_file": filename,
                "pages": [p[0] for p in pages],
                "sections": sections,
                "format": inspected.get("format"),
                "language": eff_language or "es",
                "currency": eff_currency or "MXN",
                "structure": structure,
                "page_mode": page_mode,
            }
            if page_folders is not None:
                meta_dict["page_folders"] = list(page_folders)
            if share_prices_from_template_id is not None:
                meta_dict["shared_prices_from"] = int(share_prices_from_template_id)

            template = {
                "brand_id": brand_id, "variant_id": variant_id,
                "menu_type": menu_type, "name": filename,
                "file_path": os.path.abspath(file_path),
                "file_name": filename, "rel_path": filename,
                "metadata_json": meta_dict,
            }

            prepared, occ = [], {}
            by_detection = []
            imported_prices = []

            if share_prices_from_template_id is not None:
                shared_links = _match_shared_template_slots(
                    conn, int(share_prices_from_template_id), detections
                )
                for idx, det in enumerate(detections):
                    link = shared_links[idx]
                    if link is None:
                        continue
                    src_pid, src_plabel = link
                    slot = dict(det["slot"]) if det["slot"] else None
                    if slot:
                        slot["page_name"] = det["page"]
                        slot["matched_dish_text"] = det["name"]
                        slot["product_id"] = src_pid
                        slot["price_label"] = src_plabel
                        slot["status"] = "auto_matched"
                        sk = slot["layer_path"]
                        h = hashlib.sha1(sk.encode("utf-8")).hexdigest()[:12]
                        n = occ.get(sk, 0)
                        occ[sk] = n + 1
                        slot["slot_key"] = "%s::%s::%d" % (det["page"], h, n)
                        prepared.append(slot)
                    if not det.get("duplicate_slot"):
                        by_detection.append({
                            "name": det["name"], "section": det["section"],
                            "page": det["page"],
                            "price": _price_str(det["price"]),
                            "price_label": src_plabel,
                            "product_id": src_pid,
                        })
            else:
                for det in detections:
                    if det.get("placeholder"):
                        slot = dict(det["slot"]) if det["slot"] else None
                        if slot:
                            slot["page_name"] = det["page"]
                            slot["matched_dish_text"] = ""
                            slot["product_id"] = None
                            slot["price_label"] = det.get("price_label") or "default"
                            slot["status"] = "unmatched"
                            sk = slot["layer_path"]
                            h = hashlib.sha1(sk.encode("utf-8")).hexdigest()[:12]
                            n = occ.get(sk, 0)
                            occ[sk] = n + 1
                            slot["slot_key"] = "%s::%s::%d" % (det["page"], h, n)
                            prepared.append(slot)
                        continue
                    portion = _matcher._card_portion(det["name"])
                    prod, created = repo.get_or_create_product(
                        brand_id, menu_type, det["section"],
                        _matcher.normalize_name(det["name"]), det["name"], portion)
                    if created:
                        result["dishes_created"] += 1

                    plabel = _clean(det.get("price_label")) or "default"
                    if det["price"] is not None and not det.get("duplicate_slot"):
                        p_str = _price_str(det["price"])
                        existing = repo.get_price(prod["id"], variant_id, plabel)
                        if existing is None:
                            repo.insert_price(prod["id"], variant_id, plabel,
                                              current_price=p_str,
                                              final_price=p_str)
                            result["prices_created"] += 1
                        else:
                            repo.update_price(existing["id"],
                                              current_price=p_str,
                                              final_price=p_str)
                        imported_prices.append((int(prod["id"]), plabel, det["price"]))

                    slot = dict(det["slot"]) if det["slot"] else None
                    if slot:
                        slot["page_name"] = det["page"]
                        slot["matched_dish_text"] = det["name"]
                        slot["product_id"] = prod["id"]
                        slot["price_label"] = plabel
                        slot["status"] = "auto_matched"
                        sk = slot["layer_path"]
                        h = hashlib.sha1(sk.encode("utf-8")).hexdigest()[:12]
                        n = occ.get(sk, 0)
                        occ[sk] = n + 1
                        slot["slot_key"] = "%s::%s::%d" % (det["page"], h, n)
                        prepared.append(slot)

                    if not det.get("duplicate_slot"):
                        by_detection.append({
                            "name": det["name"], "section": det["section"],
                            "page": det["page"],
                            "price": _price_str(det["price"]),
                            "price_label": plabel,
                            "product_id": prod["id"],
                        })

            extra_created = []
            if extra_categories and share_prices_from_template_id is None:
                for extra_item in extra_categories:
                    parsed_extra = _parse_extra_category(extra_item)
                    if parsed_extra is None:
                        continue
                    ex_name, ex_pct, ex_rounding = parsed_extra
                    ex_row = _find_catalog_variant(repo, brand_id, ex_name)
                    ex_vid = (int(ex_row["id"]) if ex_row is not None
                              else repo.ensure_variant(brand_id, ex_name, ex_name))
                    if ex_vid == variant_id:
                        continue
                    factor = Decimal("1") + (ex_pct / Decimal("100"))
                    for pid, plabel, base_dec in imported_prices:
                        raw_adj = max(Decimal("0"), to_decimal(base_dec) * factor)
                        rounded_dec = round_price(raw_adj, ex_rounding)
                        adj_str = _price_str(rounded_dec)
                        base_str = _price_str(base_dec)
                        ex_existing = repo.get_price(pid, ex_vid, plabel)
                        if ex_existing is None:
                            repo.insert_price(
                                pid, ex_vid, plabel,
                                current_price=base_str,
                                raw_excel_price=adj_str,
                                final_price=adj_str,
                            )
                        else:
                            repo.update_price(
                                ex_existing["id"],
                                current_price=base_str,
                                raw_excel_price=adj_str,
                                final_price=adj_str,
                            )
                    extra_created.append(ex_name)

            template_id = _save_template_and_slots(conn, template, prepared)
            active_tids = {int(r[0]) for r in
                           conn.execute("SELECT id FROM templates").fetchall()}
            try:
                preview_manifest = _attach_preview_manifest(
                    compiled_root, template_id, file_path, template,
                    template["metadata_json"], inspected=inspected,
                    prepared_slots=prepared, grouped_pages=pages,
                    active_tids=active_tids, warnings=warnings)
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
        "pages_detected": len([p for p in pages if p[1]]) or len(pages),
        "slots_created": len(prepared), "sections": sections,
        "dishes": by_detection, "preview_manifest": preview_manifest,
        "language": eff_language or "es",
        "currency": eff_currency or "MXN",
        "structure": structure,
        "extra_categories_created": extra_created,
    })
    result["_health_stats"] = _build_health_stats(
        detections, pages, inspected, preview_manifest)
    result["import_health"] = build_import_health_summary(result)
    return result


# --------------------------------------------------------------------------- #
# 2. Exportador de maestro Excel                                               #
# --------------------------------------------------------------------------- #
def escape_excel_cell_text(value):
    if isinstance(value, str) and value:
        stripped = value.lstrip(" ")
        if value[0] in ("=", "+", "-", "@", "\t", "\r") or (
                stripped and stripped[0] in ("=", "+", "-", "@", "\t", "\r")):
            return "'" + value
    return value


def _safe_sheet_name(name: str) -> str:
    clean = re.sub(r"[\\/*?:\[\]]", "_", _clean(name) or "Hoja")[:31]
    return clean or "Hoja"


def export_excel_from_catalog(db_path, brand_code, out_xlsx_path,
                              category_codes=None, menu_type=None) -> dict:
    """Escribe un .xlsx maestro desde SQLite (temp + reemplazo atomico)."""
    db_path = str(db_path)
    if not os.path.isfile(db_path):
        return {"ok": False, "path": str(out_xlsx_path), "sheets": [],
                "rows_written": 0, "error": "base de datos no existe",
                "excluded_no_price_count": 0, "excluded_no_price_names": [],
                "excluded_no_price": []}
    # Orden visual/natural compartido (otro modulo en paralelo): si aun no
    # existe, fallback local equivalente para no bloquear la exportacion.
    try:
        from autocarta.blueprint.spatial_order import (
            compute_page_visual_order, natural_page_sort_key)
    except Exception:  # pragma: no cover - modulo aun no creado
        def natural_page_sort_key(label):  # type: ignore[no-redef]
            text = str(label or "")
            m = re.search(r"(\d+)", text)
            if m and re.search(r"pag|p[aá]gina", text, re.IGNORECASE):
                return (0, int(m.group(1)), text.casefold())
            return (1, 0, text.casefold())

        def compute_page_visual_order(items, page_width=None):  # type: ignore[no-redef]
            def _yx(it):
                bj = it.get("bbox_json") or {}
                if isinstance(bj, str):
                    try:
                        bj = json.loads(bj or "{}")
                    except (TypeError, ValueError):
                        bj = {}
                lb = (bj.get("layer_bbox") or bj.get("bbox") or {}) \
                    if isinstance(bj, dict) else {}
                y = bj.get("line_y") if isinstance(bj, dict) else None
                if y is None:
                    y = lb.get("top", it.get("top", 0))
                x = lb.get("left", it.get("left", 0))
                try:
                    return (float(y or 0), float(x or 0))
                except (TypeError, ValueError):
                    return (0.0, 0.0)
            return sorted(items, key=_yx)

    def _own_visual_order(items):
        def _yx(it):
            bj = it.get("bbox_json") or {}
            lb = bj.get("layer_bbox") or bj.get("bbox") or {}
            y = bj.get("line_y", lb.get("top", it.get("top", 0)))
            x = lb.get("left", it.get("left", 0))
            try:
                return (float(y or 0), float(x or 0))
            except (TypeError, ValueError):
                return (0.0, 0.0)
        return sorted(items, key=_yx)

    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    conn.row_factory = sqlite3.Row
    slot_rows, excluded_no_price_names, _slot_has_visual = [], [], False
    try:
        variants = [str(r[0]) for r in conn.execute(
            "SELECT v.code FROM variants v JOIN brands b ON b.id=v.brand_id "
            "WHERE b.code=? ORDER BY v.id", (brand_code,))]
        if category_codes:
            wanted = set(str(c) for c in category_codes)
            variants = [v for v in variants if v in wanted]

        rows = conn.execute(
            "SELECT p.id AS product_id, p.menu_type, p.section, p.display_name, "
            "p.canonical_name, p.portion, "
            "v.code AS variant, pp.price_label, pp.current_price, pp.final_price "
            "FROM products p JOIN product_prices pp ON pp.product_id=p.id "
            "JOIN variants v ON v.id=pp.variant_id JOIN brands b ON b.id=p.brand_id "
            "WHERE b.code=? AND pp.active_in_variant=1 "
            "ORDER BY p.menu_type, p.section, p.canonical_name, v.id, pp.id",
            (brand_code,)).fetchall()

        # Slots para el orden visual real (si la BD los tiene).
        try:
            _slot_cols = [str(r[1]) for r in conn.execute(
                "PRAGMA table_info(blueprint_slots)")]
            _slot_has_visual = "visual_order" in _slot_cols
            _vo_sel = ", bs.visual_order" if _slot_has_visual else ""
            slot_rows = conn.execute(
                "SELECT bs.id, bs.product_id, bs.template_id, bs.page_name, "
                "bs.bbox_json" + _vo_sel + " "
                "FROM blueprint_slots bs JOIN templates t ON t.id=bs.template_id "
                "JOIN brands b ON b.id=t.brand_id "
                "WHERE b.code=? AND bs.product_id IS NOT NULL",
                (brand_code,)).fetchall()
        except sqlite3.Error:
            slot_rows, _slot_has_visual = [], False

        # Activos sin ningun precio activo en el alcance: se excluyen del
        # Excel, pero se reportan (nunca desaparecen en silencio).
        try:
            if variants:
                _ph = ",".join("?" * len(variants))
                _q = ("SELECT p.display_name, p.menu_type FROM products p "
                      "JOIN brands b ON b.id=p.brand_id WHERE b.code=? "
                      "AND p.is_active=1 AND NOT EXISTS (SELECT 1 FROM "
                      "product_prices pp JOIN variants v ON v.id=pp.variant_id "
                      "WHERE pp.product_id=p.id AND pp.active_in_variant=1 "
                      "AND v.code IN (" + _ph + ")) "
                      "ORDER BY p.menu_type, p.display_name COLLATE NOCASE")
                _params = [brand_code] + list(variants)
            else:
                _q = ("SELECT p.display_name, p.menu_type FROM products p "
                      "JOIN brands b ON b.id=p.brand_id WHERE b.code=? "
                      "AND p.is_active=1 AND NOT EXISTS (SELECT 1 FROM "
                      "product_prices pp WHERE pp.product_id=p.id "
                      "AND pp.active_in_variant=1) "
                      "ORDER BY p.menu_type, p.display_name COLLATE NOCASE")
                _params = [brand_code]
            for _r in conn.execute(_q, _params):
                if menu_type and _r["menu_type"] != menu_type:
                    continue
                excluded_no_price_names.append(_r["display_name"])
        except sqlite3.Error:
            excluded_no_price_names = []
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
                                   "actual": None, "prices": {}, "labels": {},
                                   "product_id": r["product_id"], "_visual": None})
        label = _clean(r["price_label"]) or "default"
        if label in ("default", "individual"):
            if entry["actual"] is None:
                entry["actual"] = _price_value(r["current_price"])
            final = _price_value(r["final_price"])
            if final is not None or variant not in entry["prices"]:
                entry["prices"][variant] = final
        else:
            # Etiquetas extra (paquete, opcion...): una columna propia por
            # variante para que el round-trip no pierda ningun precio.
            val = _price_value(r["final_price"])
            if val is None:
                val = _price_value(r["current_price"])
            entry["labels"].setdefault(label, {})[variant] = val

    # Orden visual por producto desde sus slots: pagina natural + rango
    # visual dentro de la pagina (columna visual_order si existe, si no
    # compute_page_visual_order sobre bbox_json). Sin slot: sin marca.
    if slot_rows:
        _groups = {}
        for _idx, _sr in enumerate(slot_rows):
            _bj = {}
            try:
                _bj = json.loads(_sr["bbox_json"] or "{}")
            except (TypeError, ValueError):
                _bj = {}
            if not isinstance(_bj, dict):
                _bj = {}
            _lb = _bj.get("layer_bbox") or _bj.get("bbox") or {}
            _item = {"_uid": _idx, "slot_id": _sr["id"], "id": _sr["id"],
                     "product_id": _sr["product_id"],
                     "template_id": _sr["template_id"],
                     "page_name": _sr["page_name"] or "",
                     "bbox_json": _bj, "bbox": _lb,
                     "top": _lb.get("top"), "left": _lb.get("left"),
                     "bottom": _lb.get("bottom"), "right": _lb.get("right"),
                     "line_y": _bj.get("line_y")}
            if _slot_has_visual:
                try:
                    _item["visual_order"] = _sr["visual_order"]
                except (IndexError, KeyError):
                    _item["visual_order"] = None
            _groups.setdefault((_sr["template_id"], _sr["page_name"] or ""),
                               []).append(_item)
        _rank_by_uid = {}
        for _items in _groups.values():
            _ordered = None
            if _slot_has_visual and all(
                    it.get("visual_order") is not None for it in _items):
                _ordered = sorted(_items, key=lambda it: float(it["visual_order"]))
            else:
                try:
                    _cand = compute_page_visual_order(list(_items))
                except Exception:
                    _cand = None
                if isinstance(_cand, list) and len(_cand) == len(_items) \
                        and all(isinstance(x, dict) and "_uid" in x for x in _cand):
                    _ordered = _cand
                else:
                    _ordered = _own_visual_order(list(_items))
            for _rank, _it in enumerate(_ordered):
                _rank_by_uid[_it["_uid"]] = (
                    natural_page_sort_key(_it.get("page_name") or ""), _rank,
                    _it.get("slot_id") or 0)
        _best_visual = {}
        for _items in _groups.values():
            for _it in _items:
                _vis = _rank_by_uid.get(_it["_uid"])
                if _vis is None:
                    continue
                _pid = _it.get("product_id")
                if _pid not in _best_visual or _vis < _best_visual[_pid]:
                    _best_visual[_pid] = _vis
        for _menu_secs in data.values():
            for _sec_prods in _menu_secs.values():
                for _entry in _sec_prods.values():
                    _vis = _best_visual.get(_entry.get("product_id"))
                    if _vis is not None:
                        _entry["_visual"] = (_vis[0], _vis[1])

    def _product_order(_kv):
        _k, _p = _kv
        _vis = _p.get("_visual")
        if _vis is not None:
            return (0, _vis[0], _vis[1], str(_p["name"]).casefold(), _k)
        return (1, (1, 0, ""), 0, str(_p["name"]).casefold(), _k)

    def _section_order(_section, _products):
        _vis_list = [_p["_visual"] for _p in _products.values()
                     if _p.get("_visual") is not None]
        _vis_min = min(_vis_list) if _vis_list else None
        if _vis_min is not None:
            # Con slots manda la pagina visual real (Pag 9 queda entre Pag 7
            # y Pag 11, no salta al frente por llamarse "Pag").
            return (_vis_min[0], _vis_min[1], str(_section or "").casefold())
        return (natural_page_sort_key(_section or ""), 0,
                str(_section or "").casefold())

    wb = Workbook()
    wb.remove(wb.active)
    sheet_names = []
    rows_written = 0
    if not data:
        data["Catalogo"] = OrderedDict()

    for menu in sorted(data):
        ws = wb.create_sheet(_safe_sheet_name(menu))
        sheet_names.append(ws.title)
        menu_labels = sorted({lab for sec in data[menu].values()
                              for p in sec.values() for lab in p["labels"]})
        label_cols = []  # (etiqueta, variante|None, encabezado)
        for lab in menu_labels:
            pretty = _price_col_label(lab.replace("_", " "), 0)
            if len(variants) > 1:
                for v in variants:
                    label_cols.append((lab, v, "%s %s" % (pretty, v)))
            else:
                label_cols.append((lab, None, pretty))
        headers = [escape_excel_cell_text(v) for v in
                   ["Platillo", "Porción", "Actual"] + variants +
                   [h for _lab, _v, h in label_cols]]
        ws.append(headers)
        for cell in ws[1]:
            cell.fill = _HDR_FILL
            cell.font = _HDR_FONT
            cell.alignment = Alignment(vertical="center")
        ws.row_dimensions[1].height = 20
        ws.freeze_panes = "A2"

        for section in sorted(data[menu],
                               key=lambda s: _section_order(s, data[menu][s])):
            products = data[menu][section]
            if section:
                ws.append([escape_excel_cell_text(section)] + [None] * (len(headers) - 1))
                sc = ws.cell(row=ws.max_row, column=1)
                sc.fill = _SEC_FILL
                sc.font = _SEC_FONT
            for key, p in sorted(products.items(), key=_product_order):
                values = [escape_excel_cell_text(p["name"]),
                          escape_excel_cell_text(p["portion"]),
                          float(p["actual"]) if p["actual"] is not None else None]
                for v in variants:
                    val = p["prices"].get(v)
                    values.append(float(val) if val is not None else None)
                for lab, v, _h in label_cols:
                    if v is None:
                        val = next(iter(p["labels"].get(lab, {}).values()), None)
                    else:
                        val = p["labels"].get(lab, {}).get(v)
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
            "rows_written": rows_written,
            "excluded_no_price_count": len(excluded_no_price_names),
            "excluded_no_price_names": list(excluded_no_price_names),
            "excluded_no_price": list(excluded_no_price_names),
            "excluded_no_price_sample": list(excluded_no_price_names[:20])}


def _fmt_page_label(value) -> str:
    """Normaliza 'Pag 1', 'pag_01' o '1' al formato uniforme 'Pag 01'."""
    m = re.search(r"(\d+)", str(value or ""))
    return "Pag %02d" % int(m.group(1)) if m else ""


def _page_label_order(label: str) -> int:
    m = re.search(r"(\d+)", str(label or ""))
    return int(m.group(1)) if m else 0


def export_changes_summary_xlsx(
    db_path: str,
    brand_code: str,
    category_code: str,
    out_path: str,
    menu_type: str | None = None,
    template_ids: list[int] | None = None,
) -> dict:
    """Exporta el reporte ejecutivo ``Resumen_Cambios.xlsx`` (hojas Resumen y Cambios)."""
    from datetime import datetime

    db_path_str = str(db_path or "")
    out_abs = os.path.abspath(str(out_path))
    if not os.path.isfile(db_path_str):
        return {
            "ok": False,
            "path": out_abs,
            "changed_count": 0,
            "total_count": 0,
            "avg_pct": 0.0,
            "error": "base de datos no existe",
        }

    repo = CatalogRepository.open_readonly(db_path_str)
    try:
        conn = repo.conn
        brand = repo.get_brand(brand_code)
        if brand is None:
            brand = conn.execute(
                "SELECT * FROM brands WHERE lower(code)=lower(?) OR lower(name)=lower(?)",
                (str(brand_code or ""), str(brand_code or "")),
            ).fetchone()
        if brand is None:
            return {
                "ok": False,
                "path": out_abs,
                "changed_count": 0,
                "total_count": 0,
                "avg_pct": 0.0,
                "error": f"marca no existe: {brand_code}",
            }

        variant = repo.get_variant(brand["id"], category_code)
        if variant is None:
            variant = conn.execute(
                "SELECT * FROM variants WHERE brand_id=? AND (lower(code)=lower(?) OR lower(name)=lower(?))",
                (brand["id"], str(category_code or ""), str(category_code or "")),
            ).fetchone()
        if variant is None:
            return {
                "ok": False,
                "path": out_abs,
                "changed_count": 0,
                "total_count": 0,
                "avg_pct": 0.0,
                "error": f"categoria no existe: {category_code}",
            }

        tpl_id_list = [int(t) for t in (template_ids or []) if t is not None]
        allowed_pids: set[int] | None = None
        allowed_menus: set[str] | None = None
        if tpl_id_list:
            marks = ",".join("?" * len(tpl_id_list))
            slot_pids = conn.execute(
                f"SELECT DISTINCT product_id FROM blueprint_slots "
                f"WHERE template_id IN ({marks}) AND product_id IS NOT NULL "
                f"AND (status IS NULL OR status != 'ignored')",
                tpl_id_list,
            ).fetchall()
            if slot_pids:
                allowed_pids = {int(r["product_id"]) for r in slot_pids}
            else:
                tpl_menus = conn.execute(
                    f"SELECT DISTINCT lower(menu_type) AS m FROM templates "
                    f"WHERE id IN ({marks}) AND menu_type IS NOT NULL",
                    tpl_id_list,
                ).fetchall()
                if tpl_menus:
                    allowed_menus = {str(r["m"]) for r in tpl_menus if r["m"]}

        sql = (
            "SELECT p.id AS product_id, p.menu_type, p.section, p.display_name, "
            "pp.id AS price_id, pp.price_label, pp.current_price, pp.final_price "
            "FROM product_prices pp "
            "JOIN products p ON p.id = pp.product_id "
            "WHERE p.brand_id = ? AND pp.variant_id = ? AND pp.active_in_variant = 1"
        )
        params: list = [brand["id"], variant["id"]]
        if menu_type:
            sql += " AND lower(p.menu_type) = lower(?)"
            params.append(str(menu_type).strip())
        sql += " ORDER BY p.menu_type, p.section, p.display_name, pp.id"
        rows = conn.execute(sql, params).fetchall()

        page_labels: list[str] = []
        if tpl_id_list:
            marks = ",".join("?" * len(tpl_id_list))
            try:
                page_rows = conn.execute(
                    f"SELECT DISTINCT page_name FROM blueprint_slots "
                    f"WHERE template_id IN ({marks}) AND page_name IS NOT NULL",
                    tpl_id_list,
                ).fetchall()
            except Exception:
                page_rows = []
            labels = {_fmt_page_label(r["page_name"]) for r in page_rows}
            page_labels = sorted((lbl for lbl in labels if lbl), key=_page_label_order)
    finally:
        repo.close()

    if allowed_pids is not None:
        rows = [r for r in rows if int(r["product_id"]) in allowed_pids]
    elif allowed_menus is not None:
        rows = [r for r in rows if str(r["menu_type"] or "").lower() in allowed_menus]

    total_count = len(rows)
    increased_count = 0
    decreased_count = 0
    unchanged_count = 0
    changed_rows = []
    pct_ratios_changed: list[float] = []

    for r in rows:
        old_dec = _price_value(r["current_price"])
        new_dec = _price_value(r["final_price"])
        if old_dec is None and new_dec is not None:
            old_dec = new_dec
        elif new_dec is None and old_dec is not None:
            new_dec = old_dec
        elif old_dec is None and new_dec is None:
            old_dec = Decimal("0")
            new_dec = Decimal("0")

        diff_dec = new_dec - old_dec
        pct_ratio = float(diff_dec / old_dec) if old_dec > 0 else 0.0

        if diff_dec > Decimal("0.001"):
            estado = "Subió"
            increased_count += 1
            pct_ratios_changed.append(pct_ratio)
            is_changed = True
        elif diff_dec < Decimal("-0.001"):
            estado = "Bajó"
            decreased_count += 1
            pct_ratios_changed.append(pct_ratio)
            is_changed = True
        else:
            estado = "Sin cambio"
            unchanged_count += 1
            is_changed = False

        if is_changed:
            changed_rows.append({
                "menu": _clean(r["menu_type"]) or "general",
                "section": _clean(r["section"]) or "",
                "dish": _clean(r["display_name"]),
                "price_label": _clean(r["price_label"]) or "default",
                "old_price": float(old_dec),
                "new_price": float(new_dec),
                "diff_amount": float(diff_dec),
                "diff_pct_ratio": pct_ratio,
                "status": estado,
            })

    changed_count = len(changed_rows)
    avg_pct_ratio = (
        sum(pct_ratios_changed) / len(pct_ratios_changed)
        if pct_ratios_changed else 0.0
    )
    avg_pct_points = round(avg_pct_ratio * 100.0, 2)

    wb = Workbook()
    ws_res = wb.active
    ws_res.title = "Resumen"

    res_headers = [escape_excel_cell_text(v) for v in ["Indicador", "Valor"]]
    ws_res.append(res_headers)
    for cell in ws_res[1]:
        cell.fill = _HDR_FILL
        cell.font = _HDR_FONT
        cell.alignment = Alignment(vertical="center")
    ws_res.row_dimensions[1].height = 22
    ws_res.freeze_panes = "A2"

    date_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    summary_items = [
        ("Marca", brand["name"] or brand["code"]),
        ("Categoría / Tarifa", variant["name"] or variant["code"]),
        ("Fecha", date_str),
        ("Total platillos", total_count),
        ("Total precios modificados", changed_count),
        ("Subieron", increased_count),
        ("Bajaron", decreased_count),
        ("Sin cambio", unchanged_count),
        ("Incremento promedio (%)", avg_pct_ratio),
    ]
    if page_labels:
        summary_items.append(("Páginas", ", ".join(page_labels)))
    for label, val in summary_items:
        ws_res.append([escape_excel_cell_text(label), escape_excel_cell_text(val)])
        lbl_cell = ws_res.cell(row=ws_res.max_row, column=1)
        val_cell = ws_res.cell(row=ws_res.max_row, column=2)
        lbl_cell.font = Font(bold=True)
        if label == "Incremento promedio (%)":
            val_cell.number_format = "0.0%"

    ws_res.auto_filter.ref = f"A1:B{ws_res.max_row}"
    ws_res.column_dimensions["A"].width = 30
    ws_res.column_dimensions["B"].width = 24

    # Hoja 2: Cambios
    ws_cam = wb.create_sheet("Cambios")
    cam_headers = [
        escape_excel_cell_text(v) for v in [
            "Menú",
            "Sección",
            "Platillo",
            "Variante de precio",
            "Precio anterior",
            "Precio nuevo",
            "Diferencia $",
            "Diferencia %",
            "Estado",
        ]
    ]
    ws_cam.append(cam_headers)
    for cell in ws_cam[1]:
        cell.fill = _HDR_FILL
        cell.font = _HDR_FONT
        cell.alignment = Alignment(vertical="center")
    ws_cam.row_dimensions[1].height = 22
    ws_cam.freeze_panes = "A2"

    for item in changed_rows:
        ws_cam.append([
            escape_excel_cell_text(item["menu"]),
            escape_excel_cell_text(item["section"]),
            escape_excel_cell_text(item["dish"]),
            escape_excel_cell_text(item["price_label"]),
            item["old_price"],
            item["new_price"],
            item["diff_amount"],
            item["diff_pct_ratio"],
            escape_excel_cell_text(item["status"]),
        ])
        r_idx = ws_cam.max_row
        ws_cam.cell(row=r_idx, column=5).number_format = _CURRENCY
        ws_cam.cell(row=r_idx, column=6).number_format = _CURRENCY
        ws_cam.cell(row=r_idx, column=7).number_format = _CURRENCY
        ws_cam.cell(row=r_idx, column=8).number_format = "0.0%"

    ws_cam.auto_filter.ref = f"A1:{get_column_letter(len(cam_headers))}{max(1, ws_cam.max_row)}"
    for col_idx, hdr in enumerate(cam_headers, start=1):
        col_letter = get_column_letter(col_idx)
        max_len = len(str(hdr))
        for r_idx in range(2, ws_cam.max_row + 1):
            val = ws_cam.cell(row=r_idx, column=col_idx).value
            if val is not None:
                max_len = max(max_len, len(str(val)))
        ws_cam.column_dimensions[col_letter].width = max(max_len + 4, 14)

    out_dir = os.path.dirname(out_abs)
    os.makedirs(out_dir or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="resumen_cambios_", suffix=".xlsx", dir=out_dir)
    os.close(fd)
    try:
        wb.save(tmp)
        os.replace(tmp, out_abs)
    finally:
        wb.close()
        if os.path.exists(tmp):
            os.remove(tmp)

    return {
        "ok": True,
        "path": out_abs,
        "changed_count": changed_count,
        "total_count": total_count,
        "increased_count": increased_count,
        "decreased_count": decreased_count,
        "unchanged_count": unchanged_count,
        "avg_pct": avg_pct_points,
    }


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


def _excel_header_row(rows: list) -> tuple[int, str]:
    """Fila real de encabezado y formato, reusando la deteccion de excel_sync."""
    from autocarta import excel_sync as _es

    mvp = _es._detect_mvp_header(rows)
    if mvp is not None:
        return mvp, "mvp"
    mvc = _es._detect_mvc_header(rows)
    if mvc is not None:
        return mvc, "mvc"
    # MVC real (B=platillo, C=precio actual, J=precio final): la fila de
    # encabezado trae "precio" aunque B no diga "Producto".
    for i, cells in enumerate(rows[:20]):
        if len(cells) < 10:
            continue
        if not any("precio" in _es.canonical_name(c) for c in cells):
            continue
        if any(len(rows[k]) >= 10 and _clean(rows[k][1]) and
               _es._as_price(rows[k][9]) is not None
               for k in range(i + 1, min(i + 4, len(rows)))):
            return i, "mvc"
    if _es._looks_like_mvc(rows):
        for i, cells in enumerate(rows[:20]):
            if len(cells) >= 10 and _clean(cells[1]) and \
                    _es._as_price(cells[9]) is not None:
                return i, "mvc"
    generic = _es._detect_generic_header(rows)
    if generic is not None:
        return generic[0], "generic"
    return _header_index(rows), ""


def _price_col_label(value, index: int) -> str:
    text = _clean(value) or get_column_letter(index + 1)
    # "IND"/"PAQ"/"S/PQ" son siglas de carta: no se parten en Title Case.
    if len(text) >= 6 and (text.isupper() or text.islower()):
        text = text[:1].upper() + text[1:].lower()
    return text


_PKG_PRICE_PAT = r"c\s*/\s*pq|paquete|\bpaq\b|\bcombo\b"
_IND_PRICE_PAT = r"s\s*/\s*pq|sin paquete|\bind\b|\bindividual\b"
# Columnas que traen numeros pero nunca son el precio del platillo.
_NON_PRICE_HEADER_RE = re.compile(
    r"%|costo|cost|utilidad|margen|incremento|cantidad|qty|unidades|"
    r"notas?|comentario|clave|sku", re.IGNORECASE)


def _price_col_rank(label: str) -> int:
    from autocarta import excel_sync as _es

    norm = _es.canonical_name(label)
    if re.search(_PKG_PRICE_PAT, norm):
        return -1
    if "final" in norm or "2027" in norm or "nuevo" in norm or "nueva" in norm:
        return 3
    if re.search(_IND_PRICE_PAT, norm):
        return 2
    if _branch_key(label):
        return 2
    if "actual" in norm:
        return 1
    return 0


def preview_excel_columns(xlsx_path, sheet_name=None) -> dict:
    """Devuelve hojas, fila de encabezado, columnas y 5 filas de muestra."""
    from autocarta import excel_sync as _es

    wb = load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        sheets = list(wb.sheetnames)
        if not sheets:
            return {"ok": False, "sheets": [], "error": "libro sin hojas"}
        target = sheet_name if sheet_name in sheets else sheets[0]
        rows = [tuple(r) for r in wb[target].iter_rows(max_row=40, values_only=True)]
    finally:
        wb.close()
    hdr_idx, fmt = _excel_header_row(rows)
    header = rows[hdr_idx] if hdr_idx < len(rows) else ()
    width = max([len(header)] + [len(r) for r in rows]) if rows else 0
    columns = [{"index": j, "letter": get_column_letter(j + 1),
                "name": _clean(header[j]) or get_column_letter(j + 1)}
               for j in range(width)]
    samples = []
    for r in rows[hdr_idx + 1:hdr_idx + 6]:
        cells = list(r[:width])
        samples.append(cells + [None] * (width - len(cells)))

    def _find(pattern, exclude=None):
        for j, cell in enumerate(header):
            low = _clean(cell).lower()
            if exclude and re.search(exclude, low):
                continue
            if re.search(pattern, low):
                return j
        return None

    name_col = None
    for j, cell in enumerate(header):
        norm = _es.canonical_name(cell)
        if any(k in norm for k in ("producto", "platillo", "nombre", "dish",
                                   "name", "item")):
            name_col = j
            break
    if name_col is None and fmt in ("mvc", "mvp"):
        # MVC/MVP: el platillo siempre vive en B aunque el encabezado no lo diga.
        name_col = 1
    if name_col is None:
        name_col, _inferred_price = _es._infer_columns(rows)

    below = rows[hdr_idx + 1:hdr_idx + 16]
    price_col_options = []

    def _price_option(j):
        label = _price_col_label(header[j] if j < len(header) else None, j)
        return {"index": j, "letter": get_column_letter(j + 1),
                "name": label, "label": label, "value": str(j)}

    for j, cell in enumerate(header):
        norm = _es.canonical_name(cell)
        if re.search(_PKG_PRICE_PAT, norm):
            continue
        if not (re.search(r"precio|price|pvp", norm)
                or re.search(_IND_PRICE_PAT, norm)):
            continue
        if j == name_col:
            continue
        numeric = sum(1 for r in below
                      if j < len(r) and _es._as_price(r[j]) is not None)
        if numeric <= 0:
            continue
        price_col_options.append(_price_option(j))
    if not price_col_options:
        for j in range(width):
            if j == name_col:
                continue
            norm = _es.canonical_name(header[j] if j < len(header) else None)
            if norm and (re.search(_PKG_PRICE_PAT, norm)
                         or _NON_PRICE_HEADER_RE.search(norm)):
                continue
            if any(j < len(r) and _es._as_price(r[j]) is not None for r in below):
                price_col_options.append(_price_option(j))

    def _best_price_option(options):
        return max(options, key=lambda o: (_price_col_rank(o["name"]), o["index"]),
                   default=None)

    # En empate gana la ultima columna numerica: el precio 2027 vive a la
    # derecha del 2026 y ambas suelen llamarse "precio actual".
    best_price = _best_price_option(price_col_options)
    # "Actual" es la foto del precio viejo: manda la columna editable que
    # esta a su derecha (Puebla, Teziutlan, General...). Sin esto, el
    # round-trip del Excel exportado aplica 0 cambios.
    if best_price is not None and "actual" in _es.canonical_name(best_price["name"]):
        right = [o for o in price_col_options
                 if o["index"] > best_price["index"]
                 and not _NON_PRICE_HEADER_RE.search(
                     _es.canonical_name(o["name"]))]
        if right:
            # Mejor rango; entre sucursales empatadas, la primera a la derecha.
            best_price = max(right, key=lambda o: (
                _price_col_rank(o["name"]), -o["index"]))

    return {"ok": True, "sheets": sheets, "sheet_name": target,
            "header_row": hdr_idx + 1, "columns": columns, "samples": samples,
            "header": list(header),
            "name_col": name_col,
            "price_col": best_price["index"] if best_price else
            _find(r"precio|price", exclude=_PKG_PRICE_PAT),
            "price_col_label": best_price["label"] if best_price else None,
            "price_col_options": price_col_options,
            "package_price_col": _find(_PKG_PRICE_PAT),
            "family_col": _find(r"familia|categoria|seccion|grupo|tipo")}


def _excel_sheet_variant_hint(sheet_name: str) -> str:
    from autocarta import excel_sync as _es

    hint = _es._variant_hint(sheet_name)
    if hint:
        return hint
    if "puebla" in _norm_tokens(sheet_name):
        return "Puebla"
    return ""


def _read_brand_variants(db_path, brand_code: str) -> list[dict]:
    """Variantes reales de la marca en la BD (solo lectura)."""
    if not db_path or not os.path.isfile(str(db_path)):
        return []
    conn = None
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        brand = None
        needle = _lookup_norm(brand_code)
        if needle:
            for row in conn.execute("SELECT id, code, name FROM brands ORDER BY id"):
                if any(_lookup_norm(row[k]) == needle for k in ("code", "name")):
                    brand = row
                    break
        if brand is None:
            brand = conn.execute(
                "SELECT id, code, name FROM brands ORDER BY id LIMIT 1").fetchone()
        if brand is None:
            return []
        return [dict(r) for r in conn.execute(
            "SELECT id, code, name FROM variants WHERE brand_id=? ORDER BY id",
            (brand["id"],))]
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()


def _find_variant_by_text(variants, value):
    needle = _lookup_norm(value)
    if not needle:
        return None
    for v in variants:
        if any(_lookup_norm(v.get(k)) == needle for k in ("code", "name")):
            return v
    return None


def _base_variant_for(variants, active_variant):
    """Variante que representa la carta base para una hoja sin sucursal."""
    if not variants:
        return None
    active = _find_variant_by_text(variants, active_variant)
    if active is not None and (not _variant_branch(active)
                               or _is_base_variant_name(active)):
        return active
    base = [v for v in variants if _is_base_variant_name(v)]
    if base:
        return base[0]
    if not any(_variant_branch(v) for v in variants):
        # Proyecto por menú/canal sin sucursales: cualquier variante es base.
        return active or variants[0]
    return None


def _is_base_variant_name(v) -> bool:
    from autocarta import excel_sync as _es

    return any(_es._is_base_variant(v.get(k) or "") for k in ("code", "name"))


def _variant_branch(variant) -> str | None:
    return _branch_key("%s %s" % (variant.get("code") or "",
                                  variant.get("name") or ""))


def inspect_excel_for_import(xlsx_path, db_path=None, brand_code="",
                             active_variant="") -> dict:
    """Vista previa por hoja con sucursal, columnas y motivo en español."""
    from autocarta import excel_sync as _es

    inspection = _es.inspect_excel_sheets(
        xlsx_path, brand_code=brand_code, active_variant=active_variant)
    if not inspection.get("ok"):
        return {"ok": False, "error": inspection.get("error", "")}

    variants = _read_brand_variants(db_path, brand_code)
    active = _find_variant_by_text(variants, active_variant)
    base = _base_variant_for(variants, active_variant)
    active_label = (active or {}).get("name") or active_variant or "otra carta"

    def _same_variant(left, right):
        if left is None or right is None:
            return left is right
        if int(left.get("id") or 0) == int(right.get("id") or 0):
            return True
        lb, rb = _variant_branch(left), _variant_branch(right)
        return bool(lb and rb and lb == rb)

    sheets_out = []
    for sheet in inspection.get("sheets", []):
        sh = sheet["sheet_name"]
        sheet_hint = sheet.get("variant_hint") or ""
        file_hint = sheet.get("file_variant_hint") or ""
        hint = sheet_hint or file_hint

        matched = None
        if variants and sheet_hint:
            matched = _match_sheet_variant(sh, variants)
        elif variants and file_hint:
            matched = _match_sheet_variant(file_hint, variants)
        if matched is None and variants and not sheet_hint:
            matched = base

        if sheet_hint:
            if matched is None:
                reason = ("No existe la sucursal %s en esta marca" % sheet_hint
                          if variants else "Hoja de %s (sin catálogo para "
                          "verificar la marca)" % sheet_hint)
            elif not active or _same_variant(matched, active):
                reason = "Coincide con tu carta %s" % matched["name"]
            else:
                reason = "Es de %s; estás editando %s" % (
                    matched["name"], active_label)
        elif base is not None:
            if not active or _same_variant(base, active):
                reason = "Hoja sin sucursal; se toma como %s (carta base)" % \
                    base["name"]
            else:
                reason = ("Hoja sin sucursal; es de la carta base %s y estás "
                          "editando %s" % (base["name"], active_label))
        else:
            reason = "Hoja sin sucursal (carta base)"

        pv = preview_excel_columns(xlsx_path, sh)
        if not pv.get("ok"):
            pv = {}
        price_col = pv.get("price_col")
        price_label = pv.get("price_col_label")
        # Libro con una columna por sucursal: recomendar la de la sucursal de
        # la hoja (Puebla vs Teziutlan), no la ultima columna numerica.
        branch = (matched or base) if (sheet_hint or file_hint) \
            else (active or matched or base)
        branch_toks = set(_norm_tokens("%s %s" % (
            (branch or {}).get("code") or "", (branch or {}).get("name") or "")))
        if branch_toks:
            for opt in pv.get("price_col_options") or []:
                if any(t in branch_toks and len(t) >= 3
                       for t in _norm_tokens(opt.get("name") or "")):
                    price_col = opt.get("index")
                    price_label = opt.get("label")
                    break
        sheets_out.append({
            "sheet_name": sh,
            "variant_hint": hint,
            "matched_variant": (matched or {}).get("code") or "",
            "menu_hint": sheet.get("suggested_menu_type") or
            _infer_menu_from_text(sh) or "",
            "row_count": int(sheet.get("row_count") or 0),
            "selected_by_default": bool(sheet.get("selected_by_default")),
            "reason": reason,
            "name_col": pv.get("name_col"),
            "price_col": price_col,
            "price_col_label": price_label,
            "price_col_options": pv.get("price_col_options") or [],
        })
    return {"ok": True, "file_name": os.path.basename(str(xlsx_path)),
            "active_variant": active_variant, "sheets": sheets_out}


def _resolve_column(value, header: tuple) -> int:
    if isinstance(value, bool):
        raise ValueError("columna invalida: %r" % value)
    if isinstance(value, int):
        return value
    text = _clean(value)
    if text.isdigit():
        return int(text)
    norm = _matcher.normalize_name(text)
    # El encabezado manda antes que la letra: "IND"/"PAQ" son columnas de
    # precio, no las letras I-N-D (columna 247 en Excel).
    for i, cell in enumerate(header):
        if _matcher.normalize_name(_clean(cell)) == norm:
            return i
    if re.fullmatch(r"[A-Za-z]{1,3}", text):
        return column_index_from_string(text.upper()) - 1
    raise ValueError("columna no encontrada: %r" % value)


def _lookup_norm(value) -> str:
    return _matcher.strip_accents(_clean(value)).lower()


def _find_catalog_brand(repo, value):
    needle = _lookup_norm(value)
    if not needle:
        return None
    for row in repo.conn.execute("SELECT * FROM brands ORDER BY id"):
        if any(_lookup_norm(row[k]) == needle for k in ("code", "name") if row[k] is not None):
            return row
    return None


def _find_catalog_variant(repo, brand_id, value):
    needle = _lookup_norm(value)
    if not needle:
        return None
    for row in repo.conn.execute(
            "SELECT * FROM variants WHERE brand_id=? ORDER BY id", (brand_id,)):
        if any(_lookup_norm(row[k]) == needle for k in ("code", "name") if row[k] is not None):
            return row
    return None


def _catalog_rows(repo: CatalogRepository, brand_code, category_code, menu_type,
                  include_all_variants: bool = False) -> list:
    brand = _find_catalog_brand(repo, brand_code)
    if brand is None:
        raise ValueError("marca no existe: %s" % brand_code)
    variant = _find_catalog_variant(repo, brand["id"], category_code)
    if variant is None:
        raise ValueError("categoria no existe: %s" % category_code)
    sql = ("SELECT p.id, p.canonical_name, p.display_name, p.menu_type, p.section, "
           "pp.id AS price_id, pp.variant_id, v.code AS variant_code, v.name AS variant_name, "
           "pp.price_label, pp.current_price, pp.final_price "
           "FROM products p JOIN product_prices pp ON pp.product_id=p.id "
           "JOIN variants v ON v.id=pp.variant_id "
           "WHERE p.brand_id=? AND pp.active_in_variant=1")
    params = [brand["id"]]
    if not include_all_variants:
        sql += " AND pp.variant_id=?"
        params.append(variant["id"])
    if menu_type:
        sql += " AND p.menu_type=?"
        params.append(menu_type)
    out = []
    for r in repo.conn.execute(sql + " ORDER BY p.id, pp.id", params):
        d = dict(r)
        d["norm"] = _matcher.normalize_name(r["canonical_name"])
        out.append(d)
    return out


_BRANCH_ALIAS_GROUPS = (
    ("puebla", "pue"),
    ("zacatlan", "zac"),
    ("teziutlan", "teziu", "tez"),
    ("unidades", "up", "unidades propias"),
)


def _norm_tokens(text) -> list[str]:
    clean = _matcher.strip_accents(_clean(text)).lower()
    clean = re.sub(r"[^a-z0-9 ]+", " ", clean)
    return [t for t in clean.split() if t]


def _branch_key(text) -> str | None:
    toks = _norm_tokens(text)
    if not toks:
        return None
    joined = " ".join(toks)
    for group in _BRANCH_ALIAS_GROUPS:
        canon = group[0]
        for alias in group:
            if " " in alias:
                if alias in joined:
                    return canon
            elif alias in toks or any(len(t) >= 3 and canon.startswith(t) for t in toks):
                return canon
    return None


def _match_sheet_variant(sheet_name: str, variants: list[dict]) -> dict | None:
    """Detecta si el nombre de una pestaña apunta a una sucursal/variante del proyecto."""
    sh_toks = _norm_tokens(sheet_name)
    if not sh_toks:
        return None
    sh_branch = _branch_key(sheet_name)
    best, best_rank = None, 0
    for v in variants:
        v_texts = [_clean(v.get("code")), _clean(v.get("name"))]
        v_norm = " ".join(v_texts)
        v_toks = [t for t in _norm_tokens(v_norm) if t not in ("general", "tarifa", "sucursal")]
        v_branch = _branch_key(v_norm)
        rank = 0
        if any(_lookup_norm(sheet_name) == _lookup_norm(vt) for vt in v_texts if vt):
            rank = 4
        elif sh_branch and v_branch and sh_branch == v_branch:
            rank = 3
        elif v_toks and all(t in sh_toks for t in v_toks):
            rank = 2
        elif any(len(st) >= 3 and len(vt) >= 4 and (vt.startswith(st) or st.startswith(vt))
                 for st in sh_toks for vt in v_toks):
            rank = 1
        if rank > best_rank:
            best, best_rank = v, rank
    return best


def _price_fit(new_price, old_price) -> float:
    """Proximidad relativa entre precio nuevo y precio actual de carta (0..1)."""
    n = _price_value(new_price)
    o = _price_value(old_price)
    if n is None or o is None or n <= 0 or o <= 0:
        return 0.5
    hi, lo = max(float(n), float(o)), min(float(n), float(o))
    return lo / hi if hi > 0 else 0.5


def _suspicious_price_reason(old, new) -> str | None:
    """Aviso de posible error de dedo; nunca bloquea la importacion."""
    if new is None:
        return None
    if new >= Decimal("10000"):
        return "es demasiado alto"
    if (old is not None and old >= Decimal("20") and new > old * 5
            and new - old >= Decimal("1000")):
        return "sube mas de 5 veces"
    return None


_PORTION_TAIL_RE = re.compile(r"\(.*$")
_MEASURE_TAIL_RE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(?:ml|g|gr|kg|l|lt|oz|pz|pza|pzas|pcs)\b.*$", re.I
)


def _excel_core(name) -> str:
    """Nombre sin porciones ni articulos, para comparar raices truncadas."""
    text = _matcher.strip_accents(_clean(name)).lower()
    text = _PORTION_TAIL_RE.sub(" ", text)
    text = _MEASURE_TAIL_RE.sub(" ", text)
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return " ".join(t for t in text.split() if t not in ("el", "la", "los", "las"))


_NAME_STOPWORDS = frozenset({
    "de", "del", "la", "las", "los", "el", "con", "y", "o", "a", "al",
    "en", "para", "por", "su", "tu", "un", "una", "e", "u", "the", "of",
    "and", "with",
})
# Categoria que comparten dos platillos ("Omelette de jamon" vs "Omelette de
# verduras"): no distingue por si sola; el contenido de la derecha manda.
_CATEGORY_WORDS = frozenset({
    "omelette", "omelettes", "omelet", "omelets", "huevo", "huevos",
    "chilaquiles", "chilaquil", "panino", "panini", "taco", "tacos",
    "sopa", "sopas", "ensalada", "ensaladas", "agua", "aguas", "jugo",
    "jugos", "cafe", "cafes", "te", "tes", "cerveza", "cervezas", "bowl",
    "bowls", "toast", "tostada", "tostadas",
})
# Productos de una sola palabra que son ingrediente/guarnicion: no deben
# absorber un platillo compuesto ("Sopa de tortilla" vs "TORTILLA").
_INGREDIENT_ONLY = frozenset({
    "tortilla", "tortillas", "salsa", "salsas", "guacamole", "guacamoles",
})


def _match_word(left: str, right: str) -> bool:
    """Igualdad o error de dedo real entre dos palabras del nombre."""
    if left == right:
        return True
    if min(len(left), len(right)) < 4:
        return False
    return _matcher.name_similarity(left, right) >= 0.84


def _significant_tokens(core: str) -> list[str]:
    return [t for t in core.split()
            if t not in _NAME_STOPWORDS and t not in _CATEGORY_WORDS]


def _core_compatible(left_core: str, right_core: str) -> bool:
    """Los dos nombres pueden ser el mismo platillo (misma cabeza y contenido)."""
    left = _significant_tokens(left_core)
    right = _significant_tokens(right_core)
    if not left or not right:
        return True
    # Cabeza distinta = otro platillo ("Rib eye" vs "Guacamole de rib eye").
    if len(left) >= 2 and len(right) >= 2 and not (
            any(_match_word(left[0], w) for w in right)
            and any(_match_word(right[0], w) for w in left)):
        return False
    short, long = (left, right) if len(left) <= len(right) else (right, left)
    return all(any(_match_word(w, other) for other in long) for w in short)


def _excel_match_score(excel_name, prod, family_text="", row_menu="") -> float:
    score = _matcher.name_similarity(
        _matcher.normalize_name(excel_name), prod["norm"])
    e_core = _excel_core(excel_name)
    p_core = _excel_core(prod.get("display_name") or prod.get("canonical_name"))
    compatible = True
    if e_core and p_core:
        score = max(score, _matcher.name_similarity(e_core, p_core))
        compatible = e_core == p_core or _core_compatible(e_core, p_core)
    if e_core and e_core == p_core:
        score = max(score, 0.95)
    if compatible and len(e_core) >= 10 and len(p_core) >= 10:
        if e_core.startswith(p_core) or p_core.startswith(e_core):
            score = max(score, 0.93)
        else:
            shared = 0
            for a, b in zip(e_core, p_core):
                if a != b:
                    break
                shared += 1
            if shared >= 10:
                score = max(score, 0.90)
    fam_core = _excel_core(family_text)
    family_supported = False
    if fam_core and e_core and p_core:
        combo = (fam_core + " " + e_core).strip()
        combo_sim = _matcher.name_similarity(combo, p_core)
        if combo == p_core:
            family_supported = True
            combo_sim = max(combo_sim, 0.96)
        if combo_sim >= _MATCH_THRESHOLD and fam_core.split()[0] in p_core.split():
            score = max(score, combo_sim)
    e_toks, p_toks = e_core.split(), p_core.split()
    if len(e_toks) == 1 and len(p_toks) > 1:
        section_norm = _excel_core(prod.get("section") or "")
        family_ok = bool(fam_core and section_norm and fam_core == section_norm
                         and p_toks[0] == e_toks[0])
        combo_ok = bool(fam_core and fam_core.split()[0] in p_toks
                        and _matcher.name_similarity((fam_core + " " + e_core).strip(), p_core) >= _MATCH_THRESHOLD)
        if p_toks != e_toks and not family_ok and not combo_ok:
            score -= 0.30
    if row_menu and _lookup_norm(prod.get("menu_type")) == row_menu:
        score += 0.06
    # Un ingrediente suelto nunca gana a un platillo compuesto por el nombre.
    ingredient_only = bool(len(p_toks) == 1 and p_toks[0] in _INGREDIENT_ONLY
                           and len(e_toks) > 1)
    if (not compatible or ingredient_only) and not family_supported:
        score = min(score, 0.78)
    return min(score, 1.0)


def _sheet_columns(pv, name_col, price_col, package_price_col, family_col):
    header = tuple(_clean(c) for c in (pv.get("header") or ()))

    def _try(value):
        if value is None:
            return None
        try:
            return _resolve_column(value, header)
        except ValueError:
            return None

    def _find(pattern, exclude=None):
        for j, cell in enumerate(header):
            low = cell.lower()
            if exclude and re.search(exclude, low):
                continue
            if re.search(pattern, low):
                return j
        return None

    pkg_pat = _PKG_PRICE_PAT
    ni = _try(name_col)
    if ni is None:
        ni = pv.get("name_col")
    if ni is None:
        ni = _find(r"producto|platillo|nombre|name|dish|item")
    pi = _try(price_col)
    if pi is None:
        pi = pv.get("price_col")
    if pi is None:
        pi = _find(r"precio|price", exclude=pkg_pat)
    pki = _try(package_price_col)
    if pki is None:
        pki = pv.get("package_price_col")
    fi = _try(family_col)
    if fi is None:
        fi = pv.get("family_col")
    if ni is None or pi is None:
        return None
    return ni, pi, pki, fi


def import_universal_excel(xlsx_path, db_path, brand_code, category_code,
                           name_col, price_col, sheet_name=None, menu_type=None,
                           dry_run=True, all_sheets: bool = False,
                           package_price_col=None, family_col=None,
                           selected_sheets: list[str] | None = None,
                           rounding_rule: str | None = None) -> dict:
    """Mapea columnas arbitrarias al catalogo por nombre fuzzy y aplica precios."""
    sheets = []
    ignored_sheets = []
    wanted = set(selected_sheets) if selected_sheets is not None else None
    forced_name = name_col if name_col not in (None, "") else None
    forced_price = price_col if price_col not in (None, "") else None
    if all_sheets or wanted is not None:
        base = preview_excel_columns(xlsx_path)
        if not base.get("ok"):
            return {"ok": False, "error": base.get("error"),
                    "applied_sheets": [], "ignored_sheets": ignored_sheets,
                    "skipped_sheets": []}
        for sh in (base.get("sheets") or []):
            if wanted is not None and sh not in wanted:
                ignored_sheets.append({"sheet": sh, "reason": "No seleccionada"})
                continue
            pv = preview_excel_columns(xlsx_path, sh)
            if not pv.get("ok"):
                ignored_sheets.append({"sheet": sh,
                                       "reason": pv.get("error") or "Hoja ilegible"})
                continue
            cols = _sheet_columns(pv, forced_name, forced_price,
                                  package_price_col, family_col)
            if cols:
                sheets.append((sh, pv, cols))
            elif not (pv.get("samples") or []):
                ignored_sheets.append({"sheet": sh, "reason": "Hoja vacía"})
            else:
                ignored_sheets.append({"sheet": sh,
                                       "reason": "Sin columnas de nombre/precio"})
    else:
        pv = preview_excel_columns(xlsx_path, sheet_name)
        if not pv.get("ok"):
            return {"ok": False, "error": pv.get("error"),
                    "applied_sheets": [], "ignored_sheets": [],
                    "skipped_sheets": []}
        cols = _sheet_columns(pv, forced_name, forced_price,
                              package_price_col, family_col)
        if not cols:
            return {"ok": False, "applied_sheets": [], "ignored_sheets": [],
                    "skipped_sheets": [],
                    "error": "columnas de nombre/precio no encontradas"}
        sheets.append((pv["sheet_name"], pv, cols))
    if not sheets:
        return {"ok": False,
                "error": "ninguna hoja con columnas de nombre/precio",
                "applied_sheets": [], "ignored_sheets": ignored_sheets,
                "skipped_sheets": []}

    report = {
        "ok": True, "dry_run": bool(dry_run), "sheet_name": sheets[0][0],
        "sheets": [s[0] for s in sheets],
        "name_col": sheets[0][2][0], "price_col": sheets[0][2][1],
        "package_price_col": sheets[0][2][2], "family_col": sheets[0][2][3],
        "matched": 0, "changed": [], "unchanged": [], "unmatched": [],
        "unmatched_names": [],
        "collisions": [], "sheet_routing": [], "skipped_sheets": [],
        "applied_sheets": [], "ignored_sheets": ignored_sheets,
        "skipped": 0, "batch_id": None, "menu_counts": {}, "dual_prices": 0,
        "missing_products": [], "skipped_details": [],
        "suspicious_prices": [], "warnings": [],
    }
    repo = CatalogRepository(db_path)
    try:
        brand = _find_catalog_brand(repo, brand_code)
        if brand is None:
            report["ok"] = False
            report["error"] = "marca no existe: %s" % brand_code
            return report
        default_variant = _find_catalog_variant(repo, brand["id"], category_code)
        if default_variant is None:
            report["ok"] = False
            report["error"] = "categoria no existe: %s" % category_code
            return report
        all_variants = [
            dict(r) for r in repo.conn.execute(
                "SELECT id, code, name FROM variants WHERE brand_id=? ORDER BY id",
                (brand["id"],)
            )
        ]
        # Los paquetes con "+$" en el blueprint son suplementos: el Excel trae
        # el precio total del combo, no el suplemento que hay que imprimir.
        supplement_products = set()
        try:
            for slot in repo.conn.execute(
                    "SELECT product_id, prefix, original_token, expected_line_context "
                    "FROM blueprint_slots WHERE price_label='paquete' "
                    "AND product_id IS NOT NULL"):
                context = " ".join(str(slot[k] or "") for k in
                                   ("prefix", "original_token", "expected_line_context"))
                if re.search(r"\+\s*\$?\s*\d", context):
                    supplement_products.add(int(slot["product_id"]))
        except (sqlite3.Error, TypeError, ValueError):
            pass

        try:
            cross_variant = all_sheets or any(c[2][3] is not None for c in sheets)
            catalog = _catalog_rows(repo, brand_code, category_code, menu_type,
                                    include_all_variants=cross_variant)
        except ValueError as exc:
            report["ok"] = False
            report["error"] = str(exc)
            return report

        # Indexar productos y filas de precio POR variante (para que hojas Puebla / Zac / Teziu no se pisen).
        products_by_variant: dict[int, dict[int, dict]] = {}
        price_rows_by_variant: dict[int, dict[int, list[dict]]] = {}
        variant_by_id = {int(v["id"]): v for v in all_variants}
        for r in catalog:
            vid = int(r["variant_id"])
            products_by_variant.setdefault(vid, {}).setdefault(r["id"], r)
            price_rows_by_variant.setdefault(vid, {}).setdefault(r["id"], []).append(r)

        def _non_branch_menu_fallback(menu_norm: str, cur_vid: int):
            """Si el proyecto separó variantes por menú (Desayunos/Comidas/Bebidas) en vez de sucursal,
            permite que filas de otro menú (p. ej. Bebidas en Excel de Desayunos) encuentren su catálogo
            sin cruzar jamás entre sucursales distintas (Puebla vs Teziutlán)."""
            cur_v = variant_by_id.get(cur_vid) or {}
            cur_br = _branch_key("%s %s" % (cur_v.get("code") or "", cur_v.get("name") or ""))
            for vid, prods in products_by_variant.items():
                if vid == cur_vid:
                    continue
                v = variant_by_id.get(vid) or {}
                v_br = _branch_key("%s %s" % (v.get("code") or "", v.get("name") or ""))
                if cur_br and v_br and cur_br != v_br:
                    continue
                if v_br and not cur_br:
                    continue
                hits = [p for p in prods.values()
                        if _lookup_norm(p.get("menu_type") or "general") == menu_norm]
                if hits:
                    return hits, price_rows_by_variant.get(vid) or {}, v.get("code") or ""
            return None, None, None

        existing_prices = [_price_value(r["current_price"]) for r in catalog
                           if r.get("current_price") is not None]
        whole_peso_catalog = bool(existing_prices) and all(
            d is not None and d == int(d) for d in existing_prices)

        # Detectar si el libro trae hojas por sucursal distinta al proyecto actual
        # (p. ej. libro con "Puebla" y "Zacatlán" importado a proyecto solo-Zacatlán).
        brand_branch = _branch_key(
            "%s %s %s" % (brand["code"] or "", brand["name"] or "", default_variant["name"] or "")
        )
        sheet_branches = {sh: _branch_key(sh) for sh, _pv, _cols in sheets}
        has_own_branch_sheet = bool(
            brand_branch and any(b == brand_branch for b in sheet_branches.values())
        )

        # Registro por price_id para elegir el mejor ajuste ante duplicados y reportar colisiones.
        best_for_price: dict[int, dict] = {}
        claimed_price_ids: set[int] = set()
        matched_products: dict[int, set[int]] = {}
        target_vids: list[int] = []
        wb = load_workbook(xlsx_path, data_only=True, read_only=True)
        try:
            for sh, pv, cols in sheets:
                ni, pi, pki, fi = cols
                sheet_hint = _excel_sheet_variant_hint(sh)
                matched_var = _match_sheet_variant(sh, all_variants) \
                    if sheet_hint else None
                sh_branch = sheet_branches.get(sh)
                skip_reason = None
                if (all_sheets and matched_var is None and len(all_variants) == 1
                        and sh_branch and brand_branch and sh_branch != brand_branch
                        and has_own_branch_sheet):
                    skip_reason = "sucursal distinta (%s vs %s)" % (
                        sh_branch, brand_branch)
                elif sheet_hint and matched_var is None:
                    # Nunca volcar una hoja de otra sucursal sobre la carta base.
                    skip_reason = "No existe la sucursal %s en esta marca" % \
                        sheet_hint
                if skip_reason:
                    report["skipped_sheets"].append({
                        "sheet": sh, "reason": skip_reason})
                    report["ignored_sheets"].append({
                        "sheet": sh, "reason": skip_reason})
                    continue

                target_var = matched_var or dict(default_variant)
                target_vid = int(target_var["id"])
                var_products = products_by_variant.get(target_vid) or {}
                var_prices = price_rows_by_variant.get(target_vid) or {}
                if (not var_products
                        and target_vid != int(default_variant["id"])
                        and not sheet_hint):
                    target_var = dict(default_variant)
                    target_vid = int(target_var["id"])
                    var_products = products_by_variant.get(target_vid) or {}
                    var_prices = price_rows_by_variant.get(target_vid) or {}

                target_vids.append(target_vid)
                # Export con varias sucursales y etiquetas: usar la columna
                # "Paquete Puebla"/"Paquete Teziutlan" que corresponde a la hoja.
                header_cells = pv.get("header") or ()
                pkg_cols = [j for j, h in enumerate(header_cells)
                            if re.search(_PKG_PRICE_PAT, _clean(h), re.IGNORECASE)]
                if pki is not None and len(pkg_cols) > 1:
                    var_toks = set(_norm_tokens("%s %s" % (
                        target_var.get("code") or "", target_var.get("name") or "")))
                    for j in pkg_cols:
                        if any(t in var_toks and len(t) >= 3
                               for t in _norm_tokens(_clean(header_cells[j]))):
                            pki = j
                            break
                # La columna de precio tambien debe ser la de la sucursal
                # destino cuando el libro trae una por sucursal.
                if forced_price is None and pi is not None:
                    var_toks = set(_norm_tokens("%s %s" % (
                        target_var.get("code") or "", target_var.get("name") or "")))
                    for opt in pv.get("price_col_options") or []:
                        if any(t in var_toks and len(t) >= 3
                               for t in _norm_tokens(opt.get("name") or "")):
                            pi = int(opt["index"])
                            break

                # Particionar productos por menu_type para evitar que Desayunos pise Comidas (y viceversa).
                by_menu: dict[str, list[dict]] = {}
                for prod in var_products.values():
                    by_menu.setdefault(_lookup_norm(prod.get("menu_type") or "general"), []).append(prod)
                all_prods = list(var_products.values())

                sheet_matched = 0
                rows = [tuple(r) for r in wb[sh].iter_rows(values_only=True)]
                hdr_idx = pv["header_row"] - 1
                for excel_row, row in enumerate(rows[hdr_idx + 1:], start=hdr_idx + 2):
                    name = _clean(row[ni]) if ni < len(row) else ""
                    raw_price = row[pi] if pi < len(row) else None
                    price = _price_value(raw_price)
                    # Precio <= 0 = encabezado de seccion (JUGOS, SOPAS, ...),
                    # no un platillo sin match.
                    if not name or price is None or price <= 0:
                        if not name:
                            reason = "sin nombre"
                        elif price is None:
                            reason = "precio vacío o no reconocido"
                        else:
                            reason = "precio cero o negativo"
                        report["skipped"] += 1
                        report["skipped_details"].append({
                            "row": excel_row, "raw_name": name,
                            "raw_price": _clean(raw_price), "reason": reason,
                            "sheet": sh})
                        continue
                    pkg_price = None
                    if pki is not None and pki < len(row):
                        pkg_price = _price_value(row[pki])
                    family_text = _clean(row[fi]) if fi is not None and fi < len(row) else ""
                    row_menu = menu_type or _resolve_excel_row_menu(xlsx_path, sh, family_text)
                    row_menu_norm = _lookup_norm(row_menu)
                    report["menu_counts"][row_menu] = report["menu_counts"].get(row_menu, 0) + 1

                    # 1. Buscar primero estrictamente dentro del menú correspondiente
                    eff_prices = var_prices
                    eff_var_code = target_var["code"]
                    if row_menu_norm and row_menu_norm != "general":
                        if by_menu.get(row_menu_norm):
                            pool = by_menu[row_menu_norm]
                        else:
                            fb_pool, fb_prices, fb_vcode = _non_branch_menu_fallback(
                                row_menu_norm, target_vid
                            )
                            if fb_pool:
                                pool = fb_pool
                                eff_prices = fb_prices
                                eff_var_code = fb_vcode or eff_var_code
                            else:
                                pool = all_prods
                    else:
                        pool = all_prods
                    candidates = []
                    for prod in pool:
                        sim = _excel_match_score(name, prod, family_text, row_menu_norm)
                        if sim >= _MATCH_THRESHOLD:
                            candidates.append((sim, prod))
                    # Solo caer a bebidas (nunca cruzar desayunos <-> comidas) si no hubo match en su menú
                    if not candidates and row_menu_norm not in ("", "general", "bebidas"):
                        beb_pool = by_menu.get("bebidas")
                        beb_prices = var_prices
                        beb_vcode = target_var["code"]
                        if not beb_pool:
                            beb_pool, fb_p, fb_vc = _non_branch_menu_fallback("bebidas", target_vid)
                            if beb_pool:
                                beb_prices = fb_p
                                beb_vcode = fb_vc or beb_vcode
                        if beb_pool:
                            for prod in beb_pool:
                                sim = _excel_match_score(name, prod, family_text, "bebidas")
                                if sim >= _MATCH_THRESHOLD:
                                    candidates.append((sim, prod))
                            if candidates:
                                row_menu = "bebidas"
                                row_menu_norm = "bebidas"
                                eff_prices = beb_prices
                                eff_var_code = beb_vcode
                    elif not candidates and pool is not all_prods and row_menu_norm == "general":
                        for prod in all_prods:
                            sim = _excel_match_score(name, prod, family_text, row_menu_norm)
                            if sim >= _MATCH_THRESHOLD:
                                candidates.append((sim, prod))

                    if not candidates:
                        best_sim = 0.0
                        for prod in pool:
                            s = _excel_match_score(name, prod, family_text, row_menu_norm)
                            if s > best_sim:
                                best_sim = s
                        report["unmatched"].append({
                            "excel_row": excel_row, "excel_name": name,
                            "price": _price_str(price), "similarity": round(best_sim, 4),
                            "sheet": sh, "menu_type": row_menu,
                            "variant": eff_var_code})
                        continue

                    max_sim = max(s for s, _ in candidates)
                    near = [(s, p) for s, p in candidates if s >= max_sim - 0.10]

                    def _cand_rank(item):
                        sim, prod = item
                        prs = eff_prices.get(prod["id"], [])
                        primary = next(
                            (pr for pr in prs if pr["price_label"] in ("default", "individual")),
                            prs[0] if prs else None,
                        )
                        old_p = (primary["final_price"] or primary["current_price"]) if primary else None
                        pfit = _price_fit(price, old_p)
                        unclaimed = 1.0 if (primary and primary["price_id"] not in claimed_price_ids) else 0.0
                        same_m = 1.0 if (row_menu_norm and _lookup_norm(prod.get("menu_type")) == row_menu_norm) else 0.0
                        return (same_m, round(sim + 0.15 * pfit + 0.04 * unclaimed, 6), pfit, sim)

                    best_sim, best = max(near, key=_cand_rank)
                    report["matched"] += 1
                    sheet_matched += 1
                    matched_products.setdefault(target_vid, set()).add(int(best["id"]))
                    targets = []
                    for pr in eff_prices.get(best["id"], []):
                        if pr["price_label"] in ("default", "individual"):
                            targets.append((pr, price))
                        elif pr["price_label"] == "paquete" and pkg_price is not None:
                            old_pkg = _price_value(pr["final_price"] or pr["current_price"])
                            is_supplement = (
                                best["id"] in supplement_products
                                or (old_pkg is not None and price is not None
                                    and old_pkg < price and pkg_price > price
                                    and old_pkg <= Decimal("0.65") * price)
                            )
                            new_pkg = pkg_price
                            if is_supplement and price is not None and pkg_price > price:
                                new_pkg = pkg_price - price
                            targets.append((pr, new_pkg))
                    if not targets:
                        continue
                    if len(targets) > 1:
                        report["dual_prices"] += 1
                    for pr, new_price in targets:
                        raw_excel = new_price
                        if raw_excel is not None and raw_excel > 0:
                            if rounding_rule and rounding_rule != "none":
                                new_price = round_price(raw_excel, rounding_rule)
                            elif rounding_rule is None and whole_peso_catalog \
                                    and raw_excel != int(raw_excel):
                                new_price = round_price(
                                    raw_excel, "psychological_mvc")
                        old = _price_value(pr["final_price"] or pr["current_price"])
                        pfit = _price_fit(new_price, old)
                        risky = _suspicious_price_reason(old, new_price)
                        if risky:
                            report["suspicious_prices"].append({
                                "excel_row": excel_row, "excel_name": name,
                                "catalog_name": best["display_name"],
                                "variant": eff_var_code,
                                "price_label": pr["price_label"],
                                "old_price": _price_str(old),
                                "new_price": _price_str(new_price),
                                "reason": risky})
                            report["warnings"].append(
                                "Fila %d: '%s' pasaría de %s a %s (%s). "
                                "Revisa el Excel antes de imprimir." % (
                                    excel_row, name, _price_str(old),
                                    _price_str(new_price), risky))
                        entry = {
                            "excel_row": excel_row, "excel_name": name,
                            "catalog_name": best["display_name"],
                            "product_id": best["id"], "price_id": pr["price_id"],
                            "variant": eff_var_code,
                            "price_label": pr["price_label"],
                            "old_price": _price_str(old), "new_price": _price_str(new_price),
                            "raw_excel_price": str(raw_excel),
                            "similarity": round(best_sim, 4), "sheet": sh,
                            "menu_type": row_menu,
                            "_pfit": pfit,
                        }
                        pid_key = pr["price_id"]
                        claimed_price_ids.add(pid_key)
                        prev_entry = best_for_price.get(pid_key)
                        if prev_entry is not None:
                            prev_q = (prev_entry["_pfit"], prev_entry["similarity"])
                            cur_q = (pfit, best_sim)
                            if cur_q > prev_q:
                                report["collisions"].append({
                                    "price_id": pid_key,
                                    "catalog_name": entry["catalog_name"],
                                    "variant": entry["variant"],
                                    "sheet": sh,
                                    "applied_row": entry["excel_row"],
                                    "applied_name": entry["excel_name"],
                                    "applied_price": entry["new_price"],
                                    "skipped_row": prev_entry["excel_row"],
                                    "skipped_name": prev_entry["excel_name"],
                                    "skipped_price": prev_entry["new_price"],
                                })
                                best_for_price[pid_key] = entry
                            else:
                                report["collisions"].append({
                                    "price_id": pid_key,
                                    "catalog_name": prev_entry["catalog_name"],
                                    "variant": prev_entry["variant"],
                                    "sheet": sh,
                                    "applied_row": prev_entry["excel_row"],
                                    "applied_name": prev_entry["excel_name"],
                                    "applied_price": prev_entry["new_price"],
                                    "skipped_row": entry["excel_row"],
                                    "skipped_name": entry["excel_name"],
                                    "skipped_price": entry["new_price"],
                                })
                        else:
                            best_for_price[pid_key] = entry

                report["sheet_routing"].append({
                    "sheet": sh,
                    "variant": target_var["code"],
                    "menu_hint": _infer_menu_from_text(sh) or _infer_menu_from_text(os.path.basename(str(xlsx_path or ""))) or "general",
                    "matched": sheet_matched,
                })
        finally:
            wb.close()

        # Productos activos de cada carta destino que el Excel no menciono.
        seen_targets = set()
        for vid in target_vids:
            if vid in seen_targets:
                continue
            seen_targets.add(vid)
            matched_ids = matched_products.get(vid) or set()
            v_code = (variant_by_id.get(vid) or {}).get("code") or ""
            for pid, prod in (products_by_variant.get(vid) or {}).items():
                if pid in matched_ids:
                    continue
                prs = (price_rows_by_variant.get(vid) or {}).get(pid) or []
                first = prs[0] if prs else {}
                report["missing_products"].append({
                    "product_id": pid,
                    "catalog_name": prod.get("display_name"),
                    "variant": v_code,
                    "menu_type": prod.get("menu_type"),
                    "section": prod.get("section"),
                    "price": _price_str(first.get("final_price")
                                        or first.get("current_price")),
                })

        changes = []
        for entry in best_for_price.values():
            entry.pop("_pfit", None)
            old = _price_value(entry["old_price"])
            new = _price_value(entry["new_price"])
            if old is None or new is None or abs(new - old) >= Decimal("0.005"):
                report["changed"].append(entry)
                changes.append(entry)
            else:
                report["unchanged"].append(entry)

        changed_by_sheet: dict[str, int] = {}
        for entry in report["changed"]:
            changed_by_sheet[entry["sheet"]] = \
                changed_by_sheet.get(entry["sheet"], 0) + 1
        report["applied_sheets"] = [
            {"sheet": routing["sheet"], "variant": routing["variant"],
             "menu": routing["menu_hint"], "matched": routing["matched"],
             "changed": changed_by_sheet.get(routing["sheet"], 0)}
            for routing in report["sheet_routing"]
        ]

        if changes and not dry_run:
            conn = repo.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                batch_id = repo.create_batch(
                    "universal_excel_import", "Importación Excel universal",
                    {"file": os.path.basename(str(xlsx_path)), "brand": brand_code,
                     "category": category_code, "sheets": report["sheets"],
                     "sheet_routing": report["sheet_routing"]})
                for c in changes:
                    before = conn.execute("SELECT * FROM product_prices WHERE id=?",
                                          (c["price_id"],)).fetchone()
                    before = dict(before) if before else None
                    repo.update_price(c["price_id"], current_price=c["new_price"],
                                      raw_excel_price=c["raw_excel_price"],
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
    seen = set()
    for item in report["unmatched"]:
        nm = _clean(item.get("excel_name"))
        if nm and nm not in seen:
            seen.add(nm)
            report["unmatched_names"].append(nm)
            if len(report["unmatched_names"]) >= 50:
                break
    return report
