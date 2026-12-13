"""Estado de imprenta por página y Hoja de Entrega.

Clasifica un PDF ya exportado como ``print_ready`` («Listo para imprenta»)
solo si TODAS sus páginas quedaron en CMYK con DPI efectivos >= ``min_dpi``;
si alguna página falla, el PDF completo es ``review_only`` y el aviso nombra
la página exacta («Pág. 6: 127 DPI efectivos; compila desde el maestro…»).

La Hoja de Entrega (``Entrega_Resumen.txt`` / ``.csv``) se escribe junto a
los archivos exportados con escrituras atómicas y SIN rutas absolutas de
máquina: solo nombres base de archivo, para poder compartirla tal cual.
"""
from __future__ import annotations

import csv
import math
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

__all__ = ["evaluate_pdf_print_readiness", "write_delivery_sheet"]

_LABEL_READY = "Listo para imprenta"
_LABEL_REVIEW = "PDF para revisión (no imprenta)"
_MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio",
          "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre")

_ABS_DRIVE_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"',;]+")


def _basename(value) -> str:
    """Solo el nombre base (nunca una ruta completa de la máquina)."""
    text = str(value or "").strip()
    if not text:
        return ""
    return text.replace("\\", "/").rstrip("/").split("/")[-1].strip()


def _sin_rutas_absolutas(value) -> str:
    """Reemplaza rutas absolutas estilo unidad por su nombre base."""
    text = str(value or "")
    return _ABS_DRIVE_RE.sub(lambda m: _basename(m.group(0)), text)


def _floor2(value: float) -> float:
    """Trunca hacia abajo a 2 decimales: 249.96 jamás se reporta como 250.0."""
    return math.floor(float(value) * 100.0) / 100.0


# Una imagen colocada cubriendo >=1% de la página manda en la evaluación
# (un parche diminuto no tapa un fondo RGB, y una mota no hunde una página).
_SIGNIFICANT_COVERAGE = 0.01


def _page_issue(page_no: int, dpi: float, is_cmyk: bool, channels: int,
                has_image: bool, min_dpi: float, expected_icc: str,
                icc_missing: bool = False, icc_mismatch: bool = False,
                icc_name: str = "") -> str:
    if not has_image:
        return ("Pág. %d: sin imagen de página; compila desde el maestro "
                "y vuelve a exportar" % page_no)
    low = dpi < float(min_dpi)
    if low and not is_cmyk:
        return ("Pág. %d: %.2f DPI efectivos y espacio de color no CMYK; "
                "compila desde el maestro y vuelve a exportar con perfil %s"
                % (page_no, dpi, expected_icc))
    if low:
        return ("Pág. %d: %.2f DPI efectivos; compila desde el maestro "
                "y vuelve a exportar" % (page_no, dpi))
    if not is_cmyk:
        kind = "RGB" if channels == 3 else "no CMYK"
        return ("Pág. %d: espacio de color %s (no CMYK); exporta con perfil %s"
                % (page_no, kind, expected_icc))
    if icc_missing:
        return ("Pág. %d: sin perfil ICC real embebido (/ICCBased); "
                "exporta con perfil ICC CMYK válido (%s)"
                % (page_no, expected_icc))
    if icc_mismatch:
        return ("Pág. %d: perfil ICC embebido '%s' no coincide con el "
                "esperado '%s'; exporta con perfil %s"
                % (page_no, icc_name, expected_icc, expected_icc))
    return ""


def _result(pdf_name: str, pages: list, min_dpi: float, expected_icc: str) -> dict:
    failing = [dict(p) for p in pages if not p.get("ok")]
    ready = bool(pages) and not failing
    dpis = [float(p.get("effective_dpi") or 0.0) for p in pages]
    return {
        "pdf_name": pdf_name,
        "tier": "print_ready" if ready else "review_only",
        "label": _LABEL_READY if ready else _LABEL_REVIEW,
        "min_effective_dpi": _floor2(min(dpis)) if dpis else 0.0,
        "min_dpi": float(min_dpi),
        "expected_icc": expected_icc,
        "failing_pages": failing,
        "pages": pages,
    }


