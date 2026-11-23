"""Pruebas v1.3.0: import rapido, rectangulos grises, paginas anidadas y Photoshop portatil."""

from __future__ import annotations

import json
import os
import subprocess
import time

import numpy as np
from PIL import Image

from autocarta import onboarding, safety
from autocarta.exporter import native_compositor as NC


def _layer(index=0, text="Platillo $10\r"):
    return {
        "index": index, "name": text.strip(), "path": "Pag 1 / items",
        "visible": True, "effective_visible": True,
        "bbox": {"top": 10, "left": 20, "bottom": 70, "right": 200},
        "text": {"text": text, "transform": [1, 0, 0, 1, 20, 10],
                 "engine": {"style_runs": [], "paragraph_runs": []}},
    }


def _write_tif(path):
    arr = np.zeros((40, 60, 4), dtype=np.uint8)
    arr[..., 1] = 200
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF")


def test_price_layers_composite_inpaint_depends_on_clean_background():
    layers = {0: _layer()}
    slots = [{"layer_index": 0, "page_name": "Pag 1", "confidence": 1.0}]

    clean = onboarding._build_price_layers_for_page(
        slots, layers, 1.0, clean_background=True)
    assert clean and clean[0]["composite_inpaint"] is False

    dirty = onboarding._build_price_layers_for_page(
        slots, layers, 1.0, clean_background=False)
    assert dirty and dirty[0]["composite_inpaint"] is True


def test_preview_manifest_default_skips_native_compositor(tmp_path, monkeypatch):
    tif = tmp_path / "dos_paginas.tif"
    _write_tif(tif)

    def _boom(*args, **kwargs):
        raise AssertionError("render_page_bg_and_orig_native no debe invocarse por defecto")

    monkeypatch.setattr(NC, "render_page_bg_and_orig_native", _boom)

    groups = [{"path": "Pag 1", "name": "Pag 1", "visible": True},
              {"path": "Pag 2", "name": "Pag 2", "visible": True}]
    inspected = {
        "file": str(tif), "filename": tif.name, "width": 800, "height": 1000,
        "dpi": 300.0, "layers": [], "text_layers": [], "groups": groups,
        "artboards": [], "smart_objects": [], "warnings": [], "errors": [],
        "format": "TIFF", "_blank": False,
    }
    grouped = [("Pag 1", [], "Pag 1"), ("Pag 2", [], "Pag 2")]
    compiled = tmp_path / "compiled"
    compiled.mkdir()
    meta: dict = {}

    manifest_path = onboarding._build_preview_manifest(
        str(compiled), 7, str(tif),
        {"brand_id": 1, "variant_id": 1, "menu_type": "comidas"},
        meta, inspected=inspected, grouped_pages=grouped,
    )
    assert manifest_path and os.path.isfile(manifest_path)
    with open(manifest_path, encoding="utf-8") as fh:
        manifest = json.load(fh)
    assert [p["name"] for p in manifest["pages"]] == ["Pag 1", "Pag 2"]
    assert "preview_note" in manifest


def _node(name, children=None, visible=True):
    return {"kind": "group", "name": name, "visible": visible,
            "children": list(children or [])}


def _collect_names(nodes):
    names = []
    for n in nodes:
        names.append(n.get("name"))
        names.extend(_collect_names(n.get("children") or []))
    return names


def test_find_page_nodes_selects_nested_page_only():
    tree = {"children": [
        _node("Bebidas (Impares)", [_node("Pag 11"), _node("Pag 13")]),
        _node("Pag 13"),
        _node("Bebidas (Pares)", [_node("Pag 12")]),
        _node("Pag 14"),
    ]}
    all_names = {
        "Bebidas (Impares) / Pag 11", "Pag 13",
        "Bebidas (Pares) / Pag 12", "Pag 14",
    }

    nodes, matched = NC._find_page_nodes(tree, "Bebidas (Impares) / Pag 11", all_names)
    assert matched is True
    names = _collect_names(nodes)
    assert "Pag 11" in names
    for other in ("Pag 13", "Pag 12", "Pag 14"):
        assert other not in names

    nodes2, matched2 = NC._find_page_nodes(tree, "Pag 13", all_names)
    assert matched2 is True
    names2 = _collect_names(nodes2)
    assert "Pag 13" in names2
    assert "Pag 14" not in names2
    assert "Pag 11" not in names2


