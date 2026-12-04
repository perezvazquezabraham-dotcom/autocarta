"""Gramaje editable: deteccion de porciones, edicion reversible y fixes por capa.

Este modulo es Python puro sobre SQLite y no depende del motor de vista previa.
Los offsets guardados (``token_start``/``token_end``) siempre se refieren al
texto ORIGINAL de la capa, de modo que los reemplazos son deterministas y
reversibles: restaurar un gramaje borra su fila y el arte vuelve al original.
"""

from __future__ import annotations

import bisect
import os
import re
import sqlite3
from functools import lru_cache

from autocarta.blueprint.visibility import is_layer_active_in_page

_NUM = (r"(?:\d+\s+\d+\s*/\s*\d+|\d+\s*/\s*\d+|[\u00bc\u00bd\u00be]|"
        r"\d+(?:[.,]\d+)?)")
_UNIT = (r"(?:gramos?|grs?|gr|kg|kilos?|g|mls?|ml|litros?|lts?|lt|l|"
         r"onz(?:as?)?|fl\.?\s*oz|personas?|raciones?|orden(?:es)?|\u00f3rdenes?|"
         r"platos?|vasos?|tazas?|rebanadas?|rodajas?|unidades?|docenas?|libras?|"
         r"lbs?|pieces?|pcs?|guests?|servings?|oz|cc|piezas?|pzas?|pza|pz|pax|"
         r"porci[oó]n(?:es)?)")
_MOD = r"(?:c/u|aprox\.?)"
_RANGE = rf"{_NUM}\s*(?:-|\u2013|\ba\b|\bto\b)\s*{_NUM}\s*{_UNIT}"
_PIECE = (rf"(?:(?:para|for)\s+)?(?:{_RANGE}|{_NUM}\s*{_UNIT})"
          rf"(?:\s*{_MOD})?")
_DELIM_INNER_RE = re.compile(
    rf"^\s*{_PIECE}(?:\s*[-\u2013]\s*{_PIECE})*\s*\.?\s*$", re.IGNORECASE)
_UNDELIM_RE = re.compile(
    rf"(?<![A-Za-z0-9$.,])(?P<piece>{_PIECE})(?![A-Za-z0-9])", re.IGNORECASE)
_AMBIGUOUS_CONTEXT_RE = re.compile(r"\b(?:para|for|pax|personas?)\b|/", re.IGNORECASE)
_ORDER_PRICE_RE = re.compile(
    r"^\s*(?P<open>[\[(])?\s*(?:[$€£]\s*)?(?P<amount>\d+(?:[.,]\d+)?)\s*"
    r"(?:orden(?:es)?|órdenes?)\s*\.?\s*(?P<close>[\])])?\s*$", re.IGNORECASE)
_ORDER_AMOUNT_RE = re.compile(
    rf"^\s*(?P<amount>{_NUM})\s*(?:orden(?:es)?|órdenes?)\b", re.IGNORECASE)
_PRICE_TOKEN_RE = re.compile(
    r"^\s*[$€£]?\s*\d+(?:[.,]\d+)?(?:\s*IND)?\s*$", re.IGNORECASE)

_STOPWORDS = {
    "a", "al", "con", "de", "del", "e", "el", "en", "la", "las", "los", "mas",
    "más", "o", "para", "por", "sin", "u", "un", "una", "unas", "unos", "y",
}

TABLE_SQL = """
CREATE TABLE IF NOT EXISTS portion_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    page_name TEXT NOT NULL DEFAULT '',
    layer_index INTEGER NOT NULL,
    layer_path TEXT NOT NULL DEFAULT '',
    token_start INTEGER NOT NULL,
    token_end INTEGER NOT NULL,
    original_text TEXT NOT NULL,
    new_text TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'principal',
    context TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(template_id, layer_index, token_start, token_end)
)
"""


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def ensure_portion_edits_table(conn) -> None:
    conn.execute(TABLE_SQL)


def _table_exists(conn) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='portion_edits'"
    ).fetchone()
    return row is not None


def _line_starts(text: str) -> list[int]:
    starts = [0]
    i, size = 0, len(text)
    while i < size:
        ch = text[i]
        if ch == "\r":
            if i + 1 < size and text[i + 1] == "\n":
                i += 1
            starts.append(i + 1)
        elif ch == "\n":
            starts.append(i + 1)
        i += 1
    return starts


