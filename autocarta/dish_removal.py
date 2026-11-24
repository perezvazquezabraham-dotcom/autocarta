"""Eliminación de platillos de una carta (100% determinista, sin Photoshop).

Dos modos reales del arte:

* ``mvc_list``: una capa de texto trae varios platillos corridos
  (``Título (porción)\\rDescripción...\\rSiguiente título...``) y la columna de
  precios vive en una capa hermana a la derecha. Borrar un platillo exige dos
  reemplazos exactos de texto: su bloque en la capa de platillos y su renglón
  en la columna de precios.
* ``mvp_block``: cada platillo es su propia capa de texto. Se oculta la capa y,
  si se pide ``reflow``, las capas de la misma columna suben el alto liberado.

Solo se consideran capas activas según ``is_layer_active_in_page`` (regla 1):
las ocultas y los subgrupos ocultos se ignoran por completo.
"""

from __future__ import annotations

import re
from statistics import median

from .blueprint.matcher import name_similarity, normalize_name
from .blueprint.tokens import extract_price_tokens, is_pure_price_column, split_lines
from .blueprint.visibility import is_layer_active_in_page

_PRICE_RE = re.compile(r"\$\s*\d[\d.,]*")
_PORTION_RE = re.compile(
    r"\(\s*\d+(?:[.,]\d+)?\s*"
    r"(?:pzas?|pza|piezas?|ml|mls|l|lt|lts|litros?|g|gr|grs|gramos?|kg|kgs|"
    r"oz|onz|cc)\b",
    re.IGNORECASE,
)
_PORTION_END_RE = re.compile(
    r"\(\s*\d+(?:[.,]\d+)?\s*"
    r"(?:pzas?|pza|piezas?|ml|mls|l|lt|lts|litros?|g|gr|grs|gramos?|kg|kgs|"
    r"oz|onz|cc)\.?[^)]*\)\s*$",
    re.IGNORECASE,
)
_PURE_PAREN_RE = re.compile(r"^\s*\([^)]+\)\s*$")
_DESC_STARTS = (
    "con ", "combinacion ", "combinación ", "elaborado ", "elaborada ",
    "preparado ", "preparada ", "acompañado ", "acompañada ", "acompanado ",
    "bañado ", "bañada ", "servido ", "servida ", "hecho ", "hecha ",
    "relleno ", "rellena ", "rellenos ", "rellenas ", "envuelto ", "envueltos ",
    "mix de ", "deliciosa ", "delicioso ", "jugosa ", "jugoso ", "sobre ",
    "montado ", "montados ", "nueva receta", "receta de", "salsa ",
    "yogurt ", "verdes ", "rojos ", "en salsa ",
)
_TRAILING_PRICE_RE = re.compile(r"\s*\$[\d.,]+\s*$")
_LEGAL_STARTS = ("el gramaje", "todo ingrediente", "todos nuestros",
                 "los precios", "precios", "el precio", "iva", "los precios ya")


# --------------------------------------------------------------------------- #
# Lectura de capas                                                            #
# --------------------------------------------------------------------------- #
def _raw_text(layer: dict) -> str:
    text = layer.get("text")
    if isinstance(text, dict):
        text = text.get("text") or ""
    return (text or "").replace("\r\n", "\r").replace("\n", "\r")


def _page_name(layer: dict) -> str:
    page = layer.get("page")
    if page:
        return str(page)
    path = layer.get("path") or ""
    return path.split(" / ")[0].strip()


def _bbox(layer: dict):
    bb = layer.get("bbox")
    if not isinstance(bb, dict):
        return None
    try:
        return {"top": float(bb["top"]), "left": float(bb["left"]),
                "bottom": float(bb["bottom"]), "right": float(bb["right"])}
    except (KeyError, TypeError, ValueError):
        return None


def _layer_index(layer: dict, fallback: int) -> int:
    idx = layer.get("index")
    if idx is None:
        return fallback
    try:
        return int(idx)
    except (TypeError, ValueError):
        return fallback


