"""Extractor estricto de tokens de precio reales (100% determinista).

Reglas:
  * Prefijo monetario obligatorio (``$``, ``+$``, ``+ $``, ``IND $``) o,
    SOLO en capas columna de precios pura (>80% de lineas no vacias son
    numeros/``$numero``), numeros sueltos sin simbolo.
  * NUNCA se capturan volumenes/gramajes: ``355 ml``, ``400ml``, ``300 g``,
    ``25g``, ``5 pzas.``, ``1 pza``, ``1.75 l``, ``(60 g)``, etc.
  * Cada token reporta el span exacto del token completo y del numero,
    el prefijo y el sufijo (p. ej. ``IND``) para que el reemplazo conserve
    exactamente ``$`` / ``+$`` / leyendas.
"""

from __future__ import annotations

from bisect import bisect_right
import re

# Unidades de volumen/gramaje/piezas que descartan un numero como precio.
_UNIT_RE = re.compile(
    r"^[ \t]*(?:ml|mls|l|lt|lts|litros?|g|gr|grs|gramos?|kg|kgs|kilos?|"
    r"pz|pza|pzas|piezas?|onz|oz|cc)\b\.?",
    re.IGNORECASE,
)

_AMOUNT = (
    # "1.250,00" (miles con punto, decimales con coma) va primero: si no, la
    # alternativa genérica lo lee como "1.25" y el precio queda 100x más bajo.
    r"\d{1,3}(?:\.\d{3})+,\d{1,2}(?!\d)"
    r"|\d{1,3}(?:,\d{3})+(?:\s*\.\s*\d(?:\s*\d)?)?"
    r"|\d+(?:\s*\.\s*\d(?:\s*\d)?|,\d{1,2}(?!\d)|\.\d{1,2}(?!\d))?"
)
_CUR_CODE = r"(?:USD|MXN)"
_PREFIX = r"(?:IND[ \t]+)?(?:\+[ \t]*[$€]|[$€]|" + _CUR_CODE + r")"
_PREFIX_PRICE_RE = (
    r"(?P<prefix>" + _PREFIX + r")[ \t]*(?P<amount>" + _AMOUNT + r")(?P<suffix>[ \t]*IND\b)?"
)
_SUFFIX_PRICE_RE = (
    r"(?<![\w$€.,-])(?P<s_amount>" + _AMOUNT + r")[ \t]*"
    r"(?P<s_suffix>(?:[$€]|" + _CUR_CODE + r")(?:[ \t]*IND\b)?)"
)
_PRICE_RE = re.compile(
    _PREFIX_PRICE_RE + r"|" + _SUFFIX_PRICE_RE,
    re.IGNORECASE,
)
_BARE_RE = re.compile(r"(?P<amount>" + _AMOUNT + r")(?P<suffix>[ \t]*IND\b)?", re.IGNORECASE)
_PRICE_LINE_RE = re.compile(
    r"^[ \t]*(?:(?:" + _PREFIX + r")?[ \t]*(?:" + _AMOUNT + r")|(?:" + _AMOUNT + r")"
    r"[ \t]*(?:[$€]|" + _CUR_CODE + r"))(?:[ \t]*IND)?[ \t]*$",
    re.IGNORECASE,
)


def _normalize_amount(raw: str) -> str:
    amt = re.sub(r"\s+", "", raw or "")
    if re.match(r"^\d{1,3}(?:\.\d{3})+,\d{1,2}$", amt):
        amt = amt.replace(".", "").replace(",", ".")
    elif re.match(r"^\d+,\d{1,2}$", amt):
        amt = amt.replace(",", ".")
    return amt


def split_lines(text: str) -> list:
    """Lineas separadas por ``\\r`` (sin el terminador final vacio).

    Devuelve ``(start, end)`` con offsets exactos sobre ``text``.
    """
    lines = []
    start = 0
    for i, ch in enumerate(text):
        if ch == "\r":
            lines.append((start, i))
            start = i + 1
    if start < len(text):
        lines.append((start, len(text)))
    return lines


