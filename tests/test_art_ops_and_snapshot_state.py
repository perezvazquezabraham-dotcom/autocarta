"""Parte 2B (A2 + A3): cola duradera de arte y snapshots completos.

A2: aprobar ops de A y B en la misma transacción que el catálogo, reiniciar,
exportar solo A (B queda pendiente exactamente una vez), reintentar A sin
re-aplicar y exportar B una sola vez. Contrato JS por Node.

A3: snapshot nombrado y checkpoint de sesión restauran SQLite +
``global_text_edits``/``linked_complements`` de ``config.json`` reemplazando
las claves de proyecto, sin tocar las preferencias de esta máquina.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from autocarta import excel_sync
from autocarta.db import art_ops
from autocarta.db.repository import CatalogRepository
from autocarta.db.schema import init_db
from autocarta.excel.importer import canonical_name
from autocarta.webview_bridge import AutoCartaBridge

NOW = "2026-11-24T00:00:00+00:00"
ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"


# --------------------------------------------------------------------------- #
# Proyecto sintético con dos plantillas (A/B) y tres precios                  #
# --------------------------------------------------------------------------- #
def _tiny_tif(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"II*\x00" + b"\x00" * 64)
    return str(path)


def _project(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    db = str(ws / "data" / "autocarta.sqlite")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    repo = CatalogRepository(db)
    tids = {}
    pids = {}
    try:
        brand_id = repo.ensure_brand("TEST", "Test Brand")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        for label in ("A", "B"):
            master = _tiny_tif(ws / ("master_%s.tif" % label))
            comp = ws / "compiled" / ("carta_%s" % label.lower())
            comp.mkdir(parents=True, exist_ok=True)
            (comp / "pag_1.tif").write_bytes(b"II*\x00" + b"\x00" * 32)
            cur = repo.conn.execute(
                "INSERT INTO templates(brand_id, variant_id, menu_type, name,"
                " file_path, metadata_json, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (brand_id, variant_id, "comidas", "Carta %s" % label,
                 master, "{}", NOW))
            tids[label] = int(cur.lastrowid)
            manifest = {
                "slug": "carta_%s" % label.lower(), "dpi": 300.0,
                "template": {"id": tids[label], "name": "Carta %s" % label,
                             "variant_id": variant_id},
                "pages": [{"name": "Pag 1", "slug": "pag_1",
                           "background": "pag_1.tif", "width": 80, "height": 100,
                           "dpi": 300.0, "price_layers": []}],
            }
            (comp / "manifest.json").write_text(json.dumps(manifest),
                                                encoding="utf-8")
        for name, price in (("Platillo A", 90), ("Platillo B", 100),
                            ("Platillo Precio", 110)):
            pid = repo.conn.execute(
                "INSERT INTO products(brand_id, menu_type, section,"
                " canonical_name, display_name, portion, is_active, created_at,"
                " updated_at) VALUES (?,?,'',?,?,NULL,1,?,?)",
                (brand_id, "comidas", canonical_name(name), name, NOW, NOW),
            ).lastrowid
            repo.conn.execute(
                "INSERT INTO product_prices(product_id, variant_id, price_label,"
                " current_price, final_price, active_in_variant, updated_at)"
                " VALUES (?,?,'default',?,?,1,?)",
                (pid, variant_id, str(price), str(price), NOW))
            pids[name] = pid
        repo.conn.commit()
    finally:
        repo.close()
    bridge = AutoCartaBridge(
        workspace_dir=str(ws), db_path=db,
        compiled_root=str(ws / "compiled"), exports_root=str(ws / "exports"))
    bridge._check_license_gate = lambda: None
    return bridge, brand_id, variant_id, tids, pids


def _pending_rows(db_path, template_id=None, status="pending"):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        tids = [template_id] if template_id is not None else None
        return art_ops.list_pending_art_ops(conn, template_ids=tids, status=status)
    finally:
        conn.close()


def _price(db_path, product_id, variant_id):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT final_price FROM product_prices WHERE product_id=?"
            " AND variant_id=? AND price_label='default'",
            (product_id, variant_id)).fetchone()[0]
    finally:
        conn.close()


def _set_price(db_path, product_id, variant_id, value):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE product_prices SET final_price=?, updated_at=?"
            " WHERE product_id=? AND variant_id=? AND price_label='default'",
            (value, NOW, product_id, variant_id))
        conn.commit()
    finally:
        conn.close()


def _enqueue_op(db_path, template_id, layer_index):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = art_ops.enqueue_pending_art_ops(conn, [{
            "op_type": "text_fix",
            "payload": {"template_id": template_id, "layer_index": layer_index,
                        "start": 0, "end": 2, "old": "aa", "new": "bb"},
            "template_id": template_id}])
        conn.commit()
        return rows[0]["op_id"]
    finally:
        conn.close()


def _removal_payload(template_id, name, layer_index):
    return {"mode": "mvc_list", "template_id": template_id,
            "template_name": "Carta", "page": "Pag 1", "dish_name": name,
            "ordinal": 0, "layer_index": layer_index,
            "layer_path": "Pag 1/%s" % name,
            "price_layer_index": layer_index + 100,
            "price_layer_path": "Pag 1/Precios"}


def _fake_plan_dish_additions(_inspect, additions):
    fixes = [{
        "id": "dish_addition:%s:%s" % (a["template_id"], a["dish_name"]),
        "kind": "dish_addition", "template_id": a["template_id"],
        "layer_index": 7, "layer_path": "Pag 1/Lista", "start": 0, "end": 1,
        "old": "x", "new": "x\r" + a["dish_name"],
    } for a in additions]
    return {"ok": True, "text_replacements": fixes, "catalog_only": [],
            "summary": {"planned_in_art": len(additions),
                        "catalog_only_count": 0}}


def _fake_ps_exporter(calls):
    def fake(source_tif, db_path, template_id, out_dir, keep_open=None, **kw):
        calls.append({"template_id": int(template_id),
                      "text_fixes": kw.get("text_fixes") or [],
                      "dish_removals": kw.get("dish_removals") or []})
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / ("carta_%s_editable.tif" % template_id)
        path.write_bytes(b"fake-editable")
        return {"ok": True, "editable_tiff": str(path), "warnings": [],
                "text_fixes_applied": [], "dish_removals_summary": {}}
    return fake


def _photoshop_engine(bridge, monkeypatch):
    eng = {"render_engine": "photoshop", "effective_engine": "photoshop",
           "photoshop_available": True, "photoshop_running": False,
           "photoshop_exe": "C:/Fake/Photoshop.exe"}
    monkeypatch.setattr(bridge, "_resolve_render_engine",
                        lambda *a, **k: dict(eng))
    monkeypatch.setattr("autocarta.engines.photoshop_bridge.is_photoshop_running",
                        lambda: False)


# --------------------------------------------------------------------------- #
# A2: identidad e idempotencia de la cola                                     #
# --------------------------------------------------------------------------- #
def test_a2_enqueue_idempotent_and_applied_never_resurrects_automatically():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    op = {"op_type": "text_fix", "template_id": 5,
          "payload": {"template_id": 5, "layer_index": 3, "start": 0, "end": 2,
                      "old": "aa", "new": "bb"}}
    first = art_ops.enqueue_pending_art_ops(conn, [op])
    changed = {"op_type": "text_fix", "template_id": 5,
               "payload": {"template_id": 5, "layer_index": 3, "start": 0,
                           "end": 2, "old": "aa", "new": "cc"}}
    second = art_ops.enqueue_pending_art_ops(conn, [changed])
    assert first[0]["op_id"] == second[0]["op_id"]
    pending = art_ops.list_pending_art_ops(conn)
    assert len(pending) == 1 and pending[0]["payload"]["new"] == "cc"

    assert art_ops.mark_art_ops_applied(conn, [first[0]["op_id"]]) == 1
    assert art_ops.mark_art_ops_applied(conn, [first[0]["op_id"]]) == 0
    art_ops.enqueue_pending_art_ops(conn, [op])
    assert art_ops.list_pending_art_ops(conn) == []
    assert len(art_ops.list_pending_art_ops(conn, status="applied")) == 1

    # Re-encolado explícito (decisión nueva del usuario) sí reactiva.
    rows = art_ops.replace_pending_art_ops(conn, [op])
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    conn.close()


# --------------------------------------------------------------------------- #
# A2: aprobar A + B, reiniciar, exportar solo A y reintentar                  #
# --------------------------------------------------------------------------- #
def test_a2_approval_restart_and_partial_export(tmp_path, monkeypatch):
    bridge, brand_id, variant_id, tids, pids = _project(tmp_path)
    monkeypatch.setattr(excel_sync, "inspect_file", lambda p: {"layers": []})
    monkeypatch.setattr(excel_sync, "plan_dish_additions",
                        _fake_plan_dish_additions)

    res = bridge.apply_excel_sync({
        "removals": [
            {"product_id": pids["Platillo A"],
             "removal_payload": _removal_payload(tids["A"], "Platillo A", 11)},
            {"product_id": pids["Platillo B"],
             "removal_payload": _removal_payload(tids["B"], "Platillo B", 12)},
        ],
        "additions": [
            {"excel_name": "Nuevo A", "price": 85, "menu_type": "comidas",
             "page_name": "Pag 1", "template_id": tids["A"]},
            {"excel_name": "Nuevo B", "price": 95, "menu_type": "comidas",
             "page_name": "Pag 1", "template_id": tids["B"]},
        ],
        "price_updates": [{"product_id": pids["Platillo Precio"],
                           "new_price": 120}],
    }, brand_code="TEST", variant_id=variant_id)

    assert res["ok"] is True, res
    assert bridge._session_dirty is True
    assert len(res["pending_art_ops"]) == 4
    assert res["text_fixes"] and all(f.get("op_id") for f in res["text_fixes"])
    assert _price(bridge.db_path, pids["Platillo Precio"], variant_id) == "120"
    assert len(_pending_rows(bridge.db_path, tids["A"])) == 2
    assert len(_pending_rows(bridge.db_path, tids["B"])) == 2

    # Reinicio: puente nuevo sobre la misma BD; A y B siguen pendientes.
    bridge.close()
    bridge2 = AutoCartaBridge(
        workspace_dir=bridge.workspace_dir, db_path=bridge.db_path,
        compiled_root=bridge.compiled_root, exports_root=bridge.exports_root)
    bridge2._check_license_gate = lambda: None
    listed = bridge2.get_pending_art_ops()
    assert listed["ok"] is True and len(listed["ops"]) == 4

    _photoshop_engine(bridge2, monkeypatch)
    calls = []
    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _fake_ps_exporter(calls))
    formats = {"jpg": False, "pdf_cmyk": False, "tif_editable": True,
               "text_fixes": listed["text_fixes"],
               "dish_removals": listed["dish_removals"]}

    # Exportar solo A: B no se aplica ni se marca; queda pendiente una vez.
    out_a = bridge2.export_formats([tids["A"]], "General",
                                   formats=dict(formats),
                                   output_dir=str(tmp_path / "out_a1"))
    assert out_a["ok"] is True, out_a
    assert [c["template_id"] for c in calls] == [tids["A"]]
    assert all(f["template_id"] == tids["A"] for f in calls[0]["text_fixes"])
    assert all(r["template_id"] == tids["A"] for r in calls[0]["dish_removals"])
    a_ids = {r["op_id"] for r in _pending_rows(bridge.db_path, tids["A"],
                                               status="applied")}
    assert len(a_ids) == 2
    assert set(out_a["applied_art_op_ids"]) == a_ids
    assert _pending_rows(bridge.db_path, tids["A"]) == []
    b_pending = _pending_rows(bridge.db_path, tids["B"])
    assert len(b_pending) == 2
    assert {r["op_id"] for r in b_pending} <= {
        r["op_id"] for r in out_a["remaining_art_ops"]}

    # Reintentar A con el mismo payload: A no se vuelve a aplicar.
    out_a2 = bridge2.export_formats([tids["A"]], "General",
                                    formats=dict(formats),
                                    output_dir=str(tmp_path / "out_a2"))
    assert out_a2["ok"] is True, out_a2
    assert calls[-1]["template_id"] == tids["A"]
    assert calls[-1]["text_fixes"] == [] and calls[-1]["dish_removals"] == []
    assert out_a2["applied_art_op_ids"] == []
    assert _pending_rows(bridge.db_path, tids["A"]) == []
    assert len(_pending_rows(bridge.db_path, tids["B"])) == 2

    # Exportar B: se aplica exactamente una vez y la cola queda vacía.
    out_b = bridge2.export_formats([tids["B"]], "General",
                                   formats=dict(formats),
                                   output_dir=str(tmp_path / "out_b"))
    assert out_b["ok"] is True, out_b
    assert calls[-1]["template_id"] == tids["B"]
    assert len(calls[-1]["text_fixes"]) == 1
    assert len(calls[-1]["dish_removals"]) == 1
    assert len(out_b["applied_art_op_ids"]) == 2
    assert _pending_rows(bridge.db_path) == []
    bridge2.close()


# --------------------------------------------------------------------------- #
# A2: contrato JS (Node) — solo salen las ops aplicadas                       #
# --------------------------------------------------------------------------- #
def _function_source(js, name):
    match = re.search(
        rf"^  (?:async )?function {re.escape(name)}\([^\n]*\) \{{[\s\S]*?^  \}}$",
        js, re.MULTILINE)
    assert match, "No se encontró la función %s" % name
    return match.group(0)


def test_a2_js_removes_only_applied_template_ops():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node no está disponible")
    js = APP_JS.read_text(encoding="utf-8")
    funcs = "\n".join(_function_source(js, name) for name in (
        "artOpIdOf", "rebuildApprovedArtOps",
        "syncPendingArtOpsFromBootstrap", "removeAppliedArtOps"))
    script = """
