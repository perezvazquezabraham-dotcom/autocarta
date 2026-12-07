"""Paridad exacta y RAM del render por franjas del compositor nativo.

- Documentos sinteticos: render con bandas (``_BAND_MIN_PIXELS = 0``) contra el
  render de lienzo completo, con grupos aislados anidados, sombra/desenfoque que
  cruza el limite de banda, clipping, ajustes, mascaras raster/vectoriales y
  rellenos solidos/degradado.
- Archivos reales: compilacion en un subproceso para medir RAM pico real.
"""
from __future__ import annotations

import json
import struct
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from autocarta.exporter import native_compositor as NC
from autocarta.exporter import template_compiler as TC

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_ROOT = REPO_ROOT.parent / "02_CARTAS" / "01_ACTUALIZADO" / "MVP"
PSB_PUEBLA = (DATA_ROOT / "Puebla" / "U.P" / "Comidas"
             / "Carta Comidas 2027 UP (Impares)-MVP-003-18-11.psb")
TIFF_ZACATLAN = (DATA_ROOT / "Zacatlan" / "Desayunos"
                 / "Carta Desayunos 2027 Zacatlán (Pares)-MVP.tif")


# --------------------------------------------------------------------------- #
# Constructores de documentos sinteticos                                     #
# --------------------------------------------------------------------------- #

class _ChannelFile:
    """Archivo de canales PSD crudos (compresion 0) para capas sinteticas."""

    def __init__(self):
        self.buf = bytearray()

    def add(self, arr: np.ndarray) -> tuple[int, int]:
        arr = np.ascontiguousarray(arr, dtype=np.uint8)
        off = len(self.buf)
        self.buf.extend(struct.pack(">H", 0))
        self.buf.extend(arr.tobytes())
        return off, arr.size + 2


def _pattern(h: int, w: int, seed: int) -> np.ndarray:
    yy, xx = np.mgrid[0:h, 0:w]
    return (((xx * 3 + yy * 5 + seed * 17) % 256)).astype(np.uint8)


def _soft_alpha(h: int, w: int) -> np.ndarray:
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    cy, cx = (h - 1) / 2.0, (w - 1) / 2.0
    d = np.sqrt(((yy - cy) / max(1.0, h / 2)) ** 2 + ((xx - cx) / max(1.0, w / 2)) ** 2)
    return np.clip(1.2 - d, 0.0, 1.0)


def _rec(index: int, name: str, **kw) -> dict:
    rec = {
        "index": index, "name": name, "visible": True, "clipping": False,
        "blend_mode": "norm", "opacity": 255, "fill_opacity": 255,
        "effects": None, "mask": None, "vector_mask": None,
        "adjustment": None, "vector_stroke": None,
        "solid_color": None, "gradient_fill": None,
        "bbox": {"top": 0, "left": 0, "bottom": 0, "right": 0},
        "channel_offsets": {},
    }
    rec.update(kw)
    return rec


def _solid(index, name, color, bbox, **kw):
    return _rec(index, name, solid_color=color, bbox=bbox, **kw)


def _shape(index, name, color, bbox, doc_w, doc_h, **kw):
    """Relleno solido con mascara vectorial rectangular (como una capa de forma real)."""
    vm = _vector_mask(doc_w, doc_h, bbox["top"], bbox["bottom"], bbox["left"], bbox["right"])
    return _solid(index, name, color, bbox, vector_mask=vm, **kw)


def _gradient(index, name, stops, bbox, angle=90.0, **kw):
    grad = {"Angl": angle, "Rvrs": False,
            "Grad": {"Clrs": [{"Lctn": loc, "Clr ": clr} for loc, clr in stops]}}
    return _rec(index, name, gradient_fill=grad, bbox=bbox, **kw)


