"""Guías horizontales por columna y alineación de precios al ras del platillo.

Páginas sintéticas con dos columnas de precio:
  * izquierda: fondo oscuro + letras claras;
  * derecha: fondo claro + letras oscuras.
Cada renglón de platillo se dibuja unos px arriba de la baseline del precio y
con una "patita" de descendente para comprobar que no se toma como base.
"""

from __future__ import annotations

import json
import os

import numpy as np
from PIL import Image

from autocarta import preview_engine as PE
from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge

WIDTH, HEIGHT = 1800, 1000
DISH_DELTA = -5.0      # px: el platillo queda 5 px arriba de la baseline del precio
ROW_GAP = 120.0
LEFT_PRICE = (760.0, 800.0)
RIGHT_PRICE = (1720.0, 1760.0)
LEFT_DISH_X = (90, 420)
RIGHT_DISH_X = (980, 1300)
DARK_BG, LIGHT_INK = 155, 15      # CMYK: fondo café, letras claras
LIGHT_BG, DARK_INK = 20, 200      # CMYK: papel claro, letras oscuras


def _style_runs(text: str) -> list:
    return [{
        "start": 0, "end": len(text), "font_name": "ArialMT", "font_size": 10.0,
        "index": 0, "tracking": 0, "leading": 14.0,
        "fill_color": {"Values": [0, 0.0, 0.0, 0.0, 1.0]},
    }]


def _price_layer(layer_index: int, price: tuple, lines: int) -> dict:
    text = "\r".join(["$45"] * lines)
    slots = [{
        "id": layer_index * 10 + k,
        "layer_index": layer_index,
        "line_index": k,
        "layer_path": "Pag 1 / precio %d" % layer_index,
        "dish_layer_path": "Pag 1 / platillos %d" % layer_index,
        "is_inline": False,
        "visible": True,
    } for k in range(lines)]
    return {
        "layer_index": layer_index,
        "layer_path": "Pag 1 / precio %d" % layer_index,
        "layer_name": "PL %d" % layer_index,
        "text": text,
        "original_text": text,
        "visible": True,
        "bbox": {"top": 0.0, "bottom": float(HEIGHT),
                 "left": price[0], "right": price[1]},
        # size_ratio 3 -> font_px 30; baselines fijas por calibración.
        "size_ratio": 3.0,
        "transform": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        "calibration": {"first_baseline_dy": 200.0,
                        "baseline_deltas": [ROW_GAP] * (lines - 1)},
        "style_runs": _style_runs(text),
        "slots": slots,
    }


