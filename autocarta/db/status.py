"""Matriz de Sucursales, Semaforo de cartas modificadas y altas/bajas seguras.

Tablas aditivas (``CREATE TABLE IF NOT EXISTS``): solo se agrega
``export_records`` para el semaforo; el resto del esquema de Fase 1/2 queda
intacto. Toda mutacion pasa por ``change_batches`` + ``price_history``
(reversible con ``CatalogRepository.rollback_batch``). NUNCA se hace DELETE
de productos: la baja es siempre ``is_active=0`` (soft-delete).
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from ..db.repository import CatalogRepository
from ..excel.importer import canonical_name
from ..pricing import round_price

__all__ = [
    "parse_price_input",
    "get_branch_matrix",
    "set_variant_active",
    "create_product_with_prices",
    "deactivate_product",
    "record_export",
    "get_templates_traffic_light",
    "get_dirty_template_ids",
]

EXPORT_RECORDS_SQL = """
CREATE TABLE IF NOT EXISTS export_records (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id    INTEGER NOT NULL,
    variant_id     INTEGER NOT NULL,
    mode           TEXT NOT NULL,
    out_dir        TEXT NOT NULL,
    exported_at    TEXT NOT NULL,
    last_batch_id  INTEGER,
    changed_count  INTEGER NOT NULL DEFAULT 0,
    validation_ok  INTEGER NOT NULL DEFAULT 1,
    summary_json   TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_export_records_tpl
    ON export_records(template_id, variant_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(EXPORT_RECORDS_SQL)
    return conn


def _variant_row(conn, brand_id, code):
    return conn.execute(
        "SELECT * FROM variants WHERE brand_id=? AND code=?",
        (brand_id, code)).fetchone()


def parse_price_input(raw, allow_negative: bool = False) -> Decimal:
    """Limpia entradas humanas de precio ("$195", " 195 ", "195,50") a Decimal.

    Rechaza texto, vacios y negativos (salvo ``allow_negative`` para ajustes
    masivos) con mensajes claros en espanol; nunca deja pasar NaN/Infinito.
    """
    if isinstance(raw, Decimal):
        d = raw
    else:
        text = str(raw if raw is not None else "").strip()
        text = text.replace("$", "").replace("MXN", "").replace("mxn", "")
        text = "".join(text.split())
        if not text:
            raise ValueError("Escribe un precio (por ejemplo 195 o 195.50).")
        if "," in text and "." in text:
            text = text.replace(",", "")
        elif "," in text:
            text = text.replace(",", ".")
        try:
            d = Decimal(text)
        except InvalidOperation:
            raise ValueError(
                f"'{str(raw).strip()}' no es un número válido. "
                "Escribe solo el precio, por ejemplo 195 o 195.50.") from None
    if not d.is_finite():
        raise ValueError("El precio debe ser un número finito (no NaN ni infinito).")
    if d < 0 and not allow_negative:
        raise ValueError(
            "El precio no puede ser negativo. Escribe un valor de cero en adelante.")
    return d


# ---------------------------------------------------------------------- #
# Matriz de Sucursales                                                    #
# ---------------------------------------------------------------------- #
def get_branch_matrix(db_path, brand_code="MVC", menu_type=None, section=None,
                      q=None, include_inactive=False) -> dict:
    """Una fila por producto con sus precios en cada sucursal de la marca.

    ``prices_by_variant`` solo contiene las sucursales donde el producto
    tiene precio registrado; las faltantes se listan en ``missing_variants``
    y las diferencias de precio entre sucursales en ``price_differs``.
    """
    conn = _connect(db_path)
    try:
        brand = conn.execute("SELECT * FROM brands WHERE code=?",
                             (brand_code,)).fetchone()
        if brand is None:
            return {"brand": brand_code, "variants": [], "rows": []}
        variants = [r["code"] for r in conn.execute(
            "SELECT code FROM variants WHERE brand_id=? ORDER BY id",
            (brand["id"],))]
        sql = "SELECT * FROM products WHERE brand_id=?"
        params = [brand["id"]]
        if not include_inactive:
            sql += " AND is_active=1"
        if menu_type:
            sql += " AND menu_type=?"
            params.append(menu_type)
        if section:
            sql += " AND section=?"
            params.append(section)
        if q:
            sql += " AND (display_name LIKE ? OR canonical_name LIKE ? OR notes LIKE ?)"
            like = f"%{q}%"
            params.extend([like, like, like])
        products = conn.execute(sql + " ORDER BY id", params).fetchall()
        ids = [p["id"] for p in products]
        prices_by_product: dict[int, dict] = {pid: {} for pid in ids}
        if ids:
            marks = ",".join("?" * len(ids))
            for r in conn.execute(
                    "SELECT pp.*, v.code AS variant_code FROM product_prices pp "
                    "JOIN variants v ON v.id=pp.variant_id "
                    f"WHERE pp.product_id IN ({marks}) AND v.brand_id=?",
                    ids + [brand["id"]]):
                prices_by_product[r["product_id"]][r["variant_code"]] = {
                    "product_price_id": r["id"],
                    "current_price": r["current_price"],
                    "final_price": r["final_price"],
                    "active_in_variant": bool(r["active_in_variant"]),
                }
        rows = []
        for p in products:
            pbv = prices_by_product[p["id"]]
            finals = {c: v["final_price"] for c, v in pbv.items()
                      if v["final_price"] is not None}
            rows.append({
                "product_id": p["id"],
                "menu_type": p["menu_type"],
                "section": p["section"],
                "display_name": p["display_name"],
                "portion": p["portion"] or "",
                "notes": p["notes"] or "",
                "is_active": bool(p["is_active"]),
                "prices_by_variant": pbv,
                "missing_variants": [c for c in variants if c not in pbv],
                "price_differs": len(set(finals.values())) > 1,
            })
        return {"brand": brand_code, "variants": variants, "rows": rows}
    finally:
        conn.close()


def set_variant_active(db_path, product_id, variant_code, active: bool) -> dict:
    """Activa/desactiva un producto SOLO en una sucursal, sin borrar nada."""
    repo = CatalogRepository(db_path)
    try:
        conn = repo.conn
        product = conn.execute("SELECT * FROM products WHERE id=?",
                               (product_id,)).fetchone()
        if product is None:
            raise ValueError(f"producto inexistente: {product_id}")
        variant = _variant_row(conn, product["brand_id"], variant_code)
        if variant is None:
            raise ValueError(f"sucursal desconocida: {variant_code}")
        prices = conn.execute(
            "SELECT * FROM product_prices WHERE product_id=? AND variant_id=?",
            (product_id, variant["id"])).fetchall()
        if not prices:
            raise ValueError(
                f"El producto {product_id} no tiene precio en {variant_code}; "
                "no hay nada que activar/desactivar")
        conn.execute("BEGIN IMMEDIATE")
        try:
            batch_id = repo.create_batch(
                "variant_status",
                f"{'Alta' if active else 'Baja'} en {variant_code}: "
                f"{product['display_name']}",
                {"product_id": product_id, "variant_code": variant_code,
                 "active": bool(active)})
            change_type = "reactivated" if active else "removed"
            for r in prices:
                before = dict(r)
                repo.update_price(r["id"], active=int(bool(active)))
                after = dict(conn.execute(
                    "SELECT * FROM product_prices WHERE id=?", (r["id"],)).fetchone())
                repo.record_history(batch_id, r["id"], before, after, change_type)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return {"product_id": product_id, "variant_code": variant_code,
                "active": bool(active), "batch_id": batch_id,
                "product_price_ids": [r["id"] for r in prices]}
    finally:
        repo.close()


def create_product_with_prices(db_path, brand_code, menu_type, section,
                               display_name, portion="", notes="",
                               prices_by_variant=None) -> dict:
    """Alta de producto nuevo con ID unico y precio por sucursal (auditable)."""
    repo = CatalogRepository(db_path)
    try:
        conn = repo.conn
        brand = repo.get_brand(brand_code)
        if brand is None:
            raise ValueError(f"marca inexistente: {brand_code}")
        display_name = (display_name or "").strip()
        if not display_name:
            raise ValueError("El nombre del producto no puede estar vacio")
        canonical = canonical_name(display_name)
        if repo.get_product(brand["id"], menu_type, section or "", canonical):
            raise ValueError(
                f"Ya existe un producto equivalente en {menu_type}/{section}: "
                f"{display_name}")
        rule = brand["default_rounding_rule"]
        prices_by_variant = prices_by_variant or {}
        variants = {}
        for code in prices_by_variant:
            v = _variant_row(conn, brand["id"], code)
            if v is None:
                raise ValueError(f"sucursal desconocida: {code}")
            variants[code] = v["id"]
        conn.execute("BEGIN IMMEDIATE")
        try:
            batch_id = repo.create_batch(
                "product_create", f"Alta de producto: {display_name}",
                {"brand": brand_code, "menu_type": menu_type,
                 "section": section or "", "rounding_rule": rule})
            product, _ = repo.get_or_create_product(
                brand["id"], menu_type, section or "", canonical,
                display_name, portion or None, notes or None)
            out_prices = {}
            for code, raw in prices_by_variant.items():
                if raw is None or str(raw).strip() == "":
                    continue
                cleaned = parse_price_input(raw)
                final = round_price(cleaned, rule)
                pid = repo.insert_price(
                    product["id"], variants[code], "default", active=1,
                    raw_excel_price=str(cleaned), final_price=final)
                after = dict(repo.get_price(product["id"], variants[code], "default"))
                repo.record_history(batch_id, pid, None, after, "added",
                                    product_created=True)
                out_prices[code] = {"product_price_id": pid,
                                    "final_price": str(final)}
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ValueError(
                f"Ya existe un producto equivalente en {menu_type}/{section}: "
                f"{display_name}. No se creó ningún duplicado.") from exc
        except Exception:
            conn.rollback()
            raise
        return {"product_id": product["id"], "batch_id": batch_id,
                "display_name": display_name, "menu_type": menu_type,
                "section": section or "", "prices_by_variant": out_prices}
    finally:
        repo.close()


def deactivate_product(db_path, product_id, active: bool = False) -> dict:
    """Soft-delete / reactivacion global del producto (nunca DELETE)."""
    repo = CatalogRepository(db_path)
    try:
        conn = repo.conn
        product = conn.execute("SELECT * FROM products WHERE id=?",
                               (product_id,)).fetchone()
        if product is None:
            raise ValueError(f"producto inexistente: {product_id}")
        conn.execute("BEGIN IMMEDIATE")
        try:
            batch_id = repo.create_batch(
                "product_status",
                f"{'Reactivacion' if active else 'Desactivacion'} de producto: "
                f"{product['display_name']}",
                {"product_id": product_id, "is_active": bool(active)})
            conn.execute("UPDATE products SET is_active=?, updated_at=? WHERE id=?",
                         (int(bool(active)), _now(), product_id))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return {"product_id": product_id, "is_active": bool(active),
                "batch_id": batch_id}
    finally:
        repo.close()


# ---------------------------------------------------------------------- #
# Semaforo de cartas                                                      #
# ---------------------------------------------------------------------- #
def record_export(db_path, template_id, variant_id, mode, out_dir,
                  changed_count, validation_ok, summary=None) -> int:
    """Registra una exportacion exitosa; devuelve el id del registro."""
    conn = _connect(db_path)
    try:
        last_batch = conn.execute(
            "SELECT MAX(id) AS m FROM change_batches").fetchone()["m"]
        cur = conn.execute(
            "INSERT INTO export_records(template_id,variant_id,mode,out_dir,"
            "exported_at,last_batch_id,changed_count,validation_ok,summary_json) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (int(template_id), int(variant_id), str(mode), str(out_dir), _now(),
             last_batch, int(changed_count), int(bool(validation_ok)),
             json.dumps(summary or {}, ensure_ascii=False)))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _compiled_manifest_for(meta, tid, compiled_root):
    cand = (meta or {}).get("compiled_manifest")
    if cand and os.path.isfile(str(cand)):
        return os.path.abspath(str(cand))
    if compiled_root and os.path.isdir(compiled_root):
        for entry in sorted(os.listdir(compiled_root)):
            mpath = os.path.join(compiled_root, entry, "manifest.json")
            if not os.path.isfile(mpath):
                continue
            try:
                with open(mpath, encoding="utf-8") as fh:
                    m = json.load(fh)
            except Exception:
                continue
            if (m.get("template") or {}).get("id") == int(tid):
                return mpath
    return None


def get_templates_traffic_light(db_path, variant_code="Puebla",
                                compiled_root=None) -> list[dict]:
    """Semaforo por carta: ``never_exported`` / ``dirty`` / ``up_to_date``.

    Compara los precios vinculados a los slots de cada plantilla (y el ultimo
    ``change_batch`` que los afecto en la sucursal) contra el ultimo
    ``export_records`` de ``(template_id, variant_id)``.
    """
    conn = _connect(db_path)
    try:
        variant = conn.execute(
            "SELECT v.*, b.code AS brand_code FROM variants v "
            "JOIN brands b ON b.id=v.brand_id WHERE v.code=?",
            (variant_code,)).fetchone()
        if variant is None:
            return []
        vid = variant["id"]
        if compiled_root is None:
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(str(db_path)))))
            candidate = os.path.join(project_root, "out", "phase3", "compiled")
            compiled_root = candidate if os.path.isdir(candidate) else None
        out = []
        for t in conn.execute(
                "SELECT * FROM templates WHERE brand_id=? ORDER BY id",
                (variant["brand_id"],)):
            meta = json.loads(t["metadata_json"] or "{}")
            pids = [r["product_id"] for r in conn.execute(
                "SELECT DISTINCT product_id FROM blueprint_slots "
                "WHERE template_id=? AND product_id IS NOT NULL "
                "AND status IN ('auto_matched','confirmed')", (t["id"],))]
            last = conn.execute(
                "SELECT * FROM export_records WHERE template_id=? AND variant_id=? "
                "ORDER BY id DESC LIMIT 1", (t["id"], vid)).fetchone()
            changed_products = []
            if last is not None and pids:
                marks = ",".join("?" * len(pids))
                last_batch_id = last["last_batch_id"] or 0
                for r in conn.execute(
                        "SELECT pp.id AS price_id, pp.product_id, pp.updated_at, "
                        "p.display_name FROM product_prices pp "
                        "JOIN products p ON p.id=pp.product_id "
                        f"WHERE pp.variant_id=? AND pp.product_id IN ({marks})",
                        [vid] + pids):
                    touched = conn.execute(
                        "SELECT MAX(h.batch_id) AS mb, MAX(h.created_at) AS mc "
                        "FROM price_history h WHERE h.product_price_id=?",
                        (r["price_id"],)).fetchone()
                    dirty = (
                        (touched["mb"] is not None and touched["mb"] > last_batch_id)
                        or (touched["mc"] is not None
                            and touched["mc"] > last["exported_at"])
                        or (r["updated_at"] or "") > last["exported_at"])
                    if dirty:
                        changed_products.append({
                            "product_id": r["product_id"],
                            "display_name": r["display_name"],
                            "product_price_id": r["price_id"],
                            "last_change_batch_id": touched["mb"],
                            "updated_at": r["updated_at"],
                        })
            if last is None:
                state, label = "never_exported", "Sin exportar aun"
            elif changed_products:
                state = "dirty"
                label = (f"{len(changed_products)} precios cambiados desde el "
                         "ultimo exporte")
            else:
                state = "up_to_date"
                label = f"Al dia · exportado el {last['exported_at']}"
            mpath = _compiled_manifest_for(meta, t["id"], compiled_root)
            out.append({
                "template_id": t["id"], "name": t["name"],
                "menu_type": t["menu_type"], "variant_id": t["variant_id"],
                "pages": len(meta.get("page_groups") or []),
                "compiled": bool(mpath), "compiled_manifest": mpath,
                "state": state, "label": label,
                "changed_count": len(changed_products),
                "changed_products": changed_products,
                "last_export": None if last is None else {
                    "id": last["id"], "exported_at": last["exported_at"],
                    "mode": last["mode"], "out_dir": last["out_dir"],
                    "changed_count": last["changed_count"],
                    "validation_ok": bool(last["validation_ok"]),
                },
            })
        return out
    finally:
        conn.close()


def get_dirty_template_ids(db_path, variant_code) -> list[int]:
    """IDs de cartas con cambios pendientes (boton 'Exportar solo modificadas')."""
    return [t["template_id"] for t in get_templates_traffic_light(db_path, variant_code)
            if t["state"] == "dirty"]