def _aggregate_page(page_no: int, width_pt: float, height_pt: float,
                    candidates: list[dict], min_dpi: float,
                    expected_icc: str) -> dict:
    """Veredicto de página sobre TODAS las imágenes significativas.

    ``candidates``: dicts con dpi (real, sin redondear), channels,
    has_icc, icc_key y coverage (fracción de página cubierta al colocar).
    Mandan las de coverage >= _SIGNIFICANT_COVERAGE; si ninguna llega,
    manda la de mayor cobertura (página con una sola imagen pequeña).
    La página exige: todas las significativas CMYK, DPI real >= min_dpi
    (sin redondear antes de comparar) y, si se espera ICC, perfil ICC
    real (/ICCBased) en todas ellas — un /DeviceCMYK pelón no aprueba —
    cuyo nombre además coincida con ``expected_icc`` (SWOP ≠ FOGRA39).
    """
    from autocarta.exporter.post_validator import _name_ok

    page_area = width_pt * height_pt
    sig = [c for c in candidates
           if page_area > 0 and c.get("coverage", 0.0) >= _SIGNIFICANT_COVERAGE]
    if not sig and candidates:
        best_cov = max(c.get("coverage", 0.0) for c in candidates)
        sig = [c for c in candidates if c.get("coverage", 0.0) == best_cov]
    has_image = bool(candidates)
    if sig:
        raw_dpi = min(float(c.get("dpi") or 0.0) for c in sig)
        is_cmyk = all(int(c.get("channels") or 0) == 4 for c in sig)
        channels = next((int(c.get("channels") or 0) for c in sig
                         if int(c.get("channels") or 0) != 4), 4)
        has_icc = all(bool(c.get("has_icc")) for c in sig)
        icc_keys = {c.get("icc_key") for c in sig if c.get("has_icc")}
        icc_objects = len(icc_keys)
        icc_names = [str(c.get("icc_name") or "") for c in sig
                     if c.get("has_icc")]
    else:
        raw_dpi, channels, is_cmyk = 0.0, 0, False
        has_icc, icc_objects = False, 0
        icc_names = []
    icc_name = icc_names[0] if icc_names else ""
    dpi = _floor2(raw_dpi)
    # Sin redondeo antes de comparar: 249.96 < 250 debe fallar.
    icc_missing = bool(str(expected_icc or "").strip()) and has_image \
        and not has_icc
    icc_mismatch = bool(str(expected_icc or "").strip()) and has_image \
        and has_icc and not all(
            _name_ok(name, expected_icc) for name in icc_names)
    ok = bool(has_image and raw_dpi >= float(min_dpi) and is_cmyk
              and not icc_missing and not icc_mismatch)
    return {
        "page": page_no,
        "width_pt": round(width_pt, 2),
        "height_pt": round(height_pt, 2),
        "effective_dpi": dpi,
        "is_cmyk": bool(is_cmyk),
        "has_icc": bool(has_icc),
        "icc_name": icc_name,
        "icc_mismatch": bool(icc_mismatch),
        "icc_objects": icc_objects,
        "ok": ok,
        "issue": "" if ok else _page_issue(
            page_no, dpi, is_cmyk, channels, has_image,
            float(min_dpi), expected_icc, icc_missing=icc_missing,
            icc_mismatch=icc_mismatch, icc_name=icc_name),
    }


