"""Cajas de liga: precio separado vs capa integrada, y bandas de columna.

Caso real (Hospitales/San Pedro Pag 1): las columnas de precio tienen texto
desbordado oculto al final (\"crema batida y caramelo.\"). Ese texto no debe
convertir la capa en \"integrada\", porque colapsaría la caja del platillo a la
del precio.
"""

import os

import numpy as np
import pytest
from PIL import Image

from autocarta import preview_engine as PE
from autocarta.links_model import LinkPair, is_integrated_price_layer


def _slot(line_index, dish_path="Pag 1 / platillos", layer_path="Pag 1 / precios",
          layer_index=12):
    return {
        "layer_index": layer_index,
        "line_index": line_index,
        "layer_path": layer_path,
        "dish_layer_path": dish_path,
        "is_inline": False,
    }


def test_separate_price_column_with_hidden_overflow_text_is_not_integrated():
    layer = {
        "layer_index": 12,
        "layer_path": "Pag 1 / $45  $45  $81",
        # Las primeras líneas son los slots; la última es desbordamiento oculto.
        "original_text": "$45\r\r$45\r\r$81\rcrema batida y caramelo.  \r",
        "slots": [_slot(0), _slot(2), _slot(4)],
    }
    assert is_integrated_price_layer(layer) is False

    pair = LinkPair(
        slot_id=1, dish_label="Americano refill", dish_layer_index=-1,
        price_layer_index=12, line_index=2, dish_bbox={}, price_bbox={},
    )
    assert is_integrated_price_layer(layer, pair) is False
    # Si el platillo declara vivir en otra capa, tampoco es integrada.
    separate_pair = LinkPair(
        slot_id=1, dish_label="Americano refill", dish_layer_index=11,
        price_layer_index=12, line_index=2, dish_bbox={}, price_bbox={},
    )
    assert is_integrated_price_layer(layer, separate_pair) is False


def test_genuinely_integrated_layer_is_integrated():
    # Nombre y precio en la misma línea del slot, misma capa.
    same_layer = {
        "layer_index": 20,
        "layer_path": "Pag 1 / Americano $45",
        "original_text": "Americano $45\r$61",
        "slots": [{
            "layer_index": 20, "line_index": 0,
            "layer_path": "Pag 1 / Americano $45",
            "dish_layer_path": "Pag 1 / Americano $45",
            "is_inline": False,
        }],
    }
    assert is_integrated_price_layer(same_layer) is True
    assert is_integrated_price_layer({
        "text": "$49 $56 IND $149 / PAQ $219",
        "slots": [{"is_inline": True}],
    }) is True
    pair = LinkPair(0, "Americano", 20, 20, 0, {}, {})
    assert is_integrated_price_layer({"text": "$100"}, pair) is True


def _synthetic_dark_two_columns():
    """Fondo oscuro con nombres claros en dos columnas y precios a su derecha."""
    arr = np.full((600, 1000, 4), 60, dtype=np.uint8)
    blocks = ((88, 100, 380), (138, 100, 380), (88, 550, 830), (138, 550, 830))
    for top, left, right in blocks:
        arr[top:top + 16, left:right] = 240
    return arr


def _price_layer(layer_index, left, right):
    return {
        "layer_index": layer_index,
        "layer_path": "Pag 1 / $45 $61",
        "bbox": {"top": 60, "left": left, "bottom": 200, "right": right},
        "original_text": "$45\r$61",
        "slots": [_slot(0, layer_index=layer_index),
                  _slot(1, layer_index=layer_index)],
    }


def test_dark_two_column_bands_cover_dish_names_without_crossing(tmp_path, monkeypatch):
    page = {
        "name": "Pag 1",
        "slug": "consistency-two-columns",
        "price_layers": [
            _price_layer(10, 420.0, 460.0),
            _price_layer(20, 870.0, 910.0),
        ],
    }
    manifest = {"template": {"id": 777}, "width": 1000, "height": 600}
    bg_path = os.path.join(str(tmp_path), "bg.png")
    Image.new("RGB", (1000, 600), "white").save(bg_path)
    bg_entry = {"scale": 1.0, "cmyk": _synthetic_dark_two_columns()}
    geometry = {"baselines": {0: 100.0, 1: 150.0}, "font_px": 20.0}

    monkeypatch.setattr(PE._CACHE, "manifest_with_key",
                        lambda _path: (("consistency-two-columns",), manifest))
    monkeypatch.setattr(PE, "_bg_path", lambda *_args: bg_path)
    monkeypatch.setattr(PE._CACHE, "background", lambda *_args, **_kw: bg_entry)
    monkeypatch.setattr(PE, "price_layer_geometry",
                        lambda _pl, _ratio: dict(geometry))

    for layer in page["price_layers"]:
        assert is_integrated_price_layer(layer) is False

    columns = PE.page_dish_columns("unused.json", manifest, page, "")

    left = columns[10]
    right = columns[20]
    # Columna izquierda: cubre el nombre y termina antes de su precio.
    assert left[0] <= 100.0
    assert left[1] >= 379.0
    assert left[1] < 420.0
    # Columna derecha: no invade la izquierda ni su propio precio.
    assert right[0] > 460.0
    assert right[0] <= 550.0
    assert right[1] >= 829.0
    assert right[1] < 870.0


@pytest.mark.parametrize("layer_index,price_left", [(5, 844.0), (6, 844.0),
                                                    (10, 844.0), (12, 415.0),
                                                    (29, 404.0)])
def test_hospitales_page1_layers_are_separate(layer_index, price_left):
    """Réplica literal de las 5 capas de precio reales de Hospitales Pag 1."""
    layer = {
        "layer_index": layer_index,
        "layer_path": "Pag 1 / $45 $45 $81 $81",
        "bbox": {"top": 249, "left": price_left, "bottom": 521,
                 "right": price_left + 37},
        "original_text": "$45\r\r$45\r\r$81\r$66\rcrema batida y caramelo.  \r",
        "slots": [_slot(0, layer_index=layer_index),
                  _slot(2, layer_index=layer_index),
                  _slot(4, layer_index=layer_index)],
    }
    assert is_integrated_price_layer(layer) is False


def test_dish_ink_layout_uses_local_band_median_on_split_dark_light_page():
    """Mitad superior oscura con texto claro + mitad inferior clara (foto):
    no debe marcar el fondo oscuro como tinta hasta x=0."""
    import numpy as np
    from autocarta.preview_engine import _dish_ink_layout

    h, w = 400, 300
    # CMYK: valores altos = oscuro (fondo café), valores bajos = claro (texto blanco / foto)
    arr = np.full((h, w, 4), 20, dtype=np.uint8)       # mitad inferior clara (foto)
    arr[:180, :, :] = 155                              # mitad superior oscura (cortina)
    # Texto claro de platillo entre x=40..120, y=50..62 (precio a x=150)
    arr[50:62, 40:120, :] = 15

    layout = _dish_ink_layout(arr, baselines=[60.0], font_px=14.0, f=1.0, price_left_px=150.0)
    assert layout is not None
    assert 30 <= layout["x0"] <= 42, f"x0 se escapó al borde izquierdo: {layout}"
    assert 115 <= layout["x1"] <= 130, f"x1 inesperado: {layout}"
