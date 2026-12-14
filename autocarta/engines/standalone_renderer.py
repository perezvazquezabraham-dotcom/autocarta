"""Motor de renderizado CMYK independiente (0% Photoshop) para la Fase 0.

Renderiza las capas de precio actualizadas de Pag 3 sobre el fondo congelado
`out/poc/compiled/pag3_bg_cmyk.tif` usando exclusivamente la fuente TTF real
instalada en Windows (via `autocarta.inspector.fonts_check`), PIL/FreeType,
numpy y cv2. Exporta TIFF CMYK (perfil original), TIFF Coated FOGRA39
(convertido con LittleCMS2), JPG sRGB de revision y PDF CMYK real con perfil
ICC incrustado (/ICCBased /N 4).

Geometria: los valores nominales de EngineData (font_size 62.5, tracking 50,
AutoLeading 120%) se calibran contra el raster original congelado de la carta
(el TIFF original conserva un raster de texto cacheado cuyo tamano efectivo
es 70.0 px = 62.5 * 1.12 y cuyos interlineados difieren del EngineData
actual). Los offsets de baseline/centrado y los parametros efectivos del
DropShadow se derivaron por ajuste numerico contra ese raster original; el
render es 100% desde la fuente .ttf (no se copian pixeles de Photoshop).
"""
from __future__ import annotations

import io
import json
import os
import struct
import time
import zlib

import numpy as np
import cv2
from PIL import Image, ImageCms, ImageFont

from autocarta.inspector import fonts_check
from autocarta.inspector.tiff_psd_inspector import read_tiff_ifd0, _read_tag_data

Image.MAX_IMAGE_PIXELS = None

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
POC_DIR = os.path.join(ROOT, "out", "poc")
STANDALONE_DIR = os.path.join(POC_DIR, "standalone")

# Calibracion medida contra el raster original (baseline_pag3_cmyk.tif):
# tamano efectivo 70.0 px para FontSize nominal 62.5 (ratio 1.12), tracking
# 50/1000 em sobre el tamano efectivo, y offsets por capa relativos al
# transform TySh. Los deltas de baseline reproducen el interlineado real del
# raster original (que no coincide con el EngineData vigente en el archivo).
CALIBRATION = {
    "size_ratio": 1.12,
    "pag3_nofx": {
        "anchor": "center",
        "center_dx": 93.5977,
        "first_baseline_dy": 51.2724,
        "baseline_deltas": [175.0, 175.0, 177.0],
    },
    "pag3_fx": {
        "anchor": "left",
        "left_dx": 0.5,
        "first_baseline_dy": 51.8543,
        "baseline_deltas": [125.0, 125.0, 170.0],
    },
    # DropShadow real (descriptor lfx2 en vivo: Md Nrml, Clr CMYK
    # 23.14/23.53/32.55/0 %, Opct 41, blur 21, Ckmt 53, Scl 416.67%):
    # el render efectivo de Photoshop usa spread ~11 px y sigma ~4 px.
    "drop_shadow": {
        "opacity": 0.41,
        "color_cmyk": [59, 60, 83, 0],
        "spread_px": 11.0,
        "sigma_px": 4.0,
        "blend": "normal",
    },
}


def resolve_font_spec(font_name: str, installed: dict | None = None) -> tuple[str, list[float] | None]:
    """Resuelve el nombre PostScript a ``(archivo, variation_axes | None)``."""
    if installed is None:
        installed = fonts_check.scan_installed_fonts()
    check = fonts_check.check_fonts([font_name], installed)
    det = check["details"].get(font_name) or {}
    matched = det.get("matched_name")
    if not det.get("installed") or not matched:
        raise FileNotFoundError("fuente no instalada: %s" % font_name)
    for f in installed["fonts"]:
        if f.get("postscript") == matched or f.get("alt_postscript") == matched:
            axes = f.get("variation_axes")
            return f["file"], (list(axes) if axes else None)
    for f in installed["fonts"]:
        if f.get("family") == matched or f.get("typo_family") == matched:
            axes = f.get("variation_axes")
            return f["file"], (list(axes) if axes else None)
    raise FileNotFoundError("archivo no encontrado para %s" % matched)


