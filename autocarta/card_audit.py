"""Auditoría previa a exportar: textos de las cartas vs catálogo del Excel.

Tres piezas independientes y deterministas (0% IA, 100% stdlib + módulos del
propio paquete):

* ``audit_template_texts``: hallazgos quirúrgicos de texto (unidad pegada,
  doble espacio, espacio antes de puntuación, errores de dedo, texto lorem
  ipsum y descripciones sin punto final). Cada hallazgo trae ``start/end``
  exactos sobre el texto crudo (``\\r`` como ``EngineData``) para que
  Photoshop lo reemplace con ``textKey`` sin romper runs.
* ``audit_catalog_vs_cards``: cruza el catálogo del Excel contra TODAS las
  plantillas de la marca juntas (cross-channel). Reporta platillos que faltan,
  coincidencias probables (tolera errores de dedo del chef), textos que sólo
  existen en la carta y riesgos de precio.
* ``merge_text_fixes_into_plan``: inyecta los arreglos de texto en un plan de
  edición existente sin mutarlo, rechazando con seguridad los que ya no
  aplican (``stale_text``) o que se solapan con un precio (``overlap``).
"""

from __future__ import annotations

import copy
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from difflib import SequenceMatcher

from .bilingual_glossary import bilingual_similarity
from .blueprint.matcher import (core_tokens, name_similarity, normalize_name,
                                strip_accents)
from .blueprint.visibility import is_layer_active_in_page
from .spellcheck import _strip_accents as _spell_strip_accents
from .spellcheck import check_dish_name

# --------------------------------------------------------------------------- #
# Texto crudo de una capa                                                      #
# --------------------------------------------------------------------------- #
_UNIT_GLUED_RE = re.compile(
    r"\b(\d+(?:[.,]\d+)?)(g|grs|gr|ml|lt|kg|oz|pzas|pza|pz)\b", re.IGNORECASE)
_DOUBLE_SPACE_RE = re.compile(r" {2,}")
_SPACE_BEFORE_PUNCT_RE = re.compile(r" +([,.;:])")
_LOREM_RE = re.compile(r"lorem\s+ipsum", re.IGNORECASE)
_PUNCT_END = ".):?!,;…"
_TRAILING_STOPWORDS = {
    "de", "con", "y", "o", "en", "a", "para", "del", "al", "la", "el",
    "las", "los", "su", "sus", "mi", "mis", "tu", "tus",
    "nuestro", "nuestra", "nuestros", "nuestras",
}

# Errores de dedo reales del español gastronómico (alta precisión).
_TYPOS = {
    "revuelvas": "revueltas",
    "acompañdos": "acompañados",
    "d ela": "de la",
    "omellete": "omelette",
    "omellet": "omelette",
    "omellets": "omelettes",
    "enchildas": "enchiladas",
    "chilaqueles": "chilaquiles",
    "lasagana": "lasagna",
    "strudell": "strudel",
    "sinfoniq": "sinfonía",
    "obeja": "oveja",
    "jicotepec": "jocotepec",
    "sándwitch": "sándwich",
    "sandwitch": "sándwich",
    "salchica": "salchicha",
    "arracgera": "arrachera",
    "pobana": "poblana",
    "meztiza": "mestiza",
    "laguer": "lager",
    "saludale": "saludable",
    "nuetro": "nuestro",
}
_TYPO_RE = re.compile(
    r"(?<!\w)(" + "|".join(
        re.escape(k) for k in sorted(_TYPOS, key=len, reverse=True)) + r")(?!\w)",
    re.IGNORECASE)

_MESSAGES = {
    "unit_glued": "Número pegado a la unidad; debe llevar un espacio (100g -> 100 g).",
    "double_space": "Doble espacio dentro de la prosa.",
    "space_before_punct": "Espacio antes de signo de puntuación.",
    "typo": "Posible error de dedo.",
    "placeholder_text": "Texto de relleno (lorem ipsum) en la carta.",
    "missing_period": "Descripción sin punto final.",
}


# --------------------------------------------------------------------------- #
# Diccionario de marca (palabras aceptadas siempre, por marca)                 #
# --------------------------------------------------------------------------- #
def ensure_brand_dictionary_table(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS brand_dictionary ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "brand_id INTEGER NOT NULL, word TEXT NOT NULL, "
        "norm_word TEXT NOT NULL, created_at TEXT NOT NULL, "
        "UNIQUE(brand_id, norm_word))")
    conn.commit()


def list_brand_dictionary(db_path: str, brand_id: int) -> list[dict]:
    conn = sqlite3.connect(db_path)
    try:
        ensure_brand_dictionary_table(conn)
        cur = conn.execute(
            "SELECT id, word, norm_word, created_at FROM brand_dictionary "
            "WHERE brand_id=? ORDER BY norm_word, word, id", (brand_id,))
        return [{"id": int(r[0]), "word": r[1], "norm_word": r[2],
                 "created_at": r[3]} for r in cur.fetchall()]
    except sqlite3.OperationalError:
        # Base de solo lectura o tabla aun inexistente: sin diccionario.
        return []
    finally:
        conn.close()


def add_brand_dictionary_word(db_path: str, brand_id: int, word: str) -> dict:
    cleaned = str(word or "").strip()
    if not cleaned:
        return {"ok": False, "error": "La palabra no puede estar vacía"}
    norm = _spell_strip_accents(cleaned.lower())
    conn = sqlite3.connect(db_path)
    try:
        ensure_brand_dictionary_table(conn)
        cur = conn.execute(
            "INSERT OR IGNORE INTO brand_dictionary"
            "(brand_id, word, norm_word, created_at) VALUES(?,?,?,?)",
            (brand_id, cleaned, norm,
             datetime.now(timezone.utc).isoformat(timespec="seconds")))
        conn.commit()
        return {"ok": True, "word": cleaned, "norm_word": norm,
                "added": bool(cur.rowcount and cur.rowcount > 0)}
    finally:
        conn.close()


