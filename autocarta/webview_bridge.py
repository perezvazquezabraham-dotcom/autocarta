"""Puente JS-API unico para el frontend WebView2 (Fase C).

Todo se comunica por ``pywebview`` ``js_api``: sin puertos TCP, sin
``http.server`` y sin procesos de red. Cada metodo devuelve un dict
JSON-serializable ``{ok, ...}`` y nunca lanza excepciones hacia JavaScript.

Terminologia de dominio: **brands** (marcas), **categories** (variantes de
precio: Puebla / Teziutlan / Unidades Grandes / ..., tabla ``variants``),
**menus** (desayunos / comidas / bebidas) y **templates/pages** (cartas
compiladas).
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import wraps
from pathlib import Path

from autocarta import branding, doctor, preview_engine, workspace
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.pricing import DEFAULT_RULE, RULES, to_decimal


def _guard(func):
    @wraps(func)
    def wrapper(self, *args, **kwargs):
        try:
            return func(self, *args, **kwargs)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
    return wrapper


def _norm(text) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", str(text or ""))
                   if not unicodedata.combining(ch)).casefold().strip()


def _slug(text) -> str:
    return "_".join(_norm(text).replace("-", " ").split()) or "carta"


def _decimal(value, default=None):
    try:
        return Decimal(str(value).strip().replace("$", "").replace(",", ""))
    except (InvalidOperation, ValueError, TypeError):
        return default


def _evaluate(value, base=None):
    """Formula via ``spreadsheet.evaluate_formula`` si existe; si no, decimal."""
    text = str(value).strip()
    try:
        from autocarta import spreadsheet
        fn = getattr(spreadsheet, "evaluate_formula", None)
    except ImportError:
        fn = None
    if fn is None:
        parsed = _decimal(text)
        if parsed is None:
            raise ValueError("valor numerico invalido: %r" % value)
        return parsed
    context = {}
    if base is not None:
        context = {"current_price": str(base), "base_price": str(base),
                   "active_price": str(base), "final_price": str(base)}
    try:
        result = fn(text, context)
    except TypeError:
        result = fn(text)
    if isinstance(result, dict):
        if not result.get("ok", True):
            raise ValueError(result.get("error") or "formula invalida")
        result = result.get("value")
    return to_decimal(result)


class AutoCartaBridge:
    """API JS consumida por ``window.pywebview.api``."""

    def __init__(self, workspace_dir: str | None = None, db_path: str | None = None,
                 compiled_root: str | None = None, exports_root: str | None = None,
                 window=None):
        if workspace_dir:
            ws = os.path.abspath(str(workspace_dir))
        elif db_path:
            parent = os.path.dirname(os.path.abspath(str(db_path)))
            ws = os.path.dirname(parent) if os.path.basename(parent).lower() == "data" else parent
        else:
            ws = os.getcwd()
        self.workspace_dir = ws
        if db_path:
            self.db_path = os.path.abspath(str(db_path))
        else:
            self.db_path = workspace.find_workspace_db(ws) or os.path.join(
                ws, "data", "autocarta.sqlite")
        self.compiled_root = os.path.abspath(str(compiled_root)) if compiled_root \
            else os.path.join(ws, "compiled")
        self.exports_root = os.path.abspath(str(exports_root)) if exports_root \
            else os.path.join(ws, "exports")
        self.window = window

    # ------------------------------------------------------------------ #
    # Helpers                                                             #
    # ------------------------------------------------------------------ #
    def _repo(self) -> CatalogRepository:
        return CatalogRepository(self.db_path)

    def _brand(self, repo, code):
        needle = _norm(code)
        for row in repo.conn.execute("SELECT * FROM brands ORDER BY id"):
            if _norm(row["code"]) == needle or _norm(row["name"]) == needle:
                return row
        return None

    def _variant(self, repo, brand_id, code):
        needle = _norm(code)
        for row in repo.conn.execute(
                "SELECT * FROM variants WHERE brand_id=? ORDER BY id", (brand_id,)):
            if _norm(row["code"]) == needle or _norm(row["name"]) == needle:
                return row
        return None

    def _template_row(self, repo, template_id):
        row = repo.conn.execute("SELECT * FROM templates WHERE id=?",
                                (int(template_id),)).fetchone()
        if row is None:
            raise ValueError("plantilla inexistente: %s" % template_id)
        return row

    def _settings(self):
        path = os.path.join(self.workspace_dir, "config.json")
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                pass
        return {}

    def _manifests(self) -> list:
        entries, seen = [], set()

        def add(path):
            path = os.path.abspath(str(path))
            if not path or path in seen or not os.path.isfile(path):
                return
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, ValueError):
                return
            seen.add(path)
            entries.append({"path": path, "manifest": data})

        repo = self._repo()
        try:
            for row in repo.conn.execute("SELECT metadata_json FROM templates"):
                try:
                    meta = json.loads(row["metadata_json"] or "{}")
                except ValueError:
                    meta = {}
                if meta.get("compiled_manifest"):
                    add(meta["compiled_manifest"])
        finally:
            repo.close()

        if os.path.isdir(self.compiled_root):
            for base, dirs, files in os.walk(self.compiled_root):
                dirs.sort()
                if "manifest.json" in files:
                    add(os.path.join(base, "manifest.json"))
        return entries

    def _find_manifest(self, template_id):
        tid = int(template_id)
        entries = self._manifests()
        for entry in entries:
            if (entry["manifest"].get("template") or {}).get("id") == tid:
                return entry["path"], entry["manifest"]
        return None, None

    def _page_map(self, repo, brand_id, menu=None):
        """product_id -> {template_id, page_name} via blueprint_slots."""
        sql = ("SELECT t.id AS template_id, bs.product_id, bs.page_name"
               " FROM blueprint_slots bs JOIN templates t ON t.id=bs.template_id"
               " WHERE bs.product_id IS NOT NULL AND (t.brand_id=? OR t.brand_id IS NULL)")
        params = [brand_id]
        if menu:
            sql += " AND t.menu_type=?"
            params.append(menu)
        sql += " ORDER BY t.id, bs.id"
        mapping = {}
        for row in repo.conn.execute(sql, params):
            mapping.setdefault(row["product_id"], {"template_id": row["template_id"],
                                                   "page_name": row["page_name"]})
        return mapping

    def _serialize(self, record, price_map, page_map, variant_code):
        final = record["final_price"]
        compare = price_map.get((record["product_id"], record["price_label"]))
        delta = None
        if final is not None and compare is not None:
            delta = str(_decimal(final, Decimal("0")) - compare)
        page = page_map.get(record["product_id"]) or {}
        return {
            "row_index": None,
            "product_price_id": record["product_price_id"],
            "product_id": record["product_id"],
            "brand_code": record.get("brand_code"),
            "category_code": variant_code,
            "price_label": record["price_label"],
            "display_name": record["display_name"],
            "portion": record["portion"],
            "section": record["section"] or "",
            "menu_type": record["menu_type"],
            "page_name": page.get("page_name"),
            "template_id": page.get("template_id"),
            "base_price": record["current_price"],
            "active_price": final,
            "compare_price": None if compare is None else str(compare),
            "delta": delta,
            "active": bool(record["active_in_variant"]),
        }

    def _row_by_id(self, repo, product_price_id, page_map=None):
        row = repo.conn.execute(
            "SELECT pp.id AS product_price_id, pp.product_id, pp.price_label,"
            " pp.current_price, pp.final_price, pp.active_in_variant,"
            " p.display_name, p.portion, p.section, p.menu_type,"
            " v.code AS variant_code, b.code AS brand_code"
            " FROM product_prices pp JOIN products p ON p.id=pp.product_id"
            " JOIN variants v ON v.id=pp.variant_id JOIN brands b ON b.id=p.brand_id"
            " WHERE pp.id=?", (int(product_price_id),)).fetchone()
        if row is None:
            return None
        pages = page_map if page_map is not None else {}
        return self._serialize(dict(row), {}, pages, row["variant_code"])

    def _backup_db(self, label: str) -> str:
        out_dir = os.path.join(self.workspace_dir, "backups")
        os.makedirs(out_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        path = os.path.join(out_dir, "%s_%s.sqlite" % (stamp, _slug(label)))
        tmp = path + ".tmp"
        src = sqlite3.connect(Path(self.db_path).as_uri() + "?mode=ro", uri=True)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.replace(tmp, path)
        return path

    # ------------------------------------------------------------------ #
    # Bootstrap / catalogo                                                #
    # ------------------------------------------------------------------ #
    @_guard
    def get_bootstrap(self) -> dict:
        repo = self._repo()
        try:
            brands = [dict(r) for r in repo.conn.execute("SELECT * FROM brands ORDER BY id")]
            variants = [dict(r) for r in repo.conn.execute("SELECT * FROM variants ORDER BY id")]
            menus = [r["menu_type"] for r in repo.conn.execute(
                "SELECT DISTINCT menu_type FROM products WHERE menu_type IS NOT NULL"
                " AND menu_type!='' ORDER BY menu_type")]
            templates = []
            compiled = {}
            for entry in self._manifests():
                tid = (entry["manifest"].get("template") or {}).get("id")
                if tid is not None:
                    compiled[int(tid)] = entry
            for row in repo.conn.execute("SELECT * FROM templates ORDER BY id"):
                item = dict(row)
                entry = compiled.get(int(row["id"]))
                item["compiled"] = entry is not None
                item["compiled_manifest"] = entry["path"] if entry else None
                item["compiled_pages"] = len(entry["manifest"].get("pages") or []) if entry else 0
                item.pop("metadata_json", None)
                templates.append(item)
        finally:
            repo.close()

        categories = {}
        for variant in variants:
            categories.setdefault(variant["brand_id"], []).append(variant)
        active_brand = brands[0] if brands else None
        try:
            doc = doctor.run_doctor(self.workspace_dir, db_path=self.db_path)
            doctor_summary = {"ok": doc["ok"], "errors": doc["errors"],
                              "warnings": doc["warnings"], "counts": doc["counts"]}
        except Exception as exc:
            doctor_summary = {"ok": False, "errors": [str(exc)], "warnings": [], "counts": {}}

        return {
            "ok": True,
            "branding": branding.load_branding(self.workspace_dir),
            "brands": brands,
            "active_brand": active_brand,
            "categories": categories.get(active_brand["id"], []) if active_brand else [],
            "categories_by_brand": {str(k): v for k, v in categories.items()},
            "menus": menus or ["desayunos", "comidas", "bebidas"],
            "templates": templates,
            "doctor": doctor_summary,
            "settings": self._settings(),
            "workspace": self.workspace_dir,
            "db_path": self.db_path,
            "icc_profiles": IP.list_available_profiles(),
        }

    @_guard
    def list_icc_profiles(self) -> dict:
        """Los 5 perfiles CMYK curados para soft-proofing en el preview."""
        profiles = IP.list_available_profiles()
        return {"ok": True, "count": len(profiles),
                "icc_profiles": profiles, "profiles": profiles}

    @_guard
    def list_sheet_rows(self, brand_code: str, category_code: str, menu: str | None = None,
                        compare_category_code: str | None = None,
                        query: str | None = None) -> dict:
        repo = self._repo()
        try:
            brand = self._brand(repo, brand_code)
            if brand is None:
                return {"ok": False, "error": "marca inexistente: %s" % brand_code}
            variant = self._variant(repo, brand["id"], category_code)
            if variant is None:
                return {"ok": False, "error": "categoria inexistente: %s" % category_code}
            compare = self._variant(repo, brand["id"], compare_category_code) \
                if compare_category_code else None

            sql = ("SELECT pp.id AS product_price_id, pp.product_id, pp.price_label,"
                   " pp.current_price, pp.final_price, pp.active_in_variant,"
                   " p.display_name, p.portion, p.section, p.menu_type,"
                   " v.code AS variant_code, b.code AS brand_code"
                   " FROM product_prices pp JOIN products p ON p.id=pp.product_id"
                   " JOIN variants v ON v.id=pp.variant_id JOIN brands b ON b.id=p.brand_id"
                   " WHERE pp.variant_id=? AND p.brand_id=?")
            params = [variant["id"], brand["id"]]
            if menu and _norm(menu) not in ("all", "todas", "todos"):
                sql += " AND p.menu_type=?"
                params.append(menu)
            sql += " ORDER BY p.menu_type, p.section, p.display_name, pp.id"
            records = [dict(r) for r in repo.conn.execute(sql, params)]

            compare_prices = {}
            if compare is not None:
                compare_prices = {
                    (r["product_id"], r["price_label"]): _decimal(r["final_price"])
                    for r in repo.conn.execute(
                        "SELECT product_id, price_label, final_price FROM product_prices"
                        " WHERE variant_id=?", (compare["id"],))}

            page_map = self._page_map(repo, brand["id"], menu if menu and _norm(menu)
                                      not in ("all", "todas", "todos") else None)
            needle = _norm(query)
            items = []
            for record in records:
                item = self._serialize(record, compare_prices, page_map, variant["code"])
                if needle:
                    hay = _norm(" ".join(str(item[k] or "") for k in
                                         ("display_name", "section", "portion",
                                          "active_price", "base_price")))
                    if needle not in hay:
                        continue
                item["row_index"] = len(items)
                items.append(item)
            return {"ok": True, "brand_code": brand["code"],
                    "category_code": variant["code"], "menu": menu,
                    "compare_category_code": compare["code"] if compare else None,
                    "count": len(items), "rows": items}
        finally:
            repo.close()

    @_guard
    def edit_cell(self, product_price_id: int, value_or_formula, rule: str | None = None) -> dict:
        repo = self._repo()
        try:
            row = repo.conn.execute(
                "SELECT pp.final_price, pp.current_price, v.code AS variant_code"
                " FROM product_prices pp JOIN variants v ON v.id=pp.variant_id"
                " WHERE pp.id=?", (int(product_price_id),)).fetchone()
            if row is None:
                return {"ok": False, "error": "precio inexistente: %s" % product_price_id}
            base = _decimal(row["final_price"]) or _decimal(row["current_price"])
            new_price = _evaluate(value_or_formula, base)
            if new_price < 0:
                raise ValueError("el precio no puede ser negativo")
            rule = rule or "none"
            if rule not in RULES:
                raise ValueError("regla de redondeo desconocida: %s" % rule)
            result = repo.set_manual_price(int(product_price_id), new_price,
                                           note="Edicion manual desde hoja de precios",
                                           rounding_rule=rule)
            page_map = self._page_map(repo, repo.conn.execute(
                "SELECT brand_id FROM products WHERE id=(SELECT product_id FROM"
                " product_prices WHERE id=?)", (int(product_price_id),)).fetchone()["brand_id"],
                None)
            updated = self._row_by_id(repo, product_price_id, page_map)
            return {"ok": True, "batch_id": result["batch_id"],
                    "product_price_id": int(product_price_id),
                    "old_price": result["old_price"], "new_price": result["new_price"],
                    "change_type": result["change_type"], "row": updated}
        finally:
            repo.close()

    @_guard
    def preview_paste(self, raw_text: str, brand_code: str, category_code: str,
                      menu: str | None = None, start_row: int = 0) -> dict:
        rows = self.list_sheet_rows(brand_code, category_code, menu=menu)
        if not rows.get("ok"):
            return rows
        items = rows["rows"]
        start = max(0, int(start_row or 0))
        matches, errors = [], []
        line_no = 0
        for raw in str(raw_text or "").splitlines():
            if not raw.strip():
                continue
            line_no += 1
            cells = [c.strip() for c in raw.split("\t")]
            value = next((c for c in reversed(cells) if c != ""), "")
            index = start + line_no - 1
            if index >= len(items):
                errors.append("fila %d: no hay producto en la hoja" % (index + 1))
                continue
            row = items[index]
            try:
                new_price = _evaluate(value, _decimal(row["active_price"]))
                matches.append({
                    "row_index": row["row_index"],
                    "product_price_id": row["product_price_id"],
                    "product_id": row["product_id"],
                    "display_name": row["display_name"],
                    "old_price": row["active_price"],
                    "new_price": str(new_price),
                    "delta": str(new_price - (_decimal(row["active_price"]) or Decimal("0"))),
                    "valid": True,
                })
            except Exception as exc:
                matches.append({"row_index": row["row_index"],
                                "product_price_id": row["product_price_id"],
                                "display_name": row["display_name"],
                                "valid": False, "error": str(exc)})
                errors.append("fila %d: %s" % (index + 1, exc))
        return {"ok": True, "count": len(matches),
                "valid_count": sum(1 for m in matches if m.get("valid")),
                "matches": matches, "errors": errors}

    @_guard
    def apply_paste(self, matches) -> dict:
        if not isinstance(matches, list):
            raise ValueError("matches debe ser una lista")
        backup = self._backup_db("pre_paste")
        repo = self._repo()
        applied = []
        try:
            repo.conn.execute("BEGIN IMMEDIATE")
            batch_id = repo.create_batch(
                "paste", "Pegado desde hoja de precios",
                {"source": "webview_paste", "count": len(matches),
                 "backup": os.path.basename(backup)})
            for match in matches:
                if not isinstance(match, dict) or not match.get("valid", True):
                    continue
                price_id = match.get("product_price_id")
                if price_id is None:
                    continue
                new_price = _decimal(match.get("new_price"))
                if new_price is None:
                    continue
                before = repo.conn.execute(
                    "SELECT * FROM product_prices WHERE id=?", (int(price_id),)).fetchone()
                if before is None:
                    continue
                before = dict(before)
                repo.update_price(int(price_id), final_price=new_price)
                after = dict(repo.conn.execute(
                    "SELECT * FROM product_prices WHERE id=?", (int(price_id),)).fetchone())
                change = "unchanged"
                old = _decimal(before["final_price"])
                if old is not None and new_price > old:
                    change = "increased"
                elif old is not None and new_price < old:
                    change = "decreased"
                repo.record_history(batch_id, int(price_id), before, after, change)
                applied.append({"product_price_id": int(price_id),
                                "old_price": before["final_price"],
                                "new_price": str(new_price)})
            repo.conn.commit()
        except Exception:
            repo.conn.rollback()
            raise
        finally:
            repo.close()
        return {"ok": True, "batch_id": batch_id, "applied": len(applied),
                "backup_path": backup, "changes": applied}

    @_guard
    def bulk_adjust(self, brand_code: str, category_code: str, menu: str, mode: str,
                    amount, rule: str | None = None, dry_run: bool = True) -> dict:
        repo = self._repo()
        try:
            brand = self._brand(repo, brand_code)
            variant = self._variant(repo, brand["id"], category_code) if brand else None
            if brand is None or variant is None:
                return {"ok": False, "error": "marca/categoria inexistente"}
            rule = rule or DEFAULT_RULE
            if rule not in RULES:
                raise ValueError("regla de redondeo desconocida: %s" % rule)
            mode = str(mode or "percent").lower()
            if mode not in ("percent", "fixed"):
                raise ValueError("mode debe ser 'percent' o 'fixed'")
            value = Decimal(str(amount).strip().replace("%", ""))
            filter_spec = {"brand": brand["code"], "variant": variant["code"]}
            if menu and _norm(menu) not in ("all", "todas", "todos"):
                filter_spec["menu"] = menu
            if mode == "percent":
                report = repo.bulk_adjust_percent(filter_spec, value,
                                                  rounding_rule=rule,
                                                  dry_run=bool(dry_run))
            else:
                report = repo.bulk_adjust_fixed(filter_spec, value,
                                                rounding_rule=rule,
                                                dry_run=bool(dry_run))
            return {"ok": True, "mode": mode, "amount": str(value), **report}
        finally:
            repo.close()

    @_guard
    def undo_last_batch(self) -> dict:
        repo = self._repo()
        try:
            row = repo.conn.execute(
                "SELECT id FROM change_batches WHERE rolled_back_at IS NULL"
                " AND source_type!='rollback' ORDER BY id DESC LIMIT 1").fetchone()
            if row is None:
                return {"ok": True, "rolled_back": None,
                        "message": "No hay cambios pendientes de revertir"}
            batch_id = int(row["id"])
            rollback_id = repo.rollback_batch(batch_id)
            return {"ok": True, "rolled_back": batch_id,
                    "rollback_batch_id": rollback_id}
        finally:
            repo.close()

    @_guard
    def list_history(self) -> dict:
        repo = self._repo()
        try:
            items = []
            for row in repo.conn.execute(
                    "SELECT cb.*, (SELECT COUNT(*) FROM price_history h"
                    " WHERE h.batch_id=cb.id) changes FROM change_batches cb"
                    " ORDER BY cb.id DESC"):
                item = dict(row)
                try:
                    item["metadata"] = json.loads(item.get("metadata_json") or "{}")
                except ValueError:
                    item["metadata"] = {}
                item["can_rollback"] = (item["rolled_back_at"] is None
                                        and item["source_type"] != "rollback")
                items.append(item)
            return {"ok": True, "count": len(items), "items": items}
        finally:
            repo.close()

    # ------------------------------------------------------------------ #
    # Templates / preview                                                 #
    # ------------------------------------------------------------------ #
    @_guard
    def get_template_pages(self, template_id) -> dict:
        path, manifest = self._find_manifest(template_id)
        if path is None:
            return {"ok": False, "error": "plantilla sin paquete compilado: %s" % template_id}
        pages = []
        for index, page in enumerate(manifest.get("pages") or [], start=1):
            info = page.get("background_info") or {}
            pages.append({
                "index": index,
                "name": page.get("name"),
                "slug": page.get("slug"),
                "width": info.get("width") or manifest.get("width"),
                "height": info.get("height") or manifest.get("height"),
                "dpi": info.get("dpi") or manifest.get("dpi"),
                "price_layers": len(page.get("price_layers") or []),
            })
        return {"ok": True, "template_id": int(template_id),
                "template_name": (manifest.get("template") or {}).get("name"),
                "manifest_path": path, "pages": pages, "count": len(pages)}

    @_guard
    def render_preview(self, template_id, category_code: str, page_slug: str,
                       highlight_changes: bool = False,
                       icc_profile: str | None = None) -> dict:
        path, manifest = self._find_manifest(template_id)
        if path is None:
            return {"ok": False, "error": "plantilla sin paquete compilado: %s" % template_id}
        repo = self._repo()
        try:
            tpl = self._template_row(repo, template_id)
            variant = self._variant(repo, tpl["brand_id"], category_code)
            if variant is None:
                return {"ok": False, "error": "categoria inexistente: %s" % category_code}
            variant_id = variant["id"]
        finally:
            repo.close()
        return preview_engine.render_page_preview(
            path, self.db_path, variant_id, page_slug,
            highlight_changes=bool(highlight_changes), icc_profile=icc_profile)

    @_guard
    def get_guides(self, template_id, page_slug: str) -> dict:
        path, _manifest = self._find_manifest(template_id)
        if path is None:
            return {"ok": False, "error": "plantilla sin paquete compilado: %s" % template_id}
        return preview_engine.get_page_guides(path, page_slug)

    # ------------------------------------------------------------------ #
    # Export (solo formato; el motor interno es invisible al usuario)     #
    # ------------------------------------------------------------------ #
    @_guard
    def export_formats(self, template_ids, category_code: str,
                       formats: dict | None = None,
                       icc_profile: str = "Coated FOGRA39") -> dict:
        from autocarta.exporter import photoshop_exporter as PE
        from autocarta.exporter import post_validator as PV
        from autocarta.exporter import standalone_exporter as SE
        from autocarta.engines.ps_dialogs import ps_pids

        formats = dict(formats or {})
        want_jpg = bool(formats.get("jpg", True))
        want_highlight = bool(formats.get("highlight_changes", False))
        want_pdf = bool(formats.get("pdf_cmyk", True))
        want_editable = bool(formats.get("tif_editable", False))
        if not (want_jpg or want_highlight or want_pdf or want_editable):
            return {"ok": False, "error": "Selecciona al menos un formato de salida"}

        if isinstance(template_ids, (int, str)):
            template_ids = [template_ids]
        template_ids = [int(t) for t in template_ids or []]
        if not template_ids:
            return {"ok": False, "error": "Falta template_ids"}

        repo = self._repo()
        try:
            tpl_rows = [self._template_row(repo, tid) for tid in template_ids]
            brand = self._brand(repo, repo.conn.execute(
                "SELECT code FROM brands WHERE id=?",
                (tpl_rows[0]["brand_id"],)).fetchone()["code"])
            variant = self._variant(repo, tpl_rows[0]["brand_id"], category_code)
            if variant is None:
                return {"ok": False, "error": "categoria inexistente: %s" % category_code}
        finally:
            repo.close()

        try:
            doc = doctor.run_doctor(self.workspace_dir, db_path=self.db_path)
        except Exception as exc:
            doc = {"ok": False, "errors": [str(exc)], "warnings": [], "counts": {}}

        if want_editable and ps_pids():
            return {"ok": False, "error": "Cierra Photoshop antes de exportar el TIFF editable"}
        if want_editable:
            from autocarta.engines.photoshop_bridge import PS_EXE
            if not os.path.isfile(PS_EXE):
                return {"ok": False, "error": "Photoshop no está instalado en esta PC"}

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base_name = "%s_%s_%s" % (stamp, _slug(brand["code"] if brand else "marca"),
                                  _slug(category_code))
        out_dir = os.path.join(self.exports_root, base_name)
        suffix = 1
        while os.path.exists(out_dir) or os.path.exists(out_dir + ".tmp"):
            suffix += 1
            out_dir = os.path.join(self.exports_root, "%s_%d" % (base_name, suffix))
        staging = out_dir + ".tmp"
        os.makedirs(staging, exist_ok=True)

        t0 = time.perf_counter()
        files, errors, reports = [], [], []
        try:
            for trow in tpl_rows:
                tid = int(trow["id"])
                path, manifest = self._find_manifest(tid)
                if path is None and not want_editable:
                    errors.append("%s: sin paquete compilado" % trow["name"])
                    continue
                if want_editable:
                    master = workspace.resolve_template_path(
                        trow, self._settings().get("masters_root"))
                    if not master.get("exists"):
                        errors.append("%s: maestro no vinculado" % trow["name"])
                        continue
                    compiled_dir = os.path.dirname(path) if path else os.path.join(
                        self.compiled_root, _slug(trow["name"]))
                    report = PE.export_updated_tiff(
                        master["path"], self.db_path, tid, staging,
                        compiled_dir=compiled_dir, variant_id=variant["id"],
                        actions={"compile_backgrounds": True,
                                 "save_editable_tiff": True,
                                 "clean_legacy_groups": True,
                                 "export_review_jpg": want_jpg,
                                 "export_print_pdf": want_pdf,
                                 "apply_edits": True,
                                 "export_originals": False})
                    reports.append(("photoshop", trow, report))
                    if report.get("editable_tiff"):
                        files.append({"type": "editable_tiff",
                                      "path": report["editable_tiff"]})
                    continue

                data = json.loads(json.dumps(manifest))
                base = os.path.dirname(path)
                data["compiled_dir"] = base
                data.setdefault("template", {})["variant_id"] = variant["id"]
                wanted_slugs = formats.get("page_slugs")
                if isinstance(wanted_slugs, (list, tuple)) and wanted_slugs:
                    wanted_set = {str(s).strip().lower() for s in wanted_slugs if s}
                    filtered_pages = [
                        p for p in (data.get("pages") or [])
                        if str(p.get("slug") or "").strip().lower() in wanted_set
                        or str(p.get("name") or "").strip().lower() in wanted_set
                    ]
                    if filtered_pages:
                        data["pages"] = filtered_pages
                for page in data.get("pages") or []:
                    bg = page.get("background") or page.get("background_path") or ""
                    page["background_path"] = bg if os.path.isabs(str(bg)) \
                        else os.path.join(base, str(bg))
                opts = SE.ExportOptions(
                    export_review_jpg=want_jpg,
                    highlight_changes=want_highlight,
                    export_print_pdf=want_pdf,
                    export_flat_tiff=False,
                    jpg_quality=92,
                    ascii_arrow=True,
                    target_icc_profile=None
                    if _norm(icc_profile) in ("", "original", "none") else icc_profile,
                )
                report = SE.export_from_manifest(data, self.db_path, staging, opts)
                reports.append(("standalone", trow, report))
                files.extend(report.files)
        except Exception as exc:
            errors.append(str(exc))

        if errors and not files:
            shutil.rmtree(staging, ignore_errors=True)
            return {"ok": False, "error": "; ".join(errors), "out_dir": None,
                    "files": [], "qa_ok": False,
                    "elapsed_s": round(time.perf_counter() - t0, 3),
                    "errors": errors, "doctor": doc}

        qa_ok, qa_errors = True, []
        for _engine, trow, report in reports:
            if _engine != "standalone":
                continue
            jpgs = [f["path"] for f in report.files if f["type"] == "review_jpg"]
            if jpgs and want_jpg:
                res = PV.validate_review_jpgs(jpgs, report.pages)
                if not res["ok"]:
                    qa_ok = False
                    qa_errors.extend(res["errors"])
            for f in report.files:
                if f["type"] == "print_pdf" and want_pdf:
                    expected_icc = None
                    if _norm(icc_profile) not in ("", "original", "none"):
                        expected_icc = str(icc_profile).split("(")[0].strip().split()[-1]
                        if "fogra39" in _norm(icc_profile):
                            expected_icc = "FOGRA39"
                        elif "fogra51" in _norm(icc_profile):
                            expected_icc = "FOGRA51"
                        elif "gracol" in _norm(icc_profile):
                            expected_icc = "GRACoL"
                        elif "swop" in _norm(icc_profile):
                            expected_icc = "SWOP"
                        elif "japan" in _norm(icc_profile):
                            expected_icc = "Japan"
                    res = PV.validate_pdf_cmyk(
                        f["path"], report.pages, expected_dpi=300.0,
                        expected_icc_contains=expected_icc)
                    if not res["ok"]:
                        qa_ok = False
                        qa_errors.extend(res["errors"])
        if qa_errors:
            errors.extend(qa_errors)

        os.replace(staging, out_dir)
        staging_abs = os.path.abspath(staging)
        file_list = []
        for item in files:
            path = os.path.abspath(str(item["path"]))
            if path.startswith(staging_abs):
                path = os.path.join(out_dir, path[len(staging_abs):].lstrip("\\/"))
            file_list.append({**{k: v for k, v in item.items() if k != "path"},
                              "path": path,
                              "size": os.path.getsize(path) if os.path.isfile(path) else 0,
                              "exists": os.path.isfile(path)})
        if not file_list:
            for base, dirs, names in os.walk(out_dir):
                for name in sorted(names):
                    full = os.path.join(base, name)
                    if name.lower().endswith((".jpg", ".jpeg", ".pdf", ".tif", ".tiff")):
                        file_list.append({"type": "file", "path": full,
                                          "size": os.path.getsize(full), "exists": True})
        if not file_list or any(not f["exists"] or not f["size"] for f in file_list):
            qa_ok = False
            errors.append("archivos de salida faltantes o vacios")

        return {"ok": qa_ok and not errors, "out_dir": out_dir, "files": file_list,
                "qa_ok": qa_ok, "elapsed_s": round(time.perf_counter() - t0, 3),
                "errors": errors, "doctor": {"ok": doc.get("ok"),
                                             "errors": doc.get("errors"),
                                             "warnings": doc.get("warnings")}}

    # ------------------------------------------------------------------ #
    # Diagnostico / respaldo / pickers                                    #
    # ------------------------------------------------------------------ #
    @_guard
    def run_doctor(self) -> dict:
        report = doctor.run_doctor(self.workspace_dir, db_path=self.db_path)
        return {"ok": True, **report}

    @_guard
    def rebind_masters_folder(self, folder_path: str) -> dict:
        return {"ok": True, **workspace.rebind_masters_folder(
            self.db_path, folder_path, self.workspace_dir)}

    @_guard
    def export_diagnostic_zip(self) -> dict:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = os.path.join(self.workspace_dir, "backups",
                           "diagnostico_%s.zip" % stamp)
        result = doctor.export_diagnostic_zip(self.workspace_dir, out, db_path=self.db_path)
        return {"ok": True, "zip": result["zip"], "entries": result["entries"]}

    @_guard
    def backup_workspace_zip(self) -> dict:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out = os.path.join(self.workspace_dir, "backups",
                           "workspace_%s.zip" % stamp)
        result = workspace.backup_workspace_zip(self.workspace_dir, out)
        return {"ok": True, **result}

    def _dialog(self, kind: str, file_types=None):
        if self.window is None:
            return {"ok": False, "error": "Sin ventana WebView2 (modo headless)"}
        try:
            import webview
        except ImportError:
            return {"ok": False, "error": "pywebview no disponible"}
        if kind == "folder":
            dialog = getattr(webview, "FOLDER_DIALOG", None)
            if dialog is None:
                dialog = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
            if dialog is None:
                return {"ok": False, "error": "pywebview sin selector de carpetas"}
            result = self.window.create_file_dialog(dialog)
        else:
            dialog = getattr(webview, "OPEN_DIALOG", None)
            if dialog is None:
                dialog = getattr(getattr(webview, "FileDialog", None), "OPEN", None)
            if dialog is None:
                return {"ok": False, "error": "pywebview sin selector de archivos"}
            result = self.window.create_file_dialog(
                dialog, allow_multiple=False, file_types=file_types
                or ("Excel (*.xlsx;*.xls)", "Todos los archivos (*.*)"))
        if not result:
            return {"ok": False, "error": "Seleccion cancelada"}
        path = result[0] if isinstance(result, (list, tuple)) else result
        return {"ok": True, "path": str(path)}

    @_guard
    def pick_folder(self) -> dict:
        return self._dialog("folder")

    @_guard
    def pick_excel_file(self) -> dict:
        return self._dialog("file", file_types=("Excel (*.xlsx;*.xls)", "Todos los archivos (*.*)"))

    @_guard
    def pick_design_file(self) -> dict:
        return self._dialog(
            "file",
            file_types=(
                "Diseños (*.psd;*.psb;*.tif;*.tiff;*.ai)",
                "Photoshop (*.psd;*.psb;*.tif;*.tiff)",
                "Illustrator (*.ai)",
                "Todos los archivos (*.*)",
            ),
        )

    # ------------------------------------------------------------------ #
    # Complementos enlazados / Ortografía / Onboarding universal / .ai    #
    # ------------------------------------------------------------------ #
    @_guard
    def list_global_complements(self, brand_code: str, category_code: str,
                                menu: str | None = None) -> dict:
        from autocarta import globals_link
        menu_arg = None if not menu or _norm(menu) in ("all", "todas", "todos") else menu
        return globals_link.detect_global_complements(
            self.db_path, brand_code, category_code,
            menu_type=menu_arg, compiled_root=self.compiled_root,
        )

    @_guard
    def update_global_complement_price(self, group_key: str, brand_code: str,
                                       category_code: str, new_price,
                                       menu: str | None = None,
                                       rounding_rule: str = "none") -> dict:
        from autocarta import globals_link
        menu_arg = None if not menu or _norm(menu) in ("all", "todas", "todos") else menu
        return globals_link.update_global_complement_price(
            self.db_path, group_key, brand_code, category_code, new_price,
            menu_type=menu_arg, rounding_rule=rounding_rule or "none",
            compiled_root=self.compiled_root,
        )

    @_guard
    def check_dish_spelling(self, rows: list) -> dict:
        from autocarta import spellcheck
        if not isinstance(rows, list):
            return {"ok": True, "total": 0, "flagged_count": 0, "by_product_id": {}}
        report = spellcheck.check_dish_batch(rows, name_key="display_name")
        by_pid = {}
        for idx, res in (report.get("by_index") or {}).items():
            try:
                pid = rows[int(idx)].get("product_id")
            except (IndexError, ValueError, AttributeError):
                pid = None
            if pid is not None:
                by_pid[pid] = res
        return {
            "ok": True,
            "total": report.get("total", len(rows)),
            "flagged_count": report.get("flagged_count", 0),
            "by_product_id": by_pid,
        }

    @_guard
    def preview_excel_columns(self, xlsx_path: str, sheet_name: str | None = None) -> dict:
        from autocarta import onboarding
        return onboarding.preview_excel_columns(xlsx_path, sheet_name=sheet_name)

    @_guard
    def import_universal_excel(self, xlsx_path: str, brand_code: str, category_code: str,
                               name_col: str, price_col: str,
                               sheet_name: str | None = None,
                               menu: str | None = None, dry_run: bool = True) -> dict:
        from autocarta import onboarding
        menu_arg = None if not menu or _norm(menu) in ("all", "todas", "todos") else menu
        return onboarding.import_universal_excel(
            xlsx_path, self.db_path, brand_code, category_code,
            name_col, price_col, sheet_name=sheet_name,
            menu_type=menu_arg, dry_run=bool(dry_run),
        )

    @_guard
    def import_new_design_file(self, file_path: str, brand_name: str | None = None,
                               category_name: str | None = None,
                               menu_type: str | None = None) -> dict:
        if str(file_path or "").lower().endswith(".ai"):
            from autocarta.engines import illustrator_bridge
            info = illustrator_bridge.inspect_ai_document(file_path, use_illustrator=False)
            return {
                "ok": bool(info.get("ok", True)),
                "format": "ai",
                "file_path": file_path,
                "artboards": info.get("artboards") or info.get("pages") or [],
                "prices_detected": len(info.get("price_tokens") or []),
                "illustrator_installed": bool(illustrator_bridge.find_illustrator_exe()),
                "details": info,
            }
        from autocarta import onboarding
        return onboarding.import_new_design_file(
            file_path, self.db_path,
            brand_name=brand_name, category_name=category_name, menu_type=menu_type,
        )

    @_guard
    def export_excel_from_catalog(self, brand_code: str, menu: str | None = None) -> dict:
        from autocarta import onboarding
        os.makedirs(self.exports_root, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        fname = f"Excel_Maestro_{_slug(brand_code)}_{stamp}.xlsx"
        out_path = os.path.join(self.exports_root, fname)
        menu_arg = None if not menu or _norm(menu) in ("all", "todas", "todos") else menu
        return onboarding.export_excel_from_catalog(
            self.db_path, brand_code, out_path, menu_type=menu_arg,
        )
