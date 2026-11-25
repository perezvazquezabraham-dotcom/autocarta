"""Pruebas del detector de desbordamiento tipográfico, Resumen_Cambios.xlsx
y glosario gastronómico bilingüe ES <-> EN con orden invertido.

Ejecutar:
    python -m pytest tests/test_overflow_and_pro_tools.py -q
"""

from __future__ import annotations

import json
import os
import sqlite3

from openpyxl import load_workbook

from autocarta import onboarding
from autocarta.bilingual_glossary import BILINGUAL_GLOSSARY, bilingual_similarity
from autocarta.blueprint.store import BlueprintStore
from autocarta.blueprint.validator import plan_updates
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import standalone_exporter as SE
from autocarta.overflow_check import detect_catalog_overflows, measure_text_width_ratio

B = ("Futura-Bold", 62.5, 75.0, True)


def _seg(text: str, style=B):
    return (text, *style)


def _mk_layer(index: int, path: str, text: str, segs=None, ty: int = 400, tx: int = 500):
    if segs is None:
        segs = [_seg(text, B)]
    runs, pos = [], 0
    for txt, font, size, lead, auto in segs:
        runs.append({
            "start": pos,
            "end": pos + len(txt),
            "font_name": font,
            "font_size": size,
            "leading": lead,
            "auto_leading": auto,
            "substring": txt,
        })
        pos += len(txt)
    assert pos == len(text), (pos, len(text))
    bbox = {"top": ty, "left": tx, "bottom": ty + 300, "right": tx + 800}
    return {
        "index": index,
        "name": path.split(" / ")[-1],
        "path": path,
        "visible": True,
        "effective_visible": True,
        "bbox": bbox,
        "text": {
            "transform": [1, 0, 0, 1, tx, ty],
            "text": text,
            "engine": {"style_runs": runs, "paragraph_runs": []},
        },
    }


def _inspected(layers, groups=None):
    return {
        "file": "sintetica.psd",
        "filename": "sintetica.psd",
        "width": 1600,
        "height": 1000,
        "dpi": 300.0,
        "layers": layers,
        "text_layers": [l for l in layers if l.get("text")],
        "groups": groups or [{"path": "Pag 1", "name": "Pag 1", "visible": True}],
        "artboards": [],
        "smart_objects": [],
        "warnings": [],
        "errors": [],
        "format": "PSD",
    }


