from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from autocarta import onboarding as ONB
from autocarta.exporter import native_compositor as NC
from autocarta.exporter import template_compiler as TC


def _solid_rec(index: int, color: dict) -> dict:
    return {
        "index": index,
        "visible": True,
        "clipping": False,
        "blend_mode": "norm",
        "opacity": 255,
        "fill_opacity": 255,
        "effects": None,
        "mask": None,
        "vector_mask": None,
        "adjustment": None,
        "vector_stroke": None,
        "bbox": {"top": 0, "left": 0, "bottom": 40, "right": 60},
        "channel_offsets": {},
        "solid_color": color,
        "gradient_fill": None,
    }


def _group(name: str, children: list[dict]) -> dict:
    return {
        "name": name,
        "kind": "group",
        "visible": True,
        "folder_index": None,
        "children": children,
    }


def _make_doc(tmp_path, color_mode: str = "RGB", with_price: bool = True) -> NC.LayeredDocument:
    if color_mode == "CMYK":
        background_color = {"space": "CMYK", "C": 0, "M": 0, "Y": 0, "K": 0}
        price_color = {"space": "CMYK", "C": 0, "M": 0, "Y": 0, "K": 100}
        title_color = {"space": "CMYK", "C": 0, "M": 0, "Y": 0, "K": 25}
    else:
        background_color = {"space": "RGB", "R": 12, "G": 34, "B": 56}
        price_color = {"space": "RGB", "R": 255, "G": 0, "B": 0}
        title_color = {"space": "RGB", "R": 40, "G": 50, "B": 60}

    background = _solid_rec(1, background_color)
    title = _solid_rec(3, title_color)
    records = [background]
    children = [_group("Background", [background])]
    if with_price:
        price = _solid_rec(2, price_color)
        records.append(price)
        children.append(_group("Menu 01", [price]))
    records.append(title)
    children.append(_group("Title", [title]))

    source = tmp_path / "synthetic.psd"
    source.write_bytes(b"synthetic layered document")
    doc = object.__new__(NC.LayeredDocument)
    doc.path = str(source)
    doc.width = 60
    doc.height = 40
    doc.color_mode = color_mode
    doc.n_color_channels = 4 if color_mode == "CMYK" else 3
    doc.bps = 8
    doc.dpi = 300.0
    doc.icc_profile = None
    doc.rev = False
    doc.fe = ">"
    doc.wide = False
    doc.records = records
    doc.groups = []
    doc.tree = {"name": None, "kind": "root", "visible": True, "children": children}
    return doc


