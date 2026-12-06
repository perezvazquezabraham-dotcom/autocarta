"""Emparejamiento de titulos de platillo al importar (Pag 4 y Pag 5 Desayunos)."""

from __future__ import annotations

import os

import pytest

from autocarta import onboarding

BOLD = "Futura-Bold"
REGULAR = "Futura"


def _layer(index, path, lines, top=400, left=100, right=800,
           bottom=1200, visible=True):
    """Capa de texto multi-linea; ``lines`` = [(texto, fuente, tamano)]."""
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


def _text_layer(index, path, lines, top=400, left=100, right=800,
                bottom=1200, visible=True):
    """Como ``_layer`` pero el run incluye el ``\\r`` (lineas vacias y tabs)."""
    text = "\r".join(txt for txt, _f, _s in lines)
    runs, pos = [], 0
    for txt, font, size in lines:
        end = min(pos + len(txt) + 1, len(text))
        runs.append({"start": pos, "end": end, "font_name": font,
                     "font_size": size, "leading": size * 1.2,
                     "auto_leading": True, "substring": text[pos:end]})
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


def _names_for(page_name, layers, groups):
    inspected = _inspected(layers, groups)
    pages = [(page_name, layers, page_name)]
    detections, _sections, _warnings = onboarding._extract_detections(
        inspected, pages, "desayunos", "Desayunos")
    return [d["name"] for d in detections if d.get("price") is not None]


def _bebidas_detections(page_name, layers, groups):
    inspected = _inspected(layers, groups)
    pages = [(page_name, layers, page_name)]
    detections, _sections, _warnings = onboarding._extract_detections(
        inspected, pages, "bebidas", "Bebidas")
    return [d for d in detections if d.get("price") is not None]


PAG4_TITLES = [
    "Huevos fritos o revueltos (2 pzas. de huevo)",
    "Huevos rancheros",
    "Huevos al albañil",
    "Huevos norteños con machaca",
    "Huevos jarochos",
    "Huevos a la mexicana",
]
PAG4_DESCRIPTIONS = [
    "Con jamón (40 g) o tocino (30 g), acompañados de frijoles refritos.",
    "Huevos fritos, sobre una cama de tortillas con salsa verde",
    "o roja. Acompañados de frijoles refritos.",
    "Bañados en salsa de jitomate y chile serrano.",
    "Con cebolla, chile y queso gratinado.",
    "Con machaca norteña, cebolla y chile.",
    "Con salsa de jitomate, cebolla y chile jalapeño.",
    "Con tortillas de maíz y frijoles.",
    "Acompañados de frijoles y café de olla.",
]


def _pag4_layers():
    t, d = PAG4_TITLES, PAG4_DESCRIPTIONS
    entries = [
        (t[0], BOLD, 62.5), (d[0], REGULAR, 41.67), (d[1], REGULAR, 41.67),
        (d[2], REGULAR, 41.67), (t[1], BOLD, 62.5), (d[3], REGULAR, 41.67),
        (d[4], REGULAR, 41.67), (t[2], BOLD, 62.5), (d[5], REGULAR, 41.67),
        (t[3], BOLD, 62.5), (d[6], REGULAR, 41.67), (t[4], BOLD, 62.5),
        (d[7], REGULAR, 41.67), (d[8], REGULAR, 41.67), (t[5], BOLD, 62.5),
    ]
    names = _layer(60, "Pag 4 / Desayunos / 01", entries,
                   top=400, left=100, right=800, bottom=1600)
    prices = _layer(
        61, "Pag 4 / Desayunos / 02",
        [("$152", BOLD, 50.0) for _ in range(6)],
        top=400, left=900, right=1000, bottom=1600)
    prices["text"]["text"] = "\r\r".join(["$152"] * 6) + "\r"
    prices["text"]["engine"]["style_runs"] = [{
        "start": 0, "end": len(prices["text"]["text"]), "font_name": BOLD,
        "font_size": 50.0, "leading": 60.0, "auto_leading": True,
        "substring": prices["text"]["text"]}]
    return [names, prices]


PAG5_NAMES = [
    "Capricho del chef",
    "Mixto",
    "Costalito de chilaquiles",
    "Salmón Roll",
    "Campirano",
    "Omelette de verduras",
]
PAG5_PRICES = ["$152", "$172", "$157", "$211", "$181", "$152"]


def _pag5_layers():
    names = _layer(25, "Pag 5 / OMELLETES / nombres",
                   [(n, BOLD, 62.5) for n in PAG5_NAMES],
                   top=400, left=100, right=800, bottom=1200)
    layers = [names]
    for k, price in enumerate(PAG5_PRICES):
        top = 400 + k * 120
        layers.append(_layer(
            30 + k, "Pag 5 / OMELLETES / precio %d" % k,
            [(price, BOLD, 50.0)], top=top, left=900, right=1000,
            bottom=top + 60))
    return layers


