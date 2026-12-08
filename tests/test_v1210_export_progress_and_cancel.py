"""UX-01: progreso real + cancelacion segura de exportacion, y puente del
diccionario de marcas (Revisor 2.0).

Cubre:
  * ``get_export_progress()``: estado inicial, actualizaciones durante
    ``export_formats()`` y ``active=False`` al terminar.
  * ``cancel_export()`` a mitad de exportacion (plantilla 1 de 2): devuelve
    ``cancelled=True``, no procesa la plantilla 2, no deja ``staging`` y no
    escribe ningun archivo en el destino.
  * ``test_bridge_keeps_new_internals_private`` sobre los atributos nuevos.
  * ``list/add/remove_brand_dictionary_word`` del puente (con ``card_audit``
    mockeado para que la suite pase sola).
"""
from __future__ import annotations

import inspect
import os
import sqlite3
import threading

import numpy as np
from PIL import Image

from autocarta.db.repository import CatalogRepository
from autocarta.links_model import ensure_links_table
from autocarta.portion_edit import ensure_portion_edits_table
from autocarta.webview_bridge import AutoCartaBridge


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #
def _seed_bridge(tmp_path, name="ws"):
    ws = tmp_path / name
    db = ws / "data" / "autocarta.sqlite"
    compiled = ws / "compiled"
    compiled.mkdir(parents=True)
    os.makedirs(str(db.parent), exist_ok=True)
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("TEST", "Test")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        repo.conn.commit()
    finally:
        repo.close()
    conn = sqlite3.connect(str(db))
    try:
        ensure_links_table(conn)
        ensure_portion_edits_table(conn)
        conn.commit()
    finally:
        conn.close()
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db),
                             compiled_root=str(compiled),
                             exports_root=str(ws / "exports"))
    return bridge, brand_id, variant_id, ws


def _insert_template(bridge, brand_id, variant_id, name, file_path=""):
    repo = CatalogRepository(bridge.db_path)
    try:
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path,"
            " metadata_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (brand_id, variant_id, "comidas", name, file_path,
             "{}", "2026-12-07T00:00:00Z"))
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()
    return tid


def _export_bridge(tmp_path, monkeypatch, n_templates=2):
    """Bridge listo para exportar el editable con Photoshop fingido (keep_open)."""
    bridge, brand_id, variant_id, ws = _seed_bridge(tmp_path)
    master = ws / "master.tif"
    Image.fromarray(np.full((60, 80, 4), 10, dtype=np.uint8), mode="CMYK").save(
        str(master), format="TIFF")
    tids = [
        _insert_template(bridge, brand_id, variant_id,
                         "Carta Uno" if i == 0 else "Carta Dos %d" % (i + 1),
                         file_path=str(master))
        for i in range(n_templates)
    ]
    exe = ws / "PhotoshopPortable" / "Photoshop.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ")
    bridge.set_photoshop_exe(str(exe))
    monkeypatch.setattr(
        "autocarta.doctor.run_doctor",
        lambda *a, **k: {"ok": True, "errors": [], "warnings": [], "counts": {}})
    monkeypatch.setattr("autocarta.engines.ps_dialogs.ps_pids", lambda: [1234])
    return bridge, tids, ws


def _fake_photoshop_export(bridge, captured, cancel_on_first=False):
    def _fake(source_tif, db_path, template_id, out_dir, keep_open=None, **_kw):
        captured.setdefault("tids", []).append(template_id)
        captured.setdefault("progress", []).append(bridge.get_export_progress())
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, "editable_%s.tif" % template_id)
        with open(path, "wb") as fh:
            fh.write(b"II*\x00fake")
        if cancel_on_first and len(captured["tids"]) == 1:
            captured["cancel"] = bridge.cancel_export()
        return {"ok": True, "editable_tiff": path}

    return _fake


_FMT_EDITABLE = {"tif_editable": True, "jpg": False, "pdf_cmyk": False}


