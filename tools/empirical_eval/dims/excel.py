"""Colector Excel <-> catálogo <-> Revisor de la Evaluación Empírica.

Construye un corpus sintético autocontenido (SQLite + ``.xlsx`` sucio) en un
``TemporaryDirectory`` con verdad de terreno conocida:

- 5 cambios de precio reales (algunos con ``$``, espacios o decimales).
- 4 platillos sin cambio (con variación de espacios/mayúsculas que NO debe
  contar como cambio ni como alta).
- 3 altas nuevas que faltan en la carta.
- 2 platillos en catálogo/carta que ya no vienen en el Excel (bajas).
- 3 errores de dedo deliberados (2 typos dentro de filas con cambio de precio
  y 1 sin acentos), que el spellcheck debe marcar y el diff debe emparejar
  por similitud sin inventar altas/bajas.

Evalúa ``diff_excel_vs_catalog``, ``audit_catalog_vs_cards`` (slots que
simulan la carta) y ``check_dish_batch`` contra esa verdad de terreno.
"""
from __future__ import annotations

import sqlite3
import tempfile
import time
import unicodedata
from pathlib import Path

from openpyxl import Workbook

NOW = "2026-11-24T00:00:00+00:00"
MENU = "desayunos"
SHEET = "desayunos"

# (nombre en catálogo, precio catálogo, nombre en Excel o None si ya no viene,
#  precio crudo en Excel)
_CORPUS = [
    # Cambios de precio reales
    ("Chilaquiles", 150, "Chilaqiles", "$165.00"),          # typo + precio nuevo
    ("Huevos rancheros", 120, "Huevos rrancheros", 135),    # typo + precio nuevo
    ("Sopa de tortilla", 95, "Sopa de tortilla", "$110"),
    ("Enchiladas suizas", 160, "Enchiladas suizas", " 175.00 "),
    ("Mole poblano", 185, "Mole poblano", 210.0),
    # Sin cambio (variaciones menores que no deben ser falsos positivos)
    ("Tamales de la casa", 80, "Tamales de la casa", 80),
    ("Quesadillas de huitlacoche", 145, "QUESADILLAS DE HUITLACOCHE", 145),
    ("Agua de horchata", 55, "  Agua   de  horchata ", 55),
    ("Flan napolitano", 60, "Flan napolitano", 60),
    # Typo de acentos, mismo precio (debe marcarse, no debe ser alta/baja)
    ("Jamón con piña", 140, "Jamon con pina", 140),
    # Bajas: están en catálogo/carta pero ya no vienen en el Excel
    ("Michelada clásica", 75, None, None),
    ("Papas a la francesa", 65, None, None),
]

# Altas nuevas: vienen en el Excel pero no existen en el catálogo
_ADDITIONS = [
    ("Tarta de limón", 110),
    ("Chiles en nogada", 230),
    ("Tlayudas oaxaqueñas", 130),
]

# Nombres en Excel con error deliberado (normalizados para comparar)
_TYPO_NAMES = {"chilaqiles", "huevos rrancheros", "jamon con pina"}

# Carta simulada (slots): todo enlazado EXCEPTO Flan napolitano (faltante).
# Enchiladas llega como texto con typo sin enlazar (probable) y hay un
# platillo fantasma extra solo en carta.
_CARD_ONLY = "Platillo fantasma"
_AUDIT_MISSING_EXPECTED = {"flan napolitano"}

_MVC_HEADER = ["Cantidad", "Producto", "Precio actual", "% costo", "$ costo",
               "% util", "$ util", "Incremento %", "$ incremento",
               "Precio final", "Notas"]


def _norm_name(name: str) -> str:
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(text.casefold().split()).strip()


def _as_float(value) -> float | None:
    if value is None:
        return None
    try:
        return float(str(value).replace("$", "").replace(",", "").strip())
    except (ValueError, TypeError):
        return None


