"""Paquete 1 v1.19.1: backend.

Cubre:
  * BUG-01: exportar TIF editable con Photoshop abierto ya no bloquea; se usa
    ``keep_open=True``. La compilación multipágina (o un exportador viejo sin
    ``keep_open``) conserva el bloqueo seguro.
  * BUG-02: Undo de un alta de producto borra products+product_prices y el Redo
    los reconstruye sin error de llave foránea.
  * BUG-12: Undo/Redo de renombrar conserva ``canonical_name`` normalizado.
  * BUG-06: borrar plantilla/marca limpia ``portion_edits`` y carpetas
    ``compiled/`` huérfanas sin tocar las activas; la importación con
    ``overwrite=True`` limpia lo viejo; ``_prune_fullres_cache`` respeta el LRU
    y ``get_cache_stats``/``cleanup_caches`` solo liberan lo huérfano.
"""
from __future__ import annotations

import json
import os
import sqlite3

import numpy as np
from PIL import Image

from autocarta.db.repository import CatalogRepository
from autocarta.links_model import ensure_links_table
from autocarta.portion_edit import ensure_portion_edits_table
from autocarta.project_archive import export_project_archive, import_project_archive
from autocarta.webview_bridge import (
    AutoCartaBridge,
    _friendly_error,
    _prune_fullres_cache,
)


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #
def _seed_bridge(tmp_path, name="ws"):
    ws = tmp_path / name
    db = ws / "data" / "autocarta.sqlite"
    compiled = ws / "compiled"
    compiled.mkdir(parents=True)
    os.makedirs(str(db.parent), exist_ok=True)
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("TEST", "Test")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        repo.conn.commit()
    finally:
        repo.close()
    conn = sqlite3.connect(str(db))
    try:
        ensure_links_table(conn)
        ensure_portion_edits_table(conn)
        conn.commit()
    finally:
        conn.close()
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db),
                             compiled_root=str(compiled),
                             exports_root=str(ws / "exports"))
    return bridge, brand_id, variant_id, ws


def _insert_template(bridge, brand_id, variant_id, name, menu_type="comidas"):
    repo = CatalogRepository(bridge.db_path)
    try:
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path,"
            " metadata_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (brand_id, variant_id, menu_type, name, "",
             "{}", "2026-11-22T00:00:00Z"))
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()
    return tid


def _write_manifest(compiled_root, relative_dir, template_id, pages=1):
    folder = os.path.join(str(compiled_root), relative_dir.replace("/", os.sep))
    os.makedirs(folder, exist_ok=True)
    manifest = {
        "generated_by": "autocarta.exporter.native_compositor",
        "dpi": 300.0,
        "template": {"id": template_id, "name": os.path.basename(folder)},
        "pages": [{"name": "Pag %d" % (i + 1), "slug": "pag_%d" % (i + 1)}
                  for i in range(pages)],
    }
    with open(os.path.join(folder, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)
    return folder


def _insert_portion_edit(db_path, template_id):
    conn = sqlite3.connect(str(db_path))
    try:
        ensure_portion_edits_table(conn)
        conn.execute(
            "INSERT INTO portion_edits(template_id, product_id, page_name, layer_index,"
            " token_start, token_end, original_text, new_text)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (template_id, 1, "Pag 1", 0, 0, 4, "Sopa", "Sopas"))
        conn.commit()
    finally:
        conn.close()


def _count_rows(db_path, table, column, value):
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM %s WHERE %s=?" % (table, column), (value,)).fetchone()[0]
    finally:
        conn.close()


def _product_names(db_path, product_id):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT display_name, canonical_name FROM products WHERE id=?",
            (product_id,)).fetchone()
        return (row["display_name"], row["canonical_name"]) if row else None
    finally:
        conn.close()


def _bridge_with_template(tmp_path, monkeypatch):
    bridge, brand_id, variant_id, ws = _seed_bridge(tmp_path)
    master = ws / "master.tif"
    Image.fromarray(np.full((60, 80, 4), 10, dtype=np.uint8), mode="CMYK").save(
        str(master), format="TIFF")
    tid = _insert_template(bridge, brand_id, variant_id, "Carta Test")
    repo = CatalogRepository(bridge.db_path)
    try:
        repo.conn.execute("UPDATE templates SET file_path=? WHERE id=?",
                          (str(master), tid))
        repo.conn.commit()
    finally:
        repo.close()
    exe = ws / "PhotoshopPortable" / "Photoshop.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    bridge.set_photoshop_exe(str(exe))
    monkeypatch.setattr(
        "autocarta.doctor.run_doctor",
        lambda *a, **k: {"ok": True, "errors": [], "warnings": [], "counts": {}})
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [1234])
    return bridge, tid


