"""Regresiones reales de gramajes: capas de platillo separadas de la de precios.

Casos tomados de la auditoria de las 32 cartas (TIFF, PSB, PSD y AI):
offsets de precio que no existen en el texto del platillo, titulos con saltos
de linea/espacios repetidos y lineas de desbordamiento oculto que robaban la
porcion de otro platillo.
"""
from __future__ import annotations

from autocarta import portion_edit as pe
from autocarta.blueprint.store import BlueprintStore
from autocarta.db.repository import CatalogRepository


def _dish_tuple(product_id, token_start, token_end, title):
    return {"product_id": product_id, "token_start": token_start,
            "token_end": token_end, "matched_dish_text": title}


def _make_db(tmp_path, names):
    db_path = str(tmp_path / "catalogo.sqlite")
    repo = CatalogRepository(db_path)
    try:
        brand_id = repo.ensure_brand("MVP", "Mi Viejo Pueblito")
        variant_id = repo.ensure_variant(brand_id, "Zacatlan")
        repo.ensure_menu(variant_id, "comidas")
        ids = []
        for slug, title in names:
            row, _ = repo.get_or_create_product(
                brand_id, "comidas", "Bebidas", slug, title)
            ids.append(int(row["id"]))
        repo.conn.commit()
    finally:
        repo.close()
    return db_path, variant_id, ids


def _slot(product_id, layer_index, layer_path, dish_path, line_index,
          token_start, token_end, token, title):
    return {
        "slot_key": "k%d" % product_id, "page_name": "Pag 1",
        "layer_index": layer_index, "layer_path": layer_path,
        "layer_name": layer_path.split(" / ")[-1], "layer_visible": True,
        "is_inline": False, "line_index": line_index,
        "token_start": token_start, "token_end": token_end,
        "amount_start": token_start + 1, "amount_end": token_end,
        "prefix": "$", "original_token": token, "original_amount": token[1:],
        "suffix": "", "expected_line_context": token,
        "layer_text_sha256": "", "matched_dish_text": title,
        "dish_layer_path": dish_path, "product_id": product_id,
        "price_label": "default", "confidence": 1.0,
        "status": "confirmed", "candidates_json": [], "bbox_json": {},
    }


def test_separate_dish_layer_uses_titles_not_price_offsets():
    dish_text = ("Arroz con leche (280 ml)\rMatcha (280 ml)\r"
                 "Chai tradicional (280 ml)\r")
    slots = [
        _dish_tuple(1, 0, 3, "Arroz con leche (280 ml)"),
        _dish_tuple(2, 4, 7, "Matcha (280 ml)"),
        _dish_tuple(3, 8, 11, "Chai tradicional (280 ml)"),
    ]
    expected = {1: "Arroz con leche", 2: "Matcha", 3: "Chai tradicional"}
    for pid, title in expected.items():
        start, end = pe.slice_dish_text(dish_text, slots, pid)
        block = dish_text[start:end]
        assert start == dish_text.index(title)
        assert title in block
        assert all(other not in block
                   for other in expected.values() if other != title)
        tokens = pe.find_portion_tokens(block, base_offset=start)
        assert [tok["inner_text"] for tok in tokens] == ["280 ml"]
        assert [dish_text[tok["start"]:tok["end"]] for tok in tokens] == ["(280 ml)"]


def test_titles_normalize_crlf_and_repeated_spaces_keeping_exact_offsets():
    text = ("Pasta bolo\u00f1esa (350 g)\rSalsa de la casa\r"
            "Spaghetti   al   pesto\rAlbahaca (5 g)\r")
    slots = [
        # El manifest junta lineas con espacios; la capa real usa \r.
        _dish_tuple(1, 0, 3, "Pasta bolo\u00f1esa (350 g) Salsa de la casa"),
        _dish_tuple(2, 4, 7, "Spaghetti al pesto"),
    ]
    start, end = pe.slice_dish_text(text, slots, 1)
    assert start == 0
    assert end == text.index("Spaghetti")
    assert text[start:end].rstrip() == (
        "Pasta bolo\u00f1esa (350 g)\rSalsa de la casa")
    tokens = pe.find_portion_tokens(text[start:end], base_offset=start)
    assert [tok["inner_text"] for tok in tokens] == ["350 g"]
    assert text[tokens[0]["start"]:tokens[0]["end"]] == "(350 g)"

    start2, end2 = pe.slice_dish_text(text, slots, 2)
    assert start2 == text.index("Spaghetti")
    assert end2 == len(text)
    tokens2 = pe.find_portion_tokens(text[start2:end2], base_offset=start2)
    assert [tok["inner_text"] for tok in tokens2] == ["5 g"]
    assert text[tokens2[0]["start"]:tokens2[0]["end"]] == "(5 g)"