def _line_index(starts: list[int], pos: int) -> int:
    return max(0, bisect.bisect_right(starts, pos) - 1)


def _raw_line_for(text: str, starts: list[int], pos: int) -> str:
    idx = _line_index(starts, max(0, min(pos, len(text))))
    line_start = starts[idx]
    line_end = starts[idx + 1] if idx + 1 < len(starts) else len(text)
    return text[line_start:line_end].rstrip("\r\n")


def _context_for(text: str, starts: list[int], pos: int) -> str:
    idx = _line_index(starts, pos)
    line_start = starts[idx]
    segment = re.split(r"[.,;:!?()\[\]\r\n]", text[line_start:pos])[-1]
    words = re.findall(r"[^\W\d_]+", segment, re.UNICODE)
    while words and words[0].casefold() in _STOPWORDS:
        words.pop(0)
    tail = words[-4:] if len(words) >= 4 and words[-3].casefold() in _STOPWORDS else words[-3:]
    while tail and tail[0].casefold() in _STOPWORDS:
        tail.pop(0)
    return " ".join(tail)


def _ambiguous_context(context: str, raw_line: str, kind: str) -> bool:
    if _AMBIGUOUS_CONTEXT_RE.search(raw_line):
        return True
    value = str(context or "").strip().casefold()
    return kind == "ingrediente" and (not value or value in _STOPWORDS)


def _looks_like_price(text: str, starts: list[int], pos: int, piece: str) -> bool:
    idx = _line_index(starts, pos)
    line_start = starts[idx]
    if re.search(r"[$€£]\s*$", text[line_start:pos]):
        return True
    if not re.search(r"\b(?:orden(?:es)?|órdenes?)\b", piece, re.IGNORECASE):
        return False
    amount = _ORDER_AMOUNT_RE.match(piece)
    if amount is not None and len(re.sub(r"\D", "", amount.group("amount"))) >= 3:
        return True
    order = _ORDER_PRICE_RE.fullmatch(_raw_line_for(text, starts, pos))
    if order is None:
        return False
    if order.group("open") is None:
        return True
    try:
        return float(order.group("amount").replace(",", ".")) >= 100
    except ValueError:
        return True


def _make_token(text: str, start: int, end: int, inner: str,
                open_delim: str, close_delim: str, base_offset: int) -> dict:
    return {
        "start": base_offset + start,
        "end": base_offset + end,
        "full_text": text[start:end],
        "inner_text": inner.strip(),
        "open_delim": open_delim,
        "close_delim": close_delim,
        "kind": "",
        "context": "",
        "raw_line": "",
        "ambiguous_context": False,
    }


def find_portion_tokens(text: str, base_offset: int = 0,
                        principal_offset: int | None = None) -> list[dict]:
    """Detecta gramajes/piezas en ``text`` sin confundirlos con precios ni horas."""
    if not text:
        return []
    tokens: list[dict] = []
    delim_spans: list[tuple[int, int]] = []
    starts = _line_starts(text)
    stack: list[tuple[int, str]] = []

    for pos, ch in enumerate(text):
        if ch in "([":
            stack.append((pos, ch))
            continue
        if ch not in ")]" or not stack:
            continue
        start, open_delim = stack.pop()
        close_delim = ")" if open_delim == "(" else "]"
        if ch != close_delim:
            continue
        inner = text[start + 1:pos]
        if "\r" in inner or "\n" in inner or not _DELIM_INNER_RE.fullmatch(inner):
            continue
        if _looks_like_price(text, starts, start, inner):
            continue
        delim_spans.append((start, pos + 1))
        tokens.append(_make_token(text, start, pos + 1, inner, open_delim,
                                  close_delim, base_offset))

    for match in _UNDELIM_RE.finditer(text):
        start, end = match.start(), match.end()
        if any(start < de and end > ds for ds, de in delim_spans):
            continue
        piece = match.group("piece")
        if _looks_like_price(text, starts, start, piece):
            continue
        tokens.append(_make_token(text, start, end, piece, "", "", base_offset))

    tokens.sort(key=lambda tok: tok["start"])
    non_empty = [idx for idx, start in enumerate(starts)
                 if text[start:(starts[idx + 1] if idx + 1 < len(starts) else len(text))].strip()]
    first_two = set(non_empty[:2])
    principal_idx = None
    if principal_offset is not None and tokens:
        principal_idx = min(range(len(tokens)),
                            key=lambda idx: abs(tokens[idx]["start"] - principal_offset))
    else:
        for idx, tok in enumerate(tokens):
            if _line_index(starts, tok["start"] - base_offset) in first_two:
                principal_idx = idx
                break
        if principal_idx is None and tokens:
            principal_idx = 0
    for idx, tok in enumerate(tokens):
        raw_line = _raw_line_for(text, starts, tok["start"] - base_offset)
        if idx == principal_idx:
            tok["kind"] = "principal"
        else:
            tok["kind"] = "ingrediente"
            tok["context"] = _context_for(text, starts, tok["start"] - base_offset)
        tok["raw_line"] = raw_line
        tok["ambiguous_context"] = _ambiguous_context(
            tok["context"], raw_line, tok["kind"])
    return tokens


