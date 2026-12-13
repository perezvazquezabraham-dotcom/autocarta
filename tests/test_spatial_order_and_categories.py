"""Pruebas definitivas de orden espacial y categorías en español.

Cubre, rápido y determinista (todo en ``tmp_path``):
  * ``natural_page_sort_key`` (Pag 1, 2, 3, 10, 11, 13 en orden real).
  * ``compute_page_visual_order`` / ``detect_column_assignments`` en cartas
    de 2 columnas (Hospitales y Nonna): izquierda arriba->abajo, luego
    derecha arriba->abajo, sin intercalar y sin corte ciego en ``ancho/2``.
  * ``is_section_heading_text`` / ``_TITLE_GROUP_RE`` con secciones en
    español y «Título» con acento.
  * Regresión del tríptico: títulos ``SPECIAL BURGER`` etc. a tamaño de
    cuerpo (ratio 1.0) son sección, nunca platillo.
  * ``export_excel_from_catalog``: secciones por página natural, productos
    por ``visual_order`` y reporte ``excluded_no_price_count``.
  * ``tools/empirical_eval/gallery.py``: HTML sintético sin tocar la app.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from openpyxl import load_workbook

from autocarta import onboarding
from autocarta.blueprint.matcher import (
    _TITLE_GROUP_RE,
    _is_heading_layer,
    is_section_heading_text,
)
from autocarta.blueprint.spatial_order import (
    assign_visual_orders,
    compute_page_visual_order,
    detect_column_assignments,
    natural_page_sort_key,
)
from autocarta.blueprint.store import BlueprintStore
from autocarta.db.repository import CatalogRepository
from autocarta.webview_bridge import _order_page_slots

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.empirical_eval import gallery  # noqa: E402


# --------------------------------------------------------------------------- #
# Orden natural de páginas                                                    #
# --------------------------------------------------------------------------- #
def test_natural_page_sort_key_pag_1_2_3_10_11_13():
    labels = ["Pag 13", "Pag 10", "Pag 3", "Pag 11", "Pag 1", "Pag 2"]
    assert sorted(labels, key=natural_page_sort_key) == [
        "Pag 1", "Pag 2", "Pag 3", "Pag 10", "Pag 11", "Pag 13"]


# --------------------------------------------------------------------------- #
# Columnas por huecos (nunca corte ciego en ancho/2)                          #
# --------------------------------------------------------------------------- #
def test_detect_columns_hospitales_y_sin_corte_en_mitad():
    # Hospitales (ancho 2598): izq. x~861..1120, der. x~2050..2302.
    # x=1350 queda a la DERECHA de ancho/2 (1299) pero sigue en la columna
    # izquierda por hueco (1350-1120=230 < umbral 363): prueba el no-corte.
    xs = [861.0, 1120.0, 1350.0, 2050.0, 2302.0]
    assert detect_column_assignments(xs, page_width=2598) == [0, 0, 0, 1, 1]


def test_detect_columns_nonna_y_normalizadas():
    # Nonna/MVC (ancho 2575): x~1112 vs x~2186.
    assert detect_column_assignments(
        [1112.0, 2186.0], page_width=2575) == [0, 1]
    # Coordenadas 0..1 (unify_variants): sin piso de 120 px.
    assert detect_column_assignments([0.35, 0.36, 0.82]) == [0, 0, 1]
    assert detect_column_assignments([]) == []
    assert detect_column_assignments([None, 900.0]) == [1, 0]


def _slot(slot_id, left, top, page="Pag 1", *, via_bbox_only=False):
    box = {"left": left, "right": left + 100, "top": top, "bottom": top + 40}
    if via_bbox_only:
        return {"id": slot_id, "page_name": page, "slot_id": slot_id,
                "bbox": box}
    return {
        "id": slot_id,
        "page_name": page,
        "token_start": slot_id,
        "bbox_json": json.dumps({"layer_bbox": box, "line_y": top}),
    }


def test_compute_page_visual_order_dos_columnas_sin_intercalar():
    # Derecha-arriba (id 3) va DESPUES de toda la columna izquierda,
    # aunque comparta el mismo renglon que izquierda-arriba (id 2).
    items = [_slot(3, 2050, 100), _slot(1, 861, 300),
             _slot(2, 861, 100), _slot(4, 2050, 300)]
    assert [s["id"] for s in compute_page_visual_order(
        items, page_width=2598)] == [2, 1, 3, 4]
    # Sin line_y (solo caja): mismo orden por top de la caja.
    items_bbox = [_slot(3, 2050, 100, via_bbox_only=True),
                 _slot(1, 861, 300, via_bbox_only=True),
                 _slot(2, 861, 100, via_bbox_only=True),
                 _slot(4, 2050, 300, via_bbox_only=True)]
    assert [s["id"] for s in compute_page_visual_order(
        items_bbox, page_width=2598)] == [2, 1, 3, 4]


def test_order_page_slots_del_bridge_usa_el_mismo_orden():
    items = [_slot(3, 2050, 100), _slot(1, 861, 300),
             _slot(2, 861, 100), _slot(4, 2050, 300)]
    assert [s["id"] for s in _order_page_slots(items)] == [2, 1, 3, 4]


def test_assign_visual_orders_paginas_en_orden_natural():
    slots = [_slot(1, 861, 100, "Pag 10"), _slot(2, 861, 100, "Pag 2"),
             _slot(3, 2050, 100, "Pag 2"), _slot(4, 861, 100, "Pag 1")]
    ranks = assign_visual_orders(slots)
    assert sorted(ranks.values()) == [0, 1, 2, 3]
    assert ranks[4] < ranks[2] < ranks[3] < ranks[1]


# --------------------------------------------------------------------------- #
# Secciones en español                                                        #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text", [
    "Bebidas calientes", "Jugos de fruta", "Desayunos para empezar",
    "Desayunos", "Antojos", "De la casa", "Sopas", "Postres",
    "Bebidas frías", "Entradas", "Platos fuertes", "Especialidades",
])
def test_is_section_heading_text_espanol(text):
    assert is_section_heading_text(text) is True


@pytest.mark.parametrize("text", [
    "Lechero", "Americano", "Capuchino clásico", "Flat white",
    "Arroz con leche",
])
def test_is_section_heading_text_no_marca_platillos(text):
    assert is_section_heading_text(text) is False


@pytest.mark.parametrize("group", [
    "Título", "Titulo", "Títulos", "Subtítulo", "Sección", "Categoría",
    "Encabezado", "Title", "titulo 2",
])
def test_title_group_re_acepta_titulo_con_acento(group):
    assert _TITLE_GROUP_RE.fullmatch(group)


@pytest.mark.parametrize("group", ["Lechero", "Grupo 3", "Pag 1", "precios"])
def test_title_group_re_rechaza_otros_grupos(group):
    assert not _TITLE_GROUP_RE.fullmatch(group)


def test_heading_por_grupo_titulo_en_la_ruta():
    assert is_section_heading_text(
        "Texto cualquiera", "Pag 1 / Título / Texto cualquiera") is True
    assert is_section_heading_text(
        "Lechero", "Pag 1 / Grupo 3 / Lechero") is False


def _rec(text, size, *, font="ChunkFive", bold=False):
    return {"text": text, "size": size, "font": font, "bold": bold}


def _heading_layer(path, left=100, top=100, right=600, bottom=160):
    return {"path": path,
            "bbox": {"left": left, "right": right, "top": top, "bottom": bottom}}


def test_is_heading_layer_trifold_special_burger_a_ratio_1():
    # Regresion trifold (18 vs 15): titulo multi-palabra de vocabulario a
    # tamano de cuerpo (54/54, ratio 1.0) es SECCION, nunca platillo.
    layer = _heading_layer("Final / Special Burger / SPECIAL BURGER")
    recs = [_rec("SPECIAL BURGER\r", 54.0)]
    assert _is_heading_layer(layer, recs, 54.0, []) is True
    layer2 = _heading_layer("Final / Special Deserts / SPECIAL DESERTS")
    assert _is_heading_layer(
        layer2, [_rec("SPECIAL DESERTS\r", 54.0)], 54.0, []) is True


def test_is_heading_layer_hospitales_bebidas_calientes():
    # Hospitales: titulo 43.7 pt frente a cuerpo 62.5 (ratio ~0.70).
    layer = _heading_layer("Pag 1 / Bebidas calientes")
    assert _is_heading_layer(
        layer, [_rec("Bebidas calientes\r", 43.7)], 62.5, []) is True
    layer_sopas = _heading_layer("Pag 11 / Sopas")
    assert _is_heading_layer(
        layer_sopas, [_rec("sopas\r", 43.7)], 62.5, []) is True


def test_is_heading_layer_con_precio_a_la_derecha_no_es_seccion():
    # Un platillo con su precio en la misma fila nunca es encabezado,
    # aunque su texto sea vocabulario de seccion y sea mas grande.
    layer = _heading_layer("Pag 1 / Tacos", left=100, top=100,
                           right=600, bottom=160)
    price_box = {"left": 700, "right": 850, "top": 100, "bottom": 160}
    assert _is_heading_layer(
        layer, [_rec("Tacos\r", 100.0)], 50.0, [price_box]) is False
    # Y un platillo normal a tamano de cuerpo tampoco es encabezado.
    layer2 = _heading_layer("Pag 1 / Lechero")
    assert _is_heading_layer(
        layer2, [_rec("Lechero\r", 62.5, font="Futura")], 62.5, []) is False


# --------------------------------------------------------------------------- #
# Regresion trifold end-to-end (sintetica, rapida): SPECIAL no es platillo   #
# --------------------------------------------------------------------------- #
def _tri_layer(index, path, text, *, font="Montserrat-Medium", size=54,
               top=300, left=150, width=500):
    return {
        "index": index,
        "name": path.split(" / ")[-1],
        "path": path,
        "visible": True,
        "effective_visible": True,
        "bbox": {"top": top, "left": left,
                 "bottom": top + max(size * 1.4, text.count("\r") * size * 1.2),
                 "right": left + width},
        "text": {
            "text": text,
            "transform": [1, 0, 0, 1, left, top + size],
            "engine": {"style_runs": [{
                "start": 0, "end": len(text), "substring": text,
                "font_name": font, "font_size": size,
                "leading": size * 1.2, "auto_leading": False,
            }]},
        },
    }


def test_trifold_sintetico_titulos_special_no_crean_platillos(
        tmp_path, monkeypatch):
    layers = [
        _tri_layer(1, "Final / Special Burger / SPECIAL BURGER",
                   "SPECIAL BURGER\r", font="ChunkFive", size=54,
                   top=100, left=150, width=500),
        _tri_layer(2, "Final / Left Panel / Group 7 / title",
                   "Truffle Soup\r", top=300, left=150),
        _tri_layer(3, "Final / Left Panel / Group 7 / amount", "$12.50\r",
                   font="Montserrat-Bold", top=300, left=750, width=150),
        _tri_layer(4, "Final / Left Panel / Group 7 / description",
                   "Fresh ingredients, prepared to order\r",
                   font="Montserrat-Italic", size=14, top=345, left=150),
        _tri_layer(5, "Final / Left Panel / Group 8 / title",
                   "Garden Salad\r", top=700, left=150),
        _tri_layer(6, "Final / Left Panel / Group 8 / amount", "9.75$\r",
                   font="Montserrat-Bold", top=700, left=750, width=150),
        _tri_layer(7, "Final / Left Panel / Group 8 / description",
                   "Fresh ingredients, prepared to order\r",
                   font="Montserrat-Italic", size=14, top=745, left=150),
    ]
    paths = [layer["path"] for layer in layers]
    groups, seen = [], set()
    for path in paths:
        parts = path.split(" / ")
        for end in range(1, len(parts) + 1):
            gp = " / ".join(parts[:end])
            if gp not in seen:
                seen.add(gp)
                groups.append({"path": gp, "name": parts[end - 1],
                               "visible": True, "effective_visible": True})
    inspected = {"format": "PSD", "filename": "trifold.psd",
                 "file": "trifold.psd", "layers": layers,
                 "text_layers": layers, "groups": groups, "artboards": [],
                 "smart_objects": [], "warnings": [], "errors": []}
    fake = tmp_path / "trifold.psd"
    fake.write_bytes(b"synthetic trifold")
    monkeypatch.setattr(onboarding, "inspect_file", lambda _p: inspected)

    result = onboarding.import_new_design_file(
        str(fake), str(tmp_path / "catalog.sqlite"),
        brand_name="Casa Prueba", category_name="General",
        inspected_cache=inspected)

    assert result["ok"], result
    detected = {d["name"]: d["price"] for d in result["dishes"]}
    assert detected == {"Truffle Soup": "12.5", "Garden Salad": "9.75"}
    assert "SPECIAL BURGER" not in detected


# --------------------------------------------------------------------------- #
# Export Excel: pagina natural + visual_order + excluidos sin precio          #
# --------------------------------------------------------------------------- #
def _seed_export_db(db_path: Path):
    repo = CatalogRepository(str(db_path))
    slots = []
    try:
        brand_id = repo.ensure_brand("TESTSP", "Marca Espacial")
        variant_id = repo.ensure_variant(brand_id, "General")
        # (seccion, canonico, display, precio|None, pagina, left, top)
        spec = [
            ("Pag 2", "dos der arriba", "Dos Der Arriba", 20, "Pag 2", 2050, 100),
            ("Pag 2", "dos izq abajo", "Dos Izq Abajo", 21, "Pag 2", 861, 500),
            ("Pag 2", "dos izq arriba", "Dos Izq Arriba", 22, "Pag 2", 861, 100),
            ("Pag 10", "diez izq abajo", "Diez Izq Abajo", 30, "Pag 10", 861, 500),
            ("Pag 10", "diez der arriba", "Diez Der Arriba", 31, "Pag 10", 2050, 100),
            ("Pag 1", "uno", "Uno", 10, "Pag 1", 861, 100),
            ("Pag 2", "sin precio", "Sin Precio", None, "Pag 2", 861, 900),
        ]
        for section, canon, display, price, page, left, top in spec:
            product, _ = repo.get_or_create_product(
                brand_id, "desayunos", section, canon, display)
            if price is not None:
                repo.insert_price(product["id"], variant_id,
                                  current_price=str(price),
                                  final_price=str(price))
                slots.append({
                    "slot_key": "slot-%s" % canon.replace(" ", "-"),
                    "page_name": page,
                    "layer_index": 0,
                    "layer_path": "%s / precios" % page,
                    "layer_name": "precios",
                    "layer_visible": True,
                    "is_inline": False,
                    "line_index": 0,
                    "token_start": 0,
                    "token_end": 3,
                    "amount_start": 1,
                    "amount_end": 3,
                    "original_token": "$%d" % price,
                    "original_amount": str(price),
                    "prefix": "$",
                    "suffix": "",
                    "expected_line_context": display,
                    "layer_text_sha256": "",
                    "matched_dish_text": display,
                    "dish_layer_path": "%s / precios" % page,
                    "confidence": 1.0,
                    "candidates_json": {},
                    "product_id": int(product["id"]),
                    "price_label": "default",
                    "status": "auto_matched",
                    "bbox_json": {
                        "layer_bbox": {"left": left, "right": left + 100,
                                       "top": top, "bottom": top + 40},
                        "line_y": top,
                    },
                })
        repo.conn.commit()
    finally:
        repo.close()
    store = BlueprintStore(str(db_path))
    try:
        store.save_blueprint(
            {"brand_id": brand_id, "variant_id": variant_id,
             "menu_type": "desayunos", "name": "sintetica.tif",
             "file_path": "sintetica.tif",
             "metadata_json": {"width": 2598, "height": 3500}},
            slots)
    finally:
        store.close()


def test_export_excel_orden_natural_visual_y_excluidos(tmp_path):
    db = tmp_path / "catalog.sqlite"
    _seed_export_db(db)

    out = tmp_path / "maestro.xlsx"
    result = onboarding.export_excel_from_catalog(str(db), "TESTSP", str(out))

    assert result["ok"] is True, result
    assert result["sheets"] == ["desayunos"]
    assert result["rows_written"] == 6
    assert result["excluded_no_price_count"] == 1
    assert result["excluded_no_price_names"] == ["Sin Precio"]

    wb = load_workbook(out)
    try:
        ws = wb["desayunos"]
        col_a = [ws.cell(row=r, column=1).value
                 for r in range(2, ws.max_row + 1)]
    finally:
        wb.close()
    # Secciones en pagina natural (1, 2, 10) y productos por columna:
    # izquierda arriba->abajo, luego derecha.
    assert col_a == [
        "Pag 1", "Uno",
        "Pag 2", "Dos Izq Arriba", "Dos Izq Abajo", "Dos Der Arriba",
        "Pag 10", "Diez Izq Abajo", "Diez Der Arriba",
    ]


# --------------------------------------------------------------------------- #
# gallery.py: smoke rapido sobre fixture sintetico (sin tocar la app)        #
# --------------------------------------------------------------------------- #
def test_gallery_helpers_rapidos():
    assert gallery._fmt_price(59) == "$59"
    assert gallery._fmt_price("10.50") == "$10.5"
    assert gallery._fmt_price("abc") == "$abc"
    assert gallery._slugify("Carta Hospitales-CPR (Impares)") == (
        "carta_hospitales_cpr_impares")
    assert gallery._slugify("") == "carta"
    assert gallery._page_number("Pag 10", 0) == 10
    assert gallery._page_number("Portada", 2) == 3
    assert gallery._scenario_key(0) == "original"
    assert gallery._scenario_key(59) == "mas59"
    assert gallery._scenario_label(59) == "+59 %"


def test_gallery_render_html_sintetico_no_toca_la_app(tmp_path):
    data = {
        "card": "Carta <script>alert(1)</script>",
        "brand_code": "TEST",
        "variant_code": "General",
        "scenarios": [
            {"key": "original", "label": "Original", "percent": 0},
            {"key": "mas59", "label": "+59 %", "percent": 59},
        ],
        "pages": [{
            "key": "pag_1", "name": "Pag 1", "number": 1,
            "cards": {
                "original": {"img": "img/carta_original_pag_1.jpg",
                             "changed": 0, "overflow": 0, "blocking": 0,
                             "samples": []},
                "mas59": {"img": "img/carta_mas59_pag_1.jpg", "changed": 2,
                          "overflow": 1, "blocking": 0,
                          "samples": ["$100 → $159"]},
            },
        }],
        "scenario_totals": {
            "mas59": {"label": "+59 %", "percent": 59, "changed": 2,
                      "overflow": 1, "blocking": 0}},
    }
    html_text = gallery._render_html(data)

    assert "<!doctype html>" in html_text
    assert "Pag 1" in html_text
    assert "+59 %" in html_text
    assert "img/carta_mas59_pag_1.jpg" in html_text
    assert "$100 → $159" in html_text
    # El nombre de carta malicioso queda escapado en el HTML visible y el
    # cierre </script> va escapado dentro del JSON embebido; tampoco se
    # filtran rutas de esta maquina.
    assert "&lt;script&gt;" in html_text
    assert "<script>alert(1)</script>" not in html_text
    assert str(tmp_path) not in html_text
    assert "F:\\" not in html_text
    assert "C:\\" not in html_text