def is_pure_price_column(text: str) -> bool:
    """>80% de las lineas no vacias son exclusivamente un precio."""
    nonempty = [text[s:e] for s, e in split_lines(text) if text[s:e].strip()]
    if not nonempty:
        return False
    if len(nonempty) == 1 and not ("$" in nonempty[0] or "€" in nonempty[0]):
        return False
    hits = sum(1 for ln in nonempty if _PRICE_LINE_RE.match(ln))
    return hits / len(nonempty) > 0.80


def _followed_by_unit(text: str, end: int) -> bool:
    return bool(_UNIT_RE.match(text[end:end + 12]))


def _line_of(lines: list, pos: int, line_starts: list | None = None) -> int:
    if not lines:
        return 0
    if line_starts is not None:
        idx = bisect_right(line_starts, pos) - 1
        if idx < 0:
            idx = 0
        s, e = lines[idx]
        if s <= pos < e or (pos == e and idx == len(lines) - 1):
            return idx
        return len(lines) - 1
    lo, hi = 0, len(lines) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        s, e = lines[mid]
        if pos < s:
            hi = mid - 1
        elif pos > e or (pos == e and mid < len(lines) - 1):
            lo = mid + 1
        else:
            return mid
    return len(lines) - 1


def extract_price_tokens(text: str, pure_column: bool | None = None) -> list:
    """Tokens de precio con offsets exactos ``[start, end]`` y ``line_index``.

    ``pure_column`` fuerza/permite numeros sueltos; ``None`` lo autodetecta.
    """
    if not isinstance(text, str) or not text:
        return []
    if pure_column is None:
        pure_column = is_pure_price_column(text)
    lines = split_lines(text)
    line_starts = [s for s, _e in lines]
    out = []
    spans = []
    for m in _PRICE_RE.finditer(text):
        am_group = "amount" if m.groupdict().get("amount") is not None else "s_amount"
        if _followed_by_unit(text, m.end(am_group)):
            continue
        if _followed_by_unit(text, m.end()):
            continue
        spans.append((m.start(), m.end()))
        out.append(_token(m, text, lines, True, line_starts))
    if pure_column:
        span_starts = [a for a, _b in spans]
        for m in _BARE_RE.finditer(text):
            s, e = m.start(), m.end()
            if spans:
                idx = bisect_right(span_starts, s)
                if idx > 0 and spans[idx - 1][1] > s:
                    continue
                if idx < len(spans) and spans[idx][0] < e:
                    continue
            if _followed_by_unit(text, m.end("amount")):
                continue
            prev = text[max(0, s - 1):s]
            if prev.isalnum() or prev == "-":
                continue
            out.append(_token(m, text, lines, False, line_starts))
    out.sort(key=lambda t: t["start"])
    return out


_DECIMAL_FRAGMENT_RE = re.compile(r"^\s*[.,](\d{2})\s*$")
_INTEGER_AMOUNT_RE = re.compile(r"^(?:\d{1,3}(?:,\d{3})+|\d+)$")


