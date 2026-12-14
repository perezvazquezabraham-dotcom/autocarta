"""Puerta de determinismo de AutoCarta.

Verifica que la entrega (TIFF editables + PDFs) sea identica al maestro salvo
por los precios editados, que el paquete portable no contenga rutas de la
maquina, PyInstaller ni puertos, y que el repo cumpla las reglas de AGENTS.md.

Uso:
    python autocarta/scripts/check_determinism.py --scope all
    python autocarta/scripts/check_determinism.py --scope delivery --json
    python autocarta/scripts/check_determinism.py --scope portable
    python autocarta/scripts/check_determinism.py --scope codebase --skip-pytest

Codigo de salida: 0 si todo el alcance pasa, 1 si cualquier chequeo falla.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import marshal
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sqlite3
import subprocess
import sys
from types import CodeType
import zipfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
PROJECT = os.path.abspath(os.path.join(ROOT, ".."))
BASELINE = os.path.join(ROOT, "_baseline_snapshot.json")
DELIVERIES_DIR = os.path.join(PROJECT, "02_CARTAS", "03_ENTREGAS")
DEFAULT_DELIVERY = os.path.join(
    DELIVERIES_DIR, "Entrega_MVC_2027_v1.6.0_2026-11-24")
if not os.path.isdir(DEFAULT_DELIVERY):
    _delivery_candidates = sorted(
        p for p in glob.glob(os.path.join(DELIVERIES_DIR, "Entrega_MVC_*"))
        if os.path.isdir(p))
    DEFAULT_DELIVERY = _delivery_candidates[-1] if _delivery_candidates else DEFAULT_DELIVERY
DEFAULT_PORTABLE = os.path.join(PROJECT, "01_AUTOCARTA_APP")
CACHE = os.path.join(ROOT, "out", "phase5", "inspect_cache")

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np
from PIL import Image

from autocarta import doctor
from autocarta.exporter import post_validator as PV
from autocarta.inspector.tiff_psd_inspector import inspect_file

Image.MAX_IMAGE_PIXELS = None

DRIVE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]|(?<!\\)\\\\[A-Za-z0-9._-]+\\[A-Za-z0-9._ -]+|(?<![A-Za-z0-9])/(?:Users|home)/")
_OS_DEFAULT_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9])C:[\\/](?:Windows(?:[\\/][A-Za-z0-9_.\-\\/]*)?|Program Files(?: \(x86\))?(?:[\\/][A-Za-z0-9_.\-\\/]*)?|ProgramData(?:[\\/][A-Za-z0-9_.\-\\/]*)?)",
    re.IGNORECASE,
)
_SKIP_PORTABLE_TOP_DIRS = frozenset({"runtime", "logs", "_respaldos", "backups"})
LEGACY_GROUPS = {"viejo", "antiguos", "antiguo", "old", "baja"}
PAGE_ROOT_RE = re.compile(r"^pag\s*\d+", re.IGNORECASE)
EDITABLE_RE = re.compile(r"_(puebla|teziutlan)_editable\.tif$", re.IGNORECASE)
# PDFs administrativos (notas, hoja de entrega): no son cartas impresas y solo
# se excluyen del juicio CMYK si no traen imagenes (ver _pdf_is_text_only).
ADMIN_PDF_RE = re.compile(
    r"^(?:casos_especiales_y_notas|hoja_de_entrega|notas_de_entrega|resumen_de_entrega)",
    re.IGNORECASE)


# --------------------------------------------------------------------------- #
# Helpers                                                                      #
# --------------------------------------------------------------------------- #

def _result(name, failures, details=None):
    return {"check": name, "ok": not failures,
            "failures": list(failures), "details": list(details or [])}


def _norm_bbox(bbox):
    if isinstance(bbox, dict):
        return (int(bbox["top"]), int(bbox["left"]),
                int(bbox["bottom"]), int(bbox["right"]))
    if len(bbox) == 4:
        return tuple(int(v) for v in bbox)
    raise ValueError("bbox invalido: %r" % (bbox,))


def _bbox_center(bbox):
    t, l, b, r = _norm_bbox(bbox)
    return ((l + r) / 2.0, (t + b) / 2.0)


def _layer_parent(path):
    return path.rsplit(" / ", 1)[0] if " / " in path else ""


def _is_legacy(path, group=False):
    parts = path.split(" / ")
    ancestors = parts if group else parts[:-1]
    return any(p.strip().lower() in LEGACY_GROUPS for p in ancestors)


def _is_page_root(path):
    return bool(PAGE_ROOT_RE.match((path or "").strip()))


# --------------------------------------------------------------------------- #
# 1) originals_intact                                                          #
# --------------------------------------------------------------------------- #

def check_originals_intact(baseline=BASELINE, **_):
    res = PV._check_originals(baseline)
    failures = []
    for p in res["changed"]:
        failures.append(
            "MASTER ALTERADO: %s (tamano/mtime distinto de _baseline_snapshot.json). "
            "Restaura el maestro desde respaldo; AutoCarta nunca debe escribir en %s." % (p, p))
    for p in res["missing"]:
        failures.append(
            "MASTER FALTANTE: %s (registrado en _baseline_snapshot.json). "
            "Vuelve a colocar el archivo original en su ruta." % p)
    return _result("originals_intact", failures,
                   ["%d originales verificados (8 .tif + 1 .xlsx)" % res["files_checked"]])


# --------------------------------------------------------------------------- #
# 2) visibility_parity                                                         #
# --------------------------------------------------------------------------- #

def _bbox_overlap(a, b):
    at, al, ab, ar = _norm_bbox(a)
    bt, bl, bb, br = _norm_bbox(b)
    iw = max(0, min(ar, br) - max(al, bl))
    ih = max(0, min(ab, bb) - max(at, bt))
    inter = iw * ih
    area = max(1, (ar - al) * (ab - at))
    return inter / float(area)


def _match_layer(old, by_parent):
    parent = _layer_parent(old["path"])
    candidates = by_parent.get(parent) or []
    oc = _bbox_center(old["bbox"])
    best, best_d = None, 1e18
    for cand in candidates:
        cc = _bbox_center(cand["bbox"])
        d = max(abs(cc[0] - oc[0]), abs(cc[1] - oc[1]))
        if d < best_d:
            best, best_d = cand, d
    if best is not None and best_d <= 40:
        return best
    for cand in candidates:
        if _bbox_overlap(old["bbox"], cand["bbox"]) >= 0.5:
            return cand
    return None


def compare_layer_visibility(master, editable):
    """Compara bits `visible` crudos maestro vs editable (sin DOM de Photoshop)."""
    failures, flips = [], []
    ed_layers = [l for l in editable.get("layers", [])
                 if not _is_legacy(l.get("path") or "")]
    by_parent = {}
    for layer in ed_layers:
        by_parent.setdefault(_layer_parent(layer.get("path") or ""), []).append(layer)

    checked = 0
    for old in master.get("layers", []):
        if not old.get("text"):
            continue
        if _is_legacy(old.get("path") or ""):
            continue
        checked += 1
        new = _match_layer(old, by_parent)
        ov, nv = bool(old.get("visible")), bool(new.get("visible")) if new else False
        if new is None:
            if ov:
                flips.append({"kind": "disappeared", "path": old["path"],
                              "master_visible": True, "editable_visible": False,
                              "bbox": old["bbox"]})
                failures.append(
                    "VISIBILIDAD %s: capa '%s' desaparecio (True->False, no existe en el editable). "
                    "Causa tipica: doc.activeLayer activo una capa oculta o el exportador omitio la capa. "
                    "Arreglo: copia el bit visible real del maestro y fuerza layer.visible=true sin activar capas ocultas."
                    % (editable.get("filename", "editable"), old["path"]))
        elif ov and not nv:
            flips.append({"kind": "disappeared", "path": old["path"],
                          "master_visible": True, "editable_visible": False,
                          "bbox": old["bbox"]})
            failures.append(
                "VISIBILIDAD %s: capa '%s' flipo True->False (visible en el maestro, oculta en el editable). "
                "Causa tipica: subgrupo ancestro quedo oculto o el DOM devolvio visible=false con el grupo 'Pag X' oculto. "
                "Arreglo: pasa el visible real de tiff_psd_inspector al job y restaura el bit tal cual."
                % (editable.get("filename", "editable"), old["path"]))
        elif (not ov) and nv:
            flips.append({"kind": "ghost", "path": old["path"],
                          "master_visible": False, "editable_visible": True,
                          "bbox": old["bbox"]})
            failures.append(
                "VISIBILIDAD %s: capa oculta '%s' flipo False->True (capa fantasma / solapamiento). "
                "Causa tipica: doc.activeLayer volvio visible una capa oculta. "
                "Arreglo: nunca actives una capa oculta; aplica el bit visible del maestro al terminar."
                % (editable.get("filename", "editable"), old["path"]))

    ed_groups = {g["path"]: g for g in editable.get("groups", [])}
    for old in master.get("groups", []):
        path = old.get("path") or ""
        if old.get("kind") == "root" or _is_legacy(path, group=True) or not _is_page_root(path):
            continue
        if " / " not in path:
            continue
        new = ed_groups.get(path)
        if new is None:
            continue
        if bool(old.get("visible")) != bool(new.get("visible")):
            failures.append(
                "VISIBILIDAD %s: subgrupo '%s' flipo %s->%s dentro de una pagina. "
                "Arreglo: conserva la visibilidad de cada subgrupo no-legacy."
                % (editable.get("filename", "editable"), path,
                   bool(old.get("visible")), bool(new.get("visible"))))
    return {"ok": not failures, "failures": failures, "flips": flips,
            "layers_checked": checked}


def _load_master_index(delivery_dir=None):
    masters = {}
    for path in glob.glob(os.path.join(CACHE, "tid*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        stem = os.path.splitext(data.get("filename") or "")[0]
        if stem:
            masters[stem] = data
    for path in _baseline_paths():
        stem = os.path.splitext(os.path.basename(path))[0]
        if stem not in masters:
            masters[stem] = inspect_file(path)
    return masters


def _baseline_paths():
    try:
        with open(BASELINE, encoding="utf-8") as f:
            paths = [p for p in json.load(f) if p.lower().endswith((".tif", ".tiff"))]
        return [p if os.path.isabs(p) else os.path.join(PROJECT, p) for p in paths]
    except Exception:
        return []


def _iter_editables(delivery_dir):
    found = []
    for base, _dirs, files in os.walk(delivery_dir):
        for name in files:
            if EDITABLE_RE.search(name):
                found.append(os.path.join(base, name))
    return sorted(found)


def _inspect_cached(path):
    cache_dir = os.path.join(CACHE, "editables")
    os.makedirs(cache_dir, exist_ok=True)
    st = os.stat(path)
    key = hashlib.sha1(os.path.abspath(path).encode("utf-8")).hexdigest()[:16]
    cache_path = os.path.join(cache_dir, "edit_%s.json" % key)
    if os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as f:
                cached = json.load(f)
            if cached.get("size") == st.st_size and cached.get("mtime_ns") == st.st_mtime_ns:
                return cached["data"]
        except Exception:
            pass
    data = inspect_file(path)
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump({"size": st.st_size, "mtime_ns": st.st_mtime_ns, "data": data},
                  f, ensure_ascii=False)
    return data


def _master_for(editable_path, masters):
    name = os.path.basename(editable_path)
    stem = EDITABLE_RE.sub("", name)
    return stem, masters.get(stem)


def check_visibility_parity(delivery_dir=DEFAULT_DELIVERY, **_):
    failures = []
    flips_by_file = {}
    masters = _load_master_index(delivery_dir)
    editables = _iter_editables(delivery_dir)
    if not editables:
        failures.append("VISIBILIDAD: no hay archivos *_EDITABLE.tif en %s." % delivery_dir)
        return _result("visibility_parity", failures), {}

    for tif in editables:
        stem, master = _master_for(tif, masters)
        if master is None:
            failures.append(
                "VISIBILIDAD: no existe maestro/cache para '%s' (buscado '%s.tif'). "
                "Regenera out/phase5/inspect_cache o restaura el maestro." % (tif, stem))
            continue
        try:
            editable = _inspect_cached(tif)
        except Exception as exc:
            failures.append("VISIBILIDAD: no se pudo inspeccionar %s: %r" % (tif, exc))
            continue
        cmp = compare_layer_visibility(master, editable)
        failures.extend(cmp["failures"])
        flips_by_file[tif] = {"master": master, "editable": editable, "flips": cmp["flips"]}
    return _result("visibility_parity", failures,
                   ["%d editables comparados contra sus maestros" % len(editables)]), flips_by_file


# --------------------------------------------------------------------------- #
# 3) typography_and_cmyk                                                       #
# --------------------------------------------------------------------------- #

def _dir_pdfs(delivery_dir):
    found = []
    for base, _dirs, files in os.walk(delivery_dir):
        for name in files:
            if name.lower().endswith(".pdf"):
                found.append(os.path.join(base, name))
    return sorted(found)


def _pdf_is_text_only(path):
    """True solo si ninguna pagina trae XObject de imagen.

    Una carta impresa siempre sale de TIFF planos, asi que un PDF con imagenes
    jamas se exime; una nota de texto no es una carta y no se juzga CMYK.
    Ante cualquier duda se devuelve False (se valida con rigor total).
    """
    try:
        import fitz
        with fitz.open(path) as doc:
            for page in doc:
                kind, value = doc.xref_get_key(page.xref, "Resources/XObject")
                if kind != "null" and str(value).strip() not in ("", "<<>>"):
                    return False
    except Exception:
        return False
    return True


def check_typography_and_cmyk(delivery_dir=DEFAULT_DELIVERY, **_):
    failures = []
    pdfs = _dir_pdfs(delivery_dir)
    if not pdfs:
        failures.append("CMYK: no hay PDFs en %s." % delivery_dir)
    checked_pdf = 0
    admin_pdfs = []
    for pdf in pdfs:
        if (ADMIN_PDF_RE.search(os.path.splitext(os.path.basename(pdf))[0])
                and _pdf_is_text_only(pdf)):
            admin_pdfs.append(os.path.basename(pdf))
            continue
        folder = os.path.dirname(pdf)
        jpgs = glob.glob(os.path.join(folder, "JPG_Revision", "Pag_*.jpg"))
        expected_pages = len(jpgs) if jpgs else None
        width = height = None
        editables = [p for p in glob.glob(os.path.join(folder, "*.tif"))
                     if EDITABLE_RE.search(os.path.basename(p))]
        if editables:
            try:
                with Image.open(editables[0]) as im:
                    width, height = im.size
            except Exception:
                pass
        if expected_pages is None:
            try:
                from pypdf import PdfReader
                expected_pages = len(PdfReader(pdf).pages)
            except Exception:
                expected_pages = 1
        res = PV.validate_pdf_cmyk(pdf, expected_pages, 300.0, width, height,
                                   expected_icc_contains="FOGRA39")
        checked_pdf += 1
        for err in res.get("errors", []):
            failures.append(
                "PDF %s: %s. Arreglo: reconstruye el PDF desde TIFF planos CMYK a 300 DPI "
                "con Coated FOGRA39 (/ICCBased /N 4, 0 imagenes RGB)." % (pdf, err))

    masters = _load_master_index(delivery_dir)
    checked_tif = 0
    for tif in _iter_editables(delivery_dir):
        _stem, master = _master_for(tif, masters)
        if master is None:
            continue
        editable = _inspect_cached(tif)
        master_layers = [l for l in master.get("layers", []) if l.get("text")]
        by_parent = {}
        for layer in [l for l in editable.get("layers", []) if l.get("text")]:
            by_parent.setdefault(_layer_parent(layer.get("path") or ""), []).append(layer)
        checked_tif += 1
        for old in master_layers:
            if _is_legacy(old.get("path") or ""):
                continue
            new = _match_layer(old, by_parent)
            if new is None:
                continue
            new_fonts = _run_fonts(new)
            if "MyriadPro-Regular" not in new_fonts:
                continue
            if "MyriadPro-Regular" in _run_fonts(old):
                continue
            failures.append(
                "TIPOGRAFIA %s: la capa '%s' cayo a MyriadPro-Regular (el maestro usa %s). "
                "Arreglo: resuelve la fuente PostScript original (p.ej. Futura-75Bold) antes de guardar."
                % (tif, old["path"], sorted(_run_fonts(old)) or "otra fuente"))
    details = ["%d PDFs CMYK/FOGRA39, %d TIFF sin caidas nuevas a Myriad"
               % (checked_pdf, checked_tif)]
    if admin_pdfs:
        details.append("%d PDFs administrativos sin imagenes (no son carta imprimible, "
                       "no se juzgan CMYK): %s"
                       % (len(admin_pdfs), ", ".join(admin_pdfs)))
    return _result("typography_and_cmyk", failures, details)


def _run_fonts(layer):
    engine = (layer.get("text") or {}).get("engine") or {}
    return {r.get("font_name") for r in engine.get("style_runs") or [] if r.get("font_name")}


# --------------------------------------------------------------------------- #
# 4) visual_parity_check                                                       #
# --------------------------------------------------------------------------- #

def _as_gray(arr):
    a = np.asarray(arr)
    if a.ndim == 3:
        if a.shape[2] == 4:
            return a.max(axis=2).astype(np.float32)
        return a.mean(axis=2).astype(np.float32)
    return a.astype(np.float32)


def _bbox_slice(shape, bbox):
    h, w = shape[:2]
    t, l, b, r = _norm_bbox(bbox)
    return max(0, t), max(0, l), min(h, b), min(w, r)


def _ink_ratio(patch):
    if patch.size == 0:
        return 0.0
    med = float(np.median(patch))
    return float((np.abs(patch - med) > 25).mean())


def _ink_at(gray, bbox):
    t, l, b, r = _bbox_slice(gray.shape, bbox)
    return _ink_ratio(gray[t:b, l:r])


def check_page_visual_parity(orig_cmyk, flat_cmyk, visible_slot_bboxes,
                             edited_layer_bboxes, shadow_margin=40, exact=True):
    """Delegado a la implementacion unica de ``post_validator``.

    ``exact=True`` (default) es el modo estricto sin perdida; quien compare
    contra un JPG con compresion con perdida debe pasar ``exact=False``.
    """
    return PV.validate_page_visual_parity(
        orig_cmyk, flat_cmyk, visible_slot_bboxes, edited_layer_bboxes,
        shadow_margin=shadow_margin, exact=exact)


def _load_lum(path, page_index=None):
    with Image.open(path) as im:
        if page_index is not None and hasattr(im, "seek"):
            im.seek(max(0, int(page_index) - 1))
        im.load()
        if im.mode == "CMYK":
            return np.asarray(im.convert("L")).astype(np.int16)
        return np.asarray(im.convert("L")).astype(np.int16)


def _diff_frac(a, b, bbox, threshold=40):
    if a.shape != b.shape:
        return -1.0
    t, l, bb, r = _bbox_slice(a.shape, bbox)
    ca, cb = a[t:bb, l:r], b[t:bb, l:r]
    if ca.size == 0:
        return 0.0
    return float((np.abs(ca - cb) > threshold).mean())


def _manifest_index(delivery_dir=None):
    index = {}
    for path in glob.glob(os.path.join(ROOT, "out", "phase5", "compiled_all", "*", "manifest.json")):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        name = ((data.get("template") or {}).get("name") or "")
        if name:
            index[name] = (data, os.path.dirname(path))
    return index


def _layer_text(layer):
    text = layer.get("text")
    if isinstance(text, dict):
        return str(text.get("text") or "")
    return str(text or "")


def _page_for_layer(layer):
    return (layer.get("path") or "").split(" / ")[0]


def _edited_bboxes_by_page(info):
    master = info.get("master") or {}
    editable = info.get("editable") or {}
    by_parent = {}
    for layer in editable.get("layers", []):
        by_parent.setdefault(_layer_parent(layer.get("path") or ""), []).append(layer)
    edited = {}
    for old in master.get("layers", []):
        if not old.get("text") or not old.get("bbox"):
            continue
        new = _match_layer(old, by_parent)
        if new is None or _layer_text(old) != _layer_text(new):
            bbox = old["bbox"]
            new_bbox = (new or {}).get("bbox")
            if new_bbox and isinstance(bbox, dict):
                # Caja expandida sin encoger (regla del dueño): la máscara de
                # paridad debe cubrir también el ancho nuevo de la capa.
                bbox = {
                    "top": min(bbox.get("top") or 0, new_bbox.get("top") or 0),
                    "left": min(bbox.get("left") or 0, new_bbox.get("left") or 0),
                    "bottom": max(bbox.get("bottom") or 0, new_bbox.get("bottom") or 0),
                    "right": max(bbox.get("right") or 0, new_bbox.get("right") or 0),
                }
            edited.setdefault(_page_for_layer(old), []).append(bbox)
    for flip in info.get("flips") or []:
        if flip.get("bbox"):
            edited.setdefault(_page_for_layer(flip), []).append(flip["bbox"])
    return edited


def check_visual_parity_delivery(delivery_dir=DEFAULT_DELIVERY, flips_by_file=None, **_):
    """Compara cada render de revisión con su maestro y el fondo compilado."""
    failures, details = [], []
    if flips_by_file is None:
        _r, flips_by_file = check_visibility_parity(delivery_dir=delivery_dir)
    manifests = _manifest_index(delivery_dir)
    legacy = 0
    for tif, info in flips_by_file.items():
        flips = info.get("flips") or []
        master = info.get("master") or {}
        master_name = master.get("filename") or ""
        folder = os.path.dirname(tif)
        if not os.path.isdir(os.path.join(folder, "JPG_Revision")):
            # Entrega histórica previa al render de revisión (el formato
            # JPG_Revision no existía en v1.6.0): no hay píxeles que comparar,
            # así que se reporta el alcance real en vez de inventar 62 fallos.
            legacy += 1
            details.append(
                "PARIDAD VISUAL %s: entrega histórica sin JPG_Revision; %d precios "
                "verificados por visibilidad y 0 páginas comparadas en píxeles."
                % (os.path.basename(tif), len(flips)))
            continue
        entry = manifests.get(master_name)
        if entry is None:
            failures.append(
                "PARIDAD VISUAL %s: no existe manifest compilado para '%s' en out/phase5/compiled_all. "
                "Recompila los fondos desde AutoCarta." % (tif, master_name))
            continue
        manifest, man_dir = entry
        pages = manifest.get("pages") or []
        if not pages:
            failures.append("PARIDAD VISUAL %s: el manifest no tiene paginas." % tif)
            continue
        edited_by_page = _edited_bboxes_by_page(info)
        for idx, page in enumerate(pages, 1):
            page_name = page.get("name") or ("Pag %d" % idx)
            page_flips = [item for item in flips if _page_for_layer(item) == page_name]
            flat_path = os.path.join(folder, "JPG_Revision", "Pag_%02d.jpg" % idx)
            bg_path = os.path.join(man_dir, page.get("background") or "")
            if not all(os.path.exists(p) for p in (flat_path, bg_path)):
                failures.append(
                    "PARIDAD VISUAL %s pag %s: faltan artefactos (%s, %s)."
                    % (tif, page_name, flat_path, bg_path))
                continue
            try:
                flat, bg = _load_lum(flat_path), _load_lum(bg_path)
            except Exception as exc:
                failures.append("PARIDAD VISUAL %s pag %s: no se pudo leer (%r)."
                                % (tif, page_name, exc))
                continue
            if flat.shape != bg.shape:
                failures.append(
                    "PARIDAD VISUAL %s pag %s: el JPG y el fondo compilado tienen dimensiones distintas. "
                    "Arreglo: regenera los JPG de revision desde el mismo render del fondo."
                    % (tif, page_name))
            for flip in page_flips:
                frac = _diff_frac(flat, bg, flip["bbox"])
                if frac < 0:
                    continue
                if flip["kind"] == "disappeared" and frac < 0.01:
                    failures.append(
                        "PARIDAD VISUAL %s pag %s: el precio '%s' se perdio en el render "
                        "(sin tinta en el JPG frente al fondo compilado). Arreglo: restaura layer.visible=true."
                        % (tif, page_name, flip["path"]))
                elif flip["kind"] == "ghost" and frac > 0.05:
                    failures.append(
                        "PARIDAD VISUAL %s pag %s: la capa oculta '%s' se renderizo (fantasma, %.0f%% de pixeles distintos al fondo). "
                        "Arreglo: conserva layer.visible=false del maestro."
                        % (tif, page_name, flip["path"], frac * 100))
                else:
                    details.append("%s %s: '%s' confirmado en pixeles (%.4f)"
                                   % (os.path.basename(tif), page_name, flip["path"], frac))
            master_path = master.get("file")
            if not master_path or not os.path.isfile(master_path):
                failures.append("PARIDAD VISUAL %s pag %s: maestro no disponible para comparar la pagina."
                                % (tif, page_name))
                continue
            try:
                original = _load_lum(master_path, page_index=idx)
                visible_slots = [
                    layer.get("bbox") for layer in master.get("layers", [])
                    if layer.get("text") and layer.get("visible")
                    and _page_for_layer(layer) == page_name and layer.get("bbox")]
                # ``flat`` es el JPG de revision (con perdida) contra el
                # maestro sin perdida: exact=False a proposito, sin tocar
                # el default exacto estricto de post_validator.
                parity = check_page_visual_parity(
                    original, flat, visible_slot_bboxes=visible_slots,
                    edited_layer_bboxes=edited_by_page.get(page_name) or [],
                    exact=False)
                failures.extend("PARIDAD VISUAL %s pag %s: %s"
                                % (tif, page_name, problem)
                                for problem in parity["failures"])
                details.extend("%s pag %s: %s"
                               % (os.path.basename(tif), page_name, detail)
                               for detail in parity.get("details", []))
            except Exception as exc:
                failures.append("PARIDAD VISUAL %s pag %s: comparacion de pagina no disponible (%r)."
                                % (tif, page_name, exc))
    if legacy:
        details.append("%d archivos en alcance legado (sin JPG_Revision): visibilidad y "
                       "tipografia verificadas, pixeles no comparables en ese formato." % legacy)
    return _result("visual_parity_check", failures, details)


# --------------------------------------------------------------------------- #
# 5) portable_no_local_paths                                                   #
# --------------------------------------------------------------------------- #

def _walk_strings(obj, prefix=""):
    if isinstance(obj, dict):
        for key, val in obj.items():
            yield from _walk_strings(val, "%s.%s" % (prefix, key) if prefix else str(key))
    elif isinstance(obj, list):
        for i, val in enumerate(obj):
            yield from _walk_strings(val, "%s[%d]" % (prefix, i))
    elif isinstance(obj, str):
        yield prefix, obj


def _sqlite_text_hits(db_path):
    hits = []
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            quoted = '"%s"' % table.replace('"', '""')
            cols = [r[1] for r in conn.execute("PRAGMA table_info(%s)" % quoted)]
            if not cols:
                continue
            rel_idx = cols.index("rel_path") if "rel_path" in cols else None
            for row in conn.execute("SELECT * FROM %s" % quoted):
                for col, val in zip(cols, row):
                    if isinstance(val, str) and DRIVE_PATH_RE.search(val):
                        rel_path = row[rel_idx] if rel_idx is not None else None
                        hits.append((table, col, val, rel_path))
    finally:
        conn.close()
    return hits


_TEXT_SUFFIXES = {
    ".py", ".pyw", ".json", ".txt", ".md", ".cmd", ".bat", ".ps1",
    ".ini", ".cfg", ".xml", ".html", ".htm", ".js", ".css", ".pth",
}


def _read_text_file(path):
    raw = Path(path).read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="ignore")
    return raw.decode("utf-8-sig", errors="ignore")


def _is_text_name(name):
    return Path(name).suffix.lower() in _TEXT_SUFFIXES or Path(name).name.lower() in {
        "manifest", "config", "license", "readme", "version"}


def _code_values(code, include_names=False):
    yield "co_filename", code.co_filename
    for value in code.co_consts:
        if isinstance(value, CodeType):
            yield from _code_values(value, include_names=include_names)
        elif isinstance(value, str):
            yield "constante", value
    if include_names:
        for value in code.co_names:
            yield "nombre", value


def _has_local_machine_path(value, allow_os_defaults=False):
    if not value:
        return False
    probe = _OS_DEFAULT_PATH_RE.sub("", value) if allow_os_defaults else value
    return bool(DRIVE_PATH_RE.search(probe))


def _pyc_path_hits(name, data):
    try:
        code = marshal.loads(data[16:])
        if not isinstance(code, CodeType):
            raise ValueError("el bytecode no contiene un objeto codigo")
    except Exception as exc:
        return [("ilegible", "%s: %r" % (name, exc))]
    return [(key, value) for key, value in _code_values(code)
            if _has_local_machine_path(value, allow_os_defaults=(key != "co_filename"))]


_PYC_PORT_NAMES = frozenset({
    "socket", "socketserver", "ThreadingHTTPServer", "HTTPServer",
    "serve_forever", "wsgiref", "bottle", "flask", "uvicorn", "PyInstaller",
})
_PYC_CONST_PORT_RE = re.compile(
    r"\b127\.0\.0\.1\b|(?:https?|ws)://localhost\b|\bThreadingHTTPServer\b|"
    r"\bserve_forever\b|\bimport\s+(?:socket|socketserver|http\.server|wsgiref|bottle|flask|uvicorn)\b|"
    r"\bfrom\s+(?:socket|socketserver|http\.server|wsgiref|bottle|flask|uvicorn)\s+import\b"
)


def _walk_code_port_hits(code):
    hits = []
    for name_val in code.co_names:
        if name_val in _PYC_PORT_NAMES:
            hits.append(("nombre", name_val))
    for idx, value in enumerate(code.co_consts):
        if isinstance(value, CodeType):
            hits.extend(_walk_code_port_hits(value))
        elif isinstance(value, str):
            is_docstring = idx == 0 and "\n" in value
            if _PYINSTALLER_RE.search(value) or value.strip() == "PyInstaller":
                hits.append(("constante", value))
            elif not is_docstring and (
                _PYC_CONST_PORT_RE.search(value)
                or value.strip() in {"http.server", "socketserver", "localhost", "127.0.0.1"}
            ):
                hits.append(("constante", value))
    return hits


def _pyc_port_hits(name, data):
    try:
        code = marshal.loads(data[16:])
        if not isinstance(code, CodeType):
            raise ValueError("el bytecode no contiene un objeto codigo")
    except Exception as exc:
        return [("ilegible", "%s: %r" % (name, exc))]
    return _walk_code_port_hits(code)


def _unsafe_zip_entry(name):
    portable = name.replace("\\", "/")
    return (PurePosixPath(portable).is_absolute()
            or PureWindowsPath(name).is_absolute()
            or ".." in portable.split("/")
            or bool(DRIVE_PATH_RE.search(name)))


def check_zip_no_local_paths(zip_path):
    failures, details = [], []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
            if "config.json" not in names:
                failures.append("ZIP PORTABLE: falta config.json.")
            else:
                try:
                    config = json.loads(zf.read("config.json").decode("utf-8-sig"))
                    if not isinstance(config, dict):
                        raise ValueError("config.json debe contener un objeto JSON")
                except Exception as exc:
                    failures.append("ZIP PORTABLE: config.json ilegible (%r)." % exc)
            for info in sorted(zf.infolist(), key=lambda item: item.filename):
                name = info.filename
                rel = name
                if _unsafe_zip_entry(name):
                    failures.append(
                        "ZIP PORTABLE: entrada insegura '%s' (absoluta o con '..')." % rel)
                    continue
                if info.is_dir():
                    continue
                top_dir = name.replace("\\", "/").split("/", 1)[0].lower()
                if top_dir in _SKIP_PORTABLE_TOP_DIRS:
                    continue
                data = zf.read(info)
                if name.lower().endswith(".pyc"):
                    hits = _pyc_path_hits(name, data)
                elif _is_text_name(name):
                    text = data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff"))
                                       else "utf-8-sig", errors="ignore")
                    allow_os = name.lower().endswith((".py", ".pyw", ".txt", ".md"))
                    hits = [("texto", value) for value in text.splitlines()
                            if _has_local_machine_path(value, allow_os_defaults=allow_os)]
                else:
                    hits = []
                for key, value in hits:
                    failures.append(
                        "RUTA LOCAL en ZIP '%s' (%s): %r. Usa rutas relativas al paquete."
                        % (rel, key, value[:160]))
            details.append("ZIP escaneado: %d entradas" % len(zf.infolist()))
    except Exception as exc:
        failures.append("ZIP PORTABLE: no se pudo leer '%s' (%r)." % (zip_path, exc))
    return _result("portable_no_local_paths", failures, details)


def _is_local_install(portable_dir):
    """Instalacion viva del dueno: update_local_app marca VERSION.txt con '(local)'."""
    try:
        version = Path(portable_dir, "VERSION.txt").read_text(encoding="utf-8-sig",
                                                              errors="ignore")
    except OSError:
        return False
    return "(local)" in version.lower()


def check_portable_no_local_paths(portable_dir=DEFAULT_PORTABLE, strict=True, **_):
    """Cero rutas de maquina en el paquete distribuible.

    ``strict=True`` (default, usado por build_portable_psf y los tests) no
    perdona nada. En la instalacion viva del dueno (``strict=False`` +
    VERSION.txt con '(local)') solo se reportan como nota las preferencias
    locales (``last_export_dir``, ``templates.file_path`` con ``rel_path``) y
    el bytecode regenerable de ``__pycache__``; el resto sigue en rojo.
    """
    portable_dir = os.fspath(portable_dir)
    if os.path.isfile(portable_dir) and portable_dir.lower().endswith(".zip"):
        return check_zip_no_local_paths(portable_dir)
    if not os.path.isdir(portable_dir):
        return _result("portable_no_local_paths",
                       ["PAQUETE PORTABLE: no existe la carpeta %s." % portable_dir])
    failures, details = [], []
    local_install = (not strict) and _is_local_install(portable_dir)
    if local_install:
        details.append("instalacion local en uso (VERSION.txt '(local)'): preferencias del "
                       "usuario y bytecode regenerable van como nota; el paquete distribuible "
                       "se valida estricto en staging")

    db_path = os.path.join(portable_dir, "data", "autocarta.sqlite")
    if os.path.exists(db_path):
        try:
            for table, col, val, rel_path in _sqlite_text_hits(db_path):
                if local_install and table.lower() == "templates" and col == "file_path" and rel_path:
                    details.append(
                        "NOTA LOCAL data/autocarta.sqlite tabla '%s' columna '%s': %r "
                        "(la app resuelve la plantilla por rel_path '%s'; el paquete "
                        "distribuible no lleva esta ruta)." % (table, col, val[:160], rel_path))
                    continue
                failures.append(
                    "RUTA LOCAL en data/autocarta.sqlite tabla '%s' columna '%s': %r. "
                    "Arreglo: guarda rutas relativas al workspace portable y resuelvelas contra config.json."
                    % (table, col, val[:160]))
        except Exception as exc:
            failures.append("SQLITE data/autocarta.sqlite: no se pudo leer (%r)." % exc)
        details.append("sqlite escaneado: %s" % os.path.relpath(db_path, portable_dir))
    else:
        failures.append("PAQUETE PORTABLE: falta data/autocarta.sqlite en %s." % portable_dir)

    cfg = os.path.join(portable_dir, "config.json")
    if not os.path.isfile(cfg):
        failures.append("PAQUETE PORTABLE: falta config.json en %s." % portable_dir)
    else:
        try:
            with open(cfg, encoding="utf-8-sig") as f:
                config = json.load(f)
            if not isinstance(config, dict):
                raise ValueError("config.json debe contener un objeto JSON")
        except Exception as exc:
            failures.append("CONFIG config.json: ilegible (%r)." % exc)
        else:
            for key, val in _walk_strings(config):
                if not DRIVE_PATH_RE.search(val):
                    continue
                if local_install and key.rsplit(".", 1)[-1] == "last_export_dir":
                    details.append(
                        "NOTA LOCAL config.json clave '%s': %r (ultima carpeta usada en el "
                        "dialogo de exportar; preferencia de la instalacion, no del paquete)."
                        % (key, val[:160]))
                    continue
                failures.append(
                    "RUTA LOCAL en config.json clave '%s': %r. "
                    "Arreglo: usa rutas relativas al paquete." % (key, val[:160]))

    manifests = sorted(glob.glob(os.path.join(portable_dir, "compiled", "**", "manifest.json"),
                                 recursive=True))
    if not manifests:
        details.append("sin manifest.json compilados")
    for man_path in manifests:
        try:
            with open(man_path, encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception as exc:
            failures.append("MANIFEST %s: ilegible (%r)." % (man_path, exc))
            continue
        for key, val in _walk_strings(manifest):
            if DRIVE_PATH_RE.search(val):
                failures.append(
                    "RUTA LOCAL en %s clave '%s': %r. "
                    "Arreglo: usa rutas relativas al manifest (p.ej. 'pag13_bg_cmyk.tif')."
                    % (os.path.relpath(man_path, portable_dir), key, val[:160]))
        for page in manifest.get("pages") or []:
            bg = page.get("background")
            if not bg:
                failures.append("MANIFEST %s pag %s: sin 'background'."
                                % (os.path.relpath(man_path, portable_dir), page.get("name")))
                continue
            if not os.path.exists(os.path.join(os.path.dirname(man_path), bg)):
                failures.append(
                    "FONDO FALTANTE en %s: '%s' no existe junto al manifest."
                    % (os.path.relpath(man_path, portable_dir), bg))

    scanned = 0
    for base, dirs, files in os.walk(portable_dir):
        if os.path.abspath(base) == os.path.abspath(portable_dir):
            dirs[:] = [d for d in sorted(dirs) if d.lower() not in _SKIP_PORTABLE_TOP_DIRS]
        else:
            dirs.sort()
        for fn in sorted(files):
            path = os.path.join(base, fn)
            rel = os.path.relpath(path, portable_dir)
            if os.path.abspath(path) == os.path.abspath(db_path):
                continue
            if rel.lower() == "config.json":
                continue  # auditado por clave arriba
            if fn.lower().endswith(".pyc"):
                hits = _pyc_path_hits(rel, Path(path).read_bytes())
            elif _is_text_name(fn):
                allow_os = fn.lower().endswith((".py", ".pyw", ".txt", ".md"))
                hits = [("texto", line) for line in _read_text_file(path).splitlines()
                        if _has_local_machine_path(line, allow_os_defaults=allow_os)]
            else:
                continue
            scanned += 1
            if local_install and fn.lower().endswith(".pyc") and "__pycache__" in rel.lower():
                if hits:
                    details.append(
                        "NOTA LOCAL bytecode regenerable %s: conserva rutas de build (%d "
                        "coincidencias). Python lo reescribe al arrancar y el empaquetador "
                        "no distribuye __pycache__." % (rel, len(hits)))
                continue
            for key, value in hits:
                failures.append(
                    "RUTA LOCAL en %s (%s): %r. Arreglo: elimina la ruta de la maquina."
                    % (rel, key, value[:160]))
    details.append("archivos de texto/bytecode escaneados: %d" % scanned)
    return _result("portable_no_local_paths", failures, details)


# --------------------------------------------------------------------------- #
# 6) portable_no_pyinstaller_no_ports                                          #
# --------------------------------------------------------------------------- #

_PORT_RE = re.compile(
    r"\bsocket\b|\bbind\s*\(|\blisten\s*\(|\bserve_forever\b|\bwsgiref\b|"
    r"\bbottle\b|\bflask\b|\buvicorn\b|\b127\.0\.0\.1\b|\blocalhost\b|"
    r"\bhttp\.server\b|\bsocketserver\b|\bThreadingHTTPServer\b|\bHTTPServer\b")
_JS_PORT_RE = re.compile(
    r"\bsocket\b|\bserve_forever\b|\bwsgiref\b|\bbottle\b|\bflask\b|\buvicorn\b|"
    r"\b127\.0\.0\.1\b|\blocalhost\b|\bhttp\.server\b|\bsocketserver\b")
_PYINSTALLER_RE = re.compile(
    r"\bimport\s+PyInstaller\b|\bfrom\s+PyInstaller\s+import\b|"
    r"\bPyInstaller\s+--|\bpython(?:\.exe)?[\"']?\s+-m\s+PyInstaller\b|"
    r"[\"']-m[\"']\s*,\s*[\"']PyInstaller[\"']|"
    r"^\s*[\"']PyInstaller[\"']\s*,?\s*$", re.MULTILINE)
# cli_ui.py y ui/api.py son servidores heredados excluidos del runtime; los
# scripts de build/gate solo se distribuyen como herramientas, no como UI.
PORT_SCAN_LEGACY_ALLOWLIST = frozenset({
    "cli_ui.py", "cli_ui.pyc",
    "ui/api.py", "ui/api.pyc",
    "scripts/check_determinism.py", "scripts/check_determinism.pyc",
    "scripts/build_portable_psf.py", "scripts/build_portable_psf.pyc",
    "scripts/update_local_app.py", "scripts/update_local_app.pyc",
})


def _check_authenticode(path):
    try:
        return doctor._authenticode(path)
    except Exception as exc:
        return "desconocido (%r)" % exc, ""


def _check_webview2_available():
    if sys.platform != "win32":
        return False
    if doctor._webview2_registry_version():
        return True
    pf86 = os.environ.get("ProgramFiles(x86)")
    if not pf86:
        return False
    app_root = os.path.join(pf86, "Microsoft", "EdgeWebView", "Application")
    try:
        return any(os.path.isfile(os.path.join(app_root, version, "msedgewebview2.exe"))
                   for version in os.listdir(app_root)
                   if os.path.isdir(os.path.join(app_root, version)))
    except OSError:
        return False


def check_portable_no_pyinstaller_no_ports(portable_dir=DEFAULT_PORTABLE, **_):
    failures, details = [], []
    exe = os.path.join(portable_dir, "AutoCarta.exe")
    internal = os.path.join(portable_dir, "_internal")
    if os.path.exists(exe):
        failures.append(
            "PYINSTALLER: existe '%s' (stub PyInstaller). "
            "Arreglo: elimina el .exe y _internal; publica con Python Embeddable oficial "
            "PSF + Edge WebView2 (sin puertos)." % exe)
    if os.path.isdir(internal):
        failures.append(
            "PYINSTALLER: existe '%s' (runtime PyInstaller). "
            "Arreglo: sustituyelo por runtime/pythonw.exe oficial firmado por PSF." % internal)

    app_root = os.path.join(portable_dir, "app", "autocarta")
    if os.path.isdir(app_root):
        for base, _dirs, files in os.walk(app_root):
            for fn in sorted(files):
                path = os.path.join(base, fn)
                rel = os.path.relpath(path, app_root).replace("\\", "/")
                low = rel.lower()
                if fn.lower() in {"build_portable.py", "build_portable.pyc"}:
                    failures.append(
                        "PYINSTALLER: '%s' no puede distribuirse. Usa build_portable_psf.py."
                        % rel)
                    continue
                if low in PORT_SCAN_LEGACY_ALLOWLIST:
                    continue
                if fn.lower().endswith(".pyc"):
                    hits = _pyc_port_hits(rel, Path(path).read_bytes())
                elif _is_text_name(fn):
                    text = _read_text_file(path)
                    hits = []
                    port_re = _JS_PORT_RE if fn.lower().endswith(".js") else _PORT_RE
                    for match in port_re.finditer(text):
                        hits.append(("linea %d" % (text[:match.start()].count("\n") + 1),
                                     match.group(0)))
                    for match in _PYINSTALLER_RE.finditer(text):
                        hits.append(("linea %d" % (text[:match.start()].count("\n") + 1),
                                     match.group(0)))
                else:
                    continue
                for key, value in hits:
                    if _PYINSTALLER_RE.search(value):
                        failures.append(
                            "PYINSTALLER: %s (%s) contiene una invocacion de PyInstaller."
                            % (rel, key))
                    else:
                        failures.append(
                            "PUERTO/SOCKET: %s (%s) contiene '%s'. El runtime de escritorio "
                            "debe usar WebView2/file://, sin localhost ni TCP."
                            % (rel, key, value))

    runtime_dir = os.path.join(portable_dir, "runtime")
    runtime_py = os.path.join(runtime_dir, "pythonw.exe")
    runtime_dlls = sorted(glob.glob(os.path.join(runtime_dir, "python3*.dll")))
    if not os.path.isfile(runtime_py):
        failures.append("RUNTIME PSF: falta runtime/pythonw.exe.")
    if not runtime_dlls:
        failures.append("RUNTIME PSF: falta runtime/python3*.dll.")
    for path in ([runtime_py] if os.path.isfile(runtime_py) else []) + runtime_dlls:
        status, subject = _check_authenticode(path)
        details.append("%s firma Authenticode: Status=%s Signer=%s"
                       % (os.path.relpath(path, portable_dir), status, subject or "(sin firmante)"))
        if status != "Valid" or "Python Software Foundation" not in (subject or ""):
            failures.append(
                "RUNTIME PSF: firma invalida en %s (Status=%s, Signer=%s). "
                "Se exige Authenticode Valid de Python Software Foundation."
                % (os.path.relpath(path, portable_dir), status, subject or "(sin firmante)"))

    if _check_webview2_available():
        details.append("Edge WebView2 Runtime detectado")
    else:
        failures.append(
            "WEBVIEW2: no se detecto Edge WebView2 Runtime. Es obligatorio para abrir "
            "la interfaz WebView2/file:// del paquete portable.")
    return _result("portable_no_pyinstaller_no_ports", failures, details)


# --------------------------------------------------------------------------- #
# 7) codebase_hygiene                                                          #
# --------------------------------------------------------------------------- #

def check_codebase_hygiene(run_pytest=True, **_):
    failures = []
    agents = os.path.join(ROOT, "AGENTS.md")
    if not os.path.isfile(agents):
        failures.append("REPO: falta %s. Arreglo: crea AGENTS.md con las reglas de ingenieria." % agents)
    for name in sorted(os.listdir(ROOT)):
        if name.startswith("autocarta_test_") and os.path.isdir(os.path.join(ROOT, name)):
            failures.append(
                "REPO: directorio huerfano '%s'. Arreglo: elimina la carpeta de prueba temporal." % name)
    details = []
    if run_pytest:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=3600,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        tail = (proc.stdout or "") + (proc.stderr or "")
        details.append("pytest rc=%d: %s" % (proc.returncode, tail.strip().splitlines()[-1]
                                              if tail.strip() else ""))
        if proc.returncode != 0:
            failures.append("PYTEST: la suite fallo (rc=%d). Arreglo: revisa tests/.\n%s"
                            % (proc.returncode, "\n".join(tail.strip().splitlines()[-12:])))
    else:
        details.append("pytest omitido (--skip-pytest)")
    return _result("codebase_hygiene", failures, details)


# --------------------------------------------------------------------------- #
# 7c) visual_regression_gates                                                  #
# --------------------------------------------------------------------------- #

def check_visual_regression_gates(run_pytest=True, **_):
    """Corre los gates permanentes de regresion visual y emparejamiento."""
    gate_files = [
        "tests/test_visual_regression_gates.py",
        "tests/test_multiline_price_alignment.py",
        "tests/test_onboarding_dish_pairing.py",
    ]
    missing = [gf for gf in gate_files if not os.path.isfile(os.path.join(ROOT, gf))]
    if missing:
        return _result("visual_regression_gates", [
            "VISUAL: faltan %s. Arreglo: restaura los checks de regresion visual." % ", ".join(missing)])
    if not run_pytest:
        return _result("visual_regression_gates", [], ["pytest omitido (--skip-pytest)"])
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *gate_files,
         "-p", "no:cacheprovider"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=1800,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip()
    details = ["pytest rc=%d: %s" % (proc.returncode,
                                     tail.splitlines()[-1] if tail else "")]
    if proc.returncode != 0:
        return _result("visual_regression_gates", [
            "VISUAL: fallaron los gates de regresion visual (rc=%d).\n%s"
            % (proc.returncode, "\n".join(tail.splitlines()[-12:]))], details)
    return _result("visual_regression_gates", [], details)


# --------------------------------------------------------------------------- #
# CLI                                                                          #
# --------------------------------------------------------------------------- #

def run_scope(scope, delivery_dir, portable_dir, run_pytest):
    checks = []
    flips = None
    if scope in ("delivery", "codebase", "all"):
        checks.append(check_originals_intact())
    if scope in ("delivery", "all"):
        vis = check_visibility_parity(delivery_dir=delivery_dir)
        checks.append(vis[0])
        flips = vis[1]
        checks.append(check_typography_and_cmyk(delivery_dir=delivery_dir))
        checks.append(check_visual_parity_delivery(delivery_dir=delivery_dir, flips_by_file=flips))
    if scope in ("portable", "all"):
        checks.append(check_portable_no_local_paths(portable_dir=portable_dir, strict=False))
        checks.append(check_portable_no_pyinstaller_no_ports(portable_dir=portable_dir))
    if scope in ("codebase", "all"):
        checks.append(check_codebase_hygiene(run_pytest=run_pytest))
        checks.append(check_visual_regression_gates(run_pytest=run_pytest))
    return checks


def main(argv=None):
    ap = argparse.ArgumentParser(description="Puerta de determinismo de AutoCarta")
    ap.add_argument("--scope", choices=["all", "delivery", "portable", "codebase"],
                    default="all")
    ap.add_argument("--delivery-dir", default=DEFAULT_DELIVERY)
    ap.add_argument("--portable-dir", default=DEFAULT_PORTABLE)
    ap.add_argument("--json", action="store_true", dest="as_json")
    ap.add_argument("--skip-pytest", action="store_true")
    args = ap.parse_args(argv)

    checks = run_scope(args.scope, os.path.abspath(args.delivery_dir),
                       os.path.abspath(args.portable_dir), not args.skip_pytest)
    ok = all(c["ok"] for c in checks)
    if args.as_json:
        print(json.dumps({"scope": args.scope, "ok": ok, "checks": checks},
                         ensure_ascii=False, indent=1))
    else:
        for check in checks:
            print("[%s] %s" % ("ok" if check["ok"] else "FALLA", check["check"]))
            for detail in check["details"]:
                print("      - %s" % detail)
            for fail in check["failures"]:
                print("  ERROR: %s" % fail)
        print("\nRESULTADO: %s (%s)" % ("OK" if ok else "FALLA", args.scope))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