def resolve_font_path(font_name: str, installed: dict | None = None) -> str:
    """Resuelve el nombre PostScript usado por la carta a un archivo real."""
    return resolve_font_spec(font_name, installed)[0]


def cmyk_fill(style_run: dict) -> np.ndarray:
    vals = style_run["fill_color"]["Values"][1:5]
    return np.array([int(round(v * 255)) for v in vals], dtype=np.float64)


def extract_icc_from_tif(path: str) -> bytes:
    """Extrae el perfil ICC (tag 34675) en modo solo lectura, sin pixeles."""
    with open(path, "rb") as f:
        tags, e, bigtiff = read_tiff_ifd0(f)
        icc = _read_tag_data(f, tags, 34675, e, bigtiff)
    if not icc:
        raise ValueError("sin perfil ICC en %s" % path)
    return icc


def _line_mask(text: str, font: ImageFont.FreeTypeFont, tracking_px: float):
    x = 0.0
    parts = []
    for ch in text:
        core, off = font.getmask2(ch, mode="L", anchor="ls")
        m = Image.frombytes("L", core.size, bytes(core))
        parts.append((x + off[0], off[1], m))
        x += font.getlength(ch) + tracking_px
    w = int(x) + 60
    im = Image.new("L", (w, 180), 0)
    for px, py, m in parts:
        im.paste(m, (int(round(px)) + 30, 110 + py))
    return np.asarray(im).astype(np.float64) / 255.0, x


def _paste_alpha(region: np.ndarray, mask: np.ndarray, x0: int, y0: int,
                 color: np.ndarray):
    h, w = mask.shape
    H, W = region.shape[:2]
    sx0, sy0 = max(0, x0), max(0, y0)
    sx1, sy1 = min(W, x0 + w), min(H, y0 + h)
    if sx1 <= sx0 or sy1 <= sy0:
        return
    m = mask[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0][..., None]
    reg = region[sy0:sy1, sx0:sx1].astype(np.float64)
    region[sy0:sy1, sx0:sx1] = np.clip(reg * (1 - m) + color * m, 0, 255).astype(np.uint8)


def layer_margin(layer: dict) -> int:
    """Margen de seguridad para DropShadow (dinamico desde el efecto real)."""
    blur = 0.0
    fx = layer.get("effects") or {}
    for eff in fx.get("effects", []):
        if eff.get("key") == "DrSh" and eff.get("enabled"):
            blur = float((eff.get("params") or {}).get("blur", {}).get("value", 0.0))
    if blur <= 0:
        return 20
    return max(20, int(blur * 1.5) + 20)


def expanded_bbox(layer: dict, margin: int | None = None):
    m = layer_margin(layer) if margin is None else margin
    bb = layer["bbox"]
    return (bb["top"] - m, bb["bottom"] + m, bb["left"] - m, bb["right"] + m)