def _pages_with_fitz(doc, min_dpi: float, expected_icc: str) -> list[dict]:
    from autocarta.exporter.post_validator import (
        _fitz_icc_xref, _fitz_image_channels, _icc_name)

    pages: list[dict] = []
    icc_name_cache: dict[int, str] = {}
    for page_no, page in enumerate(doc, start=1):
        mb = page.mediabox
        width_pt = float(mb.x1 - mb.x0)
        height_pt = float(mb.y1 - mb.y0)
        page_area = width_pt * height_pt
        # Matriz afín por colocación: columnas = ejes reales de la
        # imagen; con rotación 90° el bbox cruza los ejes.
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
        candidates: list[dict] = []
        for im in page.get_images(full=True):
            xref, pix_w, pix_h = int(im[0]), int(im[2]), int(im[3])
            if pix_w <= 0 or pix_h <= 0:
                continue
            channels = int(_fitz_image_channels(doc, xref, im[5])
                           if len(im) > 5 else 0)
            try:
                icc_xref = _fitz_icc_xref(doc, xref)
            except Exception:
                icc_xref = None
            icc_name = ""
            if icc_xref is not None:
                if icc_xref not in icc_name_cache:
                    try:
                        icc_name_cache[icc_xref] = _icc_name(
                            doc.xref_stream(icc_xref))
                    except Exception:
                        icc_name_cache[icc_xref] = ""
                icc_name = icc_name_cache[icc_xref]
            # (dpi, área colocada pt²) por colocación de esta imagen.
            placed: list[tuple[float, float]] = []
            for mat in transforms_by_xref.get(xref) or []:
                try:
                    a, b, c, d = (float(v) for v in mat[:4])
                except Exception:
                    continue
                len_x, len_y = math.hypot(a, b), math.hypot(c, d)
                if len_x <= 0 or len_y <= 0:
                    continue
                dpi = min(pix_w / (len_x / 72.0), pix_h / (len_y / 72.0))
                placed.append((float(dpi), abs(a * d - b * c)))
            if not placed:
                try:
                    rects = page.get_image_rects(xref)
                except Exception:
                    rects = []
                if not rects:
                    rects = [mb]
                for rect in rects:
                    placed_w = float(rect.x1 - rect.x0)
                    placed_h = float(rect.y1 - rect.y0)
                    if placed_w <= 0 or placed_h <= 0:
                        continue
                    dpi = min(pix_w / (placed_w / 72.0),
                              pix_h / (placed_h / 72.0))
                    placed.append((float(dpi), placed_w * placed_h))
            for dpi, placed_area in placed:
                candidates.append({
                    "dpi": float(dpi),
                    "channels": channels,
                    "has_icc": icc_xref is not None,
                    "icc_name": icc_name,
                    "icc_key": ("fitz", icc_xref) if icc_xref is not None else None,
                    "coverage": (placed_area / page_area
                                 if page_area > 0 else 0.0),
                })
        pages.append(_aggregate_page(page_no, width_pt, height_pt,
                                     candidates, float(min_dpi), expected_icc))
    return pages


def _channels_from_cs_name(name: str) -> int:
    text = str(name or "").upper()
    if "CMYK" in text:
        return 4
    if "RGB" in text:
        return 3
    if "GRAY" in text or "GREY" in text:
        return 1
    return 0


def _pypdf_image_infos(page) -> dict:
    """name -> {pix_w, pix_h, channels, has_icc, icc_key, icc_name}."""
    from autocarta.exporter.post_validator import _icc_name

    infos: dict = {}
    try:
        resources = page.get("/Resources")
        resources = resources.get_object() if resources is not None else None
        xobjects = resources.get("/XObject") if resources is not None else None
        xobjects = xobjects.get_object() if xobjects is not None else None
    except Exception:
        return infos
    if not xobjects:
        return infos
    for name, ref in xobjects.items():
        try:
            obj = ref.get_object()
            if str(obj.get("/Subtype") or "") != "/Image":
                continue
            pix_w = int(obj.get("/Width") or 0)
            pix_h = int(obj.get("/Height") or 0)
            if pix_w <= 0 or pix_h <= 0:
                continue
            cs = obj.get("/ColorSpace")
            cs = cs.get_object() if hasattr(cs, "get_object") else cs
            channels, has_icc, icc_key, icc_name = 0, False, None, ""
            if isinstance(cs, (list, tuple)) and cs:
                first = str(cs[0].get_object()
                            if hasattr(cs[0], "get_object") else cs[0])
                if first == "/ICCBased" and len(cs) >= 2:
                    icc_obj = cs[1].get_object()
                    has_icc = True
                    icc_key = ("pypdf", getattr(icc_obj, "indirect_reference", None)
                               and icc_obj.indirect_reference.idnum or id(icc_obj))
                    try:
                        channels = int(icc_obj.get("/N") or 0)
                    except Exception:
                        channels = 0
                    try:
                        icc_name = _icc_name(icc_obj.get_data())
                    except Exception:
                        icc_name = ""
                elif first == "/Indexed" and len(cs) >= 2:
                    base = cs[1].get_object() \
                        if hasattr(cs[1], "get_object") else cs[1]
                    channels = _channels_from_cs_name(str(base))
                else:
                    channels = _channels_from_cs_name(first)
            else:
                channels = _channels_from_cs_name(str(cs or ""))
            infos[str(name)] = {
                "pix_w": pix_w, "pix_h": pix_h, "channels": channels,
                "has_icc": has_icc, "icc_key": icc_key, "icc_name": icc_name,
            }
        except Exception:
            continue
    return infos


