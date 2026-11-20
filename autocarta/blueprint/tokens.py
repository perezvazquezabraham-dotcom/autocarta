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

import re

# Unidades de volumen/gramaje/piezas que descartan un numero como precio.
_UNIT_RE = re.compile(
    r"^\s*(?:ml|mls|l|lt|lts|litros?|g|gr|grs|gramos?|kg|kgs|kilos?|"
    r"pz|pza|pzas|piezas?|onz|oz|cc)\b\.?",
    re.IGNORECASE,
)

_AMOUNT = r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?"
_PREFIX = r"(?:IND\s+)?(?:\+\s*\$|\$)"
_PRICE_RE = re.compile(
    r"(?P<prefix>" + _PREFIX + r")\s*(?P<amount>" + _AMOUNT + r")(?P<suffix>\s*IND\b)?",
    re.IGNORECASE,
)
_BARE_RE = re.compile(r"(?P<amount>" + _AMOUNT + r")(?P<suffix>\s*IND\b)?", re.IGNORECASE)
_PRICE_LINE_RE = re.compile(
    r"^\s*(?:" + _PREFIX + r")?\s*" + _AMOUNT + r"(?:\s*IND)?\s*$", re.IGNORECASE
)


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
    hits = sum(1 for ln in nonempty if _PRICE_LINE_RE.match(ln))
    return hits / len(nonempty) > 0.80


def _followed_by_unit(text: str, end: int) -> bool:
    return bool(_UNIT_RE.match(text[end:end + 12]))


def _line_of(lines: list, pos: int) -> int:
    for k, (s, e) in enumerate(lines):
        if s <= pos < e or (pos == e and k == len(lines) - 1):
            return k
    return len(lines) - 1


def extract_price_tokens(text: str, pure_column: bool | None = None) -> list:
    """Tokens de precio con offsets exactos ``[start, end]`` y ``line_index``.

    ``pure_column`` fuerza/permite numeros sueltos; ``None`` lo autodetecta.
    """
    if not text:
        return []
    if pure_column is None:
        pure_column = is_pure_price_column(text)
    lines = split_lines(text)
    out = []
    spans = []
    for m in _PRICE_RE.finditer(text):
        if _followed_by_unit(text, m.end("amount")):
            continue
        spans.append((m.start(), m.end()))
        out.append(_token(m, text, lines, True))
    if pure_column:
        for m in _BARE_RE.finditer(text):
            s, e = m.start(), m.end()
            if any(not (e <= a or s >= b) for a, b in spans):
                continue
            if _followed_by_unit(text, m.end("amount")):
                continue
            prev = text[max(0, s - 1):s]
            if prev.isalnum():
                continue
            out.append(_token(m, text, lines, False))
    out.sort(key=lambda t: t["start"])
    return out


def _token(m: re.Match, text: str, lines: list, has_currency: bool) -> dict:
    prefix = m.groupdict().get("prefix") or ""
    suffix = m.groupdict().get("suffix") or ""
    amount = m.group("amount")
    start, end = m.start(), m.end()
    li = _line_of(lines, start)
    ls, le = lines[li]
    return {
        "start": start,
        "end": end,
        "amount_start": m.start("amount"),
        "amount_end": m.end("amount"),
        "prefix": prefix,
        "amount_str": amount,
        "suffix": suffix,
        "token": text[start:end],
        "line_index": li,
        "line_start": ls,
        "line_end": le,
        "has_currency_symbol": has_currency,
    }
