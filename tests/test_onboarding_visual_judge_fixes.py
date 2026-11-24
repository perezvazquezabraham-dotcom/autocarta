"""Regresiones del Juez Visual: fugas por overflow, precios MVP y notas.

- Bebidas Pag 15: los precios recortados bajo el text box no son platillos.
- MVP Pag 1 / Pag 2: precios visibles en capas mixtas / columnas con bbox solapado.
- Bebidas Pag 18, Desayunos Pag 11 y MVP Pag 4: descripciones y notas.
"""

from __future__ import annotations

import os
import re

import pytest

from autocarta import onboarding
from autocarta.blueprint.tokens import extract_price_tokens

BOLD = "Carlingford-Bold"
REGULAR = "Montserrat-Medium"
PORTION = "Montserrat-Medium"


def _layer(index, path, lines, top=400, left=100, right=800,
           bottom=1200, visible=True):
    """Capa multi-linea; ``lines`` = [(texto, fuente, tamano)]."""
    text = "\r".join(txt for txt, _f, _s in lines)
    runs, pos = [], 0
    for txt, font, size in lines:
        runs.append({"start": pos, "end": pos + len(txt), "font_name": font,
                     "font_size": size, "leading": size * 1.2,
                     "auto_leading": True, "substring": txt})
        pos += len(txt) + 1
    return {
        "index": index, "name": path.split(" / ")[-1], "path": path,
        "visible": visible, "effective_visible": visible,
        "bbox": {"top": top, "left": left, "bottom": bottom, "right": right},
        "text": {"text": text, "transform": [1, 0, 0, 1, left, top],
                 "engine": {"style_runs": runs}},
    }


def _inspected(layers, groups):
    return {"file": "sintetica.tif", "filename": "sintetica.tif",
            "layers": layers, "text_layers": list(layers),
            "groups": groups, "warnings": [], "errors": [], "format": "TIFF"}


def _detections(page_name, layers, groups, menu_type="desayunos"):
    inspected = _inspected(layers, groups)
    pages = [(page_name, layers, page_name)]
    dets, _sections, _warnings = onboarding._extract_detections(
        inspected, pages, menu_type, "General")
    return dets


def _priced(dets):
    return [d for d in dets if d.get("price") is not None]


# ---------------------------------------------------------------------------
# Reglas unitarias
# ---------------------------------------------------------------------------
def test_trim_portion_description_keeps_portion():
    trim = onboarding._trim_portion_description
    assert trim("Latte frío saborizado (350 ml) Taro, arroz con leche, "
                "flan o churro.") == "Latte frío saborizado (350 ml)"
    assert trim("Huevos fritos o revueltos (2 pzas. de huevo)") == \
        "Huevos fritos o revueltos (2 pzas. de huevo)"
    assert trim("Macciato (30 ml)") == "Macciato (30 ml)"


def test_note_lines_are_not_dishes():
    note = onboarding._looks_like_note_line
    assert note("Acompañados de papas a la francesa o ensalada del día")
    assert note("TODOS LOS CHILAQUILES INCLUYEN CEBOLLA, CREMA Y QUESO")
    assert not note("Huevos rancheros")


def test_overflow_price_is_skipped_and_never_uses_full_dish_layer():
    """Precios bajo el text box no generan filas con 600 caracteres."""
    names = [
        "Macciato (30 ml)", "Americano (200 ml)", "Americano refill (300 ml)",
        "Té Chai Latte (350 ml)", "Té tradicional (400 ml)",
        "Matcha latte (350 ml)", "Tisana jocotepec (350 ml)",
        "Tisana paso de oveja (350 ml)",
    ]
    dish_lines = []
    for name in names:
        dish_lines.append((name, BOLD, 50.0))
        dish_lines.append((("Descripción larga de %s con ingredientes y notas "
                            "que no debe usarse como nombre.") % name, REGULAR, 41.67))
    dishes = _layer(7, "Pag 15 / NUEVOS / platillos", dish_lines,
                    top=507, left=538, right=1815, bottom=1382)

    price_lines = []
    for k, price in enumerate(["$59", "$52", "$52", "$103", "$107",
                               "$78", "$78", "$76", "$76", "$78", "$78"]):
        price_lines.append((price, BOLD, 50.0))
        if k < 10:
            price_lines.append(("", BOLD, 50.0))
    prices = _layer(8, "Pag 15 / NUEVOS / $59  $52  $52  $103  $107  $78  $78"
                    "  $76   $76  $78  $78", price_lines,
                    top=507, left=2021, right=2156, bottom=1326)
    groups = [{"path": "Pag 15", "name": "Pag 15", "visible": False},
              {"path": "Pag 15 / NUEVOS", "name": "NUEVOS", "visible": True}]

    dets = _priced(_detections("Pag 15", [dishes, prices], groups))
    assert len(dets) == 8, [d["name"] for d in dets]
    for det in dets:
        assert det["name"] in names, det["name"]
        assert len(det["name"]) <= 60, det["name"]


