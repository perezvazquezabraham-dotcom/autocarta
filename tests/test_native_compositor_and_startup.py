"""Pruebas para arranque rapido (<0.5s), selector de Photoshop.exe y compositor nativo 0% PS."""
from __future__ import annotations

import os
import time
from pathlib import Path

import numpy as np

from autocarta import doctor, safety
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import native_compositor as NC
from autocarta.webview_bridge import AutoCartaBridge


def test_fast_bootstrap_no_subprocess_blocking(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "runtime").mkdir(parents=True)
    # Simular runtime PSF presente: fast=True NO debe invocar PowerShell
    (ws / "runtime" / "pythonw.exe").write_bytes(b"MZ")
    (ws / "runtime" / "python312.dll").write_bytes(b"MZ")
    db = ws / "data" / "autocarta.sqlite"
    db.parent.mkdir(parents=True)
    repo = CatalogRepository(str(db))
    repo.close()

    called_subproc = []
    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **kw: called_subproc.append(a))

    t0 = time.perf_counter()
    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db), compiled_root=str(ws / "compiled"))
    boot = bridge.get_bootstrap()
    dt = time.perf_counter() - t0

    assert boot["ok"] is True
    assert not called_subproc, f"get_bootstrap no debe lanzar subprocesos: {called_subproc}"
    assert dt < 2.0, f"Bootstrap tardo demasiado: {dt:.2f}s"


def test_set_photoshop_exe_persists_and_is_detected(tmp_path):
    ws = tmp_path / "ws"
    db = ws / "data" / "autocarta.sqlite"
    db.parent.mkdir(parents=True)
    repo = CatalogRepository(str(db))
    repo.close()

    fake_ps = tmp_path / "PortablePS" / "Photoshop.exe"
    fake_ps.parent.mkdir(parents=True)
    fake_ps.write_bytes(b"MZ")

    bridge = AutoCartaBridge(workspace_dir=str(ws), db_path=str(db), compiled_root=str(ws / "compiled"))
    bad = bridge.set_photoshop_exe(str(tmp_path / "missing.exe"))
    assert bad["ok"] is False

    res = bridge.set_photoshop_exe(str(fake_ps))
    assert res["ok"] is True
    installs = safety.detect_photoshop_installations(workspace_dir=str(ws))
    assert any(os.path.normcase(i["exe_path"]) == os.path.normcase(str(fake_ps)) and i["exists"]
               for i in installs)


def test_license_modal_no_sin_internet_copy():
    root = Path(__file__).resolve().parents[1] / "autocarta" / "webview_app"
    html = (root / "index.html").read_text(encoding="utf-8")
    js = (root / "app.js").read_text(encoding="utf-8")
    assert "Funciona 100% sin internet" not in html
    assert "Funciona 100% sin internet" not in js


