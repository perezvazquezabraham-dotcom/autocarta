"""Propiedades deterministas de precios, hoja, desbordes, gramaje y Excel.

No usa Hypothesis: cada propiedad tiene una semilla fija y reproduce el caso
completo en el mensaje de cada assert.
"""

from __future__ import annotations

import json
import random
import sqlite3
import string
from decimal import Decimal

from autocarta import onboarding, portion_edit
from autocarta.blueprint.store import BlueprintStore
from autocarta.db.repository import CatalogRepository
from autocarta.overflow_check import detect_catalog_overflows, measure_text_width_ratio
from autocarta.pricing import RULES, round_price
from autocarta.spreadsheet import evaluate_formula
from autocarta.webview_bridge import AutoCartaBridge, _page_sort_key

SEED_PERCENT = 1201
SEED_ROUNDING = 1202
SEED_OVERFLOW = 1203
SEED_PAGES = 1204
SEED_PORTIONS = 1205
SEED_EXCEL = 1206


def _case(seed: int, **values) -> str:
    return f"seed={seed}, input={values!r}"


def _make_bridge(tmp_path, brand_code: str, base_price: int = 100):
    root = tmp_path / "ws"
    db_path = root / "data" / "autocarta.sqlite"
    db_path.parent.mkdir(parents=True)
    repo = CatalogRepository(str(db_path))
    try:
        brand_id = repo.ensure_brand(brand_code, brand_code)
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        product, _ = repo.get_or_create_product(
            brand_id, "comidas", "", f"producto {brand_code}", f"Producto {brand_code}"
        )
        price_id = repo.insert_price(
            product["id"], variant_id, "default", active=1,
            current_price=str(base_price), final_price=str(base_price),
        )
        repo.conn.commit()
    finally:
        repo.close()
    bridge = AutoCartaBridge(
        workspace_dir=str(root), db_path=str(db_path),
        compiled_root=str(root / "compiled"), exports_root=str(root / "exports"),
    )
    # La app real mantiene esta conexión; pytest la abre por llamada solo para
    # poder borrar temporales en Windows. Aquí la cerramos explícitamente.
    bridge._hot_connections = True
    return db_path, price_id, bridge


def _final_price(conn: sqlite3.Connection, price_id: int) -> Decimal:
    row = conn.execute(
        "SELECT final_price FROM product_prices WHERE id=?", (price_id,)
    ).fetchone()
    assert row is not None, f"precio inexistente: {price_id}"
    return Decimal(row[0])


def _apply_percent(bridge, price_id, percent, seed, case_index, base, sequence):
    formula = f"{percent:+d}%"
    result = bridge.bulk_edit_cells([price_id], formula, "none", from_base=True)
    assert result.get("ok") is True and not result.get("errors"), _case(
        seed, case=case_index, base=str(base), sequence=sequence,
        formula=formula, from_base=True, result=result,
    )
    return result