# --------------------------------------------------------------------------- #
# 1. Detector de Desbordamiento Tipográfico                                   #
# --------------------------------------------------------------------------- #
def test_measure_text_width_ratio_and_catalog_overflows(tmp_path):
    # 1a. Medición directa de ratio y salto de dígitos
    m_same = measure_text_width_ratio("$95", "$99")
    assert m_same["digit_jump"] == 0
    assert m_same["ratio"] < 1.25

    m_jump1 = measure_text_width_ratio("$95", "$105")
    assert m_jump1["digit_jump"] == 1
    assert m_jump1["delta_px"] > 0
    assert m_jump1["ratio"] >= 1.25

    m_jump2 = measure_text_width_ratio("$95", "$1050")
    assert m_jump2["digit_jump"] == 2
    assert m_jump2["ratio"] >= 1.55

    # 1b. Importar carta con 4 platillos a $95 para probar cada escenario
    layers = [
        _mk_layer(
            0,
            "Pag 1 / Desayunos",
            "Enchiladas Verdes $95\rMolletes Clásicos $95\rTacos Dorados $95\rFlan Casero $95\r",
            [
                _seg("Enchiladas Verdes $95\r", B),
                _seg("Molletes Clásicos $95\r", B),
                _seg("Tacos Dorados $95\r", B),
                _seg("Flan Casero $95\r", B),
            ],
        )
    ]
    structure = _inspected(layers)
    design_path = tmp_path / "carta_overflow.psd"
    design_path.write_bytes(b"fake_psd")
    db_path = tmp_path / "overflow.sqlite"

    imp = onboarding.import_new_design_file(
        str(design_path),
        str(db_path),
        brand_name="Casa Test",
        category_name="General",
        menu_type="desayunos",
        inspected_cache=structure,
    )
    assert imp["ok"] is True
    brand_code = imp["brand_code"]
    cat_code = imp["category_code"]
    tpl_id = imp["template_id"]

    # Sin cambios aún -> 0 desbordes
    initial_check = detect_catalog_overflows(str(db_path), brand_code, cat_code)
    assert initial_check["ok"] is True
    assert initial_check["total_checked"] == 4
    assert initial_check["overflow_count"] == 0
    assert initial_check["blocking_overflow_count"] == 0
    assert initial_check["blocking_items"] == []

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = {
            r["display_name"]: (r["ppid"], r["pid"])
            for r in conn.execute(
                "SELECT p.id AS pid, p.display_name, pp.id AS ppid "
                "FROM product_prices pp JOIN products p ON p.id=pp.product_id"
            )
        }
        pp_enchiladas, _ = rows["Enchiladas Verdes"]
        pp_molletes, _ = rows["Molletes Clásicos"]
        pp_tacos, _ = rows["Tacos Dorados"]
        pp_flan, pid_flan = rows["Flan Casero"]
    finally:
        conn.close()

    # Caso 1: $95 -> $99 NO debe generar falso positivo (overflow_count == 0)
    repo = CatalogRepository(str(db_path))
    try:
        repo.set_manual_price(pp_tacos, "99", rounding_rule="none")
    finally:
        repo.close()

    no_fp = detect_catalog_overflows(str(db_path), brand_code, cat_code)
    assert no_fp["ok"] is True
    assert no_fp["overflow_count"] == 0
    assert pp_tacos not in no_fp["by_product_price_id"]

    # Caso 2:
    # - Enchiladas Verdes: $95 -> $105 (+1 dígito, severity="warning")
    # - Molletes Clásicos: $95 -> $1050 (+2 dígitos, severity="error")
    # - Flan Casero: precio igual ($95), pero nombre crece >= 25% y +5 chars
    repo = CatalogRepository(str(db_path))
    try:
        repo.set_manual_price(pp_enchiladas, "105", rounding_rule="none")
        repo.set_manual_price(pp_molletes, "1050", rounding_rule="none")
        repo.conn.execute(
            "UPDATE products SET display_name=? WHERE id=?",
            ("Flan Casero Napolitano con Caramelo y Nueces", pid_flan),
        )
        repo.conn.commit()
    finally:
        repo.close()

    # Crear manifest compilado con style_runs y bbox para verificar delta_px real
    compiled_root = tmp_path / "compiled"
    pkg_dir = compiled_root / "carta_overflow"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    manifest_data = {
        "manifest_version": 1,
        "template": {
            "id": tpl_id,
            "name": "carta_overflow.psd",
            "source_name": "carta_overflow.psd",
        },
        "pages": [
            {
                "name": "Pag 1",
                "slug": "pag1",
                "price_layers": [
                    {
                        "layer_index": 0,
                        "layer_path": "Pag 1 / Desayunos",
                        "bbox": {"top": 400, "left": 500, "bottom": 700, "right": 1300},
                        "transform": [1.0, 0.0, 0.0, 1.0, 500.0, 400.0],
                        "style_runs": [
                            {
                                "start": 0,
                                "end": 200,
                                "font_name": "Futura-Bold",
                                "font_size": 62.5,
                            }
                        ],
                    }
                ],
            }
        ],
    }
    (pkg_dir / "manifest.json").write_text(
        json.dumps(manifest_data, ensure_ascii=False), encoding="utf-8"
    )

    res = detect_catalog_overflows(
        str(db_path),
        brand_code,
        cat_code,
        menu_type="desayunos",
        template_ids=[tpl_id],
        compiled_root=str(compiled_root),
    )
    assert res["ok"] is True
    assert res["total_checked"] == 4
    assert res["overflow_count"] == 3
    assert res["blocking_overflow_count"] == 0
    assert res["blocking_items"] == []
    assert all(item["blocking"] is False for item in res["items"])
    by_id = res["by_product_price_id"]

    # $95 -> $99 sigue sin reportarse
    assert pp_tacos not in by_id

    # $95 -> $105: digit_jump=1, severity="warning"
    ov_ench = by_id[pp_enchiladas]
    assert ov_ench["kind"] == "price"
    assert ov_ench["digit_jump"] == 1
    assert ov_ench["severity"] == "warning"
    assert ov_ench["delta_px"] >= 18.0
    assert "$95" in ov_ench["reason"] and "$105" in ov_ench["reason"]

    # $95 -> $1050: digit_jump=2, severity="error"
    ov_moll = by_id[pp_molletes]
    assert ov_moll["kind"] == "price"
    assert ov_moll["digit_jump"] == 2
    assert ov_moll["severity"] == "error"
    assert ov_moll["ratio"] >= 1.55

    # Cambio de nombre largo detectado
    ov_flan = by_id[pp_flan]
    assert ov_flan["kind"] == "name"
    assert ov_flan["old_value"] == "Flan Casero"
    assert ov_flan["new_value"] == "Flan Casero Napolitano con Caramelo y Nueces"
    assert ov_flan["ratio"] >= 1.25