def remove_brand_dictionary_word(db_path: str, brand_id: int, word: str) -> dict:
    cleaned = str(word or "").strip()
    norm = _spell_strip_accents(cleaned.lower())
    conn = sqlite3.connect(db_path)
    try:
        ensure_brand_dictionary_table(conn)
        cur = conn.execute(
            "DELETE FROM brand_dictionary WHERE brand_id=? "
            "AND (norm_word=? OR LOWER(word)=?)",
            (brand_id, norm, cleaned.lower()))
        conn.commit()
        return {"ok": True, "removed": int(cur.rowcount or 0)}
    finally:
        conn.close()


def _raw_text(layer: dict) -> str:
    text = layer.get("text")
    if isinstance(text, dict):
        text = text.get("text") or ""
    raw = text or ""
    return raw.replace("\r\n", "\r").replace("\n", "\r")


def _page_name(layer: dict) -> str:
    page = layer.get("page")
    if page:
        return str(page)
    path = layer.get("path") or ""
    return path.split(" / ")[0].strip()


def _excerpt(raw: str, start: int, end: int) -> tuple[str, int, int]:
    """Recorte + offsets del fragmento culpable dentro del recorte (para <mark>)."""
    lo = max(0, start - 20)
    hi = min(len(raw), end + 20)
    segment = raw[lo:hi].replace("\r", " ")
    lead = len(segment) - len(segment.lstrip())
    excerpt = segment.strip()
    excerpt_start = min(max(0, start - lo - lead), len(excerpt))
    excerpt_end = min(max(excerpt_start, end - lo - lead), len(excerpt))
    return excerpt, excerpt_start, excerpt_end


_PAGE_SLUG_RE = re.compile(r"^p[aá]g(?:\.|ina)?\s*(\d+)(?:\b|$)", re.IGNORECASE)


def _page_slug(layer: dict) -> str:
    slug = layer.get("_page_slug") or layer.get("page_slug")
    if slug:
        return str(slug).strip().lower()
    name = _page_name(layer)
    match = _PAGE_SLUG_RE.match(name)
    if match:
        return "pag%d" % int(match.group(1))
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def _positive_float(value) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    return out if out > 0 else 0.0


def _normalized_box(layer: dict, page_size: tuple[float, float]) -> dict | None:
    """bbox de la capa normalizado 0..1 contra la pagina (highlight en Vista Previa)."""
    width = _positive_float(layer.get("_page_width")) or page_size[0]
    height = _positive_float(layer.get("_page_height")) or page_size[1]
    bb = layer.get("bbox") or {}
    try:
        left, top = float(bb["left"]), float(bb["top"])
        right, bottom = float(bb["right"]), float(bb["bottom"])
    except (KeyError, TypeError, ValueError):
        return None
    if width <= 0 or height <= 0 or right <= left or bottom <= top:
        return None
    x = min(max(0.0, left / width), 1.0)
    y = min(max(0.0, top / height), 1.0)
    w = min(max(0.0, (right - left) / width), 1.0 - x)
    h = min(max(0.0, (bottom - top) / height), 1.0 - y)
    if w <= 0 or h <= 0:
        return None
    return {"x": round(x, 6), "y": round(y, 6), "w": round(w, 6), "h": round(h, 6)}


def _finding(kind: str, severity: str, layer: dict, raw: str, start: int,
             end: int, old: str, new: str, auto_fixable: bool,
             template_id, template_name: str, message: str | None = None,
             page_size: tuple[float, float] = (0.0, 0.0)) -> dict:
    idx = layer.get("index")
    excerpt, excerpt_start, excerpt_end = _excerpt(raw, start, end)
    return {
        "id": f"{kind}:{idx}:{start}:{end}",
        "kind": kind,
        "severity": severity,
        "template_id": template_id,
        "template_name": template_name,
        "page": _page_name(layer),
        "page_slug": _page_slug(layer),
        "layer_index": idx,
        "layer_path": layer.get("path") or "",
        "layer_name": layer.get("name") or "",
        "excerpt": excerpt,
        "excerpt_start": excerpt_start,
        "excerpt_end": excerpt_end,
        "box": _normalized_box(layer, page_size),
        "message": message or _MESSAGES[kind],
        "start": start,
        "end": end,
        "old": old,
        "new": new,
        "auto_fixable": auto_fixable,
    }


def _match_case(source: str, replacement: str) -> str:
    if source.isupper() and len(source) > 1:
        return replacement.upper()
    if source[:1].isupper():
        return replacement[:1].upper() + replacement[1:]
    return replacement


def _line_spans(raw: str) -> list:
    """[(inicio, texto)] por línea, separadas por ``\\r`` (offsets reales)."""
    spans, pos = [], 0
    for line in raw.split("\r"):
        spans.append((pos, line))
        pos += len(line) + 1
    return spans


def _is_block_end(lines: list, i: int) -> bool:
    """True si la línea ``i`` cierra un bloque/descripción."""
    for j in range(i + 1, len(lines)):
        nxt = lines[j].strip()
        if not nxt:
            return True
        return nxt[:1].isupper()
    return True


def _missing_period_candidates(lines: list) -> list:
    out = []
    line_texts = [line for _, line in lines]
    for i, (offset, line) in enumerate(lines):
        text = line.strip()
        if len(text) < 35 or " " not in text:
            continue
        if text.isupper() or "$" in text:
            continue
        if not _is_block_end(line_texts, i):
            continue
        if text[-1] in _PUNCT_END:
            continue
        last_word = normalize_name(text.split()[-1])
        if last_word in _TRAILING_STOPWORDS:
            continue
        idx = offset + len(line.rstrip()) - 1
        out.append((idx, line.rstrip()[-1]))
    return out