def _active_text_layers(inspect_result: dict) -> list:
    groups = (inspect_result or {}).get("groups")
    out = []
    for fallback, layer in enumerate((inspect_result or {}).get("layers") or []):
        if not isinstance(layer, dict):
            continue
        if not is_layer_active_in_page(layer, groups):
            continue
        if not _raw_text(layer):
            continue
        out.append((fallback, layer))
    return out


def _page_height(layers: list) -> float:
    bottom = 0.0
    for layer in layers:
        bb = _bbox(layer)
        if bb:
            bottom = max(bottom, bb["bottom"])
    return bottom


# --------------------------------------------------------------------------- #
# Bloques de platillo                                                         #
# --------------------------------------------------------------------------- #
def _line_entries(raw: str) -> list:
    return [(s, e, raw[s:e]) for s, e in split_lines(raw)]


def _is_legal(raw: str) -> bool:
    low = (raw or "").strip().lower()
    return any(low.startswith(p) for p in _LEGAL_STARTS)


def _is_all_caps_no_price(raw: str) -> bool:
    if "$" in raw or "€" in raw:
        return False
    letters = [c for c in raw if c.isalpha()]
    return len(letters) >= 3 and all(c.isupper() for c in letters)


def _clean_dish_name(title: str) -> str:
    name = re.sub(r"\s*\([^)]*\)\s*$", "", title.strip())
    name = _TRAILING_PRICE_RE.sub("", name)
    return name.strip()


def _looks_like_title(line: str, next_line) -> bool:
    text = (line or "").strip()
    if not text or "$" in text or "€" in text:
        return False
    if _PURE_PAREN_RE.match(text):
        return False
    if text[:1].islower():
        return False
    if text.endswith((".", ",", ";", ":")):
        return False
    low = text.lower()
    if any(low.startswith(p) for p in _DESC_STARTS):
        return False
    if _PORTION_END_RE.search(text):
        return True
    if text.count(",") >= 1 and len(text) > 40:
        return False
    if next_line is not None:
        nxt = (next_line or "").strip()
        if nxt and (_PRICE_RE.match(nxt) or _PURE_PAREN_RE.match(nxt)):
            return True
    return len(text) <= 45 and not _PORTION_RE.search(text)


def _dish_blocks(raw: str) -> list:
    """Bloques de platillo con rangos exactos ``[start, end)`` sobre ``raw``."""
    entries = _line_entries(raw)
    titles = []
    for i, (start, _end, line) in enumerate(entries):
        nxt = entries[i + 1][2] if i + 1 < len(entries) else None
        if _looks_like_title(line, nxt):
            titles.append(i)
    if not titles:
        first = next((e for e in entries if e[2].strip() and not _PRICE_RE.match(e[2].strip())), None)
        if first is None:
            return []
        name = _clean_dish_name(first[2])
        if not name:
            return []
        return [{
            "start": first[0],
            "end": len(raw),
            "dish_name": name,
            "line_count": sum(1 for s, _e, _t in entries if s >= first[0]),
        }]
    blocks = []
    for pos, line_i in enumerate(titles):
        start = entries[0][0] if pos == 0 else entries[line_i][0]
        end = entries[titles[pos + 1]][0] if pos + 1 < len(titles) else len(raw)
        line_count = sum(1 for s, _e, _t in entries if start <= s < end)
        name = _clean_dish_name(entries[line_i][2])
        if not name:
            continue
        blocks.append({
            "start": start,
            "end": end,
            "dish_name": name,
            "line_count": max(1, line_count),
        })
    return blocks


def _name_match(a: str, b: str) -> bool:
    if not a or not b:
        return False
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if na in nb or nb in na:
        return True
    return name_similarity(na, nb) >= 0.60


# --------------------------------------------------------------------------- #
# Columna de precios (MVC)                                                    #
# --------------------------------------------------------------------------- #
def _find_price_column(layers: list, page: str, text_layer: dict):
    tb = _bbox(text_layer)
    if not tb:
        return None
    best = None
    for layer in layers:
        if layer is text_layer or _page_name(layer) != page:
            continue
        raw = _raw_text(layer)
        if len(_PRICE_RE.findall(raw)) < 2 or not is_pure_price_column(raw):
            continue
        bb = _bbox(layer)
        if not bb or bb["left"] < tb["left"]:
            continue
        overlap = min(bb["bottom"], tb["bottom"]) - max(bb["top"], tb["top"])
        if overlap <= 0:
            continue
        key = (len(_PRICE_RE.findall(raw)), -abs(bb["left"] - tb["right"]))
        if best is None or key > best[0]:
            best = (key, layer)
    return best[1] if best else None


