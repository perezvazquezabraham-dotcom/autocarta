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
import os
import re
import sqlite3
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
PROJECT = os.path.abspath(os.path.join(ROOT, ".."))
BASELINE = os.path.join(ROOT, "_baseline_snapshot.json")
DEFAULT_DELIVERY = os.path.join(PROJECT, "ENTREGA_MVC_2027_DRIVE")
DEFAULT_PORTABLE = os.path.join(PROJECT, "AutoCarta_Portable")
CACHE = os.path.join(ROOT, "out", "phase5", "inspect_cache")

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import numpy as np
from PIL import Image

from autocarta.exporter import post_validator as PV
from autocarta.inspector.tiff_psd_inspector import inspect_file

Image.MAX_IMAGE_PIXELS = None

DRIVE_PATH_RE = re.compile(r"[A-Za-z]:[\\/]")
LEGACY_GROUPS = {"viejo", "antiguos", "antiguo", "old", "baja"}
PAGE_ROOT_RE = re.compile(r"^pag\s*\d+", re.IGNORECASE)
EDITABLE_RE = re.compile(r"_2027_(puebla|teziutlan)_editable\.tif$", re.IGNORECASE)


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
            return [p for p in json.load(f) if p.lower().endswith((".tif", ".tiff"))]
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


def check_typography_and_cmyk(delivery_dir=DEFAULT_DELIVERY, **_):
    failures = []
    pdfs = _dir_pdfs(delivery_dir)
    if not pdfs:
        failures.append("CMYK: no hay PDFs en %s." % delivery_dir)
    checked_pdf = 0
    for pdf in pdfs:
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
    return _result("typography_and_cmyk", failures,
                   ["%d PDFs CMYK/FOGRA39, %d TIFF sin caidas nuevas a Myriad"
                    % (checked_pdf, checked_tif)])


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
                             edited_layer_bboxes, shadow_margin=40):
    """Delegado a la implementacion unica de ``post_validator``."""
    return PV.validate_page_visual_parity(
        orig_cmyk, flat_cmyk, visible_slot_bboxes, edited_layer_bboxes,
        shadow_margin=shadow_margin)


def _load_lum(path):
    with Image.open(path) as im:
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


def check_visual_parity_delivery(delivery_dir=DEFAULT_DELIVERY, flips_by_file=None, **_):
    """Confirma en pixeles los flips estructurales contra el fondo compilado."""
    failures, details = [], []
    if flips_by_file is None:
        _r, flips_by_file = check_visibility_parity(delivery_dir=delivery_dir)
    manifests = _manifest_index(delivery_dir)
    for tif, info in flips_by_file.items():
        flips = info.get("flips") or []
        if not flips:
            continue
        master_name = info["master"].get("filename") or ""
        entry = manifests.get(master_name)
        if entry is None:
            failures.append(
                "PARIDAD VISUAL %s: no existe manifest compilado para '%s' en out/phase5/compiled_all. "
                "Regenera los fondos con generate_mvc_2027_delivery.py." % (tif, master_name))
            continue
        manifest, man_dir = entry
        pages = {p["name"]: (i + 1, p) for i, p in enumerate(manifest.get("pages") or [])}
        folder = os.path.dirname(tif)
        for flip in flips:
            page_name = (flip["path"] or "").split(" / ")[0]
            if page_name not in pages:
                continue
            idx, page = pages[page_name]
            flat_path = os.path.join(folder, "JPG_Revision", "Pag_%02d.jpg" % idx)
            bg_path = os.path.join(man_dir, page["background"])
            key = (flat_path, bg_path)
            if not all(os.path.exists(p) for p in key):
                failures.append(
                    "PARIDAD VISUAL %s pag %s: faltan artefactos (%s, %s)."
                    % (tif, page_name, flat_path, bg_path))
                continue
            try:
                flat, bg = _load_lum(flat_path), _load_lum(bg_path)
            except Exception as exc:
                failures.append("PARIDAD VISUAL %s pag %s: no se pudo leer (%r)." % (tif, page_name, exc))
                continue
            frac = _diff_frac(flat, bg, flip["bbox"])
            if frac < 0:
                failures.append(
                    "PARIDAD VISUAL %s pag %s: el JPG y el fondo compilado tienen dimensiones distintas. "
                    "Arreglo: regenera los JPG de revision desde el mismo render del fondo."
                    % (tif, page_name))
            elif flip["kind"] == "disappeared" and frac < 0.01:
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
    conn = sqlite3.connect("file:%s?mode=ro" % db_path.replace("\\", "/"), uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        for table in tables:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)]
            if not cols:
                continue
            for row in conn.execute("SELECT * FROM %s" % table):
                for col, val in zip(cols, row):
                    if isinstance(val, str) and DRIVE_PATH_RE.search(val):
                        hits.append((table, col, val))
    finally:
        conn.close()
    return hits