def _mat_concat(outer, inner):
    """outer ∘ inner (columnas): aplica inner y luego outer."""
    a1, b1, c1, d1, e1, f1 = outer
    a2, b2, c2, d2, e2, f2 = inner
    return (a1 * a2 + c1 * b2, b1 * a2 + d1 * b2,
            a1 * c2 + c1 * d2, b1 * c2 + d1 * d2,
            a1 * e2 + c1 * f2 + e1, b1 * e2 + d1 * f2 + f1)


def _pypdf_placements(page, infos: dict) -> dict:
    """name -> [(len_x_pt, len_y_pt, area_pt2)] siguiendo q/Q/cm/Do.

    Los largos son hypot de cada columna de la matriz ``cm`` (ejes
    reales de la imagen), no el bbox: con rotación 90° el bbox cruza
    los ejes y el DPI saldría al revés. El área es |det| de la matriz.

    shortcut: no desciende a Form XObjects; si una imagen no aparece
    colocada, el llamador la trata a tamaño de página completa.
    """
    placements: dict[str, list] = {}
    try:
        from pypdf.generic import ContentStream
        contents = page.get_contents()
        if contents is None:
            return placements
        stream = ContentStream(contents, getattr(page, "pdf", None))
        operations = stream.operations
    except Exception:
        return placements
    ident = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    ctm, stack = ident, []
    for operands, operator in operations:
        op = operator.decode("latin-1") if isinstance(operator, bytes) \
            else str(operator)
        if op == "q":
            stack.append(ctm)
        elif op == "Q":
            if stack:
                ctm = stack.pop()
        elif op == "cm" and len(operands) >= 6:
            try:
                m = tuple(float(v) for v in operands[:6])
            except Exception:
                continue
            ctm = _mat_concat(m, ctm)
        elif op == "Do" and operands:
            name = str(operands[0])
            if name not in infos:
                continue
            a, b, c, d, _e, _f = ctm
            len_x_pt = math.hypot(a, b)
            len_y_pt = math.hypot(c, d)
            if len_x_pt > 0 and len_y_pt > 0:
                placements.setdefault(name, []).append(
                    (len_x_pt, len_y_pt, abs(a * d - b * c)))
    return placements


def _pages_with_pypdf(pdf_path, min_dpi: float, expected_icc: str) -> list[dict]:
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    pages: list[dict] = []
    for page_no, page in enumerate(reader.pages, start=1):
        box = page.mediabox
        width_pt = float(box.width)
        height_pt = float(box.height)
        page_area = width_pt * height_pt
        candidates: list[dict] = []
        infos = _pypdf_image_infos(page)
        placements = _pypdf_placements(page, infos) if infos else {}
        for name, info in infos.items():
            placed_list = placements.get(name) or [
                (width_pt, height_pt, width_pt * height_pt)]
            for len_x_pt, len_y_pt, placed_area in placed_list:
                if len_x_pt <= 0 or len_y_pt <= 0:
                    continue
                dpi = min(info["pix_w"] / (len_x_pt / 72.0),
                          info["pix_h"] / (len_y_pt / 72.0))
                candidates.append({
                    "dpi": float(dpi),
                    "channels": info["channels"],
                    "has_icc": info["has_icc"],
                    "icc_name": info.get("icc_name", ""),
                    "icc_key": info["icc_key"],
                    "coverage": (placed_area / page_area
                                 if page_area > 0 else 0.0),
                })
        if not candidates:
            # Sin /Resources legible: último recurso, API page.images.
            try:
                images = list(page.images)
            except Exception:
                images = []
            for img in images:
                pix_w = int(getattr(img, "width", 0) or 0)
                pix_h = int(getattr(img, "height", 0) or 0)
                if pix_w <= 0 or pix_h <= 0:
                    continue
                dpi = min(pix_w / (width_pt / 72.0) if width_pt > 0 else 0.0,
                          pix_h / (height_pt / 72.0) if height_pt > 0 else 0.0)
                candidates.append({
                    "dpi": float(dpi),
                    "channels": _channels_from_cs_name(
                        str(getattr(img, "color_space", "") or "")),
                    "has_icc": False,
                    "icc_name": "",
                    "icc_key": None,
                    "coverage": 1.0,
                })
        pages.append(_aggregate_page(page_no, width_pt, height_pt,
                                     candidates, float(min_dpi), expected_icc))
    return pages