# --------------------------------------------------------------------------- #
# Listar platillos eliminables                                                #
# --------------------------------------------------------------------------- #
def list_removable_dishes(inspect_result: dict, template_id: int | None = None,
                          template_name: str = "") -> list:
    active = _active_text_layers(inspect_result)
    layers = [layer for _fb, layer in active]
    page_heights = {}
    for layer in layers:
        page = _page_name(layer)
        bb = _bbox(layer)
        if bb:
            page_heights[page] = max(page_heights.get(page, 0.0), bb["bottom"])

    out = []
    for fallback, layer in active:
        raw = _raw_text(layer)
        if _is_legal(raw) or _is_all_caps_no_price(raw):
            continue
        if is_pure_price_column(raw):
            continue
        page = _page_name(layer)
        price_layer = _find_price_column(layers, page, layer)
        bb = _bbox(layer)
        # Ignorar etiquetas sueltas/títulos de sección sin precio propio ni columna hermana
        if price_layer is None and not _PRICE_RE.search(raw):
            continue
        if (bb and price_layer is None and not _PRICE_RE.search(raw)
                and not _PORTION_RE.search(raw)):
            if bb["bottom"] > page_heights.get(page, 0.0) * 0.90:
                continue
        blocks = _dish_blocks(raw)
        if not blocks:
            continue
        idx = _layer_index(layer, fallback)
        path = layer.get("path") or ""
        price_tokens = _PRICE_RE.findall(raw)
        portions = sum(1 for b in blocks if _PORTION_RE.search(
            raw[b["start"]:b["end"]]))
        is_list = len(blocks) >= 2 and (price_layer is not None or portions >= 2)

        if is_list:
            pl_raw = _raw_text(price_layer) if price_layer is not None else ""
            pl_idx = _layer_index(price_layer, -1) if price_layer is not None else None
            pl_path = (price_layer.get("path") or "") if price_layer is not None else None
            for ordinal, block in enumerate(blocks):
                out.append({
                    "id": f"mvc_list:{idx}:{ordinal}",
                    "mode": "mvc_list",
                    "template_id": template_id,
                    "template_name": template_name,
                    "page": page,
                    "dish_name": block["dish_name"],
                    "price_text": _price_at(pl_raw, ordinal),
                    "ordinal": ordinal,
                    "layer_index": idx,
                    "layer_path": path,
                    "price_layer_index": pl_idx,
                    "price_layer_path": pl_path,
                    "bbox": layer.get("bbox"),
                })
            continue

        out.append({
            "id": f"mvp_block:{idx}:0",
            "mode": "mvp_block",
            "template_id": template_id,
            "template_name": template_name,
            "page": page,
            "dish_name": blocks[0]["dish_name"],
            "price_text": price_tokens[0] if price_tokens else "",
            "ordinal": 0,
            "layer_index": idx,
            "layer_path": path,
            "price_layer_index": None,
            "price_layer_path": None,
            "bbox": layer.get("bbox"),
        })
    return out


def _price_at(raw: str, ordinal: int) -> str:
    tokens = [t for t in extract_price_tokens(raw, pure_column=True)
              if t["token"].strip()]
    if 0 <= ordinal < len(tokens):
        return tokens[ordinal]["token"].strip()
    return ""


# --------------------------------------------------------------------------- #
# Planear eliminaciones                                                       #
# --------------------------------------------------------------------------- #
def _find_layer(inspect_result: dict, removal: dict):
    layers = (inspect_result or {}).get("layers") or []
    idx = removal.get("layer_index")
    if idx is not None:
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            idx = None
    path = removal.get("layer_path")
    if idx is not None:
        for layer in layers:
            if _layer_index(layer, -1) == idx and (not path or layer.get("path") == path):
                return layer
        for layer in layers:
            if _layer_index(layer, -1) == idx:
                return layer
    if path:
        for layer in layers:
            if layer.get("path") == path:
                return layer
    return None


