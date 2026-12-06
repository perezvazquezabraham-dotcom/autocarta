"""Trampas reales de extraccion de precios y emparejado de platillos.

Casos confirmados en la auditoria de 52 cartas reales: precios visibles perdidos
por el Y del titulo, Area Text recortado por el disenador, columnas de nombres
partidas, leyendas y encabezados usados como platillo.
"""

from __future__ import annotations

import pytest

from autocarta import onboarding
from autocarta.blueprint import matcher

BOLD = "Futura-Bold"
REGULAR = "Futura"


def _layer(index, path, lines, top=400, left=100, right=800, bottom=1200,
           visible=True, shape_type=0, box_bounds=None):
    """Capa de texto multi-linea; ``lines`` = [(texto, fuente, tamano)]."""
    text = "\r".join(txt for txt, _f, _s in lines)
    runs, pos = [], 0
    for txt, font, size in lines:
        runs.append({"start": pos, "end": pos + len(txt), "font_name": font,
                     "font_size": size, "leading": size * 1.2,
                     "auto_leading": True, "substring": txt})
        pos += len(txt) + 1
    engine = {"style_runs": runs}
    if shape_type:
        engine["shape_type"] = shape_type
        engine["box_bounds"] = box_bounds or [0, 0, right - left, bottom - top]
    return {
        "index": index, "name": path.split(" / ")[-1], "path": path,
        "visible": visible, "effective_visible": visible,
        "bbox": {"top": top, "left": left, "bottom": bottom, "right": right},
        "text": {"text": text, "transform": [1, 0, 0, 1, left, top],
                 "engine": engine},
    }


def _inspected(layers, groups):
    return {"file": "sintetica.tif", "filename": "sintetica.tif",
            "layers": layers, "text_layers": list(layers),
            "groups": groups, "warnings": [], "errors": [], "format": "TIFF"}


def _detections(page_name, layers, groups=None, menu="desayunos"):
    groups = groups or [{"path": page_name, "name": page_name, "visible": True}]
    inspected = _inspected(layers, groups)
    dets, _sections, warnings = onboarding._extract_detections(
        inspected, [(page_name, layers, page_name)], menu, "General")
    return dets, warnings


def _priced(dets):
    return [d for d in dets if d.get("price") is not None]


def _by_price(dets):
    return {str(d["price"]): d for d in _priced(dets)}


def _slot(layer, token_index=0, title_y=None):
    recs = matcher.line_records(layer)
    tokens = matcher.extract_price_tokens(layer["text"]["text"])
    pv = {"layer": layer, "recs": recs, "tokens": tokens}
    cat = {"products": [], "brand_id": 0, "variant_id": 0,
           "brand_code": "NEW", "variant_code": "x"}
    return matcher._make_slot(pv, tokens[token_index], "Platillo", layer["path"],
                              False, [], None, cat, "general", title_y=title_y)


def test_price_y_no_es_el_y_del_titulo_y_no_pierde_59_visible():
    """Chilacos Pag 4: $59 en y=1151 con titulo en 1207 y caja hasta 1187."""
    prices = _layer(63, "Pag 4 / Chilacos / precios",
                    [("$ 29", BOLD, 50.0), ("$ 51", BOLD, 50.0),
                     ("$ 59", BOLD, 50.0), ("$ 59", BOLD, 50.0)],
                    top=1001, left=2330, right=2414, bottom=1187,
                    shape_type=1, box_bounds=[0, 0, 84, 186])
    slot = _slot(prices, token_index=3, title_y=1207.0)
    assert slot["bbox_json"]["price_y"] == pytest.approx(1181.0, abs=1.0)
    assert slot["bbox_json"]["line_y"] == pytest.approx(1207.0)
    assert onboarding._slot_is_hidden_overflow(slot, prices) is False