@lru_cache(maxsize=64)
def _normalized_text(text: str) -> tuple[str, tuple[int, ...]]:
    """Texto con `\\r`, `\\n` y espacios colapsados, mas mapa al offset real.

    El mapa mantiene los reemplazos deterministas: nunca se guarda un offset del
    texto normalizado, siempre el del texto original de la capa.
    """
    chars: list[str] = []
    origin: list[int] = []
    pending_space = False
    for pos, ch in enumerate(text):
        if ch.isspace():
            pending_space = bool(chars)
            continue
        if pending_space:
            chars.append(" ")
            origin.append(pos)
            pending_space = False
        chars.append(ch)
        origin.append(pos)
    return "".join(chars), tuple(origin)


def _title_candidates(slot: dict) -> list[str]:
    matched = str(slot.get("matched_dish_text") or "").strip()
    if not matched:
        return []
    candidates = [matched, matched.split("\r")[0].strip(),
                  matched.split("(")[0].strip(), matched.split("[")[0].strip()]
    out = []
    for cand in candidates:
        cand = _normalized_text(cand)[0]
        if len(cand) >= 3 and cand not in out:
            out.append(cand)
    return out


def _title_pos(text: str, slot: dict, limit: int | None = None,
               minimum: int | None = None) -> int:
    normalized, origin = _normalized_text(text)
    for cand in _title_candidates(slot):
        try:
            hits = re.finditer(re.escape(cand), normalized, re.IGNORECASE)
        except re.error:
            continue
        for hit in hits:
            pos = origin[hit.start()]
            if limit is not None and pos > limit:
                continue
            if minimum is not None and pos < minimum:
                continue
            return pos
    return -1


def _line_start_of(text: str, starts: list[int], pos: int) -> int:
    return starts[_line_index(starts, max(0, min(pos, len(text))))]


def _price_at(text: str, slot: dict) -> bool:
    try:
        start = int(slot.get("token_start") or 0)
        end = int(slot.get("token_end") or 0)
    except (TypeError, ValueError):
        return False
    return (0 <= start < end <= len(text)
            and bool(_PRICE_TOKEN_RE.fullmatch(text[start:end])))


def _title_slice(text: str, groups: dict[int, list[dict]],
                 target: int) -> tuple[int, int]:
    """Recorta por titulos cuando los offsets son de la capa de precios.

    Se usa en capas de platillo separadas: los ``token_start`` de los slots
    viven en otra capa, asi que el bloque se calcula con el titulo de este
    platillo y el del siguiente hermano que abre linea en ``text``.
    """
    target_slots = sorted(groups[target], key=lambda s: int(s.get("token_start") or 0))
    starts = _line_starts(text)
    title_pos = _title_pos(text, target_slots[0])
    if title_pos < 0:
        return (0, 0)
    start = _line_start_of(text, starts, title_pos)
    line_idx = _line_index(starts, start)
    next_line = starts[line_idx + 1] if line_idx + 1 < len(starts) else len(text)
    ends: list[int] = []
    for pid, other_slots in groups.items():
        if pid == target:
            continue
        for slot in sorted(other_slots, key=lambda s: int(s.get("token_start") or 0)):
            pos = _title_pos(text, slot, minimum=next_line)
            if pos >= 0:
                ends.append(_line_start_of(text, starts, pos))
                break
    # shortcut: sin slots hermanos en esta capa el bloque llega al final;
    # se acota en cuanto el manifest trae el titulo del platillo siguiente.
    end = min(ends) if ends else len(text)
    if end <= start or not (start <= title_pos < end):
        return (0, 0)
    return (start, end)