def _scan_layer_texts(layer: dict, raw: str, template_id, template_name: str,
                      page_size: tuple[float, float] = (0.0, 0.0),
                      extra_vocab=None, catalog_vocab=None) -> list:
    found = []
    extra_norm = set()
    for _entry in extra_vocab or ():
        _cleaned = str(_entry or "").strip()
        if not _cleaned:
            continue
        extra_norm.add(_spell_strip_accents(_cleaned.lower()))
        for _tok in re.findall(r"[^\W\d_]+", _cleaned.lower()):
            extra_norm.add(_spell_strip_accents(_tok))
    typo_spans = []

    for m in _UNIT_GLUED_RE.finditer(raw):
        # BUG-24: "5G"/"4G" (Wi-Fi) no es unidad pegada. Solo se marca la
        # "g" minuscula (250g) o la "G" mayuscula con numero de varios
        # digitos (250G); las unidades de varias letras van siempre.
        if m.group(2).lower() == "g" and m.group(2).isupper():
            if len(re.sub(r"\D", "", m.group(1))) < 2:
                continue
        found.append(_finding(
            "unit_glued", "warning", layer, raw, m.start(), m.end(),
            m.group(0), f"{m.group(1)} {m.group(2)}", True,
            template_id, template_name, page_size=page_size))

    for offset, line in _line_spans(raw):
        if line.lstrip().startswith("..."):
            continue
        price_at = line.find("$")
        for m in _DOUBLE_SPACE_RE.finditer(line):
            if line[m.end():m.end() + 1] == "\t":
                continue
            # Solo espacios dobles reales *dentro* de la prosa; ignora sangría,
            # espacios invisibles al final de línea y líneas solo con espacios.
            if not line[:m.start()].strip() or not line[m.end():].strip():
                continue
            if price_at >= 0:
                # BUG-24: con precio solo se marca el doble espacio
                # accidental (exacto 2) entre palabras antes del "$";
                # el relleno de columna (3+ espacios o espacios pegados
                # al "$") es alineacion deliberada y no se marca.
                if m.end() > price_at or (m.end() - m.start()) != 2:
                    continue
                if m.start() == 0 or line[m.start() - 1].isspace():
                    continue
                _nxt = line[m.end():m.end() + 1]
                if not _nxt or _nxt.isspace() or _nxt == "$":
                    continue
            found.append(_finding(
                "double_space", "warning", layer, raw,
                offset + m.start(), offset + m.end(), m.group(0), " ", True,
                template_id, template_name, page_size=page_size))

    for m in _SPACE_BEFORE_PUNCT_RE.finditer(raw):
        punct = m.group(1)
        if punct == "." and raw[m.end():m.end() + 2] == "..":
            continue
        found.append(_finding(
            "space_before_punct", "warning", layer, raw,
            m.start(), m.end(), m.group(0), punct, True,
            template_id, template_name, page_size=page_size))

    for m in _TYPO_RE.finditer(raw):
        src = m.group(0)
        if _spell_strip_accents(src.lower()) in extra_norm:
            continue
        repl = _TYPOS.get(src.lower())
        if not repl:
            continue
        _finding_typo = _finding(
            "typo", "warning", layer, raw, m.start(), m.end(),
            src, _match_case(src, repl), True, template_id, template_name,
            f"Posible error de dedo: '{src}' -> '{_match_case(src, repl)}'.",
            page_size=page_size)
        _finding_typo["word"] = src
        found.append(_finding_typo)
        typo_spans.append((m.start(), m.end()))

    # Segunda pasada: corrector gastronomico (spellcheck.py). Solo typos de
    # alta precision; los avisos de acento se omiten para no llenar titulos
    # en mayusculas sin acentuar.
    for offset, line in _line_spans(raw):
        if not line.strip():
            continue
        try:
            _checked = check_dish_name(
                line, extra_vocab=extra_vocab, catalog_vocab=catalog_vocab)
        except Exception:
            continue
        for _flag in _checked.get("flags") or []:
            if _flag.get("severity") != "typo":
                continue
            _word = _flag.get("word") or ""
            _suggestions = _flag.get("suggestions") or []
            _suggestion = _suggestions[0] if _suggestions else None
            if not _word or not _suggestion:
                continue
            if _spell_strip_accents(_word.lower()) in extra_norm:
                continue
            _start = offset + int(_flag.get("start") or 0)
            _end = offset + int(_flag.get("end") or 0)
            if raw[_start:_end] != _word:
                continue
            if any(not (_end <= _ts or _start >= _te)
                   for _ts, _te in typo_spans):
                continue
            _finding_spell = _finding(
                "typo", "warning", layer, raw, _start, _end,
                _word, _suggestion, True, template_id, template_name,
                f"Posible error de dedo: '{_word}' -> '{_suggestion}'.",
                page_size=page_size)
            _finding_spell["word"] = _word
            found.append(_finding_spell)

    m = _LOREM_RE.search(raw)
    if m:
        found.append(_finding(
            "placeholder_text", "error", layer, raw,
            m.start(), m.end(), m.group(0), "", False,
            template_id, template_name, page_size=page_size))

    for idx, ch in _missing_period_candidates(_line_spans(raw)):
        found.append(_finding(
            "missing_period", "warning", layer, raw,
            idx, idx + 1, ch, ch + ".", True,
            template_id, template_name, page_size=page_size))

    return found


def audit_template_texts(inspect_result: dict, template_id: int | None = None,
                         template_name: str = "",
                         extra_vocab=None, catalog_vocab=None) -> list:
    """Hallazgos de texto en capas de texto activas de una inspección."""
    inspect_result = inspect_result or {}
    groups = inspect_result.get("groups")
    page_size = (_positive_float(inspect_result.get("width")),
                 _positive_float(inspect_result.get("height")))
    findings = []
    for layer in inspect_result.get("layers") or []:
        if not isinstance(layer, dict):
            continue
        if not is_layer_active_in_page(layer, groups):
            continue
        raw = _raw_text(layer)
        if not raw:
            continue
        findings.extend(_scan_layer_texts(
            layer, raw, template_id, template_name, page_size,
            extra_vocab=extra_vocab, catalog_vocab=catalog_vocab))
    findings.sort(key=lambda f: (f.get("layer_index") or 0, f["start"], f["kind"]))
    return findings


