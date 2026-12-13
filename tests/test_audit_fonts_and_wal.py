"""Ola 4B: firma F1 de fuentes, higiene SQLite/WAL y propagación Excel."""

from __future__ import annotations

import os
import sqlite3
from decimal import Decimal

from autocarta.db.repository import CatalogRepository
from autocarta.db.schema import init_db
from autocarta.excel.importer import canonical_name
from autocarta.inspector import fonts_check
from autocarta import preview_engine as PE
from autocarta.webview_bridge import AutoCartaBridge

NOW = "2026-11-24T00:00:00+00:00"


# --------------------------------------------------------------------------- #
# F1: sobrescribir un .ttf in-place cambia la firma rápida
# --------------------------------------------------------------------------- #
def test_fast_fonts_signature_detects_inplace_overwrite(tmp_path, monkeypatch):
    fonts_dir = tmp_path / "Fonts"
    fonts_dir.mkdir()
    font = fonts_dir / "Fake.ttf"
    font.write_bytes(b"fakefont-v1")
    monkeypatch.setattr(fonts_check, "_base_font_dirs", lambda: [str(fonts_dir)])
    monkeypatch.setattr(fonts_check, "_registry_cache_signature", lambda: ("t",))

    sig1 = fonts_check.fast_fonts_signature()
    base_ns = 1_700_000_000 * 1_000_000_000
    # Mismo nombre, contenido/tamaño distintos y mtime_ns nuevo.
    font.write_bytes(b"fakefont-v2-with-more-bytes")
    os.utime(font, ns=(base_ns, base_ns + 5_000_000_000))
    sig2 = fonts_check.fast_fonts_signature()
    assert sig2 != sig1

    # Mismo tamaño, solo cambia mtime_ns: también debe invalidar.
    font.write_bytes(b"X" * len(b"fakefont-v2-with-more-bytes"))
    os.utime(font, ns=(base_ns, base_ns + 65_000_000_000))
    assert fonts_check.fast_fonts_signature() != sig2


# --------------------------------------------------------------------------- #
# SQLite/WAL: busy_timeout y snapshot consistente sin tx abierta
# --------------------------------------------------------------------------- #
def test_repository_busy_timeout_read_and_write(tmp_path):
    db = str(tmp_path / "catalog.sqlite")
    repo = CatalogRepository(db)
    try:
        assert repo.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        repo.close()
    ro = CatalogRepository.open_readonly(db)
    try:
        assert ro.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        ro.close()


def _snapshot_db(path):
    conn = sqlite3.connect(str(path))
    try:
        init_db(conn)
        brand_id = conn.execute(
            "INSERT INTO brands (code, name, created_at) VALUES ('MVC','Mi Viejo Café',?)",
            (NOW,)).lastrowid
        variant_id = conn.execute(
            "INSERT INTO variants (brand_id, code, name) VALUES (?,'puebla','Puebla')",
            (brand_id,)).lastrowid
        pid = conn.execute(
            "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
            " display_name, portion, is_active, created_at, updated_at)"
            " VALUES (?,?,'',?,?,NULL,1,?,?)",
            (brand_id, "desayunos", canonical_name("Chilaquiles"), "Chilaquiles",
             NOW, NOW)).lastrowid
        conn.execute(
            "INSERT INTO product_prices (product_id, variant_id, price_label,"
            " current_price, final_price, active_in_variant, updated_at)"
            " VALUES (?,?,'default','90','90',1,?)", (pid, variant_id, NOW))
        conn.commit()
    finally:
        conn.close()
    return pid, variant_id


def test_page_snapshot_consistent_and_leaves_no_open_transaction(tmp_path):
    db = tmp_path / "catalog.sqlite"
    pid, variant_id = _snapshot_db(db)
    manifest = {"template": {"id": 4242}}  # sin fila en templates: slots del manifest
    slot = {"slot_key": "s1", "product_id": pid, "price_label": "default",
            "layer_index": 10}
    page = {"slug": "pag1", "name": "Pag 1", "price_layers": [
        {"layer_index": 10, "style_runs": [], "slots": [slot]}]}

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        assert not conn.in_transaction
        snap = PE._page_snapshot(
            str(db), ("mk",), manifest, page, variant_id, None, ("bg",),
            db_conn=conn)
        assert snap["prices"] == {(pid, "default"): Decimal("90")}
        # La transacción de lectura propia se cerró (ROLLBACK en finally).
        assert not conn.in_transaction
        snap2 = PE._page_snapshot(
            str(db), ("mk",), manifest, page, variant_id, None, ("bg",),
            db_conn=conn)
        assert snap2["page_hash"] == snap["page_hash"]
        assert not conn.in_transaction
    finally:
        conn.close()

    # Ruta sin conexión compartida (la conexión propia se cierra sola).
    snap3 = PE._page_snapshot(
        str(db), ("mk",), manifest, page, variant_id, None, ("bg",))
    assert snap3["page_hash"] == snap["page_hash"]

    preview_conn = PE._preview_connection(str(db))
    try:
        assert preview_conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        preview_conn.close()