def _raster(index, name, chfile, top, left, h, w, seed=1, alpha=True, **kw):
    rec = _rec(index, name, bbox={"top": top, "left": left, "bottom": top + h, "right": left + w}, **kw)
    for cid in range(3):
        rec["channel_offsets"][cid] = chfile.add(_pattern(h, w, seed + cid))
    if alpha:
        rec["channel_offsets"][-1] = chfile.add(
            (_soft_alpha(h, w) * 255.0).astype(np.uint8))
    return rec


def _raster_mask_record(index, name, chfile, top, left, h, w, invert=False, **kw):
    rec = _rec(index, name, bbox={"top": top, "left": left, "bottom": top + h, "right": left + w}, **kw)
    mdata = np.clip(_soft_alpha(h, w) * 255.0, 0, 255).astype(np.uint8)
    rec["mask"] = {
        "top": top, "left": left, "bottom": top + h, "right": left + w,
        "default_color": 255, "invert": invert, "disabled": False,
    }
    rec["channel_offsets"][-2] = chfile.add(mdata)
    return rec


def _vector_mask(doc_w: int, doc_h: int, y0: int, y1: int, x0: int, x1: int) -> dict:
    def knot(x, y):
        p = (x / doc_w, y / doc_h)
        return (p, p, p)

    return {
        "invert": False, "disable": False, "initial_fill_all": False,
        "subpaths": [{
            "closed": True, "op": 1,
            "knots": [
                knot(x0, y0), knot(x1, y0), knot(x1, y1), knot(x0, y1),
            ],
        }],
    }


def _group(index, name, children, **kw):
    node = {"kind": "group", "name": name, "visible": True,
            "folder_index": index, "children": children}
    node.update(kw)
    return node


def _make_doc(tmp_path: Path, width: int, height: int, n_ch: int, color_mode: str):
    doc = object.__new__(NC.LayeredDocument)
    doc.path = str(tmp_path / "synthetic_channels.bin")
    doc.width = width
    doc.height = height
    doc.color_mode = color_mode
    doc.n_color_channels = n_ch
    doc.bps = 8
    doc.dpi = 300.0
    doc.icc_profile = None
    doc.rev = False
    doc.fe = ">"
    doc.wide = False
    doc.records = []
    doc.groups = []
    return doc


def _finish_doc(doc, chfile: _ChannelFile, children: list[dict]):
    doc.tree = {"name": None, "kind": "root", "visible": True, "children": children}
    Path(doc.path).write_bytes(bytes(chfile.buf))


def _rgb(c):
    return {"space": "RGB", "R": c[0], "G": c[1], "B": c[2]}


def _shadow_fx(dist=6.0, blur=12.0, spread=10.0):
    return {
        "masterFXSwitch": True, "global_angle": 120.0,
        "effects": [{"key": "DrSh", "enabled": True, "params": {
            "Dstn": dist, "blur": blur, "Ckmt": spread, "Opct": 75.0, "Md": "Mltp",
            "uglg": True, "layerConceals": True, "color": _rgb((0, 0, 0)),
        }}],
    }


def _glow_fx(blur=14.0):
    return {
        "masterFXSwitch": True, "global_angle": 120.0,
        "effects": [{"key": "OrGl", "enabled": True, "params": {
            "blur": blur, "Ckmt": 0.0, "Opct": 60.0, "Md": "Scrn",
            "color": _rgb((255, 0, 0)),
        }}],
    }


