"""Corredor Fase 1 — Fábrica de QA Visual en Microsoft Edge real (dev-only).

Ejecuta los 5 escenarios visuales críticos sobre copias temporales aisladas de
``01_AUTOCARTA_APP`` y genera ``QA_REPORT.md`` con capturas PNG reales y métricas.

Uso:
    python tools/qa_harness/run_phase1_qa.py
"""
from __future__ import annotations

from datetime import datetime
import json
import os
import sys
import time

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools.qa_harness.bridge_harness import (  # noqa: E402
    BridgeHarnessServer,
    DEFAULT_SOURCE_WS,
    EdgeSession,
    IsolatedWorkspace,
)
from tools.qa_harness.oracles import (  # noqa: E402
    oracle_delete_and_discard_persistence,
    oracle_dom_layout_and_console,
    oracle_export_300dpi_parity,
    oracle_fonts_sections_and_brand_dedupe,
    oracle_preview_fast_path_parity,
)


def _open_puebla_project_in_ui(page) -> None:
    """Abre el proyecto Puebla desde la pantalla de inicio o selector de marca."""
    page.evaluate(
        """() => {
            const card = document.querySelector('[data-brand-code="PUEBLA"]')
              || Array.from(document.querySelectorAll('.home-recent-card, .recent-card, button'))
                 .find((el) => /puebla/i.test(el.textContent || ''));
            if (card) card.click();
        }"""
    )
    page.wait_for_timeout(900)


