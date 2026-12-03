"""Aislamiento de paginas y carpetas de fuentes de Adobe.

Cubre que las capas rasterizadas con nombre de pagina (``Pag 6 copia``) no
contaminen otras paginas, que los contenedores con paginas anidadas
(``NONNA / PASTA``) no rendericen flattenings hermanos (``NONNA / 1``) y que
``scan_installed_fonts`` encuentre fuentes en las carpetas de Adobe.
"""
from __future__ import annotations

import os

from autocarta.exporter import native_compositor as NC
from autocarta.inspector import fonts_check


def _group(name, children=None, visible=True):
    return {"kind": "group", "name": name, "visible": visible,
            "children": list(children or [])}


def _layer(name, visible=True):
    return {"kind": "layer", "name": name, "visible": visible}


def _names(nodes):
    out = []
    for node in nodes:
        out.append(node.get("name"))
        out.extend(_names(node.get("children") or []))
    return out


def test_root_raster_page_layer_does_not_leak_into_other_pages():
    tree = {"children": [
        _layer("Fondo"),
        _layer("Pag 6 copia"),
        _group("Pag 2", [_group("Precios")], visible=False),
        _group("Pag 4", [], visible=False),
        _group("Pag 6", [_group("Precios")], visible=False),
    ]}
    pages = {"Pag 2", "Pag 4", "Pag 6"}

    nodes, matched = NC._find_page_nodes(tree, "Pag 2", pages)
    names = _names(nodes)
    assert matched is True
    assert "Fondo" in names
    assert "Pag 2" in names
    assert "Pag 6 copia" not in names

    nodes, matched = NC._find_page_nodes(tree, "Pag 6", pages)
    names = _names(nodes)
    assert matched is True
    assert "Pag 6" in names
    assert "Pag 6 copia" not in names


def test_root_raster_page_layer_survives_when_no_page_group_exists():
    tree = {"children": [
        _layer("Fondo"),
        _layer("Pag 6 copia"),
        _group("Pag 2", [], visible=False),
    ]}
    nodes, matched = NC._find_page_nodes(tree, "Pag 6", {"Pag 2", "Pag 6"})
    names = _names(nodes)
    assert matched is False
    assert "Pag 6 copia" in names
    assert "Fondo" in names


def test_nested_page_container_drops_raster_siblings():
    tree = {"children": [
        _group("NONNA", [
            _layer("1"),
            _group("PIZZA", [_group("Precios")]),
            _group("PASTA", [_group("Precios")]),
            _group("BEBIDAS", []),
            _group("FOCACCIA", []),
            _group("PORTADA CORRECTA", []),
        ]),
        _group("NONNA FINE", [_group("PIZZA")], visible=False),
    ]}
    pages = {"NONNA / PIZZA", "NONNA / PASTA", "NONNA / BEBIDAS",
             "NONNA / FOCACCIA", "NONNA / PORTADA CORRECTA"}

    nodes, matched = NC._find_page_nodes(tree, "NONNA / PASTA", pages)
    names = _names(nodes)
    assert matched is True
    assert "PASTA" in names
    assert "1" not in names
    assert "PIZZA" not in names
    assert "BEBIDAS" not in names
    assert "NONNA FINE" not in names


def test_scan_installed_fonts_reads_adobe_folders(tmp_path, monkeypatch):
    for var, value in {
        "SystemRoot": tmp_path / "win",
        "ProgramFiles": tmp_path / "pf",
        "ProgramFiles(x86)": tmp_path / "pf86",
        "LOCALAPPDATA": tmp_path / "local",
        "APPDATA": tmp_path / "roaming",
    }.items():
        monkeypatch.setenv(var, str(value))

    common = tmp_path / "pf" / "Common Files" / "Adobe" / "Fonts"
    common.mkdir(parents=True)
    (common / "AdobeCommon.otf").write_bytes(b"otf")

    photoshop = (tmp_path / "pf" / "Adobe" / "Adobe Photoshop 2025"
                 / "Required" / "Fonts")
    photoshop.mkdir(parents=True)
    (photoshop / "PhotoshopOnly.otf").write_bytes(b"otf")

    def fake_parse(path):
        stem = os.path.splitext(os.path.basename(path))[0]
        return [{"postscript": stem, "family": stem, "full": stem}]

    monkeypatch.setattr(fonts_check, "parse_font_file", fake_parse)
    installed = fonts_check.scan_installed_fonts()

    assert "AdobeCommon" in installed["postscript_names"]
    assert "PhotoshopOnly" in installed["postscript_names"]
    checked = fonts_check.check_fonts({"PhotoshopOnly"}, installed)
    assert checked["missing"] == []
    assert checked["details"]["PhotoshopOnly"]["matched_by"] == "postscript"
