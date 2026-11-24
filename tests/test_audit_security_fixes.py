"""Auditoría 2026-11-22: pruebas herméticas de los arreglos de seguridad.

Cubre H4/H5/M8 (photoshop_bridge), H1 (validator), H2 (rescan), M1
(repository), M7/M10 + escrituras atómicas (standalone_exporter) y H3
(icc_profiles). Sin archivos en la raíz del repo: todo usa ``tmp_path``.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from decimal import Decimal

import pytest
from PIL import Image

from autocarta.blueprint.validator import _sha, plan_updates
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE
from autocarta.engines import photoshop_bridge as PB


# --------------------------------------------------------------------------- #
# H4 / M8 — photoshop_bridge                                                   #
# --------------------------------------------------------------------------- #
class _FakeProc:
    pid = 4242

    def poll(self):
        return None


def test_preexisting_photoshop_pid_is_never_killed(tmp_path, monkeypatch):
    user_pid = 1111
    killed = []
    monkeypatch.setattr(PB, "ps_pids", lambda: [user_pid])
    monkeypatch.setattr(PB, "_kill_tree", lambda pid: killed.append(pid))
    monkeypatch.setattr(PB, "dismiss_safe_dialogs", lambda *a, **k: [])
    monkeypatch.setattr(PB.subprocess, "Popen", lambda *a, **k: _FakeProc())

    result = PB.run_photoshop_job({}, str(tmp_path), timeout_s=0.0,
                                  exit_grace_s=0.0)
    assert user_pid not in killed
    assert _FakeProc.pid in killed
    assert result["runner"]["status"] == "timeout"
    # el centinela se escribe aunque el JSX nunca corrió
    assert (tmp_path / "ps" / "ps_result.json").is_file()


def test_photoshop_started_by_user_during_job_is_not_killed(tmp_path, monkeypatch):
    killed = []
    pids = iter([[], [999], [999], [999]])
    monkeypatch.setattr(PB, "ps_pids", lambda: next(pids, [999]))
    monkeypatch.setattr(PB, "_kill_tree", lambda pid: killed.append(pid))
    monkeypatch.setattr(PB, "dismiss_safe_dialogs", lambda *a, **k: [])
    monkeypatch.setattr(PB.subprocess, "Popen", lambda *a, **k: _FakeProc())

    result = PB.run_photoshop_job({}, str(tmp_path), timeout_s=0.0,
                                  exit_grace_s=0.0)
    assert result["runner"]["status"] == "timeout"
    assert 999 not in killed
    assert set(killed) == {_FakeProc.pid}


def test_jsx_paths_with_accents_are_serialized_safely(tmp_path):
    ps_dir = tmp_path / "Zacatlán" / "ps"
    ps_dir.mkdir(parents=True)
    job_data = ps_dir / "job_data.jsx"
    PB.write_job_data({"source": str(ps_dir / "maestro Zacatlán.tif")}, str(job_data))
    launcher = PB.write_launcher(str(ps_dir), str(job_data),
                                 script=str(ps_dir / "surgical Zacatlán.jsx"))

    data = job_data.read_text(encoding="utf-8")
    assert data.startswith("var JOB = ")
    assert "Zacatl\\u00e1n" in data
    with open(launcher, encoding="utf-8") as fh:
        lx = fh.read()
    assert lx.count("$.evalFile(new File(") == 2
    assert "Zacatl\\u00e1n" in lx
    assert '"' in lx  # json.dumps produce un literal JS válido entre comillas


def test_ps_exe_explicit_argument_is_honored(tmp_path, monkeypatch):
    seen = {}

    def fake_popen(argv, **kwargs):
        seen["argv"] = argv
        return _FakeProc()

    monkeypatch.setattr(PB, "ps_pids", lambda: [])
    monkeypatch.setattr(PB, "_kill_tree", lambda pid: None)
    monkeypatch.setattr(PB, "dismiss_safe_dialogs", lambda *a, **k: [])
    monkeypatch.setattr(PB.subprocess, "Popen", fake_popen)
    PB.run_photoshop_job({}, str(tmp_path), timeout_s=0.0, exit_grace_s=0.0,
                         ps_exe="C:/fake/Photoshop.exe")
    assert seen["argv"][0] == "C:/fake/Photoshop.exe"


# --------------------------------------------------------------------------- #
# H1 — validator.plan_updates                                                  #
# --------------------------------------------------------------------------- #
def test_plan_updates_uses_resolved_layer_not_stale_index():
    good_text = "Precio $99\r"
    layers = [
        {"index": 1, "path": "Pag 1 / Otro", "name": "Otro", "visible": True,
         "text": {"text": "Otro $99\r"}},
        {"index": 2, "path": "Pag 1 / Precio", "name": "Precio", "visible": True,
         "text": {"text": good_text}},
    ]
    slot = {
        "id": 9, "slot_key": "k", "status": "confirmed",
        "layer_index": 1,  # desfasado: apunta a la capa equivocada
        "layer_path": "Pag 1 / Precio", "layer_name": "Precio",
        "token_start": 7, "token_end": 10,
        "amount_start": 8, "amount_end": 10,
        "original_token": "$99", "original_amount": "99",
        "layer_text_sha256": _sha(good_text),
        "line_index": 0, "expected_line_context": "",
        "prefix": "$", "suffix": "",
        "product_id": 1, "price_label": "default",
    }
    plan = plan_updates({"slots": [slot]}, {(1, "default"): 100},
                        {"layers": layers, "groups": []})
    assert len(plan["ready_updates"]) == 1
    upd = plan["ready_updates"][0]
    assert upd["layer_index"] == 2
    assert upd["layer_path"] == "Pag 1 / Precio"
    assert upd["layer_name"] == "Precio"
    assert upd["match_text"] == good_text
    assert upd["new_text"] == "Precio $100\r"


# --------------------------------------------------------------------------- #
# H2 — rescan                                                                  #
# --------------------------------------------------------------------------- #
def test_rescan_never_persists_local_paths(tmp_path, monkeypatch):
    from autocarta.blueprint import rescan as R

    holders = []

    class FakeConn:
        def execute(self, sql, params=()):
            class Row:
                def fetchone(self):
                    return {"brand_code": "B", "variant_code": "V"}
            return Row()

    class FakeStore:
        def __init__(self, db_path):
            self.conn = FakeConn()
            self.saved = None
            holders.append(self)

        def load_blueprint(self, template_id):
            return {"template": {"id": template_id, "file_path": "old_master.tif",
                                 "metadata_json": {}, "name": "T"},
                    "slots": []}

        def save_blueprint(self, template, slots):
            self.saved = (template, slots)

        def close(self):
            pass

    monkeypatch.setattr(R, "BlueprintStore", FakeStore)
    monkeypatch.setattr(R, "inspect_file", lambda p: {"layers": [], "groups": [], "width": 10})
    monkeypatch.setattr(R, "load_catalog", lambda *a: {})
    monkeypatch.setattr(R, "build_file_blueprint",
                        lambda *a, **k: {"slots": [], "warnings": [], "legacy_skipped": []})

    source = tmp_path / "Zacatlán" / "new_master.tif"
    result = R.rescan_template("db.sqlite", 1, source_path=str(source))
    assert result["ok"]
    meta = json.dumps(holders[0].saved[0]["metadata_json"])
    assert "last_rescan_source" in meta
    assert holders[0].saved[0]["metadata_json"]["last_rescan_source"] == "new_master.tif"
    assert ":\\" not in meta
    assert "Zacatl" not in meta


# --------------------------------------------------------------------------- #
# M1 — repository.rollback_batch                                               #
# --------------------------------------------------------------------------- #
def test_second_rollback_is_rejected_cleanly(tmp_path):
    repo = CatalogRepository(str(tmp_path / "catalog.sqlite"))
    try:
        batch_id = repo.create_batch("test", "batch original")
        brand = repo.ensure_brand("B")
        variant = repo.ensure_variant(brand, "V")
        repo.ensure_menu(variant, "comidas")
        product, _ = repo.get_or_create_product(brand, "comidas", "", "X", "X")
        price_id = repo.insert_price(product["id"], variant, current_price=10,
                                     final_price=10)
        row = dict(repo.conn.execute(
            "SELECT * FROM product_prices WHERE id=?", (price_id,)).fetchone())
        repo.record_history(batch_id, price_id, None, row, "added", product_created=True)
        repo.conn.commit()

        rollback_id = repo.rollback_batch(batch_id)
        assert rollback_id > 0
        assert repo.get_batch(batch_id)["rolled_back_at"]

        with pytest.raises(ValueError, match="ya fue revertido"):
            repo.rollback_batch(batch_id)
        assert repo.get_batch(rollback_id) is not None
        assert repo.get_batch(batch_id)["rolled_back_at"]
    finally:
        repo.close()


# --------------------------------------------------------------------------- #
# M7 / M10 / escrituras atómicas — standalone_exporter                         #
# --------------------------------------------------------------------------- #
def test_sqlite_readonly_uri_with_hash_and_percent(tmp_path):
    weird = tmp_path / "ruta#con%caracteres"
    weird.mkdir()
    db = weird / "db.sqlite"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE product_prices (product_id INTEGER, price_label TEXT, "
                 "final_price TEXT, current_price TEXT, variant_id INTEGER, "
                 "active_in_variant INTEGER)")
    conn.execute("INSERT INTO product_prices VALUES (1, 'default', '12.50', NULL, 1, 1)")
    conn.commit()
    conn.close()

    prices = SE._load_db_prices(str(db), 1)
    assert prices[(1, "default")] == Decimal("12.50")


def test_atomic_image_write_leaves_no_temp_files(tmp_path):
    out = tmp_path / "out"
    target = out / "x.jpg"
    SE._atomic_save_image(Image.new("RGB", (4, 4), (1, 2, 3)), str(target), quality=90)
    assert target.is_file()
    assert Image.open(target).size == (4, 4)
    assert list(out.iterdir()) == [target]


def test_font_fallback_state_does_not_leak_between_calls(monkeypatch, tmp_path):
    def impl(*a, **k):
        return SE._font_fallback_state()["allowed"]

    monkeypatch.setattr(SE, "_export_manifest_impl", impl)
    assert SE._font_fallback_state()["allowed"] is False
    assert SE.export_manifest({}, str(tmp_path / "a"),
                              SE.ExportOptions(allow_font_fallback=True,
                                               export_print_pdf=False,
                                               export_flat_tiff=False)) is True
    assert SE._font_fallback_state()["allowed"] is False
    assert SE.export_manifest({}, str(tmp_path / "b"), SE.ExportOptions()) is False


def test_font_fallback_state_is_thread_local(monkeypatch, tmp_path):
    observed = {}

    def impl(*a, **k):
        name = threading.current_thread().name
        allowed = SE._font_fallback_state()["allowed"]
        time.sleep(0.2)
        observed[name] = allowed
        return allowed

    monkeypatch.setattr(SE, "_export_manifest_impl", impl)
    threads = [
        threading.Thread(
            target=SE.export_manifest,
            args=({}, str(tmp_path / name), opts),
            name=name,
        )
        for name, opts in (
            ("A", SE.ExportOptions(allow_font_fallback=True,
                                   export_print_pdf=False, export_flat_tiff=False)),
            ("B", SE.ExportOptions()),
        )
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert observed == {"A": True, "B": False}


def test_pdf_write_is_atomic(tmp_path):
    import numpy as np

    arr = np.zeros((8, 8, 4), dtype=np.uint8)
    icc = IP.get_srgb_icc_bytes()
    target = tmp_path / "nested" / "doc.pdf"
    info = SE.build_cmyk_pdf(str(target), [(arr, 300.0)], [icc])
    assert info["pages"] == 1
    assert target.read_bytes().startswith(b"%PDF-")
    assert list((tmp_path / "nested").iterdir()) == [target]


# --------------------------------------------------------------------------- #
# H3 — icc_profiles                                                            #
# --------------------------------------------------------------------------- #
def test_icc_traversal_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        IP.load_icc_bytes("../../secret.icc")
    assert IP._resolve_file("../../secret.icc") is None

    outside = tmp_path / "evil.icc"
    outside.write_bytes(b"not a real profile")
    with pytest.raises(ValueError, match="directorios permitidos"):
        IP.load_icc_bytes(str(outside))