def test_mixed_layer_price_gets_its_previous_title():
    """MVP Pag 1: '$104' bajo 'PLATO DE FRUTA'; '$63'/'$80' con su tamaño."""
    mixed = _layer(9, "Pag 1 / PLATO DE FRUTA  $104 (340 g)   Con yogurt", [
        ("PLATO DE FRUTA", BOLD, 75.0),
        ("$104", BOLD, 62.5),
        ("(340 g)", PORTION, 29.17),
        ("", REGULAR, 41.67),
        ("Con yogurt y granola", REGULAR, 41.67),
        ("", REGULAR, 41.67),
        ("JUGOS NATURALES", BOLD, 75.0),
        ("CHICO (250 ml)    $63", BOLD, 62.5),
        ("GRANDE (400 ml) $80", BOLD, 62.5),
    ], top=642, left=527, right=1182, bottom=1290)
    groups = [{"path": "Pag 1", "name": "Pag 1", "visible": False}]

    dets = _priced(_detections("Pag 1", [mixed], groups))
    by_price = {}
    for det in dets:
        by_price.setdefault(str(det["price"]), []).append(
            (det["name"], det["price_label"]))
    assert by_price["104"] == [("PLATO DE FRUTA", "default")], by_price
    assert by_price["63"] == [("JUGOS NATURALES", "chico")], by_price
    assert by_price["80"] == [("JUGOS NATURALES", "grande")], by_price


def test_price_column_pairs_names_even_when_bboxes_overlap():
    """MVP Pag 2: la caja de nombres se solapa en X con la columna de precios."""
    names = _layer(20, "Pag 2 / Información", [
        ("MUFFIN TRADICIONAL (1 Pz)", BOLD, 75.0),
        ("Muffin a base de harina integral.", REGULAR, 29.17),
        ("MUFFIN DE CHOCOLATE (1 Pz)", BOLD, 75.0),
        ("Con chispas de chocolate.", REGULAR, 29.17),
        ("PANADERÍA TRADICIONAL (1 Pz)", BOLD, 75.0),
        ("HOT CAKES (3 Pz)", BOLD, 75.0),
    ], top=688, left=822, right=1809, bottom=1580)
    prices = _layer(21, "Pag 2 / $47   $56   $37   IND $128 / PAQ $197", [
        ("$47", BOLD, 50.59),
        ("", BOLD, 50.59),
        ("$56", BOLD, 50.59),
        ("", BOLD, 50.59),
        ("$37", BOLD, 50.59),
        ("IND $128 / PAQ $197", BOLD, 50.59),
    ], top=692, left=1498, right=1925, bottom=1526)
    groups = [{"path": "Pag 2", "name": "Pag 2", "visible": False},
              {"path": "Pag 2 / Información", "name": "Información", "visible": True}]

    dets = _priced(_detections("Pag 2", [names, prices], groups))
    by_price = {}
    for det in dets:
        by_price.setdefault(str(det["price"]), []).append(
            (det["name"], det["price_label"]))
    assert by_price["47"][0][0] == "MUFFIN TRADICIONAL (1 Pz)", by_price
    assert by_price["56"][0][0] == "MUFFIN DE CHOCOLATE (1 Pz)", by_price
    assert by_price["37"][0][0] == "PANADERÍA TRADICIONAL (1 Pz)", by_price
    assert by_price["128"][0][0] == "HOT CAKES (3 Pz)", by_price
    assert by_price["197"][0][0] == "HOT CAKES (3 Pz)", by_price
    for det in dets:
        assert not det["name"].lstrip().startswith("$"), det["name"]


