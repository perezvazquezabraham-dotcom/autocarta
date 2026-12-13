"""Cobertura v1.20.0: writer nativo editable, manifest preview/fullres y paridad PSF."""
from __future__ import annotations

import ast
import json
import struct
import tomllib
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from autocarta import onboarding
from autocarta.exporter import native_compositor as NC
from autocarta.exporter import native_editable_writer as NEW
from autocarta.exporter import template_compiler as TC
from autocarta.webview_bridge import AutoCartaBridge

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1) RunLengthArray acotado a su seccion (MNP-07 / BUG-14)
# ---------------------------------------------------------------------------
def test_paragraph_run_without_runlength_does_not_touch_style_run():
    eng = (b"<< /ParagraphRun << /Foo 1 >> "
           b"/StyleRun << /RunLengthArray [ 4 4 ] >> >>")
    out = NEW._patch_run_length_array_in_section(
        eng, b"/ParagraphRun", [(0, 4, "12345")], 9)
    assert out == eng


def test_style_run_patch_still_applies_within_its_section():
    eng = (b"<< /ParagraphRun << /Foo 1 >> "
           b"/StyleRun << /RunLengthArray [ 4 4 ] >> >>")
    out = NEW._patch_run_length_array_in_section(
        eng, b"/StyleRun", [(0, 4, "12345")], 9)
    assert b"/StyleRun << /RunLengthArray [ 5 4 ] >>" in out
    assert b"/ParagraphRun << /Foo 1 >>" in out


# ---------------------------------------------------------------------------
# 2) PSD/PSB sinteticos con Txt2 tras Global Layer Mask (MNP-03)
# ---------------------------------------------------------------------------
def _add_block(psb: bool, key: bytes, data: bytes) -> bytes:
    from autocarta.inspector.tiff_psd_inspector import PSD_LONG_KEYS
    is_long = psb and key in PSD_LONG_KEYS
    block = b"8BIM" + key + struct.pack(">Q" if is_long else ">I", len(data)) + data
    if len(data) % 2:
        block += b"\x00"
    return block


def _make_psd(path: Path, psb: bool) -> dict:
    len_fmt = ">Q" if psb else ">I"
    ch_data = b"CHNL"
    extra = b"\x00\x00\x00\x00" + b"\x00\x00\x00\x00" + b"\x01A\x00\x00"
    record = (
        struct.pack(">iiii", 0, 0, 1, 1)
        + struct.pack(">H", 1)
        + struct.pack(">h", 0) + struct.pack(len_fmt, len(ch_data))
        + b"8BIMnorm" + bytes([255, 0, 0, 0])
        + struct.pack(">I", len(extra)) + extra
    )
    li = struct.pack(">h", 1) + record + ch_data
    glm = b"GLMD"
    long_key = b"Lr16" if psb else b"Layr"
    blk_extra = _add_block(psb, b"Xtra", b"HELLO")
    blk_txt2_pos = _add_block(psb, b"Txt2", b"STALETXT2")
    blk_long = _add_block(psb, long_key, b"LONGKEYDATA!")
    lm_content = (
        struct.pack(len_fmt, len(li)) + li
        + struct.pack(">I", len(glm)) + glm
        + blk_extra + blk_txt2_pos + blk_long
    )
    header = (
        b"8BPS" + struct.pack(">H", 2 if psb else 1) + b"\x00" * 6
        + struct.pack(">H", 4) + struct.pack(">I", 2) + struct.pack(">I", 2)
        + struct.pack(">H", 8) + struct.pack(">H", 4)
    )
    assert len(header) == 26
    image_data = b"IMAGEDATA-SENTINEL-12345"
    path.write_bytes(
        header + struct.pack(">II", 0, 0)
        + struct.pack(len_fmt, len(lm_content)) + lm_content + image_data
    )
    return {
        "lm_len": len(lm_content),
        "stripped": len(blk_txt2_pos),
        "image_data": image_data,
        "glm": glm,
        "long_key": long_key,
    }


def _parse_output_psd(raw: bytes, psb: bool) -> dict:
    from autocarta.inspector.tiff_psd_inspector import PSD_LONG_KEYS
    len_fmt = ">Q" if psb else ">I"
    len_sz = 8 if psb else 4
    pos = 26
    cm_len = struct.unpack_from(">I", raw, pos)[0]
    pos += 4 + cm_len
    ir_len = struct.unpack_from(">I", raw, pos)[0]
    pos += 4 + ir_len
    lm_len = struct.unpack_from(len_fmt, raw, pos)[0]
    pos += len_sz
    lm_start = pos
    lm_end = lm_start + lm_len
    li_len = struct.unpack_from(len_fmt, raw, pos)[0]
    pos += len_sz + li_len
    glm_len = struct.unpack_from(">I", raw, pos)[0]
    pos += 4
    glm = raw[pos:pos + glm_len]
    pos += glm_len
    blocks = []
    while pos < lm_end:
        sig = raw[pos:pos + 4]
        key = raw[pos + 4:pos + 8]
        assert sig in (b"8BIM", b"8B64"), sig
        is_long = psb and key in PSD_LONG_KEYS
        data_len = struct.unpack_from(">Q" if is_long else ">I", raw, pos + 8)[0]
        data_start = pos + 8 + (8 if is_long else 4)
        blocks.append((key, raw[data_start:data_start + data_len]))
        pos = data_start + data_len
        # pad a par (o hasta la siguiente firma / fin del LMInfo)
        while pos < lm_end and raw[pos:pos + 4] not in (b"8BIM", b"8B64"):
            pos += 1
    assert pos == lm_end
    return {"lm_len": lm_len, "glm": glm, "blocks": blocks, "tail": raw[lm_end:]}


