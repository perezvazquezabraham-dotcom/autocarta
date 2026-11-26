"""Limpieza transaccional de productos con secciones de precio contaminadas."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sqlite3

_DIRTY_SECTION_RE = re.compile(r"\$\s*\d")
_PAGE_RE = re.compile(r"\b(?:pag|p[aá]gina)\s*0*(\d+)\b", re.IGNORECASE)


def _quote(name: str) -> str:
    return '"%s"' % str(name).replace('"', '""')


def _clean_page(value) -> str | None:
    match = _PAGE_RE.search(str(value or ""))
    return "Pag %d" % int(match.group(1)) if match else None


def _product_id_tables(conn: sqlite3.Connection) -> list[str]:
    tables = []
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    for row in rows:
        name = str(row[0])
        if name in ("products", "product_prices"):
            continue
        columns = {str(info[1]) for info in conn.execute("PRAGMA table_info(%s)" % _quote(name))}
        if "product_id" in columns:
            tables.append(name)
    return sorted(tables)


def _rewrite_price_history(conn: sqlite3.Connection, price_id: int,
                           old_product_id: int, new_product_id: int,
                           new_price_id: int | None = None) -> None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_history'"
    ).fetchone()
    if not exists:
        return
    if new_price_id is not None:
        conn.execute(
            "UPDATE price_history SET product_price_id=? WHERE product_price_id=?",
            (int(new_price_id), int(price_id)),
        )
    rows = conn.execute(
        "SELECT id,before_state,after_state FROM price_history WHERE product_price_id=?",
        (int(new_price_id) if new_price_id is not None else int(price_id),),
    ).fetchall()
    for row in rows:
        changed = False
        values = []
        for raw in (row["before_state"], row["after_state"]):
            if not raw:
                values.append(raw)
                continue
            try:
                state = json.loads(raw)
            except (TypeError, ValueError):
                values.append(raw)
                continue
            if isinstance(state, dict) and state.get("product_id") == int(old_product_id):
                state["product_id"] = int(new_product_id)
                values.append(json.dumps(state, ensure_ascii=False, separators=(",", ":")))
                changed = True
            else:
                values.append(raw)
        if changed:
            conn.execute(
                "UPDATE price_history SET before_state=?,after_state=? WHERE id=?",
                (values[0], values[1], row["id"]),
            )


def _price_payload(row: sqlite3.Row) -> tuple:
    return tuple(
        (key, row[key]) for key in row.keys()
        if key not in ("id", "product_id", "updated_at")
    )


def _move_prices(conn: sqlite3.Connection, survivor_id: int, loser_id: int) -> int:
    moved = 0
    rows = conn.execute(
        "SELECT * FROM product_prices WHERE product_id=? ORDER BY id", (int(loser_id),)
    ).fetchall()
    for row in rows:
        existing = conn.execute(
            "SELECT * FROM product_prices WHERE product_id=? AND variant_id=? AND price_label=?",
            (int(survivor_id), row["variant_id"], row["price_label"]),
        ).fetchone()
        if existing is None:
            conn.execute(
                "UPDATE product_prices SET product_id=? WHERE id=?",
                (int(survivor_id), row["id"]),
            )
            _rewrite_price_history(conn, row["id"], loser_id, survivor_id)
            moved += 1
            continue
        if _price_payload(existing) != _price_payload(row):
            raise ValueError(
                "precio conflictivo para %s: variante %s, etiqueta %s"
                % (row["id"], row["variant_id"], row["price_label"])
            )
        _rewrite_price_history(
            conn, row["id"], loser_id, survivor_id, new_price_id=existing["id"]
        )
        conn.execute("DELETE FROM product_prices WHERE id=?", (row["id"],))
    return moved


def _repoint_references(conn: sqlite3.Connection, tables: list[str],
                        survivor_id: int, loser_id: int) -> int:
    moved_slots = 0
    for table in tables:
        quoted = _quote(table)
        if table == "price_bindings":
            conn.execute(
                "DELETE FROM %s AS loser WHERE loser.product_id=? AND EXISTS ("
                "SELECT 1 FROM %s AS keeper WHERE keeper.product_id=?"
                " AND keeper.template_id=loser.template_id"
                " AND keeper.price_label=loser.price_label)"
                % (quoted, quoted),
                (int(loser_id), int(survivor_id)),
            )
        cursor = conn.execute(
            "UPDATE %s SET product_id=? WHERE product_id=?" % quoted,
            (int(survivor_id), int(loser_id)),
        )
        if table == "blueprint_slots":
            moved_slots += max(0, int(cursor.rowcount or 0))
    for table in tables:
        remaining = conn.execute(
            "SELECT COUNT(*) FROM %s WHERE product_id=?" % _quote(table), (int(loser_id),)
        ).fetchone()[0]
        if remaining:
            raise RuntimeError("quedaron referencias del producto %s en %s" % (loser_id, table))
    return moved_slots


def _connect(db_path: str, dry_run: bool) -> sqlite3.Connection:
    path = Path(db_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError("base de datos inexistente: %s" % path)
    if dry_run:
        source = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        conn = sqlite3.connect(":memory:")
        try:
            source.backup(conn)
        finally:
            source.close()
    else:
        conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def dedupe_price_section_products(db_path: str, dry_run: bool = False) -> dict:
    report = {
        "ok": True,
        "merged_products": 0,
        "cleaned_sections": 0,
        "moved_prices": 0,
        "moved_slots": 0,
        "details": [],
    }
    conn = None
    try:
        conn = _connect(db_path, dry_run)
        conn.execute("BEGIN IMMEDIATE")
        products = [dict(row) for row in conn.execute("SELECT * FROM products ORDER BY id")]
        pages_by_product: dict[int, set[str]] = {}
        for row in conn.execute(
                "SELECT product_id,page_name FROM blueprint_slots WHERE product_id IS NOT NULL"):
            page = _clean_page(row["page_name"])
            if page:
                pages_by_product.setdefault(int(row["product_id"]), set()).add(page)
        tables = _product_id_tables(conn)
        dirty_groups: dict[tuple, list[dict]] = {}
        for product in products:
            if not _DIRTY_SECTION_RE.search(product.get("section") or ""):
                continue
            pages = pages_by_product.get(int(product["id"]), set())
            if len(pages) != 1:
                report["details"].append({
                    "product_id": int(product["id"]),
                    "error": "sin pagina limpia" if not pages else "pagina ambigua",
                    "pages": sorted(pages),
                })
                continue
            key = (
                int(product["brand_id"]), str(product["menu_type"]),
                str(product["canonical_name"]), str(product.get("portion") or "").lower(),
            )
            dirty_groups.setdefault((key, next(iter(pages))), []).append(product)

        clean_by_key: dict[tuple, list[dict]] = {}
        for product in products:
            if _DIRTY_SECTION_RE.search(product.get("section") or ""):
                continue
            page = _clean_page(product["section"])
            if page is None:
                continue
            key = (
                int(product["brand_id"]), str(product["menu_type"]),
                str(product["canonical_name"]), str(product.get("portion") or "").lower(),
            )
            clean_by_key.setdefault((key, page), []).append(product)

        ordered_groups = sorted(
            dirty_groups.items(),
            key=lambda item: min(int(product["id"]) for product in item[1]),
        )
        for (key, page), dirty_members in ordered_groups:
            clean_members = clean_by_key.get((key, page), [])
            survivor = min(clean_members or dirty_members, key=lambda product: int(product["id"]))
            survivor_id = int(survivor["id"])
            collision = conn.execute(
                "SELECT id FROM products WHERE brand_id=? AND menu_type=? AND section=?"
                " AND canonical_name=? AND id<>?",
                (key[0], key[1], page, key[2], survivor_id),
            ).fetchone()
            if collision:
                report["details"].append({
                    "survivor_id": survivor_id,
                    "error": "colision con producto %s" % int(collision["id"]),
                    "page": page,
                })
                continue
            if survivor["section"] != page:
                conn.execute(
                    "UPDATE products SET section=? WHERE id=?",
                    (page, survivor_id),
                )

            losers = sorted(
                (product for product in dirty_members + clean_members
                 if int(product["id"]) != survivor_id),
                key=lambda product: int(product["id"]),
            )
            pairs = []
            group_prices = 0
            group_slots = 0
            for loser in losers:
                loser_id = int(loser["id"])
                group_prices += _move_prices(conn, survivor_id, loser_id)
                group_slots += _repoint_references(conn, tables, survivor_id, loser_id)
                remaining_prices = conn.execute(
                    "SELECT COUNT(*) FROM product_prices WHERE product_id=?", (loser_id,)
                ).fetchone()[0]
                remaining_slots = conn.execute(
                    "SELECT COUNT(*) FROM blueprint_slots WHERE product_id=?", (loser_id,)
                ).fetchone()[0]
                if remaining_prices or remaining_slots:
                    raise RuntimeError("el producto %s aun tiene precios o slots" % loser_id)
                conn.execute("DELETE FROM products WHERE id=?", (loser_id,))
                report["merged_products"] += 1
                pairs.append({"loser_id": loser_id, "survivor_id": survivor_id})

            cleaned = [
                {"product_id": int(product["id"]),
                 "from": product["section"], "to": page}
                for product in sorted(dirty_members, key=lambda product: int(product["id"]))
            ]
            report["cleaned_sections"] += len(cleaned)
            report["moved_prices"] += group_prices
            report["moved_slots"] += group_slots
            report["details"].append({
                "survivor_id": survivor_id,
                "canonical_name": key[2],
                "portion": key[3],
                "page": page,
                "pairs": pairs,
                "cleaned_sections": cleaned,
                "moved_prices": group_prices,
                "moved_slots": group_slots,
            })

        if dry_run:
            conn.rollback()
        else:
            conn.commit()
        return report
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        return {
            "ok": False,
            "merged_products": 0,
            "cleaned_sections": 0,
            "moved_prices": 0,
            "moved_slots": 0,
            "details": [],
            "error": str(exc),
        }
    finally:
        if conn is not None:
            conn.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="ruta de autocarta.sqlite")
    parser.add_argument("--dry-run", action="store_true", help="simular sin escribir")
    args = parser.parse_args(argv)
    report = dedupe_price_section_products(args.db, dry_run=args.dry_run)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