# --------------------------------------------------------------------------- #
# Puente Excel: propagación intacta y aceptación de decisiones 2A
# --------------------------------------------------------------------------- #
def _bridge_db(path):
    conn = sqlite3.connect(str(path))
    try:
        init_db(conn)
        brand_id = conn.execute(
            "INSERT INTO brands (code, name, created_at) VALUES ('MVC','Mi Viejo Café',?)",
            (NOW,)).lastrowid
        variant_id = conn.execute(
            "INSERT INTO variants (brand_id, code, name) VALUES (?,'puebla','Puebla')",
            (brand_id,)).lastrowid
        ids = {}
        for name, price in (("Chilaquiles", 90), ("Huevos rancheros", 120),
                            ("Enchiladas", 140)):
            pid = conn.execute(
                "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
                " display_name, portion, is_active, created_at, updated_at)"
                " VALUES (?,?,'',?,?,NULL,1,?,?)",
                (brand_id, "desayunos", canonical_name(name), name, NOW, NOW)).lastrowid
            conn.execute(
                "INSERT INTO product_prices (product_id, variant_id, price_label,"
                " current_price, final_price, active_in_variant, updated_at)"
                " VALUES (?,?,'default',?,?,1,?)",
                (pid, variant_id, str(price), str(price), NOW))
            ids[name] = pid
        conn.commit()
    finally:
        conn.close()
    return brand_id, variant_id, ids


def _final_price(db_path, product_id):
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT final_price FROM product_prices WHERE product_id=?",
            (product_id,)).fetchone()[0]
    finally:
        conn.close()


def test_bridge_excel_propagates_rejected_and_accepts_decisions(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    db = tmp_path / "catalog.sqlite"
    _bid, variant_id, ids = _bridge_db(db)
    bridge = AutoCartaBridge(
        workspace_dir=str(workspace), db_path=str(db),
        compiled_root=str(tmp_path / "compiled"),
        exports_root=str(tmp_path / "exports"))

    result = bridge.apply_excel_sync({
        # 90 -> 1 sin confirmar: outlier rechazado, no pisa la BD.
        "price_updates": [{"product_id": ids["Chilaquiles"], "new_price": 1}],
        # Segunda asignación al mismo producto: rechazada, la primera aplica.
        "ambiguous_resolutions": [
            {"product_id": ids["Huevos rancheros"], "row_id": "r1",
             "excel_price": 130},
            {"product_id": ids["Huevos rancheros"], "row_id": "r2",
             "excel_price": 131},
        ],
    }, brand_code="MVC", variant_id=variant_id)

    assert result["ok"] is True
    assert result["rejected_outliers"]
    assert result["rejected_outliers"][0]["product_id"] == ids["Chilaquiles"]
    assert result["outliers_rejected_count"] == 1
    assert result["rejected_ambiguous_resolutions"]
    assert result["rejected_ambiguous_resolutions"][0]["reason"] == (
        "duplicate_product_assignment")
    assert _final_price(db, ids["Chilaquiles"]) == "90"
    assert _final_price(db, ids["Huevos rancheros"]) == "130"

    # confirm_outliers dentro de decisions: el extremo ya confirmado aplica.
    confirmed = bridge.apply_excel_sync({
        "price_updates": [{"product_id": ids["Chilaquiles"], "new_price": 1}],
        "confirm_outliers": [ids["Chilaquiles"]],
    }, brand_code="MVC", variant_id=variant_id)
    assert confirmed["ok"] is True
    assert confirmed["rejected_outliers"] == []
    assert _final_price(db, ids["Chilaquiles"]) == "1"

    # También como kwargs del puente (forma que puede usar la UI).
    via_kwargs = bridge.apply_excel_sync(
        {}, brand_code="MVC", variant_id=variant_id,
        ambiguous_resolutions=[{"product_id": ids["Enchiladas"]}],
        confirm_outliers=True)
    assert via_kwargs["ok"] is True
    assert via_kwargs["rejected_ambiguous_resolutions"]
    assert via_kwargs["rejected_ambiguous_resolutions"][0]["reason"] == (
        "invalid_resolution")


def test_bridge_excel_preview_and_inspect_propagate_meta(tmp_path):
    from openpyxl import Workbook

    workspace = tmp_path / "ws"
    workspace.mkdir()
    db = tmp_path / "catalog.sqlite"
    _bid, variant_id, _ids = _bridge_db(db)
    bridge = AutoCartaBridge(
        workspace_dir=str(workspace), db_path=str(db),
        compiled_root=str(tmp_path / "compiled"),
        exports_root=str(tmp_path / "exports"))

    xlsx = tmp_path / "carta.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "desayunos"
    ws.append(["Cantidad", "Producto", "Precio actual", "% costo", "$ costo",
               "% util", "$ util", "Incremento %", "$ incremento",
               "Precio final", "Notas"])
    ws.append(["1", "Chilaquiles", 99, None, None, None, None, None, None, 99, ""])
    wb.save(xlsx)

    inspected = bridge.inspect_excel_sync_sheets(
        str(xlsx), brand_code="MVC", variant_name="Puebla")
    assert inspected["ok"] is True
    assert "sheet_meta" in inspected
    assert "excluded_no_price_count" in inspected

    preview = bridge.preview_excel_sync(
        str(xlsx), selected_sheets=[{"sheet_name": "desayunos",
                                     "menu_type": "desayunos"}],
        brand_code="MVC", variant_id=variant_id)
    assert preview["ok"] is True
    assert "sheet_meta" in preview
    assert preview["ambiguous_matches"] == []
    assert preview["excluded_no_price_count"] == 0
