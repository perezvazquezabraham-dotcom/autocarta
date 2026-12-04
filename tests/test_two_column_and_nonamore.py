"""Regresiones: 2 columnas, texto recortado y paginas anidadas estilo Nonamore.

Ejecutar:
    python -m pytest -q tests/test_two_column_and_nonamore.py
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from autocarta import onboarding
from autocarta.blueprint import matcher
from autocarta.blueprint.visibility import is_layer_active_in_page


def _text_layer(index, path, lines, bbox, *, size=50, font="Futura-Bold",
                visible=True, shape_type=None, box_bounds=None):
    text = "\r".join(lines) + "\r"
    engine = {
        "text": text,
        "style_runs": [{
            "start": 0, "end": len(text), "font_name": font, "font_size": size,
            "leading": size * 1.2, "auto_leading": True,
        }],
        "paragraph_runs": [{"start": 0, "end": len(text)}],
        "font_set": [{"Name": font}],
    }
    if shape_type is not None:
        engine["shape_type"] = shape_type
    if box_bounds is not None:
        engine["box_bounds"] = box_bounds
    return {
        "index": index, "name": lines[0] if lines else path.rsplit(" / ", 1)[-1],
        "path": path, "visible": visible,
        "bbox": {"top": bbox[0], "left": bbox[1],
                 "bottom": bbox[2], "right": bbox[3]},
        "text": {"text": text, "transform": [1.0, 0.0, 0.0, 1.0,
                                             float(bbox[1]), float(bbox[0])],
                 "engine": engine},
        "effects": None,
    }


def _slots(layers, page="Pag 1"):
    catalog = {"products": []}
    return matcher._build_page(page, layers, catalog, "comidas", [], [])


# ---------------------------------------------------------------------------
# 1. Dos columnas: la columna izquierda alta no roba los precios de la derecha
# ---------------------------------------------------------------------------
def test_two_column_pairs_right_prices_with_right_names():
    left = _text_layer(1, "Pag 1 / izquierda", [
        "Limonada", "Naranjada", "Conga", "Rusa", "Jamaica", "Horchata",
    ], (-200, 100, 400, 400))
    right = _text_layer(2, "Pag 1 / derecha", [
        "Smoothie mango", "Smoothie fresa", "Smoothie blueberry",
    ], (20, 420, 160, 490))
    prices = _text_layer(3, "Pag 1 / precios", ["$10", "$20", "$30"],
                         (0, 500, 172, 600))

    slots = _slots([left, right, prices])
    dishes = [s["matched_dish_text"] for s in slots]
    assert dishes == ["Smoothie mango", "Smoothie fresa", "Smoothie blueberry"]
    assert len(dishes) == len(set(dishes)) == 3
    assert all(s["dish_layer_path"] == "Pag 1 / derecha" for s in slots)


# ---------------------------------------------------------------------------
# 2. Caja de parrafo recortada: solo las lineas visibles son slots
# ---------------------------------------------------------------------------
def test_clipped_paragraph_only_emits_visible_lines():
    clipped = _text_layer(
        1, "Pag 1 / recortada",
        ["$%d" % (10 * (i + 1)) for i in range(12)],
        (0, 0, 172, 120), shape_type=1, box_bounds=[0.0, 0.0, 620.0, 180.0],
    )
    full = _text_layer(
        2, "Pag 1 / completa",
        ["$%d" % (200 + 10 * i) for i in range(12)],
        (300, 0, 1020, 120), shape_type=1, box_bounds=[0.0, 0.0, 620.0, 720.0],
    )
    plain = _text_layer(
        3, "Pag 1 / sin_caja",
        ["$%d" % (400 + 10 * i) for i in range(12)],
        (500, 0, 1220, 120),
    )

    slots = _slots([clipped, full, plain])
    clipped_slots = [s for s in slots if s["layer_index"] == 1]
    assert [s["line_index"] for s in clipped_slots] == [0, 1, 2]
    assert len([s for s in slots if s["layer_index"] == 2]) == 12
    assert len([s for s in slots if s["layer_index"] == 3]) == 12


# ---------------------------------------------------------------------------
# 3. Paginas anidadas estilo Nonamore (NONNA visible + NONNA FINE oculto)
# ---------------------------------------------------------------------------
def _nested_inspect():
    groups = [
        {"path": "NONNA", "name": "NONNA", "visible": True},
        {"path": "NONNA FINE", "name": "NONNA FINE", "visible": False},
    ]
    layers = []
    idx = 1
    for child, text in (
        ("PIZZA", "Pizza margarita"), ("PASTA", "Pasta carbonara"),
        ("BEBIDAS", "Limonada"),
    ):
        for g in (f"NONNA / {child}", f"NONNA / {child} / Grupo 1"):
            groups.append({"path": g, "name": g.rsplit(" / ", 1)[-1],
                           "visible": g.count(" / ") < 2})
        layers.append(_text_layer(
            idx, f"NONNA / {child}", [text, "Detalle"], (0, 0, 700, 700)))
        idx += 1
        layers.append(_text_layer(
            idx, f"NONNA / {child} / precio", ["$100"], (10, 750, 90, 900)))
        idx += 1
        layers.append(_text_layer(
            idx, f"NONNA / {child} / Grupo 1 / precio", ["$999"],
            (110, 750, 190, 900)))
        idx += 1
    for child in ("PORTADA", "CONTRAPORTADA"):
        groups.append({"path": f"NONNA / {child}", "name": child, "visible": False})
        layers.append(_text_layer(idx, f"NONNA / {child}", [child],
                                  (0, 0, 1000, 1000)))
        idx += 1
    groups.append({"path": "NONNA FINE / PIZZA", "name": "PIZZA", "visible": True})
    layers.append(_text_layer(idx, "NONNA FINE / PIZZA", ["$777"],
                              (0, 0, 700, 700)))
    return {"width": 1000, "height": 1000, "groups": groups, "layers": layers,
            "format": "TIFF"}


def test_nested_nonamore_pages_and_hidden_subgroups():
    inspected = _nested_inspect()
    nested = onboarding._nested_pag_groups(inspected)
    assert [label for label, _path in nested] == [
        "PORTADA", "PIZZA", "PASTA", "BEBIDAS", "CONTRAPORTADA"]
    assert all(path.startswith("NONNA / ") for _label, path in nested)
    assert not any("NONNA FINE" in path for _label, path in nested)

    pages = {name: (layers, root)
             for name, layers, root in onboarding._group_pages(inspected)}
    assert set(pages) == {"PORTADA", "PIZZA", "PASTA", "BEBIDAS", "CONTRAPORTADA"}
    assert pages["PIZZA"][1] == "NONNA / PIZZA"
    assert len(pages["PIZZA"][0]) == 3

    groups = inspected["groups"]
    pizza_layers = pages["PIZZA"][0]
    assert onboarding._layer_active(
        pizza_layers[1], groups, "NONNA / PIZZA") is True
    assert is_layer_active_in_page(pizza_layers[2], groups,
                                   page_root="NONNA / PIZZA") is False
    assert onboarding._layer_active(
        inspected["layers"][-1], groups, "NONNA / PIZZA") is False
    assert is_layer_active_in_page(
        inspected["layers"][-1], groups,
        page_root="NONNA FINE / PIZZA") is True


# ---------------------------------------------------------------------------
# 4. Manifest: se invalida si el maestro cambio (tamano o mtime)
# ---------------------------------------------------------------------------
def _manifest(template_id, target, source_size, source_mtime_ns):
    return {
        "manifest_version": 1,
        "template": {"id": template_id, "name": target, "source_name": target},
        "source_size": source_size, "source_mtime_ns": source_mtime_ns,
        "pages": [{"name": "Pag 1", "slug": "pag1", "background": "bg.tif",
                   "background_exists": True, "price_layers": []}],
    }


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)


def _fake_master(tmp_path):
    tif = tmp_path / "maestro.tif"
    tif.write_bytes(b"II*\x00 master")
    inspected = {
        "file": str(tif), "filename": tif.name, "width": 800, "height": 1000,
        "dpi": 300.0, "layers": [], "groups": [], "artboards": [],
        "warnings": [], "errors": [], "format": "TIFF",
    }
    return tif, inspected


def test_manifest_rebuilds_when_master_signature_changes(tmp_path):
    tif, inspected = _fake_master(tmp_path)
    compiled = tmp_path / "compiled"
    stale = compiled / "viejo" / "manifest.json"
    _write(str(stale), _manifest(7, tif.name, 999999, 1))

    template = {"file_name": tif.name}
    grouped = [("Pag 1", [], "Pag 1")]
    path = onboarding._attach_preview_manifest(
        str(compiled), 7, str(tif), template, {}, inspected=inspected,
        prepared_slots=[], grouped_pages=grouped)
    assert path and os.path.abspath(path) != os.path.abspath(str(stale))
    with open(path, encoding="utf-8") as fh:
        fresh = json.load(fh)
    st = os.stat(tif)
    assert fresh["source_size"] == st.st_size
    assert fresh["source_mtime_ns"] == st.st_mtime_ns

    adopted = onboarding._attach_preview_manifest(
        str(compiled), 7, str(tif), template, {}, inspected=inspected,
        prepared_slots=[], grouped_pages=grouped)
    assert os.path.abspath(adopted) == os.path.abspath(path)


def test_manifest_without_signature_is_not_adopted(tmp_path):
    tif, inspected = _fake_master(tmp_path)
    compiled = tmp_path / "compiled"
    legacy = compiled / "sin_firma" / "manifest.json"
    data = _manifest(7, tif.name, 0, 0)
    del data["source_size"]
    del data["source_mtime_ns"]
    _write(str(legacy), data)

    path = onboarding._attach_preview_manifest(
        str(compiled), 7, str(tif), {"file_name": tif.name}, {},
        inspected=inspected, prepared_slots=[],
        grouped_pages=[("Pag 1", [], "Pag 1")])
    assert os.path.abspath(path) != os.path.abspath(str(legacy))


def test_visibility_tolerates_trailing_space_in_page_group_name():
    from autocarta.blueprint import visibility
    groups = [{"path": "Pag 10 ", "visible": False}]
    layer = {"path": "Pag 10  / $197", "visible": True}
    assert visibility.is_layer_active_in_page(layer, groups, page_root="Pag 10") is True


def test_visibility_nested_pages_without_explicit_page_root():
    from autocarta.blueprint import visibility
    groups = [
        {"path": "NONNA", "visible": True},
        {"path": "NONNA / PORTADA", "visible": False},
        {"path": "NONNA / PIZZA", "visible": False},
        {"path": "NONNA / PIZZA / PIZZA", "visible": True},
        {"path": "NONNA / PIZZA / Grupo 1", "visible": False},
        {"path": "NONNA FINE", "visible": False},
        {"path": "NONNA FINE / PIZZA", "visible": True},
    ]
    assert visibility.is_layer_active_in_page(
        {"path": "NONNA / PIZZA / PIZZA / $218", "visible": True}, groups
    ) is True
    assert visibility.is_layer_active_in_page(
        {"path": "NONNA / PIZZA / Grupo 1 / $228", "visible": True}, groups
    ) is False
    assert visibility.is_layer_active_in_page(
        {"path": "NONNA FINE / PIZZA / $218", "visible": True}, groups
    ) is False


def test_heading_layer_does_not_exclude_large_dish_with_price_to_right():
    dish_layer = {
        "path": "Pag 8 / Bistec con Tlayoyos",
        "bbox": {"top": 872, "left": 239, "bottom": 938, "right": 763},
        "text": {"text": "Bistec con Tlayoyos\r"},
    }
    recs = [{"text": "Bistec con Tlayoyos", "bold": True, "size": 90.0, "font": "Futura-Bold"}]
    price_boxes = [{"top": 880, "left": 877, "bottom": 932, "right": 1010}]
    assert matcher._is_heading_layer(dish_layer, recs, body_size=45.0, price_boxes=price_boxes) is False


def test_batch_update_jsx_guards_untagged_color_profile_name():
    jsx_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "autocarta", "engines", "jsx", "batch_update.jsx",
    )
    with open(jsx_path, "r", encoding="utf-8") as fh:
        src = fh.read()
    assert "try { docProfileName = String(doc.colorProfileName" in src