def _slot_line_range(text: str, slots: list[dict]) -> tuple[int, int]:
    """Rango de la linea activa del precio; jamas el desbordamiento oculto."""
    if not text:
        return (0, 0)
    starts = _line_starts(text)
    for slot in slots:
        try:
            start = int(slot.get("token_start") or 0)
            end = int(slot.get("token_end") or 0)
        except (TypeError, ValueError):
            continue
        if not (0 <= start < end <= len(text)) or not _price_at(text, slot):
            continue
        idx = None
        try:
            declared = int(slot.get("line_index"))
        except (TypeError, ValueError):
            declared = None
        if declared is not None and 0 <= declared < len(starts):
            line_start = starts[declared]
            line_end = starts[declared + 1] if declared + 1 < len(starts) else len(text)
            if line_start <= start < line_end:
                idx = declared
        if idx is None:
            idx = _line_index(starts, start)
        return (starts[idx], starts[idx + 1] if idx + 1 < len(starts) else len(text))
    return (0, 0)


def slice_dish_text(layer_text: str, slots_in_layer: list[dict],
                    target_product_id: int) -> tuple[int, int]:
    """Rango [inicio, fin) de la capa que pertenece SOLO al platillo pedido."""
    text = layer_text or ""
    if not text:
        return (0, 0)
    try:
        target = int(target_product_id)
    except (TypeError, ValueError):
        return (0, 0)

    usable = [s for s in slots_in_layer or [] if s.get("product_id") is not None]
    groups: dict[int, list[dict]] = {}
    for slot in usable:
        try:
            pid = int(slot["product_id"])
        except (TypeError, ValueError):
            continue
        groups.setdefault(pid, []).append(slot)
    if target not in groups:
        return (0, 0)

    starts = _line_starts(text)
    target_slots = sorted(groups[target], key=lambda s: int(s.get("token_start") or 0))
    if not _price_at(text, target_slots[0]):
        return _title_slice(text, groups, target)
    anchor = int(target_slots[0].get("token_start") or 0)
    last_end = max(int(s.get("token_end") or 0) for s in target_slots)
    title_pos = _title_pos(text, target_slots[0], limit=anchor)
    start = _line_start_of(text, starts, title_pos if title_pos >= 0 else anchor)

    ends: list[int] = []
    for pid, other_slots in groups.items():
        if pid == target:
            continue
        next_title = -1
        for slot in sorted(other_slots, key=lambda s: int(s.get("token_start") or 0)):
            next_title = _title_pos(text, slot, minimum=start)
            if next_title >= 0:
                break
        if next_title >= 0:
            ends.append(_line_start_of(text, starts, next_title))
            continue
        other_first = min(other_slots, key=lambda s: int(s.get("token_start") or 0))
        other_anchor = int(other_first.get("token_start") or 0)
        if other_anchor > anchor and _price_at(text, other_first):
            ends.append(_line_start_of(text, starts, other_anchor))
        elif other_anchor < anchor and _price_at(text, other_first):
            continue
        else:
            return (0, 0)

    end = min(ends) if ends else len(text)
    if end <= start:
        return (0, 0)
    if not (start <= anchor and last_end <= end):
        return (0, 0)
    if title_pos >= 0 and not (start <= title_pos < end):
        return (0, 0)
    return (start, end)


def _principal_offset_for(text: str, slots: list[dict], product_id: int,
                          start: int, end: int) -> int | None:
    target_slots = [s for s in slots if s.get("product_id") is not None
                    and int(s["product_id"]) == int(product_id)]
    for slot in target_slots:
        pos = _title_pos(text, slot, limit=end, minimum=start)
        if pos >= 0:
            return pos
    for slot in target_slots:
        try:
            anchor = int(slot.get("token_start") or 0)
        except (TypeError, ValueError):
            continue
        if start <= anchor < end:
            return anchor
    return None


