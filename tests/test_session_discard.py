"""Checkpoint de sesión, descarte al cerrar y compilación segura de fondos."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from decimal import Decimal
from pathlib import Path

import pytest

from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge


@pytest.fixture
def priced_bridge():
    """BD con un producto a $100 creada ANTES de iniciar el bridge."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ws = Path(tmp)
        db = ws / "data" / "autocarta.sqlite"
        comp = ws / "compiled"
        db.parent.mkdir(parents=True, exist_ok=True)
        comp.mkdir(parents=True, exist_ok=True)

        repo = CatalogRepository(str(db))
        try:
            brand_id = repo.ensure_brand("MCP", "Café Plaza")
            variant_id = repo.ensure_variant(brand_id, "Puebla", "Puebla")
            cur = repo.conn.execute(
                "INSERT INTO products(brand_id,menu_type,section,canonical_name,"
                "display_name,portion,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,datetime('now'),datetime('now'))",
                (brand_id, "desayunos", "General", "Café con Leche",
                 "Café con Leche", ""))
            product_id = int(cur.lastrowid)
            price_id = int(repo.insert_price(
                product_id, variant_id, "default", active=1,
                current_price="100", raw_excel_price="100", final_price="100"))
            repo.conn.commit()
        finally:
            repo.close()

        bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db),
                                 compiled_root=str(comp))
        yield bridge, str(db), str(ws), price_id


def _final_price(db, price_id):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT final_price FROM product_prices WHERE id=?", (price_id,)
        ).fetchone()[0]
    finally:
        conn.close()


def test_discard_changes_restores_exact_session_start_price(priced_bridge):
    bridge, db, _ws, price_id = priced_bridge
    assert bridge._session_checkpoint_path
    assert os.path.isfile(bridge._session_checkpoint_path)
    assert Decimal(_final_price(db, price_id)) == Decimal("100")

    edited = bridge.edit_cell(price_id, "155")
    assert edited["ok"] is True, edited
    assert bridge._session_dirty is True
    assert Decimal(_final_price(db, price_id)) == Decimal("155")

    result = bridge.confirm_app_close(discard_changes=True)
    assert result == {"ok": True, "discarded": True}
    assert bridge._allow_close is True
    assert bridge._session_dirty is False
    assert not os.path.isfile(bridge._session_checkpoint_path)
    assert Decimal(_final_price(db, price_id)) == Decimal("100")


def test_close_without_discard_keeps_the_edits(priced_bridge):
    bridge, db, _ws, price_id = priced_bridge
    edited = bridge.edit_cell(price_id, "155")
    assert edited["ok"] is True, edited
    assert bridge._session_dirty is True

    result = bridge.confirm_app_close(discard_changes=False)
    assert result == {"ok": True, "discarded": False}
    assert bridge._allow_close is True
    assert not os.path.isfile(bridge._session_checkpoint_path)
    assert Decimal(_final_price(db, price_id)) == Decimal("155")


def test_compile_backgrounds_refuses_while_photoshop_is_running(priced_bridge, monkeypatch):
    bridge, _db, _ws, _pid = priced_bridge
    monkeypatch.setattr(
        "autocarta.safety.detect_photoshop_installations",
        lambda *_a, **_kw: [{"exists": True, "name": "Photoshop 2026", "exe_path": "Photoshop.exe",
                             "year": 2026, "source": "env"}])
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [1234])

    result = bridge.compile_template_backgrounds(1, engine="photoshop")
    assert result["ok"] is False
    assert "Cierra Photoshop" in result["error"]


def test_compile_backgrounds_reports_missing_photoshop(priced_bridge, monkeypatch):
    bridge, _db, _ws, _pid = priced_bridge
    monkeypatch.setattr(
        "autocarta.safety.detect_photoshop_installations",
        lambda *_a, **_kw: [{"exists": False, "name": "Photoshop", "exe_path": "x"}])

    result = bridge.compile_template_backgrounds(1, engine="photoshop")
    assert result["ok"] is False
    assert "no está instalado" in result["error"]


def test_export_import_project_file_updates_recent_projects(priced_bridge):
    bridge, _db, ws, _pid = priced_bridge
    exported = bridge.export_project_file("mcp")
    assert exported["ok"] is True, exported
    assert os.path.isfile(exported["path"])

    imported = bridge.import_project_file(exported["path"])
    assert imported["ok"] is True, imported
    assert imported["brand_code"] == "MCP_2"

    with open(os.path.join(ws, "config.json"), encoding="utf-8") as fh:
        config = json.load(fh)
    assert config["recent_projects"][0]["brand_code"] == "MCP_2"
