"""Regresion: exportar en la carpeta de los maestros y exactitud de new_price."""
from __future__ import annotations

import json
import os
import sqlite3
from decimal import Decimal

import numpy as np
from PIL import Image

from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.webview_bridge import AutoCartaBridge

WIDTH, HEIGHT = 80, 100


def _cmyk_tif(path, color):
    icc, _ = IP.load_icc_bytes("fogra39")
    arr = np.zeros((HEIGHT, WIDTH, 4), dtype=np.uint8)
    arr[:, :] = color
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF",
                                      dpi=(300, 300), icc_profile=icc)
    return str(path)


def _file_state(path):
    with open(path, "rb") as fh:
        data = fh.read()
    stat = os.stat(path)
    return data, stat.st_size, stat.st_mtime_ns


def _price_setup(tmp_path):
    root = tmp_path / "ws"
    db = root / "data" / "autocarta.sqlite"
    db.parent.mkdir(parents=True)
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("MVC", "Grupo Cafe Plaza")
        variant_id = repo.ensure_variant(brand_id, "Puebla", "Puebla")
        price_ids = []
        for index, price in enumerate((100, 200, 250)):
            product, _ = repo.get_or_create_product(
                brand_id, "desayunos", "", "item %d" % index, "Item %d" % index)
            price_ids.append(repo.insert_price(
                product["id"], variant_id, "default", active=1,
                current_price=str(price), final_price=str(price)))
        repo.conn.commit()
    finally:
        repo.close()
    bridge = AutoCartaBridge(
        workspace_dir=str(root), db_path=str(db),
        compiled_root=str(root / "compiled"), exports_root=str(root / "exports"))
    return bridge, price_ids


def _final_price(bridge, price_id):
    conn = sqlite3.connect(bridge.db_path)
    try:
        return Decimal(conn.execute(
            "SELECT final_price FROM product_prices WHERE id=?",
            (price_id,)).fetchone()[0])
    finally:
        conn.close()


def test_export_into_master_folder_leaves_master_untouched(tmp_path):
    root = tmp_path / "ws"
    masters = tmp_path / "Maestros"
    masters.mkdir()
    compiled = root / "compiled"
    compiled.mkdir(parents=True)
    db = root / "data" / "autocarta.sqlite"
    db.parent.mkdir(parents=True)
    with open(root / "config.json", "w", encoding="utf-8") as fh:
        json.dump({"masters_root": str(masters)}, fh)

    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("ZAC", "Zacatlan")
        variant_id = repo.ensure_variant(brand_id, "Puebla", "Puebla")
        master = _cmyk_tif(masters / "original.tif", (0, 0, 0, 0))
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_path,"
            "metadata_json,created_at) VALUES(?,?,?,?,?,?,datetime('now'))",
            (brand_id, variant_id, "comidas", "Comidas", master, "{}"))
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()

    mdir = compiled / str(tid)
    mdir.mkdir()
    bg = _cmyk_tif(mdir / "Pag1.tif", (10, 200, 40, 0))
    manifest = {
        "manifest_version": 1, "source": None,
        "template": {"id": tid, "variant_id": variant_id},
        "dpi": 300, "width": WIDTH, "height": HEIGHT,
        "slug": "comidas",
        "pages": [{
            "name": "Pag 1", "slug": "pag1",
            "background": os.path.basename(bg),
            "background_info": {"dpi": 300, "width": WIDTH, "height": HEIGHT},
            "price_layers": [],
        }],
    }
    (mdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    bridge = AutoCartaBridge(workspace_dir=str(root), db_path=str(db),
                             compiled_root=str(compiled),
                             exports_root=str(root / "exports"))

    before = _file_state(master)
    res = bridge.export_formats(
        [tid], "Puebla",
        formats={"jpg": True, "pdf_cmyk": False, "highlight_changes": False},
        output_dir=str(masters))
    after = _file_state(master)

    assert res["ok"] is True, res
    assert res["out_dir"] == str(masters)
    outputs = [f["path"] for f in res["files"]]
    assert outputs
    assert all(os.path.isfile(p) for p in outputs)
    assert all(os.path.dirname(p) == str(masters) for p in outputs)
    assert master not in outputs
    assert after == before


def test_bulk_edit_reports_exact_plus_percent_new_price(tmp_path):
    bridge, ids = _price_setup(tmp_path)

    res10 = bridge.bulk_edit_cells(ids, "+10%")
    assert res10["ok"] is True, res10
    assert res10["changed"] == 3
    assert not res10["errors"]
    by_id = {item["product_price_id"]: item for item in res10["items"]}
    assert [Decimal(by_id[pid]["new_price"]) for pid in ids] == [
        Decimal("110"), Decimal("220"), Decimal("275")]
    assert [Decimal(by_id[pid]["old_price"]) for pid in ids] == [
        Decimal("100"), Decimal("200"), Decimal("250")]
    assert [_final_price(bridge, pid) for pid in ids] == [
        Decimal("110"), Decimal("220"), Decimal("275")]

    res50 = bridge.bulk_edit_cells(ids[:2], "+50%")
    assert res50["ok"] is True, res50
    assert res50["changed"] == 2
    assert [Decimal(item["new_price"]) for item in res50["items"]] == [
        Decimal("165"), Decimal("330")]
    assert [_final_price(bridge, pid) for pid in ids[:2]] == [
        Decimal("165"), Decimal("330")]


def test_edit_cell_reports_exact_percent_new_price(tmp_path):
    bridge, ids = _price_setup(tmp_path)

    edited = bridge.edit_cell(ids[2], "+50%")
    assert edited["ok"] is True, edited
    assert Decimal(edited["new_price"]) == Decimal("375")
    assert Decimal(edited["old_price"]) == Decimal("250")
    assert Decimal(edited["row"]["active_price"]) == Decimal("375")
    assert _final_price(bridge, ids[2]) == Decimal("375")
