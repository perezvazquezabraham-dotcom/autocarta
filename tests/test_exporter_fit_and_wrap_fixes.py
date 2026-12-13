"""Regresiones del ajuste (fit) y word-wrap de capas de precio.

Caso real: ``Bebidas pag 18`` medía ``'$102' + 59 espacios`` (~998 px dentro de
una caja de ~156 px) y encogía la capa completa a ``fit_ratio=0.156``; los
párrafos largos de Area Text sin wrap encogían títulos y precios a ~0.25.
Aquí se blinda: los espacios finales no cuentan, Area Text envuelve aunque
haya ``baseline_deltas`` y una línea intacta jamás dispara el encogimiento.
"""
from __future__ import annotations

from decimal import Decimal

import numpy as np
import pytest

from autocarta.blueprint.validator import _format_amount
from autocarta.exporter import standalone_exporter as SE


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #

def _run(text: str, size: float = 40.0, leading: float | None = None,
         auto_leading: bool = True) -> dict:
    return {
        "index": 0, "from": 0, "to": max(1, len(text)),
        "font_name": "ArialMT", "font_size": size,
        "leading": size * 1.2 if leading is None else leading,
        "auto_leading": auto_leading, "tracking": 0,
        "horizontal_scale": 1.0, "baseline_shift": 0.0,
        "fill_color": {"Type": 2, "Values": [0.0, 0.0, 0.0, 0.0, 1.0]},
    }


def _pr(text: str) -> list:
    return [{"index": 0, "from": 0, "to": len(text), "start": 0, "end": len(text),
             "justification": "left", "justification_code": 0}]


def _offsets(lines: list) -> list:
    out, pos = [], 0
    for ln in lines:
        out.append(pos)
        pos += len(ln) + 1
    return out


@pytest.fixture(autouse=True)
def _fallback_font(monkeypatch):
    monkeypatch.setattr(SE, "_resolve_font_for_render",
                        lambda _fn: SE._fallback_font_path())


# --------------------------------------------------------------------------- #
# 1. Espacios finales: no cuentan como avance visible
# --------------------------------------------------------------------------- #

def test_trailing_spaces_never_count_as_visible_advance():
    clean = "$102"
    padded = clean + " " * 59
    run = _run(padded)
    pr = _pr(padded)

    adv_clean, _ = SE._line_advance(clean, 0, [run], pr, 1.0, 1.0)
    adv_padded, _ = SE._line_advance(padded, 0, [run], pr, 1.0, 1.0)
    assert adv_padded == pytest.approx(adv_clean)

    # Ni con wrap ni sin wrap: el relleno no crea renglones fantasma.
    for wrap in (False, True):
        vlines = SE._visual_lines([padded], [0], [run], pr, 1.0, 1.0,
                                  box_w=adv_clean * 0.5, wrap=wrap)
        assert [v["text"] for v in vlines] == [clean]
        assert vlines[0]["adv"] == pytest.approx(adv_clean)


def test_trailing_spaces_do_not_shrink_layer_with_calibration():
    text = "$102" + " " * 59 + "\r\r$93\r"
    lines, offsets = text.split("\r"), _offsets(text.split("\r"))
    run, pr = _run(text), _pr(text)
    adv_clean, _ = SE._line_advance("$102", 0, [run], pr, 1.0, 1.0)

    fit_ratio, vlines = SE._fit_layer_visual_lines(
        lines, offsets, [run], pr, 1.0, 1.0, box_w=adv_clean * 1.1,
        wrap=False, edited=True,
        original_text=text.replace("$93", "$99"),
    )

    assert fit_ratio == 1.0
    assert vlines[0]["text"] == "$102"
    assert vlines[0]["adv"] == pytest.approx(adv_clean)
    assert all(v.get("fit", 1.0) == 1.0 for v in vlines)


# --------------------------------------------------------------------------- #
# 2. Area Text envuelve aunque existan baseline_deltas
# --------------------------------------------------------------------------- #