def run_phase1(source_ws: str = DEFAULT_SOURCE_WS) -> dict:
    started = time.perf_counter()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = os.path.join(REPO_ROOT, "out", "qa_harness", f"phase1_{stamp}")
    os.makedirs(out_dir, exist_ok=True)

    results: list[dict] = []
    screenshots: list[tuple[str, str]] = []

    # ------------------------------------------------------------------ #
    # Escenario 1 + 2: UI real en Edge (Home + Comidas Pag 3 + Modal     #
    # Exportar con "Ajustes adicionales" abierto en 1366x768 y 1280x720) #
    # ------------------------------------------------------------------ #
    slugs = ["cartas_comidas_2027_mvc_1_5", "carta_bebidas_mvc_2027_trabajo"]
    with IsolatedWorkspace(source_ws, compiled_slugs=slugs, worker_name="p1_ui") as ws_dir:
        with BridgeHarnessServer(ws_dir) as srv:
            # 1a) Resolución estándar laptop (1366x768)
            with EdgeSession(srv.url, width=1366, height=768) as edge:
                edge.wait_for_bootstrap()
                s_home = edge.screenshot(os.path.join(out_dir, "01_home_1366x768.png"))
                screenshots.append(("Inicio (1366×768)", s_home))
                results.append(oracle_dom_layout_and_console(edge, label="home_1366x768"))

                # Abrir Puebla -> vista principal
                _open_puebla_project_in_ui(edge.page)
                edge.page.wait_for_timeout(700)
                s_main = edge.screenshot(os.path.join(out_dir, "02_editor_puebla.png"))
                screenshots.append(("Editor Puebla (1366×768)", s_main))
                results.append(oracle_dom_layout_and_console(edge, label="editor_1366x768"))

                # Abrir modal Exportar y expandir "Ajustes adicionales"
                edge.page.evaluate(
                    """() => {
                        const btn = document.getElementById('btnOpenExport')
                          || document.querySelector('[data-action="open-export"]');
                        if (btn) btn.click();
                        else {
                          const m = document.getElementById('exportModal');
                          if (m) m.hidden = false;
                        }
                    }"""
                )
                edge.page.wait_for_timeout(500)
                edge.page.evaluate(
                    """() => {
                        const det = document.getElementById('exportAdvanced');
                        if (det) { det.open = true; det.scrollIntoView({block: 'center'}); }
                    }"""
                )
                edge.page.wait_for_timeout(250)
                s_exp = edge.screenshot(os.path.join(out_dir, "03_export_modal_1366x768.png"))
                screenshots.append(("Modal Exportar + Ajustes adicionales (1366×768)", s_exp))
                results.append(oracle_dom_layout_and_console(edge, label="export_modal_1366x768"))

            # 1b) Resolución compacta (1280x720) — donde antes se aplastaba el acordeón
            with EdgeSession(srv.url, width=1280, height=720) as edge_sm:
                edge_sm.wait_for_bootstrap()
                _open_puebla_project_in_ui(edge_sm.page)
                edge_sm.page.wait_for_timeout(500)
                edge_sm.page.evaluate(
                    """() => {
                        const m = document.getElementById('exportModal');
                        if (m) m.hidden = false;
                        const det = document.getElementById('exportAdvanced');
                        if (det) { det.open = true; det.scrollIntoView({block: 'center'}); }
                    }"""
                )
                edge_sm.page.wait_for_timeout(250)
                s_exp_sm = edge_sm.screenshot(os.path.join(out_dir, "04_export_modal_1280x720.png"))
                screenshots.append(("Modal Exportar compacto (1280×720)", s_exp_sm))
                results.append(oracle_dom_layout_and_console(edge_sm, label="export_modal_1280x720"))

            # Escenario 2: Paridad exacta fast_path en Pag 3 Comidas (2 ediciones seguidas)
            mpath = os.path.join(ws_dir, "compiled", "cartas_comidas_2027_mvc_1_5", "manifest.json")
            db_tmp = os.path.join(ws_dir, "data", "autocarta.sqlite")
            r_fp = oracle_preview_fast_path_parity(
                srv.bridge, mpath, db_tmp, 4, "pag3",
                edits=[(540, "100"), (538, "250")],
            )
            if "preview_fast_rgb" in r_fp:
                from PIL import Image
                p3_img = os.path.join(out_dir, "05_pag3_after_2_edits.png")
                Image.fromarray(r_fp.pop("preview_fast_rgb")).save(p3_img)
                screenshots.append(("Pág. 3 Comidas tras 2 ediciones (fast_path)", p3_img))
            results.append(r_fp)

            # Escenario 3: Fuentes variables (fvar), Pag 13 Bebidas y colisión de prefijos
            results.append(oracle_fonts_sections_and_brand_dedupe(srv.bridge, ws_dir))

            # Escenario 4: Exportación 300 DPI Pag 1 Comidas (con ligas guardadas)
            crop_p1 = os.path.join(out_dir, "06_pag1_export_300dpi_crop.png")
            bg_p1 = os.path.join(ws_dir, "compiled", "cartas_comidas_2027_mvc_1_5", "pag1_bg_cmyk.tif")
            results.append(
                oracle_export_300dpi_parity(
                    srv.bridge, ws_dir, 18, "General", "pag1",
                    # x=1990..2176 es la columna de precios en Comidas Pag 1;
                    # incluirla aquí enmascaraba ediciones legítimas de precio
                    # (price_dx_offset=+4) como "corrupción" de platillos.
                    # La sombra del precio (spread 30 + sigma 22.8) llega hasta
                    # x~1888, así que el corte va en 1870 para no contarla como
                    # plato/foto (regla 7: fuera de capa editada + shadow_margin).
                    dish_region_max_x=1870,
                    compiled_bg_path=bg_p1,
                    crop_out_path=crop_p1,
                )
            )
            if os.path.isfile(crop_p1):
                screenshots.append(("Pág. 1 Comidas export 300 DPI (con ligas)", crop_p1))

    # ------------------------------------------------------------------ #
    # Escenario 5: Borrado permanente de proyecto aunque descarte cierre #
    # ------------------------------------------------------------------ #
    with IsolatedWorkspace(source_ws, compiled_slugs=[], worker_name="p1_del") as ws_del:
        results.append(oracle_delete_and_discard_persistence(ws_del, "PUEBLA"))

    elapsed = round(time.perf_counter() - started, 2)
    passed = sum(1 for r in results if r["ok"])
    failed = len(results) - passed

    # Escribir reporte Markdown con capturas
    report_path = os.path.join(out_dir, "QA_REPORT.md")
    lines = [
        f"# Reporte QA Visual — AutoCarta (Fase 1) · {stamp}",
        "",
        f"- **Resultado:** `{passed} passed, {failed} failed` en **{elapsed} s**",
        f"- **Motor visual:** Microsoft Edge headless (Playwright, dev-only)",
        f"- **Workspace fuente (solo lectura):** `{source_ws}`",
        "",
        "## Resultados por oráculo",
        "",
        "| Oráculo | Estado | Resumen |",
        "|---|---|---|",
    ]
    for r in results:
        st = "OK" if r["ok"] else "FALLA"
        lines.append(f"| `{r['name']}` | **{st}** | {r['summary']} |")
    if failed:
        lines += ["", "## Detalle de fallas", ""]
        for r in results:
            if not r["ok"]:
                lines.append(f"### `{r['name']}`")
                for f in r["failures"]:
                    lines.append(f"- {f}")
    lines += ["", "## Capturas generadas", ""]
    for title, spath in screenshots:
        lines.append(f"- **{title}:** `{spath}`")
    lines.append("")
    with open(report_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))

    summary = {
        "ok": failed == 0,
        "passed": passed,
        "failed": failed,
        "elapsed_s": elapsed,
        "out_dir": out_dir,
        "report": report_path,
        "screenshots": [{"title": t, "path": p} for t, p in screenshots],
        "results": results,
    }
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    return summary


if __name__ == "__main__":
    res = run_phase1()
    print(f"QA PHASE 1: {res['passed']} passed, {res['failed']} failed in {res['elapsed_s']}s")
    print("REPORT:", res["report"])
    for r in res["results"]:
        tag = "OK" if r["ok"] else "FAIL"
        print(f"  [{tag}] {r['name']}: {r['summary']}")
        for fail in r["failures"]:
            print(f"       -> {fail}")
    raise SystemExit(0 if res["ok"] else 1)