def _build_corpus(root: Path):
    from autocarta.db.repository import CatalogRepository
    from autocarta.excel.importer import canonical_name

    db_path = root / "catalogo_empirico.sqlite"
    repo = CatalogRepository(str(db_path))
    conn = repo.conn
    try:
        brand_id = conn.execute(
            "INSERT INTO brands (code, name, created_at) VALUES ('MVC','Mi Viejo Café',?)",
            (NOW,)).lastrowid
        variant_id = conn.execute(
            "INSERT INTO variants (brand_id, code, name) VALUES (?,'puebla','Puebla')",
            (brand_id,)).lastrowid
        ids: dict[str, int] = {}
        for name, price, _excel_name, _excel_price in _CORPUS:
            pid = conn.execute(
                "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
                " display_name, portion, is_active, created_at, updated_at)"
                " VALUES (?,?,'',?,?,NULL,1,?,?)",
                (brand_id, MENU, canonical_name(name), name, NOW, NOW)).lastrowid
            conn.execute(
                "INSERT INTO product_prices (product_id, variant_id, price_label,"
                " current_price, final_price, active_in_variant, updated_at)"
                " VALUES (?,?,'default',?,?,1,?)",
                (pid, variant_id, str(price), str(price), NOW))
            ids[name] = pid

        template_id = conn.execute(
            "INSERT INTO templates (brand_id, variant_id, menu_type, name, created_at)"
            " VALUES (?,?,?,?,?)",
            (brand_id, variant_id, MENU, "Desayunos Pag 1", NOW)).lastrowid

        def slot(key, index, dish_text, amount, product_id=None, confidence=0.95, status="confirmed"):
            conn.execute(
                "INSERT INTO blueprint_slots(template_id,slot_key,page_name,"
                "layer_index,layer_path,layer_name,layer_visible,token_start,"
                "token_end,amount_start,amount_end,original_token,original_amount,"
                "matched_dish_text,product_id,confidence,status,updated_at) "
                "VALUES(?,?,?,?,?,?,?,0,0,0,0,?,?,?,?,?,?,'t')",
                (template_id, key, "Pag 1", index, "Pag 1 / %d" % index,
                 dish_text.split()[0] if dish_text else "", 1,
                 "$%s" % amount if amount else "", str(amount),
                 dish_text, product_id, confidence, status))

        idx = 0
        for name, price, _en, _ep in _CORPUS:
            if _norm_name(name) in _AUDIT_MISSING_EXPECTED:
                continue  # Flan napolitano: faltante real en la carta
            dish_text = "Jamon con pina" if name == "Jamón con piña" else name
            slot("s%d" % idx, idx, dish_text, price, product_id=ids[name])
            idx += 1
        # Probable con typo (sin enlazar) y sobrante solo en carta
        slot("probable", idx, "Enchildas suizas", 160, product_id=None,
             confidence=0.0, status="unmatched")
        idx += 1
        slot("extra", idx, _CARD_ONLY, 55, product_id=None,
             confidence=0.0, status="unmatched")
        conn.commit()
    finally:
        repo.close()

    # Excel sucio (formato MVC, hoja "desayunos")
    xlsx_path = root / "precios_sucios.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET
    ws.append(_MVC_HEADER)
    ws.append(["", "ANTOJITOS"])
    excel_rows: list[tuple[str, object]] = []
    for _name, _cat_price, excel_name, excel_price in _CORPUS:
        if excel_name is None:
            continue
        ws.append(["1", excel_name, excel_price, None, None, None, None, None,
                   None, excel_price, ""])
        excel_rows.append((excel_name, excel_price))
    for name, price in _ADDITIONS:
        ws.append(["1", name, price, None, None, None, None, None, None, price, ""])
        excel_rows.append((name, price))
    ws.append(["", "TOTAL", None, None, None, None, None, None, None,
               sum(_as_float(p) or 0 for _n, p in excel_rows)])
    wb.save(str(xlsx_path))
    wb.close()
    return db_path, xlsx_path, brand_id, variant_id, excel_rows


