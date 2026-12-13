"""Validador post-exportacion automatico (0% Photoshop).

Audita TIFF CMYK (modo, 4 canales, DPI exacto, ICC), PDF CMYK multi-pagina
(conteo, /ICCBased /N 4 —o /DeviceCMYK solo si nadie pide un ICC—, 0 imagenes
RGB, MediaBox fisico, DPI efectivo real por imagen colocada, ICC legible)
y JPGs de revision antes de entregar a la jefa o a imprenta.
"""
from __future__ import annotations

import io
import json
import math
import os
import re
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


def _max_channel_diff(a, b) -> np.ndarray:
    """Maximo |a-b| por pixel sobre TODOS los canales (CMYK, RGB o gris)."""
    d = np.abs(np.asarray(a).astype(np.int32) - np.asarray(b).astype(np.int32))
    return d.max(axis=2) if d.ndim == 3 else d


def _bbox_slice(shape, bbox) -> tuple:
    h, w = shape[:2]
    t, l, b, r = _norm_bbox(bbox)
    return max(0, t), max(0, l), min(h, b), min(w, r)


def _ink_ratio(patch) -> float:
    a = np.asarray(patch)
    if a.size == 0:
        return 0.0
    if a.ndim == 3:
        f = a.astype(np.float32)
        med = np.median(f.reshape(-1, f.shape[2]), axis=0)
        return float((np.abs(f - med).max(axis=2) > 25).mean())
    med = float(np.median(a))
    return float((np.abs(a.astype(np.float32) - med) > 25).mean())


def validate_page_visual_parity(orig_cmyk, flat_cmyk, visible_slot_bboxes,
                                edited_layer_bboxes, shadow_margin=40,
                                exact=True, channel_tolerance=None,
                                max_outside_pixels=None) -> dict:
    """Chequeo puro de paridad visual por pagina (implementacion unica).

    (a) Ningun slot visible puede perder toda su tinta (precio desaparecido).
    (b) Ningun pixel fuera de las capas editadas (+shadow_margin) puede cambiar
        en NINGUN canal (capa oculta visible / solapamiento fantasma). La
        comparacion es por canal completo (max |a-b| sobre CMYK/RGB), jamas
        colapsada a gris: un intercambio C<->M cuenta como diferencia total.

    Por defecto ``exact=True`` (arreglos sin perdida): tolerancia 0 por canal
    y 0 pixeles inesperados fuera del ROI. Quien compare material con perdida
    (p. ej. JPG) pasa ``exact=False`` (legado: tolerancia 24 y
    ``max(50, 0.02 %)`` pixeles) o valores explicitos de
    ``channel_tolerance`` / ``max_outside_pixels``, que se respetan tal cual.
    """
    orig = np.asarray(orig_cmyk)
    flat = np.asarray(flat_cmyk)
    if orig.shape != flat.shape:
        return {"ok": False, "unexpected_pixels": 0,
                "failures": ["paridad visual: orig %s != flat %s" % (orig.shape, flat.shape)]}

    if channel_tolerance is None:
        tol = 0 if exact else 24
    else:
        tol = int(channel_tolerance)
    if max_outside_pixels is None:
        max_out = 0 if exact else max(50, int(0.0002 * orig.shape[0] * orig.shape[1]))
    else:
        max_out = int(max_outside_pixels)

    failures = []
    for i, bbox in enumerate(visible_slot_bboxes):
        t, l, b, r = _bbox_slice(orig.shape, bbox)
        o_ink = _ink_ratio(orig[t:b, l:r])
        f_ink = _ink_ratio(flat[t:b, l:r])
        if o_ink >= 0.02 and f_ink < max(0.005, 0.2 * o_ink):
            failures.append(
                "slot %d bbox %s perdio toda su tinta (contraste %.3f -> %.3f): precio desaparecido"
                % (i, _norm_bbox(bbox), o_ink, f_ink))

    allowed = np.zeros(orig.shape[:2], dtype=bool)
    for bbox in edited_layer_bboxes:
        t, l, b, r = _bbox_slice(orig.shape, bbox)
        t = max(0, t - shadow_margin)
        l = max(0, l - shadow_margin)
        b = min(orig.shape[0], b + shadow_margin)
        r = min(orig.shape[1], r + shadow_margin)
        allowed[t:b, l:r] = True
    changed = _max_channel_diff(orig, flat) > tol
    unexpected = changed & ~allowed
    n_unexpected = int(unexpected.sum())
    if n_unexpected > max_out:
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


