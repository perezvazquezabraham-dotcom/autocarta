"""Capas gemelas apiladas (MVP Pag 4): mismo plato y precio, sin fila ``opcion_2``."""

from __future__ import annotations

from autocarta import onboarding

BOLD = "Futura-Bold"
PAGE = "Pag 4"


def _layer(index, path, text, top=400, left=100, right=800, bottom=460):
    runs = [{"start": 0, "end": len(text), "font_name": BOLD, "font_size": 50.0,
             "leading": 60.0, "auto_leading": True, "substring": text}]
    return {"index": index, "name": path.split(" / ")[-1], "path": path,
            "visible": True, "effective_visible": True,
            "bbox": {"top": top, "left": left, "bottom": bottom, "right": right},
            "text": {"text": text, "transform": [1, 0, 0, 1, left, top],
                     "engine": {"style_runs": runs}}}


def _dets(layers):
    groups = [{"path": PAGE, "name": PAGE, "visible": False},
              {"path": PAGE + " / Comidas", "name": "Comidas", "visible": True}]
    inspected = {"file": "sintetica.tif", "filename": "sintetica.tif",
                 "layers": layers, "text_layers": list(layers),
                 "groups": groups, "warnings": [], "errors": [], "format": "TIFF"}
    detections, _sections, _warnings = onboarding._extract_detections(
        inspected, [(PAGE, layers, PAGE)], "comidas", "Comidas")
    return [d for d in detections if d["price"] is not None]


MOLE = "MOLE DE PANZA $252 (350 ml)"


def _mole_pair(top2=400):
    return [_layer(32, PAGE + " / Comidas / Mole", MOLE),
            _layer(33, PAGE + " / Comidas / Mole", MOLE, top=top2, bottom=top2 + 60)]


def test_capas_apiladas_identicas_comparten_default():
    dets = _dets(_mole_pair())
    assert len(dets) == 2, dets
    assert [d["price_label"] for d in dets] == ["default", "default"]
    assert not any(str(d["price_label"]).startswith("opcion") for d in dets)
    # Ambos slots quedan ligados al mismo (producto, "default")...
    assert {d["slot"]["price_label"] for d in dets} == {"default"}
    assert {d["slot"]["layer_index"] for d in dets} == {32, 33}
    # ...pero solo uno genera fila en la hoja de calculo.
    assert sum(1 for d in dets if not d.get("duplicate_slot")) == 1


def test_capas_apiladas_con_pequeno_desfase_tambien_son_duplicado():
    dets = _dets(_mole_pair(top2=412))
    assert [d["price_label"] for d in dets] == ["default", "default"]
    assert sum(1 for d in dets if d.get("duplicate_slot")) == 1


def test_dos_precios_reales_en_la_misma_capa_no_se_fusionan():
    dets = _dets([_layer(32, PAGE + " / Comidas / Mole",
                         "MOLE DE PANZA Chico $95 / Grande $140 (350 ml)")])
    labels = [d["price_label"] for d in dets]
    assert len(set(labels)) == 2, dets
    assert not any(d.get("duplicate_slot") for d in dets)


def test_capas_hermanas_con_precios_distintos_no_se_fusionan():
    dets = _dets([
        _layer(32, PAGE + " / Comidas / Mole", "MOLE DE PANZA $95 (350 ml)"),
        _layer(33, PAGE + " / Comidas / Mole", "MOLE DE PANZA $140 (350 ml)",
               top=520, bottom=580),
    ])
    labels = [d["price_label"] for d in dets]
    assert len(labels) == 2 and len(set(labels)) == 2, dets
    assert not any(d.get("duplicate_slot") for d in dets)
