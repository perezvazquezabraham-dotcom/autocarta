from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess

import pytest

from autocarta.db.schema import init_db
from autocarta.db.unify_variants import (
    apply_variant_unifications,
    suggest_variant_unifications,
)
from autocarta.spellcheck import check_dish_name

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
INDEX_HTML = APP_JS.with_name("index.html")
STYLES_CSS = APP_JS.with_name("styles.css")
NOW = "2026-11-26T00:00:00+00:00"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _insert_template(conn, template_id, variant_id, name, manifest=None):
    metadata = {"compiled_manifest": manifest} if manifest else {}
    conn.execute(
        "INSERT INTO templates(id,brand_id,variant_id,menu_type,name,file_name,"
        "metadata_json,created_at) VALUES(?,1,?,'comidas',?,?,?,?)",
        (template_id, variant_id, name, name, json.dumps(metadata), NOW),
    )


def _insert_product(conn, product_id, display_name, page, portion=""):
    conn.execute(
        "INSERT INTO products(id,brand_id,menu_type,section,canonical_name,display_name,"
        "portion,created_at,updated_at) VALUES(?,1,'comidas',?,?,?,?,?,?)",
        (product_id, page, "%s #%s" % (display_name.casefold(), product_id),
         display_name, portion, NOW, NOW),
    )


def _insert_price(conn, product_id, variant_id, price, label="default"):
    cursor = conn.execute(
        "INSERT INTO product_prices(product_id,variant_id,price_label,current_price,"
        "raw_excel_price,final_price,active_in_variant,updated_at)"
        " VALUES(?,?,?,?,?,?,1,?)",
        (product_id, variant_id, label, price, price, price, NOW),
    )
    return int(cursor.lastrowid)


def _insert_slot(conn, template_id, slot_key, page, product_id, y, x, text,
                 price_label="default"):
    bbox = {"layer_bbox": {"top": y - 10, "left": x - 10,
                           "bottom": y + 30, "right": x + 10}, "line_y": y}
    cursor = conn.execute(
        "INSERT INTO blueprint_slots(template_id,slot_key,page_name,layer_index,layer_path,"
        "token_start,token_end,amount_start,amount_end,original_token,original_amount,"
        "layer_text_sha256,matched_dish_text,product_id,price_label,status,bbox_json,updated_at)"
        " VALUES(?,?,?,1,?,0,4,1,4,'$100','100',?,?,?,?,'auto_matched',?,?)",
        (template_id, slot_key, page, "Pag / %s" % text,
         hashlib.sha256(text.encode("utf-8")).hexdigest(), text, product_id,
         price_label, json.dumps(bbox), NOW),
    )
    return int(cursor.lastrowid)


def _project(tmp_path, source_rows, target_rows, page):
    data = tmp_path / "ws" / "data"
    data.mkdir(parents=True)
    db_path = data / "autocarta.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        init_db(conn)
        conn.execute(
            "INSERT INTO brands(id,code,name,created_at) VALUES(1,'MIVIEJOP','Mi Viejo Pueblito',?)",
            (NOW,),
        )
        conn.executemany(
            "INSERT INTO variants(id,brand_id,code,name) VALUES(?,1,?,?)",
            [(1, "Inglés", "Inglés"), (2, "U.G", "U.G")],
        )
        _insert_template(conn, 1, 1, "English")
        _insert_template(conn, 2, 2, "UG")
        for variant_id, template_id, rows in (
            (1, 1, source_rows),
            (2, 2, target_rows),
        ):
            for product_id, name, price, y, x in rows:
                _insert_product(conn, product_id, name, page)
                _insert_price(conn, product_id, variant_id, str(price))
                _insert_slot(
                    conn, template_id, "%s:%s" % (template_id, product_id),
                    page, product_id, y, x, name,
                )
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_spellcheck_accepts_azteca_and_gordita_with_bilingual_catalog():
    catalog_vocab = [
        "AZTEC SOUP",
        "SOPA AZTECA (250 ml)",
        "GORDITA ZACATLÁN (30 g)",
        "GORDITAS VERACRUZANAS (2 Pz)",
        "MEXICAN EGGS",
        "HUEVOS MEXICANA",
    ]
    for name in (
        "SOPA AZTECA (250 ml)",
        "AZTECA",
        "GORDITA ZACATLÁN (30 g)",
        "GORDITAS VERACRUZANAS (2 Pz)",
    ):
        assert check_dish_name(name, catalog_vocab=catalog_vocab)["flags"] == []

    invented = check_dish_name(
        "ZACAPULCA", catalog_vocab=["ZACAPULC", "ZACAPULCA"]
    )
    assert invented["flags"] == []

    for typo in ("CHILAQILES", "MACCIATO"):
        flags = check_dish_name(typo, catalog_vocab=catalog_vocab)["flags"]
        assert any(
            flag["word"] == typo and flag["severity"] == "typo"
            for flag in flags
        )