def test_area_text_wraps_with_deltas_and_maps_hard_line_baselines():
    text = ("TITULO\r"
            "Parrafo largo con muchas palabras que no caben en la caja de texto "
            "y por eso Photoshop lo envuelve en varias lineas visuales.\r"
            "$100\r")
    lines, offsets = text.split("\r"), _offsets(text.split("\r"))
    run, pr = _run(text), _pr(text)
    box_w = 220.0

    vlines = SE._visual_lines(lines, offsets, [run], pr, 1.0, 1.0,
                              box_w=box_w, wrap=True)
    assert len(vlines) > len([ln for ln in lines if ln])

    deltas = [80.0, 160.0]
    baselines = SE._assign_baselines(
        vlines, [run], 30.0, 1.0, 1.0, deltas,
        lines=lines, offsets=offsets,
        bbox={"top": 0, "left": 0, "bottom": 4000, "right": 4000}, pr=pr,
    )

    first_by_line: dict[int, float] = {}
    for v, b in zip(vlines, baselines):
        first_by_line.setdefault(v["line"], b)
    # El primer renglon visual de cada renglon duro cae EXACTO donde Photoshop.
    assert first_by_line[0] == pytest.approx(30.0)
    assert first_by_line[1] == pytest.approx(110.0)
    # El wrap del parrafo empuja el precio siguiente hacia abajo (reflow real).
    assert first_by_line[2] > 110.0 + 160.0
    assert all(baselines[i] < baselines[i + 1] for i in range(len(baselines) - 1))


def test_render_layer_wraps_area_text_even_with_calibration(monkeypatch):
    seen: dict = {}
    real = SE._visual_lines

    def spy(lines, offsets, sr, pr, scale, size_ratio, box_w=0.0, wrap=True):
        seen["wrap"] = wrap
        seen["box_w"] = box_w
        return real(lines, offsets, sr, pr, scale, size_ratio, box_w, wrap)

    monkeypatch.setattr(SE, "_visual_lines", spy)
    text = "TITULO\rDescripcion larga con varias palabras para envolver en la caja\r$100\r"
    layer = {
        "layer_index": 10, "layer_path": "Pag 1 / Precio",
        "text": text, "match_text": text, "original_text": text,
        "bbox": {"top": 10, "left": 10, "bottom": 600, "right": 400},
        "transform": [1.0, 0.0, 0.0, 1.0, 10.0, 10.0],
        "shape_type": 1, "box_bounds": [0, 0, 300, 3000],
        "style_runs": [dict(_run(text), start=0, end=len(text))],
        "paragraph_runs": [dict(_pr(text)[0])],
        "calibration": {"first_baseline_dy": 30.0,
                        "baseline_deltas": [70.0, 90.0]},
    }
    arr = np.full((700, 500, 4), 255, dtype=np.uint8)
    SE.render_layer(arr, layer, 1.0)
    assert seen["wrap"] is True
    # box_w = max(ancho del bbox, box_bounds * scale * size_ratio) = max(390, 300)
    assert seen["box_w"] == pytest.approx(390.0)


# --------------------------------------------------------------------------- #
# 3. Solo la linea que desborda de verdad se encoge
# --------------------------------------------------------------------------- #

def test_unchanged_overlong_line_never_shrinks_the_layer():
    long_word = "SUPERTITULOSINESPACIOSMUYLARGO" * 3
    text = long_word + "\r$100\r$200\r"
    lines, offsets = text.split("\r"), _offsets(text.split("\r"))
    run, pr = _run(text), _pr(text)

    fit_ratio, vlines = SE._fit_layer_visual_lines(
        lines, offsets, [run], pr, 1.0, 1.0, box_w=80.0,
        wrap=True, edited=True,
        original_text=text.replace("$100", "$111").replace("$200", "$222"),
    )

    assert fit_ratio == 1.0
    assert all(v.get("fit", 1.0) == 1.0 for v in vlines)


def test_only_the_overflowing_edited_line_is_shrunk():
    text = "TITULO CORTO\r$100\r$100000000000000000000000000\r$200\r"
    lines, offsets = text.split("\r"), _offsets(text.split("\r"))
    run, pr = _run(text), _pr(text)
    original = text.replace("$100000000000000000000000000", "$100")

    fit_ratio, vlines = SE._fit_layer_visual_lines(
        lines, offsets, [run], pr, 1.0, 1.0, box_w=200.0,
        wrap=True, edited=True, original_text=original,
        shrink_to_fit=True,
    )

    assert fit_ratio < 1.0
    by_line = {}
    for v in vlines:
        by_line.setdefault(v["line"], v.get("fit", 1.0))
    assert by_line[0] == 1.0
    assert by_line[1] == 1.0
    assert by_line[2] < 1.0
    assert by_line[3] == 1.0


# --------------------------------------------------------------------------- #
# 4. rendered_lines no decapita las piezas del wrap
# --------------------------------------------------------------------------- #