def _skipped(removal: dict, reason: str) -> dict:
    return {
        "mode": removal.get("mode") or "",
        "page": removal.get("page") or "",
        "layer_index": removal.get("layer_index"),
        "layer_path": removal.get("layer_path"),
        "dish_name": removal.get("dish_name") or "",
        "reason": reason,
    }


def _find_block(blocks: list, removal: dict):
    name = removal.get("dish_name") or ""
    try:
        ordinal = int(removal.get("ordinal") or 0)
    except (TypeError, ValueError):
        ordinal = 0
    if 0 <= ordinal < len(blocks) and _name_match(name, blocks[ordinal]["dish_name"]):
        return blocks[ordinal]
    if name:
        for block in blocks:
            if _name_match(name, block["dish_name"]):
                return block
    return blocks[ordinal] if 0 <= ordinal < len(blocks) else None


def _price_deletion(price_raw: str, ordinal: int, extra_lines: int):
    tokens = [t for t in extract_price_tokens(price_raw, pure_column=True)
              if "$" in t["token"] or "€" in t["token"]]
    if not 0 <= ordinal < len(tokens):
        return None
    tok = tokens[ordinal]
    start, end = tok["line_start"], tok["line_end"]
    if price_raw[end:end + 1] == "\r":
        end += 1
    extra = max(0, extra_lines - 1)
    while extra > 0 and price_raw[end:end + 1] == "\r":
        end += 1
        extra -= 1
    return {"start": start, "end": end, "old": price_raw[start:end]}


def _same_column(a: dict, b: dict) -> bool:
    wa = a["right"] - a["left"]
    wb = b["right"] - b["left"]
    if wa <= 0 or wb <= 0:
        return False
    overlap = min(a["right"], b["right"]) - max(a["left"], b["left"])
    if overlap > 0 and overlap / min(wa, wb) >= 0.40:
        return True
    ca = (a["left"] + a["right"]) / 2.0
    cb = (b["left"] + b["right"]) / 2.0
    return abs(ca - cb) <= 0.45 * max(wa, wb)


def _reflow_moves(inspect_result: dict, page: str, active_layers: list,
                  removed_idx: set) -> list:
    page_layers = [l for l in active_layers if _page_name(l) == page]
    page_h = _page_height(page_layers)
    by_idx = {}
    for fallback, layer in enumerate(page_layers):
        by_idx[_layer_index(layer, fallback)] = layer

    candidates = {}
    for item in list_removable_dishes(inspect_result):
        if item["mode"] != "mvp_block" or item["page"] != page:
            continue
        layer = by_idx.get(item["layer_index"])
        if layer is None:
            continue
        bb = _bbox(layer)
        raw = _raw_text(layer)
        if not bb or (not _PRICE_RE.search(raw) and not _PORTION_RE.search(raw)):
            continue
        if bb["bottom"] > page_h * 0.90:
            continue
        candidates[item["layer_index"]] = (layer, bb)
    for idx in removed_idx:
        layer = by_idx.get(idx)
        bb = _bbox(layer) if layer else None
        if layer is not None and bb:
            candidates[idx] = (layer, bb)

    shifts = {}
    for ridx in sorted(removed_idx):
        if ridx not in candidates:
            continue
        rbb = candidates[ridx][1]
        column = sorted(
            ([k, v[1]] for k, v in candidates.items() if _same_column(rbb, v[1])),
            key=lambda kv: (kv[1]["top"], kv[1]["left"]))
        keys = [k for k, _bb in column]
        if ridx not in keys:
            continue
        pos = keys.index(ridx)
        gaps = [column[i + 1][1]["top"] - column[i][1]["top"]
                for i in range(len(column) - 1)
                if column[i + 1][1]["top"] > column[i][1]["top"]]
        median_gap = float(median(gaps)) if gaps else 0.0
        if pos + 1 < len(column):
            step = column[pos + 1][1]["top"] - rbb["top"]
        else:
            step = (rbb["bottom"] - rbb["top"]) + median_gap
        for k in keys[pos + 1:]:
            shifts[k] = shifts.get(k, 0.0) + step

    moves = []
    for idx, shift in sorted(shifts.items(), key=lambda kv: candidates[kv[0]][1]["top"]):
        if idx in removed_idx:
            continue
        dy = -int(round(shift))
        if dy == 0:
            continue
        layer = candidates[idx][0]
        moves.append({
            "page_name": page,
            "layer_index": idx,
            "layer_path": layer.get("path") or "",
            "layer_name": layer.get("name") or "",
            "dx_px": 0,
            "dy_px": dy,
            "expected_visible": True,
        })
    return moves