def test_unify_prefers_characteristic_words_when_positions_swapped(tmp_path):
    db_path = _project(
        tmp_path,
        [
            (101, "TLAYOYOS FROM CUETZALAN (5 Pcs)", 140, 100, 100),
            (102, "POBLANO CHALUPAS (5 Pcs)", 109, 200, 100),
        ],
        [
            (201, "CHALUPAS POBLANAS (5 Pz)", 109, 100, 100),
            (202, "TLAYOYOS DE CUETZALAN (5 Pz)", 140, 200, 100),
        ],
        "Pag 2",
    )
    result = suggest_variant_unifications(
        str(db_path), None, "MIVIEJOP", "comidas", "Inglés", "U.G"
    )
    by_source = {item["source_product_id"]: item for item in result["candidates"]}

    assert set(by_source) == {101, 102}
    assert by_source[101]["target_name"] == "TLAYOYOS DE CUETZALAN (5 Pz)"
    assert by_source[102]["target_name"] == "CHALUPAS POBLANAS (5 Pz)"
    assert by_source[101]["auto_checked"] is True
    assert by_source[102]["auto_checked"] is True


def test_unify_matches_bilingual_culinary_equivalents(tmp_path):
    db_path = _project(
        tmp_path,
        [
            (101, "BEAN CREAM (180 ml)", 102, 100, 100),
            (102, "Spaghetti XEX", 295, 200, 100),
            (103, "TUNA SALAD", 169, 300, 100),
        ],
        [
            (201, "CREMA DE FRIJOL (180 ml)", 102, 115, 100),
            (202, "Espagueti XEX", 295, 185, 100),
            (203, "ENSALADA DE ATÚN", 169, 325, 100),
        ],
        "Pag 1",
    )
    result = suggest_variant_unifications(
        str(db_path), None, "MIVIEJOP", "comidas", "Inglés", "U.G"
    )
    by_source = {item["source_product_id"]: item for item in result["candidates"]}

    assert set(by_source) == {101, 102, 103}
    assert by_source[101]["target_product_id"] == 201
    assert by_source[102]["target_product_id"] == 202
    assert by_source[103]["target_product_id"] == 203
    assert all(item["confidence"] >= 75 for item in by_source.values())
    assert result["unmatched_source"] == []


def test_apply_unify_remaps_secondary_price_label_to_target_label(tmp_path):
    db_path = _project(
        tmp_path,
        [(101, "Spaghetti XEX", 295, 100, 100)],
        [],
        "Pag 1",
    )
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE product_prices SET price_label='individual'"
            " WHERE product_id=101 AND variant_id=1 AND price_label='default'"
        )
        conn.execute(
            "UPDATE blueprint_slots SET price_label='individual'"
            " WHERE template_id=1 AND product_id=101 AND price_label='default'"
        )
        _insert_product(conn, 201, "Espagueti XEX", "Pag 1")
        _insert_price(conn, 201, 2, "295", "individual")
        _insert_price(conn, 201, 2, "79", "paquete")
        _insert_price(conn, 101, 1, "79", "opcion_2")
        secondary_slot_id = _insert_slot(
            conn, 1, "en:101:opcion_2", "Pag 1", 101, 200, 100,
            "Spaghetti XEX", price_label="opcion_2",
        )
        conn.execute(
            "UPDATE blueprint_slots SET original_token='$79', original_amount='79'"
            " WHERE id=?",
            (secondary_slot_id,),
        )
        conn.commit()
    finally:
        conn.close()

    result = apply_variant_unifications(
        str(db_path), [{"source_product_id": 101, "target_product_id": 201}]
    )
    assert result["merged_count"] == 1
    assert result["moved_prices"] == 2
    assert result["moved_slots"] == 2

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT 1 FROM products WHERE id=101").fetchone() is None
        prices = conn.execute(
            "SELECT price_label,final_price FROM product_prices"
            " WHERE product_id=201 AND variant_id=1 ORDER BY price_label"
        ).fetchall()
        assert {row["price_label"] for row in prices} == {"individual", "paquete"}
        assert {row["price_label"]: row["final_price"] for row in prices} == {
            "individual": "295", "paquete": "79",
        }
        slots = conn.execute(
            "SELECT id,price_label,matched_dish_text FROM blueprint_slots"
            " WHERE template_id=1 AND product_id=201 ORDER BY id"
        ).fetchall()
        assert len(slots) == 2
        assert {row["price_label"] for row in slots} == {"individual", "paquete"}
        secondary = conn.execute(
            "SELECT price_label,matched_dish_text FROM blueprint_slots WHERE id=?",
            (secondary_slot_id,),
        ).fetchone()
        assert secondary["price_label"] == "paquete"
        assert secondary["matched_dish_text"] == "Spaghetti XEX"
    finally:
        conn.close()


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


