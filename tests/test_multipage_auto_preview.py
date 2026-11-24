"""Vista previa automatica de fondos reales por pagina (multipagina).

Cubre:
1. ``_manifest_needs_page_compile`` detecta fondos compartidos (flag
   ``shared_background`` o manifiesto de onboarding multipagina) y no molesta
   cuando cada pagina ya tiene su propio fondo.
2. ``render_preview`` prepara el fondo de la pagina abierta y lanza el resto en
   segundo plano sin bloquear el retorno.
3. ``compile_template_backgrounds(engine="auto")`` cae al motor rapido interno
   cuando Photoshop esta abierto en vez de devolver error rojo.
4. El puente sigue sin exponer atributos publicos complejos (anti-cuelgue).
"""
from __future__ import annotations

import inspect
import threading

import pytest

from autocarta import webview_bridge
from autocarta.exporter import photoshop_exporter as PE
from autocarta.exporter import template_compiler as TC
from autocarta.webview_bridge import AutoCartaBridge


class _FakeConn:
    def execute(self, *_args, **_kwargs):
        return None

    def commit(self):
        return None


class _FakeRepo:
    def __init__(self):
        self.conn = _FakeConn()

    def close(self):
        return None


def _page(slug, background, **extra):
    page = {"name": slug, "slug": slug, "background": background}
    page.update(extra)
    return page


def _bridge(tmp_path):
    return AutoCartaBridge(workspace_dir=str(tmp_path))


def test_manifest_needs_page_compile_shared_background(tmp_path):
    bridge = _bridge(tmp_path)
    manifest = {
        "generated_by": "autocarta.exporter.native_compositor",
        "pages": [_page("pag1", "a.tif", shared_background=True),
                  _page("pag2", "b.tif")],
    }
    assert bridge._manifest_needs_page_compile(manifest, "pag1") is True
    assert bridge._manifest_needs_page_compile(manifest, "pag2") is False


def test_manifest_needs_page_compile_onboarding_same_file(tmp_path):
    bridge = _bridge(tmp_path)
    manifest = {
        "generated_by": "autocarta.onboarding",
        "pages": [_page("pag1", "carta_preview.tif"),
                  _page("pag2", "carta_preview.tif")],
    }
    assert bridge._manifest_needs_page_compile(manifest, "pag1") is True
    assert bridge._manifest_needs_page_compile(manifest, "Pag 2") is True

    per_page = {
        "generated_by": "autocarta.onboarding",
        "pages": [_page("pag1", "pag1_bg.tif"), _page("pag2", "pag2_bg.tif")],
    }
    assert bridge._manifest_needs_page_compile(per_page, "pag1") is False
    assert bridge._manifest_needs_page_compile({"pages": [_page("pag1", "x.tif")]},
                                               "pag1") is False


def test_render_preview_prepares_page_and_does_not_block(tmp_path, monkeypatch):
    bridge = _bridge(tmp_path)
    manifest_path = str(tmp_path / "compiled" / "carta" / "manifest.json")
    manifest = {
        "template": {"id": 7},
        "generated_by": "autocarta.onboarding",
        "pages": [_page("pag1", "shared.tif"), _page("pag2", "shared.tif")],
    }
    master_path = str(tmp_path / "maestro.tif")
    for path in (manifest_path, master_path):
        from pathlib import Path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"x")

    monkeypatch.setattr(bridge, "_manifests", lambda: [{
        "path": manifest_path, "manifest": manifest}])
    monkeypatch.setattr(webview_bridge.workspace, "resolve_template_path",
                        lambda _trow, _root: {"exists": True, "path": master_path})
    monkeypatch.setattr(bridge, "_repo", _FakeRepo)
    monkeypatch.setattr(bridge, "_template_row", lambda _repo, _tid: {
        "name": "Carta", "metadata_json": "{}", "brand_id": 1})
    monkeypatch.setattr(bridge, "_variant", lambda _repo, _brand, _code: {"id": 3})
    monkeypatch.setattr(PE, "load_blueprint_readonly", lambda _db, _tid: {})
    monkeypatch.setattr(webview_bridge.preview_engine, "render_page_preview",
                        lambda *_a, **_k: {"ok": True, "image_data_uri": "data:x"})

    single_calls = []
    fast_started = threading.Event()
    release_fast = threading.Event()

    def fake_single(source_file, blueprint, out_dir, page_slug, **_kwargs):
        single_calls.append((source_file, out_dir, page_slug))
        return {"ok": True}

    def fake_fast(source_file, blueprint, out_dir, **kwargs):
        fast_started.set()
        release_fast.wait(3)
        return {"manifest": {"pages": []}}

    monkeypatch.setattr(TC, "compile_single_page_preview_native", fake_single,
                        raising=False)
    monkeypatch.setattr(TC, "compile_template_preview_native_fast", fake_fast,
                        raising=False)

    result = bridge.render_preview(7, "comidas", "pag1")

    assert result["ok"] is True
    assert single_calls and single_calls[0][2] == "pag1"
    assert fast_started.wait(2), "el precompilado del resto no arranco en segundo plano"
    release_fast.set()
    for _ in range(200):
        if 7 not in bridge._bg_compile_inflight:
            break
        threading.Event().wait(0.01)