def test_percentages_from_base_do_not_stack_and_zero_restores(tmp_path):
    seed = SEED_PERCENT
    rng = random.Random(seed)
    db_path, price_id, bridge = _make_bridge(tmp_path, "BASE")
    conn = sqlite3.connect(str(db_path))
    try:
        for case_index in range(100):
            base = Decimal(rng.randint(1, 9999))
            p1, p2, p3 = (rng.randint(-50, 150) for _ in range(3))
            sequence = (p1, p2, p3)
            conn.execute(
                "UPDATE product_prices SET current_price=?, final_price=? WHERE id=?",
                (str(base), str(base), price_id),
            )
            conn.commit()

            _apply_percent(bridge, price_id, p1, seed, case_index, base, sequence)
            expected_p1 = base * (Decimal(1) + Decimal(p1) / Decimal(100))
            actual_p1 = _final_price(conn, price_id)
            assert actual_p1 == expected_p1, _case(
                seed, case=case_index, base=str(base), sequence=sequence,
                step=p1, actual=str(actual_p1), expected=str(expected_p1),
            )

            _apply_percent(bridge, price_id, p2, seed, case_index, base, sequence)
            expected_p2 = base * (Decimal(1) + Decimal(p2) / Decimal(100))
            actual_p2 = _final_price(conn, price_id)
            assert actual_p2 == expected_p2, _case(
                seed, case=case_index, base=str(base), sequence=sequence,
                step=p2, actual=str(actual_p2), expected=str(expected_p2),
            )

            _apply_percent(bridge, price_id, p3, seed, case_index, base, sequence)
            expected_p3 = base * (Decimal(1) + Decimal(p3) / Decimal(100))
            actual_p3 = _final_price(conn, price_id)
            assert actual_p3 == expected_p3, _case(
                seed, case=case_index, base=str(base), sequence=sequence,
                step=p3, actual=str(actual_p3), expected=str(expected_p3),
            )

            _apply_percent(bridge, price_id, 0, seed, case_index, base, sequence)
            current = Decimal(conn.execute(
                "SELECT current_price FROM product_prices WHERE id=?", (price_id,)
            ).fetchone()[0])
            restored = _final_price(conn, price_id)
            assert current == base and restored == current, _case(
                seed, case=case_index, base=str(base), sequence=sequence,
                formula="+0%", current=str(current), restored=str(restored),
            )
    finally:
        conn.close()
        bridge.close()


