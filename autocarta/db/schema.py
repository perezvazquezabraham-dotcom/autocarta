"""Esquema SQLite local (WAL + foreign_keys=ON) para el catálogo de cartas.

Los importes monetarios se guardan como ``TEXT`` con la representación exacta
``Decimal`` (p. ej. ``'142.49'``) para no perder precisión en punto flotante.
Las marcas de tiempo son ISO-8601 UTC. ``templates`` / ``price_bindings`` quedan
preparadas (vacías) para la Fase 2.
"""

from __future__ import annotations

import os
import threading


_SCHEMA_LOCK = threading.RLock()
_SCHEMA_READY: dict[str, tuple] = {}


def _schema_identity(conn) -> tuple | None:
    """Identidad estable del archivo; no cambia al editar precios ni historial."""
    path = next((row[2] for row in conn.execute("PRAGMA database_list")
                 if row[1] == "main"), None)
    if not path or path == ":memory:":
        return None
    path = os.path.realpath(os.path.abspath(path))
    try:
        st = os.stat(path)
        schema_cookie = int(conn.execute("PRAGMA schema_version").fetchone()[0])
        user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        return (path, st.st_dev, st.st_ino, schema_cookie, user_version)
    except OSError:
        return (path, None, None, None, None)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS brands (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    code                   TEXT NOT NULL UNIQUE,
    name                   TEXT NOT NULL,
    default_rounding_rule  TEXT NOT NULL DEFAULT 'psychological_mvc',
    created_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS variants (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    brand_id     INTEGER NOT NULL REFERENCES brands(id) ON DELETE CASCADE,
    code         TEXT NOT NULL,
    name         TEXT NOT NULL,
    folder_hint  TEXT,
    UNIQUE (brand_id, code)
);

CREATE TABLE IF NOT EXISTS menus (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    variant_id  INTEGER NOT NULL REFERENCES variants(id) ON DELETE CASCADE,
    code        TEXT NOT NULL,
    name        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (variant_id, code)
);

CREATE TABLE IF NOT EXISTS products (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    brand_id        INTEGER NOT NULL REFERENCES brands(id) ON DELETE CASCADE,
    menu_type       TEXT NOT NULL,
    section         TEXT NOT NULL DEFAULT '',
    canonical_name  TEXT NOT NULL,
    display_name    TEXT NOT NULL,
    portion         TEXT,
    notes           TEXT,
    is_active       INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (brand_id, menu_type, section, canonical_name)
);

CREATE TABLE IF NOT EXISTS product_prices (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id         INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    variant_id         INTEGER NOT NULL REFERENCES variants(id) ON DELETE CASCADE,
    price_label        TEXT NOT NULL DEFAULT 'default',
    current_price      TEXT,
    raw_excel_price    TEXT,
    final_price        TEXT,
    cost_amount        TEXT,
    cost_pct           TEXT,
    increment_pct      TEXT,
    active_in_variant  INTEGER NOT NULL DEFAULT 1,
    updated_at         TEXT NOT NULL,
    UNIQUE (product_id, variant_id, price_label)
);

CREATE TABLE IF NOT EXISTS change_batches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type     TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    metadata_json   TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL,
    rolled_back_at  TEXT
);

CREATE TABLE IF NOT EXISTS price_history (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id          INTEGER NOT NULL REFERENCES change_batches(id) ON DELETE CASCADE,
    product_price_id  INTEGER NOT NULL,
    old_price         TEXT,
    new_price         TEXT,
    old_raw_price     TEXT,
    new_raw_price     TEXT,
    change_type       TEXT NOT NULL,
    before_state      TEXT,
    after_state       TEXT,
    product_created   INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_history_batch ON price_history(batch_id);
CREATE INDEX IF NOT EXISTS idx_prices_variant ON product_prices(variant_id);
CREATE INDEX IF NOT EXISTS idx_products_brand_menu ON products(brand_id, menu_type);

CREATE TABLE IF NOT EXISTS templates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    brand_id    INTEGER REFERENCES brands(id) ON DELETE CASCADE,
    variant_id  INTEGER REFERENCES variants(id) ON DELETE CASCADE,
    menu_type   TEXT,
    name        TEXT NOT NULL,
    file_path   TEXT,
    file_name   TEXT,
    rel_path    TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_bindings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id  INTEGER NOT NULL REFERENCES templates(id) ON DELETE CASCADE,
    product_id   INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    price_label  TEXT NOT NULL DEFAULT 'default',
    layer_hint   TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (template_id, product_id, price_label)
);