# --------------------------------------------------------------------------- #
# UX-01: progreso                                                             #
# --------------------------------------------------------------------------- #
def test_get_export_progress_initial_state(tmp_path):
    bridge, _brand, _variant, _ws = _seed_bridge(tmp_path)

    progress = bridge.get_export_progress()
    assert progress == {"ok": True, "active": False, "percent": 0, "message": "",
                        "current": 0, "total": 0, "cancelled": False}

    bridge._set_export_progress(True, 42, "Marchando…", 3, 7)
    progress = bridge.get_export_progress()
    assert progress["active"] is True and progress["percent"] == 42
    assert progress["message"] == "Marchando…"
    assert progress["current"] == 3 and progress["total"] == 7
    assert progress["cancelled"] is False


def test_export_progress_updates_during_export_and_resets_after(tmp_path, monkeypatch):
    bridge, tids, _ws = _export_bridge(tmp_path, monkeypatch, n_templates=2)
    captured = {}
    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _fake_photoshop_export(bridge, captured))
    out_dir = tmp_path / "salida"

    res = bridge.export_formats([tids[0], tids[1]], "General",
                                formats=dict(_FMT_EDITABLE),
                                output_dir=str(out_dir))
    assert res["ok"] is True, res
    assert captured["tids"] == tids

    snapshots = captured["progress"]
    assert snapshots and all(s["active"] is True for s in snapshots)
    assert all(15 <= s["percent"] <= 80 for s in snapshots)
    messages = [s["message"] for s in snapshots]
    assert any(m.startswith("Carta 1 de 2") for m in messages), messages
    assert any(m.startswith("Carta 2 de 2") for m in messages), messages
    assert [s["current"] for s in snapshots] == [1, 2]

    final = bridge.get_export_progress()
    assert final["ok"] is True
    assert final["active"] is False
    assert final["percent"] == 100
    assert final["message"] == "Exportación completada"
    assert final["current"] == 2 and final["total"] == 2
    assert final["cancelled"] is False
    assert list(out_dir.rglob("*.tif")), "debieron quedar archivos en el destino"


def test_cancel_export_mid_export_skips_rest_and_writes_nothing(tmp_path, monkeypatch):
    bridge, tids, _ws = _export_bridge(tmp_path, monkeypatch, n_templates=2)
    captured = {}
    monkeypatch.setattr(
        "autocarta.exporter.photoshop_exporter.export_updated_tiff",
        _fake_photoshop_export(bridge, captured, cancel_on_first=True))
    out_dir = tmp_path / "salida"

    res = bridge.export_formats([tids[0], tids[1]], "General",
                                formats=dict(_FMT_EDITABLE),
                                output_dir=str(out_dir))

    assert captured.get("cancel") == {"ok": True, "cancelling": True}
    assert res["ok"] is False, res
    assert res["cancelled"] is True
    assert res["error"] == "Exportación cancelada por el usuario."
    assert res["errors"] == ["Exportación cancelada por el usuario."]
    assert res["out_dir"] is None and res["files"] == [] and res["qa_ok"] is False

    # La plantilla 2 nunca se proceso.
    assert captured["tids"] == [tids[0]]

    # Sin staging olvidado y sin ningun archivo escrito en el destino.
    assert out_dir.is_dir()
    assert list(out_dir.iterdir()) == [], list(out_dir.rglob("*"))
    assert not list(out_dir.rglob("*.tif"))

    progress = bridge.get_export_progress()
    assert progress["active"] is False
    assert progress["cancelled"] is True
    assert progress["percent"] == 0
    assert progress["message"] == "Exportación cancelada"


def test_cancel_export_when_idle_does_not_poison_next_export(tmp_path, monkeypatch):
    bridge, tids, _ws = _export_bridge(tmp_path, monkeypatch, n_templates=1)
    captured = {}
    monkeypatch.setattr("autocarta.exporter.photoshop_exporter.export_updated_tiff",
                        _fake_photoshop_export(bridge, captured))

    idle = bridge.cancel_export()
    assert idle == {"ok": True, "cancelling": True}
    # Sin exportacion activa el progreso no se marca cancelado...
    assert bridge.get_export_progress()["cancelled"] is False

    # ...y la siguiente exportacion limpia la senal y termina bien.
    res = bridge.export_formats([tids[0]], "General",
                                formats=dict(_FMT_EDITABLE),
                                output_dir=str(tmp_path / "salida"))
    assert res["ok"] is True, res
    final = bridge.get_export_progress()
    assert final["active"] is False and final["percent"] == 100
    assert final["cancelled"] is False


