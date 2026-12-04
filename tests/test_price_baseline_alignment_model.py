"""Alineación vertical exclusiva de precios (``price_dy_offset``).

Cubre el modelo (serialización retrocompatible, ``set_group_price_dy``,
``reset_pair``/``reset_group``) y los dos exportadores:

* 0-PSD: ``dy_price`` desplaza la capa de precio y ``dy`` las tiras de platillo;
* Photoshop: ``layer.translate`` mueve la capa de precio sin tocar platillos y
  el fast-path de copia atómica NO se toma cuando hay ese movimiento.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from autocarta import links_model
from autocarta.exporter import photoshop_exporter as PSE
from autocarta.exporter import standalone_exporter as SE

PRICE_LAYER = 11
DISH_LAYER = 10


def _bbox(top: float, left: float = 0.0, height: float = 20.0, width: float = 80.0):
    return {"top": top, "left": left, "bottom": top + height, "right": left + width}


def _pair(slot_id: int, line_index: int, dy: float = 0.0, pdy: float = 0.0,
          dx: float = 0.0, pdx: float = 0.0, locked: bool = True) -> links_model.LinkPair:
    top = 100.0 + 40.0 * line_index
    return links_model.LinkPair(
        slot_id=slot_id,
        dish_label="Plato %d" % slot_id,
        dish_layer_index=DISH_LAYER,
        price_layer_index=PRICE_LAYER,
        line_index=line_index,
        dish_bbox=_bbox(top + dy, left=dx),
        price_bbox=_bbox(top + pdy + (dy if locked else 0.0), left=200.0 + dx + pdx),
        dx_offset=dx,
        dy_offset=dy,
        locked=locked,
        price_dx_offset=pdx,
        price_dy_offset=pdy,
    )


def _group(*pairs: links_model.LinkPair) -> links_model.LinkGroup:
    return links_model.LinkGroup("ligas:pag1:%d" % PRICE_LAYER, 1, "pag1", list(pairs))


def _save_group(db_path, group: links_model.LinkGroup) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        links_model.save_link_group(conn, group)
    finally:
        conn.close()


def _inspect_dict(path: str) -> dict:
    return {
        "file": path,
        "layers": [
            {"index": DISH_LAYER, "path": "Pag 1 / Plato 1", "visible": True},
            {"index": PRICE_LAYER, "path": "Pag 1 / Precios", "visible": True},
        ],
        "groups": [{"path": "Pag 1", "name": "Pag 1", "visible": False}],
        "errors": [],
        "color_mode": "CMYK",
        "dpi": 300,
        "icc_profile_name": "FOGRA39",
        "icc_profile_bytes": b"icc",
        "width": 100,
        "height": 100,
        "stats": None,
    }


# --------------------------------------------------------------------------- #
# Modelo
# --------------------------------------------------------------------------- #

def test_serialization_roundtrip_and_old_json_defaults_to_zero():
    group = _group(_pair(1, 0, dy=-6.0, pdy=-4.6, dx=2.0, pdx=1.5))
    data = links_model._group_to_dict(group)
    assert data["pairs"][0]["price_dy_offset"] == -4.6

    restored = links_model._group_from_dict(json.loads(json.dumps(data)))
    assert restored.pairs[0] == group.pairs[0]

    old = json.loads(json.dumps(data))
    old["pairs"][0].pop("price_dy_offset")
    old_pair = links_model._group_from_dict(old).pairs[0]
    assert old_pair.price_dy_offset == 0.0
    assert old_pair.dy_offset == -6.0


def test_set_group_price_dy_moves_only_price_bbox():
    group = _group(_pair(1, 0), _pair(2, 1, dy=-3.0, dx=1.0, pdx=2.0))

    out = links_model.set_group_price_dy(group, -4.6)

    for src, dst in zip(group.pairs, out.pairs):
        assert dst.dish_bbox == src.dish_bbox
        assert dst.price_bbox["left"] == src.price_bbox["left"]
        assert dst.price_bbox["top"] == src.price_bbox["top"] - 4.6
        assert dst.price_bbox["bottom"] == src.price_bbox["bottom"] - 4.6
        assert dst.dx_offset == src.dx_offset
        assert dst.dy_offset == src.dy_offset
        assert dst.price_dx_offset == src.price_dx_offset
        assert dst.price_dy_offset == -4.6
    # pureza: el grupo original no se muta
    assert group.pairs[0].price_dy_offset == 0.0

    again = links_model.set_group_price_dy(out, -4.6)
    assert [p.price_bbox for p in again.pairs] == [p.price_bbox for p in out.pairs]


def test_reset_pair_reverses_price_dy_offset():
    original = _pair(1, 0, dy=-8.0, dx=3.0, pdx=2.0)
    group = links_model.set_group_price_dy(_group(original), -4.6)
    assert group.pairs[0].price_bbox["top"] == original.price_bbox["top"] - 4.6

    restored = links_model.reset_pair(group, 1).pairs[0]

    assert restored.dish_bbox == _bbox(100.0)
    assert restored.price_bbox == _bbox(100.0, left=200.0)
    assert restored.dx_offset == 0.0
    assert restored.dy_offset == 0.0
    assert restored.price_dx_offset == 0.0
    assert restored.price_dy_offset == 0.0


def test_reset_pair_unlocked_does_not_reverse_dy_on_price():
    # Suelto: el precio nunca siguió dy, solo price_dy_offset.
    pair = _pair(2, 0, dy=-8.0, pdy=-4.6, locked=False)
    restored = links_model.reset_pair(_group(pair), 2).pairs[0]

    assert restored.dish_bbox == _bbox(100.0)
    assert restored.price_bbox == _bbox(100.0, left=200.0)
    assert restored.price_dy_offset == 0.0


def test_reset_group_restores_every_pair():
    group = _group(
        _pair(1, 0, dy=-6.0),
        _pair(2, 1, dy=2.0, dx=1.5),
    )
    aligned = links_model.set_group_price_dy(group, -4.6)

    restored = links_model.reset_group(aligned)

    assert [p.price_dy_offset for p in restored.pairs] == [0.0, 0.0]
    assert [p.dish_bbox for p in restored.pairs] == [
        _bbox(100.0), _bbox(140.0)]
    assert [p.price_bbox for p in restored.pairs] == [
        _bbox(100.0, left=200.0), _bbox(140.0, left=200.0)]


# --------------------------------------------------------------------------- #
# Exportador 0-PSD
# --------------------------------------------------------------------------- #

def test_saved_overrides_keep_dy_for_dishes_and_add_dy_price(tmp_path):
    db = tmp_path / "autocarta.sqlite"
    group = _group(
        _pair(1, 0, dy=-6.0, pdy=-4.6, pdx=1.5),
        _pair(2, 1, dy=-2.0, pdy=1.5),
    )
    _save_group(db, group)
    page = {
        "slug": "pag1", "name": "Pag 1",
        "price_layers": [{"layer_index": PRICE_LAYER, "visible": True}],
    }
    manifest = {"template": {"id": 1}, "pages": [page]}

    overrides = SE._load_saved_link_overrides(manifest, page, str(db))

    assert set(overrides) == {PRICE_LAYER}
    offsets = overrides[PRICE_LAYER]["pair_offsets"]
    assert offsets[0]["dy"] == -6.0
    assert offsets[0]["dy_price"] == pytest.approx(-10.6)
    assert offsets[1]["dy"] == -2.0
    assert offsets[1]["dy_price"] == pytest.approx(-0.5)
    assert offsets[0]["dx_dish"] == 0.0
    assert offsets[0]["dx_price"] == pytest.approx(1.5)


# --------------------------------------------------------------------------- #
# Exportador Photoshop
# --------------------------------------------------------------------------- #

def test_layout_moves_price_only_touches_price_layer(tmp_path):
    db = tmp_path / "autocarta.sqlite"
    _save_group(db, _group(_pair(1, 0, pdy=-4.6), _pair(2, 1, pdy=-4.6)))

    result = PSE.build_link_layout_moves(
        _inspect_dict("maestro.tif"), {"template": {"id": 1}}, str(db))

    moves = {m["layer_index"]: m for m in result["layout_moves"]}
    assert set(moves) == {PRICE_LAYER}, "el platillo no debe moverse"
    assert moves[PRICE_LAYER]["dy_px"] == pytest.approx(-4.6)
    assert moves[PRICE_LAYER]["dx_px"] == 0.0


def test_layout_moves_adds_dish_dy_and_price_dy(tmp_path):
    db = tmp_path / "autocarta.sqlite"
    _save_group(db, _group(
        _pair(1, 0, dy=2.5, pdy=-4.6),
        _pair(2, 1, dy=2.5, pdy=-4.6),
    ))

    result = PSE.build_link_layout_moves(
        _inspect_dict("maestro.tif"), {"template": {"id": 1}}, str(db))

    moves = {m["layer_index"]: m for m in result["layout_moves"]}
    assert set(moves) == {DISH_LAYER, PRICE_LAYER}
    assert moves[DISH_LAYER]["dy_px"] == pytest.approx(2.5)
    assert moves[PRICE_LAYER]["dy_px"] == pytest.approx(-2.1)


def test_price_only_alignment_skips_atomic_copy_fast_path(tmp_path, monkeypatch):
    db = tmp_path / "autocarta.sqlite"
    _save_group(db, _group(_pair(1, 0, pdy=-4.6), _pair(2, 1, pdy=-4.6)))
    source = tmp_path / "maestro.tif"
    source.write_bytes(b"II*\x00" + b"m" * 4096)
    insp = _inspect_dict(str(source))
    seen = {"jobs": []}

    def fake_run(job, out_dir, **kwargs):
        seen["jobs"].append(job)
        return {"ok": True, "runner": {"status": "ok"}, "stages": {},
                "compiled_pages": [], "edited_layers": [],
                "font_resolutions": [], "removed_groups": []}

    monkeypatch.setattr(PSE, "inspect_file", lambda path: insp)
    monkeypatch.setattr(PSE, "load_blueprint_readonly",
                        lambda db_path, tid: {"template": {"id": 1, "variant_id": 1},
                                              "slots": []})
    monkeypatch.setattr(PSE, "load_db_prices", lambda db_path, vid: {})
    monkeypatch.setattr(PSE, "plan_updates",
                        lambda b, p, i: {"ready_updates": [], "blocked": [],
                                         "unconfirmed": [], "hidden_skipped": []})
    monkeypatch.setattr(PSE.PB, "build_font_map",
                        lambda names, installed_fonts=None: {})
    monkeypatch.setattr(PSE.PB, "run_photoshop_job", fake_run)

    report = PSE.export_updated_tiff(
        str(source), str(db), 1, str(tmp_path / "out"),
        actions={"compile_backgrounds": False, "save_editable_tiff": True,
                 "export_review_jpg": False, "export_print_pdf": False,
                 "apply_edits": True})

    assert report["ok"] is True, report
    assert report["photoshop_opened"] is True
    assert report["fast_path"] is None
    assert len(seen["jobs"]) == 1
    moves = {m["layer_index"]: m for m in seen["jobs"][0]["layout_moves"]}
    assert moves[PRICE_LAYER]["dy_px"] == pytest.approx(-4.6)
    assert DISH_LAYER not in moves


def test_layout_moves_scales_page_coords_to_300dpi_master(tmp_path):
    """Si el fondo compilado es 962x1400 y el maestro es 2598x3780 (2.7x),
    Photoshop debe recibir dx/dy escalados a píxeles del maestro."""
    from PIL import Image

    db = tmp_path / "autocarta.sqlite"
    _save_group(db, _group(_pair(1, 0, pdy=-4.648), _pair(2, 1, pdy=-4.648)))
    compiled = tmp_path / "compiled"
    compiled.mkdir()
    bg_path = compiled / "pag_1_bg.png"
    Image.new("RGB", (962, 1400), "white").save(bg_path)
    (compiled / "manifest.json").write_text(json.dumps({
        "width": 2598,
        "height": 3780,
        "pages": [{
            "slug": "pag_1", "name": "Pag 1",
            "background": "pag_1_bg.png",
            "background_info": {"width": 962, "height": 1400},
        }],
    }), encoding="utf-8")

    insp = dict(_inspect_dict("maestro.tif"), width=2598, height=3780)
    result = PSE.build_link_layout_moves(
        insp, {"template": {"id": 1}}, str(db), compiled_dir=str(compiled))

    moves = {m["layer_index"]: m for m in result["layout_moves"]}
    assert set(moves) == {PRICE_LAYER}
    assert moves[PRICE_LAYER]["dy_px"] == pytest.approx(-4.648 * 2.7, abs=0.05)
