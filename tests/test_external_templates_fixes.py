"""Pruebas de correcciones P0/P1/P2 sobre plantillas externas reales (.psd y .ai).

Cubre:
  1. tokens.extract_price_tokens: sufijos ('14$', '10$', '12.50$', '14€'),
     prefijo euro ('€14'), decimal partido por espacio ('$ 13 .50'), y cero
     falsos positivos en 'EST. 2017', '10 MAIN ST', '0123-456-7890', 'BEER 0.0'.
  2. Free Italian Restaurant Menu Template Design.psd (>= 8 precios) y
     Elegant Trifold Menu Design for Restaurant.psd (>= 16 precios).
  3. Menu 3 A4 02.ai y Menu 3 Tri-fold inside.ai: analyze_design_file detecta
     >= 15 precios reales, import_new_design_file crea template_id, products,
     product_prices, blueprint_slots y genera manifest.json + fondo CMYK
     rasterizado con pymupdf (price_layers no vacio).
  4. Menu 3 A4 02.psd: import_new_design_file genera manifest.json con
     price_layers poblados, fondo nativo limpio y compiled_manifest relativo
     (sin drive 'F:\\' ni 'C:\\').
"""

from __future__ import annotations

import json
import os
import sqlite3

import pytest
from PIL import Image

from autocarta import onboarding
from autocarta.blueprint import tokens
from autocarta.engines import illustrator_bridge as IB
from autocarta.engines.text_edit import apply_replacements

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TEST_CARTAS_DIR = os.path.join(ROOT, "99_ARCHIVO_VIEJO", "Test Cartas")


# --------------------------------------------------------------------------- #
# 1. Tokens: sufijos, euro, decimal partido y cero falsos positivos           #
# --------------------------------------------------------------------------- #
def test_extract_price_tokens_suffix_euro_split_decimal_and_no_false_positives():
    # Sufijo $ y €
    for raw, expected_amt, expected_suf in (
        ("14$", "14", "$"),
        ("10$", "10", "$"),
        ("12.50$", "12.50", "$"),
        ("14€", "14", "€"),
        ("12,50 €", "12.50", "€"),
    ):
        toks = tokens.extract_price_tokens(raw)
        assert len(toks) == 1, (raw, toks)
        t = toks[0]
        assert t["prefix"] == ""
        assert t["amount_str"] == expected_amt
        assert t["amount"] == expected_amt
        assert t["suffix"] == expected_suf
        assert t["has_currency_symbol"] is True
        # Verificar que apply_replacements sobre amount_start..amount_end preserva el simbolo sufijo
        rep = [{
            "start": t["amount_start"],
            "end": t["amount_end"],
            "old": raw[t["amount_start"]:t["amount_end"]],
            "new": "16",
        }]
        replaced = apply_replacements(raw, rep)
        assert replaced.endswith(expected_suf)
        assert replaced.startswith("16")

    # Prefijo Euro
    toks_eu = tokens.extract_price_tokens("€14")
    assert len(toks_eu) == 1
    assert toks_eu[0]["prefix"] == "€"
    assert toks_eu[0]["amount_str"] == "14"
    assert toks_eu[0]["suffix"] == ""

    # Decimal partido por espacio
    for raw_split in ("$ 13 .50", "$13 .50", "L $13. 5 0"):
        toks_sp = tokens.extract_price_tokens(raw_split)
        assert len(toks_sp) == 1, (raw_split, toks_sp)
        t = toks_sp[0]
        assert t["prefix"] == "$"
        assert t["amount_str"] == "13.50"
        assert t["amount"] == "13.50"
        assert "13" in raw_split[t["amount_start"]:t["amount_end"]]
        assert "5" in raw_split[t["amount_start"]:t["amount_end"]]

    # Cero falsos positivos en anos, direcciones, telefonos, alcohol 0.0
    for non_price in ("EST. 2017", "10 MAIN ST", "0123-456-7890", "BEER 0.0"):
        assert tokens.extract_price_tokens(non_price) == [], non_price


def test_find_illustrator_exe_is_cached():
    assert hasattr(IB.find_illustrator_exe, "cache_info")
    IB.find_illustrator_exe.cache_clear()
    first = IB.find_illustrator_exe()
    second = IB.find_illustrator_exe()
    assert first == second
    info = IB.find_illustrator_exe.cache_info()
    assert info.hits >= 1


# --------------------------------------------------------------------------- #
# 2. Plantillas PSD con precios sufijo ('15$', '14$', '10$')                  #
# --------------------------------------------------------------------------- #
def test_external_psd_suffix_prices_detection():
    italian_psd = os.path.join(
        TEST_CARTAS_DIR, "Free Italian Restaurant Menu Template Design.psd"
    )
    trifold_psd = os.path.join(
        TEST_CARTAS_DIR,
        "Elegant-Trifold-Menu-Design-for-Restaurant",
        "Elegant Trifold Menu Design for Restaurant.psd",
    )
    if not (os.path.isfile(italian_psd) and os.path.isfile(trifold_psd)):
        pytest.skip("archivos PSD de Test Cartas no disponibles en disco")

    info_italian = onboarding.analyze_design_file(italian_psd)
    assert info_italian["ok"] is True, info_italian
    assert info_italian["prices_count"] >= 8, info_italian

    info_trifold = onboarding.analyze_design_file(trifold_psd)
    assert info_trifold["ok"] is True, info_trifold
    assert info_trifold["prices_count"] >= 16, info_trifold