def test_pag4_descriptions_no_se_confunden_con_titulos():
    groups = [{"path": "Pag 4", "name": "Pag 4", "visible": False},
              {"path": "Pag 4 / Desayunos", "name": "Desayunos", "visible": True}]
    names = _names_for("Pag 4", _pag4_layers(), groups)
    assert names == PAG4_TITLES, names
    for bad in ("Con jamón", "o roja", "Con tortillas"):
        assert not any(n.startswith(bad) for n in names), names


def test_pag5_seis_precios_una_capa_de_nombres():
    groups = [{"path": "Pag 5", "name": "Pag 5", "visible": False},
              {"path": "Pag 5 / OMELLETES", "name": "OMELLETES", "visible": True}]
    names = _names_for("Pag 5", _pag5_layers(), groups)
    assert sorted(names) == sorted(PAG5_NAMES), names
    assert not any(n.startswith("Opcion_") for n in names), names


STACK_A_NAMES = [
    "Refresco normal o light (355 ml)",
    "Agua embotellada alcalina (500 ml)",
    "Naranjada (400 ml)",
    "Limonada (400 ml)",
    "Limonada rosa (400 ml)",
]
STACK_B_NAMES = [
    ("Agua de jamaica (400 ml)", BOLD),
    ("Agua de limón con pepino (400 ml)", BOLD),
    ("Agua de horchata (400 ml)", BOLD),
    ("Jarra (1.75 L)\tde:", BOLD),
    ("\tHorchata", BOLD),
    ("\tJamaica", BOLD),
    ("Cerveza regular", BOLD),
    ("Dos Equis Lager o Ámbar (325 ml), Indio (325 ml).", REGULAR),
    ("Cerveza Premium", BOLD),
    ("Bohemia clara u oscura (355 ml)", REGULAR),
    ("Heineken (355 ml)", REGULAR),
    ("Vaso Michelado", BOLD),
]
STACK_EXPECTED = STACK_A_NAMES + [
    "Agua de jamaica (400 ml)",
    "Agua de limón con pepino (400 ml)",
    "Agua de horchata (400 ml)",
    "Jarra (1.75 L) de Horchata",
    "Jarra (1.75 L) de Jamaica",
    "Cerveza regular",
    "Cerveza Premium",
    "Vaso Michelado",
]


def _stacked_page_layers():
    names_a = _text_layer(
        1, "Pag 13 / primeros / nombres",
        [(n, BOLD, 50.0) for n in STACK_A_NAMES],
        top=400, left=100, right=800, bottom=699)
    names_b = _text_layer(
        2, "Pag 13 / Nuevo / nombres",
        [(n, font, 50.0) for n, font in STACK_B_NAMES],
        top=700, left=100, right=800, bottom=1450)
    prices = _text_layer(
        3, "Pag 13 / precios",
        [("$11", BOLD, 50.0), ("$12", BOLD, 50.0), ("$13", BOLD, 50.0),
         ("$14", BOLD, 50.0), ("$15", BOLD, 50.0),
         ("$21", BOLD, 50.0), ("$22", BOLD, 50.0), ("$23", BOLD, 50.0),
         ("", BOLD, 50.0),
         ("$24", BOLD, 50.0), ("$25", BOLD, 50.0), ("$26", BOLD, 50.0),
         ("", BOLD, 50.0),
         ("$27", BOLD, 50.0),
         ("", BOLD, 50.0), ("", BOLD, 50.0),
         ("$28", BOLD, 50.0)],
        top=400, left=900, right=1000, bottom=1450)
    return [names_a, names_b, prices]


def test_columna_de_precios_cruza_dos_capas_de_nombres_apiladas():
    groups = [{"path": "Pag 13", "name": "Pag 13", "visible": False},
              {"path": "Pag 13 / primeros", "name": "primeros", "visible": True},
              {"path": "Pag 13 / Nuevo", "name": "Nuevo", "visible": True}]
    layers = _stacked_page_layers()
    dets = _bebidas_detections("Pag 13", layers, groups)
    assert [d["name"] for d in dets] == STACK_EXPECTED, [d["name"] for d in dets]
    assert not any("Platillo sin nombre" in d["name"] for d in dets)
    assert not any(d["name"].startswith(("Dos Equis", "Bohemia", "Heineken"))
                   for d in dets)
    paths = {l["path"] for l in layers}
    for d in dets:
        slot = d["slot"]
        assert slot["dish_layer_path"] in paths, slot["dish_layer_path"]
        assert slot["price_label"] == "default"