def _inner_from_text(text: str) -> str:
    value = str(text or "").strip()
    if len(value) >= 2 and ((value[0] == "(" and value[-1] == ")")
                            or (value[0] == "[" and value[-1] == "]")):
        return value[1:-1].strip()
    return value


def format_replacement(original_text: str, open_delim: str, close_delim: str,
                       new_value: str) -> str:
    """Limpia el valor y conserva los delimitadores originales sin duplicarlos."""
    value = " ".join(str(new_value or "").split())
    if not value:
        return ""
    has_wrap = (
        len(value) >= 2
        and ((value[0] == "(" and value[-1] == ")")
             or (value[0] == "[" and value[-1] == "]"))
    )
    if open_delim and close_delim and not has_wrap:
        return "%s%s%s" % (open_delim, value, close_delim)
    return value


def _count_for_product(conn, product_id: int) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM portion_edits WHERE product_id=?",
                       (int(product_id),)).fetchone()
    return int(row["n"]) if row is not None else 0


def _portion_for(conn, product_id: int) -> str | None:
    row = conn.execute("SELECT portion FROM products WHERE id=?",
                       (int(product_id),)).fetchone()
    return row["portion"] if row is not None else None


def save_portion_edit(db_path: str, payload: dict) -> dict:
    """Guarda/actualiza un gramaje; si el texto no cambia, restaura el original."""
    data = dict(payload or {})
    template_id = int(data.get("template_id"))
    product_id = int(data.get("product_id"))
    layer_index = int(data.get("layer_index"))
    token_start = int(data.get("token_start"))
    token_end = int(data.get("token_end"))
    original_text = str(data.get("original_text") or "")
    open_delim = str(data.get("open_delim") or "")
    close_delim = str(data.get("close_delim") or "")
    kind = str(data.get("kind") or "principal")
    context = str(data.get("context") or "")
    page_name = str(data.get("page_name") or "")
    layer_path = str(data.get("layer_path") or "")
    new_text = format_replacement(original_text, open_delim, close_delim,
                                  data.get("new_value"))

    conn = _connect(db_path)
    try:
        ensure_portion_edits_table(conn)
        key = (template_id, layer_index, token_start, token_end)
        deleted = False
        edit_id = None
        if not new_text or new_text == original_text:
            conn.execute(
                "DELETE FROM portion_edits WHERE template_id=? AND layer_index=?"
                " AND token_start=? AND token_end=?", key)
            deleted = True
            if kind == "principal":
                inner = _inner_from_text(original_text)
                conn.execute("UPDATE products SET portion=?, updated_at=datetime('now')"
                             " WHERE id=?", (inner, product_id))
        else:
            conn.execute(
                "INSERT INTO portion_edits(template_id, product_id, page_name,"
                " layer_index, layer_path, token_start, token_end, original_text,"
                " new_text, kind, context) VALUES(?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(template_id, layer_index, token_start, token_end)"
                " DO UPDATE SET product_id=excluded.product_id,"
                " page_name=excluded.page_name, layer_path=excluded.layer_path,"
                " original_text=excluded.original_text, new_text=excluded.new_text,"
                " kind=excluded.kind, context=excluded.context,"
                " updated_at=datetime('now')",
                (template_id, product_id, page_name, layer_index, layer_path,
                 token_start, token_end, original_text, new_text, kind, context))
            row = conn.execute(
                "SELECT id FROM portion_edits WHERE template_id=? AND layer_index=?"
                " AND token_start=? AND token_end=?", key).fetchone()
            edit_id = int(row["id"]) if row is not None else None
            if kind == "principal":
                conn.execute("UPDATE products SET portion=?, updated_at=datetime('now')"
                             " WHERE id=?", (_inner_from_text(new_text), product_id))
        conn.commit()
        return {
            "ok": True,
            "edit_id": edit_id,
            "deleted": deleted,
            "portion": _portion_for(conn, product_id),
            "edited_count": _count_for_product(conn, product_id),
            "current_text": new_text,
            "inner_current": _inner_from_text(new_text),
        }
    finally:
        conn.close()