def plan_dish_removals(inspect_result: dict, removals: list) -> dict:
    active = _active_text_layers(inspect_result)
    active_layers = [layer for _fb, layer in active]
    groups = (inspect_result or {}).get("groups")
    text_replacements = []
    hide_layers = []
    skipped = []
    mvc_removed = 0
    pending_reflow = {}
    seen_hidden = set()

    for removal in removals or []:
        if not isinstance(removal, dict):
            skipped.append(_skipped({}, "invalid_removal"))
            continue
        layer = _find_layer(inspect_result, removal)
        if layer is None:
            skipped.append(_skipped(removal, "layer_not_found"))
            continue
        if not is_layer_active_in_page(layer, groups):
            skipped.append(_skipped(removal, "layer_hidden"))
            continue
        idx = _layer_index(layer, -1)
        path = layer.get("path") or ""
        raw = _raw_text(layer)
        page = removal.get("page") or _page_name(layer)
        mode = removal.get("mode") or ""

        if mode == "mvc_list":
            blocks = _dish_blocks(raw)
            block = _find_block(blocks, removal) if blocks else None
            if block is None:
                skipped.append(_skipped(removal, "dish_not_found"))
                continue
            text_replacements.append({
                "layer_index": idx,
                "layer_path": path,
                "start": block["start"],
                "end": block["end"],
                "old": raw[block["start"]:block["end"]],
                "new": "",
            })
            mvc_removed += 1

            price_layer = None
            pidx = removal.get("price_layer_index")
            ppath = removal.get("price_layer_path")
            if pidx is not None or ppath:
                price_layer = _find_layer(inspect_result, {
                    "layer_index": pidx, "layer_path": ppath})
            if price_layer is None:
                price_layer = _find_price_column(active_layers, page, layer)
            if price_layer is not None and is_layer_active_in_page(price_layer, groups):
                price_raw = _raw_text(price_layer)
                ordinal = blocks.index(block)
                deletion = _price_deletion(price_raw, ordinal, block["line_count"])
                if deletion is not None:
                    text_replacements.append({
                        "layer_index": _layer_index(price_layer, -1),
                        "layer_path": price_layer.get("path") or "",
                        "start": deletion["start"],
                        "end": deletion["end"],
                        "old": deletion["old"],
                        "new": "",
                    })
            continue

        if mode == "mvp_block":
            if idx not in seen_hidden:
                seen_hidden.add(idx)
                hide_layers.append({
                    "page_name": page,
                    "layer_index": idx,
                    "layer_path": path,
                    "layer_name": layer.get("name") or "",
                    "match_text": raw,
                    "reason": "dish_removed",
                })
            if removal.get("reflow", True):
                pending_reflow.setdefault(page, set()).add(idx)
            continue

        skipped.append(_skipped(removal, "unknown_mode"))

    layout_moves = []
    for page, removed_idx in pending_reflow.items():
        layout_moves.extend(_reflow_moves(inspect_result, page, active_layers,
                                          removed_idx))

    return {
        "ok": True,
        "text_replacements": text_replacements,
        "hide_layers": hide_layers,
        "layout_moves": layout_moves,
        "summary": {
            "mvc_removed": mvc_removed,
            "mvp_hidden": len(hide_layers),
            "layers_reflowed": len(layout_moves),
            "skipped": skipped,
        },
    }