def evaluate_pdf_print_readiness(pdf_path: str | Path, *,
                                 min_dpi: float = 250.0,
                                 expected_icc: str = "Coated FOGRA39") -> dict:
    """Clasifica un PDF terminado, página por página, para imprenta o revisión."""
    pdf_name = _basename(pdf_path)
    pages: list[dict] | None = None
    try:
        import pymupdf as fitz
    except ImportError:  # pragma: no cover - PyMuPDF es dependencia aprobada
        try:
            import fitz  # type: ignore[no-redef]
        except ImportError:
            fitz = None  # type: ignore[assignment]
    if fitz is not None:
        doc = None
        try:
            doc = fitz.open(str(pdf_path))
            pages = _pages_with_fitz(doc, float(min_dpi), expected_icc)
        except Exception:
            pages = None
        finally:
            if doc is not None:
                doc.close()
    if pages is None:
        try:
            pages = _pages_with_pypdf(pdf_path, float(min_dpi), expected_icc)
        except Exception:
            return _result(pdf_name, [], float(min_dpi), expected_icc)
    return _result(pdf_name, pages, float(min_dpi), expected_icc)


def _fecha_legible(now: datetime) -> str:
    return "%d de %s de %d, %02d:%02d" % (
        now.day, _MESES[now.month - 1], now.year, now.hour, now.minute)


def _file_label(entry) -> tuple[str, str, object]:
    """(nombre base, tipo, tamaño) sin rutas absolutas, de dict o texto."""
    if isinstance(entry, dict):
        raw = entry.get("path") or entry.get("name") or entry.get("file") or ""
        return _basename(raw), str(entry.get("type") or ""), entry.get("size")
    return _basename(entry), "", None


def _atomic_write(path: Path, write_fn, *, encoding: str = "utf-8",
                  newline: str | None = None) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent),
                                    prefix=".%s." % path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as fh:
            write_fn(fh)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