def _rich_document(tmp_path: Path, width=320, height=700, n_ch=3, color_mode="RGB"):
    """Documento con todos los casos que dependen de la banda (limite en 512)."""
    doc = _make_doc(tmp_path, width, height, n_ch, color_mode)
    chfile = _ChannelFile()
    band = 512
    assert height > band
    children = []

    # Fondo raster de lienzo completo (alfa suave)
    bg_rec = _raster(1, "Fondo", chfile, 0, 0, height, width, seed=3)
    doc.records.append(bg_rec)
    children.append(bg_rec)

    # Grupo aislado con sombra que cruza la banda 512
    lay = _shape(2, "Sombra", _rgb((200, 40, 40)),
                 {"top": band - 180, "left": 30, "bottom": band + 180, "right": width - 30},
                 width, height, effects=_shadow_fx())
    doc.records.append(lay)

    # Subgrupo aislado (hijo con blend mul impide aplanar)
    lay2 = _raster(3, "Mul", chfile, band - 140, 60, 280, width - 120, seed=9,
                   blend_mode="mul", opacity=200)
    doc.records.append(lay2)
    grp_inner = _group(11, "Grupo interno", [lay2])
    doc.records.append(_rec(11, "Grupo interno", blend_mode="norm", opacity=255))
    grp_outer = _group(10, "Grupo aislado", [lay, grp_inner])
    doc.records.append(_rec(10, "Grupo aislado", blend_mode="norm", opacity=255))
    children.append(grp_outer)

    # Ajuste con mascara raster que cruza la banda
    adj = _raster_mask_record(4, "Brillo", chfile, band - 100, 20, 240, width - 40,
                              adjustment={"type": "brit", "brightness": 40.0,
                                          "contrast": 15.0, "legacy": False})
    doc.records.append(adj)
    children.append(adj)

    # Clipping mask: base + recorte + ajuste recortado
    base = _shape(5, "Base", _rgb((20, 120, 200)),
                  {"top": band - 120, "left": 40, "bottom": band + 90, "right": width - 40},
                  width, height, opacity=220)
    clipped = _shape(6, "Recorte", _rgb((250, 200, 10)),
                     {"top": band - 150, "left": 60, "bottom": band + 120, "right": width - 60},
                     width, height, clipping=True, blend_mode="mul")
    clipped_adj = _rec(7, "Ajuste recortado", clipping=True,
                       adjustment={"type": "nvrt"}, bbox={"top": 0, "left": 0, "bottom": 0, "right": 0})
    for r in (base, clipped, clipped_adj):
        doc.records.append(r)
    children.extend([base, clipped, clipped_adj])

    # Degradado de lienzo completo (depende de origin_y)
    grad = _gradient(8, "Degradado",
                     [(0, _rgb((10, 10, 10))), (2048, _rgb((120, 220, 40))),
                      (4096, _rgb((250, 250, 250)))],
                     {"top": 0, "left": 0, "bottom": height, "right": width},
                     angle=35.0, opacity=140)
    doc.records.append(grad)
    children.append(grad)

    # Relleno con mascara vectorial cruzando la banda
    vm = _vector_mask(width, height, band - 90, band + 130, 80, width - 80)
    vfill = _solid(9, "Vector", _rgb((30, 200, 120)),
                   {"top": 0, "left": 0, "bottom": height, "right": width},
                   vector_mask=vm, opacity=230)
    doc.records.append(vfill)
    children.append(vfill)

    # Capa raster con mascara raster cruzando la banda
    rmask = _raster_mask_record(12, "Raster con mascara", chfile, band - 160, 10,
                                300, width - 20, seed=5)
    for cid in range(3):
        rmask["channel_offsets"][cid] = chfile.add(_pattern(300, width - 20, 5 + cid))
    doc.records.append(rmask)
    children.append(rmask)

    # Capa raster con mascara vectorial cruzando la banda
    rvec = _raster(15, "Raster con vector", chfile, band - 120, 50, 260, width - 100, seed=7)
    rvec["vector_mask"] = _vector_mask(width, height, band - 70, band + 90, 70, width - 70)
    doc.records.append(rvec)
    children.append(rvec)

    # Grupo aislado con resplandor
    glow_lay = _shape(14, "Glow", _rgb((10, 60, 220)),
                      {"top": band - 60, "left": 100, "bottom": band + 80, "right": width - 100},
                      width, height)
    doc.records.append(glow_lay)
    grp_glow = _group(13, "Grupo glow", [glow_lay])
    doc.records.append(_rec(13, "Grupo glow", blend_mode="norm", opacity=255,
                            effects=_glow_fx()))
    children.append(grp_glow)

    _finish_doc(doc, chfile, children)
    return doc