def reset_dish_portions(db_path: str, product_id: int) -> dict:
    """Borra todos los gramajes del producto y restaura ``products.portion``."""
    conn = _connect(db_path)
    try:
        ensure_portion_edits_table(conn)
        rows = conn.execute(
            "SELECT kind, original_text FROM portion_edits WHERE product_id=?"
            " ORDER BY id", (int(product_id),)).fetchall()
        principal = next((r for r in rows if r["kind"] == "principal"), None)
        if principal is not None:
            conn.execute("UPDATE products SET portion=?, updated_at=datetime('now')"
                         " WHERE id=?",
                         (_inner_from_text(principal["original_text"]), int(product_id)))
        conn.execute("DELETE FROM portion_edits WHERE product_id=?", (int(product_id),))
        conn.commit()
        return {"ok": True, "restored": len(rows), "edited_count": 0,
                "portion": _portion_for(conn, int(product_id))}
    finally:
        conn.close()


def load_portion_text_fixes(db_path: str, template_id: int | None = None) -> list[dict]:
    """Fixes {start,end,old,new} compatibles con card_audit.merge_text_fixes_into_plan."""
    if not os.path.isfile(str(db_path)):
        return []
    conn = _connect(db_path)
    try:
        if not _table_exists(conn):
            return []
        sql = ("SELECT id, template_id, page_name, layer_index, layer_path,"
               " token_start, token_end, original_text, new_text FROM portion_edits")
        params: list = []
        if template_id is not None:
            sql += " WHERE template_id=?"
            params.append(int(template_id))
        sql += " ORDER BY template_id, page_name, layer_index, token_start, id"
        return [{
            "id": "portion:%d" % int(row["id"]),
            "kind": "portion_edit",
            "template_id": int(row["template_id"]),
            "page_name": row["page_name"] or "",
            "layer_index": int(row["layer_index"]),
            "layer_path": row["layer_path"] or "",
            "start": int(row["token_start"]),
            "end": int(row["token_end"]),
            "old": row["original_text"],
            "new": row["new_text"],
        } for row in conn.execute(sql, params)]
    finally:
        conn.close()


def edited_counts_by_product(db_path: str) -> dict[int, int]:
    """Mapa ``{product_id: n}`` rapido; ``{}`` si aun no existe la tabla."""
    if not os.path.isfile(str(db_path)):
        return {}
    conn = _connect(db_path)
    try:
        if not _table_exists(conn):
            return {}
        return {int(row["product_id"]): int(row["n"]) for row in conn.execute(
            "SELECT product_id, COUNT(*) AS n FROM portion_edits GROUP BY product_id")}
    finally:
        conn.close()


@lru_cache(maxsize=4)
def _inspect_cached(path: str, mtime_ns: int) -> dict:
    from autocarta.inspector import tiff_psd_inspector as inspector
    return inspector.inspect_file(path)


def _inspect_master(path: str) -> dict | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return _inspect_cached(os.path.abspath(path), stat.st_mtime_ns)


def _source_path(source_path_lookup_fn, template_id: int) -> str | None:
    if source_path_lookup_fn is None:
        return None
    try:
        value = source_path_lookup_fn(int(template_id))
    except Exception:
        return None
    if isinstance(value, dict):
        if value.get("exists") is False:
            return None
        return str(value.get("path") or "") or None
    return str(value or "") or None


def _manifest_from(lookup, template_id: int) -> dict | None:
    if lookup is None:
        return None
    try:
        value = lookup(int(template_id))
    except Exception:
        return None
    if isinstance(value, tuple) and len(value) >= 2:
        return value[1] if isinstance(value[1], dict) else None
    if isinstance(value, dict):
        manifest = value.get("manifest")
        return manifest if isinstance(manifest, dict) else value
    return None


def _normalize(text) -> str:
    return " ".join(str(text or "").casefold().split())


def _find_page(manifest: dict, page_name: str) -> dict | None:
    needle = _normalize(page_name)
    for page in manifest.get("pages") or []:
        if _normalize(page.get("name")) == needle or _normalize(page.get("slug")) == needle:
            return page
    return None