def test_rounding_and_formula_invariants(tmp_path):
    seed = SEED_ROUNDING
    rng = random.Random(seed)
    _db_path, _price_id, bridge = _make_bridge(tmp_path, "ROUND")
    garbage = (
        "", "abc123xyz", "=1/0", "=B999999*", "=@@@", "=SUM(abc)",
        "=REDONDEAR(no_es_numero)", "=1e999", "=B0*2",
    )

    for case_index in range(200):
        price = Decimal(rng.randint(1, 999999)) / Decimal(100)
        requested_rule = rng.choice((*RULES, "integer"))
        # El alias público ``integer`` se normaliza a ``nearest`` en el bridge.
        rule = "nearest" if requested_rule == "integer" else requested_rule
        rounded = round_price(price, rule)
        rounded_twice = round_price(rounded, rule)
        higher = price + Decimal(rng.randint(0, 500)) / Decimal(100)
        rounded_higher = round_price(higher, rule)

        assert rounded_twice == rounded, _case(
            seed, case=case_index, price=str(price), rule=requested_rule,
            rounded=str(rounded), rounded_twice=str(rounded_twice),
        )
        assert rounded_higher >= rounded, _case(
            seed, case=case_index, price=str(price), higher=str(higher),
            rule=requested_rule, rounded=str(rounded),
            rounded_higher=str(rounded_higher),
        )
        assert rounded >= 0, _case(
            seed, case=case_index, price=str(price), rule=requested_rule,
            rounded=str(rounded),
        )

        preview = bridge.preview_formula_live(str(price), str(price), rule=rule)
        assert preview.get("ok") is True and Decimal(preview["value"]) == rounded, _case(
            seed, case=case_index, price=str(price), rule=requested_rule,
            preview=preview, expected=str(rounded),
        )

        expr = rng.choice(garbage)
        if expr == "":
            expr = "".join(rng.choices(string.ascii_letters, k=rng.randint(1, 12)))
        try:
            formula_result = evaluate_formula(
                expr, {"current_price": price}, rounding_rule=rule
            )
            bad_preview = bridge.preview_formula_live(expr, str(price), rule=rule)
        except Exception as exc:
            assert False, _case(
                seed, case=case_index, price=str(price), rule=requested_rule,
                formula=expr, unhandled=repr(exc),
            )
        assert formula_result.get("ok") is False, _case(
            seed, case=case_index, price=str(price), rule=requested_rule,
            formula=expr, result=formula_result,
        )
        assert bad_preview.get("ok") is False, _case(
            seed, case=case_index, price=str(price), rule=requested_rule,
            formula=expr, result=bad_preview,
        )

    # Cubre el alias ``integer`` por la ruta pública que lo acepta.
    alias_input = {
        "brand_code": "ROUND", "new_name": "Entero",
        "source_category_code": "General", "pct_adjust": 12.34,
        "rounding_rule": "integer",
    }
    created = bridge.create_variant_from_existing(**alias_input)
    assert created.get("ok") is True, _case(seed, input=alias_input, result=created)
    conn = sqlite3.connect(str(_db_path))
    try:
        row = conn.execute(
            "SELECT pp.final_price FROM product_prices pp "
            "JOIN variants v ON v.id=pp.variant_id WHERE v.code='Entero'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, _case(seed, input=alias_input, result=created)
    expected_alias = round_price(
        Decimal("100") * (Decimal(1) + Decimal("12.34") / Decimal(100)),
        "nearest",
    )
    assert Decimal(row[0]) == expected_alias, _case(
        seed, input=alias_input, actual=row[0], expected=str(expected_alias),
    )
    bridge.close()


def _make_overflow_project(tmp_path, seed):
    rng = random.Random(seed)
    root = tmp_path / "ws"
    db_path = root / "data" / "autocarta.sqlite"
    db_path.parent.mkdir(parents=True)
    compiled_root = root / "compiled"
    package_dir = compiled_root / "prop"
    package_dir.mkdir(parents=True)
    repo = CatalogRepository(str(db_path))
    cases = []
    slots = []
    layers = []
    try:
        brand_id = repo.ensure_brand("OVERFLOW", "Overflow")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        for index in range(100):
            base = rng.randint(1, 999)
            font_size = round(rng.uniform(8.0, 36.0), 2)
            old_px = measure_text_width_ratio(
                f"${base}", f"${base}", font_name=None, font_size=font_size
            )["old_px"]
            jitter = rng.choice((1.0, 2.0))
            box_w = max(0.25, old_px - jitter)
            grown = base * 1000 + rng.randint(0, 999)
            display_name = f"Plato {index}"
            product, _ = repo.get_or_create_product(
                brand_id, "comidas", "", f"plato {index}", display_name
            )
            price_id = repo.insert_price(
                product["id"], variant_id, "default", active=1,
                current_price=str(base), final_price=str(base),
            )
            bbox = {"left": 0.0, "top": 0.0, "right": box_w, "bottom": 100.0}
            layer_path = f"Pag 1 / Precios {index}"
            slots.append({
                "slot_key": f"slot-{index}", "page_name": "Pag 1",
                "layer_index": index, "layer_path": layer_path,
                "layer_name": f"Precios {index}", "layer_visible": True,
                "is_inline": True, "line_index": 0, "token_start": 0,
                "token_end": len(str(base)) + 1, "amount_start": 1,
                "amount_end": len(str(base)) + 1, "prefix": "$",
                "original_token": f"${base}", "original_amount": str(base),
                "suffix": "", "expected_line_context": display_name,
                "layer_text_sha256": "", "matched_dish_text": display_name,
                "dish_layer_path": "", "product_id": product["id"],
                "price_label": "default", "confidence": 1.0,
                "status": "confirmed", "candidates_json": [],
                "bbox_json": bbox,
            })
            layers.append({
                "layer_index": index, "layer_path": layer_path,
                "bbox": bbox, "transform": [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
                "style_runs": [{
                    "start": 0, "end": len(str(base)) + 1,
                    "font_name": None, "font_size": font_size,
                }],
            })
            cases.append({
                "case": index, "base": base, "grown": grown,
                "font_size": font_size, "jitter": jitter,
                "rendered_width": old_px, "bbox_width": box_w,
                "product_price_id": price_id,
            })
        repo.conn.commit()
    finally:
        repo.close()

    store = BlueprintStore(str(db_path))
    try:
        template_id = store.save_blueprint({
            "file_path": "prop.psd", "brand_id": brand_id,
            "variant_id": variant_id, "menu_type": "comidas", "name": "Prop",
        }, slots)
    finally:
        store.close()
    manifest = {
        "manifest_version": 1,
        "template": {
            "id": template_id, "name": "prop.psd", "source_name": "prop.psd",
        },
        "pages": [{"name": "Pag 1", "slug": "pag1", "price_layers": layers}],
    }
    (package_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return db_path, compiled_root, template_id, cases


def test_unchanged_tight_prices_do_not_overflow_but_growth_does(tmp_path):
    seed = SEED_OVERFLOW
    db_path, compiled_root, template_id, cases = _make_overflow_project(tmp_path, seed)

    unchanged = detect_catalog_overflows(
        str(db_path), "OVERFLOW", "General", menu_type="comidas",
        template_ids=[template_id], compiled_root=str(compiled_root),
    )
    assert unchanged.get("ok") is True, _case(seed, result=unchanged)
    assert unchanged["total_checked"] == len(cases), _case(
        seed, expected=len(cases), result=unchanged,
    )
    for item in cases:
        entry = unchanged["by_product_price_id"].get(item["product_price_id"])
        assert entry is None, _case(seed, counterexample=item, result=entry)
    assert unchanged["overflow_count"] == 0, _case(
        seed, counterexamples=cases, result=unchanged["items"],
    )

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executemany(
            "UPDATE product_prices SET final_price=? WHERE id=?",
            [(str(item["grown"]), item["product_price_id"]) for item in cases],
        )
        conn.commit()
    finally:
        conn.close()

    grown = detect_catalog_overflows(
        str(db_path), "OVERFLOW", "General", menu_type="comidas",
        template_ids=[template_id], compiled_root=str(compiled_root),
    )
    assert grown.get("ok") is True, _case(seed, result=grown)
    for item in cases:
        entry = grown["by_product_price_id"].get(item["product_price_id"])
        assert entry is not None, _case(seed, counterexample=item, result=grown)
        assert entry.get("kind") == "price" and entry.get("blocking") is True, _case(
            seed, counterexample=item, result=entry,
        )
    missing = [
        item["product_price_id"] for item in cases
        if item["product_price_id"] not in grown["by_product_price_id"]
    ]
    assert grown["overflow_count"] == len(cases), _case(
        seed, expected=len(cases), missing=missing, result=grown["items"],
    )


def test_page_names_sort_numerically(tmp_path):
    seed = SEED_PAGES
    rng = random.Random(seed)
    aliases = {
        1: ("Pag 1", "Página 1", "Pág. 1"),
        2: ("Pag 2", "Página 2"),
        3: ("Página 3", "Pág. 3"),
        10: ("Pag 10", "Pág. 10"),
        11: ("Pág. 11", "Pag 11"),
        12: ("Pag 12", "Página 12"),
    }
    expected = [1, 2, 3, 10, 11, 12]
    for case_index in range(100):
        pages = [
            {"name": rng.choice(aliases[number]), "slug": f"pag{number}"}
            for number in expected
        ]
        rng.shuffle(pages)
        ordered = sorted(pages, key=_page_sort_key)
        numbers = [
            next(number for number, names in aliases.items() if page["name"] in names)
            for page in ordered
        ]
        assert numbers == expected, _case(
            seed, case=case_index,
            permutation=[page["name"] for page in pages],
            ordered=[page["name"] for page in ordered], numbers=numbers,
        )


def test_portion_parser_edit_roundtrip(tmp_path):
    seed = SEED_PORTIONS
    rng = random.Random(seed)
    root = tmp_path / "ws"
    db_path = root / "data" / "autocarta.sqlite"
    db_path.parent.mkdir(parents=True)
    repo = CatalogRepository(str(db_path))
    try:
        brand_id = repo.ensure_brand("PORTION", "Portion")
        repo.ensure_variant(brand_id, "General", "General")
        product, _ = repo.get_or_create_product(
            brand_id, "comidas", "", "producto porcion", "Producto porcion"
        )
        product_id = int(product["id"])
        repo.conn.commit()
    finally:
        repo.close()
    conn = sqlite3.connect(str(db_path))

    adjectives = ("Casero", "Cremoso", "Picante", "Fresco", "Tradicional", "Especial")
    dishes = ("Pollo", "Sopa", "Ensalada", "Pasta", "Pescado", "Jugo")
    portions = ("180 g", "350 ml", "1 pza.", "2 L")
    replacements = ("220 g", "450 ml", "2 pzas.", "3 L")
    ingredients = ("pollo (20 g)", "queso (30 g)", "salsa (15 ml)", "cebolla (10 g)")

    for case_index in range(150):
        dish = f"{rng.choice(adjectives)} {rng.choice(dishes)}"
        original_inner = rng.choice(portions)
        new_inner = rng.choice(replacements)
        open_delim, close_delim = rng.choice((("(", ")"), ("[", "]")))
        lines = [f"{dish} {open_delim}{original_inner}{close_delim}"]
        for _ in range(rng.randint(0, 2)):
            lines.append(", ".join(rng.sample(ingredients, k=2)))
        nested_kind = case_index % 3
        if nested_kind == 0:
            lines.append("Presentación especial (roja (10 g))")
        elif nested_kind == 1:
            lines.append("Para compartir (2 pax - 80 g)")
        else:
            lines.append("Detalle [suave (5 ml)]")
        text = "\r".join(lines)
        tokens = portion_edit.find_portion_tokens(text)
        assert tokens, _case(seed, case=case_index, text=text)
        spans = [(token["start"], token["end"]) for token in tokens]
        assert len(spans) == len(set(spans)), _case(
            seed, case=case_index, text=text, tokens=tokens,
        )
        assert all(text[start:end] == token["full_text"]
                   for token, (start, end) in zip(tokens, spans)), _case(
            seed, case=case_index, text=text, tokens=tokens,
        )
        principal = next(
            (token for token in tokens if token["kind"] == "principal"), None
        )
        assert principal is not None, _case(
            seed, case=case_index, text=text, tokens=tokens,
        )

        new_value = (
            f"{open_delim}{new_inner}{close_delim}" if case_index % 2 else new_inner
        )
        payload = {
            "template_id": 1, "product_id": product_id, "page_name": "Pag 1",
            "layer_index": 8, "layer_path": "Pag 1 / Platos",
            "token_start": principal["start"], "token_end": principal["end"],
            "original_text": principal["full_text"], "new_value": new_value,
            "open_delim": principal["open_delim"],
            "close_delim": principal["close_delim"],
            "kind": principal["kind"], "context": principal["context"],
        }
        expected_text = f"{open_delim}{new_inner}{close_delim}"
        current_text = portion_edit.format_replacement(
            principal["full_text"], principal["open_delim"],
            principal["close_delim"], new_value,
        )
        assert current_text == expected_text, _case(
            seed, case=case_index, text=text, payload=payload,
            actual=current_text, expected=expected_text,
        )
        assert not current_text.startswith(("((", "[[")), _case(
            seed, case=case_index, text=text, payload=payload, current_text=current_text,
        )
        assert current_text.count(new_inner) == 1, _case(
            seed, case=case_index, text=text, payload=payload, current_text=current_text,
        )

        # Los 150 casos validan texto; 75 guardan además el cambio en SQLite.
        if case_index % 2 == 0:
            saved = portion_edit.save_portion_edit(str(db_path), payload)
            assert saved.get("ok") is True, _case(
                seed, case=case_index, text=text, payload=payload, result=saved,
            )
            assert saved["current_text"] == current_text, _case(
                seed, case=case_index, text=text, payload=payload,
                actual=saved["current_text"], expected=current_text,
            )

        start, end = principal["start"], principal["end"]
        updated = text[:start] + current_text + text[end:]
        assert updated[:start] == text[:start], _case(
            seed, case=case_index, text=text, updated=updated, payload=payload,
        )
        assert updated[start + len(current_text):] == text[end:], _case(
            seed, case=case_index, text=text, updated=updated, payload=payload,
        )
        updated_tokens = portion_edit.find_portion_tokens(updated)
        assert len(updated_tokens) == len(tokens), _case(
            seed, case=case_index, text=text, updated=updated,
            original_tokens=tokens, updated_tokens=updated_tokens,
        )
        assert sum(token["full_text"] == current_text
                   for token in updated_tokens) == 1, _case(
            seed, case=case_index, text=text, updated=updated,
            current_text=current_text, tokens=updated_tokens,
        )

        if case_index % 10 == 0:
            fixes = portion_edit.load_portion_text_fixes(str(db_path), 1)
            assert len(fixes) == 1, _case(
                seed, case=case_index, text=text, payload=payload, fixes=fixes,
            )
            fix = fixes[0]
            assert fix["old"] == principal["full_text"] and fix["new"] == current_text, _case(
                seed, case=case_index, text=text, payload=payload, fix=fix,
            )
            applied = text[:fix["start"]] + fix["new"] + text[fix["end"]:]
            assert applied == updated, _case(
                seed, case=case_index, text=text, updated=updated, applied=applied,
            )

        restored_current = portion_edit.format_replacement(
            principal["full_text"], principal["open_delim"],
            principal["close_delim"], principal["inner_text"],
        )
        restored_text = text[:start] + restored_current + text[end:]
        assert restored_text == text, _case(
            seed, case=case_index, text=text, restored_text=restored_text,
        )
        assert len(portion_edit.find_portion_tokens(restored_text)) == len(tokens), _case(
            seed, case=case_index, text=text, restored_text=restored_text,
        )

        if case_index % 2 == 0:
            if case_index % 10 == 0:
                restored = portion_edit.save_portion_edit(
                    str(db_path), {**payload, "new_value": principal["inner_text"]}
                )
                assert restored.get("ok") is True and restored.get("deleted") is True, _case(
                    seed, case=case_index, text=text, payload=payload, result=restored,
                )
                assert restored["edited_count"] == 0, _case(
                    seed, case=case_index, text=text, payload=payload, result=restored,
                )
                assert restored["current_text"] == principal["full_text"], _case(
                    seed, case=case_index, text=text, payload=payload, result=restored,
                )
                assert restored["portion"] == principal["inner_text"], _case(
                    seed, case=case_index, text=text, payload=payload, result=restored,
                )
                assert portion_edit.load_portion_text_fixes(str(db_path), 1) == [], _case(
                    seed, case=case_index, text=text, payload=payload, result=restored,
                )
            else:
                conn.execute(
                    "DELETE FROM portion_edits WHERE template_id=1 AND layer_index=8 "
                    "AND token_start=? AND token_end=?",
                    (principal["start"], principal["end"]),
                )
                conn.execute(
                    "UPDATE products SET portion=? WHERE id=?",
                    (principal["inner_text"], product_id),
                )
                conn.commit()
                remaining = conn.execute(
                    "SELECT COUNT(*) FROM portion_edits"
                ).fetchone()[0]
                assert remaining == 0, _case(
                    seed, case=case_index, text=text, payload=payload, remaining=remaining,
                )
    conn.close()


def test_excel_formula_payloads_are_neutralized(tmp_path):
    seed = SEED_EXCEL
    rng = random.Random(seed)
    prefixes = ("=", "+", "-", "@", "\t", "\r")
    payload_chars = string.ascii_letters + string.digits + "+-=@()[]{}!$%& "
    for case_index in range(100):
        prefix = prefixes[case_index % len(prefixes)]
        value = prefix + "".join(
            rng.choices(payload_chars, k=rng.randint(1, 30))
        )
        if case_index % 4 == 0:
            value = " " * rng.randint(1, 3) + value
        escaped = onboarding.escape_excel_cell_text(value)
        assert escaped == "'" + value, _case(
            seed, case=case_index, input=value, escaped=escaped,
        )
        assert escaped.startswith("'") and escaped[1:] == value, _case(
            seed, case=case_index, input=value, escaped=escaped,
        )

    for case_index in range(20):
        value = rng.choice(("Texto normal ", "Producto ", "Descripción ")) + "".join(
            rng.choices(string.ascii_letters + string.digits + " .", k=rng.randint(1, 30))
        )
        escaped = onboarding.escape_excel_cell_text(value)
        assert escaped == value, _case(
            seed, normal_case=case_index, input=value, escaped=escaped,
        )