def _squash(text) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _name_ok(name: str, expected: str | None) -> bool:
    if expected is None or not str(expected).strip():
        return True
    squashed_name = _squash(name)
    if _squash(expected) and _squash(expected) in squashed_name:
        return True
    tokens = re.findall(r"[a-z0-9]+", str(expected).lower())
    # Token distintivo (letra+dígito, p. ej. fogra39): ese manda solo.
    # Así «Coated FOGRA39» coincide con «Coated FOGRA39 (ISO …)» y
    # «FOGRA39» jamás aprueba un SWOP embebido.
    for tok in tokens:
        if any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok):
            return tok in squashed_name
    if tokens:
        return max(tokens, key=len) in squashed_name
    return False


def validate_tiff_cmyk(path: str, expected_dpi: float = 300.0,
                       expected_icc_contains: str | None = None) -> dict:
    # Solo metadato de cabecera: jamas im.load(), que decodificaria cientos
    # de MB de CMYK sin aportar nada a estas comprobaciones.
    errors = []
    info = {"path": path}
    try:
        file_size = os.path.getsize(path)
        with Image.open(path) as im:
            mode = im.mode
            bands = len(im.getbands())
            dpi = im.info.get("dpi")
            icc = im.info.get("icc_profile")
            size = list(im.size)
            if im.format == "TIFF":
                tags = getattr(im, "tag_v2", None) or {}
                has_offsets = False
                for offset_tag, count_tag in ((273, 279), (324, 325)):
                    if offset_tag not in tags:
                        continue
                    has_offsets = True
                    offsets = tags.get(offset_tag) or ()
                    counts = tags.get(count_tag) or ()
                    if isinstance(offsets, (int, float)):
                        offsets = (offsets,)
                    if isinstance(counts, (int, float)):
                        counts = (counts,)
                    for off, cnt in zip(offsets, counts):
                        if off < 0 or cnt < 0 or off + cnt > file_size:
                            errors.append(
                                "TIFF truncado: strip/tile fuera del archivo "
                                "(offset=%s bytes=%s tamano=%s)" % (off, cnt, file_size))
                            break
                if not has_offsets:
                    errors.append("TIFF sin offsets de strip/tile (tags 273/324)")
            if not (size[0] > 0 and size[1] > 0):
                errors.append("tamano invalido: %r" % (size,))
        if file_size <= 0:
            errors.append("archivo vacio")
    except Exception as e:
        return {"ok": False, "path": path, "errors": ["TIFF ilegible: %s" % e]}
    info["mode"] = mode
    info["bands"] = bands
    info["size"] = size
    if mode != "CMYK" or bands != 4:
        errors.append("no es CMYK de 4 canales (mode=%s, bands=%d)" % (mode, bands))
    info["dpi"] = [float(v) for v in dpi] if dpi else None
    if not dpi or any(abs(float(v) - expected_dpi) > 0.1 for v in dpi):
        errors.append("DPI incorrecto: %r (esperado %.1f ±0.1)" % (dpi, expected_dpi))
    info["icc_name"] = _icc_name(icc) if icc else None
    if not icc:
        errors.append("sin perfil ICC incrustado")
    elif not _name_ok(info["icc_name"], expected_icc_contains):
        errors.append("ICC %r no contiene %r" % (info["icc_name"], expected_icc_contains))
    return {"ok": not errors, "errors": errors, **info}


_FITZ_DIRECT_CHANNELS = {
    "/DeviceGray": 1, "/CalGray": 1, "/DeviceRGB": 3, "/CalRGB": 3,
    "/Lab": 3, "/DeviceCMYK": 4, "/Separation": 1,
}
_FITZ_CS_HINT_CHANNELS = {
    0: 1, 1: 3, 2: 4, 9: 1, 10: 3,
    "DeviceGray": 1, "DeviceRGB": 3, "DeviceCMYK": 4,
    "CalGray": 1, "CalRGB": 3, "Lab": 3,
}


def _fitz_color_space(doc, xref: int):
    """ColorSpace directo o indirecto, sin decodificar la imagen."""
    cs_type, cs_value = doc.xref_get_key(xref, "ColorSpace")
    if cs_type == "xref":
        ref = int(str(cs_value).split()[0])
        value = doc.xref_object(ref).strip()
        if value.startswith("["):
            return "array", value
        if value.startswith("/"):
            return "name", value.split()[0]
    return cs_type, cs_value


