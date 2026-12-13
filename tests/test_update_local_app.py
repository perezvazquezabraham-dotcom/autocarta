"""Pruebas del actualizador local (sin zip) y del enganche ``text_fixes``."""
from __future__ import annotations

import inspect
import sys
import types
from pathlib import Path

import pytest

from autocarta.scripts import update_local_app as updater


def _make_target(root: Path, with_runtime: bool = True, with_app: bool = True) -> Path:
    target = root / "01_AUTOCARTA_APP"
    target.mkdir(parents=True)
    if with_runtime:
        (target / "runtime").mkdir()
    if with_app:
        (target / "app" / "autocarta").mkdir(parents=True)
        (target / "app" / "autocarta" / "__init__.py").write_text(
            "VALUE = 'viejo'\n", encoding="utf-8")
        (target / "app" / "webview_boot.py").write_text("BOOT = 1\n", encoding="utf-8")
    (target / "data").mkdir()
    (target / "data" / "autocarta.sqlite").write_bytes(b"SQLITE")
    (target / "config.json").write_text('{"x": 1}', encoding="utf-8")
    (target / "logs").mkdir()
    (target / "logs" / "autocarta.log").write_text("log\n", encoding="utf-8")
    (target / "compiled").mkdir()
    (target / "compiled" / "dummy.txt").write_text("fondo\n", encoding="utf-8")
    return target


def _make_repo(root: Path, version: str = "9.9.9") -> Path:
    repo = root / "repo"
    pkg = repo / "autocarta"
    (pkg / "webview_app").mkdir(parents=True)
    (pkg / "__init__.py").write_text("VALUE = 'nuevo'\n", encoding="utf-8")
    (pkg / "webview_app" / "app.js").write_text("// js\n", encoding="utf-8")
    (repo / "VERSION").write_text(version + "\n", encoding="utf-8")
    return repo


@pytest.mark.parametrize("missing", ["runtime", "app"])
def test_rechaza_target_incompleto(tmp_path, missing):
    target = _make_target(tmp_path, with_runtime=missing != "runtime",
                          with_app=missing != "app")
    with pytest.raises(RuntimeError):
        updater.update_local_app(target, repo_root=_make_repo(tmp_path))
    assert not (target / "VERSION.txt").exists()


def test_no_existe_target(tmp_path):
    with pytest.raises(RuntimeError):
        updater.update_local_app(tmp_path / "nada", repo_root=_make_repo(tmp_path))


def test_actualiza_app_y_conserva_datos(tmp_path):
    target = _make_target(tmp_path)
    repo = _make_repo(tmp_path)
    before = {
        rel: (target / rel).read_bytes()
        for rel in ("data/autocarta.sqlite", "config.json",
                    "logs/autocarta.log", "compiled/dummy.txt")
    }

    summary = updater.update_local_app(target, repo_root=repo)

    assert summary["ok"] is True
    assert (target / "VERSION.txt").read_text(encoding="utf-8") == summary["version"] + "\n"
    assert summary["version"].startswith("AutoCarta_v9.9.9_")
    assert summary["version"].endswith(" (local)")
    assert (target / "app" / "autocarta" / "__init__.pyc").exists()
    assert not (target / "app" / "autocarta" / "__init__.py").exists()
    assert (target / "app" / "autocarta" / "webview_app" / "app.js").exists()
    assert (target / "app" / "webview_boot.py").read_text(encoding="utf-8") == "BOOT = 1\n"
    assert not (target / "app_new").exists()
    assert not (target / "app_old").exists()
    for rel, data in before.items():
        assert (target / rel).read_bytes() == data, rel


def test_export_updated_tiff_engancha_text_fixes(tmp_path, monkeypatch):
    from autocarta.exporter import photoshop_exporter as pe

    params = inspect.signature(pe.export_updated_tiff).parameters
    assert params["text_fixes"].default is None

    source = tmp_path / "maestro.tif"
    source.write_bytes(b"tif")
    called = {}

    monkeypatch.setattr(pe, "load_blueprint_readonly",
                        lambda db, tid: {"template": {}, "slots": []})
    monkeypatch.setattr(pe, "inspect_file", lambda path: {"file": str(path), "layers": []})
    monkeypatch.setattr(pe, "load_db_prices", lambda db, vid: {})
    monkeypatch.setattr(pe, "plan_updates",
                        lambda b, p, i: {"ready_updates": [], "blocked": [],
                                         "unconfirmed": [], "hidden_skipped": []})

    def fake_merge(plan, inspect_result, text_fixes):
        called["text_fixes"] = text_fixes
        return dict(plan, text_fixes_applied=2, text_fixes_skipped=[{"why": "x"}])

    monkeypatch.setitem(sys.modules, "autocarta.card_audit",
                        types.SimpleNamespace(merge_text_fixes_into_plan=fake_merge))
    monkeypatch.setattr(pe, "build_edit_job", lambda *a, **k: {
        "actions": {"save_editable_tiff": False}, "layers": [], "pages": []})
    monkeypatch.setattr(pe.PB, "run_photoshop_job", lambda *a, **k: {
        "ok": True, "runner": {"status": "ok"}})
    monkeypatch.setattr(pe, "_write_report", lambda report, out_dir: None)

    fixes = [{"layer_path": "Pag 1 / texto", "find": "a", "replace": "b"}]
    report = pe.export_updated_tiff(str(source), "db.sqlite", 1, str(tmp_path / "out"),
                                    inspect_result={"file": str(source), "layers": []},
                                    text_fixes=fixes)

    assert called["text_fixes"] == fixes
    assert report["text_fixes_applied"] == 2
    # A2: cada omitido trae id/op_id/kind/reason ademas del motivo original.
    skipped = report["text_fixes_skipped"]
    assert len(skipped) == 1, skipped
    assert skipped[0]["why"] == "x", skipped
    assert {"id", "op_id", "kind", "reason"} <= set(skipped[0]), skipped
    assert skipped[0]["reason"] == "skipped", skipped
    assert report["ok"] is True
