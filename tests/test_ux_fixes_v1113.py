from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from autocarta import globals_link, onboarding, preview_engine as PE
from autocarta.card_audit import merge_text_fixes_into_plan
from autocarta.db.repository import CatalogRepository
from autocarta.inspector import tiff_psd_inspector
from autocarta.overflow_check import detect_catalog_overflows
from autocarta.webview_bridge import AutoCartaBridge


ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
INDEX_HTML = APP_JS.with_name("index.html")
STYLES_CSS = APP_JS.with_name("styles.css")
NOW = "2026-11-27T00:00:00+00:00"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.fixture(scope="module")
def app_js():
    return APP_JS.read_text(encoding="utf-8")


def function_source(js, name):
    match = re.search(
        rf"^  (?:async )?function {re.escape(name)}\([^\n]*\) \{{[\s\S]*?^  \}}$",
        js,
        re.MULTILINE,
    )
    assert match, f"No se encontró la función {name}"
    return match.group(0)


def run_node(script):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node no está disponible")
    result = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        creationflags=NO_WINDOW,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _price_layer(text: str, box_w: float = 20.0) -> dict:
    left = 100.0
    return {
        "layer_index": 10,
        "layer_path": "Pag 1 / Precio",
        "text": text,
        "match_text": text,
        "original_text": text,
        "new_text": text,
        "bbox": {"top": 60, "left": left, "bottom": 140, "right": left + box_w},
        "transform": [1.0, 0.0, 0.0, 1.0, left, 100.0],
        "shape_type": 0,
        "style_runs": [{
            "start": 0, "end": len(text), "font_name": "Arial",
            "font_size": 60.0, "leading": 72.0, "auto_leading": True,
        }],
        "calibration": {},
    }