def test_detect_photoshop_env_override(tmp_path, monkeypatch):
    exe = tmp_path / "Adobe Photoshop 2025" / "Photoshop.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    monkeypatch.setenv("AUTOCARTA_PHOTOSHOP_EXE", str(exe))

    installs = safety.detect_photoshop_installations()
    assert any(
        i["source"] == "env"
        and os.path.normcase(i["exe_path"]) == os.path.normcase(str(exe))
        and i["exists"]
        for i in installs
    )
    assert installs and installs[0]["source"] == "env"


def test_detect_photoshop_config_entry(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOCARTA_PHOTOSHOP_EXE", raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    exe = tmp_path / "PS Config" / "Photoshop.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ")
    (ws / "config.json").write_text(
        json.dumps({"photoshop_exe": str(exe)}), encoding="utf-8")

    installs = safety.detect_photoshop_installations(workspace_dir=str(ws))
    assert any(
        i["source"] == "config"
        and os.path.normcase(i["exe_path"]) == os.path.normcase(str(exe))
        and i["exists"]
        for i in installs
    )
    assert installs and installs[0]["source"] == "config"


def test_detect_photoshop_portable_folder_no_duplicates(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOCARTA_PHOTOSHOP_EXE", raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    exe = tmp_path / "Adobe Photoshop 2024" / "Photoshop.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ")

    installs = safety.detect_photoshop_installations(workspace_dir=str(ws))
    hits = [i for i in installs
            if os.path.normcase(i["exe_path"]) == os.path.normcase(str(exe))]
    assert hits and hits[0]["source"] == "portable" and hits[0]["exists"]

    keys = [os.path.normcase(i["exe_path"]) for i in installs]
    assert len(keys) == len(set(keys))


def test_detect_photoshop_portable_nested_onedrive_without_env_or_config(
        tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOCARTA_PHOTOSHOP_EXE", raising=False)
    safety.clear_photoshop_detection_cache()
    ws = tmp_path / "Descargas" / "CarpetaUsuario"
    ws.mkdir(parents=True)
    exe = ws / "OneDrive_2024" / "Adobe Photoshop 2024" / "Photoshop.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    assert not (ws / "config.json").exists()

    start = time.perf_counter()
    installs = safety.detect_photoshop_installations(workspace_dir=str(ws))
    elapsed = time.perf_counter() - start

    hits = [i for i in installs
            if os.path.normcase(i["exe_path"]) == os.path.normcase(str(exe))]
    assert hits and hits[0]["source"] == "portable" and hits[0]["exists"]
    assert elapsed < 0.5, f"deteccion portatil demasiado lenta: {elapsed:.3f}s"


def test_detect_photoshop_portable_cached_and_never_spawns_subprocess(
        tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOCARTA_PHOTOSHOP_EXE", raising=False)
    safety.clear_photoshop_detection_cache()
    ws = tmp_path / "payload"
    exe = ws / "Portable" / "Photoshop" / "Photoshop.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")

    def _no_spawn(*args, **kwargs):
        raise AssertionError("detect_photoshop_installations no debe lanzar subprocesos")

    monkeypatch.setattr(subprocess, "Popen", _no_spawn)
    monkeypatch.setattr(subprocess, "run", _no_spawn)

    first = safety.detect_photoshop_installations(workspace_dir=str(ws))
    assert any(os.path.normcase(i["exe_path"]) == os.path.normcase(str(exe))
               and i["source"] == "portable" for i in first)

    def _cached_only(roots):
        raise AssertionError("el segundo escaneo portatil debe venir de la cache")

    monkeypatch.setattr(safety, "_scan_portable_photoshop", _cached_only)
    start = time.perf_counter()
    second = safety.detect_photoshop_installations(workspace_dir=str(ws))
    elapsed = time.perf_counter() - start

    assert any(os.path.normcase(i["exe_path"]) == os.path.normcase(str(exe))
               and i["source"] == "portable" for i in second)
    assert elapsed < 0.5, f"llamada cacheada demasiado lenta: {elapsed:.3f}s"