def run_excel_eval(out_dir: Path, tier: str = "fast", app_dir: Path | None = None) -> dict:
    t0 = time.perf_counter()
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    metrics: dict = {}
    cases: list[dict] = []

    gt_price_changes = {
        name: _as_float(excel_price)
        for name, _p, excel_name, excel_price in _CORPUS
        if excel_name is not None and _as_float(excel_price) != float(_p)
    }
    gt_additions = {_norm_name(n) for n, _p in _ADDITIONS}
    gt_removals = {_norm_name(n) for n, _p, en, _ep in _CORPUS if en is None}

    try:
        with tempfile.TemporaryDirectory(prefix="empirical_excel_") as tmp:
            db_path, xlsx_path, brand_id, variant_id, excel_rows = _build_corpus(Path(tmp))

            from autocarta.card_audit import audit_catalog_vs_cards
            from autocarta.excel_sync import diff_excel_vs_catalog
            from autocarta.spellcheck import check_dish_batch

            diff = diff_excel_vs_catalog(
                str(xlsx_path), str(db_path), brand_id, variant_id,
                selected_sheets=[{"sheet_name": SHEET, "menu_type": MENU}])
            audit = audit_catalog_vs_cards(str(db_path), brand_id, variant_id)
            spell = check_dish_batch([{"display_name": n} for n, _p in excel_rows])

            if not diff.get("ok"):
                failures.append("diff_excel_vs_catalog no ok: %s" % diff.get("error", ""))
                diff = {**diff, "matched": [], "to_add_candidates": [], "to_remove_candidates": []}
            if not audit.get("ok"):
                failures.append("audit_catalog_vs_cards no ok")
                audit = {**audit, "counts": {}, "missing_in_cards": [], "extra_in_cards": []}

            # --- Altas ---
            detected_add = {_norm_name(c.get("excel_name") or "") for c in diff.get("to_add_candidates") or []}
            additions_tp = len(gt_additions & detected_add)
            additions_fp = len(detected_add - gt_additions)
            additions_fn = len(gt_additions - detected_add)

            # --- Precios ---
            price_ok = 0
            price_fp = 0
            changed_by_product = {}
            for m in diff.get("matched") or []:
                if m.get("price_differs"):
                    changed_by_product[m.get("display_name") or ""] = _as_float(m.get("excel_price"))
            for prod_name, expected in gt_price_changes.items():
                got = changed_by_product.get(prod_name)
                if got is not None and expected is not None and abs(got - expected) < 1e-9:
                    price_ok += 1
            unchanged_names = {n for n, p, en, ep in _CORPUS
                               if en is not None and not (_norm_name(n) in
                                  {_norm_name(k) for k in gt_price_changes})}
            # Falsos cambios de precio sobre platillos sin cambio en el Excel
            for prod_name in changed_by_product:
                if _norm_name(prod_name) in unchanged_names or prod_name not in gt_price_changes:
                    if prod_name not in gt_price_changes:
                        price_fp += 1
            price_errors = (len(gt_price_changes) - price_ok) + price_fp

            # --- Ortografía ---
            spell_tp = spell_fp = 0
            flagged_norm = set()
            by_index = spell.get("by_index") or {}
            for i, (raw_name, _p) in enumerate(excel_rows):
                res = by_index.get(i) or by_index.get(str(i)) or {}
                if res.get("has_issues"):
                    flagged_norm.add(_norm_name(raw_name))
            spell_tp = len(_TYPO_NAMES & flagged_norm)
            spell_fp = len(flagged_norm - _TYPO_NAMES)
            spell_fn = len(_TYPO_NAMES - flagged_norm)

            # --- Bajas / sobrantes y auditoría ---
            detected_removals = {_norm_name(c.get("display_name") or "")
                                 for c in diff.get("to_remove_candidates") or []}
            removals_tp = len(gt_removals & detected_removals)
            audit_missing = int((audit.get("counts") or {}).get("missing_in_cards") or 0)
            audit_missing_names = {_norm_name(m.get("name") or "")
                                   for m in audit.get("missing_in_cards") or []
                                   if m.get("status") == "missing"}
            audit_missing_ok = audit_missing_names == _AUDIT_MISSING_EXPECTED

            # --- F1 global (altas + precios + typos) ---
            tp = additions_tp + price_ok + spell_tp
            fp = additions_fp + price_fp + spell_fp
            fn = additions_fn + (len(gt_price_changes) - price_ok) + spell_fn
            precision = tp / (tp + fp) if (tp + fp) else 0.0
            recall = tp / (tp + fn) if (tp + fn) else 0.0
            f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
            score = round(f1 * 100.0, 2)

            metrics = {
                "additions_tp": int(additions_tp),
                "additions_fp": int(additions_fp),
                "additions_fn": int(additions_fn),
                "price_changes_ok": int(price_ok),
                "price_errors": int(price_errors),
                "spell_flagged": int(spell_tp),
                "spell_expected": int(len(_TYPO_NAMES)),
                "audit_missing": int(audit_missing),
                "precision": round(precision, 4),
                "recall": round(recall, 4),
                "f1": round(f1, 4),
                "additions_expected": int(len(gt_additions)),
                "price_changes_expected": int(len(gt_price_changes)),
                "spell_fp": int(spell_fp),
                "removals_tp": int(removals_tp),
                "removals_expected": int(len(gt_removals)),
                "audit_extra_in_cards": int((audit.get("counts") or {}).get("extra_in_cards") or 0),
                "audit_probable_matches": int((audit.get("counts") or {}).get("probable_matches") or 0),
                "excel_rows": int(len(excel_rows)),
                "catalog_count": int((diff.get("summary") or {}).get("catalog_count") or 0),
                "evaluated_count": 2,
                "skipped_count": 0,
            }

            case_failures: list[str] = []
            if additions_fp:
                case_failures.append("altas inventadas: %s" % sorted(detected_add - gt_additions))
            if additions_fn:
                case_failures.append("altas no detectadas: %s" % sorted(gt_additions - detected_add))
            if price_errors:
                case_failures.append("%d error(es) en cambios de precio (ok=%d/%d)"
                                     % (price_errors, price_ok, len(gt_price_changes)))
            if spell_fn:
                case_failures.append("errores de dedo no marcados: %s" % sorted(_TYPO_NAMES - flagged_norm))
            if spell_fp:
                case_failures.append("marcados de más por el spellcheck: %s" % sorted(flagged_norm - _TYPO_NAMES))
            if not audit_missing_ok:
                case_failures.append("faltantes en carta distintos a los esperados: %s"
                                     % sorted(audit_missing_names))
            if removals_tp < len(gt_removals):
                case_failures.append("bajas en catálogo no detectadas: esperadas %s, detectadas %s"
                                     % (sorted(gt_removals), sorted(detected_removals & gt_removals)))
            failures.extend(case_failures)

            cases = [
                {"name": "excel_diff_precios_y_altas",
                 "ok": not (additions_fp or additions_fn or price_errors),
                 "summary": ("Excel: altas %d/%d y precios %d/%d correctos."
                             % (additions_tp, len(gt_additions), price_ok, len(gt_price_changes))),
                 "failures": [f for f in case_failures if "precio" in f or "altas" in f],
                 "metrics": {"additions_tp": int(additions_tp), "additions_fp": int(additions_fp),
                             "additions_fn": int(additions_fn), "price_changes_ok": int(price_ok),
                             "price_errors": int(price_errors)},
                 "artifacts": []},
                {"name": "excel_spellcheck_y_auditoria",
                 "ok": not (spell_fn or spell_fp or not audit_missing_ok),
                 "summary": ("Ortografía: %d/%d errores marcados; faltantes en carta %d."
                             % (spell_tp, len(_TYPO_NAMES), audit_missing)),
                 "failures": [f for f in case_failures if "precio" not in f and "altas" not in f],
                 "metrics": {"spell_flagged": int(spell_tp), "spell_expected": int(len(_TYPO_NAMES)),
                             "spell_fp": int(spell_fp), "audit_missing": int(audit_missing)},
                 "artifacts": []},
            ]
    except Exception as exc:
        failures.append("el corpus Excel falló: %s" % exc)
        metrics = {"additions_tp": 0, "additions_fp": 0, "additions_fn": int(len(gt_additions)),
                   "price_changes_ok": 0, "price_errors": int(len(gt_price_changes)),
                   "spell_flagged": 0, "spell_expected": int(len(_TYPO_NAMES)),
                   "audit_missing": 0, "precision": 0.0, "recall": 0.0, "f1": 0.0,
                   "evaluated_count": 0, "skipped_count": 0}
        score = 0.0
        cases = [{"name": "excel_diff_precios_y_altas", "ok": False,
                  "summary": "El corpus Excel sintético no se pudo evaluar.",
                  "failures": list(failures), "metrics": {}, "artifacts": []}]

    critical = (["errores en cambios de precio detectados por el diff"] if metrics.get("price_errors") else [])
    ok = not failures
    if failures:
        summary = "Excel: %s" % ("; ".join(failures[:2])[:220])
    else:
        summary = ("Excel: altas, precios y errores de dedo correctos "
                   "(F1 %.2f sobre el corpus sucio)." % metrics.get("f1", 0.0))
    return {
        "name": "excel",
        "ok": bool(ok),
        "score": round(float(score), 2),
        "summary": summary,
        "critical_failures": critical,
        "metrics": metrics,
        "cases": cases,
        "duration_s": round(time.perf_counter() - t0, 3),
    }