def test_same_line_ingredients_keep_queso_cecina_arrachera():
    text = ("Baguette de pollo\r"
            "-Pollo (60 g) -Queso (60 g) -Huevo (2 Pz) -Cecina (50 g)"
            " -Arrachera (80 g)\r"
            "Baguette de res\r-Res (90 g)\r")
    slots = [
        _dish_tuple(10, 0, 3, "Baguette de pollo"),
        _dish_tuple(11, 60, 63, "Baguette de res"),
    ]
    start, end = pe.slice_dish_text(text, slots, 10)
    block = text[start:end]
    assert "Baguette de res" not in block
    tokens = pe.find_portion_tokens(block, base_offset=start)
    assert [tok["inner_text"] for tok in tokens] == [
        "60 g", "60 g", "2 Pz", "50 g", "80 g"]


def test_inline_ingredient_title_keeps_whole_ingredient_line():
    text = "-Pollo (60 g) -Queso (60 g) -Cecina (50 g)\r"
    slots = [_dish_tuple(1, 0, 3, "-Pollo (60 g)")]
    start, end = pe.slice_dish_text(text, slots, 1)
    tokens = pe.find_portion_tokens(text[start:end], base_offset=start)
    assert [tok["inner_text"] for tok in tokens] == ["60 g", "60 g", "50 g"]


def test_separate_layer_still_fails_closed_without_title():
    text = "Arroz con leche (280 ml)\rMatcha (280 ml)"
    slots = [_dish_tuple(1, 0, 3, "Titulo inexistente")]
    assert pe.slice_dish_text(text, slots, 1) == (0, 0)