def test_encabezado_con_de_solo_prefija_a_sus_hijos_indentados():
    layer = _text_layer(
        50, "Pag 13 / Nuevo / nombres",
        [("Jarra (1.75 L)\tde:", BOLD, 50.0),
         ("\tHorchata", BOLD, 50.0),
         ("\tJamaica", BOLD, 50.0),
         ("Cerveza regular", BOLD, 50.0),
         ("Cerveza Premium", BOLD, 50.0)],
        top=400, left=100, right=800, bottom=700)
    names = [n[1] for n in onboarding._name_like_lines(layer)]
    assert names == [
        "Jarra (1.75 L) de Horchata",
        "Jarra (1.75 L) de Jamaica",
        "Cerveza regular",
        "Cerveza Premium",
    ], names


def test_dos_columnas_lado_a_lado_no_se_mezclan():
    layers = [
        _text_layer(1, "Pag 13 / izq / nombres",
                    [("Platillo A", BOLD, 50.0), ("Platillo B", BOLD, 50.0)],
                    top=400, left=100, right=700, bottom=520),
        _text_layer(2, "Pag 13 / izq / precios",
                    [("$10", BOLD, 50.0), ("$11", BOLD, 50.0)],
                    top=400, left=750, right=850, bottom=520),
        _text_layer(3, "Pag 13 / der / nombres",
                    [("Platillo C", BOLD, 50.0), ("Platillo D", BOLD, 50.0)],
                    top=400, left=1100, right=1700, bottom=520),
        _text_layer(4, "Pag 13 / der / precios",
                    [("$20", BOLD, 50.0), ("$21", BOLD, 50.0)],
                    top=400, left=1750, right=1850, bottom=520),
    ]
    groups = [{"path": "Pag 13", "name": "Pag 13", "visible": False}]
    dets = _bebidas_detections("Pag 13", layers, groups)
    assert [d["name"] for d in dets] == [
        "Platillo A", "Platillo B", "Platillo C", "Platillo D"], dets


def test_encabezado_decorativo_no_se_usa_como_platillo():
    layers = [
        _text_layer(1, "Pag 13 / BEBIDAS", [("BEBIDAS", BOLD, 120.0)],
                    top=250, left=100, right=700, bottom=360),
        _text_layer(2, "Pag 13 / nombres",
                    [("Platillo A", BOLD, 50.0), ("Platillo B", BOLD, 50.0)],
                    top=400, left=100, right=700, bottom=520),
        _text_layer(3, "Pag 13 / precios",
                    [("$10", BOLD, 50.0), ("$11", BOLD, 50.0)],
                    top=400, left=750, right=850, bottom=520),
    ]
    groups = [{"path": "Pag 13", "name": "Pag 13", "visible": False}]
    dets = _bebidas_detections("Pag 13", layers, groups)
    assert [d["name"] for d in dets] == ["Platillo A", "Platillo B"], dets
    assert not any(d["name"] == "BEBIDAS" for d in dets)


@pytest.mark.skipif(not os.environ.get("AUTOCARTA_REAL_MASTERS"),
                    reason="maestros reales: exporta AUTOCARTA_REAL_MASTERS=1")
def test_paginas_reales_desayunos_mvc_puebla():
    import re
    masters = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))),
        "02_CARTAS", "01_ACTUALIZADO", "MVC", "Puebla", "Desayunos")

    def _base(name: str) -> str:
        return re.sub(r"\s*\([^)]*\)\s*$", "", str(name or "")).strip()

    checks = [
        ("Carta Desayunos  2027 (1-4)-MVC.tif", "Pag 4", PAG4_TITLES),
        ("Carta Desayunos 2027 (5-7)-MVC.tif", "Pag 5", PAG5_NAMES),
        ("Carta Desayunos 2027 (8-10)-MVC.tif", "Pag 8", [
            "Enfrijoladas", "De mole poblano", "Suizas",
            "Atlixqueñas", "Tres salsas", "Encacahuatadas",
        ]),
    ]
    ran = 0
    for fname, pg_name, expected_titles in checks:
        tif = os.path.join(masters, fname)
        if not os.path.isfile(tif):
            continue
        ran += 1
        inspected = onboarding.inspect_file(tif)
        grouped = {name: (name, layers, root)
                   for name, layers, root in onboarding._group_pages(inspected)}
        assert pg_name in grouped, f"{pg_name} no encontrada en {fname}"
        detections, _sections, _warnings = onboarding._extract_detections(
            inspected, [grouped[pg_name]], "desayunos", "Desayunos")
        page_dets = [d for d in detections if d.get("page") == pg_name and d.get("price") is not None]
        base_names = {_base(d["name"]) for d in page_dets}
        expected_base = {_base(t) for t in expected_titles}
        assert base_names >= expected_base, f"{pg_name}: {base_names}"
        assert not any(str(d.get("price_label") or "").startswith("opcion_") for d in page_dets), page_dets
    if ran == 0:
        pytest.skip("maestros reales no disponibles")
