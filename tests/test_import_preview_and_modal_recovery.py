from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from PIL import Image

from autocarta.db.schema import init_db
from autocarta.webview_bridge import AutoCartaBridge


ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
STYLES_CSS = ROOT / "autocarta" / "webview_app" / "styles.css"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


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


def _insert_slot(conn, slot_id, template_id, product_id, page_name):
    conn.execute(
        "INSERT INTO blueprint_slots (id, template_id, slot_key, page_name, layer_index,"
        " layer_path, line_index, token_start, token_end, amount_start, amount_end,"
        " original_token, original_amount, matched_dish_text, product_id, status,"
        " bbox_json, updated_at) VALUES (?, ?, ?, ?, 0, ?, 0, 0, 1, 0, 1, '$100',"
        " '100', ?, ?, 'auto_matched', '{\"line_y\": 100}', '2026-11-25')",
        (slot_id, template_id, f"slot-{slot_id}", page_name,
         f"{page_name} / precio {slot_id}", f"Producto {product_id}", product_id),
    )


def _live_snapshot_bridge(tmp_path):
    db_path = tmp_path / "data" / "autocarta.sqlite"
    db_path.parent.mkdir()
    compiled_root = tmp_path / "compiled"
    compiled_root.mkdir()
    conn = sqlite3.connect(db_path)
    try:
        init_db(conn)
        conn.execute(
            "INSERT INTO brands (id, code, name, created_at) VALUES (5, 'UG', 'U.G', '2026-11-26')"
        )
        conn.execute(
            "INSERT INTO variants (id, brand_id, code, name) VALUES (9, 5, 'General', 'General')"
        )
        template_specs = [
            (43, "comidas", "Carta Comidas 2027 UG (Impares)-MVP-18-11.psb",
             "carta_comidas_2027_ug_impares_mvp_18_11", [1, 3, 5, 7, 9]),
            (44, "comidas", "Carta Comidas 2027 UG (Pares)-MVP-18-11.psb",
             "carta_comidas_2027_ug_pares_mvp_18_11", [2, 4, 6, 8, 10]),
            (45, "desayunos", "Cartas Desayunos 2027 UG (IMPARES)-MVP.tif",
             "cartas_desayunos_2027_ug_impares_mvp", [1, 3, 5, 7, 9]),
            (46, "desayunos", "Cartas Desayunos 2027 UG (PARES)-MVP.tif",
             "cartas_desayunos_2027_ug_pares_mvp", [2, 4, 6, 8, 10]),
        ]
        for template_id, menu, name, directory, page_numbers in template_specs:
            metadata = {
                "source_file": name,
                "pages": [f"Pag {number}" for number in page_numbers],
                "language": "es",
                "currency": "MXN",
                "structure": "pag_folders",
                "compiled_manifest": f"{directory}/manifest.json",
                "compiled_pages": 5,
            }
            conn.execute(
                "INSERT INTO templates (id, brand_id, variant_id, menu_type, name, file_name,"
                " rel_path, metadata_json, created_at) VALUES (?, 5, 9, ?, ?, ?, ?, ?, '2026-11-26')",
                (template_id, menu, name, name, name, json.dumps(metadata)),
            )
            out_dir = compiled_root / directory
            out_dir.mkdir()
            pages = []
            for index, number in enumerate(page_numbers, start=1):
                background = f"pag{number}_bg_cmyk.tif"
                Image.new("RGB", (10, 10), "white").save(out_dir / background, format="TIFF")
                pages.append({
                    "name": f"Pag {number}",
                    "slug": f"pag{number}",
                    "background": background,
                    "background_exists": True,
                    "background_info": {
                        "width": 969,
                        "height": 1400,
                        "dpi": 109.4,
                        "color_mode": "RGB",
                    },
                    "price_layers": [],
                })
            manifest = {
                "manifest_version": 1,
                "template": {
                    "id": template_id,
                    "brand_id": 5,
                    "variant_id": 9,
                    "menu_type": menu,
                    "name": name,
                },
                "width": 969,
                "height": 1400,
                "dpi": 109.4,
                "color_mode": "RGB",
                "pages": pages,
            }
            (out_dir / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
            )

        for product_id in range(1067, 1229):
            menu = "comidas" if product_id <= 1129 else "desayunos"
            conn.execute(
                "INSERT INTO products (id, brand_id, menu_type, section, canonical_name,"
                " display_name, created_at, updated_at) VALUES (?, 5, ?, 'Pag 1', ?, ?,"
                " '2026-11-26', '2026-11-26')",
                (product_id, menu, f"producto-{product_id}", f"Producto {product_id}"),
            )
        priced = list(range(1067, 1123)) + list(range(1130, 1216))
        slot_id = 1000
        for offset, product_id in enumerate(priced):
            menu = "comidas" if product_id <= 1129 else "desayunos"
            if menu == "comidas":
                template_id = 43 if offset % 2 == 0 else 44
                page_number = [1, 3, 5, 7, 9][(offset // 2) % 5] if template_id == 43 \
                    else [2, 4, 6, 8, 10][(offset // 2) % 5]
            else:
                local_offset = offset - 56
                template_id = 45 if local_offset % 2 == 0 else 46
                page_number = [1, 3, 5, 7, 9][(local_offset // 2) % 5] if template_id == 45 \
                    else [2, 4, 6, 8, 10][(local_offset // 2) % 5]
            conn.execute(
                "INSERT INTO product_prices (product_id, variant_id, current_price, final_price,"
                " updated_at) VALUES (?, 9, '100', '100', '2026-11-26')",
                (product_id,),
            )
            _insert_slot(conn, slot_id, template_id, product_id, f"Pag {page_number}")
            slot_id += 1
        conn.commit()
    finally:
        conn.close()

    (tmp_path / "config.json").write_text(json.dumps({
        "ui_state": {
            "brand_code": "MIVIEJOP",
            "category_code": "U.G",
            "menu": "bebidas",
            "template_id": 28,
            "page_slug": "pag1",
            "icc_profile": "Coated FOGRA39 (ISO 12647-2:2004)",
            "view": "preview",
            "preview_split_pct": 47.0,
            "skip_home_on_start": False,
        }
    }), encoding="utf-8")
    return AutoCartaBridge(
        workspace_dir=str(tmp_path),
        db_path=str(db_path),
        compiled_root=str(compiled_root),
        exports_root=str(tmp_path / "exports"),
    )


def test_live_snapshot_bootstrap_and_pages_are_complete(tmp_path):
    bridge = _live_snapshot_bridge(tmp_path)
    boot = bridge.get_bootstrap()
    assert boot["ok"]
    assert boot["active_brand"]["id"] == 5
    assert boot["active_brand"]["code"] == "UG"
    assert boot["categories"] == [{
        "id": 9, "brand_id": 5, "code": "General", "name": "General", "folder_hint": None,
    }]
    assert boot["menus"] == ["desayunos", "comidas"]
    assert [item["id"] for item in boot["templates"]] == [43, 44, 45, 46]
    assert all(item["variant_id"] == 9 for item in boot["templates"])
    assert all(item["compiled"] is True for item in boot["templates"])
    assert all(item["compiled_pages"] == 5 for item in boot["templates"])
    assert boot["ui_state"]["brand_code"] == "MIVIEJOP"
    assert boot["ui_state"]["menu"] == "bebidas"

    for template_id in (43, 44, 45, 46):
        pages = bridge.get_template_pages(template_id)
        assert pages["ok"], pages.get("error")
        assert pages["count"] == 5
        assert [page["slug"] for page in pages["pages"]] == [
            f"pag{number}" for number in (
                [1, 3, 5, 7, 9] if template_id in (43, 45) else [2, 4, 6, 8, 10]
            )
        ]

    breakfast = bridge.list_sheet_rows("UG", "General", "desayunos")
    meals = bridge.list_sheet_rows("UG", "General", "comidas")
    assert breakfast["ok"] and breakfast["count"] == 86
    assert meals["ok"] and meals["count"] == 56
    assert {row["template_id"] for row in breakfast["rows"]} == {45, 46}
    assert {row["template_id"] for row in meals["rows"]} == {43, 44}


def test_restored_context_selects_imported_variant_and_menu():
    js = APP_JS.read_text(encoding="utf-8")
    script = """
const assert = require("node:assert/strict");
const MENU_ORDER = ["desayunos", "comidas", "cenas", "bebidas", "postres", "general"];
""" + function_source(js, "sortMenus") + "\n" \
        + function_source(js, "templatesForCategory") + "\n" \
        + function_source(js, "reconcileTemplateContext") + "\n" \
        + function_source(js, "pickTemplatesForContext") + """
const state = {
  activeBrand: { id: 5, code: "UG" },
  activeCategory: { id: 8, code: "U.G" },
  categories: [{ id: 8, code: "U.G" }, { id: 9, code: "General" }],
  activeMenu: "bebidas",
  menus: ["desayunos", "comidas", "bebidas"],
  templates: [
    { id: 43, brand_id: 5, variant_id: 9, menu_type: "comidas", compiled: true },
    { id: 44, brand_id: 5, variant_id: 9, menu_type: "comidas", compiled: true },
    { id: 45, brand_id: 5, variant_id: 9, menu_type: "desayunos", compiled: true },
    { id: 46, brand_id: 5, variant_id: 9, menu_type: "desayunos", compiled: true },
  ],
};
assert.equal(reconcileTemplateContext(true), true);
assert.equal(state.activeCategory.id, 9);
assert.equal(state.activeMenu, "desayunos");
assert.deepEqual(pickTemplatesForContext().map((item) => item.id), [45, 46]);
state.activeMenu = "comidas";
reconcileTemplateContext(true);
assert.deepEqual(pickTemplatesForContext().map((item) => item.id), [43, 44]);
console.log(JSON.stringify({ category: state.activeCategory.code, menu: state.activeMenu }));
"""
    assert run_node(script) == {"category": "General", "menu": "comidas"}


def test_stale_page_response_cannot_erase_newly_imported_preview():
    js = APP_JS.read_text(encoding="utf-8")
    script = """
const assert = require("node:assert/strict");
const elements = {};
function element() { return { value: "", max: "", textContent: "", innerHTML: "" }; }
const $ = (id) => elements[id] || (elements[id] = element());
let linksSeq = 0;
let templatePagesSeq = 0;
const state = {
  activeBrand: { id: 5 }, activeCategory: { id: 9 }, activeMenu: "desayunos",
  pages: [], activePage: null, activeTemplate: null, linkGroups: [],
  selectedGroupId: null, selectedSlotId: null, selectedProductId: null,
  linkPageW: 0, linkPageH: 0, context: "old",
  templates: [
    { id: 28, brand_id: 5, variant_id: 9, menu_type: "desayunos", compiled: true, context: "old" },
    { id: 45, brand_id: 5, variant_id: 9, menu_type: "desayunos", compiled: true, context: "new" },
  ],
};
const pending = [];
async function api(method, templateId) {
  return new Promise((resolve) => pending.push({ templateId, resolve }));
}
function pickTemplatesForContext() {
  return state.templates.filter((item) => item.context === state.context);
}
function renderPagePaginator() {}
function updatePageSpecsLabel() {}
""" + function_source(js, "loadTemplatePages") + """
const oldLoad = loadTemplatePages();
state.context = "new";
const newLoad = loadTemplatePages();
pending[1].resolve({ ok: true, pages: [{ name: "Pag 1", slug: "pag1", width: 969, height: 1400, dpi: 109.4 }] });
await newLoad;
assert.equal(state.activePage.slug, "pag1");
pending[0].resolve({ ok: true, pages: [] });
await oldLoad;
assert.equal(state.activePage.slug, "pag1");
assert.equal(state.activeTemplate.id, 45);
console.log(JSON.stringify({ slug: state.activePage.slug, templateId: state.activeTemplate.id }));
"""
    assert run_node("(async () => {\n" + script + "\n})().catch((error) => { console.error(error); process.exit(1); });") == {"slug": "pag1", "templateId": 45}


def test_modal_recovers_and_native_picker_hides_backdrop():
    js = APP_JS.read_text(encoding="utf-8")
    script = """
const assert = require("node:assert/strict");
const state = { isImporting: false, isExporting: false, fontModalBusy: false, license: null };
const cards = { importModal: { style: {} }, exportModal: { style: {} } };
const modals = [
  { id: "importModal", hidden: true, querySelector: () => cards.importModal },
  { id: "exportModal", hidden: false, querySelector: () => cards.exportModal },
];
const $ = (id) => modals.find((modal) => modal.id === id) || null;
const document = {
  querySelectorAll(selector) { return selector.includes(":not([hidden])") ? modals.filter((modal) => !modal.hidden) : modals; },
  querySelector(selector) { return selector.includes(":not([hidden])") ? modals.find((modal) => !modal.hidden) || null : null; },
};
async function api(method) {
  assert.equal(modals[0].hidden, true);
  assert.equal(method, "pick_design_files");
  if (failPicker) throw new Error("picker");
  return { ok: true, paths: ["a.psb"] };
}
let failPicker = false;
""" + function_source(js, "canCloseModal") + "\n" \
        + function_source(js, "openModal") + "\n" \
        + function_source(js, "closeModal") + "\n" \
        + function_source(js, "withNativePicker") + """
openModal("importModal");
assert.equal(modals[0].hidden, false);
assert.equal(modals[1].hidden, true);
const picked = await withNativePicker("pick_design_files");
assert.deepEqual(picked.paths, ["a.psb"]);
assert.equal(modals[0].hidden, false);
failPicker = true;
await assert.rejects(withNativePicker("pick_design_files"), /picker/);
assert.equal(modals[0].hidden, false);
state.isImporting = true;
assert.equal(canCloseModal(modals[0]), false);
state.isImporting = false;
closeModal("importModal");
assert.equal(modals[0].hidden, true);
console.log(JSON.stringify({ recovered: true, busyClose: false }));
"""
    assert run_node("(async () => {\n" + script + "\n})().catch((error) => { console.error(error); process.exit(1); });") == {"recovered": True, "busyClose": False}


def test_import_wizard_setup_error_closes_backdrop():
    js = APP_JS.read_text(encoding="utf-8")
    script = """
const assert = require("node:assert/strict");
const state = { importView: "wizard", wizardStep: 1, manageReturnMode: "wizard" };
const modal = { id: "importModal", hidden: true, querySelector: () => ({ style: {} }) };
const $ = (id) => id === "importModal" ? modal : null;
const document = { querySelectorAll: () => [] };
const messages = [];
const console = { error: () => {}, log: (value) => process.stdout.write(value + "\\n") };
function toast(message) { messages.push(message); }
function populateDesignDefaults() {}
function renderExtraCats() { throw new Error("fallo DOM"); }
function renderDesignFileList() {}
function renderDesignMenuTable() {}
function renderMiniGrid() {}
function updateImportChrome() {}
""" + function_source(js, "openModal") + "\n" \
        + function_source(js, "closeModal") + "\n" \
        + function_source(js, "openImportWizard") + """
openImportWizard();
assert.equal(modal.hidden, true);
assert.equal(messages.length, 1);
console.log(JSON.stringify({ hidden: modal.hidden, alerted: messages.length }));
"""
    assert run_node(script) == {"hidden": True, "alerted": 1}


def test_modal_css_has_no_webview_blur_or_hidden_entrance_frame():
    js = APP_JS.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")
    assert "if (e.target === bd && canCloseModal(bd)) closeModal(bd.id);" in js
    assert "if (canCloseModal(modal)) closeModal(modal.id);" in js
    assert "noBackdropClose" not in js
    backdrop = re.search(r"\.modal-backdrop\s*\{([^}]+)\}", css).group(1)
    card = re.search(r"\.modal-card\s*\{([^}]+)\}", css).group(1)
    license_backdrop = re.search(r"\.license-gate-backdrop\s*\{([^}]+)\}", css).group(1)
    assert "backdrop-filter" not in backdrop
    assert "animation:" not in backdrop
    assert "animation:" not in card
    assert "backdrop-filter" not in license_backdrop


def test_native_dialog_shows_window_and_serializes_picker_calls():
    calls = []

    class FakeWindow:
        def show(self):
            calls.append("show")

        def create_file_dialog(self, dialog, **kwargs):
            calls.append(("dialog", dialog, kwargs))
            return ("a.psb", "b.tif")

    bridge = AutoCartaBridge.__new__(AutoCartaBridge)
    bridge._window = FakeWindow()
    bridge._dialog_lock = threading.Lock()
    fake_webview = SimpleNamespace(OPEN_DIALOG=10)
    with mock.patch.dict("sys.modules", {"webview": fake_webview}):
        result = bridge.pick_design_files()
    assert result == {"ok": True, "path": "a.psb", "paths": ["a.psb", "b.tif"]}
    assert calls[0] == "show"
    assert calls[1][0] == "dialog"
    assert calls[1][1] == 10
    assert calls[1][2]["allow_multiple"] is True


def test_orphan_manifest_rebinds_by_template_name_after_checkpoint_restore(tmp_path):
    bridge = _live_snapshot_bridge(tmp_path)
    # Simulate checkpoint restore where manifest.json on disk kept stale template.id=999
    # while DB has active template.id=45 with the exact same file name.
    manifest_file = next((tmp_path / "compiled").rglob("manifest.json"))
    data = json.loads(manifest_file.read_text(encoding="utf-8"))
    orig_tid = int(data["template"]["id"])
    data["template"]["id"] = 999
    manifest_file.write_text(json.dumps(data), encoding="utf-8")

    boot = bridge.get_bootstrap()
    assert boot["ok"]
    tpl = next(item for item in boot["templates"] if item["id"] == orig_tid)
    assert tpl["compiled"] is True
    assert tpl["compiled_pages"] == 5

    pages = bridge.get_template_pages(orig_tid)
    assert pages["ok"]
    assert pages["count"] == 5