def _fake_keep_open_export(captured):
    def _fake(source_tif, db_path, template_id, out_dir, keep_open=None, **kwargs):
        captured["keep_open"] = keep_open
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, "editable.tif")
        with open(path, "wb") as fh:
            fh.write(b"II*\x00")
        return {"ok": True, "editable_tiff": path}

    return _fake


# --------------------------------------------------------------------------- #
# BUG-01                                                                      #
# --------------------------------------------------------------------------- #
def test_photoshop_open_exports_editable_with_keep_open(tmp_path, monkeypatch):
    bridge, tid = _bridge_with_template(tmp_path, monkeypatch)
    captured = {}
    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _fake_keep_open_export(captured))

    res = bridge.export_formats(
        [tid], "General",
        formats={"tif_editable": True, "jpg": False, "pdf_cmyk": False},
        output_dir=str(tmp_path / "salida"))
    assert res["ok"] is True, res
    assert captured.get("keep_open") is True, captured
    assert "Cierra Photoshop" not in (res.get("error") or "")
    assert any("keep_open" in w for w in res["warnings"]), res["warnings"]


def test_multipage_compile_still_blocks_with_photoshop_running(tmp_path, monkeypatch):
    bridge, tid = _bridge_with_template(tmp_path, monkeypatch)
    manifest_dir = _write_manifest(bridge.compiled_root, "carta_test", tid, pages=2)
    with open(os.path.join(manifest_dir, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    manifest["generated_by"] = "autocarta.onboarding"
    with open(os.path.join(manifest_dir, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh)
    repo = CatalogRepository(bridge.db_path)
    try:
        repo.conn.execute(
            "UPDATE templates SET metadata_json=? WHERE id=?",
            (json.dumps({"compiled_manifest": "carta_test/manifest.json"}), tid))
        repo.conn.commit()
    finally:
        repo.close()

    res = bridge.export_formats(
        [tid], "General", formats={"jpg": True, "pdf_cmyk": False})
    assert res["ok"] is False, res
    assert res["blocked"] is True, res
    assert res["engine_used"] == "none", res
    assert "Cierra Photoshop" in res["error"]


# --------------------------------------------------------------------------- #
# BUG-02 / BUG-12                                                             #
# --------------------------------------------------------------------------- #
def test_redo_of_new_product_restores_products_and_prices(tmp_path):
    bridge, _brand, _variant, _ws = _seed_bridge(tmp_path)
    added = bridge.add_product("TEST", "comidas", "Platillo Nuevo", 123)
    assert added["ok"] is True, added
    pid = added["product_id"]

    undo = bridge.undo_last_batch()
    assert undo["ok"] is True, undo
    assert _count_rows(bridge.db_path, "products", "id", pid) == 0
    assert _count_rows(bridge.db_path, "product_prices", "product_id", pid) == 0

    redo = bridge.redo_last_batch()
    assert redo["ok"] is True, redo
    assert _count_rows(bridge.db_path, "products", "id", pid) == 1
    assert _count_rows(bridge.db_path, "product_prices", "product_id", pid) == 1
    assert _product_names(bridge.db_path, pid) == ("Platillo Nuevo", "Platillo Nuevo")


def test_friendly_error_distinguishes_foreign_key_from_unique():
    assert _friendly_error(
        sqlite3.IntegrityError("FOREIGN KEY constraint failed")
    ) == "Referencia de datos inconsistente al guardar en la base de datos."
    assert _friendly_error(
        sqlite3.IntegrityError("UNIQUE constraint failed: products.id")
    ) == "Conflicto de datos duplicados al guardar en la base de datos."


def test_rename_undo_redo_keeps_normalized_canonical_name(tmp_path):
    bridge, _brand, _variant, _ws = _seed_bridge(tmp_path)
    added = bridge.add_product("TEST", "comidas", "Omelette Original", 100)
    pid = added["product_id"]

    renamed = bridge.rename_product(pid, "  Omelette de Jamón  ")
    assert renamed["ok"] is True, renamed
    assert _product_names(bridge.db_path, pid) == ("Omelette de Jamón",
                                                   "omelette de jamon")

    undo = bridge.undo_last_batch()
    assert undo["ok"] is True and undo.get("kind") == "rename", undo
    assert _product_names(bridge.db_path, pid) == ("Omelette Original",
                                                   "Omelette Original")

    redo = bridge.redo_last_batch()
    assert redo["ok"] is True and redo.get("kind") == "rename", redo
    assert _product_names(bridge.db_path, pid) == ("Omelette de Jamón",
                                                   "omelette de jamon")


# --------------------------------------------------------------------------- #
# BUG-06                                                                      #
# --------------------------------------------------------------------------- #
def test_delete_template_prunes_portion_edits_and_orphan_compiled(tmp_path):
    bridge, brand_id, variant_id, _ws = _seed_bridge(tmp_path)
    doomed = _insert_template(bridge, brand_id, variant_id, "Carta Borrar")
    alive = _insert_template(bridge, brand_id, variant_id, "Carta Viva")
    doomed_dir = _write_manifest(bridge.compiled_root, "carta_borrar", doomed)
    alive_dir = _write_manifest(bridge.compiled_root, "carta_viva", alive)
    _insert_portion_edit(bridge.db_path, doomed)
    _insert_portion_edit(bridge.db_path, alive)

    res = bridge.delete_template(doomed)
    assert res["ok"] is True, res
    assert not os.path.isdir(doomed_dir)
    assert os.path.isdir(alive_dir)
    assert _count_rows(bridge.db_path, "portion_edits", "template_id", doomed) == 0
    assert _count_rows(bridge.db_path, "portion_edits", "template_id", alive) == 1


def test_delete_brand_prunes_portion_edits_and_orphan_compiled(tmp_path):
    bridge, brand_id, variant_id, _ws = _seed_bridge(tmp_path)
    repo = CatalogRepository(bridge.db_path)
    try:
        other_brand = repo.ensure_brand("OTRA", "Otra")
        other_variant = repo.ensure_variant(other_brand, "General", "General")
        repo.conn.commit()
    finally:
        repo.close()
    doomed = _insert_template(bridge, other_brand, other_variant, "Carta Otra")
    doomed_dir = _write_manifest(bridge.compiled_root, "carta_otra", doomed)
    alive = _insert_template(bridge, brand_id, variant_id, "Carta Viva")
    alive_dir = _write_manifest(bridge.compiled_root, "carta_viva", alive)
    _insert_portion_edit(bridge.db_path, doomed)
    _insert_portion_edit(bridge.db_path, alive)

    res = bridge.delete_brand("OTRA")
    assert res["ok"] is True, res
    assert not os.path.isdir(doomed_dir)
    assert os.path.isdir(alive_dir)
    assert _count_rows(bridge.db_path, "portion_edits", "template_id", doomed) == 0
    assert _count_rows(bridge.db_path, "portion_edits", "template_id", alive) == 1


def test_import_archive_overwrite_cleans_old_portion_edits_and_compiled(tmp_path):
    bridge, brand_id, variant_id, _ws = _seed_bridge(tmp_path)
    tid = _insert_template(bridge, brand_id, variant_id, "Comidas")
    old_dir = _write_manifest(bridge.compiled_root, "test/comidas", tid)
    repo = CatalogRepository(bridge.db_path)
    try:
        repo.conn.execute(
            "UPDATE templates SET metadata_json=? WHERE id=?",
            (json.dumps({"compiled_manifest": "test/comidas/manifest.json"}), tid))
        repo.conn.commit()
    finally:
        repo.close()
    _insert_portion_edit(bridge.db_path, tid)

    archive = str(tmp_path / "test.autocarta")
    exported = export_project_archive(bridge.db_path, bridge.compiled_root,
                                      "TEST", archive)
    assert exported["ok"] is True, exported
    assert os.path.isdir(old_dir)

    imported = import_project_archive(bridge.db_path, bridge.compiled_root,
                                      archive, overwrite=True)
    assert imported["ok"] is True, imported
    assert not os.path.isdir(os.path.join(str(bridge.compiled_root), "test"))
    assert os.path.isdir(os.path.join(str(bridge.compiled_root), "test_2"))
    assert _count_rows(bridge.db_path, "portion_edits", "template_id", tid) == 0
    conn = sqlite3.connect(bridge.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM portion_edits").fetchone()[0] == 0
    finally:
        conn.close()


def test_prune_fullres_cache_evicts_oldest_but_keeps_current(tmp_path):
    base = tmp_path / "fullres_v3"

    def _make(name, size, mtime):
        folder = base / name
        folder.mkdir(parents=True)
        (folder / "fondo.jpg").write_bytes(b"x" * size)
        os.utime(str(folder), (mtime, mtime))
        return folder

    keep = _make("keep", 100, 1000)   # la más vieja, pero en uso
    old = _make("old", 100, 2000)
    new = _make("new", 100, 3000)

    res = _prune_fullres_cache(str(base), max_bytes=200, keep_dir=str(keep))
    assert res["ok"] is True
    assert keep.is_dir() and new.is_dir()
    assert not old.is_dir()
    assert res["removed_dirs"] == 1
    assert res["total_bytes"] <= 200

    res2 = _prune_fullres_cache(str(base), max_bytes=50, keep_dir=str(keep))
    assert keep.is_dir()
    assert not new.is_dir()
    assert res2["total_bytes"] == 100


def test_cache_stats_and_cleanup_only_touch_orphans(tmp_path, monkeypatch):
    bridge, brand_id, variant_id, _ws = _seed_bridge(tmp_path)
    alive = _insert_template(bridge, brand_id, variant_id, "Carta Viva")
    alive_dir = _write_manifest(bridge.compiled_root, "carta_viva", alive)
    orphan_dir = os.path.join(str(bridge.compiled_root), "vieja_huerfana")
    os.makedirs(orphan_dir)
    with open(os.path.join(orphan_dir, "fondo.tif"), "wb") as fh:
        fh.write(b"x" * 4096)

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    cache_root = tmp_path / "localappdata" / "AutoCarta" / "cache" / "fullres_v3"
    for name in ("tpl_1_q2400_aaa", "tpl_2_full300_bbb"):
        folder = cache_root / name
        folder.mkdir(parents=True)
        (folder / "pag_1.jpg").write_bytes(b"y" * 2048)

    stats = bridge.get_cache_stats()
    assert stats["ok"] is True, stats
    assert stats["orphan_compiled_count"] == 1, stats
    assert stats["orphan_compiled_bytes"] >= 4096, stats
    assert stats["fullres_cache_count"] == 2, stats
    assert stats["fullres_cache_bytes"] >= 4096, stats
    assert stats["total_reclaimable_bytes"] == (
        stats["orphan_compiled_bytes"] + stats["fullres_cache_bytes"])

    cleanup = bridge.cleanup_caches()
    assert cleanup["ok"] is True, cleanup
    assert cleanup["removed_compiled_dirs"] == 1, cleanup
    assert cleanup["removed_fullres_dirs"] == 2, cleanup
    assert cleanup["freed_bytes"] >= 8192, cleanup
    assert not os.path.isdir(orphan_dir)
    assert os.path.isdir(alive_dir)
    assert not cache_root.is_dir() or not any(cache_root.iterdir())