def _render(doc, monkeypatch, banded: bool, hide=None, orig=True):
    monkeypatch.setattr(NC, "_BAND_MIN_PIXELS", 0 if banded else 10 ** 12)
    return NC.render_page_bg_and_orig_native(
        doc, page_name=None, hide_layer_indices=hide or set(),
        also_render_orig=orig,
    )


def _assert_parity(full, banded, label: str, allow_one=False):
    assert full.shape == banded.shape, label
    assert full.dtype == banded.dtype == np.uint8, label
    diff = np.abs(full.astype(np.int16) - banded.astype(np.int16))
    worst = int(diff.max()) if diff.size else 0
    assert worst <= (1 if allow_one else 0), f"{label}: max_abs_diff={worst}"
    return worst


# --------------------------------------------------------------------------- #
# Paridad banda contra lienzo completo                                        #
# --------------------------------------------------------------------------- #

def test_banded_render_matches_unbanded_rich_rgb(tmp_path, monkeypatch):
    doc = _rich_document(tmp_path, width=320, height=700)
    full_bg, full_orig = _render(doc, monkeypatch, banded=False, hide={12})
    band_bg, band_orig = _render(doc, monkeypatch, banded=True, hide={12})
    _assert_parity(full_bg, band_bg, "bg RGB")
    assert full_orig is not None and band_orig is not None
    _assert_parity(full_orig, band_orig, "orig RGB")

    # Cada caso del documento aporta pixeles: la paridad no es vacua.
    base, _ = _render(doc, monkeypatch, banded=False, orig=False)
    for index in (2, 4, 6, 8, 9, 12, 14, 15):
        hidden, _ = _render(doc, monkeypatch, banded=False, hide={index}, orig=False)
        assert not np.array_equal(base, hidden), f"la capa {index} no aporta pixeles"


def test_banded_render_matches_unbanded_rich_cmyk(tmp_path, monkeypatch):
    doc = _rich_document(tmp_path, width=200, height=620, n_ch=4, color_mode="CMYK")
    full_bg, _ = _render(doc, monkeypatch, banded=False)
    band_bg, _ = _render(doc, monkeypatch, banded=True)
    _assert_parity(full_bg, band_bg, "bg CMYK")


def test_banded_render_byte_exact_without_effects(tmp_path, monkeypatch):
    """Sin efectos/blends que dependan de umbrales de franja: identico byte a byte."""
    doc = _make_doc(tmp_path, 180, 640, 3, "RGB")
    chfile = _ChannelFile()
    children = []
    for k, (top, h) in enumerate(((0, 300), (300, 340))):
        rec = _raster(1 + k, f"R{k}", chfile, top, 20, h, 140, seed=k + 1, opacity=180)
        doc.records.append(rec)
        children.append(rec)
    grad = _gradient(5, "G", [(0, _rgb((255, 0, 0))), (4096, _rgb((0, 0, 255)))],
                     {"top": 0, "left": 0, "bottom": 640, "right": 180}, angle=70.0)
    doc.records.append(grad)
    children.append(grad)
    _finish_doc(doc, chfile, children)
    full_bg, _ = _render(doc, monkeypatch, banded=False, orig=False)
    band_bg, _ = _render(doc, monkeypatch, banded=True, orig=False)
    assert np.array_equal(full_bg, band_bg)


def test_banded_group_shadow_has_no_seam(tmp_path, monkeypatch):
    """La sombra de grupo se compara fila por fila alrededor del limite de banda."""
    doc = _make_doc(tmp_path, 200, 620, 3, "RGB")
    chfile = _ChannelFile()
    shape = _solid(1, "Forma", _rgb((240, 80, 20)),
                   {"top": 470, "left": 30, "bottom": 560, "right": 170})
    doc.records.append(shape)
    grp = _group(9, "G", [shape])
    doc.records.append(_rec(9, "G", blend_mode="norm", opacity=255,
                            effects=_shadow_fx(blur=10.0)))
    _finish_doc(doc, chfile, [grp])
    full_bg, _ = _render(doc, monkeypatch, banded=False, orig=False)
    band_bg, _ = _render(doc, monkeypatch, banded=True, orig=False)
    rows = slice(440, 600)
    assert np.array_equal(full_bg[rows], band_bg[rows]), "costura en la banda 512"