def test_area_text_recortado_oculta_la_cola_aunque_traiga_nombres():
    """Hospitales Pag 1: la caja Area Text se encogio y Photoshop corta el resto."""
    layer = _layer(5, "Pag 1 / precios",
                   [("$90", BOLD, 62.5), ("$90", BOLD, 62.5),
                    ("$94", BOLD, 62.5), ("$62", BOLD, 62.5),
                    ("$88", BOLD, 62.5), ("Caramel macchiato", REGULAR, 62.5)],
                   top=1200, left=1000, right=1124, bottom=1405,
                   shape_type=1, box_bounds=[0, 0, 124, 205])
    hidden = _slot(layer, token_index=3)
    assert hidden["bbox_json"]["price_y"] > 1407.0
    assert onboarding._slot_is_hidden_overflow(hidden, layer) is True
    visible = _slot(layer, token_index=0)
    assert onboarding._slot_is_hidden_overflow(visible, layer) is False


def test_area_text_recortado_no_deja_fantasmas_ni_plate_sin_nombre():
    prices = _layer(5, "Pag 1 / precios",
                    [("$90", BOLD, 62.5), ("$90", BOLD, 62.5),
                     ("$94", BOLD, 62.5), ("$62", BOLD, 62.5),
                     ("$88", BOLD, 62.5), ("Caramel macchiato (30 ml)", REGULAR, 62.5),
                     ("Con crema batida y caramelo.", REGULAR, 40.0)],
                    top=1200, left=1000, right=1124, bottom=1405,
                    shape_type=1, box_bounds=[0, 0, 124, 205])
    names = _layer(6, "Pag 1 / nombres",
                   [("Arroz con leche (280 ml)", BOLD, 62.5),
                    ("Matcha (280 ml)", BOLD, 62.5),
                    ("Chai tradicional (280 ml)", BOLD, 62.5)],
                   top=1204, left=186, right=923, bottom=1405)
    dets, _w = _detections("Pag 1", [prices, names])
    rows = _priced(dets)
    assert [str(d["price"]) for d in rows] == ["90", "90", "94"], rows
    assert not any("Platillo sin nombre" in d["name"] for d in rows)
    assert not any(d["name"] in ("Caramel macchiato (30 ml)", "Con crema batida y caramelo.")
                   for d in rows)


def test_punto_texto_sin_recorte_conserva_su_precio():
    layer = _layer(7, "Pag 1 / precios",
                   [("$70", BOLD, 50.0), ("Platillo con nombre", REGULAR, 50.0)],
                   top=600, left=1000, right=1100, bottom=750)
    slot_below = {"bbox_json": {"price_y": 760.0, "line_y": 760.0,
                               "layer_bbox": layer["bbox"]},
                 "line_index": 1}
    assert onboarding._slot_is_hidden_overflow(slot_below, layer) is False


def test_chilacos_recupera_los_cuatro_59_visibles():
    names = _layer(62, "Pag 4 / Chilacos / nombres",
                   [("Frijol", BOLD, 50.0), ("Roja", BOLD, 50.0),
                    ("Verde", BOLD, 50.0), ("Mole", BOLD, 50.0)],
                   top=1057, left=1398, right=1632, bottom=1250)
    prices = _layer(63, "Pag 4 / Chilacos / precios",
                    [("$ 29", BOLD, 50.0), ("$ 51", BOLD, 50.0),
                     ("$ 59", BOLD, 50.0), ("$ 59", BOLD, 50.0)],
                    top=1001, left=2330, right=2414, bottom=1187,
                    shape_type=1, box_bounds=[0, 0, 84, 186])
    dets, _w = _detections("Pag 4", [names, prices])
    rows = _priced(dets)
    assert [str(d["price"]) for d in rows] == ["29", "51", "59", "59"], rows
    assert [d["name"] for d in rows] == ["Frijol", "Roja", "Verde", "Mole"]


