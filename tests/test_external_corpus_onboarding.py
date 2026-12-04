"""Regresiones del corpus PSD externo; datos sinteticos salvo el test opt-in real."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest

from autocarta import onboarding
from autocarta.blueprint import matcher
from autocarta.blueprint.tokens import associate_split_decimal_tokens

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "99_ARCHIVO_VIEJO" / "Test Cartas"


def _layer(index, path, text, *, font="Montserrat-Bold", size=42,
           top=300, left=100, width=500):
    return {
        "index": index,
        "name": path.split(" / ")[-1],
        "path": path,
        "visible": True,
        "effective_visible": True,
        "bbox": {"top": top, "left": left, "bottom": top + max(size * 1.4,
                 text.count("\r") * size * 1.2), "right": left + width},
        "text": {
            "text": text,
            "transform": [1, 0, 0, 1, left, top + size],
            "engine": {"style_runs": [{
                "start": 0, "end": len(text), "substring": text,
                "font_name": font, "font_size": size,
                "leading": size * 1.2, "auto_leading": False,
            }]},
        },
    }


def _inspected(layers):
    groups = []
    for layer in layers:
        parts = layer["path"].split(" / ")
        for end in range(1, len(parts) + 1):
            path = " / ".join(parts[:end])
            if path not in {g["path"] for g in groups}:
                groups.append({"path": path, "name": parts[end - 1],
                               "visible": True, "effective_visible": True})
    return {"format": "PSD", "filename": "synthetic.psd", "file": "synthetic.psd",
            "layers": layers, "text_layers": layers, "groups": groups,
            "artboards": [], "smart_objects": [], "warnings": [], "errors": []}


def _detections(layers):
    inspected = _inspected(layers)
    dets, sections, warnings = onboarding._extract_detections(
        inspected, [("Pag 1", layers, "Pag 1")], "general", "General")
    return dets, sections, warnings


def _priced(dets):
    return [d for d in dets if d["price"] is not None]


def test_split_decimal_layer_keeps_physical_offsets_and_logical_amount():
    layers = [
        _layer(1, "Pag 1 / Card / GARLIC BREAD", "GARLIC BREAD\r", top=100, left=100),
        _layer(2, "Pag 1 / Card / $8", "$8\r", top=100, left=500, width=44),
        _layer(3, "Pag 1 / Card / .50", ".50\r", font="DMSans-Bold", size=25,
               top=105, left=546, width=36),
    ]
    records = {l["index"]: matcher.line_records(l) for l in layers}
    split = associate_split_decimal_tokens(layers, records)
    assert split[(2, 0)]["amount"] == "8.50"

    dets, _sections, warnings = _detections(layers)
    # La cifra física del slot se mantiene intacta ($8) para evitar sobrescribir
    # "$8.50" junto a la capa ".50" y disparar falso overflow al exportar.
    assert [(d["name"], d["price"]) for d in _priced(dets)] == [
        ("GARLIC BREAD", Decimal("8"))]
    slot = dets[0]["slot"]
    assert slot["original_amount"] == "8"
    assert slot["bbox_json"]["split_decimal"]["decimal_layer_index"] == 3
    assert slot["bbox_json"]["split_decimal"]["amount"] == "8.50"
    assert any("centavos en capa separada" in str(w).lower() for w in warnings)


def test_split_decimal_never_guesses_a_multi_price_row():
    price = _layer(1, "Pag 1 / Prices", "CH $8 / MD $9 / GD $10\r",
                   top=100, left=100, width=500)
    decimal = _layer(2, "Pag 1 / Prices / .50", ".50\r",
                     top=105, left=602, width=36)
    assert associate_split_decimal_tokens([price, decimal]) == {}


def test_regular_dish_names_pair_by_geometry_and_keep_descriptions_out():
    layers = [_layer(1, "Pag 1 / PIZZA", "PIZZA\r",
                     font="WorkSans-Regular", size=75, top=80, left=600)]
    names = ["MARGHERITA", "DIAVOLA", "QUATTRO FORMAGGI"]
    for k, name in enumerate(names):
        top = 300 + k * 200
        layers.extend([
            _layer(10 + k * 3, f"Pag 1 / Card {k} / {name}", name + "\r",
                   font="WorkSans-Regular", top=top, left=100),
            _layer(11 + k * 3, f"Pag 1 / Card {k} / description",
                   "Classic pizza with tomato, mozzarella, and fresh basil.\r",
                   font="WorkSans-Light", top=top + 45, left=100),
            _layer(12 + k * 3, f"Pag 1 / Card {k} / ${12 + k}",
                   f"${12 + k}\r", font="WorkSans-Light", top=top,
                   left=650, width=80),
        ])
    dets, sections, _warnings = _detections(layers)
    assert [d["name"] for d in _priced(dets)] == names
    assert {d["section"] for d in _priced(dets)} == {"PIZZA"}
    assert [s["name"] for s in sections] == ["PIZZA"]
    assert not any("Classic pizza" in d["name"] for d in dets)


def test_card_columns_use_stable_below_name_offset_without_crossing():
    layers = []
    expected = []
    for col, left in enumerate((100, 900)):
        for row, name in enumerate(("Soy Sensation Ramen", "Seafood Symphony",
                                    "Teriyaki Temptation") if col == 0 else
                                   ("Spicy Miso Ramen", "Vegetarian Zen", "Fiery Dragon")):
            price_top = 100 + row * 300
            name_top = price_top + 300
            amount = (8, 5, 8)[row] if col == 0 else (6, 9, 7)[row]
            layers.extend([
                _layer(10 + col * 10 + row * 2,
                       f"Pag 1 / ${amount} {col}-{row}", f"${amount}\r",
                       font="Anton-Regular", size=84, top=price_top,
                       left=left, width=80),
                _layer(11 + col * 10 + row * 2,
                       f"Pag 1 / {name}", name + "\r", font="CarlMarx-Bold",
                       size=46, top=name_top, left=left, width=400),
            ])
            expected.append((amount, name))
    layers.extend([
        _layer(90, "Pag 1 / The Ramen Roadie", "The Ramen Roadie\r", top=10),
        _layer(91, "Pag 1 / FREE DELIVERY", "FREE DELIVERY\r", top=1300),
    ])
    dets, _sections, _warnings = _detections(layers)
    assert Counter((int(d["price"]), d["name"]) for d in _priced(dets)) == Counter(expected)
    assert not any(d["name"] in ("The Ramen Roadie", "FREE DELIVERY") for d in dets)


def test_double_is_preserved_in_names_and_only_used_as_a_real_dual_label():
    assert onboarding._strip_price_labels("DOUBLE CHEESE") == "DOUBLE CHEESE"
    assert onboarding._strip_price_labels("DOUBLE BURGER") == "DOUBLE BURGER"
    layer = _layer(1, "Pag 1 / Combo", "DOUBLE BURGER  IND $15 / DOBLE $20\r")
    dets, _sections, _warnings = _detections([layer])
    assert [(d["name"], d["price"], d["price_label"]) for d in _priced(dets)] == [
        ("DOUBLE BURGER", Decimal("15"), "individual"),
        ("DOUBLE BURGER", Decimal("20"), "doble"),
    ]


def test_decorative_copy_price_does_not_create_drinks_dish():
    layers = [
        _layer(1, "Pag 1 / SPECIAL DRINKS", "SPECIAL DRINKS\r", size=54, top=40),
        _layer(2, "Pag 1 / Best Taste / BEER 0.0", "BEER 0.0\r",
               font="Montserrat-Medium", size=54, top=200, left=100),
        _layer(3, "Pag 1 / Best Taste / 11$", "11$\r", size=54,
               top=190, left=700, width=80),
        _layer(4, "Pag 1 / Best Taste copy / DRINKS", "DRINKS\r",
               font="Montserrat-Medium", size=54, top=320, left=100),
        _layer(5, "Pag 1 / Best Taste copy / 11$", "11$\r", size=54,
               top=310, left=700, width=80),
    ]
    dets, sections, _warnings = _detections(layers)
    assert [(d["name"], d["price"]) for d in _priced(dets)] == [
        ("BEER 0.0", Decimal("11"))]
    assert not any(d["name"] == "DRINKS" for d in dets)
    assert [s["name"] for s in sections] == ["SPECIAL DRINKS"]


def test_food_name_placeholder_keeps_price_slot_without_inventing_dish():
    layers = [
        _layer(1, "Pag 1 / Food-01 / Food Name 01", "Food Name 01\r", size=54),
        _layer(2, "Pag 1 / Food-01 / $10.25", "$10.25\r", size=54,
               top=300, left=700, width=100),
    ]
    dets, _sections, _warnings = _detections(layers)
    assert len(dets) == 1
    assert dets[0]["name"] == ""
    assert dets[0]["price"] == Decimal("10.25")
    assert dets[0]["placeholder"] is True


@pytest.mark.parametrize("text", [
    "BUSINESS FOR 20 YEARS", "P R O U D LY F A M I LY O W N E D",
    "FREE DELIVERY", "OPEN 24 HOURS", "Contact Us:",
    "*Minimum charge on credit cards $15", "TAKEAWAY MENU", "MAIN MENU",
    "FOOD MENU", "FOOD NAME", "Food Name 07", "DELICIOUS ALL DAY EVERYDAY",
    "FUNGRY DINER", "The Ramen Roadie",
])
def test_known_non_dish_copy_is_rejected(text):
    assert onboarding._is_junk_text(text)


CORPUS_CASES = [
    ("Elegant Trifold Menu Design for Restaurant.psd", 15, 15,
     ["SPECIAL BURGER", "SPECIAL DESERTS", "SPECIAL DRINKS"]),
    ("Free Italian Restaurant Menu Template Design.psd", 8, 8, []),
    ("Menu 3 A4 01.psd", 0, 0, []),
    ("Menu 3 A4 02.psd", 21, 21, ["SIDES", "LARGE GROUP SERVINGS", "REGULAR SERVINGS"]),
    ("Menu 3 A4 03.psd", 14, 14,
     ["LOVELY DESSERTS", "SIDES", "KiDS MEALS", "COOK ON THE GRILL"]),
    ("Menu 3 Tri-fold inside.psd", 35, 29,
     ["SOFT DRINKS", "SALADS", "SIDES", "KIDS SPECIALS", "BURGERS", "BURGERS",
      "CHICKEN", "COMBOS OUR BEST DEALS", "BBQ CHICKEN"]),
    ("Menu 3 Tri-fold outside.psd", 7, 10, ["BURGERS", "BURGERS COMBO SET"]),
    ("16867749_Food-Bifold-Menu-05.psd", 29, 0,
     ["Drinks", "Desserts", "Salads", "Main Course", "Our Favorite Pizza",
      "Menu of The Week"]),
    ("Sin título - 26 de noviembre de 2026 a las 21.18.22.psd", 8, 8,
     ["Starters", "Mains", "Drinks"]),
    ("Sin título - 26 de noviembre de 2026 a las 21.21.17.psd", 17, 17,
     ["APPETIZERS", "SALADS", "MAIN COURSES", "SIDE DISHES"]),
    ("Sin título - 26 de noviembre de 2026 a las 21.27.09.psd", 6, 6, []),
    ("Sin título - 26 de noviembre de 2026 a las 21.47.02.psd", 9, 9,
     ["SEAFOOD", "PIZZA", "PASTA"]),
]


@pytest.mark.skipif(not CORPUS.is_dir(), reason="corpus PSD real no disponible")
@pytest.mark.parametrize("filename,prices,dishes,sections", CORPUS_CASES)
def test_real_external_corpus_counts_and_no_ghosts(filename, prices, dishes, sections):
    path = next(CORPUS.rglob(filename))
    analysis = onboarding.analyze_design_file(str(path))
    assert analysis["ok"], analysis
    assert analysis["prices_count"] == prices
    inspected = analysis["_inspected"]
    dets, found_sections, _warnings = onboarding._extract_detections(
        inspected, onboarding._group_pages(inspected), analysis["suggested_menu"], "General")
    assert Counter(s["name"] for s in found_sections) == Counter(sections)
    named = [d for d in dets if d["name"]]
    assert len({(d["page"], matcher.normalize_name(d["name"])) for d in named}) == dishes
    assert not any(matcher.is_non_dish_text(d["name"]) for d in named)


@pytest.mark.skipif(not CORPUS.is_dir(), reason="corpus PSD real no disponible")
def test_real_corpus_key_pairings_and_split_decimals():
    def analyze(stamp):
        path = next(CORPUS.rglob(f"*{stamp}.psd"))
        result = onboarding.analyze_design_file(str(path))
        dets, _sections, _warnings = onboarding._extract_detections(
            result["_inspected"], onboarding._group_pages(result["_inspected"]),
            result["suggested_menu"], "General")
        return {d["name"]: d for d in _priced(dets)}

    ramen = analyze("21.27.09")
    assert {name: int(det["price"]) for name, det in ramen.items()} == {
        "Soy Sensation Ramen": 8, "Seafood Symphony": 5, "Teriyaki Temptation": 8,
        "Spicy Miso Ramen": 6, "Vegetarian Zen": 9, "Fiery Dragon": 7,
    }
    fungry = analyze("21.21.17")
    assert {name: det["slot"].get("detected_amount", det["slot"]["original_amount"])
            for name, det in fungry.items()} == {
        "GARLIC BREAD": "8", "BRUSCHETTA": "8", "NACHOS": "9",
        "CALAMARI": "10", "CAESAR SALAD": "8", "GREEK SALAD": "8",
        "ASIAN SALAD": "8", "CARBONARA PASTA": "10",
        "BEEF BURGER": "12", "BEEF STEAK": "30",
        "SEAFOOD PLATE": "32", "FRENCH FRIES": "3", "MASH POTATOES": "3",
        "RICE": "4", "CORNBREAD": "6", "CLOESLAW": "6", "GREEN BEANS": "6",
    }
    assert {
        name: det["slot"]["bbox_json"]["split_decimal"]["amount"]
        for name, det in fungry.items()
        if "split_decimal" in (det["slot"].get("bbox_json") or {})
    } == {
        "GARLIC BREAD": "8.00", "BRUSCHETTA": "8.50", "NACHOS": "9.50",
        "CALAMARI": "10.00", "CAESAR SALAD": "8.00", "GREEK SALAD": "8.00",
        "ASIAN SALAD": "8.00", "CARBONARA PASTA": "10.50",
        "BEEF BURGER": "12.50", "BEEF STEAK": "30.00",
        "SEAFOOD PLATE": "32.00",
    }
    italian = analyze("21.47.02")
    assert set(italian) - {name for name in italian if name.startswith("PENNE ALL")} == {
        "GRILLED CALAMARI", "SEAFOOD RISOTTO", "LINGUINE ALLE VONGOLE",
        "MARGHERITA", "DIAVOLA", "QUATTRO FORMAGGI",
        "LASAGNA BOLOGNESE", "LINGUINE AL PESTO",
    }
    assert any(name.startswith("PENNE ALL") for name in italian)