def test_inclusion_note_falls_back_to_parent_group():
    """MVP Pag 4: 'TODOS LOS ... INCLUYEN' no es nombre; usar el grupo."""
    note = _layer(30, "Pag 4 / Información / Chilacos / Precio Chilacos / "
                  "TODOS LOS CHILAQUILES INCLUYEN", [
        ("TODOS LOS CHILAQUILES INCLUYEN CEBOLLA,", BOLD, 29.17),
        ("CREMA Y QUESO BLANCO RALLADO", BOLD, 29.17),
    ], top=550, left=1792, right=2451, bottom=614)
    price = _layer(31, "Pag 4 / Información / Chilacos / Precio Chilacos / $129", [
        ("$129", BOLD, 44.42),
    ], top=665, left=633, right=739, bottom=724)
    groups = [{"path": "Pag 4", "name": "Pag 4", "visible": False},
              {"path": "Pag 4 / Información", "name": "Información", "visible": True},
              {"path": "Pag 4 / Información / Chilacos", "name": "Chilacos", "visible": True},
              {"path": "Pag 4 / Información / Chilacos / Precio Chilacos",
               "name": "Precio Chilacos", "visible": True}]

    dets = _priced(_detections("Pag 4", [note, price], groups))
    assert len(dets) == 1, dets
    assert dets[0]["name"] == "Chilacos", dets[0]["name"]
    assert "INCLUYEN" not in dets[0]["name"]


def test_note_only_layer_is_not_detected_without_price():
    note = _layer(40, "Pag 11 / Acompañados de papas a la francesa", [
        ("Acompañados de papas a la francesa o ensalada del día", BOLD, 37.5),
    ], top=413, left=448, right=1692, bottom=455)
    groups = [{"path": "Pag 11", "name": "Pag 11", "visible": False}]

    dets = _detections("Pag 11", [note], groups)
    assert all("Acompañados" not in (d.get("name") or "") for d in dets), dets


# ---------------------------------------------------------------------------
# Maestros reales (opt-in): AUTOCARTA_REAL_MASTERS=1
# ---------------------------------------------------------------------------
_REPO_PARENT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
_REAL = pytest.mark.skipif(
    not os.environ.get("AUTOCARTA_REAL_MASTERS"),
    reason="maestros reales: exporta AUTOCARTA_REAL_MASTERS=1")


def _master(rel: str) -> str:
    return os.path.join(_REPO_PARENT, *rel.split("/"))


def _page_detections(path, page_name):
    if not os.path.isfile(path):
        pytest.skip("maestro real no disponible")
    inspected = onboarding.inspect_file(path)
    grouped = {name: (name, layers, root)
               for name, layers, root in onboarding._group_pages(inspected)}
    assert page_name in grouped, f"{page_name} no encontrada"
    dets, _sections, _warnings = onboarding._extract_detections(
        inspected, [grouped[page_name]], "desayunos", "General")
    return inspected, [d for d in dets if d.get("page") == page_name]


@_REAL
def test_real_bebidas_pag15_overflow_no_garbage():
    tif = _master("02_CARTAS/01_ACTUALIZADO/MVC/Puebla/Bebidas/"
                  "Carta Bebidas MVC 2027-TRABAJO.tif")
    _inspected, dets = _page_detections(tif, "Pag 15")
    priced = _priced(dets)
    assert len(priced) == 8, [(d["name"], d["price"]) for d in priced]
    expected = {
        "Macciato (30 ml)", "Americano (200 ml)", "Americano refill (300 ml)",
        "Té Chai Latte (350 ml)", "Té tradicional (400 ml)",
        "Matcha latte (350 ml)", "Tisana jocotepec (350 ml)",
        "Tisana paso de oveja (350 ml)",
    }
    assert {d["name"] for d in priced} == expected
    for det in priced:
        assert len(det["name"]) < 80, det["name"]
        assert "La intensidad" not in det["name"], det["name"]
        assert "Combinación de" not in det["name"], det["name"]