def check_portable_no_local_paths(portable_dir=DEFAULT_PORTABLE, **_):
    if not os.path.isdir(portable_dir):
        return _result("portable_no_local_paths",
                       ["PAQUETE PORTABLE: no existe la carpeta %s." % portable_dir])
    failures, details = [], []

    db_path = os.path.join(portable_dir, "data", "autocarta.sqlite")
    if os.path.exists(db_path):
        for table, col, val in _sqlite_text_hits(db_path):
            failures.append(
                "RUTA LOCAL en data/autocarta.sqlite tabla '%s' columna '%s': %r. "
                "Arreglo: guarda rutas relativas al workspace portable y resuelvelas contra config.json."
                % (table, col, val[:160]))
        details.append("sqlite escaneado: %s" % os.path.relpath(db_path, portable_dir))
    else:
        failures.append("PAQUETE PORTABLE: falta data/autocarta.sqlite en %s." % portable_dir)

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

    cfg = os.path.join(portable_dir, "config.json")
    if os.path.exists(cfg):
        try:
            with open(cfg, encoding="utf-8") as f:
                config = json.load(f)
        except Exception as exc:
            failures.append("CONFIG %s: ilegible (%r)." % (cfg, exc))
            config = None
        if config is not None:
            for key, val in _walk_strings(config):
                if DRIVE_PATH_RE.search(val):
                    failures.append(
                        "RUTA LOCAL en config.json clave '%s': %r. Arreglo: ruta relativa."
                        % (key, val[:160]))
    return _result("portable_no_local_paths", failures, details)


# --------------------------------------------------------------------------- #
# 6) portable_no_pyinstaller_no_ports                                          #
# --------------------------------------------------------------------------- #

_PORT_RE = re.compile(r"\bhttp\.server\b|\bsocketserver\b|\bThreadingHTTPServer\b|\bHTTPServer\b")


def _authenticode_status(path):
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-AuthenticodeSignature -LiteralPath '%s' | Select-Object -ExpandProperty Status"
             % path.replace("'", "''")],
            capture_output=True, text=True, timeout=30)
        return (out.stdout or out.stderr).strip()
    except Exception as exc:
        return "desconocido (%r)" % exc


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

    sources = [os.path.join(ROOT, "autocarta", "desktop_main.py")]
    sources += glob.glob(os.path.join(ROOT, "autocarta", "desktop", "*.py"))
    for src in sources:
        if not os.path.exists(src):
            continue
        try:
            with open(src, encoding="utf-8", errors="ignore") as f:
                text = f.read()
        except Exception:
            continue
        for m in _PORT_RE.finditer(text):
            line = text[:m.start()].count("\n") + 1
            failures.append(
                "PUERTO/SOCKET: %s:%d importa '%s'. El runtime de escritorio debe ser 100%% nativo "
                "(tkinter), sin localhost ni TCP." % (os.path.relpath(src, ROOT), line, m.group(0)))

    runtime_py = os.path.join(portable_dir, "runtime", "pythonw.exe")
    if os.path.exists(runtime_py):
        details.append("runtime/pythonw.exe firma Authenticode: %s"
                       % _authenticode_status(runtime_py))
    else:
        details.append("runtime/pythonw.exe no existe aun (pendiente del paquete PSF Embeddable).")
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
        proc = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=ROOT,
                              capture_output=True, text=True, timeout=3600)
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
        cwd=ROOT, capture_output=True, text=True, timeout=1800,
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
        checks.append(check_portable_no_local_paths(portable_dir=portable_dir))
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
