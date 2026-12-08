"""Revisor de Carta 2.0: spellcheck + diccionario de marca + BUG-24."""

from __future__ import annotations

import sqlite3
import unicodedata

from autocarta.bilingual_glossary import (
    INVARIANT_CULINARY_TERMS,
    _normalize_raw,
    bilingual_similarity,
    extract_bilingual_concepts,
)
from autocarta.card_audit import (
    _TYPOS,
    add_brand_dictionary_word,
    audit_catalog_vs_cards,
    audit_template_texts,
    ensure_brand_dictionary_table,
    list_brand_dictionary,
    remove_brand_dictionary_word,
)
from autocarta.db.schema import init_db


def _layer(index, path, text, visible=True):
    return {"index": index, "path": path,
            "name": path.split(" / ")[-1], "visible": visible,
            "text": {"text": text}}


def _inspect(layers):
    return {"layers": layers, "groups": []}


def _by_kind(findings, kind):
    return [f for f in findings if f["kind"] == kind]


def _typos_of(text, **kwargs):
    findings = audit_template_texts(_inspect([_layer(0, "Pag 1 / Comidas", text)]),
                                    **kwargs)
    return _by_kind(findings, "typo")


def _plain(value):
    return "".join(
        ch for ch in unicodedata.normalize("NFD", str(value).lower())
        if unicodedata.category(ch) != "Mn")


# --------------------------------------------------------------------------- #
# spellcheck integrado: typos reales fuera de la tabla de 22                  #
# --------------------------------------------------------------------------- #
def test_spellcheck_catches_typos_not_in_table():
    assert "arrachra" not in _TYPOS
    assert "capuchno" not in _TYPOS
    assert "chilaqiles" not in _TYPOS
    raw = "Arrachra a la parrilla\rCapuchno grande\rChilaqiles verdes"
    typos = _typos_of(raw)
    by_old = {f["old"]: f for f in typos}
    assert set(by_old) == {"Arrachra", "Capuchno", "Chilaqiles"}
    assert _plain(by_old["Arrachra"]["new"]).startswith("arrachera")
    assert _plain(by_old["Capuchno"]["new"]).startswith("capuchino")
    assert _plain(by_old["Chilaqiles"]["new"]).startswith("chilaquiles")
    for f in typos:
        assert f["word"] == f["old"]
        assert f["severity"] == "warning"
        assert f["auto_fixable"] is True
        assert raw[f["start"]:f["end"]] == f["old"]
        assert f["message"] == (
            f"Posible error de dedo: '{f['old']}' -> '{f['new']}'.")


def test_spellcheck_does_not_spam_valid_or_accent_only_headings():
    # Palabras validas del menu.
    assert _typos_of("Tacos de arrachera con guacamole") == []
    assert _typos_of("Enchiladas de mole") == []
    # "Jamon"/"CAFE" solo necesitan acento (severity accent en spellcheck):
    # el revisor no debe reportarlos como typo, menos en titulos en mayusculas.
    assert _typos_of("Jamon serrano") == []
    assert _typos_of("CAFE AMERICANO") == []


def test_table_and_spellcheck_do_not_duplicate_the_same_word():
    # "pobana" esta en la tabla _TYPOS y spellcheck tambien lo sugiere:
    # debe salir un solo hallazgo y con la correccion de la tabla.
    typos = _typos_of("Salsa pobana")
    assert len(typos) == 1
    assert typos[0]["old"] == "pobana"
    assert typos[0]["word"] == "pobana"
    assert typos[0]["new"] == "poblana"


def test_table_typo_carries_word_for_always_accept_action():
    typos = _typos_of("REVUELVAS de huevo")
    assert len(typos) == 1
    assert typos[0]["word"] == "REVUELVAS"
    assert typos[0]["new"] == "REVUELTAS"


def test_extra_vocab_suppresses_table_and_spellcheck_typos():
    assert _typos_of("Arrachra especial", extra_vocab=["Arrachra"]) == []
    assert _typos_of("Salsa pobana", extra_vocab=["Pobana"]) == []
    # La comparacion ignora acentos y mayusculas.
    assert _typos_of("Arrachra especial", extra_vocab=["árrachra"]) == []


# --------------------------------------------------------------------------- #
# Diccionario de marca (CRUD)                                                 #
# --------------------------------------------------------------------------- #
def test_brand_dictionary_crud_is_idempotent(tmp_path):
    db_path = str(tmp_path / "marca.sqlite")
    # Sin tabla todavia: lista vacia, sin explotar.
    assert list_brand_dictionary(db_path, 1) == []
    conn = sqlite3.connect(db_path)
    ensure_brand_dictionary_table(conn)
    ensure_brand_dictionary_table(conn)  # idempotente
    conn.close()

    first = add_brand_dictionary_word(db_path, 1, "  Capuchno  ")
    assert first == {"ok": True, "word": "Capuchno",
                     "norm_word": "capuchno", "added": True}
    again = add_brand_dictionary_word(db_path, 1, "capuchno")
    assert again["ok"] is True and again["added"] is False
    assert again["norm_word"] == "capuchno"

    accented = add_brand_dictionary_word(db_path, 1, "Árbol")
    assert accented["added"] is True
    assert accented["word"] == "Árbol"
    assert accented["norm_word"] == "arbol"

    empty = add_brand_dictionary_word(db_path, 1, "   ")
    assert empty == {"ok": False, "error": "La palabra no puede estar vacía"}

    entries = list_brand_dictionary(db_path, 1)
    assert [e["word"] for e in entries] == ["Árbol", "Capuchno"]  # por norm_word
    assert [e["norm_word"] for e in entries] == ["arbol", "capuchno"]
    for e in entries:
        assert set(e) == {"id", "word", "norm_word", "created_at"}
        assert isinstance(e["id"], int)
        assert isinstance(e["created_at"], str) and e["created_at"]

    # Otra marca tiene su propio diccionario.
    assert add_brand_dictionary_word(db_path, 2, "Capuchno")["added"] is True
    assert [e["word"] for e in list_brand_dictionary(db_path, 2)] == ["Capuchno"]

    removed = remove_brand_dictionary_word(db_path, 1, "CAPUCHNO")
    assert removed == {"ok": True, "removed": 1}
    assert remove_brand_dictionary_word(db_path, 1, "capuchno") == {
        "ok": True, "removed": 0}
    assert [e["word"] for e in list_brand_dictionary(db_path, 1)] == ["Árbol"]
    assert [e["word"] for e in list_brand_dictionary(db_path, 2)] == ["Capuchno"]


