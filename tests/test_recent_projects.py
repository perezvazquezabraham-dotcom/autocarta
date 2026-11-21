"""Pruebas de pantalla de Inicio y lista de los 5 proyectos recientes."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

from PIL import Image

from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import AutoCartaBridge


def test_recent_projects_order_cap_and_delete_pruning():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ws = Path(tmp)
        db = ws / "data" / "autocarta.sqlite"
        comp = ws / "compiled"
        db.parent.mkdir(parents=True, exist_ok=True)
        comp.mkdir(parents=True, exist_ok=True)

        repo = CatalogRepository(str(db))
        try:
            conn = repo.conn
            for idx in range(1, 8):
                cur = conn.execute(
                    "INSERT INTO brands (code, name, created_at) VALUES (?, ?, datetime('now'))",
                    (f"B{idx}", f"Marca Prueba {idx}"),
                )
                bid = int(cur.lastrowid)
                vcur = conn.execute(
                    "INSERT INTO variants (brand_id, code, name) VALUES (?, ?, ?)",
                    (bid, "GEN", "General"),
                )
                vid = int(vcur.lastrowid)
                tcur = conn.execute(
                    "INSERT INTO templates (brand_id, menu_type, name, file_path, metadata_json, created_at)"
                    " VALUES (?, ?, ?, ?, ?, datetime('now'))",
                    (bid, "desayunos", f"Carta {idx}", f"carta_{idx}.tif", '{"language":"es"}'),
                )
                tid = int(tcur.lastrowid)
                pcur = conn.execute(
                    "INSERT INTO products (brand_id, menu_type, section, canonical_name, display_name, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, datetime('now'), datetime('now'))",
                    (bid, "desayunos", "General", f"platillo {idx}", f"Platillo {idx}"),
                )
                pid = int(pcur.lastrowid)
                conn.execute(
                    "INSERT INTO product_prices (product_id, variant_id, current_price, final_price, active_in_variant, updated_at)"
                    " VALUES (?, ?, ?, ?, 1, datetime('now'))",
                    (pid, vid, str(100 + idx), str(110 + idx)),
                )
                if idx == 6:
                    # Crear fondo CMYK compilado para verificar miniatura sRGB
                    tdir = comp / "b6_desayunos"
                    tdir.mkdir(parents=True, exist_ok=True)
                    bg = tdir / "pag1_bg_cmyk.tif"
                    Image.new("CMYK", (400, 560), (20, 10, 15, 5)).save(bg)
                    manifest = tdir / "manifest.json"
                    manifest.write_text(
                        '{"template":{"id":%d},"pages":[{"name":"Pag 1","slug":"pag_1","background_path":"pag1_bg_cmyk.tif"}]}' % tid,
                        encoding="utf-8",
                    )
                    conn.execute(
                        "UPDATE templates SET metadata_json=? WHERE id=?",
                        ('{"compiled_manifest":"b6_desayunos/manifest.json"}', tid),
                    )
            conn.commit()
        finally:
            repo.close()

        bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db), compiled_root=str(comp))

        # 1. Por defecto devuelve exactamente 5 de 7 marcas
        r0 = bridge.list_recent_projects(5)
        assert r0["ok"] is True
        assert r0["total_brands"] == 7
        assert len(r0["projects"]) == 5

        # 2. Abrir B2 y luego B6 -> B6 queda #1 y B2 queda #2; B6 tiene miniatura JPEG base64
        bridge.save_ui_state({"brand_code": "B2", "menu": "desayunos", "category_code": "GEN"})
        bridge.save_ui_state({"brand_code": "B6", "menu": "desayunos", "category_code": "GEN", "skip_home_on_start": True})

        boot = bridge.get_bootstrap()
        assert boot["ok"] is True
        assert boot["total_brands"] == 7
        assert boot["ui_state"].get("skip_home_on_start") is True
        codes = [p["brand_code"] for p in boot["recent_projects"]]
        assert len(codes) == 5
        assert codes[0] == "B6"
        assert codes[1] == "B2"
        assert boot["recent_projects"][0]["thumb_data_uri"].startswith("data:image/jpeg;base64,")
        assert boot["recent_projects"][0]["product_count"] == 1
        assert boot["recent_projects"][0]["edited_count"] == 1

        # 3. Eliminar B6 la quita de recientes y mantiene 5 resultados válidos de las 6 restantes
        del_res = bridge.delete_brand("B6")
        assert del_res["ok"] is True
        r1 = bridge.list_recent_projects(5)
        assert r1["ok"] is True
        assert r1["total_brands"] == 6
        codes_after = [p["brand_code"] for p in r1["projects"]]
        assert "B6" not in codes_after
        assert codes_after[0] == "B2"
        assert len(codes_after) == 5