def test_compile_template_backgrounds_auto_falls_back_when_photoshop_open(
        tmp_path, monkeypatch):
    bridge = _bridge(tmp_path)
    master_path = tmp_path / "maestro.tif"
    master_path.write_bytes(b"x")
    manifest_path = tmp_path / "compiled" / "carta" / "manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(bridge, "_resolve_render_engine", lambda *_a, **_k: {
        "render_engine": "auto", "effective_engine": "photoshop",
        "photoshop_available": True, "photoshop_exe": "C:/PS/Photoshop.exe",
        "photoshop_running": True})
    monkeypatch.setattr(bridge, "_repo", _FakeRepo)
    monkeypatch.setattr(bridge, "_template_row", lambda _repo, _tid: {
        "name": "Carta", "metadata_json": "{}", "brand_id": 1})
    monkeypatch.setattr(webview_bridge.workspace, "resolve_template_path",
                        lambda _trow, _root: {"exists": True, "path": str(master_path)})
    monkeypatch.setattr(PE, "load_blueprint_readonly", lambda _db, _tid: {})

    def fake_fast(source_file, blueprint, out_dir, **_kwargs):
        return {"manifest_path": str(manifest_path),
                "manifest": {"pages": [_page("pag1", "a.tif"), _page("pag2", "b.tif")]}}

    def fail_photoshop(*_a, **_k):
        raise AssertionError("no debe abrir Photoshop con Photoshop abierto")

    monkeypatch.setattr(TC, "compile_template_preview_native_fast", fake_fast,
                        raising=False)
    monkeypatch.setattr(TC, "compile_template_with_photoshop", fail_photoshop)

    res = bridge.compile_template_backgrounds(1, engine="auto")

    assert res["ok"] is True, res
    assert res["engine"] == "native_fast"
    assert res["pages_compiled"] == 2
    assert "Photoshop estaba abierto" in res["warning"]


def test_compile_template_backgrounds_explicit_photoshop_still_warns(
        tmp_path, monkeypatch):
    bridge = _bridge(tmp_path)
    monkeypatch.setattr(bridge, "_resolve_render_engine", lambda *_a, **_k: {
        "render_engine": "photoshop", "effective_engine": "photoshop",
        "photoshop_available": True, "photoshop_exe": "C:/PS/Photoshop.exe",
        "photoshop_running": True})

    res = bridge.compile_template_backgrounds(1, engine="photoshop")

    assert res["ok"] is False
    assert "Cierra Photoshop" in res["error"]


def test_bridge_keeps_new_internals_private(tmp_path):
    bridge = _bridge(tmp_path)
    assert "window" not in dir(bridge)
    for name in ("_bg_compile_guard", "_bg_compile_locks", "_bg_compile_inflight"):
        assert name in dir(bridge), name
    for name in dir(bridge):
        if name.startswith("_"):
            continue
        attr = getattr(bridge, name)
        if inspect.ismethod(attr) or inspect.isfunction(attr):
            continue
        assert not hasattr(attr, "__module__"), (
            f"Atributo publico complejo {name!r} hara que pywebview recorra objetos "
            "internos al arrancar")
