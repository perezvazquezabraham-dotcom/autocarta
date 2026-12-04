"""[LEGADO — no agregar funciones nuevas aquí; la app activa usa webview_bridge.py]

Capa de servicio JSON y servidor HTTP local (127.0.0.1) para AutoCarta.

Usa exclusivamente la biblioteca estándar de Python (``http.server.ThreadingHTTPServer``,
``sqlite3``, ``urllib.parse``, ``json``) sin dependencias externas ni llamadas de red.
"""

from __future__ import annotations

import base64
import hmac
import json
import mimetypes
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

from ..blueprint.store import BlueprintStore
from ..db.repository import CatalogRepository
from ..excel.importer import apply_import, canonical_name, preview_import
from ..pricing.rounding import DEFAULT_RULE, RULES

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
DEFAULT_EXPORTS_ROOT = os.path.join(PROJECT_ROOT, "out", "exports")
DEFAULT_COMPILED_ROOT = os.path.join(PROJECT_ROOT, "out", "phase3", "compiled")

ROUNDING_RULES_META = [
    {
        "code": "psychological_mvc",
        "label": "Psicológico MVC (.49 / mantiene 9)",
        "description": "Terminación en 9 nunca sube a la decena; fracción <= .49 baja, > .49 sube.",
    },
    {
        "code": "nearest",
        "label": "Entero más cercano (.50 sube)",
        "description": "Redondeo estándar al entero más próximo (ROUND_HALF_UP).",
    },
    {
        "code": "ceil",
        "label": "Siempre hacia arriba (Techo)",
        "description": "Cualquier fracción decimal sube al siguiente entero.",
    },
    {
        "code": "multiple_5",
        "label": "Múltiplo de $5 más cercano",
        "description": "Redondea al múltiplo de 5 pesos más cercano.",
    },
    {
        "code": "none",
        "label": "Sin redondeo (Exacto)",
        "description": "Conserva los decimales exactos calculados.",
    },
]


