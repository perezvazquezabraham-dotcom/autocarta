"""Bloques Smart Object repetidos: deteccion, reemplazos y pintado opt-in.

Ejecutar:
    python -m pytest tests/test_smart_object_blocks.py -q
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autocarta import globals_link
from autocarta import smart_object_blocks as SOB
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import standalone_exporter as SE
from autocarta.inspector import tiff_psd_inspector as inspector
from autocarta import preview_engine as PE

REAL_MASTER = os.path.join(
    ROOT, "..", "99_ARCHIVO_VIEJO", "Test Cartas",
    "Cartas MVC Puebla 2027 03-12-26", "Puebla", "Comidas",
    "Cartas Comidas 2027-MVC (1-5)_Puebla-Fondo Nuevo.tif",
)


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #

def _dummy_tif(path: Path) -> str:
    Image.new("RGB", (8, 8), (255, 255, 255)).save(path, format="TIFF")
    return str(path)


def _build_db(workspace: Path, master: str, menu_type: str = "comidas") -> str:
    db = workspace / "data" / "autocarta.sqlite"
    (workspace / "data").mkdir(parents=True, exist_ok=True)
    repo = CatalogRepository(str(db))
    try:
        brand_id = repo.ensure_brand("MVC", "Mi Viejo Cafe")
        variant_id = repo.ensure_variant(brand_id, "Puebla", "Puebla")
        repo.conn.execute(
            "INSERT INTO templates(brand_id,variant_id,menu_type,name,file_path,file_name,"
            "rel_path,metadata_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (brand_id, variant_id, menu_type, "Carta Comidas", master,
             os.path.basename(master), None, "{}", "2026-01-01T00:00:00+00:00"))
        repo.conn.commit()
    finally:
        repo.close()
    return str(db)


def _bbox(top, left, bottom, right):
    return {"top": top, "left": left, "bottom": bottom, "right": right}


def _layer(index, path, name, bbox, so_id, block="SoLd", visible=True):
    return {
        "index": index, "path": path, "name": name, "visible": visible,
        "effective_visible": visible, "bbox": bbox,
        "smart_object": {"block": block, "id": so_id, "type": 1},
    }


def _so_entry(layer, linked=False, filename=""):
    return {
        "layer_name": layer["name"], "path": layer["path"],
        "visible": layer["visible"], "block": layer["smart_object"]["block"],
        "id": layer["smart_object"]["id"],
        "linked": linked, "embedded": not linked,
        "source": "external" if linked else "embedded",
        "linked_filename": filename or None,
        "linked_full_path": None,
        "linked_rel_path": None,
    }


def _synthetic_inspection():
    layers = [
        _layer(0, "Pag 1 / PAQUETE COMIDAS MVC-NEGRO", "PAQUETE COMIDAS MVC-NEGRO",
               _bbox(10, 10, 60, 110), "uuid-paquete"),
        _layer(1, "Pag 2 / PAQUETE COMIDAS MVC-NEGRO", "PAQUETE COMIDAS MVC-NEGRO",
               _bbox(10, 10, 60, 110), "uuid-paquete"),
        _layer(2, "Pag 1 / LEGALES MVC", "LEGALES MVC",
               _bbox(100, 100, 180, 130), "uuid-legales-1"),
        _layer(3, "Pag 3 / LEGALES MVC", "LEGALES MVC",
               _bbox(100, 100, 180, 130), "uuid-legales-2"),
        _layer(4, "Pag 2 / PAQUETE OCULTO", "PAQUETE OCULTO",
               _bbox(200, 200, 260, 280), "uuid-oculto", visible=False),
        _layer(5, "Pag 3 / BACK / PAQUETE EN GRUPO OCULTO", "PAQUETE EN GRUPO OCULTO",
               _bbox(300, 300, 360, 380), "uuid-back"),
        _layer(6, "Pag 2 / FONDO", "FONDO",
               _bbox(-20, -20, 1020, 1020), "uuid-fondo"),
        _layer(7, "Pag 3 / BLOQUE UNICO", "BLOQUE UNICO",
               _bbox(400, 400, 460, 480), "uuid-unico"),
        _layer(8, "Pag 2 / LEGALES EXTERNO", "LEGALES EXTERNO",
               _bbox(500, 500, 540, 560), "uuid-externo", block="SoLE"),
    ]
    entries = [_so_entry(layer) for layer in layers]
    entries[8] = _so_entry(layers[8], linked=True, filename="no-existe-en-esta-pc.tif")
    return {
        "file": "sintetico.tif", "width": 1000, "height": 1000, "dpi": 300.0,
        "color_mode": "CMYK",
        "groups": [
            {"path": "Pag 1", "visible": False},
            {"path": "Pag 2", "visible": False},
            {"path": "Pag 3", "visible": False},
            {"path": "Pag 3 / BACK", "visible": False},
        ],
        "layers": layers,
        "smart_objects": entries,
    }


# --------------------------------------------------------------------------- #
# 1. Bug file:/// en globals_link                                            #
# --------------------------------------------------------------------------- #

def test_linked_exists_decodes_file_url_with_spaces_and_accents(tmp_path):
    folder = tmp_path / "Mis Cartas ñ"
    folder.mkdir()
    linked = folder / "PAQUETE COMIDAS MVC-NEGRO.tif"
    linked.write_bytes(b"placeholder")

    uri = linked.as_uri()
    assert uri.startswith("file:///")
    assert "%20" in uri

    rec = {"linked_filename": linked.name, "linked_full_path": uri}
    assert globals_link._linked_exists(rec, []) is True

    missing = {"linked_full_path": (folder / "no existe.tif").as_uri()}
    assert globals_link._linked_exists(missing, []) is False


# --------------------------------------------------------------------------- #
# 2. Deteccion y agrupacion                                                   #
# --------------------------------------------------------------------------- #

def test_detect_groups_by_uuid_and_name_size_respecting_hidden_layers(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    master = _dummy_tif(tmp_path / "sintetico.tif")
    db = _build_db(workspace, master)
    monkeypatch.setattr(inspector, "inspect_file", lambda *a, **k: _synthetic_inspection())

    detected = SOB.detect_repeated_smart_objects(
        db, "MVC", category_code="Puebla", menu_type="comidas")

    assert detected["ok"] is True, detected.get("error")
    by_name = {}
    for group in detected["groups"]:
        by_name.setdefault(group["name"], []).append(group)

    paquete = by_name["PAQUETE COMIDAS MVC-NEGRO"][0]
    assert paquete["group_key"] == "uuid:uuid-paquete"
    assert paquete["pages"] == ["Pag 1", "Pag 2"]
    assert paquete["occurrence_count"] == 2
    assert paquete["status"] == "embedded" and paquete["source"] == "embedded"
    assert paquete["width_px"] == 100 and paquete["height_px"] == 50
    assert all(o["smart_object_id"] == "uuid-paquete" for o in paquete["occurrences"])

    # UUID distinto pero mismo nombre y tamano (LEGALES incrustados) -> un grupo.
    legales = by_name["LEGALES MVC"][0]
    assert legales["group_key"].startswith("shape:legales mvc|")
    assert legales["pages"] == ["Pag 1", "Pag 3"]
    assert {o["smart_object_id"] for o in legales["occurrences"]} == {
        "uuid-legales-1", "uuid-legales-2"}

    externo = by_name["LEGALES EXTERNO"][0]
    assert externo["source"] == "external"
    assert externo["status"] == "linked_missing"
    assert externo["linked_filename"] == "no-existe-en-esta-pc.tif"

    # Regla 1: capa oculta y subgrupo oculto jamas aparecen.
    names = {group["name"] for group in detected["groups"]}
    assert "PAQUETE OCULTO" not in names
    assert "PAQUETE EN GRUPO OCULTO" not in names
    # Fondo de pagina completa (>= 75% del area) descartado.
    assert "FONDO" not in names
    # Un solo uso incrustado no es un bloque repetido.
    assert "BLOQUE UNICO" not in names


def test_detect_returns_thumbnails_placeholder_without_crashing(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    master = _dummy_tif(tmp_path / "sintetico.tif")
    db = _build_db(workspace, master)
    monkeypatch.setattr(inspector, "inspect_file", lambda *a, **k: _synthetic_inspection())

    detected = SOB.detect_repeated_smart_objects(db, "MVC", category_code="Puebla")
    assert detected["ok"] is True
    assert all(group["thumbnail_data_uri"] == "" for group in detected["groups"])


# --------------------------------------------------------------------------- #
# 3. Guardar / cargar / restaurar reemplazos                                  #
# --------------------------------------------------------------------------- #

def _replacement_png(path: Path) -> str:
    arr = np.zeros((20, 40, 4), np.uint8)
    arr[..., 0] = 220
    arr[..., 3] = 255
    arr[:4, :4, 3] = 0
    Image.fromarray(arr, "RGBA").save(path, format="PNG")
    return str(path)


def test_save_load_restore_relative_paths_atomic_and_fast_path(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "data").mkdir(parents=True)
    source = _replacement_png(tmp_path / "arte nueva.png")
    occurrences = [{
        "template_id": 7, "page_name": "Pag 1", "layer_index": 12,
        "layer_path": "Pag 1 / PAQUETE COMIDAS MVC-NEGRO",
        "bbox": _bbox(10, 20, 60, 80), "smart_object_id": "uuid-paquete",
    }]

    key = "uuid:uuid-paquete"
    saved = SOB.save_smart_object_replacement(workspace.as_posix(), "MVC", key,
                                              source, occurrences)
    assert saved["ok"] is True, saved.get("error")
    assert saved["occurrences_count"] == 1
    assert not os.path.isabs(saved["rel_path"])

    json_path = workspace / "data" / "so_replacements" / "MVC.json"
    assert json_path.is_file()
    raw = json_path.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert set(data["groups"]) == {key}
    assert data["groups"][key]["rel_path"] == saved["rel_path"]
    assert re.search(r"[A-Za-z]:[\\/]", raw) is None
    assert str(workspace) not in raw

    stored = workspace / saved["rel_path"]
    assert stored.is_file()
    with Image.open(stored) as image:
        assert image.mode == "RGBA"
        assert image.size == (40, 20)
        assert np.asarray(image)[..., 3].min() == 0
    # Sin temporales huerfanos tras la escritura atomica.
    assert not [p for p in stored.parent.iterdir() if p.name.endswith(".tmp")]

    page1 = SOB.load_page_so_replacements(str(workspace), "MVC", 7, "Pag 1")
    assert len(page1) == 1
    assert os.path.isabs(page1[0]["image_path"])
    assert os.path.isfile(page1[0]["image_path"])
    assert page1[0]["bbox"] == _bbox(10, 20, 60, 80)
    assert page1[0]["layer_index"] == 12
    assert SOB.load_page_so_replacements(str(workspace), "MVC", 7, "Pag 2") == []

    # Fast-path: sin JSON de esa marca responde [] al instante.
    t0 = time.perf_counter()
    for _ in range(200):
        assert SOB.load_page_so_replacements(str(workspace), "OTRA", 7, "Pag 1") == []
    assert (time.perf_counter() - t0) < 0.5

    restored = SOB.restore_smart_object_replacement(str(workspace), "MVC", key)
    assert restored == {"ok": True, "group_key": key, "removed": True}
    assert not stored.exists()
    assert SOB.load_page_so_replacements(str(workspace), "MVC", 7, "Pag 1") == []
    assert SOB.restore_smart_object_replacement(str(workspace), "MVC", key)["removed"] is False


def test_save_rejects_missing_or_unsupported_source(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    missing = SOB.save_smart_object_replacement(
        str(workspace), "MVC", "k", str(tmp_path / "nada.png"), [])
    assert missing["ok"] is False
    txt = tmp_path / "nota.txt"
    txt.write_text("x", encoding="utf-8")
    unsupported = SOB.save_smart_object_replacement(
        str(workspace), "MVC", "k", str(txt), [])
    assert unsupported["ok"] is False


# --------------------------------------------------------------------------- #
# 4. Render opt-in: preview y exportacion                                     #
# --------------------------------------------------------------------------- #

_BBOX = _bbox(32, 32, 96, 96)


def _make_render_fixture(tmp_path):
    workspace = tmp_path / "ws"
    compiled = workspace / "compiled" / "cartas"
    compiled.mkdir(parents=True)
    db = _build_db(workspace, _dummy_tif(tmp_path / "maestro.tif"))

    icc, _name = IP.load_icc_bytes("Coated FOGRA39")
    bg_arr = np.zeros((300, 200, 4), np.uint8)
    bg_arr[..., 0] = 20  # ligera tinta cian para un fondo no blanco puro
    bg_path = compiled / "pag1_bg_cmyk.tif"
    Image.fromarray(bg_arr, "CMYK").save(bg_path, format="TIFF",
                                         dpi=(300, 300), icc_profile=icc)

    manifest = {
        "manifest_version": 1,
        "generated_by": "autocarta.tests",
        "template": {"id": 1},
        "width": 200, "height": 300, "dpi": 300.0,
        "pages": [{
            "name": "Pag 1", "slug": "pag1", "background": str(bg_path),
            "background_info": {"width": 200, "height": 300, "dpi": 300.0},
            "price_layers": [], "layers": [],
        }],
    }
    manifest_path = compiled / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    art = np.zeros((32, 32, 3), np.uint8)
    art[..., 0] = 230
    art[..., 1] = 20
    art[..., 2] = 20
    art_path = tmp_path / "arte.png"
    Image.fromarray(art, "RGB").save(art_path, format="PNG")
    replacement = {"group_key": "uuid:test", "image_path": str(art_path),
                   "layer_index": 5, "bbox": _BBOX}
    return str(compiled), str(manifest_path), db, str(art_path), replacement


def _decode_preview(result) -> np.ndarray:
    raw = base64.b64decode(result["image_data_uri"].split(",", 1)[1])
    return np.asarray(Image.open(io.BytesIO(raw)).convert("RGB")).astype(np.int16)


def _outside_mask(shape, bbox):
    mask = np.ones(shape[:2], bool)
    mask[bbox["top"]:bbox["bottom"], bbox["left"]:bbox["right"]] = False
    return mask


def test_preview_pastes_replacement_only_inside_bbox(tmp_path):
    compiled, manifest_path, db, _art, replacement = _make_render_fixture(tmp_path)

    clean = PE.render_page_preview(manifest_path, db, 1, "pag1", prewarm=False)
    replaced = PE.render_page_preview(manifest_path, db, 1, "pag1", prewarm=False,
                                      so_replacements=[replacement])
    assert clean["ok"] and replaced["ok"], (clean.get("error"), replaced.get("error"))

    a = _decode_preview(clean)
    b = _decode_preview(replaced)
    diff = np.any(a != b, axis=2)
    assert int(diff.sum()) > 0
    assert int(diff[_outside_mask(a.shape, _BBOX)].sum()) == 0, "pixeles alterados fuera del bbox"
    assert int(diff[32:96, 32:96].sum()) == 64 * 64

    center = b[64, 64]
    assert center[0] > 170 and center[1] < 100 and center[2] < 100

    # Opt-in real: el render limpio no se contamino con el arte nuevo.
    again = PE.render_page_preview(manifest_path, db, 1, "pag1", prewarm=False)
    assert again["ok"]
    assert np.array_equal(_decode_preview(again), a)


def test_standalone_export_pastes_replacement_cmyk_inside_bbox(tmp_path):
    _compiled, manifest_path, _db, _art, replacement = _make_render_fixture(tmp_path)
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    out_clean = tmp_path / "out_clean"
    out_replaced = tmp_path / "out_replaced"
    opts = SE.ExportOptions(export_review_jpg=False, highlight_changes=False,
                            export_print_pdf=False, export_flat_tiff=True,
                            write_report_json=False)

    rep_clean = SE.export_manifest(manifest, str(out_clean), opts)
    rep_new = SE.export_manifest(manifest, str(out_replaced), opts,
                                 so_replacements=[replacement])
    assert rep_clean.ok and rep_new.ok

    clean_tif = next(f["path"] for f in rep_clean.files if f["type"] == "flat_tiff")
    new_tif = next(f["path"] for f in rep_new.files if f["type"] == "flat_tiff")
    a = np.asarray(Image.open(clean_tif)).astype(np.int16)
    b = np.asarray(Image.open(new_tif)).astype(np.int16)
    assert a.shape == b.shape and a.shape[2] == 4
    diff = np.any(a != b, axis=2)
    assert int(diff.sum()) > 0
    assert int(diff[_outside_mask(a.shape, _BBOX)].sum()) == 0, "pixeles alterados fuera del bbox"
    assert int(diff[32:96, 32:96].sum()) == 64 * 64


def test_export_transparent_replacement_uses_sampled_clean_background(tmp_path):
    _compiled, manifest_path, _db, _art, replacement = _make_render_fixture(tmp_path)
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    art = np.zeros((64, 64, 4), np.uint8)
    art[..., 0] = 240
    art[..., 3] = 255
    art[24:40, 24:40, 3] = 0  # hueco transparente en el centro
    art_path = tmp_path / "arte_transparente.png"
    Image.fromarray(art, "RGBA").save(art_path, format="PNG")
    transparent = dict(replacement, image_path=str(art_path))

    opts = SE.ExportOptions(export_review_jpg=False, highlight_changes=False,
                            export_print_pdf=False, export_flat_tiff=True,
                            write_report_json=False)
    clean = SE.export_manifest(manifest, str(tmp_path / "out_t_clean"), opts)
    new = SE.export_manifest(manifest, str(tmp_path / "out_t_new"), opts,
                             so_replacements=[transparent])
    a = np.asarray(Image.open(
        next(f["path"] for f in clean.files if f["type"] == "flat_tiff"))).astype(np.int16)
    b = np.asarray(Image.open(
        next(f["path"] for f in new.files if f["type"] == "flat_tiff"))).astype(np.int16)
    diff = np.any(a != b, axis=2)
    assert int(diff[_outside_mask(a.shape, _BBOX)].sum()) == 0
    assert np.array_equal(a[64, 64], b[64, 64]), "el hueco transparente debe mostrar fondo limpio"
    assert not np.array_equal(a[40, 40], b[40, 40])


# --------------------------------------------------------------------------- #
# 5. Humo de solo lectura sobre el maestro real                               #
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(not os.path.isfile(REAL_MASTER), reason="maestro real no disponible")
def test_real_master_detects_paquete_blocks_with_real_thumbnail(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    db = _build_db(workspace, REAL_MASTER)

    detected = SOB.detect_repeated_smart_objects(
        db, "MVC", category_code="Puebla", menu_type="comidas")
    assert detected["ok"] is True, detected.get("error")

    by_norm = {SOB._norm(group["name"]): group for group in detected["groups"]}
    negro = by_norm["paquete comidas mvc negro"]
    blanco = by_norm["paquete comidas mvc blanco"]
    assert negro["pages"] == ["Pag 1", "Pag 3", "Pag 5"]
    assert blanco["pages"] == ["Pag 2", "Pag 4"]
    assert negro["status"] == "linked_missing"
    assert negro["source"] == "external"

    for group in (negro, blanco):
        uri = group["thumbnail_data_uri"]
        assert uri.startswith("data:image/png;base64,")
        raw = base64.b64decode(uri.split(",", 1)[1])
        assert len(raw) > 500, "miniatura real vacia"
        with Image.open(io.BytesIO(raw)) as image:
            assert image.mode == "RGB"
            assert 0 < image.width <= 360
            assert image.height > 0
        assert group["occurrence_count"] >= 2
        assert group["replacement_data_uri"] == ""
