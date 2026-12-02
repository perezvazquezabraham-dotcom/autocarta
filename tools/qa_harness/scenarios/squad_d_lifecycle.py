"""Escuadrón D — Excels sucios, onboarding y ciclo de vida del proyecto.

Cuatro workers independientes sobre copias aisladas de ``01_AUTOCARTA_APP``.
Ninguno toca los maestros originales ni ``02_CARTAS``.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from decimal import Decimal

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools.qa_harness.bridge_harness import IsolatedWorkspace  # noqa: E402
from tools.qa_harness.scenarios import OracleResult  # noqa: E402

SQUAD_ID = "D"
SQUAD_NAME = "Excels Sucios, Onboarding y Ciclo de Vida"

_D1_NAME = "D1_dirty_excels"
_D2_NAME = "D2_brand_dedupe_and_sections"
_D3_NAME = "D3_autocarta_roundtrip"
_D4_NAME = "D4_delete_discard_reopen"


def _result(name: str, failures: list[str], summary: str, metrics: dict) -> OracleResult:
    return OracleResult(
        name=name,
        ok=not failures,
        summary=summary,
        failures=list(failures),
        metrics=dict(metrics),
    )


def _crashed(name: str, exc: Exception) -> OracleResult:
    return OracleResult(
        name=name,
        ok=False,
        summary=f"Excepción en el worker: {exc!r}",
        failures=[repr(exc)],
        metrics={},
    )


def _integrity(db_path: str) -> str:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        return str(row[0]) if row else ""
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# D1 — Excels sucios                                                          #
# --------------------------------------------------------------------------- #
def _run_d1(app_dir: str, out_dir: str) -> OracleResult:
    try:
        from openpyxl import Workbook
        from autocarta.excel.importer import apply_import, preview_import
        from autocarta.webview_bridge import AutoCartaBridge

        failures: list[str] = []
        metrics: dict = {}
        xlsx_path = os.path.join(out_dir, "D1_excel_sucio.xlsx")
        os.makedirs(out_dir, exist_ok=True)

        wb = Workbook()
        ws = wb.active
        ws.title = "comidas"
        filas_comidas = [
            ("1 pza", "Chiles en Nogada", "$125.50"),
            ("1 pza", "CHILES   EN   NOGADA", "$120 IND"),   # duplicado, gana el último
            ("", "Café con Leche", "14€"),
            ("", "Té \xa0helado", "\xa0145"),                 # NBSP delante del precio
            ("", "Ensalada Gigante", "1,250.50"),
            ("", "Precio Ajustado", "=C3*1.1"),                # fórmula sin caché
            ("", "Precio Roto", "#REF!"),
            (None, None, None),                                 # fila en blanco
            ("", "Deuda", "-50"),                               # negativo
            ("", "Decimal Largo", "1234567890123.456789"),
            ("", "Postre Especial", 125.50),                    # numérico real
            ("", "Jarabe", "8"),
        ]
        for fila in filas_comidas:
            ws.append(fila)
        ws2 = wb.create_sheet("desayunos")
        for fila in [
            ("", "Crêpes", "55"),
            ("", "Omelette à la française", "60"),
            ("", "Panqué", "70"),
        ]:
            ws2.append(fila)
        wb.save(xlsx_path)
        wb.close()

        esperado = {
            "chiles en nogada": Decimal("120"),
            "cafe con leche": Decimal("14"),
            "te helado": Decimal("145"),
            "ensalada gigante": Decimal("1250.50"),
            "decimal largo": Decimal("1234567890123.456789"),
            "postre especial": Decimal("125.50"),
            "jarabe": Decimal("8"),
            "crepes": Decimal("55"),
            "omelette a la francaise": Decimal("60"),
            "panque": Decimal("70"),
        }
        malas = {"precio ajustado", "precio roto", "deuda"}

        with IsolatedWorkspace(app_dir, worker_name="d1_dirty") as ws_dir:
            db_path = os.path.join(ws_dir, "data", "autocarta.sqlite")

            preview = preview_import(xlsx_path, db_path, brand="MVC", rounding_rule="none")
            if getattr(preview, "applied", True):
                failures.append("preview_import escribió en la BD (debe ser solo lectura)")
            if not getattr(preview, "upserts", None):
                failures.append("preview_import no planeó ninguna fila válida")

            try:
                applied = apply_import(xlsx_path, db_path, brand="MVC", rounding_rule="none")
            except sqlite3.IntegrityError as exc:
                return _crashed(_D1_NAME, exc)

            if not getattr(applied, "applied", False):
                failures.append("apply_import no marcó la importación como aplicada")
            prev_names = {u.get("canonical_name") for u in preview.upserts}
            app_names = {u.get("canonical_name") for u in applied.upserts}
            if prev_names != app_names:
                failures.append(
                    f"preview/apply difieren: solo preview={sorted(prev_names - app_names)}, "
                    f"solo apply={sorted(app_names - prev_names)}"
                )

            razones = [str(s.get("reason")) for s in applied.skipped]
            if "duplicate_product" not in razones:
                failures.append("El nombre duplicado (mayúsculas/espacios) no se marcó como duplicate_product")
            if not any(r in {"section", "empty", "invalid_price"} for r in razones):
                failures.append("No se registraron filas malas como omitidas (fórmulas/#REF!/negativas/vacías)")

            conn = sqlite3.connect(db_path)
            try:
                conn.row_factory = sqlite3.Row
                filas = conn.execute(
                    "SELECT p.canonical_name AS cname, pp.final_price AS final, "
                    "pp.current_price AS actual, pp.raw_excel_price AS crudo "
                    "FROM product_prices pp "
                    "JOIN products p ON p.id=pp.product_id "
                    "JOIN brands b ON b.id=p.brand_id "
                    "WHERE LOWER(b.code)='mvc' AND pp.active_in_variant=1"
                ).fetchall()
            finally:
                conn.close()

            importados = {}
            for r in filas:
                importados[str(r["cname"])] = r
            for cname, valor in esperado.items():
                if cname not in importados:
                    failures.append(f"Falta el producto válido '{cname}' tras apply_import")
                    continue
                final = str(importados[cname]["final"] or "")
                try:
                    obtenido = Decimal(final)
                except Exception:
                    failures.append(f"Precio no decimal para '{cname}': {final!r}")
                    continue
                if obtenido != valor:
                    failures.append(
                        f"Precio mal importado para '{cname}': {final} (esperado {valor})"
                    )
            for cname in malas:
                if cname in importados:
                    failures.append(f"Fila inválida '{cname}' importada como producto")
            chk = _integrity(db_path)
            if chk.lower() != "ok":
                failures.append(f"PRAGMA integrity_check = {chk!r}")

            # El puente expone la importación bajo otros nombres; si algún día
            # añade preview_import/apply_import literales, también se ejercitan.
            Bridge = AutoCartaBridge
            expuesto = hasattr(Bridge, "preview_import") and hasattr(Bridge, "apply_import")
            metrics["bridge_preview_apply_exposed"] = expuesto
            if expuesto:
                bridge = AutoCartaBridge(workspace_dir=ws_dir)
                try:
                    a = bridge.preview_import(xlsx_path, "MVC")
                    b = bridge.apply_import(xlsx_path, "MVC")
                    if not a.get("ok", True) or not b.get("ok", False):
                        failures.append("preview_import/apply_import vía AutoCartaBridge fallaron")
                finally:
                    bridge.close()

            metrics.update({
                "upserts_preview": len(preview.upserts),
                "upserts_applied": len(applied.upserts),
                "skipped": len(applied.skipped),
                "skip_reasons": {r: razones.count(r) for r in sorted(set(razones))},
                "productos_en_bd": len(importados),
                "integrity_check": chk,
            })
        return _result(
            _D1_NAME,
            failures,
            (
                f"{len(applied.upserts)} filas válidas, {len(applied.skipped)} omitidas, "
                f"integrity={chk}, puentes={'sí' if expuesto else 'no expuesto'}"
                if not failures else f"{len(failures)} fallo(s) en importación sucia"
            ),
            metrics,
        )
    except Exception as exc:
        return _crashed(_D1_NAME, exc)


# --------------------------------------------------------------------------- #
# D2 — Dedupe de marca y normalización de secciones                           #
# --------------------------------------------------------------------------- #
def _run_d2(app_dir: str, out_dir: str) -> OracleResult:
    try:
        from autocarta.db.repository import CatalogRepository
        from autocarta.onboarding import _derive_brand_code, _section_for
        from autocarta.webview_bridge import _display_section

        failures: list[str] = []
        metrics: dict = {}
        n1 = "Sin título - 26 de nov 21.47.02"
        n2 = "Sin título - 26 de nov 21.18.22"

        with IsolatedWorkspace(app_dir, worker_name="d2_onboarding") as ws_dir:
            repo = CatalogRepository(os.path.join(ws_dir, "data", "autocarta.sqlite"))
            try:
                c1 = _derive_brand_code(n1, "a.psd", repo.conn)
                repo.ensure_brand(c1, n1)
                c2 = _derive_brand_code(n2, "b.psd", repo.conn)
                repo.ensure_brand(c2, n2)
                c3 = _derive_brand_code(n1, "a.psd", repo.conn)  # repetido exacto
            finally:
                repo.close()

        if c1 == c2:
            failures.append(f"Colisión de prefijo de 8 caracteres: {c1!r} == {c2!r}")
        if c3 != c1:
            failures.append(f"El nombre exacto repetido no recupera su código: {c3!r} != {c1!r}")
        if len({c1, c2}) != 2:
            failures.append("Los dos proyectos 'Sin título' no obtuvieron códigos distintos")
        metrics["brand_codes"] = [c1, c2, c3]

        genericos = ["Nuevo", "Copia", "Grupo 1", "Capa 2"]
        vistos = {}
        for g in genericos:
            vistos[g] = _display_section(g, "Pag 13")
            if vistos[g] != "Pag 13":
                failures.append(f"_display_section('{g}') -> {vistos[g]!r}, esperado 'Pag 13'")
        real = _display_section("ENSALADAS", "Pag 13")
        if real != "ENSALADAS":
            failures.append(f"_display_section('ENSALADAS') -> {real!r}")
        # _section_for ignora el último segmento (es el nombre de la capa), por eso
        # se añade un platillo al final para que la sección quede en parts[1:-1].
        sec_real = _section_for("Pag 13 / Nuevo / ENSALADAS / Chalupas", {}, [], "Pag 13")
        if sec_real != "ENSALADAS":
            failures.append(f"_section_for con carpeta genérica y sección real -> {sec_real!r}")
        sec_generica = _section_for("Pag 13 / Copia / Grupo 1 / Capa 2 / Precio", {}, [], "Pag 13")
        if sec_generica != "Pag 13":
            failures.append(f"_section_for sólamente genérico -> {sec_generica!r}, esperado 'Pag 13'")
        metrics.update({
            "display_section": vistos,
            "seccion_real": sec_real,
            "seccion_generica": sec_generica,
        })
        return _result(
            _D2_NAME,
            failures,
            (
                f"códigos={[c1, c2, c3]}, secciones genéricas -> Pag 13, real -> ENSALADAS"
                if not failures else f"{len(failures)} fallo(s) en dedupe/secciones"
            ),
            metrics,
        )
    except Exception as exc:
        return _crashed(_D2_NAME, exc)


# --------------------------------------------------------------------------- #
# D3 — Roundtrip .autocarta                                                   #
# --------------------------------------------------------------------------- #
def _norm_meta(raw) -> str:
    d = json.loads(raw or "{}")
    d.pop("compiled_manifest", None)  # se reescribe al importar
    return json.dumps(d, ensure_ascii=False, sort_keys=True)


def _norm_payload(raw) -> str:
    d = json.loads(raw or "{}")
    d.pop("template_id", None)  # ID remapeado por el archivo
    for pair in d.get("pairs") or []:
        if isinstance(pair, dict):
            pair.pop("slot_id", None)  # ID remapeado por el archivo
    return json.dumps(d, ensure_ascii=False, sort_keys=True)


def _snapshot_brand(db_path: str, code: str) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        filas = conn.execute(
            "SELECT * FROM brands WHERE LOWER(code)=LOWER(?)", (code,)
        ).fetchall()
        if not filas:
            return {k: [] for k in ("brands", "variants", "products", "prices", "templates", "links")}
        bid = filas[0]["id"]
        brands = sorted((str(r["code"]), str(r["name"])) for r in filas)
        variants = sorted(
            (str(r["code"]), str(r["name"] or ""), str(r["folder_hint"] or ""))
            for r in conn.execute("SELECT * FROM variants WHERE brand_id=?", (bid,))
        )
        products = sorted(
            (str(r["canonical_name"]), str(r["display_name"] or ""), str(r["menu_type"] or ""),
             str(r["section"] or ""), str(r["portion"] or ""), str(r["notes"] or ""))
            for r in conn.execute("SELECT * FROM products WHERE brand_id=?", (bid,))
        )
        prices = sorted(
            (str(r["canonical_name"] or ""), str(r["variant_code"] or ""),
             str(r["price_label"] or ""), str(r["current_price"] or ""),
             str(r["raw_excel_price"] or ""), str(r["final_price"] or ""),
             str(r["cost_amount"] or ""), str(r["cost_pct"] or ""),
             str(r["increment_pct"] or ""), int(r["active_in_variant"] or 0))
            for r in conn.execute(
                "SELECT pp.*, p.canonical_name, v.code AS variant_code "
                "FROM product_prices pp "
                "LEFT JOIN products p ON p.id=pp.product_id "
                "LEFT JOIN variants v ON v.id=pp.variant_id "
                "WHERE p.brand_id=?", (bid,)
            )
        )
        templates = sorted(
            (str(r["name"] or ""), os.path.basename(str(r["file_path"] or "")),
             str(r["file_name"] or ""), str(r["rel_path"] or ""),
             str(r["menu_type"] or ""), _norm_meta(r["metadata_json"]))
            for r in conn.execute("SELECT * FROM templates WHERE brand_id=?", (bid,))
        )
        has_links = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_link_groups'"
        ).fetchone()
        links = []
        if has_links:
            links = sorted(
                (str(r["group_id"]), str(r["page_slug"]), _norm_payload(r["payload_json"]))
                for r in conn.execute(
                    "SELECT l.* FROM price_link_groups l "
                    "JOIN templates t ON t.id=l.template_id WHERE t.brand_id=?", (bid,)
                )
            )
        return {
            "brands": brands, "variants": variants, "products": products,
            "prices": prices, "templates": templates, "links": links,
        }
    finally:
        conn.close()


def _first_diff(antes: list, despues: list) -> str:
    sa, sb = set(antes), set(despues)
    if sa - sb:
        return f"perdido={sorted(sa - sb)[:2]}"
    if sb - sa:
        return f"nuevo={sorted(sb - sa)[:2]}"
    return "mismo conjunto, distinto orden/contenido"


def _run_d3(app_dir: str, out_dir: str) -> OracleResult:
    try:
        from autocarta.webview_bridge import AutoCartaBridge

        failures: list[str] = []
        metrics: dict = {}
        os.makedirs(out_dir, exist_ok=True)
        archive_path = os.path.join(out_dir, "D3_PUEBLA.autocarta")

        with IsolatedWorkspace(app_dir, worker_name="d3_export") as ws_src:
            src_db = os.path.join(ws_src, "data", "autocarta.sqlite")
            antes = _snapshot_brand(src_db, "PUEBLA")
            b1 = AutoCartaBridge(workspace_dir=ws_src)
            try:
                exp = b1.export_project_file("PUEBLA", archive_path)
            finally:
                b1.close()
            if not exp.get("ok") or not os.path.isfile(archive_path):
                failures.append(f"export_project_file falló: {exp!r}")

        if os.path.isfile(archive_path):
            empty_source = os.path.join(out_dir, "_d3_empty_source")
            os.makedirs(empty_source, exist_ok=True)
            with IsolatedWorkspace(empty_source, worker_name="d3_import") as ws_dst:
                dst_db = os.path.join(ws_dst, "data", "autocarta.sqlite")
                b2 = AutoCartaBridge(workspace_dir=ws_dst)
                try:
                    imp = b2.import_project_file(archive_path)
                finally:
                    b2.close()
                if not imp.get("ok"):
                    failures.append(f"import_project_file falló: {imp!r}")
                despues = _snapshot_brand(dst_db, "PUEBLA")
                chk = _integrity(dst_db)
                if chk.lower() != "ok":
                    failures.append(f"PRAGMA integrity_check tras importar = {chk!r}")
                metrics["integrity_check"] = chk
        else:
            despues = {k: [] for k in ("brands", "variants", "products", "prices", "templates", "links")}

        for key in ("brands", "variants", "products", "prices", "templates", "links"):
            a, b = antes[key], despues[key]
            metrics[f"{key}_antes"] = len(a)
            metrics[f"{key}_despues"] = len(b)
            if a != b:
                failures.append(
                    f"{key}: {len(a)} antes vs {len(b)} después — {_first_diff(a, b)}"
                )
        metrics["archive_bytes"] = (
            os.path.getsize(archive_path) if os.path.isfile(archive_path) else 0
        )
        return _result(
            _D3_NAME,
            failures,
            (
                "paridad total: "
                + ", ".join(f"{k}={len(antes[k])}" for k in
                            ("brands", "variants", "products", "prices", "templates", "links"))
                if not failures else f"{len(failures)} fallo(s) de paridad en el roundtrip"
            ),
            metrics,
        )
    except Exception as exc:
        return _crashed(_D3_NAME, exc)


# --------------------------------------------------------------------------- #
# D4 — Borrar, descartar, reabrir                                             #
# --------------------------------------------------------------------------- #
def _run_d4(app_dir: str, out_dir: str) -> OracleResult:
    try:
        from autocarta.webview_bridge import AutoCartaBridge

        failures: list[str] = []
        metrics: dict = {}

        with IsolatedWorkspace(app_dir, worker_name="d4_del_discard") as ws_dir:
            db_path = os.path.join(ws_dir, "data", "autocarta.sqlite")
            conn = sqlite3.connect(db_path)
            try:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT pp.id, pp.final_price, p.canonical_name "
                    "FROM product_prices pp "
                    "JOIN products p ON p.id=pp.product_id "
                    "JOIN brands b ON b.id=p.brand_id "
                    "WHERE LOWER(b.code)='puebla' AND pp.active_in_variant=1 "
                    "ORDER BY pp.id LIMIT 1"
                ).fetchone()
                tpl = conn.execute(
                    "SELECT t.id, t.name FROM templates t "
                    "JOIN brands b ON b.id=t.brand_id "
                    "WHERE LOWER(b.code) NOT IN ('puebla', 'miviejop') "
                    "ORDER BY t.id LIMIT 1"
                ).fetchone()
                if tpl is None:
                    cur_b = conn.execute(
                        "INSERT INTO brands(code, name, created_at) "
                        "VALUES ('QATEMP', 'QA Temporal', '2026-12-01T00:00:00Z')"
                    )
                    tmp_bid = int(cur_b.lastrowid)
                    cur_v = conn.execute(
                        "INSERT INTO variants(brand_id, code, name) VALUES (?, 'General', 'General')",
                        (tmp_bid,),
                    )
                    tmp_vid = int(cur_v.lastrowid)
                    cur_t = conn.execute(
                        "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_name, created_at) "
                        "VALUES (?, ?, 'comidas', 'Carta QA Borrable', 'carta_qa.psd', '2026-12-01T00:00:00Z')",
                        (tmp_bid, tmp_vid),
                    )
                    conn.commit()
                    tpl = {"id": int(cur_t.lastrowid), "name": "Carta QA Borrable"}
            finally:
                conn.close()
            if row is None:
                return _result(_D4_NAME, ["No hay precio PUEBLA editable"],
                               "Sin fixture", {})
            ppid = int(row["id"])
            original = str(row["final_price"] or "")
            if tpl is None:
                return _result(_D4_NAME, ["No hay plantilla de la marca SINTTULO para borrar"],
                               "Sin fixture", {})
            tid = int(tpl["id"])
            tpl_name = str(tpl["name"] or "")

            b = AutoCartaBridge(workspace_dir=ws_dir)
            try:
                ed = b.edit_cell(ppid, "999", "none", True)
                if not ed.get("ok"):
                    failures.append(f"edit_cell falló: {ed!r}")
                db = b.delete_brand("MIVIEJOP")
                if not db.get("ok"):
                    failures.append(f"delete_brand falló: {db!r}")
                dt = b.delete_template(tid)
                if not dt.get("ok"):
                    failures.append(f"delete_template({tid}) falló: {dt!r}")
                close = b.confirm_app_close(None, discard_changes=True)
                if not close.get("ok"):
                    failures.append(f"confirm_app_close(discard) falló: {close!r}")
            finally:
                b.close()

            # Reabrir de cero: las eliminaciones deben quedar, la edición no.
            b2 = AutoCartaBridge(workspace_dir=ws_dir)
            b2.close()

            conn = sqlite3.connect(db_path)
            try:
                conn.row_factory = sqlite3.Row
                codes = [str(r[0]).upper() for r in conn.execute("SELECT code FROM brands")]
                nombres_tpl = [str(r[0]) for r in conn.execute("SELECT name FROM templates")]
                ids_tpl = [int(r[0]) for r in conn.execute("SELECT id FROM templates")]
                precio = conn.execute(
                    "SELECT final_price FROM product_prices WHERE id=?", (ppid,)
                ).fetchone()
                chk_row = conn.execute("PRAGMA integrity_check").fetchone()
            finally:
                conn.close()

            if "MIVIEJOP" in codes:
                failures.append("La marca MIVIEJOP resucitó tras descartar cambios")
            if "PUEBLA" not in codes:
                failures.append("La marca PUEBLA (superviviente) desapareció")
            if tid in ids_tpl or tpl_name in nombres_tpl:
                failures.append(f"La carta borrada ({tid}, {tpl_name!r}) resucitó")
            actual = str(precio[0] or "") if precio else "<falta>"
            if actual != original:
                failures.append(
                    f"La edición sin guardar NO se descartó: {actual!r} (original {original!r})"
                )
            chk = str(chk_row[0]) if chk_row else ""
            if chk.lower() != "ok":
                failures.append(f"PRAGMA integrity_check = {chk!r}")

            metrics.update({
                "precio_editado_id": ppid, "precio_original": original,
                "precio_tras_reabrir": actual, "marca_borrada": "MIVIEJOP",
                "plantilla_borrada_id": tid, "marcas_restantes": codes,
                "integrity_check": chk,
            })
        return _result(
            _D4_NAME,
            failures,
            (
                f"borrados permanecen, precio {ppid} volvió a {original}, integrity={chk}"
                if not failures else f"{len(failures)} fallo(s) al descartar/reabrir"
            ),
            metrics,
        )
    except Exception as exc:
        return _crashed(_D4_NAME, exc)


def run_squad(app_dir: str, out_dir: str) -> list[OracleResult]:
    os.makedirs(out_dir, exist_ok=True)
    return [
        _run_d1(app_dir, out_dir),
        _run_d2(app_dir, out_dir),
        _run_d3(app_dir, out_dir),
        _run_d4(app_dir, out_dir),
    ]
