"""B4/B5/B8: avisos de fuentes de texto, Revisor omitido en 0-PSD y RAM acotada."""
from __future__ import annotations

import json
import os
from collections import OrderedDict

import numpy as np
import pytest
from PIL import Image

from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.inspector import fonts_check
from autocarta.webview_bridge import AutoCartaBridge

WIDTH, HEIGHT = 80, 100


def _cmyk_tif(path):
    icc, _ = IP.load_icc_bytes("fogra39")
    arr = np.full((HEIGHT, WIDTH, 4), 10, dtype=np.uint8)
    Image.fromarray(arr, "CMYK").save(str(path), format="TIFF",
                                      dpi=(300, 300), icc_profile=icc)
    return str(path)


def _project(tmp_path, price_font: str | None = None, fonts_used: dict | None = None):
    ws = tmp_path / "ws"
    comp = ws / "compiled" / "carta_test"
    comp.mkdir(parents=True)
    db = str(ws / "data" / "autocarta.sqlite")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    bg = _cmyk_tif(comp / "pag_1.tif")

    repo = CatalogRepository(db)
    try:
        brand_id = repo.ensure_brand("TEST", "Test Brand")
        variant_id = repo.ensure_variant(brand_id, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path, "
            "metadata_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (brand_id, variant_id, "comidas", "Carta Test", bg, "{}",
             "2026-11-22T00:00:00Z"),
        )
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()

    price_layers = []
    if price_font:
        price_layers = [{
            "layer_index": 10,
            "layer_path": "Pag 1/Precio",
            "text": "$110",
            "visible": True,
            "style_runs": [{"start": 0, "end": 4, "font_name": price_font,
                            "font_size": 18.0, "leading": 22.0}],
        }]
    manifest = {
        "slug": "carta_test",
        "dpi": 300.0,
        "template": {"id": tid, "name": "Carta Test", "variant_id": variant_id},
        "pages": [{
            "name": "Pag 1", "slug": "pag_1", "background": "pag_1.tif",
            "width": WIDTH, "height": HEIGHT, "dpi": 300.0,
            "price_layers": price_layers,
        }],
    }
    if fonts_used is not None:
        manifest["fonts_used"] = fonts_used
    (comp / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    bridge = AutoCartaBridge(
        workspace_dir=str(ws), db_path=db,
        compiled_root=str(ws / "compiled"), exports_root=str(ws / "exports"),
    )
    return bridge, tid


def _installed_price_font() -> str:
    ps_names = fonts_check.scan_installed_fonts().get("postscript_names") or set()
    if not ps_names:
        pytest.skip("se requiere al menos una fuente instalada")
    return "ArialMT" if "ArialMT" in ps_names else sorted(ps_names)[0]


# --------------------------------------------------------------------------- #
# B4: fuentes de títulos/descripciones avisan pero no bloquean
# --------------------------------------------------------------------------- #
def test_title_missing_font_warns_without_blocking(tmp_path):
    price_font = _installed_price_font()
    title_font = "AutoCartaTituloInexistenteNexaLight"
    bridge, tid = _project(tmp_path, price_font=price_font,
                           fonts_used={price_font: 3, title_font: 1})

    pf = bridge.get_export_preflight([tid], "General")
    assert pf["ok"] is True, pf
    assert pf["missing_fonts"] == []
    assert pf["blocked"] is False and pf["can_export"] is True
    assert pf["blocking_errors"] == []
    assert pf["title_missing_fonts"] == [title_font]
    assert any("no precio" in w and title_font in w for w in pf["warnings"])

    repo = bridge._repo()
    try:
        row = bridge._template_row(repo, tid)
        # El contrato de precios sigue intacto: nada faltante, nada bloqueado.
        assert bridge._collect_missing_fonts([row]) == []
        assert bridge._collect_missing_text_fonts([row]) == [title_font]
    finally:
        repo.close()


def test_price_font_missing_still_blocks_even_with_title_fonts(tmp_path):
    price_font = _installed_price_font()
    title_font = "AutoCartaTituloInexistenteSawer"
    bridge, tid = _project(
        tmp_path, price_font="AutoCartaPrecioInexistente-Heavy",
        fonts_used={price_font: 2, title_font: 1})

    pf = bridge.get_export_preflight([tid], "General")
    assert pf["blocked"] is True and pf["can_export"] is False
    assert "AutoCartaPrecioInexistente-Heavy" in pf["missing_fonts"]
    # La fuente de título no se repite en la lista de precios ni en el bloqueo.
    assert title_font not in pf["missing_fonts"]
    assert all(title_font not in e for e in pf["blocking_errors"])
    assert title_font in pf["title_missing_fonts"]


# --------------------------------------------------------------------------- #
# B5: correcciones/bajas aprobadas del Revisor se avisan si no se aplican
# --------------------------------------------------------------------------- #
def _fmt(**extra):
    data = {"jpg": True, "pdf_cmyk": False, "highlight_changes": False}
    data.update(extra)
    return data


def _revisor_warnings(res):
    return [w for w in (res.get("warnings") or []) if "Revisor" in w]


def test_reviewer_fixes_skipped_warn_on_0psd_export(tmp_path):
    bridge, tid = _project(tmp_path)
    fixes = [{"template_id": tid, "layer_index": 10, "start": 0, "end": 3,
              "old": "$11", "new": "$12"}]
    removals = [{"template_id": tid, "product_id": 7}]

    res = bridge.export_formats(
        [tid], "General",
        formats=_fmt(text_fixes=fixes, dish_removals=removals),
        output_dir=str(tmp_path / "con_fixes"))
    assert res["ok"] is True, res
    assert res["text_fixes_applied"] == []
    assert res["dish_removals_applied"] == 0
    avisos = _revisor_warnings(res)
    assert avisos, res["warnings"]
    assert "0-PSD" in avisos[0]
    assert "1 corrección(es) de texto" in avisos[0]
    assert "1 baja(s) de platillo" in avisos[0]


def test_reviewer_fixes_warning_only_for_exported_templates(tmp_path):
    bridge, tid = _project(tmp_path)

    sin_fixes = bridge.export_formats(
        [tid], "General", formats=_fmt(),
        output_dir=str(tmp_path / "sin_fixes"))
    assert sin_fixes["ok"] is True, sin_fixes
    assert _revisor_warnings(sin_fixes) == []

    ajeno = [{"template_id": tid + 999, "layer_index": 1,
              "start": 0, "end": 2, "old": "$1", "new": "$2"}]
    res = bridge.export_formats(
        [tid], "General", formats=_fmt(text_fixes=ajeno),
        output_dir=str(tmp_path / "ajeno"))
    assert res["ok"] is True, res
    assert _revisor_warnings(res) == []


# --------------------------------------------------------------------------- #
# B8: caché LRU acotada y máximo 2 hilos con maestros pesados
# --------------------------------------------------------------------------- #
def _ws_bridge(ws):
    return AutoCartaBridge(workspace_dir=str(ws),
                           db_path=str(ws / "data" / "autocarta.sqlite"))


def _tiny_rows(tmp_path, count, prefix="maestro", payload=b"II*\x00"):
    rows, keys = [], []
    for i in range(count):
        path = tmp_path / ("%s_%02d.tif" % (prefix, i))
        path.write_bytes(payload)
        rows.append({"id": i + 1, "file_path": str(path)})
        keys.append((os.path.abspath(str(path)), os.path.getmtime(str(path))))
    return rows, keys


def test_audit_cache_is_lru_bounded_to_24(tmp_path, monkeypatch):
    from autocarta.inspector import tiff_psd_inspector

    assert AutoCartaBridge._AUDIT_CACHE_MAX == 24
    monkeypatch.setattr(tiff_psd_inspector, "inspect_file",
                        lambda path, include_linked=False: {"file": path})
    bridge = _ws_bridge(tmp_path / "ws")
    rows, keys = _tiny_rows(tmp_path, 26)

    found = bridge._inspect_audit_templates(rows)
    cache = bridge._audit_inspect_cache
    assert isinstance(cache, OrderedDict)
    assert len(cache) == 24
    assert keys[0] not in cache and keys[1] not in cache
    assert keys[-1] in cache
    # Aunque se desalojaron de la caché, todas las cartas se inspeccionaron.
    assert len(found) == 26

    tocado = next(iter(cache))
    bridge._audit_cache_get(tocado)
    assert next(reversed(cache)) == tocado


def test_audit_pool_caps_two_workers_for_big_masters(tmp_path, monkeypatch):
    import concurrent.futures as cf

    from autocarta.inspector import tiff_psd_inspector

    assert AutoCartaBridge._AUDIT_BIG_MASTER_BYTES == 100 * 1024 * 1024
    monkeypatch.setattr(tiff_psd_inspector, "inspect_file",
                        lambda path, include_linked=False: {"file": path})
    # Bajar el umbral evita escribir 100 MB reales; el corte >umbral es el mismo.
    monkeypatch.setattr(AutoCartaBridge, "_AUDIT_BIG_MASTER_BYTES", 3)

    usados = []
    real_pool = cf.ThreadPoolExecutor

    class _RecordingPool(real_pool):
        def __init__(self, max_workers=None, *args, **kwargs):
            usados.append(max_workers)
            super().__init__(max_workers=max_workers, *args, **kwargs)

    monkeypatch.setattr(cf, "ThreadPoolExecutor", _RecordingPool)

    bridge = _ws_bridge(tmp_path / "ws_grande")
    rows, _keys = _tiny_rows(tmp_path, 4, prefix="chico", payload=b"II")
    gigante = tmp_path / "maestro_gigante.psb"
    gigante.write_bytes(b"8BPS")
    rows.append({"id": 99, "file_path": str(gigante)})
    bridge._inspect_audit_templates(rows)
    assert usados == [2]

    chicos, _keys2 = _tiny_rows(tmp_path, 3, prefix="otro", payload=b"II")
    _ws_bridge(tmp_path / "ws_chico")._inspect_audit_templates(chicos)
    assert usados[-1] == 3
