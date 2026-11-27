"""Sugiere y aplica la unificación de un platillo entre variantes de una carta."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

_PAGE_RE = re.compile(r"\b(?:pag|p[aá]gina)\s*0*(\d+)\b", re.IGNORECASE)
_PORTION_RE = re.compile(
    r"(?:(?:for|para)\s*)?(\d+(?:[.,]\d+)?)\s*"
    r"(guests?|pax|personas?|pcs?|pzas?|piezas?|pz|ml|kg|g|oz|lb)",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[a-z0-9]+")
_STOP_WORDS = {
    "with", "con", "the", "del", "para", "and", "from", "for", "de", "la",
    "el", "los", "las", "of", "al", "una", "uno", "style",
}


def _norm(value) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", str(value or ""))
                   if not unicodedata.combining(ch)).casefold().strip()


def _page(value) -> tuple[str, int | None]:
    raw = str(value or "").strip()
    match = _PAGE_RE.search(_norm(raw))
    if not match:
        return raw, None
    number = int(match.group(1))
    return "Pag %d" % number, number


def _number(value: str) -> str:
    number = Decimal(value.replace(",", "."))
    return str(int(number)) if number == number.to_integral_value() else format(number, "f")


def _normalize_portion(product: dict) -> str:
    for raw in (product.get("portion"), product.get("display_name")):
        parts = []
        for match in _PORTION_RE.finditer(_norm(raw)):
            amount = _number(match.group(1))
            unit = match.group(2)
            if unit.startswith("guest") or unit in ("pax", "persona", "personas"):
                unit = "pax"
            elif unit.startswith(("pc", "pz", "pieza")):
                unit = "pz"
            part = "%s %s" % (amount, unit)
            if part not in parts:
                parts.append(part)
        if parts:
            return " + ".join(parts)
    return ""


def _tokens(value) -> set[str]:
    return {word for word in _WORD_RE.findall(_norm(value))
            if len(word) >= 4 and word.isalpha() and word not in _STOP_WORDS}


def _base_price(row: dict) -> str | None:
    value = row.get("final_price")
    if value in (None, ""):
        value = row.get("current_price")
    return None if value in (None, "") else str(value)


def _price_number(value: str | None) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(re.sub(r"[^0-9.\-]", "", str(value)))
    except (InvalidOperation, ValueError):
        return None


def _pick_price(rows: list[dict]) -> dict:
    def priority(row):
        label = str(row.get("price_label") or "")
        return (0 if label == "default" else 1 if label == "individual" else 2,
                label, int(row.get("id") or 0))

    return sorted(rows, key=priority)[0]


def _readonly(db_path: str) -> sqlite3.Connection:
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError("base de datos inexistente: %s" % path)
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _resolve_brand(conn: sqlite3.Connection, code: str) -> dict:
    needle = _norm(code)
    for row in conn.execute("SELECT * FROM brands ORDER BY id"):
        if needle in (_norm(row["code"]), _norm(row["name"])):
            return dict(row)
    raise ValueError("marca inexistente: %s" % code)


def _resolve_variant(variants: list[dict], code: str) -> dict:
    needle = _norm(code)
    for variant in variants:
        if needle in (_norm(variant["code"]), _norm(variant["name"])):
            return variant
    raise ValueError("variante inexistente: %s" % code)


def _menu_variant_products(conn: sqlite3.Connection, brand_id: int,
                           menu_type: str) -> dict[int, list[int]]:
    products: dict[int, list[int]] = {}
    rows = conn.execute(
        "SELECT DISTINCT p.id,pp.variant_id FROM products p"
        " JOIN product_prices pp ON pp.product_id=p.id"
        " WHERE p.brand_id=? AND p.menu_type=? ORDER BY p.id,pp.variant_id",
        (brand_id, menu_type),
    )
    for row in rows:
        products.setdefault(int(row["id"]), []).append(int(row["variant_id"]))
    return products


def _candidate_products(conn: sqlite3.Connection, brand_id: int, menu_type: str,
                        variant_id: int, excluded_variant_id: int) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT p.* FROM products p WHERE p.brand_id=? AND p.menu_type=?"
        " AND EXISTS(SELECT 1 FROM product_prices pp WHERE pp.product_id=p.id"
        " AND pp.variant_id=?)"
        " AND NOT EXISTS(SELECT 1 FROM product_prices other WHERE other.product_id=p.id"
        " AND other.variant_id=?) ORDER BY p.id",
        (brand_id, menu_type, variant_id, excluded_variant_id),
    )]


def _prices_by_product(conn: sqlite3.Connection, variant_id: int,
                       products: list[dict]) -> dict[int, list[dict]]:
    if not products:
        return {}
    marks = ",".join("?" for _ in products)
    rows = conn.execute(
        "SELECT * FROM product_prices WHERE variant_id=? AND product_id IN (%s)"
        " ORDER BY id" % marks,
        [variant_id, *(int(product["id"]) for product in products)],
    )
    prices: dict[int, list[dict]] = {}
    for row in rows:
        prices.setdefault(int(row["product_id"]), []).append(dict(row))
    return prices


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None


def _load_manifest(compiled_root: str | None, template_id: int, metadata_json: str,
                   cache: dict):
    if not compiled_root:
        return None
    root = Path(compiled_root).expanduser().resolve()
    key = (str(root), int(template_id))
    if key in cache:
        return cache[key]
    try:
        metadata = json.loads(metadata_json or "{}")
    except (TypeError, ValueError):
        metadata = {}
    relative = metadata.get("compiled_manifest") if isinstance(metadata, dict) else None
    data = None
    if relative:
        path = Path(str(relative))
        if not path.is_absolute():
            path = root / path
        try:
            if path.resolve().is_relative_to(root):
                data = _read_json(path)
        except (OSError, ValueError):
            pass
    if not isinstance(data, dict) or int((data.get("template") or {}).get("id") or -1) != template_id:
        index_key = (str(root), "index")
        if index_key not in cache:
            index = {}
            for path in sorted(root.glob("*/manifest.json")):
                manifest = _read_json(path)
                if not isinstance(manifest, dict):
                    continue
                manifest_id = (manifest.get("template") or {}).get("id")
                if manifest_id is not None:
                    index[int(manifest_id)] = manifest
            cache[index_key] = index
        data = cache[index_key].get(int(template_id))
    cache[key] = data
    return data


def _bbox(value) -> dict:
    try:
        data = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _manifest_context(manifest: dict | None, slot: dict):
    if not manifest:
        return None, None, None
    page_name, page_num = _page(slot.get("page_name"))
    page = None
    for candidate in manifest.get("pages") or []:
        candidate_name, candidate_num = _page(candidate.get("name") or candidate.get("slug"))
        if (page_num is not None and candidate_num == page_num) or (
                page_num is None and candidate_name and _norm(candidate_name) == _norm(page_name)):
            page = candidate
            break
    if page is None:
        return None, None, None
    for layer in page.get("price_layers") or []:
        for candidate in layer.get("slots") or []:
            if str(candidate.get("slot_key") or "") == str(slot.get("slot_key") or ""):
                return page, layer, candidate
    return page, None, None


def _finite(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _fallback_bounds(slots: list[dict]) -> dict[tuple, tuple[float, float]]:
    bounds: dict[tuple, tuple[float, float]] = {}
    for slot in slots:
        page_name, page_num = _page(slot.get("page_name"))
        box = _bbox(slot.get("bbox_json")).get("layer_bbox") or {}
        right = _finite(box.get("right"))
        bottom = max(filter(None, (_finite(box.get("bottom")),
                                  _finite(_bbox(slot.get("bbox_json")).get("line_y")))) or [0])
        if right is None or not bottom:
            continue
        key = (int(slot["template_id"]), page_num, _norm(page_name))
        old_right, old_bottom = bounds.get(key, (0.0, 0.0))
        bounds[key] = (max(old_right, right), max(old_bottom, bottom))
    return bounds


def _slot_geometry(slot: dict, manifest: dict | None, bounds: dict):
    page_name, page_num = _page(slot.get("page_name"))
    page, layer, manifest_slot = _manifest_context(manifest, slot)
    if page is not None:
        page_name, page_num = _page(page.get("name") or page.get("slug"))
    raw_bbox = _bbox(slot.get("bbox_json"))
    db_box = raw_bbox.get("layer_bbox") or raw_bbox.get("bbox") or {}
    manifest_box = ((manifest_slot or {}).get("bbox") or (layer or {}).get("bbox") or {})
    box = db_box if any(_finite(db_box.get(key)) is not None
                        for key in ("left", "right", "top", "bottom")) else manifest_box
    left = _finite(box.get("left"))
    right = _finite(box.get("right"))
    top = _finite(box.get("top"))
    x = (left + right) / 2.0 if left is not None and right is not None else None
    y = _finite(raw_bbox.get("line_y"))
    if y is None:
        y = _finite((manifest_slot or {}).get("line_y"))
    if y is None:
        y = top
    width = height = None
    if manifest:
        if box is db_box:
            width = _finite(manifest.get("source_width"))
            height = _finite(manifest.get("source_height"))
        else:
            width = _finite(manifest.get("width"))
            height = _finite(manifest.get("height"))
    if (not width or not height) and slot.get("template_id") is not None:
        fallback = bounds.get((int(slot["template_id"]), page_num, _norm(page_name)))
        if fallback:
            width, height = fallback
    return {
        "page_name": page_name,
        "page_num": page_num,
        "_x": x,
        "_y": y,
        "_width": width,
        "_height": height,
    }


def _prepare_products(products: list[dict], prices: dict[int, list[dict]],
                      slots: list[dict], variant_id: int, compiled_root: str | None,
                      manifest_cache: dict) -> list[dict]:
    by_product: dict[int, list[dict]] = {}
    for slot in slots:
        if slot.get("product_id") is not None:
            by_product.setdefault(int(slot["product_id"]), []).append(slot)
    bounds = _fallback_bounds(slots)
    prepared = []
    for product in products:
        product_id = int(product["id"])
        price = _pick_price(prices[product_id])
        product_slots = by_product.get(product_id, [])
        variant_slots = [slot for slot in product_slots
                         if int(slot.get("template_variant_id") or -1) == variant_id]
        choices = variant_slots or product_slots
        choices = sorted(choices, key=lambda slot: (
            _page(slot.get("page_name"))[1] is None,
            _page(slot.get("page_name"))[1] or 0,
            int(slot.get("line_index") or 0), int(slot.get("id") or 0),
        ))
        slot = next((candidate for candidate in choices
                     if str(candidate.get("price_label") or "default") ==
                     str(price.get("price_label") or "default")), choices[0] if choices else None)
        manifest = (_load_manifest(compiled_root, int(slot["template_id"]),
                                   slot.get("template_metadata_json"), manifest_cache)
                    if slot else None)
        geometry = (_slot_geometry(slot, manifest, bounds) if slot else {
            "page_name": "", "page_num": None, "_x": None, "_y": None,
            "_width": None, "_height": None,
        })
        if not geometry["page_name"]:
            geometry["page_name"], geometry["page_num"] = _page(product.get("section"))
        x, y = geometry.pop("_x"), geometry.pop("_y")
        width, height = geometry.pop("_width"), geometry.pop("_height")
        geometry["_x"] = min(1.0, max(0.0, x / width)) if x is not None and width else None
        geometry["_y"] = min(1.0, max(0.0, y / height)) if y is not None and height else None
        geometry["_page_key"] = (("num", geometry["page_num"])
                                 if geometry["page_num"] is not None
                                 else ("name", _norm(geometry["page_name"])))
        geometry.update({
            "product_id": product_id,
            "display_name": str(product.get("display_name") or ""),
            "portion": _normalize_portion(product),
            "price": _base_price(price),
            "_price_label": str(price.get("price_label") or "default"),
            "_tokens": _tokens(product.get("display_name")),
        })
        prepared.append(geometry)
    pages: dict[tuple, list[dict]] = {}
    for item in prepared:
        pages.setdefault(item["_page_key"], []).append(item)
    for group in pages.values():
        group.sort(key=lambda item: (
            item["_y"] is None, item["_y"] if item["_y"] is not None else 0,
            item["_x"] is None, item["_x"] if item["_x"] is not None else 0,
            item["product_id"],
        ))
        for order, item in enumerate(group, 1):
            item["_visual_order"] = order
    return prepared


def _score_pair(source: dict, target: dict) -> tuple[int, list[str]] | None:
    if source["_page_key"] != target["_page_key"] or source["_page_key"] == ("name", ""):
        return None
    reasons = [source["page_name"]] if source["page_name"] else []
    score = 0
    if source["_y"] is not None and target["_y"] is not None:
        rank_distance = abs(source["_visual_order"] - target["_visual_order"]) / 3.0
        y_distance = abs(source["_y"] - target["_y"]) / 0.12
        closeness = max(0.0, 1.0 - min(rank_distance, y_distance))
        position = int(round(45 * closeness))
        score += position
        if position >= 40:
            reasons.append("Misma posición")
        elif position:
            reasons.append("Posición cercana")
    if source["_x"] is not None and target["_x"] is not None and (
            (source["_x"] < 0.5) == (target["_x"] < 0.5)):
        score += 10
        reasons.append("Misma columna")
    if source["portion"] and source["portion"] == target["portion"]:
        score += 22
        reasons.append(source["portion"])
    source_price = _price_number(source["price"])
    target_price = _price_number(target["price"])
    if source_price is not None and target_price is not None:
        difference = abs(source_price - target_price)
        if difference == 0:
            score += 18
            reasons.append("$%s" % source["price"])
        elif source_price and difference / source_price <= Decimal("0.05"):
            score += 12
            reasons.append("Precio cercano")
    shared = sorted(source["_tokens"] & target["_tokens"])
    if shared:
        score += min(20, 10 * len(shared))
        reasons.append("Cognados: %s" % ", ".join(word.upper() for word in shared))
    return min(100, score), reasons


def _item_sort_key(item: dict):
    return (item["page_num"] is None, item["page_num"] or 0,
            item["_y"] is None, item["_y"] if item["_y"] is not None else 0,
            item["_x"] is None, item["_x"] if item["_x"] is not None else 0,
            item["product_id"])


def suggest_variant_unifications(db_path: str, compiled_root: str | None,
                                 brand_code: str, menu_type: str,
                                 source_variant_code: str | None = None,
                                 target_variant_code: str | None = None) -> dict:
    """Devuelve sugerencias de solo lectura para unificar platillos entre variantes."""
    conn = _readonly(db_path)
    try:
        brand = _resolve_brand(conn, brand_code)
        variants = [dict(row) for row in conn.execute(
            "SELECT * FROM variants WHERE brand_id=? ORDER BY id", (brand["id"],))]
        if len(variants) < 2:
            raise ValueError("La marca necesita al menos dos variantes")
        menu_products = _menu_variant_products(conn, int(brand["id"]), menu_type)
        if not menu_products:
            raise ValueError("El menú no tiene productos con precio")
        if source_variant_code is None:
            source = max(variants, key=lambda variant: (
                sum(1 for linked in menu_products.values() if linked == [int(variant["id"])]),
                -int(variant["id"]),
            ))
        else:
            source = _resolve_variant(variants, source_variant_code)
        if target_variant_code is None:
            target = max((variant for variant in variants
                          if int(variant["id"]) != int(source["id"])), key=lambda variant: (
                              sum(1 for linked in menu_products.values()
                                  if int(variant["id"]) in linked),
                              -int(variant["id"]),
                          ))
        else:
            target = _resolve_variant(variants, target_variant_code)
        if int(source["id"]) == int(target["id"]):
            raise ValueError("La variante origen y destino deben ser distintas")
        source_id, target_id = int(source["id"]), int(target["id"])
        source_products = _candidate_products(
            conn, int(brand["id"]), menu_type, source_id, target_id)
        target_products = _candidate_products(
            conn, int(brand["id"]), menu_type, target_id, source_id)
        slots = [dict(row) for row in conn.execute(
            "SELECT bs.*,t.variant_id AS template_variant_id,"
            " t.metadata_json AS template_metadata_json FROM blueprint_slots bs"
            " JOIN templates t ON t.id=bs.template_id"
            " WHERE t.brand_id=? AND t.menu_type=? ORDER BY bs.template_id,bs.id",
            (int(brand["id"]), menu_type),
        )]
        manifest_cache: dict = {}
        sources = _prepare_products(
            source_products, _prices_by_product(conn, source_id, source_products),
            slots, source_id, compiled_root, manifest_cache)
        targets = _prepare_products(
            target_products, _prices_by_product(conn, target_id, target_products),
            slots, target_id, compiled_root, manifest_cache)
        scored = []
        for source_item in sources:
            for target_item in targets:
                result = _score_pair(source_item, target_item)
                if result and result[0] > 0:
                    confidence, reasons = result
                    scored.append((confidence, reasons, source_item, target_item))
        scored.sort(key=lambda entry: (
            -entry[0], _item_sort_key(entry[2]), _item_sort_key(entry[3]),
        ))
        used_sources: set[int] = set()
        used_targets: set[int] = set()
        candidates = []
        for confidence, reasons, source_item, target_item in scored:
            source_product_id = source_item["product_id"]
            target_product_id = target_item["product_id"]
            if source_product_id in used_sources or target_product_id in used_targets:
                continue
            used_sources.add(source_product_id)
            used_targets.add(target_product_id)
            candidates.append({
                "source_product_id": source_product_id,
                "source_name": source_item["display_name"],
                "source_price": source_item["price"],
                "source_portion": source_item["portion"],
                "target_product_id": target_product_id,
                "target_name": target_item["display_name"],
                "target_price": target_item["price"],
                "target_portion": target_item["portion"],
                "page_name": source_item["page_name"],
                "page_num": source_item["page_num"],
                "confidence": confidence,
                "auto_checked": confidence >= 65,
                "reasons": reasons,
            })
        source_by_id = {item["product_id"]: item for item in sources}
        candidates.sort(key=lambda item: _item_sort_key(source_by_id[item["source_product_id"]]))
        unmatched = [{
            "source_product_id": item["product_id"],
            "source_name": item["display_name"],
            "source_price": item["price"],
            "page_name": item["page_name"],
            "page_num": item["page_num"],
        } for item in sorted(sources, key=_item_sort_key)
            if item["product_id"] not in used_sources]
        available = [{
            "product_id": item["product_id"],
            "display_name": item["display_name"],
            "page_name": item["page_name"],
            "page_num": item["page_num"],
            "price": item["price"],
        } for item in sorted(targets, key=_item_sort_key)]
        return {
            "ok": True,
            "brand_code": str(brand["code"]),
            "menu_type": menu_type,
            "source_variant": str(source["code"]),
            "target_variant": str(target["code"]),
            "variants": [str(variant["code"]) for variant in variants],
            "candidates": candidates,
            "unmatched_source": unmatched,
            "available_targets": available,
        }
    finally:
        conn.close()


def _quote(identifier: str) -> str:
    return '"%s"' % str(identifier).replace('"', '""')


def _product_reference_tables(conn: sqlite3.Connection) -> dict[str, set[str]]:
    references: dict[str, set[str]] = {
        "blueprint_slots": {"product_id"},
        "price_bindings": {"product_id"},
    }
    tables = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        if table in ("products", "product_prices"):
            continue
        for foreign_key in conn.execute("PRAGMA foreign_key_list(%s)" % _quote(table)):
            if str(foreign_key[2]) == "products" and foreign_key[3]:
                references.setdefault(table, set()).add(str(foreign_key[3]))
    existing = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    return {table: columns for table, columns in references.items() if table in existing}


def _move_prices(conn: sqlite3.Connection, source_id: int, target_id: int) -> int:
    moved = 0
    rows = conn.execute(
        "SELECT * FROM product_prices WHERE product_id=? ORDER BY id", (source_id,)
    ).fetchall()
    for row in rows:
        exists = conn.execute(
            "SELECT 1 FROM product_prices WHERE product_id=? AND variant_id=?"
            " AND price_label=?",
            (target_id, row["variant_id"], row["price_label"]),
        ).fetchone()
        if exists:
            continue
        conn.execute("UPDATE product_prices SET product_id=? WHERE id=?",
                     (target_id, row["id"]))
        moved += 1
    return moved


def _repoint_references(conn: sqlite3.Connection, source_id: int,
                        target_id: int) -> int:
    moved_slots = 0
    for table, columns in sorted(_product_reference_tables(conn).items()):
        quoted = _quote(table)
        if table == "price_bindings" and "product_id" in columns:
            conn.execute(
                "DELETE FROM price_bindings WHERE product_id=? AND EXISTS("
                "SELECT 1 FROM price_bindings keeper WHERE keeper.product_id=?"
                " AND keeper.template_id=price_bindings.template_id"
                " AND keeper.price_label=price_bindings.price_label)",
                (source_id, target_id),
            )
        for column in sorted(columns):
            cursor = conn.execute(
                "UPDATE %s SET %s=? WHERE %s=?" % (quoted, _quote(column), _quote(column)),
                (target_id, source_id),
            )
            if table == "blueprint_slots" and column == "product_id":
                moved_slots += max(0, int(cursor.rowcount or 0))
    return moved_slots


def apply_variant_unifications(db_path: str, pairs: list[dict]) -> dict:
    """Unifica productos en una transacción sin alterar textos ni manifiestos."""
    if not isinstance(pairs, list):
        raise ValueError("pairs debe ser una lista")
    clean: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    skipped = 0
    for pair in pairs:
        if not isinstance(pair, dict):
            raise ValueError("cada par debe ser un objeto")
        source_id, target_id = pair.get("source_product_id"), pair.get("target_product_id")
        if (isinstance(source_id, bool) or isinstance(target_id, bool)
                or not isinstance(source_id, int) or not isinstance(target_id, int)
                or source_id <= 0 or target_id <= 0):
            raise ValueError("cada par necesita source_product_id y target_product_id enteros")
        key = (source_id, target_id)
        if source_id == target_id or key in seen:
            skipped += 1
            continue
        seen.add(key)
        clean.append(key)
    report = {"ok": True, "merged_count": 0, "moved_prices": 0,
              "moved_slots": 0, "skipped": skipped}
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError("base de datos inexistente: %s" % path)
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        for source_id, target_id in clean:
            source = conn.execute("SELECT 1 FROM products WHERE id=?", (source_id,)).fetchone()
            target = conn.execute("SELECT 1 FROM products WHERE id=?", (target_id,)).fetchone()
            if source is None or target is None:
                report["skipped"] += 1
                continue
            report["moved_prices"] += _move_prices(conn, source_id, target_id)
            report["moved_slots"] += _repoint_references(conn, source_id, target_id)
            prices = conn.execute(
                "SELECT 1 FROM product_prices WHERE product_id=? LIMIT 1", (source_id,)
            ).fetchone()
            slots = conn.execute(
                "SELECT 1 FROM blueprint_slots WHERE product_id=? LIMIT 1", (source_id,)
            ).fetchone()
            if prices or slots:
                report["skipped"] += 1
                continue
            conn.execute("DELETE FROM products WHERE id=?", (source_id,))
            report["merged_count"] += 1
        conn.commit()
        return report
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