def _fitz_image_channels(doc, xref: int, cs_hint) -> int:
    """Canales de un XObject sin decodificar ni recomprimir sus pixeles."""
    try:
        length_type, length = doc.xref_get_key(xref, "Length")
        if length_type == "int" and int(length) <= 0:
            return 0
        cs_type, cs_value = _fitz_color_space(doc, xref)
        if cs_type == "name":
            return _FITZ_DIRECT_CHANNELS.get(str(cs_value), 0)
        if cs_type == "array":
            parts = str(cs_value).strip().strip("[]").split()
            if parts and parts[0] == "/ICCBased" and len(parts) >= 4:
                icc_xref = int(parts[1])
                n_type, n_value = doc.xref_get_key(icc_xref, "N")
                if n_type == "int":
                    return int(n_value)
                icc = doc.xref_stream(icc_xref)
                if len(icc) >= 20:
                    return {b"GRAY": 1, b"RGB ": 3, b"CMYK": 4}.get(icc[16:20], 0)
                return 0
            if parts and parts[0] == "/Indexed" and len(parts) >= 2:
                return _FITZ_DIRECT_CHANNELS.get(parts[1], 0)
    except Exception:
        pass
    return _FITZ_CS_HINT_CHANNELS.get(cs_hint, 0)


def _fitz_icc_xref(doc, xref: int) -> int | None:
    try:
        cs_type, cs_value = _fitz_color_space(doc, xref)
        if cs_type == "array":
            parts = str(cs_value).strip().strip("[]").split()
            if len(parts) >= 4 and parts[0] == "/ICCBased":
                return int(parts[1])
    except Exception:
        pass
    return None


