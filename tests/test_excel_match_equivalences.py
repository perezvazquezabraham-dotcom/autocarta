"""Equivalencias Excel <-> Carta: typos y prefijos de categoria (0% IA).

Cubre los casos reales detectados por el Laboratorio Juez Visual y las
trampas de falsos positivos que deben seguir sin emparejarse.
"""

from __future__ import annotations

import pytest

from autocarta.blueprint.matcher import (
    name_similarity,
    normalize_name,
    section_prefix_score,
)
from autocarta.card_audit import _similarity

# (nombre corto en la carta, nombre completo en el Excel)
POSITIVES = [
    ("Suizas (3 pzas.)", "ENCHILDAS SUIZAS"),
    ("Suizas (3 pzas.)", "Enchiladas suizas"),
    ("Atlixqueñas (6 pzas.)", "ENCHILADAS ATLIXQUEÑAS"),
    ("Empapelado (150 g)", "PESCADO EMPAPELADO"),
    ("Irlandés", "CAFÉ IRLANDES"),
    ("Desayuno veracruzano", "Veracruzano"),
    ("Chilaquiles petroleros", "Petroleros"),
]

# (carta, Excel, limite maximo permitido)
NEGATIVES = [
    ("Sinfonía de chocolate", "Sopa de choclo", 0.70),
    ("Flan", "Lasagana", 0.60),
    ("Frijol", "Sol", 0.60),
    ("Roja", "Grande", 0.60),
    ("Pastel de queso fresa", "Tabla de quesos", 0.70),
    ("Chilaquiles tradicionales", "Chocolate tradicional", 0.75),
]

# (error de dedo, forma canonica)
TYPOS = [
    ("enchildas", "enchiladas"),
    ("lasagana", "lasagna"),
    ("sandwitch", "sandwich"),
    ("cordon blue", "cordon bleu"),
    ("peroleros", "petroleros"),
    ("espaguetti", "espagueti"),
    ("macciato", "macchiato"),
    ("capuccino", "capuchino"),
    ("cappuccino", "capuchino"),
]


def _matcher_sim(card: str, product: str) -> float:
    return name_similarity(normalize_name(card), normalize_name(product))


def _audit_sim(card: str, product: str) -> float:
    return _similarity(card, normalize_name(product))


@pytest.mark.parametrize("card,product", POSITIVES)
def test_positive_equivalences_in_matcher(card, product):
    assert _matcher_sim(card, product) >= 0.82


@pytest.mark.parametrize("card,product", POSITIVES)
def test_positive_equivalences_in_card_audit(card, product):
    assert _audit_sim(card, product) >= 0.82


@pytest.mark.parametrize("card,product,limit", NEGATIVES)
def test_negative_guards_in_matcher(card, product, limit):
    assert _matcher_sim(card, product) < limit


@pytest.mark.parametrize("card,product,limit", NEGATIVES)
def test_negative_guards_in_card_audit(card, product, limit):
    assert _audit_sim(card, product) < limit


@pytest.mark.parametrize("typo,canonical", TYPOS)
def test_typo_is_equivalent_to_canonical_in_matcher(typo, canonical):
    assert _matcher_sim(typo, canonical) >= 0.99


@pytest.mark.parametrize("typo,canonical", TYPOS)
def test_typo_is_equivalent_to_canonical_in_card_audit(typo, canonical):
    assert _audit_sim(typo, canonical) >= 0.99


def test_capuccino_spellings_share_one_canonical_form():
    assert _matcher_sim("Capuccino", "Capuchino") == 1.0
    assert _matcher_sim("Cappuccino", "Capuchino") == 1.0
    assert _audit_sim("Capuccino", "Capuchino") == 1.0
    assert _audit_sim("Cappuccino", "Capuchino") == 1.0


def test_generic_core_never_earns_prefix_boost():
    assert _matcher_sim("Salsa roja", "Roja") < 0.82
    assert _audit_sim("Salsa roja", "Roja") < 0.82


def test_normalize_name_still_keeps_raw_typo_for_reports():
    assert normalize_name("LASAGANA") == "lasagana"


def test_section_prefix_requires_exact_sectioned_name():
    assert section_prefix_score(
        "petroleros", "chilaquiles petroleros", "chilaquiles") == 1.0
    assert section_prefix_score(
        "petroleros", "chilaquiles petroleros", "comidas") == 0.0
    assert section_prefix_score(
        "cafe", "bebida cafe", "bebidas") == 1.0
