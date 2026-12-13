"""Tests for the offline Spanish/Mexican gastronomy spell-check detector."""

import sqlite3
import time
import unicodedata
from pathlib import Path

import pytest

from autocarta.spellcheck import check_dish_batch, check_dish_name


DB_PATH = (
    Path(__file__).resolve().parents[1]
    / "out" / "phase2" / "mvc_bound.sqlite"
)


def _plain(value):
    return "".join(
        ch for ch in unicodedata.normalize("NFD", value.lower())
        if unicodedata.category(ch) != "Mn"
    )


def _typo_flags(result):
    return [flag for flag in result["flags"] if flag["severity"] == "typo"]


def _accent_flags(result):
    return [flag for flag in result["flags"] if flag["severity"] == "accent"]


CHEF_TYPOS = [
    ("Omellet", "Omellet", "omelette"),
    ("Feticcini", "Feticcini", "fetuccini"),
    ("Expresso", "Expresso", "espresso"),
    ("Lasagana", "Lasagana", "lasagn"),
    ("Arracgera", "Arracgera", "arrachera"),
    ("Sinfoniq", "Sinfoniq", "sinfoni"),
    ("Strudell", "Strudell", "strudel"),
    ("Obeja", "Obeja", "oveja"),
    ("Sándwitch", "Sándwitch", "sandwich"),
    ("Espaguetti", "Espaguetti", "espagueti"),
    ("Macciato", "Macciato", "macchiato"),
    ("Nieva", "Nieva", "nieve"),
    ("Jicotepec", "Jicotepec", "jocotepec"),
    ("Chilaqiles", "Chilaqiles", "chilaquiles"),
    ("Aguacte", "Aguacte", "aguacate"),
    ("Espinacs", "Espinacs", "espinac"),
    ("Enfrijoldas", "Enfrijoldas", "enfrijolad"),
    ("Mollets", "Mollets", "mollete"),
    ("Capuchno", "Capuchno", "capuchino"),
    ("Arrachra", "Arrachra", "arrachera"),
    ("Machca", "Machca", "machaca"),
    ("Queso panla", "panla", "panela"),
    ("Enchildas suizas", "Enchildas", "enchilad"),
    ("Chilaquele keto", "Chilaquele", "chilaquil"),
    ("Aguakte con pollo", "Aguakte", "aguacate"),
    ("Tortiya de huevo", "Tortiya", "tortill"),
    ("Queso fresko", "fresko", "fresco"),
    ("Quesadilya de pollo", "Quesadilya", "quesadill"),
    ("Café americano con lech", "lech", "leche"),
    ("Sopa de ceboya", "ceboya", "cebolla"),
    ("Pechuga a la plantxa", "plantxa", "plancha"),
    ("Camarones al ajilo", "ajilo", "ajillo"),
    ("Ensalada de pera y arandnos", "arandnos", "arandano"),
    ("Tacos de arrachera con guacamole", None, None),
]


@pytest.mark.parametrize("text,word,stem", CHEF_TYPOS)
def test_realistic_chef_typos(text, word, stem):
    result = check_dish_name(text)
    if word is None:
        assert result["typo_count"] == 0
        assert _typo_flags(result) == []
        return
    assert result["has_issues"] is True
    matching = [flag for flag in _typo_flags(result) if flag["word"] == word]
    assert matching, f"no typo flag for {word!r} in {result['flags']}"
    suggestion = matching[0]["suggestions"][0]
    assert _plain(suggestion).startswith(stem), (word, suggestion, stem)
    assert result["typo_count"] >= 1


def test_top_suggestion_capitalization():
    assert check_dish_name("Chilaqiles")["flags"][0]["suggestions"][0] == "Chilaquiles"
    assert check_dish_name("chilaqiles")["flags"][0]["suggestions"][0] == "chilaquiles"
    assert check_dish_name("CHILAQILES")["flags"][0]["suggestions"][0] == "CHILAQUILES"


ACCENT_CASES = [
    ("Jamon serrano", "Jamon", "Jamón"),
    ("Cafe americano", "Cafe", "Café"),
    ("Salmon ahumado", "Salmon", "Salmón"),
    ("Azucar morena", "Azucar", "Azúcar"),
    ("Limon", "Limon", "Limón"),
    ("Pinon", "Pinon", "Piñón"),
    ("Camaron", "Camaron", "Camarón"),
    ("Chicharron", "Chicharron", "Chicharrón"),
    ("Atun", "Atun", "Atún"),
    ("Paraiso", "Paraiso", "Paraíso"),
    ("Super verde", "Super", "Súper"),
    ("Omelette frances", "frances", "francés"),
    ("Pipian de pollo", "Pipian", "Pipián"),
]