# --------------------------------------------------------------------------- #
# Cruzar catálogo (Excel) contra las cartas                                    #
# --------------------------------------------------------------------------- #
PROBABLE_THRESHOLD = 0.80
_CONFIDENCE_MIN = 0.40
_PRICE_DIFF_MAX = 0.50
# Un enlace se sospecha "a platillo distinto" solo si el texto no se parece casi
# nada al producto; los enlaces bilingües (carta ES vs catálogo EN) se perdonan.
_WRONG_BINDING_MAX = 0.30
_BILINGUAL_BINDING_MIN = 0.80

_EQUIV_PHRASES = (
    ("cerveza regular", "cerveza"),
    ("cerveza premium", "cerveza"),
    ("cerveza artesanal", "cerveza"),
    ("cordon blue", "cordon bleu"),
    ("enchildas", "enchiladas"),
    ("lasagana", "lasagna"),
    ("paso de obeja", "paso de oveja"),
    ("sandwitch", "sandwich"),
    ("meztiza", "mestiza"),
    ("peroleros", "petroleros"),
    ("espaguetti", "espagueti"),
    ("macciato", "macchiato"),
    ("capuccino", "capuchino"),
    ("cappuccino", "capuchino"),
)


def _equiv(norm: str) -> str:
    norm = f" {norm} "
    for old, new in _EQUIV_PHRASES:
        norm = norm.replace(f" {old} ", f" {new} ")
    return norm.strip()


def _anchor(a_norm: str, b_norm: str) -> bool:
    b_tokens = core_tokens(b_norm)
    for a in core_tokens(a_norm):
        if len(a) < 3:
            continue
        for b in b_tokens:
            if a == b or SequenceMatcher(None, a, b).ratio() >= 0.8:
                return True
    return False


def _similarity_equiv(card: str, prod: str) -> float:
    if not card or not prod:
        return 0.0
    if not _anchor(card, prod):
        return 0.0
    return name_similarity(card, prod)


def _similarity(card_text: str, product_norm: str) -> float:
    return _similarity_equiv(_equiv(normalize_name(card_text)), _equiv(product_norm))


def _cached_similarity(card: str, prod: str, cache: dict) -> float:
    key = (card, prod)
    score = cache.get(key)
    if score is None:
        score = _similarity_equiv(card, prod)
        cache[key] = score
    return score


def _split_lines(raw: str) -> list:
    return [ln.strip() for ln in raw.replace("\r\n", "\r").replace("\n", "\r").split("\r")
            if ln.strip()]


def _raw_from_layer(layer: dict) -> str:
    text = layer.get("text")
    if isinstance(text, dict):
        text = text.get("text") or ""
    return text or ""


def _to_float(value):
    if value is None:
        return None
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")


def _parse_amount(text) -> float | None:
    if text is None:
        return None
    m = _NUMBER_RE.search(str(text))
    return _to_float(m.group(0)) if m else None


def _readonly_rows(conn, sql: str, params=()):
    try:
        cur = conn.execute(sql, params)
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in cur.fetchall()]


def _catalog_snapshot(db_path: str, brand_id: int, variant_id: int,
                      template_ids: list | None):
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        products = _readonly_rows(
            conn,
            "SELECT id, menu_type, section, canonical_name, display_name, "
            "is_active FROM products WHERE brand_id=? ORDER BY id", (brand_id,))
        prices = _readonly_rows(
            conn,
            "SELECT product_id, price_label, current_price, final_price "
            "FROM product_prices WHERE variant_id=? ORDER BY product_id, price_label",
            (variant_id,))
        templates = _readonly_rows(
            conn,
            "SELECT id, name, menu_type FROM templates WHERE brand_id=? ORDER BY id",
            (brand_id,))
        if template_ids:
            wanted = set(template_ids)
            templates = [t for t in templates if t["id"] in wanted]
        ids = [t["id"] for t in templates]
        slots = []
        if ids:
            marks = ",".join("?" for _ in ids)
            slots = _readonly_rows(
                conn,
                f"SELECT * FROM blueprint_slots WHERE template_id IN ({marks}) "
                "ORDER BY template_id, id", tuple(ids))
    finally:
        conn.close()
    return products, prices, templates, slots


def _catalog_prices(prices: list) -> dict:
    out = {}
    for row in prices:
        pid = row.get("product_id")
        val = _to_float(row.get("final_price"))
        if val is None:
            val = _to_float(row.get("current_price"))
        if pid not in out and val is not None:
            out[pid] = val
    return out


def _catalog_prices_by_label(prices: list) -> dict:
    """Mapa ``(product_id, price_label) -> precio`` para platillos con varios tamaños/precios."""
    out = {}
    for row in prices:
        pid = row.get("product_id")
        label = str(row.get("price_label") or "default")
        val = _to_float(row.get("final_price"))
        if val is None:
            val = _to_float(row.get("current_price"))
        if val is not None and (pid, label) not in out:
            out[(pid, label)] = val
    return out


class _CardUnits:
    """Líneas de carta indexadas por token para no comparar todo contra todo."""

    def __init__(self):
        self.units = []
        self._by_token = {}
        self._seen = set()
        self._similarity_cache = {}

    def add(self, template_id, template_name, page, layer_path, raw: str):
        if not raw:
            return
        for line in _split_lines(raw) or [raw]:
            key = (template_id, layer_path, line)
            if key in self._seen:
                continue
            self._seen.add(key)
            unit = {"template_id": template_id, "template_name": template_name,
                    "page": page, "layer_path": layer_path, "text": line,
                    "norm": _equiv(normalize_name(line))}
            idx = len(self.units)
            self.units.append(unit)
            for tok in core_tokens(unit["norm"]):
                if len(tok) >= 3:
                    self._by_token.setdefault(tok, set()).add(idx)

    def candidates(self, norm: str) -> list:
        picked = set()
        for tok in core_tokens(norm):
            picked.update(self._by_token.get(tok, ()))
        if not picked:
            picked = set(range(len(self.units)))
        return sorted(picked)

    def best(self, product_norm: str):
        best, best_unit = 0.0, None
        prod = _equiv(product_norm)
        for idx in self.candidates(product_norm):
            unit = self.units[idx]
            score = _cached_similarity(unit["norm"], prod, self._similarity_cache)
            if score > best:
                best, best_unit = score, unit
        if best_unit is None or best < PROBABLE_THRESHOLD:
            return None, 0.0
        return best_unit, round(best, 4)


