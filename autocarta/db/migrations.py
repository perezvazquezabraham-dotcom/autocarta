"""Migraciones de esquema SQLite versionadas con ``PRAGMA user_version``.

v0/v1 -> v2 (Fase B): columnas portables ``templates.file_name`` y
``templates.rel_path``. Antes de migrar una BD existente en disco se crea un
respaldo automatico junto al archivo (``<bd>.v<version>_<stamp>.bak.sqlite``)
usando ``sqlite3.Connection.backup``. La migracion es idempotente y nunca
pierde filas: solo agrega columnas y rellena ``file_name`` con el basename del
``file_path`` existente (o del ``name`` si ``file_path`` esta vacio).
"""
from __future__ import annotations

import ntpath
import os
import sqlite3
from datetime import datetime, timezone

CURRENT_SCHEMA_VERSION = 2

__all__ = ["CURRENT_SCHEMA_VERSION", "get_schema_version", "migrate"]


def get_schema_version(conn) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _main_db_file(conn):
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return row[2] or None
    return None


def _backup_before_migration(conn, db_file: str, old_version: int) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    backup_path = "%s.v%d_%s.bak.sqlite" % (db_file, old_version, stamp)
    dst = sqlite3.connect(backup_path)
    try:
        conn.backup(dst)
        check = dst.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        dst.close()
    if check != "ok":
        os.remove(backup_path)
        raise RuntimeError("Respaldo previo a migracion corrupto: %s" % backup_path)
    return backup_path


def migrate(conn, db_path=None, make_backup: bool = True) -> dict:
    """Lleva ``conn`` al CURRENT_SCHEMA_VERSION. Devuelve reporte de migracion.

    ``make_backup=False`` omite el respaldo (copias desechables, p. ej. al
    sanitizar una BD para distribucion).
    """
    old = get_schema_version(conn)
    report = {"from_version": old, "to_version": old, "migrated": False,
              "backup_path": None, "added_columns": [], "file_name_populated": 0}
    if old >= CURRENT_SCHEMA_VERSION:
        return report
    db_file = str(db_path) if db_path else _main_db_file(conn)
    if make_backup and db_file and os.path.isfile(db_file):
        report["backup_path"] = _backup_before_migration(conn, db_file, old)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "templates" in tables:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(templates)")}
            for col in ("file_name", "rel_path"):
                if col not in cols:
                    conn.execute("ALTER TABLE templates ADD COLUMN %s TEXT" % col)
                    report["added_columns"].append(col)
            rows = conn.execute(
                "SELECT id, file_path, name, file_name FROM templates").fetchall()
            for r in rows:
                if r[3]:
                    continue
                fname = ntpath.basename(r[1] or "") or ntpath.basename(r[2] or "")
                if fname:
                    conn.execute("UPDATE templates SET file_name=? WHERE id=?",
                                 (fname, r[0]))
                    report["file_name_populated"] += 1
        conn.execute("PRAGMA user_version = %d" % CURRENT_SCHEMA_VERSION)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    report["to_version"] = CURRENT_SCHEMA_VERSION
    report["migrated"] = True
    return report