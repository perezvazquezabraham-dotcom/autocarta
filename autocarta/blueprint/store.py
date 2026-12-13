"""Persistencia de Blueprints en SQLite (tablas aditivas) + export JSON.

Gestiona plantillas (``templates``) y slots de precio (``blueprint_slots``),
confirmacion manual de slots, ignorado y resolucion por variante.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone

from ..db.schema import ensure_visual_order_column, init_db
from .spatial_order import assign_visual_orders

_SLOT_FIELDS = (
    "slot_key", "page_name", "layer_index", "layer_path", "layer_name",
    "layer_visible", "is_inline", "line_index", "token_start", "token_end",
    "amount_start", "amount_end", "prefix", "original_token", "original_amount",
    "suffix", "expected_line_context", "layer_text_sha256", "matched_dish_text",
    "dish_layer_path", "product_id", "price_label", "confidence", "status",
    "candidates_json", "bbox_json",
)
_JSON_FIELDS = {"candidates_json", "bbox_json"}
_BOOL_FIELDS = {"layer_visible", "is_inline"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _page_width(metadata) -> float | None:
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata or "{}")
        except (TypeError, ValueError):
            return None
    if not isinstance(metadata, dict):
        return None
    for key in ("width", "source_width", "page_width"):
        try:
            value = float(metadata.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def _slot_identity(slot: dict):
    # Mismo criterio que spatial_order.assign_visual_orders.
    for key in ("id", "slot_id", "slot_key"):
        value = slot.get(key)
        if value is not None:
            return value
    return ("__obj__", id(slot))


class BlueprintStore:
    def __init__(self, db_path: str):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        init_db(self.conn)

    def close(self):
        self.conn.close()

    # ------------------------------------------------------------------ #
    def save_blueprint(self, template: dict, slots: list) -> int:
        """Upsert de plantilla (por file_path+variant) y de slots por slot_key."""
        c = self.conn
        row = c.execute(
            "SELECT id FROM templates WHERE file_path=? AND variant_id IS ?",
            (template.get("file_path"), template.get("variant_id"))).fetchone()
        meta = json.dumps(template.get("metadata_json") or {}, ensure_ascii=False)
        if row:
            tid = row["id"]
            c.execute("UPDATE templates SET brand_id=?, menu_type=?, name=?, metadata_json=? "
                      "WHERE id=?", (template.get("brand_id"), template.get("menu_type"),
                                     template.get("name"), meta, tid))
        else:
            cur = c.execute(
                "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_path,"
                "metadata_json,created_at) VALUES(?,?,?,?,?,?,?)",
                (template.get("brand_id"), template.get("variant_id"),
                 template.get("menu_type"), template.get("name"),
                 template.get("file_path"), meta, _now()))
            tid = cur.lastrowid
        # Upsert por slot_key: conserva el id de los slots que siguen existiendo
        # (price_link_groups.pairs[].slot_id y selecciones de la UI dependen de el).
        rows = c.execute("SELECT id, slot_key FROM blueprint_slots WHERE template_id=?",
                         (tid,)).fetchall()
        existing = {r["slot_key"]: r["id"] for r in rows}
        ranks = assign_visual_orders(
            slots, page_width=_page_width(template.get("metadata_json")))
        used = set()
        for s in slots:
            vals = []
            for f in _SLOT_FIELDS:
                v = s.get(f)
                if f in _JSON_FIELDS:
                    v = json.dumps(v or {}, ensure_ascii=False)
                elif f in _BOOL_FIELDS:
                    v = int(bool(v))
                vals.append(v)
            key = s.get("slot_key") or ""
            sid = existing.get(key) if key else None
            rank = ranks.get(_slot_identity(s))
            if sid is not None:
                used.add(sid)
                c.execute(
                    "UPDATE blueprint_slots SET " +
                    ",".join(f + "=?" for f in _SLOT_FIELDS) +
                    ",visual_order=?,updated_at=? WHERE id=?",
                    vals + [rank, _now(), sid])
            else:
                c.execute(
                    "INSERT INTO blueprint_slots(template_id," + ",".join(_SLOT_FIELDS) +
                    ",visual_order,updated_at) VALUES(?," +
                    ",".join("?" * len(_SLOT_FIELDS)) + ",?,?)",
                    [tid] + vals + [rank, _now()])
        stale = [r["id"] for r in rows if r["id"] not in used]
        if stale:
            c.execute("DELETE FROM blueprint_slots WHERE id IN (%s)"
                      % ",".join("?" * len(stale)), stale)
        c.commit()
        return tid

    def _row_to_slot(self, r: sqlite3.Row) -> dict:
        d = dict(r)
        for f in _JSON_FIELDS:
            d[f] = json.loads(d[f]) if d[f] else {}
        for f in _BOOL_FIELDS:
            d[f] = bool(d[f])
        return d

    def load_blueprint(self, template_id: int) -> dict:
        t = self.conn.execute("SELECT * FROM templates WHERE id=?", (template_id,)).fetchone()
        if t is None:
            raise ValueError(f"template inexistente: {template_id}")
        slots = [self._row_to_slot(r) for r in self.conn.execute(
            "SELECT * FROM blueprint_slots WHERE template_id=? ORDER BY id", (template_id,))]
        td = dict(t)
        td["metadata_json"] = json.loads(td["metadata_json"]) if td["metadata_json"] else {}
        return {"template": td, "slots": slots}

    def list_templates(self) -> list:
        return [dict(r) for r in self.conn.execute("SELECT * FROM templates ORDER BY id")]

    def get_slot(self, slot_id: int) -> dict:
        r = self.conn.execute("SELECT * FROM blueprint_slots WHERE id=?", (slot_id,)).fetchone()
        if r is None:
            raise ValueError(f"slot inexistente: {slot_id}")
        return self._row_to_slot(r)

    def find_slot(self, slot_key: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM blueprint_slots WHERE slot_key=?",
                              (slot_key,)).fetchone()
        return self._row_to_slot(r) if r else None

    def confirm_slot(self, slot_id: int, product_id: int,
                     price_label: str = "default") -> dict:
        p = self.conn.execute("SELECT id FROM products WHERE id=?", (product_id,)).fetchone()
        if p is None:
            raise ValueError(f"product inexistente: {product_id}")
        self.conn.execute(
            "UPDATE blueprint_slots SET product_id=?, price_label=?, status='confirmed',"
            " updated_at=? WHERE id=?", (product_id, price_label, _now(), slot_id))
        self.conn.commit()
        return self.get_slot(slot_id)

    def ignore_slot(self, slot_id: int) -> dict:
        self.conn.execute(
            "UPDATE blueprint_slots SET status='ignored', updated_at=? WHERE id=?",
            (_now(), slot_id))
        self.conn.commit()
        return self.get_slot(slot_id)

    def export_blueprint_json(self, out_path: str,
                              template_ids: list | None = None) -> str:
        ids = template_ids or [t["id"] for t in self.list_templates()]
        data = {"generated_by": "autocarta.cli_blueprint", "blueprints":
                [self.load_blueprint(tid) for tid in ids]}
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        return out_path


def _dict_rows(cursor) -> list[dict]:
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def backfill_visual_order(conn, template_id=None) -> int:
    """Calcula y guarda ``visual_order`` en BDs ya existentes (idempotente).

    Agrega la columna si falta, ordena cada plantilla con
    ``spatial_order`` (paginas naturales + columnas izquierda->derecha) y
    actualiza las filas. Devuelve cuantos slots actualizo.
    """
    ensure_visual_order_column(conn)
    query = "SELECT id, metadata_json FROM templates"
    params: tuple = ()
    if template_id is not None:
        query += " WHERE id=?"
        params = (int(template_id),)
    updated = 0
    for template in _dict_rows(conn.execute(query, params)):
        slots = _dict_rows(conn.execute(
            "SELECT id, slot_key, page_name, token_start, bbox_json"
            " FROM blueprint_slots WHERE template_id=? ORDER BY id",
            (template["id"],)))
        if not slots:
            continue
        ranks = assign_visual_orders(
            slots, page_width=_page_width(template.get("metadata_json")))
        for slot in slots:
            conn.execute(
                "UPDATE blueprint_slots SET visual_order=? WHERE id=?",
                (ranks.get(_slot_identity(slot)), slot["id"]))
            updated += 1
    conn.commit()
    return updated