def _page_key(value) -> str:
    """Clave de página tolerante a acentos/puntuación ("Pag 1" == "pag1")."""
    return normalize_name(str(value or "")).replace(" ", "")


def _line_span_at(raw: str, pos: int) -> tuple[int, str]:
    """(inicio, texto) de la línea que contiene ``pos`` dentro de ``raw``."""
    if not raw:
        return 0, ""
    offset = 0
    for line in raw.split("\r"):
        end = offset + len(line)
        if offset <= pos <= end:
            return offset, line
        offset = end + 1
    return offset, ""


def _gather_texts(inspect_by_template, compiled_root, templates, slots,
                  template_ids, extra_vocab=None, catalog_vocab=None):
    """Devuelve (unidades de carta, hallazgos de texto, contexto de asociación)."""
    units = _CardUnits()
    issues = []
    names = {t["id"]: t.get("name") or "" for t in templates}
    wanted = set(template_ids or [])
    layer_raws = {}
    page_sizes = {}

    def _remember_layer(tid, layer):
        idx = layer.get("index")
        if idx is None:
            return
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            return
        raw = _raw_text(layer)
        if raw:
            layer_raws[(tid, idx)] = raw
        width = _positive_float(layer.get("_page_width"))
        height = _positive_float(layer.get("_page_height"))
        if width and height:
            page_sizes.setdefault(
                (tid, _page_key(_page_name(layer))), (width, height))

    source = {}
    if inspect_by_template:
        for tid, inspect in inspect_by_template.items():
            if wanted and tid not in wanted:
                continue
            source[tid] = inspect
    elif compiled_root and os.path.isdir(compiled_root):
        for entry in sorted(os.listdir(compiled_root)):
            manifest_path = os.path.join(compiled_root, entry, "manifest.json")
            if not os.path.isfile(manifest_path):
                continue
            try:
                with open(manifest_path, encoding="utf-8") as fh:
                    manifest = json.load(fh)
            except (OSError, ValueError):
                continue
            tid = (manifest.get("template") or {}).get("id")
            if wanted and tid not in wanted:
                continue
            source[tid] = manifest

    for tid, data in source.items():
        if not isinstance(data, dict):
            continue
        name = names.get(tid) or (data.get("template") or {}).get("name") or ""
        if "layers" in data:
            layers = data.get("layers") or []
            issues.extend(audit_template_texts(
                data, tid, name, extra_vocab=extra_vocab,
                catalog_vocab=catalog_vocab))
            width = _positive_float(data.get("width"))
            height = _positive_float(data.get("height"))
            if width and height:
                for layer in layers:
                    page_sizes.setdefault(
                        (tid, _page_key(_page_name(layer))), (width, height))
        else:
            layers = []
            for page in data.get("pages") or []:
                width = _positive_float(page.get("width"))
                height = _positive_float(page.get("height"))
                if width and height:
                    page_sizes[(tid, _page_key(page.get("name")))] = (width, height)
                    page_sizes[(tid, _page_key(page.get("slug")))] = (width, height)
                key = "layers" if page.get("layers") is not None else "price_layers"
                for layer in page.get(key) or []:
                    adapted = dict(layer)
                    adapted.setdefault("page", page.get("name") or "")
                    adapted.setdefault("_page_slug", page.get("slug"))
                    adapted.setdefault("_page_width", page.get("width"))
                    adapted.setdefault("_page_height", page.get("height"))
                    layers.append(adapted)
            issues.extend(audit_template_texts(
                {"layers": layers, "groups": []}, tid, name,
                extra_vocab=extra_vocab, catalog_vocab=catalog_vocab))
        for layer in layers:
            _remember_layer(tid, layer)
            if not is_layer_active_in_page(layer, data.get("groups")):
                continue
            raw = _raw_from_layer(layer)
            units.add(tid, name, _page_name(layer), layer.get("path") or "", raw)

    for slot in slots:
        tid = slot.get("template_id")
        if wanted and tid not in wanted:
            continue
        if not slot.get("layer_visible", 1):
            continue
        raw = (slot.get("matched_dish_text") or slot.get("layer_name")
               or slot.get("expected_line_context") or "")
        units.add(tid, names.get(tid, ""), slot.get("page_name") or "",
                  slot.get("layer_path") or "", raw)
    return units, issues, {"layer_raws": layer_raws, "page_sizes": page_sizes}


def _slot_product(slot: dict, product_names: dict) -> tuple[int | None, str]:
    """(product_id, nombre del platillo) de un slot, con respaldo al texto de carta."""
    pid = slot.get("product_id")
    try:
        pid = int(pid) if pid is not None else None
    except (TypeError, ValueError):
        pid = None
    dish = product_names.get(pid, "") if pid is not None else ""
    if not dish:
        dish = str(slot.get("matched_dish_text") or "").strip()
    return pid, dish


def _slot_rank_key(slot: dict) -> tuple:
    try:
        layer_index = int(slot.get("layer_index") or 0)
    except (TypeError, ValueError):
        layer_index = 0
    try:
        slot_id = int(slot.get("id") or 0)
    except (TypeError, ValueError):
        slot_id = 0
    return (layer_index, slot_id, str(slot.get("layer_path") or ""))


def _dish_anchor_pos(line_raw: str, dish: str) -> float | None:
    """Posición aproximada del platillo dentro de la línea (tolera typos)."""
    line = strip_accents(str(line_raw or "")).lower()
    for token in core_tokens(normalize_name(dish)):
        if len(token) < 3:
            continue
        pos = line.find(token)
        if pos >= 0:
            return pos + len(token) / 2.0
    return None