def test_rendered_lines_keeps_all_wrapped_pieces_of_visible_hard_line():
    vlines = [{"line": 0}, {"line": 0}, {"line": 0}, {"line": 1}, {"line": 2}]
    assert [v["line"] for v in SE._limit_rendered_hard_lines(vlines, 1)] == [0, 0, 0]
    assert [v["line"] for v in SE._limit_rendered_hard_lines(vlines, 2)] == [0, 0, 0, 1]
    assert SE._limit_rendered_hard_lines(vlines, None) == vlines


# --------------------------------------------------------------------------- #
# 5. _format_amount: el ruido float nunca llega al token del precio
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("value, original, expected", [
    (121.53999999999999, "121", "121.54"),
    (0.30000000000000004, "0", "0.3"),
    (121.5, "10", "121.5"),
    (120, "10", "120"),
    (Decimal("10.10"), "10", "10.1"),
    (121.53999999999999, "121.50", "121.54"),
])
def test_format_amount_never_leaks_float_noise(value, original, expected):
    formatted = _format_amount(value, original)
    assert formatted == expected
    if "." in formatted:
        assert len(formatted.split(".")[1]) <= 2


# --------------------------------------------------------------------------- #
# 6. Calibracion ignora espacios finales y export_from_manifest preserva shape_type/box_bounds
# --------------------------------------------------------------------------- #

def test_template_compiler_line_ink_metrics_ignores_trailing_spaces():
    from autocarta.exporter import template_compiler as TC

    clean = "$102"
    padded = "$102" + (" " * 59)
    sr_c = [{"from": 0, "to": len(clean), "font_name": "Arial", "font_size": 50.0,
             "auto_leading": True, "color": {"cmyk": [0, 0, 0, 100]}}]
    pr_c = [{"from": 0, "to": len(clean), "justification": "center"}]
    sr_p = [{"from": 0, "to": len(padded), "font_name": "Arial", "font_size": 50.0,
             "auto_leading": True, "color": {"cmyk": [0, 0, 0, 100]}}]
    pr_p = [{"from": 0, "to": len(padded), "justification": "center"}]

    m_clean = TC._line_ink_metrics(clean, 0, sr_c, pr_c, 1.0, 1.0)
    m_padded = TC._line_ink_metrics(padded, 0, sr_p, pr_p, 1.0, 1.0)
    assert m_clean is not None and m_padded is not None
    assert abs(m_padded["adv"] - m_clean["adv"]) < 0.5
    # _text_lines tampoco debe contar renglones de puros espacios
    _, _, used = TC._text_lines("$102\r   \r$113\r")
    assert used == [0, 2]


# --------------------------------------------------------------------------- #
# 7. Texto editado: `rerender` no pierde el ancla horizontal calibrada
# --------------------------------------------------------------------------- #

def test_rerender_keeps_horizontal_anchor_and_line_offsets():
    cal = {
        "size_ratio": 0.9412,
        "first_baseline_dy": 15.55,
        "baseline_deltas": [125.0, 170.0],
        "anchor": "left",
        "left_dx": 126.16,
        "line_dx_offsets": {2: 7.5},
        "line_dy_offsets": {2: -3.0},
        "drop_shadow": {"opacity": 0.2},
        "rendered_lines": 5,
        "rerender": {"size_ratio": 1.0, "first_baseline_dy": 18.1},
    }
    merged = SE._calibration_after_edit(cal)

    # El modelo de re-render manda solo en lo vertical.
    assert merged["size_ratio"] == 1.0
    assert merged["first_baseline_dy"] == pytest.approx(18.1)
    # ... y el ancla/offsets horizontales del raster sobreviven intactos.
    assert merged["anchor"] == "left"
    assert merged["left_dx"] == pytest.approx(126.16)
    assert merged["line_dx_offsets"] == {2: 7.5}
    assert merged["line_dy_offsets"] == {2: -3.0}
    assert merged["baseline_deltas"] == [125.0, 170.0]
    assert merged["drop_shadow"] == {"opacity": 0.2}
    assert merged["rendered_lines"] == 5

    # Sin `rerender` no se toca nada.
    plain = {"anchor": "center", "center_dx": 10.0}
    assert SE._calibration_after_edit(plain) == plain
    assert SE._calibration_after_edit({}) == {}


