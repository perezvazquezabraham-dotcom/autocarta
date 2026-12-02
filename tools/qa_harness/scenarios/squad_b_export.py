"""Escuadrón B — Exportación e Imprenta 300 DPI (Fábrica de QA Visual, Fase 2).

Cinco workers aislados, sin Photoshop y sin tocar ``01_AUTOCARTA_APP`` ni los
maestros originales. Devuelve 5 ``OracleResult`` con el mismo contrato que
``tools/qa_harness/oracles.py``.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from typing import TypedDict

import numpy as np
from PIL import Image

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools.qa_harness.bridge_harness import IsolatedWorkspace  # noqa: E402

SQUAD_ID = "B"
SQUAD_NAME = "Exportación e Imprenta 300 DPI"

_TEMPLATE_COMIDAS = 18          # Cartas Comidas 2027-MVC (1-5).tif · Puebla
_TEMPLATE_BEBIDAS = 25          # Carta Bebidas MVC 2027-TRABAJO.tif · Puebla
_SLUG_COMIDAS = "cartas_comidas_2027_mvc_1_5"
_SLUG_BEBIDAS = "carta_bebidas_mvc_2027_trabajo"
_CATEGORY = "General"
_ICC = "Coated FOGRA39"


class OracleResult(TypedDict):
    name: str
    ok: bool
    summary: str
    failures: list[str]
    metrics: dict


def _result(name: str, ok: bool, summary: str, failures: list[str], metrics: dict) -> OracleResult:
    return {"name": name, "ok": bool(ok), "summary": summary,
            "failures": list(failures), "metrics": metrics}


def _dest(root: str, label: str) -> str:
    path = os.path.join(root, label)
    os.makedirs(path, exist_ok=True)
    return path


def _export(bridge, template_ids, formats: dict, dest: str, output_file: str | None = None) -> dict:
    """Envoltorio del único endpoint real de exportación del bridge."""
    opts = {"jpg": True, "pdf_cmyk": False, "tif_editable": False}
    opts.update(formats)
    return bridge.export_formats(list(template_ids), _CATEGORY, opts, _ICC, dest, output_file)


def _jpg(res: dict, page_no: int | None = None) -> str:
    for f in (res.get("files") or []):
        if f.get("type") == "review_jpg" and (page_no is None or int(f.get("page") or 0) == page_no):
            return str(f["path"])
    hits = glob.glob(os.path.join(res.get("out_dir") or "", "**", "*.jpg"), recursive=True)
    return sorted(hits)[0] if hits else ""


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _save_crop(image: Image.Image, path: str, box: tuple[int, int, int, int] | None = None) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if box is None:
        box = (350, 250, min(2400, image.width), min(2100, image.height))
    image.crop(box).resize((820, 740)).save(path)


def _ink_mask(img: np.ndarray, threshold: int = 150) -> np.ndarray:
    """Tinta oscura (texto/precio) por umbral de luminancia."""
    return np.asarray(img).mean(axis=2) < threshold


def _ink_bands(ink: np.ndarray, x0: int, x1: int, y0: int, y1: int,
               min_ink: int, max_gap: int, min_height: int) -> list[tuple[int, int]]:
    """Franjas verticales (y_ini, y_fin) con >= min_ink px de tinta por fila.

    Une huecos <= max_gap y descarta franjas más bajas que min_height para no
    contar ruido de antialiasing.
    """
    rows = ink[y0:y1, x0:x1].sum(axis=1) >= min_ink
    ys = np.flatnonzero(rows)
    if ys.size == 0:
        return []
    bands: list[tuple[int, int]] = []
    start = prev = int(ys[0])
    for y in ys[1:]:
        y = int(y)
        if y - prev > max_gap:
            bands.append((start + y0, prev + y0))
            start = y
        prev = y
    bands.append((start + y0, prev + y0))
    return [b for b in bands if b[1] - b[0] + 1 >= min_height]


def _full_dims(ws: str, slug: str) -> tuple[int, int]:
    mpath = os.path.join(ws, "compiled", slug, "manifest.json")
    with open(mpath, encoding="utf-8") as fh:
        man = json.load(fh)
    return int(man.get("source_width") or 0), int(man.get("source_height") or 0)


def _check_print_pdf(res: dict, expected: tuple[int, int], label: str,
                     failures: list[str], metrics: dict) -> None:
    """El PDF es el artefacto de imprenta: bits full-res y caja física a 300 DPI."""
    pdfs = [f for f in (res.get("files") or []) if f.get("type") == "print_pdf"]
    if not pdfs:
        failures.append(f"{label}: no se generó PDF de imprenta")
        return
    path = str(pdfs[0]["path"])
    with open(path, "rb") as fh:
        head = fh.read(8 << 20)
    w = re.findall(rb"/Width\s+(\d+)", head)
    h = re.findall(rb"/Height\s+(\d+)", head)
    dims = (int(w[0]), int(h[0])) if (w and h) else (0, 0)
    size = os.path.getsize(path)
    metrics[label + "_pdf_size"] = list(dims)
    metrics[label + "_pdf_expected"] = list(expected)
    metrics[label + "_pdf_bytes"] = size
    if dims != expected:
        failures.append(f"{label}: PDF {dims[0]}x{dims[1]} no coincide con 300 DPI "
                        f"full-res {expected[0]}x{expected[1]}")
    if size <= 10 * 1024:
        failures.append(f"{label}: PDF de solo {size} bytes (<=10 KB)")
    box = re.findall(rb"/MediaBox\s*\[\s*([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)", head)
    if box:
        wpt, hpt = float(box[0][2]) - float(box[0][0]), float(box[0][3]) - float(box[0][1])
        dpi = (dims[0] / (wpt / 72.0), dims[1] / (hpt / 72.0)) if (dims[0] and wpt and hpt) else (0, 0)
        metrics[label + "_pdf_dpi"] = [round(dpi[0], 1), round(dpi[1], 1)]
        if abs(dpi[0] - 300.0) > 1.0 or abs(dpi[1] - 300.0) > 1.0:
            failures.append(f"{label}: PDF a {dpi[0]:.1f}x{dpi[1]:.1f} DPI, esperado 300x300")


def _dish_x_limit(ws: str, img_w: int) -> tuple[int, int]:
    """Frontera platos/fotos vs columna de precios, en pixeles JPG y full-res."""
    with open(os.path.join(ws, "compiled", _SLUG_COMIDAS, "manifest.json"), encoding="utf-8") as fh:
        man = json.load(fh)
    src_w = int(man.get("source_width") or 0)
    preview_w = int(man.get("width") or 0)
    page = next((p for p in (man.get("pages") or []) if p.get("slug") == "pag1"), {})
    layers = page.get("price_layers") or []
    left_preview = float((layers[0].get("bbox") or {}).get("left") or 0) if layers else 0
    left_full = left_preview * src_w / preview_w if preview_w and src_w else 0
    full = min(1870, left_full - 100) if left_full else min(1870, src_w or img_w)
    jpg = int(round(full * img_w / src_w)) if src_w else min(img_w, full)
    return max(0, jpg), int(full)


# --------------------------------------------------------------------------- #
# B1 · Export de una página a 300 DPI: full-res, sin sangrado, sin manchas     #
# --------------------------------------------------------------------------- #
def _b1_single_page_300dpi_purity(app_dir: str, out_dir: str) -> OracleResult:
    name = "B1_single_page_300dpi_purity"
    failures: list[str] = []
    metrics: dict = {}
    fmt = {"page_slugs": ["pag1"], "pdf_cmyk": True}
    with IsolatedWorkspace(app_dir, compiled_slugs=[_SLUG_COMIDAS, _SLUG_BEBIDAS],
                           worker_name="b1_purity") as ws:
        from autocarta.webview_bridge import AutoCartaBridge
        bridge = AutoCartaBridge(workspace_dir=ws)
        tmp = tempfile.mkdtemp(prefix="autocarta_b1_")
        try:
            r1 = _export(bridge, [_TEMPLATE_COMIDAS], fmt, _dest(tmp, "pag1"))
            if not r1.get("ok"):
                return _result(name, False, f"Export pag1 falló: {r1.get('error')}",
                               [str(r1.get("error"))], {"bridge": r1})
            im1 = Image.open(_jpg(r1)).convert("RGB")
            a1 = np.asarray(im1)
            _save_crop(im1, os.path.join(out_dir, "B1_pag1_300dpi_crop.png"))
            metrics["pag1_review_jpg_size"] = [im1.width, im1.height]
            _check_print_pdf(r1, _full_dims(ws, _SLUG_COMIDAS), "pag1", failures, metrics)

            # (b) Anti-sangrado: la página suelta debe ser idéntica a la misma
            #     página dentro del export de la carta completa.
            rfull = _export(bridge, [_TEMPLATE_COMIDAS], {"pdf_cmyk": True}, _dest(tmp, "full"))
            if not rfull.get("ok"):
                failures.append(f"Export completo falló: {rfull.get('error')}")
            else:
                jfull = _jpg(rfull, 1)
                if not jfull:
                    failures.append("Export completo: no apareció el JPG de Pag 1")
                else:
                    imf = Image.open(jfull).convert("RGB")
                    if imf.size != im1.size:
                        failures.append(f"Pag 1 suelta {im1.size} != Pag 1 en carta completa {imf.size}")
                    else:
                        af = np.asarray(imf)
                        diff = np.abs(a1.astype(np.int16) - af.astype(np.int16)).max(axis=2)
                        bleed_px = int((diff > 5).sum())
                        metrics["bleed_px_vs_full_menu"] = bleed_px
                        if bleed_px:
                            failures.append(f"Pag 1 suelta difiere de la carta completa en {bleed_px} px "
                                            f"(posible sangrado de otro 'Pag N')")

            # Otras dos páginas reales (Comidas pag3 y Bebidas pag13).
            for label, tid, slug, page, crop in (
                ("pag3", _TEMPLATE_COMIDAS, _SLUG_COMIDAS, "pag3", "B1_pag3_300dpi_crop.png"),
                ("pag13", _TEMPLATE_BEBIDAS, _SLUG_BEBIDAS, "pag13", "B1_bebidas_pag13_300dpi_crop.png"),
            ):
                rex = _export(bridge, [tid], {"page_slugs": [page], "pdf_cmyk": True},
                              _dest(tmp, label))
                if not rex.get("ok"):
                    failures.append(f"Export {page} falló: {rex.get('error')}")
                    continue
                imx = Image.open(_jpg(rex)).convert("RGB")
                _save_crop(imx, os.path.join(out_dir, crop))
                _check_print_pdf(rex, _full_dims(ws, slug), page, failures, metrics)

            # (c) Zona de platos/fotos intacta frente a la línea base sin
            #     MOVIMIENTO de ligas. Borrar el grupo entero NO es la base:
            #     también quita los deltas base y mueve todos los textos.
            db = os.path.join(ws, "data", "autocarta.sqlite")
            conn = sqlite3.connect(db)
            row = conn.execute(
                "SELECT group_id, payload_json FROM price_link_groups "
                "WHERE template_id=? AND page_slug='pag1' ORDER BY group_id LIMIT 1",
                (_TEMPLATE_COMIDAS,)).fetchone()
            if row is None:
                failures.append("Pag 1 no tiene price_link_groups: no se puede contrastar")
            else:
                payload = json.loads(row[1])
                for pair in payload.get("pairs") or []:
                    pair["dx_offset"] = 0.0
                    pair["dy_offset"] = 0.0
                    pair["price_dx_offset"] = 0.0
                conn.execute("UPDATE price_link_groups SET payload_json=? WHERE group_id=?",
                             (json.dumps(payload), row[0]))
                conn.commit()
            conn.close()
            rnl = _export(bridge, [_TEMPLATE_COMIDAS], fmt, _dest(tmp, "pag1_no_link_moves"))
            if not rnl.get("ok"):
                failures.append(f"Export línea base sin movimiento falló: {rnl.get('error')}")
            else:
                a2 = np.asarray(Image.open(_jpg(rnl)).convert("RGB"))
                if a2.shape != a1.shape:
                    failures.append(f"Línea base {a2.shape} != export con ligas {a1.shape}")
                else:
                    xlim, full_lim = _dish_x_limit(ws, a1.shape[1])
                    diff = np.abs(a1[:, :xlim].astype(np.int16) - a2[:, :xlim].astype(np.int16)).max(axis=2)
                    corrupted = int((diff > 5).sum())
                    metrics["dish_corrupted_px"] = corrupted
                    metrics["dish_x_limit_jpg"] = xlim
                    metrics["dish_x_limit_fullres"] = full_lim
                    if corrupted:
                        failures.append(f"Zona de platos/fotos (x<{xlim} JPG / {full_lim} full-res) "
                                        f"dañada en {corrupted} px")
        finally:
            bridge.close()
            shutil.rmtree(tmp, ignore_errors=True)
    summary = (f"PDF 300 DPI full-res en 3 páginas; 0 px de sangrado; "
               f"{metrics.get('dish_corrupted_px', '?')} px dañados en platos/fotos")
    return _result(name, not failures, summary if not failures else f"{len(failures)} falla(s) B1",
                   failures, metrics)


# --------------------------------------------------------------------------- #
# B2 · Carta completa en JPG + PDF, paginación y opciones de carpeta/paridad  #
# --------------------------------------------------------------------------- #
def _b2_full_menu_pdf_and_pairs(app_dir: str, out_dir: str) -> OracleResult:
    name = "B2_full_menu_pdf_and_pairs"
    failures: list[str] = []
    metrics: dict = {}
    with IsolatedWorkspace(app_dir, compiled_slugs=[_SLUG_COMIDAS], worker_name="b2_pdf") as ws:
        from autocarta.webview_bridge import AutoCartaBridge
        bridge = AutoCartaBridge(workspace_dir=ws)
        tmp = tempfile.mkdtemp(prefix="autocarta_b2_")
        try:
            expected_pages = len(json.load(open(
                os.path.join(ws, "compiled", _SLUG_COMIDAS, "manifest.json"),
                encoding="utf-8")).get("pages") or [])
            r = _export(bridge, [_TEMPLATE_COMIDAS],
                        {"jpg": True, "pdf_cmyk": True, "tif_editable": False},
                        _dest(tmp, "full"))
            if not r.get("ok"):
                return _result(name, False, f"Export JPG+PDF falló: {r.get('error')}",
                               [str(r.get("error"))], {"bridge": r})
            pdfs = [f for f in (r.get("files") or []) if f.get("type") == "print_pdf"]
            jpgs = [f for f in (r.get("files") or []) if f.get("type") == "review_jpg"]
            metrics["expected_pages"] = expected_pages
            metrics["jpg_count"] = len(jpgs)
            metrics["pdf_count"] = len(pdfs)
            if len(jpgs) != expected_pages:
                failures.append(f"{len(jpgs)} JPG, esperados {expected_pages}")
            if len(pdfs) != 1:
                failures.append(f"{len(pdfs)} PDF, esperado 1")
            if pdfs:
                pdf = str(pdfs[0]["path"])
                with open(pdf, "rb") as fh:
                    head = fh.read(5)
                size = os.path.getsize(pdf)
                metrics["pdf_header"] = repr(head)
                metrics["pdf_bytes"] = size
                metrics["pdf_pages"] = pdfs[0].get("pages")
                if head != b"%PDF-":
                    failures.append(f"PDF no empieza con %PDF: {head!r}")
                if size <= 10 * 1024:
                    failures.append(f"PDF de solo {size} bytes (<=10 KB)")
                if int(pdfs[0].get("pages") or 0) != expected_pages:
                    failures.append(f"PDF con {pdfs[0].get('pages')} páginas, esperadas {expected_pages}")
            blank = []
            for f in jpgs:
                arr = np.asarray(Image.open(str(f["path"])).convert("RGB"))
                if float(arr.std()) < 3.0 or len(np.unique(arr.reshape(-1, 3), axis=0)) < 20:
                    blank.append(os.path.basename(str(f["path"])))
            metrics["blank_jpgs"] = blank
            if blank:
                failures.append(f"JPG en blanco: {blank}")

            # split_even_odd del bridge = odd_even_mode="separate";
            # organize_by_menu = subcapeta por menú.
            r2 = _export(bridge, [_TEMPLATE_COMIDAS],
                         {"odd_even_mode": "separate", "organize_by_menu": True},
                         _dest(tmp, "split"))
            pairs: dict = {}
            if not r2.get("ok"):
                failures.append(f"Export par/impar falló: {r2.get('error')}")
            else:
                j2 = [str(f["path"]) for f in (r2.get("files") or [])
                      if f.get("type") == "review_jpg"]
                pairs["count"] = len(j2)
                pairs["parity_dirs"] = sorted({os.path.basename(os.path.dirname(p)) for p in j2})
                pairs["menu_dirs"] = sorted({
                    os.path.basename(os.path.dirname(os.path.dirname(p))) for p in j2})
                pairs["all_exist"] = all(os.path.isfile(p) for p in j2)
                if len(j2) != expected_pages or not pairs["all_exist"]:
                    failures.append(f"Par/impar: {len(j2)} JPG (esperados {expected_pages}) "
                                    f"o archivos inexistentes")
                if len(pairs["parity_dirs"]) != 2:
                    failures.append(f"odd_even_mode='separate' no separó en 2 carpetas: "
                                    f"{pairs['parity_dirs']}")
                if len(pairs["menu_dirs"]) != 1:
                    failures.append(f"organize_by_menu no creó una sola carpeta de menú: "
                                    f"{pairs['menu_dirs']}")
            metrics["split_even_odd_and_organize"] = pairs
        finally:
            bridge.close()
            shutil.rmtree(tmp, ignore_errors=True)
    return _result(name, not failures,
                   f"{metrics.get('jpg_count', 0)} JPG + PDF "
                   f"{metrics.get('pdf_pages', '?')} pág. ({metrics.get('pdf_bytes', 0)} bytes); "
                   f"par/impar {metrics.get('split_even_odd_and_organize', {}).get('parity_dirs', [])}"
                   if not failures else f"{len(failures)} falla(s) B2",
                   failures, metrics)


# --------------------------------------------------------------------------- #
# B3 · Ligas movidas de verdad: los píxeles se desplazan y el resto no        #
# --------------------------------------------------------------------------- #
def _b3_moved_links_300dpi(app_dir: str, out_dir: str) -> OracleResult:
    name = "B3_moved_links_300dpi"
    failures: list[str] = []
    metrics: dict = {}
    with IsolatedWorkspace(app_dir, compiled_slugs=[_SLUG_COMIDAS], worker_name="b3_moved") as ws:
        from autocarta.webview_bridge import AutoCartaBridge
        bridge = AutoCartaBridge(workspace_dir=ws)
        tmp = tempfile.mkdtemp(prefix="autocarta_b3_")
        try:
            fmt = {"page_slugs": ["pag1"]}
            r0 = _export(bridge, [_TEMPLATE_COMIDAS], fmt, _dest(tmp, "unshifted"))
            if not r0.get("ok"):
                return _result(name, False, f"Export sin mover falló: {r0.get('error')}",
                               [str(r0.get("error"))], {"bridge": r0})
            a0 = np.asarray(Image.open(_jpg(r0)).convert("RGB"))

            db = os.path.join(ws, "data", "autocarta.sqlite")
            conn = sqlite3.connect(db)
            row = conn.execute(
                "SELECT group_id, payload_json FROM price_link_groups "
                "WHERE template_id=? AND page_slug='pag1' ORDER BY group_id LIMIT 1",
                (_TEMPLATE_COMIDAS,)).fetchone()
            if row is None:
                conn.close()
                return _result(name, False, "Pag 1 no tiene price_link_groups que mover",
                               ["Sin grupos de ligas en pag1"], {})
            payload = json.loads(row[1])
            for pair in payload.get("pairs") or []:
                pair["dx_offset"] = float(pair.get("dx_offset") or 0.0) + 8.0
                pair["dy_offset"] = float(pair.get("dy_offset") or 0.0) + 6.0
                pair["price_dx_offset"] = float(pair.get("price_dx_offset") or 0.0) + 6.0
            conn.execute("UPDATE price_link_groups SET payload_json=? WHERE group_id=?",
                         (json.dumps(payload), row[0]))
            conn.commit()
            conn.close()
            metrics["shift"] = {"dx": 8, "dy": 6, "price_dx_offset": 6,
                                "group_id": row[0], "pairs": len(payload.get("pairs") or [])}

            r1 = _export(bridge, [_TEMPLATE_COMIDAS], fmt, _dest(tmp, "shifted"))
            if not r1.get("ok"):
                return _result(name, False, f"Export con ligas movidas falló: {r1.get('error')}",
                               [str(r1.get("error"))], {"bridge": r1})
            a1 = np.asarray(Image.open(_jpg(r1)).convert("RGB"))
            if a1.shape != a0.shape:
                return _result(name, False, f"Dimensiones cambiaron: {a0.shape} -> {a1.shape}",
                               ["El export con ligas movidas cambió de tamaño"], metrics)

            diff = np.abs(a0.astype(np.int16) - a1.astype(np.int16)).max(axis=2)
            mask = diff > 8
            ys, xs = np.where(mask)
            moved = int(len(xs))
            metrics["moved_px"] = moved
            metrics["max_diff"] = int(diff.max())
            if not moved:
                failures.append("0 px cambiaron tras mover las ligas: el ajuste se descartó "
                                "silenciosamente (escalado roto)")
            else:
                metrics["changed_bbox"] = [int(xs.min()), int(ys.min()),
                                           int(xs.max()), int(ys.max())]

            h, w = a0.shape[:2]
            s = w / 1000.0
            ink0, ink1 = _ink_mask(a0), _ink_mask(a1)
            y_top, y_bot = int(0.03 * h), int(0.78 * h)

            def _price_bands(img: np.ndarray) -> list[tuple[int, int]]:
                """Franjas de la columna de precios de PARA EMPEZAR ($119..$145).

                thr=110: solo cuenta tinta negra de precio; el vidrio y los
                medios tonos del dibujo ya no pasan como texto. La ventana
                y>=11.5% deja fuera el borde negro superior y el encabezado
                "PRECIO"; el filtro de altura relativa descarta líneas finas.
                """
                bands = _ink_bands(_ink_mask(img, 70),
                                   int(0.66 * w), int(0.77 * w),
                                   int(0.115 * h), int(0.35 * h),
                                   max(2, int(2 * s)), max(2, int(10 * s)),
                                   max(3, int(8 * s)))
                if not bands:
                    return []
                med = float(np.median([b[1] - b[0] + 1 for b in bands]))
                return [b for b in bands
                        if 0.7 * med <= (b[1] - b[0] + 1) <= 1.5 * med]

            # 1) Las 4 franjas de precio deben existir y moverse +6 px reales.
            bands0 = _price_bands(a0)
            bands1 = _price_bands(a1)
            metrics["price_bands"] = {"a0": bands0, "a1": bands1}
            if len(bands0) != 4 or len(bands1) != 4:
                failures.append(f"Columna de precios: {len(bands0)} franjas en a0 y "
                                f"{len(bands1)} en a1 (se esperaban 4)")
            else:
                c0 = np.array([(b[0] + b[1]) / 2.0 for b in bands0])
                c1 = np.array([(b[0] + b[1]) / 2.0 for b in bands1])
                expected_dy = 6.0 * s
                tol = max(3.0, 3.0 * s)
                shifts = [round(float(v), 1) for v in (c1 - c0)]
                metrics["price_dy_px"] = shifts
                bad = [i for i, v in enumerate(shifts) if abs(v - expected_dy) > tol]
                if bad:
                    failures.append(f"Precios {bad} se movieron {shifts} px en vertical; "
                                    f"esperado ~{expected_dy:.1f} ±{tol:.1f} (columna descuadrada)")
                d_space = [round(float(v), 1) for v in (np.diff(c1) - np.diff(c0))]
                metrics["price_spacing_delta_px"] = d_space
                if any(abs(v) > tol for v in d_space):
                    failures.append(f"Espaciado entre precios cambió {d_space} px "
                                    f"(máx {tol:.1f}): la columna explotó o se encimó")

            # 2) Nada de manchas/bandas fuera de las filas de platillos y precios.
            dish_x1 = int(0.65 * w)
            dish_bands = _ink_bands(ink0, int(0.02 * w), dish_x1, y_top, y_bot,
                                    max(4, int(0.01 * dish_x1)), max(2, int(10 * s)),
                                    max(3, int(5 * s)))
            pad = max(4, int(9 * s))
            allowed = np.zeros(h, dtype=bool)
            for b0, b1 in list(dish_bands) + list(bands0):
                allowed[max(0, b0 - pad):min(h, b1 + pad + 1)] = True
            unexpected = int((mask & ~allowed[:, None]).sum())
            limit = max(1, int(0.002 * mask.size))
            metrics["unexpected_px"] = unexpected
            metrics["unexpected_limit_px"] = limit
            if unexpected > limit:
                failures.append(f"{unexpected} px cambiaron fuera de las filas de "
                                f"platillos/precios (límite {limit} = 0.2%): fotos o "
                                f"texto manchados/arrastrados")

            # 3) La tinta de los platillos (x < 0.65w) no se pierde ni se duplica.
            ink_left0 = int(ink0[y_top:y_bot, :dish_x1].sum())
            ink_left1 = int(ink1[y_top:y_bot, :dish_x1].sum())
            ink_tol = max(50, int(ink_left0 * 0.03))
            metrics["dish_ink"] = [ink_left0, ink_left1]
            if abs(ink_left1 - ink_left0) > ink_tol:
                failures.append(f"Tinta de platillos {ink_left0} -> {ink_left1} px "
                                f"(tolerancia {ink_tol}): títulos cortados, duplicados "
                                f"o tapados")

            # 4) Recorte lado a lado de PARA EMPEZAR (platillos + precios + copa).
            rows = dish_bands or bands0 or [(int(0.10 * h), int(0.70 * h))]
            crop_top = max(0, min(b[0] for b in rows) - int(40 * s))
            crop_bot = min(h, max(max(b[1] for b in rows) + int(40 * s), int(0.80 * h)))
            box = (0, crop_top, min(w, int(0.92 * w)), crop_bot)
            c0_img = Image.fromarray(a0).crop(box)
            c1_img = Image.fromarray(a1).crop(box)
            gap = max(6, int(8 * s))
            pair = Image.new("RGB", (c0_img.width * 2 + gap, c0_img.height), (255, 255, 255))
            pair.paste(c0_img, (0, 0))
            pair.paste(c1_img, (c0_img.width + gap, 0))
            if pair.width > 2600:
                k = 2600.0 / pair.width
                pair = pair.resize((int(pair.width * k), int(pair.height * k)))
            os.makedirs(out_dir, exist_ok=True)
            metrics["crop_box"] = list(box)
            pair.save(os.path.join(out_dir, "B3_moved_links_crop.png"))

            # La foto inferior (fuera del bloque de platillos) no debe cambiar.
            bottom_start = int(h * 0.78)
            bottom_changed = int(mask[bottom_start:, :].sum())
            metrics["bottom_region_y0"] = bottom_start
            metrics["bottom_changed_px"] = bottom_changed
            if bottom_changed:
                failures.append(f"Zona de fotos inferior (y>={bottom_start}) cambió en "
                                f"{bottom_changed} px al mover las ligas")
        finally:
            bridge.close()
            shutil.rmtree(tmp, ignore_errors=True)
    return _result(name, not failures,
                   f"{metrics.get('moved_px', 0)} px movidos de verdad "
                   f"(bbox={metrics.get('changed_bbox')}); foto inferior "
                   f"{metrics.get('bottom_changed_px', '?')} px cambiados"
                   if not failures else f"{len(failures)} falla(s) B3",
                   failures, metrics)


# --------------------------------------------------------------------------- #
# B4 · Idempotencia byte-a-byte + escudo de maestros                          #
# --------------------------------------------------------------------------- #
def _b4_idempotency_and_master_shield(app_dir: str, out_dir: str) -> OracleResult:
    name = "B4_idempotency_and_master_shield"
    failures: list[str] = []
    metrics: dict = {}
    with IsolatedWorkspace(app_dir, compiled_slugs=[_SLUG_COMIDAS], worker_name="b4_shield") as ws:
        from autocarta.webview_bridge import AutoCartaBridge
        bridge = AutoCartaBridge(workspace_dir=ws)
        tmp = tempfile.mkdtemp(prefix="autocarta_b4_")
        try:
            fmt = {"page_slugs": ["pag1"], "pdf_cmyk": True}
            r1 = _export(bridge, [_TEMPLATE_COMIDAS], fmt, _dest(tmp, "run1"))
            r2 = _export(bridge, [_TEMPLATE_COMIDAS], fmt, _dest(tmp, "run2"))
            if not (r1.get("ok") and r2.get("ok")):
                failures.append(f"Export idempotencia falló: {r1.get('error')} / {r2.get('error')}")
            else:
                for kind in ("review_jpg", "print_pdf"):
                    p1 = next((str(f["path"]) for f in r1["files"] if f.get("type") == kind), "")
                    p2 = next((str(f["path"]) for f in r2["files"] if f.get("type") == kind), "")
                    if not (p1 and p2):
                        failures.append(f"Idempotencia: falta {kind} en algún export")
                        continue
                    h1, h2 = _sha256(p1), _sha256(p2)
                    metrics[kind + "_sha256"] = [h1, h2]
                    if h1 != h2:
                        failures.append(f"{kind} NO determinista: SHA {h1[:12]} != {h2[:12]}")
        finally:
            bridge.close()

        # Escudo: maestro falso dentro del workspace aislado (nunca un original real).
        fake_root = os.path.join(ws, "masters_fake")
        os.makedirs(fake_root, exist_ok=True)
        rel = "Cartas Comidas 2027-MVC (1-5).tif"
        dummy = os.path.join(fake_root, rel)
        with open(dummy, "wb") as fh:
            fh.write(b"FAKE MASTER - AUTOCARTA QA - NO MODIFICAR\n" * 16)
        db = os.path.join(ws, "data", "autocarta.sqlite")
        conn = sqlite3.connect(db)
        conn.execute("UPDATE templates SET file_path=?, rel_path=? WHERE id=?",
                     (dummy, rel, _TEMPLATE_COMIDAS))
        conn.commit()
        conn.close()
        cfg_path = os.path.join(ws, "config.json")
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["masters_root"] = fake_root
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
        before_hash = _sha256(dummy)
        before_names = set(os.listdir(fake_root))

        bridge2 = AutoCartaBridge(workspace_dir=ws)
        try:
            # (b1) Sobrescribir el maestro directamente: debe bloquearse en español.
            rb = bridge2.export_formats([_TEMPLATE_COMIDAS], _CATEGORY,
                                        {"jpg": True, "pdf_cmyk": False, "tif_editable": False},
                                        _ICC, None, dummy)
            err = str(rb.get("error") or "")
            metrics["master_file_block"] = {"ok": rb.get("ok"), "blocked": rb.get("blocked"),
                                            "error": err[:300]}
            if rb.get("ok") or not rb.get("blocked") or not re.search(
                    r"bloquead|maestro|protegid", err, re.IGNORECASE):
                failures.append(f"Export sobre el maestro no fue rechazado en español: {rb}")
            if _sha256(dummy) != before_hash:
                failures.append("El archivo maestro fue modificado por el export")

            # (b2) Exportar DENTRO de la carpeta de maestros: también debe rechazarse.
            rd = _export(bridge2, [_TEMPLATE_COMIDAS], {"page_slugs": ["pag1"]}, fake_root)
            new_names = sorted(set(os.listdir(fake_root)) - before_names)
            metrics["master_folder_block"] = {"ok": rd.get("ok"), "error": str(rd.get("error"))[:300],
                                              "new_entries": new_names}
            if rd.get("ok") or new_names:
                failures.append(
                    "AutoCarta aceptó exportar dentro de la carpeta de maestros "
                    f"(ok={rd.get('ok')}, nuevos={new_names}): la protección solo mira "
                    "el nombre exacto del archivo, no la carpeta")
            if _sha256(dummy) != before_hash:
                failures.append("El archivo maestro fue modificado al exportar en su carpeta")
            for extra in new_names:
                shutil.rmtree(os.path.join(fake_root, extra), ignore_errors=True)
        finally:
            bridge2.close()
            shutil.rmtree(tmp, ignore_errors=True)
    return _result(name, not failures,
                   "Export byte-idéntico (JPG+PDF) y maestros intactos; rechazo en español"
                   if not failures else f"{len(failures)} falla(s) B4",
                   failures, metrics)


# --------------------------------------------------------------------------- #
# B5 · PDF de preimprenta: sangrado, marcas de corte/registro y página        #
# --------------------------------------------------------------------------- #
_MM_TO_PT = 72.0 / 25.4
_B5_BLEED_MM = 3.0
_B5_BLEED_PT = 6.0 * _MM_TO_PT           # sangrado total (2 lados de 3 mm)


def _pdf_files(res: dict, kind: str) -> list[dict]:
    return [f for f in (res.get("files") or []) if f.get("type") == kind]


def _pdf_probe(path: str) -> dict:
    """Cajas reales del PDF en puntos (MediaBox/BleedBox/TrimBox) + texto."""
    import fitz
    with fitz.open(path) as doc:
        page = doc[0]
        med, ble, tri = page.mediabox, page.bleedbox, page.trimbox
        return {"pages": doc.page_count,
                "media": [round(med.width, 3), round(med.height, 3)],
                "bleed": [round(ble.width, 3), round(ble.height, 3)],
                "trim": [round(tri.width, 3), round(tri.height, 3)],
                "drawings": len(page.get_drawings()),
                "text": page.get_text()}


def _pdf_png(path: str, png_path: str, dpi: int, corner_px: int = 0) -> None:
    """Render del PDF exportado para revisión visual (corner_px > 0: esquina
    inferior izquierda, donde viven las marcas de corte y la franja de página)."""
    import fitz
    os.makedirs(os.path.dirname(os.path.abspath(png_path)), exist_ok=True)
    with fitz.open(path) as doc:
        pix = doc[0].get_pixmap(dpi=dpi, colorspace=fitz.csRGB)
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    if corner_px > 0:
        img = img.crop((0, max(0, img.height - corner_px), min(img.width, corner_px), img.height))
    img.save(png_path)


def _b5_prepress_pdf_marks_and_per_page(app_dir: str, out_dir: str) -> OracleResult:
    name = "B5_prepress_pdf_marks_and_per_page"
    failures: list[str] = []
    metrics: dict = {}
    artifacts: list[str] = []
    try:
        import fitz  # noqa: F401  (PyMuPDF: se abre el PDF exportado de verdad)
    except ImportError:
        return _result(name, False, "PyMuPDF (fitz) no está instalado",
                       ["No se puede abrir el PDF exportado sin PyMuPDF"], {})

    with IsolatedWorkspace(app_dir, compiled_slugs=[_SLUG_COMIDAS], worker_name="b5_prepress") as ws:
        from autocarta.webview_bridge import AutoCartaBridge
        bridge = AutoCartaBridge(workspace_dir=ws)
        tmp = tempfile.mkdtemp(prefix="autocarta_b5_")
        try:
            # --- Export 1: hoja completa con sangrado extendido y todas las marcas.
            r1 = _export(bridge, [_TEMPLATE_COMIDAS], {
                "jpg": False, "pdf_cmyk": True, "tif_editable": False,
                "page_slugs": ["pag1"], "bleed_mm": _B5_BLEED_MM, "bleed_mode": "extend",
                "crop_marks": True, "registration_marks": True, "page_info": True,
                "pdf_compression": "jpeg", "per_page_pdf": False,
            }, _dest(tmp, "prepress_full"))
            pdfs1 = _pdf_files(r1, "print_pdf")
            if not r1.get("ok") or not pdfs1:
                failures.append(f"Export preimprenta falló: {r1.get('error') or 'sin print_pdf'}")
            else:
                p1 = str(pdfs1[0]["path"])
                size_mb = os.path.getsize(p1) / (1 << 20)
                probe = _pdf_probe(p1)
                metrics["full_pdf"] = {k: probe[k] for k in ("pages", "media", "bleed", "trim")}
                metrics["full_pdf_mb"] = round(size_mb, 2)
                mw, bw, tw = probe["media"][0], probe["bleed"][0], probe["trim"][0]
                if not (mw > bw > tw):
                    failures.append(f"PDF: MediaBox {mw} > BleedBox {bw} > TrimBox {tw} no se cumple")
                delta = bw - tw
                if abs(delta - _B5_BLEED_PT) > 0.5:
                    failures.append(f"PDF: sangrado BleedBox-TrimBox = {delta:.2f} pt, "
                                    f"se esperaban {_B5_BLEED_PT:.2f} pt (6 mm)")
                # Marcas vectoriales reales: 8 líneas de corte + 4 cruces + 4 círculos.
                metrics["full_pdf_drawings"] = probe["drawings"]
                if probe["drawings"] < 12:
                    failures.append(f"PDF: solo {probe['drawings']} trazos vectoriales; "
                                    f"faltan marcas de corte/registro")
                # El dato de página debe ir en mm reales, no en puntos (250.0x350.0 mm).
                text = probe["text"]
                m = re.search(r"(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?) mm", text)
                trim_mm = tw / _MM_TO_PT
                metrics["page_info_text"] = text.strip()[:200]
                if not m:
                    failures.append(f"PDF: la franja de página no muestra medidas en mm: {text.strip()!r}")
                elif abs(float(m.group(1)) - trim_mm) > 0.5:
                    failures.append(f"PDF: medida en mm {m.group(1)} mm no coincide con el "
                                    f"TrimBox real {trim_mm:.1f} mm (¿se imprimieron puntos?)")
                else:
                    metrics["trim_mm"] = [float(m.group(1)), float(m.group(2))]

                art = os.path.join(out_dir, "B5_pag1_prepress_3mm_corte_registro.pdf")
                os.makedirs(out_dir, exist_ok=True)
                shutil.copy2(p1, art)
                artifacts.append(art)
                png = os.path.join(out_dir, "B5_pag1_prepress_preview.png")
                _pdf_png(p1, png, 150)
                artifacts.append(png)
                corner = os.path.join(out_dir, "B5_pag1_prepress_corner_crop.png")
                _pdf_png(p1, corner, 250, corner_px=1500)
                artifacts.append(corner)

            # --- Export 2: un PDF por página, arte con sangrado incluido.
            r2 = _export(bridge, [_TEMPLATE_COMIDAS], {
                "jpg": False, "pdf_cmyk": True, "tif_editable": False,
                "page_slugs": ["pag1", "pag3"], "bleed_mm": _B5_BLEED_MM,
                "bleed_mode": "included", "crop_marks": True, "registration_marks": False,
                "page_info": False, "pdf_compression": "flate", "per_page_pdf": True,
            }, _dest(tmp, "prepress_per_page"))
            pages = _pdf_files(r2, "print_pdf_page")
            metrics["per_page_count"] = len(pages)
            if not r2.get("ok") or len(pages) != 2:
                failures.append(f"PDF por página: se esperaban 2 archivos, hay {len(pages)} "
                                f"(ok={r2.get('ok')}, error={r2.get('error')})")
            else:
                paths2 = [str(p["path"]) for p in pages]
                nums = sorted(int(p.get("page") or 0) for p in pages)
                names = [os.path.basename(p) for p in paths2]
                metrics["per_page_files"] = names
                metrics["per_page_numbers"] = nums
                if len(set(paths2)) != 2 or not all(os.path.getsize(p) > 10 * 1024 for p in paths2):
                    failures.append(f"PDF por página: archivos repetidos o vacíos {names}")
                if not all("Pag_" in n for n in names):
                    failures.append(f"PDF por página: nombres sin Pag_NN {names}")
                if nums != [1, 2]:
                    # El exportador numera por orden de salida (pag3 -> Pag_02), no por
                    # página del maestro; se vigila que la numeración siga siendo 1..N.
                    failures.append(f"PDF por página: numeración inesperada {nums}")
                # El sangrado incluido se prueba en el archivo de la 2ª página pedida.
                probe2 = _pdf_probe(paths2[-1])
                pag3 = paths2[-1]
                metrics["per_page_drawings"] = probe2["drawings"]
                metrics["per_page_boxes"] = {k: probe2[k] for k in ("media", "bleed", "trim")}
                delta2 = probe2["bleed"][0] - probe2["trim"][0]
                if not (probe2["media"][0] > probe2["bleed"][0] > probe2["trim"][0]):
                    failures.append(f"PDF por página: cajas desordenadas {probe2['media']} / "
                                    f"{probe2['bleed']} / {probe2['trim']}")
                if abs(delta2 - _B5_BLEED_PT) > 0.5:
                    failures.append(f"PDF por página (sangrado incluido): TrimBox metido "
                                    f"{delta2:.2f} pt, se esperaban {_B5_BLEED_PT:.2f} pt (6 mm)")
                if probe2["drawings"] < 8:
                    failures.append(f"PDF por página: solo {probe2['drawings']} trazos "
                                    f"vectoriales; faltan las marcas de corte")
                art2 = os.path.join(out_dir, "B5_pag3_individual_bleed_incluido.pdf")
                shutil.copy2(pag3, art2)
                artifacts.append(art2)
        finally:
            bridge.close()
            shutil.rmtree(tmp, ignore_errors=True)

    metrics["artifacts"] = artifacts
    if not failures:
        summary = (f"PDF de imprenta real: recorte {metrics.get('trim_mm')} mm, sangrado 3 mm "
                   f"por lado (6 mm), {metrics.get('full_pdf_mb')} MB; "
                   f"{metrics.get('per_page_count')} PDFs por página")
    else:
        summary = f"{len(failures)} falla(s) B5"
    return _result(name, not failures, summary, failures, metrics)


_WORKERS = (
    ("B1_single_page_300dpi_purity", _b1_single_page_300dpi_purity),
    ("B2_full_menu_pdf_and_pairs", _b2_full_menu_pdf_and_pairs),
    ("B3_moved_links_300dpi", _b3_moved_links_300dpi),
    ("B4_idempotency_and_master_shield", _b4_idempotency_and_master_shield),
    ("B5_prepress_pdf_marks_and_per_page", _b5_prepress_pdf_marks_and_per_page),
)


def run_squad(app_dir: str, out_dir: str) -> list[OracleResult]:
    """Ejecuta los 5 workers aislados y devuelve siempre 5 OracleResult."""
    os.makedirs(out_dir, exist_ok=True)
    results: list[OracleResult] = []
    for name, worker in _WORKERS:
        try:
            result = worker(app_dir, out_dir)
            if not isinstance(result, dict) or result.get("name") != name:
                result = _result(name, False, f"Worker devolvió resultado inválido: {result!r}",
                                 ["Contrato de OracleResult incumplido"], {})
        except Exception as exc:  # un worker nunca tumba al escuadrón
            import traceback
            result = _result(name, False, f"Excepción en worker: {exc!r}",
                             [traceback.format_exc(limit=3)], {})
        results.append(result)
    return results


if __name__ == "__main__":
    for item in run_squad(os.path.join(REPO_ROOT, "..", "01_AUTOCARTA_APP"),
                          os.path.join(REPO_ROOT, "out", "qa_harness", "squad_b")):
        print("OK  " if item["ok"] else "FAIL", item["name"], "-", item["summary"])
        for failure in item["failures"]:
            print("     ->", failure[:400])