def _line_score(slot: dict, find_line: str, same_layer: bool,
                start: int, line_start: int, line_end: int,
                line_raw: str = "", rel_pos: int = 0) -> float:
    """Puntúa qué tan bien la línea del hallazgo casa con la del slot."""
    line = _equiv(normalize_name(slot.get("expected_line_context") or ""))
    dish = _equiv(normalize_name(slot.get("matched_dish_text") or ""))
    score = 0.0
    if find_line:
        if line and line == find_line:
            score += 100.0
        elif line and find_line in line:
            score += 100.0
        elif line and line in find_line:
            # Línea compartida por varios platillos: evidencia débil; decide
            # la cercanía de la subcadena del platillo (abajo).
            score += 60.0
        elif line:
            score += 60.0 * _similarity_equiv(find_line, line)
        if dish and (dish in find_line or find_line in dish):
            score += 20.0
        anchor = _dish_anchor_pos(line_raw, slot.get("matched_dish_text") or "")
        if anchor is not None and line_raw:
            span = max(1.0, float(len(line_raw)))
            score += 200.0 * max(0.0, 1.0 - abs(anchor - rel_pos) / span)
    if same_layer:
        try:
            token_start = int(slot.get("token_start"))
        except (TypeError, ValueError):
            token_start = None
        if token_start is not None:
            if find_line and line_start <= token_start <= line_end:
                score += 200.0
            else:
                score -= min(80.0, abs(token_start - int(start or 0)) / 20.0)
    return score


def _pick_direct_slot(candidates: list, issue: dict, raw: str) -> dict | None:
    """Elige el platillo exacto cuando la capa tiene varios slots (multilínea)."""
    start = int(issue.get("start") or 0)
    line_start, line_text = _line_span_at(raw, start)
    find_line = _equiv(normalize_name(line_text)) if line_text else ""
    issue_path = str(issue.get("layer_path") or "")
    best, best_rank = None, None
    for slot in candidates:
        same_layer = bool(issue_path) and str(slot.get("layer_path") or "") == issue_path
        score = _line_score(slot, find_line, same_layer, start,
                            line_start, line_start + len(line_text),
                            line_text, start - line_start)
        rank = (-score, _slot_rank_key(slot))
        if best_rank is None or rank < best_rank:
            best, best_rank = slot, rank
    return best


def _pick_vertical_slot(candidates: list, issue: dict,
                        page_size: tuple[float, float] | None) -> dict | None:
    """Respaldo geométrico: slot más cercano en la misma columna."""
    box = issue.get("box") or {}
    try:
        x0, y0 = float(box["x"]), float(box["y"])
        x1, y1 = x0 + float(box["w"]), y0 + float(box["h"])
    except (KeyError, TypeError, ValueError):
        return None
    if not page_size:
        return None
    page_w, page_h = page_size
    if page_w <= 0 or page_h <= 0:
        return None
    best, best_rank = None, None
    for slot in candidates:
        bbox = slot.get("bbox_json") or {}
        if isinstance(bbox, str):
            try:
                bbox = json.loads(bbox)
            except ValueError:
                bbox = {}
        if not isinstance(bbox, dict):
            continue
        layer_bbox = bbox.get("layer_bbox")
        if not isinstance(layer_bbox, dict):
            layer_bbox = bbox
        try:
            left, top = float(layer_bbox["left"]), float(layer_bbox["top"])
            right, bottom = float(layer_bbox["right"]), float(layer_bbox["bottom"])
        except (KeyError, TypeError, ValueError):
            continue
        sx0, sy0 = left / page_w, top / page_h
        sx1, sy1 = right / page_w, bottom / page_h
        sw, sh = sx1 - sx0, sy1 - sy0
        if sw <= 0 or sh <= 0:
            continue
        overlap = min(x1, sx1) - max(x0, sx0)
        if overlap <= 0 or overlap < 0.25 * min(x1 - x0, sw):
            continue
        gap = max(0.0, sy0 - y1, y0 - sy1)
        if gap > 0.05:
            continue
        rank = (round(gap, 6), round(abs((x0 + x1) - (sx0 + sx1)) / 2.0, 6),
                _slot_rank_key(slot))
        if best_rank is None or rank < best_rank:
            best, best_rank = slot, rank
    return best


def _attach_dish_context(issues: list, slots: list, product_names: dict,
                         context: dict | None) -> None:
    """Añade product_id/dish_name a cada hallazgo de texto (in place)."""
    context = context or {}
    layer_raws = context.get("layer_raws") or {}
    page_sizes = context.get("page_sizes") or {}
    by_template = {}
    for slot in slots or []:
        by_template.setdefault(slot.get("template_id"), []).append(slot)

    for issue in issues or []:
        issue["product_id"] = None
        issue["dish_name"] = ""
        candidates = by_template.get(issue.get("template_id"))
        if not candidates:
            continue
        path = str(issue.get("layer_path") or "")
        try:
            layer_index = int(issue.get("layer_index"))
        except (TypeError, ValueError):
            layer_index = None
        direct = []
        if path:
            direct = [s for s in candidates
                      if str(s.get("dish_layer_path") or "") == path]
            if not direct:
                direct = [s for s in candidates
                          if str(s.get("layer_path") or "") == path]
        if not direct and layer_index is not None:
            direct = [s for s in candidates
                      if s.get("layer_index") == layer_index]
        slot = None
        if direct:
            raw = layer_raws.get((issue.get("template_id"), layer_index), "")
            slot = _pick_direct_slot(direct, issue, raw)
        else:
            page = _page_key(issue.get("page"))
            same_page = [s for s in candidates
                         if _page_key(s.get("page_name")) == page]
            if same_page:
                slot = _pick_vertical_slot(
                    same_page, issue,
                    page_sizes.get((issue.get("template_id"), page)))
        if slot is None:
            continue
        issue["product_id"], issue["dish_name"] = _slot_product(slot, product_names)