@pytest.mark.parametrize("psb", [False, True])
def test_psd_psb_txt2_removed_other_blocks_and_image_data_intact(tmp_path, psb):
    src = tmp_path / ("synthetic.psb" if psb else "synthetic.psd")
    info = _make_psd(src, psb)
    dst = tmp_path / "out_editable.psd"

    result = NEW.patch_editable_file(str(src), str(dst), {}, verify=False)

    assert result["ok"] is True
    raw = dst.read_bytes()
    assert b"STALETXT2" not in raw
    assert b"CHNL" in raw
    parsed = _parse_output_psd(raw, psb)
    assert parsed["lm_len"] == info["lm_len"] - info["stripped"]
    assert parsed["glm"] == info["glm"]
    assert parsed["blocks"] == [
        (b"Xtra", b"HELLO"),
        (info["long_key"], b"LONGKEYDATA!"),
    ]
    assert parsed["tail"] == info["image_data"]


def test_verify_failure_leaves_dst_untouched_and_no_tmp(tmp_path, monkeypatch):
    src = tmp_path / "synthetic.psd"
    _make_psd(src, psb=False)
    dst = tmp_path / "out_editable.psd"
    dst.write_bytes(b"SENTINEL-ORIGINAL")

    def fake_inspect(path):
        if ".tmp." in str(path):
            return {"errors": ["boom"], "layers": [], "layer_count": 0,
                    "text_layer_count": 0}
        return {"errors": [], "layers": [], "width": 2, "height": 2,
                "color_mode": "CMYK"}

    monkeypatch.setattr(NEW.INSP, "inspect_file", fake_inspect)
    with pytest.raises(RuntimeError, match="Verificacion post-parche fallo"):
        NEW.patch_editable_file(str(src), str(dst), {}, verify=True)
    assert dst.read_bytes() == b"SENTINEL-ORIGINAL"
    assert not Path(str(dst)[:-4] + ".tmp.psd").exists()


# ---------------------------------------------------------------------------
# 3) Manifest preview raiz + fullres + color_mode (MNP-05 / MNP-12)
# ---------------------------------------------------------------------------
def _solid_rec(index: int, color: dict) -> dict:
    return {
        "index": index, "visible": True, "clipping": False,
        "blend_mode": "norm", "opacity": 255, "fill_opacity": 255,
        "effects": None, "mask": None, "vector_mask": None,
        "adjustment": None, "vector_stroke": None,
        "bbox": {"top": 0, "left": 0, "bottom": 40, "right": 60},
        "channel_offsets": {}, "solid_color": color,
        "gradient_fill": None,
    }


def _group(name: str, children: list[dict]) -> dict:
    return {"name": name, "kind": "group", "visible": True,
            "folder_index": None, "children": children}


def _make_doc(tmp_path, color_mode: str = "RGB") -> NC.LayeredDocument:
    if color_mode == "CMYK":
        bg_c = {"space": "CMYK", "C": 0, "M": 0, "Y": 0, "K": 0}
        pr_c = {"space": "CMYK", "C": 0, "M": 0, "Y": 0, "K": 100}
        ti_c = {"space": "CMYK", "C": 0, "M": 0, "Y": 0, "K": 25}
    else:
        bg_c = {"space": "RGB", "R": 12, "G": 34, "B": 56}
        pr_c = {"space": "RGB", "R": 255, "G": 0, "B": 0}
        ti_c = {"space": "RGB", "R": 40, "G": 50, "B": 60}
    background = _solid_rec(1, bg_c)
    price = _solid_rec(2, pr_c)
    title = _solid_rec(3, ti_c)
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
    doc.records = [background, price, title]
    doc.groups = []
    doc.tree = {"name": None, "kind": "root", "visible": True, "children": [
        _group("Background", [background]),
        _group("Menu 01", [price]),
        _group("Title", [title]),
    ]}
    return doc


