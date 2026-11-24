"""Regresion MVP: tokens no cruzan saltos de linea y geometria del inspector.

Todo el dato es sintetico: no hay rutas ni archivos de la maquina local.
"""

from autocarta.blueprint.tokens import extract_price_tokens
from autocarta.inspector.tiff_psd_inspector import parse_engine_data


def _engine_blob(shape_type=None, box_bounds=None):
    parts = [b"<< /EngineDict << /Editor << /Text (Hola) >> "]
    if shape_type is not None:
        child = b"<< /ShapeType " + str(shape_type).encode("ascii")
        if box_bounds is not None:
            nums = " ".join(str(float(v)) for v in box_bounds)
            child += (b" /Cookie << /Photoshop << /BoxBounds [ "
                      + nums.encode("ascii") + b" ] >> >>")
        child += b" >>"
        parts.append(b"/Rendered << /Shapes << /Children [ " + child + b" ] >> >> ")
    parts.append(b">> >>")
    return b"".join(parts)


def test_tokens_no_se_comen_la_siguiente_linea():
    text = "$47\r\r\r$56\r\r\r\r$49\r\r\r$49\r\r\r$37\r\r\rIND $128 / PAQ $197\r"
    toks = extract_price_tokens(text)
    assert len(toks) == 7
    assert [t["token"] for t in toks] == [
        "$47", "$56", "$49", "$49", "$37", "IND $128", "$197",
    ]
    assert "\r" not in toks[4]["token"]
    assert toks[4]["token"] == "$37"


def test_tokens_una_linea_con_prefijos_y_sufijos():
    text = "$ 103\r$ 77\r+ $ 25\r$120 IND"
    toks = extract_price_tokens(text)
    assert len(toks) == 4
    assert [t["token"] for t in toks] == ["$ 103", "$ 77", "+ $ 25", "$120 IND"]
    assert [(t["prefix"], t["amount_str"], t["suffix"]) for t in toks] == [
        ("$", "103", ""), ("$", "77", ""), ("+ $", "25", ""), ("$", "120", " IND"),
    ]


def test_casos_normales_de_una_sola_linea():
    for text, prefix, amount, suffix in [
        ("$ 103", "$", "103", ""),
        ("+ $ 79", "+ $", "79", ""),
        ("IND $128", "IND $", "128", ""),
        ("$128 IND", "$", "128", " IND"),
    ]:
        toks = extract_price_tokens(text)
        assert len(toks) == 1, text
        assert (toks[0]["prefix"], toks[0]["amount_str"], toks[0]["suffix"]) == (
            prefix, amount, suffix)
    toks = extract_price_tokens("145 IND", pure_column=True)
    assert len(toks) == 1
    assert toks[0]["amount_str"] == "145"
    assert toks[0]["suffix"] == " IND"


def test_parse_engine_data_point_text_sin_bounds():
    res = parse_engine_data(_engine_blob(shape_type=0))
    assert res["engine_ok"] is True
    assert res["shape_type"] == 0
    assert "box_bounds" not in res


def test_parse_engine_data_area_text_con_bounds():
    res = parse_engine_data(_engine_blob(shape_type=1, box_bounds=(0, 0, 140, 525)))
    assert res["engine_ok"] is True
    assert res["shape_type"] == 1
    assert res["box_bounds"] == [0.0, 0.0, 140.0, 525.0]