def test_bridge_keeps_new_internals_private(tmp_path):
    bridge, _brand, _variant, _ws = _seed_bridge(tmp_path)

    for name in ("_export_progress_lock", "_export_cancel_event", "_export_progress",
                 "_set_export_progress", "_export_formats_impl", "_resolve_brand_row"):
        assert name in dir(bridge), name
        assert name.startswith("_"), name
    assert hasattr(bridge._export_progress_lock, "acquire")
    assert isinstance(bridge._export_cancel_event, threading.Event)
    assert bridge._export_cancel_event.is_set() is False

    for name in dir(bridge):
        if name.startswith("_"):
            continue
        attr = getattr(bridge, name)
        if inspect.ismethod(attr) or inspect.isfunction(attr):
            continue
        assert not hasattr(attr, "__module__"), (
            f"Atributo publico complejo {name!r} hara que pywebview recorra objetos "
            "internos al arrancar")


# --------------------------------------------------------------------------- #
# Puente del diccionario de marcas (card_audit mockeado)                      #
# --------------------------------------------------------------------------- #
def _install_fake_card_audit(monkeypatch):
    store = [{"word": "Sopa"}, {"word": "Tacos"}]
    calls = []

    def _list(db_path, brand_id):
        calls.append(("list", brand_id))
        return [dict(i) for i in store]

    def _add(db_path, brand_id, word):
        calls.append(("add", brand_id, word))
        store.append({"word": word})
        return {"ok": True, "word": word}

    def _remove(db_path, brand_id, word):
        calls.append(("remove", brand_id, word))
        store[:] = [i for i in store if i["word"] != word]
        return {"ok": True, "word": word, "removed": True}

    monkeypatch.setattr("autocarta.card_audit.list_brand_dictionary", _list,
                        raising=False)
    monkeypatch.setattr("autocarta.card_audit.add_brand_dictionary_word", _add,
                        raising=False)
    monkeypatch.setattr("autocarta.card_audit.remove_brand_dictionary_word",
                        _remove, raising=False)
    return store, calls


def test_brand_dictionary_bridge_methods(tmp_path, monkeypatch):
    bridge, brand_id, _variant, _ws = _seed_bridge(tmp_path)
    _store, calls = _install_fake_card_audit(monkeypatch)

    listed = bridge.list_brand_dictionary(None)
    assert listed["ok"] is True
    assert listed["brand_code"] == "TEST"
    assert listed["items"] == [{"word": "Sopa"}, {"word": "Tacos"}]
    assert listed["words"] == ["Sopa", "Tacos"]

    listed_by_code = bridge.list_brand_dictionary("TEST")
    assert listed_by_code["brand_code"] == "TEST"
    assert listed_by_code["words"] == ["Sopa", "Tacos"]

    bridge._audit_cache_put("clave", {"dato": 1})
    assert len(bridge._audit_cache()) == 1
    added = bridge.add_brand_dictionary_word("TEST", "Pozole")
    assert added["ok"] is True and added["word"] == "Pozole"
    assert added["brand_code"] == "TEST"
    assert len(bridge._audit_cache()) == 0, "agregar debe limpiar la cache de auditoria"

    after_add = bridge.list_brand_dictionary("TEST")
    assert after_add["words"] == ["Sopa", "Tacos", "Pozole"]

    bridge._audit_cache_put("clave2", {"dato": 2})
    removed = bridge.remove_brand_dictionary_word(None, "Sopa")
    assert removed["ok"] is True and removed["removed"] is True
    assert removed["brand_code"] == "TEST"
    assert len(bridge._audit_cache()) == 0

    after_remove = bridge.list_brand_dictionary(None)
    assert after_remove["words"] == ["Tacos", "Pozole"]

    assert calls and all(c[1] == brand_id for c in calls), calls
