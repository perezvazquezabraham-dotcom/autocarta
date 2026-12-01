"""Squad A — Edición en vivo y Vista Previa (Fábrica de QA Visual, Fase 2).

Cuatro workers aislados, cada uno sobre su propia copia temporal de
``01_AUTOCARTA_APP``. Descubre plantillas/páginas desde la BD de la copia,
nunca desde la original. Dev-only: no toca ``01_AUTOCARTA_APP`` ni ``02_CARTAS``.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from decimal import Decimal

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tools.qa_harness.bridge_harness import (  # noqa: E402
    BridgeHarnessServer,
    IsolatedWorkspace,
)
from tools.qa_harness.oracles import oracle_preview_fast_path_parity  # noqa: E402

SQUAD_ID = "A"
SQUAD_NAME = "Edición en vivo y Vista Previa"
_BRAND_CODE = "PUEBLA"
_VARIANT_CODE = "General"


class OracleResult(dict):
    """Resultado estándar de oráculo (dict) con nombre prefijado por worker."""

    def __init__(self, prefix: str, suffix: str, ok: bool, summary: str,
                 failures: list[str] | None = None, metrics: dict | None = None):
        super().__init__(
            name=f"{prefix}_{suffix}", ok=bool(ok), summary=summary,
            failures=failures or [], metrics=metrics or {},
        )


def _db_path(ws_dir: str) -> str:
    return os.path.join(ws_dir, "data", "autocarta.sqlite")


def _connect(ws_dir: str) -> sqlite3.Connection:
    conn = sqlite3.connect(_db_path(ws_dir))
    conn.row_factory = sqlite3.Row
    return conn


def _templates(ws_dir: str) -> list[dict]:
    """Plantillas PUEBLA con manifest compilado presente en la copia aislada."""
    found = []
    conn = _connect(ws_dir)
    try:
        rows = conn.execute(
            "SELECT t.id, t.variant_id, t.menu_type, t.metadata_json FROM templates t"
            " JOIN brands b ON b.id=t.brand_id WHERE b.code=? ORDER BY t.id",
            (_BRAND_CODE,),
        ).fetchall()
    finally:
        conn.close()
    for row in rows:
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except (TypeError, ValueError):
            continue
        rel = meta.get("compiled_manifest")
        if not rel:
            continue
        path = os.path.join(ws_dir, "compiled", rel)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                manifest = json.load(fh)
        except (OSError, ValueError):
            continue
        found.append({
            "template_id": int(row["id"]),
            "variant_id": int(row["variant_id"]),
            "menu": row["menu_type"],
            "manifest_path": path,
            "manifest": manifest,
        })
    return found


def _sheet_price_ids(srv: BridgeHarnessServer, tpl: dict, page: dict) -> list[int]:
    """IDs de precio reales de una página, vía la hoja (misma BD aislada).

    Los ``product_id`` del manifest pueden estar desactualizados tras una
    reimportación; la hoja es la fuente viva de ``product_price_id``.
    """
    sheet = srv.bridge.list_sheet_rows(_BRAND_CODE, _VARIANT_CODE, tpl["menu"])
    slug = str(page.get("slug") or "")
    name = str(page.get("name") or "")
    return [int(r["product_price_id"]) for r in (sheet.get("rows") or [])
            if (slug and r.get("page_slug") == slug)
            or (name and r.get("page_name") == name)]


def _multi_price_pages(tpl: dict) -> list[dict]:
    """Páginas con al menos una capa de precios con 2+ slots."""
    pages = []
    for page in tpl["manifest"].get("pages") or []:
        layers = page.get("price_layers") or []
        if any(len(layer.get("slots") or []) >= 2 for layer in layers):
            pages.append(page)
    return pages


def _page_label(page: dict) -> str:
    return str(page.get("slug") or page.get("name") or "pag").replace(" ", "_")


def _save_rgb(rgb, path: str) -> None:
    from PIL import Image

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    Image.fromarray(rgb).save(path)


def _db_prices(ws_dir: str, ids: list[int]) -> dict[int, Decimal]:
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    conn = _connect(ws_dir)
    try:
        return {
            int(r["id"]): Decimal(str(r["final_price"]))
            for r in conn.execute(
                "SELECT id, final_price FROM product_prices WHERE id IN (%s)" % marks, ids)
        }
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# A1 — Paridad fast_path en múltiples páginas multiprecio reales               #
# --------------------------------------------------------------------------- #
def a1_fast_path_multiprecio(app_dir: str, out_dir: str) -> OracleResult:
    prefix = "A1"
    failures: list[str] = []
    metrics: dict = {"pages": [], "diff_px_total": 0, "edits_per_page": 3}
    artifacts: list[str] = []

    with IsolatedWorkspace(app_dir, worker_name="A1_fast_path") as ws:
        with BridgeHarnessServer(ws) as srv:
            targets: list[tuple[dict, dict, list[int]]] = []
            menus_seen: set[str] = set()
            for tpl in _templates(ws):
                limit = 3 if tpl["menu"] == "comidas" else 2
                taken = 0
                for page in _multi_price_pages(tpl):
                    if taken >= limit:
                        break
                    ids = _sheet_price_ids(srv, tpl, page)
                    if len(ids) >= 3:
                        targets.append((tpl, page, ids[:3]))
                        taken += 1
                menus_seen.add(tpl["menu"])
                if len(targets) >= 6 and "bebidas" in menus_seen:
                    break  # Cubre Comidas + Bebidas (y Desayunos si aparece antes)

            if not targets:
                return OracleResult(prefix, "fast_path_multiprecio", False,
                                    "No se descubrió ninguna página multiprecio",
                                    ["0 páginas multiprecio en la BD aislada"], metrics)

            for tpl, page, ids in targets:
                key = "%s_%s" % (tpl["template_id"], _page_label(page))
                edits = [(ids[0], "100"), (ids[1], "250"), (ids[2], "199")]
                try:
                    res = oracle_preview_fast_path_parity(
                        srv.bridge, tpl["manifest_path"], _db_path(ws),
                        tpl["variant_id"], _page_label(page), edits,
                    )
                except Exception as exc:
                    failures.append("%s: excepción %r" % (key, exc))
                    metrics["pages"].append({"page": key, "ok": False, "error": repr(exc)})
                    continue

                diff_px = int((res.get("metrics") or {}).get("diff_px") or 0)
                metrics["diff_px_total"] += diff_px
                metrics["pages"].append({
                    "page": key, "ok": res.get("ok"),
                    "diff_px": diff_px,
                    "fast_render_ms": (res.get("metrics") or {}).get("fast_render_ms"),
                })
                fast = res.pop("preview_fast_rgb", None)
                if fast is not None:
                    png = os.path.join(out_dir, "A1_%s_preview.png" % key)
                    try:
                        _save_rgb(fast, png)
                        artifacts.append(png)
                    except Exception as exc:
                        failures.append("%s: no se pudo guardar preview: %r" % (key, exc))
                for fail in res.get("failures") or []:
                    failures.append("%s: %s" % (key, fail))
                if diff_px > 0:
                    try:
                        from autocarta import preview_engine as PE
                        from tools.qa_harness.oracles import _decode_data_uri
                        import numpy as np

                        PE._CACHE = PE.PreviewCache()
                        full = PE.render_page_preview(
                            manifest_path=tpl["manifest_path"], db_path=_db_path(ws),
                            variant_id=tpl["variant_id"], page_slug=_page_label(page),
                            icc_profile="Coated FOGRA39", highlight_changes=False,
                            prewarm=False,
                        )
                        d = np.abs(fast.astype(np.int16) - _decode_data_uri(
                            full["image_data_uri"]).astype(np.int16)).max(axis=2)
                        mask = (d > 2).astype(np.uint8) * 255
                        dpng = os.path.join(out_dir, "A1_%s_diff.png" % key)
                        _save_rgb(np.stack([mask, mask, mask], axis=2), dpng)
                        artifacts.append(dpng)
                    except Exception as exc:
                        failures.append("%s: no se pudo guardar diff: %r" % (key, exc))

    metrics["artifacts"] = artifacts
    ok = not failures
    summary = (
        "%d páginas multiprecio, 0 px de diferencia en %d ediciones"
        % (len(metrics["pages"]), len(metrics["pages"]) * 3)
        if ok else "%d anomalía(s) en %d páginas" % (len(failures), len(metrics["pages"]))
    )
    return OracleResult(prefix, "fast_path_multiprecio", ok, summary, failures, metrics)


# --------------------------------------------------------------------------- #
# A2 — Ajustes porcentuales y reglas de redondeo                               #
# --------------------------------------------------------------------------- #
def a2_percent_and_rounding(app_dir: str, out_dir: str) -> OracleResult:
    prefix = "A2"
    failures: list[str] = []
    cases: list[dict] = []
    metrics: dict = {"cases": cases, "render_ok": False}

    with IsolatedWorkspace(app_dir, worker_name="A2_rounding") as ws:
        with BridgeHarnessServer(ws) as srv:
            tpls = _templates(ws)
            comidas = next((t for t in tpls if t["menu"] == "comidas"), None)
            if comidas is None:
                return OracleResult(prefix, "percent_and_rounding", False,
                                    "Sin plantilla de comidas",
                                    ["0 plantillas de comidas en la BD aislada"], metrics)
            page = _multi_price_pages(comidas)[0]
            ids = _sheet_price_ids(srv, comidas, page)[:3]
            if len(ids) < 3:
                return OracleResult(prefix, "percent_and_rounding", False,
                                    "Sin 3 precios editables",
                                    ["Menos de 3 product_price_id en %s" % _page_label(page)],
                                    metrics)

            def check(label: str, expected: dict[int, Decimal], res: dict) -> None:
                if not res.get("ok"):
                    failures.append("%s: %s" % (label, res.get("error")))
                    return
                actual = _db_prices(ws, list(expected))
                bad = {k: (str(v), str(actual.get(k))) for k, v in expected.items()
                       if k not in actual or actual[k] != v}
                cases.append({"case": label, "expected": {k: str(v) for k, v in expected.items()},
                              "actual": {k: str(v) for k, v in actual.items()},
                              "ok": not bad})
                if bad:
                    failures.append("%s: BD no coincide %s" % (label, bad))

            from autocarta.pricing.rounding import round_price

            # 1) Ajuste masivo porcentual real, persistido (dry_run=False).
            # El reporte del repo dice exactamente cuánto quedó cada precio:
            # comparar contra él evita reimplementar su aritmética.
            res = srv.bridge.bulk_adjust(
                _BRAND_CODE, _VARIANT_CODE, comidas["menu"], "percent",
                "10%", rule="psychological_mvc", dry_run=False,
            )
            changes = res.get("changes") or []
            if not changes:
                failures.append("bulk_adjust(+10%) no reportó cambios")
            expected_pct = {
                int(c["product_price_id"]): Decimal(str(c["new_price"]))
                for c in changes if int(c["product_price_id"]) in ids
            }
            check("percent_+10%_psychological_mvc", expected_pct, res)

            # 2) Múltiplo de 5; 3) decimales con "none"; 4) entero .00; 5) nearest.
            specs = [
                ("multiple_5", "103.20", "multiple_5", ids[0]),
                ("none_decimal_.90", "99.90", "none", ids[1]),
                ("none_integer_.00", "100", "none", ids[2]),
                ("nearest_137.60", "137.60", "nearest", ids[0]),
            ]
            for label, value, rule, pid in specs:
                expected = round_price(Decimal(value), rule)
                res = srv.bridge.bulk_edit_cells([pid], value, rule=rule)
                check(label, {pid: expected}, res)

            # 5b) Terminación psicológica en 9 (198.90 -> 199).
            expected = round_price(Decimal("198.90"), "psychological_mvc")
            check("psychological_198.90",
                  {ids[1]: expected},
                  srv.bridge.bulk_edit_cells([ids[1]], "198.90",
                                             rule="psychological_mvc"))

            # Persistencia visible en vista previa.
            rend = srv.bridge.render_preview(comidas["template_id"], _VARIANT_CODE,
                                             _page_label(page))
            metrics["render_ok"] = bool(rend.get("ok"))
            if not rend.get("ok"):
                failures.append("render_preview tras redondeo: %s" % rend.get("error"))

    ok = not failures
    summary = (
        "%d casos de redondeo/porcentaje persistentes, preview OK"
        % len(cases) if ok else "%d fallo(s) en %d casos" % (len(failures), len(cases))
    )
    return OracleResult(prefix, "percent_and_rounding", ok, summary, failures, metrics)


# --------------------------------------------------------------------------- #
# A3 — Undo/redo y cambio rápido de página/menú                                #
# --------------------------------------------------------------------------- #
def a3_undo_redo_and_page_switch(app_dir: str, out_dir: str) -> OracleResult:
    prefix = "A3"
    failures: list[str] = []
    metrics: dict = {"edits": [], "pages_rendered": 0, "menus": [], "row_mismatches": 0}

    with IsolatedWorkspace(app_dir, worker_name="A3_undo_redo") as ws:
        with BridgeHarnessServer(ws) as srv:
            tpls = _templates(ws)
            if not tpls:
                return OracleResult(prefix, "undo_redo_and_page_switch", False,
                                    "Sin plantillas PUEBLA",
                                    ["0 plantillas con manifest"], metrics)
            first = tpls[0]
            rows = srv.bridge.list_sheet_rows(_BRAND_CODE, _VARIANT_CODE, first["menu"])
            candidates = [int(r["product_price_id"]) for r in (rows.get("rows") or [])][:2]
            if len(candidates) < 2:
                return OracleResult(prefix, "undo_redo_and_page_switch", False,
                                    "Sin precios para editar",
                                    ["Menos de 2 filas en la hoja"], metrics)
            pid_a, pid_b = candidates
            original = _db_prices(ws, [pid_a, pid_b])

            for pid, value in ((pid_a, "123"), (pid_b, "234")):
                res = srv.bridge.edit_cell(pid, value, "none", True)
                if not res.get("ok"):
                    failures.append("edit_cell(%s): %s" % (pid, res.get("error")))
                metrics["edits"].append({"pid": pid, "value": value, "ok": bool(res.get("ok"))})
            after_edits = _db_prices(ws, [pid_a, pid_b])
            if after_edits.get(pid_b) == original.get(pid_b):
                failures.append("edit_cell(pid_b) no cambió la BD")

            undone = srv.bridge.undo_last_batch()
            after_undo = _db_prices(ws, [pid_a, pid_b])
            metrics["undo"] = undone.get("ok")
            if not undone.get("ok") or after_undo.get(pid_b) != original.get(pid_b):
                failures.append("undo_last_batch no restauró pid_b: %s" % after_undo)
            if after_undo.get(pid_a) != after_edits.get(pid_a):
                failures.append("undo_last_batch alteró el batch anterior (pid_a)")

            redone = srv.bridge.redo_last_batch()
            after_redo = _db_prices(ws, [pid_a, pid_b])
            metrics["redo"] = redone.get("ok")
            if not redone.get("ok") or after_redo.get(pid_b) != after_edits.get(pid_b):
                failures.append("redo_last_batch no reaplicó pid_b: %s" % after_redo)

            # Cambio rápido de menú y página sobre TODAS las plantillas PUEBLA.
            conn = _connect(ws)
            try:
                expected_all = {
                    int(r["id"]): Decimal(str(r["final_price"]))
                    for r in conn.execute("SELECT id, final_price FROM product_prices")
                }
            finally:
                conn.close()
            for tpl in tpls:
                try:
                    pages = srv.bridge.get_template_pages(tpl["template_id"])
                    if not pages.get("ok"):
                        failures.append("get_template_pages(%s): %s"
                                        % (tpl["template_id"], pages.get("error")))
                        continue
                    if tpl["menu"] not in metrics["menus"]:
                        metrics["menus"].append(tpl["menu"])
                    sheet = srv.bridge.list_sheet_rows(_BRAND_CODE, _VARIANT_CODE, tpl["menu"])
                    if not sheet.get("ok"):
                        failures.append("list_sheet_rows(%s): %s"
                                        % (tpl["menu"], sheet.get("error")))
                    else:
                        for row in sheet.get("rows") or []:
                            pid = int(row["product_price_id"])
                            if row.get("active_price") is None:
                                continue
                            if Decimal(str(row["active_price"])) != expected_all.get(pid):
                                metrics["row_mismatches"] += 1
                    for page in pages.get("pages") or []:
                        slug = str(page.get("slug") or page.get("name") or "")
                        rend = srv.bridge.render_preview(
                            tpl["template_id"], _VARIANT_CODE, slug)
                        if not rend.get("ok"):
                            failures.append("render(%s,%s): %s"
                                            % (tpl["template_id"], slug, rend.get("error")))
                        else:
                            metrics["pages_rendered"] += 1
                except Exception as exc:
                    failures.append("cambio de página %s: %r" % (tpl["template_id"], exc))

    if metrics["row_mismatches"]:
        failures.append("%d filas de hoja no coinciden con la BD"
                        % metrics["row_mismatches"])
    ok = not failures
    summary = (
        "undo/redo OK, %d páginas y %d menús recorridos sin excepciones"
        % (metrics["pages_rendered"], len(metrics["menus"]))
        if ok else "%d anomalía(s) en undo/redo o cambio de página" % len(failures)
    )
    return OracleResult(prefix, "undo_redo_and_page_switch", ok, summary, failures, metrics)


# --------------------------------------------------------------------------- #
# A4 — Guías y arrastre de ligas plato<->precio                                #
# --------------------------------------------------------------------------- #
def a4_guides_and_link_drag(app_dir: str, out_dir: str) -> OracleResult:
    prefix = "A4"
    failures: list[str] = []
    metrics: dict = {"operations": [], "sibling_corruption": 0}
    artifact = ""

    with IsolatedWorkspace(app_dir, worker_name="A4_links") as ws:
        with BridgeHarnessServer(ws) as srv:
            tpls = _templates(ws)
            target = None
            for tpl in tpls:
                pages = _multi_price_pages(tpl)
                payload = srv.bridge.get_page_link_groups(
                    tpl["template_id"], _page_label(pages[0])) if pages else {}
                groups = payload.get("groups") or []
                if groups and groups[0].get("pairs"):
                    target = (tpl, pages[0], payload, groups[0])
                    break
            if target is None:
                return OracleResult(prefix, "guides_and_link_drag", False,
                                    "Sin ligas plato<->precio",
                                    ["0 grupos de ligas en plantillas PUEBLA"], metrics)

            tpl, page, payload, group = target
            tid = tpl["template_id"]
            slug = _page_label(page)
            gid = group["group_id"]
            slot = int(group["pairs"][0]["slot_id"])
            siblings = {int(p["slot_id"]) for p in group["pairs"][1:]}

            def offsets(payload_now: dict) -> dict[int, tuple[float, float, float]]:
                out = {}
                for grp in payload_now.get("groups") or []:
                    for pair in grp.get("pairs") or []:
                        out[int(pair["slot_id"])] = (
                            float(pair.get("dx_offset") or 0),
                            float(pair.get("dy_offset") or 0),
                            float(pair.get("price_dx_offset") or 0),
                        )
                return out

            base = offsets(payload)
            line_by_slot = {int(p["slot_id"]): int(p.get("line_index") or 0)
                            for p in group["pairs"]}
            ops = [
                ("set_link_pair_offsets",
                 srv.bridge.set_link_pair_offsets(tid, slug, gid, slot, 3.0, -2.0, 4.0)),
                ("move_link_group",
                 srv.bridge.move_link_group(tid, slug, gid, 2.0, 1.0)),
                ("adjust_link_group_spacing",
                 srv.bridge.adjust_link_group_spacing(tid, slug, gid, 1.5)),
                ("move_link_price_x",
                 srv.bridge.move_link_price_x(tid, slug, gid, slot, 2.0)),
            ]
            for label, res in ops:
                if not res.get("ok"):
                    failures.append("%s: %s" % (label, res.get("error")))
                metrics["operations"].append({"op": label, "ok": bool(res.get("ok"))})
                now = offsets(res)
                # Un grupo se mueve entero: lo prohibido es perder/duplicar
                # slots, no que el grupo se desplace junto.
                if set(now) != set(base):
                    failures.append("%s: cambiaron los slots (%s -> %s)"
                                    % (label, sorted(base), sorted(now)))

            # Interlineado: plato y precio deben recibir el MISMO delta por
            # línea (deriva 0 px), y la Y final = base + 1 del group move.
            spacing_res = ops[2][1].get("spacing_result") or {}
            dish_deltas = spacing_res.get("dish_baseline_deltas") or []
            price_deltas = spacing_res.get("price_baseline_deltas") or []
            if not dish_deltas or dish_deltas != price_deltas:
                failures.append("spacing con deriva plato/precio: %s vs %s"
                                % (dish_deltas, price_deltas))
            edited = ops[-1][1]
            final = offsets(edited)
            for sib in sorted(siblings):
                expected_dy = base[sib][1] + 1.0 + line_by_slot.get(sib, 0) * 1.5
                if abs(final.get(sib, (0, 0, 0))[1] - expected_dy) > 0.01:
                    metrics["sibling_corruption"] += 1
                    failures.append("slot hermano %s con Y inesperada: %s (esperado %.2f)"
                                    % (sib, final.get(sib), expected_dy))
            now_slot = final.get(slot)
            # price_dx_offset es relativo a dx: 4 - 3 + 2 = 3.
            if now_slot is None or abs(now_slot[0] - 5.0) > 0.01 \
                    or abs(now_slot[1] + 1.0) > 0.01 or abs(now_slot[2] - 3.0) > 0.01:
                failures.append("offsets finales inesperados en slot %s: %s" % (slot, now_slot))
            spacing = float((edited.get("spacing_delta_px") or 0.0))
            if abs(spacing - 1.5) > 0.01:
                failures.append("spacing inesperado: %s" % spacing)

            # Guardado real en BD mientras hay override.
            conn = _connect(ws)
            try:
                saved = conn.execute(
                    "SELECT COUNT(*) FROM price_link_groups WHERE template_id=? AND page_slug=?",
                    (tid, slug)).fetchone()[0]
            finally:
                conn.close()
            metrics["db_rows_while_edited"] = int(saved)
            if saved < 1:
                failures.append("price_link_groups no persistió el override")

            reset = srv.bridge.reset_link_group(tid, slug, gid)
            if not reset.get("ok"):
                failures.append("reset_link_group: %s" % reset.get("error"))
            after = offsets(reset).get(slot)
            if after is not None and any(abs(a - b) > 0.01 for a, b in zip(after, base[slot])):
                failures.append("reset_link_group no restauró offsets: %s -> %s" % (after, base[slot]))
            conn = _connect(ws)
            try:
                left = conn.execute(
                    "SELECT COUNT(*) FROM price_link_groups WHERE template_id=? AND page_slug=?",
                    (tid, slug)).fetchone()[0]
            finally:
                conn.close()
            metrics["db_rows_after_reset"] = int(left)
            if left:
                failures.append("reset_link_group dejó %d fila(s) en price_link_groups" % left)

            # Guías + preview limpio con un artefacto PNG.
            guides = srv.bridge.get_guides(tid, slug)
            if not guides.get("ok"):
                failures.append("get_guides: %s" % guides.get("error"))
            rend = srv.bridge.render_preview(tid, _VARIANT_CODE, slug)
            if not rend.get("ok"):
                failures.append("render_preview: %s" % rend.get("error"))
            else:
                try:
                    from tools.qa_harness.oracles import _decode_data_uri

                    artifact = os.path.join(out_dir, "A4_guides_and_links_preview.png")
                    _save_rgb(_decode_data_uri(rend["image_data_uri"]), artifact)
                except Exception as exc:
                    failures.append("No se pudo guardar preview A4: %r" % exc)

    metrics["artifact"] = artifact
    ok = not failures
    summary = (
        "dx/dy/spacing/price_dx guardados y restaurados, preview OK"
        if ok else "%d anomalía(s) en ligas/guías" % len(failures)
    )
    return OracleResult(prefix, "guides_and_link_drag", ok, summary, failures, metrics)


_WORKERS = (
    ("A1", a1_fast_path_multiprecio),
    ("A2", a2_percent_and_rounding),
    ("A3", a3_undo_redo_and_page_switch),
    ("A4", a4_guides_and_link_drag),
)


def run_squad(app_dir: str, out_dir: str) -> list[OracleResult]:
    """Ejecuta los 4 workers de Edición en vivo y Vista Previa, aislados entre sí."""
    os.makedirs(out_dir, exist_ok=True)
    results: list[OracleResult] = []
    for prefix, worker in _WORKERS:
        try:
            results.append(worker(app_dir, out_dir))
        except Exception as exc:  # un worker nunca aborta a los demás
            results.append(OracleResult(
                prefix, "worker_crashed", False,
                "Excepción no controlada: %r" % exc, [repr(exc)],
            ))
    return results


if __name__ == "__main__":
    _out = os.path.join(_REPO_ROOT, "out", "qa_harness", "squad_a")
    for _r in run_squad(os.path.join(os.path.dirname(_REPO_ROOT), "01_AUTOCARTA_APP"), _out):
        print("%s %s: %s" % ("OK" if _r["ok"] else "FAIL", _r["name"], _r["summary"]))
        for _f in _r["failures"]:
            print("  -> %s" % _f)