def _layer_text(layer: dict | None) -> str:
    if not isinstance(layer, dict):
        return ""
    raw = layer.get("text")
    if isinstance(raw, dict):
        return str(raw.get("text") or "")
    return str(raw or "")


def _items_from_tokens(tokens: list[dict], *, template_id: int, product_id: int,
                       page_name: str, layer_index, layer_path: str,
                       live_preview_supported: bool, edits: dict) -> list[dict]:
    items = []
    for tok in tokens:
        row = edits.get((int(template_id), int(layer_index),
                         int(tok["start"]), int(tok["end"])))
        original_text = tok["full_text"]
        current_text = row["new_text"] if row is not None else original_text
        items.append({
            "template_id": int(template_id),
            "product_id": int(product_id),
            "page_name": page_name,
            "layer_index": int(layer_index),
            "layer_path": layer_path,
            "token_start": int(tok["start"]),
            "token_end": int(tok["end"]),
            "original_text": original_text,
            "current_text": current_text,
            "inner_original": tok["inner_text"],
            "inner_current": _inner_from_text(current_text) if row is not None
            else tok["inner_text"],
            "open_delim": tok["open_delim"],
            "close_delim": tok["close_delim"],
            "kind": tok["kind"],
            "context": tok["context"],
            "raw_line": tok["raw_line"],
            "ambiguous_context": tok["ambiguous_context"],
            "live_preview_supported": bool(live_preview_supported),
            "is_edited": row is not None,
            "edit_id": int(row["id"]) if row is not None else None,
        })
    return items