def associate_split_decimal_tokens(layers: list, line_records: dict | None = None) -> dict:
    """Asocia ``$8`` con una capa ``.50`` realmente adyacente.

    La clave es ``(layer_index, token_start)``.  No modifica textos ni offsets:
    el slot fisico sigue apuntando al entero y la deteccion guarda el importe
    logico completo.  Una linea con varios precios es ambigua y no se fusiona.
    """
    fragments = []
    for layer in layers or []:
        text = str((layer.get("text") or {}).get("text") or "")
        match = _DECIMAL_FRAGMENT_RE.fullmatch(text)
        bbox = layer.get("bbox") or {}
        if not match or not bbox:
            continue
        height = max(1.0, float(bbox.get("bottom", 0)) - float(bbox.get("top", 0)))
        fragments.append({
            "layer": layer,
            "cents": match.group(1),
            "cy": 0.5 * (float(bbox.get("top", 0)) + float(bbox.get("bottom", 0))),
            "height": height,
        })

    candidates = []
    for layer in layers or []:
        text = str((layer.get("text") or {}).get("text") or "")
        tokens = extract_price_tokens(text)
        if not tokens:
            continue
        bbox = layer.get("bbox") or {}
        if not bbox:
            continue
        per_line = {}
        for token in tokens:
            per_line[token["line_index"]] = per_line.get(token["line_index"], 0) + 1
        height = max(1.0, float(bbox.get("bottom", 0)) - float(bbox.get("top", 0)))
        recs = (line_records or {}).get(layer.get("index")) or []
        for token in tokens:
            amount = token["amount_str"]
            if per_line[token["line_index"]] != 1 or not _INTEGER_AMOUNT_RE.fullmatch(amount):
                continue
            if token["line_index"] < len(recs):
                rec = recs[token["line_index"]]
                py = float(rec.get("y") or 0.0)
                size = max(1.0, float(rec.get("size") or height))
                line_top, line_bottom = py - size, py + 0.25 * size
            else:
                py = 0.5 * (float(bbox.get("top", 0)) + float(bbox.get("bottom", 0)))
                line_top, line_bottom = float(bbox.get("top", 0)), float(bbox.get("bottom", 0))
            for fragment in fragments:
                other = fragment["layer"]
                if other.get("index") == layer.get("index"):
                    continue
                page = str(layer.get("path") or "").split(" / ")[0]
                other_page = str(other.get("path") or "").split(" / ")[0]
                if page and other_page and page != other_page:
                    continue
                ob = other["bbox"]
                gap = float(ob.get("left", 0)) - float(bbox.get("right", 0))
                dy = max(line_top - float(ob.get("bottom", 0)),
                         float(ob.get("top", 0)) - line_bottom, 0.0)
                tolerance = max(8.0, 0.35 * min(height, fragment["height"]))
                if gap < -tolerance or gap > max(24.0, 0.8 * height) or dy > tolerance:
                    continue
                same_parent = str(layer.get("path") or "").rsplit(" / ", 1)[0] == \
                    str(other.get("path") or "").rsplit(" / ", 1)[0]
                candidates.append((
                    (0 if same_parent else 1, abs(gap) + dy,
                     int(layer.get("index") or 0), int(other.get("index") or 0)),
                    layer, token, fragment,
                ))

    out = {}
    used_tokens, used_fragments = set(), set()
    for _score, layer, token, fragment in sorted(candidates, key=lambda item: item[0]):
        tkey = (layer.get("index"), token["start"])
        fkey = fragment["layer"].get("index")
        if tkey in used_tokens or fkey in used_fragments:
            continue
        used_tokens.add(tkey)
        used_fragments.add(fkey)
        out[tkey] = {
            "amount": token["amount_str"] + "." + fragment["cents"],
            "decimal_layer_index": fragment["layer"].get("index"),
            "decimal_layer_path": fragment["layer"].get("path"),
            "decimal_text": (fragment["layer"].get("text") or {}).get("text"),
            "decimal_bbox": dict(fragment["layer"].get("bbox") or {}),
        }
    return out


def _token(m: re.Match, text: str, lines: list, has_currency: bool, line_starts: list | None = None) -> dict:
    gd = m.groupdict()
    if gd.get("amount") is not None:
        prefix = gd.get("prefix") or ""
        suffix = gd.get("suffix") or ""
        raw_amount = m.group("amount")
        amount_start, amount_end = m.start("amount"), m.end("amount")
    else:
        prefix = ""
        raw_suffix = gd.get("s_suffix") or ""
        suffix = raw_suffix.lstrip()
        raw_amount = m.group("s_amount")
        amount_start, amount_end = m.start("s_amount"), m.end("s_amount")
    amount = _normalize_amount(raw_amount)
    start, end = m.start(), m.end()
    li = _line_of(lines, start, line_starts)
    ls, le = lines[li]
    return {
        "start": start,
        "end": end,
        "amount_start": amount_start,
        "amount_end": amount_end,
        "prefix": prefix,
        "amount_str": amount,
        "amount": amount,
        "suffix": suffix,
        "token": text[start:end],
        "line_index": li,
        "line_start": ls,
        "line_end": le,
        "has_currency_symbol": has_currency,
    }
