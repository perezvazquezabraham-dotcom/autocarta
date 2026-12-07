"""Validador de seguridad previo a la edicion (0% corrupcion por desfase).

Verifica cada slot activo contra el estado REAL del documento:
  1. La capa existe en ``layer_path`` (o coincidencia unica verificada).
  2. ``[token_start:token_end]`` sigue dentro de ``EngineData.Text`` y contiene
     exactamente ``original_token`` (y el span del numero ``original_amount``).
  3. El contexto de linea (o el sha256 de la capa si no se ha tocado) coincide.
  4. El reemplazo NO cruza limites de ``StyleRun``.

Codigos de bloqueo: ``LAYER_MISSING``, ``OFFSET_MISMATCH``,
``STYLERUN_BOUNDARY_CROSS``, ``UNCONFIRMED_SLOT`` (+ ``NO_CATALOG_PRICE``).
Solo ``auto_matched`` / ``confirmed`` son elegibles para actualizacion.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal

from .tokens import split_lines
from .visibility import is_layer_active_in_page

ELIGIBLE = ("auto_matched", "confirmed")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slot_bbox(slot: dict) -> dict | None:
    raw = slot.get("bbox_json") or slot.get("bbox")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return None
    if not isinstance(raw, dict):
        return None
    if all(k in raw for k in ("left", "top", "right", "bottom")):
        return raw
    for sub_key in ("layer_bbox", "bbox", "price_bbox"):
        sub = raw.get(sub_key)
        if isinstance(sub, dict) and all(k in sub for k in ("left", "top", "right", "bottom")):
            return sub
    return None


def _bbox_center_dist(a: dict, b: dict) -> float:
    ax = (float(a["left"]) + float(a["right"])) / 2.0
    ay = (float(a["top"]) + float(a["bottom"])) / 2.0
    bx = (float(b["left"]) + float(b["right"])) / 2.0
    by = (float(b["top"]) + float(b["bottom"])) / 2.0
    return max(abs(bx - ax), abs(by - ay))


def _find_layer(slot: dict, inspect_result: dict):
    layers = inspect_result.get("layers") or []
    groups = inspect_result.get("groups") or []
    exact = [l for l in layers if l.get("path") == slot["layer_path"]
             and l.get("index") == slot.get("layer_index")]
    if len(exact) == 1:
        return exact[0], "path+index"
    exact = [l for l in layers if l.get("path") == slot["layer_path"]]
    if len(exact) == 1:
        return exact[0], "path"
    if len(exact) > 1:
        # Si se borraron o movieron capas ocultas en Photoshop, el layer_index
        # guardado se recorre; desempatamos rutas duplicadas (p. ej. dos "$196")
        # por sha256 de texto, visibilidad activa y bbox exacta sin arriesgar cruces.
        pool = exact
        sha_want = slot.get("layer_text_sha256")
        if sha_want:
            sha_hits = [l for l in pool
                        if l.get("text") and _sha(l["text"].get("text") or "") == sha_want]
            if sha_hits:
                pool = sha_hits
        if len(pool) == 1:
            return pool[0], "path+sha"
        active_hits = [l for l in pool if is_layer_active_in_page(l, groups)]
        if len(active_hits) == 1:
            return active_hits[0], "path+active"
        if active_hits:
            pool = active_hits
        sb = _slot_bbox(slot)
        if sb is not None:
            scored = sorted(
                ((_bbox_center_dist(sb, l["bbox"]), l) for l in pool if l.get("bbox")),
                key=lambda item: item[0],
            )
            if scored and scored[0][0] <= 40.0 and (
                    len(scored) == 1 or scored[1][0] - scored[0][0] > 5.0):
                return scored[0][1], "path+bbox"
        return None, "path_ambiguous"
    cands = [l for l in layers
             if l.get("text") and l.get("name") == slot["layer_name"]
             and _sha(l["text"].get("text") or "") == slot["layer_text_sha256"]]
    if len(cands) == 1:
        return cands[0], "unique_text_match"
    return None, "missing"


def _style_compatible(a: dict, b: dict) -> bool:
    """Mismo font_name y font_size (<= 0.5 pt): split cosmetico de StyleRun."""
    if (a.get("font_name") or "").strip() != (b.get("font_name") or "").strip():
        return False
    sa, sb = a.get("font_size"), b.get("font_size")
    if sa is None or sb is None:
        # Tamano heredado / no parseado por el inspector: la fuente manda.
        return True
    try:
        return abs(float(sa) - float(sb)) <= 0.5
    except (TypeError, ValueError):
        return False


def _run_boundary_ok(layer: dict, start: int, end: int) -> bool:
    """El reemplazo cabe en un StyleRun o cruza runs de estilo IDENTICO.

    Photoshop parte ``$14`` en runs cosmeticos (``$``, ``1``, ``4\\r``) con la
    misma fuente/tamano. Esos cruces son seguros; solo bloquea estilos mixtos
    reales (p. ej. un superindice con otra fuente o > 0.5 pt de diferencia).
    """
    runs = ((layer.get("text") or {}).get("engine") or {}).get("style_runs") or []
    if not runs:
        return True
    if any(r.get("start", 0) <= start and end <= r.get("end", 0) for r in runs):
        return True
    spans = [r for r in runs
             if r.get("start", 0) < end and r.get("end", 0) > start]
    if len(spans) < 2:
        return False
    return all(_style_compatible(spans[0], r) for r in spans[1:])


def validate_slot(slot: dict, inspect_result: dict) -> dict:
    sid = slot.get("id") or slot.get("slot_key")
    if slot["status"] not in ELIGIBLE:
        return {"slot_id": sid, "ok": False, "code": "UNCONFIRMED_SLOT",
                "detail": f"status={slot['status']}"}
    layer, how = _find_layer(slot, inspect_result)
    if layer is None:
        return {"slot_id": sid, "ok": False, "code": "LAYER_MISSING",
                "detail": f"layer_path={slot['layer_path']!r} ({how})"}
    text = (layer.get("text") or {}).get("text") or ""
    ts, te = slot["token_start"], slot["token_end"]
    as_, ae = slot["amount_start"], slot["amount_end"]
    if not (0 <= ts < te <= len(text)) or text[ts:te] != slot["original_token"]:
        return {"slot_id": sid, "ok": False, "code": "OFFSET_MISMATCH",
                "detail": f"token [{ts}:{te}] != {slot['original_token']!r}"}
    if not (ts <= as_ < ae <= te) or text[as_:ae] != slot["original_amount"]:
        return {"slot_id": sid, "ok": False, "code": "OFFSET_MISMATCH",
                "detail": f"amount [{as_}:{ae}] != {slot['original_amount']!r}"}
    untouched = _sha(text) == slot["layer_text_sha256"]
    if not untouched:
        lines = split_lines(text)
        li = slot["line_index"]
        cur_line = text[lines[li][0]:lines[li][1]] if li < len(lines) else None
        if cur_line != slot["expected_line_context"]:
            return {"slot_id": sid, "ok": False, "code": "OFFSET_MISMATCH",
                    "detail": "contexto de linea modificado (desfase)"}
    if not _run_boundary_ok(layer, as_, ae):
        return {"slot_id": sid, "ok": False, "code": "STYLERUN_BOUNDARY_CROSS",
                "detail": f"span [{as_}:{ae}] cruza un limite de StyleRun"}
    return {"slot_id": sid, "ok": True, "code": "OK",
            "detail": f"layer={how}, sha={'intacto' if untouched else 'contexto verificado'}"}


def validate_blueprint_against_document(blueprint: dict, inspect_result: dict) -> dict:
    results = [validate_slot(s, inspect_result) for s in blueprint["slots"]]
    blocked = [r for r in results if not r["ok"] and r["code"] != "UNCONFIRMED_SLOT"]
    unconfirmed = [r for r in results if r["code"] == "UNCONFIRMED_SLOT"]
    return {"template_id": blueprint.get("template", {}).get("id"),
            "file": inspect_result.get("file"),
            "total_slots": len(results),
            "valid": sum(1 for r in results if r["ok"]),
            "blocked": blocked, "unconfirmed": unconfirmed, "results": results}


def _format_amount(new_price, original_amount: str) -> str:
    d = Decimal(str(new_price))
    if "." in original_amount:
        places = len(original_amount.split(".")[1])
        return f"{d:.{places}f}"
    if d == d.to_integral_value():
        return str(int(d))
    # Sin decimales en el original pero el precio nuevo no es entero: cuantiza a
    # centavos para que el ruido de un float (121.53999999999999) nunca llegue al
    # token del precio (121.54).
    cents = d.quantize(Decimal("0.01"))
    return format(cents, "f").rstrip("0").rstrip(".")


def plan_updates(blueprint: dict, db_prices: dict, inspect_result: dict) -> dict:
    """Plan determinista de reemplazos exactos por capa (formato text_edit).

    ``db_prices``: {(product_id, price_label): precio} o {product_id: precio}.
    Devuelve ``ready_updates`` (por capa, con replacements start/end/old/new),
    ``unchanged``, ``blocked``, ``unconfirmed`` y ``hidden_skipped`` (slots en
    capas ocultas: ignorados por completo, jamas editados).
    """
    ready, unchanged, blocked, unconfirmed, hidden_skipped = [], [], [], [], []
    groups = inspect_result.get("groups") or []
    by_layer = {}
    for slot in blueprint["slots"]:
        v = validate_slot(slot, inspect_result)
        sid = slot.get("id") or slot.get("slot_key")
        layer, _how = _find_layer(slot, inspect_result)
        if layer is not None and not is_layer_active_in_page(layer, groups):
            hidden_skipped.append({
                "slot_id": sid, "slot_key": slot["slot_key"],
                "layer_index": layer.get("index"),
                "layer_path": slot.get("layer_path"),
                "product_id": slot.get("product_id"),
                "reason": "hidden_layer"})
            continue
        if v["code"] == "UNCONFIRMED_SLOT":
            unconfirmed.append({"slot_id": sid, "slot_key": slot["slot_key"],
                                "status": slot["status"],
                                "product_id": slot.get("product_id")})
            continue
        if not v["ok"]:
            blocked.append({"slot_id": sid, "slot_key": slot["slot_key"],
                            "code": v["code"], "detail": v["detail"]})
            continue
        key = (slot["product_id"], slot.get("price_label", "default"))
        price = db_prices.get(key)
        if price is None:
            price = db_prices.get(slot["product_id"])
        if price is None:
            blocked.append({"slot_id": sid, "slot_key": slot["slot_key"],
                            "code": "NO_CATALOG_PRICE",
                            "detail": f"sin precio para product_id={slot['product_id']}"})
            continue
        new_amount = _format_amount(price, slot["original_amount"])
        entry = {"slot_id": sid, "slot_key": slot["slot_key"],
                 "product_id": slot["product_id"],
                 "price_label": slot.get("price_label", "default"),
                 "original_amount": slot["original_amount"], "new_amount": new_amount}
        if new_amount == slot["original_amount"]:
            unchanged.append(entry)
            continue
        rep = {"start": slot["amount_start"], "end": slot["amount_end"],
               "old": slot["original_amount"], "new": new_amount,
               "slot_id": sid, "slot_key": slot["slot_key"],
               "product_id": slot["product_id"],
               "price_label": slot.get("price_label", "default"),
               "prefix": slot["prefix"], "suffix": slot["suffix"]}
        # H1: agrupar por la capa RESUELTA por _find_layer, nunca por el
        # layer_index guardado en el slot (puede estar desfasado tras reordenar).
        resolved_index = layer["index"]
        by_layer.setdefault(resolved_index, []).append((slot, rep, layer))
    for li in sorted(by_layer):
        pairs = sorted(by_layer[li], key=lambda p: p[1]["start"])
        slot0, layer0 = pairs[0][0], pairs[0][2]
        reps = [p[1] for p in pairs]
        text = (layer0.get("text") or {}).get("text") or ""
        new_text = text
        for r in sorted(reps, key=lambda r: -r["start"]):
            new_text = new_text[:r["start"]] + r["new"] + new_text[r["end"]:]
        ready.append({"layer_index": li,
                      "layer_path": layer0.get("path") or slot0["layer_path"],
                      "layer_name": layer0.get("name") or slot0["layer_name"],
                      "match_text": text, "new_text": new_text,
                      "replacements": reps})
    return {"ready_updates": ready, "unchanged": unchanged,
            "blocked": blocked, "unconfirmed": unconfirmed,
            "hidden_skipped": hidden_skipped}