def audit_catalog_vs_cards(db_path: str, brand_id: int, variant_id: int,
                           template_ids: list | None = None,
                           compiled_root: str | None = None,
                           inspect_by_template: dict | None = None) -> dict:
    """Cruza catálogo vs cartas de TODAS las plantillas de la marca."""
    products, prices, templates, slots = _catalog_snapshot(
        db_path, brand_id, variant_id, template_ids)
    catalog_price = _catalog_prices(prices)
    catalog_price_by_label = _catalog_prices_by_label(prices)
    template_names = {t["id"]: t.get("name") or "" for t in templates}
    try:
        dictionary_entries = list_brand_dictionary(db_path, brand_id)
    except Exception:
        dictionary_entries = []
    dictionary_words = [d["word"] for d in dictionary_entries if d.get("word")]
    # El catalogo va como catalog_vocab (spellcheck lo usa solo para sugerir,
    # no para aceptar palabras): un typo ya presente en el Excel no se esconde.
    # Como extra_vocab solo va el diccionario de marca, aceptado a proposito.
    catalog_vocab = [
        p.get("display_name") or p.get("canonical_name") or ""
        for p in products if p.get("is_active", 1)]
    catalog_vocab = [name for name in catalog_vocab if name] or None
    units, text_issues, audit_context = _gather_texts(
        inspect_by_template, compiled_root, templates, slots, template_ids,
        extra_vocab=dictionary_words, catalog_vocab=catalog_vocab)

    active = [p for p in products if p.get("is_active", 1)]
    product_names = {
        p["id"]: p.get("display_name") or p.get("canonical_name") or ""
        for p in active}
    _attach_dish_context(text_issues, slots, product_names, audit_context)
    product_norms = {
        p["id"]: normalize_name(product_names[p["id"]]) for p in active}
    product_equiv = {pid: _equiv(norm) for pid, norm in product_norms.items()}
    bound_ids = {s.get("product_id") for s in slots
                 if s.get("product_id") is not None and s.get("layer_visible", 1)}

    missing = []
    for p in active:
        pid = p["id"]
        if pid in bound_ids:
            continue
        unit, score = units.best(product_norms[pid])
        entry = {
            "product_id": pid,
            "name": product_names[pid],
            "menu": p.get("menu_type") or "",
            "section": p.get("section") or "",
            "price": catalog_price.get(pid),
            "status": "probable_match" if unit else "missing",
            "suggested_template": unit["template_name"] if unit else None,
            "suggested_page": unit["page"] if unit else None,
            "suggested_text": unit["text"] if unit else None,
            "template_name": unit["template_name"] if unit else "",
            "page": unit["page"] if unit else "",
            "score": score if unit else 0.0,
        }
        missing.append(entry)

    extra, price_risks = [], []
    for slot in slots:
        if not slot.get("layer_visible", 1):
            continue
        tid = slot.get("template_id")
        tname = template_names.get(tid, "")
        if not slot.get("product_id"):
            raw = (slot.get("matched_dish_text") or slot.get("layer_name")
                   or slot.get("expected_line_context") or "")
            best_pid, best_score = None, 0.0
            raw_norm = _equiv(normalize_name(raw)) if raw and product_equiv else ""
            for pid, prod_norm in product_equiv.items():
                score = _cached_similarity(raw_norm, prod_norm, units._similarity_cache)
                if score > best_score:
                    best_pid, best_score = pid, score
            probable = best_pid is not None and best_score >= PROBABLE_THRESHOLD
            extra.append({
                "slot_id": slot.get("id"),
                "template_id": tid,
                "template_name": tname,
                "page": slot.get("page_name") or "",
                "layer_path": slot.get("layer_path") or "",
                "raw_text": raw,
                "card_price": _parse_amount(slot.get("original_amount")
                                            or slot.get("original_token")),
                "status": "probable_match" if probable else "only_in_card",
                "suggested_product": None,
                "suggested_product_id": best_pid if probable else None,
                "score": round(best_score, 4) if probable else 0.0,
            })
            if probable:
                extra[-1]["suggested_product"] = product_names[best_pid]
            continue

        pid = slot.get("product_id")
        confidence = _to_float(slot.get("confidence")) or 0.0
        needs_review = bool(slot.get("needs_review"))
        card_price = _parse_amount(slot.get("original_amount")
                                   or slot.get("original_token"))
        slot_label = str(slot.get("price_label") or "default")
        cat_price = catalog_price_by_label.get((pid, slot_label))
        if cat_price is None:
            cat_price = catalog_price.get(pid)
        reasons = []
        dish_text = str(slot.get("matched_dish_text") or "").strip()
        product_name = product_names.get(pid) or ""
        wrong_binding = False
        _dish_low = dish_text.casefold()
        _is_generic_or_size = (
            bool(re.match(r"^platillo(?:\s+\w+)?$", _dish_low))
            or (slot_label != "default" and slot_label.casefold() in _dish_low)
            or _dish_low in {"vaso", "jarra", "copa", "botella", "chico", "mediano",
                             "grande", "individual", "paquete", "combo", "ind", "paq"}
        )
        if dish_text and product_name and not _is_generic_or_size:
            score = _similarity(dish_text, normalize_name(product_name))
            if score < _WRONG_BINDING_MAX and bilingual_similarity(
                    dish_text, product_name) < _BILINGUAL_BINDING_MIN:
                wrong_binding = True
                reasons.append(
                    f'Posible enlace a platillo distinto: la carta dice '
                    f'"{dish_text}" y el catálogo "{product_name}"')
        status = str(slot.get("status") or "")
        if status == "unmatched":
            reasons.append(f"confianza {confidence:.2f} (precio sin emparejar)")
        elif 0.0 < confidence < _CONFIDENCE_MIN:
            reasons.append(f"confianza {confidence:.2f} < {_CONFIDENCE_MIN:.2f}")
        if needs_review:
            reasons.append("marcado needs_review")
        if card_price is not None and cat_price and cat_price > 0:
            diff = abs(card_price - cat_price) / cat_price
            if diff > _PRICE_DIFF_MAX:
                reasons.append(
                    f"precio carta {card_price:g} vs catálogo {cat_price:g} "
                    f"({diff * 100:.0f}% de diferencia)")
        if reasons:
            risk = {
                "slot_id": slot.get("id"),
                "template_id": tid,
                "template_name": tname,
                "page": slot.get("page_name") or "",
                "product_id": pid,
                "product_name": product_names.get(pid, ""),
                "card_price": card_price,
                "catalog_price": cat_price,
                "confidence": round(confidence, 4),
                "reason": "; ".join(reasons),
            }
            if wrong_binding:
                risk["kind"] = "possible_wrong_binding"
            price_risks.append(risk)

    text_issues.sort(key=lambda t: (
        t.get("template_id") or 0, t.get("layer_index") or 0, t["start"], t["kind"]))
    returned_extra = [e for e in extra if e["status"] == "probable_match"] + \
        [e for e in extra if e["status"] != "probable_match"]
    counts = {
        "missing_in_cards": sum(1 for m in missing if m["status"] == "missing"),
        "probable_matches": sum(
            1 for m in missing if m["status"] == "probable_match"),
        "extra_in_cards": sum(1 for e in extra if e["status"] == "only_in_card"),
        "price_risks": len(price_risks),
        "text_issues": len(text_issues),
        "auto_fixable_text": sum(1 for t in text_issues if t["auto_fixable"]),
    }
    return {
        "ok": True,
        "counts": counts,
        "missing_in_cards": missing,
        "extra_in_cards": returned_extra,
        "price_risks": price_risks,
        "text_issues": text_issues,
        "dictionary_words": dictionary_words,
    }