def validate_pdf_cmyk(path: str, expected_pages: int, expected_dpi: float = 300.0,
                      expected_width_px: int | None = None,
                      expected_height_px: int | None = None,
                      expected_icc_contains: str | None = None) -> dict:
    errors = []
    info = {"path": path, "expected_pages": expected_pages}
    try:
        # PyMuPDF repara PDFs truncados en vez de rechazarlos: valida solo los extremos.
        with open(path, "rb") as f:
            header = f.read(16)
            f.seek(max(0, os.fstat(f.fileno()).st_size - 2048))
            tail = f.read(2048)
        final_line = tail.rstrip(b"\x00\t\r\n\f ").splitlines()[-1:]
        if (not header.startswith(b"%PDF-") or b"startxref" not in tail
                or final_line != [b"%%EOF"]):
            return {"ok": False, "path": path, "expected_pages": expected_pages,
                    "errors": ["PDF truncado o danado: falta %PDF-/startxref/%%EOF final"]}
        doc = fitz.open(path)
        if getattr(doc, "is_repaired", False):
            doc.close()
            return {"ok": False, "path": path, "expected_pages": expected_pages,
                    "errors": ["PDF truncado o danado: PyMuPDF tuvo que repararlo"]}
    except Exception as fitz_error:
        try:
            reader = PdfReader(path)
        except Exception as pypdf_error:
            return {"ok": False, "path": path,
                    "errors": ["PDF ilegible (pypdf): %s" % pypdf_error]}
        return {"ok": False, "path": path, "expected_pages": expected_pages,
                "pages": len(reader.pages), "icc_objects": 0, "fitz_rgb_images": 0,
                "errors": ["fitz no pudo auditar el PDF: %s" % fitz_error]}
    try:
        info["pages"] = len(doc)
        info["icc_objects"] = 0
        info["fitz_rgb_images"] = 0
        if len(doc) != expected_pages:
            errors.append("conteo de paginas %d != %d" % (len(doc), expected_pages))
        icc_objs = set()
        channels_by_xref: dict[int, int] = {}
        page_channels: list[list[int]] = []
        # DPI efectivo real por imagen colocada (pix / pulgadas colocadas).
        # Tolerancia 1% sobre expected_dpi: absorbe el redondeo de puntos
        # PDF de productores reales sin tapar un 72 contra un 300 esperado.
        try:
            exp_dpi = float(expected_dpi) if expected_dpi is not None else None
        except (TypeError, ValueError):
            exp_dpi = None
        if exp_dpi is not None and exp_dpi <= 0:
            exp_dpi = None
        dpi_threshold = exp_dpi * 0.99 if exp_dpi else None
        min_eff_dpi: float | None = None
        for i, page in enumerate(doc, start=1):
            mb_rect = page.mediabox
            mb = [float(mb_rect.x0), float(mb_rect.y0), float(mb_rect.x1), float(mb_rect.y1)]
            if expected_width_px is not None and expected_height_px is not None:
                ew, eh = expected_width_px * 72.0 / expected_dpi, expected_height_px * 72.0 / expected_dpi
                if abs(mb[2] - ew) > 0.5 or abs(mb[3] - eh) > 0.5:
                    errors.append("pag %d: MediaBox %r != %.2fx%.2f pt (±0.5)" % (i, mb, ew, eh))
            xo_type, xo_value = doc.xref_get_key(page.xref, "Resources/XObject")
            has_xobjects = xo_type != "null" and str(xo_value).strip() not in ("", "<<>>")
            if not has_xobjects:
                errors.append("pag %d: sin XObject de imagen" % i)
            imgs = page.get_images(full=True)
            # Matriz afín por colocación: sus columnas son los ejes reales
            # de la imagen; con rotación 90° el bbox cruza los ejes.
            try:
                img_infos = page.get_image_info(xrefs=True)
            except Exception:
                img_infos = []
            transforms_by_xref: dict[int, list] = {}
            for inf in img_infos or []:
                try:
                    transforms_by_xref.setdefault(
                        int(inf["xref"]), []).append(inf["transform"])
                except Exception:
                    continue
            page_n_channels = []
            found_cmyk = False
            dpi_errors_seen: set = set()
            for im in imgs:
                xref = int(im[0])
                if xref not in channels_by_xref:
                    channels_by_xref[xref] = _fitz_image_channels(doc, xref, im[5])
                channels = channels_by_xref[xref]
                page_n_channels.append(channels)
                if not has_xobjects:
                    continue
                cs_type, cs_value = _fitz_color_space(doc, xref)
                icc_xref = _fitz_icc_xref(doc, xref)
                if icc_xref is not None:
                    icc_objs.add(icc_xref)
                    n_type, n_value = doc.xref_get_key(icc_xref, "N")
                    n = int(n_value) if n_type == "int" else 0
                    if n != 4:
                        errors.append("pag %d: ICCBased /N %d != 4" % (i, n))
                    else:
                        found_cmyk = True
                    if expected_icc_contains is not None:
                        try:
                            name = _icc_name(doc.xref_stream(icc_xref))
                        except Exception as e:
                            errors.append("pag %d: ICC ilegible: %s" % (i, e))
                            name = ""
                        if not _name_ok(name, expected_icc_contains):
                            errors.append("pag %d: ICC %r no contiene %r" % (i, name, expected_icc_contains))
                elif cs_type == "name" and str(cs_value) == "/DeviceCMYK":
                    found_cmyk = True
                    if expected_icc_contains:
                        # /DeviceCMYK sin /ICCBased no es «con perfil»:
                        # si el llamador pide un ICC, jamás aprobarlo.
                        errors.append(
                            "pag %d: /DeviceCMYK sin perfil ICC embebido "
                            "(/ICCBased); se esperaba ICC %r"
                            % (i, expected_icc_contains))
                else:
                    cs_display = None if cs_type == "null" else cs_value
                    errors.append("pag %d: imagen no CMYK (/ColorSpace %s)" % (i, cs_display))
                if dpi_threshold is not None:
                    try:
                        pix_w, pix_h = int(im[2]), int(im[3])
                    except Exception:
                        pix_w = pix_h = 0
                    if pix_w > 0 and pix_h > 0:
                        # Largo real de cada eje en pt desde la matriz
                        # (hypot de columna): correcto también rotado 90°.
                        placed_axes = []
                        for mat in transforms_by_xref.get(xref) or []:
                            try:
                                a, b, c, d = (float(v) for v in mat[:4])
                            except Exception:
                                continue
                            len_x, len_y = math.hypot(a, b), math.hypot(c, d)
                            if len_x > 0 and len_y > 0:
                                placed_axes.append((len_x, len_y))
                        if not placed_axes:
                            try:
                                rects = page.get_image_rects(xref)
                            except Exception:
                                rects = []
                            # Fallback al bbox solo si no hay transform.
                            for rect in rects or []:
                                rw = float(rect.x1 - rect.x0)
                                rh = float(rect.y1 - rect.y0)
                                if rw > 0 and rh > 0:
                                    placed_axes.append((rw, rh))
                        # Sin transform ni rect real no se inventa el DPI.
                        for rw, rh in placed_axes:
                            eff = min(pix_w / (rw / 72.0), pix_h / (rh / 72.0))
                            if min_eff_dpi is None or eff < min_eff_dpi:
                                min_eff_dpi = float(eff)
                            if eff < dpi_threshold:
                                err_key = (xref, round(float(eff), 2))
                                if err_key not in dpi_errors_seen:
                                    dpi_errors_seen.add(err_key)
                                    errors.append(
                                        "pag %d: DPI efectivo %.2f de imagen "
                                        "%dx%d colocada en %.2fx%.2f pt < "
                                        "esperado %.1f (tolerancia 1%%)"
                                        % (i, eff, pix_w, pix_h, rw, rh, exp_dpi))
            if has_xobjects and not found_cmyk:
                errors.append("pag %d: sin imagen CMYK" % i)
            page_channels.append(page_n_channels)
        info["icc_objects"] = len(icc_objs)
        info["min_effective_dpi"] = (
            round(float(min_eff_dpi), 2) if min_eff_dpi is not None else None)

        rgb_images = 0
        for i, channels_list in enumerate(page_channels, start=1):
            if not channels_list:
                errors.append("pag %d: sin imagenes (fitz)" % i)
            has4 = any(n == 4 for n in channels_list)
            rgb_images += sum(n in (1, 3) for n in channels_list)
            if not has4:
                errors.append("pag %d: fitz sin imagen de 4 canales" % i)
        info["fitz_rgb_images"] = rgb_images
        if rgb_images:
            errors.append("%d imagenes RGB/gris en el PDF (debe ser 0)" % rgb_images)
    except Exception as e:
        errors.append("fitz no pudo auditar el PDF: %s" % e)
    finally:
        doc.close()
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


