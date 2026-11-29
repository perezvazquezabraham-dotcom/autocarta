"""Propiedades deterministas de unificación, ortografía y onboarding.

No usa Hypothesis: cada caso tiene una semilla propia y un input reproducible.
Los 400 casos se ejecutan aunque alguno falle; el assert final reúne los
contraejemplos con semilla e input completos.
"""
from __future__ import annotations

from decimal import Decimal
import json
import random
import re
import sqlite3

from autocarta import onboarding
from autocarta.db.schema import init_db
from autocarta.db.unify_variants import (
    apply_variant_unifications,
    suggest_variant_unifications,
)
from autocarta.spellcheck import check_dish_batch

NOW = "2026-11-29T00:00:00+00:00"
UNIFY_SEED = 510_000
GLOSSARY_SEED = 520_000
MULTIWORD_SEED = 530_000
COGNATE_SEED = 540_000
TYPO_SEED = 550_000
ONBOARDING_SEED = 560_000

CULINARY_PAIRS = (
    ("POBLANO CHALUPAS", "CHALUPAS POBLANAS", "5 pz"),
    ("TLAYOYOS FROM CUETZALAN", "TLAYOYOS DE CUETZALAN", "5 pz"),
    ("SPAGHETTI XEX", "ESPAGUETI XEX", "5 pz"),
    ("POBLANO PEPPER SOUP", "SOPA DE CHILE POBLANO", "250 ml"),
    ("COFFEE WITH MILK", "CAFÉ CON LECHE", "355 ml"),
    ("ORANGE JUICE", "JUGO DE NARANJA", "355 ml"),
    ("MANGO JUICE", "JUGO DE MANGO", "355 ml"),
    ("BEAN CREAM", "CREMA DE FRIJOL", "180 ml"),
)


def _context(seed: int, case: dict, detail: str) -> str:
    return f"seed={seed}; input={case!r}; {detail}"


def _run_case(check, seed: int, case: dict, *args) -> list[str]:
    try:
        return check(*args, seed, case)
    except Exception as exc:
        return [_context(seed, case, f"unexpected {type(exc).__name__}: {exc}")]


def _assert_no_counterexamples(failures: list[str]) -> None:
    assert not failures, (
        "Deterministic property counterexamples:\n"
        + "\n".join(failures[:6])
        + f"\nTotal failed checks: {len(failures)}"
    )


