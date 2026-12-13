"""Emparejamiento geometrico linea por linea + vinculacion al catalogo SQLite.

100% determinista (0% IA):
  * Etapa A: modo inline (precio en el mismo renglon que el platillo) y modo
    columna paralela (baseline Y por renglón, titulos en negrita vs
    descripciones, alineacion monotona/bipartita que nunca cruza lineas).
  * Etapa B: similitud de nombres normalizados (acentos/gramajes/puntuacion,
    typos por token fuzzy + SequenceMatcher), encabezado de seccion
    singularizado (``ENSALADAS`` + ``Del chef`` -> ``ensalada del chef``),
    porcion y precio actual (``current_price``/``final_price`` o ±15%).

Modelo de baseline Y: ``y(linea_i) = ty + escala_y * suma(leading_k)`` donde
``leading_k`` es el leading resuelto del run al inicio de la linea k
(``auto_leading`` -> 1.2 * font_size; si no, el leading almacenado).  La
alineacion final es monotona por orden vertical con tolerancia amplia, de
modo que pequenas desviaciones del modelo nunca crucen ni salten platillos.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import unicodedata
from difflib import SequenceMatcher

from .tokens import extract_price_tokens, is_pure_price_column, split_lines

LEGACY_SEGMENTS = {"viejo", "antiguos", "antiguo", "backup", "old", "copia vieja"}
_NEW_MARKERS = {"nuevo", "nuevos", "nuevos1", "nuevo1", "nueva", "nuevas", "correcto"}
_GENERIC_GROUP_RE = re.compile(r"^(grupo|group|capa|layer)\s*\d*$", re.IGNORECASE)
_PAGE_RE = re.compile(r"^(?:pag|page|p[áa]gina)\s*(\d+)", re.IGNORECASE)
_PAGE_ALIASES = {
    "in side": "In-Side", "inside": "In-Side",
    "out side": "Out-Side", "outside": "Out-Side",
    "front side": "Front Side", "frontside": "Front Side",
    "back side": "Back Side", "backside": "Back Side",
    "front": "Front", "back": "Back",
    "portada": "Portada", "contraportada": "Contraportada",
}

_CONNECTORS = {"de", "del", "la", "las", "los", "el", "a", "al", "en", "con",
               "y", "o", "u", "e", "para", "por", "su", "tu", "un", "una"}
# Conectores que dejan un titulo a medias al final de la linea ("HIGO Y").
_HANGING_CONNECTORS = ("a la", "del", "de", "con", "en", "al", "y", "o", "a")
_MODIFIERS = {"regular", "light", "normal", "natural", "naturales", "poblano",
              "poblana", "poblanos", "poblanas"}
_NUM_WORDS = {"uno": "1", "una": "1", "dos": "2", "tres": "3", "cuatro": "4",
              "cinco": "5", "seis": "6", "siete": "7", "ocho": "8", "nueve": "9",
              "diez": "10", "once": "11", "doce": "12"}
_GRAMAJE_RE = re.compile(r"\([^)]*\)")
_PUNCT_RE = re.compile(r"[^a-z0-9 ]+")

# Errores de dedo / variantes ortograficas seguras (cero falsos positivos).
# Se aplican dentro de name_similarity, no en normalize_name: esta ultima
# conserva la forma cruda porque alimenta reportes y offsets del blueprint.
_TYPO_TOKENS = {
    "enchildas": "enchiladas",
    "lasagana": "lasagna",
    "sandwitch": "sandwich",
    "peroleros": "petroleros",
    "espaguetti": "espagueti",
    "macciato": "macchiato",
    "capuccino": "capuchino",
    "cappuccino": "capuchino",
}
_TYPO_PHRASES = (("cordon blue", "cordon bleu"),)

# Nucleo demasiado generico para ser el nombre distintivo de un platillo.
_GENERIC_CORE = {
    "grande", "grandes", "chico", "chica", "chicos", "chicas",
    "pequeno", "pequena", "normal", "natural", "naturales", "regular",
    "especial", "extra", "doble", "sencillo", "sencilla",
    "roja", "rojo", "rojas", "rojos", "verde", "verdes", "blanca",
    "blanco", "amarillo", "amarilla", "sol", "agua", "cafe", "te",
    "salsa", "salsas", "sopa", "sopas", "crema", "platillo", "plato",
    "porcion", "orden", "menu",
}

_NON_DISH_COMPACT_RE = re.compile(
    r"^(?:menu|specialmenu|foodmenu|mainmenu|takeawaymenu|"
    r"businessfor20years|proudlyfamilyowned|deliciousalldayeveryday|"
    r"fungrydiner|theramenroadie|freedelivery|freehomedelivery|open24hours|"
    r"contactus|minimumchargeoncreditcards.*|findaboutus|ordernow|"
    r"waitingforyou|qualityhomecookedfood|modcafe.*|est\d+|delivery|"
    r"italian|restaurant|italianrestaurant|hotburger)$",
    re.IGNORECASE,
)
_SECTION_TEXT_RE = re.compile(
    r"^(?:starters?|mains?|drinks?|appetizers?|salads?|main courses?|"
    r"side dishes?|seafood|pizza|pasta|sides|large group servings|"
    r"regular servings|lovely desserts|kids? meals?|cook on the grill|"
    r"soft drinks|kids specials|burgers?|chicken|combos our best deals|"
    r"bbq chicken|burgers combo set|desserts?|breads?|soups?|"
    r"special (?:burgers?|deserts?|desserts?|drinks?)|"
    # Espanol (normalizado sin acentos): secciones de restaurantes
    # mexicanos/cafeterias/hospitales. Incluye fragmentos de titulos
    # partidos en dos capas (``calientes``, ``fruta``, ``de la``, ``casa``).
    r"bebidas? calientes?|bebidas? fr[ií]as?|bebidas?|calientes?|fr[ií]as?|"
    r"caf[eé]|cafeter[ií]a|jugos?(?: de fruta)?|frutas?|licuados?|smoothies?|"
    r"frapp[eé]s?|brisas|desayunos?(?: para empezar)?|para empezar|"
    r"de la granja|saludables?|antojos?(?: de la sierra)?|de la casa|"
    r"sopas?|cremas?|caldos?|ensaladas?|entradas?|platos? fuertes?|"
    r"especialidades|especialidad|carnes?|aves|pescados?|mariscos|"
    r"tacos?|enchiladas?|chilaquiles|s[aá]ndwiches|s[aá]ndwich|tortas?|"
    r"hamburguesas?|pizzas?|pastas?|postres?|panader[ií]a|guarniciones?|"
    r"extras?|adicionales|infantil|ni[nñ]os?|paquetes?|combos?|"
    r"c[oó]cteles?|cervezas?|vinos?|destilados?|mezcal|tequila|"
    r"casa|sierra|granja|de la|del chef|chef)$",
    re.IGNORECASE,
)
# Palabras/frases que en una carta solo son encabezado de seccion (nunca
# nombre de platillo). Las demas palabras del vocabulario (``tacos``,
# ``cafe``...) tambien pueden ser platillo: para ser heading necesitan
# evidencia fuerte (ratio >= 1.18, grupo de titulo o tamano grande).
_PURE_SECTION_WORDS = frozenset({
    "bebida", "bebidas", "calientes", "caliente", "frias", "fria",
    "postre", "postres", "jugo", "jugos", "antojo", "antojos",
    "sopa", "sopas", "desayuno", "desayunos", "entrada", "entradas",
    "especialidad", "especialidades", "guarnicion", "guarniciones",
    "saludable", "saludables", "brisas", "extra", "extras",
    "adicional", "adicionales", "paquete", "paquetes", "combo", "combos",
    "fruta", "frutas", "casa", "sierra", "granja",
    "appetizers", "salads",
})
_PURE_SECTION_PHRASES = frozenset({
    "bebidas calientes", "bebida caliente", "bebidas frias", "bebida fria",
    "jugos de fruta", "jugo de fruta", "desayunos para empezar",
    "desayuno para empezar", "para empezar", "de la granja",
    "de la casa", "antojos de la sierra", "antojo de la sierra",
    "platos fuertes", "plato fuerte", "de la", "del chef",
})


def _is_pure_section_norm(norm: str) -> bool:
    return norm in _PURE_SECTION_WORDS or norm in _PURE_SECTION_PHRASES


_TITLE_GROUP_RE = re.compile(
    r"^(?:title|sub\s*title|title[\s-]*name|t[ií�]tulos?|subt[ií�]tulos?|"
    r"secci[oó�]n|encabezados?|categor[ií�]a)(?:\s*\d+)?$", re.IGNORECASE)
_NON_SECTION_GROUP_RE = re.compile(
    r"^(?:\d+|menu\s*\d+|contact(?:\s*\d+|\s*text)?|main text|text|texto|"
    r"logo|branding|front side|back side|in[\s-]*side|out[\s-]*side)$",
    re.IGNORECASE,
)


def _compact_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", strip_accents(str(text or "")).lower())


def is_non_dish_text(text: str) -> bool:
    """Texto de marca, contacto, promocion o relleno; nunca es un platillo."""
    clean = _clean_text(text)
    compact = _compact_text(clean)
    if not compact:
        return True
    if _NON_DISH_COMPACT_RE.fullmatch(compact):
        return True
    if re.search(r"https?://|www\.|[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
                 r"\b[a-z0-9-]+\.(?:com|net|org|site|info|biz)\b",
                 clean, re.IGNORECASE):
        return True
    if re.fullmatch(r"\+?\d[\d\s().-]{6,}\d", clean):
        return True
    return bool(re.match(r"^\d+\s+main\s+st\b|^\d+\s+.*\b(?:city|state)\b",
                         clean, re.IGNORECASE))


def is_placeholder_text(text: str) -> bool:
    return bool(re.fullmatch(r"(?:foodname|item\s*name)\d*", _compact_text(text),
                             re.IGNORECASE))


# Leyendas de carta que nunca son un platillo ("TODOS NUESTROS ... INCLUYEN ...").
_LEGEND_TEXT_RE = re.compile(
    r"^(?:todos?\s+(?:nuestros?|los?|las?)\b|todas?\s+(?:las?|nuestras?)\b|"
    r"incluyen?\b|todo\s+ingrediente\b|el\s+gramaje\b|precio\s+por\b|"
    r"acompanad[oa]s?\s+de\b)", re.IGNORECASE)


def is_legend_text(text: str) -> bool:
    return bool(_LEGEND_TEXT_RE.match(_clean_text(text)))


# Encabezados de seccion que no deben ganarle al platillo alineado de su fila.
_SECTION_LABEL_RE = re.compile(
    r"^(?:clasicos?\s+mvc|huevos\s+revueltos|omelettes?|our\s+grill|aves|cortes)"
    r"(?:\s*\([^)]*\))?$", re.IGNORECASE)


def is_section_label_text(text: str) -> bool:
    return bool(_SECTION_LABEL_RE.fullmatch(_clean_text(text)))


def _ends_with_hanging_connector(text: str) -> bool:
    """Titulo que continua en la linea siguiente ("HIGO Y", "ENSALADA A LA")."""
    tail = _clean_text(text).casefold().rstrip(".")
    return (any(tail == c or tail.endswith(" " + c) for c in _HANGING_CONNECTORS)
            or tail.endswith(("&", "/")))


def is_section_heading_text(text: str, path: str = "", *,
                            allow_group_match: bool = False) -> bool:
    """Seccion real por vocabulario, grupo Title o encabezado de grupo."""
    clean = _clean_text(text)
    if not clean or is_non_dish_text(clean):
        return False
    norm = normalize_name(clean)
    parts = [_clean_text(p) for p in str(path or "").split(" / ")]
    title_group = any(_TITLE_GROUP_RE.fullmatch(p) for p in parts[1:-1])
    if not title_group and any(_NON_SECTION_GROUP_RE.fullmatch(p) for p in parts[1:-1]):
        return False
    if _SECTION_TEXT_RE.fullmatch(norm) or title_group:
        return True
    compact = _compact_text(clean)
    return allow_group_match and any(
        compact == _compact_text(p) and not _GENERIC_GROUP_RE.fullmatch(p)
        for p in parts[1:-1])


def _clean_text(text: str) -> str:
    return " ".join(str(text or "").replace("\xa0", " ").split())


_HEADING_CONTINUATIONS = frozenset({
    "calientes", "caliente", "frias", "fria", "fruta", "frutas", "casa",
    "sierra", "granja", "para empezar", "del chef", "chef", "de fruta",
})
_HEADING_STARTERS = frozenset({
    "bebidas", "bebida", "jugos", "jugo", "antojos", "antojo", "desayunos",
    "desayuno", "de la", "de", "del", "para", "platos fuertes", "de la casa",
})


def _combined_heading_text(first: str, second: str) -> str | None:
    """Texto combinado si ``first+second`` es seccion conocida (con conector opcional)."""
    for cand in (f"{first} {second}", f"{first} de {second}",
                 f"{first} del {second}", f"{first} la {second}"):
        if _SECTION_TEXT_RE.fullmatch(normalize_name(cand)):
            return _clean_text(cand)
    return None


def _bbox_union(a: dict, b: dict) -> dict:
    return {"top": min(float(a.get("top", 0) or 0), float(b.get("top", 0) or 0)),
            "left": min(float(a.get("left", 0) or 0), float(b.get("left", 0) or 0)),
            "bottom": max(float(a.get("bottom", 0) or 0), float(b.get("bottom", 0) or 0)),
            "right": max(float(a.get("right", 0) or 0), float(b.get("right", 0) or 0))}


def _heading_fragments_merge(prev: dict, nxt: dict) -> str | None:
    """Texto combinado si dos fragmentos de heading son un solo titulo partido."""
    if prev.get("page") and nxt.get("page") and prev["page"] != nxt["page"]:
        return None
    pa, pb = prev.get("bbox") or {}, nxt.get("bbox") or {}
    try:
        pa_top, pa_bot = float(pa.get("top", 0) or 0), float(pa.get("bottom", 0) or 0)
        pb_top, pb_bot = float(pb.get("top", 0) or 0), float(pb.get("bottom", 0) or 0)
        pa_left, pa_right = float(pa.get("left", 0) or 0), float(pa.get("right", 0) or 0)
        pb_left, pb_right = float(pb.get("left", 0) or 0), float(pb.get("right", 0) or 0)
    except (TypeError, ValueError):
        return None
    ha, hb = max(1.0, pa_bot - pa_top), max(1.0, pb_bot - pb_top)
    wa, wb = max(1.0, pa_right - pa_left), max(1.0, pb_right - pb_left)
    sa = float(prev.get("size") or 0)
    sb = float(nxt.get("size") or 0)
    if sa > 0 and sb > 0 and abs(sa - sb) > max(3.0, 0.2 * max(sa, sb)):
        return None
    combined = _combined_heading_text(prev.get("text") or "", nxt.get("text") or "")
    min_h, min_w = min(ha, hb), min(wa, wb)
    # Vertical: ``bebidas`` + ``calientes``, ``DE LA`` + ``caSA`` ...
    vgap = pb_top - pa_bot
    overlap_x = max(0.0, min(pa_right, pb_right) - max(pa_left, pb_left))
    if (-0.25 * min_h <= vgap <= max(80.0, 0.6 * min_h)
            and overlap_x > 0.2 * min_w):
        if combined:
            return combined
        pnorm, nnorm = normalize_name(prev.get("text") or ""), normalize_name(nxt.get("text") or "")
        if pnorm in _HEADING_STARTERS and nnorm in _HEADING_CONTINUATIONS:
            return _clean_text(f"{prev.get('text') or ''} {nxt.get('text') or ''}")
        if _ends_with_hanging_connector(prev.get("text") or "") \
                or pnorm in ("de", "del", "de la", "la", "para"):
            return _clean_text(f"{prev.get('text') or ''} {nxt.get('text') or ''}")
        return None
    # Horizontal en la misma linea: ``Jugos`` ... ``fruta``.
    overlap_y = max(0.0, min(pa_bot, pb_bot) - max(pa_top, pb_top))
    hgap = pb_left - pa_right
    if combined and overlap_y > 0.5 * min_h and abs(pb_top - pa_top) <= 0.3 * min_h \
            and 0.0 <= hgap <= max(700.0, 1.5 * min_w):
        return combined
    return None


def _merge_heading_entries(entries: list) -> list:
    """Combina fragmentos de un titulo partido en 2+ capas en un solo heading.

    Cada entrada trae ``text``/``bbox`` y opcionalmente ``page``/``size``.
    Los duplicados solapados con el mismo texto se conservan una sola vez.
    """
    def _key(e: dict):
        bb = e.get("bbox") or {}
        try:
            return (str(e.get("page") or ""), float(bb.get("top", 0) or 0),
                    float(bb.get("left", 0) or 0))
        except (TypeError, ValueError):
            return (str(e.get("page") or ""), 0.0, 0.0)

    out: list[dict] = []
    for entry in sorted(entries, key=_key):
        item = dict(entry)
        infos = list(item.get("_infos") or [])
        if item.get("_info") is not None and item["_info"] not in infos:
            infos.append(item["_info"])
        item["_infos"] = infos
        if out:
            combined = _heading_fragments_merge(out[-1], item)
            if combined:
                prev = out[-1]
                prev["text"] = combined
                prev["bbox"] = _bbox_union(prev.get("bbox") or {}, item.get("bbox") or {})
                prev["_infos"] = list(prev.get("_infos") or []) + list(item.get("_infos") or [])
                continue
        out.append(item)
    # Duplicados solapados (misma capa copiada): conservar el primero.
    kept: list[dict] = []
    for item in out:
        bb = item.get("bbox") or {}
        dup = False
        for prev in kept:
            if prev.get("page") and item.get("page") and prev["page"] != item["page"]:
                continue
            if normalize_name(prev.get("text") or "") != normalize_name(item.get("text") or ""):
                continue
            pb = prev.get("bbox") or {}
            try:
                ox = max(0.0, min(float(bb.get("right", 0) or 0), float(pb.get("right", 0) or 0))
                          - max(float(bb.get("left", 0) or 0), float(pb.get("left", 0) or 0)))
                oy = max(0.0, min(float(bb.get("bottom", 0) or 0), float(pb.get("bottom", 0) or 0))
                          - max(float(bb.get("top", 0) or 0), float(pb.get("top", 0) or 0)))
                area = max(1.0, (float(bb.get("right", 0) or 0) - float(bb.get("left", 0) or 0))
                           * (float(bb.get("bottom", 0) or 0) - float(bb.get("top", 0) or 0)))
            except (TypeError, ValueError):
                continue
            if ox * oy > 0.5 * area:
                dup = True
                break
        if not dup:
            kept.append(item)
    return kept


def _merge_split_heading_infos(page: str, heading_layers: list) -> list:
    """Combina capas de heading partido (``bebidas``+``calientes``) en _build_page."""
    if len(heading_layers) < 2:
        return heading_layers
    entries = []
    for hv in heading_layers:
        layer = hv["layer"]
        sizes = [float(r.get("size") or 0) for r in (hv.get("recs") or [])
                 if r.get("text") and r["text"].strip()]
        entries.append({"text": " ".join(hv.get("headings") or []),
                        "bbox": layer.get("bbox") or {}, "page": page,
                        "size": max(sizes) if sizes else 0, "_info": hv})
    for merged in _merge_heading_entries(entries):
        for hv in merged.get("_infos") or []:
            hv["headings"] = [merged["text"]]
    return heading_layers


# --------------------------------------------------------------------------- #
# Normalizacion y similitud de nombres                                         #
# --------------------------------------------------------------------------- #
def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s)
                   if not unicodedata.combining(c))


def normalize_name(s: str) -> str:
    s = strip_accents(s or "").lower()
    s = _GRAMAJE_RE.sub(" ", s)
    s = _PUNCT_RE.sub(" ", s)
    toks = [_NUM_WORDS.get(t, t) for t in s.split()]
    if toks and toks[0] in ("el", "la", "los", "las"):
        toks = toks[1:]
    return " ".join(toks)


def core_tokens(norm: str) -> list:
    return [t for t in norm.split() if t and t not in _CONNECTORS]


def singularize(word: str) -> str:
    if len(word) > 3 and word.endswith("es") and word[-3] in "aeiou":
        return word[:-2]
    if len(word) > 3 and word.endswith("s"):
        return word[:-1]
    return word


def _fix_typos(norm: str) -> str:
    """Canonicaliza typos sobre un nombre ya normalizado (sin acentos/puntuacion)."""
    padded = f" {norm} "
    for old, new in _TYPO_PHRASES:
        padded = padded.replace(f" {old} ", f" {new} ")
    return " ".join(_TYPO_TOKENS.get(t, t) for t in padded.split())


def _distinctive_core(tokens: list) -> bool:
    """El nucleo compartido basta para identificar el platillo (no es generico)."""
    meaningful = [t for t in tokens if t and t not in _CONNECTORS]
    return any(len(t) >= 5 and t not in _GENERIC_CORE for t in meaningful)


def _token_fuzzy(ta: list, tb: list) -> float:
    if not ta and not tb:
        return 1.0
    if not ta or not tb:
        return 0.0
    pairs = []
    for i, a in enumerate(ta):
        for j, b in enumerate(tb):
            r = SequenceMatcher(None, a, b).ratio()
            if r >= 0.80:
                pairs.append((-r, i, j))
    pairs.sort()
    used_a, used_b, acc = set(), set(), 0.0
    for negr, i, j in pairs:
        if i in used_a or j in used_b:
            continue
        used_a.add(i)
        used_b.add(j)
        acc += -negr
    return acc / max(len(ta), len(tb))


def _subsequence(core_a: list, core_b: list) -> bool:
    """core_a aparece en core_b en el mismo orden (no necesariamente continuo)."""
    if not core_a or len(core_a) > len(core_b):
        return False
    it = iter(core_b)
    return all(any(x == y for y in it) for x in core_a)


def name_similarity(card_norm: str, cat_norm: str) -> float:
    if not card_norm or not cat_norm:
        return 0.0
    card_norm = _fix_typos(card_norm)
    cat_norm = _fix_typos(cat_norm)
    if card_norm == cat_norm:
        return 1.0
    seq = SequenceMatcher(None, card_norm, cat_norm).ratio()
    nospace = SequenceMatcher(None, card_norm.replace(" ", ""),
                              cat_norm.replace(" ", "")).ratio()
    ca, cb = core_tokens(card_norm), core_tokens(cat_norm)
    tok = _token_fuzzy(card_norm.split(), cat_norm.split())
    core = _token_fuzzy(ca, cb)
    best = max(seq, nospace, tok, core)
    if ca and cb:
        if set(cb) <= set(ca) and _subsequence(cb, ca):
            extra = [t for t in ca if t not in cb]
            if all(t in _MODIFIERS for t in extra) or (
                    extra and ca[:len(extra)] == extra and ca[len(extra):] == cb
                    and _distinctive_core(cb)):
                # Solo se descarta un prefijo de categoria COLANTE (p. ej.
                # ``desayuno veracruzano`` -> ``veracruzano``). Un calificativo
                # al final (``cappuccino saborizado``) no es un prefijo.
                best = max(best, 0.90)
        elif set(ca) <= set(cb) and _subsequence(ca, cb):
            best = max(best, 0.80 + 0.05 * (len(ca) / len(cb)))
    return best


def section_prefix_score(card_norm: str, cat_norm: str, section_norm: str) -> float:
    if not card_norm or not cat_norm or not section_norm:
        return 0.0
    card_norm = _fix_typos(card_norm)
    cat_norm = _fix_typos(cat_norm)
    section_norm = _fix_typos(section_norm)
    first, _, rest = section_norm.partition(" ")
    prefixes = {section_norm, " ".join(filter(None, (singularize(first), rest)))}
    return 1.0 if any(f"{prefix} {card_norm}" == cat_norm for prefix in prefixes) else 0.0


# --------------------------------------------------------------------------- #
# Catalogo                                                                     #
# --------------------------------------------------------------------------- #
def load_catalog(db_path: str, brand_code: str, variant_code: str) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    brand = conn.execute("SELECT id FROM brands WHERE code=?", (brand_code,)).fetchone()
    variant = conn.execute("SELECT id FROM variants WHERE brand_id=? AND code=?",
                           (brand["id"], variant_code)).fetchone()
    products = []
    for p in conn.execute("SELECT * FROM products WHERE brand_id=? ORDER BY id",
                          (brand["id"],)):
        prices = {}
        for r in conn.execute("SELECT * FROM product_prices WHERE product_id=? AND variant_id=?",
                              (p["id"], variant["id"])):
            prices[r["price_label"]] = (r["current_price"], r["final_price"])
        products.append({"id": p["id"], "menu_type": p["menu_type"],
                         "section": p["section"], "canonical_name": p["canonical_name"],
                         "display_name": p["display_name"], "portion": p["portion"],
                         "prices": prices,
                         "norm": normalize_name(p["canonical_name"]),
                         "core": core_tokens(normalize_name(p["canonical_name"]))})
    conn.close()
    return {"brand_id": brand["id"], "variant_id": variant["id"],
            "brand_code": brand_code, "variant_code": variant_code,
            "products": products}


def _norm_portion(s: str) -> str:
    s = strip_accents(s or "").lower()
    s = re.sub(r"[^a-z0-9.]", "", s)
    return s.replace("gr", "g").replace("pzas", "pz").replace("piezas", "pz").replace("ml", "ml")


def _card_portion(raw_title: str) -> str:
    m = re.findall(r"\(([^()]*)\)", raw_title)
    return _norm_portion(m[-1]) if m else ""


def _price_signal(amount: str, product: dict) -> tuple:
    """(boost, etiqueta, mismatch) contra current/final de la variante."""
    if amount is None:
        return 0.0, "sin precio", False
    try:
        val = float(str(amount).replace(",", ""))
    except (TypeError, ValueError, AttributeError):
        return 0.0, "sin precio", False
    best, label, refs = 0.0, "precio no coincide", []
    for pl, (cur, final) in product["prices"].items():
        for ref in (cur, final):
            if ref is None:
                continue
            ref = float(ref)
            refs.append(ref)
            if ref == val:
                if best < 0.10:
                    best, label = 0.10, f"precio exacto ({pl})"
            elif ref > 0 and abs(val - ref) / ref <= 0.15:
                if best < 0.03:
                    best, label = 0.03, f"precio ±15% ({pl})"
    mismatch = bool(refs) and all(
        ref <= 0 or abs(val - ref) / ref > 0.25 for ref in refs)
    if mismatch:
        label = "precio fuera de ±25%"
    return best, label, mismatch


def match_dish(dish_raw: str, headings: list, prev_title: str | None,
               amount: str, menu_type: str, catalog: dict,
               container: str | None = None, description: str = "",
               price_label: str = "default") -> dict:
    """Etapa B: devuelve product_id/confidence/status/candidatos (top-3)."""
    base = normalize_name(dish_raw)
    variants = [(base, None)]
    for h in headings:
        hn = normalize_name(re.sub(r"\d+", " ", h))
        if not hn or hn in ("nuevo", "nuevos", "nuevos1", "correcto"):
            continue
        first = hn.split()[0]
        rest = hn[len(first):].strip()
        variants.append((hn + " " + base, first))
        variants.append(((singularize(first) + " " + rest).strip() + " " + base,
                         singularize(first)))
    for ctx in (prev_title, container):
        if ctx:
            cn = normalize_name(ctx)
            if cn and cn != base:
                variants.append((cn + " " + base, cn.split()[0]))
    variants = [(v, hw) for v, hw in dict.fromkeys(variants) if v]
    portion = _card_portion(dish_raw)
    desc_norm = normalize_name(description)
    scored = []
    for prod in catalog["products"]:
        sim, best_plain = 0.0, 0.0
        for v, hw in variants:
            if hw and len(prod["core"]) > 1 and \
                    SequenceMatcher(None, hw, prod["core"][0]).ratio() >= 0.80:
                rv = core_tokens(v)[1:]
                rp = prod["core"][1:]
                s = name_similarity(" ".join(rv), " ".join(rp)) if rv and rp else \
                    (1.0 if not rv and not rp else 0.0)
            else:
                s = name_similarity(v, prod["norm"])
                if hw is None:
                    best_plain = max(best_plain, s)
            sim = max(sim, s)
        if sim <= 0:
            continue
        if best_plain > 0 and set(prod["core"]) < set(core_tokens(base)):
            ca = core_tokens(base)
            if _subsequence(prod["core"], ca) and \
                    not all(t in _MODIFIERS for t in ca if t not in prod["core"]):
                sim = min(sim, best_plain * len(prod["core"]) / len(ca))
        pboost, plabel, mismatch = _price_signal(amount, prod)
        section_bonus = 0.0
        if prod["section"]:
            sec = normalize_name(prod["section"])
            joined = " ".join(normalize_name(re.sub(r"\d+", " ", h))
                              for h in headings if h)
            if sec and sec in joined:
                section_bonus = 0.05
        portion_bonus = 0.0
        if portion and prod["portion"]:
            pp = _norm_portion(prod["portion"])
            if pp == portion:
                portion_bonus = 0.05
            elif pp and (pp.startswith(portion) or portion.startswith(pp)):
                portion_bonus = 0.02
        desc_bonus = 0.05 if desc_norm and any(
            t in desc_norm.split() for t in prod["core"] if len(t) >= 4) else 0.0
        cross = 0.10 if prod["menu_type"] != menu_type else 0.0
        no_price = 0.08 if not prod["prices"] else 0.0
        raw = sim + section_bonus + pboost + portion_bonus + desc_bonus \
            - cross - no_price - (0.10 if mismatch else 0.0)
        conf = max(0.0, min(1.0, raw))
        scored.append({"product_id": prod["id"], "canonical_name": prod["canonical_name"],
                       "menu_type": prod["menu_type"], "section": prod["section"],
                       "confidence": round(conf, 4), "name_sim": round(sim, 4),
                       "price_signal": plabel, "_raw": raw,
                       "_cross": prod["menu_type"] != menu_type,
                       "price_label": price_label})
    scored.sort(key=lambda c: (-c["_raw"], c["menu_type"] != menu_type, c["product_id"]))
    top = scored[:3]
    if not top or top[0]["confidence"] < 0.50:
        status, pid = "unmatched", None
    elif top[0]["confidence"] >= 0.80 and (
            len(top) < 2 or top[0]["_raw"] - top[1]["_raw"] >= 0.04
            or (not top[0]["_cross"] and top[1]["_cross"])):
        status, pid = "auto_matched", top[0]["product_id"]
    else:
        status, pid = "needs_confirmation", None
    for c in top:
        c.pop("_raw", None)
        c.pop("_cross", None)
    return {"product_id": pid,
            "price_label": top[0]["price_label"] if pid else price_label,
            "confidence": top[0]["confidence"] if top else 0.0,
            "status": status, "candidates": top,
            "matched_name": top[0]["canonical_name"] if pid else None}


# --------------------------------------------------------------------------- #
# Geometria de capas                                                           #
# --------------------------------------------------------------------------- #
def page_of(path: str) -> str:
    first = (path or "").split(" / ")[0].strip()
    m = _PAGE_RE.match(first)
    if m:
        return f"Pag {int(m.group(1))}"
    key = re.sub(r"[\s\-_\u2013\u2014]+", " ", first.casefold()).strip()
    return _PAGE_ALIASES.get(key, "")


def is_legacy(path: str) -> bool:
    return any(seg.strip().lower() in LEGACY_SEGMENTS
               for seg in (path or "").split(" / "))


def parent_group(path: str) -> str:
    parts = [p.strip() for p in (path or "").split(" / ")]
    return " / ".join(parts[:-1])


def line_records(layer: dict) -> list:
    """Renglones con offsets, estilo dominante y baseline Y estimada.

    El flujo de Photoshop suma ``space_before`` de cada parrafo; los diseños
    reales lo usan (a veces negativo) para comprimir renglones vacios. Ignorarlo
    desplaza hasta 4 renglones el Y de las ultimas lineas y rompe el emparejado.
    """
    t = layer.get("text") or {}
    text = t.get("text") or ""
    engine = t.get("engine") or {}
    runs = engine.get("style_runs") or []
    tr = t.get("transform") or [1, 0, 0, 1, 0, 0]
    sy = tr[3] or 1.0
    ty = tr[5]
    space_before = {}
    for p in engine.get("paragraph_runs") or []:
        try:
            offset = int(p.get("start") or 0)
            sb = float(p.get("space_before") or 0.0)
        except (TypeError, ValueError):
            continue
        if sb:
            space_before[offset] = sb
    char_run = [None] * len(text)
    for r in runs:
        for p in range(r.get("start", 0), min(r.get("end", 0), len(text))):
            char_run[p] = r
    recs = []
    y = 0.0
    for k, (s, e) in enumerate(split_lines(text)):
        y += space_before.get(s, 0.0)
        seg = text[s:e]
        p = s
        while p < e and seg[p - s] in " \t":
            p += 1
        r = char_run[min(p, e - 1)] if e > s else (char_run[s] if s < len(text) else None)
        r = r or (runs[-1] if runs else {})
        size = r.get("font_size") or 50.0
        lead = r.get("leading")
        adv = (1.2 * size if r.get("auto_leading") else (lead or 1.2 * size))
        font = r.get("font_name") or ""
        shift = float(r.get("baseline_shift") or 0.0)
        baseline = ty + y * sy
        recs.append({"i": k, "s": s, "e": e, "text": seg, "y": baseline,
                     "font": font, "size": size,
                     "bold": ("bold" in font.lower()) or bool(r.get("faux_bold")),
                     "advance": adv * sy, "baseline_shift": shift,
                     # Photoshop mueve el glifo, no el renglon: el Y visual es el
                     # que decide si el precio cae dentro de la caja recortada.
                     "visual_y": baseline - shift * sy})
        y += adv
    return recs


def _visible_line_limit(layer: dict, recs: list) -> int | None:
    """Ultima linea visible de una caja de parrafo recortada por Photoshop.

    En las capas ``shape_type == 1`` el texto puede seguir en ``EngineData``
    mucho mas alla de la caja (``box_bounds``) y del raster (``bbox``): esas
    lineas no se ven en la carta y no deben crear slots fantasma. Devuelve
    ``None`` cuando la capa no tiene recorte conocido (se conserva todo).
    """
    eng = (layer.get("text") or {}).get("engine") or {}
    if eng.get("shape_type") != 1 or not eng.get("box_bounds") or not recs:
        return None
    bb = layer.get("bbox") or {}
    try:
        bottom = float(bb.get("bottom"))
    except (TypeError, ValueError):
        return None
    if bottom <= 0:
        return None
    limit = len(recs)
    box = eng.get("box_bounds")
    tr = (layer.get("text") or {}).get("transform") or [1, 0, 0, 1, 0, 0]
    sy = abs(float(tr[3] or 1.0)) or 1.0
    ty = float(tr[5] or 0.0)
    # box_bounds es [left, top, right, bottom] en coordenadas locales.
    height = (float(box[3]) - float(box[1])) if len(box) == 4 else 0.0
    for i, r in enumerate(recs):
        ry = float(r.get("visual_y", r.get("y", 0.0)))
        if ry > bottom:
            limit = i
            break
        if height > 0 and (ry - ty) / sy > height + 1.0:
            limit = i
            break
    return max(0, limit)


def _document_body_size(records: list) -> float:
    sizes = []
    for r in records:
        text = _clean_text(r.get("text"))
        font = str(r.get("font") or "")
        if not r.get("size") or not re.search(r"[a-zA-Z]", text):
            continue
        if extract_price_tokens(text) or is_non_dish_text(text):
            continue
        if len(text) > 64 or len(text.split()) >= 9 \
                or re.search(r"lorem ipsum|consectetur|adipiscing", text, re.IGNORECASE):
            continue
        if re.search(r"light|italic|oblique", font, re.IGNORECASE) and not r.get("bold"):
            continue
        sizes.append(float(r["size"]))
    sizes.sort()
    return sizes[len(sizes) // 2] if sizes else 0.0


def _price_boxes(layers: list) -> list:
    out = []
    for layer in layers:
        text = str((layer.get("text") or {}).get("text") or "")
        if extract_price_tokens(text) and layer.get("bbox"):
            out.append(layer["bbox"])
    return out


def _is_heading_layer(layer: dict, recs: list, body_size: float | None = None,
                      price_boxes: list | None = None) -> bool:
    nonempty = [r for r in recs if r["text"].strip()]
    if not nonempty or len(nonempty) > 2:
        return False
    text = _clean_text(" ".join(r["text"] for r in nonempty))
    if not re.search(r"[a-zA-Z]", text) or extract_price_tokens(text):
        return False
    if is_non_dish_text(text) or is_legend_text(text) or is_section_label_text(text):
        return True
    path = str(layer.get("path") or "")
    parts = [_clean_text(p) for p in path.split(" / ")]
    compact = _compact_text(text)
    group_header = any(compact == _compact_text(p) and not _GENERIC_GROUP_RE.fullmatch(p)
                       for p in parts[1:-1])
    title_group = any(_TITLE_GROUP_RE.fullmatch(p) for p in parts[1:-1])
    section_text = is_section_heading_text(text, path, allow_group_match=True)
    styled = any(r.get("bold") or re.search(
        r"italic|oblique|solid|black|heavy|semibold|extrabold",
        str(r.get("font") or ""), re.IGNORECASE) for r in nonempty)
    max_size = max(float(r.get("size") or 0) for r in nonempty)
    box = layer.get("bbox") or {}
    near_price = False
    paired_price_right = False
    close_price = False
    if price_boxes is not None:
        for pb in price_boxes:
            gap = max(float(pb.get("left", 0)) - float(box.get("right", 0)),
                      float(box.get("left", 0)) - float(pb.get("right", 0)), 0.0)
            if _overlap_y(box, pb) > 0 and gap <= 3000.0:
                near_price = True
                # Precio en la misma fila a la derecha del texto (título de platillo,
                # nunca encabezado de sección).
                right_gap = float(pb.get("left", 0)) - float(box.get("right", 0))
                if -40.0 <= right_gap <= 900.0:
                    paired_price_right = True
                    break
                continue
            # Vecindad inmediata: precio en el renglón contiguo (tarjeta
            # nombre arriba / precio abajo). Evita que un platillo cuyo
            # nombre coincide con su grupo (``Lechero``) sea heading.
            vgap = max(float(pb.get("top", 0)) - float(box.get("bottom", 0)),
                       float(box.get("top", 0)) - float(pb.get("bottom", 0)), 0.0)
            if vgap <= max(100.0, 1.2 * max_size) and gap <= 3000.0:
                close_price = True
    # Un platillo con su precio a la derecha en la misma fila nunca es
    # encabezado, aunque este en un grupo Titulo o su texto sea vocabulario
    # de seccion (``Cafe``, ``Tacos``...).
    if paired_price_right:
        return False
    if group_header and not near_price and not close_price:
        return True
    norm_text = normalize_name(text)
    vocab_section = bool(_SECTION_TEXT_RE.fullmatch(norm_text))
    # Frases de vocabulario (``special burger``, ``bebidas calientes``...)
    # tambien son secciones puras; las palabras sueltas que pueden ser
    # platillo (``tacos``, ``cafe``) no: necesitan ratio >= 1.18.
    pure_section = _is_pure_section_norm(norm_text) or (
        vocab_section and " " in norm_text)
    ratio = (max_size / body_size) if body_size else None
    # Titulo real cercano al cuerpo: Hospitales usa 43.7 pt frente a cuerpo
    # 62.5 (ratio ~0.70). Aplica a secciones puras (``bebidas calientes``,
    # ``sopas``...) y a cualquier texto dentro de un grupo de titulo.
    if (pure_section or title_group) and (
            max_size >= 40.0 or (ratio is not None and ratio >= 0.70)):
        return True
    if body_size:
        assert ratio is not None
        if section_text and ratio >= 1.18 and (
                vocab_section or title_group or not close_price):
            return True
        if styled and ratio >= 1.80 and len(text.split()) <= 8:
            return True
        if ratio >= 3.0 and len(text.split()) <= 2:
            return True
    return all(r["bold"] and r["size"] >= 80 for r in nonempty)


def _plain_titles(recs: list) -> list:
    """Nombres regulares de una tarjeta; excluye descripciones claras."""
    sizes = [float(r.get("size") or 0.0) for r in recs
             if r["text"].strip() and (r.get("size") or 0) > 0]
    max_size = max(sizes) if sizes else 0.0
    min_size = min(sizes) if sizes else 0.0
    has_size_hierarchy = bool(min_size > 0 and max_size >= min_size * 1.15)
    titles = []
    for r in recs:
        txt = r["text"].split("\t")[0].strip()
        font = str(r.get("font") or "").lower()
        if not txt or not re.search(r"[a-zA-Z]", txt) or is_non_dish_text(txt):
            continue
        if is_legend_text(txt) or is_section_label_text(txt):
            continue
        if re.search(r"light|italic|oblique", font) and "bold" not in font:
            continue
        if extract_price_tokens(txt) or normalize_name(txt) in ("precio", "precios"):
            continue
        if has_size_hierarchy and float(r.get("size") or 0.0) < max_size * 0.88:
            # Descripcion chica: nunca es titulo.
            continue
        if len(txt) > 64 or len(txt.split()) > 9 \
                or txt.rstrip().endswith((".", ";", ":")):
            continue
        if txt[0].islower() and (not has_size_hierarchy or titles):
            # Titulo en minusculas solo en tarjetas con descripcion (diseno NONNA);
            # un renglon suelto en minusculas suele ser una instruccion de la carta.
            continue
        if re.match(r"^(?:fried|grilled|served|topped|with|con|creamy|spicy|"
                    r"classic|layers|romaine|tomatoes|mixed greens|a classic|"
                    r"base de|salsa de|rellen|acompa|ba[nñ]ad|servid|preparad|"
                    r"hecho con|incluye)\b",
                    txt, re.IGNORECASE) and ("," in txt or len(txt.split()) >= 4):
            continue
        if titles and r["i"] == titles[-1]["last_i"] + 1 \
                and r["font"] == titles[-1]["font"] \
                and abs(r["size"] - titles[-1]["size"]) < 1.0 \
                and (titles[-1]["text"].endswith(("|", "/", "&"))
                     or _ends_with_hanging_connector(titles[-1]["text"])):
            titles[-1]["text"] += " " + txt
            titles[-1]["last_i"] = r["i"]
            titles[-1]["e"] = r["e"]
            continue
        titles.append({"i": r["i"], "last_i": r["i"], "s": r["s"], "e": r["e"],
                       "text": txt, "y": r["y"], "size": r["size"],
                       "font": r["font"], "regular": True})
    return titles


def _titles_of(recs: list) -> list:
    """Lineas titulo (negrita con texto), fusionando continuaciones.

    Un ``\\t`` dentro de la linea separa el titulo de texto decorativo.
    Cada titulo arrastra su descripcion (lineas siguientes no-titulo).
    """
    titles = []
    for r in recs:
        txt = r["text"].split("\t")[0].strip()
        if not txt or not r["bold"]:
            if titles and txt and not r["bold"] and len(titles[-1]["desc"]) < 2:
                titles[-1]["desc"].append(txt)
            continue
        if normalize_name(txt) in ("precio", "precios") or is_non_dish_text(txt):
            continue
        if is_legend_text(txt) or is_section_label_text(txt):
            continue
        if not re.search(r"[a-zA-Z]", txt):
            continue
        if titles and (txt[0] == "("
                       or (r["i"] == titles[-1]["last_i"] + 1
                           and _ends_with_hanging_connector(titles[-1]["text"]))):
            titles[-1]["text"] += " " + txt
            titles[-1]["e"] = r["e"]
            titles[-1]["last_i"] = r["i"]
            continue
        titles.append({"i": r["i"], "last_i": r["i"], "s": r["s"], "e": r["e"],
                       "text": txt, "y": r["y"], "size": r["size"], "desc": []})
    if not titles:
        titles = _bullet_titles(recs)
    if not titles:
        titles = _plain_titles(recs)
    return titles


def _bullet_titles(recs: list) -> list:
    """Listas de opciones sin negrita (MVP): cada linea ``-Item`` es un titulo.

    Solo aplica cuando NINGUNA linea es negrita y TODAS las lineas no vacias
    empiezan con ``-`` (p. ej. ``-Pollo (60 g)`` / ``- Frijol`` en Pag 04 de
    Desayunos MVP). Las cartas MVC usan titulos en negrita, nunca esta forma.
    """
    ne = [r for r in recs if r["text"].strip()]
    if not ne or any(r["bold"] for r in ne):
        return []
    if not all(r["text"].strip().startswith("-") for r in ne):
        return []
    titles = []
    for r in ne:
        txt = r["text"].strip().lstrip("-").strip()
        if txt and re.search(r"[a-zA-Z]", txt):
            titles.append({"i": r["i"], "s": r["s"], "e": r["e"], "text": txt,
                           "y": r["y"], "size": r["size"], "desc": [],
                           "bullet": True})
    return titles


def _mixed_layer_titles(recs: list, tokens: list) -> list:
    """Titulos dentro de una capa mixta con precios (patron MVP Comidas).

    El titulo es la linea de texto (sin precio) con el tamano de fuente
    dominante de la capa (p. ej. Carlingford 75 vs descripcion Montserrat 41);
    no se exige negrita. Fusiona lineas consecutivas del mismo fuente/tamano
    (``ARROZ CON`` + ``MOLE POBLANO``). Las lineas con token de precio y los
    gramajes sueltos ``(180 g)`` nunca son titulos.
    """
    if not tokens:
        return []
    price_lines = {t["line_index"] for t in tokens}
    cands = []
    for r in recs:
        txt = r["text"].strip()
        if not txt or r["i"] in price_lines:
            continue
        if not re.search(r"[a-zA-Z]", txt):
            continue
        if re.match(r"^\([^)]*\)$", txt):
            continue
        if is_legend_text(txt) or is_section_label_text(txt):
            continue
        cands.append(r)
    if not cands:
        return []
    max_size = max(r["size"] for r in cands)
    titles = []
    for r in cands:
        if r["size"] < 0.8 * max_size:
            continue
        txt = r["text"].split("\t")[0].strip()
        if titles and r["i"] == titles[-1]["last_i"] + 1 and \
                r["font"] == titles[-1]["font"] and \
                abs(r["size"] - titles[-1]["size"]) < 1.0:
            titles[-1]["text"] += " " + txt
            titles[-1]["last_i"] = r["i"]
            titles[-1]["e"] = r["e"]
        else:
            titles.append({"i": r["i"], "last_i": r["i"], "s": r["s"], "e": r["e"],
                           "text": txt, "y": r["y"], "size": r["size"],
                           "font": r["font"]})
    return titles


def _title_before(mtitles: list, line_index: int):
    """Titulo no vacio inmediatamente anterior al renglon del precio."""
    best = None
    for t in mtitles:
        if t["last_i"] < line_index:
            best = t
        else:
            break
    return best


def _after_price(recs: list, mtitles: list, li: int) -> tuple:
    """``(gramaje, descripcion)`` tras el precio, hasta el siguiente titulo o
    linea en blanco. Solo el gramaje entre parentesis puro (``(180 g)``) cuenta
    como porcion; ``3 Pz (210 g)`` y descripciones van al contexto.
    """
    stop = min((t["i"] for t in mtitles if t["i"] > li), default=len(recs))
    portion, desc = None, []
    for r in recs[li + 1:stop]:
        txt = r["text"].strip()
        if not txt:
            if portion is not None or desc:
                break
            continue
        if portion is None and re.match(r"^\([^)]*\)$", txt):
            portion = txt
            continue
        desc.append(txt)
    return portion, " ".join(desc)


def _strip_line_tokens(line: str, rec: dict, line_toks: list) -> str:
    dish = line
    for tt in sorted(line_toks, key=lambda x: -x["start"]):
        dish = dish[:tt["start"] - rec["s"]] + dish[tt["end"] - rec["s"]:]
    return dish


def _median_advance(recs: list) -> float:
    advs = sorted(r["advance"] for r in recs if r["advance"] > 1)
    return advs[len(advs) // 2] if advs else 75.0


def _align(prices: list, titles: list, cap: float) -> list:
    """Alineacion monotona (DP) precio->titulo; devuelve pares (pi, ti|None)."""
    np_, nt = len(prices), len(titles)
    if np_ == nt and np_ > 0:
        return list(zip(range(np_), range(nt)))
    INF = float("inf")
    dp = [[INF] * (nt + 1) for _ in range(np_ + 1)]
    bk = [[None] * (nt + 1) for _ in range(np_ + 1)]
    dp[0][0] = 0.0
    for i in range(np_ + 1):
        for j in range(nt + 1):
            cur = dp[i][j]
            if cur == INF:
                continue
            if i < np_ and j < nt:
                dy = abs(prices[i]["y"] - titles[j]["y"])
                if dy <= cap:
                    c = cur + dy + 0.001 * abs(i - j)
                    if c < dp[i + 1][j + 1]:
                        dp[i + 1][j + 1] = c
                        bk[i + 1][j + 1] = ("m", i, j)
            if i < np_ and cur + cap < dp[i + 1][j]:
                dp[i + 1][j] = cur + cap
                bk[i + 1][j] = ("p", i, j)
            if j < nt and cur + cap < dp[i][j + 1]:
                dp[i][j + 1] = cur + cap
                bk[i][j + 1] = ("t", i, j)
    i, j = np_, nt
    pairs = []
    while (i, j) != (0, 0):
        step = bk[i][j]
        if step is None:
            break
        kind, pi, tj = step
        if kind == "m":
            pairs.append((pi, tj))
        elif kind == "p":
            pairs.append((pi, None))
        i, j = pi, tj
    pairs.reverse()
    return pairs


# --------------------------------------------------------------------------- #
# Construccion del blueprint por archivo                                       #
# --------------------------------------------------------------------------- #
def _overlap_y(a: dict, b: dict) -> float:
    return max(0, min(a["bottom"], b["bottom"]) - max(a["top"], b["top"]))


def build_file_blueprint(file_entry: dict, catalog: dict, menu_type: str,
                         ignore_legacy: bool = True) -> dict:
    layers = file_entry.get("layers") or []
    warnings, legacy_skipped = [], []
    pages = {}
    for l in layers:
        if not l.get("text"):
            continue
        path = l.get("path") or l.get("name") or ""
        if ignore_legacy and is_legacy(path):
            legacy_skipped.append(path)
            continue
        pages.setdefault(page_of(path), []).append(l)

    slots, dup_pairs = [], []
    for page in sorted(pages, key=lambda p: (len(p), p)):
        slots.extend(_build_page(page, pages[page], catalog, menu_type,
                                 warnings, dup_pairs))

    _mark_hidden_versions(slots, dup_pairs, warnings)
    occ = {}
    for s in slots:
        key = s["layer_path"]
        h = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
        n = occ.get(key, 0)
        occ[key] = n + 1
        s["slot_key"] = f"{s['page_name']}::{h}::{n}"
    return {"slots": slots, "warnings": warnings,
            "legacy_skipped": legacy_skipped,
            "stats": _stats(slots)}


def _specific_parent(path: str) -> str:
    parent = parent_group(path)
    last = parent.rsplit(" / ", 1)[-1] if parent else ""
    if not parent or _GENERIC_GROUP_RE.fullmatch(last) \
            or _NON_SECTION_GROUP_RE.fullmatch(last) or _PAGE_RE.match(last):
        return ""
    return parent


def _standalone_card_pairs(price_layers: list, name_layers: list) -> dict:
    """Pareja precios/tarjetas por columna y desplazamiento vertical estable."""
    prices = [pv for pv in price_layers if len(pv["tokens"]) == 1
              and not pv["recs"][pv["tokens"][0]["line_index"]]["text"]
              .replace(pv["tokens"][0]["token"], "").strip(" \t")]
    names = [nv for nv in name_layers if len(nv["titles"]) == 1]
    columns = []
    for pv in sorted(prices, key=lambda v: float(v["layer"]["bbox"].get("left", 0))):
        left = float(pv["layer"]["bbox"].get("left", 0))
        column = next((c for c in columns
                       if abs(left - float(c[0]["layer"]["bbox"].get("left", 0))) <= 160),
                      None)
        if column is None:
            columns.append([pv])
        else:
            column.append(pv)

    assigned = [[] for _ in columns]
    for nv in names:
        nb = nv["layer"]["bbox"]
        best = None
        for ci, column in enumerate(columns):
            for pv in column:
                pb = pv["layer"]["bbox"]
                gap = max(float(nb.get("left", 0)) - float(pb.get("right", 0)),
                          float(pb.get("left", 0)) - float(nb.get("right", 0)), 0.0)
                same_parent = _specific_parent(pv["layer"].get("path") or "") and \
                    _specific_parent(pv["layer"].get("path") or "") == \
                    _specific_parent(nv["layer"].get("path") or "")
                name_left_of_price = float(nb.get("right", 0)) <= float(pb.get("left", 0)) + 60
                if not (same_parent or gap <= 60.0 or (name_left_of_price and gap <= 600.0)):
                    continue
                score = (0 if same_parent else 1, gap)
                if best is None or score < best[0]:
                    best = (score, ci)
        if best is not None:
            assigned[best[1]].append(nv)

    paired = {}
    for column, candidates in zip(columns, assigned):
        if len(column) < 2 or len(candidates) != len(column):
            continue
        ps = sorted(column, key=lambda v: v["recs"][v["tokens"][0]["line_index"]]["y"])
        ns = sorted(candidates, key=lambda v: v["titles"][0]["y"])
        # En una columna de tarjetas completas, el orden vertical es mas fiable
        # que una distancia fija: cubre bloques con separaciones distintas.
        for pv, nv in zip(ps, ns):
            paired[(pv["layer"]["index"], pv["tokens"][0]["start"])] = nv
    return paired


def _build_page(page: str, layers: list, catalog: dict, menu_type: str,
                warnings: list, dup_pairs: list) -> list:
    info = {}
    records = [(l, line_records(l)) for l in layers]
    body_size = _document_body_size([r for _l, recs in records for r in recs])
    price_boxes = _price_boxes(layers)
    for l, recs in records:
        text = (l.get("text") or {}).get("text") or ""
        limit = _visible_line_limit(l, recs)
        vrecs = recs if limit is None else recs[:limit]
        toks = extract_price_tokens(text)
        if limit is not None:
            toks = [t for t in toks if int(t.get("line_index", 0)) < limit]
        heading = _is_heading_layer(l, vrecs, body_size, price_boxes)
        headings = [r["text"].strip() for r in vrecs if r["text"].strip()] if heading else []
        info[l["index"]] = {"layer": l, "recs": recs, "tokens": toks,
                            "titles": [] if toks or heading else _titles_of(vrecs),
                            "placeholder": False,
                            "headings": headings,
                            "pure": is_pure_price_column(text) if toks else False}
        titles = info[l["index"]]["titles"]
        info[l["index"]]["placeholder"] = bool(titles) and all(
            is_placeholder_text(t["text"]) for t in titles)
    heading_layers = _merge_split_heading_infos(
        page, [v for v in info.values() if v["headings"]])
    name_layers = [v for v in info.values() if v["titles"]]
    price_layers = [v for v in info.values() if v["tokens"]]

    # Versiones solapadas (p. ej. Pag 13 'Nuevo' vs 'correcto'): aviso explicito.
    for i in range(len(name_layers)):
        for j in range(i + 1, len(name_layers)):
            a, b = name_layers[i], name_layers[j]
            pa, pb = parent_group(a["layer"]["path"]), parent_group(b["layer"]["path"])
            if pa == pb:
                continue
            ta = " ".join(t["text"] for t in a["titles"])
            tb = " ".join(t["text"] for t in b["titles"])
            sim = SequenceMatcher(None, normalize_name(ta), normalize_name(tb)).ratio()
            if sim >= 0.60 and _overlap_y(a["layer"]["bbox"], b["layer"]["bbox"]) > 0:
                warnings.append(
                    f"{page}: subgrupos solapados '{pa.split(' / ')[-1]}' vs "
                    f"'{pb.split(' / ')[-1]}' (similitud {sim:.0%}); ambos se "
                    f"procesan: revisar posibles precios duplicados entre versiones.")
                dup_pairs.append((a["layer"]["index"], b["layer"]["index"]))

    slots = []
    groups = {}
    card_pairs = _standalone_card_pairs(price_layers, name_layers)
    for pv in price_layers:
        l = pv["layer"]
        card_nv = card_pairs.get((l["index"], pv["tokens"][0]["start"]))
        if card_nv is not None:
            title = card_nv["titles"][0]
            slots.append(_make_slot(
                pv, pv["tokens"][0], title["text"], card_nv["layer"]["path"], False,
                _headings_for(page, card_nv["layer"], heading_layers, pv,
                              extra=_subgroup_headings(card_nv["layer"])),
                None, catalog, menu_type, title_y=title["y"],
                description=" ".join(title.get("desc") or [])))
            continue
        inline = [t for t in pv["tokens"]
                  if pv["recs"][t["line_index"]]["text"].replace(t["token"], "").strip(" \t")]
        if inline and not pv["pure"]:
            mtitles = None
            for t in inline:
                rec = pv["recs"][t["line_index"]]
                line = rec["text"]
                line_toks = sorted((tt for tt in pv["tokens"]
                                    if tt["line_index"] == t["line_index"]),
                                   key=lambda x: x["start"])
                label = "default"
                if len(line_toks) >= 2:
                    # MVP: varios precios con etiqueta en el mismo renglon
                    # (``IND $286 / HAZLO PAQUETE +$79``). Cada token toma la
                    # etiqueta que lo precede; sin etiqueta, el titulo de la
                    # linea anterior de la misma capa.
                    k = line_toks.index(t)
                    prev_end = line_toks[k - 1]["end"] if k else rec["s"]
                    before = line[prev_end - rec["s"]:t["start"] - rec["s"]].strip(" \t/")
                    if before:
                        dish = before
                        if t["prefix"].lstrip().startswith("+") or \
                                re.search(r"\bpaq", before, re.IGNORECASE):
                            label = "paquete"
                    else:
                        if mtitles is None:
                            mtitles = _mixed_layer_titles(pv["recs"], pv["tokens"])
                        title = _title_before(mtitles, t["line_index"])
                        if title is not None:
                            portion, _ = _after_price(pv["recs"], mtitles, t["line_index"])
                            dish = title["text"] + (" " + portion if portion else "")
                        else:
                            dish = _strip_line_tokens(line, rec, line_toks)
                else:
                    dish = _strip_line_tokens(line, rec, line_toks)
                slots.append(_make_slot(pv, t, dish.strip(" \t"), l["path"], True,
                                        _headings_for(page, l, heading_layers, pv),
                                        None, catalog, menu_type, price_label=label))
            continue
        nv = _pair_name_layer(pv, name_layers)
        if nv is not None and not pv["pure"] and \
                all(t.get("bullet") for t in nv["titles"]) and \
                _mixed_layer_titles(pv["recs"], pv["tokens"]):
            # La capa mixta trae sus propios titulos: no tomar una lista de
            # opciones con vinetas ajena (p. ej. salsas vs enchiladas).
            nv = None
        if nv is None:
            mtitles = [] if pv["pure"] else _mixed_layer_titles(pv["recs"], pv["tokens"])
            if mtitles:
                # MVP: titulo en la linea anterior dentro de la MISMA capa.
                prev = None
                for t in pv["tokens"]:
                    rec = pv["recs"][t["line_index"]]
                    price_only = not rec["text"].replace(t["token"], "").strip(" \t")
                    title = _title_before(mtitles, t["line_index"]) if price_only else None
                    if title is None:
                        slots.append(_make_slot(pv, t, "", "", False, [], None,
                                                catalog, menu_type, no_dish=True))
                        continue
                    portion, desc = _after_price(pv["recs"], mtitles, t["line_index"])
                    dish = title["text"] + (" " + portion if portion else "")
                    slots.append(_make_slot(pv, t, dish, l["path"], False,
                                            _headings_for(page, l, heading_layers, pv),
                                            prev, catalog, menu_type,
                                            title_y=title["y"], description=desc))
                    prev = title["text"]
                continue
            for t in pv["tokens"]:
                slots.append(_make_slot(pv, t, "", "", False, [], None,
                                        catalog, menu_type, no_dish=True))
            continue
        groups.setdefault(nv["layer"]["index"], []).append(pv)

    used_names = set(groups)
    for ni, pvs in groups.items():
        nv = info[ni]
        titles = nv["titles"]
        vis_pvs = [pv for pv in pvs if pv["layer"].get("visible")]
        hid_pvs = [pv for pv in pvs if not pv["layer"].get("visible")]
        if vis_pvs and hid_pvs:
            for pv in hid_pvs:
                for t in pv["tokens"]:
                    y = pv["recs"][t["line_index"]]["y"]
                    title = min(titles, key=lambda tt: abs(tt["y"] - y)) if titles else None
                    s = _make_slot(pv, t, title["text"] if title else "",
                                   nv["layer"]["path"] if title else "", False,
                                   [], None, catalog, menu_type,
                                   no_dish=title is None,
                                   title_y=title["y"] if title else None)
                    s["status"] = "ignored"
                    s["product_id"] = None
                    s["unmatched_reason"] = "version oculta duplicada de una capa visible"
                    slots.append(s)
            pvs = vis_pvs
        cap = max(120.0, 2.2 * _median_advance(nv["recs"]))
        entries = []
        for pv in pvs:
            # Una capa con un unico token de precio es siempre standalone
            # aunque is_pure_price_column() devuelva True (p. ej. "$205\r").
            standalone = len(pv["tokens"]) == 1
            for t in pv["tokens"]:
                entries.append({"pv": pv, "t": t, "y": pv["recs"][t["line_index"]]["y"],
                                "standalone": standalone})
        entries.sort(key=lambda e: (e["y"], e["pv"]["layer"]["index"], e["t"]["start"]))
        if len(pvs) > 1 and all(e["standalone"] for e in entries):
            cap = max(cap, 200.0)
        pairs = _align(entries, titles, cap)
        ctx = {}
        prev = container = None
        for ti, title in enumerate(titles):
            ctx[ti] = (prev, container)
            prev = title["text"]
            if normalize_name(title["text"]).endswith(" de"):
                container = title["text"]
        for ei, ti in pairs:
            e = entries[ei]
            pv, t = e["pv"], e["t"]
            if ti is None:
                alt = _nearby_title(e, pv["layer"]["bbox"], name_layers,
                                    exclude=used_names)
                if alt is not None:
                    nv_alt, title = alt
                    used_names.add(nv_alt["layer"]["index"])
                    slots.append(_make_slot(
                        pv, t, title["text"], nv_alt["layer"]["path"], False,
                        _headings_for(page, nv_alt["layer"], heading_layers, pv,
                                      extra=_subgroup_headings(nv_alt["layer"])),
                        None, catalog, menu_type, title_y=title["y"],
                        description=" ".join(title.get("desc") or [])))
                    continue
                slots.append(_make_slot(pv, t, "", "", False, [], None,
                                        catalog, menu_type, no_dish=True))
                continue
            title = titles[ti]
            prev, container = ctx[ti]
            heads = _headings_for(page, nv["layer"], heading_layers, pv,
                                  extra=_subgroup_headings(nv["layer"]))
            slots.append(_make_slot(pv, t, title["text"], nv["layer"]["path"], False,
                                    heads, prev, catalog, menu_type,
                                    title_y=title["y"], container=container,
                                    description=" ".join(title.get("desc") or [])))
    return slots


def _subgroup_headings(layer: dict) -> list:
    parts = [p.strip() for p in (layer.get("path") or "").split(" / ")]
    out = []
    for seg in parts[1:-1]:
        if _GENERIC_GROUP_RE.match(seg) or _NON_SECTION_GROUP_RE.fullmatch(seg) \
                or seg.lower() in _NEW_MARKERS:
            continue
        out.append(seg)
    return out


def _headings_for(page: str, layer: dict, heading_layers: list, pv: dict,
                  extra: list | None = None) -> list:
    """Encabezados de seccion por encima del bloque + subgrupos vigentes."""
    bb = layer["bbox"]
    above = []
    for hv in heading_layers:
        hb = hv["layer"]["bbox"]
        if hb["bottom"] <= bb["top"] + 10 and _overlap_x(hb, bb) > 0:
            above.append((hb["bottom"], hv))
    above.sort(key=lambda x: -x[0])
    heads = []
    for _, hv in above[:2]:
        heads.extend(hv["headings"])
    heads.extend(extra or [])
    heads.extend(_subgroup_headings(pv["layer"]))
    return list(dict.fromkeys(heads))


def _overlap_x(a: dict, b: dict) -> float:
    return max(0, min(a["right"], b["right"]) - max(a["left"], b["left"]))


def _pair_name_layer(pv: dict, name_layers: list):
    pl = pv["layer"]
    pb = pl["bbox"]
    # Una capa de 1 solo token es precio suelto (tarjeta/bloque vertical),
    # no una columna multiprecio lado-a-lado.
    standalone = len(pv["tokens"]) == 1
    best, best_score = None, None
    for nv in name_layers:
        nl = nv["layer"]
        nb = nl["bbox"]
        if nv.get("headings"):
            # Un encabezado de seccion/grupo nunca es el platillo de una fila.
            continue
        if not normalize_name(" ".join(t["text"] for t in nv["titles"])):
            continue
        if nb["right"] > pb["left"] + 150 and not standalone:
            continue
        ov = _overlap_y(pb, nb)
        sx_p = (pl["text"]["transform"] or [1])[0]
        sx_n = (nl["text"]["transform"] or [1])[0]
        bullet = bool(nv["titles"]) and all(t.get("bullet") for t in nv["titles"])
        if bullet:
            if abs(sx_p - sx_n) > 1.5:
                continue
        else:
            # Colonias de precios/nombres pueden tener escalas X muy distintas
            # (Free Italian: precio 1.86 vs platillo 1.45). Solo descarta
            # desproporciones reales (> 2.2x); nunca por 0.35 fijo.
            hi = max(abs(sx_p), abs(sx_n))
            lo = max(min(abs(sx_p), abs(sx_n)), 0.1)
            if hi / lo > 2.2:
                continue
        if standalone:
            cy_p = (pb["top"] + pb["bottom"]) / 2
            cx_p = (pb["left"] + pb["right"]) / 2
            dy = max(nb["top"] - cy_p, 0, cy_p - nb["bottom"])
            dx = max(nb["left"] - cx_p, 0, cx_p - nb["right"])
            dist = (dx * dx + dy * dy) ** 0.5
            if dist > 800:
                continue
            # Primero la banda vertical (un precio suelto vive al lado de su
            # nombre), luego la distancia: evita robar el nombre de la fila de
            # arriba cuando hay dos columnas.
            score = (0 if parent_group(nl["path"]) == parent_group(pl["path"]) else 1,
                     0 if nl.get("visible") else 1,
                     1 if nv.get("placeholder") else 0, dy, dist)
        else:
            if ov < 0.15 * max(1, pb["bottom"] - pb["top"]):
                continue
            # Cartas a 2 columnas: una columna izquierda mas alta no debe robar
            # los precios de la derecha. Manda la cercania horizontal de columna
            # y el traslape vertical solo desempata (gap = hueco hasta el nombre).
            gap = max(0.0, float(pb["left"]) - float(nb["right"]))
            score = (0 if parent_group(nl["path"]) == parent_group(pl["path"]) else 1,
                     0 if nl.get("visible") else 1,
                     1 if nv.get("placeholder") else 0, gap, -ov,
                     abs(nb["right"] - pb["left"]))
        if best_score is None or score < best_score:
            best, best_score = nv, score
    return best


def _nearby_title(entry: dict, price_bbox: dict, name_layers: list,
                  exclude: set) -> tuple | None:
    """Nombre mas cercano para un precio que quedo sin pareja en su capa.

    Cubre columnas donde una capa de precios abarca dos bloques de nombres
    (p. ej. 4 expressos + 1 caramel macchiato). Solo mira capas de nombre
    libres, a la izquierda del precio y dentro del mismo tope vertical.
    """
    y = float(entry.get("y") or 0.0)
    best, best_score = None, None
    for nv in name_layers:
        if nv["layer"]["index"] in exclude or nv.get("headings"):
            continue
        nb = nv["layer"]["bbox"]
        if float(nb["right"]) > float(price_bbox["left"]) + 150:
            continue
        title = min(nv["titles"], key=lambda t: abs(float(t["y"]) - y))
        if not normalize_name(title["text"]) or title["text"].strip().endswith("/"):
            continue
        dy = abs(float(title["y"]) - y)
        if dy > 165:
            continue
        gap = max(0.0, float(price_bbox["left"]) - float(nb["right"]))
        score = (1 if nv.get("placeholder") else 0, dy, gap)
        if best_score is None or score < best_score:
            best, best_score = (nv, title), score
    return best


def _make_slot(pv: dict, t: dict, dish: str, dish_path: str, inline: bool,
               headings: list, prev: str | None, catalog: dict, menu_type: str,
               no_dish: bool = False, title_y: float | None = None,
               container: str | None = None, description: str = "",
               price_label: str = "default") -> dict:
    l = pv["layer"]
    text = l["text"]["text"]
    rec = pv["recs"][t["line_index"]]
    line_text = rec["text"]
    if no_dish:
        match = {"product_id": None, "price_label": "default", "confidence": 0.0,
                 "status": "unmatched", "candidates": [], "matched_name": None}
        reason = "sin platillo geometricamente asociado (posible precio sobrante/version antigua)"
    else:
        match = match_dish(dish, headings, prev, t["amount_str"], menu_type, catalog,
                           container=container, description=description,
                           price_label=price_label)
        reason = None
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    bb = l["bbox"]
    return {
        "page_name": page_of(l["path"]),
        "layer_index": l["index"],
        "layer_path": l["path"],
        "layer_name": l.get("name") or "",
        "layer_visible": bool(l.get("visible")),
        "is_inline": inline,
        "line_index": t["line_index"],
        "token_start": t["start"],
        "token_end": t["end"],
        "amount_start": t["amount_start"],
        "amount_end": t["amount_end"],
        "prefix": t["prefix"],
        "original_token": t["token"],
        "original_amount": t["amount_str"],
        "suffix": t["suffix"],
        "expected_line_context": line_text,
        "layer_text_sha256": sha,
        "matched_dish_text": dish,
        "dish_layer_path": dish_path,
        "product_id": match["product_id"],
        "price_label": match["price_label"],
        "confidence": match["confidence"],
        "status": match["status"],
        "candidates_json": match["candidates"],
        "unmatched_reason": reason,
        "bbox_json": {"layer_bbox": bb,
                      "line_y": round(title_y if title_y is not None else rec["y"], 2),
                      "price_y": round(float(rec["y"]), 2),
                      "price_visual_y": round(float(rec.get("visual_y", rec["y"])), 2),
                      "line_top": bb["top"], "line_bottom": bb["bottom"]},
    }


def _mark_hidden_versions(slots: list, dup_pairs: list, warnings: list) -> None:
    """Capas de precio ocultas que duplican una capa visible del mismo bloque."""
    by_dish_layer = {}
    for s in slots:
        if s["dish_layer_path"]:
            by_dish_layer.setdefault(s["dish_layer_path"], []).append(s)
    marked = 0
    for path, group in by_dish_layer.items():
        vis = [s for s in group if s["layer_visible"]]
        hid = [s for s in group if not s["layer_visible"]]
        if vis and hid:
            for s in hid:
                s["status"] = "ignored"
                s["unmatched_reason"] = "version oculta duplicada de una capa visible"
                marked += 1
    if marked:
        warnings.append(f"{marked} slots de capas ocultas duplicadas marcados 'ignored'.")


def _stats(slots: list) -> dict:
    st = {"total": len(slots), "auto_matched": 0, "confirmed": 0,
          "needs_confirmation": 0, "unmatched": 0, "ignored": 0}
    for s in slots:
        st[s["status"]] = st.get(s["status"], 0) + 1
    active = st["total"] - st["ignored"]
    auto = st["auto_matched"] + st["confirmed"]
    st["active"] = active
    st["pct_auto_total"] = round(100.0 * auto / active, 2) if active else 0.0
    in_excel = [s for s in slots if s["status"] != "ignored" and
                (s["product_id"] is not None or
                 (s["candidates_json"] and s["candidates_json"][0]["confidence"] >= 0.60))]
    st["in_excel"] = len(in_excel)
    st["auto_in_excel"] = sum(1 for s in in_excel if s["status"] in ("auto_matched", "confirmed"))
    st["pct_auto_excel"] = round(100.0 * st["auto_in_excel"] / len(in_excel), 2) if in_excel else 0.0
    return st