_VALIDABLE_TYPES = {"flat_tiff", "editable_tiff", "print_pdf",
                    "print_pdf_page", "review_jpg", "changes_jpg"}


def _validate_editable_psd(path) -> dict:
    """Editable PSD/PSB: las comprobaciones TIFF (strip offsets/DPI de tag)
    no aplican; basta cabecera legible, modo CMYK y tamano valido."""
    if not path or not os.path.isfile(str(path)):
        return {"ok": False, "path": path,
                "errors": ["editable no existe: %r" % (path,)]}
    try:
        with Image.open(path) as im:
            mode, size = im.mode, list(im.size)
    except Exception as e:
        return {"ok": False, "path": path,
                "errors": ["editable ilegible: %s" % e]}
    errors = []
    if mode != "CMYK":
        errors.append("no es CMYK (mode=%s)" % mode)
    if not (size[0] > 0 and size[1] > 0):
        errors.append("tamano invalido: %r" % (size,))
    return {"ok": not errors, "path": path, "errors": errors, "mode": mode}


def validate_export_bundle(export_report, expected_pages: int,
                           expected_dpi: float = 300.0,
                           expected_icc_contains: str | None = None,
                           protected_originals=None) -> dict:
    report = export_report.to_dict() if hasattr(export_report, "to_dict") else dict(export_report)
    files = report.get("files") or []
    checks, errors = [], []

    # Fallo cerrado: un lote vacio o sin ningun tipo validable conocido
    # jamas aprueba (antes devolvia ok=True sin haber validado nada).
    if not files:
        errors.append("bundle vacio: sin archivos que validar")
    elif not any(isinstance(f, dict) and f.get("type") in _VALIDABLE_TYPES
                 for f in files):
        errors.append("bundle sin tipos validables conocidos: %s" % sorted(
            {str(f.get("type")) for f in files if isinstance(f, dict)}))

    def add(name, res):
        checks.append({"check": name, "ok": res["ok"],
                       "errors": res.get("errors", []), "path": res.get("path")})
        errors.extend("%s: %s" % (name, e) for e in res.get("errors", []))

    for f in files:
        if f["type"] == "flat_tiff":
            add("tiff_pag%s" % f.get("page"),
                validate_tiff_cmyk(f["path"], expected_dpi, expected_icc_contains))
        elif f["type"] == "editable_tiff":
            _ep = f.get("path") or ""
            if str(_ep).lower().endswith((".psd", ".psb")):
                add("editable_psd_pag%s" % f.get("page"),
                    _validate_editable_psd(_ep))
            else:
                add("editable_tiff_pag%s" % f.get("page"),
                    validate_tiff_cmyk(_ep, expected_dpi, expected_icc_contains))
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
    pdf_page_count = sum(1 for f in files
                         if isinstance(f, dict) and f.get("type") == "print_pdf_page")
    if pdf_page_count and pdf_page_count != expected_pages:
        _msg = ("conteo de paginas PDF individuales %d != %d"
                % (pdf_page_count, expected_pages))
        errors.append(_msg)
        checks.append({"check": "pdf_paginas_conteo", "ok": False,
                       "errors": [_msg], "path": None})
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