def write_delivery_sheet(out_dir: str | Path, *, version: str, brand: str,
                         category: str, pages: list[str], engine: str,
                         icc_profile: str, files: list[dict],
                         warnings: list[str], batch_id: int | None = None,
                         excel_source: str = "",
                         pending_notes: list[str] | None = None,
                         print_readiness: dict | None = None) -> dict:
    """Escribe ``Entrega_Resumen.txt`` y ``.csv`` (atómicos, sin rutas absolutas)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    fecha = _fecha_legible(now)
    page_labels = [_sin_rutas_absolutas(p) for p in (pages or []) if str(p).strip()]
    file_rows = [_file_label(f) for f in (files or [])]
    file_rows = [r for r in file_rows if r[0]]
    clean_warnings = [_sin_rutas_absolutas(w) for w in (warnings or []) if str(w).strip()]
    clean_pending = [_sin_rutas_absolutas(p) for p in (pending_notes or [])
                     if str(p).strip()]
    excel_name = _basename(excel_source)

    pr = print_readiness or {}
    failing = [p for p in (pr.get("failing_pages") or []) if isinstance(p, dict)]
    if pr.get("tier") == "print_ready":
        estado_corto = "Listo para imprenta"
        estado_label = _LABEL_READY
    elif pr:
        estado_corto = "Solo revisión"
        estado_label = str(pr.get("label") or _LABEL_REVIEW)
    else:
        estado_corto = "Sin PDF evaluado"
        estado_label = estado_corto

    lines = [
        "HOJA DE ENTREGA",
        "===============",
        "",
        "Versión: %s" % _sin_rutas_absolutas(version),
        "Fecha: %s" % fecha,
        "Sucursal / categoría: %s / %s" % (
            _sin_rutas_absolutas(brand), _sin_rutas_absolutas(category)),
        "Páginas: %s" % (", ".join(page_labels) if page_labels
                         else "Sin páginas registradas"),
        "Motor: %s" % _sin_rutas_absolutas(engine),
        "Perfil ICC: %s" % _sin_rutas_absolutas(icc_profile),
    ]
    if excel_name:
        lines.append("Excel fuente: %s" % excel_name)
    lines.append("Estado del PDF: %s — %s" % (estado_corto, estado_label))
    if pr.get("tier") == "print_ready":
        lines.append("  Todas las páginas en CMYK con DPI efectivos "
                     "suficientes (mínimo: %.0f DPI)." % float(
                         pr.get("min_effective_dpi") or 0.0))
    for p in failing:
        lines.append("  %s" % _sin_rutas_absolutas(p.get("issue") or ""))
    lines += ["", "Archivos generados:"]
    if file_rows:
        for name, ftype, size in file_rows:
            extra = []
            if ftype:
                extra.append(ftype)
            if isinstance(size, (int, float)) and size:
                extra.append("%.1f KB" % (float(size) / 1024.0))
            lines.append("- %s%s" % (name, (" (%s)" % ", ".join(extra)) if extra else ""))
    else:
        lines.append("- (sin archivos)")
    lines.append("")
    lines.append("Lote para deshacer: %s" % (
        batch_id if batch_id is not None else "sin lote asociado"))
    lines += ["", "Avisos:"]
    lines += (["- %s" % w for w in clean_warnings] or ["- Ninguno."])
    lines += ["", "Pendientes:"]
    lines += (["- %s" % p for p in clean_pending] or ["- Ninguno."])
    lines.append("")

    txt_path = out / "Entrega_Resumen.txt"
    csv_path = out / "Entrega_Resumen.csv"

    def _write_txt(fh):
        fh.write("\n".join(lines))

    _atomic_write(txt_path, _write_txt)

    rows: list[tuple[str, str]] = [
        ("version", str(version or "")),
        ("fecha", fecha),
        ("sucursal", _sin_rutas_absolutas(brand)),
        ("categoria", _sin_rutas_absolutas(category)),
        ("paginas", "; ".join(page_labels)),
        ("motor", _sin_rutas_absolutas(engine)),
        ("perfil_icc", _sin_rutas_absolutas(icc_profile)),
        ("excel_fuente", excel_name),
        ("estado_pdf", estado_label),
        ("tier_pdf", str(pr.get("tier") or "")),
        ("dpi_minimo_efectivo", str(pr.get("min_effective_dpi") or "")),
        ("lote_para_deshacer", "" if batch_id is None else str(batch_id)),
        ("total_archivos", str(len(file_rows))),
    ]
    for idx, (name, ftype, _size) in enumerate(file_rows, start=1):
        rows.append(("archivo_%d" % idx, name + ((" (%s)" % ftype) if ftype else "")))
    for idx, p in enumerate(failing, start=1):
        rows.append(("pagina_con_fallo_%d" % idx,
                     _sin_rutas_absolutas(p.get("issue") or "")))
    for idx, w in enumerate(clean_warnings, start=1):
        rows.append(("aviso_%d" % idx, w))
    for idx, p in enumerate(clean_pending, start=1):
        rows.append(("pendiente_%d" % idx, p))

    def _write_csv(fh):
        writer = csv.writer(fh)
        writer.writerow(["campo", "valor"])
        writer.writerows(rows)

    _atomic_write(csv_path, _write_csv, encoding="utf-8-sig", newline="")
    return {"txt_path": str(txt_path), "csv_path": str(csv_path),
            "txt_name": "Entrega_Resumen.txt", "csv_name": "Entrega_Resumen.csv"}