MVP_DESAYUNOS = "02_CARTAS/01_ACTUALIZADO/MVP"
MVP_PAG1 = [
    MVP_DESAYUNOS + "/Zacatlan/Desayunos/Carta Desayunos 2027 Zacatlán (Impares)-MVP.tif",
    MVP_DESAYUNOS + "/Puebla/U.G/Desayunos/Cartas Desayunos 2027 UG (IMPARES)-MVP.tif",
    MVP_DESAYUNOS + "/Puebla/Inglés/Desayunos/Carta Desayunos 2027 UP (Impares)-MVP.tif",
]
MVP_PAG2 = [
    MVP_DESAYUNOS + "/Zacatlan/Desayunos/Carta Desayunos 2027 Zacatlán (Pares)-MVP.tif",
    MVP_DESAYUNOS + "/Puebla/U.G/Desayunos/Cartas Desayunos 2027 UG (PARES)-MVP.tif",
    MVP_DESAYUNOS + "/Puebla/Inglés/Desayunos/Carta Desayunos 2027 UP (Pares)-MVP.tif",
]


@_REAL
@pytest.mark.parametrize("rel", MVP_PAG1)
def test_real_mvp_pag1_tres_precios_visibles(rel):
    _inspected, dets = _page_detections(_master(rel), "Pag 1")
    pairs = {(int(d["price"]), d["price_label"]) for d in _priced(dets)}
    assert (104, "default") in pairs, pairs
    assert (63, "chico") in pairs, pairs
    assert (80, "grande") in pairs, pairs
    for det in _priced(dets):
        assert det["name"] and not det["name"].lstrip().startswith("$")


@_REAL
@pytest.mark.parametrize("rel", MVP_PAG2)
def test_real_mvp_pag2_todos_los_precios_visibles(rel):
    path = _master(rel)
    inspected, dets = _page_detections(path, "Pag 2")
    groups = inspected.get("groups") or []
    token_count = 0
    for name, layers, root in onboarding._group_pages(inspected):
        if name != "Pag 2":
            continue
        for layer in layers:
            if not onboarding._layer_active(layer, groups, root):
                continue
            text = ((layer.get("text") or {}).get("text") or "")
            if re.search(r"\$\s*\d", text) and "IND" in text:
                token_count = len(extract_price_tokens(text))
    assert token_count, "no se encontro la columna de precios de Pag 2"
    priced = _priced(dets)
    assert len(priced) == token_count, [(d["name"], d["price"]) for d in priced]
    for det in priced:
        assert not det["name"].lstrip().startswith("$"), det["name"]
        assert "$" not in det["name"], det["name"]


@_REAL
def test_real_bebidas_pag18_trim_description():
    tif = _master("02_CARTAS/01_ACTUALIZADO/MVC/Puebla/Bebidas/"
                  "Carta Bebidas MVC 2027-TRABAJO.tif")
    _inspected, dets = _page_detections(tif, "Pag 18")
    names = [d["name"] for d in _priced(dets)]
    assert "Latte frío saborizado (350 ml)" in names, names
    assert not any("Taro" in n or "churro" in n for n in names), names


@_REAL
def test_real_desayunos_pag11_note_not_detected():
    tif = _master("02_CARTAS/01_ACTUALIZADO/MVC/Puebla/Desayunos/"
                  "Carta Desayunos 2027 (11-12)-MVC.tif")
    _inspected, dets = _page_detections(tif, "Pag 11")
    assert not any("Acompañados de papas" in (d.get("name") or "")
                   for d in dets), [d.get("name") for d in dets]


@_REAL
def test_real_mvp_pag4_inclusion_note_not_dish():
    tif = _master(MVP_DESAYUNOS + "/Zacatlan/Desayunos/"
                  "Carta Desayunos 2027 Zacatlán (Pares)-MVP.tif")
    _inspected, dets = _page_detections(tif, "Pag 4")
    priced = _priced(dets)
    assert not any("TODOS LOS CHILAQUILES" in d["name"] for d in priced), priced
    assert "Chilacos" in {d["name"] for d in priced}, [d["name"] for d in priced]