def test_list_dish_portions_ignores_hidden_price_overflow(tmp_path, monkeypatch):
    db_path, variant_id, ids = _make_db(
        tmp_path, [("chai", "Chai tradicional"),
                   ("americano-refill", "Americano refill"),
                   ("arroz", "Arroz con leche"), ("matcha", "Matcha"),
                   ("capuchino", "Capuchino clasico")])
    chai_id, refill_id, arroz_id, matcha_id, capuchino_id = ids
    dish_a = "Pag 1 / Arroz con leche (280 ml) Matcha (280 ml) Chai tradicional (280 "
    dish_b = "Pag 1 / Americano (180 ml)  Normal o descafeinado Americano refill (180"
    price_a = "Pag 1 / $90 $90 $94 $62 $88 $46 $48  $59 Caramel macchiato (30 ml) Con "
    price_b = "Pag 1 / $45  $45  $81 $81 $66 $94 $70 crema batida y caramelo.     "
    slots = [
        _slot(arroz_id, 5, price_a, dish_a, 0, 0, 3, "$90", "Arroz con leche (280 ml)"),
        _slot(matcha_id, 5, price_a, dish_a, 1, 4, 7, "$90", "Matcha (280 ml)"),
        _slot(chai_id, 5, price_a, dish_a, 2, 8, 11, "$94", "Chai tradicional (280 ml)"),
        _slot(refill_id, 12, price_b, dish_b, 2, 5, 8, "$45",
              "Americano refill (180 ml)"),
        _slot(capuchino_id, 12, price_b, dish_b, 4, 10, 13, "$81",
              "Capuchino clasico (250 ml)"),
    ]
    store = BlueprintStore(db_path)
    try:
        tid = store.save_blueprint(
            {"file_path": "hospitales.tif", "brand_id": 1, "variant_id": variant_id,
             "menu_type": "comidas", "name": "Hospitales"}, slots)
    finally:
        store.close()

    manifest = {"template": {"id": tid}, "pages": [{
        "name": "Pag 1", "slug": "pag1", "price_layers": [
            {"layer_index": 5, "layer_path": price_a, "name": "precios",
             "text": "$90\r$90\r$94\r$62\r$88\r$46\r$48\r\r$59\r"
                     "Caramel macchiato (30 ml)\rCon crema batida y caramelo.\r\r\r",
             "slots": []},
            {"layer_index": 12, "layer_path": price_b, "name": "precios",
             "text": "$45\r\r$45\r\r$81\r$81\r$66\r$94\r$70\r"
                     "crema batida y caramelo.\r\r\r",
             "slots": []},
        ]}]}
    fake_master = tmp_path / "hospitales.tif"
    fake_master.write_bytes(b"fake")
    monkeypatch.setattr(pe, "_inspect_master", lambda _path: {
        "layers": [
            {"index": 7, "path": dish_a, "text": {
                "text": "Arroz con leche (280 ml)\rMatcha (280 ml)\r"
                        "Chai tradicional (280 ml)\r"}},
            {"index": 8, "path": dish_b, "text": {
                "text": "Americano (180 ml) \rNormal o descafeinado\r"
                        "Americano refill (180 ml)\rDos tazas de cortesia.\r"
                        "Capuchino clasico (250 ml)\r"}},
        ],
        "groups": [],
    })

    def _lookup(_tid):
        return (None, manifest)

    def _source(_tid):
        return {"path": str(fake_master), "exists": True}

    chai = pe.list_dish_portions(
        db_path, _lookup, chai_id, source_path_lookup_fn=_source,
        variant_id=variant_id)
    assert [it["original_text"] for it in chai["items"]] == ["(280 ml)"]
    assert chai["items"][0]["kind"] == "principal"
    assert chai["items"][0]["live_preview_supported"] is False
    assert all("30 ml" not in it["original_text"] for it in chai["items"])

    refill = pe.list_dish_portions(
        db_path, _lookup, refill_id, source_path_lookup_fn=_source,
        variant_id=variant_id)
    assert [it["original_text"] for it in refill["items"]] == ["(180 ml)"]
    assert refill["items"][0]["kind"] == "principal"


def test_list_dish_portions_keeps_portion_found_on_price_line(tmp_path, monkeypatch):
    db_path, variant_id, ids = _make_db(tmp_path, [("americano", "Americano")])
    product_id = ids[0]
    price_path = "Pag 1 / $45 (180 ml)"
    dish_path = "Pag 1 / Americano (180 ml)  Normal o descafeinado"
    slot = _slot(product_id, 10, price_path, dish_path, 0, 0, 3, "$45",
                 "Americano (180 ml)")
    store = BlueprintStore(db_path)
    try:
        tid = store.save_blueprint(
            {"file_path": "cafes.tif", "brand_id": 1, "variant_id": variant_id,
             "menu_type": "comidas", "name": "Cafes"}, [slot])
    finally:
        store.close()
    manifest = {"template": {"id": tid}, "pages": [{
        "name": "Pag 1", "slug": "pag1", "price_layers": [{
            "layer_index": 10, "layer_path": price_path, "name": "precios",
            "text": "$45 (180 ml)\r", "slots": []}]}]}
    fake_master = tmp_path / "cafes.tif"
    fake_master.write_bytes(b"fake")
    monkeypatch.setattr(pe, "_inspect_master", lambda _path: {
        "layers": [{"index": 5, "path": dish_path,
                    "text": {"text": "Americano (180 ml)\r(999 ml)\r"}}],
        "groups": [],
    })
    result = pe.list_dish_portions(
        db_path, lambda _tid: (None, manifest), product_id,
        source_path_lookup_fn=lambda _tid: {"path": str(fake_master), "exists": True},
        variant_id=variant_id)
    assert [it["original_text"] for it in result["items"]] == ["(180 ml)"]
    assert result["items"][0]["live_preview_supported"] is True
    assert all("999 ml" not in it["original_text"] for it in result["items"])