def test_banded_vector_stroke_crossing_band_has_no_seam(tmp_path, monkeypatch):
    """Un marco vectorial con trazo (vstk) cruzando la fila 512 no debe dibujar costura horizontal."""
    doc = _make_doc(tmp_path, 240, 700, 3, "RGB")
    chfile = _ChannelFile()
    bg = _solid(1, "Fondo oscuro", _rgb((15, 15, 18)),
                {"top": 0, "left": 0, "bottom": 700, "right": 240})
    vm = _vector_mask(240, 700, 80, 640, 30, 210)
    vstk = {
        "fillEnabled": False,
        "strokeEnabled": True,
        "strokeStyleLineWidth": {"unit": "#Pxl", "value": 10.0},
        "strokeStyleOpacity": 100.0,
        "strokeStyleContent": {"Clr ": _rgb((255, 255, 255))},
    }
    frame = _solid(2, "Marco", _rgb((255, 255, 255)),
                   {"top": 0, "left": 0, "bottom": 0, "right": 0},
                   vector_mask=vm, vector_stroke=vstk, effects=_shadow_fx(dist=4.0, blur=6.0))
    # Tambien con relleno activo + trazo + mascara de usuario
    vm2 = _vector_mask(240, 700, 400, 610, 60, 180)
    vstk2 = {
        "fillEnabled": True,
        "strokeEnabled": True,
        "strokeStyleLineWidth": {"unit": "#Pxl", "value": 8.0},
        "strokeStyleOpacity": 100.0,
        "strokeStyleContent": {"Clr ": _rgb((250, 210, 40))},
    }
    box = _solid(3, "Caja", _rgb((40, 90, 180)),
                 {"top": 0, "left": 0, "bottom": 0, "right": 0},
                 vector_mask=vm2, vector_stroke=vstk2)
    box["mask"] = {
        "top": 420, "left": 50, "bottom": 600, "right": 190,
        "default_color": 255, "invert": False, "disabled": False,
    }
    box["channel_offsets"][-2] = chfile.add((_soft_alpha(180, 140) * 255.0).astype(np.uint8))
    doc.records.extend([bg, frame, box])
    _finish_doc(doc, chfile, [bg, frame, box])

    full_bg, _ = _render(doc, monkeypatch, banded=False, orig=False)
    band_bg, _ = _render(doc, monkeypatch, banded=True, orig=False)
    assert np.array_equal(full_bg, band_bg), "costura horizontal en trazo vectorial (vstk) en fila 512"


