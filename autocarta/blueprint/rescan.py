"""Re-escaneo inteligente de plantillas preservando confirmaciones manuales.

Cuando la disenadora mueve capas, reordena platillos, cambia colores o agrega
un platillo en Photoshop, ``rescan_template`` vuelve a inspeccionar el maestro
en solo lectura (sin pixeles, < 0.3 s) y re-empareja con el matcher
determinista de Fase 2, pero **preserva automaticamente** las decisiones
manuales previas (``confirmed`` / ``ignored``) con su ``product_id`` y
``price_label``:

  * Indice exacto: ``slot_key`` (mismo layer_path + ocurrencia) cuando el
    platillo sigue siendo el mismo.
  * Indice resiliente: ``(page_name, normalize_dish_key(matched_dish_text))``
    cuando esa clave es unica en la pagina; sobrevive reordenamientos,
    cambios de linea, desplazamientos de bbox y cambios de color CMYK.

Platillos nuevos o con texto cambiado reciben el resultado fresco del
emparejador (``auto_matched`` / ``needs_confirmation`` / ``unmatched``).
El maestro original jamas se modifica.
"""
from __future__ import annotations

import os
from collections import Counter
from datetime import datetime, timezone

from .matcher import build_file_blueprint, load_catalog, normalize_name
from .store import BlueprintStore
from ..inspector.tiff_psd_inspector import inspect_file

_DECISION_STATUSES = ("confirmed", "ignored")
_META_KEYS = ("width", "height", "dpi", "color_mode", "icc_profile_name",
              "size_bytes", "layer_count", "text_layer_count")


def normalize_dish_key(text: str | None) -> str:
    """Clave resiliente de platillo: sin acentos/gramajes/puntuacion."""
    return normalize_name(text or "")


def _decision_indexes(old_slots: list) -> tuple[dict, dict, dict]:
    """(exacto por slot_key, resiliente por pagina+platillo, platillo global)."""
    exact: dict = {}
    dish_counts: dict = {}
    global_counts: Counter = Counter()
    for s in old_slots:
        dish = normalize_dish_key(s.get("matched_dish_text"))
        if dish:
            k = (s.get("page_name"), dish)
            dish_counts[k] = dish_counts.get(k, 0) + 1
            global_counts[dish] += 1
    resilient: dict = {}
    global_unique: dict = {}
    for s in old_slots:
        if s.get("status") not in _DECISION_STATUSES:
            continue
        exact[s["slot_key"]] = s
        dish = normalize_dish_key(s.get("matched_dish_text"))
        if dish:
            k = (s.get("page_name"), dish)
            if dish_counts.get(k) == 1:
                resilient[k] = s
            if global_counts.get(dish) == 1:
                global_unique[dish] = s
    return exact, resilient, global_unique


def _link_indexes(old_slots: list) -> tuple[dict, dict]:
    """Vinculos ``auto_matched`` por slot_key y por posicion+importe."""
    exact: dict = {}
    by_pos: dict = {}
    for s in old_slots:
        if s.get("status") != "auto_matched" or s.get("product_id") is None:
            continue
        exact[s["slot_key"]] = s
        key = (s.get("layer_index"), s.get("line_index"),
               str(s.get("original_amount") or "").strip())
        by_pos.setdefault(key, s)
    return exact, by_pos


def _identity(slot: dict) -> tuple:
    return (slot.get("page_name"), normalize_dish_key(slot.get("matched_dish_text")))