def _overflow_project(tmp_path):
    ws = tmp_path / "ws"
    data_dir = ws / "data"
    comp = ws / "compiled" / "carta_fit"
    data_dir.mkdir(parents=True)
    comp.mkdir(parents=True)
    db_path = str(data_dir / "autocarta.sqlite")

    repo = CatalogRepository(db_path)
    try:
        brand_id = repo.ensure_brand("FIT", "Fit Test")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_path,"
            "metadata_json,created_at) VALUES(?,?,?,?,?,?,?)",
            (brand_id, variant_id, "bebidas", "Carta Fit", "masters/carta.tif",
             "{}", NOW),
        )
        template_id = int(cur.lastrowid)
        product, _ = repo.get_or_create_product(
            brand_id, "bebidas", "PRECIOS", "precio extremo", "Precio Extremo"
        )
        price_id = repo.insert_price(
            int(product["id"]), variant_id,
            current_price="61", final_price="61",
        )
        cur = repo.conn.execute(
            "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,"
            "layer_path,layer_name,token_start,token_end,amount_start,amount_end,"
            "prefix,original_token,original_amount,suffix,matched_dish_text,"
            "product_id,price_label,status,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (template_id, "fit-slot-1", "Pag 1", 10, "Pag 1 / Precio", "Precio",
             0, 3, 1, 3, "$", "$61", "61", "", "Precio Extremo",
             int(product["id"]), "default", "confirmed", NOW),
        )
        repo.conn.commit()
    finally:
        repo.close()

    manifest = {
        "slug": "carta_fit",
        "dpi": 300.0,
        "template": {"id": template_id, "name": "Carta Fit", "variant_id": variant_id},
        "pages": [{
            "name": "Pag 1", "slug": "pag_1", "background": "pag_1.tif",
            "width": 320, "height": 240, "dpi": 300.0,
            "price_layers": [_price_layer("$61")],
        }],
    }
    (comp / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return db_path, template_id, price_id, str(comp)


def test_page_guides_returns_distinct_horizontal_baselines_and_y_norm(tmp_path):
    layer = _price_layer("$51\r$57\r$36")
    layer.pop("calibration")
    layer["style_runs"][0]["font_name"] = "ArialMT"
    layer["slots"] = [
        {"id": index + 1, "slot_key": f"price-{index}", "line_index": index}
        for index in range(3)
    ]
    manifest = {
        "width": 320,
        "height": 400,
        "pages": [{
            "name": "Pag 1",
            "slug": "pag1",
            "background_info": {"width": 320, "height": 400, "dpi": 300},
            "price_layers": [layer],
        }],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = PE.get_page_guides(str(manifest_path), "pag1")

    assert result["ok"] is True, result
    horizontals = result["horizontal_guides"]
    assert len(horizontals) == 3
    assert [guide["line_index"] for guide in horizontals] == [0, 1, 2]
    assert horizontals[0]["baseline_px"] < horizontals[1]["baseline_px"] < horizontals[2]["baseline_px"]
    assert all(0 < guide["y_norm"] < 1 for guide in horizontals)
    assert all(guide["y_norm"] == guide["baseline_norm"] for guide in horizontals)

    app_js = APP_JS.read_text(encoding="utf-8")
    for name in ("renderGuidesOverlay", "loadSheetProofGuides", "renderSheetProofGuides"):
        source = function_source(app_js, name)
        assert re.search(r"\.y_norm\s*\?\?[^\n]*\.baseline_norm", source), name
        assert 'className = "guide-h"' in source, name


def test_unchanged_price_never_flags_false_overflow(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "autocarta.overflow_check._resolve_installed_font_path", lambda _name: None
    )
    db_path, template_id, price_id, compiled_root = _overflow_project(tmp_path)

    report = detect_catalog_overflows(
        db_path, "FIT", "General", menu_type="bebidas",
        template_ids=[template_id], compiled_root=compiled_root,
    )
    assert report["ok"] is True
    assert report["overflow_count"] == 0
    assert report["items"] == []

    repo = CatalogRepository(db_path)
    try:
        repo.update_price(price_id, final_price="6100")
        repo.conn.commit()
    finally:
        repo.close()

    report = detect_catalog_overflows(
        db_path, "FIT", "General", menu_type="bebidas",
        template_ids=[template_id], compiled_root=compiled_root,
    )
    assert report["overflow_count"] == 1
    assert report["items"][0]["product_price_id"] == price_id


def _multiline_layer(index, path, lines, *, left, right, visible=True):
    text = "\r".join(lines)
    runs = []
    pos = 0
    for line in lines:
        runs.append({
            "start": pos, "end": pos + len(line), "font_name": "Futura-Bold",
            "font_size": 50.0, "leading": 60.0, "auto_leading": True,
            "substring": line,
        })
        pos += len(line) + 1
    return {
        "index": index,
        "name": path.split(" / ")[-1],
        "path": path,
        "visible": visible,
        "effective_visible": visible,
        "bbox": {"top": 400, "left": left, "bottom": 1200, "right": right},
        "text": {
            "text": text,
            "transform": [1, 0, 0, 1, left, 400],
            "engine": {"style_runs": runs},
        },
    }


def test_onboarding_skips_jarra_intro_prefix_and_prefixes_subitems():
    names = _multiline_layer(
        60, "Pag 12 / Bebidas / nombres",
        [
            "LIMONADA DE LA CASA (350 ml) ......",
            "JARRA (2 L) DE:",
            "LIMONADA O NARANJADA ......",
            "LIMONADA DE LA CASA ......",
            "AGUA DE HORCHATA NATURAL ......",
            "AGUA DE JAMAICA NATURAL ......",
        ],
        left=100, right=800,
    )
    prices = _multiline_layer(
        61, "Pag 12 / Bebidas / precios",
        ["$ 75", "", "$ 178", "$ 229", "$ 192", "$ 178"],
        left=900, right=1000,
    )
    layers = [names, prices]
    inspected = {
        "file": "sintetica.tif", "filename": "sintetica.tif", "format": "TIFF",
        "layers": layers, "text_layers": list(layers),
        "groups": [
            {"path": "Pag 12", "name": "Pag 12", "visible": False},
            {"path": "Pag 12 / Bebidas", "name": "Bebidas", "visible": True},
        ],
        "warnings": [], "errors": [],
    }

    detections, _sections, _warnings = onboarding._extract_detections(
        inspected, [("Pag 12", layers, "Pag 12")], "bebidas", "Bebidas"
    )
    priced = [item for item in detections if item.get("price") is not None]
    assert len(priced) == 5
    assert not any(
        re.fullmatch(r"JARRA\s*\(2\s*L\)\s*DE\s*:?", item["name"], re.IGNORECASE)
        for item in priced
    )

    jarra = {
        re.sub(r"\s*\.{2,}\s*$", "", item["name"]).strip(): str(item["price"])
        for item in priced
        if item["name"].startswith("JARRA (2 L) DE ")
    }
    assert jarra == {
        "JARRA (2 L) DE LIMONADA O NARANJADA": "178",
        "JARRA (2 L) DE LIMONADA DE LA CASA": "229",
        "JARRA (2 L) DE AGUA DE HORCHATA NATURAL": "192",
        "JARRA (2 L) DE AGUA DE JAMAICA NATURAL": "178",
    }
    assert sum(str(item["price"]) == "75" for item in priced) == 1


def _global_text_layer(index, page, name, text, *, visible=True):
    path = f"{page} / {name}"
    return {
        "index": index,
        "name": name,
        "path": path,
        "page": page,
        "visible": visible,
        "effective_visible": visible,
        "bbox": {"top": 100, "left": 100, "bottom": 140, "right": 900},
        "text": {
            "text": text,
            "transform": [1, 0, 0, 1, 100, 100],
            "engine": {"style_runs": [{
                "start": 0, "end": len(text), "font_name": "Futura",
                "font_size": 40.0, "leading": 48.0, "auto_leading": True,
            }]},
        },
    }


def test_detect_global_texts_finds_repeated_legals_and_promos(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    data_dir = ws / "data"
    masters = ws / "masters"
    data_dir.mkdir(parents=True)
    masters.mkdir()
    source = masters / "carta.tif"
    source.write_bytes(b"synthetic")
    db_path = str(data_dir / "autocarta.sqlite")

    repo = CatalogRepository(db_path)
    try:
        brand_id = repo.ensure_brand("FIT", "Fit Test")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_path,"
            "metadata_json,created_at) VALUES(?,?,?,?,?,?,?)",
            (brand_id, variant_id, "bebidas", "Carta Global", "masters/carta.tif",
             "{}", NOW),
        )
        template_id = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()

    legal = "Todos nuestros precios incluyen IVA."
    promo = "+$49 hazlo paquete"
    layers = []
    index = 1
    for page_number in (1, 2, 3):
        page = f"Pag {page_number}"
        layers.append(_global_text_layer(index, page, "Legal", legal))
        index += 1
        if page_number <= 2:
            layers.append(_global_text_layer(index, page, "Promo", promo))
            index += 1
        layers.append(_global_text_layer(
            index, page, "Oculto", "AVISO INTERNO OCULTO", visible=False
        ))
        index += 1
        layers.append(_global_text_layer(index, page, "Precios", "$59\r$74"))
        index += 1

    inspected = {
        "file": str(source), "filename": source.name, "format": "TIFF",
        "layers": layers, "text_layers": list(layers),
        "groups": [
            {"path": f"Pag {number}", "name": f"Pag {number}", "visible": False}
            for number in (1, 2, 3)
        ],
        "warnings": [], "errors": [],
    }
    monkeypatch.setattr(tiff_psd_inspector, "inspect_file", lambda _path: inspected)

    result = globals_link.detect_global_texts(
        db_path, "FIT", "General", menu_type="bebidas"
    )
    assert result["ok"] is True
    groups = {group["text"]: group for group in result["groups"]}
    assert set(groups) == {legal, promo}
    assert groups[legal]["category"] == "legal"
    assert groups[legal]["page_count"] == 3
    assert groups[promo]["category"] == "promo"
    assert groups[promo]["page_count"] == 2

    by_index = {layer["index"]: layer for layer in layers}
    fixes = []
    for group in groups.values():
        assert len(group["occurrences"]) == group["page_count"]
        for occurrence in group["occurrences"]:
            layer = by_index[occurrence["layer_index"]]
            raw = layer["text"]["text"]
            assert occurrence["template_id"] == template_id
            assert occurrence["page_name"] == layer["page"]
            assert occurrence["layer_path"] == layer["path"]
            assert occurrence["start"] == 0
            assert occurrence["end"] == len(raw)
            assert occurrence["old"] == raw
            fixes.append({**occurrence, "new": raw})

    merged = merge_text_fixes_into_plan({"ready_updates": []}, inspected, fixes)
    assert merged["text_fixes_applied"] == 5
    assert merged["text_fixes_skipped"] == []


def test_price_input_sanitizer_blocks_letters_and_allows_formulas(app_js):
    expected = ["123.50", "$145", "=B1*1.12", "99"]
    script = (
        function_source(app_js, "sanitizePriceInputValue")
        + "\nconst values = [\n"
        + "  sanitizePriceInputValue(\"abc123.50xyz\", false),\n"
        + "  sanitizePriceInputValue(\"$145\", false),\n"
        + "  sanitizePriceInputValue(\"=B1*1.12\", true),\n"
        + "  sanitizePriceInputValue(\"hola99\", true),\n"
        + "];\nconsole.log(JSON.stringify(values));\n"
    )
    assert run_node(script) == expected


def test_audit_custom_edit_walk_bar_and_globals_texts_markup(app_js):
    html = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    for element_id in (
        "auditWalkBar", "btnAuditWalkPrev", "btnAuditWalkNext",
        "btnAuditWalkBack", "globalsTextsList",
    ):
        assert f'id="{element_id}"' in html
    assert 'data-globals-tab="texts"' in html

    assert "auditCustomText" in app_js
    for name in (
        "openAuditWalkAt", "stepAuditWalk", "returnToAuditModal", "loadGlobalTexts",
    ):
        assert function_source(app_js, name)
    assert "backdrop-filter" not in css


def test_bulk_edit_percent_from_base_does_not_compound(tmp_path):
    root = tmp_path / "ws"
    db_path = root / "data" / "autocarta.sqlite"
    db_path.parent.mkdir(parents=True)
    repo = CatalogRepository(str(db_path))
    try:
        brand_id = repo.ensure_brand("BASE", "Precios Base")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        price_ids = []
        for index, price in enumerate((100, 200)):
            product, _ = repo.get_or_create_product(
                brand_id, "desayunos", "", f"base item {index}", f"Base {index}"
            )
            price_ids.append(repo.insert_price(
                product["id"], variant_id, "default", active=1,
                current_price=str(price), final_price=str(price),
            ))
        repo.conn.commit()
    finally:
        repo.close()

    bridge = AutoCartaBridge(
        workspace_dir=str(root), db_path=str(db_path),
        compiled_root=str(root / "compiled"), exports_root=str(root / "exports"),
    )

    def final_prices():
        repo = CatalogRepository(str(db_path))
        try:
            return [Decimal(repo.conn.execute(
                "SELECT final_price FROM product_prices WHERE id=?", (pid,)
            ).fetchone()[0]) for pid in price_ids]
        finally:
            repo.close()

    steps = [
        ("+20%", [Decimal("120"), Decimal("240")],
         [Decimal("100"), Decimal("200")]),
        ("+30%", [Decimal("130"), Decimal("260")],
         [Decimal("120"), Decimal("240")]),
        ("+0%", [Decimal("100"), Decimal("200")],
         [Decimal("130"), Decimal("260")]),
    ]
    for formula, expected_new, expected_old in steps:
        result = bridge.bulk_edit_cells(
            price_ids, formula, "none", from_base=True
        )
        assert result["ok"] is True, result
        assert result["changed"] == 2
        assert not result["errors"]
        assert [Decimal(item["new_price"]) for item in result["items"]] == expected_new
        assert [Decimal(item["old_price"]) for item in result["items"]] == expected_old
        assert final_prices() == expected_new


def test_sheet_typing_multi_cell_routes_to_formula_bar(app_js):
    keyboard = app_js.split("// Teclado tipo Excel en Hoja de Cálculo:", 1)[1]
    handler = keyboard.split('document.addEventListener("keydown", (e) => {', 1)[1]
    handler = handler.split("\n    });", 1)[0]
    before_inline = handler.split("startInlineSheetEdit", 1)[0]

    assert re.search(r"\[0-9=\+\\-\.", handler)
    multi_cell = before_inline.index("state.selectedCells.length > 1")
    after_multi = before_inline[multi_cell:]
    assert '$("formulaInput")' in after_multi
    assert ".focus()" in after_multi
    assert "return;" in after_multi


def test_bootstrap_and_find_manifest_ignore_orphan_same_tid(tmp_path):
    """Un manifest huérfano con el mismo template.id no debe secuestrar get_bootstrap ni _find_manifest."""
    db_path = tmp_path / "data" / "autocarta.sqlite"
    db_path.parent.mkdir(parents=True)
    compiled_root = tmp_path / "compiled"

    repo = CatalogRepository(str(db_path))
    try:
        brand_id = repo.ensure_brand("MIVIEJOP", "Mi Viejo Pueblito")
        variant_id = repo.ensure_variant(brand_id, "Zacatlán", "Zacatlán")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_path,"
            "metadata_json,created_at) VALUES(?,?,?,?,?,?,?)",
            (brand_id, variant_id, "bebidas", "Carta Bebidas 2027 Zacatlán-MVP.tif",
             str(tmp_path / "Carta Bebidas 2027 Zacatlán-MVP.tif"),
             json.dumps({"compiled_manifest": "carta_bebidas_zacatlan/manifest.json"}), NOW),
        )
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()

    real_dir = compiled_root / "carta_bebidas_zacatlan"
    real_dir.mkdir(parents=True)
    (real_dir / "manifest.json").write_text(json.dumps({
        "manifest_version": 2,
        "width": 1000, "height": 1400, "dpi": 300,
        "template": {
            "id": tid, "brand_id": brand_id, "variant_id": 999,
            "menu_type": "bebidas",
            "name": "Carta Bebidas 2027 Zacatlán-MVP.tif",
            "source_name": "Carta Bebidas 2027 Zacatlán-MVP.tif",
        },
        "pages": [
            {"slug": "pag11", "name": "Pag 11", "background": "pag11.tif", "price_layers": []},
            {"slug": "pag12", "name": "Pag 12", "background": "pag12.tif", "price_layers": []},
            {"slug": "pag13", "name": "Pag 13", "background": "pag13.tif", "price_layers": []},
            {"slug": "pag14", "name": "Pag 14", "background": "pag14.tif", "price_layers": []},
        ],
    }), encoding="utf-8")

    # Carpeta huérfana alfabéticamente posterior con el MISMO template.id
    orphan_dir = compiled_root / "zzz_free_italian_menu"
    orphan_dir.mkdir(parents=True)
    (orphan_dir / "manifest.json").write_text(json.dumps({
        "manifest_version": 2,
        "width": 800, "height": 1000, "dpi": 300,
        "template": {
            "id": tid, "brand_id": 99, "variant_id": 99,
            "menu_type": "general",
            "name": "Free Italian Restaurant Menu.psd",
            "source_name": "Free Italian Restaurant Menu.psd",
        },
        "pages": [
            {"slug": "pag1", "name": "Pag 1", "background": "pag1.tif", "price_layers": []},
        ],
    }), encoding="utf-8")

    bridge = AutoCartaBridge(
        workspace_dir=str(tmp_path),
        db_path=str(db_path),
        compiled_root=str(compiled_root),
    )
    boot = bridge.get_bootstrap()
    assert boot["ok"] is True
    tpl = next(t for t in boot["templates"] if t["id"] == tid)
    assert tpl["compiled_pages"] == 4
    assert "carta_bebidas_zacatlan" in tpl["compiled_manifest"]

    mpath, mdata = bridge._find_manifest(tid)
    assert "carta_bebidas_zacatlan" in mpath
    assert len(mdata["pages"]) == 4
    assert mdata["template"]["variant_id"] == variant_id


def test_page_guides_without_geometry_keeps_one_guide_per_row(tmp_path, monkeypatch):
    """Sin geometria (fuente faltante/escala distinta) cada precio conserva su guia."""
    layer = _price_layer("$51\r$57\r$36")
    layer.pop("calibration")
    layer["slots"] = [
        {"id": index + 1, "slot_key": f"price-{index}", "line_index": index}
        for index in range(3)
    ]
    manifest = {
        "width": 320,
        "height": 400,
        "pages": [{
            "name": "Pag 1",
            "slug": "pag1",
            "background_info": {"width": 320, "height": 400, "dpi": 300},
            "price_layers": [layer],
        }],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(PE, "price_layer_geometry", lambda *_a, **_k: None)

    result = PE.get_page_guides(str(manifest_path), "pag1")

    assert result["ok"] is True, result
    horizontals = result["horizontal_guides"]
    assert len(horizontals) == 3
    ys = [guide["y_norm"] for guide in horizontals]
    assert len(set(ys)) == 3
    assert ys == sorted(ys)
    assert all(0 < y < 1 for y in ys)