def test_compile_native_fast_populates_root_manifest_fields(tmp_path, monkeypatch):
    doc = _make_doc(tmp_path, color_mode="RGB")
    monkeypatch.setattr(NC, "open_layered_document", lambda _path: doc)
    compiled = tmp_path / "compiled"
    compiled.mkdir()
    manifest = {"pages": [{
        "name": "Página 1", "slug": "pag1", "shared_background": True,
        "background": "shared.tif",
        "background_info": {"preview_scale": 1.0},
        "price_layers": [{"layer_index": 2, "layer_name": "Price 2",
                          "visible": True}],
    }]}
    (compiled / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    result = TC.compile_template_preview_native_fast(
        doc.path, {}, str(compiled), max_dim=30)

    assert result["ok"] is True
    assert result["pages_compiled"] == 1
    out = json.loads((compiled / "manifest.json").read_text(encoding="utf-8"))
    assert out["preview_scale"] == 0.5
    assert out["width"] == 30
    assert out["height"] == 20
    assert out["source_width"] == 60
    assert out["source_height"] == 40
    assert out["source_dpi"] == 300.0
    assert out["generated_by"] == "autocarta.exporter.native_compositor"
    assert out["preview_only"] is True


def test_fullres_infers_preview_from_page_and_preserves_rgb(tmp_path, monkeypatch):
    doc = _make_doc(tmp_path, color_mode="RGB")
    monkeypatch.setattr(NC, "open_layered_document", lambda _path: doc)
    manifest = {
        "generated_by": "autocarta.exporter.native_compositor",
        "pages": [{
            "name": "Pag 1", "slug": "pag1",
            "background_info": {"width": 60, "height": 40,
                                "preview_scale": 1.0, "color_mode": "RGB"},
            "price_layers": [],
        }],
    }
    out = onboarding.build_fullres_export_manifest(
        manifest, doc.path, str(tmp_path / "work"))

    assert out is not None
    bi = out["pages"][0]["background_info"]
    assert bi["color_mode"] == "RGB"
    assert bi["width"] == 60
    assert bi["height"] == 40
    assert out["pages"][0]["background_path"]


def test_export_formats_preview_only_triggers_fullres(tmp_path, monkeypatch):
    arr = np.zeros((1200, 1600, 4), np.uint8)
    arr[100:400, 100:400] = (40, 30, 20, 10)
    master = tmp_path / "master.tif"
    Image.fromarray(arr, "CMYK").save(str(master), format="TIFF", dpi=(762, 762))
    db = str(tmp_path / "db.sqlite")
    compiled = str(tmp_path / "compiled")
    inspected = {
        "file": "master.tif", "filename": "master.tif", "width": 1600,
        "height": 1200, "dpi": 762.0, "layers": [], "text_layers": [],
        "groups": [], "artboards": [], "smart_objects": [],
        "warnings": [], "errors": [], "format": "TIFF",
    }
    imp = onboarding.import_new_design_file(
        str(master), db, brand_name="FULLRES", category_name="General",
        menu_type="comidas", compiled_root=compiled, inspected_cache=inspected)
    assert imp["ok"] is True, imp

    manifest_path = Path(imp["preview_manifest"])
    preview = json.loads(manifest_path.read_text(encoding="utf-8"))
    preview["generated_by"] = "autocarta.exporter.native_compositor"
    preview["preview_scale"] = 1.0
    preview["preview_only"] = True
    preview["pages"][0]["background_info"]["preview_scale"] = 0.25
    manifest_path.write_text(json.dumps(preview, ensure_ascii=False), encoding="utf-8")

    bridge = AutoCartaBridge(workspace_dir=str(tmp_path), db_path=db,
                             compiled_root=compiled,
                             exports_root=str(tmp_path / "exports"))
    seen: dict = {}
    original = onboarding.build_fullres_export_manifest

    def spy(*args, **kwargs):
        seen["called"] = True
        return original(*args, **kwargs)

    monkeypatch.setattr(onboarding, "build_fullres_export_manifest", spy)
    result = bridge.export_formats(
        [imp["template_id"]], imp["category_code"],
        formats={"jpg": True, "pdf_cmyk": False, "tif_editable": False})
    assert seen.get("called") is True, result
    assert result["ok"] is True, result


# ---------------------------------------------------------------------------
# 4) Paridad de versiones portable vs pyproject (BUG-11)
# ---------------------------------------------------------------------------
def test_portable_psf_core_versions_match_pyproject():
    tree = ast.parse(
        (ROOT / "autocarta" / "scripts" / "build_portable_psf.py").read_text(
            encoding="utf-8"))
    packages = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "PACKAGES" for t in node.targets):
            packages = ast.literal_eval(node.value)
            break
    assert packages is not None

    def by_name(specs):
        out = {}
        for spec in specs:
            name, _, ver = spec.partition("==")
            out[name.strip().lower()] = ver.strip()
        return out

    portable = by_name(packages)
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected = by_name(pyproject["project"]["dependencies"])
    expected["opencv-python-headless"] = expected.pop("opencv-python")
    assert len(expected) == 6
    for name, ver in expected.items():
        assert portable.get(name) == ver, name