const assert = require("node:assert/strict");
const state = {
  dishRemovalReflow: true,
  approvedTextFixes: [
    { op_id: "a1", template_id: 1 }, { op_id: "b1", template_id: 2 }],
  approvedDishRemovals: [
    { op_id: "a2", template_id: 1, reflow: true },
    { op_id: "b2", template_id: 2, reflow: false }],
};
""" + funcs + """
const res = {
  applied_art_op_ids: ["a1", "a2"],
  remaining_art_ops: [
    { op_id: "b1", op_type: "text_fix",
      payload: { op_id: "b1", template_id: 2, layer_index: 3 } },
    { op_id: "b2", op_type: "dish_removal",
      payload: { op_id: "b2", template_id: 2, layer_index: 4 } },
  ],
};
removeAppliedArtOps(res, [1]);
assert.deepEqual(state.approvedTextFixes.map((f) => f.op_id), ["b1"]);
assert.deepEqual(state.approvedDishRemovals.map((f) => f.op_id), ["b2"]);
assert.equal(state.approvedDishRemovals[0].reflow, false);

state.approvedTextFixes = [{ op_id: "a1" }, { op_id: "b1" }];
state.approvedDishRemovals = [{ op_id: "a2" }, { op_id: "b2" }];
removeAppliedArtOps({ applied_art_op_ids: ["a1"] }, [1]);
assert.deepEqual(state.approvedTextFixes.map((f) => f.op_id), ["b1"]);
assert.deepEqual(state.approvedDishRemovals.map((f) => f.op_id), ["a2", "b2"]);
console.log(JSON.stringify({ ok: true }));
"""
    result = subprocess.run(
        [node, "-e", script], capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip().splitlines()[-1]) == {"ok": True}


# --------------------------------------------------------------------------- #
# A3: snapshot nombrado                                                       #
# --------------------------------------------------------------------------- #
def test_a3_named_snapshot_restores_project_state_preserves_machine(tmp_path):
    bridge, _bid, variant_id, tids, pids = _project(tmp_path)
    bridge._save_settings({
        "global_text_edits": {"k1": "v1"},
        "linked_complements": {"TEST": ["g1"]},
        "photoshop_exe": "C:/PS/Photoshop.exe",
        "ui_state": {"last_export_dir": "C:/SalidaOriginal"}})
    rev1_op = _enqueue_op(bridge.db_path, tids["A"], 21)

    saved = bridge.save_named_snapshot("Rev 1", "")
    assert saved["ok"] is True, saved

    _set_price(bridge.db_path, pids["Platillo A"], variant_id, "120")
    bridge._save_settings({
        "global_text_edits": {"k1": "v2", "k2": "nuevo"},
        "ui_state": {"last_export_dir": "D:/MiCarpeta"}})
    _enqueue_op(bridge.db_path, tids["A"], 22)

    restored = bridge.restore_named_snapshot(saved["snapshot"]["id"])
    assert restored["ok"] is True, restored
    assert restored["project_state_restored"] is True

    assert _price(bridge.db_path, pids["Platillo A"], variant_id) == "90"
    settings = bridge._settings()
    assert settings["global_text_edits"] == {"k1": "v1"}
    assert settings["linked_complements"] == {"TEST": ["g1"]}
    assert settings["photoshop_exe"] == "C:/PS/Photoshop.exe"
    assert settings["ui_state"]["last_export_dir"] == "D:/MiCarpeta"
    pending = _pending_rows(bridge.db_path)
    assert [r["op_id"] for r in pending] == [rev1_op]
    bridge.close()


# --------------------------------------------------------------------------- #
# A3: descartar sesión (checkpoint)                                           #
# --------------------------------------------------------------------------- #
def test_a3_session_checkpoint_restores_project_state(tmp_path):
    bridge, _bid, variant_id, tids, pids = _project(tmp_path)
    bridge._save_settings({
        "global_text_edits": {"k1": "v1"},
        "photoshop_exe": "C:/PS/Photoshop.exe",
        "ui_state": {"last_export_dir": "C:/SalidaOriginal"}})
    rev1_op = _enqueue_op(bridge.db_path, tids["A"], 31)
    bridge._snapshot_session_start()
    checkpoint = bridge._session_checkpoint_path
    assert os.path.isfile(checkpoint + ".project_state.json")

    _set_price(bridge.db_path, pids["Platillo A"], variant_id, "120")
    bridge._save_settings({
        "global_text_edits": {"k1": "v2", "k2": "nuevo"},
        "linked_complements": {"TEST": ["g2"]},
        "ui_state": {"last_export_dir": "D:/MiCarpeta"}})
    _enqueue_op(bridge.db_path, tids["A"], 32)

    bridge._restore_session_checkpoint(checkpoint)

    assert _price(bridge.db_path, pids["Platillo A"], variant_id) == "90"
    settings = bridge._settings()
    assert settings["global_text_edits"] == {"k1": "v1"}
    # La clave de proyecto que no estaba en la versión se elimina (sin merge).
    assert "linked_complements" not in settings
    assert settings["photoshop_exe"] == "C:/PS/Photoshop.exe"
    assert settings["ui_state"]["last_export_dir"] == "D:/MiCarpeta"
    pending = _pending_rows(bridge.db_path)
    assert [r["op_id"] for r in pending] == [rev1_op]
    bridge.close()


def test_a3_old_snapshot_without_companion_restores_cleanly(tmp_path):
    bridge, _bid, variant_id, _tids, pids = _project(tmp_path)
    bridge._save_settings({"global_text_edits": {"k1": "v1"}})
    saved = bridge.save_named_snapshot("Vieja", "")
    assert saved["ok"] is True, saved
    companion = bridge._project_state_companion_path(
        os.path.join(bridge._snapshots_dir(), saved["snapshot"]["file"]))
    assert os.path.isfile(companion)
    os.remove(companion)

    _set_price(bridge.db_path, pids["Platillo A"], variant_id, "120")
    bridge._save_settings({"global_text_edits": {"k1": "v2", "k2": "nuevo"}})

    restored = bridge.restore_named_snapshot(saved["snapshot"]["id"])
    assert restored["ok"] is True, restored
    assert restored["project_state_restored"] is False
    assert _price(bridge.db_path, pids["Platillo A"], variant_id) == "90"
    # Sin compañero no se inventa estado: config queda como está.
    assert bridge._settings()["global_text_edits"] == {"k1": "v2", "k2": "nuevo"}
    bridge.close()
