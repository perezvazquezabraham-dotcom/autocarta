"""Propiedades deterministas de exportacion, textos globales y frontend.

No usa Hypothesis: cada caso se reconstruye con ``random.Random(seed)`` y los
mensajes incluyen la semilla y la entrada exacta para reproducir un fallo.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import random
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import numpy as np
import pymupdf as fitz
import pytest
from PIL import Image

from autocarta.blueprint.store import BlueprintStore
from autocarta.card_audit import merge_text_fixes_into_plan
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import post_validator as PV
from autocarta.exporter import standalone_exporter as SE
from autocarta.inspector import fonts_check
from autocarta.inspector import tiff_psd_inspector as inspector
from autocarta.webview_bridge import AutoCartaBridge

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "autocarta" / "webview_app"
APP_JS = APP_DIR / "app.js"
INDEX_HTML = APP_DIR / "index.html"
STYLES_CSS = APP_DIR / "styles.css"
NOW = "2026-01-01T00:00:00+00:00"


def _ctx(seed: int, **values) -> str:
    payload = json.dumps(values, ensure_ascii=False, sort_keys=True, default=repr)
    return f"seed={seed} input={payload}"


@pytest.fixture(scope="module")
def cmyk_profiles():
    profiles = []
    for item in IP.CURATED_PROFILES:
        path = Path(IP.PROJECT_ICC_DIR) / item["file"]
        icc = path.read_bytes()
        profiles.append((IP.icc_name(icc) or item["short_label"], icc))
    assert profiles, _ctx(0, path=str(IP.PROJECT_ICC_DIR), error="sin perfiles CMYK")
    return profiles


@pytest.fixture(scope="module")
def render_font():
    installed = fonts_check.scan_installed_fonts()
    names = sorted({str(f["postscript"]) for f in installed.get("fonts") or []
                    if f.get("postscript")})
    name = "ArialMT" if "ArialMT" in names else (names[0] if names else "")
    assert name, _ctx(0, installed=installed, error="sin fuentes instaladas")
    return name, installed


def _write_synthetic_pdf(path: Path, seed: int, pages: int, mode: str,
                         dpi: float, icc: bytes | None = None,
                         embed_icc: bool = False) -> dict:
    rng = random.Random(seed)
    width, height = rng.randint(80, 190), rng.randint(70, 160)
    channels = 4 if mode == "CMYK" else 3
    doc = fitz.open()
    icc_xref = None
    try:
        for _ in range(pages):
            page = doc.new_page(width=width * 72.0 / dpi,
                                height=height * 72.0 / dpi)
            samples = rng.randbytes(width * height * channels)
            cs = fitz.csCMYK if mode == "CMYK" else fitz.csRGB
            pix = fitz.Pixmap(cs, width, height, samples, False)
            page.insert_image(page.rect, pixmap=pix, keep_proportion=False)
            if embed_icc and icc:
                if icc_xref is None:
                    icc_xref = doc.get_new_xref()
                    n = 4 if mode == "CMYK" else 3
                    alternate = "/DeviceCMYK" if mode == "CMYK" else "/DeviceRGB"
                    doc.update_object(icc_xref, f"<< /N {n} /Alternate {alternate} >>")
                    doc.update_stream(icc_xref, icc)
                image_xref = int(page.get_images(full=True)[0][0])
                doc.xref_set_key(image_xref, "ColorSpace",
                                 f"[/ICCBased {icc_xref} 0 R]")
        doc.save(str(path))
    finally:
        doc.close()
    return {"mode": mode, "pages": pages, "width_px": width,
            "height_px": height, "dpi": dpi, "icc_embedded": embed_icc}


@pytest.mark.parametrize("seed", range(1300, 1308))
def test_valid_cmyk_pdf_with_icc_is_accepted(tmp_path, cmyk_profiles, seed):
    rng = random.Random(seed)
    profile_name, icc = cmyk_profiles[seed % len(cmyk_profiles)]
    pages = rng.randint(1, 4)
    path = tmp_path / f"cmyk_{seed}.pdf"
    case = _write_synthetic_pdf(path, seed, pages, "CMYK", 300.0, icc, True)
    case.update(icc=profile_name, expected_pages=pages,
                expected_dpi=300.0, expected_width_px=case["width_px"],
                expected_height_px=case["height_px"])
    ctx = _ctx(seed, **case)
    result = PV.validate_pdf_cmyk(
        str(path), pages, 300.0, case["width_px"], case["height_px"], profile_name)
    assert result["ok"] is True, f"{ctx} result={result}"
    assert result["pages"] == pages, f"{ctx} result={result}"
    assert result["fitz_rgb_images"] == 0, f"{ctx} result={result}"
    assert result["icc_objects"] == 1, f"{ctx} result={result}"


@pytest.mark.parametrize("seed", range(1310, 1316))
def test_rgb_pdf_is_always_rejected(tmp_path, seed):
    rng = random.Random(seed)
    pages = rng.randint(1, 4)
    embed = bool(seed % 2)
    path = tmp_path / f"rgb_{seed}.pdf"
    case = _write_synthetic_pdf(path, seed, pages, "RGB", 300.0,
                                IP.get_srgb_icc_bytes(), embed)
    case.update(expected_pages=pages, expected_dpi=300.0)
    ctx = _ctx(seed, **case)
    result = PV.validate_pdf_cmyk(str(path), pages, 300.0)
    assert result["ok"] is False, f"{ctx} result={result}"
    assert result["errors"], f"{ctx} result={result}"


@pytest.mark.parametrize("seed", range(1320, 1325))
def test_low_dpi_cmyk_pdf_is_rejected_against_expected_pixels(tmp_path,
                                                              cmyk_profiles, seed):
    profile_name, icc = cmyk_profiles[seed % len(cmyk_profiles)]
    pages = random.Random(seed).randint(1, 4)
    path = tmp_path / f"low_dpi_{seed}.pdf"
    case = _write_synthetic_pdf(path, seed, pages, "CMYK", 72.0, icc, True)
    case.update(icc=profile_name, expected_pages=pages,
                expected_dpi=300.0, expected_width_px=case["width_px"],
                expected_height_px=case["height_px"])
    ctx = _ctx(seed, **case)
    result = PV.validate_pdf_cmyk(
        str(path), pages, 300.0, case["width_px"], case["height_px"], profile_name)
    assert result["ok"] is False, f"{ctx} result={result}"
    assert any("MediaBox" in error for error in result["errors"]), \
        f"{ctx} result={result}"


@pytest.mark.parametrize("seed", range(1330, 1335))
def test_wrong_page_count_is_always_rejected(tmp_path, cmyk_profiles, seed):
    rng = random.Random(seed)
    pages = rng.randint(1, 4)
    expected = pages + 1 if pages < 4 else pages - 1
    profile_name, icc = cmyk_profiles[seed % len(cmyk_profiles)]
    path = tmp_path / f"wrong_pages_{seed}.pdf"
    case = _write_synthetic_pdf(path, seed, pages, "CMYK", 300.0, icc, True)
    case.update(icc=profile_name, actual_pages=pages,
                expected_pages=expected, expected_dpi=300.0)
    ctx = _ctx(seed, **case)
    result = PV.validate_pdf_cmyk(str(path), expected, 300.0)
    assert result["ok"] is False, f"{ctx} result={result}"
    assert any("conteo de paginas" in error for error in result["errors"]), \
        f"{ctx} result={result}"


@pytest.mark.parametrize("seed", range(1340, 1348))
def test_empty_truncated_and_corrupt_pdf_never_crashes(tmp_path,
                                                       cmyk_profiles, seed):
    rng = random.Random(seed)
    kind = seed % 4
    path = tmp_path / f"corrupt_{seed}.pdf"
    if kind == 0:
        data = b""
    elif kind == 1:
        data = rng.randbytes(rng.randint(1, 2048))
    else:
        _profile_name, icc = cmyk_profiles[seed % len(cmyk_profiles)]
        _write_synthetic_pdf(path, seed, rng.randint(1, 4), "CMYK", 300.0, icc, True)
        raw = path.read_bytes()
        cut = int(len(raw) * rng.uniform(0.25, 0.90))
        data = raw[:max(1, cut)]
        if kind == 3:
            data += b"\x00TRUNCATED-CORRUPT"
    path.write_bytes(data)
    case = {"kind": kind, "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "prefix_hex": data[:24].hex()}
    ctx = _ctx(seed, **case)
    try:
        result = PV.validate_pdf_cmyk(str(path), 1, 300.0)
    except Exception as exc:
        pytest.fail(f"{ctx} exception={exc!r}")
    assert result["ok"] is False, f"{ctx} result={result}"
    assert result["errors"], f"{ctx} result={result}"


def _price_layer(seed: int, page_number: int, index: int, path: str,
                 text: str, amount: str, product_id: int, font_name: str,
                 visible: bool, width: int, height: int) -> dict:
    rng = random.Random(seed * 100 + page_number * 10 + index)
    font_size = rng.randint(18, 26)
    left, top = rng.randint(12, 35), rng.randint(20, 45)
    right, bottom = min(width - 5, left + 115), min(height - 5, top + font_size * 2 + 12)
    if rng.randrange(2):
        fill = {"Type": 2, "Values": [2.0] + [round(rng.uniform(0.05, 0.85), 3)
                                              for _ in range(4)]}
    else:
        fill = {"Type": 1, "Values": [1.0] + [round(rng.uniform(0.05, 0.85), 3)
                                              for _ in range(3)]}
    token = text.rstrip("\r")
    return {
        "layer_index": index, "layer_path": path, "layer_name": path.rsplit(" / ", 1)[-1],
        "visible": visible, "expected_visible": visible, "text": text,
        "style_runs": [{"index": 0, "start": 0, "end": len(text),
                        "font_name": font_name, "font_size": font_size,
                        "tracking": 0, "leading": font_size * 1.2,
                        "auto_leading": True, "fill_color": fill}],
        "paragraph_runs": [{"index": 0, "start": 0, "end": len(text),
                            "justification": "left", "justification_code": 0}],
        "bbox": {"top": top, "left": left, "bottom": bottom, "right": right},
        "transform": [1.0, 0.0, 0.0, 1.0, float(left), float(top)],
        "shape_type": 0, "effects": None, "composite_inpaint": False,
        "calibration": {"first_baseline_dy": float(font_size),
                        "rendered_lines": 1, "size_ratio": 1.0},
        "slots": [{
            "slot_key": f"pag{page_number}-layer{index}", "page_name": f"Pag {page_number}",
            "layer_index": index, "layer_path": path,
            "layer_name": path.rsplit(" / ", 1)[-1], "layer_visible": visible,
            "is_inline": True, "line_index": 0, "token_start": 0,
            "token_end": len(token), "amount_start": 1, "amount_end": len(token),
            "prefix": "$", "original_token": token, "original_amount": amount,
            "suffix": "", "expected_line_context": token,
            "layer_text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "matched_dish_text": f"Producto {page_number}", "dish_layer_path": "",
            "product_id": product_id, "price_label": "default", "confidence": 1.0,
            "status": "confirmed", "candidates_json": "[]",
            "bbox_json": json.dumps({"top": top, "left": left,
                                     "bottom": bottom, "right": right}),
        }],
    }


def _make_export_case(tmp_path: Path, seed: int, cmyk_profiles,
                      font_name: str) -> tuple[Path, Path, dict]:
    rng = random.Random(seed)
    root = tmp_path / f"export_{seed}"
    masters, compiled, data = root / "masters", root / "compiled", root / "data"
    masters.mkdir(parents=True)
    compiled.mkdir()
    data.mkdir()
    source = masters / "synthetic_master.tif"
    source.write_bytes(b"synthetic 0-PSD template")
    db_path = data / "autocarta.sqlite"
    store = BlueprintStore(str(db_path))
    pages, slots, edits, colors = [], [], [], []
    mode = "CMYK" if seed % 2 == 0 else "RGB"
    page_count = 2 + seed % 2
    try:
        cur = store.conn.execute("INSERT INTO brands(code,name,created_at) VALUES(?,?,?)",
                                 (f"B{seed}", f"Brand {seed}", NOW))
        brand_id = int(cur.lastrowid)
        cur = store.conn.execute("INSERT INTO variants(brand_id,code,name) VALUES(?,?,?)",
                                 (brand_id, "General", "General"))
        variant_id = int(cur.lastrowid)
        for page_number in range(1, page_count + 1):
            width, height = rng.randint(170, 250), rng.randint(130, 195)
            channels = 4 if mode == "CMYK" else 3
            noise = np.frombuffer(rng.randbytes(width * height * channels),
                                  dtype=np.uint8).reshape(height, width, channels)
            if mode == "CMYK":
                array = noise % 13
                profile_name, icc = cmyk_profiles[seed % len(cmyk_profiles)]
            else:
                array = 235 + noise % 21
                profile_name, icc = "sRGB", IP.get_srgb_icc_bytes()
            background = compiled / f"pag{page_number}_bg.tif"
            Image.fromarray(array, mode=mode).save(
                str(background), dpi=(300, 300), icc_profile=icc)
            cur = store.conn.execute(
                "INSERT INTO products(brand_id,menu_type,section,canonical_name,"
                "display_name,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (brand_id, "comidas", "", f"producto-{page_number}",
                 f"Producto {page_number}", NOW, NOW))
            product_id = int(cur.lastrowid)
            old_amount = str(100 + page_number * 17 + seed % 23)
            new_amount = str(int(old_amount) + rng.randint(11, 89))
            store.conn.execute(
                "INSERT INTO product_prices(product_id,variant_id,price_label,"
                "current_price,final_price,active_in_variant,updated_at) "
                "VALUES(?,?,'default',?,?,1,?)",
                (product_id, variant_id, old_amount, new_amount, NOW))
            visible_index = 10 + page_number * 2
            visible = _price_layer(
                seed, page_number, visible_index, f"Pag {page_number} / Precios",
                f"${old_amount}\r", old_amount, product_id, font_name, True,
                width, height)
            hidden = _price_layer(
                seed, page_number, visible_index + 1, f"Pag {page_number} / Oculto / Precios",
                "$888\r", "888", product_id, font_name, False, width, height)
            slots.extend(visible["slots"] + hidden["slots"])
            pages.append({
                "name": f"Pag {page_number}", "slug": f"pag{page_number}",
                "background": background.name, "background_path": str(background),
                "background_info": {"width": width, "height": height, "dpi": 300.0,
                                    "color_mode": mode},
                "price_layers": [visible, hidden],
            })
            edits.append({"page": page_number, "old": old_amount, "new": new_amount})
            colors.append(visible["style_runs"][0]["fill_color"])
        template_id = store.save_blueprint(
            {"brand_id": brand_id, "variant_id": variant_id, "menu_type": "comidas",
             "name": source.name, "file_path": "masters/synthetic_master.tif",
             "metadata_json": {}}, slots)
        store.conn.commit()
    finally:
        store.close()
    manifest = {
        "manifest_version": 1, "generated_by": "autocarta.property-test",
        "source": str(source), "slug": f"prop_{seed}", "compiled_dir": str(compiled),
        "template": {"id": template_id, "variant_id": variant_id}, "pages": pages,
    }
    manifest_path = compiled / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    case = {"mode": mode, "pages": page_count, "price_edits": edits,
            "text_colors": colors, "template_id": template_id}
    return manifest_path, db_path, case


def _clear_export_caches() -> None:
    for name in ("_RENDERED_PAGE_CACHE", "_GLYPH_MASK_CACHE", "_LINE_MASKS_CACHE",
                 "_RENDER_PLAN_CACHE", "_FONT_OVERRIDES_CACHE", "_RESOLVED_FONT_CACHE"):
        cache = getattr(SE, name, None)
        if isinstance(cache, dict):
            cache.clear()
    missing = getattr(SE, "_MISSING_FONT_CACHE", None)
    if isinstance(missing, set):
        missing.clear()
    IP._MEM_BG_CACHE.clear()
    IP._MEM_BG_PATH_INDEX.clear()


def _report_file_contract(report, out_dir: Path) -> list:
    return sorted((str(item["type"]), str(item.get("page", "")),
                   str(item.get("pages", "")),
                   Path(item["path"]).relative_to(out_dir).as_posix())
                  for item in report.files)


def _snapshot_outputs(out_dir: Path, ctx: str) -> tuple[list[str], dict[str, np.ndarray]]:
    files = sorted(path.relative_to(out_dir).as_posix()
                   for path in out_dir.rglob("*") if path.is_file())
    pixels = {}
    for path in sorted(out_dir.iterdir()):
        relative = path.relative_to(out_dir).as_posix()
        if path.suffix.lower() in (".tif", ".tiff", ".jpg", ".jpeg"):
            with Image.open(path) as image:
                pixels[relative] = np.array(image)
        elif path.suffix.lower() == ".pdf":
            with fitz.open(str(path)) as doc:
                for page_number, page in enumerate(doc, start=1):
                    images = page.get_images(full=True)
                    assert images, f"{ctx} file={relative} page={page_number} sin imagen PDF"
                    extracted = doc.extract_image(int(images[0][0]))
                    with Image.open(io.BytesIO(extracted["image"])) as image:
                        pixels[f"{relative}#page{page_number}"] = np.array(image)
    return files, pixels


def _assert_outputs_equal(first: Path, second: Path, ctx: str) -> None:
    first_files, first_pixels = _snapshot_outputs(first, ctx)
    second_files, second_pixels = _snapshot_outputs(second, ctx)
    assert first_files == second_files, \
        f"{ctx} first_files={first_files} second_files={second_files}"
    assert first_pixels.keys() == second_pixels.keys(), \
        f"{ctx} first_pixels={sorted(first_pixels)} second_pixels={sorted(second_pixels)}"
    differences = []
    for name in sorted(first_pixels):
        a, b = first_pixels[name], second_pixels[name]
        assert a.shape == b.shape, f"{ctx} file={name} shapes={a.shape},{b.shape}"
        delta = np.abs(a.astype(np.int16) - b.astype(np.int16))
        max_diff = int(delta.max(initial=0))
        if max_diff:
            changed = np.any(delta, axis=2)
            ys, xs = np.nonzero(changed)
            differences.append({
                "file": name, "max_abs_diff": max_diff,
                "changed_values": int(np.count_nonzero(delta)),
                "bbox_xyxy": [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())],
                "sha256": [hashlib.sha256(a.tobytes()).hexdigest(),
                           hashlib.sha256(b.tobytes()).hexdigest()],
            })
    assert not differences, f"{ctx} pixel_differences={differences}"


@pytest.mark.parametrize("seed", range(1400, 1406))
def test_zero_psd_export_pixels_and_files_are_deterministic(tmp_path, monkeypatch,
                                                            cmyk_profiles,
                                                            render_font, seed):
    font_name, installed = render_font
    manifest_path, db_path, case = _make_export_case(
        tmp_path, seed, cmyk_profiles, font_name)
    ctx = _ctx(seed, comparison="single_thread_then_three_threads", **case)
    monkeypatch.setattr(SE, "_INSTALLED_FONTS", installed)
    options = SE.ExportOptions(
        export_review_jpg=True, highlight_changes=True, export_print_pdf=True,
        per_page_pdf=True, export_flat_tiff=True, jpg_quality=92, ascii_arrow=True)
    reports = []
    outputs = []
    for run, (workers, manifest_input) in enumerate((
            (1, str(manifest_path)),
            (3, json.loads(manifest_path.read_text(encoding="utf-8")))), start=1):
        _clear_export_caches()
        monkeypatch.setattr(SE, "_PAGE_EXPORT_WORKERS", workers)
        monkeypatch.setattr(SE, "_EXPORT_WORKERS", workers)
        out_dir = tmp_path / f"export_{seed}" / f"run_{run}"
        report = SE.export_from_manifest(manifest_input, str(db_path), str(out_dir), options)
        assert report.ok is True, f"{ctx} run={run} workers={workers} report={report}"
        assert report.pages == case["pages"], \
            f"{ctx} run={run} workers={workers} pages={report.pages}"
        assert report.prices_changed == case["pages"], \
            f"{ctx} run={run} workers={workers} changed={report.prices_changed}"
        assert report.prices_skipped == 0, \
            f"{ctx} run={run} workers={workers} skipped={report.prices_skipped}"
        reports.append(report)
        outputs.append(out_dir)
    assert _report_file_contract(reports[0], outputs[0]) == \
        _report_file_contract(reports[1], outputs[1]), \
        f"{ctx} contracts={_report_file_contract(reports[0], outputs[0])},{_report_file_contract(reports[1], outputs[1])}"
    assert reports[0].page_size_px == reports[1].page_size_px, \
        f"{ctx} sizes={reports[0].page_size_px},{reports[1].page_size_px}"
    _assert_outputs_equal(outputs[0], outputs[1], ctx)


def _global_layer(index: int, page: str, name: str, text: str,
                  visible: bool, nested_hidden: bool = False) -> dict:
    subgroup = "GrupoOculto" if nested_hidden else ("Textos" if visible else "Oculto")
    path = f"{page} / {subgroup} / {name}"
    return {
        "index": index, "name": name, "path": path, "page": page,
        "visible": visible, "effective_visible": visible,
        "bbox": {"top": 80, "left": 40, "bottom": 130, "right": 700},
        "text": {"text": text, "transform": [1, 0, 0, 1, 40, 80],
                 "engine": {"style_runs": [{
                     "start": 0, "end": len(text), "font_name": "ArialMT",
                     "font_size": 24, "leading": 29, "auto_leading": True,
                 }]}},
    }


@pytest.mark.parametrize("seed", range(25))
def test_global_text_roundtrip_and_visible_only_injection(tmp_path, monkeypatch, seed):
    rng = random.Random(seed)
    page_count = rng.randint(2, 4)
    legal = rng.choice((
        "Todos nuestros precios incluyen IVA.",
        "Precios en pesos mexicanos sujetos a cambio.",
        "Consume responsables de bebidas alcoholicas.",
    ))
    promo = rng.choice((
        "+$49 hazlo paquete",
        "+$25 agrega complemento",
        "Paquete especial de la casa.",
    ))
    base_ctx = _ctx(seed, page_count=page_count, legal=legal, promo=promo)
    root = tmp_path / f"global_{seed}"
    masters, data, compiled = root / "masters", root / "data", root / "compiled"
    masters.mkdir(parents=True)
    data.mkdir()
    compiled.mkdir()
    source = masters / "carta.tif"
    source.write_bytes(b"synthetic global-text template")
    db_path = data / "autocarta.sqlite"
    repo = CatalogRepository(str(db_path))
    try:
        brand_id = repo.ensure_brand(f"G{seed}", f"Global {seed}")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_path,"
            "metadata_json,created_at) VALUES(?,?,?,?,?,?,?)",
            (brand_id, variant_id, "bebidas", "Carta Global",
             "masters/carta.tif", "{}", NOW))
        template_id = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()

    layers, groups = [], []
    visible_indices, hidden_layers = set(), []
    index = 1
    for page_number in range(1, page_count + 1):
        page = f"Pag {page_number}"
        groups.extend(({"path": page, "name": page, "visible": False},
                       {"path": f"{page} / Textos", "visible": True},
                       {"path": f"{page} / Oculto", "visible": False},
                       {"path": f"{page} / GrupoOculto", "visible": False}))
        for name, text in (("Legal", legal), ("Promo", promo)):
            visible = _global_layer(index, page, name, text, True)
            layers.append(visible)
            visible_indices.add(index)
            index += 1
            nested = bool(rng.randrange(2))
            hidden = _global_layer(index, page, name, text, False, nested)
            layers.append(hidden)
            hidden_layers.append(hidden)
            index += 1
    inspected = {"file": str(source), "layers": layers, "text_layers": list(layers),
                 "groups": groups, "warnings": [], "errors": []}
    monkeypatch.setattr(inspector, "inspect_file", lambda *_args, **_kwargs: inspected)

    bridge = AutoCartaBridge(workspace_dir=str(root), db_path=str(db_path),
                             compiled_root=str(compiled))
    persisted_bridge = None
    try:
        baseline = bridge.list_global_texts(f"G{seed}", "General", "bebidas")
        assert baseline["ok"] is True, f"{base_ctx} result={baseline}"
        by_text = {group["text"]: group for group in baseline["groups"]}
        assert set(by_text) == {legal, promo}, f"{base_ctx} groups={baseline['groups']}"
        for text, group in by_text.items():
            occurrences = group["occurrences"]
            assert group["page_count"] == page_count, \
                f"{base_ctx} text={text!r} group={group}"
            assert len(occurrences) == page_count, \
                f"{base_ctx} text={text!r} occurrences={occurrences}"
            assert {item["layer_index"] for item in occurrences} <= visible_indices, \
                f"{base_ctx} text={text!r} occurrences={occurrences}"
            assert not ({item["layer_index"] for item in occurrences} &
                        {layer["index"] for layer in hidden_layers}), \
                f"{base_ctx} text={text!r} occurrences={occurrences}"

        new_texts = {
            legal: f"Aviso legal actualizado {seed}-{rng.randint(1000, 9999)}.",
            promo: f"+${rng.randint(30, 90)} hazlo paquete {seed}-{rng.randint(1000, 9999)}",
        }
        ctx = _ctx(seed, page_count=page_count, legal=legal, promo=promo,
                   new_texts=new_texts, hidden_indices=sorted(
                       layer["index"] for layer in hidden_layers))
        for text in (legal, promo):
            group = by_text[text]
            saved = bridge.save_global_text_edit(
                f"G{seed}", group["group_key"], new_texts[text], group["occurrences"])
            assert saved["ok"] is True, f"{ctx} text={text!r} result={saved}"
            assert saved["deleted"] is False, f"{ctx} text={text!r} result={saved}"
            assert saved["edited_text"] == new_texts[text], \
                f"{ctx} text={text!r} result={saved}"
            assert saved["occurrence_count"] == page_count, \
                f"{ctx} text={text!r} result={saved}"
        config = json.loads((root / "config.json").read_text(encoding="utf-8"))
        stored = config["global_text_edits"][f"G{seed}"]
        assert set(stored) == {group["group_key"] for group in by_text.values()}, \
            f"{ctx} stored={stored}"

        persisted_bridge = AutoCartaBridge(
            workspace_dir=str(root), db_path=str(db_path), compiled_root=str(compiled))
        listed = persisted_bridge.list_global_texts(f"G{seed}", "General", "bebidas")
        assert listed["ok"] is True, f"{ctx} result={listed}"
        listed_by_text = {group["text"]: group for group in listed["groups"]}
        for text in (legal, promo):
            assert listed_by_text[text]["edited_text"] == new_texts[text], \
                f"{ctx} text={text!r} group={listed_by_text[text]}"

        fixes = persisted_bridge._load_global_text_fixes(f"G{seed}", template_id)
        assert len(fixes) == page_count * 2, f"{ctx} fixes={fixes}"
        assert {fix["layer_index"] for fix in fixes} == visible_indices, \
            f"{ctx} fixes={fixes}"
        merged = merge_text_fixes_into_plan({"ready_updates": []}, inspected, fixes)
        assert merged["text_fixes_applied"] == page_count * 2, \
            f"{ctx} merged={merged}"
        assert merged["text_fixes_skipped"] == [], f"{ctx} merged={merged}"
        ready_indices = {item["layer_index"] for item in merged["ready_updates"]}
        assert ready_indices == visible_indices, f"{ctx} ready={merged['ready_updates']}"

        hidden_fixes = []
        for layer in hidden_layers:
            raw = layer["text"]["text"]
            hidden_fixes.append({
                "id": f"hidden:{layer['index']}", "kind": "global_text_edit",
                "template_id": template_id, "layer_index": layer["index"],
                "layer_path": layer["path"], "start": 0, "end": len(raw),
                "old": raw, "new": "NO DEBE INYECTARSE",
            })
        with_hidden = merge_text_fixes_into_plan(
            {"ready_updates": []}, inspected, fixes + hidden_fixes)
        assert {item["layer_index"] for item in with_hidden["ready_updates"]} == \
            visible_indices, f"{ctx} ready={with_hidden['ready_updates']}"
        assert with_hidden["text_fixes_applied"] == page_count * 2, \
            f"{ctx} merged={with_hidden}"
        assert len(with_hidden["text_fixes_skipped"]) == len(hidden_fixes), \
            f"{ctx} merged={with_hidden}"
        assert {item["reason"] for item in with_hidden["text_fixes_skipped"]} == \
            {"hidden_layer"}, f"{ctx} merged={with_hidden}"

        for text in (legal, promo):
            group = by_text[text]
            restored = persisted_bridge.save_global_text_edit(
                f"G{seed}", group["group_key"], "", group["occurrences"])
            assert restored["ok"] is True, f"{ctx} text={text!r} result={restored}"
            assert restored["deleted"] is True, f"{ctx} text={text!r} result={restored}"
            assert restored["edited_text"] is None, \
                f"{ctx} text={text!r} result={restored}"
            assert restored["occurrence_count"] == 0, \
                f"{ctx} text={text!r} result={restored}"
        after = json.loads((root / "config.json").read_text(encoding="utf-8"))
        remaining = after["global_text_edits"][f"G{seed}"]
        assert not ({group["group_key"] for group in by_text.values()} & set(remaining)), \
            f"{ctx} remaining={remaining}"
        relisted = persisted_bridge.list_global_texts(f"G{seed}", "General", "bebidas")
        assert relisted["ok"] is True, f"{ctx} result={relisted}"
        for group in relisted["groups"]:
            assert group["edited_text"] is None, f"{ctx} group={group}"
    finally:
        if persisted_bridge is not None:
            persisted_bridge.close()
        bridge.close()


def _js_regex_can_start(source: str, index: int) -> bool:
    previous = index - 1
    while previous >= 0 and source[previous].isspace():
        previous -= 1
    if previous < 0 or source[previous] in "=([{,:;!&|?+-*%^~<>":
        return True
    for word in ("return", "throw", "case", "delete", "void", "typeof",
                 "instanceof", "in", "of", "yield", "await"):
        start = previous - len(word) + 1
        if start >= 0 and source[start:previous + 1] == word and (
                start == 0 or not (source[start - 1].isalnum() or
                                   source[start - 1] in "_$")):
            return True
    return False


def _mask_js_strings_and_comments(source: str) -> str:
    """Mascara literales, comentarios y regex conservando posiciones."""
    out = list(source)
    # Cada frame guarda el estado al que volver y la profundidad de llaves de
    # una interpolacion `${...}`; asi no se pierden templates anidados.
    frames = [["code", 0]]
    i, state, quote = 0, "code", ""
    in_regex_class = False
    while i < len(source):
        ch = source[i]
        nxt = source[i + 1] if i + 1 < len(source) else ""
        if state == "code":
            if ch == "/" and nxt == "/":
                out[i] = out[i + 1] = " "
                i += 2
                state = "line_comment"
                continue
            if ch == "/" and nxt == "*":
                out[i] = out[i + 1] = " "
                i += 2
                state = "block_comment"
                continue
            if ch == "/" and _js_regex_can_start(source, i):
                out[i] = " "
                state = "regex"
                in_regex_class = False
            elif ch in "'\"":
                quote = ch
                out[i] = " "
                frames.append(["code", 0])
                state = "string"
            elif ch == "`":
                out[i] = " "
                frames.append(["code", 0])
                state = "template"
            elif ch == "{":
                frames[-1][1] += 1
            elif ch == "}":
                if frames[-1][1]:
                    frames[-1][1] -= 1
                elif len(frames) > 1 and frames[-1][0] == "template":
                    frames.pop()
                    state = "template"
        elif state == "line_comment":
            if ch in "\r\n":
                state = "code"
            else:
                out[i] = " "
        elif state == "block_comment":
            if ch == "*" and nxt == "/":
                out[i] = out[i + 1] = " "
                i += 2
                state = "code"
                continue
            if ch not in "\r\n":
                out[i] = " "
        elif state == "regex":
            if ch in "\r\n":
                state = "code"
            else:
                out[i] = " "
                if ch == "\\":
                    i += 1
                    if i < len(source) and source[i] not in "\r\n":
                        out[i] = " "
                elif ch == "[":
                    in_regex_class = True
                elif ch == "]":
                    in_regex_class = False
                elif ch == "/" and not in_regex_class:
                    state = "code"
        elif state == "template":
            if ch not in "\r\n":
                out[i] = " "
            if ch == "\\":
                i += 1
                if i < len(source) and source[i] not in "\r\n":
                    out[i] = " "
            elif ch == "`":
                frames.pop()
                state = "code"
            elif ch == "$" and nxt == "{":
                out[i] = out[i + 1] = " "
                i += 2
                frames.append(["template", 0])
                state = "code"
                continue
        else:
            if ch not in "\r\n":
                out[i] = " "
            if ch == "\\":
                i += 1
                if i < len(source) and source[i] not in "\r\n":
                    out[i] = " "
            elif ch == quote:
                frames.pop()
                state = "code"
        i += 1
    return "".join(out)


def _api_methods(source: str) -> list[str]:
    mask = _mask_js_strings_and_comments(source)
    methods = []
    for match in re.finditer(r"\bapi\s*\(", mask):
        literal = re.match(r"\s*([\"'])([A-Za-z_$][\w$]*)\1", source[match.end():])
        if literal:
            methods.append(literal.group(2))
    return methods


class _HTMLIds(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if key.lower() == "id" and value:
                self.ids.add(value)


def _known_dom_ids(html: str, js: str) -> set[str]:
    parser = _HTMLIds()
    parser.feed(html)
    ids = set(parser.ids)
    ids.update(re.findall(r"\bid\s*=\s*[\"']([^\"']+)[\"']", js))
    ids.update(re.findall(r"\.id\s*=\s*[\"']([^\"']+)[\"']", js))
    ids.update(re.findall(
        r"setAttribute\s*\(\s*[\"']id[\"']\s*,\s*[\"']([^\"']+)[\"']", js))
    return ids


def _guarded_lookup(source: str, mask: str, start: int, end: int, dom_id: str) -> bool:
    before = mask[max(0, start - 220):start]
    after = mask[end:end + 220]
    prefix = source[max(0, start - 220):start]
    if re.search(r"\b(?:if|while)\s*\(\s*$", before):
        return True
    if re.search(r"(?:\|\||&&|\?|:)\s*$", before):
        return True
    if re.match(r"\s*(?:&&|\|\||\?)", after):
        return True
    escaped = re.escape(dom_id)
    return bool(re.search(
        r"\bif\s*\(\s*\$\s*\(\s*[\"']" + escaped +
        r"[\"']\s*\)\s*\)\s*(?:\{)?\s*$", prefix))


def _unguarded_missing_ids(source: str, known_ids: set[str]) -> list[str]:
    mask = _mask_js_strings_and_comments(source)
    missing = set()
    for match in re.finditer(r"\$\s*\(", mask):
        literal = re.match(r"\s*([\"'])([^\"']+)\1\s*\)", source[match.end():])
        if not literal:
            continue
        dom_id = literal.group(2)
        end = match.end() + literal.end()
        if dom_id not in known_ids and not _guarded_lookup(
                source, mask, match.start(), end, dom_id):
            missing.add(dom_id)
    return sorted(missing)


def test_every_frontend_api_call_exists_on_bridge():
    source = APP_JS.read_text(encoding="utf-8")
    methods = _api_methods(source)
    broken = sorted({name for name in methods
                     if not callable(getattr(AutoCartaBridge, name, None))})
    ctx = _ctx(0, path=str(APP_JS), api_calls=methods, broken=broken)
    assert methods, ctx
    assert not broken, ctx


def test_every_unguarded_frontend_dom_selector_exists():
    js = APP_JS.read_text(encoding="utf-8")
    html = INDEX_HTML.read_text(encoding="utf-8")
    known = _known_dom_ids(html, js)
    broken = _unguarded_missing_ids(js, known)
    ctx = _ctx(0, js=str(APP_JS), html=str(INDEX_HTML), broken=broken)
    assert not broken, ctx


def test_frontend_css_is_balanced_and_has_no_backdrop_filter():
    css = STYLES_CSS.read_text(encoding="utf-8")
    opened, closed = css.count("{"), css.count("}")
    declarations = re.findall(r"(?i)\bbackdrop-filter\s*:", css)
    ctx = _ctx(0, path=str(STYLES_CSS), opened=opened, closed=closed,
               backdrop_filter=declarations)
    assert opened == closed, ctx
    assert not declarations, ctx


def test_frontend_javascript_passes_node_syntax_check():
    node = shutil.which("node")
    if not node:
        pytest.skip("node no esta en PATH")
    result = subprocess.run(
        [node, "--check", str(APP_JS)], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    ctx = _ctx(0, path=str(APP_JS), node=node, returncode=result.returncode,
               stdout=result.stdout, stderr=result.stderr)
    assert result.returncode == 0, ctx


def test_frontend_has_no_duplicate_page_rows_declaration():
    source = APP_JS.read_text(encoding="utf-8")
    declarations = list(re.finditer(r"\bconst\s+pageRows\b", source))
    lines = [source.count("\n", 0, match.start()) + 1 for match in declarations]
    ctx = _ctx(0, path=str(APP_JS), declarations=lines)
    assert len(declarations) <= 1, ctx


def test_static_scanner_ignores_comments_and_allows_guarded_optional_ids():
    sample = '''
// api("commented") and $("commented").use();
const text = "api('insideString') and $('insideString').use()";
if ($("optional")) $("optional").use();
const fallback = $("fallback") || $("fallback");
$("broken").use();
api("realMethod");
'''
    methods = _api_methods(sample)
    broken = _unguarded_missing_ids(sample, set())
    ctx = _ctx(0, sample=sample, methods=methods, broken=broken)
    assert methods == ["realMethod"], ctx
    assert broken == ["broken"], ctx
