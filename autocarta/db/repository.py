"""Repositorio del catálogo sobre SQLite ( WAL + foreign_keys=ON ).

Provee altas/bajas de marcas-variantes-cartas, upserts de productos y precios,
auditoría por ``change_batches`` + ``price_history`` y rollback transaccional
exacto (restaura la fila completa previa, incluidas altas y bajas).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from ..pricing import DEFAULT_RULE, round_price, to_decimal
from ..pricing.bulk import adjust_fixed, adjust_percent
from .schema import init_db

_PRICE_FIELDS = ("current_price", "raw_excel_price", "final_price",
                 "cost_amount", "cost_pct", "increment_pct")

_STAMP_LOCK = threading.Lock()
_LAST_STAMP: str | None = None


def utcnow_iso() -> str:
    """ISO-8601 UTC con microsegundos y estrictamente creciente en el proceso.

    El orden de Undo/Redo depende de este string: con resolución de segundos,
    varios rollbacks caían en el mismo instante y el redo se atoraba.
    """
    global _LAST_STAMP
    with _STAMP_LOCK:
        stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        if _LAST_STAMP is not None and stamp <= _LAST_STAMP:
            stamp = (datetime.fromisoformat(_LAST_STAMP)
                     + timedelta(microseconds=1)).isoformat(timespec="microseconds")
        _LAST_STAMP = stamp
        return stamp


_now = utcnow_iso


def _s(value):
    """Decimal/None -> TEXT exacto para SQLite."""
    if value is None:
        return None
    return str(to_decimal(value))


def _d(text):
    return None if text is None else Decimal(text)


def _change_type(old, new) -> str:
    if old is None or new is None:
        return "unchanged"
    if new > old:
        return "increased"
    if new < old:
        return "decreased"
    return "unchanged"


class RollbackConflictError(ValueError):
    def __init__(self, conflicts):
        self.conflicts = list(conflicts)
        super().__init__(
            "No se revirtió el lote: hay cambios posteriores. "
            "Se canceló el rollback para no perderlos."
        )


class CatalogRepository:
    def __init__(self, db_path: str, *, check_same_thread: bool = True):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.db_path))
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=check_same_thread)
        self.conn.row_factory = sqlite3.Row
        # 5 s de espera ante bloqueos transitorios (preview vs edición) en vez
        # de fallar al instante con "database is locked".
        self.conn.execute("PRAGMA busy_timeout=5000")
        init_db(self.conn)

    def close(self):
        self.conn.close()

    @classmethod
    def open_readonly(cls, db_path: str, *, check_same_thread: bool = True) -> "CatalogRepository":
        """Conexión de solo lectura (para previews que no deben escribir)."""
        self = cls.__new__(cls)
        self.db_path = str(db_path)
        self.conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True,
                                    check_same_thread=check_same_thread)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=5000")
        return self

    # ------------------------------------------------------------------ #
    # Lookups / altas idempotentes (sin commit: el llamador transacciona) #
    # ------------------------------------------------------------------ #
    def get_brand(self, code: str):
        return self.conn.execute("SELECT * FROM brands WHERE code=?", (code,)).fetchone()

    def ensure_brand(self, code: str, name: str | None = None,
                     default_rounding_rule: str = DEFAULT_RULE) -> int:
        row = self.get_brand(code)
        if row:
            return row["id"]
        cur = self.conn.execute(
            "INSERT INTO brands(code,name,default_rounding_rule,created_at) VALUES(?,?,?,?)",
            (code, name or code, default_rounding_rule, _now()))
        return cur.lastrowid

    def get_variant(self, brand_id: int, code: str):
        return self.conn.execute(
            "SELECT * FROM variants WHERE brand_id=? AND code=?", (brand_id, code)).fetchone()

    def ensure_variant(self, brand_id: int, code: str, name: str | None = None,
                       folder_hint: str | None = None) -> int:
        row = self.get_variant(brand_id, code)
        if row:
            return row["id"]
        cur = self.conn.execute(
            "INSERT INTO variants(brand_id,code,name,folder_hint) VALUES(?,?,?,?)",
            (brand_id, code, name or code, folder_hint))
        return cur.lastrowid

    def ensure_menu(self, variant_id: int, code: str, name: str | None = None) -> int:
        row = self.conn.execute(
            "SELECT id FROM menus WHERE variant_id=? AND code=?", (variant_id, code)).fetchone()
        if row:
            return row["id"]
        cur = self.conn.execute(
            "INSERT INTO menus(variant_id,code,name,created_at) VALUES(?,?,?,?)",
            (variant_id, code, name or code.capitalize(), _now()))
        return cur.lastrowid

    def get_product(self, brand_id: int, menu_type: str, section: str, canonical_name: str):
        return self.conn.execute(
            "SELECT * FROM products WHERE brand_id=? AND menu_type=? AND section=? AND canonical_name=?",
            (brand_id, menu_type, section, canonical_name)).fetchone()

    def get_or_create_product(self, brand_id: int, menu_type: str, section: str,
                              canonical_name: str, display_name: str,
                              portion: str | None = None, notes: str | None = None):
        row = self.get_product(brand_id, menu_type, section, canonical_name)
        if row:
            return row, False
        now = _now()
        cur = self.conn.execute(
            "INSERT INTO products(brand_id,menu_type,section,canonical_name,display_name,"
            "portion,notes,is_active,created_at,updated_at) VALUES(?,?,?,?,?,?,?,1,?,?)",
            (brand_id, menu_type, section, canonical_name, display_name, portion, notes, now, now))
        return self.conn.execute("SELECT * FROM products WHERE id=?", (cur.lastrowid,)).fetchone(), True

    def get_price(self, product_id: int, variant_id: int, price_label: str = "default"):
        return self.conn.execute(
            "SELECT * FROM product_prices WHERE product_id=? AND variant_id=? AND price_label=?",
            (product_id, variant_id, price_label)).fetchone()

    def insert_price(self, product_id: int, variant_id: int, price_label: str = "default",
                     active: int = 1, **fields) -> int:
        vals = {k: _s(fields.get(k)) for k in _PRICE_FIELDS}
        cur = self.conn.execute(
            "INSERT INTO product_prices(product_id,variant_id,price_label,current_price,"
            "raw_excel_price,final_price,cost_amount,cost_pct,increment_pct,active_in_variant,updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (product_id, variant_id, price_label, vals["current_price"], vals["raw_excel_price"],
             vals["final_price"], vals["cost_amount"], vals["cost_pct"], vals["increment_pct"],
             active, _now()))
        return cur.lastrowid

    def update_price(self, price_id: int, active: int | None = None, **fields):
        sets, params = [], []
        for k in _PRICE_FIELDS:
            if k in fields:
                sets.append(f"{k}=?")
                params.append(_s(fields[k]))
        if active is not None:
            sets.append("active_in_variant=?")
            params.append(int(active))
        sets.append("updated_at=?")
        params.append(_now())
        params.append(price_id)
        self.conn.execute(f"UPDATE product_prices SET {','.join(sets)} WHERE id=?", params)

    # ------------------------------------------------------------------ #
    # Auditoría                                                           #
    # ------------------------------------------------------------------ #
    def create_batch(self, source_type: str, description: str = "", metadata: dict | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO change_batches(source_type,description,metadata_json,created_at) VALUES(?,?,?,?)",
            (source_type, description, json.dumps(metadata or {}, ensure_ascii=False, default=str), _now()))
        return cur.lastrowid

    def record_history(self, batch_id: int, price_id: int, before, after,
                       change_type: str, product_created: bool = False):
        self.conn.execute(
            "INSERT INTO price_history(batch_id,product_price_id,old_price,new_price,"
            "old_raw_price,new_raw_price,change_type,before_state,after_state,product_created,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (batch_id, price_id,
             before["final_price"] if before else None,
             after["final_price"] if after else None,
             before["raw_excel_price"] if before else None,
             after["raw_excel_price"] if after else None,
             change_type,
             json.dumps(dict(before), ensure_ascii=False, default=str) if before else None,
             json.dumps(dict(after), ensure_ascii=False, default=str) if after else None,
             int(product_created), _now()))

    def get_batch(self, batch_id: int):
        return self.conn.execute("SELECT * FROM change_batches WHERE id=?", (batch_id,)).fetchone()

    def batch_brand_id(self, batch_id: int) -> int | None:
        """Marca dueña de un lote (para Undo/Redo por marca activa).

        Usa ``metadata_json.product_id`` y, si no, el ``product_id`` guardado
        en los estados de ``price_history``. Devuelve ``None`` si el platillo
        ya no existe (no se puede atribuir con certeza).
        """
        row = self.get_batch(batch_id)
        if row is None:
            return None
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except (ValueError, TypeError):
            meta = {}
        brand = self._product_brand_id(meta.get("product_id"))
        if brand is not None:
            return brand
        history = self.conn.execute(
            "SELECT before_state, after_state FROM price_history WHERE batch_id=?",
            (batch_id,)).fetchall()
        for entry in history:
            for text in (entry["before_state"], entry["after_state"]):
                try:
                    state = json.loads(text) if text else None
                except (ValueError, TypeError):
                    state = None
                if isinstance(state, dict):
                    brand = self._product_brand_id(state.get("product_id"))
                    if brand is not None:
                        return brand
        return None

    def _product_brand_id(self, product_id) -> int | None:
        if product_id is None:
            return None
        try:
            product_id = int(product_id)
        except (TypeError, ValueError):
            return None
        row = self.conn.execute(
            "SELECT brand_id FROM products WHERE id=?", (product_id,)).fetchone()
        return int(row["brand_id"]) if row is not None else None

    def rollback_batch(self, batch_id: int, force: bool = False) -> int:
        """Revierte atómicamente un batch; devuelve el id del batch de rollback."""
        # M1: todo (lectura incluida) dentro de BEGIN IMMEDIATE para cerrar la
        # ventana TOCTOU entre comprobar rolled_back_at y escribir el rollback.
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            batch = self.get_batch(batch_id)
            if batch is None:
                raise ValueError(f"batch inexistente: {batch_id}")
            if batch["rolled_back_at"]:
                raise ValueError(f"el batch {batch_id} ya fue revertido")
            entries = self.conn.execute(
                "SELECT * FROM price_history WHERE batch_id=? ORDER BY id DESC",
                (batch_id,)).fetchall()
            if not force:
                final_entries = {}
                for h in entries:
                    final_entries.setdefault(h["product_price_id"], h)
                conflicts = []
                for pid, h in final_entries.items():
                    current = self.conn.execute(
                        "SELECT * FROM product_prices WHERE id=?", (pid,)).fetchone()
                    after = json.loads(h["after_state"]) if h["after_state"] else None
                    if current is None:
                        differs = h["change_type"] != "removed" and after is not None
                    elif after is None:
                        differs = True
                    else:
                        differs = (
                            _d(current["final_price"]) != _d(after.get("final_price"))
                            or _d(current["current_price"]) != _d(after.get("current_price"))
                            or bool(current["active_in_variant"])
                            != bool(after.get("active_in_variant"))
                        )
                    if differs:
                        conflicts.append({
                            "product_price_id": pid,
                            "expected_after": after,
                            "current": dict(current) if current is not None else None,
                        })
                if conflicts:
                    raise RollbackConflictError(conflicts)
            rb_id = self.create_batch("rollback", f"Rollback del batch {batch_id}",
                                      {"rolled_back_batch_id": batch_id})
            deleted_products = []
            for h in entries:
                before = json.loads(h["before_state"]) if h["before_state"] else None
                after = json.loads(h["after_state"]) if h["after_state"] else None
                pid = h["product_price_id"]
                if h["change_type"] == "added" or before is None:
                    self.conn.execute("DELETE FROM product_prices WHERE id=?", (pid,))
                    if h["product_created"] and after:
                        left = self.conn.execute(
                            "SELECT COUNT(*) c FROM product_prices WHERE product_id=?",
                            (after["product_id"],)).fetchone()["c"]
                        if left == 0:
                            # Guardar la fila completa: el Redo recrea el platillo
                            # antes de reinsertar sus precios (FK product_prices).
                            prod_row = self.conn.execute(
                                "SELECT * FROM products WHERE id=?",
                                (after["product_id"],)).fetchone()
                            self.conn.execute("DELETE FROM products WHERE id=?", (after["product_id"],))
                            if prod_row is not None:
                                deleted_products.append(dict(prod_row))
                    rev_type = "removed"
                else:
                    exists = self.conn.execute(
                        "SELECT id FROM product_prices WHERE id=?", (pid,)).fetchone()
                    if exists:
                        self.update_price(pid, active=before["active_in_variant"],
                                          **{k: before[k] for k in _PRICE_FIELDS})
                        self.conn.execute("UPDATE product_prices SET updated_at=? WHERE id=?",
                                          (before["updated_at"], pid))
                    else:
                        self.conn.execute(
                            "INSERT INTO product_prices(id,product_id,variant_id,price_label,"
                            "current_price,raw_excel_price,final_price,cost_amount,cost_pct,"
                            "increment_pct,active_in_variant,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (pid, before["product_id"], before["variant_id"], before["price_label"],
                             before["current_price"], before["raw_excel_price"], before["final_price"],
                             before["cost_amount"], before["cost_pct"], before["increment_pct"],
                             before["active_in_variant"], before["updated_at"]))
                    if h["change_type"] == "removed":
                        rev_type = "reactivated"
                    elif h["change_type"] == "reactivated":
                        rev_type = "removed"
                    else:
                        rev_type = _change_type(_d(after["final_price"]), _d(before["final_price"]))
                    if int(before.get("active_in_variant") or 0) == 1 and before.get("product_id"):
                        self.conn.execute(
                            "UPDATE products SET is_active=1 WHERE id=? AND is_active=0",
                            (before["product_id"],),
                        )
                self.record_history(rb_id, pid, after, before, rev_type,
                                    product_created=bool(h["product_created"]))
            if deleted_products:
                batch_row = self.conn.execute(
                    "SELECT metadata_json FROM change_batches WHERE id=?",
                    (batch_id,)).fetchone()
                try:
                    batch_meta = json.loads(batch_row["metadata_json"] or "{}") if batch_row else {}
                except (TypeError, ValueError):
                    batch_meta = {}
                if not isinstance(batch_meta, dict):
                    batch_meta = {}
                batch_meta["deleted_products"] = deleted_products
                self.conn.execute(
                    "UPDATE change_batches SET metadata_json=? WHERE id=?",
                    (json.dumps(batch_meta, ensure_ascii=False, default=str), batch_id))
            self.conn.execute("UPDATE change_batches SET rolled_back_at=? WHERE id=?", (_now(), batch_id))
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return rb_id

    # ------------------------------------------------------------------ #
    # Edición masiva / manual                                             #
    # ------------------------------------------------------------------ #
    def iter_filtered_prices(self, filter_spec: dict):
        allowed = {"brand", "variant", "menu", "section", "price_label", "ids", "include_inactive"}
        unknown = set(filter_spec) - allowed
        if unknown:
            raise ValueError(f"filtros desconocidos: {sorted(unknown)}")
        sql = ("SELECT pp.*, p.display_name, p.canonical_name, p.menu_type, p.section,"
               " v.code AS variant_code, b.code AS brand_code"
               " FROM product_prices pp"
               " JOIN products p ON p.id=pp.product_id"
               " JOIN variants v ON v.id=pp.variant_id"
               " JOIN brands b ON b.id=p.brand_id WHERE 1=1")
        params = []
        if not filter_spec.get("include_inactive"):
            sql += " AND pp.active_in_variant=1"
        for key, col in (("brand", "b.code"), ("variant", "v.code"),
                         ("menu", "p.menu_type"), ("section", "p.section"),
                         ("price_label", "pp.price_label")):
            if filter_spec.get(key) is not None:
                sql += f" AND {col}=?"
                params.append(filter_spec[key])
        if filter_spec.get("ids"):
            marks = ",".join("?" * len(filter_spec["ids"]))
            sql += f" AND pp.id IN ({marks})"
            params.extend(filter_spec["ids"])
        return self.conn.execute(sql + " ORDER BY pp.id", params).fetchall()

    def _bulk_adjust(self, filter_spec: dict, *, percent=None, delta=None,
                     rounding_rule: str = DEFAULT_RULE, dry_run: bool = False,
                     source_type: str, description: str) -> dict:
        # M1: el lock de escritura va ANTES de leer los precios; si se leyera
        # antes, el ``before_state`` quedaría viejo y se perdería el cambio de
        # otro escritor que haya entrado entre la lectura y el BEGIN.
        if not dry_run:
            self.conn.execute("BEGIN IMMEDIATE")
        try:
            rows = self.iter_filtered_prices(filter_spec)
            changes = []
            for r in rows:
                base = _d(r["final_price"]) or _d(r["raw_excel_price"]) or _d(r["current_price"])
                if base is None:
                    continue
                raw = adjust_percent(base, percent) if percent is not None else adjust_fixed(base, delta)
                new_final = round_price(raw, rounding_rule)
                if new_final == base:
                    continue
                changes.append({"product_price_id": r["id"], "name": r["display_name"],
                                "variant": r["variant_code"], "menu": r["menu_type"],
                                "section": r["section"], "old_price": str(base),
                                "new_price": str(new_final),
                                "change_type": _change_type(base, new_final), "_row": r})
            report = {"dry_run": dry_run, "source_type": source_type,
                      "rounding_rule": rounding_rule,
                      "adjustment": {"percent": percent, "delta": delta},
                      "matched": len(rows), "changed": len(changes),
                      "changes": [{k: v for k, v in c.items() if k != "_row"} for c in changes],
                      "batch_id": None}
            if dry_run or not changes:
                if not dry_run:
                    self.conn.rollback()
                return report
            batch_id = self.create_batch(source_type, description,
                                         {"filter": filter_spec, "percent": percent,
                                          "delta": delta, "rounding_rule": rounding_rule})
            for c in changes:
                r = c["_row"]
                before = dict(r)
                self.update_price(r["id"], final_price=c["new_price"])
                after = dict(self.conn.execute(
                    "SELECT * FROM product_prices WHERE id=?", (r["id"],)).fetchone())
                self.record_history(batch_id, r["id"], before, after, c["change_type"])
            self.conn.commit()
        except Exception:
            if not dry_run:
                self.conn.rollback()
            raise
        report["batch_id"] = batch_id
        return report

    def bulk_adjust_percent(self, filter_spec: dict, percent, rounding_rule: str = DEFAULT_RULE,
                            dry_run: bool = False) -> dict:
        return self._bulk_adjust(filter_spec, percent=percent, rounding_rule=rounding_rule,
                                 dry_run=dry_run, source_type="bulk_percent",
                                 description=f"Ajuste masivo {percent:+g}%")

    def bulk_adjust_fixed(self, filter_spec: dict, delta_amount, rounding_rule: str = DEFAULT_RULE,
                          dry_run: bool = False) -> dict:
        return self._bulk_adjust(filter_spec, delta=delta_amount, rounding_rule=rounding_rule,
                                 dry_run=dry_run, source_type="bulk_fixed",
                                 description=f"Ajuste masivo {delta_amount:+g} MXN")

    def apply_manual_prices(self, updates: list[dict], note: str = "",
                            rounding_rule: str = DEFAULT_RULE,
                            source_type: str = "manual",
                            metadata: dict | None = None,
                            record_unchanged: bool = False) -> dict:
        """Aplica precios ya evaluados en un lote transaccional y auditable."""
        if not updates:
            return {"batch_id": None, "results": []}
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            pending = []
            for update in updates:
                if update.get("product_price_id") is not None:
                    price_id = int(update["product_price_id"])
                    row = self.conn.execute(
                        "SELECT * FROM product_prices WHERE id=?", (price_id,)).fetchone()
                else:
                    row = self.conn.execute(
                        "SELECT * FROM product_prices WHERE product_id=? AND variant_id=?"
                        " AND price_label=?",
                        (int(update["product_id"]), int(update["variant_id"]),
                         str(update.get("price_label") or "default"))).fetchone()
                if row is None:
                    raise ValueError("product_price inexistente: %s" %
                                     update.get("product_price_id", update.get("product_id")))
                resolver = update.get("price_resolver")
                requested = resolver(row) if resolver is not None else update.get("new_price")
                if requested is None:
                    raise ValueError("precio vacio")
                final = round_price(requested, rounding_rule)
                if final < 0:
                    raise ValueError("el precio no puede ser negativo")
                old = _d(row["final_price"])
                before = dict(row)
                after = dict(row)
                is_changed = old != final
                if is_changed or record_unchanged:
                    after["final_price"] = str(final)
                    after["updated_at"] = _now()
                pending.append((before, after, old, final, is_changed))

            changed = pending if record_unchanged else [item for item in pending if item[4]]
            batch_id = None
            if changed:
                batch_meta = dict(metadata or {})
                batch_meta.update({"rounding_rule": rounding_rule,
                                   "product_price_ids": [item[1]["id"] for item in changed]})
                batch_id = self.create_batch(source_type, note or "Edición manual de precio",
                                             batch_meta)
                for before, after, old, final, _is_changed in changed:
                    self.conn.execute(
                        "UPDATE product_prices SET final_price=?, updated_at=? WHERE id=?",
                        (after["final_price"], after["updated_at"], after["id"]))
                    self.record_history(batch_id, after["id"], before, after,
                                        _change_type(old, final))

            results = []
            for before, after, old, final, is_changed in pending:
                results.append({
                    "product_price_id": int(after["id"]),
                    "product_id": int(after["product_id"]),
                    "variant_id": int(after["variant_id"]),
                    "price_label": str(after["price_label"]),
                    "old_price": None if old is None else str(old),
                    "new_price": str(final),
                    "change_type": _change_type(old, final),
                    "changed": bool(is_changed),
                    "row": after,
                })
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return {"batch_id": batch_id, "results": results}

    def set_manual_price(self, product_price_id: int, new_price, note: str = "",
                         rounding_rule: str = DEFAULT_RULE) -> dict:
        report = self.apply_manual_prices(
            [{"product_price_id": int(product_price_id), "new_price": new_price}],
            note=note, rounding_rule=rounding_rule,
            metadata={"product_price_id": int(product_price_id),
                      "requested_price": str(to_decimal(new_price))},
            record_unchanged=True)
        result = report["results"][0]
        return {"batch_id": report["batch_id"],
                "product_price_id": result["product_price_id"],
                "old_price": result["old_price"], "new_price": result["new_price"],
                "change_type": result["change_type"]}

    # ------------------------------------------------------------------ #
    # Resumen                                                             #
    # ------------------------------------------------------------------ #
    def export_summary(self) -> dict:
        c = self.conn
        brands = [dict(r) for r in c.execute("SELECT * FROM brands ORDER BY id")]
        variants = [dict(r) for r in c.execute("SELECT * FROM variants ORDER BY id")]
        menus = [dict(r) for r in c.execute("SELECT * FROM menus ORDER BY id")]
        per_menu = [dict(r) for r in c.execute(
            "SELECT b.code brand, v.code variant, p.menu_type,"
            " COUNT(*) total_products,"
            " SUM(CASE WHEN pp.active_in_variant=1 THEN 1 ELSE 0 END) active_products,"
            " MIN(CAST(pp.final_price AS REAL)) min_price,"
            " MAX(CAST(pp.final_price AS REAL)) max_price,"
            " AVG(CAST(pp.final_price AS REAL)) avg_price"
            " FROM product_prices pp"
            " JOIN products p ON p.id=pp.product_id"
            " JOIN variants v ON v.id=pp.variant_id"
            " JOIN brands b ON b.id=p.brand_id"
            " GROUP BY b.code, v.code, p.menu_type ORDER BY b.code, v.code, p.menu_type")]
        batches = [dict(r) for r in c.execute(
            "SELECT cb.*, (SELECT COUNT(*) FROM price_history h WHERE h.batch_id=cb.id) changes"
            " FROM change_batches cb ORDER BY cb.id")]
        totals = dict(c.execute(
            "SELECT (SELECT COUNT(*) FROM products) products,"
            " (SELECT COUNT(*) FROM product_prices) prices,"
            " (SELECT COUNT(*) FROM product_prices WHERE active_in_variant=1) active_prices,"
            " (SELECT COUNT(*) FROM change_batches) batches").fetchone())
        return {"brands": brands, "variants": variants, "menus": menus,
                "per_menu": per_menu, "batches": batches, "totals": totals}
