"""Escuadrón B — Exportación e Imprenta 300 DPI (Fábrica de QA Visual, Fase 2).

Cuatro workers aislados, sin Photoshop y sin tocar ``01_AUTOCARTA_APP`` ni los
maestros originales. Devuelve 4 ``OracleResult`` con el mismo contrato que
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
                x0, x1, y0, y1 = int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())
                metrics["changed_bbox"] = [x0, y0, x1, y1]
                pad = 60
                box = (max(0, x0 - pad), max(0, y0 - pad),
                       min(a1.shape[1], x1 + pad), min(a1.shape[0], y1 + pad))
                im = Image.fromarray(a1)
                _save_crop(im, os.path.join(out_dir, "B3_moved_links_crop.png"), box)

            # La foto inferior (fuera del bloque de platillos) no debe cambiar.
            bottom_start = int(a0.shape[0] * 0.78)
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


_WORKERS = (
    ("B1_single_page_300dpi_purity", _b1_single_page_300dpi_purity),
    ("B2_full_menu_pdf_and_pairs", _b2_full_menu_pdf_and_pairs),
    ("B3_moved_links_300dpi", _b3_moved_links_300dpi),
    ("B4_idempotency_and_master_shield", _b4_idempotency_and_master_shield),
)


def run_squad(app_dir: str, out_dir: str) -> list[OracleResult]:
    """Ejecuta los 4 workers aislados y devuelve siempre 4 OracleResult."""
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
