"""Pruebas del motor de eliminación de platillos (MVC lista / MVP bloque)."""

from __future__ import annotations

from autocarta.dish_removal import list_removable_dishes, plan_dish_removals

# --------------------------------------------------------------------------- #
# Fixtures sintéticas (mismo contrato de capa que el inspector)               #
# --------------------------------------------------------------------------- #
MVC_TEXT = (
    "Chalupas poblanas (5 pzas.)\r"
    "Tortillas de maíz con salsa poblana y queso.\r"
    "Tabla de quesos (300 g)\r"
    "Selección de quesos artesanales de la región.\r"
    "Papas especiales (200 g)\r"
    "Papas doradas con especias de la casa.\r"
)
MVC_PRICES = "$99\r\r$245\r\r$173\r"
MVC_AFTER_MIDDLE = (
    "Chalupas poblanas (5 pzas.)\r"
    "Tortillas de maíz con salsa poblana y queso.\r"
    "Papas especiales (200 g)\r"
    "Papas doradas con especias de la casa.\r"
)


def _layer(index, path, text, bbox, visible=True):
    return {"index": index, "name": path.split(" / ")[-1], "path": path,
            "visible": visible, "bbox": bbox, "text": {"text": text}}


def _mvc_doc():
    return {"layers": [
        _layer(0, "Pag 1 / Comidas", MVC_TEXT,
               {"top": 100, "left": 100, "bottom": 600, "right": 600}),
        _layer(1, "Pag 1 / Precios", MVC_PRICES,
               {"top": 100, "left": 700, "bottom": 600, "right": 800}),
    ], "groups": []}


def _mvp_doc():
    return {"layers": [
        _layer(0, "Pag 1 / DE LA GRANJA", "DE LA GRANJA",
               {"top": 100, "left": 100, "bottom": 150, "right": 400}),
        _layer(1, "Pag 1 / Col A / BARROCOS",
               "BARROCOS\r$179\rSobre tortilla de maíz con quelites.",
               {"top": 300, "left": 100, "bottom": 400, "right": 400}),
        _layer(2, "Pag 1 / Col A / MOTULEÑOS",
               "MOTULEÑOS\r$105\rQueso y chorizo artesanal.",
               {"top": 500, "left": 100, "bottom": 600, "right": 400}),
        _layer(3, "Pag 1 / Col A / ZACATLÁN",
               "ZACATLÁN $84\r(400 ml)\rBebida de temporada.",
               {"top": 700, "left": 100, "bottom": 800, "right": 400}),
        _layer(4, "Pag 1 / Col B / CHILES EN NOGADA",
               "CHILES EN NOGADA\r$210\rChiles rellenos de nogada.",
               {"top": 300, "left": 500, "bottom": 400, "right": 800}),
        _layer(5, "Pag 1 / Col B / MOLE POBLANO",
               "MOLE POBLANO\r$195\rMole de la casa.",
               {"top": 500, "left": 500, "bottom": 600, "right": 800}),
        _layer(6, "Pag 1 / Legal",
               "El gramaje puede variar sin previo aviso.",
               {"top": 1850, "left": 100, "bottom": 1900, "right": 800}),
    ], "groups": []}


def _removal(**kw):
    base = {"mode": "mvp_block", "page": "Pag 1", "reflow": True}
    base.update(kw)
    return base


def _apply(plan, raws):
    texts = dict(raws)
    by_layer = {}
    for rep in plan["text_replacements"]:
        by_layer.setdefault(rep["layer_index"], []).append(rep)
    for idx, reps in by_layer.items():
        raw = texts[idx]
        for rep in sorted(reps, key=lambda r: r["start"], reverse=True):
            assert raw[rep["start"]:rep["end"]] == rep["old"]
            raw = raw[:rep["start"]] + rep["new"] + raw[rep["end"]:]
        texts[idx] = raw
    return texts