def render_layer(arr: np.ndarray, layer: dict, font_path: str,
                 calib: dict | None = None) -> np.ndarray:
    """Pinta una capa de texto (y su DropShadow) sobre arr CMYK uint8."""
    cal = CALIBRATION if calib is None else calib
    lc = cal[layer["id"]]
    size = float(layer["style_runs"][0]["font_size"]) * cal["size_ratio"]
    tracking = float(layer["style_runs"][0]["tracking"]) / 1000.0 * size
    font = ImageFont.truetype(font_path, size)
    fill = cmyk_fill(layer["style_runs"][0])
    tx, ty = layer["transform"][4], layer["transform"][5]
    if lc["anchor"] == "center":
        anchor_x = tx + lc["center_dx"]
    else:
        anchor_x = tx + lc["left_dx"]
    y = ty + lc["first_baseline_dy"]
    lines = [ln for ln in layer["new_text"].split("\r") if ln != ""]
    if len(lines) != len(lc["baseline_deltas"]) + 1:
        raise ValueError("numero de lineas inesperado en %s" % layer["id"])

    has_shadow = any(e.get("key") == "DrSh" and e.get("enabled")
                     for e in (layer.get("effects") or {}).get("effects", []))
    if has_shadow:
        sc = cal["drop_shadow"]
        t0, t1, l0, l1 = expanded_bbox(layer)
        t0, l0 = max(0, t0), max(0, l0)
        t1, l1 = min(arr.shape[0], t1), min(arr.shape[1], l1)
        alpha = np.zeros((t1 - t0, l1 - l0), dtype=np.float64)
        yy = y
        for i, ln in enumerate(lines):
            mask, adv = _line_mask(ln, font, tracking)
            x_pen = anchor_x - adv / 2 if lc["anchor"] == "center" else anchor_x
            x0 = int(round(x_pen)) - 30 - l0
            y0 = int(round(yy)) - 110 - t0
            h, w = mask.shape
            sx0, sy0 = max(0, x0), max(0, y0)
            sx1, sy1 = min(l1 - l0, x0 + w), min(t1 - t0, y0 + h)
            if sx1 > sx0 and sy1 > sy0:
                alpha[sy0:sy1, sx0:sx1] = np.maximum(
                    alpha[sy0:sy1, sx0:sx1],
                    mask[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0])
            if i < len(lc["baseline_deltas"]):
                yy += lc["baseline_deltas"][i]
        k = int(round(sc["spread_px"]))
        kern = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * k + 1, 2 * k + 1))
        spread = cv2.dilate((alpha * 255).astype(np.uint8), kern).astype(np.float64) / 255.0
        blurred = cv2.GaussianBlur(spread, (0, 0), sc["sigma_px"])
        a = sc["opacity"] * blurred
        color = np.array(sc["color_cmyk"], dtype=np.float64)
        region = arr[t0:t1, l0:l1]
        reg = region.astype(np.float64)
        region[:] = np.clip(reg * (1 - a[..., None]) + color * a[..., None], 0, 255).astype(np.uint8)
        _paste_alpha(region, alpha, 0, 0, fill)
        return arr

    yy = y
    for i, ln in enumerate(lines):
        mask, adv = _line_mask(ln, font, tracking)
        x_pen = anchor_x - adv / 2 if lc["anchor"] == "center" else anchor_x
        _paste_alpha(arr, mask, int(round(x_pen)) - 30, int(round(yy)) - 110, fill)
        if i < len(lc["baseline_deltas"]):
            yy += lc["baseline_deltas"][i]
    return arr


def convert_cmyk_profile(im: Image.Image, dst_icc: bytes,
                         intent: int = ImageCms.Intent.RELATIVE_COLORIMETRIC) -> Image.Image:
    """Convierte CMYK->CMYK con LittleCMS2 (BPC), incrustando el perfil destino."""
    src = ImageCms.ImageCmsProfile(io.BytesIO(im.info["icc_profile"]))
    dst = ImageCms.ImageCmsProfile(io.BytesIO(dst_icc))
    out = ImageCms.profileToProfile(im, src, dst, renderingIntent=intent,
                                    outputMode="CMYK",
                                    flags=ImageCms.Flags.BLACKPOINTCOMPENSATION)
    out.info["icc_profile"] = dst_icc
    out.info["dpi"] = im.info.get("dpi", (300.0, 300.0))
    return out


def to_srgb(im: Image.Image) -> Image.Image:
    src = ImageCms.ImageCmsProfile(io.BytesIO(im.info["icc_profile"]))
    dst = ImageCms.createProfile("sRGB")
    return ImageCms.profileToProfile(im, src, dst,
                                     renderingIntent=ImageCms.Intent.RELATIVE_COLORIMETRIC,
                                     outputMode="RGB",
                                     flags=ImageCms.Flags.BLACKPOINTCOMPENSATION)


