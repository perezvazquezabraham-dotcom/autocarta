"""Cola duradera de operaciones de arte pendientes (patrón outbox).

Las correcciones de texto y bajas de platillo aprobadas por el usuario se
guardan en SQLite (``pending_art_ops``) en la misma transacción que los
cambios del catálogo, sobreviven reinicios y se marcan ``applied`` solo
cuando una exportación editable las aplicó de verdad. Re-encolar la misma
operación (mismo ``dedupe_key``) es idempotente: una operación ya aplicada
no resucita salvo re-encolado explícito (``reactivate_applied=True``, solo
desde la aprobación manual del Revisor).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone

__all__ = [
    "PENDING_ART_OPS_SQL",
    "ensure_pending_art_ops_table",
    "make_dedupe_key",
    "make_op_id",
    "enqueue_pending_art_ops",
    "list_pending_art_ops",
    "mark_art_ops_applied",
    "replace_pending_art_ops",
]

PENDING_ART_OPS_SQL = """
CREATE TABLE IF NOT EXISTS pending_art_ops (
    op_id       TEXT PRIMARY KEY,
    dedupe_key  TEXT UNIQUE NOT NULL,
    brand_id    INTEGER,
    variant_id  INTEGER,
    template_id INTEGER,
    op_type     TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    created_at  TEXT NOT NULL,
    applied_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_pending_art_status ON pending_art_ops(status);
CREATE INDEX IF NOT EXISTS idx_pending_art_template ON pending_art_ops(template_id, status);
"""

# Claves volátiles que no distinguen una decisión de otra.
_VOLATILE_KEYS = ("op_id", "pending_op_id", "dedupe_key", "reflow")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str)


def _table_exists(conn) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table'"
            " AND name='pending_art_ops'").fetchone() is not None
    except sqlite3.Error:
        return False


def ensure_pending_art_ops_table(conn) -> None:
    """Crea la tabla si falta (idempotente, para BDs existentes). No commitea.

    Sentencia a sentencia con ``execute`` (nunca ``executescript``, que
    commitea la transacción abierta y rompería la atomicidad del caller).
    """
    for statement in PENDING_ART_OPS_SQL.split(";"):
        statement = statement.strip()
        if statement:
            conn.execute(statement)


def make_dedupe_key(op_type: str, payload: dict | None,
                    template_id: int | None = None) -> str:
    """Clave determinista de una operación (misma decisión -> misma clave)."""
    payload = payload if isinstance(payload, dict) else {}
    tid = template_id if template_id is not None else payload.get("template_id")
    if op_type == "text_fix" and payload.get("layer_index") is not None:
        ident = {
            "t": tid, "l": payload.get("layer_index"),
            "s": payload.get("start"), "e": payload.get("end"),
            "o": payload.get("old"),
            "k": "dish_addition" if payload.get("kind") == "dish_addition" else "text",
            "p": payload.get("layer_path") or "",
        }
    elif op_type == "dish_removal" and (
            payload.get("layer_index") is not None
            or payload.get("dish_name") or payload.get("id")):
        ident = {
            "t": tid, "m": payload.get("mode"), "l": payload.get("layer_index"),
            "ord": payload.get("ordinal"), "d": payload.get("dish_name"),
            "pg": payload.get("page"), "id": payload.get("id"),
        }
    else:
        ident = {k: v for k, v in payload.items() if k not in _VOLATILE_KEYS}
        ident["__t"] = tid
    digest = hashlib.sha256(_canonical(ident).encode("utf-8")).hexdigest()
    return "%s:%s:%s" % (op_type, tid if tid is not None else "", digest[:32])


def make_op_id(dedupe_key: str) -> str:
    digest = hashlib.sha256(str(dedupe_key).encode("utf-8")).hexdigest()
    return "art_" + digest[:24]


def _row_to_dict(row) -> dict:
    data = dict(row)
    raw = data.pop("payload_json", "{}")
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    data["payload"] = payload
    return data


def _normalize_op(op: dict) -> dict:
    if not isinstance(op, dict):
        raise ValueError("operación de arte inválida")
    op_type = str(op.get("op_type") or op.get("type") or "")
    payload = op.get("payload")
    if not isinstance(payload, dict) and isinstance(op.get("payload_json"), str):
        try:
            payload = json.loads(op["payload_json"])
        except ValueError:
            payload = {}
    if not isinstance(payload, dict):
        payload = {}
    template_id = op.get("template_id")
    if template_id is None:
        template_id = payload.get("template_id")
    return {
        "op_type": op_type,
        "payload": dict(payload),
        "template_id": template_id,
        "brand_id": op.get("brand_id"),
        "variant_id": op.get("variant_id"),
        "dedupe_key": op.get("dedupe_key"),
        "op_id": op.get("op_id"),
    }


def enqueue_pending_art_ops(conn, ops, *, reactivate_applied: bool = False) -> list:
    """Inserta/actualiza operaciones sin duplicar. No commitea.

    Existente ``pending``: actualiza el payload conservando ``op_id``.
    Existente ``applied``: se deja intacto (reintentar no re-aplica) salvo
    ``reactivate_applied=True`` (nueva decisión explícita del usuario).
    Devuelve las filas resultantes, en el orden de entrada.
    """
    ensure_pending_art_ops_table(conn)
    now = _now()
    results = []
    for raw_op in ops or []:
        op = _normalize_op(raw_op)
        if op["op_type"] not in ("text_fix", "dish_removal"):
            continue
        payload = op["payload"]
        if op["template_id"] is not None and payload.get("template_id") is None:
            payload["template_id"] = op["template_id"]
        dedupe = op["dedupe_key"] or make_dedupe_key(
            op["op_type"], payload, op["template_id"])
        op_id = op["op_id"] or make_op_id(dedupe)
        payload_json = _canonical(payload)
        existing = conn.execute(
            "SELECT * FROM pending_art_ops WHERE dedupe_key=?", (dedupe,)).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO pending_art_ops (op_id, dedupe_key, brand_id, variant_id,"
                " template_id, op_type, payload_json, status, created_at, applied_at)"
                " VALUES (?,?,?,?,?,?,?,'pending',?,NULL)",
                (op_id, dedupe, op["brand_id"], op["variant_id"], op["template_id"],
                 op["op_type"], payload_json, now))
        elif existing["status"] == "applied" and not reactivate_applied:
            pass  # Ya aplicada: jamás resucitar por un reintento automático.
        elif existing["status"] == "applied":
            conn.execute(
                "UPDATE pending_art_ops SET payload_json=?, template_id=?, brand_id=?,"
                " variant_id=?, status='pending', created_at=?, applied_at=NULL"
                " WHERE dedupe_key=?",
                (payload_json, op["template_id"], op["brand_id"], op["variant_id"],
                 now, dedupe))
        else:
            conn.execute(
                "UPDATE pending_art_ops SET payload_json=?, template_id=?,"
                " brand_id=COALESCE(?, brand_id), variant_id=COALESCE(?, variant_id)"
                " WHERE dedupe_key=?",
                (payload_json, op["template_id"], op["brand_id"], op["variant_id"],
                 dedupe))
        row = conn.execute(
            "SELECT * FROM pending_art_ops WHERE dedupe_key=?", (dedupe,)).fetchone()
        if row is not None:
            results.append(_row_to_dict(row))
    return results


def list_pending_art_ops(conn, brand_id=None, template_ids=None,
                         status: str = "pending") -> list:
    """Filas (con ``payload`` ya parseado) filtradas; BD sin tabla -> []."""
    if not _table_exists(conn):
        return []
    sql = "SELECT * FROM pending_art_ops WHERE status=?"
    params: list = [status]
    if brand_id is not None:
        sql += " AND brand_id=?"
        params.append(brand_id)
    tids = [int(t) for t in template_ids] if template_ids else None
    if tids is not None:
        if not tids:
            return []
        sql += " AND template_id IN (%s)" % ",".join("?" for _ in tids)
        params.extend(tids)
    sql += " ORDER BY created_at, op_id"
    return [_row_to_dict(r) for r in conn.execute(sql, params).fetchall()]


def mark_art_ops_applied(conn, op_ids) -> int:
    """Marca como aplicadas solo las filas aún ``pending``. No commitea."""
    ids = [str(i) for i in (op_ids or []) if i]
    if not ids or not _table_exists(conn):
        return 0
    marks = ",".join("?" for _ in ids)
    cur = conn.execute(
        "UPDATE pending_art_ops SET status='applied', applied_at=?"
        " WHERE status='pending' AND op_id IN (%s)" % marks,
        (_now(), *ids))
    return int(cur.rowcount or 0)


def replace_pending_art_ops(conn, ops) -> list:
    """Deja la cola pendiente exactamente como ``ops`` (aprobación manual).

    Las altas de Excel (``kind='dish_addition'``) no se borran aquí: vienen
    de otra pestaña/decisión y desmarcar en el Revisor no debe cancelarlas.
    Re-encolar una op ya aplicada cuenta como decisión nueva explícita.
    No commitea; devuelve todas las pendientes resultantes.
    """
    rows = enqueue_pending_art_ops(conn, ops, reactivate_applied=True)
    keep = {r["dedupe_key"] for r in rows if r["status"] == "pending"}
    for row in list_pending_art_ops(conn, status="pending"):
        if row["dedupe_key"] in keep:
            continue
        if (row.get("payload") or {}).get("kind") == "dish_addition":
            continue
        conn.execute(
            "DELETE FROM pending_art_ops WHERE op_id=? AND status='pending'",
            (row["op_id"],))
    return list_pending_art_ops(conn, status="pending")
