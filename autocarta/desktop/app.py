"""[LEGADO — no agregar funciones nuevas aquí; la app activa usa desktop_main.py + webview_bridge.py]

AutoCarta Portable: ventana principal tkinter/ttk (100% nativa, 0 puertos).

Separacion de responsabilidades:
  * ``DesktopController``: toda la logica (BD, importacion, exportacion,
    configuracion) sin tocar tkinter; testeable en headless.
  * ``AutoCartaApp``: las 5 pestanas + barra de seguridad + visor de paginas.

Ningun archivo de este paquete importa servidores ni abre sockets; las
escrituras pasan por ``autocarta.safety`` y viven dentro de ``workspace_dir``.
"""
from __future__ import annotations

import json
import os
import queue
import re
import sqlite3
import sys
import threading
import time
import zipfile
from decimal import Decimal, InvalidOperation

from .. import safety
from ..db import status as DBS
from ..db.repository import CatalogRepository
from ..pricing import DEFAULT_RULE, RULES
from . import settings as SETTINGS

_PS_JOB_LOCK = threading.Lock()

MENU_LABELS = {"Todas": None, "Desayunos": "desayunos",
               "Comidas": "comidas", "Bebidas": "bebidas"}
RULE_LABELS = {"psychological_mvc": "Psicologico MVC", "none": "Sin redondeo",
               "ceil": "Hacia arriba", "nearest": "Mas cercano",
               "multiple_5": "Multiplos de 5"}
ICC_CHOICES = ["Coated FOGRA39", "Original", "Japan Web Coated (Ad)"]

PS_OPEN_MSG = (
    "Cierra Photoshop primero o guarda tu trabajo antes de ejecutar el lote "
    "automático (por seguridad AutoCarta nunca cierra tu Photoshop abierto).")


def _dedup_dirs(dirs) -> list[str]:
    out, seen = [], set()
    for d in dirs:
        key = os.path.normcase(os.path.abspath(d))
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _portable_icc_dirs(workspace_dir) -> list[str]:
    """Carpetas donde buscar perfiles ICC portables (exe, _internal, _MEIPASS)."""
    dirs = [os.path.join(workspace_dir, "assets", "icc")]
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        dirs.append(os.path.join(exe_dir, "assets", "icc"))
        dirs.append(os.path.join(exe_dir, "_internal", "autocarta", "assets", "icc"))
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(os.path.join(meipass, "autocarta", "assets", "icc"))
            dirs.append(os.path.join(meipass, "assets", "icc"))
    else:
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        dirs.append(os.path.join(root, "autocarta", "assets", "icc"))
    return _dedup_dirs(dirs)


def _portable_jsx_dirs(workspace_dir) -> list[str]:
    """Carpetas donde buscar los .jsx empaquetados si la ruta de desarrollo no existe."""
    dirs = [os.path.join(workspace_dir, "assets", "jsx")]
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        dirs.append(os.path.join(exe_dir, "assets", "jsx"))
        dirs.append(os.path.join(exe_dir, "_internal", "autocarta", "engines", "jsx"))
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            dirs.append(os.path.join(meipass, "autocarta", "engines", "jsx"))
            dirs.append(os.path.join(meipass, "assets", "jsx"))
    return _dedup_dirs(dirs)


def fmt_price(value) -> str:
    if value is None or value == "":
        return "—"
    try:
        return f"{Decimal(str(value)):.2f}"
    except (InvalidOperation, ValueError):
        return str(value)


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_") or "carta"