def test_banded_vector_gradient_and_inner_fx_have_no_seam(tmp_path, monkeypatch):
    """Gradiente vectorial, GrFl, IrSh, IrGl y ebbl cruzando la fila 512 empatan pixel a pixel."""
    doc = _make_doc(tmp_path, 240, 700, 3, "RGB")
    chfile = _ChannelFile()
    bg = _solid(1, "Fondo", _rgb((20, 25, 30)),
                {"top": 0, "left": 0, "bottom": 700, "right": 240})

    # Forma vectorial con gradient_fill cruzando y=512
    vm_grad = _vector_mask(240, 700, 120, 660, 20, 110)
    vgrad = _gradient(
        2, "FormaGrad",
        [(0, _rgb((255, 20, 20))), (4096, _rgb((20, 60, 255)))],
        {"top": 0, "left": 0, "bottom": 0, "right": 0},
        angle=90.0, vector_mask=vm_grad,
    )

    # Forma con IrSh + IrGl + ebbl + GrFl cruzando y=512
    inner_fx = {
        "masterFXSwitch": True,
        "global_angle": 120.0,
        "effects": [
            {"key": "GrFl", "enabled": True, "params": {
                "Opct": 70.0, "Md": "Nrml", "Angl": 90.0, "Rvrs": False,
                "Grad": {"Clrs": [
                    {"Lctn": 0, "Clr ": _rgb((240, 200, 40))},
                    {"Lctn": 4096, "Clr ": _rgb((40, 180, 220))},
                ]},
            }},
            {"key": "IrSh", "enabled": True, "params": {
                "Dstn": 6.0, "blur": 8.0, "Ckmt": 0.0, "Opct": 65.0,
                "Md": "Mltp", "uglg": True, "color": _rgb((0, 0, 0)),
            }},
            {"key": "IrGl", "enabled": True, "params": {
                "blur": 6.0, "Ckmt": 0.0, "Opct": 50.0,
                "Md": "Scrn", "color": _rgb((255, 255, 200)),
            }},
            {"key": "ebbl", "enabled": True, "params": {
                "blur": 5.0, "uglg": True, "Lald": 30.0,
                "hglO": 60.0, "sdOp": 60.0,
            }},
        ],
    }
    fx_shape = _shape(
        3, "FormaInnerFX", _rgb((180, 90, 50)),
        {"top": 350, "left": 125, "bottom": 640, "right": 225},
        240, 700, effects=inner_fx,
    )
    doc.records.extend([bg, vgrad, fx_shape])
    _finish_doc(doc, chfile, [bg, vgrad, fx_shape])

    full_bg, _ = _render(doc, monkeypatch, banded=False, orig=False)
    band_bg, _ = _render(doc, monkeypatch, banded=True, orig=False)
    assert np.array_equal(full_bg, band_bg), "costura en gradiente vectorial o efectos internos en fila 512"


def test_banded_gradient_matches_full_gradient():
    stops = [
        {"Lctn": 0, "Clr ": _rgb((255, 0, 0))},
        {"Lctn": 1500, "Clr ": _rgb((0, 255, 0))},
        {"Lctn": 4096, "Clr ": _rgb((0, 0, 255))},
    ]
    grad = {"Clrs": stops}
    full = NC._render_gradient_array(grad, 700, 333, 37.0, 3)
    # Bloques de 256 con origen/full_h del documento completo
    parts = []
    for y0 in range(0, 700, 256):
        y1 = min(700, y0 + 256)
        parts.append(NC._render_gradient_array(
            grad, y1 - y0, 333, 37.0, 3, origin_y=y0, full_h=700))
    banded = np.concatenate(parts, axis=0)
    assert np.array_equal(full, banded)


def test_diff_max_channel_matches_full_diff():
    rng = np.random.default_rng(21)
    orig = rng.integers(0, 256, size=(740, 97, 4), dtype=np.uint8)
    bg = rng.integers(0, 256, size=(740, 97, 4), dtype=np.uint8)
    ref = (np.maximum(orig, bg) - np.minimum(orig, bg)).max(axis=2)
    got = TC._diff_max_channel(orig, bg)
    assert np.array_equal(got, ref)


def test_banded_calibrate_matches_full_diff_formula(monkeypatch):
    """La calibracion usa dmax por franjas; el resultado no cambia."""
    h, w = 560, 40
    bg = np.full((h, w, 4), 250, dtype=np.uint8)
    orig = bg.copy()
    orig[40:60, 5:20] = 10  # bloque de tinta
    orig[520:545, 10:30] = 5  # segundo bloque, cruzando la franja 512

    monkeypatch.setattr(TC, "_load_cmyk", lambda p: np.array(bg if p == "bg" else orig))
    layers = [{
        "layer_index": 7, "text": "$120\r$240", "bbox": {"top": 20, "left": 0, "bottom": 555, "right": 40},
        "transform": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        "style_runs": [], "paragraph_runs": [],
    }]
    banded = TC.calibrate_layer_baselines("orig", "bg", layers)

    # Referencia: la formula anterior de una sola pasada.
    monkeypatch.setattr(
        TC, "_diff_max_channel",
        lambda o, b: (np.maximum(o, b) - np.minimum(o, b)).max(axis=2),
    )
    full = TC.calibrate_layer_baselines("orig", "bg", layers)
    assert banded == full
    assert 7 in banded
    # Con dos bandas de tinta separadas y sin metricas de fuente, se usa el
    # modelo de respaldo: baseline = fondo de cada banda.
    assert banded[7]["first_baseline_dy"] == pytest.approx(59.0)
    assert banded[7]["baseline_deltas"] == [pytest.approx(485.0)]