@pytest.mark.parametrize("text,word,expected", ACCENT_CASES)
def test_missing_accents(text, word, expected):
    result = check_dish_name(text)
    flags = [flag for flag in _accent_flags(result) if flag["word"] == word]
    assert flags, f"no accent flag for {word!r} in {result['flags']}"
    assert flags[0]["suggestions"][0] == expected
    assert result["accent_count"] >= 1


def test_correctly_accented_words_are_clean():
    for text in [
        "Jamón serrano", "Café americano", "Salmón", "Azúcar", "Limón",
        "Piñón", "Camarón", "Chicharrón", "Sinfonía", "Paraíso", "Súper",
        "Omelette francés", "Clásico", "Yucateca", "Oaxaqueño",
    ]:
        assert check_dish_name(text)["flags"] == [], text


SPANISH_MENU_WORDS = [
    "fruta", "fruto", "huerto", "huerta", "agrega", "chilaco", "chilacos",
    "tlayoyo", "tlayoyos", "tortita", "tortitas", "clara", "claras", "santa",
    "santo", "mezcalina", "jocotepec", "xalapa", "oaxaca", "puebla", "veracruz",
    "chipilo", "atlixco", "cholula", "cuetzalan", "copa", "copas", "cazuela",
    "temporada", "estrellado", "estrellados", "pochado", "pochados",
    "benedictino", "benedictinos", "ejecutivo", "ejecutiva", "infantil",
    "combinado", "combinados", "surtido", "surtida", "triple", "adicional",
    "por", "en", "al", "a", "e", "u", "sinfonía", "paraíso", "súper", "francés",
    "oveja", "clásico", "clásica", "casera", "casero", "mexicana", "mexicano",
    "poblano", "poblana", "veracruzano", "veracruzana", "yucateco", "yucateca",
    "oaxaqueño", "oaxaqueña", "norteño", "norteña", "ranchero", "ranchera",
    "divorciado", "divorciados", "ahogado", "ahogados", "campesino", "campesina",
    "granjero", "vaquero",
]


@pytest.mark.parametrize("word", SPANISH_MENU_WORDS)
def test_valid_spanish_and_regional_menu_words_are_clean(word):
    assert check_dish_name(word)["flags"] == [], word


REPORTED_CLEAN_DISH_NAMES = [
    "PLATO DE FRUTA",
    "DEL HUERTO",
    "Sinfonía de chocolate",
    "Paraíso",
    "Súper verde",
    "Omelette francés",
    "Chilacos",
    "TLAYOYOS DE CUETZALAN",
    "TORTITA DE SANTA CLARA",
    "MEZCALINA de fresa",
    "Tisana jocotepec",
    "AGREGA ARRACHERA EXTRA",
    "Melted Cheese",
    "TUNA SALAD",
    "CREAM OF POBLANO PEPPER SOUP",
    "RED PIPIAN WITH CHICKEN",
]


@pytest.mark.parametrize("name", REPORTED_CLEAN_DISH_NAMES)
def test_reported_false_positives_are_clean(name):
    assert check_dish_name(name)["flags"] == [], name


ENGLISH_DISH_NAMES = [
    "CREAM OF POBLANO PEPPER SOUP",
    "BEAN CREAM",
    "Cheese",
    "Melted Cheese",
    "Special MELTED CHEESE",
    "Skirt Steak Cheese Crust",
    "TUNA SALAD",
    "RED PIPIAN WITH CHICKEN",
    "GREEN PIPIAN WITH CHICKEN",
    "TWO-PIPIAN CHICKEN BREAST",
    "TLAYOYOS FROM CUETZALAN",
    "PIPIAN WITH CHICKEN",
    "CAFE WITH MILK",
]


@pytest.mark.parametrize("name", ENGLISH_DISH_NAMES)
def test_english_menu_titles_do_not_get_spanish_corrections(name):
    assert check_dish_name(name)["flags"] == [], name


@pytest.mark.parametrize("name", [
    "Capricho", "Campirano", "Valsequillo", "Loreto", "Aragón",
    "Sinfonía de chocolate", "Monte Cristo", "Bowl Dragon Fruit",
])
def test_house_brand_names_not_flagged(name):
    assert _typo_flags(check_dish_name(name)) == [], name


def test_extra_vocab_suppresses_typos():
    assert check_dish_name("Valsequillo especial")["typo_count"] == 0
    result = check_dish_name("Valsequillo especial", extra_vocab=["Valsequillo"])
    assert result["has_issues"] is False
    assert result["flags"] == []


@pytest.mark.parametrize("name", [
    "Chilaquiles", "chilaquilitos", "Enchiladas", "enchiladas suizas",
    "Tacos de arrachera", "rancheras", "Muffins", "Quesadillas",
    "Huevos rancheros", "pzas", "355 ml", "$125.50", "2 pzas 500 gr",
])
def test_valid_plurals_diminutives_units_and_numbers(name):
    assert _typo_flags(check_dish_name(name)) == [], name