# --------------------------------------------------------------------------- #
# Inyectar arreglos de texto en un plan de edición                              #
# --------------------------------------------------------------------------- #
def _apply_reps(text: str, reps: list) -> str | None:
    out = text
    for rep in sorted(reps, key=lambda r: r["start"], reverse=True):
        s, e = rep["start"], rep["end"]
        if not (0 <= s <= e <= len(text)) or out[s:e] != rep["old"]:
            return None
        out = out[:s] + rep["new"] + out[e:]
    return out


def _find_layer(inspect_result: dict, layer_index, layer_path):
    layers = inspect_result.get("layers") or []
    if layer_index is not None:
        for layer in layers:
            if layer.get("index") == layer_index:
                return layer
    if layer_path:
        for layer in layers:
            if layer.get("path") == layer_path:
                return layer
    return None


def _overlaps(a_start: int, a_end: int, reps: list) -> bool:
    return any(not (a_end <= r["start"] or a_start >= r["end"]) for r in reps)


def merge_text_fixes_into_plan(plan: dict, inspect_result: dict,
                               text_fixes: list | None) -> dict:
    """Copia del plan con los arreglos de texto ya aplicados y validados."""
    merged = copy.deepcopy(plan or {})
    ready = merged.get("ready_updates") or []
    groups = (inspect_result or {}).get("groups")
    by_index = {entry.get("layer_index"): entry for entry in ready}
    by_path = {entry.get("layer_path"): entry for entry in ready
               if entry.get("layer_path")}
    applied, skipped = 0, []

    for fix in text_fixes or []:
        fix = fix or {}
        layer = _find_layer(inspect_result or {}, fix.get("layer_index"),
                            fix.get("layer_path"))
        if layer is None:
            skipped.append({"id": fix.get("id"), "kind": fix.get("kind"),
                            "reason": "layer_not_found"})
            continue
        if not is_layer_active_in_page(layer, groups):
            skipped.append({"id": fix.get("id"), "kind": fix.get("kind"),
                            "reason": "hidden_layer"})
            continue
        start, end = fix.get("start"), fix.get("end")
        old = fix.get("old")
        if not isinstance(start, int) or not isinstance(end, int) or old is None:
            skipped.append({"id": fix.get("id"), "kind": fix.get("kind"),
                            "reason": "invalid_fix"})
            continue
        raw = _raw_text(layer)
        if not (0 <= start < end <= len(raw)) or raw[start:end] != old:
            skipped.append({"id": fix.get("id"), "kind": fix.get("kind"),
                            "reason": "stale_text"})
            continue

        entry = by_index.get(layer.get("index")) or by_path.get(layer.get("path")
                                                              or "")
        rep = {"start": start, "end": end, "old": old, "new": fix.get("new", "")}
        if fix.get("id"):
            rep["text_fix_id"] = fix["id"]
        if fix.get("kind"):
            rep["kind"] = fix["kind"]

        if entry is None:
            new_text = _apply_reps(raw, [rep])
            if new_text is None:
                skipped.append({"id": fix.get("id"), "kind": fix.get("kind"),
                                "reason": "stale_text"})
                continue
            entry = {"layer_index": layer.get("index"),
                     "layer_path": layer.get("path") or "",
                     "layer_name": layer.get("name") or "",
                     "match_text": raw, "new_text": new_text,
                     "replacements": [rep], "slot_ids": [],
                     "is_text_fix": True}
            ready.append(entry)
            by_index[entry["layer_index"]] = entry
            by_path[entry["layer_path"]] = entry
            applied += 1
            continue

        reps = list(entry.get("replacements") or [])
        if _overlaps(start, end, reps):
            skipped.append({"id": fix.get("id"), "kind": fix.get("kind"),
                            "reason": "overlap"})
            continue
        candidate = sorted(reps + [rep], key=lambda r: r["start"])
        new_text = _apply_reps(entry.get("match_text") or "", candidate)
        if new_text is None:
            skipped.append({"id": fix.get("id"), "kind": fix.get("kind"),
                            "reason": "stale_text"})
            continue
        entry["replacements"] = candidate
        entry["new_text"] = new_text
        applied += 1

    merged["ready_updates"] = ready
    merged["text_fixes_applied"] = applied
    merged["text_fixes_skipped"] = skipped
    return merged