# --------------------------------------------------------------------------- #
# Archivos reales: RAM pico en subproceso                                     #
# --------------------------------------------------------------------------- #

_CHILD = r'''
import json, sys, time
sys.path.insert(0, sys.argv[1])
import numpy as np
from autocarta.exporter import native_compositor as NC

mode = sys.argv[2]
path = sys.argv[3]
pages = json.loads(sys.argv[4])
force_band = sys.argv[5] == "band"
if force_band:
    NC._BAND_MIN_PIXELS = 0

doc = NC.open_layered_document(path)
all_names = {ch.get("name") for ch in doc.tree["children"] if ch.get("kind") == "group"}
t0 = time.perf_counter()
checks = {}
for page in pages:
    bg, orig = NC.render_page_bg_and_orig_native(
        doc, page_name=page, all_page_names=all_names,
        hide_layer_indices=set(), also_render_orig=False,
    )
    checks[page] = [int(bg.shape[0]), int(bg.shape[1]), int(bg.astype(np.int64).sum())]
    del bg, orig
seconds = time.perf_counter() - t0

import ctypes
from ctypes import wintypes
class PMC(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
pmc = PMC(); pmc.cb = ctypes.sizeof(pmc)
_fn = ctypes.windll.psapi.GetProcessMemoryInfo
_fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
_fn.restype = wintypes.BOOL
_fn(ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
print(json.dumps({"seconds": seconds, "peak_ws_mib": pmc.PeakWorkingSetSize / 2**20,
                  "checks": checks}))
'''


def _run_child(tmp_path: Path, path: Path, pages: list[str], force_band: bool):
    script = tmp_path / "banded_child.py"
    script.write_text(_CHILD, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(script), str(REPO_ROOT), path.suffix, str(path),
         json.dumps(pages), "band" if force_band else "auto"],
        capture_output=True, text=True, timeout=1800,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(not PSB_PUEBLA.is_file(), reason="no esta el PSB Puebla en este equipo")
def test_real_65mp_psb_renders_banded_without_memory_error(tmp_path):
    pages = ["Pag 01", "Pag 03"]
    res = _run_child(tmp_path, PSB_PUEBLA, pages, force_band=True)
    assert set(res["checks"]) == set(pages)
    for page, (h, w, total) in res["checks"].items():
        assert (h, w) == (9750, 6750), page
        assert total > 0
    # El lienzo completo float32 pesaba ~1.25 GiB por buffer; con bandas el pico
    # debe quedar muy por debajo de eso.
    assert res["peak_ws_mib"] < 4096, res


@pytest.mark.skipif(not TIFF_ZACATLAN.is_file(), reason="no esta el TIFF Zacatlan en este equipo")
def test_real_tiff_renders_without_memory_error(tmp_path):
    # Pag 10 es la pagina visible del TIFF; se fuerza banda para probar el
    # camino por franjas tambien en este archivo (canal ZIP).
    res_auto = _run_child(tmp_path, TIFF_ZACATLAN, ["Pag 10"], force_band=False)
    assert res_auto["checks"]["Pag 10"][:2] == [3839, 2657]
    res_band = _run_child(tmp_path, TIFF_ZACATLAN, ["Pag 10"], force_band=True)
    assert res_band["checks"] == res_auto["checks"], "banda vs completo debe dar el mismo checksum"
    assert res_band["peak_ws_mib"] < 4096, res_band