def test_columnas_partidas_desayunos_pag3():
    """idx 40/41 de nombres contra idx 43/42 de precios, sin robar filas de arriba."""
    names_a = _layer(40, "Pag 3 / nombres A",
                     [("Plato de frutas mixtas (240 g)", BOLD, 50.0),
                      ("Descripcion de frutas.", REGULAR, 40.0),
                      ("Pan brioche (2 pzas.)", BOLD, 50.0),
                      ("Descripcion del pan.", REGULAR, 40.0),
                      ("Hot cakes naturales (3 pzas.)", BOLD, 50.0),
                      ("Descripcion de hot cakes.", REGULAR, 40.0),
                      ("Bowl de dragon fruit (300 ml)", BOLD, 50.0),
                      ("Descripcion dragon.", REGULAR, 40.0),
                      ("Bowl de chocoavena (300 ml)", BOLD, 50.0),
                      ("Descripcion chocoavena.", REGULAR, 40.0),
                      ("Bowl de atún (75 g)", BOLD, 50.0),
                      ("Descripcion atun.", REGULAR, 40.0)],
                     top=414, left=547, right=2050, bottom=1253)
    names_b = _layer(41, "Pag 3 / nombres B",
                     [("Claras revueltas (100 g)", BOLD, 50.0),
                      ("Descripcion claras.", REGULAR, 40.0),
                      ("Toast de salmón (3 pzas.)", BOLD, 50.0),
                      ("Descripcion salmon.", REGULAR, 40.0),
                      ("Toast de huevo (2 pzas. de huevo)", BOLD, 50.0),
                      ("Descripcion huevo.", REGULAR, 40.0)],
                     top=1259, left=547, right=1970, bottom=1722)
    prices_top = _layer(43, "Pag 3 / precios top",
                        [("$113", BOLD, 50.0), ("$160", BOLD, 50.0),
                         ("$173", BOLD, 50.0), ("$168", BOLD, 50.0),
                         ("$143", BOLD, 50.0)],
                        top=412, left=2194, right=2370, bottom=1023)
    prices_bottom = _layer(42, "Pag 3 / precios bottom",
                           [("$169", BOLD, 50.0), ("$157", BOLD, 50.0),
                            ("$219", BOLD, 50.0), ("$177", BOLD, 50.0)],
                           top=1087, left=2191, right=2368, bottom=1618)
    # Y reales del archivo: los renglones de precio tienen mas leading que los nombres.
    for layer, ys in ((prices_top, (414.7, 589.7, 710.6, 837.7, 962.7)),
                      (prices_bottom, (1069.6, 1246.7, 1407.1, 1587.5))):
        recs = matcher.line_records(layer)
        assert len(recs) == len(ys)
    dets, _w = _detections("Pag 3", [names_a, names_b, prices_top, prices_bottom])
    rows = _priced(dets)
    got = {str(d["price"]): d["name"] for d in rows}
    assert got == {
        "113": "Plato de frutas mixtas (240 g)",
        "160": "Pan brioche (2 pzas.)",
        "173": "Hot cakes naturales (3 pzas.)",
        "168": "Bowl de dragon fruit (300 ml)",
        "143": "Bowl de chocoavena (300 ml)",
        "169": "Bowl de atún (75 g)",
        "157": "Claras revueltas (100 g)",
        "219": "Toast de salmón (3 pzas.)",
        "177": "Toast de huevo (2 pzas. de huevo)",
    }, got


