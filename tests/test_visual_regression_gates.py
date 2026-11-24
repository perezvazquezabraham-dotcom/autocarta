"""Checks deterministas de regresion visual (3 gates permanentes).

Gate 1: paridad nativa contra el composite oficial de Photoshop.
Gate 2: cero precios invisibles sobre fondos limpios compilados.
Gate 3: la mascara de capa manda sobre el trazo y el relleno vectorial.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import sqlite3
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from autocarta import preview_engine
from autocarta.blueprint.store import BlueprintStore
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import native_compositor as NC
from autocarta.exporter import template_compiler
from autocarta.inspector import fonts_check

PUEBLA = Path(__file__).resolve().parents[2] / "02_CARTAS" / "01_ACTUALIZADO" / "MVC" / "Puebla"
PARITY_FILES = (
    PUEBLA / "Desayunos" / "Carta Desayunos 2027 (5-7)-MVC.tif",
    PUEBLA / "Comidas" / "Cartas Comidas 2027-MVC (1-5).tif",
)


def _visible_page_name(doc) -> str | None:
    for node in doc.tree.get("children") or []:
        name = str(node.get("name") or "")
        if node.get("kind") == "group" and node.get("visible") and re.match(r"^pag\s*\d+", name, re.I):
            return name
    return None


def _installed_font_name() -> str:
    installed = fonts_check.scan_installed_fonts()
    names = sorted({f.get("postscript") for f in installed.get("fonts") or [] if f.get("postscript")})
    if "ArialMT" in names:
        return "ArialMT"
    return names[0] if names else "ArialMT"


# --------------------------------------------------------------------------- #
# Gate 1: paridad contra la foto oficial de Photoshop                          #
# --------------------------------------------------------------------------- #

def test_native_compositor_matches_photoshop_composite():
    if not any(p.is_file() for p in PARITY_FILES):
        pytest.skip("no hay TIFF de MVC Puebla en este equipo")

    for path in PARITY_FILES:
        if not path.is_file():
            continue
        doc = NC.open_layered_document(str(path))
        page = _visible_page_name(doc)
        assert page, "el TIFF no tiene una pagina visible"
        bg, _ = NC.render_page_bg_and_orig_native(
            doc, page_name=page, hide_layer_indices=set(), max_dim=800,
        )
        with Image.open(path) as im:
            comp = np.asarray(
                im.convert("CMYK").resize((bg.shape[1], bg.shape[0]), Image.LANCZOS)
            ).astype(np.int16)
        diff = np.abs(bg.astype(np.int16) - comp).max(axis=2)
        pct = float((diff > 60).mean() * 100.0)
        assert pct < 2.5, "%s (%s): %.3f%% de pixeles con diferencia > 60" % (path.name, page, pct)

    desay = PARITY_FILES[0]
    if not desay.is_file():
        pytest.skip("no esta el TIFF Desayunos 5-7 en este equipo")

    doc = NC.open_layered_document(str(desay))
    rec = next(
        (r for r in doc.records
         if str(r.get("name") or "").strip() == "Rect\u00e1ngulo 3"
         and r.get("mask") is not None and -2 in r.get("channel_offsets", {})),
        None,
    )
    assert rec is not None, "no se encontro Rectangulo 3 con mascara de capa -2"

    with open(doc.path, "rb") as f:
        built = NC._build_layer_pixels(f, doc, rec, scale=1.0)
    assert built is not None
    _col, alpha, top, left = built

    mask = rec["mask"]
    mh = mask["bottom"] - mask["top"]
    mw = mask["right"] - mask["left"]
    with open(doc.path, "rb") as f:
        mask_u8 = doc.read_channel(f, rec, -2, mh, mw)
    assert mask_u8 is not None
    sy0 = top - mask["top"]
    sx0 = left - mask["left"]
    sub = mask_u8[sy0:sy0 + alpha.shape[0], sx0:sx0 + alpha.shape[1]]
    zero = sub == 0
    assert zero.any(), "la mascara no tiene zona negra"
    assert float(alpha[zero].max()) <= 1e-6, "el trazo atraviesa la mascara de capa"

    shown, _ = NC.render_page_bg_and_orig_native(
        doc, page_name="Pag 5", hide_layer_indices=set(), max_dim=1000,
    )
    hidden, _ = NC.render_page_bg_and_orig_native(
        doc, page_name="Pag 5", hide_layer_indices={rec["index"]}, max_dim=1000,
    )
    full_mask = np.full((doc.height, doc.width), 255, dtype=np.uint8)
    ty0, tx0 = max(0, mask["top"]), max(0, mask["left"])
    ty1, tx1 = min(doc.height, mask["bottom"]), min(doc.width, mask["right"])
    full_mask[ty0:ty1, tx0:tx1] = mask_u8[
        ty0 - mask["top"]:ty1 - mask["top"], tx0 - mask["left"]:tx1 - mask["left"]
    ]
    scaled_mask = cv2.resize(
        full_mask, (shown.shape[1], shown.shape[0]), interpolation=cv2.INTER_NEAREST,
    )
    zone = scaled_mask == 0
    assert zone.any()
    rendered_diff = np.abs(shown.astype(np.int16) - hidden.astype(np.int16)).max(axis=2)
    assert int(rendered_diff[zone].max()) == 0, "la linea negra cruza la mascara en el render"


# --------------------------------------------------------------------------- #
# Gate 2: cero precios invisibles sobre fondos limpios compilados             #
# --------------------------------------------------------------------------- #

def _make_price_layer(font_name: str) -> dict:
    text = "$152\r"
    return {
        "layer_index": 50,
        "layer_path": "Pag 1/price",
        "layer_name": "price",
        "visible": True,
        "text": text,
        "style_runs": [{
            "start": 0, "end": len(text), "font_name": font_name, "font_size": 48,
            "tracking": 0, "leading": 56,
            "fill_color": {"Values": [0, 0.0, 0.0, 0.0, 1.0]},
        }],
        "paragraph_runs": [{"start": 0, "end": len(text), "justification_code": 0}],
        "bbox": {"top": 40, "bottom": 140, "left": 40, "right": 400},
        "transform": [1.0, 0.0, 0.0, 1.0, 60.0, 40.0],
        "calibration": {"first_baseline_dy": 50.0, "baseline_deltas": [],
                        "rendered_lines": 1, "size_ratio": 1.0},
        "composite_inpaint": False,
        "slots": [{
            "id": 1, "slot_key": "slot1", "status": "auto_matched",
            "product_id": 1, "price_label": "default", "line_index": 0,
            "layer_path": "Pag 1/price", "layer_name": "price", "layer_index": 50,
            "layer_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "token_start": 0, "token_end": 4, "original_token": "$152",
            "amount_start": 1, "amount_end": 4, "original_amount": "152",
            "prefix": "$", "suffix": "",
        }],
    }


def _write_clean_project(tmp_path: Path, font_name: str) -> tuple[Path, Path]:
    compiled = tmp_path / "compiled"
    compiled.mkdir()
    icc, _name = IP.load_icc_bytes("Coated FOGRA39")
    bg = np.zeros((500, 800, 4), dtype=np.uint8)
    bg[..., 0:3] = 5
    bg_path = compiled / "pag1_bg_cmyk.tif"
    Image.fromarray(bg, "CMYK").save(
        str(bg_path), format="TIFF", icc_profile=icc, dpi=(300, 300),
    )

    manifest = {
        "generated_by": "autocarta.exporter.native_compositor",
        "template": {"id": 500, "variant_id": 1},
        "width": 800, "height": 500, "size_ratio": 1.0, "source": "",
        "pages": [{
            "slug": "pag1", "name": "Pag 1",
            "background": "pag1_bg_cmyk.tif",
            "background_path": "pag1_bg_cmyk.tif",
            "shared_background": False,
            "background_info": {"dpi": 300, "width": 800, "height": 500,
                                "preview_scale": 1.0},
            "price_layers": [_make_price_layer(font_name)],
        }],
    }
    mpath = compiled / "manifest.json"
    with open(mpath, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False)

    db = tmp_path / "data" / "autocarta.sqlite"
    db.parent.mkdir()
    BlueprintStore(str(db)).close()
    return mpath, db


def _seed_price(db: Path, value: str | None) -> None:
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO products (id, brand_id, menu_type, section, canonical_name,"
        " display_name, created_at, updated_at) VALUES (1, 1, 'desayunos', '',"
        " 'Plato', 'Plato', '2026-01-01', '2026-01-01')")
    if value is not None:
        conn.execute(
            "INSERT INTO product_prices (product_id, variant_id, price_label,"
            " current_price, final_price, active_in_variant, updated_at)"
            " VALUES (1, 1, 'default', ?, ?, 1, '2026-01-01')",
            (value, value))
    conn.commit()
    conn.close()


def _render_price_patch(manifest: Path, db: Path) -> tuple[np.ndarray, np.ndarray]:
    res = preview_engine.render_page_preview(
        str(manifest), str(db), 1, "pag1", prewarm=False,
    )
    assert res.get("ok") is True, res.get("error")
    raw = base64.b64decode(res["image_data_uri"].split(",", 1)[1])
    img = np.asarray(Image.open(io.BytesIO(raw)).convert("RGB")).astype(np.int16)
    bg_color = np.median(img[0:20, 0:20].reshape(-1, 3), axis=0)
    patch = img[40:140, 40:400]
    return patch, bg_color


def test_clean_compiled_preview_renders_unchanged_and_unmatched_prices(tmp_path):
    font_name = _installed_font_name()
    manifest, db = _write_clean_project(tmp_path, font_name)

    _seed_price(db, "152")
    patch, bg_color = _render_price_patch(manifest, db)
    ink = np.abs(patch - bg_color).max(axis=2) > 30
    assert ink.sum() >= 15, "precio sin cambios quedo invisible (sin tinta)"

    unmatched_db = tmp_path / "data" / "unmatched.sqlite"
    BlueprintStore(str(unmatched_db)).close()
    _seed_price(unmatched_db, None)
    patch, bg_color = _render_price_patch(manifest, unmatched_db)
    ink = np.abs(patch - bg_color).max(axis=2) > 30
    assert ink.sum() >= 15, "precio sin emparejar quedo invisible (sin tinta)"


def test_rescale_price_layers_always_disables_composite_inpaint():
    layers = [{"layer_index": 1, "composite_inpaint": True,
               "bbox": {"top": 1, "left": 2, "bottom": 3, "right": 4}}]
    same = template_compiler._rescale_price_layers(layers, 1.0, 1.0)
    assert same[0]["composite_inpaint"] is False
    scaled = template_compiler._rescale_price_layers(layers, 1.0, 0.5)
    assert scaled[0]["composite_inpaint"] is False


# --------------------------------------------------------------------------- #
# Gate 3: la mascara de capa manda sobre el trazo y el relleno vectorial      #
# --------------------------------------------------------------------------- #

class _FakeLayeredDoc:
    width = 200
    height = 200
    n_color_channels = 4
    color_mode = "CMYK"

    def __init__(self) -> None:
        self.mask = np.full((200, 200), 255, dtype=np.uint8)
        self.mask[:, 100:] = 0

    def read_channel_cropped(self, f, rec, cid, h, w, ry0, ry1, rx0, rx1):
        return self.mask[ry0:ry1, rx0:rx1].copy()


def _vector_rect_rec(fill_enabled: bool, stroke_enabled: bool) -> dict:
    corners = [(20, 20), (180, 20), (180, 180), (20, 180)]
    knots = [((x / 200.0, y / 200.0),) * 3 for x, y in corners]
    vm = {
        "invert": False, "not_link": False, "disable": False,
        "initial_fill_all": False,
        "subpaths": [{"closed": True, "op": 1, "knots": knots}],
    }
    ink = {"Cyn ": 0, "Mgnt": 0, "Ylw ": 0, "Blck": 100}
    return {
        "bbox": {"top": 20, "left": 20, "bottom": 180, "right": 180},
        "channel_offsets": {-1: (0, 0), -2: (0, 0)},
        "mask": {"top": 0, "left": 0, "bottom": 200, "right": 200,
                 "default_color": 255, "disabled": False, "invert": False,
                 "real": None},
        "solid_color": {"space": "CMYK", "C": 0, "M": 0, "Y": 0, "K": 100},
        "vector_mask": vm,
        "vector_stroke": {
            "fillEnabled": fill_enabled,
            "strokeEnabled": stroke_enabled,
            "strokeStyleLineWidth": 8.0,
            "strokeStyleContent": ink,
            "strokeStyleOpacity": 100,
        },
    }


def _alpha_canvas(alpha: np.ndarray, top: int, left: int, size: int) -> np.ndarray:
    full = np.zeros((size, size), dtype=np.float32)
    y0, x0 = max(0, top), max(0, left)
    y1, x1 = min(size, top + alpha.shape[0]), min(size, left + alpha.shape[1])
    if y1 > y0 and x1 > x0:
        full[y0:y1, x0:x1] = alpha[y0 - top:y1 - top, x0 - left:x1 - left]
    return full


def test_vector_stroke_respects_user_raster_mask():
    doc = _FakeLayeredDoc()
    rec = _vector_rect_rec(fill_enabled=False, stroke_enabled=True)

    for scale in (1.0, 0.5):
        built = NC._build_layer_pixels(None, doc, rec, scale=scale)
        assert built is not None
        col, alpha, top, left = built
        assert col.ndim == 3
        full = _alpha_canvas(alpha, top, left, int(round(200 * scale)))
        left_zone = full[:, :int(round(100 * scale))]
        right_zone = full[:, int(round(105 * scale)):]
        assert float(left_zone.max()) > 0.5, "el trazo desaparecio en la zona blanca"
        assert float(right_zone.max()) <= 1e-4, "el trazo atraveso la mascara negra"

    both = _vector_rect_rec(fill_enabled=True, stroke_enabled=True)
    built = NC._build_layer_pixels(None, doc, both, scale=1.0)
    assert built is not None
    _col, alpha, top, left = built
    full = _alpha_canvas(alpha, top, left, 200)
    assert float(full[:, 105:].max()) <= 1e-4, "relleno/trazo atraveso la mascara negra"


def test_empty_vector_mask_never_falls_back_to_fullscreen_gradient():
    """Una forma con vector_mask de area cero nunca debe tapar la pagina con degradado."""
    from types import SimpleNamespace
    doc = SimpleNamespace(width=200, height=200, n_color_channels=4, color_mode="CMYK")
    rec = {
        "index": 95,
        "name": "Forma 4",
        "bbox": {"top": 0, "left": 0, "bottom": 0, "right": 0},
        "channel_offsets": {},
        "solid_color": None,
        "gradient_fill": {"Angl": {"value": 90.0}, "Grad": {}},
        "vector_mask": {"disable": False, "invert": False, "subpaths": []},
        "vector_stroke": {"fillEnabled": True, "strokeEnabled": False},
        "mask": None,
    }
    assert NC._build_layer_pixels(None, doc, rec, scale=0.5) is None


def test_drop_shadow_uses_real_color_and_preview_scale():
    """DropShadow lee params['color'] (no cae a gris claro K=0) y escala blur en vista previa."""
    from autocarta.exporter import standalone_exporter as SE

    layer = {
        "transform": [0.34, 0.0, 0.0, 0.34, 100.0, 100.0],
        "effects": {
            "masterFXSwitch": True,
            "effects": [{
                "key": "DrSh",
                "enabled": True,
                "params": {
                    "Opct": {"value": 38.0, "unit": "#Prc"},
                    "blur": {"value": 58.0, "unit": "#Pxl"},
                    "color": {"space": "CMYK", "C": 75.94, "M": 66.11, "Y": 60.61, "K": 81.96},
                    "blend_mode": "Nrml",
                },
            }],
        },
    }
    sc = SE._shadow_params(layer, {})
    assert sc is not None
    # Negro CMYK real (K > 180), jamas gris claro K=0
    assert float(sc["color_cmyk"][3]) > 180.0, sc["color_cmyk"]
    # Escalado a preview (~0.34x): blur_eff ~ 19.7 -> spread ~ 10.2 (no ~30.2!)
    assert sc["spread_px"] < 14.0, sc["spread_px"]
    assert sc["sigma_px"] < 5.0, sc["sigma_px"]


# --------------------------------------------------------------------------- #
# Gate 4: subpaths vectoriales abiertos y aislamiento determinista de Ligas   #
# --------------------------------------------------------------------------- #

def test_open_vector_subpath_does_not_close_and_renders_2pt_lines():
    """Regresion Pag 9/10: subpaths abiertos (closed=False) nunca se cierran ni desaparecen."""
    doc = _FakeLayeredDoc()
    # 1) Bracket abierto de 5 puntos (como Pag 10 / Forma 3)
    pts5 = [(0.15, 0.30), (0.15, 0.70), (0.75, 0.70), (0.75, 0.20), (0.85, 0.20)]
    knots5 = [(p, p, p) for p in pts5]
    rec5 = {
        "bbox": {"top": 0, "left": 0, "bottom": 0, "right": 0},
        "solid_color": {"space": "CMYK", "C": 0.0, "M": 0.0, "Y": 0.0, "K": 0.0},
        "gradient_fill": None,
        "vector_mask": {"disable": False, "invert": False, "initial_fill_all": False,
                        "subpaths": [{"closed": False, "op": 1, "knots": knots5}]},
        "vector_stroke": {
            "strokeEnabled": True,
            "fillEnabled": False,
            "strokeStyleLineWidth": {"unit": "#Pxl", "value": 6.0},
            "strokeStyleOpacity": {"unit": "#Prc", "value": 100.0},
            "strokeStyleContent": {"Clr ": {"Rd  ": 255.0, "Grn ": 255.0, "Bl  ": 255.0}},
        },
        "channel_offsets": {},
        "mask": None,
    }
    res5 = NC._build_layer_pixels(None, doc, rec5, scale=1.0)
    assert res5 is not None
    _c5, a5, t5, l5 = res5
    # Segmento real inferior (y=140, x=90) debe tener trazo visible
    assert float(a5[140 - t5, 90 - l5]) > 0.7
    # Punto medio de la falsa diagonal de cierre entre (170,40) y (30,60) -> (100,50) debe ser 0!
    assert float(a5[50 - t5, 100 - l5]) < 0.05

    # 2) Linea abierta de 2 puntos (como Pag 9 Forma 1/2 y Pag 10 Forma 4)
    pts2 = [(0.20, 0.50), (0.80, 0.50)]
    knots2 = [(p, p, p) for p in pts2]
    rec2 = dict(rec5,
                vector_mask={"disable": False, "invert": False, "initial_fill_all": False,
                             "subpaths": [{"closed": False, "op": 1, "knots": knots2}]},
                vector_stroke=dict(rec5["vector_stroke"], fillEnabled=True))
    for sc in (1.0, 0.5):
        res2 = NC._build_layer_pixels(None, doc, rec2, scale=sc)
        assert res2 is not None, f"linea de 2 puntos quedo invisible a scale={sc}"
        _c2, a2, _t2, _l2 = res2
        assert float(a2.max()) > 0.5


def test_link_slot_info_isolated_by_template_and_move_preserves_descriptions(tmp_path):
    """Regresion Pag 11: _link_slot_info nunca roba slots de otra plantilla y mover 1 fila no borra descripciones."""
    from autocarta.webview_bridge import AutoCartaBridge

    db = tmp_path / "links_iso.sqlite"
    BlueprintStore(str(db)).close()
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    conn.execute(
        "INSERT INTO products (id, brand_id, menu_type, section, canonical_name,"
        " display_name, created_at, updated_at) VALUES (1, 1, 'bebidas', '',"
        " 'Bebida TPL1', 'Bebida TPL1', '2026-01-01', '2026-01-01')")
    conn.execute(
        "INSERT INTO blueprint_slots (id, template_id, page_name, layer_index, layer_path,"
        " layer_name, line_index, token_start, token_end, amount_start, amount_end,"
        " original_token, original_amount, product_id, slot_key, bbox_json, updated_at) VALUES"
        " (1, 1, 'Pag 13', 10, 'Pag 13 / $50', '$50', 0, 0, 3, 1, 3, '$50', '50', 1, 'k1',"
        " '{\"layer_bbox\":{\"top\":487,\"left\":1752}}', '2026-01-01')")
    conn.commit()
    # Consultar con slot_id=1 para template_id=22 NO debe devolver el slot de template_id=1
    leaked = AutoCartaBridge._link_slot_info(conn, [0, 1], template_id=22, page_name="Pag 11")
    conn.close()
    assert 1 not in leaked, leaked

    # _move_dish_with_price: desplazamiento cero no modifica ni un pixel; mover fila 1 no borra descripcion entre fila 0 y 1
    bg = np.full((220, 300, 4), 10, dtype=np.uint8)
    bg[30:42, 40:180] = 220   # titulo fila 0
    bg[55:75, 40:200] = 200   # descripcion debajo de fila 0 (NO debe borrarse!)
    bg[110:122, 40:180] = 220  # titulo fila 1
    layout = {"rows": [(28, 44), (108, 124)], "block": (28, 124), "x0": 35, "x1": 205}

    arr0 = bg.copy()
    assert preview_engine._move_dish_with_price(arr0, bg, layout, [0.0, 0.0], [0.0, 0.0]) is None
    assert np.array_equal(arr0, bg)

    arr1 = bg.copy()
    rect = preview_engine._move_dish_with_price(arr1, bg, layout, [0.0, 30.0], [0.0, 0.0])
    assert rect is not None
    # Descripcion intermedia (y=55..75) y titulo quieto (y=30..42) 100% intactos
    assert np.array_equal(arr1[30:42, 40:180], bg[30:42, 40:180])
    assert np.array_equal(arr1[55:75, 40:200], bg[55:75, 40:200])
    # Fila 1 movida +30 px aparece en y=140..152
    assert int(arr1[140:152, 40:180].mean()) > 180