def _build_catalog_db(db_path):
    conn = sqlite3.connect(db_path)
    init_db(conn)
    conn.execute(
        "INSERT INTO brands(id,code,name,created_at) "
        "VALUES(1,'MVC','MVC','t')")
    conn.execute(
        "INSERT INTO variants(id,brand_id,code,name) "
        "VALUES(1,1,'Puebla','Puebla')")
    conn.execute(
        "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
        "display_name,is_active,created_at,updated_at) "
        "VALUES(1,1,'comidas','Sopas','Sopa de tortilla',"
        "'Sopa de tortilla',1,'t','t')")
    conn.execute(
        "INSERT INTO product_prices(product_id,variant_id,price_label,"
        "current_price,final_price,updated_at) "
        "VALUES(1,1,'default','90','90','t')")
    conn.execute(
        "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,"
        "created_at) VALUES(10,1,1,'comidas','Comidas','t')")
    conn.commit()
    conn.close()


def test_brand_dictionary_suppresses_typos_in_catalog_audit(tmp_path):
    db_path = str(tmp_path / "catalogo.sqlite")
    _build_catalog_db(db_path)
    inspect = _inspect([
        _layer(0, "Pag 1 / Comidas", "Arrachra a la parrilla")])

    def _arrachra_typos(report):
        return [t for t in report["text_issues"]
                if t["kind"] == "typo" and t.get("word") == "Arrachra"]

    before = audit_catalog_vs_cards(
        db_path, brand_id=1, variant_id=1, inspect_by_template={10: inspect})
    assert before["dictionary_words"] == []
    assert len(_arrachra_typos(before)) == 1

    add_brand_dictionary_word(db_path, 1, "Arrachra")
    after = audit_catalog_vs_cards(
        db_path, brand_id=1, variant_id=1, inspect_by_template={10: inspect})
    assert after["dictionary_words"] == ["Arrachra"]
    assert _arrachra_typos(after) == []

    remove_brand_dictionary_word(db_path, 1, "Arrachra")
    restored = audit_catalog_vs_cards(
        db_path, brand_id=1, variant_id=1, inspect_by_template={10: inspect})
    assert restored["dictionary_words"] == []
    assert len(_arrachra_typos(restored)) == 1


# --------------------------------------------------------------------------- #
# BUG-24                                                                      #
# --------------------------------------------------------------------------- #
def test_bug24_wifi_units_are_not_flagged_but_grams_are():
    raw = ("Wi-Fi 5G gratis\rRed 4G movil\rCarne 250g\rPollo 250G\r"
           "Salsa 350ml\rSal 5g")
    findings = audit_template_texts(_inspect([_layer(0, "Pag 1 / Comidas", raw)]))
    units = [(f["old"], f["new"]) for f in _by_kind(findings, "unit_glued")]
    assert units == [("250g", "250 g"), ("250G", "250 G"),
                     ("350ml", "350 ml"), ("5g", "5 g")]


def test_bug24_double_space_before_price_is_still_flagged():
    raw = ("Pollo  asado $120\r"
           "Pollo asado    $120\r"
           "Pollo asado  $120\r"
           "Sopa de la casa  con ajo")
    findings = audit_template_texts(_inspect([_layer(0, "Pag 1 / Comidas", raw)]))
    doubles = _by_kind(findings, "double_space")
    # Solo el doble espacio accidental: el de 4 espacios es alineacion de
    # columna y el de 2 espacios pegados al "$" tambien es alineacion.
    assert len(doubles) == 2
    assert all(f["old"] == "  " and f["new"] == " " for f in doubles)
    for f in doubles:
        assert raw[f["start"]:f["end"]] == "  "


def test_bug24_bilingual_invariant_terms_are_normalized():
    assert "pina colada" in INVARIANT_CULINARY_TERMS
    assert "hot cake" in INVARIANT_CULINARY_TERMS
    assert "piña colada" not in INVARIANT_CULINARY_TERMS
    assert "Hot cake" not in INVARIANT_CULINARY_TERMS
    # Todos los terminos invariantes ya vienen normalizados (minusculas,
    # sin acentos), igual que las consultas que los comparan.
    assert all(_normalize_raw(term) == term
               for term in INVARIANT_CULINARY_TERMS)

    concepts, _unmapped, invariants = extract_bilingual_concepts("PIÑA COLADA")
    assert "concept_pina_colada" in concepts
    assert "concept_pina_colada" in invariants

    concepts, _unmapped, invariants = extract_bilingual_concepts("hot cake")
    assert "concept_hot_cake" in concepts
    assert "concept_hot_cake" in invariants

    concepts, _unmapped, invariants = extract_bilingual_concepts("Hot cakes")
    assert "concept_pancake" in concepts
    assert "concept_pancake" in invariants

    assert bilingual_similarity("Piña Colada", "pina colada") == 1.0
    assert bilingual_similarity("hot cake", "Hot Cake") == 1.0
    assert bilingual_similarity("Hot cakes", "Pancakes") >= 0.8