def list_dish_portions(db_path: str, manifest_lookup_fn, product_id: int,
                       brand_id: int | None = None,
                       source_path_lookup_fn=None,
                       variant_id: int | None = None) -> dict:
    """Lista los gramajes editables de un platillo (capa de precio o de arte)."""
    pid = int(product_id)
    conn = _connect(db_path)
    try:
        if _table_exists(conn):
            edit_rows = conn.execute(
                "SELECT id, template_id, layer_index, token_start, token_end, new_text"
                " FROM portion_edits WHERE product_id=?", (pid,)).fetchall()
        else:
            edit_rows = []
        edits = {(int(r["template_id"]), int(r["layer_index"]),
                  int(r["token_start"]), int(r["token_end"])): r
                 for r in edit_rows}
        edited_count = len(edit_rows)

        sql = ("SELECT bs.template_id, bs.page_name, bs.layer_index, bs.layer_path,"
               " bs.dish_layer_path, bs.token_start, bs.token_end, bs.line_index,"
               " bs.is_inline, bs.matched_dish_text, bs.product_id,"
               " t.variant_id AS template_variant_id"
               " FROM blueprint_slots bs"
               " LEFT JOIN templates t ON t.id=bs.template_id")
        params: list = []
        where = ["bs.product_id=?", "bs.layer_visible=1"]
        params.append(pid)
        if brand_id is not None:
            where.append("t.brand_id=?")
            params.append(int(brand_id))
        sql += " WHERE " + " AND ".join(where) + (
            " ORDER BY bs.template_id, bs.page_name, bs.layer_index, bs.token_start")
        target_rows = [dict(r) for r in conn.execute(sql, params)]
        if variant_id is not None and target_rows:
            vid = int(variant_id)
            scoped = [r for r in target_rows
                      if r.get("template_variant_id") is not None
                      and int(r["template_variant_id"]) == vid]
            if scoped:
                target_rows = scoped
        if not target_rows:
            return {"ok": True, "product_id": pid, "items": [], "edited_count": edited_count}

        slots_by_page: dict[tuple, list[dict]] = {}
        manifests: dict[int, dict | None] = {}
        items: list[dict] = []
        groups: dict[tuple, list[dict]] = {}
        for row in target_rows:
            key = (int(row["template_id"]), row["page_name"] or "",
                   int(row["layer_index"]), row["layer_path"] or "",
                   row["dish_layer_path"] or "")
            groups.setdefault(key, []).append(row)

        for (tid, page_name, layer_index, layer_path, dish_path), rows in groups.items():
            page_key = (tid, page_name)
            if page_key not in slots_by_page:
                slots_by_page[page_key] = [dict(r) for r in conn.execute(
                    "SELECT product_id, layer_index, layer_path, dish_layer_path,"
                    " token_start, token_end, line_index, is_inline, matched_dish_text"
                    " FROM blueprint_slots bs"
                    " WHERE template_id=? AND page_name=? AND bs.layer_visible=1"
                    " ORDER BY token_start",
                    (tid, page_name))]
            page_slots = slots_by_page[page_key]

            if tid not in manifests:
                manifests[tid] = _manifest_from(manifest_lookup_fn, tid)
            manifest = manifests[tid]
            page = _find_page(manifest, page_name) if manifest else None
            price_layer = None
            if page is not None:
                price_layer = next(
                    (pl for pl in page.get("price_layers") or []
                     if pl.get("layer_index") is not None
                     and int(pl["layer_index"]) == layer_index), None)

            got = False
            if price_layer is not None:
                layer_text = _layer_text(price_layer)
                db_layer_slots = [
                    s for s in page_slots
                    if s.get("product_id") is not None
                    and s.get("layer_index") is not None
                    and int(s["layer_index"]) == layer_index
                ]
                pl_slots = [s for s in (price_layer.get("slots") or [])
                            if s.get("product_id") is not None]
                slots = db_layer_slots or pl_slots or page_slots
                target_slots = []
                for candidate in slots:
                    if candidate.get("product_id") is None:
                        continue
                    try:
                        if int(candidate["product_id"]) != pid:
                            continue
                    except (TypeError, ValueError):
                        continue
                    target_slots.append(candidate)
                separate_dish = bool(dish_path and _normalize(dish_path) != _normalize(layer_path)
                                     and not any(bool(s.get("is_inline"))
                                                 for s in target_slots))
                if separate_dish:
                    # La capa de precios no trae el nombre del platillo: solo su
                    # linea activa es confiable; el resto es desbordamiento ajeno.
                    start, end = _slot_line_range(layer_text, target_slots)
                else:
                    start, end = slice_dish_text(layer_text, slots, pid)
                principal_offset = _principal_offset_for(
                    layer_text, slots, pid, start, end)
                tokens = find_portion_tokens(
                    layer_text[start:end], base_offset=start,
                    principal_offset=principal_offset)
                if tokens:
                    items.extend(_items_from_tokens(
                        tokens, template_id=tid, product_id=pid, page_name=page_name,
                        layer_index=layer_index,
                        layer_path=price_layer.get("layer_path") or layer_path,
                        live_preview_supported=True, edits=edits))
                    got = True

            if got or not dish_path or dish_path == layer_path:
                continue
            master_path = _source_path(source_path_lookup_fn, tid)
            if not master_path:
                continue
            inspection = _inspect_master(master_path)
            if not inspection:
                continue
            layer = next((lay for lay in inspection.get("layers") or []
                          if (lay.get("path") or "") == dish_path), None)
            if layer is None or not is_layer_active_in_page(
                    layer, inspection.get("groups") or []):
                continue
            dish_text = _layer_text(layer)
            if not dish_text.strip():
                continue
            dish_slots = [s for s in page_slots
                          if (s.get("dish_layer_path") or "") == dish_path]
            if not dish_slots:
                dish_slots = [s for s in page_slots
                              if int(s.get("layer_index") or -1) == layer_index]
            start, end = slice_dish_text(dish_text, dish_slots, pid)
            principal_offset = _principal_offset_for(
                dish_text, dish_slots, pid, start, end)
            tokens = find_portion_tokens(
                dish_text[start:end], base_offset=start,
                principal_offset=principal_offset)
            if tokens:
                dish_index = layer.get("index")
                if dish_index is None:
                    dish_index = layer_index
                items.extend(_items_from_tokens(
                    tokens, template_id=tid, product_id=pid, page_name=page_name,
                    layer_index=int(dish_index),
                    layer_path=dish_path, live_preview_supported=False, edits=edits))

        items.sort(key=lambda it: (it["template_id"], it["page_name"],
                                   it["layer_index"], it["token_start"]))
        return {"ok": True, "product_id": pid, "items": items,
                "edited_count": edited_count}
    finally:
        conn.close()