def _grid(count: int) -> list[tuple[float, float]]:
    return [(100.0 + (index % 2) * 400.0, 100.0 + (index // 2) * 120.0)
            for index in range(count)]


def _product_row(product_id: int, name: str, page: int, price: str,
                 portion: str, label: str, secondary_price: str | None = None) -> dict:
    row = {
        "id": product_id, "name": name, "page": f"Pag {page}", "price": price,
        "portion": portion, "price_label": label,
    }
    if secondary_price is not None:
        row["secondary_price"] = secondary_price
    return row


def _place_rows(rng: random.Random, source: list[dict], target: list[dict],
                page_count: int) -> None:
    for page in range(1, page_count + 1):
        for rows in (source, target):
            page_rows = [row for row in rows if row["page"] == f"Pag {page}"]
            positions = _grid(len(page_rows))
            rng.shuffle(positions)
            for row, (x, y) in zip(page_rows, positions):
                row["x"], row["y"] = x, y


def _unify_case(seed: int, index: int) -> dict:
    rng = random.Random(seed)
    page_count = rng.randint(1, 4)
    common_count = rng.randint(1, 4)
    source_extra_count = rng.randint(0, 2)
    target_extra_count = rng.randint(0, 2)
    selected = rng.sample(CULINARY_PAIRS, common_count)
    source, target, expected = [], [], {}
    for pair_index, (english, spanish, portion) in enumerate(selected):
        page = rng.randint(1, page_count)
        source_id, target_id = 1000 + len(source), 2000 + len(target)
        price = str(80 + pair_index * 37)
        secondary_price = str(39 + pair_index * 11)
        source.append(_product_row(
            source_id, english, page, price, portion,
            rng.choice(("default", "individual")), secondary_price,
        ))
        target.append(_product_row(
            target_id, spanish, page, price, portion,
            rng.choice(("default", "individual")), secondary_price,
        ))
        expected[source_id] = target_id
    for extra_index in range(source_extra_count):
        source.append(_product_row(
            1000 + len(source), f"DEL HUERTO {index}-{extra_index}",
            rng.randint(1, page_count), str(310 + extra_index), "1 pz",
            rng.choice(("default", "individual")), str(70 + extra_index),
        ))
    for extra_index in range(target_extra_count):
        target.append(_product_row(
            2000 + len(target), f"ESPECIAL DE LA CASA {index}-{extra_index}",
            rng.randint(1, page_count), str(310 + extra_index), "1 pz",
            rng.choice(("default", "individual")), str(70 + extra_index),
        ))
    _place_rows(rng, source, target, page_count)
    rng.shuffle(source)
    rng.shuffle(target)
    return {
        "case_index": index, "page_count": page_count, "source": source,
        "target": target, "expected_common": expected,
    }


def _glossary_case(seed: int, index: int) -> dict:
    rng = random.Random(seed)
    page_count = rng.randint(1, 3)
    selected = rng.sample(CULINARY_PAIRS, rng.randint(2, 6))
    source, target, expected = [], [], {}
    for pair_index, (english, spanish, portion) in enumerate(selected):
        page = rng.randint(1, page_count)
        source_id, target_id = 1000 + len(source), 2000 + len(target)
        price = str(95 + pair_index * 23)
        source.append(_product_row(
            source_id, english, page, price, portion, "default"))
        target.append(_product_row(
            target_id, spanish, page, price, portion, "default"))
        expected[source_id] = target_id
    _place_rows(rng, source, target, page_count)
    rng.shuffle(source)
    rng.shuffle(target)
    return {
        "case_index": index, "page_count": page_count, "source": source,
        "target": target, "expected": expected,
    }


def _insert_template(conn, template_id: int, variant_id: int, name: str) -> None:
    conn.execute(
        "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,file_name,"
        "metadata_json,created_at) VALUES(?,1,?,'comidas',?,?,'{}',?)",
        (template_id, variant_id, name, name, NOW),
    )


def _insert_product(conn, row: dict) -> None:
    conn.execute(
        "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,"
        "display_name,portion,created_at,updated_at)"
        " VALUES(?,1,'comidas',?,?,?,?,?,?)",
        (row["id"], row["page"], f"prop:{row['id']}", row["name"],
         row["portion"], NOW, NOW),
    )


def _insert_price(conn, product_id: int, variant_id: int, price: str,
                  label: str) -> int:
    cursor = conn.execute(
        "INSERT INTO product_prices(product_id,variant_id,price_label,current_price,"
        "raw_excel_price,final_price,active_in_variant,updated_at)"
        " VALUES(?,?,?,?,?,?,1,?)",
        (product_id, variant_id, label, price, price, price, NOW),
    )
    return int(cursor.lastrowid)


def _insert_slot(conn, template_id: int, row: dict, label: str, price: str,
                 line_index: int) -> int:
    token = f"${price}"
    y = row["y"] + line_index * 40
    bbox = {
        "layer_bbox": {"top": y - 10, "left": row["x"] - 10,
                       "bottom": y + 30, "right": row["x"] + 10},
        "line_y": y,
    }
    cursor = conn.execute(
        "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,"
        "layer_path,token_start,token_end,amount_start,amount_end,original_token,"
        "original_amount,layer_text_sha256,matched_dish_text,product_id,price_label,"
        "status,bbox_json,line_index,expected_line_context,updated_at)"
        " VALUES(?,?,?,?,?,0,?,1,?,?,?,'',?,?,?,'auto_matched',?,?,?,?)",
        (template_id, f"{template_id}:{row['id']}:{label}", row["page"],
         row["id"], f"{row['page']} / Menu / {row['name']} / {label}",
         len(token), max(1, len(token) - 1), token, price, row["name"],
         row["id"], label, json.dumps(bbox), line_index,
         f"{row['name']} {token}", NOW),
    )
    return int(cursor.lastrowid)


def _make_db(path, case: dict) -> tuple[dict[int, int], dict[int, int]]:
    conn = sqlite3.connect(path)
    try:
        init_db(conn)
        conn.execute(
            "INSERT INTO brands(id,code,name,created_at) VALUES(1,'PROP','Prop',?)",
            (NOW,),
        )
        conn.executemany(
            "INSERT INTO variants(id,brand_id,code,name) VALUES(?,1,?,?)",
            [(1, "EN", "English"), (2, "ES", "Spanish")],
        )
        _insert_template(conn, 1, 1, "English")
        _insert_template(conn, 2, 2, "Spanish")
        secondary_prices, secondary_slots = {}, {}
        for side, variant_id, template_id in (("source", 1, 1), ("target", 2, 2)):
            for row in case[side]:
                _insert_product(conn, row)
                _insert_price(conn, row["id"], variant_id, row["price"],
                              row["price_label"])
                _insert_slot(conn, template_id, row, row["price_label"],
                             row["price"], 0)
                if row.get("secondary_price") is not None:
                    secondary_label = "opcion_2" if side == "source" else "paquete"
                    price_id = _insert_price(
                        conn, row["id"], variant_id, row["secondary_price"], secondary_label)
                    slot_id = _insert_slot(
                        conn, template_id, row, secondary_label, row["secondary_price"], 1)
                    if side == "source":
                        secondary_prices[row["id"]] = price_id
                        secondary_slots[row["id"]] = slot_id
        conn.commit()
    finally:
        conn.close()
    return secondary_prices, secondary_slots


def _snapshot(path) -> dict[str, list[dict]]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return {
            table: [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("products", "product_prices", "blueprint_slots")
        }
    finally:
        conn.close()


def _suggest(path, case: dict) -> dict:
    return suggest_variant_unifications(str(path), None, "PROP", "comidas", "EN", "ES")


def _check_unify_case(tmp_path, seed: int, case: dict) -> list[str]:
    failures = []
    path = tmp_path / f"u{seed}.sqlite"
    secondary_prices, secondary_slots = _make_db(path, case)
    first = _suggest(path, case)
    repeated = _suggest(path, case)
    if first != repeated:
        failures.append(_context(seed, case, f"non-deterministic suggestions: {first!r} vs {repeated!r}"))
    candidates = first["candidates"]
    source_ids = [item["source_product_id"] for item in candidates]
    target_ids = [item["target_product_id"] for item in candidates]
    if len(source_ids) != len(set(source_ids)):
        failures.append(_context(seed, case, f"duplicate source assignments: {source_ids!r}"))
    if len(target_ids) != len(set(target_ids)):
        failures.append(_context(seed, case, f"duplicate target assignments: {target_ids!r}"))
    bad_confidence = [item["confidence"] for item in candidates
                      if type(item["confidence"]) is not int or not 0 <= item["confidence"] <= 100]
    if bad_confidence:
        failures.append(_context(seed, case, f"confidence outside integer 0..100: {bad_confidence!r}"))
    if not candidates or len(source_ids) != len(set(source_ids)) or len(target_ids) != len(set(target_ids)):
        return failures

    pairs = [{"source_product_id": item["source_product_id"],
              "target_product_id": item["target_product_id"]} for item in candidates]
    pair_map = {item["source_product_id"]: item["target_product_id"] for item in candidates}
    before = _snapshot(path)
    report = apply_variant_unifications(str(path), pairs)
    after = _snapshot(path)
    before_products = {row["id"] for row in before["products"]}
    after_products = {row["id"] for row in after["products"]}
    merged_sources = before_products - after_products
    if merged_sources != set(pair_map):
        failures.append(_context(
            seed, case, f"merge mismatch: report={report!r}; expected={sorted(pair_map)!r}; merged={sorted(merged_sources)!r}"))
    expected_moved = 2 * len(merged_sources)
    if (report["moved_prices"] != expected_moved
            or report["moved_slots"] != expected_moved):
        failures.append(_context(
            seed, case, f"lost prices/slots: report={report!r}; expected moved prices and slots={expected_moved}"))

    for table in ("product_prices", "blueprint_slots"):
        old_rows = {row["id"]: row for row in before[table]}
        new_rows = {row["id"]: row for row in after[table]}
        if set(old_rows) != set(new_rows):
            failures.append(_context(
                seed, case, f"{table} row IDs changed: lost={sorted(set(old_rows)-set(new_rows))!r}; added={sorted(set(new_rows)-set(old_rows))!r}"))
            continue
        for row_id, old_row in old_rows.items():
            expected_row = dict(old_row)
            product_id = old_row["product_id"]
            if product_id in merged_sources:
                expected_row["product_id"] = pair_map[product_id]
            secondary_ids = secondary_prices if table == "product_prices" else secondary_slots
            if row_id in secondary_ids.values() and product_id in merged_sources:
                expected_row["price_label"] = "paquete"
            if new_rows[row_id] != expected_row:
                changed = {key: (old_row[key], new_rows[row_id][key])
                           for key in old_row if old_row[key] != new_rows[row_id][key]}
                failures.append(_context(
                    seed, case, f"{table} id={row_id} changed unexpectedly: {changed!r}; expected={expected_row!r}; actual={new_rows[row_id]!r}"))

    english_slot_ids = {row["id"] for row in before["blueprint_slots"]
                        if row["product_id"] in set(pair_map)}
    after_slots = {row["id"]: row for row in after["blueprint_slots"]}
    for row in before["blueprint_slots"]:
        if row["id"] not in english_slot_ids:
            continue
        changed_text = {field: (row[field], after_slots[row["id"]][field])
                        for field in ("matched_dish_text", "layer_path", "original_token")
                        if row[field] != after_slots[row["id"]][field]}
        if changed_text:
            failures.append(_context(
                seed, case, f"English slot id={row['id']} text/path mutated: {changed_text!r}"))

    again = _suggest(path, case)
    already_merged = merged_sources & {item["source_product_id"] for item in again["candidates"]}
    if already_merged:
        failures.append(_context(
            seed, case, f"suggest re-offered already-merged sources: {sorted(already_merged)!r}; suggestions={again['candidates']!r}"))
    repeat_apply = apply_variant_unifications(str(path), pairs)
    after_repeat = _snapshot(path)
    if any(repeat_apply[key] for key in ("merged_count", "moved_prices", "moved_slots")):
        failures.append(_context(seed, case, f"apply is not idempotent: {repeat_apply!r}"))
    if after_repeat != after:
        failures.append(_context(seed, case, f"second apply changed conserved rows: {after_repeat!r}"))
    return failures


def _check_glossary_case(tmp_path, seed: int, case: dict) -> list[str]:
    path = tmp_path / f"g{seed}.sqlite"
    _make_db(path, case)
    result = _suggest(path, case)
    by_source = {item["source_product_id"]: item["target_product_id"]
                 for item in result["candidates"]}
    expected = case["expected"]
    wrong = {source_id: {"expected": target_id, "actual": by_source.get(source_id)}
             for source_id, target_id in expected.items() if by_source.get(source_id) != target_id}
    missing = sorted(set(expected) - set(by_source))
    extra = sorted(set(by_source) - set(expected))
    target_ids = [item["target_product_id"] for item in result["candidates"]]
    failures = []
    if wrong or missing or extra:
        failures.append(_context(
            seed, case, f"cross-swap/missing glossary pairs: wrong={wrong!r}; missing={missing!r}; extra={extra!r}; candidates={result['candidates']!r}"))
    if len(target_ids) != len(set(target_ids)):
        failures.append(_context(seed, case, f"glossary target reused: {target_ids!r}"))
    return failures


MULTIWORD_PHRASES = (
    "A CABALLO", "DE MARACUYÁ", "SALSA VERDE", "MOLE POBLANO",
    "CHILAQUILES ROJOS", "ENCHILADAS VERDES", "CAFÉ DE OLLA",
    "JUGO DE NARANJA", "CREMA DE FRIJOL", "TACOS DE ARRACHERA",
    "AGUA DE JAMAICA", "SOPA TLALPEÑA", "POBLANAS RELLENAS",
    "QUESO PANELA", "ARROZ CON LECHE", "PLATO DE FRUTA",
    "TLAYOYOS DE CUETZALAN",
)
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)


def _check_multiword_case(seed: int, case: dict) -> list[str]:
    rows = [{"display_name": word} for word in case["queries"]]
    report = check_dish_batch(rows, catalog_vocab=case["catalog"])
    flagged = {case["queries"][int(index)]: result["flags"]
               for index, result in report["by_index"].items() if result["flags"]}
    failures = []
    if report["total"] != len(rows):
        failures.append(_context(seed, case, f"wrong batch total: {report['total']!r} vs {len(rows)}"))
    if flagged:
        failures.append(_context(
            seed, case, f"catalog word self-flagged against multi-word vocabulary: {flagged!r}; report={report!r}"))
    return failures


COGNATE_PAIRS = (
    ("AZTECA", "AZTEC"), ("GORDITA", "GORDITAS"),
    ("POBLANO", "POBLANAS"), ("CHILAQUIL", "CHILAQUILES"),
    ("TLAYOYO", "TLAYOYOS"), ("CHALUPA", "CHALUPAS"),
    ("ENCHILADA", "ENCHILADAS"), ("TACO", "TACOS"),
    ("QUESADILLA", "QUESADILLAS"), ("CAFÉ", "CAFES"),
    ("JUGO", "JUGOS"), ("CAMARÓN", "CAMARONES"),
    ("ARROZ", "ARROCES"), ("CREMA", "CREMAS"),
    ("FRIJOL", "FRIJOLES"), ("HUEVO", "HUEVOS"),
    ("POLLO", "POLLOS"), ("TORTILLA", "TORTILLAS"),
    ("NARANJA", "NARANJAS"), ("LIMÓN", "LIMONES"),
    ("PLÁTANO", "PLÁTANOS"),
)


def _check_cognate_case(seed: int, case: dict) -> list[str]:
    rows = [{"display_name": word} for word in case["queries"]]
    report = check_dish_batch(rows, catalog_vocab=case["catalog"])
    flagged = {case["queries"][int(index)]: result["flags"]
               for index, result in report["by_index"].items() if result["flags"]}
    if flagged:
        return [_context(
            seed, case, f"cognate/inflection false positives: {flagged!r}; report={report!r}")]
    return []


NONSENSE_TYPOS = ("ENCHILADAZ", "POBLANX", "CHILAQUILXS")
CLEAN_DISHES = (
    "ENCHILADAS VERDES", "CHILAQUILES ROJOS", "MOLE POBLANO",
    "TACOS DE ARRACHERA", "SALSA VERDE", "CREMA DE FRIJOL",
    "POBLANAS RELLENAS", "JUGO DE NARANJA", "CAFÉ DE OLLA",
    "TLAYOYOS DE CUETZALAN", "QUESO PANELA", "ARROZ CON LECHE",
)


def _check_typo_case(seed: int, case: dict) -> list[str]:
    rows = [{"display_name": name} for name in case["menu"]]
    report = check_dish_batch(rows, catalog_vocab=case["catalog"])
    result = report["by_index"][case["typo_index"]]
    typo_flags = [flag for flag in result["flags"]
                  if flag["word"] == case["typo"] and flag["severity"] == "typo"]
    if typo_flags:
        return []
    return [_context(
        seed, case, f"real typo was not flagged: result={result!r}; batch={report!r}")]


INTRO_ITEMS = {
    "JARRA (2 L) DE": (
        "LIMONADA O NARANJADA", "LIMONADA DE LA CASA",
        "AGUA DE HORCHATA NATURAL", "AGUA DE JAMAICA NATURAL",
        "AGUA DE LIMÓN", "TÉ DE LA CASA",
    ),
    "COPA DE": (
        "LIMONADA", "JAMAICA", "HORCHATA", "NARANJA", "TORONJA", "MANGO",
    ),
    "MEDIA ORDEN DE": (
        "ENCHILADAS VERDES", "CHILAQUILES ROJOS", "TACOS DORADOS",
        "QUESADILLAS", "POBLANAS RELLENAS", "MOLE POBLANO",
    ),
    "CON": (
        "ARROZ Y FRIJOLES", "ESPAGUETIS", "ENSALADA VERDE",
        "FRIJOLES REFRITOS", "PAPAS A LA FRANCESA", "CREMA DE FRIJOL",
    ),
}


def _text_layer(index: int, path: str, lines: list[str], left: float,
                right: float) -> dict:
    text = "\r".join(lines)
    return {
        "index": index, "name": path.split(" / ")[-1], "path": path,
        "visible": True, "effective_visible": True,
        "bbox": {"top": 400, "left": left,
                 "bottom": 400 + 60 * (len(lines) + 1), "right": right},
        "text": {
            "text": text, "transform": [1, 0, 0, 1, left, 400],
            "engine": {"style_runs": [{
                "start": 0, "end": len(text), "substring": text,
                "font_name": "Futura-Bold", "font_size": 50.0,
                "leading": 60.0, "auto_leading": True,
            }]},
        },
    }


def _onboarding_case(seed: int, index: int) -> dict:
    rng = random.Random(seed)
    prefix = rng.choice(tuple(INTRO_ITEMS))
    intro = prefix + (":" if rng.random() < 0.5 else "")
    count = rng.randint(2, 6)
    names = rng.sample(INTRO_ITEMS[prefix], count)
    amounts = rng.sample(range(50, 500), count)
    items = [{"name": name, "price": (f"{amount}.50" if rng.random() < 0.3 else str(amount))}
             for name, amount in zip(names, amounts)]
    name_lines = [""] * rng.randint(0, 2)
    price_lines = [""] * rng.randint(0, 2)
    name_lines.append(intro)
    price_lines.append("")
    for item in items:
        name_lines.extend([""] * rng.randint(0, 2))
        price_lines.extend([""] * rng.randint(0, 2))
        name_lines.append(item["name"])
        price_lines.append("$ " + item["price"] if rng.random() < 0.5 else "$" + item["price"])
    name_lines.extend([""] * rng.randint(0, 2))
    price_lines.extend([""] * rng.randint(0, 2))
    width = max(len(name_lines), len(price_lines))
    name_lines.extend([""] * (width - len(name_lines)))
    price_lines.extend([""] * (width - len(price_lines)))
    return {
        "case_index": index, "intro": intro, "prefix": prefix, "items": items,
        "name_lines": name_lines, "price_lines": price_lines,
    }


def _check_onboarding_case(seed: int, case: dict) -> list[str]:
    names = _text_layer(60, "Pag 1 / Menu / nombres", case["name_lines"], 100, 800)
    prices = _text_layer(61, "Pag 1 / Menu / precios", case["price_lines"], 900, 1000)
    layers = [names, prices]
    inspected = {
        "file": "synthetic.tif", "filename": "synthetic.tif", "format": "TIFF",
        "layers": layers, "text_layers": layers,
        "groups": [
            {"path": "Pag 1", "name": "Pag 1", "visible": True},
            {"path": "Pag 1 / Menu", "name": "Menu", "visible": True},
        ],
        "warnings": [], "errors": [],
    }
    detections, _sections, _warnings = onboarding._extract_detections(
        inspected, [("Pag 1", layers, "Pag 1")], "general", "General")
    priced = [item for item in detections if item.get("price") is not None]
    expected = [(f"{case['prefix']} {item['name']}", Decimal(item["price"]))
                for item in case["items"]]
    actual = [(item["name"], item["price"]) for item in priced]
    failures = []
    if any(item["name"] == case["prefix"] for item in priced):
        failures.append(_context(seed, case, f"intro prefix stole a priced row: {actual!r}"))
    if actual != expected:
        failures.append(_context(
            seed, case, f"price/name alignment shifted: expected={expected!r}; actual={actual!r}; detections={detections!r}"))
    return failures


def test_unify_variants_bijection_conservation_and_idempotence(tmp_path):
    failures = []
    for index in range(40):
        seed = UNIFY_SEED + index
        case = _unify_case(seed, index)
        failures.extend(_run_case(_check_unify_case, seed, case, tmp_path))
    _assert_no_counterexamples(failures)


def test_unify_culinary_glossary_never_cross_swaps(tmp_path):
    failures = []
    for index in range(50):
        seed = GLOSSARY_SEED + index
        case = _glossary_case(seed, index)
        failures.extend(_run_case(_check_glossary_case, seed, case, tmp_path))
    _assert_no_counterexamples(failures)


def test_spellcheck_multiword_catalog_terms_never_self_flag():
    failures = []
    for index in range(100):
        seed = MULTIWORD_SEED + index
        rng = random.Random(seed)
        phrases = rng.sample(MULTIWORD_PHRASES, rng.randint(2, 6))
        catalog = phrases + rng.sample(
            [phrase for phrase in MULTIWORD_PHRASES if phrase not in phrases],
            rng.randint(0, 3),
        )
        queries = [word for phrase in phrases for word in _WORD_RE.findall(phrase)
                   if len(word) > 2]
        rng.shuffle(queries)
        case = {"case_index": index, "catalog": catalog, "queries": queries}
        failures.extend(_run_case(_check_multiword_case, seed, case))
    _assert_no_counterexamples(failures)


def test_spellcheck_cognates_and_inflections_never_self_flag():
    failures = []
    for index in range(100):
        seed = COGNATE_SEED + index
        rng = random.Random(seed)
        selected = list(COGNATE_PAIRS[:4]) + rng.sample(COGNATE_PAIRS[4:], rng.randint(0, 6))
        rng.shuffle(selected)
        queries = [word for pair in selected for word in pair]
        catalog = [f"{word} DE LA CASA" for pair in selected for word in pair]
        case = {"case_index": index, "pairs": selected,
                "catalog": catalog, "queries": queries}
        failures.extend(_run_case(_check_cognate_case, seed, case))
    _assert_no_counterexamples(failures)


def test_spellcheck_flags_injected_nonsense_typos():
    failures = []
    for index in range(50):
        seed = TYPO_SEED + index
        rng = random.Random(seed)
        typo = NONSENSE_TYPOS[index % len(NONSENSE_TYPOS)]
        clean = rng.sample(CLEAN_DISHES, rng.randint(3, 7))
        typo_index = rng.randint(0, len(clean))
        menu = clean[:typo_index] + [typo] + clean[typo_index:]
        case = {"case_index": index, "menu": menu, "catalog": clean,
                "typo": typo, "typo_index": typo_index}
        failures.extend(_run_case(_check_typo_case, seed, case))
    _assert_no_counterexamples(failures)


def test_onboarding_intro_prefix_and_blank_lines_keep_price_alignment():
    failures = []
    for index in range(60):
        seed = ONBOARDING_SEED + index
        case = _onboarding_case(seed, index)
        failures.extend(_run_case(_check_onboarding_case, seed, case))
    _assert_no_counterexamples(failures)