def test_columna_de_cervezas_y_sin_alcohol_no_se_desplazan():
    """Zacatlan Pag 14: 7 cervezas alineadas y SIN ALCOHOL sin corrimiento."""
    names = _layer(84, "Pag 14 / Información / cervezas",
                   [("Dos Equis (325 ml)", BOLD, 50.0),
                    ("Tecate (325 ml)", BOLD, 50.0),
                    ("Tecate Light (325 ml)", BOLD, 50.0),
                    ("Indio (325 ml)", BOLD, 50.0),
                    ("Sol (330 ml)", BOLD, 50.0),
                    ("Heineken (325 ml)", BOLD, 50.0),
                    ("Bohemia (355 ml)", BOLD, 50.0),
                    ("Incluye cerveza nacional (325 ml)", REGULAR, 33.0),
                    ("VASO CHELADO / MICHELADO", BOLD, 50.0)],
                   top=1015, left=413, right=1160, bottom=1822)
    prices = _layer(86, "Pag 14 / Información / precios cerveza",
                    [("$ 77", BOLD, 50.0), ("$ 77", BOLD, 50.0),
                     ("$ 77", BOLD, 50.0), ("$ 74", BOLD, 50.0),
                     ("$ 74", BOLD, 50.0), ("$ 89", BOLD, 50.0),
                     ("$ 89", BOLD, 50.0), ("$ 118", BOLD, 50.0),
                     ("$ 16", BOLD, 50.0)],
                    top=1013, left=1200, right=1302, bottom=1772)
    names_sa = _layer(99, "Pag 14 / Información / sin alcohol",
                      [("MARGARITA (110 ML)", BOLD, 50.0),
                       ("Piña colada (380 ML)", BOLD, 50.0),
                       ("Cantarito (400 ML)", BOLD, 50.0),
                       ("MEZCALINAS (200 ML)", BOLD, 50.0)],
                      top=1011, left=1433, right=1912, bottom=1317,
                      shape_type=1, box_bounds=[0, 0, 479, 306])
    prices_sa = _layer(94, "Pag 14 / Información / precios sin alcohol",
                       [("$ 79", BOLD, 50.0), ("$ 91", BOLD, 50.0),
                        ("$ 104", BOLD, 50.0)],
                       top=1011, left=1987, right=2110, bottom=1228)
    dets, _w = _detections("Pag 14", [names, prices, names_sa, prices_sa], menu="bebidas")
    got = [(str(d["price"]), d["name"]) for d in _priced(dets)]
    beers = [n for p, n in got if p in ("77", "74", "89")][:7]
    assert beers == ["Dos Equis (325 ml)", "Tecate (325 ml)",
                     "Tecate Light (325 ml)", "Indio (325 ml)",
                     "Sol (330 ml)", "Heineken (325 ml)", "Bohemia (355 ml)"], beers
    sin_alcohol = {p: n for p, n in got if p in ("79", "91", "104")}
    assert sin_alcohol == {"79": "MARGARITA (110 ML)",
                           "91": "Piña colada (380 ML)",
                           "104": "Cantarito (400 ML)"}, sin_alcohol
    assert not any("MEZCALINA de fresa" in n for _p, n in got)
    assert not any("Incluye cerveza" in n for _p, n in got)


def test_leyendas_y_encabezados_no_son_platillos():
    names = _layer(74, "Pag 5 / leyendas",
                   [("TODOS NUESTROS HUEVOS INCLUYEN 2 PZAS = 120 g", BOLD, 50.0),
                    ("INCLUYE CERVEZA NACIONAL (325 ml)", BOLD, 50.0),
                    ("TODO INGREDIENTE EXTRA TIENE UN COSTO ADICIONAL", BOLD, 50.0),
                    ("Huevos rancheros", BOLD, 50.0),
                    ("Huevos jarochos", BOLD, 50.0)],
                   top=600, left=100, right=1800, bottom=900)
    listed = [text for _i, text, _y in onboarding._name_like_lines(names)]
    assert listed == ["Huevos rancheros", "Huevos jarochos"], listed
    assert matcher.is_legend_text("TODOS NUESTROS HUEVOS INCLUYEN 2 PZAS = 120 g")
    assert matcher.is_legend_text("INCLUYE CERVEZA NACIONAL (325 ml)")


def test_encabezado_de_seccion_no_le_gana_al_titulo_de_la_tarjeta():
    header = _layer(85, "Pag 5 / HUEVOS REVUELTOS", [("HUEVOS REVUELTOS", BOLD, 75.0)],
                    top=2400, left=1700, right=2400, bottom=2480)
    card = _layer(87, "Pag 5 / EJECUTIVO",
                  [("EJECUTIVO", REGULAR, 75.0), ("$309", BOLD, 62.5),
                   ("(120 g de cecina o bistec)", REGULAR, 42.0),
                   ("Orden de cecina o bistec.", REGULAR, 42.0)],
                  top=3320, left=1300, right=2400, bottom=3672,
                  shape_type=1, box_bounds=[0, 0, 1100, 352])
    dets, _w = _detections("Pag 5", [header, card])
    rows = _priced(dets)
    assert [d["name"] for d in rows] == ["EJECUTIVO (120 g de cecina o bistec)"], rows


def test_titulos_en_minusculas_no_pegan_la_descripcion():
    card = _layer(209, "NONNA / PASTA / boloñesa",
                  [("boloñesa", REGULAR, 83.0),
                   ("Salsa de jitomate, albahaca, hortalizas y carne molida.", REGULAR, 42.0)],
                  top=562, left=1348, right=2061, bottom=797,
                  shape_type=1, box_bounds=[0, 0, 713, 235])
    price = _layer(211, "NONNA / PASTA / $198", [("$198", BOLD, 62.5)],
                   top=575, left=2094, right=2202, bottom=617)
    dets, _w = _detections("PASTA", [card, price], menu="bebidas")
    rows = _priced(dets)
    assert [d["name"] for d in rows] == ["boloñesa"], rows
    assert "Salsa" not in rows[0]["name"]