# --------------------------------------------------------------------------- #
# MVC: lista corrida + columna de precios hermana                             #
# --------------------------------------------------------------------------- #
def test_mvc_list_detects_dishes_and_prices():
    items = list_removable_dishes(_mvc_doc())

    assert [i["mode"] for i in items] == ["mvc_list"] * 3
    assert [i["dish_name"] for i in items] == [
        "Chalupas poblanas", "Tabla de quesos", "Papas especiales"]
    assert [i["price_text"] for i in items] == ["$99", "$245", "$173"]
    assert [i["ordinal"] for i in items] == [0, 1, 2]
    assert all(i["layer_index"] == 0 for i in items)
    assert all(i["price_layer_index"] == 1 for i in items)
    assert items[0]["id"] == "mvc_list:0:0"
    # La columna de precios no se ofrece como platillo.
    assert len(items) == 3


def test_mvc_remove_middle_keeps_aligned_prices():
    doc = _mvc_doc()
    plan = plan_dish_removals(doc, [{
        "mode": "mvc_list", "page": "Pag 1", "layer_index": 0,
        "layer_path": "Pag 1 / Comidas", "dish_name": "Tabla de quesos",
        "ordinal": 1, "reflow": True}])

    assert plan["ok"] is True
    assert plan["summary"]["mvc_removed"] == 1
    assert plan["summary"]["skipped"] == []
    assert plan["hide_layers"] == []
    assert len(plan["text_replacements"]) == 2

    texts = _apply(plan, {0: MVC_TEXT, 1: MVC_PRICES})
    assert texts[0] == MVC_AFTER_MIDDLE
    assert "Tabla de quesos" not in texts[0]
    assert "Chalupas poblanas" in texts[0]
    assert "Papas especiales" in texts[0]

    prices = [ln for ln in texts[1].split("\r") if ln.strip()]
    assert prices == ["$99", "$173"]


def test_mvc_remove_by_name_without_ordinal():
    plan = plan_dish_removals(_mvc_doc(), [{
        "mode": "mvc_list", "page": "Pag 1", "layer_index": 0,
        "dish_name": "Papas especiales"}])
    texts = _apply(plan, {0: MVC_TEXT, 1: MVC_PRICES})

    assert "Papas especiales" not in texts[0]
    assert [ln for ln in texts[1].split("\r") if ln.strip()] == ["$99", "$245"]
    assert plan["summary"]["mvc_removed"] == 1


# --------------------------------------------------------------------------- #
# MVP: capas independientes + reacomodo de columna                            #
# --------------------------------------------------------------------------- #
def test_mvp_list_excludes_headers_legal_and_prices_layers():
    items = list_removable_dishes(_mvp_doc())
    names = [i["dish_name"] for i in items]

    assert all(i["mode"] == "mvp_block" for i in items)
    assert "DE LA GRANJA" not in names
    assert "El gramaje puede variar sin previo aviso." not in names
    assert set(names) == {"BARROCOS", "MOTULEÑOS", "ZACATLÁN",
                          "CHILES EN NOGADA", "MOLE POBLANO"}
    assert all(i["ordinal"] == 0 for i in items)
    zac = next(i for i in items if i["dish_name"] == "ZACATLÁN")
    assert zac["price_text"] == "$84"


def test_mvp_remove_first_reflows_only_its_column():
    plan = plan_dish_removals(_mvp_doc(), [_removal(
        layer_index=1, layer_path="Pag 1 / Col A / BARROCOS",
        dish_name="BARROCOS")])

    assert plan["summary"]["mvp_hidden"] == 1
    assert plan["summary"]["mvc_removed"] == 0
    assert plan["summary"]["layers_reflowed"] == 2
    assert len(plan["hide_layers"]) == 1
    hide = plan["hide_layers"][0]
    assert hide["layer_index"] == 1
    assert hide["reason"] == "dish_removed"
    assert hide["match_text"].startswith("BARROCOS\r$179")

    moves = {m["layer_index"]: m for m in plan["layout_moves"]}
    assert set(moves) == {2, 3}
    assert moves[2]["dy_px"] == -200
    assert moves[3]["dy_px"] == -200
    assert all(m["dx_px"] == 0 for m in plan["layout_moves"])
    assert all(m["expected_visible"] is True for m in plan["layout_moves"])
    # Encabezado, columna B y texto legal no se tocan.
    assert 0 not in moves and 4 not in moves and 5 not in moves and 6 not in moves