-- Fase 2: slots de blueprint (aditivo; no altera tablas de Fase 1).
CREATE TABLE IF NOT EXISTS blueprint_slots (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id          INTEGER NOT NULL REFERENCES templates(id) ON DELETE CASCADE,
    slot_key             TEXT NOT NULL,
    page_name            TEXT NOT NULL DEFAULT '',
    layer_index          INTEGER NOT NULL,
    layer_path           TEXT NOT NULL,
    layer_name           TEXT NOT NULL DEFAULT '',
    layer_visible        INTEGER NOT NULL DEFAULT 1,
    is_inline            INTEGER NOT NULL DEFAULT 0,
    line_index           INTEGER NOT NULL DEFAULT 0,
    token_start          INTEGER NOT NULL,
    token_end            INTEGER NOT NULL,
    amount_start         INTEGER NOT NULL,
    amount_end           INTEGER NOT NULL,
    prefix               TEXT NOT NULL DEFAULT '',
    original_token       TEXT NOT NULL,
    original_amount      TEXT NOT NULL,
    suffix               TEXT NOT NULL DEFAULT '',
    expected_line_context TEXT NOT NULL DEFAULT '',
    layer_text_sha256    TEXT NOT NULL DEFAULT '',
    matched_dish_text    TEXT NOT NULL DEFAULT '',
    dish_layer_path      TEXT NOT NULL DEFAULT '',
    product_id           INTEGER REFERENCES products(id) ON DELETE SET NULL,
    price_label          TEXT NOT NULL DEFAULT 'default',
    confidence           REAL NOT NULL DEFAULT 0.0,
    status               TEXT NOT NULL DEFAULT 'unmatched',
    candidates_json      TEXT NOT NULL DEFAULT '[]',
    bbox_json            TEXT NOT NULL DEFAULT '{}',
    visual_order         INTEGER,
    updated_at           TEXT NOT NULL,
    UNIQUE (template_id, slot_key)
);
CREATE INDEX IF NOT EXISTS idx_bp_slots_template ON blueprint_slots(template_id);
CREATE INDEX IF NOT EXISTS idx_bp_slots_status ON blueprint_slots(status);
CREATE INDEX IF NOT EXISTS idx_bp_slots_product ON blueprint_slots(product_id);

-- Cola duradera de operaciones de arte aprobadas (patrón outbox, A2).
CREATE TABLE IF NOT EXISTS pending_art_ops (
    op_id        TEXT PRIMARY KEY,
    dedupe_key   TEXT UNIQUE NOT NULL,
    brand_id     INTEGER,
    variant_id   INTEGER,
    template_id  INTEGER,
    op_type      TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',
    created_at   TEXT NOT NULL,
    applied_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_pending_art_status ON pending_art_ops(status);
CREATE INDEX IF NOT EXISTS idx_pending_art_template ON pending_art_ops(template_id, status);
"""


def ensure_pending_art_ops_table(conn) -> None:
    """Migración aditiva idempotente: tabla ``pending_art_ops`` (A2)."""
    from .art_ops import ensure_pending_art_ops_table as _ensure

    _ensure(conn)


def ensure_visual_order_column(conn) -> bool:
    """Migracion aditiva idempotente: ``blueprint_slots.visual_order``.

    Las BD viejas no reciben la columna via ``CREATE TABLE IF NOT EXISTS``;
    aqui se agrega con ``ALTER TABLE`` solo si falta. Devuelve True si la
    agrego en esta llamada.
    """
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "blueprint_slots" not in tables:
        return False
    cols = {r[1] for r in conn.execute("PRAGMA table_info(blueprint_slots)")}
    if "visual_order" in cols:
        return False
    conn.execute("ALTER TABLE blueprint_slots ADD COLUMN visual_order INTEGER")
    return True


def init_db(conn) -> None:
    """Crea el esquema (idempotente), activa WAL + claves foráneas y migra.

    Las BD existentes en versiones anteriores se migran al
    ``CURRENT_SCHEMA_VERSION`` de ``db.migrations`` (con respaldo automatico
    previo si la BD vive en disco).
    """
    from .migrations import migrate

    identity = _schema_identity(conn)
    with _SCHEMA_LOCK:
        if identity is not None and _SCHEMA_READY.get(identity[0]) == identity:
            # Ambas son por conexión; WAL/DDL/migraciones ya quedaron listos.
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=NORMAL")
            return
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA_SQL)
        ensure_visual_order_column(conn)
        ensure_pending_art_ops_table(conn)
        conn.commit()
        migrate(conn)
        if identity is not None:
            _SCHEMA_READY[identity[0]] = _schema_identity(conn) or identity