def _css_rule(css, selector):
    match = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", css)
    assert match, f"No se encontró la regla CSS {selector}"
    return match.group(1)


def test_unify_modal_search_target_picker_and_arrow_alignment(app_js):
    html = INDEX_HTML.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    assert 'id="unifySearchInput"' in html
    assert 'id="unifyMenuBadge"' in html

    arrow = _css_rule(css, ".unify-arrow")
    assert re.search(r"display\s*:\s*inline-flex\s*;", arrow)
    assert re.search(r"align-items\s*:\s*center\s*;", arrow)
    target_wrap = _css_rule(css, ".unify-target-wrap")
    assert re.search(r"display\s*:\s*flex\s*;", target_wrap)
    assert re.search(r"align-items\s*:\s*center\s*;", target_wrap)
    assert "unify-target-search-btn" in function_source(app_js, "unifyVariantsRowHtml")

    script = r"""
const assert = require("node:assert/strict");
class El {
  constructor() {
    this.children = [];
    this.dataset = {};
    this.className = "";
    this.innerHTML = "";
    this.textContent = "";
    this.innerText = "";
    this.value = "";
    this.checked = false;
    this.hidden = false;
    this.style = {};
    this.classList = {
      contains: (name) => this.className.split(/\s+/).includes(name),
      add() {},
      remove() {},
    };
  }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
}
const makeRow = (sourceId, text, checked) => {
  const check = new El();
  check.className = "unify-check";
  check.checked = checked;
  const target = new El();
  target.className = "unify-target-select";
  target.value = "801";
  const source = new El();
  source.textContent = text;
  const sourceName = new El();
  sourceName.textContent = text;
  const row = new El();
  row.dataset = {
    sourceId: String(sourceId),
    suggested: "true",
    search: text,
    baseSearch: text,
  };
  row.textContent = text;
  row.innerText = text;
  row.querySelector = (selector) => selector === ".unify-check" ? check
    : selector === ".unify-target-select" ? target
    : selector === ".unify-source" ? source
    : selector === ".unify-source-name" ? sourceName : null;
  check.closest = () => row;
  target.closest = () => row;
  return { row, check };
};
const rows = [
  makeRow(1001, "SOPA AZTECA (250 ml)", true),
  makeRow(1002, "CREMA DE FRIJOL (180 ml)", false),
];
const list = new El();
list.querySelectorAll = (selector) => selector === ".unify-row"
  ? rows.map((entry) => entry.row) : [];
const elements = {
  unifySearchInput: new El(),
  unifyList: list,
  unifyMenuBadge: new El(),
};
const $ = (id) => elements[id];
const snapshot = () => rows.map(({ row, check }) => ({
  hidden: row.hidden === true || row.style.display === "none",
  checked: check.checked,
}));
""" + function_source(app_js, "normalizeUnifySearch") + "\n" + function_source(
    app_js, "filterUnifyVariantsList"
) + r"""
elements.unifySearchInput.value = "FRIJOL";
filterUnifyVariantsList();
const filtered = snapshot();
elements.unifySearchInput.value = "";
filterUnifyVariantsList();
const cleared = snapshot();
console.log(JSON.stringify({ filtered, cleared }));
"""
    result = run_node(script)
    assert result["filtered"] == [
        {"hidden": True, "checked": True},
        {"hidden": False, "checked": False},
    ]
    assert result["cleared"] == [
        {"hidden": False, "checked": True},
        {"hidden": False, "checked": False},
    ]