def _write_manifest(tmp_path, price_indices: list[int], include_page_root: bool = False,
                    page_root=None) -> tuple:
    compiled = tmp_path / "compiled"
    compiled.mkdir()
    page = {
        "name": "Página 1",
        "slug": "pag1",
        "shared_background": True,
        "background": "shared.tif",
        "background_info": {"preview_scale": 1.0},
        "price_layers": [
            {"layer_index": index, "layer_name": f"Price {index}", "visible": True}
            for index in price_indices
        ],
    }
    if include_page_root:
        page["page_root"] = page_root
    manifest = {"pages": [page], "preview_scale": 1.0}
    (compiled / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return compiled, manifest


def _read_page(compiled) -> dict:
    manifest = json.loads((compiled / "manifest.json").read_text(encoding="utf-8"))
    return manifest["pages"][0]


def _import_single_page_psd(tmp_path, monkeypatch) -> tuple[dict, Path]:
    doc = _make_doc(tmp_path, color_mode="RGB", with_price=True)
    doc.tree["children"] = [
        doc.tree["children"][0],
        doc.tree["children"][2],
        doc.tree["children"][1],
    ]
    text = "Tacos $145\r"
    inspected = {
        "file": doc.path,
        "filename": "synthetic.psd",
        "format": "PSD",
        "width": doc.width,
        "height": doc.height,
        "dpi": doc.dpi,
        "color_mode": "RGB",
        "layers": [{
            "index": 2,
            "name": "Price",
            "path": "Price",
            "visible": True,
            "effective_visible": True,
            "bbox": {"top": 4, "left": 4, "bottom": 20, "right": 30},
            "text": {
                "transform": [1.0, 0.0, 0.0, 1.0, 4.0, 4.0],
                "text": text,
                "engine": {
                    "style_runs": [{
                        "index": 0,
                        "start": 0,
                        "end": len(text),
                        "substring": text,
                        "font_name": "Helvetica",
                        "font_size": 12.0,
                        "leading": 14.4,
                        "auto_leading": True,
                        "faux_bold": False,
                        "faux_italic": False,
                        "tracking": 0,
                        "fill_color": {
                            "Type": 1,
                            "Values": [1.0, 0.0, 0.0, 0.0, 1.0],
                            "space": "CMYK",
                        },
                    }],
                    "paragraph_runs": [],
                    "font_set": [{"Name": "Helvetica", "Script": 0,
                                  "FontType": 1, "Synthetic": 0}],
                },
            },
        }],
        "text_layers": [],
        "groups": [],
        "artboards": [],
        "smart_objects": [],
        "warnings": [],
        "errors": [],
    }
    monkeypatch.setattr(NC, "open_layered_document", lambda _path: doc)
    monkeypatch.setattr(ONB, "inspect_file", lambda _path: inspected)
    result = ONB.import_new_design_file(
        doc.path, str(tmp_path / "catalog.sqlite"),
        brand_name="Casa", category_name="General", menu_type="comidas",
        compiled_root=str(tmp_path / "compiled"),
    )
    assert result["ok"] is True, result
    return result, Path(result["preview_manifest"])


@pytest.mark.parametrize("color_mode", ["RGB", "CMYK"])
def test_fast_compiles_single_page_sections_without_page_root(
        tmp_path, monkeypatch, color_mode):
    doc = _make_doc(tmp_path, color_mode=color_mode)
    monkeypatch.setattr(NC, "open_layered_document", lambda _path: doc)
    compiled, _ = _write_manifest(tmp_path, [2])

    result = TC.compile_template_preview_native_fast(
        doc.path, {}, str(compiled), max_dim=80)

    assert result["ok"] is True
    assert result["pages_compiled"] == 1
    background = compiled / "pag1_bg_cmyk.tif"
    assert background.is_file()
    with Image.open(background) as image:
        assert image.mode == color_mode
        pixels = np.asarray(image)
    assert pixels.shape == (40, 60, 4 if color_mode == "CMYK" else 3)
    if color_mode == "RGB":
        assert np.all(pixels == np.array([40, 50, 60], dtype=np.uint8))
    else:
        assert int(pixels[..., 3].max()) < 255
    page = _read_page(compiled)
    assert page["background"] == "pag1_bg_cmyk.tif"
    assert page["shared_background"] is False
    assert page["background_info"]["color_mode"] == color_mode


@pytest.mark.parametrize("color_mode", ["RGB", "CMYK"])
def test_fast_compiles_single_page_cover_without_prices(tmp_path, monkeypatch, color_mode):
    doc = _make_doc(tmp_path, color_mode=color_mode, with_price=False)
    monkeypatch.setattr(NC, "open_layered_document", lambda _path: doc)
    compiled, _ = _write_manifest(tmp_path, [], include_page_root=True, page_root=None)

    result = TC.compile_template_preview_native_fast(
        doc.path, {}, str(compiled), max_dim=80)

    assert result["ok"] is True
    assert result["pages_compiled"] == 1
    background = compiled / "pag1_bg_cmyk.tif"
    assert background.is_file()
    with Image.open(background) as image:
        assert image.mode == color_mode
    page = _read_page(compiled)
    assert page["shared_background"] is False
    assert page["price_layers"] == []


def test_single_page_helper_compiles_sections_without_page_root(tmp_path, monkeypatch):
    doc = _make_doc(tmp_path)
    monkeypatch.setattr(NC, "open_layered_document", lambda _path: doc)
    compiled, _ = _write_manifest(tmp_path, [2], include_page_root=True, page_root="")

    result = TC.compile_single_page_preview_native(
        doc.path, {}, str(compiled), "pag1", max_dim=80)

    assert result["ok"] is True
    assert result["all_pages_compiled"] is True
    assert (compiled / "pag1_bg_cmyk.tif").is_file()
    assert _read_page(compiled)["shared_background"] is False


def test_parallel_none_page_name_uses_job_key_and_hides_prices(tmp_path):
    doc = _make_doc(tmp_path)

    _, rendered = NC.render_pages_preview_parallel(
        doc.path,
        [{"page_name": None, "key": "pag1", "hide_layer_indices": {2}}],
        {"Página 1"},
        max_dim=80,
        max_workers=1,
        doc=doc,
    )

    assert set(rendered) == {"pag1"}
    assert np.all(rendered["pag1"] == np.array([40, 50, 60], dtype=np.uint8))


def test_explicit_missing_page_still_raises(tmp_path):
    doc = _make_doc(tmp_path)

    with pytest.raises(ValueError, match=r"^pagina no encontrada: Pag 99$"):
        NC.render_page_bg_and_orig_native(doc, page_name="Pag 99", max_dim=80)


def test_initial_single_page_psd_import_compiles_native_rgb_background(tmp_path, monkeypatch):
    result, manifest_path = _import_single_page_psd(tmp_path, monkeypatch)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    page = manifest["pages"][0]

    assert result["slots_created"] == 1
    assert "native" in manifest["generated_by"]
    assert manifest["color_mode"] == "RGB"
    assert page["shared_background"] is False
    assert page["background_info"]["color_mode"] == "RGB"
    assert len(page["price_layers"]) == 1
    assert page["price_layers"][0]["layer_index"] == 2
    assert page["price_layers"][0]["composite_inpaint"] is False
    assert len(page["price_layers"][0]["slots"]) == 1

    with Image.open(manifest_path.parent / page["background"]) as image:
        assert image.mode == "RGB"
        pixels = np.asarray(image)
    assert np.all(pixels == np.array([40, 50, 60], dtype=np.uint8))


def test_initial_single_page_psd_import_keeps_composite_when_native_compile_fails(
        tmp_path, monkeypatch):
    def fail_compile(*_args, **_kwargs):
        raise RuntimeError("native no disponible")

    monkeypatch.setattr(TC, "compile_single_page_preview_native", fail_compile)
    result, manifest_path = _import_single_page_psd(tmp_path, monkeypatch)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    page = manifest["pages"][0]

    assert result["slots_created"] == 1
    assert manifest["generated_by"] == "autocarta.onboarding"
    assert page.get("shared_background") is not False
    assert len(page["price_layers"]) == 1
    assert page["price_layers"][0]["composite_inpaint"] is True
    with Image.open(manifest_path.parent / page["background"]) as image:
        assert image.mode == "RGB"
        pixels = np.asarray(image)
    assert np.all(pixels == np.array([255, 0, 0], dtype=np.uint8))