def test_mvp_remove_second_reflows_only_lower_third():
    plan = plan_dish_removals(_mvp_doc(), [_removal(
        layer_index=2, layer_path="Pag 1 / Col A / MOTULEÑOS",
        dish_name="MOTULEÑOS")])

    assert [m["layer_index"] for m in plan["layout_moves"]] == [3]
    assert plan["layout_moves"][0]["dy_px"] == -200


def test_mvp_remove_two_accumulates_shift():
    plan = plan_dish_removals(_mvp_doc(), [
        _removal(layer_index=1, layer_path="Pag 1 / Col A / BARROCOS",
                 dish_name="BARROCOS"),
        _removal(layer_index=2, layer_path="Pag 1 / Col A / MOTULEÑOS",
                 dish_name="MOTULEÑOS"),
    ])

    assert len(plan["hide_layers"]) == 2
    assert [m["layer_index"] for m in plan["layout_moves"]] == [3]
    assert plan["layout_moves"][0]["dy_px"] == -400


def test_mvp_reflow_false_only_hides():
    plan = plan_dish_removals(_mvp_doc(), [_removal(
        layer_index=1, layer_path="Pag 1 / Col A / BARROCOS",
        dish_name="BARROCOS", reflow=False)])

    assert len(plan["hide_layers"]) == 1
    assert plan["layout_moves"] == []
    assert plan["summary"]["layers_reflowed"] == 0


# --------------------------------------------------------------------------- #
# Visibilidad (regla 1) y omisiones seguras                                   #
# --------------------------------------------------------------------------- #
def test_hidden_layers_are_ignored():
    doc = _mvp_doc()
    doc["layers"].append(_layer(
        7, "Pag 1 / Col A / OCULTO", "OCULTO\r$150\rNo debe aparecer.",
        {"top": 900, "left": 100, "bottom": 1000, "right": 400},
        visible=False))
    doc["layers"].append(_layer(
        8, "Pag 1 / Subgrupo Oculto / ESCONDIDO",
        "ESCONDIDO\r$160\rTampoco debe aparecer.",
        {"top": 1100, "left": 100, "bottom": 1200, "right": 400}))
    doc["groups"] = [{"path": "Pag 1 / Subgrupo Oculto", "visible": False}]

    names = [i["dish_name"] for i in list_removable_dishes(doc)]
    assert "OCULTO" not in names
    assert "ESCONDIDO" not in names

    plan = plan_dish_removals(doc, [
        _removal(layer_index=7, dish_name="OCULTO"),
        _removal(layer_index=8, dish_name="ESCONDIDO"),
    ])
    assert plan["ok"] is True
    assert plan["hide_layers"] == []
    assert [s["reason"] for s in plan["summary"]["skipped"]] == [
        "layer_hidden", "layer_hidden"]
    assert plan["layout_moves"] == []


def test_missing_layer_and_dish_are_skipped_not_raised():
    plan = plan_dish_removals(_mvc_doc(), [
        {"mode": "mvc_list", "page": "Pag 1", "layer_index": 99,
         "dish_name": "Fantasma"},
        {"mode": "mvc_list", "page": "Pag 1", "layer_index": 0,
         "dish_name": "Platillo inexistente", "ordinal": 9},
    ])

    assert plan["ok"] is True
    assert plan["text_replacements"] == []
    assert plan["summary"]["mvc_removed"] == 0
    assert [s["reason"] for s in plan["summary"]["skipped"]] == [
        "layer_not_found", "dish_not_found"]