class APIError(Exception):
    """Error controlado con código de estado HTTP y mensaje claro en español."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = int(status)


def _parse_bool(val, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "si", "sí", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


class AutoCartaAPI:
    """Controlador JSON puro, invocable directamente en tests o vía HTTP."""

    def __init__(self, db_path: str, exports_root: str | None = None,
                 compiled_root: str | None = None):
        if not db_path:
            raise ValueError("Se requiere db_path para inicializar AutoCartaAPI")
        self.db_path = os.path.abspath(str(db_path))
        self.exports_root = os.path.abspath(str(exports_root)) if exports_root else DEFAULT_EXPORTS_ROOT
        self.compiled_root = os.path.abspath(str(compiled_root)) if compiled_root else DEFAULT_COMPILED_ROOT

    def _allowed_roots(self) -> list:
        """Raíces permitidas para rutas suministradas por el cliente (H3)."""
        return [
            PROJECT_ROOT,
            os.path.dirname(PROJECT_ROOT),
            self.exports_root,
            self.compiled_root,
        ]

    def _validate_path(self, path, label: str = "ruta") -> str:
        """Exige que ``path`` viva dentro de una raíz permitida (anti path traversal)."""
        target = os.path.abspath(str(path))
        for root in self._allowed_roots():
            try:
                if os.path.commonpath([os.path.abspath(root), target]) == os.path.abspath(root):
                    return target
            except ValueError:
                continue
        raise APIError(f"{label} fuera de los directorios permitidos: {path}", 403)

    def _open_repo(self) -> CatalogRepository:
        return CatalogRepository(self.db_path)

    def _open_store(self) -> BlueprintStore:
        return BlueprintStore(self.db_path)

    # ------------------------------------------------------------------ #
    # 1. Salud y Metadatos                                                #
    # ------------------------------------------------------------------ #
    def get_health(self) -> dict:
        return {
            "ok": True,
            "db_path": self.db_path,
            "db_exists": os.path.exists(self.db_path),
            "offline": True,
            "host": "127.0.0.1",
        }

    def get_meta(self) -> dict:
        repo = self._open_repo()
        try:
            c = repo.conn
            brands = [dict(r) for r in c.execute("SELECT * FROM brands ORDER BY id")]
            variants = [
                dict(r)
                for r in c.execute(
                    "SELECT v.*, b.code AS brand_code, b.name AS brand_name "
                    "FROM variants v JOIN brands b ON b.id=v.brand_id ORDER BY v.id"
                )
            ]
            menus = [
                dict(r)
                for r in c.execute(
                    "SELECT m.*, v.code AS variant_code, b.code AS brand_code "
                    "FROM menus m JOIN variants v ON v.id=m.variant_id "
                    "JOIN brands b ON b.id=v.brand_id ORDER BY m.id"
                )
            ]
            menu_types = [
                r["menu_type"]
                for r in c.execute(
                    "SELECT DISTINCT menu_type FROM products WHERE menu_type IS NOT NULL AND menu_type != '' ORDER BY menu_type"
                )
            ]
            sections_rows = c.execute(
                "SELECT DISTINCT b.code AS brand_code, p.menu_type, p.section "
                "FROM products p JOIN brands b ON b.id=p.brand_id "
                "WHERE p.section IS NOT NULL AND p.section != '' "
                "ORDER BY b.code, p.menu_type, p.section"
            ).fetchall()
            sections = sorted({r["section"] for r in sections_rows})
            sections_by_menu = {}
            for r in sections_rows:
                sections_by_menu.setdefault(r["menu_type"], []).append(r["section"])

            counts_row = c.execute(
                "SELECT "
                "(SELECT COUNT(*) FROM products) AS total_products, "
                "(SELECT COUNT(*) FROM product_prices) AS total_prices, "
                "(SELECT COUNT(*) FROM product_prices WHERE active_in_variant=1) AS active_prices, "
                "(SELECT COUNT(*) FROM templates) AS total_templates, "
                "(SELECT COUNT(*) FROM blueprint_slots) AS total_slots, "
                "(SELECT COUNT(*) FROM blueprint_slots WHERE status IN ('needs_confirmation','unmatched')) AS pending_slots, "
                "(SELECT COUNT(*) FROM change_batches) AS total_batches"
            ).fetchone()
            counts = dict(counts_row) if counts_row else {}
            return {
                "ok": True,
                "brands": brands,
                "variants": variants,
                "menus": menus,
                "menu_types": menu_types or ["desayunos", "comidas", "bebidas"],
                "sections": sections,
                "sections_by_menu": sections_by_menu,
                "rounding_rules": ROUNDING_RULES_META,
                "default_rounding_rule": DEFAULT_RULE,
                "counts": counts,
                **counts,
            }
        finally:
            repo.close()

    # ------------------------------------------------------------------ #
    # 2. Catálogo / Hoja de Precios                                       #
    # ------------------------------------------------------------------ #
    def _serialize_price_row(self, r) -> dict:
        cur_p = r["current_price"]
        fin_p = r["final_price"]
        diff_amount = None
        diff_pct = None
        try:
            if cur_p is not None and fin_p is not None:
                d_cur = Decimal(str(cur_p))
                d_fin = Decimal(str(fin_p))
                diff_amount = str(d_fin - d_cur)
                if d_cur > 0:
                    diff_pct = round(float((d_fin - d_cur) * Decimal("100") / d_cur), 2)
        except Exception:
            pass
        return {
            "product_price_id": r["product_price_id"],
            "product_id": r["product_id"],
            "brand_code": r["brand_code"],
            "variant_code": r["variant_code"],
            "menu_type": r["menu_type"],
            "section": r["section"] or "",
            "display_name": r["display_name"],
            "canonical_name": r["canonical_name"],
            "portion": r["portion"],
            "price_label": r["price_label"],
            "current_price": r["current_price"],
            "raw_excel_price": r["raw_excel_price"],
            "final_price": r["final_price"],
            "cost_amount": r["cost_amount"],
            "cost_pct": r["cost_pct"],
            "increment_pct": r["increment_pct"],
            "diff_amount": diff_amount,
            "diff_pct": diff_pct,
            "active_in_variant": bool(r["active_in_variant"]),
            "notes": r["notes"],
            "updated_at": r["updated_at"],
        }

    def _fetch_price_row_by_id(self, conn, product_price_id: int) -> dict | None:
        sql = (
            "SELECT pp.id AS product_price_id, pp.product_id, pp.variant_id, pp.price_label, "
            "pp.current_price, pp.raw_excel_price, pp.final_price, pp.cost_amount, pp.cost_pct, "
            "pp.increment_pct, pp.active_in_variant, pp.updated_at, "
            "p.display_name, p.canonical_name, p.menu_type, p.section, p.portion, p.notes, "
            "v.code AS variant_code, b.code AS brand_code "
            "FROM product_prices pp "
            "JOIN products p ON p.id=pp.product_id "
            "JOIN variants v ON v.id=pp.variant_id "
            "JOIN brands b ON b.id=p.brand_id "
            "WHERE pp.id=?"
        )
        row = conn.execute(sql, (product_price_id,)).fetchone()
        return self._serialize_price_row(row) if row else None

    def list_prices(
        self,
        *,
        brand: str | None = None,
        variant: str | None = None,
        menu: str | None = None,
        section: str | None = None,
        q: str | None = None,
        only_active: bool = True,
    ) -> dict:
        repo = self._open_repo()
        try:
            sql = (
                "SELECT pp.id AS product_price_id, pp.product_id, pp.variant_id, pp.price_label, "
                "pp.current_price, pp.raw_excel_price, pp.final_price, pp.cost_amount, pp.cost_pct, "
                "pp.increment_pct, pp.active_in_variant, pp.updated_at, "
                "p.display_name, p.canonical_name, p.menu_type, p.section, p.portion, p.notes, "
                "v.code AS variant_code, b.code AS brand_code "
                "FROM product_prices pp "
                "JOIN products p ON p.id=pp.product_id "
                "JOIN variants v ON v.id=pp.variant_id "
                "JOIN brands b ON b.id=p.brand_id "
                "WHERE 1=1"
            )
            params: list = []
            if only_active:
                sql += " AND pp.active_in_variant=1"
            if brand:
                sql += " AND b.code=?"
                params.append(brand)
            if variant:
                sql += " AND v.code=?"
                params.append(variant)
            if menu and menu.lower() not in ("all", "todas", "todos"):
                sql += " AND p.menu_type=?"
                params.append(menu)
            if section and section.lower() not in ("all", "todas", "todos"):
                sql += " AND p.section=?"
                params.append(section)
            sql += " ORDER BY b.code, v.code, p.menu_type, p.section, p.display_name, pp.id"
            rows = [self._serialize_price_row(r) for r in repo.conn.execute(sql, params)]
            if q and str(q).strip():
                raw_q = str(q).strip().lower()
                norm_q = canonical_name(raw_q)
                filtered = []
                for item in rows:
                    hay_raw = " ".join(
                        filter(
                            None,
                            [
                                item["display_name"],
                                item["section"],
                                item["portion"],
                                item["notes"],
                                str(item["final_price"] or ""),
                                str(item["current_price"] or ""),
                            ],
                        )
                    ).lower()
                    hay_norm = canonical_name(hay_raw)
                    if raw_q in hay_raw or (norm_q and norm_q in hay_norm):
                        filtered.append(item)
                rows = filtered
            return {"ok": True, "count": len(rows), "items": rows, "prices": rows}
        finally:
            repo.close()

    def patch_price(self, product_price_id: int, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise APIError("El cuerpo de la petición debe ser un objeto JSON", 400)
        raw_val = payload.get("final_price", payload.get("new_price"))
        if raw_val is None or str(raw_val).strip() == "":
            raise APIError("Se requiere 'final_price' con un valor numérico válido", 400)
        try:
            dec_val = Decimal(str(raw_val).strip().replace("$", "").replace(",", ""))
        except (InvalidOperation, ValueError):
            raise APIError(f"Precio inválido: {raw_val!r}", 400)
        if dec_val < 0:
            raise APIError("El precio no puede ser negativo", 400)

        note = str(payload.get("note") or "Edición manual desde Hoja de Precios").strip()
        rounding_rule = str(payload.get("rounding_rule") or "none").strip()
        if rounding_rule not in RULES:
            raise APIError(f"Regla de redondeo desconocida: {rounding_rule!r}", 400)

        repo = self._open_repo()
        try:
            try:
                res = repo.set_manual_price(
                    int(product_price_id),
                    dec_val,
                    note=note,
                    rounding_rule=rounding_rule,
                )
            except ValueError as exc:
                msg = str(exc)
                status = 404 if "inexistente" in msg.lower() else 400
                raise APIError(msg, status)
            updated_row = self._fetch_price_row_by_id(repo.conn, int(product_price_id))
            return {
                "ok": True,
                "batch_id": res["batch_id"],
                "product_price_id": res["product_price_id"],
                "old_price": res["old_price"],
                "new_price": res["new_price"],
                "change_type": res["change_type"],
                "row": updated_row,
            }
        finally:
            repo.close()

    def bulk_adjust(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise APIError("El cuerpo debe ser un objeto JSON", 400)
        mode = str(payload.get("mode") or "percent").strip().lower()
        if mode not in ("percent", "fixed"):
            raise APIError("El campo 'mode' debe ser 'percent' o 'fixed'", 400)

        raw_value = payload.get("value")
        if raw_value is None or str(raw_value).strip() == "":
            raise APIError("Se requiere el campo numérico 'value'", 400)
        try:
            dec_value = Decimal(str(raw_value).strip())
            float_value = float(dec_value)
        except (InvalidOperation, ValueError):
            raise APIError(f"Valor de ajuste inválido: {raw_value!r}", 400)

        rounding_rule = str(payload.get("rounding_rule") or DEFAULT_RULE).strip()
        if rounding_rule not in RULES:
            raise APIError(f"Regla de redondeo desconocida: {rounding_rule!r}", 400)

        dry_run = _parse_bool(payload.get("dry_run"), default=True)
        raw_filter = payload.get("filter") or {}
        if not isinstance(raw_filter, dict):
            raise APIError("El campo 'filter' debe ser un objeto JSON", 400)

        clean_filter = {}
        for k in ("brand", "variant", "menu", "section", "price_label"):
            v = raw_filter.get(k)
            if v is not None and str(v).strip() != "" and str(v).strip().lower() not in ("all", "todas", "todos"):
                clean_filter[k] = str(v).strip()
        if raw_filter.get("ids"):
            if not isinstance(raw_filter["ids"], list):
                raise APIError("El filtro 'ids' debe ser una lista de enteros", 400)
            clean_filter["ids"] = [int(x) for x in raw_filter["ids"]]
        if raw_filter.get("include_inactive"):
            clean_filter["include_inactive"] = _parse_bool(raw_filter["include_inactive"])

        repo = self._open_repo()
        try:
            if mode == "percent":
                report = repo.bulk_adjust_percent(
                    clean_filter,
                    float_value,
                    rounding_rule=rounding_rule,
                    dry_run=dry_run,
                )
            else:
                report = repo.bulk_adjust_fixed(
                    clean_filter,
                    dec_value,
                    rounding_rule=rounding_rule,
                    dry_run=dry_run,
                )
            return {"ok": True, "mode": mode, "value": str(dec_value), **report}
        finally:
            repo.close()

    # ------------------------------------------------------------------ #
    # 3. Historial de Batches y Rollback                                  #
    # ------------------------------------------------------------------ #
    def list_batches(self) -> dict:
        repo = self._open_repo()
        try:
            rows = repo.conn.execute(
                "SELECT cb.*, "
                "(SELECT COUNT(*) FROM price_history h WHERE h.batch_id=cb.id) AS changes_count "
                "FROM change_batches cb ORDER BY cb.id DESC"
            ).fetchall()
            items = []
            for r in rows:
                d = dict(r)
                try:
                    d["metadata"] = json.loads(d.get("metadata_json") or "{}")
                except Exception:
                    d["metadata"] = {}
                d["changes"] = d["changes_count"]
                d["can_rollback"] = (
                    d["rolled_back_at"] is None and d["source_type"] != "rollback"
                )
                items.append(d)
            return {"ok": True, "count": len(items), "batches": items, "items": items}
        finally:
            repo.close()

    def rollback_batch(self, batch_id: int) -> dict:
        repo = self._open_repo()
        try:
            try:
                rb_id = repo.rollback_batch(int(batch_id))
            except ValueError as exc:
                msg = str(exc)
                if "inexistente" in msg.lower():
                    raise APIError(msg, 404)
                if "ya fue revertido" in msg.lower():
                    raise APIError(msg, 409)
                raise APIError(msg, 400)
            return {
                "ok": True,
                "rolled_back_batch_id": int(batch_id),
                "rollback_batch_id": rb_id,
            }
        finally:
            repo.close()

    # ------------------------------------------------------------------ #
    # 4. Importación Excel (Preview y Apply)                              #
    # ------------------------------------------------------------------ #
    def _run_excel_action(self, payload: dict, *, apply: bool) -> dict:
        if not isinstance(payload, dict):
            raise APIError("El cuerpo debe ser un objeto JSON", 400)
        brand = str(payload.get("brand") or "MVC").strip()
        rounding_rule = payload.get("rounding_rule") or DEFAULT_RULE
        if rounding_rule not in RULES:
            raise APIError(f"Regla de redondeo desconocida: {rounding_rule!r}", 400)

        xlsx_path = payload.get("xlsx_path")
        content_b64 = payload.get("content_base64")
        filename = payload.get("filename") or "import.xlsx"

        temp_dir = None
        try:
            if content_b64:
                raw_b64 = str(content_b64)
                if "," in raw_b64 and raw_b64.strip().startswith("data:"):
                    raw_b64 = raw_b64.split(",", 1)[1]
                try:
                    file_bytes = base64.b64decode(raw_b64)
                except Exception as exc:
                    raise APIError(f"Archivo base64 inválido: {exc}", 400)
                temp_dir = tempfile.TemporaryDirectory(prefix="autocarta_xlsx_")
                safe_name = os.path.basename(str(filename)) or "upload.xlsx"
                if not safe_name.lower().endswith(".xlsx"):
                    safe_name += ".xlsx"
                target_path = os.path.join(temp_dir.name, safe_name)
                with open(target_path, "wb") as fh:
                    fh.write(file_bytes)
            elif xlsx_path:
                target_path = self._validate_path(xlsx_path, "Archivo Excel")
                if not os.path.exists(target_path):
                    raise APIError(f"No se encontró el archivo Excel: {xlsx_path}", 404)
            else:
                raise APIError(
                    "Se requiere 'xlsx_path' (ruta local) o 'content_base64' (archivo subido)",
                    400,
                )

            try:
                if apply:
                    report = apply_import(
                        target_path,
                        self.db_path,
                        brand=brand,
                        rounding_rule=rounding_rule,
                    )
                else:
                    report = preview_import(
                        target_path,
                        self.db_path,
                        brand=brand,
                        rounding_rule=rounding_rule,
                    )
            except Exception as exc:
                raise APIError(f"Error al procesar el archivo Excel: {exc}", 400)

            data = report.to_dict()
            counts = data.get("counts") or {}
            return {
                "ok": True,
                "increased": counts.get("increased", 0),
                "decreased": counts.get("decreased", 0),
                "unchanged": counts.get("unchanged", 0),
                "added": counts.get("added", 0),
                "removed": counts.get("removed", 0),
                "reactivated": counts.get("reactivated", 0),
                "skipped_count": len(data.get("skipped_rows") or []),
                **data,
            }
        finally:
            if temp_dir is not None:
                temp_dir.cleanup()

    def excel_preview(self, payload: dict) -> dict:
        return self._run_excel_action(payload, apply=False)

    def excel_apply(self, payload: dict) -> dict:
        return self._run_excel_action(payload, apply=True)

    # ------------------------------------------------------------------ #
    # 5. Blueprints y Confirmación de Slots en 1 Clic                     #
    # ------------------------------------------------------------------ #
    def list_blueprints(self) -> dict:
        store = self._open_store()
        try:
            c = store.conn
            templates = [
                dict(r)
                for r in c.execute(
                    "SELECT t.*, b.code AS brand_code, v.code AS variant_code "
                    "FROM templates t "
                    "LEFT JOIN brands b ON b.id=t.brand_id "
                    "LEFT JOIN variants v ON v.id=t.variant_id "
                    "ORDER BY t.id"
                )
            ]
            stats_rows = c.execute(
                "SELECT template_id, status, COUNT(*) AS c "
                "FROM blueprint_slots GROUP BY template_id, status"
            ).fetchall()
            by_tid: dict[int, dict[str, int]] = {}
            for r in stats_rows:
                by_tid.setdefault(r["template_id"], {})[r["status"]] = r["c"]

            totals = {
                "total": 0,
                "active": 0,
                "auto_matched": 0,
                "confirmed": 0,
                "needs_confirmation": 0,
                "unmatched": 0,
                "ignored": 0,
                "pending": 0,
            }
            enriched = []
            for t in templates:
                tid = t["id"]
                st_map = by_tid.get(tid, {})
                auto_m = st_map.get("auto_matched", 0)
                conf_m = st_map.get("confirmed", 0)
                needs_c = st_map.get("needs_confirmation", 0)
                unm = st_map.get("unmatched", 0)
                ign = st_map.get("ignored", 0)
                tot = auto_m + conf_m + needs_c + unm + ign
                act = tot - ign
                pend = needs_c + unm
                stats = {
                    "total": tot,
                    "active": act,
                    "auto_matched": auto_m,
                    "confirmed": conf_m,
                    "needs_confirmation": needs_c,
                    "unmatched": unm,
                    "ignored": ign,
                    "pending": pend,
                }
                for k in totals:
                    totals[k] += stats[k]
                try:
                    meta = json.loads(t.get("metadata_json") or "{}")
                except Exception:
                    meta = {}
                enriched.append({
                    **t,
                    "metadata": meta,
                    "stats": stats,
                    **stats,
                })
            return {
                "ok": True,
                "count": len(enriched),
                "totals": totals,
                "templates": enriched,
                "blueprints": enriched,
            }
        finally:
            store.close()

    def _enrich_slot(self, conn, slot_row: dict, products_by_id: dict, prices_by_prod_var: dict, default_variant_id: int | None) -> dict:
        vid = slot_row.get("template_variant_id") or default_variant_id
        pid = slot_row.get("product_id")
        prod = products_by_id.get(pid) if pid else None
        pr = prices_by_prod_var.get((pid, vid)) if (pid and vid) else None

        raw_candidates = slot_row.get("candidates_json")
        if isinstance(raw_candidates, str):
            try:
                parsed_cands = json.loads(raw_candidates)
            except Exception:
                parsed_cands = []
        else:
            parsed_cands = raw_candidates
        candidates_list = parsed_cands if isinstance(parsed_cands, list) else []

        enriched_candidates = []
        for cand in candidates_list[:3]:
            cpid = cand.get("product_id")
            cprod = products_by_id.get(cpid)
            cpr = prices_by_prod_var.get((cpid, vid)) if (cpid and vid) else None
            enriched_candidates.append({
                "product_id": cpid,
                "canonical_name": cand.get("canonical_name") or (cprod["canonical_name"] if cprod else ""),
                "display_name": cprod["display_name"] if cprod else (cand.get("canonical_name") or ""),
                "menu_type": cand.get("menu_type") or (cprod["menu_type"] if cprod else ""),
                "section": cand.get("section") if cand.get("section") is not None else (cprod["section"] if cprod else ""),
                "confidence": cand.get("confidence", 0.0),
                "price_signal": cand.get("price_signal", ""),
                "price_label": cand.get("price_label", "default"),
                "final_price": cpr["final_price"] if cpr else None,
                "current_price": cpr["current_price"] if cpr else None,
            })

        return {
            "id": slot_row["id"],
            "slot_id": slot_row["id"],
            "slot_key": slot_row["slot_key"],
            "template_id": slot_row["template_id"],
            "template_name": slot_row.get("template_name") or "",
            "menu_type": slot_row.get("template_menu_type") or "",
            "page_name": slot_row["page_name"],
            "layer_index": slot_row["layer_index"],
            "layer_path": slot_row["layer_path"],
            "layer_name": slot_row["layer_name"],
            "layer_visible": bool(slot_row["layer_visible"]),
            "is_inline": bool(slot_row["is_inline"]),
            "line_index": slot_row["line_index"],
            "matched_dish_text": slot_row["matched_dish_text"],
            "dish_layer_path": slot_row["dish_layer_path"],
            "original_token": slot_row["original_token"],
            "original_amount": slot_row["original_amount"],
            "expected_line_context": slot_row["expected_line_context"],
            "product_id": pid,
            "product_name": prod["display_name"] if prod else None,
            "product_section": prod["section"] if prod else None,
            "product_menu_type": prod["menu_type"] if prod else None,
            "price_label": slot_row["price_label"],
            "catalog_final_price": pr["final_price"] if pr else None,
            "catalog_current_price": pr["current_price"] if pr else None,
            "confidence": slot_row["confidence"],
            "status": slot_row["status"],
            "candidates": enriched_candidates,
            "updated_at": slot_row["updated_at"],
        }

    def _load_product_and_price_maps(self, conn, variant_code: str | None = None):
        products_by_id = {
            r["id"]: dict(r)
            for r in conn.execute("SELECT * FROM products")
        }
        prices_by_prod_var = {}
        for r in conn.execute("SELECT * FROM product_prices"):
            key = (r["product_id"], r["variant_id"])
            if key not in prices_by_prod_var or r["price_label"] == "default":
                prices_by_prod_var[key] = dict(r)
        default_variant_id = None
        if variant_code:
            vrow = conn.execute("SELECT id FROM variants WHERE code=?", (variant_code,)).fetchone()
            if vrow:
                default_variant_id = vrow["id"]
        if default_variant_id is None:
            vrow = conn.execute("SELECT id FROM variants ORDER BY id LIMIT 1").fetchone()
            if vrow:
                default_variant_id = vrow["id"]
        return products_by_id, prices_by_prod_var, default_variant_id

    def list_blueprint_slots(
        self,
        *,
        template_id: int | str | None = None,
        status: str | None = "pending",
        variant: str | None = None,
        q: str | None = None,
    ) -> dict:
        store = self._open_store()
        try:
            c = store.conn
            products_by_id, prices_by_prod_var, default_vid = self._load_product_and_price_maps(c, variant)
            sql = (
                "SELECT s.*, t.name AS template_name, t.menu_type AS template_menu_type, "
                "t.variant_id AS template_variant_id "
                "FROM blueprint_slots s "
                "JOIN templates t ON t.id=s.template_id "
                "WHERE 1=1"
            )
            params: list = []
            if template_id is not None and str(template_id).strip() not in ("", "all", "todas", "todos"):
                try:
                    params.append(int(template_id))
                    sql += " AND s.template_id=?"
                except ValueError:
                    raise APIError(f"template_id inválido: {template_id!r}", 400)

            st = (status or "pending").strip().lower()
            if st == "pending":
                sql += " AND s.status IN ('needs_confirmation', 'unmatched')"
            elif st in ("all", "todos", "todas", ""):
                pass
            elif st in ("auto_matched", "confirmed", "needs_confirmation", "unmatched", "ignored"):
                sql += " AND s.status=?"
                params.append(st)
            else:
                raise APIError(f"Filtro de estado de slot desconocido: {status!r}", 400)

            sql += " ORDER BY s.template_id, s.id"
            rows = [dict(r) for r in c.execute(sql, params)]
            items = [
                self._enrich_slot(c, r, products_by_id, prices_by_prod_var, default_vid)
                for r in rows
            ]
            if q and str(q).strip():
                raw_q = str(q).strip().lower()
                norm_q = canonical_name(raw_q)
                filtered = []
                for it in items:
                    hay = " ".join(
                        filter(
                            None,
                            [
                                it["template_name"],
                                it["page_name"],
                                it["layer_path"],
                                it["matched_dish_text"],
                                it["original_token"],
                                it["product_name"] or "",
                            ],
                        )
                    ).lower()
                    if raw_q in hay or (norm_q and norm_q in canonical_name(hay)):
                        filtered.append(it)
                items = filtered
            return {"ok": True, "count": len(items), "slots": items, "items": items}
        finally:
            store.close()

    def _get_enriched_slot(self, store: BlueprintStore, slot_id: int) -> dict:
        c = store.conn
        row = c.execute(
            "SELECT s.*, t.name AS template_name, t.menu_type AS template_menu_type, "
            "t.variant_id AS template_variant_id "
            "FROM blueprint_slots s JOIN templates t ON t.id=s.template_id WHERE s.id=?",
            (int(slot_id),),
        ).fetchone()
        if row is None:
            raise APIError(f"Slot inexistente: {slot_id}", 404)
        products_by_id, prices_by_prod_var, default_vid = self._load_product_and_price_maps(c)
        return self._enrich_slot(c, dict(row), products_by_id, prices_by_prod_var, default_vid)

    def confirm_blueprint_slot(self, slot_id: int, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise APIError("El cuerpo debe ser un objeto JSON", 400)
        raw_pid = payload.get("product_id")
        if raw_pid is None or str(raw_pid).strip() == "":
            raise APIError("Se requiere 'product_id' para confirmar el slot", 400)
        try:
            product_id = int(raw_pid)
        except ValueError:
            raise APIError(f"product_id inválido: {raw_pid!r}", 400)
        price_label = str(payload.get("price_label") or "default").strip()

        store = self._open_store()
        try:
            # Verify slot exists first
            existing = store.conn.execute(
                "SELECT id FROM blueprint_slots WHERE id=?", (int(slot_id),)
            ).fetchone()
            if existing is None:
                raise APIError(f"Slot inexistente: {slot_id}", 404)
            try:
                store.confirm_slot(int(slot_id), product_id, price_label=price_label)
            except ValueError as exc:
                msg = str(exc)
                status = 404 if "inexistente" in msg.lower() else 400
                raise APIError(msg, status)
            enriched = self._get_enriched_slot(store, int(slot_id))
            return {"ok": True, "slot": enriched}
        finally:
            store.close()

    def ignore_blueprint_slot(self, slot_id: int) -> dict:
        store = self._open_store()
        try:
            existing = store.conn.execute(
                "SELECT id FROM blueprint_slots WHERE id=?", (int(slot_id),)
            ).fetchone()
            if existing is None:
                raise APIError(f"Slot inexistente: {slot_id}", 404)
            store.ignore_slot(int(slot_id))
            enriched = self._get_enriched_slot(store, int(slot_id))
            return {"ok": True, "slot": enriched}
        finally:
            store.close()

    def search_products(
        self,
        *,
        q: str | None = None,
        brand: str | None = "MVC",
        variant: str | None = "Puebla",
        menu: str | None = None,
        limit: int = 30,
    ) -> dict:
        repo = self._open_repo()
        try:
            c = repo.conn
            vrow = None
            if variant:
                vrow = c.execute(
                    "SELECT v.id FROM variants v JOIN brands b ON b.id=v.brand_id "
                    "WHERE v.code=? AND (? IS NULL OR b.code=?)",
                    (variant, brand, brand),
                ).fetchone()
            if vrow is None:
                vrow = c.execute("SELECT id FROM variants ORDER BY id LIMIT 1").fetchone()
            vid = vrow["id"] if vrow else None

            sql = (
                "SELECT p.*, b.code AS brand_code, pp.id AS product_price_id, "
                "pp.price_label, pp.current_price, pp.final_price, pp.active_in_variant "
                "FROM products p "
                "JOIN brands b ON b.id=p.brand_id "
                "LEFT JOIN product_prices pp ON pp.product_id=p.id AND pp.variant_id=? "
                "WHERE 1=1"
            )
            params: list = [vid]
            if brand:
                sql += " AND b.code=?"
                params.append(brand)
            if menu and menu.lower() not in ("all", "todas", "todos"):
                sql += " AND p.menu_type=?"
                params.append(menu)
            sql += " ORDER BY p.menu_type, p.section, p.display_name"
            rows = [dict(r) for r in c.execute(sql, params)]

            raw_q = (q or "").strip().lower()
            norm_q = canonical_name(raw_q)
            results = []
            for r in rows:
                if raw_q:
                    hay = f"{r['display_name']} {r['canonical_name']} {r['section'] or ''} {r['menu_type']}".lower()
                    if raw_q not in hay and (not norm_q or norm_q not in canonical_name(hay)):
                        continue
                results.append({
                    "product_id": r["id"],
                    "product_price_id": r["product_price_id"],
                    "brand_code": r["brand_code"],
                    "menu_type": r["menu_type"],
                    "section": r["section"] or "",
                    "display_name": r["display_name"],
                    "canonical_name": r["canonical_name"],
                    "portion": r["portion"],
                    "price_label": r["price_label"] or "default",
                    "current_price": r["current_price"],
                    "final_price": r["final_price"],
                })
                if len(results) >= int(limit):
                    break
            return {"ok": True, "count": len(results), "products": results, "items": results}
        finally:
            repo.close()

    # ------------------------------------------------------------------ #
    # 6. Exportación (Fase 4B): ICC, estado, re-escaneo, rápido y PS      #
    # ------------------------------------------------------------------ #
    _EXPORT_FILE_TYPES = {
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".pdf": "application/pdf", ".tif": "image/tiff", ".tiff": "image/tiff",
    }

    @staticmethod
    def _slugify(name: str) -> str:
        return re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_") or "carta"

    def _template_row(self, store: BlueprintStore, template_id) -> dict:
        try:
            tid = int(template_id)
        except (TypeError, ValueError):
            raise APIError(f"template_id inválido: {template_id!r}", 400)
        row = store.conn.execute("SELECT * FROM templates WHERE id=?", (tid,)).fetchone()
        if row is None:
            raise APIError(f"Plantilla inexistente: {template_id}", 404)
        return dict(row)

    @staticmethod
    def _template_meta(row: dict) -> dict:
        try:
            return json.loads(row.get("metadata_json") or "{}")
        except Exception:
            return {}

    def _compiled_manifests(self) -> list:
        out = []
        if not os.path.isdir(self.compiled_root):
            return out
        for entry in sorted(os.listdir(self.compiled_root)):
            mpath = os.path.join(self.compiled_root, entry, "manifest.json")
            if not os.path.isfile(mpath):
                continue
            try:
                with open(mpath, encoding="utf-8") as fh:
                    m = json.load(fh)
            except Exception:
                continue
            out.append({"path": mpath, "manifest": m})
        return out

    def _find_compiled_manifest(self, meta: dict, tid: int, file_path: str | None = None) -> str | None:
        cand = meta.get("compiled_manifest")
        if cand and os.path.isfile(str(cand)):
            return os.path.abspath(str(cand))
        entries = self._compiled_manifests()
        for e in entries:
            if (e["manifest"].get("template") or {}).get("id") == int(tid):
                return e["path"]
        if file_path:
            target = os.path.normcase(os.path.abspath(file_path))
            for e in entries:
                src = e["manifest"].get("source")
                if src and os.path.normcase(os.path.abspath(src)) == target:
                    return e["path"]
        return None

    @staticmethod
    def _manifest_page_count(mpath: str, manifest: dict) -> int:
        base = os.path.dirname(mpath)
        n = 0
        for p in manifest.get("pages") or []:
            bg = p.get("background_path") or os.path.join(base, p.get("background") or "")
            if bg and os.path.isfile(bg):
                n += 1
        return n

    @staticmethod
    def _resolve_variant_id(conn, variant_code, fallback=None):
        if variant_code:
            row = conn.execute("SELECT id FROM variants WHERE code=?", (str(variant_code),)).fetchone()
            if row:
                return row["id"]
        return fallback

    def _new_run_dir(self, slug: str, suffix: str = "") -> tuple:
        os.makedirs(self.exports_root, exist_ok=True)
        base = time.strftime("%Y%m%d_%H%M%S") + "_" + self._slugify(slug) + suffix
        run_id, k = base, 2
        while os.path.exists(os.path.join(self.exports_root, run_id)):
            run_id = f"{base}_{k}"
            k += 1
        out_dir = os.path.join(self.exports_root, run_id)
        os.makedirs(out_dir)
        return run_id, out_dir

    def _export_file_url(self, run_id: str, relpath: str) -> str:
        rel = str(relpath).replace("\\", "/")
        return "/api/exports/file?run=" + quote(str(run_id), safe="") + "&file=" + quote(rel, safe="")

    def _resolve_export_run_dir(self, run_id) -> str:
        rid = str(run_id or "")
        if (not rid or rid in (".", "..") or "/" in rid or "\\" in rid
                or ":" in rid or "%" in rid):
            raise APIError("Identificador de corrida inválido", 403)
        root = os.path.abspath(self.exports_root)
        run_dir = os.path.abspath(os.path.join(root, rid))
        if os.path.commonpath([root, run_dir]) != root:
            raise APIError("Ruta fuera del directorio de exportaciones", 403)
        return run_dir

    def resolve_export_file(self, run_id, relpath) -> tuple:
        """Resuelve un archivo DENTRO de exports_root/<run_id>/ (anti path traversal)."""
        run_dir = self._resolve_export_run_dir(run_id)
        rel = str(relpath or "").replace("\\", "/")
        if not rel or rel.startswith("/") or ":" in rel or "%" in rel:
            raise APIError("Ruta de archivo inválida", 403)
        parts = rel.split("/")
        if any(p in ("", ".", "..") for p in parts):
            raise APIError("Ruta de archivo inválida (path traversal bloqueado)", 403)
        target = os.path.abspath(os.path.join(run_dir, *parts))
        if os.path.commonpath([run_dir, target]) != run_dir:
            raise APIError("Ruta fuera de la corrida de exportación", 403)
        ext = os.path.splitext(target)[1].lower()
        if ext not in self._EXPORT_FILE_TYPES:
            raise APIError("Tipo de archivo no permitido (solo JPG/PNG/PDF/TIFF de la corrida)", 403)
        if not os.path.isfile(target):
            raise APIError(f"Archivo no encontrado en la corrida: {rel}", 404)
        return target, self._EXPORT_FILE_TYPES[ext]

    def get_icc_profiles(self) -> dict:
        from ..exporter import icc_profiles as IP
        profiles = [{
            "name": "Original (conservar perfil de la carta)",
            "code": "original", "source": "master", "color_space": "CMYK",
        }]
        seen = set()

        def rank(p):
            n = p["name"].lower()
            if "fogra39" in n:
                return (0, n)
            if "japan web coated" in n:
                return (1, n)
            return (2, n)

        local = [p for p in IP.list_available_profiles()
                 if (p.get("color_space") or "").upper() == "CMYK"]
        for p in sorted(local, key=rank):
            if p["name"] in seen:
                continue
            seen.add(p["name"])
            profiles.append({"name": p["name"], "code": p["name"],
                             "source": p["source"], "color_space": "CMYK"})
        return {"ok": True, "count": len(profiles), "profiles": profiles}

    def get_templates_status(self) -> dict:
        from ..engines.photoshop_bridge import PS_EXE
        base = self.list_blueprints()
        by_tid = {}
        for e in self._compiled_manifests():
            tid = (e["manifest"].get("template") or {}).get("id")
            if tid is not None:
                by_tid.setdefault(int(tid), e)
        templates = []
        for t in base["templates"]:
            meta = t.get("metadata") or {}
            entry = by_tid.get(t["id"])
            mpath = None
            cand = meta.get("compiled_manifest")
            if cand and os.path.isfile(str(cand)):
                mpath = os.path.abspath(str(cand))
            elif entry:
                mpath = entry["path"]
            manifest = entry["manifest"] if entry and entry["path"] == mpath else None
            if mpath and manifest is None:
                try:
                    with open(mpath, encoding="utf-8") as fh:
                        manifest = json.load(fh)
                except Exception:
                    manifest = None
            compiled_pages = self._manifest_page_count(mpath, manifest) if mpath and manifest else 0
            stats = t.get("stats") or {}
            templates.append({
                "id": t["id"], "name": t["name"], "menu_type": t.get("menu_type"),
                "variant_id": t.get("variant_id"), "file_path": t.get("file_path"),
                "master_exists": bool(t.get("file_path") and os.path.exists(t["file_path"])),
                "compiled": bool(mpath and compiled_pages > 0),
                "compiled_manifest": mpath,
                "compiled_pages": compiled_pages,
                "ready_slots": stats.get("auto_matched", 0) + stats.get("confirmed", 0),
                "pending_slots": stats.get("pending", 0),
                "blocked_slots": stats.get("ignored", 0),
                "stats": stats,
            })
        return {
            "ok": True, "count": len(templates), "templates": templates,
            "photoshop_available": os.path.exists(PS_EXE), "photoshop_exe": PS_EXE,
            "exports_root": self.exports_root, "compiled_root": self.compiled_root,
        }

    def rescan_blueprint(self, template_id, payload: dict | None = None) -> dict:
        payload = payload if isinstance(payload, dict) else {}
        store = self._open_store()
        try:
            self._template_row(store, template_id)
        finally:
            store.close()
        try:
            from ..blueprint.rescan import rescan_template
        except ImportError:
            raise APIError(
                "El re-escaneo aún no está disponible en esta instalación "
                "(módulo autocarta.blueprint.rescan en desarrollo).", 503)
        try:
            source_path = payload.get("source_path") or None
            if source_path:
                source_path = self._validate_path(source_path, "Archivo fuente de re-escaneo")
            summary = rescan_template(
                self.db_path, int(template_id),
                source_path=source_path,
                ignore_legacy=_parse_bool(payload.get("ignore_legacy"), default=True),
            )
        except ValueError as exc:
            msg = str(exc)
            raise APIError(msg, 404 if "inexistente" in msg.lower() else 400)
        if not isinstance(summary, dict):
            raise APIError("Respuesta de re-escaneo inválida", 500)
        return {"ok": True, "template_id": int(template_id), **summary}

    def export_fast(self, payload: dict) -> dict:
        """Exportación rápida 0% Photoshop sobre el paquete compilado + precios SQLite."""
        if not isinstance(payload, dict):
            raise APIError("El cuerpo debe ser un objeto JSON", 400)
        try:
            tid = int(payload.get("template_id"))
        except (TypeError, ValueError):
            raise APIError("Se requiere 'template_id' numérico", 400)
        from ..blueprint.validator import plan_updates
        from ..exporter import icc_profiles as IP
        from ..exporter import photoshop_exporter as PE
        from ..exporter import post_validator as PV
        from ..exporter import standalone_exporter as SE

        store = self._open_store()
        try:
            trow = self._template_row(store, tid)
            meta = self._template_meta(trow)
            blueprint = store.load_blueprint(tid)
            variant_id = self._resolve_variant_id(store.conn, payload.get("variant"), trow.get("variant_id"))
            mpath = payload.get("manifest_path") or self._find_compiled_manifest(meta, tid, trow.get("file_path"))
            if not mpath or not os.path.isfile(str(mpath)):
                raise APIError(
                    "Esta carta aún no tiene un paquete compilado. Pulsa "
                    "'Compilar / Generar .tif Editable (Photoshop)' una vez para "
                    "habilitar la exportación rápida (0% Photoshop).", 409)
            mpath = self._validate_path(mpath, "Manifest compilado")
            try:
                with open(mpath, encoding="utf-8") as fh:
                    manifest = json.load(fh)
            except Exception as exc:
                raise APIError(f"Manifest compilado ilegible: {exc}", 400)
            pages_src = manifest.get("pages") or []
            if not pages_src:
                raise APIError("El manifest compilado no contiene páginas", 400)

            icc_code = str(payload.get("icc_profile") or "original").strip()
            icc_needle = None
            if icc_code.lower() != "original":
                try:
                    _, icc_needle = IP.load_icc_bytes(icc_code)
                except (FileNotFoundError, ValueError) as exc:
                    raise APIError(f"Perfil ICC no disponible: {exc}", 400)

            opts = SE.ExportOptions(
                export_review_jpg=_parse_bool(payload.get("export_jpg"), True),
                highlight_changes=_parse_bool(payload.get("highlight_changes"), True),
                export_print_pdf=_parse_bool(payload.get("export_pdf"), True),
                export_flat_tiff=_parse_bool(payload.get("export_tiff"), True),
                target_icc_profile=None if icc_code.lower() == "original" else icc_code,
            )
            if not (opts.export_review_jpg or opts.highlight_changes
                    or opts.export_print_pdf or opts.export_flat_tiff):
                raise APIError("Selecciona al menos un formato de salida (JPG, PDF o TIFF)", 400)

            prices = PE.load_db_prices(self.db_path, variant_id)
            inspect_like = {"file": manifest.get("source"), "layers": []}
            for p in pages_src:
                for pl in p.get("price_layers") or []:
                    inspect_like["layers"].append({
                        "index": pl.get("layer_index"), "path": pl.get("layer_path"),
                        "name": pl.get("layer_name"),
                        "text": {"text": pl.get("text") or "",
                                 "engine": {"style_runs": pl.get("style_runs") or [],
                                            "paragraph_runs": pl.get("paragraph_runs") or []}},
                    })
            plan = plan_updates(blueprint, prices, inspect_like)
            ready_by_index = {u["layer_index"]: u for u in plan["ready_updates"]}

            base_dir = os.path.dirname(mpath)
            slug = manifest.get("slug") or self._slugify(
                os.path.splitext(os.path.basename(trow.get("name") or "carta"))[0])
            export_pages, backgrounds = [], []
            hidden_with_updates = 0
            for p in pages_src:
                bg = self._validate_path(
                    str(p.get("background_path") or os.path.join(base_dir, p.get("background") or "")),
                    "Fondo compilado")
                if not os.path.isfile(bg):
                    raise APIError(
                        f"Fondo compilado faltante: {bg}. Vuelve a compilar la carta en Photoshop.", 409)
                backgrounds.append(bg)
                layers = []
                for pl in p.get("price_layers") or []:
                    upd = ready_by_index.get(pl.get("layer_index"))
                    if upd is None:
                        continue
                    if pl.get("effective_visible") is False or pl.get("visible") is False:
                        hidden_with_updates += 1
                        continue
                    layers.append({
                        "layer_path": pl.get("layer_path"), "layer_name": pl.get("layer_name"),
                        "bbox": pl.get("bbox"), "transform": pl.get("transform"),
                        "style_runs": pl.get("style_runs") or [],
                        "paragraph_runs": pl.get("paragraph_runs") or [],
                        "effects": pl.get("effects"),
                        "match_text": pl.get("text") or "",
                        "new_text": upd["new_text"], "replacements": upd["replacements"],
                    })
                binfo = p.get("background_info") or {}
                export_pages.append({
                    "page": p.get("name") or f"Pag {len(export_pages) + 1}",
                    "background": bg,
                    "dpi": binfo.get("dpi") or manifest.get("dpi") or 300.0,
                    "layers": layers,
                })
            export_manifest = {
                "source": manifest.get("source"), "slug": slug,
                "size_ratio": manifest.get("size_ratio") or 1.12,
                "plan_summary": {k: plan[k] for k in ("unchanged", "blocked", "unconfirmed")},
                "protected_paths": backgrounds,
                "pages": export_pages,
            }
            protected = {}
            for path in [manifest.get("source")] + backgrounds:
                if path and os.path.isfile(str(path)):
                    st = os.stat(str(path))
                    protected[os.path.abspath(str(path))] = {
                        "size": st.st_size, "mtime_ns": st.st_mtime_ns}

            run_id, out_dir = self._new_run_dir(slug)
            t0 = time.perf_counter()
            try:
                report = SE.export_manifest(export_manifest, out_dir, opts)
                validation = PV.validate_export_bundle(
                    report, len(export_pages), expected_icc_contains=icc_needle,
                    protected_originals=protected)
            except Exception as exc:
                raise APIError(f"Exportación rápida fallida: {exc}", 400)
            elapsed = round(time.perf_counter() - t0, 3)

            by_page = {}
            for f in report.files:
                if f["type"] not in ("review_jpg", "changes_jpg"):
                    continue
                rel = os.path.relpath(f["path"], out_dir).replace("\\", "/")
                entry = by_page.setdefault(f["page"], {
                    "page": f["page"], "width_px": f.get("width_px"),
                    "height_px": f.get("height_px")})
                entry["normal_url" if f["type"] == "review_jpg" else "changes_url"] = \
                    self._export_file_url(run_id, rel)
            pages_out = [by_page[k] for k in sorted(by_page)]
            pdf = next((f for f in report.files if f["type"] == "print_pdf"), None)
            tiffs = [f for f in report.files if f["type"] == "flat_tiff"]
            created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            result = {
                "ok": True, "engine": "fast", "run_id": run_id, "out_dir": out_dir,
                "created_at": created_at, "elapsed_s": elapsed,
                "template_id": tid, "template_name": trow.get("name"),
                "variant_id": variant_id, "icc_profile": icc_code,
                "icc_source": report.icc_source, "icc_final": report.icc_final,
                "changed_prices_count": report.prices_changed,
                "pages_count": report.pages,
                "validation": validation,
                "pages": pages_out,
                "pdf_path": pdf["path"] if pdf else None,
                "pdf_url": self._export_file_url(
                    run_id, os.path.relpath(pdf["path"], out_dir).replace("\\", "/")) if pdf else None,
                "tiff_paths": [f["path"] for f in tiffs],
                "tiff_urls": [self._export_file_url(
                    run_id, os.path.relpath(f["path"], out_dir).replace("\\", "/")) for f in tiffs],
                "plan_counts": {k: len(plan[k]) for k in ("unchanged", "blocked", "unconfirmed")},
                "hidden_layers_skipped": hidden_with_updates,
            }
            with open(os.path.join(out_dir, "run_summary.json"), "w", encoding="utf-8") as fh:
                json.dump(result, fh, ensure_ascii=False, indent=1)
            return result
        finally:
            store.close()

    def export_photoshop(self, payload: dict) -> dict:
        """Compilación de fondos y/o TIFF editable con capas vía Photoshop (1 sola apertura)."""
        if not isinstance(payload, dict):
            raise APIError("El cuerpo debe ser un objeto JSON", 400)
        try:
            tid = int(payload.get("template_id"))
        except (TypeError, ValueError):
            raise APIError("Se requiere 'template_id' numérico", 400)
        from ..exporter import photoshop_exporter as PE

        store = self._open_store()
        try:
            trow = self._template_row(store, tid)
            meta = self._template_meta(trow)
            master = trow.get("file_path")
            if not master or not os.path.exists(master):
                raise APIError(
                    f"No se encontró el archivo maestro .tif de esta carta: {master!r}", 409)
            variant_id = self._resolve_variant_id(store.conn, payload.get("variant"), trow.get("variant_id"))
            slug = self._slugify(os.path.splitext(os.path.basename(master))[0])
            entry = next((e for e in self._compiled_manifests()
                          if (e["manifest"].get("template") or {}).get("id") == tid), None)
            compiled_dir = os.path.dirname(entry["path"]) if entry \
                else os.path.join(self.compiled_root, slug)
            actions = {
                "compile_backgrounds": _parse_bool(payload.get("compile_backgrounds"), True),
                "save_editable_tiff": _parse_bool(payload.get("save_editable_tiff"), True),
                "clean_legacy_groups": _parse_bool(payload.get("clean_legacy_groups"), True),
                "export_review_jpg": _parse_bool(payload.get("export_review_jpg"), True),
                "apply_edits": True, "export_originals": False, "export_print_pdf": False,
            }
            if not (actions["compile_backgrounds"] or actions["save_editable_tiff"]):
                raise APIError("Activa 'compile_backgrounds' o 'save_editable_tiff' para usar Photoshop", 400)
            run_id, out_dir = self._new_run_dir(slug, suffix="_ps")
            t0 = time.perf_counter()
            try:
                report = PE.export_updated_tiff(
                    master, self.db_path, tid, out_dir,
                    compiled_dir=compiled_dir, variant_id=variant_id, actions=actions)
            except Exception as exc:
                raise APIError(f"Exportación con Photoshop fallida: {exc}", 500)
            elapsed = round(time.perf_counter() - t0, 3)
            created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

            manifest_path = report.get("manifest_path")
            if manifest_path and os.path.isfile(manifest_path):
                try:
                    with open(manifest_path, encoding="utf-8") as fh:
                        m = json.load(fh)
                    npages = self._manifest_page_count(manifest_path, m)
                except Exception:
                    npages = 0
                meta["compiled_manifest"] = os.path.abspath(manifest_path)
                meta["compiled_at"] = created_at
                meta["compiled_pages"] = npages
                store.conn.execute(
                    "UPDATE templates SET metadata_json=? WHERE id=?",
                    (json.dumps(meta, ensure_ascii=False), tid))
                store.conn.commit()

            pages_out = []
            jpg_dir = os.path.join(out_dir, "jpg")
            if os.path.isdir(jpg_dir):
                for fn in sorted(os.listdir(jpg_dir)):
                    if fn.lower().endswith((".jpg", ".jpeg", ".png")):
                        pages_out.append({
                            "page": len(pages_out) + 1, "file": fn,
                            "normal_url": self._export_file_url(run_id, "jpg/" + fn)})
            editable = report.get("editable_tiff")
            result = {
                "ok": bool(report.get("ok")), "engine": "photoshop",
                "run_id": run_id, "out_dir": out_dir, "created_at": created_at,
                "elapsed_s": elapsed, "template_id": tid, "template_name": trow.get("name"),
                "editable_tiff_path": editable,
                "editable_tiff_url": self._export_file_url(
                    run_id, os.path.relpath(editable, out_dir).replace("\\", "/"))
                if editable and os.path.commonpath([out_dir, os.path.abspath(editable)]) == out_dir else None,
                "compiled_manifest": manifest_path,
                "verification": report.get("verification"),
                "pages": pages_out, "error": report.get("error"),
            }
            with open(os.path.join(out_dir, "run_summary.json"), "w", encoding="utf-8") as fh:
                json.dump(result, fh, ensure_ascii=False, indent=1, default=str)
            return result
        finally:
            store.close()

    def list_export_runs(self) -> dict:
        runs = []
        if os.path.isdir(self.exports_root):
            for entry in os.listdir(self.exports_root):
                run_dir = os.path.join(self.exports_root, entry)
                if not os.path.isdir(run_dir):
                    continue
                item = {"run_id": entry, "out_dir": run_dir}
                summary_path = os.path.join(run_dir, "run_summary.json")
                item["has_summary"] = os.path.isfile(summary_path)
                if item["has_summary"]:
                    try:
                        with open(summary_path, encoding="utf-8") as fh:
                            s = json.load(fh)
                        for k in ("created_at", "engine", "template_id", "template_name",
                                  "variant_id", "icc_profile", "elapsed_s",
                                  "changed_prices_count", "pages_count", "pages",
                                  "pdf_path", "pdf_url", "tiff_paths",
                                  "editable_tiff_path", "compiled_manifest"):
                            if k in s:
                                item[k] = s[k]
                        if isinstance(s.get("validation"), dict):
                            item["validation_ok"] = s["validation"].get("ok")
                        if isinstance(s.get("verification"), dict):
                            item["verification_ok"] = s["verification"].get("ok")
                    except Exception:
                        pass
                if not item.get("created_at"):
                    item["created_at"] = datetime.fromtimestamp(
                        os.stat(run_dir).st_mtime, timezone.utc).isoformat(timespec="seconds")
                runs.append(item)
        runs.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        return {"ok": True, "count": len(runs), "runs": runs}

    def open_export_folder(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise APIError("El cuerpo debe ser un objeto JSON", 400)
        run_dir = self._resolve_export_run_dir(payload.get("run_id"))
        if not os.path.isdir(run_dir):
            raise APIError(f"Corrida no encontrada: {payload.get('run_id')!r}", 404)
        starter = getattr(os, "startfile", None)
        if starter is None:
            raise APIError("Abrir carpeta en el Explorador solo está disponible en Windows", 400)
        starter(run_dir)
        return {"ok": True, "opened": run_dir}


# ---------------------------------------------------------------------- #
# Servidor HTTP Local (127.0.0.1 exclusivamente)                         #
# ---------------------------------------------------------------------- #
_RE_PRICE_ID = re.compile(r"^/api/prices/(\d+)$")
_RE_BATCH_ROLLBACK = re.compile(r"^/api/batches/(\d+)/rollback$")
_RE_SLOT_CONFIRM = re.compile(r"^/api/blueprints/slots/(\d+)/confirm$")
_RE_SLOT_IGNORE = re.compile(r"^/api/blueprints/slots/(\d+)/ignore$")
_RE_BP_RESCAN = re.compile(r"^/api/blueprints/(\d+)/rescan$")


class AutoCartaHTTPRequestHandler(BaseHTTPRequestHandler):
    """Manejador HTTP para la API JSON y archivos estáticos de la UI."""

    api: AutoCartaAPI = None  # Inyectado por create_server

    def log_message(self, format: str, *args) -> None:
        # Silencioso por defecto para no ensuciar tests; activar con AUTOCARTA_HTTP_LOG=1
        if os.environ.get("AUTOCARTA_HTTP_LOG") == "1":
            super().log_message(format, *args)

    @staticmethod
    def _is_loopback_hostname(hostname) -> bool:
        return str(hostname or "").lower() in ("127.0.0.1", "localhost", "::1")

    def _check_mutation_request(self) -> None:
        """C1: Host loopback + Origin loopback + JSON + token de sesión opcional."""
        hostname = urlparse("//" + (self.headers.get("Host") or "")).hostname
        if not self._is_loopback_hostname(hostname):
            raise APIError("Host no permitido (solo 127.0.0.1/localhost)", 403)
        origin = self.headers.get("Origin")
        if origin and not self._is_loopback_hostname(urlparse(origin).hostname):
            raise APIError("Origen no permitido (posible CSRF cross-site)", 403)
        length = int(self.headers.get("Content-Length") or 0)
        if length > 0:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                raise APIError("Se requiere Content-Type: application/json", 415)
        token = self.headers.get("X-AutoCarta-Token")
        expected = getattr(self.server, "auth_token", None)
        if token is not None and expected:
            if not hmac.compare_digest(str(token), str(expected)):
                raise APIError("Token de sesión inválido", 403)

    def _send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, rel_path: str) -> None:
        if rel_path in ("", "/"):
            rel_path = "index.html"
        rel_path = rel_path.lstrip("/")
        full_path = os.path.abspath(os.path.join(STATIC_DIR, rel_path))
        static_root = os.path.abspath(STATIC_DIR)
        try:
            inside = os.path.commonpath([static_root, full_path]) == static_root
        except ValueError:
            inside = False
        if not inside or not os.path.isfile(full_path):
            self._send_json(404, {"ok": False, "error": f"Recurso no encontrado: {rel_path}"})
            return
        ctype, _ = mimetypes.guess_type(full_path)
        if full_path.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif full_path.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif full_path.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif full_path.endswith(".svg"):
            ctype = "image/svg+xml"
        else:
            ctype = ctype or "application/octet-stream"
        with open(full_path, "rb") as fh:
            content = fh.read()
        if rel_path == "index.html":
            token = getattr(self.server, "auth_token", None)
            if token:
                marker = ('<meta name="autocarta-token" content="%s" />'
                          % token).encode("utf-8")
                content = content.replace(b"</head>", marker + b"</head>", 1)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise APIError(f"JSON malformado: {exc}", 400)
        if not isinstance(parsed, dict):
            raise APIError("El cuerpo JSON debe ser un objeto", 400)
        return parsed

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}

        try:
            if method in ("POST", "PUT", "PATCH", "DELETE"):
                self._check_mutation_request()
            if not path.startswith("/api/"):
                if method != "GET":
                    raise APIError("Método no permitido para archivos estáticos", 405)
                self._send_static(path)
                return

            if method == "GET":
                if path == "/api/health":
                    self._send_json(200, self.api.get_health())
                    return
                if path == "/api/meta":
                    self._send_json(200, self.api.get_meta())
                    return
                if path == "/api/prices":
                    only_active = _parse_bool(qs.get("only_active"), default=True)
                    self._send_json(
                        200,
                        self.api.list_prices(
                            brand=qs.get("brand"),
                            variant=qs.get("variant"),
                            menu=qs.get("menu"),
                            section=qs.get("section"),
                            q=qs.get("q"),
                            only_active=only_active,
                        ),
                    )
                    return
                if path == "/api/batches":
                    self._send_json(200, self.api.list_batches())
                    return
                if path == "/api/blueprints":
                    self._send_json(200, self.api.list_blueprints())
                    return
                if path == "/api/blueprints/slots":
                    self._send_json(
                        200,
                        self.api.list_blueprint_slots(
                            template_id=qs.get("template_id"),
                            status=qs.get("status", "pending"),
                            variant=qs.get("variant"),
                            q=qs.get("q"),
                        ),
                    )
                    return
                if path == "/api/products/search":
                    limit = int(qs.get("limit") or 30)
                    self._send_json(
                        200,
                        self.api.search_products(
                            q=qs.get("q"),
                            brand=qs.get("brand", "MVC"),
                            variant=qs.get("variant", "Puebla"),
                            menu=qs.get("menu"),
                            limit=limit,
                        ),
                    )
                    return
                if path == "/api/icc-profiles":
                    self._send_json(200, self.api.get_icc_profiles())
                    return
                if path == "/api/templates/status":
                    self._send_json(200, self.api.get_templates_status())
                    return
                if path == "/api/exports/runs":
                    self._send_json(200, self.api.list_export_runs())
                    return
                if path == "/api/exports/file":
                    target, ctype = self.api.resolve_export_file(qs.get("run"), qs.get("file"))
                    with open(target, "rb") as fh:
                        content = fh.read()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(content)))
                    self.send_header("Cache-Control", "no-store")
                    if ctype in ("application/pdf", "image/tiff"):
                        self.send_header(
                            "Content-Disposition",
                            'attachment; filename="%s"' % os.path.basename(target))
                    self.end_headers()
                    self.wfile.write(content)
                    return

            if method in ("PATCH", "POST"):
                m_price = _RE_PRICE_ID.match(path)
                if m_price:
                    body = self._read_json_body()
                    self._send_json(200, self.api.patch_price(int(m_price.group(1)), body))
                    return

            if method == "POST":
                if path == "/api/prices/bulk":
                    body = self._read_json_body()
                    self._send_json(200, self.api.bulk_adjust(body))
                    return
                m_rb = _RE_BATCH_ROLLBACK.match(path)
                if m_rb:
                    self._send_json(200, self.api.rollback_batch(int(m_rb.group(1))))
                    return
                if path == "/api/excel/preview":
                    body = self._read_json_body()
                    self._send_json(200, self.api.excel_preview(body))
                    return
                if path == "/api/excel/apply":
                    body = self._read_json_body()
                    self._send_json(200, self.api.excel_apply(body))
                    return
                m_conf = _RE_SLOT_CONFIRM.match(path)
                if m_conf:
                    body = self._read_json_body()
                    self._send_json(
                        200,
                        self.api.confirm_blueprint_slot(int(m_conf.group(1)), body),
                    )
                    return
                m_ign = _RE_SLOT_IGNORE.match(path)
                if m_ign:
                    self._send_json(200, self.api.ignore_blueprint_slot(int(m_ign.group(1))))
                    return
                m_rescan = _RE_BP_RESCAN.match(path)
                if m_rescan:
                    body = self._read_json_body()
                    self._send_json(200, self.api.rescan_blueprint(int(m_rescan.group(1)), body))
                    return
                if path == "/api/exports/fast":
                    body = self._read_json_body()
                    self._send_json(200, self.api.export_fast(body))
                    return
                if path == "/api/exports/photoshop":
                    body = self._read_json_body()
                    self._send_json(200, self.api.export_photoshop(body))
                    return
                if path == "/api/exports/open-folder":
                    body = self._read_json_body()
                    self._send_json(200, self.api.open_export_folder(body))
                    return

            raise APIError(f"Endpoint no encontrado: {method} {path}", 404)

        except APIError as exc:
            self._send_json(exc.status, {"ok": False, "error": exc.message})
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": f"Error interno del servidor: {exc}"})

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")


def create_server(db_path: str, host: str = "127.0.0.1", port: int = 8765,
                  exports_root: str | None = None,
                  compiled_root: str | None = None) -> ThreadingHTTPServer:
    """Crea una instancia de ThreadingHTTPServer enlazada exclusivamente a localhost."""
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("Por seguridad, AutoCarta solo puede escuchar en 127.0.0.1 (localhost)")
    api_instance = AutoCartaAPI(db_path, exports_root=exports_root, compiled_root=compiled_root)

    class BoundHandler(AutoCartaHTTPRequestHandler):
        api = api_instance

    server = ThreadingHTTPServer(("127.0.0.1", int(port)), BoundHandler)
    server.auth_token = secrets.token_urlsafe(24)
    return server


def run_server(db_path: str, port: int = 8765) -> None:
    """Ejecuta el servidor local hasta recibir Ctrl+C."""
    server = create_server(db_path, host="127.0.0.1", port=port)
    actual_port = server.server_address[1]
    print(f"[AutoCarta UI] Servidor local activo en http://127.0.0.1:{actual_port}")
    print(f"[AutoCarta UI] Base de datos: {os.path.abspath(db_path)}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[AutoCarta UI] Cerrando servidor local...")
    finally:
        server.server_close()