# --------------------------------------------------------------------------- #
# 2. Reporte Ejecutivo Resumen_Cambios.xlsx                                   #
# --------------------------------------------------------------------------- #
def test_export_changes_summary_xlsx(tmp_path):
    db_path = tmp_path / "resumen.sqlite"
    repo = CatalogRepository(str(db_path))
    try:
        bid = repo.ensure_brand("MVC", "Mi Viejo Café")
        vid = repo.ensure_variant(bid, "Puebla", "Puebla")
        # 1. Subió: $100 -> $120 (+20%)
        p1, _ = repo.get_or_create_product(
            bid, "desayunos", "HUEVOS", "huevos rancheros", "Huevos Rancheros"
        )
        repo.insert_price(p1["id"], vid, "default", current_price="100", final_price="120")

        # 2. Subió: $200 -> $220 (+10%)
        p2, _ = repo.get_or_create_product(
            bid, "comidas", "CARNES", "arrachera", "Arrachera"
        )
        repo.insert_price(p2["id"], vid, "grande", current_price="200", final_price="220")

        # 3. Bajó: $100 -> $90 (-10%)
        p3, _ = repo.get_or_create_product(
            bid, "bebidas", "JUGOS", "jugo de naranja", "Jugo de Naranja"
        )
        repo.insert_price(p3["id"], vid, "default", current_price="100", final_price="90")

        # 4. Sin cambio: $55 -> $55 (0%)
        p4, _ = repo.get_or_create_product(
            bid, "bebidas", "CAFE", "cafe americano", "Café Americano"
        )
        repo.insert_price(p4["id"], vid, "default", current_price="55", final_price="55")
        repo.conn.commit()
    finally:
        repo.close()

    out_xlsx = tmp_path / "Resumen_Cambios.xlsx"
    res = onboarding.export_changes_summary_xlsx(
        str(db_path), "MVC", "Puebla", str(out_xlsx)
    )
    assert res["ok"] is True, res
    assert os.path.isfile(res["path"])
    assert res["total_count"] == 4
    assert res["changed_count"] == 3
    # Incremento promedio de los 3 modificados: (+20% + 10% - 10%) / 3 = +6.67%
    assert abs(res["avg_pct"] - 6.67) < 0.05

    wb = load_workbook(res["path"])
    try:
        assert wb.sheetnames == ["Resumen", "Cambios"]

        ws_res = wb["Resumen"]
        assert ws_res["A1"].fill.start_color.rgb.endswith("43695B")
        res_map = {
            ws_res.cell(row=r, column=1).value: ws_res.cell(row=r, column=2).value
            for r in range(2, ws_res.max_row + 1)
        }
        assert res_map["Marca"] == "Mi Viejo Café"
        assert res_map["Categoría / Tarifa"] == "Puebla"
        assert res_map["Total platillos"] == 4
        assert res_map["Total precios modificados"] == 3
        assert res_map["Subieron"] == 2
        assert res_map["Bajaron"] == 1
        assert res_map["Sin cambio"] == 1
        assert abs(float(res_map["Incremento promedio (%)"]) - (0.20 / 3.0)) < 1e-4

        ws_cam = wb["Cambios"]
        headers = [c.value for c in ws_cam[1]]
        assert headers == [
            "Menú",
            "Sección",
            "Platillo",
            "Variante de precio",
            "Precio anterior",
            "Precio nuevo",
            "Diferencia $",
            "Diferencia %",
            "Estado",
        ]
        assert ws_cam["A1"].fill.start_color.rgb.endswith("43695B")
        assert ws_cam.max_row == 4  # 1 encabezado + 3 platillos modificados

        cam_rows = {}
        for r in range(2, ws_cam.max_row + 1):
            dish = ws_cam.cell(row=r, column=3).value
            cam_rows[dish] = {
                "menu": ws_cam.cell(row=r, column=1).value,
                "section": ws_cam.cell(row=r, column=2).value,
                "variant": ws_cam.cell(row=r, column=4).value,
                "old": ws_cam.cell(row=r, column=5).value,
                "new": ws_cam.cell(row=r, column=6).value,
                "diff": ws_cam.cell(row=r, column=7).value,
                "pct": ws_cam.cell(row=r, column=8).value,
                "status": ws_cam.cell(row=r, column=9).value,
                "num_fmt_currency": ws_cam.cell(row=r, column=5).number_format,
                "num_fmt_pct": ws_cam.cell(row=r, column=8).number_format,
            }

        assert "Café Americano" not in cam_rows
        assert cam_rows["Huevos Rancheros"]["old"] == 100.0
        assert cam_rows["Huevos Rancheros"]["new"] == 120.0
        assert cam_rows["Huevos Rancheros"]["diff"] == 20.0
        assert abs(cam_rows["Huevos Rancheros"]["pct"] - 0.20) < 1e-6
        assert cam_rows["Huevos Rancheros"]["status"] == "Subió"
        assert cam_rows["Huevos Rancheros"]["num_fmt_currency"] == "$#,##0"
        assert cam_rows["Huevos Rancheros"]["num_fmt_pct"] == "0.0%"

        assert cam_rows["Jugo de Naranja"]["diff"] == -10.0
        assert cam_rows["Jugo de Naranja"]["status"] == "Bajó"
    finally:
        wb.close()


