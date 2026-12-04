"""Regresiones P0/P1 de onboarding: multipagina, caras, centavos y salud.

Datos sinteticos: no depende de los PSD reales del corpus.
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal

import numpy as np
import pytest
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta import card_audit, onboarding
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import native_compositor as NC
from autocarta.exporter import template_compiler as TC


# --------------------------------------------------------------------------- #
# Helpers sinteticos                                                          #
# --------------------------------------------------------------------------- #
def _seg(text, font="Montserrat-Bold", size=42):
    return {
        "start": 0, "end": len(text), "substring": text,
        "font_name": font, "font_size": size,
        "leading": size * 1.2, "auto_leading": False,
    }


def _layer(index, path, text, *, font="Montserrat-Bold", size=42,
           top=300, left=100, width=500):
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
            "engine": {"style_runs": [_seg(text, font, size)]},
        },
    }


def _inspected(layers, groups=None, *, dpi=300.0, color_mode="CMYK",
               icc_name=None):
    if groups is None:
        groups = []
        seen = set()
        for layer in layers:
            parts = layer["path"].split(" / ")
            for end in range(1, len(parts) + 1):
                path = " / ".join(parts[:end])
                if path not in seen:
                    seen.add(path)
                    groups.append({"path": path, "name": parts[end - 1],
                                   "visible": True, "effective_visible": True})
    return {
        "format": "PSD", "filename": "synthetic.psd", "file": "synthetic.psd",
        "width": 1000, "height": 1000, "dpi": dpi, "color_mode": color_mode,
        "icc_profile_name": icc_name,
        "layers": layers, "text_layers": layers, "groups": groups,
        "artboards": [], "smart_objects": [], "warnings": [], "errors": [],
    }


def _detections(layers, groups=None, pages=None):
    inspected = _inspected(layers, groups)
    if pages is None:
        pages = onboarding._group_pages(inspected)
    return onboarding._extract_detections(
        inspected, pages, "general", "General")


def _write_tif(path, *, ink=True):
    arr = np.zeros((40, 60, 4), dtype=np.uint8)
    if ink:
        arr[..., 1] = 200
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF")


class _FakeDoc:
    def __init__(self, *, width=200, height=200, dpi=300.0,
                 color_mode="CMYK", icc_profile=None, roots=()):
        self.records = [{"index": 1}]
        self.width = width
        self.height = height
        self.dpi = dpi
        self.color_mode = color_mode
        self.icc_profile = icc_profile
        self.tree = {"children": [
            {"kind": "group", "name": name} for name in roots]}


def _install_fake_native(monkeypatch, calls, *, width=200, height=200,
                         dpi=300.0, roots=()):
    doc = _FakeDoc(width=width, height=height, dpi=dpi, roots=roots)
    monkeypatch.setattr(NC, "open_layered_document", lambda _path: doc)

    def fake_render(_doc, **kwargs):
        calls.append(kwargs)
        out_w = kwargs.get("max_dim") or width
        out_h = kwargs.get("max_dim") or height
        return np.zeros((int(out_h), int(out_w), 4), dtype=np.uint8), None

    def fake_save(_arr, path, **_kwargs):
        with open(path, "wb") as fh:
            fh.write(b"tiff")
        return path

    monkeypatch.setattr(NC, "render_page_bg_and_orig_native", fake_render)
    monkeypatch.setattr(NC, "save_cmyk_tiff", fake_save)
    return doc


def _base_manifest(pages, *, generated_by="autocarta.onboarding"):
    return {
        "generated_by": generated_by,
        "width": 100, "height": 100, "preview_scale": 0.5,
        "source_dpi": 300.0, "source_width": 200, "source_height": 200,
        "color_mode": "CMYK", "icc_profile_name": "Coated FOGRA39",
        "pages": pages,
    }


# --------------------------------------------------------------------------- #
# P1-4: caras In-Side / Out-Side y secciones decorativas                      #
# --------------------------------------------------------------------------- #
def test_named_page_roots_recognize_faces_but_not_decor():
    for name in ("In-Side", "Out-Side", "Inside", "Outside", "Front",
                 "Back", "Front Side", "Back Side", "Pag 3", "Página 4"):
        assert onboarding._is_named_page_root(name) is True, name
    for name in ("Background", "Logo", "Title", "Group 1", "Precios"):
        assert onboarding._is_named_page_root(name) is False, name


def test_group_pages_splits_in_side_and_out_side():
    layers = [
        _layer(1, "Food Bifold / In-Side / TACOS", "TACOS $10\r"),
        _layer(2, "Food Bifold / Out-Side / SOPA", "SOPA $20\r"),
    ]
    inspected = _inspected(layers, groups=[
        {"path": "Food Bifold", "name": "Food Bifold", "visible": True},
        {"path": "Food Bifold / In-Side", "name": "In-Side", "visible": False},
        {"path": "Food Bifold / Out-Side", "name": "Out-Side", "visible": False},
    ])
    pages = onboarding._group_pages(inspected)
    assert [name for name, _layers, _root in pages] == ["In-Side", "Out-Side"]
    assert [root for _name, _layers, root in pages] == [
        "Food Bifold / In-Side", "Food Bifold / Out-Side"]


def test_decor_section_roots_do_not_inflate_a_single_page():
    layers = [
        _layer(1, "Página 1 / TACOS", "TACOS $10\r"),
    ]
    groups = [
        {"path": "Página 1", "name": "Página 1", "visible": True},
        {"path": "Background", "name": "Background", "visible": True},
        {"path": "Logo", "name": "Logo", "visible": True},
        {"path": "Title", "name": "Title", "visible": True},
    ]
    pages = onboarding._group_pages(_inspected(layers, groups=groups))
    assert [name for name, _layers, _root in pages] == ["Pag 1"]

    assert TC.identify_pages({"groups": groups, "layers": []}) == ["Página 1"]


# --------------------------------------------------------------------------- #
# P0: multipagina nativa y fullres de PSB / PSD plano                         #
# --------------------------------------------------------------------------- #
def test_attach_preview_manifest_enables_native_multipage(tmp_path, monkeypatch):
    master = tmp_path / "carta.psd"
    master.write_bytes(b"fake psd")
    layers = [
        _layer(1, "Pag 1 / TACOS", "TACOS $10\r"),
        _layer(2, "Pag 2 / SOPA", "SOPA $20\r"),
    ]
    inspected = _inspected(layers, groups=[
        {"path": "Pag 1", "name": "Pag 1", "visible": True},
        {"path": "Pag 2", "name": "Pag 2", "visible": True},
    ])
    captured = {}

    def fake_build(*_args, **kwargs):
        captured.update(kwargs)
        return str(tmp_path / "compiled" / "ok" / "manifest.json")

    monkeypatch.setattr(onboarding, "_build_preview_manifest", fake_build)
    path = onboarding._attach_preview_manifest(
        str(tmp_path / "compiled"), 7, str(master), {"file_name": master.name},
        {}, inspected=inspected, prepared_slots=[],
        grouped_pages=onboarding._group_pages(inspected), warnings=[])

    assert path == str(tmp_path / "compiled" / "ok" / "manifest.json")
    assert captured["compile_multipage_native"] is True


def test_attach_preview_rebuilds_old_shared_background_manifest(
        tmp_path, monkeypatch):
    master = tmp_path / "carta.psd"
    master.write_bytes(b"fake psd")
    layers = [
        _layer(1, "Pag 1 / TACOS", "TACOS $10\r"),
        _layer(2, "Pag 2 / SOPA", "SOPA $20\r"),
    ]
    inspected = _inspected(layers, groups=[
        {"path": "Pag 1", "name": "Pag 1", "visible": True},
        {"path": "Pag 2", "name": "Pag 2", "visible": True},
    ])
    st = os.stat(master)
    old_dir = tmp_path / "compiled" / "viejo"
    old_dir.mkdir(parents=True)
    old_manifest = {
        "template": {"id": 7, "name": master.name, "source_name": master.name},
        "source_size": st.st_size, "source_mtime_ns": st.st_mtime_ns,
        "pages": [
            {"name": "Pag 1", "slug": "pag1", "shared_background": True},
            {"name": "Pag 2", "slug": "pag2", "shared_background": True},
        ],
    }
    (old_dir / "manifest.json").write_text(json.dumps(old_manifest),
                                           encoding="utf-8")
    called = {"n": 0}

    def fake_build(*_args, **_kwargs):
        called["n"] += 1
        return str(tmp_path / "compiled" / "nuevo" / "manifest.json")

    monkeypatch.setattr(onboarding, "_build_preview_manifest", fake_build)
    onboarding._attach_preview_manifest(
        str(tmp_path / "compiled"), 7, str(master), {"file_name": master.name},
        {}, inspected=inspected, prepared_slots=[],
        grouped_pages=onboarding._group_pages(inspected), warnings=[])

    assert called["n"] == 1


def test_multipage_preview_native_writes_one_background_per_page(
        tmp_path, monkeypatch):
    master = tmp_path / "carta.psd"
    master.write_bytes(b"fake psd")
    calls = []
    _install_fake_native(monkeypatch, calls, width=2000, height=1000)
    layers = [
        _layer(1, "Pag 1 / TACOS", "TACOS $10\r"),
        _layer(2, "Pag 2 / SOPA", "SOPA $20\r"),
    ]
    inspected = _inspected(layers, groups=[
        {"path": "Pag 1", "name": "Pag 1", "visible": True},
        {"path": "Pag 2", "name": "Pag 2", "visible": True},
    ])
    warnings = ["Maestro CMYK sin perfil ICC embebido; se asumirá "
                "Coated FOGRA39 para vista previa y exportación."]
    manifest_path = onboarding._build_preview_manifest(
        str(tmp_path / "compiled"), 7, str(master),
        {"brand_id": 1, "variant_id": 1, "menu_type": "comidas"}, {},
        inspected=inspected, prepared_slots=[],
        grouped_pages=onboarding._group_pages(inspected),
        compile_multipage_native=True, warnings=warnings)

    manifest = json.loads(open(manifest_path, encoding="utf-8").read())
    assert manifest["generated_by"] == "autocarta.exporter.native_compositor"
    backgrounds = [p["background"] for p in manifest["pages"]]
    assert len(backgrounds) == 2 and len(set(backgrounds)) == 2
    assert "shared_background" not in manifest["pages"][0]
    assert sum("perfil ICC" in w for w in warnings) == 1


def test_flat_single_page_psd_fullres_renders_whole_document(
        tmp_path, monkeypatch):
    master = tmp_path / "plano.psd"
    master.write_bytes(b"fake psd")
    calls = []
    _install_fake_native(monkeypatch, calls, width=200, height=200, dpi=300.0)
    manifest = _base_manifest([{
        "name": "Página 1", "slug": "pag1",
        "background": "pag_01_bg.tif", "background_exists": True,
        "background_info": {"width": 100, "height": 100},
        "price_layers": [],
    }])

    full = onboarding.build_fullres_export_manifest(
        manifest, str(master), str(tmp_path / "work"))

    assert full is not None
    assert calls and calls[0]["page_name"] is None
    page = full["pages"][0]
    assert page["background"].startswith("full_pag1")
    assert page["background_info"]["dpi"] == 300.0
    assert full["width"] == 200 and full["height"] == 200


def test_psb_multipage_fullres_compiles_each_page(tmp_path, monkeypatch):
    master = tmp_path / "carta.psb"
    master.write_bytes(b"fake psb")
    calls = []
    _install_fake_native(monkeypatch, calls, width=200, height=200, dpi=300.0,
                         roots=("Pag 1", "Pag 2"))
    manifest = _base_manifest([
        {"name": "Pag 1", "page_root": "Pag 1", "slug": "pag1",
         "background": "pag_01_bg.tif", "background_exists": True,
         "background_info": {"width": 100, "height": 100}, "price_layers": []},
        {"name": "Pag 2", "page_root": "Pag 2", "slug": "pag2",
         "background": "pag_01_bg.tif", "background_exists": True,
         "background_info": {"width": 100, "height": 100}, "price_layers": []},
    ])

    full = onboarding.build_fullres_export_manifest(
        manifest, str(master), str(tmp_path / "work"))

    assert full is not None
    assert [c["page_name"] for c in calls] == ["Pag 1", "Pag 2"]
    backgrounds = [p["background"] for p in full["pages"]]
    assert len(set(backgrounds)) == 2
    assert all(name != "full_bg.tif" for name in backgrounds)


# --------------------------------------------------------------------------- #
# P0-2: $8 + .50 en capas separadas                                           #
# --------------------------------------------------------------------------- #
def test_split_decimal_keeps_physical_amount_and_warns():
    layers = [
        _layer(1, "Pag 1 / Card / GARLIC BREAD", "GARLIC BREAD\r",
               top=100, left=100),
        _layer(2, "Pag 1 / Card / $8", "$8\r", top=100, left=500, width=44),
        _layer(3, "Pag 1 / Card / .50", ".50\r", font="DMSans-Bold", size=25,
               top=105, left=546, width=36),
    ]
    dets, _sections, warnings = _detections(layers)
    priced = [d for d in dets if d["price"] is not None]
    assert len(priced) == 1
    assert priced[0]["price"] == Decimal("8")
    slot = priced[0]["slot"]
    assert slot.get("detected_amount") in (None, "8")
    assert slot["bbox_json"]["split_decimal"]["decimal_layer_index"] == 3
    assert any("centavos en capa separada" in w and "se conservó" in w
               for w in warnings)


# --------------------------------------------------------------------------- #
# P1: matcher sin perder precios ni nombres                                   #
# --------------------------------------------------------------------------- #
def test_lorem_price_is_kept_with_placeholder_and_warning():
    layers = [
        _layer(1, "Pag 1 / LOREM IPSUM", "LOREM IPSUM\r", top=100, left=100),
        _layer(2, "Pag 1 / $8", "$8\r", top=100, left=500, width=44),
    ]
    dets, _sections, warnings = _detections(layers)
    priced = [d for d in dets if d["price"] is not None]
    assert len(priced) == 1
    assert priced[0]["name"].startswith("Platillo sin nombre")
    assert any("sin nombre de platillo" in w and "no perderlos" in w
               for w in warnings)


def test_description_lines_are_not_used_as_dish_titles():
    for text in ("Base de salsa de la casa",
                 "Con crema batida y nuez",
                 "Normal o descafeinado",
                 "Dos tazas de cortesía por mesa",
                 "Pregunta por nuestra selección",
                 "Caliente o frío"):
        assert onboarding._looks_like_description_line(text) is True, text
    for text in ("Pizza Margherita", "Café americano", "Sopa de tortilla"):
        assert onboarding._looks_like_description_line(text) is False, text


def test_section_only_headings_do_not_create_ghost_dishes():
    for text in ("bebidas", "calientes", "FRIAS", "POSTRES", "Jugos",
                 "Antojos", "sopas", "TAKE", "AWAY", "7am - 7pm"):
        assert onboarding._is_section_only_heading(text) is True, text

    layers = [
        _layer(1, "Pag 1 / BEBIDAS", "BEBIDAS\r", size=42, top=50),
        _layer(2, "Pag 1 / POSTRES", "POSTRES\r", size=42, top=120),
        _layer(3, "Pag 1 / TACOS", "TACOS\r", size=42, top=300),
    ]
    dets, _sections, _warnings = _detections(layers)
    names = {d["name"] for d in dets}
    assert "TACOS" in names
    assert "BEBIDAS" not in names and "POSTRES" not in names


def test_menu_with_one_drinks_sheet_is_not_inferred_as_bebidas(tmp_path):
    tif = tmp_path / "carta.psd"
    tif.write_bytes(b"fake")
    inspected = _inspected([
        _layer(1, "Pag 1 / Desayunos", "Desayunos\r", size=60, top=40),
        _layer(2, "Pag 1 / Comida corrida", "Comida corrida\r", size=60, top=140),
        _layer(3, "Pag 2 / Bebidas", "Bebidas\r", size=60, top=40),
        _layer(4, "Pag 2 / Cafe", "Cafe americano\rCafe latte\rCafe express\r",
               size=30, top=140),
    ], groups=[
        {"path": "Pag 1", "name": "Pag 1", "visible": True},
        {"path": "Pag 2", "name": "Pag 2", "visible": True},
    ])
    assert onboarding._infer_menu_type(str(tif), inspected) != "bebidas"


def test_price_does_not_take_a_dish_from_its_right_column():
    layers = [
        _layer(1, "Pag 1 / Card / PAPAS FRITAS", "PAPAS FRITAS\r",
               top=100, left=900, width=200),
        _layer(2, "Pag 1 / Card / TACOS", "TACOS\r",
               top=100, left=100, width=200),
        _layer(3, "Pag 1 / Card / $10", "$10\r", top=100, left=500, width=60),
    ]
    dets, _sections, _warnings = _detections(layers)
    priced = [d for d in dets if d["price"] is not None]
    assert len(priced) == 1
    assert priced[0]["name"] == "TACOS"


# --------------------------------------------------------------------------- #
# P1: portada, warnings de rasterizado y salud                                #
# --------------------------------------------------------------------------- #
def test_analyze_cover_with_text_and_no_prices_uses_clear_warning(
        tmp_path, monkeypatch):
    tif = tmp_path / "Menu 3 A4 01.tif"
    tif.write_bytes(b"fake")
    inspected = _inspected([
        _layer(1, "Menu 3 A4 01", "Menu 3 A4 01\r", size=60),
        _layer(2, "Fotografia", "Fotografia de portada\r", font="ArialMT",
               size=20),
    ])
    monkeypatch.setattr(onboarding, "inspect_file", lambda _p: inspected)

    analysis = onboarding.analyze_design_file(str(tif))

    assert analysis["ok"] is True
    joined = " ".join(analysis["warnings"])
    assert "parece portada o sin precios detectados" in joined
    assert onboarding._WARN_NO_TEXT_LAYERS not in joined
    assert analysis["import_health"]["counts"]["pages_without_prices"] == 1


def test_ai_raster_failure_is_warned_not_silent(tmp_path):
    ai = tmp_path / "carta.ai"
    ai.write_bytes(b"no es un pdf")
    inspected = _inspected([], dpi=300.0)
    warnings = []

    manifest_path = onboarding._build_preview_manifest(
        str(tmp_path / "compiled"), 4, str(ai),
        {"brand_id": 1, "variant_id": 1, "menu_type": "comidas"}, {},
        inspected=inspected, prepared_slots=[], warnings=warnings)

    assert manifest_path and os.path.isfile(manifest_path)
    assert any("No se pudo rasterizar el .ai" in w for w in warnings)


def test_blank_preview_warning_reaches_result_warnings(tmp_path, monkeypatch):
    tif = tmp_path / "blanco.tif"
    tif.write_bytes(b"fake")

    def fake_bg(_path, _out_dir, inspected=None, status=None):
        if status is not None:
            status["background_blank"] = True
        return {
            "path": os.path.join(str(tmp_path / "compiled"), "pag_01_bg.tif"),
            "width": 100, "height": 100, "dpi": 100.0, "color_mode": "CMYK",
            "icc_name": "Coated FOGRA39", "scale": 1.0, "source_dpi": 300.0,
        }

    monkeypatch.setattr(onboarding, "_extract_preview_background", fake_bg)
    warnings = []
    onboarding._build_preview_manifest(
        str(tmp_path / "compiled"), 4, str(tif),
        {"brand_id": 1, "variant_id": 1, "menu_type": "comidas"}, {},
        inspected=_inspected([], dpi=300.0), prepared_slots=[], warnings=warnings)

    assert onboarding._BLANK_COMPOSITE_WARNING in warnings


def test_build_import_health_summary_flags_actionable_items():
    summary = onboarding.build_import_health_summary({
        "pages_count": 3,
        "prices_count": 10,
        "_health_stats": {
            "pages": 3, "pages_without_prices": 1, "unmatched_prices": 2,
            "split_prices": 1, "missing_fonts": [], "low_dpi": 1,
            "low_dpi_value": 120.0, "icc_assumed": True,
            "shared_background_pages": 2,
        },
    }, missing_fonts=["ArialMT"])

    assert summary["status"] == "warn"
    codes = {item["code"] for item in summary["items"]}
    assert codes == {"pages_without_prices", "unmatched_prices", "split_prices",
                     "missing_fonts", "low_dpi", "icc_assumed",
                     "shared_background_pages"}
    assert summary["counts"] == {
        "pages": 3, "pages_without_prices": 1, "unmatched_prices": 2,
        "split_prices": 1, "missing_fonts": 1, "low_dpi": 1,
        "icc_assumed": 1, "shared_background_pages": 2,
    }
    clean = onboarding.build_import_health_summary({"pages_count": 1,
                                                     "prices_count": 3})
    assert clean["status"] == "ok" and clean["items"] == []


def test_import_multipage_reports_shared_background_in_health(
        tmp_path, monkeypatch):
    tif = tmp_path / "desayunos.tif"
    _write_tif(tif)
    layers, groups = [], []
    for n in (1, 2):
        page = "Pag %d" % n
        groups.append({"path": page, "name": page, "visible": True})
        layers.append(_layer(n - 1, page, "Platillo %d $%d0\r" % (n, n),
                             top=100 * n))
    inspected = _inspected(layers, groups=groups)
    monkeypatch.setattr(onboarding, "inspect_file", lambda _p: inspected)

    result = onboarding.import_new_design_file(
        str(tif), str(tmp_path / "catalogo.sqlite"), brand_name="MVP",
        category_name="Desayunos", compiled_root=str(tmp_path / "compiled"),
        inspected_cache=inspected)

    assert result["ok"] is True, result
    assert result["import_health"]["counts"]["shared_background_pages"] == 2
    assert any("comparten un solo fondo" in w for w in result["warnings"])


# --------------------------------------------------------------------------- #
# P1: card_audit sin falsos rojos                                             #
# --------------------------------------------------------------------------- #
def _slot(key, product_id, amount, *, confidence, status):
    return {
        "slot_key": key, "page_name": "Pag 1", "layer_index": int(amount),
        "layer_path": "Pag 1 / $%s" % amount, "layer_name": "$%s" % amount,
        "layer_visible": 1, "line_index": 0, "token_start": 0, "token_end": 3,
        "amount_start": 1, "amount_end": 3, "original_token": "$%s" % amount,
        "original_amount": str(amount), "prefix": "", "suffix": "",
        "is_inline": False, "layer_text_sha256": "",
        "matched_dish_text": "Platillo %s" % key,
        "dish_layer_path": "Pag 1 / Platillo %s" % key,
        "product_id": product_id, "confidence": confidence, "status": status,
        "price_label": "default", "bbox_json": {}, "candidates_json": [],
        "expected_line_context": "Platillo %s $%s" % (key, amount),
    }


def test_card_audit_does_not_red_flag_direct_import_prices(tmp_path):
    db = str(tmp_path / "catalogo.sqlite")
    repo = CatalogRepository(db)
    try:
        brand_id = repo.ensure_brand("TEST", "Test")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        products = []
        for name, price in (("Tacos", 10), ("Sopa", 20), ("Flan", 30)):
            prod, _created = repo.get_or_create_product(
                brand_id, "comidas", "General", name.lower(), name)
            repo.insert_price(prod["id"], variant_id, current_price=str(price),
                              final_price=str(price))
            products.append(prod)
        template = {
            "brand_id": brand_id, "variant_id": variant_id,
            "menu_type": "comidas", "name": "Carta",
            "file_path": str(tmp_path / "carta.psd"),
            "file_name": "carta.psd", "rel_path": "carta.psd",
            "metadata_json": {},
        }
        slots = [
            _slot("a", products[0]["id"], 10, confidence=0.0,
                  status="auto_matched"),
            _slot("b", products[1]["id"], 20, confidence=0.0,
                  status="unmatched"),
            _slot("c", products[2]["id"], 30, confidence=0.30,
                  status="auto_matched"),
        ]
        onboarding._save_template_and_slots(repo.conn, template, slots)
        repo.conn.commit()
    finally:
        repo.close()

    report = card_audit.audit_catalog_vs_cards(
        db, brand_id=brand_id, variant_id=variant_id)

    risky = {risk["product_id"] for risk in report["price_risks"]}
    assert products[0]["id"] not in risky
    assert products[1]["id"] in risky
    assert products[2]["id"] in risky
    direct = [r for r in report["price_risks"]
              if r["product_id"] == products[0]["id"]]
    assert direct == []


def test_card_audit_compares_multi_price_slots_by_price_label(tmp_path):
    """Un producto con varios precios (vaso $68 y jarra $175) no da rojo falso."""
    db = str(tmp_path / "catalogo_multi.sqlite")
    repo = CatalogRepository(db)
    try:
        brand_id = repo.ensure_brand("TEST", "Test")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        prod, _ = repo.get_or_create_product(
            brand_id, "bebidas", "Bebidas", "limonada", "Limonada")
        repo.insert_price(prod["id"], variant_id, current_price="68",
                          final_price="68", price_label="default")
        repo.insert_price(prod["id"], variant_id, current_price="175",
                          final_price="175", price_label="jarra")
        template = {
            "brand_id": brand_id, "variant_id": variant_id,
            "menu_type": "bebidas", "name": "Carta Bebidas",
            "file_path": str(tmp_path / "bebidas.tif"),
            "file_name": "bebidas.tif", "rel_path": "bebidas.tif",
            "metadata_json": {},
        }
        slot_vaso = _slot("vaso", prod["id"], 68, confidence=0.0,
                          status="auto_matched")
        slot_jarra = _slot("jarra", prod["id"], 175, confidence=0.0,
                           status="auto_matched")
        slot_jarra["price_label"] = "jarra"
        onboarding._save_template_and_slots(
            repo.conn, template, [slot_vaso, slot_jarra])
        repo.conn.commit()
    finally:
        repo.close()

    report = card_audit.audit_catalog_vs_cards(
        db, brand_id=brand_id, variant_id=variant_id)
    assert report["price_risks"] == [], report["price_risks"]