# --------------------------------------------------------------------------- #
# 3. Plantillas .ai reales: analisis, importacion SQLite y manifest CMYK      #
# --------------------------------------------------------------------------- #
def test_external_ai_templates_analyze_and_import(tmp_path):
    ai_a4_02 = os.path.join(
        TEST_CARTAS_DIR, "free-menu-pack-BrandPacks", "AIs", "Menu 3 A4 02.ai"
    )
    ai_trifold_in = os.path.join(
        TEST_CARTAS_DIR,
        "free-menu-pack-BrandPacks",
        "AIs",
        "Menu 3 Tri-fold inside.ai",
    )
    if not (os.path.isfile(ai_a4_02) and os.path.isfile(ai_trifold_in)):
        pytest.skip("archivos .ai de Test Cartas no disponibles en disco")

    for ai_path in (ai_a4_02, ai_trifold_in):
        analysis = onboarding.analyze_design_file(ai_path)
        assert analysis["ok"] is True, analysis
        assert analysis["format"] == "AI"
        assert analysis["prices_count"] >= 15, (ai_path, analysis["prices_count"])
        assert analysis["dishes_count"] >= 10, (ai_path, analysis["dishes_count"])
        assert isinstance(analysis["_inspected"], dict)

        db_path = str(tmp_path / (os.path.basename(ai_path) + ".sqlite"))
        compiled_root = str(tmp_path / ("compiled_" + os.path.basename(ai_path)))
        os.makedirs(compiled_root, exist_ok=True)

        imp = onboarding.import_new_design_file(
            ai_path,
            db_path,
            brand_name="BrandPacks AI",
            category_name="General",
            compiled_root=compiled_root,
            inspected_cache=analysis["_inspected"],
        )
        assert imp["ok"] is True, imp
        assert imp["template_id"] is not None
        assert imp["dishes_created"] >= 10
        assert imp["prices_created"] >= 15
        assert imp["slots_created"] >= 15
        assert imp["preview_manifest"] and os.path.isfile(imp["preview_manifest"])

        conn = sqlite3.connect(db_path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] >= 10
            assert conn.execute("SELECT COUNT(*) FROM product_prices").fetchone()[0] >= 15
            assert conn.execute("SELECT COUNT(*) FROM blueprint_slots").fetchone()[0] >= 15
        finally:
            conn.close()

        with open(imp["preview_manifest"], encoding="utf-8") as fh:
            manifest = json.load(fh)
        assert len(manifest["pages"]) >= 1
        page0 = manifest["pages"][0]
        assert len(page0["price_layers"]) >= 10
        assert all(pl.get("composite_inpaint") is True for pl in page0["price_layers"])
        bg_file = os.path.join(os.path.dirname(imp["preview_manifest"]), page0["background"])
        assert os.path.isfile(bg_file)
        with Image.open(bg_file) as im:
            assert im.mode == "CMYK"
            assert max(im.size) <= 1600
            assert im.info.get("icc_profile")


# --------------------------------------------------------------------------- #
# 4. Menu 3 A4 02.psd: price_layers poblados + compiled_manifest relativo     #
# --------------------------------------------------------------------------- #
def test_external_psd_manifest_price_layers_and_relative_compiled_manifest(tmp_path):
    psd_path = os.path.join(
        TEST_CARTAS_DIR, "free-menu-pack-BrandPacks", "Menu 3 A4 02.psd"
    )
    if not os.path.isfile(psd_path):
        pytest.skip("Menu 3 A4 02.psd no disponible en disco")

    db_path = str(tmp_path / "menu_3_a4_02.sqlite")
    compiled_root = str(tmp_path / "compiled")
    os.makedirs(compiled_root, exist_ok=True)

    imp = onboarding.import_new_design_file(
        psd_path,
        db_path,
        brand_name="Mod Cafe",
        category_name="General",
        compiled_root=compiled_root,
    )
    assert imp["ok"] is True, imp
    assert imp["prices_created"] >= 15
    assert imp["slots_created"] >= 15
    assert imp["preview_manifest"] and os.path.isfile(imp["preview_manifest"])

    with open(imp["preview_manifest"], encoding="utf-8") as fh:
        manifest = json.load(fh)
    assert len(manifest["pages"]) == 1
    p_layers = manifest["pages"][0]["price_layers"]
    assert len(p_layers) >= 15
    assert all(pl.get("composite_inpaint") is False for pl in p_layers)
    assert manifest["pages"][0].get("shared_background") is False
    assert all(pl.get("slots") for pl in p_layers)

    conn = sqlite3.connect(db_path)
    try:
        raw_meta = conn.execute(
            "SELECT metadata_json FROM templates WHERE id=?",
            (imp["template_id"],),
        ).fetchone()[0]
    finally:
        conn.close()
    meta = json.loads(raw_meta)
    rel_cm = meta["compiled_manifest"]
    assert not os.path.isabs(rel_cm), rel_cm
    assert "F:\\" not in rel_cm and "C:\\" not in rel_cm and ":" not in rel_cm
    assert rel_cm.endswith("manifest.json")
    assert os.path.isfile(os.path.join(compiled_root, rel_cm))