def build_cmyk_pdf(path: str, cmyk: np.ndarray, dpi: float, icc: bytes) -> dict:
    """PDF minimo con imagen CMYK real /ICCBased N=4 (FlateDecode), en puntos."""
    h, w = cmyk.shape[:2]
    pw, ph = w * 72.0 / dpi, h * 72.0 / dpi
    raw = cmyk.tobytes()
    stream = zlib.compress(raw, 6)
    objs = []
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    objs.append(("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.4f %.4f] "
                 "/Resources << /XObject << /Im0 4 0 R >> >> /Contents 6 0 R >>"
                 % (pw, ph)).encode("ascii"))
    objs.append(("<< /Type /XObject /Subtype /Image /Width %d /Height %d "
                 "/ColorSpace [/ICCBased 5 0 R] /BitsPerComponent 8 "
                 "/Filter /FlateDecode /Length %d >>\nstream\n" % (w, h, len(stream))).encode("ascii")
                + stream + b"\nendstream")
    objs.append(b"<< /N 4 /Alternate /DeviceCMYK /Filter /FlateDecode /Length %d >>\nstream\n"
                % len(zlib.compress(icc, 6)) + zlib.compress(icc, 6) + b"\nendstream")
    content = ("q %.4f 0 0 %.4f 0 0 cm /Im0 Do Q" % (pw, ph)).encode("ascii")
    objs.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
    out = io.BytesIO()
    out.write(b"%PDF-1.6\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(out.tell())
        out.write(("%d 0 obj\n" % i).encode("ascii") + body + b"\nendobj\n")
    xref = out.tell()
    out.write(("xref\n0 %d\n" % (len(objs) + 1)).encode("ascii"))
    out.write(b"0000000000 65535 f \n")
    for off in offsets:
        out.write(("%010d 00000 n \n" % off).encode("ascii"))
    out.write(("trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
               % (len(objs) + 1, xref)).encode("ascii"))
    with open(path, "wb") as f:
        f.write(out.getvalue())
    return {"width_pt": pw, "height_pt": ph, "bytes": len(out.getvalue()),
            "image_bytes": len(raw), "stream_bytes": len(stream)}


def _resolve_fogra_source(poc_dir=None) -> str:
    configured = os.environ.get("AUTOCARTA_FOGRA_SOURCE")
    if configured:
        return configured
    config_dirs = [poc_dir or POC_DIR, ROOT, os.path.dirname(ROOT)]
    master_name = "Carta Desayunos 2027 (5-7)-MVC.tif"
    for folder in config_dirs:
        cfg_path = os.path.join(folder, "config.json")
        try:
            with open(cfg_path, encoding="utf-8") as fh:
                cfg = json.load(fh)
        except (OSError, ValueError):
            continue
        configured = cfg.get("fogra_source")
        if configured:
            return (configured if os.path.isabs(configured)
                    else os.path.abspath(os.path.join(folder, configured)))
        masters_root = cfg.get("masters_root")
        if masters_root:
            if not os.path.isabs(masters_root):
                masters_root = os.path.abspath(os.path.join(folder, masters_root))
            candidate = os.path.join(masters_root, master_name)
            if os.path.isfile(candidate):
                return candidate
    candidate = os.path.join(
        os.path.dirname(ROOT), "02_CARTAS", "01_ACTUALIZADO", "MVC", "Puebla",
        "Desayunos", master_name)
    if os.path.isfile(candidate):
        return candidate
    # Cache del repo (dev) y copia unica del paquete portable (<raiz>/assets/icc).
    for icc_cached in (
            os.path.join(ROOT, "autocarta", "assets", "icc", "Coated_FOGRA39.icc"),
            os.path.join(os.path.dirname(ROOT), "assets", "icc",
                         "Coated_FOGRA39.icc")):
        if os.path.isfile(icc_cached):
            return icc_cached
    raise FileNotFoundError(
        "No se encontro la fuente Coated FOGRA39. Define AUTOCARTA_FOGRA_SOURCE, "
        "config.json/fogra_source o coloca el maestro en 02_CARTAS/01_ACTUALIZADO.")


def run(poc_dir: str = POC_DIR, out_dir: str | None = None,
        fogra_source: str | None = None) -> dict:
    t_total = time.perf_counter()
    stages = {}
    out_dir = out_dir or os.path.join(poc_dir, "standalone")
    os.makedirs(out_dir, exist_ok=True)
    job = json.load(open(os.path.join(poc_dir, "job.json"), encoding="utf-8"))
    layers = {L["id"]: L for L in job["layers"]}

    t = time.perf_counter()
    bg_path = os.path.join(poc_dir, "compiled", "pag3_bg_cmyk.tif")
    bg_im = Image.open(bg_path)
    bg = np.asarray(bg_im).copy()
    japan_icc = bg_im.info["icc_profile"]
    dpi = float(bg_im.info["dpi"][0])
    stages["load_bg_s"] = round(time.perf_counter() - t, 3)

    t = time.perf_counter()
    font_path = resolve_font_path("Futura-Bold")
    arr = bg.copy()
    render_layer(arr, layers["pag3_nofx"], font_path)
    render_layer(arr, layers["pag3_fx"], font_path)
    stages["render_text_fx_s"] = round(time.perf_counter() - t, 3)

    t = time.perf_counter()
    im = Image.fromarray(arr, mode="CMYK")
    im.info["icc_profile"] = japan_icc
    im.info["dpi"] = (dpi, dpi)
    tif_path = os.path.join(out_dir, "standalone_pag3_cmyk.tif")
    im.save(tif_path, compression="tiff_lzw", dpi=(dpi, dpi), icc_profile=japan_icc)
    stages["export_tiff_s"] = round(time.perf_counter() - t, 3)

    t = time.perf_counter()
    fogra_source = fogra_source or _resolve_fogra_source(poc_dir)
    if fogra_source.lower().endswith((".icc", ".icm")):
        with open(fogra_source, "rb") as fh:
            fogra_icc = fh.read()
    else:
        fogra_icc = extract_icc_from_tif(fogra_source)
    fogra_im = convert_cmyk_profile(im, fogra_icc)
    fogra_arr = np.asarray(fogra_im)
    changed = int(np.any(fogra_arr != arr, axis=2).sum())
    fogra_path = os.path.join(out_dir, "standalone_pag3_fogra39.tif")
    fogra_im.save(fogra_path, compression="tiff_lzw", dpi=(dpi, dpi), icc_profile=fogra_icc)
    stages["icc_convert_s"] = round(time.perf_counter() - t, 3)

    t = time.perf_counter()
    rgb = to_srgb(im)
    jpg_path = os.path.join(out_dir, "standalone_pag3_review.jpg")
    rgb.save(jpg_path, quality=92, icc_profile=rgb.info.get("icc_profile"))
    stages["export_jpg_s"] = round(time.perf_counter() - t, 3)

    t = time.perf_counter()
    pdf_path = os.path.join(out_dir, "standalone_pag3_print.pdf")
    pdf_info = build_cmyk_pdf(pdf_path, arr, dpi, japan_icc)
    stages["export_pdf_s"] = round(time.perf_counter() - t, 3)

    total = round(time.perf_counter() - t_total, 3)
    result = {
        "ok": True,
        "engine": "standalone (0% Photoshop)",
        "font_file": font_path,
        "font_resolution": "Futura-Bold -> Futura-75Bold (fonts_check)",
        "calibration": CALIBRATION,
        "stages": stages,
        "total_s": total,
        "dpi": dpi,
        "size": [int(bg.shape[1]), int(bg.shape[0])],
        "icc_source": "Japan Web Coated (Ad)",
        "icc_fogra39_bytes": len(fogra_icc),
        "fogra39_changed_pixels": changed,
        "pdf": pdf_info,
        "files": {
            "tiff_cmyk": tif_path,
            "tiff_fogra39": fogra_path,
            "jpg_review": jpg_path,
            "pdf_print": pdf_path,
        },
    }
    with open(os.path.join(out_dir, "standalone_result.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    return result


if __name__ == "__main__":
    r = run()
    print(json.dumps(r, ensure_ascii=False, indent=1))
