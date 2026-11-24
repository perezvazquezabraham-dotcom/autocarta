"""Regresion: el manifiesto de preview nunca incluye capas inactivas."""
from __future__ import annotations

from autocarta import onboarding
from autocarta.exporter import template_compiler as TC


def _layer(index: int, path: str, visible: bool = True) -> dict:
    return {
        "index": index,
        "name": path.split(" / ")[-1],
        "path": path,
        "visible": visible,
        "effective_visible": visible,
        "bbox": {"top": 10, "left": 20, "bottom": 70, "right": 200},
        "text": {
            "text": "$100\r",
            "transform": [1.0, 0.0, 0.0, 1.0, 20.0, 10.0],
            "engine": {"style_runs": [], "paragraph_runs": []},
        },
    }


def _slot(layer: dict) -> dict:
    return {
        "layer_index": layer["index"],
        "layer_path": layer["path"],
        "layer_name": layer["name"],
        "layer_visible": layer["visible"],
        "page_name": "Pag 5",
    }


def test_price_layer_constructor_excludes_hidden_child_and_subgroup():
    hidden_child = _layer(10, "Pag 5 / Grupo 1 / CLASICOS MVC / $157", visible=False)
    hidden_group_child = _layer(11, "Pag 5 / Grupo oculto / $158")
    active_child = _layer(26, "Pag 5 / OMELLETES / $152")
    layers = {layer["index"]: layer for layer in (hidden_child, hidden_group_child, active_child)}
    groups = [
        {"path": "Pag 5", "name": "Pag 5", "visible": False},
        {"path": "Pag 5 / Grupo 1", "name": "Grupo 1", "visible": True},
        {"path": "Pag 5 / Grupo 1 / CLASICOS MVC", "name": "CLASICOS MVC", "visible": True},
        {"path": "Pag 5 / Grupo oculto", "name": "Grupo oculto", "visible": False},
        {"path": "Pag 5 / OMELLETES", "name": "OMELLETES", "visible": True},
    ]

    result = onboarding._build_price_layers_for_page(
        [_slot(layer) for layer in layers.values()], layers, 1.0,
        clean_background=True, groups=groups,
    )

    assert [layer["layer_index"] for layer in result] == [26]


def test_aligned_price_layers_excludes_hidden_child():
    hidden = _layer(10, "Pag 5 / Grupo 1 / CLASICOS MVC / $157", visible=False)
    active = _layer(26, "Pag 5 / OMELLETES / $152")
    inspected = {
        "layers": [hidden, active],
        "groups": [
            {"path": "Pag 5", "name": "Pag 5", "visible": False},
            {"path": "Pag 5 / Grupo 1", "name": "Grupo 1", "visible": True},
            {"path": "Pag 5 / Grupo 1 / CLASICOS MVC", "name": "CLASICOS MVC", "visible": True},
            {"path": "Pag 5 / OMELLETES", "name": "OMELLETES", "visible": True},
        ],
    }
    blueprint = {"slots": [_slot(hidden), _slot(active)]}
    page = {"name": "Pag 5", "price_layers": []}

    result = TC._aligned_price_layers(page, inspected, blueprint, {}, 1.0)

    assert [layer["layer_index"] for layer in result] == [26]