def test_titulo_partido_en_dos_renglones_se_une():
    card = _layer(65, "Pag 8 / PECHUGA",
                  [("PECHUGA A LA PLANCHA", REGULAR, 75.0),
                   ("O EMPANIZADA", REGULAR, 75.0),
                   ("$259", BOLD, 62.5),
                   ("(180 g)", REGULAR, 42.0),
                   ("Servida con papas.", REGULAR, 42.0)],
                  top=585, left=1589, right=2221, bottom=1080,
                  shape_type=1, box_bounds=[0, 0, 632, 495])
    dets, _w = _detections("Pag 8", [card], menu="comidas")
    rows = _priced(dets)
    assert [d["name"] for d in rows] == ["PECHUGA A LA PLANCHA O EMPANIZADA (180 g)"], rows

    card2 = _layer(91, "Pag 5 / CON CHORIZO",
                   [("CON CHORIZO O JAMÓN", REGULAR, 75.0),
                    ("O TOCINO", REGULAR, 75.0),
                    ("$152", BOLD, 66.6),
                    ("(40 g)", REGULAR, 29.1)],
                   top=3007, left=1300, right=2100, bottom=3215,
                   shape_type=1, box_bounds=[0, 0, 800, 208])
    dets2, _w2 = _detections("Pag 5", [card2])
    rows2 = _priced(dets2)
    assert [d["name"] for d in rows2] == ["CON CHORIZO O JAMÓN O TOCINO (40 g)"], rows2


def test_combo_se_etiqueta_paquete():
    assert onboarding._detect_price_label("IND $295 /COMBO +$79") == "paquete"
    layer = _layer(24, "Pag 1 / Spaghetti XEX",
                   [("Spaghetti XEX  IND $295 /COMBO +$79", BOLD, 50.0)],
                   top=5523, left=3259, right=5062, bottom=6161,
                   shape_type=1, box_bounds=[0, 0, 1803, 638])
    dets, _w = _detections("Pag 1", [layer], menu="comidas")
    rows = _priced(dets)
    assert [(str(d["price"]), d["price_label"]) for d in rows] == [
        ("295", "individual"), ("79", "paquete")], rows
    assert {d["name"] for d in rows} == {"Spaghetti XEX"}


def test_columnas_de_precio_apiladas_avisan_sin_perder_precios():
    old = _layer(10, "Pag 5 / columna vieja",
                 [("$167", BOLD, 50.0), ("$181", BOLD, 50.0)],
                 top=444, left=2191, right=2349, bottom=700)
    new = _layer(26, "Pag 5 / columna nueva", [("$153", BOLD, 50.0)],
                 top=449, left=2188, right=2342, bottom=504)
    new2 = _layer(27, "Pag 5 / columna nueva 2", [("$146", BOLD, 50.0)],
                  top=620, left=2188, right=2344, bottom=675)
    names_old = _layer(25, "Pag 5 / nombres",
                       [("Capricho del chef", BOLD, 50.0),
                        ("Mixto", BOLD, 50.0)],
                       top=444, left=564, right=2033, bottom=700)
    dets, warnings = _detections("Pag 5", [old, new, new2, names_old])
    rows = _priced(dets)
    assert len(rows) == 4, rows
    assert any("apilados" in w for w in warnings), warnings
    assert any("capa" in w or "capas" in w for w in warnings)


def test_tarjeta_lejana_no_le_roba_el_nombre_al_precio():
    price = _layer(94, "Pag 14 / Información / $77", [("$ 77", BOLD, 50.0)],
                   top=1061, left=1200, right=1302, bottom=1103)
    far = _layer(100, "Pag 14 / Información / MEZCALINA de fresa",
                 [("MEZCALINA de fresa", BOLD, 75.0)],
                 top=3415, left=1211, right=1739, bottom=3465)
    dets, _w = _detections("Pag 14", [price, far], menu="bebidas")
    rows = _priced(dets)
    assert len(rows) == 1
    assert "MEZCALINA" not in rows[0]["name"], rows
