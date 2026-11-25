"""Validador post-exportacion automatico (0% Photoshop).

Audita TIFF CMYK (modo, 4 canales, DPI exacto, ICC), PDF CMYK multi-pagina
(conteo, /ICCBased /N 4 o /DeviceCMYK, 0 imagenes RGB, MediaBox fisico,
ICC legible) y JPGs de revision antes de entregar a la jefa o a imprenta.
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pymupdf as fitz
import numpy as np
from pypdf import PdfReader
from PIL import Image, ImageCms

Image.MAX_IMAGE_PIXELS = None


def _norm_bbox(bbox) -> tuple:
    if isinstance(bbox, dict):
        return (int(bbox["top"]), int(bbox["left"]),
                int(bbox["bottom"]), int(bbox["right"]))
    if len(bbox) == 4:
        return tuple(int(v) for v in bbox)
    raise ValueError("bbox invalido: %r" % (bbox,))


def _as_gray(arr) -> np.ndarray:
    a = np.asarray(arr)
    if a.ndim == 3:
        if a.shape[2] == 4:
            return a.max(axis=2).astype(np.float32)
        return a.mean(axis=2).astype(np.float32)
    return a.astype(np.float32)


def _bbox_slice(shape, bbox) -> tuple:
    h, w = shape[:2]
    t, l, b, r = _norm_bbox(bbox)
    return max(0, t), max(0, l), min(h, b), min(w, r)


def _ink_ratio(patch) -> float:
    if patch.size == 0:
        return 0.0
    med = float(np.median(patch))
    return float((np.abs(patch - med) > 25).mean())


def validate_page_visual_parity(orig_cmyk, flat_cmyk, visible_slot_bboxes,
                                edited_layer_bboxes, shadow_margin=40) -> dict:
    """Chequeo puro de paridad visual por pagina (implementacion unica).

    (a) Ningun slot visible puede perder toda su tinta (precio desaparecido).
    (b) Ningun pixel fuera de las capas editadas (+shadow_margin) puede cambiar
        (capa oculta que se volvio visible / solapamiento fantasma).
    """
    orig = _as_gray(orig_cmyk)
    flat = _as_gray(flat_cmyk)
    if orig.shape != flat.shape:
        return {"ok": False, "unexpected_pixels": 0,
                "failures": ["paridad visual: orig %s != flat %s" % (orig.shape, flat.shape)]}

    failures = []
    for i, bbox in enumerate(visible_slot_bboxes):
        t, l, b, r = _bbox_slice(orig.shape, bbox)
        o_ink = _ink_ratio(orig[t:b, l:r])
        f_ink = _ink_ratio(flat[t:b, l:r])
        if o_ink >= 0.02 and f_ink < max(0.005, 0.2 * o_ink):
            failures.append(
                "slot %d bbox %s perdio toda su tinta (contraste %.3f -> %.3f): precio desaparecido"
                % (i, _norm_bbox(bbox), o_ink, f_ink))

    allowed = np.zeros(orig.shape, dtype=bool)
    for bbox in edited_layer_bboxes:
        t, l, b, r = _bbox_slice(orig.shape, bbox)
        t = max(0, t - shadow_margin)
        l = max(0, l - shadow_margin)
        b = min(orig.shape[0], b + shadow_margin)
        r = min(orig.shape[1], r + shadow_margin)
        allowed[t:b, l:r] = True
    changed = np.abs(orig - flat) > 24
    unexpected = changed & ~allowed
    n_unexpected = int(unexpected.sum())
    if n_unexpected > max(50, int(0.0002 * orig.size)):
        ys, xs = np.nonzero(unexpected)
        failures.append(
            "cambio inesperado fuera de las capas editadas en (%d,%d)-(%d,%d): %d px "
            "(capa oculta visible / solapamiento fantasma)"
            % (int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()), n_unexpected))
    return {"ok": not failures, "unexpected_pixels": n_unexpected, "failures": failures}


def _icc_name(icc: bytes) -> str:
    try:
        return ImageCms.getProfileDescription(
            ImageCms.ImageCmsProfile(io.BytesIO(icc))).strip()
    except Exception:
        return ""


def _name_ok(name: str, expected: str | None) -> bool:
    return expected is None or expected.lower() in (name or "").lower()


def validate_tiff_cmyk(path: str, expected_dpi: float = 300.0,
                       expected_icc_contains: str | None = None) -> dict:
    errors = []
    info = {"path": path}
    try:
        with Image.open(path) as im:
            im.load()
    except Exception as e:
        return {"ok": False, "path": path, "errors": ["TIFF ilegible: %s" % e]}
    info["mode"] = im.mode
    info["bands"] = len(im.getbands())
    if im.mode != "CMYK" or info["bands"] != 4:
        errors.append("no es CMYK de 4 canales (mode=%s, bands=%d)" % (im.mode, info["bands"]))
    dpi = im.info.get("dpi")
    info["dpi"] = [float(v) for v in dpi] if dpi else None
    if not dpi or any(abs(float(v) - expected_dpi) > 0.1 for v in dpi):
        errors.append("DPI incorrecto: %r (esperado %.1f ±0.1)" % (dpi, expected_dpi))
    icc = im.info.get("icc_profile")
    info["icc_name"] = _icc_name(icc) if icc else None
    if not icc:
        errors.append("sin perfil ICC incrustado")
    elif not _name_ok(info["icc_name"], expected_icc_contains):
        errors.append("ICC %r no contiene %r" % (info["icc_name"], expected_icc_contains))
    info["size"] = list(im.size)
    return {"ok": not errors, "errors": errors, **info}


def validate_pdf_cmyk(path: str, expected_pages: int, expected_dpi: float = 300.0,
                      expected_width_px: int | None = None,
                      expected_height_px: int | None = None,
                      expected_icc_contains: str | None = None) -> dict:
    errors = []
    info = {"path": path, "expected_pages": expected_pages}
    try:
        reader = PdfReader(path)
    except Exception as e:
        return {"ok": False, "path": path, "errors": ["PDF ilegible (pypdf): %s" % e]}
    info["pages"] = len(reader.pages)
    if len(reader.pages) != expected_pages:
        errors.append("conteo de paginas %d != %d" % (len(reader.pages), expected_pages))
    icc_objs = set()
    for i, page in enumerate(reader.pages, start=1):
        mb = [float(v) for v in page.mediabox]
        if expected_width_px is not None and expected_height_px is not None:
            ew, eh = expected_width_px * 72.0 / expected_dpi, expected_height_px * 72.0 / expected_dpi
            if abs(mb[2] - ew) > 0.5 or abs(mb[3] - eh) > 0.5:
                errors.append("pag %d: MediaBox %r != %.2fx%.2f pt (±0.5)" % (i, mb, ew, eh))
        res = page.get("/Resources")
        xo = res.get_object().get("/XObject") if res is not None else None
        if not xo:
            errors.append("pag %d: sin XObject de imagen" % i)
            continue
        found_cmyk = False
        for key in xo:
            obj = xo[key].get_object()
            if obj.get("/Subtype") != "/Image":
                continue
            cs = obj.get("/ColorSpace")
            if isinstance(cs, list) and str(cs[0]) == "/ICCBased":
                icc_obj = cs[1].get_object()
                icc_objs.add(cs[1].idnum if hasattr(cs[1], "idnum") else id(icc_obj))
                n = int(icc_obj.get("/N", 0))
                if n != 4:
                    errors.append("pag %d: ICCBased /N %d != 4" % (i, n))
                else:
                    found_cmyk = True
                if expected_icc_contains is not None:
                    try:
                        name = _icc_name(icc_obj.get_data())
                    except Exception as e:
                        errors.append("pag %d: ICC ilegible: %s" % (i, e))
                        name = ""
                    if not _name_ok(name, expected_icc_contains):
                        errors.append("pag %d: ICC %r no contiene %r" % (i, name, expected_icc_contains))
            elif str(cs) == "/DeviceCMYK":
                found_cmyk = True
            else:
                errors.append("pag %d: imagen no CMYK (/ColorSpace %s)" % (i, cs))
        if not found_cmyk:
            errors.append("pag %d: sin imagen CMYK" % i)
    info["icc_objects"] = len(icc_objs)
    try:
        doc = fitz.open(path)
        rgb_images = 0
        for i in range(len(doc)):
            imgs = doc[i].get_images(full=True)
            if not imgs:
                errors.append("pag %d: sin imagenes (fitz)" % (i + 1))
            has4 = False
            for im in imgs:
                n = doc.extract_image(im[0]).get("colorspace", 0)
                if n in (1, 3):
                    rgb_images += 1
                if n == 4:
                    has4 = True
            if not has4:
                errors.append("pag %d: fitz sin imagen de 4 canales" % (i + 1))
        info["fitz_rgb_images"] = rgb_images
        if rgb_images:
            errors.append("%d imagenes RGB/gris en el PDF (debe ser 0)" % rgb_images)
        doc.close()
    except Exception as e:
        errors.append("fitz no pudo auditar el PDF: %s" % e)
    return {"ok": not errors, "errors": errors, **info}


def validate_review_jpgs(paths: list, expected_pages: int) -> dict:
    errors = []
    if len(paths) != expected_pages:
        errors.append("conteo de JPGs %d != %d" % (len(paths), expected_pages))
    for p in paths:
        try:
            with Image.open(p) as im:
                im.verify()
            with Image.open(p) as im:
                if im.mode != "RGB":
                    errors.append("%s: modo %s != RGB" % (os.path.basename(p), im.mode))
        except Exception as e:
            errors.append("%s: JPG ilegible: %s" % (os.path.basename(p), e))
    return {"ok": not errors, "errors": errors, "count": len(paths),
            "expected": expected_pages}


def _check_originals(protected, root: Path | None = None) -> dict:
    if isinstance(protected, str):
        with open(protected, encoding="utf-8") as f:
            protected = json.load(f)
    base = Path(root).resolve() if root is not None else Path(__file__).resolve().parents[3]
    changed, missing = [], []
    for path, meta in protected.items():
        candidate = Path(path)
        resolved = candidate if candidate.is_absolute() else base / candidate
        if not resolved.exists():
            missing.append(path)
            continue
        st = resolved.stat()
        if st.st_size != meta["size"] or st.st_mtime_ns != meta["mtime_ns"]:
            changed.append(path)
    return {"files_checked": len(protected), "changed": changed, "missing": missing,
            "ok": not changed and not missing}


def validate_export_bundle(export_report, expected_pages: int,
                           expected_dpi: float = 300.0,
                           expected_icc_contains: str | None = None,
                           protected_originals=None) -> dict:
    report = export_report.to_dict() if hasattr(export_report, "to_dict") else dict(export_report)
    files = report.get("files") or []
    checks, errors = [], []

    def add(name, res):
        checks.append({"check": name, "ok": res["ok"],
                       "errors": res.get("errors", []), "path": res.get("path")})
        errors.extend("%s: %s" % (name, e) for e in res.get("errors", []))

    for f in files:
        if f["type"] == "flat_tiff":
            add("tiff_pag%s" % f.get("page"),
                validate_tiff_cmyk(f["path"], expected_dpi, expected_icc_contains))
        elif f["type"] == "print_pdf":
            sizes = report.get("page_size_px") or []
            ew = eh = None
            if sizes and all(s == sizes[0] for s in sizes):
                ew, eh = sizes[0]
            add("pdf_multipagina",
                validate_pdf_cmyk(f["path"], expected_pages, expected_dpi,
                                  ew, eh, expected_icc_contains))
        elif f["type"] == "print_pdf_page":
            add("pdf_pag%s" % f.get("page"),
                validate_pdf_cmyk(f["path"], 1, expected_dpi,
                                  f.get("width_px"), f.get("height_px"),
                                  expected_icc_contains))
    reviews = [f["path"] for f in files if f["type"] == "review_jpg"]
    if reviews:
        add("jpgs_revision", validate_review_jpgs(reviews, expected_pages))
    changes = [f["path"] for f in files if f["type"] == "changes_jpg"]
    if changes:
        add("jpgs_cambios", validate_review_jpgs(changes, expected_pages))
    if protected_originals is not None:
        res = _check_originals(protected_originals)
        checks.append({"check": "originales_intactos", "ok": res["ok"],
                       "files_checked": res["files_checked"],
                       "changed": res["changed"], "missing": res["missing"]})
        if not res["ok"]:
            errors.append("originales tocados: changed=%s missing=%s"
                          % (res["changed"], res["missing"]))
    return {"ok": not errors, "checks": checks, "errors": errors}