# --------------------------------------------------------------------------- #
# 3. Glosario Bilingüe ES <-> EN y vinculación con orden invertido            #
# --------------------------------------------------------------------------- #
def test_bilingual_glossary_and_inverted_order_template_linking(tmp_path):
    assert len(BILINGUAL_GLOSSARY) >= 180
    sim_juice = bilingual_similarity("Jugo de Naranja Natural", "Fresh Orange Juice")
    assert sim_juice >= 0.65, sim_juice

    sim_chilaq = bilingual_similarity(
        "Chilaquiles Rojos con Pollo", "Red Chilaquiles with Chicken"
    )
    assert sim_chilaq >= 0.75, sim_chilaq

    # Platillos distintos deben tener similitud baja
    assert bilingual_similarity("Jugo de Naranja", "Red Chilaquiles with Chicken") < 0.25

    # Carta ES: 1) Chilaquiles Rojos con Pollo, 2) Jugo de Naranja (incluso con mismo precio inicial
    # para demostrar que el emparejamiento bilingüe resuelve por significado y no por posición)
    es_layers = [
        _mk_layer(
            0,
            "Pag 1 / Desayunos",
            "Chilaquiles Rojos con Pollo $95\rJugo de Naranja $55\r",
            [
                _seg("Chilaquiles Rojos con Pollo $95\r", B),
                _seg("Jugo de Naranja $55\r", B),
            ],
        )
    ]
    # Carta EN en ORDEN INVERTIDO: 1) Orange Juice, 2) Red Chilaquiles with Chicken
    en_layers = [
        _mk_layer(
            0,
            "Pag 1 / Breakfast",
            "Orange Juice $55\rRed Chilaquiles with Chicken $95\r",
            [
                _seg("Orange Juice $55\r", B),
                _seg("Red Chilaquiles with Chicken $95\r", B),
            ],
        )
    ]
    es_struct = _inspected(es_layers)
    en_struct = _inspected(en_layers)

    es_file = tmp_path / "Carta_ES.psd"
    en_file = tmp_path / "Menu_EN.psd"
    es_file.write_bytes(b"fake_es")
    en_file.write_bytes(b"fake_en")
    db_path = tmp_path / "bilingual_inverted.sqlite"

    res_es = onboarding.import_new_design_file(
        str(es_file),
        str(db_path),
        brand_name="Bistro MX",
        category_name="General",
        menu_type="desayunos",
        inspected_cache=es_struct,
        language="es",
    )
    assert res_es["ok"] is True
    es_tid = res_es["template_id"]

    res_en = onboarding.import_new_design_file(
        str(en_file),
        str(db_path),
        brand_name="Bistro MX",
        category_name="General",
        menu_type="desayunos",
        inspected_cache=en_struct,
        language="en",
        share_prices_from_template_id=es_tid,
    )
    assert res_en["ok"] is True
    assert res_en["dishes_created"] == 0
    assert res_en["prices_created"] == 0
    en_tid = res_en["template_id"]

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        prods = {
            r["display_name"]: r["id"]
            for r in conn.execute("SELECT id, display_name FROM products")
        }
        assert len(prods) == 2
        pid_chilaq = prods["Chilaquiles Rojos con Pollo"]
        pid_jugo = prods["Jugo de Naranja"]

        en_slots = {
            r["matched_dish_text"]: r["product_id"]
            for r in conn.execute(
                "SELECT matched_dish_text, product_id FROM blueprint_slots WHERE template_id=?",
                (en_tid,),
            )
        }
        assert en_slots["Orange Juice"] == pid_jugo
        assert en_slots["Red Chilaquiles with Chicken"] == pid_chilaq

        pp_chilaq = conn.execute(
            "SELECT id FROM product_prices WHERE product_id=?", (pid_chilaq,)
        ).fetchone()["id"]
        variant_id = conn.execute("SELECT id FROM variants LIMIT 1").fetchone()["id"]
    finally:
        conn.close()

    # Actualizar precio de Chilaquiles en ES ($95 -> $115) y verificar que en EN se actualiza
    # "Red Chilaquiles with Chicken" (el 2do renglón) y NO "Orange Juice" (el 1er renglón)
    repo = CatalogRepository(str(db_path))
    try:
        repo.set_manual_price(pp_chilaq, "115", rounding_rule="none")
    finally:
        repo.close()

    store = BlueprintStore(str(db_path))
    try:
        bp_en = store.load_blueprint(en_tid)
    finally:
        store.close()

    db_prices = SE._load_db_prices(str(db_path), variant_id)
    plan_en = plan_updates(bp_en, db_prices, en_struct)
    assert len(plan_en["ready_updates"]) == 1
    new_en_text = plan_en["ready_updates"][0]["new_text"]
    assert "Orange Juice $55" in new_en_text
    assert "Red Chilaquiles with Chicken $115" in new_en_text
