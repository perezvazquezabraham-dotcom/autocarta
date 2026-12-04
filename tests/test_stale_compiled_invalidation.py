"""Invalidacion de fondos compilados por un compositor anterior.

Un manifest multipagina sin ``compositor_version`` pudo compilarse antes del
aislamiento entre paginas (``Pag 6 copia`` visible sobre ``Pag 2``). Al abrir la
vista previa debe recompilar SOLO esa pagina una vez, sellar la version en el
manifest y no volver a hacerlo. Sin maestro en disco (paquete portable) conserva
el fondo existente sin fallar.
"""
from __future__ import annotations

import json
import os
import sys
from contextlib import contextmanager

import pytest
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta import onboarding
from autocarta import webview_bridge
from autocarta.exporter import photoshop_exporter as PE
from autocarta.exporter import template_compiler as TC
from autocarta.webview_bridge import AutoCartaBridge

TEMPLATE_ID = 7


class _FakeRepo:
    def close(self):
        pass


@contextmanager
def _fake_connection():
    yield None


def _write_multipage_tiff(path, pages=2):
    images = [Image.new("RGB", (60, 80), "white") for _ in range(pages)]
    images[0].save(str(path), save_all=True, append_images=images[1:], format="TIFF")


def _old_manifest(compiled_dir):
    """Manifest de v1.13.x: multipagina, sin compositor_version."""
    return {
        "manifest_version": 1,
        "generated_by": "autocarta.exporter.native_compositor",
        "template": {"id": TEMPLATE_ID, "name": "carta.tif"},
        "width": 600, "height": 800, "dpi": 72.0,
        "color_mode": "CMYK",
        "all_page_roots": ["Pag 2", "Pag 6 copia"],
        "pages": [
            {
                "name": "Pag 2", "page_root": "Pag 2", "slug": "pag2",
                "background": "pag2_bg_cmyk.tif", "background_exists": True,
                "background_info": {"width": 600, "height": 800, "dpi": 72.0,
                                    "color_mode": "CMYK"},
                "price_layers": [],
            },
            {
                "name": "Pag 6 copia", "page_root": "Pag 6 copia",
                "slug": "pag6_copia",
                "background": "pag6_copia_bg_cmyk.tif", "background_exists": True,
                "background_info": {"width": 600, "height": 800, "dpi": 72.0,
                                    "color_mode": "CMYK"},
                "price_layers": [],
            },
        ],
    }


def _setup(tmp_path, monkeypatch, master_exists):
    compiled = tmp_path / "compiled" / "carta_hospitales_cpr_pares"
    compiled.mkdir(parents=True)
    manifest_path = compiled / "manifest.json"
    manifest_path.write_text(json.dumps(_old_manifest(str(compiled))), encoding="utf-8")
    for name in ("pag2_bg_cmyk.tif", "pag6_copia_bg_cmyk.tif"):
        _write_multipage_tiff(compiled / name, pages=1)
    master = tmp_path / "carta_hospitales_cpr_pares.tif"
    if master_exists:
        _write_multipage_tiff(master)

    bridge = AutoCartaBridge(workspace_dir=str(tmp_path))
    monkeypatch.setattr(bridge, "_find_manifest", lambda _tid, **_kw: (
        str(manifest_path),
        json.loads(manifest_path.read_text(encoding="utf-8"))))
    monkeypatch.setattr(bridge, "_repo", _FakeRepo)
    monkeypatch.setattr(bridge, "_template_row", lambda _repo, _tid: {
        "name": "Carta", "metadata_json": "{}", "brand_id": 1})
    monkeypatch.setattr(bridge, "_variant", lambda _repo, _brand, _code: {"id": 3})
    monkeypatch.setattr(bridge, "_preview_connection", _fake_connection)
    monkeypatch.setattr(bridge, "_settings", lambda: {})
    monkeypatch.setattr(webview_bridge.workspace, "resolve_template_path",
                        lambda _trow, _root: {"exists": bool(master_exists),
                                              "path": str(master)})
    monkeypatch.setattr(PE, "load_blueprint_readonly", lambda _db, _tid: {})
    monkeypatch.setattr(webview_bridge.preview_engine, "render_page_preview",
                        lambda *_a, **_k: {"ok": True, "image_data_uri": "data:x"})
    return bridge, compiled, manifest_path, master


def test_stale_manifest_recompiles_once_and_stamps_version(tmp_path, monkeypatch):
    bridge, _compiled, manifest_path, master = _setup(
        tmp_path, monkeypatch, master_exists=True)
    calls = []

    def fake_compile(source_file, blueprint, out_dir, page_slug, **_kwargs):
        calls.append((source_file, page_slug))
        # El compositor real reescribe el manifest sin conocer la version.
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        for page in data["pages"]:
            if page["slug"] == page_slug:
                page["background"] = "%s_bg_cmyk.tif" % page_slug
                page["background_exists"] = True
                page.pop("compositor_version", None)
        manifest_path.write_text(json.dumps(data), encoding="utf-8")
        return {"ok": True, "manifest_path": str(manifest_path)}

    monkeypatch.setattr(TC, "compile_single_page_preview_native", fake_compile)

    assert onboarding.COMPOSITOR_VERSION == 2
    first = bridge.render_preview(TEMPLATE_ID, "comidas", "pag2")
    assert first["ok"] is True, first.get("error")
    assert calls == [(str(master), "pag2")]

    stamped = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert stamped["compositor_version"] == 2
    pages = {page["slug"]: page for page in stamped["pages"]}
    assert pages["pag2"]["compositor_version"] == 2

    raw_after_first = manifest_path.read_text(encoding="utf-8")
    second = bridge.render_preview(TEMPLATE_ID, "comidas", "pag2")
    assert second["ok"] is True
    assert calls == [(str(master), "pag2")], "no debe recompilar una pagina ya sellada"
    assert manifest_path.read_text(encoding="utf-8") == raw_after_first


def test_stale_manifest_without_master_keeps_existing_background(tmp_path, monkeypatch):
    bridge, _compiled, manifest_path, _master = _setup(
        tmp_path, monkeypatch, master_exists=False)
    raw_before = manifest_path.read_text(encoding="utf-8")

    def fail_compile(*_args, **_kwargs):
        raise AssertionError("no debe recompilar sin maestro en disco")

    monkeypatch.setattr(TC, "compile_single_page_preview_native", fail_compile)

    for _ in range(2):
        result = bridge.render_preview(TEMPLATE_ID, "comidas", "pag2")
        assert result["ok"] is True, result.get("error")

    assert manifest_path.read_text(encoding="utf-8") == raw_before
    assert "compositor_version" not in json.loads(raw_before)