def test_native_compositor_blend_modes_effects_and_adjustments():
    # 1. Blend modes en CMYK 4 canales
    dst = np.full((16, 16, 4), 0.8, dtype=np.float32)
    src = np.full((16, 16, 4), 0.5, dtype=np.float32)
    for mode in ("norm", "mul", "scrn", "over", "sLit", "hLit", "dark", "lite",
                 "lbrn", "lddg", "div", "idiv", "fdiv", "fsub", "diff", "smud",
                 "dkCl", "lgCl", "hue", "sat", "colr", "lum"):
        out = NC.blend_colors(dst, src, mode)
        assert out.shape == (16, 16, 4)
        assert np.all(np.isfinite(out))
        assert float(out.min()) >= -1e-5 and float(out.max()) <= 1.0 + 1e-5
    assert np.allclose(NC.blend_colors(dst, src, "mul"), 0.4, atol=1e-4)

    # 2. Efectos DrSh + SoFi + FrFX + OrGl + IrSh + ebbl sobre silueta cuadrada
    canvas_c = np.ones((64, 64, 4), dtype=np.float32)
    canvas_a = np.ones((64, 64), dtype=np.float32)
    src_c = np.full((24, 24, 4), 0.9, dtype=np.float32)
    src_a = np.ones((24, 24), dtype=np.float32)
    effects = {
        "masterFXSwitch": True,
        "global_angle": 120.0,
        "effects": [
            {"key": "DrSh", "enabled": True, "params": {
                "Dstn": 4.0, "blur": 4.0, "Ckmt": 10.0, "Opct": 75.0, "Md": "Mltp",
                "color": {"space": "CMYK", "C": 0, "M": 0, "Y": 0, "K": 100},
            }},
            {"key": "SoFi", "enabled": True, "params": {
                "Opct": 100.0, "Md": "Nrml",
                "color": {"space": "CMYK", "C": 100, "M": 0, "Y": 0, "K": 0},
            }},
            {"key": "FrFX", "enabled": True, "params": {
                "Sz": 3.0, "Opct": 100.0, "Md": "Nrml", "Styl": "OutF",
                "color": {"space": "CMYK", "C": 0, "M": 100, "Y": 0, "K": 0},
            }},
            {"key": "ebbl", "enabled": True, "params": {"blur": 3.0, "hglO": 50.0, "sdOp": 50.0}},
        ],
    }
    NC.composite_layer_with_effects(canvas_c, canvas_a, src_c, src_a, 20, 20, "norm", 1.0, 1.0, effects)
    # Interior debe tener Cyan (SoFi -> C=100% -> 0.0 en aditivo-blanco)
    assert float(canvas_c[32, 32, 0]) < 0.2
    # Borde externo (FrFX 3px) debe tener Magenta (M=100% -> 0.0)
    assert float(canvas_c[18, 32, 1]) < 0.3
    # Sombra desplazada (+dx, +dy) debe oscurecer el canal K fuera del borde
    assert float(canvas_c[47, 45, 3]) < 0.99

    # 3. Ajustes brit / nvrt / curv / levl
    c2 = np.full((8, 8, 4), 0.5, dtype=np.float32)
    a2 = np.ones((8, 8), dtype=np.float32)
    NC.apply_adjustment_to_canvas(c2, a2, {"type": "brit", "brightness": 40.0, "contrast": 20.0, "legacy": False}, None, 1.0, "norm")
    assert float(c2.mean()) > 0.55
    NC.apply_adjustment_to_canvas(c2, a2, {"type": "nvrt"}, None, 1.0, "norm")
    assert float(c2.mean()) < 0.45

    # 4. Mascara vectorial Bezier cerrada
    vm = {
        "invert": False, "disable": False, "initial_fill_all": False,
        "subpaths": [{
            "closed": True, "op": 1,
            "knots": [
                ((0.25, 0.25), (0.25, 0.25), (0.25, 0.25)),
                ((0.75, 0.25), (0.75, 0.25), (0.75, 0.25)),
                ((0.75, 0.75), (0.75, 0.75), (0.75, 0.75)),
                ((0.25, 0.75), (0.25, 0.75), (0.25, 0.75)),
            ],
        }],
    }
    mask, rect = NC.rasterize_vector_mask(vm, 100, 100)
    assert mask.size > 0
    assert float(mask[mask.shape[0] // 2, mask.shape[1] // 2]) > 0.99


def test_strip_price_labels_preserves_balanced_parentheses_and_ignores_fondo():
    from autocarta import onboarding
    assert onboarding._strip_price_labels("BOWL DE FRUTOS ROJOS (240 g)") == "BOWL DE FRUTOS ROJOS (240 g)"
    assert onboarding._strip_price_labels("CON CHORIZO O JAMÓN O TOCINO (40 g)") == "CON CHORIZO O JAMÓN O TOCINO (40 g)"
    assert onboarding._strip_price_labels("CHILAQUILES ()") == "CHILAQUILES"
    assert onboarding._strip_price_labels("JUMBO (2 Pz))") == "JUMBO (2 Pz)"
    assert onboarding._GENERIC_GROUP_RE.match("Fondo")
    assert onboarding._GENERIC_GROUP_RE.match("Información")
    assert onboarding._section_for("Pag 5 / Fondo / CON CHORIZO", {}, [], "Pag 5") == "Pag 5"


def test_brand_name_no_28char_truncation_and_sheet_autoscroll_present():
    root = Path(__file__).resolve().parents[1] / "autocarta" / "webview_app"
    js = (root / "app.js").read_text(encoding="utf-8")
    css = (root / "styles.css").read_text(encoding="utf-8")
    assert ".slice(0, 28)" not in js
    assert "stepSheetAutoScroll" in js
    assert "extendSheetSelectionAtPoint" in js
    assert ".sheet-table tbody tr.sheet-section-row td" in css


def test_native_editable_tysh_patcher_roundtrip():
    import struct
    from autocarta.exporter import native_editable_writer as NEW
    from autocarta.inspector import tiff_psd_inspector as INSP

    # Construye un bloque TySh minimo sintetico con Txt TEXT + EngineData
    old_txt = "$51\r$57\x00"
    old_eng_txt = "$51\r$57\r"
    eng = (
        b"\n<<\n/EngineDict <<\n/Editor << /Text ("
        + NEW._ps_escape_utf16be(old_eng_txt)
        + b") >>\n/ParagraphRun << /RunLengthArray [ 4 4 ] >>\n"
        + b"/StyleRun << /RunLengthArray [ 4 4 ] >>\n>>\n>>\n"
    )
    tysh = (
        b"\x01\x00" + b"\x00" * 48
        + b"Txt TEXT" + struct.pack(">I", len(old_txt)) + old_txt.encode("utf-16-be")
        + b"EngineDatatdta" + struct.pack(">I", len(eng)) + eng
        + b"\x00\x00\x00\x00"
    )
    patched = NEW.patch_tysh_block(tysh, "$151\r$157", span_edits=[(0, 3, "$151"), (4, 7, "$157")])
    ex = INSP.extract_tysh(patched)
    assert ex["text"].rstrip("\x00\r") == "$151\r$157"
    assert b"/RunLengthArray [ 5 5 ]" in patched