@pytest.mark.parametrize("anchor, dx_key, dx", [
    ("left", "left_dx", 126.16),
    ("center", "center_dx", 75.6),
    ("right", "right_dx", 30.0),
])
def test_edited_layer_keeps_calibrated_horizontal_position(anchor, dx_key, dx):
    """Antes del fix, editar el texto borraba el ancla y la linea saltaba al
    origen del marco (cientos de px a la izquierda)."""
    text = "$100\r"
    layer = {
        "layer_index": 7, "layer_path": "Pag 1 / Precio",
        "text": text, "match_text": text, "original_text": text,
        "bbox": {"top": 50, "left": 100, "bottom": 120, "right": 400},
        "transform": [1.0, 0.0, 0.0, 1.0, 100.0, 50.0],
        "style_runs": [dict(_run(text), start=0, end=len(text))],
        "paragraph_runs": [dict(_pr(text)[0])],
        "calibration": {"size_ratio": 0.9, "first_baseline_dy": 20.0,
                        "anchor": anchor, dx_key: dx,
                        "rerender": {"size_ratio": 1.0,
                                     "first_baseline_dy": 22.0}},
    }

    def anchored_edge(cal, ratio):
        lay = dict(layer, calibration=cal)
        arr = np.full((300, 700, 4), 255, dtype=np.uint8)
        SE.render_layer(arr, lay, ratio)
        xs = np.nonzero((arr < 250).any(axis=2))[1]
        if anchor == "right":
            return int(xs.max())
        if anchor == "center":
            return (int(xs.min()) + int(xs.max())) / 2.0
        return int(xs.min())

    preview = anchored_edge(layer["calibration"], 0.9)
    edited = anchored_edge(SE._calibration_after_edit(layer["calibration"]), 1.0)

    assert edited == pytest.approx(preview, abs=8)
    # No cae al origen del marco (x=100).
    assert abs(edited - 100.0) > dx * 0.5


def test_export_from_manifest_preserves_shape_type_and_box_bounds(tmp_path, monkeypatch):
    import sqlite3
    from autocarta.db.schema import init_db

    db_path = str(tmp_path / "t.sqlite")
    conn = sqlite3.connect(db_path)
    init_db(conn)
    conn.execute("INSERT INTO brands (id, code, name, created_at) VALUES (1, 'B', 'B', '2026-01-01')")
    conn.execute("INSERT INTO variants (id, brand_id, code, name) VALUES (1, 1, 'V', 'V')")
    conn.execute("INSERT INTO templates (id, brand_id, variant_id, name, file_path, created_at) VALUES (1, 1, 1, 'T', 'x.tif', '2026-01-01')")
    conn.commit()
    conn.close()

    captured = {}

    def fake_export_manifest(legacy, out_dir, opts, **kw):
        captured["legacy"] = legacy
        return SE.ExportReport(ok=True, slug="x", out_dir=out_dir, pages=1)

    monkeypatch.setattr(SE, "export_manifest", fake_export_manifest)

    manifest = {
        "manifest_version": 1,
        "slug": "x",
        "template": {"id": 1, "variant_id": 1, "name": "T"},
        "pages": [{
            "name": "Pag 1",
            "background": "p1.tif",
            "price_layers": [
                {
                    "layer_index": 10,
                    "layer_path": "Pag 1 / +$25 HAZ TU CAFE LECHERO",
                    "visible": True,
                    "bbox": {"top": 100, "left": 200, "bottom": 143, "right": 652},
                    "transform": [1.0, 0.0, 0.0, 1.0, 426.0, 140.0],
                    "text": "+$25 HAZ TU CAFE LECHERO\r",
                    "shape_type": 0,
                    "style_runs": [],
                    "paragraph_runs": [],
                },
                {
                    "layer_index": 11,
                    "layer_path": "Pag 1 / Area",
                    "visible": True,
                    "bbox": {"top": 200, "left": 200, "bottom": 400, "right": 500},
                    "transform": [1.0, 0.0, 0.0, 1.0, 200.0, 200.0],
                    "text": "$99\r",
                    "shape_type": 1,
                    "box_bounds": [0.0, 0.0, 320.0, 210.0],
                    "style_runs": [],
                    "paragraph_runs": [],
                },
            ],
        }],
    }
    SE.export_from_manifest(manifest, db_path, str(tmp_path / "out"))
    layers = captured["legacy"]["pages"][0]["layers"]
    assert layers[0]["shape_type"] == 0
    assert layers[0]["box_bounds"] is None
    assert layers[1]["shape_type"] == 1
    assert layers[1]["box_bounds"] == [0.0, 0.0, 320.0, 210.0]