def test_flag_offsets():
    result = check_dish_name("Queso panla con cafe")
    typo = _typo_flags(result)[0]
    assert result["text"][typo["start"]:typo["end"]] == "panla"
    accent = _accent_flags(result)[0]
    assert result["text"][accent["start"]:accent["end"]] == "cafe"


def test_clean_result_shape():
    result = check_dish_name("Enchiladas de mole")
    assert result == {
        "text": "Enchiladas de mole",
        "has_issues": False,
        "typo_count": 0,
        "accent_count": 0,
        "flags": [],
    }


def test_batch_api_shape():
    rows = [{"display_name": "Enchiladas de mole"},
            {"display_name": "Chilaqiles"},
            {"display_name": "Cafe americano"}]
    result = check_dish_batch(rows)
    assert result["ok"] is True
    assert result["total"] == 3
    assert result["flagged_count"] == 2
    assert set(result["by_index"]) == {0, 1, 2}
    assert result["by_index"][1]["typo_count"] == 1
    assert result["by_index"][2]["accent_count"] == 1


def test_batch_custom_name_key_and_extra_vocab():
    rows = [{"label": "Valsequillo"}, {"label": "Chilaqiles"}]
    result = check_dish_batch(rows, name_key="label", extra_vocab=["Valsequillo"])
    assert _typo_flags(result["by_index"][0]) == []
    assert result["by_index"][1]["typo_count"] == 1


def test_no_self_suggestions_and_mvp_culinary_vocab():
    # Core words like "Roja" must never suggest themselves (bug caught in MVP E2E).
    for clean in [
        "Enchiladas Rojas",
        "Salsa Roja",
        "Torta de Milanesa",
        "Molotes de Papa",
        "Fajitas de Arrachera",
        "Tlacoyos de Frijol",
        "Picaditas de Salsa Verde",
        "Gringa de Pastor",
        "Costra de Queso",
        "Cecina de Cholula",
        "Cuetzalan",
        "Poblana",
    ]:
        res = check_dish_name(clean)
        assert _typo_flags(res) == [], (clean, res)
        for flag in res["flags"]:
            assert all(s.lower() != flag["word"].lower() for s in flag["suggestions"]), flag

    # Real typos on MVP-style names must still be caught.
    for bad, expected_stem in [
        ("Salsa pobana", "poblana"),
        ("Tacos de arracgera", "arrachera"),
        ("CHILAQUELES VERDES", "chilaquiles"),
    ]:
        res = check_dish_name(bad)
        typos = _typo_flags(res)
        assert typos, (bad, res)
        assert _plain(typos[0]["suggestions"][0]).startswith(expected_stem), (bad, typos)


def test_mvc_catalog_flags_only_real_typos_and_speed():
    if not DB_PATH.exists():
        pytest.skip("MVC catalog not present")
    connection = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        names = [row[0] for row in connection.execute(
            "SELECT display_name FROM products")]
    finally:
        connection.close()
    assert len(names) >= 100

    rows = [{"display_name": name} for name in names]
    check_dish_batch(rows)

    start = time.perf_counter()
    result = check_dish_batch(rows)
    elapsed = time.perf_counter() - start

    assert result["ok"] is True
    assert result["total"] == len(names)
    expected_typos = {
        "enchildas", "chilaqueles", "sandwitch", "lasagana", "feticcini",
        "espaguetti", "salmona", "macciato", "jicotepec", "obeja", "sinfoniq",
        "strudell",
    }
    unexpected = [
        (name, flag)
        for name, res in zip(names, result["by_index"].values())
        for flag in _typo_flags(res)
        if _plain(flag["word"]) not in expected_typos
    ]
    assert unexpected == []
    assert elapsed < 0.05, f"batch of {len(names)} rows took {elapsed:.4f}s"


def test_initial_double_r_typo_flagged_bh001():
    """BH-001: "rrancheros" se marca; las "rr" en medio legitimas NO."""
    result = check_dish_batch([{"display_name": "Huevos rrancheros"}])
    assert result["flagged_count"] == 1
    flags = _typo_flags(result["by_index"][0])
    assert flags, result["by_index"][0]
    assert flags[0]["word"] == "rrancheros"
    assert _plain(flags[0]["suggestions"][0]) == "rancheros"

    # Mismo dedo doble en otras palabras frecuentes de carta.
    for bad, expected in [("Salsa rroja", "roja"), ("Tacos rrellenos", "rellenos")]:
        typos = _typo_flags(check_dish_name(bad))
        assert typos, (bad, check_dish_name(bad))
        assert _plain(typos[0]["suggestions"][0]) == expected, (bad, typos)

    # "rr" en medio es valida en espanol: jamas debe dar typo.
    for clean in ["Arrachera", "Arroz", "Churros", "Parrillada"]:
        assert _typo_flags(check_dish_name(clean)) == [], clean
    assert _typo_flags(check_dish_name("Chicharrón")) == []
    assert _typo_flags(check_dish_name("Huevos rancheros")) == []