class DesktopController:
    """Logica de la app sin dependencia de tkinter (testeable en headless)."""

    def __init__(self, db_path: str, workspace_dir: str, compiled_root=None):
        self.db_path = os.path.abspath(str(db_path))
        self.workspace_dir = os.path.abspath(str(workspace_dir))
        for sub in ("data", "compiled", "exports", "backups"):
            os.makedirs(os.path.join(self.workspace_dir, sub), exist_ok=True)
        self.settings = SETTINGS.load_settings(self.workspace_dir)
        self.exports_root = self.settings["exports_dir"]
        os.makedirs(self.exports_root, exist_ok=True)
        if compiled_root is None:
            local = os.path.join(self.workspace_dir, "compiled")
            if getattr(sys, "frozen", False):
                compiled_root = local
            else:
                project = os.path.join(self.project_root(), "out", "phase3", "compiled")
                compiled_root = local if os.path.isdir(local) and os.listdir(local) else project
        self.compiled_root = os.path.abspath(str(compiled_root))
        self.backups_dir = os.path.join(self.workspace_dir, "backups")
        self.brand_code = self.settings.get("brand") or "MVC"
        self.variant_code = self.settings.get("variant") or "Puebla"

    @staticmethod
    def project_root() -> str:
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    def _repo(self) -> CatalogRepository:
        return CatalogRepository(self.db_path)

    def backup(self) -> str:
        return safety.auto_backup_db(self.db_path, self.backups_dir)

    # ------------------------------------------------------------------ #
    # Marca / sucursal                                                    #
    # ------------------------------------------------------------------ #
    def brands(self) -> list[str]:
        repo = self._repo()
        try:
            return [r["code"] for r in repo.conn.execute("SELECT code FROM brands ORDER BY id")]
        finally:
            repo.close()

    def variants(self, brand_code=None) -> list[str]:
        repo = self._repo()
        try:
            return [r["code"] for r in repo.conn.execute(
                "SELECT v.code FROM variants v JOIN brands b ON b.id=v.brand_id "
                "WHERE b.code=? ORDER BY v.id", (brand_code or self.brand_code,))]
        finally:
            repo.close()

    def set_brand_variant(self, brand_code: str, variant_code=None):
        self.brand_code = brand_code
        codes = self.variants(brand_code)
        self.variant_code = variant_code if variant_code in codes else (codes[0] if codes else "")
        self.settings["brand"] = self.brand_code
        self.settings["variant"] = self.variant_code

    def _variant_id(self, conn, variant_code=None):
        row = conn.execute(
            "SELECT v.id FROM variants v JOIN brands b ON b.id=v.brand_id "
            "WHERE b.code=? AND v.code=?",
            (self.brand_code, variant_code or self.variant_code)).fetchone()
        return row["id"] if row else None

    # ------------------------------------------------------------------ #
    # Hoja de precios                                                     #
    # ------------------------------------------------------------------ #
    def prices_rows(self, menu=None, section=None, q=None, include_inactive=False) -> list[dict]:
        repo = self._repo()
        try:
            spec = {"brand": self.brand_code, "variant": self.variant_code,
                    "include_inactive": include_inactive}
            if menu:
                spec["menu"] = menu
            if section:
                spec["section"] = section
            rows = [dict(r) for r in repo.iter_filtered_prices(spec)]
            ids = sorted({r["product_id"] for r in rows})
            if ids:
                marks = ",".join("?" * len(ids))
                pmap = {r["id"]: dict(r) for r in repo.conn.execute(
                    f"SELECT id, portion, notes, is_active FROM products WHERE id IN ({marks})",
                    ids)}
                for r in rows:
                    r.update(pmap.get(r["product_id"], {}))
        finally:
            repo.close()
        if q:
            needle = q.casefold()
            rows = [r for r in rows if needle in (r["display_name"] or "").casefold()
                    or needle in (r["canonical_name"] or "").casefold()
                    or needle in (r["section"] or "").casefold()]
        for r in rows:
            cur, fin = r.get("current_price"), r.get("final_price")
            r["difference"] = (str(Decimal(fin) - Decimal(cur))
                               if cur is not None and fin is not None else None)
        return rows

    def edit_price(self, product_price_id: int, new_price, rule=None) -> dict:
        cleaned = DBS.parse_price_input(new_price)
        repo = self._repo()
        try:
            return repo.set_manual_price(int(product_price_id), cleaned,
                                         rounding_rule=rule or self.settings["rounding_rule"])
        finally:
            repo.close()

    def _bulk_filters(self, menu=None, section=None, include_inactive=False) -> dict:
        spec = {"brand": self.brand_code, "variant": self.variant_code,
                "include_inactive": include_inactive}
        if menu:
            spec["menu"] = menu
        if section:
            spec["section"] = section
        return spec

    def bulk_preview(self, percent=None, delta=None, rule=None, **filters) -> dict:
        repo = self._repo()
        try:
            rule = rule or self.settings["rounding_rule"]
            spec = self._bulk_filters(**filters)
            if percent is not None:
                return repo.bulk_adjust_percent(spec, percent, rule, dry_run=True)
            return repo.bulk_adjust_fixed(spec, delta, rule, dry_run=True)
        finally:
            repo.close()

    def bulk_apply(self, percent=None, delta=None, rule=None, **filters) -> dict:
        self.backup()
        repo = self._repo()
        try:
            rule = rule or self.settings["rounding_rule"]
            spec = self._bulk_filters(**filters)
            if percent is not None:
                return repo.bulk_adjust_percent(spec, percent, rule, dry_run=False)
            return repo.bulk_adjust_fixed(spec, delta, rule, dry_run=False)
        finally:
            repo.close()

    def batches(self) -> list[dict]:
        repo = self._repo()
        try:
            return [dict(r) for r in repo.conn.execute(
                "SELECT cb.*, (SELECT COUNT(*) FROM price_history h WHERE h.batch_id=cb.id) "
                "AS changes FROM change_batches cb ORDER BY cb.id DESC")]
        finally:
            repo.close()

    def rollback(self, batch_id: int) -> dict:
        self.backup()
        repo = self._repo()
        try:
            try:
                rb_id = repo.rollback_batch(int(batch_id))
            except ValueError as exc:
                if "ya fue revertido" in str(exc):
                    raise ValueError(
                        "Ese lote ya fue revertido; no se puede deshacer dos veces.") from exc
                raise
            return {"rolled_back_batch_id": int(batch_id), "rollback_batch_id": rb_id}
        finally:
            repo.close()

    # ------------------------------------------------------------------ #
    # Matriz / altas / bajas                                              #
    # ------------------------------------------------------------------ #
    def matrix(self, menu=None, section=None, q=None, include_inactive=False) -> dict:
        return DBS.get_branch_matrix(self.db_path, self.brand_code, menu, section, q,
                                     include_inactive)

    def set_variant_active(self, product_id: int, variant_code: str, active: bool) -> dict:
        return DBS.set_variant_active(self.db_path, product_id, variant_code, active)

    def create_product(self, menu_type, section, display_name, portion="", notes="",
                       prices_by_variant=None) -> dict:
        return DBS.create_product_with_prices(
            self.db_path, self.brand_code, menu_type, section, display_name,
            portion, notes, prices_by_variant)

    def set_product_active(self, product_id: int, active: bool) -> dict:
        return DBS.deactivate_product(self.db_path, product_id, active)

    # ------------------------------------------------------------------ #
    # Excel                                                               #
    # ------------------------------------------------------------------ #
    def excel_preview(self, xlsx_path: str, rule=None) -> dict:
        from ..excel.importer import preview_import
        return preview_import(xlsx_path, self.db_path, brand=self.brand_code,
                              rounding_rule=rule or self.settings["rounding_rule"]).to_dict()

    def excel_apply(self, xlsx_path: str, rule=None) -> dict:
        from ..excel.importer import apply_import
        self.backup()
        return apply_import(xlsx_path, self.db_path, brand=self.brand_code,
                            rounding_rule=rule or self.settings["rounding_rule"]).to_dict()

    # ------------------------------------------------------------------ #
    # Vinculos (blueprint)                                                #
    # ------------------------------------------------------------------ #
    def templates(self) -> list[dict]:
        from ..blueprint.store import BlueprintStore
        store = BlueprintStore(self.db_path)
        try:
            out = []
            for t in store.list_templates():
                stats = {r["status"]: r["n"] for r in store.conn.execute(
                    "SELECT status, COUNT(*) n FROM blueprint_slots "
                    "WHERE template_id=? GROUP BY status", (t["id"],))}
                t["stats"] = stats
                t["pending"] = stats.get("needs_confirmation", 0) + stats.get("unmatched", 0)
                out.append(t)
            return out
        finally:
            store.close()

    def slots(self, template_id: int, only_pending=False) -> list[dict]:
        from ..blueprint.store import BlueprintStore
        store = BlueprintStore(self.db_path)
        try:
            names = {r["id"]: r["display_name"] for r in store.conn.execute(
                "SELECT id, display_name FROM products")}
            vid = self._variant_id(store.conn)
            price_map = {}
            if vid is not None:
                price_map = {
                    r["product_id"]: r["final_price"]
                    for r in store.conn.execute(
                        "SELECT product_id, final_price FROM product_prices WHERE variant_id=?",
                        (vid,),
                    )
                }
            out = []
            for s in store.load_blueprint(int(template_id))["slots"]:
                if only_pending and s["status"] not in ("needs_confirmation", "unmatched"):
                    continue
                cands = []
                for c in (s.get("candidates_json") or [])[:3]:
                    pid = c.get("product_id")
                    cands.append({"product_id": pid,
                                  "name": names.get(pid, c.get("canonical_name", "?")),
                                  "confidence": c.get("confidence", 0.0),
                                  "price": price_map.get(pid)})
                suggested = (names.get(s.get("product_id"))
                             or (cands[0]["name"] if cands else "—"))
                out.append({
                    "slot_id": s["id"], "page_name": s["page_name"],
                    "matched_dish_text": s["matched_dish_text"],
                    "original_token": s["original_token"],
                    "suggested_name": suggested, "confidence": s["confidence"],
                    "status": s["status"], "product_id": s.get("product_id"),
                    "candidates": cands,
                })
            return out
        finally:
            store.close()

    def confirm_slot(self, slot_id: int, product_id: int) -> dict:
        from ..blueprint.store import BlueprintStore
        store = BlueprintStore(self.db_path)
        try:
            return store.confirm_slot(int(slot_id), int(product_id))
        finally:
            store.close()

    def ignore_slot(self, slot_id: int) -> dict:
        from ..blueprint.store import BlueprintStore
        store = BlueprintStore(self.db_path)
        try:
            return store.ignore_slot(int(slot_id))
        finally:
            store.close()

    def search_products(self, q: str, limit: int = 30) -> list[dict]:
        repo = self._repo()
        try:
            like = f"%{q}%"
            return [dict(r) for r in repo.conn.execute(
                "SELECT id, display_name, menu_type, section FROM products "
                "WHERE brand_id=(SELECT id FROM brands WHERE code=?) AND is_active=1 "
                "AND (display_name LIKE ? OR canonical_name LIKE ?) "
                "ORDER BY display_name LIMIT ?",
                (self.brand_code, like, like, limit))]
        finally:
            repo.close()

    def rescan(self, template_id: int) -> dict:
        try:
            from ..blueprint.rescan import rescan_template
        except ImportError as exc:
            raise RuntimeError(
                "El re-escaneo aun no esta disponible en esta instalacion "
                "(modulo autocarta.blueprint.rescan en desarrollo).") from exc
        return rescan_template(self.db_path, int(template_id))

    # ------------------------------------------------------------------ #
    # Exportacion + semaforo                                              #
    # ------------------------------------------------------------------ #
    def traffic_light(self) -> list[dict]:
        return DBS.get_templates_traffic_light(self.db_path, self.variant_code,
                                               self.compiled_root)

    def dirty_template_ids(self) -> list[int]:
        return DBS.get_dirty_template_ids(self.db_path, self.variant_code)

    def _new_run_dir(self, slug: str, suffix: str = "") -> tuple[str, str]:
        os.makedirs(self.exports_root, exist_ok=True)
        base = time.strftime("%Y%m%d_%H%M%S") + "_" + slugify(slug) + suffix
        run_id, k = base, 2
        while os.path.exists(os.path.join(self.exports_root, run_id)):
            run_id = f"{base}_{k}"
            k += 1
        out_dir = os.path.join(self.exports_root, run_id)
        safety.assert_safe_write_path(out_dir, [self.workspace_dir])
        os.makedirs(out_dir)
        return run_id, out_dir

    def _template_row(self, tid: int) -> dict:
        from ..blueprint.store import BlueprintStore
        store = BlueprintStore(self.db_path)
        try:
            row = store.conn.execute("SELECT * FROM templates WHERE id=?",
                                     (int(tid),)).fetchone()
            if row is None:
                raise ValueError(f"Plantilla inexistente: {tid}")
            return dict(row)
        finally:
            store.close()

    def _find_compiled_manifest(self, meta: dict, tid: int, file_path=None):
        cand = (meta or {}).get("compiled_manifest")
        if cand and os.path.isfile(str(cand)):
            return os.path.abspath(str(cand))
        if os.path.isdir(self.compiled_root):
            for entry in sorted(os.listdir(self.compiled_root)):
                mpath = os.path.join(self.compiled_root, entry, "manifest.json")
                if not os.path.isfile(mpath):
                    continue
                try:
                    with open(mpath, encoding="utf-8") as fh:
                        m = json.load(fh)
                except Exception:
                    continue
                if (m.get("template") or {}).get("id") == int(tid):
                    return mpath
                src = m.get("source")
                if file_path and src and os.path.normcase(os.path.abspath(src)) == \
                        os.path.normcase(os.path.abspath(file_path)):
                    return mpath
        return None

    def _resolve_icc(self, icc_code: str) -> tuple[bytes, str]:
        from ..exporter import icc_profiles as IP
        try:
            return IP.load_icc_bytes(icc_code)
        except FileNotFoundError:
            pass
        needle = re.sub(r"[^a-z0-9]+", "", icc_code.lower())
        for d in _portable_icc_dirs(self.workspace_dir):
            if not os.path.isdir(d):
                continue
            for fn in sorted(os.listdir(d)):
                if not fn.lower().endswith((".icc", ".icm")):
                    continue
                if needle and needle not in re.sub(r"[^a-z0-9]+", "", fn.lower()):
                    continue
                try:
                    with open(os.path.join(d, fn), "rb") as fh:
                        data = fh.read()
                except OSError:
                    continue
                return data, IP.icc_name(data) or os.path.splitext(fn)[0]
        raise FileNotFoundError(
            f"No se encontró el perfil ICC '{icc_code}'. Copia la carpeta assets/icc "
            "junto a AutoCarta.exe o elige el perfil 'Original' en Configuración.")

    def _find_portable_jsx(self, filename: str):
        for d in _portable_jsx_dirs(self.workspace_dir):
            cand = os.path.join(d, filename)
            if os.path.isfile(cand):
                return os.path.abspath(cand)
        return None

    def _resolve_photoshop_exe(self) -> str:
        exe = str(self.settings.get("photoshop_exe") or "").strip().strip('"')
        if exe and os.path.isfile(exe):
            return exe
        best = next((i for i in safety.detect_photoshop_installations()
                     if i["exists"]), None)
        return best["exe_path"] if best else ""

    def export_fast(self, template_id: int, options: dict | None = None) -> dict:
        """Exportacion rapida 0% Photoshop sobre el paquete compilado."""
        from ..blueprint.validator import plan_updates
        from ..exporter import icc_profiles as IP
        from ..exporter import photoshop_exporter as PE
        from ..exporter import post_validator as PV
        from ..exporter import standalone_exporter as SE
        from ..blueprint.store import BlueprintStore

        opts = options or {}
        tid = int(template_id)
        trow = self._template_row(tid)
        meta = json.loads(trow.get("metadata_json") or "{}")
        store = BlueprintStore(self.db_path)
        try:
            blueprint = store.load_blueprint(tid)
            vid = self._variant_id(store.conn) or trow.get("variant_id")
        finally:
            store.close()
        mpath = self._find_compiled_manifest(meta, tid, trow.get("file_path"))
        if not mpath:
            raise RuntimeError(
                "Esta carta aun no tiene un paquete compilado. Pulsa "
                "'Generar .tif Editable (Photoshop)' una vez para habilitar "
                "la exportacion rapida (0% Photoshop).")
        with open(mpath, encoding="utf-8") as fh:
            manifest = json.load(fh)
        pages_src = manifest.get("pages") or []
        if not pages_src:
            raise RuntimeError("El manifest compilado no contiene paginas")

        icc_code = str(opts.get("icc_profile") or self.settings["icc_profile"]).strip()
        icc_needle = None
        icc_payload = None
        if icc_code.lower() != "original":
            icc_payload, icc_needle = self._resolve_icc(icc_code)
        export_opts = SE.ExportOptions(
            export_review_jpg=bool(opts.get("export_jpg", True)),
            highlight_changes=bool(opts.get("highlight_changes", True)),
            export_print_pdf=bool(opts.get("export_pdf", True)),
            export_flat_tiff=bool(opts.get("export_tiff", True)),
            target_icc_profile=icc_payload)
        if not (export_opts.export_review_jpg or export_opts.highlight_changes
                or export_opts.export_print_pdf or export_opts.export_flat_tiff):
            raise ValueError("Selecciona al menos un formato de salida (JPG, PDF o TIFF)")

        prices = PE.load_db_prices(self.db_path, vid)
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
        slug = manifest.get("slug") or slugify(
            os.path.splitext(os.path.basename(trow.get("name") or "carta"))[0])
        export_pages, backgrounds = [], []
        for p in pages_src:
            bg_raw = p.get("background_path")
            bg = os.path.abspath(str(bg_raw)) if bg_raw else ""
            if not bg or not os.path.isfile(bg):
                local_bg = os.path.join(base_dir, str(p.get("background") or ""))
                if p.get("background") and os.path.isfile(local_bg):
                    bg = os.path.abspath(local_bg)
            if not bg or not os.path.isfile(bg):
                raise RuntimeError(
                    f"Fondo compilado faltante para la página "
                    f"'{p.get('name') or '?'}'. Vuelve a compilar la carta o "
                    "verifica la carpeta compiled de la carpeta portable.")
            backgrounds.append(bg)
            layers = []
            for pl in p.get("price_layers") or []:
                upd = ready_by_index.get(pl.get("layer_index"))
                if upd is None:
                    continue
                if pl.get("effective_visible") is False or pl.get("visible") is False:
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
        src_for_export = manifest.get("source")
        if src_for_export:
            try:
                os.path.commonpath([os.path.abspath(str(src_for_export)),
                                    self.exports_root])
            except ValueError:
                src_for_export = None
        export_manifest = {
            "source": src_for_export, "slug": slug,
            "size_ratio": manifest.get("size_ratio") or 1.12,
            "plan_summary": {k: plan[k] for k in ("unchanged", "blocked", "unconfirmed")},
            "protected_paths": backgrounds, "pages": export_pages,
        }
        protected = {}
        for path in [manifest.get("source")] + backgrounds:
            if path and os.path.isfile(str(path)):
                st = os.stat(str(path))
                protected[os.path.abspath(str(path))] = {
                    "size": st.st_size, "mtime_ns": st.st_mtime_ns}
        run_id, out_dir = self._new_run_dir(slug)
        report = SE.export_manifest(export_manifest, out_dir, export_opts)
        validation = PV.validate_export_bundle(
            report, len(export_pages), expected_icc_contains=icc_needle,
            protected_originals=protected)
        by_page = {}
        for f in report.files:
            if f["type"] not in ("review_jpg", "changes_jpg"):
                continue
            entry = by_page.setdefault(f["page"], {"page": f["page"]})
            entry["normal_path" if f["type"] == "review_jpg" else "changes_path"] = f["path"]
        pdf = next((f for f in report.files if f["type"] == "print_pdf"), None)
        result = {
            "ok": True, "engine": "fast", "run_id": run_id, "out_dir": out_dir,
            "template_id": tid, "template_name": trow.get("name"), "variant_id": vid,
            "icc_profile": icc_code, "icc_source": report.icc_source,
            "icc_final": report.icc_final,
            "changed_prices_count": report.prices_changed,
            "pages_count": report.pages, "validation": validation,
            "pages": [by_page[k] for k in sorted(by_page)],
            "pdf_path": pdf["path"] if pdf else None,
            "tiff_paths": [f["path"] for f in report.files if f["type"] == "flat_tiff"],
        }
        with open(os.path.join(out_dir, "run_summary.json"), "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=1)
        DBS.record_export(self.db_path, tid, vid, "fast", out_dir,
                          report.prices_changed, validation.get("ok", False),
                          {"engine": "fast", "icc_final": report.icc_final,
                           "run_id": run_id})
        return result

    def photoshop_running_pids(self) -> list[int]:
        """Solo lectura: PIDs de Photoshop ya abiertos por el usuario."""
        try:
            from ..engines.ps_dialogs import ps_pids
            return ps_pids()
        except Exception:
            return []

    def export_photoshop(self, template_id: int, options: dict | None = None) -> dict:
        """Compila fondos + TIFF editable con capas (1 sola apertura de Photoshop).

        El puente solo cierra el PID que el mismo lanzo; jamas procesos ajenos.
        """
        from ..exporter import photoshop_exporter as PE
        opts = options or {}
        tid = int(template_id)
        trow = self._template_row(tid)
        master = trow.get("file_path")
        if not master or not os.path.exists(master):
            raise RuntimeError(
                f"No se encontró el archivo maestro .tif de esta carta: {master!r}. "
                "Usa el botón 'Ubicar .tif maestro…' de la pestaña Revisar Vínculos "
                "para seleccionar su nueva ubicación.")
        exe = self._resolve_photoshop_exe()
        if not exe:
            raise RuntimeError(
                "No se encontró Photoshop.exe en esta PC. Abre Configuración y "
                "selecciona la ruta de Photoshop (por ejemplo "
                r"C:\Program Files\Adobe\Adobe Photoshop CC 2019\Photoshop.exe).")
        meta = json.loads(trow.get("metadata_json") or "{}")
        repo = self._repo()
        try:
            vid = self._variant_id(repo.conn) or trow.get("variant_id")
        finally:
            repo.close()
        slug = slugify(os.path.splitext(os.path.basename(master))[0])
        mpath = self._find_compiled_manifest(meta, tid, master)
        compiled_dir = os.path.dirname(mpath) if mpath else \
            os.path.join(self.compiled_root, slug)
        actions = {
            "compile_backgrounds": True, "save_editable_tiff": True,
            "clean_legacy_groups": bool(opts.get("clean_legacy_groups", True)),
            "export_review_jpg": True, "apply_edits": True,
            "export_originals": False, "export_print_pdf": False,
        }
        run_id, out_dir = self._new_run_dir(slug, suffix="_ps")
        from ..engines import photoshop_bridge as PB
        orig_run = PB.run_photoshop_job

        def _run_with_portable_exe(job, job_out_dir, **kwargs):
            kwargs["exe"] = exe
            sp = kwargs.get("script_path")
            if sp and not os.path.isfile(str(sp)):
                alt = self._find_portable_jsx(os.path.basename(str(sp)))
                if alt:
                    kwargs["script_path"] = alt
            return orig_run(job, job_out_dir, **kwargs)

        # shortcut: el exporter de Fase 3 aún no expone `exe=`; se inyecta de
        # forma acotada (restaurado en finally) hasta que lo acepte por parámetro.
        with _PS_JOB_LOCK:
            PB.run_photoshop_job = _run_with_portable_exe
            try:
                report = PE.export_updated_tiff(
                    master, self.db_path, tid, out_dir, compiled_dir=compiled_dir,
                    variant_id=vid, actions=actions)
            except RuntimeError as exc:
                if "Photoshop.exe en ejecucion" in str(exc):
                    raise RuntimeError(PS_OPEN_MSG) from exc
                raise
            finally:
                PB.run_photoshop_job = orig_run
        manifest_path = report.get("manifest_path")
        if manifest_path and os.path.isfile(manifest_path):
            meta["compiled_manifest"] = os.path.abspath(manifest_path)
            from ..blueprint.store import BlueprintStore
            store = BlueprintStore(self.db_path)
            try:
                store.conn.execute("UPDATE templates SET metadata_json=? WHERE id=?",
                                   (json.dumps(meta, ensure_ascii=False), tid))
                store.conn.commit()
            finally:
                store.close()
        pages = []
        jpg_dir = os.path.join(out_dir, "jpg")
        if os.path.isdir(jpg_dir):
            for fn in sorted(os.listdir(jpg_dir)):
                if fn.lower().endswith((".jpg", ".jpeg", ".png")):
                    pages.append({"page": len(pages) + 1,
                                  "normal_path": os.path.join(jpg_dir, fn)})
        verification = report.get("verification") or {}
        result = {
            "ok": bool(report.get("ok")), "engine": "photoshop", "run_id": run_id,
            "out_dir": out_dir, "template_id": tid, "template_name": trow.get("name"),
            "editable_tiff_path": report.get("editable_tiff"),
            "compiled_manifest": manifest_path, "verification": verification,
            "pages": pages, "error": report.get("error"),
        }
        with open(os.path.join(out_dir, "run_summary.json"), "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=1, default=str)
        if result["ok"]:
            changed = ((verification.get("prices") or {}).get("changed")) or 0
            DBS.record_export(self.db_path, tid, vid, "photoshop", out_dir,
                              changed, verification.get("ok", False),
                              {"engine": "photoshop", "run_id": run_id})
        return result

    def relocate_master(self, template_id: int, new_path: str) -> dict:
        """Re-ubica el .tif maestro de una carta (p. ej. otra unidad)."""
        tid = int(template_id)
        self._template_row(tid)
        path = os.path.abspath(str(new_path or "").strip().strip('"'))
        if not path or not os.path.isfile(path):
            raise ValueError(
                f"No se encontró el archivo: {new_path}. "
                "Selecciona el .tif maestro existente en su nueva ubicación.")
        if not path.lower().endswith((".tif", ".tiff", ".psd", ".psb")):
            raise ValueError("El archivo maestro debe ser .tif, .tiff, .psd o .psb.")
        from ..blueprint.store import BlueprintStore
        store = BlueprintStore(self.db_path)
        try:
            store.conn.execute("UPDATE templates SET file_path=? WHERE id=?",
                               (path, tid))
            store.conn.commit()
        finally:
            store.close()
        return {"template_id": tid, "file_path": path}

    def export_pages_from_dir(self, out_dir: str) -> list[dict]:
        """Reconstruye las paginas de revision de una corrida ya exportada."""
        if not out_dir or not os.path.isdir(out_dir):
            return []
        normals, changes = {}, {}
        for fn in sorted(os.listdir(out_dir)):
            m = re.search(r"_Pag_(\d+)", fn)
            if not m or not fn.lower().endswith(".jpg"):
                continue
            page = int(m.group(1))
            if fn.lower().endswith("_cambios.jpg"):
                changes[page] = os.path.join(out_dir, fn)
            else:
                normals[page] = os.path.join(out_dir, fn)
        return [{"page": p, "normal_path": normals.get(p),
                 "changes_path": changes.get(p)} for p in sorted(normals)]

    def open_folder(self, path: str):
        target = os.path.abspath(str(path))
        if not safety.is_within(target, self.workspace_dir):
            raise safety.SafetyViolationError(
                "Solo se pueden abrir carpetas dentro de la carpeta portable")
        if not os.path.isdir(target):
            raise FileNotFoundError(f"Carpeta inexistente: {target}")
        os.startfile(target)

    def list_backups(self) -> list[dict]:
        if not os.path.isdir(self.backups_dir):
            return []
        out = []
        for fn in sorted(os.listdir(self.backups_dir), reverse=True):
            fp = os.path.join(self.backups_dir, fn)
            if os.path.isfile(fp):
                st = os.stat(fp)
                out.append({"name": fn, "path": fp, "size": st.st_size,
                            "mtime": st.st_mtime})
        return out

    def save_settings(self, new_settings: dict) -> str:
        path = SETTINGS.save_settings(self.workspace_dir, new_settings)
        self.settings = SETTINGS.load_settings(self.workspace_dir)
        self.exports_root = self.settings["exports_dir"]
        os.makedirs(self.exports_root, exist_ok=True)
        return path


# ====================================================================== #
# Interfaz tkinter                                                        #
# ====================================================================== #
import tkinter as tk  # noqa: E402
from tkinter import filedialog, messagebox, simpledialog, ttk  # noqa: E402

from . import theme as THEME  # noqa: E402


def _fmt_diff(value) -> str:
    if value is None or value == "":
        return "—"
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return str(value)
    if dec > 0:
        return f"+${dec:.2f}"
    if dec < 0:
        return f"-${abs(dec):.2f}"
    return "—"


def _human_error(exc: Exception) -> str:
    msg = str(exc).strip()
    if isinstance(exc, FileNotFoundError):
        return f"No se encontró el archivo o carpeta requerido.\n\nDetalle: {msg}"
    if isinstance(exc, PermissionError):
        return (
            "No se tiene permiso para acceder al archivo. Si es un Excel, ciérralo "
            "en Excel e inténtalo de nuevo; si es un .tif, verifica que no esté "
            "abierto en Photoshop o sincronizándose en Google Drive."
        )
    if isinstance(exc, zipfile.BadZipFile):
        return (
            "El archivo .xlsx está dañado o no es un Excel válido. "
            "Vuelve a guardarlo desde Excel e inténtalo de nuevo."
        )
    if isinstance(exc, sqlite3.IntegrityError):
        return f"Registro duplicado o inválido en la base de datos.\n\nDetalle: {msg}"
    if isinstance(exc, sqlite3.OperationalError):
        return (
            "La base de datos está ocupada o bloqueada. Cierra otros programas "
            f"que la usen e inténtalo de nuevo.\n\nDetalle: {msg}"
        )
    if isinstance(exc, InvalidOperation):
        return "Ingresa un número válido para el precio o ajuste."
    return msg or "Ocurrió un error inesperado."


class AutoCartaApp(tk.Tk):
    """Ventana principal: 5 pestanas, barra de seguridad y visor de paginas."""

    BG = THEME.PALETTE["bg"]
    HEADER = THEME.PALETTE["header"]
    GREEN = THEME.PALETTE["success_fg"]

    def __init__(self, controller: DesktopController):
        THEME.enable_hidpi_awareness()
        super().__init__()
        self.controller = controller
        self.title("AutoCarta Portable")
        self.geometry("1360x860")
        self.minsize(1100, 700)
        self.configure(bg=self.BG)
        self._photo = None
        self._viewer_orig_img = None
        self._viewer_resize_after = None
        self._viewer_pages: list[dict] = []
        self._viewer_index = 0
        self._viewer_highlight = False
        self._price_items: dict[str, dict] = {}
        self._matrix_items: dict[str, dict] = {}
        self._slot_items: dict[str, dict] = {}
        self._traffic_items: dict[str, dict] = {}
        self._excel_report = None
        self._excel_path = None
        self._busy = False
        THEME.apply_theme(self)
        self._build_topbar()
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=14, pady=(8, 4))
        self._build_prices_tab()
        self._build_matrix_tab()
        self._build_excel_tab()
        self._build_links_tab()
        self._build_export_tab()
        self._build_statusbar()
        self._bind_shortcuts()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.refresh_all()

    # ------------------------------------------------------------------ #
    # Infraestructura de UI                                               #
    # ------------------------------------------------------------------ #
    def _build_topbar(self):
        bar = tk.Frame(self, bg=self.HEADER)
        bar.pack(fill="x")
        left = tk.Frame(bar, bg=self.HEADER)
        left.pack(side="left", padx=(16, 12), pady=10)
        ttk.Label(left, text="AutoCarta Portable", style="Header.TLabel").pack(
            side="left")
        ttk.Label(
            left,
            text="  ·  Gestión editorial de cartas y precios",
            style="HeaderSub.TLabel",
        ).pack(side="left", padx=(4, 14), pady=(3, 0))
        ttk.Label(
            left,
            text="● Modo Portable · Sin puertos · Maestros protegidos",
            style="Badge.TLabel",
        ).pack(side="left")

        right = tk.Frame(bar, bg=self.HEADER)
        right.pack(side="right", padx=16, pady=10)
        ttk.Label(
            right, text="Marca:", background=self.HEADER,
            foreground=THEME.PALETTE["header_muted"], font=THEME.FONTS["small"],
        ).pack(side="left", padx=(0, 6))
        self.brand_var = tk.StringVar(value=self.controller.brand_code)
        self.brand_cb = ttk.Combobox(
            right, textvariable=self.brand_var, width=6,
            state="readonly", values=["MVC", "MVP"],
        )
        self.brand_cb.pack(side="left", padx=(0, 12))
        self.brand_cb.bind("<<ComboboxSelected>>", self._on_brand_change)
        ttk.Label(
            right, text="Sucursal:", background=self.HEADER,
            foreground=THEME.PALETTE["header_muted"], font=THEME.FONTS["small"],
        ).pack(side="left", padx=(0, 6))
        self.variant_var = tk.StringVar(value=self.controller.variant_code)
        self.variant_cb = ttk.Combobox(
            right, textvariable=self.variant_var, width=13, state="readonly",
        )
        self.variant_cb.pack(side="left", padx=(0, 14))
        self.variant_cb.bind("<<ComboboxSelected>>", self._on_variant_change)
        ttk.Button(
            right, text="Configuración", style="Header.TButton",
            command=self.open_settings,
        ).pack(side="left")
        # Linea sutil de acento ambar bajo el header espresso
        tk.Frame(self, bg=THEME.PALETTE["accent"], height=2).pack(fill="x")
        self._reload_variant_choices()

    def _build_statusbar(self):
        tk.Frame(self, bg=THEME.PALETTE["border"], height=1).pack(
            fill="x", side="bottom", before=None)
        bar = tk.Frame(self, bg=self.BG)
        bar.pack(fill="x", side="bottom", padx=14, pady=(4, 6))
        ttk.Label(
            bar,
            text="● Modo Portable · Sin puertos · Solo lectura sobre maestros",
            style="Safety.TLabel",
        ).pack(side="left")
        self.status_var = tk.StringVar(value="Listo.")
        ttk.Label(
            bar, textvariable=self.status_var, background=self.BG,
            foreground=THEME.PALETTE["text"], font=THEME.FONTS["body"],
        ).pack(side="right", padx=(8, 0))
        ttk.Label(
            bar,
            text="Atajos: Ctrl+F buscar · Enter editar · Ctrl+Z deshacer  |",
            background=self.BG,
            foreground=THEME.PALETTE["text_muted"],
            font=THEME.FONTS["small"],
        ).pack(side="right", padx=(12, 4))

    def _bind_shortcuts(self):
        self.bind("<Control-f>", self._shortcut_focus_search)
        self.bind("<Control-F>", self._shortcut_focus_search)
        self.bind("<Control-z>", self._shortcut_undo)
        self.bind("<Control-Z>", self._shortcut_undo)

    def _shortcut_focus_search(self, _event=None):
        self.notebook.select(0)
        if hasattr(self, "price_search_entry"):
            self.price_search_entry.focus_set()
            self.price_search_entry.select_range(0, "end")
        return "break"

    def _shortcut_undo(self, _event=None):
        try:
            focus = self.focus_get()
        except tk.TclError:
            focus = None
        if isinstance(focus, (tk.Entry, ttk.Entry, tk.Text)):
            return None
        self._quick_undo_last_batch()
        return "break"

    def _quick_undo_last_batch(self):
        batches = [b for b in self.controller.batches() if not b.get("rolled_back_at")]
        if not batches:
            messagebox.showinfo(
                "Deshacer último lote",
                "No hay lotes vigentes pendientes por deshacer.",
                parent=self,
            )
            return
        latest = batches[0]
        if not messagebox.askyesno(
            "Deshacer último lote",
            f"¿Revertir el último lote #{latest['id']}?\n\n"
            f"Descripción: {latest['description']}\n"
            f"Cambios: {latest['changes']}\n\n"
            "Se creará un respaldo automático antes de revertir.",
            parent=self,
        ):
            return
        try:
            self.controller.rollback(latest["id"])
        except Exception as exc:
            messagebox.showerror("AutoCarta", _human_error(exc), parent=self)
            return
        self.set_status(f"Lote {latest['id']} revertido en 1 clic.")
        self.refresh_all()

    def _on_close(self):
        if self._busy:
            if not messagebox.askyesno(
                    "AutoCarta",
                    "Hay una tarea en curso (exportación o re-escaneo). Si cierras "
                    "ahora podría quedar un archivo a medias.\n\n"
                    "¿Cerrar de todos modos?",
                    default=messagebox.NO, parent=self):
                return
        if self._viewer_resize_after is not None:
            try:
                self.after_cancel(self._viewer_resize_after)
            except tk.TclError:
                pass
            self._viewer_resize_after = None
        self.destroy()

    def set_status(self, msg: str):
        self.status_var.set(msg)

    def _tree(self, parent, columns, widths, height=18, anchors=None):
        frame = tk.Frame(
            parent,
            bg=THEME.PALETTE["surface"],
            highlightbackground=THEME.PALETTE["border"],
            highlightthickness=1,
            bd=0,
        )
        tree = ttk.Treeview(frame, columns=columns, show="headings", height=height)
        for idx, (col, w) in enumerate(zip(columns, widths)):
            anchor = anchors[idx] if anchors and idx < len(anchors) else "w"
            tree.heading(col, text=col, anchor=anchor)
            tree.column(col, width=w, anchor=anchor, stretch=True)
        tree.tag_configure("even", background=THEME.PALETTE["surface"])
        tree.tag_configure("odd", background=THEME.PALETTE["surface_alt"])
        vsb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        hsb = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        return frame, tree

    def _run_async(self, fn, on_done, label="Trabajando…", progress=None):
        if self._busy:
            messagebox.showinfo(
                "AutoCarta", "Hay una tarea en curso; espera a que termine.", parent=self)
            return
        self._busy = True
        self.set_status(label)
        if progress is not None:
            progress.start(12)

        done_queue: queue.Queue = queue.Queue()

        def worker():
            try:
                result = fn()
                error = None
            except Exception as exc:
                result, error = None, exc
            done_queue.put((result, error))

        def poll():
            try:
                result, error = done_queue.get_nowait()
            except queue.Empty:
                try:
                    if self.winfo_exists():
                        self.after(50, poll)
                except tk.TclError:
                    pass
                return
            self._busy = False
            try:
                if progress is not None:
                    progress.stop()
                if not self.winfo_exists():
                    return
                if error is not None:
                    self.set_status("Error.")
                    messagebox.showerror("AutoCarta", _human_error(error), parent=self)
                else:
                    try:
                        on_done(result)
                    except Exception as exc:
                        messagebox.showerror("AutoCarta", _human_error(exc), parent=self)
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()
        self.after(50, poll)

    def _on_brand_change(self, _event=None):
        self.controller.set_brand_variant(self.brand_var.get())
        self._reload_variant_choices()
        self.refresh_all()

    def _on_variant_change(self, _event=None):
        self.controller.set_brand_variant(self.controller.brand_code,
                                          self.variant_var.get())
        self.refresh_all()

    def _reload_variant_choices(self):
        codes = self.controller.variants()
        self.variant_cb.configure(values=codes)
        if self.controller.variant_code in codes:
            self.variant_var.set(self.controller.variant_code)
        elif codes:
            self.variant_var.set(codes[0])

    def refresh_all(self):
        self.refresh_prices()
        self.refresh_matrix()
        self.refresh_links_templates()
        self.refresh_export_tab()

    # ------------------------------------------------------------------ #
    # Pestana 1: Hoja de Precios                                          #
    # ------------------------------------------------------------------ #
    def _build_prices_tab(self):
        tab = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(tab, text="  Hoja de Precios  ")

        # Fila compacta de tarjetas KPI
        kpi_row = ttk.Frame(tab)
        kpi_row.pack(fill="x", pady=(0, 8))
        self.kpi_prices_active = tk.StringVar(value="0")
        self.kpi_prices_variants = tk.StringVar(value="—")
        self.kpi_prices_batch = tk.StringVar(value="Sin cambios")
        for title, var, fg in (
            ("PRODUCTOS ACTIVOS", self.kpi_prices_active, THEME.PALETTE["text"]),
            ("VARIANTES CARGADAS", self.kpi_prices_variants, THEME.PALETTE["primary"]),
            ("ÚLTIMO LOTE / CAMBIOS", self.kpi_prices_batch, THEME.PALETTE["success_fg"]),
        ):
            card = THEME.make_kpi_card(kpi_row, title, var, fg=fg)
            card.pack(side="left", fill="x", expand=True, padx=(0, 8))

        # Tarjeta de filtros
        filt_card, filt = THEME.make_card(tab, padding=(12, 8))
        filt_card.pack(fill="x", pady=(0, 8))
        ttk.Label(filt, text="Carta:", style="Card.TLabel").pack(side="left")
        self.price_menu_var = tk.StringVar(value="Todas")
        cb = ttk.Combobox(filt, textvariable=self.price_menu_var, width=12,
                          state="readonly", values=list(MENU_LABELS))
        cb.pack(side="left", padx=(6, 14))
        cb.bind("<<ComboboxSelected>>", lambda e: self.refresh_prices())

        ttk.Label(filt, text="Sección:", style="Card.TLabel").pack(side="left")
        self.price_section_var = tk.StringVar()
        sec_entry = ttk.Entry(filt, textvariable=self.price_section_var, width=16)
        sec_entry.pack(side="left", padx=(6, 14))
        sec_entry.bind("<Return>", lambda ev: self.refresh_prices())
        THEME.attach_placeholder(sec_entry, self.price_section_var, "Ej. Entradas")

        ttk.Label(filt, text="Buscar:", style="Card.TLabel").pack(side="left")
        self.price_q_var = tk.StringVar()
        self.price_search_entry = ttk.Entry(filt, textvariable=self.price_q_var, width=28)
        self.price_search_entry.pack(side="left", padx=(6, 14))
        THEME.attach_placeholder(
            self.price_search_entry, self.price_q_var, "Platillo o sección… (Ctrl+F)")
        self.price_q_var.trace_add("write", lambda *a: self.refresh_prices())

        self.price_inactive_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            filt, text="Mostrar inactivos", style="Card.TCheckbutton",
            variable=self.price_inactive_var,
            command=self.refresh_prices,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            filt, text="Limpiar filtros", style="Secondary.TButton",
            command=self._clear_price_filters,
        ).pack(side="right")

        cols = ("ID", "Carta", "Sección", "Producto", "Porción", "Precio Actual",
                "Precio Final 2027", "Diferencia", "Estado")
        anchors = ("center", "w", "w", "w", "w", "e", "e", "e", "center")
        frame, self.price_tree = self._tree(
            tab, cols, (52, 92, 140, 290, 95, 110, 120, 95, 85), anchors=anchors)
        frame.pack(fill="both", expand=True)
        self.price_tree.tag_configure("diff_up", foreground=THEME.PALETTE["success_fg"])
        self.price_tree.tag_configure("diff_down", foreground=THEME.PALETTE["danger_fg"])
        self.price_tree.tag_configure("inactive", foreground=THEME.PALETTE["text_disabled"])
        self.price_tree.bind("<Double-1>", self._edit_price_dialog)
        self.price_tree.bind("<Return>", self._edit_price_dialog)

        # Barra de acciones + Ajuste Masivo
        bottom = ttk.Frame(tab)
        bottom.pack(fill="x", pady=(8, 0))
        btns = ttk.Frame(bottom)
        btns.pack(fill="x", pady=(0, 8))
        ttk.Button(
            btns, text="+ Nuevo producto", style="Primary.TButton",
            command=self.open_new_product,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            btns, text="Desactivar / Reactivar", style="Secondary.TButton",
            command=self.toggle_product_active,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            btns, text="Historial / Deshacer (Rollback)", style="Danger.TButton",
            command=self.open_history,
        ).pack(side="left")
        ttk.Label(
            btns,
            text="Doble clic o Enter en una fila para editar el precio",
            style="Muted.TLabel",
        ).pack(side="right")

        bulk_card, bulk = THEME.make_card(bottom, padding=(12, 8))
        bulk_card.pack(fill="x")
        ttk.Label(bulk, text="Ajuste Masivo:", style="Section.TLabel").pack(
            side="left", padx=(0, 10))
        self.bulk_mode_var = tk.StringVar(value="+%")
        ttk.Combobox(bulk, textvariable=self.bulk_mode_var, width=5,
                     state="readonly", values=("+%", "+$")).pack(side="left")
        self.bulk_amount_var = tk.StringVar(value="12")
        ttk.Entry(bulk, textvariable=self.bulk_amount_var, width=8).pack(
            side="left", padx=6)
        ttk.Label(bulk, text="Redondeo:", style="Card.TLabel").pack(
            side="left", padx=(12, 6))
        self.bulk_rule_var = tk.StringVar(
            value=RULE_LABELS.get(self.controller.settings["rounding_rule"],
                                  "Psicologico MVC"))
        ttk.Combobox(bulk, textvariable=self.bulk_rule_var, width=18, state="readonly",
                     values=list(RULE_LABELS.values())).pack(side="left")
        ttk.Button(
            bulk, text="Vista previa", style="Secondary.TButton",
            command=self.bulk_preview_dialog,
        ).pack(side="left", padx=(14, 6))
        ttk.Button(
            bulk, text="Aplicar", style="Primary.TButton",
            command=self.bulk_apply,
        ).pack(side="left")

    def _clear_price_filters(self):
        self.price_menu_var.set("Todas")
        self.price_section_var.set("")
        self.price_q_var.set("")
        self.price_inactive_var.set(False)
        self.refresh_prices()

    def _price_filters(self):
        return {"menu": MENU_LABELS.get(self.price_menu_var.get()),
                "section": self.price_section_var.get().strip() or None,
                "q": self.price_q_var.get().strip() or None,
                "include_inactive": self.price_inactive_var.get()}

    def _refresh_price_kpis(self, rows: list[dict]):
        active_count = sum(1 for r in rows if r.get("active_in_variant"))
        self.kpi_prices_active.set(f"{active_count} de {len(rows)}")
        variants = self.controller.variants()
        if variants:
            self.kpi_prices_variants.set(f"{len(variants)} ({', '.join(variants)})")
        else:
            self.kpi_prices_variants.set("0")
        batches = self.controller.batches()
        active_batches = [b for b in batches if not b.get("rolled_back_at")]
        if active_batches:
            b = active_batches[0]
            self.kpi_prices_batch.set(f"Lote #{b['id']} · {b['changes']} cambios")
        else:
            self.kpi_prices_batch.set("Sin lotes activos")

    def refresh_prices(self):
        rows = self.controller.prices_rows(**self._price_filters())
        self.price_tree.delete(*self.price_tree.get_children())
        self._price_items.clear()
        for idx, r in enumerate(rows):
            diff_val = r["difference"]
            tags = ["even" if idx % 2 == 0 else "odd"]
            if not r["active_in_variant"]:
                tags.append("inactive")
            elif diff_val is not None:
                try:
                    d_dec = Decimal(str(diff_val))
                    if d_dec > 0:
                        tags.append("diff_up")
                    elif d_dec < 0:
                        tags.append("diff_down")
                except (InvalidOperation, ValueError):
                    pass
            iid = self.price_tree.insert("", "end", values=(
                r["product_id"], r["menu_type"], r["section"], r["display_name"],
                r["portion"] or "", fmt_price(r["current_price"]),
                fmt_price(r["final_price"]),
                _fmt_diff(diff_val),
                "Activo" if r["active_in_variant"] else "Inactivo"),
                tags=tuple(tags))
            self._price_items[iid] = r
        self._refresh_price_kpis(rows)
        self.set_status(f"{len(rows)} precios · {self.controller.brand_code} / "
                        f"{self.controller.variant_code}")

    def _selected_price(self):
        sel = self.price_tree.selection()
        if not sel:
            messagebox.showinfo(
                "AutoCarta", "Selecciona una fila primero.", parent=self)
            return None
        return self._price_items.get(sel[0])

    def _edit_price_dialog(self, event=None):
        if event is not None and "ButtonPress" in str(getattr(event, "type", "")):
            if not self.price_tree.identify_row(event.y):
                return
        r = self._selected_price()
        if r is None:
            return
        answer = simpledialog.askstring(
            "Editar Precio Final 2027",
            f"{r['display_name']} ({r['variant_code']})\n"
            f"Precio final actual: {fmt_price(r['final_price'])}\nNuevo precio:",
            initialvalue=fmt_price(r["final_price"]).replace("—", ""), parent=self)
        if answer is None:
            return
        try:
            result = self.controller.edit_price(r["id"], answer.strip())
        except (ValueError, InvalidOperation) as exc:
            messagebox.showerror(
                "Precio inválido", _human_error(exc), parent=self)
            return
        self.set_status(f"Precio actualizado (lote {result['batch_id']}): "
                        f"{result['old_price']} → {result['new_price']}")
        self.refresh_prices()
        self.refresh_matrix()
        self.refresh_export_tab()

    def toggle_product_active(self):
        r = self._selected_price()
        if r is None:
            return
        active = not bool(r["active_in_variant"])
        try:
            self.controller.set_variant_active(r["product_id"], r["variant_code"], active)
        except ValueError as exc:
            messagebox.showerror("AutoCarta", _human_error(exc), parent=self)
            return
        self.set_status(f"Producto {'reactivado' if active else 'desactivado'} en "
                        f"{r['variant_code']} (sin borrar nada).")
        self.refresh_prices()
        self.refresh_matrix()

    def open_new_product(self):
        dlg = tk.Toplevel(self)
        dlg.title("Nuevo producto · AutoCarta")
        dlg.configure(bg=self.BG)
        dlg.transient(self)
        dlg.grab_set()
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        fields = {}
        card, grid = THEME.make_card(dlg, padding=16)
        card.pack(fill="both", expand=True, padx=14, pady=14)
        row = 0
        for label, key in (("Carta (menu_type):", "menu_type"),
                           ("Sección:", "section"), ("Nombre:", "display_name"),
                           ("Porción:", "portion"), ("Descripción / notas:", "notes")):
            ttk.Label(grid, text=label, style="Card.TLabel").grid(
                row=row, column=0, sticky="w", pady=5, padx=(0, 12))
            var = tk.StringVar(value="comidas" if key == "menu_type" else "")
            ttk.Entry(grid, textvariable=var, width=42).grid(
                row=row, column=1, sticky="ew", pady=5)
            fields[key] = var
            row += 1
        variants = self.controller.variants()
        price_vars = {}
        for code in variants:
            ttk.Label(grid, text=f"Precio {code}:", style="Card.TLabel").grid(
                row=row, column=0, sticky="w", pady=5, padx=(0, 12))
            var = tk.StringVar()
            ttk.Entry(grid, textvariable=var, width=16).grid(
                row=row, column=1, sticky="w", pady=5)
            price_vars[code] = var
            row += 1

        def save():
            try:
                prices = {c: v.get().strip() for c, v in price_vars.items()
                          if v.get().strip()}
                result = self.controller.create_product(
                    fields["menu_type"].get().strip(), fields["section"].get().strip(),
                    fields["display_name"].get().strip(), fields["portion"].get().strip(),
                    fields["notes"].get().strip(), prices)
            except (ValueError, InvalidOperation) as exc:
                messagebox.showerror("AutoCarta", _human_error(exc), parent=dlg)
                return
            dlg.destroy()
            self.set_status(f"Producto dado de alta: ID {result['product_id']} "
                            f"(lote {result['batch_id']}).")
            self.refresh_prices()
            self.refresh_matrix()

        btn_row = ttk.Frame(grid, style="Card.TFrame")
        btn_row.grid(row=row, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(btn_row, text="Cancelar", style="Secondary.TButton",
                   command=dlg.destroy).pack(side="left", padx=(0, 8))
        ttk.Button(btn_row, text="Guardar producto", style="Primary.TButton",
                   command=save).pack(side="left")
        grid.columnconfigure(1, weight=1)
        THEME.center_window(dlg, self)

    def _bulk_rule_code(self):
        for code, label in RULE_LABELS.items():
            if label == self.bulk_rule_var.get():
                return code
        return DEFAULT_RULE

    def _bulk_params(self):
        amount = DBS.parse_price_input(self.bulk_amount_var.get(), allow_negative=True)
        if self.bulk_mode_var.get() == "+%":
            return {"percent": amount}, f"{amount:+g}%"
        return {"delta": amount}, f"{amount:+g} MXN"

    def bulk_preview_dialog(self):
        try:
            params, desc = self._bulk_params()
            report = self.controller.bulk_preview(
                rule=self._bulk_rule_code(), **self._price_filters(), **params)
        except (ValueError, InvalidOperation) as exc:
            messagebox.showerror(
                "Ajuste inválido", _human_error(exc), parent=self)
            return
        dlg = tk.Toplevel(self)
        dlg.title(f"Vista previa · Ajuste {desc}")
        dlg.geometry("780x500")
        dlg.configure(bg=self.BG)
        dlg.transient(self)
        dlg.grab_set()
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        ttk.Label(
            dlg,
            text=f"{report['changed']} cambios de {report['matched']} precios "
                 f"(redondeo: {report['rounding_rule']})",
            font=THEME.FONTS["section"],
            padding=(14, 10),
        ).pack(fill="x")
        frame, tree = self._tree(
            dlg, ("Producto", "Sucursal", "Anterior", "Nuevo"),
            (330, 110, 120, 120), height=16, anchors=("w", "center", "e", "e"))
        frame.pack(fill="both", expand=True, padx=14)
        for idx, c in enumerate(report["changes"]):
            tree.insert("", "end", values=(
                c["name"], c["variant"],
                fmt_price(c["old_price"]), fmt_price(c["new_price"])),
                tags=("even" if idx % 2 == 0 else "odd",))

        def apply():
            dlg.destroy()
            self.bulk_apply()
        bar = ttk.Frame(dlg, padding=14)
        bar.pack(fill="x")
        ttk.Button(bar, text="Aplicar (con respaldo automático)",
                   style="Primary.TButton", command=apply).pack(side="right")
        ttk.Button(bar, text="Cancelar", style="Secondary.TButton",
                   command=dlg.destroy).pack(side="right", padx=(0, 8))
        THEME.center_window(dlg, self)

    def bulk_apply(self):
        try:
            params, desc = self._bulk_params()
        except (ValueError, InvalidOperation) as exc:
            messagebox.showerror(
                "Ajuste inválido", _human_error(exc), parent=self)
            return
        if not messagebox.askyesno(
                "AutoCarta", f"¿Aplicar ajuste masivo {desc}?\n"
                "Se creará un respaldo automático antes de aplicar.", parent=self):
            return
        try:
            report = self.controller.bulk_apply(
                rule=self._bulk_rule_code(), **self._price_filters(), **params)
        except Exception as exc:
            messagebox.showerror("AutoCarta", _human_error(exc), parent=self)
            return
        self.set_status(f"Ajuste aplicado: {report['changed']} precios "
                        f"(lote {report['batch_id']}, respaldo creado).")
        self.refresh_prices()
        self.refresh_matrix()
        self.refresh_export_tab()

    def open_history(self):
        dlg = tk.Toplevel(self)
        dlg.title("Historial / Deshacer (Rollback)")
        dlg.geometry("900x480")
        dlg.configure(bg=self.BG)
        dlg.transient(self)
        dlg.grab_set()
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        ttk.Label(
            dlg,
            text="Selecciona un lote vigente para revertir todos sus cambios en 1 clic.",
            font=THEME.FONTS["body"],
            padding=(14, 10),
        ).pack(fill="x")
        frame, tree = self._tree(
            dlg, ("Lote", "Fecha", "Tipo", "Descripción", "Cambios", "Estado"),
            (60, 160, 120, 320, 75, 110), height=15,
            anchors=("center", "w", "w", "w", "center", "center"))
        frame.pack(fill="both", expand=True, padx=14)
        tree.tag_configure("reverted", foreground=THEME.PALETTE["text_disabled"])
        items = {}
        for idx, b in enumerate(self.controller.batches()):
            tags = ["even" if idx % 2 == 0 else "odd"]
            if b["rolled_back_at"]:
                tags.append("reverted")
            iid = tree.insert("", "end", values=(
                b["id"], b["created_at"], b["source_type"], b["description"],
                b["changes"], "Revertido" if b["rolled_back_at"] else "Vigente"),
                tags=tuple(tags))
            items[iid] = b

        def revert():
            sel = tree.selection()
            if not sel:
                messagebox.showinfo(
                    "AutoCarta", "Selecciona un lote primero.", parent=dlg)
                return
            b = items[sel[0]]
            if b["rolled_back_at"]:
                messagebox.showinfo("AutoCarta", "Ese lote ya fue revertido.", parent=dlg)
                return
            if not messagebox.askyesno(
                    "AutoCarta", f"¿Revertir el lote {b['id']} ({b['description']})?\n"
                    "Se creará un respaldo automático antes de revertir.", parent=dlg):
                return
            try:
                self.controller.rollback(b["id"])
            except Exception as exc:
                messagebox.showerror("AutoCarta", _human_error(exc), parent=dlg)
                return
            dlg.destroy()
            self.set_status(f"Lote {b['id']} revertido en 1 clic.")
            self.refresh_all()
        bar = ttk.Frame(dlg, padding=14)
        bar.pack(fill="x")
        ttk.Button(bar, text="Cerrar", style="Secondary.TButton",
                   command=dlg.destroy).pack(side="left")
        ttk.Button(bar, text="Revertir lote seleccionado (1 clic)",
                   style="Danger.TButton", command=revert).pack(side="right")
        THEME.center_window(dlg, self)

    # ------------------------------------------------------------------ #
    # Pestana 2: Matriz de Sucursales                                     #
    # ------------------------------------------------------------------ #
    def _build_matrix_tab(self):
        tab = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(tab, text="  Matriz de Sucursales  ")
        top_card, top = THEME.make_card(tab, padding=(12, 8))
        top_card.pack(fill="x", pady=(0, 8))
        self.matrix_summary_var = tk.StringVar(
            value="Comparativa de precios y disponibilidad por sucursal")
        ttk.Label(top, textvariable=self.matrix_summary_var, style="Section.TLabel").pack(
            side="left")
        ttk.Button(
            top, text="Actualizar", style="Secondary.TButton",
            command=self.refresh_matrix,
        ).pack(side="right")

        self.matrix_frame_holder = ttk.Frame(tab)
        self.matrix_frame_holder.pack(fill="both", expand=True)
        self.matrix_tree = None
        self.matrix_cols: list[str] = []

        legend = ttk.Frame(tab)
        legend.pack(fill="x", pady=(8, 0))
        ttk.Label(
            legend,
            text="Doble clic en una fila para editar precio o activar/desactivar por sucursal  ·  "
                 "Tinte ámbar: diferencia de precio o sucursal faltante  ·  ✓ Activo  ·  — Inactivo",
            style="Muted.TLabel",
        ).pack(side="left")

    def refresh_matrix(self):
        data = self.controller.matrix()
        variants = data["variants"]
        cols = ["ID", "Carta", "Sección", "Producto"]
        anchors = ["center", "w", "w", "w"]
        for code in variants:
            cols.extend([f"{code} ($)", f"{code} Activo"])
            anchors.extend(["e", "center"])
        if self.matrix_tree is not None:
            self.matrix_tree.master.destroy()
        widths = [52, 92, 135, 270] + [105, 95] * len(variants)
        frame, self.matrix_tree = self._tree(
            self.matrix_frame_holder, cols, widths, anchors=anchors)
        frame.pack(fill="both", expand=True)
        self.matrix_cols = cols
        self.matrix_tree.tag_configure("diff", background=THEME.PALETTE["warning_bg"])
        self.matrix_tree.tag_configure("missing", background=THEME.PALETTE["warning_bg"],
                                       foreground=THEME.PALETTE["warning_fg"])
        self.matrix_tree.tag_configure("inactive", foreground=THEME.PALETTE["text_disabled"])
        self.matrix_tree.bind("<Double-1>", self._matrix_double_click)
        self._matrix_items.clear()
        diff_count = 0
        missing_count = 0
        for idx, r in enumerate(data["rows"]):
            values = [r["product_id"], r["menu_type"], r["section"], r["display_name"]]
            for code in variants:
                cell = r["prices_by_variant"].get(code)
                values.append(fmt_price(cell["final_price"]) if cell else "FALTA")
                values.append(("✓" if cell["active_in_variant"] else "—") if cell else "—")
            tags = ["even" if idx % 2 == 0 else "odd"]
            if r["missing_variants"]:
                tags.append("missing")
                missing_count += 1
            elif r["price_differs"]:
                tags.append("diff")
                diff_count += 1
            if not r["is_active"]:
                tags.append("inactive")
            iid = self.matrix_tree.insert("", "end", values=values, tags=tuple(tags))
            self._matrix_items[iid] = r
        self.matrix_summary_var.set(
            f"{len(data['rows'])} productos × {len(variants)} sucursales  ·  "
            f"{diff_count} con precio distinto  ·  {missing_count} con sucursal faltante"
        )
        self.set_status(f"Matriz: {len(data['rows'])} productos × {len(variants)} sucursales")

    def _matrix_double_click(self, event):
        iid = self.matrix_tree.identify_row(event.y)
        col = self.matrix_tree.identify_column(event.x)
        if not iid or not col or iid not in self._matrix_items:
            return
        row = self._matrix_items[iid]
        idx = int(col.replace("#", "")) - 1
        if idx < 4:
            return
        variants = self.controller.variants()
        v_idx = (idx - 4) // 2
        if v_idx >= len(variants):
            return
        code = variants[v_idx]
        is_active_col = (idx - 4) % 2 == 1
        cell = row["prices_by_variant"].get(code)
        if is_active_col:
            if cell is None:
                messagebox.showinfo(
                    "AutoCarta", f"Este producto no tiene precio en {code}.", parent=self)
                return
            try:
                self.controller.set_variant_active(
                    row["product_id"], code, not cell["active_in_variant"])
            except ValueError as exc:
                messagebox.showerror("AutoCarta", _human_error(exc), parent=self)
                return
            self.refresh_matrix()
            self.refresh_prices()
            return
        if cell is None:
            messagebox.showinfo(
                "AutoCarta", f"Sin precio en {code}. Usa '+ Nuevo producto' o "
                "importa el Excel de esa sucursal para darlo de alta.", parent=self)
            return
        answer = simpledialog.askstring(
            f"Editar precio · {code}",
            f"{row['display_name']}\nNuevo precio final en {code}:",
            initialvalue=fmt_price(cell["final_price"]).replace("—", ""), parent=self)
        if answer is None:
            return
        try:
            self.controller.edit_price(cell["product_price_id"], answer.strip())
        except (ValueError, InvalidOperation) as exc:
            messagebox.showerror("Precio inválido", _human_error(exc), parent=self)
            return
        self.refresh_matrix()
        self.refresh_prices()
        self.refresh_export_tab()

    # ------------------------------------------------------------------ #
    # Pestana 3: Importar Excel                                           #
    # ------------------------------------------------------------------ #
    def _build_excel_tab(self):
        tab = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(tab, text="  Importar Excel  ")
        top_card, top = THEME.make_card(tab, padding=(12, 8))
        top_card.pack(fill="x", pady=(0, 8))
        ttk.Button(
            top, text="Seleccionar archivo .xlsx", style="Secondary.TButton",
            command=self.choose_excel,
        ).pack(side="left")
        self.excel_path_var = tk.StringVar(value="(ningún archivo seleccionado)")
        ttk.Label(top, textvariable=self.excel_path_var, style="CardMuted.TLabel").pack(
            side="left", padx=12)
        ttk.Label(top, text="Redondeo:", style="Card.TLabel").pack(
            side="left", padx=(14, 6))
        self.excel_rule_var = tk.StringVar(
            value=RULE_LABELS.get(self.controller.settings["rounding_rule"],
                                  "Psicologico MVC"))
        ttk.Combobox(top, textvariable=self.excel_rule_var, width=18, state="readonly",
                     values=list(RULE_LABELS.values())).pack(side="left")
        ttk.Button(
            top, text="Analizar cambios (Vista previa)", style="Secondary.TButton",
            command=self.excel_preview,
        ).pack(side="left", padx=(14, 8))
        self.excel_apply_btn = ttk.Button(
            top, text="Aplicar importación (con respaldo automático)",
            style="Primary.TButton", command=self.excel_apply, state="disabled",
        )
        self.excel_apply_btn.pack(side="left")

        cards = ttk.Frame(tab)
        cards.pack(fill="x", pady=(0, 8))
        self.excel_card_vars = {}
        card_specs = (
            ("increased", "SUBIÓ", THEME.PALETTE["warning_bg"], THEME.PALETTE["warning_fg"]),
            ("decreased", "BAJÓ", THEME.PALETTE["success_bg"], THEME.PALETTE["success_fg"]),
            ("added", "NUEVO", THEME.PALETTE["info_bg"], THEME.PALETTE["info_fg"]),
            ("removed", "ELIMINADO", THEME.PALETTE["danger_bg"], THEME.PALETTE["danger_fg"]),
            ("unchanged", "IGUAL", THEME.PALETTE["heading_bg"], THEME.PALETTE["secondary_fg"]),
            ("skipped", "IGNORADAS", THEME.PALETTE["neutral_bg"], THEME.PALETTE["neutral_fg"]),
        )
        for key, label, bg_c, fg_c in card_specs:
            var = tk.StringVar(value="0")
            box = THEME.make_kpi_card(
                cards, label, var, bg=bg_c, fg=fg_c, border=bg_c, large=True)
            box.pack(side="left", fill="x", expand=True, padx=(0, 8))
            self.excel_card_vars[key] = var

        frame, self.excel_tree = self._tree(
            tab,
            ("Sucursal", "Carta", "Sección", "Producto", "Tipo", "Anterior", "Nuevo"),
            (105, 95, 135, 310, 105, 105, 105),
            height=16,
            anchors=("w", "w", "w", "w", "center", "e", "e"),
        )
        frame.pack(fill="both", expand=True)

    def choose_excel(self):
        path = filedialog.askopenfilename(
            parent=self, title="Seleccionar Excel de precios",
            filetypes=[("Excel", "*.xlsx"), ("Todos", "*.*")])
        if path:
            self._excel_path = path
            self.excel_path_var.set(os.path.basename(path))
            self._excel_report = None
            self.excel_apply_btn.configure(state="disabled")

    def _excel_rule_code(self):
        for code, label in RULE_LABELS.items():
            if label == self.excel_rule_var.get():
                return code
        return DEFAULT_RULE

    def excel_preview(self):
        if not self._excel_path:
            messagebox.showinfo(
                "AutoCarta", "Selecciona primero un archivo .xlsx.", parent=self)
            return
        try:
            report = self.controller.excel_preview(self._excel_path,
                                                   self._excel_rule_code())
        except Exception as exc:
            messagebox.showerror(
                "AutoCarta", f"No se pudo analizar el Excel:\n{_human_error(exc)}", parent=self)
            return
        if not report.get("entries") and not report.get("total_products"):
            messagebox.showerror(
                "AutoCarta",
                "El Excel no contiene filas de precios válidas (archivo vacío o "
                "sin hojas reconocidas). Verifica que sea la lista de precios "
                "correcta e inténtalo de nuevo.", parent=self)
            return
        self._excel_report = report
        counts = report.get("counts", {})
        for key, var in self.excel_card_vars.items():
            var.set(str(counts.get(key, 0) if key != "skipped"
                        else len(report.get("skipped_rows", []))))
        self.excel_tree.delete(*self.excel_tree.get_children())
        for idx, e in enumerate(report.get("entries", [])):
            self.excel_tree.insert("", "end", values=(
                e["variant"], e["menu_type"], e["section"], e["name"],
                e["change_type"], fmt_price(e["old_price"]), fmt_price(e["new_price"])),
                tags=("even" if idx % 2 == 0 else "odd",))
        self.excel_apply_btn.configure(state="normal")
        self.set_status(f"Vista previa lista: {sum(counts.values())} movimientos, "
                        f"{len(report.get('skipped_rows', []))} filas ignoradas.")

    def excel_apply(self):
        if not self._excel_path or self._excel_report is None:
            return
        if not messagebox.askyesno(
                "AutoCarta", "¿Aplicar la importación?\n"
                "Se creará un respaldo automático de la BD antes de aplicar.", parent=self):
            return
        try:
            report = self.controller.excel_apply(self._excel_path,
                                                 self._excel_rule_code())
        except Exception as exc:
            messagebox.showerror(
                "AutoCarta", f"Importación fallida:\n{_human_error(exc)}", parent=self)
            return
        self._excel_report = None
        self.excel_apply_btn.configure(state="disabled")
        self.set_status(f"Importación aplicada (lote {report.get('batch_id')}, "
                        "respaldo creado).")
        self.refresh_all()

    # ------------------------------------------------------------------ #
    # Pestana 4: Revisar Vínculos                                         #
    # ------------------------------------------------------------------ #
    def _build_links_tab(self):
        tab = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(tab, text="  Revisar Vínculos  ")
        top_card, top = THEME.make_card(tab, padding=(12, 8))
        top_card.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="Carta:", style="Card.TLabel").pack(side="left")
        self.link_template_var = tk.StringVar()
        self.link_template_cb = ttk.Combobox(top, textvariable=self.link_template_var,
                                             width=46, state="readonly")
        self.link_template_cb.pack(side="left", padx=(6, 12))
        self.link_template_cb.bind("<<ComboboxSelected>>", lambda e: self.refresh_slots())
        self.link_filter_var = tk.StringVar(value="Pendientes")
        cb = ttk.Combobox(top, textvariable=self.link_filter_var, width=12,
                          state="readonly", values=("Pendientes", "Todos"))
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda e: self.refresh_slots())
        ttk.Button(
            top, text="Re-escanear plantilla", style="Secondary.TButton",
            command=self.rescan_selected,
        ).pack(side="right")
        ttk.Button(
            top, text="Ubicar .tif maestro…", style="Secondary.TButton",
            command=self.relocate_master_file,
        ).pack(side="right", padx=(0, 8))

        split = ttk.PanedWindow(tab, orient="vertical")
        split.pack(fill="both", expand=True)

        cols = ("Página", "Platillo detectado", "Precio en carta",
                "Candidato sugerido", "Confianza", "Estado")
        tree_frame, self.slot_tree = self._tree(
            split, cols, (85, 320, 110, 290, 90, 140), height=12,
            anchors=("w", "w", "e", "w", "center", "center"))
        split.add(tree_frame, weight=3)
        self.slot_tree.bind("<<TreeviewSelect>>", self._on_slot_select)

        panel_card, panel = THEME.make_card(split, padding=12)
        split.add(panel_card, weight=1)
        header_row = ttk.Frame(panel, style="Card.TFrame")
        header_row.pack(fill="x", pady=(0, 8))
        ttk.Label(header_row, text="Resolver vínculo en 1 clic", style="Section.TLabel").pack(
            side="left")
        self.link_selected_var = tk.StringVar(
            value="Selecciona un vínculo de la lista superior")
        ttk.Label(header_row, textvariable=self.link_selected_var,
                  style="CardMuted.TLabel").pack(side="right")

        self.cand_buttons_frame = ttk.Frame(panel, style="Card.TFrame")
        self.cand_buttons_frame.pack(fill="x")
        self.cand_buttons: list[ttk.Button] = []
        for i in range(3):
            btn = ttk.Button(
                self.cand_buttons_frame, text=f"Candidato {i + 1}",
                style="Card.TButton", state="disabled",
                command=lambda idx=i: self.confirm_candidate(idx),
            )
            btn.pack(side="left", fill="x", expand=True, padx=(0 if i == 0 else 6, 0))
            self.cand_buttons.append(btn)

        manual = ttk.Frame(panel, style="Card.TFrame")
        manual.pack(fill="x", pady=(10, 0))
        ttk.Label(manual, text="Búsqueda manual:", style="Card.TLabel").pack(side="left")
        self.link_search_var = tk.StringVar()
        e = ttk.Entry(manual, textvariable=self.link_search_var, width=28)
        e.pack(side="left", padx=(6, 6))
        e.bind("<Return>", lambda ev: self.search_manual())
        ttk.Button(manual, text="Buscar", style="Secondary.TButton",
                   command=self.search_manual).pack(side="left")
        self.link_results = tk.Listbox(
            manual, height=3, width=54, font=THEME.FONTS["body"],
            bg=THEME.PALETTE["surface"], fg=THEME.PALETTE["text"],
            selectbackground=THEME.PALETTE["selection_bg"],
            selectforeground=THEME.PALETTE["selection_fg"],
            highlightbackground=THEME.PALETTE["border"], highlightthickness=1, bd=0,
        )
        self.link_results.pack(side="left", padx=10, fill="x", expand=True)
        ttk.Button(manual, text="Vincular seleccionado", style="Primary.TButton",
                   command=self.confirm_manual).pack(side="left", padx=(0, 6))
        ttk.Button(manual, text="Ignorar", style="Danger.TButton",
                   command=self.ignore_slot).pack(side="left")
        self._link_search_results: list[dict] = []
        self._link_templates: list[dict] = []

    def refresh_links_templates(self):
        self._link_templates = self.controller.templates()
        values = [f"{t['id']} · {t['name']}" for t in self._link_templates]
        self.link_template_cb.configure(values=values)
        if values and not self.link_template_var.get():
            self.link_template_var.set(values[0])
        self.refresh_slots()

    def _selected_template_id(self):
        label = self.link_template_var.get()
        if not label:
            return None
        try:
            return int(label.split("·")[0].strip())
        except ValueError:
            return None

    def refresh_slots(self):
        tid = self._selected_template_id()
        self.slot_tree.delete(*self.slot_tree.get_children())
        self._slot_items.clear()
        self._on_slot_select()
        if tid is None:
            return
        rows = self.controller.slots(tid, self.link_filter_var.get() == "Pendientes")
        for idx, s in enumerate(rows):
            iid = self.slot_tree.insert("", "end", values=(
                s["page_name"], s["matched_dish_text"], s["original_token"],
                s["suggested_name"], f"{s['confidence']:.0%}", s["status"]),
                tags=("even" if idx % 2 == 0 else "odd",))
            self._slot_items[iid] = s
        self.set_status(f"{len(rows)} vínculos mostrados de la carta {tid}.")

    def _selected_slot(self):
        sel = self.slot_tree.selection()
        if not sel:
            return None
        return self._slot_items.get(sel[0])

    def _on_slot_select(self, _event=None):
        s = self._selected_slot()
        if s:
            self.link_selected_var.set(
                f"Carta: {s['matched_dish_text']} · {s['original_token']}")
        else:
            self.link_selected_var.set("Selecciona un vínculo de la lista superior")
        for i, btn in enumerate(self.cand_buttons):
            if s and i < len(s["candidates"]):
                c = s["candidates"][i]
                price_txt = f" · ${fmt_price(c['price'])}" if c.get("price") is not None else ""
                btn.configure(
                    text=f"{i + 1}. {c['name']} · {c['confidence']:.0%}{price_txt}",
                    state="normal",
                )
            else:
                btn.configure(text=f"Candidato {i + 1}", state="disabled")

    def confirm_candidate(self, idx: int):
        s = self._selected_slot()
        if not s or idx >= len(s["candidates"]):
            return
        self._confirm_slot(s, s["candidates"][idx]["product_id"])

    def search_manual(self):
        q = self.link_search_var.get().strip()
        if not q:
            return
        self._link_search_results = self.controller.search_products(q)
        self.link_results.delete(0, "end")
        for p in self._link_search_results:
            self.link_results.insert(
                "end", f"{p['id']} · {p['display_name']} ({p['menu_type']})")

    def confirm_manual(self):
        s = self._selected_slot()
        sel = self.link_results.curselection()
        if not s or not sel:
            messagebox.showinfo(
                "AutoCarta", "Selecciona un vínculo y un producto.", parent=self)
            return
        self._confirm_slot(s, self._link_search_results[sel[0]]["id"])

    def _confirm_slot(self, slot, product_id):
        try:
            self.controller.confirm_slot(slot["slot_id"], product_id)
        except ValueError as exc:
            messagebox.showerror("AutoCarta", _human_error(exc), parent=self)
            return
        self.set_status(f"Vínculo confirmado: {slot['matched_dish_text']} → "
                        f"producto {product_id}.")
        self.refresh_slots()
        self.refresh_export_tab()

    def ignore_slot(self):
        s = self._selected_slot()
        if not s:
            return
        self.controller.ignore_slot(s["slot_id"])
        self.set_status("Vínculo ignorado (no se exportará).")
        self.refresh_slots()

    def relocate_master_file(self):
        tid = self._selected_template_id()
        if tid is None:
            messagebox.showinfo("AutoCarta", "Selecciona una carta primero.", parent=self)
            return
        path = filedialog.askopenfilename(
            parent=self, title="Ubicar el archivo maestro .tif de la carta",
            filetypes=[("Maestros", "*.tif *.tiff *.psd *.psb"), ("Todos", "*.*")])
        if not path:
            return
        try:
            out = self.controller.relocate_master(tid, path)
        except Exception as exc:
            messagebox.showerror("AutoCarta", _human_error(exc), parent=self)
            return
        self.set_status(f"Maestro re-ubicado: {out['file_path']}")
        self.refresh_export_tab()

    def rescan_selected(self):
        tid = self._selected_template_id()
        if tid is None:
            return
        self._run_async(lambda: self.controller.rescan(tid),
                        lambda r: (self.set_status(
                            f"Re-escaneo: {r['total_slots']} slots, "
                            f"{r['preserved_confirmations']} confirmaciones preservadas."),
                            self.refresh_slots()),
                        label=f"Re-escaneando carta {tid}…")

    # ------------------------------------------------------------------ #
    # Pestana 5: Exportar + Semaforo                                      #
    # ------------------------------------------------------------------ #
    def _build_export_tab(self):
        tab = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(tab, text="  Exportar + Semáforo  ")

        # Fila compacta de tarjetas KPI
        kpi_row = ttk.Frame(tab)
        kpi_row.pack(fill="x", pady=(0, 8))
        self.kpi_exp_ok = tk.StringVar(value="0")
        self.kpi_exp_dirty = tk.StringVar(value="0")
        self.kpi_exp_never = tk.StringVar(value="0")
        self.kpi_exp_icc = tk.StringVar(value=self.controller.settings["icc_profile"])
        for title, var, bg_c, fg_c in (
            ("AL DÍA", self.kpi_exp_ok, THEME.PALETTE["success_bg"], THEME.PALETTE["success_fg"]),
            ("CON CAMBIOS PENDIENTES", self.kpi_exp_dirty, THEME.PALETTE["warning_bg"], THEME.PALETTE["warning_fg"]),
            ("SIN EXPORTAR", self.kpi_exp_never, THEME.PALETTE["neutral_bg"], THEME.PALETTE["neutral_fg"]),
            ("PERFIL ICC ACTIVO", self.kpi_exp_icc, THEME.PALETTE["surface"], THEME.PALETTE["text"]),
        ):
            card = THEME.make_kpi_card(
                kpi_row, title, var, bg=bg_c, fg=fg_c,
                border=None if bg_c == THEME.PALETTE["surface"] else bg_c,
            )
            card.pack(side="left", fill="x", expand=True, padx=(0, 8))

        cols = ("Carta", "Páginas", "Compilada", "Semáforo", "Último exporte")
        frame, self.traffic_tree = self._tree(
            tab, cols, (350, 75, 90, 310, 180), height=7,
            anchors=("w", "center", "center", "w", "w"))
        frame.pack(fill="x")
        self.traffic_tree.tag_configure(
            "up_to_date", background=THEME.PALETTE["success_bg"],
            foreground=THEME.PALETTE["success_fg"])
        self.traffic_tree.tag_configure(
            "dirty", background=THEME.PALETTE["warning_bg"],
            foreground=THEME.PALETTE["warning_fg"])
        self.traffic_tree.tag_configure(
            "never_exported", background=THEME.PALETTE["neutral_bg"],
            foreground=THEME.PALETTE["neutral_fg"])
        self.traffic_tree.bind("<<TreeviewSelect>>", self._on_traffic_select)

        opts_card, opts = THEME.make_card(tab, padding=(12, 8))
        opts_card.pack(fill="x", pady=(8, 6))
        ttk.Label(opts, text="Perfil ICC:", style="Card.TLabel").pack(side="left")
        self.icc_var = tk.StringVar(value=self.controller.settings["icc_profile"])
        icc_cb = ttk.Combobox(opts, textvariable=self.icc_var, width=22, state="readonly",
                              values=ICC_CHOICES)
        icc_cb.pack(side="left", padx=(6, 14))
        icc_cb.bind("<<ComboboxSelected>>",
                    lambda _e: self.kpi_exp_icc.set(self.icc_var.get()))
        self.opt_jpg = tk.BooleanVar(value=True)
        self.opt_highlight = tk.BooleanVar(value=True)
        self.opt_pdf = tk.BooleanVar(value=True)
        self.opt_tiff = tk.BooleanVar(value=True)
        self.opt_clean = tk.BooleanVar(value=True)
        for var, text in ((self.opt_jpg, "JPGs de revisión"),
                          (self.opt_highlight, "Resaltar cambios"),
                          (self.opt_pdf, "PDF CMYK 300 DPI"),
                          (self.opt_tiff, "TIFF CMYK"),
                          (self.opt_clean, "Limpiar grupos Viejo/ANTIGUOS")):
            ttk.Checkbutton(opts, text=text, style="Card.TCheckbutton",
                            variable=var).pack(side="left", padx=6)

        btns = ttk.Frame(tab)
        btns.pack(fill="x", pady=(0, 8))
        ttk.Button(
            btns, text="Exportar seleccionada (Rápido 0% Photoshop)",
            style="Primary.TButton", command=self.export_selected_fast,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            btns, text="Exportar solo modificadas (Rápido)",
            style="Secondary.TButton", command=self.export_dirty_fast,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            btns, text="Generar .tif Editable (Photoshop)",
            style="Secondary.TButton", command=self.export_photoshop,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            btns, text="Abrir carpeta de salida",
            style="Secondary.TButton", command=self.open_output_folder,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            btns, text="Copiar resumen de cambios",
            style="Secondary.TButton", command=self.copy_changes_summary,
        ).pack(side="left", padx=(0, 8))
        self.export_progress = ttk.Progressbar(btns, mode="indeterminate", length=140)
        self.export_progress.pack(side="right", padx=(8, 0))

        viewer_card, viewer = THEME.make_card(tab, padding=10)
        viewer_card.pack(fill="both", expand=True)
        nav = ttk.Frame(viewer, style="Card.TFrame")
        nav.pack(fill="x", pady=(0, 8))
        ttk.Button(nav, text="< Anterior", style="Secondary.TButton",
                   command=lambda: self.step_page(-1)).pack(side="left")
        self.page_label_var = tk.StringVar(value="Pag 0 de 0")
        ttk.Label(nav, textvariable=self.page_label_var,
                  style="Section.TLabel").pack(side="left", padx=12)
        ttk.Button(nav, text="Siguiente >", style="Secondary.TButton",
                   command=lambda: self.step_page(1)).pack(side="left")
        self.highlight_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            nav, text="Vista Normal / Resaltar Cambios", style="Card.TCheckbutton",
            variable=self.highlight_var, command=self.show_current_page,
        ).pack(side="left", padx=16)
        self.validation_var = tk.StringVar(value="Validación: (sin exporte reciente)")
        ttk.Label(nav, textvariable=self.validation_var,
                  style="CardMuted.TLabel").pack(side="right")

        self.viewer_frame = tk.Frame(
            viewer, bg=THEME.PALETTE["lightbox_bg"], bd=0)
        self.viewer_frame.pack(fill="both", expand=True)
        self.viewer_label = tk.Label(
            self.viewer_frame,
            anchor="center",
            bg=THEME.PALETTE["lightbox_bg"],
            fg=THEME.PALETTE["lightbox_fg"],
            font=THEME.FONTS["body"],
            text="Exporta una carta para ver sus páginas aquí (mesa de luz).",
        )
        self.viewer_label.pack(fill="both", expand=True)
        self.viewer_frame.bind("<Configure>", self._on_viewer_resize)

    def _traffic_display_label(self, t: dict) -> str:
        state = t.get("state")
        if state == "up_to_date":
            return "● Al día"
        if state == "dirty":
            n = t.get("changed_count") or 0
            return f"● {n} cambios" if n else f"● {t.get('label', 'Pendiente')}"
        return "○ Sin exportar"

    def refresh_export_tab(self):
        rows = self.controller.traffic_light()
        self.traffic_tree.delete(*self.traffic_tree.get_children())
        self._traffic_items.clear()
        counts = {"up_to_date": 0, "dirty": 0, "never_exported": 0}
        for t in rows:
            state = t["state"]
            if state in counts:
                counts[state] += 1
            last = t["last_export"]
            iid = self.traffic_tree.insert("", "end", values=(
                t["name"], t["pages"], "Sí" if t["compiled"] else "No",
                self._traffic_display_label(t),
                last["exported_at"] if last else "—"),
                tags=(state,))
            self._traffic_items[iid] = t
        self.kpi_exp_ok.set(str(counts["up_to_date"]))
        self.kpi_exp_dirty.set(str(counts["dirty"]))
        self.kpi_exp_never.set(str(counts["never_exported"]))
        self.kpi_exp_icc.set(self.icc_var.get())

    def copy_changes_summary(self):
        rows = self.controller.traffic_light()
        lines = [
            f"AutoCarta · Resumen de cartas ({self.controller.brand_code} / "
            f"{self.controller.variant_code})",
            f"Perfil ICC: {self.icc_var.get()}",
            "",
        ]
        for t in rows:
            status = self._traffic_display_label(t)
            last = t.get("last_export")
            when = f" (último: {last['exported_at']})" if last else ""
            lines.append(f"- {t['name']}: {status}{when}")
            changed = t.get("changed_products") or []
            if changed:
                names = ", ".join(p.get("display_name", "") for p in changed[:5] if p.get("display_name"))
                extra = f" (+{len(changed) - 5} más)" if len(changed) > 5 else ""
                if names:
                    lines.append(f"  Cambios: {names}{extra}")
        summary = "\n".join(lines)
        self.clipboard_clear()
        self.clipboard_append(summary)
        self.update_idletasks()
        self.set_status("Resumen de cambios copiado al portapapeles.")

    def _selected_traffic(self):
        sel = self.traffic_tree.selection()
        if not sel:
            messagebox.showinfo(
                "AutoCarta", "Selecciona una carta primero.", parent=self)
            return None
        return self._traffic_items.get(sel[0])

    def _export_options(self):
        return {"icc_profile": self.icc_var.get(),
                "export_jpg": self.opt_jpg.get(),
                "highlight_changes": self.opt_highlight.get(),
                "export_pdf": self.opt_pdf.get(),
                "export_tiff": self.opt_tiff.get(),
                "clean_legacy_groups": self.opt_clean.get()}

    def _on_traffic_select(self, _event=None):
        t = self._selected_traffic() if self.traffic_tree.selection() else None
        if not t or not t["last_export"]:
            return
        pages = self.controller.export_pages_from_dir(t["last_export"]["out_dir"])
        if pages:
            summary = {}
            spath = os.path.join(t["last_export"]["out_dir"], "run_summary.json")
            if os.path.isfile(spath):
                try:
                    with open(spath, encoding="utf-8") as fh:
                        summary = json.load(fh)
                except Exception:
                    summary = {}
            self.load_viewer(pages, summary.get("validation"),
                             summary.get("icc_final") or summary.get("icc_profile"))

    def export_selected_fast(self):
        t = self._selected_traffic()
        if t is None:
            return
        opts = self._export_options()
        self._run_async(
            lambda: self.controller.export_fast(t["template_id"], opts),
            self._export_done, label=f"Exportando {t['name']} (rápido)…",
            progress=self.export_progress)

    def export_dirty_fast(self):
        dirty = self.controller.dirty_template_ids()
        if not dirty:
            messagebox.showinfo(
                "AutoCarta", "No hay cartas modificadas pendientes.", parent=self)
            return
        opts = self._export_options()

        def job():
            return [self.controller.export_fast(tid, opts) for tid in dirty]
        self._run_async(job, lambda results: self._export_done(results[-1],
                        extra=f"{len(results)} cartas exportadas. "),
                        label=f"Exportando {len(dirty)} cartas modificadas…",
                        progress=self.export_progress)

    def export_photoshop(self):
        t = self._selected_traffic()
        if t is None:
            return
        pids = self.controller.photoshop_running_pids()
        if pids:
            messagebox.showwarning(
                "AutoCarta · Photoshop abierto",
                f"{PS_OPEN_MSG}\n\nPhotoshop detectado (PID {', '.join(map(str, pids))}).",
                parent=self)
            return
        opts = self._export_options()
        self._run_async(
            lambda: self.controller.export_photoshop(t["template_id"], opts),
            self._export_done, label=f"Generando .tif editable de {t['name']}…",
            progress=self.export_progress)

    def _export_done(self, result, extra=""):
        if not result.get("ok", True):
            messagebox.showerror("AutoCarta",
                                 result.get("error") or "La exportación falló.",
                                 parent=self)
            return
        self.refresh_export_tab()
        self.load_viewer(result.get("pages") or [], result.get("validation"),
                         result.get("icc_final"))
        self.set_status(f"{extra}Exporte listo en {result['out_dir']}")

    def open_output_folder(self):
        t = self._selected_traffic() if self.traffic_tree.selection() else None
        target = (t["last_export"]["out_dir"] if t and t["last_export"]
                  else self.controller.exports_root)
        try:
            self.controller.open_folder(target)
        except Exception as exc:
            messagebox.showerror("AutoCarta", _human_error(exc), parent=self)

    # ------------------------------------------------------------------ #
    # Visor de paginas (PIL.ImageTk)                                      #
    # ------------------------------------------------------------------ #
    def load_viewer(self, pages: list[dict], validation=None, icc_final=None):
        self._viewer_pages = [p for p in pages if p.get("normal_path")
                              or p.get("changes_path")]
        self._viewer_index = 0
        if validation:
            ok = validation.get("ok")
            self.validation_var.set(
                f"Validación: {'OK' if ok else 'CON ERRORES'} · CMYK · 300 DPI · "
                f"{icc_final or 'perfil original'}")
        else:
            self.validation_var.set("Validación: (sin datos)")
        self.show_current_page()

    def step_page(self, delta: int):
        if not self._viewer_pages:
            return
        self._viewer_index = (self._viewer_index + delta) % len(self._viewer_pages)
        self.show_current_page()

    def _on_viewer_resize(self, _event=None):
        if self._viewer_orig_img is None:
            return
        if self._viewer_resize_after is not None:
            self.after_cancel(self._viewer_resize_after)
        self._viewer_resize_after = self.after(70, self._render_viewer_image)

    def _render_viewer_image(self):
        from PIL import Image, ImageTk
        self._viewer_resize_after = None
        if self._viewer_orig_img is None:
            return
        w = self.viewer_frame.winfo_width()
        h = self.viewer_frame.winfo_height()
        max_w = max(240, w - 24) if w > 40 else 880
        max_h = max(180, h - 24) if h > 40 else 560
        img = self._viewer_orig_img.copy()
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
        img.thumbnail((max_w, max_h), resample)
        self._photo = ImageTk.PhotoImage(img)
        self.viewer_label.configure(image=self._photo, text="")

    def show_current_page(self):
        from PIL import Image
        n = len(self._viewer_pages)
        if n == 0:
            self._viewer_orig_img = None
            self.page_label_var.set("Pag 0 de 0")
            return
        page = self._viewer_pages[self._viewer_index]
        self._viewer_highlight = self.highlight_var.get()
        path = (page.get("changes_path") if self._viewer_highlight
                and page.get("changes_path") else page.get("normal_path"))
        self.page_label_var.set(f"Pag {self._viewer_index + 1} de {n}")
        if not path or not os.path.isfile(path):
            self._viewer_orig_img = None
            self.viewer_label.configure(image="", text="Página no disponible.")
            return
        try:
            with Image.open(path) as loaded:
                self._viewer_orig_img = loaded.copy()
        except (OSError, ValueError):
            self._viewer_orig_img = None
            self.viewer_label.configure(
                image="", text="Página no disponible (archivo dañado o bloqueado).")
            return
        self._render_viewer_image()

    # ------------------------------------------------------------------ #
    # Configuracion                                                       #
    # ------------------------------------------------------------------ #
    def open_settings(self):
        dlg = tk.Toplevel(self)
        dlg.title("Configuración · AutoCarta Portable")
        dlg.geometry("760x440")
        dlg.configure(bg=self.BG)
        dlg.transient(self)
        dlg.grab_set()
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        card, body = THEME.make_card(dlg, padding=16)
        card.pack(fill="both", expand=True, padx=14, pady=14)
        cfg = dict(self.controller.settings)
        ttk.Label(
            body, text="Photoshop (detección en solo lectura, CC 2019 preferido):",
            style="Card.TLabel",
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        installs = safety.detect_photoshop_installations()
        ps_values = [f"{i['name']} · {i['exe_path']}" for i in installs if i["exists"]]
        ps_var = tk.StringVar(value=cfg.get("photoshop_exe") or "")
        ps_cb = ttk.Combobox(body, textvariable=ps_var, width=78, values=ps_values)
        ps_cb.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 10))

        def detect():
            fresh = safety.detect_photoshop_installations()
            vals = [f"{i['name']} · {i['exe_path']}" for i in fresh if i["exists"]]
            ps_cb.configure(values=vals)
            if vals:
                ps_var.set(fresh[0]["exe_path"])
        ps_btns = ttk.Frame(body, style="Card.TFrame")
        ps_btns.grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 8))
        ttk.Button(ps_btns, text="Detectar de nuevo", style="Secondary.TButton",
                   command=detect).pack(side="left", padx=(0, 8))
        ttk.Button(ps_btns, text="Examinar…", style="Secondary.TButton",
                   command=lambda: self._browse_ps(ps_var, dlg)).pack(side="left")

        ttk.Label(body, text="Perfil ICC por defecto:", style="Card.TLabel").grid(
            row=3, column=0, sticky="w", pady=(10, 4))
        icc_var = tk.StringVar(value=cfg.get("icc_profile", SETTINGS.DEFAULT_ICC))
        ttk.Combobox(body, textvariable=icc_var, values=ICC_CHOICES, width=30,
                     state="readonly").grid(row=3, column=1, sticky="w", pady=(10, 4))
        ttk.Label(body, text="Regla de redondeo por defecto:", style="Card.TLabel").grid(
            row=4, column=0, sticky="w", pady=4)
        rule_var = tk.StringVar(value=RULE_LABELS.get(cfg.get("rounding_rule"),
                                                      "Psicologico MVC"))
        ttk.Combobox(body, textvariable=rule_var, values=list(RULE_LABELS.values()),
                     width=30, state="readonly").grid(row=4, column=1, sticky="w", pady=4)
        ttk.Label(
            body, text="Carpeta de exportaciones (dentro de la carpeta portable):",
            style="Card.TLabel",
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(12, 4))
        exp_var = tk.StringVar(value=cfg.get("exports_dir", ""))
        ttk.Entry(body, textvariable=exp_var, width=76).grid(row=6, column=0, sticky="ew")
        ttk.Button(body, text="Examinar…", style="Secondary.TButton",
                   command=lambda: self._browse_exports(exp_var, dlg)).grid(
            row=6, column=1, sticky="w", padx=(8, 0))

        def save():
            rule_code = next((c for c, l in RULE_LABELS.items()
                              if l == rule_var.get()), DEFAULT_RULE)
            ps_value = ps_var.get().strip()
            if " · " in ps_value:
                ps_value = ps_value.split(" · ", 1)[1]
            new_cfg = dict(cfg)
            new_cfg.update({"photoshop_exe": ps_value, "icc_profile": icc_var.get(),
                            "rounding_rule": rule_code, "exports_dir": exp_var.get().strip()})
            if not safety.is_within(new_cfg["exports_dir"], self.controller.workspace_dir):
                messagebox.showerror(
                    "AutoCarta", "La carpeta de exportaciones debe estar dentro de la "
                    "carpeta portable de la app.", parent=dlg)
                return
            try:
                self.controller.save_settings(new_cfg)
            except Exception as exc:
                messagebox.showerror("AutoCarta", _human_error(exc), parent=dlg)
                return
            self.icc_var.set(new_cfg["icc_profile"])
            self.kpi_exp_icc.set(new_cfg["icc_profile"])
            dlg.destroy()
            self.set_status("Configuración guardada en config.json (carpeta portable).")

        actions = ttk.Frame(body, style="Card.TFrame")
        actions.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(18, 0))
        ttk.Button(actions, text="Ver backups", style="Secondary.TButton",
                   command=self.open_backups).pack(side="left")
        ttk.Button(actions, text="Guardar configuración", style="Primary.TButton",
                   command=save).pack(side="right")
        ttk.Button(actions, text="Cancelar", style="Secondary.TButton",
                   command=dlg.destroy).pack(side="right", padx=(0, 8))
        body.columnconfigure(0, weight=1)
        THEME.center_window(dlg, self)

    def _browse_ps(self, var, parent=None):
        path = filedialog.askopenfilename(
            parent=parent or self, title="Seleccionar Photoshop.exe",
            filetypes=[("Photoshop", "Photoshop.exe"), ("Ejecutable", "*.exe")])
        if path:
            var.set(path)

    def _browse_exports(self, var, parent=None):
        path = filedialog.askdirectory(parent=parent or self, title="Carpeta de exportaciones",
                                       initialdir=self.controller.workspace_dir)
        if path:
            if not safety.is_within(path, self.controller.workspace_dir):
                messagebox.showerror(
                    "AutoCarta", "Por seguridad, la carpeta de exportaciones debe estar "
                    "dentro de la carpeta portable.", parent=parent or self)
                return
            var.set(path)

    def open_backups(self):
        dlg = tk.Toplevel(self)
        dlg.title("Backups automáticos (rotación máx. 20)")
        dlg.geometry("680x400")
        dlg.configure(bg=self.BG)
        dlg.transient(self)
        dlg.grab_set()
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        frame, tree = self._tree(
            dlg, ("Archivo", "Tamaño (KB)", "Fecha"),
            (360, 110, 170), height=13, anchors=("w", "e", "center"))
        frame.pack(fill="both", expand=True, padx=14, pady=(14, 8))
        import datetime as _dt
        for idx, b in enumerate(self.controller.list_backups()):
            tree.insert("", "end", values=(
                b["name"], f"{b['size'] / 1024:.0f}",
                _dt.datetime.fromtimestamp(b["mtime"]).strftime("%Y-%m-%d %H:%M:%S")),
                tags=("even" if idx % 2 == 0 else "odd",))
        bar = ttk.Frame(dlg, padding=(14, 0, 14, 14))
        bar.pack(fill="x")
        ttk.Button(bar, text="Cerrar", style="Secondary.TButton",
                   command=dlg.destroy).pack(side="right")
        THEME.center_window(dlg, self)