def _build_project(tmp_path, slug: str = "pag_1"):
    ws = tmp_path / "ws"
    db = str(ws / "data" / "autocarta.sqlite")
    comp = ws / "compiled" / "carta_test"
    comp.mkdir(parents=True)
    os.makedirs(os.path.dirname(db), exist_ok=True)

    layers = [_price_layer(10, LEFT_PRICE, 2), _price_layer(20, RIGHT_PRICE, 2)]
    page = {
        "name": "Pag 1",
        "slug": slug,
        "background": "pag_1.tif",
        "width": WIDTH,
        "height": HEIGHT,
        "dpi": 300.0,
        "price_layers": layers,
    }
    manifest = {
        "slug": "carta_test",
        "dpi": 300.0,
        "template": {"id": 0, "name": "Carta Test", "variant_id": 0},
        "pages": [page],
    }

    baselines = {}
    for layer in layers:
        geom = PE.price_layer_geometry(layer, 1.0)
        assert geom is not None, "la geometria sintetica no resolvio la fuente"
        for line_index, y in (geom.get("baselines") or {}).items():
            baselines[(layer["layer_index"], int(line_index))] = float(y)

    arr = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    arr[:, :WIDTH // 2] = DARK_BG       # columna izquierda: fondo oscuro
    arr[:, WIDTH // 2:] = LIGHT_BG      # columna derecha: fondo claro
    for layer in layers:
        dark_column = layer["layer_index"] == 10
        ink = LIGHT_INK if dark_column else DARK_INK
        x0, x1 = LEFT_DISH_X if dark_column else RIGHT_DISH_X
        for line_index in range(2):
            y = baselines[(layer["layer_index"], line_index)]
            bottom = int(round(y + DISH_DELTA))
            arr[bottom - 16:bottom + 1, x0:x1] = ink
            # Descendente angosto (p/g): pocas columnas, nunca la base.
            arr[bottom + 1:bottom + 5, x0 + 30:x0 + 32] = ink
    Image.fromarray(arr, mode="CMYK").save(
        comp / "pag_1.tif", format="TIFF", dpi=(300, 300))

    repo = CatalogRepository(db)
    try:
        brand_id = repo.ensure_brand("TEST", "Test Brand")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path,"
            " metadata_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (brand_id, variant_id, "comidas", "Carta Test", str(comp / "manifest.json"),
             "{}", "2026-11-22T00:00:00Z"),
        )
        tid = int(cur.lastrowid)
        manifest["template"] = {"id": tid, "name": "Carta Test",
                                "variant_id": variant_id}
        repo.conn.commit()
    finally:
        repo.close()

    (comp / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    bridge = AutoCartaBridge(
        workspace_dir=str(ws),
        db_path=db,
        compiled_root=str(ws / "compiled"),
        exports_root=str(ws / "exports"),
    )
    return bridge, tid, str(comp / "manifest.json"), manifest, page


def test_measure_deltas_dark_and_light_columns_ignore_descenders(tmp_path):
    bridge, _tid, manifest_path, manifest, page = _build_project(tmp_path)
    deltas = PE.measure_dish_price_baseline_deltas(
        manifest_path, manifest, page, bridge.db_path)
    # La patita del descendente no debe arrastrar la base hacia abajo.
    assert set(deltas) == {10, 20}, deltas
    for layer_index in (10, 20):
        assert abs(deltas[layer_index] - (DISH_DELTA + 0.5)) <= 0.75, deltas


def test_guides_span_own_column_without_crossing(tmp_path):
    bridge, _tid, manifest_path, _manifest, page = _build_project(
        tmp_path, slug="pag_guides")
    guides = PE.get_page_guides(manifest_path, "pag_guides", bridge.db_path)
    assert guides["ok"], guides.get("error")
    columns = PE.page_dish_columns(manifest_path, _manifest, page, bridge.db_path)
    width = float(guides["width"])
    for entry in guides["horizontal_guides"]:
        assert entry["x_start_norm"] < entry["x_end_norm"], entry
        assert 0.0 <= entry["x_start_norm"] <= 1.0
        assert 0.0 <= entry["x_end_norm"] <= 1.0
        # Se conservan las claves historicas que usa el overlay.
        for key in ("baseline_px", "baseline_norm", "y_norm", "layer_index",
                    "line_index", "top_norm", "bottom_norm"):
            assert key in entry, key
    left = [e for e in guides["horizontal_guides"] if e["layer_index"] == 10]
    right = [e for e in guides["horizontal_guides"] if e["layer_index"] == 20]
    assert left and right
    for entry in left:
        assert entry["x_start_norm"] * width <= columns[10][0] + 1.0, entry
        assert entry["x_end_norm"] * width >= LEFT_PRICE[1], entry
    for entry in right:
        assert entry["x_start_norm"] * width <= columns[20][0] + 1.0, entry
        assert entry["x_end_norm"] * width >= RIGHT_PRICE[1], entry
    # La guia de la columna izquierda termina antes de empezar la derecha.
    assert max(e["x_end_norm"] for e in left) < min(e["x_start_norm"] for e in right)


def test_align_prices_to_dishes_undo_and_already_aligned(tmp_path):
    bridge, tid, _manifest_path, _manifest, _page = _build_project(
        tmp_path, slug="pag_align")
    key = (tid, "pag_align")
    history = bridge._links_history.setdefault(key, {"undo": [], "redo": []})

    aligned = bridge.align_prices_to_dishes(tid, "pag_align")
    assert aligned["ok"], aligned.get("error")
    assert aligned["already_aligned"] is False
    assert aligned["aligned_layers"] == 2, aligned
    assert set(aligned["deltas"]) == {"10", "20"}, aligned["deltas"]
    price_dy = {}
    for group in aligned["groups"]:
        for pair in group["pairs"]:
            price_dy[int(pair["price_layer_index"])] = pair["price_dy_offset"]
            assert pair["price_dy_offset"] == aligned["deltas"][str(pair["price_layer_index"])]
            # El rectangulo del platillo no se mueve con price_dy.
            height = float(aligned["height"])
            assert abs((pair["dish_box"]["y"] - pair["price_box"]["y"]) * height
                       - (-pair["price_dy_offset"])) <= 0.01
    assert set(price_dy) == {10, 20}
    for layer_index in (10, 20):
        assert abs(price_dy[layer_index] - (DISH_DELTA + 0.5)) <= 0.75, price_dy
    assert len(history["undo"]) == 1

    # Ya alineado: no cambia nada ni ensucia el Undo.
    again = bridge.align_prices_to_dishes(tid, "pag_align")
    assert again["ok"], again.get("error")
    assert again["already_aligned"] is True
    assert again["aligned_layers"] == 0
    assert len(history["undo"]) == 1

    undone = bridge.undo_link_move(tid, "pag_align")
    assert undone["ok"], undone.get("error")
    assert undone["undone"] is True
    assert history["undo"] == []
    for group in undone["groups"]:
        for pair in group["pairs"]:
            assert pair["price_dy_offset"] == 0.0

    # Tras deshacer, volver a alinear si aplica el desplazamiento.
    realigned = bridge.align_prices_to_dishes(tid, "pag_align")
    assert realigned["ok"], realigned.get("error")
    assert realigned["already_aligned"] is False
    assert realigned["aligned_layers"] == 2
    assert len(history["undo"]) == 1