def rescan_template(
    db_path: str,
    template_id: int,
    source_path: str | None = None,
    ignore_legacy: bool = True,
    inspect_result: dict | None = None,
) -> dict:
    """Re-escanea una plantilla preservando confirmaciones/ignorados.

    ``inspect_result`` opcional: inspeccion fresca ya calculada (la UI la
    reutiliza); si es ``None`` se llama ``inspect_file(source_path)`` en solo
    lectura. Devuelve un dict JSON-serializable con conteos por status,
    ``preserved_confirmations``, ``new_slots`` y ``removed_slots``.
    """
    store = BlueprintStore(db_path)
    try:
        bp = store.load_blueprint(template_id)
        template, old_slots = bp["template"], bp["slots"]
        source_path = source_path or template["file_path"]
        if inspect_result is None:
            inspect_result = inspect_file(source_path)
        if inspect_result.get("errors"):
            raise ValueError("inspeccion fallida: %s" % "; ".join(inspect_result["errors"]))
        row = store.conn.execute(
            "SELECT b.code AS brand_code, v.code AS variant_code "
            "FROM templates t JOIN brands b ON b.id=t.brand_id "
            "JOIN variants v ON v.id=t.variant_id WHERE t.id=?",
            (template_id,)).fetchone()
        if row is None:
            raise ValueError("plantilla sin marca/variante: %s" % template_id)
        catalog = load_catalog(db_path, row["brand_code"], row["variant_code"])
        fresh_bp = build_file_blueprint(inspect_result, catalog,
                                        template.get("menu_type") or "comidas",
                                        ignore_legacy=ignore_legacy)
        fresh = fresh_bp["slots"]

        exact, resilient, global_unique = _decision_indexes(old_slots)
        auto_exact, auto_pos = _link_indexes(old_slots)
        preserved = 0
        preserved_links = 0
        for s in fresh:
            dish = normalize_dish_key(s.get("matched_dish_text"))
            prev = exact.get(s["slot_key"])
            if prev is not None and normalize_dish_key(
                    prev.get("matched_dish_text")) != dish:
                prev = None
            if prev is None and dish:
                prev = resilient.get((s.get("page_name"), dish)) \
                    or global_unique.get(dish)
            if prev is not None:
                s["status"] = prev["status"]
                s["product_id"] = prev.get("product_id")
                s["price_label"] = prev.get("price_label") or "default"
                preserved += 1
                continue
            link = auto_exact.get(s["slot_key"]) or auto_pos.get(
                (s.get("layer_index"), s.get("line_index"),
                 str(s.get("original_amount") or "").strip()))
            if link is None:
                continue
            plabel = link.get("price_label") or "default"
            if s.get("product_id") is None:
                # El matcher fresco no logro vinculo: no degradar el menu.
                s["status"] = "auto_matched"
                s["product_id"] = link.get("product_id")
                s["price_label"] = plabel
                preserved_links += 1
            elif s.get("product_id") == link.get("product_id") and \
                    (s.get("price_label") or "default") == "default" and \
                    plabel != "default":
                # Mismo producto pero el matcher no conoce la etiqueta (opcion_2).
                s["price_label"] = plabel
                preserved_links += 1

        # new/removed por identidad de platillo (multiset, robusto a reordenamiento
        # y a reemplazos en la misma posicion); slots sin platillo por slot_key.
        old_dish_ids = Counter(_identity(s) for s in old_slots if _identity(s)[1])
        new_dish_ids = Counter(_identity(s) for s in fresh if _identity(s)[1])
        old_nodish = {s["slot_key"] for s in old_slots if not _identity(s)[1]}
        new_nodish = {s["slot_key"] for s in fresh if not _identity(s)[1]}
        new_slots = sum((new_dish_ids - old_dish_ids).values()) + len(new_nodish - old_nodish)
        removed_slots = sum((old_dish_ids - new_dish_ids).values()) + len(old_nodish - new_nodish)

        meta = dict(template.get("metadata_json") or {})
        for k in _META_KEYS:
            if inspect_result.get(k) is not None:
                meta[k] = inspect_result[k]
        meta["page_groups"] = sorted(
            {g.get("name") for g in inspect_result.get("groups") or []
             if (g.get("name") or "").lower().startswith("pag")})
        meta["last_rescanned_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if os.path.abspath(source_path) != os.path.abspath(template["file_path"]):
            # H2: solo el nombre de archivo; nunca filtrar rutas locales en SQLite.
            meta["last_rescan_source"] = os.path.basename(source_path)
        template["metadata_json"] = meta
        store.save_blueprint(template, fresh)
    finally:
        store.close()

    counts = {"auto_matched": 0, "confirmed": 0, "needs_confirmation": 0,
              "unmatched": 0, "ignored": 0}
    for s in fresh:
        counts[s["status"]] = counts.get(s["status"], 0) + 1
    warnings = list(fresh_bp["warnings"])
    if fresh_bp["legacy_skipped"]:
        warnings.append("%d capas legacy omitidas (ignore_legacy=True)"
                        % len(fresh_bp["legacy_skipped"]))
    return {
        "ok": True,
        "template_id": template_id,
        "template_name": template.get("name"),
        "source_path": os.path.abspath(source_path),
        "total_slots": len(fresh),
        "auto_matched": counts["auto_matched"],
        "confirmed": counts["confirmed"],
        "needs_confirmation": counts["needs_confirmation"],
        "unmatched": counts["unmatched"],
        "ignored": counts["ignored"],
        "preserved_confirmations": preserved,
        "preserved_links": preserved_links,
        "new_slots": new_slots,
        "removed_slots": removed_slots,
        "icc_profile_name": inspect_result.get("icc_profile_name") or meta.get("icc_profile_name"),
        "warnings": warnings,
    }


def rescan_all_templates(db_path: str, ignore_legacy: bool = True) -> dict:
    """Re-escanea todas las plantillas cuyo ``file_path`` exista en disco."""
    store = BlueprintStore(db_path)
    try:
        templates = store.list_templates()
    finally:
        store.close()
    results, skipped = [], []
    for t in templates:
        fp = t.get("file_path")
        if not fp or not os.path.isfile(fp):
            skipped.append({"template_id": t["id"], "file_path": fp,
                            "reason": "archivo no existe en disco"})
            continue
        try:
            results.append(rescan_template(db_path, t["id"], ignore_legacy=ignore_legacy))
        except Exception as exc:
            skipped.append({"template_id": t["id"], "file_path": fp, "reason": str(exc)})
    return {
        "ok": all(r.get("ok") for r in results),
        "scanned": len(results),
        "skipped": skipped,
        "preserved_confirmations": sum(r["preserved_confirmations"] for r in results),
        "preserved_links": sum(r.get("preserved_links", 0) for r in results),
        "total_slots": sum(r["total_slots"] for r in results),
        "results": results,
    }
