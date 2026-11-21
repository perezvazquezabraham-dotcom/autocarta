"""Motor determinista de fórmulas de hoja de cálculo y pegado inteligente.

Expone dos funciones puras (sin efectos secundarios, sin ``eval``):

* :func:`evaluate_formula` -- evaluador seguro de fórmulas/atajos de precio.
* :func:`plan_clipboard_paste` -- planificador de pegado desde Excel/Sheets.

Toda la aritmética usa ``Decimal`` para evitar ruido de punto flotante.
"""

from __future__ import annotations

import ast
import difflib
import operator
import re
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP

from .pricing import round_price, to_decimal

__all__ = ["evaluate_formula", "plan_clipboard_paste"]


class _FormulaError(Exception):
    pass


_MAX_EXPR = 4000
_MAX_RANGE = 10000

_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}

_FUNC_ARITY = {"ROUND": (1, 2), "MROUND": (2, 2), "CEIL": (1, 1), "MVC": (1, 1)}

_CELL_RE = re.compile(r"^([BCD])(\d+)$", re.IGNORECASE)
_RANGE_RE = re.compile(
    r"\b(SUM|AVG)\s*\(\s*([A-Za-z])(\d+)\s*:\s*([A-Za-z])(\d+)\s*\)",
    re.IGNORECASE,
)
_PCT_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*%$")
_SIGNED_RE = re.compile(r"^([+-])(\d+(?:\.\d+)?)$")
_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")

_HEADER_TOKENS = (
    "precio", "price", "final", "puebla", "teziutlan", "2027", "platillo",
    "dish", "producto", "nombre", "name", "costo", "cost", "margen",
    "margin", "categoria", "category", "concepto",
)
_PRICE_HEADER_RE = re.compile(r"precio|price|final|puebla|teziutlan|2027", re.IGNORECASE)


def _to_decimal(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise _FormulaError("Valor no numérico.")
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    s = str(value).strip().replace("$", "").replace(",", "").replace("\u00a0", "")
    if not s:
        raise _FormulaError("Precio vacío.")
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        raise _FormulaError(f"Precio no válido: {value!r}")


def _format_decimal(value: Decimal) -> str:
    s = format(value, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _first_price(row: dict, keys) -> Decimal:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip() != "":
            return _to_decimal(value)
    raise _FormulaError(f"Falta el precio '{keys[0]}' en la fila de contexto.")


def _cell_value(ref: str, all_rows: list | None) -> Decimal:
    if not all_rows:
        raise _FormulaError("Se requiere la lista de filas para usar referencias de celda.")
    match = _CELL_RE.match(ref)
    if not match:
        raise _FormulaError(f"Referencia de celda no válida: {ref}")
    col, row_num = match.group(1).upper(), int(match.group(2))
    if row_num < 1 or row_num > len(all_rows):
        raise _FormulaError(f"La fila {row_num} no existe en los datos.")
    row = all_rows[row_num - 1]
    mapping = {
        "B": ("base_price", "current_price", "final_price"),
        "C": ("current_price", "active_price", "final_price"),
        "D": ("comparison_price", "final_price", "current_price"),
    }
    return _first_price(row, mapping[col])


def _call_func(name: str, args, kwargs, rounding_rule: str) -> Decimal:
    lo, hi = _FUNC_ARITY[name]
    if len(args) + len(kwargs) < lo or len(args) + len(kwargs) > hi:
        raise _FormulaError(f"Número de argumentos inválido para {name}().")
    if name == "ROUND":
        x = args[0]
        n = args[1] if len(args) > 1 else kwargs.get("n", 0)
        n = int(_to_decimal(n))
        quantum = Decimal(1).scaleb(-n)
        return x.quantize(quantum, rounding=ROUND_HALF_UP)
    if name == "MROUND":
        x, m = args[0], args[1]
        if m == 0:
            raise _FormulaError("MROUND requiere un múltiplo distinto de cero.")
        return (_to_decimal(x) / _to_decimal(m)).quantize(Decimal(1), rounding=ROUND_HALF_UP) * _to_decimal(m)
    if name == "CEIL":
        return args[0].to_integral_value(rounding=ROUND_CEILING)
    if name == "MVC":
        return round_price(args[0], rounding_rule)
    raise _FormulaError(f"Función no soportada: {name}")


def _eval_node(node, all_rows, rounding_rule) -> Decimal:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, all_rows, rounding_rule)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise _FormulaError("Solo se permiten números en la fórmula.")
        return Decimal(str(node.value))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        value = _eval_node(node.operand, all_rows, rounding_rule)
        return value if isinstance(node.op, ast.UAdd) else -value
    if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
        left = _eval_node(node.left, all_rows, rounding_rule)
        right = _eval_node(node.right, all_rows, rounding_rule)
        if isinstance(node.op, ast.Div) and right == 0:
            raise _FormulaError("División por cero no permitida.")
        return _BINOPS[type(node.op)](left, right)
    if isinstance(node, ast.Name):
        return _cell_value(node.id, all_rows)
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNC_ARITY:
            raise _FormulaError(f"Función no permitida: {getattr(node.func, 'id', '?')}")
        args = [_eval_node(a, all_rows, rounding_rule) for a in node.args]
        kwargs = {}
        for kw in node.keywords:
            if kw.arg is None:
                raise _FormulaError("Argumentos posicionales no permitidos después de **.")
            kwargs[kw.arg] = _eval_node(kw.value, all_rows, rounding_rule)
        return _call_func(node.func.id, args, kwargs, rounding_rule)
    raise _FormulaError("Expresión no soportada o potencialmente insegura.")


def _expand_ranges(expr: str) -> str:
    def replace(match):
        fn = match.group(1).upper()
        col1, r1 = match.group(2).upper(), int(match.group(3))
        col2, r2 = match.group(4).upper(), int(match.group(5))
        if col1 != col2:
            raise _FormulaError("Los rangos deben ser de una sola columna.")
        if r2 < r1:
            r1, r2 = r2, r1
        if r2 - r1 + 1 > _MAX_RANGE:
            raise _FormulaError("El rango es demasiado grande.")
        cells = [f"({col1}{r})" for r in range(r1, r2 + 1)]
        total = "+".join(cells)
        if fn == "AVG":
            return f"(({total})/{len(cells)})"
        return f"({total})"

    return _RANGE_RE.sub(replace, expr)


def _eval_excel(expr: str, all_rows, rounding_rule) -> Decimal:
    if len(expr) > _MAX_EXPR:
        raise _FormulaError("La fórmula es demasiado larga.")
    expr = _expand_ranges(expr)
    try:
        tree = ast.parse(expr, mode="eval")
    except (SyntaxError, ValueError):
        raise _FormulaError("Sintaxis de fórmula inválida.")
    return _eval_node(tree, all_rows, rounding_rule)


def _eval_plain(expr: str, row_context: dict, rounding_rule) -> Decimal:
    cleaned = expr.replace("$", "").replace(",", "").replace("\u00a0", "").strip()
    match = _PCT_RE.match(cleaned)
    if match:
        pct = Decimal(match.group(1))
        base = _first_price(row_context or {}, ("current_price", "base_price"))
        return base * (Decimal(1) + pct / Decimal(100))
    match = _SIGNED_RE.match(cleaned)
    if match:
        amount = Decimal(match.group(2))
        base = _first_price(row_context or {}, ("current_price", "base_price"))
        return base + amount if match.group(1) == "+" else base - amount
    if not _NUMBER_RE.match(cleaned):
        raise _FormulaError("Expresión de precio no válida.")
    return Decimal(cleaned)


def evaluate_formula(
    expr: str,
    row_context: dict,
    all_rows: list | None = None,
    rounding_rule: str = "psychological_mvc",
) -> dict:
    """Evalúa de forma segura un número, atajo relativo o fórmula ``=``.

    Devuelve ``{"ok": True, "value": Decimal, "formatted": str, "formula": expr}``
    o ``{"ok": False, "error": str}`` con mensaje en español. Nunca ejecuta
    código arbitrario: el AST solo permite números, operadores aritméticos y
    funciones de la lista blanca.
    """
    if not isinstance(expr, str) or not expr.strip():
        return {"ok": False, "error": "La fórmula está vacía."}
    raw = expr.strip()
    try:
        if raw.startswith("="):
            value = _eval_excel(raw[1:].strip(), all_rows, rounding_rule)
        else:
            value = _eval_plain(raw, row_context, rounding_rule)
        return {"ok": True, "value": value, "formatted": _format_decimal(value), "formula": expr}
    except _FormulaError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        return {"ok": False, "error": "Fórmula inválida o no soportada."}


def _grid_from_text(raw_text: str):
    text = raw_text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    rows = []
    for line in text.split("\n"):
        cells = line.split("\t")
        while cells and cells[-1].strip() == "":
            cells.pop()
        if not cells or all(c.strip() == "" for c in cells):
            continue
        rows.append((line, [c.strip() for c in cells]))
    return rows


def _is_header_row(cells) -> bool:
    for cell in cells:
        norm = _normalize(cell)
        if not norm:
            continue
        for token in _HEADER_TOKENS:
            if re.search(r"\b" + re.escape(token) + r"\b", norm):
                return True
    return False


def _normalize(value) -> str:
    text = unicodedata.normalize("NFKD", str(value))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.casefold()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _looks_like_price(cell) -> bool:
    s = str(cell).strip()
    if not s or s.endswith("%"):
        return False
    if s.startswith("="):
        return True
    try:
        _to_decimal(s)
        return True
    except _FormulaError:
        return bool(re.match(r"^[+-]?\$?[\d,]+(?:\.\d+)?$", s))


def _display_price(row: dict) -> Decimal:
    for key in ("final_price", "current_price", "base_price"):
        value = row.get(key)
        if value is not None and str(value).strip() != "":
            try:
                return _to_decimal(value)
            except _FormulaError:
                continue
    return Decimal(0)


def _make_item(row, new_price, old_price, match_type, source_line, extra=None) -> dict:
    item = {
        "row_index": row.get("row_index"),
        "product_price_id": row.get("product_price_id"),
        "display_name": row.get("display_name", ""),
        "old_price": old_price,
        "new_price": new_price,
        "delta": new_price - old_price,
        "match_type": match_type,
        "source_line": source_line,
    }
    if extra:
        item.update(extra)
    return item


def _single_column_plan(data_rows, target_rows, start_row, rounding_rule, warnings) -> dict:
    matched, unmatched = [], []
    for offset, (source_line, cells) in enumerate(data_rows):
        text = cells[0]
        idx = start_row + offset
        if idx < 0 or idx >= len(target_rows):
            unmatched.append({"source_line": source_line, "name": "", "reason": "overflow"})
            continue
        target = target_rows[idx]
        result = evaluate_formula(text, target, None, rounding_rule)
        if not result["ok"]:
            unmatched.append({"source_line": source_line, "name": "", "reason": "invalid_price"})
            continue
        old_price = _display_price(target)
        matched.append(_make_item(target, result["value"], old_price, "sequential", source_line))

    overflow = sum(1 for u in unmatched if u.get("reason") == "overflow")
    if overflow:
        warnings.append(f"{overflow} fila(s) exceden el rango de destino y no se aplicarán.")
    changed = sum(1 for item in matched if item["delta"] != 0)
    return {
        "mode": "single_column",
        "matched": matched,
        "unchanged_count": len(target_rows) - changed,
        "changed_count": changed,
        "unmatched": unmatched,
        "warnings": warnings,
    }


def _match_name(name, targets_norm, used):
    norm = _normalize(name)
    if not norm:
        return None
    for i, target_norm in enumerate(targets_norm):
        if i not in used and target_norm == norm:
            return (i, "exact", 1.0)
    best = None
    for i, target_norm in enumerate(targets_norm):
        if i in used or not target_norm:
            continue
        ratio = difflib.SequenceMatcher(None, norm, target_norm).ratio()
        a, b = set(norm.split()), set(target_norm.split())
        token = len(a & b) / len(a | b) if (a | b) else 0.0
        score = 0.7 * ratio + 0.3 * token
        if best is None or score > best[2]:
            best = (i, "fuzzy", score)
    if best and best[2] >= 0.6:
        return best
    return None


def _multi_column_plan(data_rows, target_rows, header, rounding_rule, warnings) -> dict:
    num_cols = max(len(cells) for _, cells in data_rows)
    if header:
        warnings.append("Fila de encabezado omitida automáticamente.")

    price_col = None
    if header:
        for col, cell in enumerate(header[1]):
            if _PRICE_HEADER_RE.search(_normalize(cell)):
                price_col = col
                break

    if price_col is None:
        scores = []
        for col in range(num_cols):
            scores.append(sum(1 for _, cells in data_rows if col < len(cells) and _looks_like_price(cells[col])))
        best = max(scores)
        price_col = max(i for i, s in enumerate(scores) if s == best)

    text_col = None
    best_text = -1
    for col in range(num_cols):
        if col == price_col:
            continue
        score = sum(
            1 for _, cells in data_rows
            if col < len(cells) and cells[col] and not _looks_like_price(cells[col])
        )
        if score > best_text:
            best_text, text_col = score, col

    warnings.append(
        f"Detectadas {num_cols} columna(s); columna de precio = {price_col + 1}, "
        f"columna de nombre = {(text_col if text_col is not None else 0) + 1}."
    )

    targets_norm = [_normalize(row.get("display_name", "")) for row in target_rows]
    used = set()
    matched, unmatched = [], []

    for source_line, cells in data_rows:
        name = cells[text_col] if text_col is not None and text_col < len(cells) else ""
        price_text = cells[price_col] if price_col < len(cells) else ""
        found = _match_name(name, targets_norm, used)
        if found is None:
            unmatched.append({"source_line": source_line, "name": name, "reason": "no_match"})
            continue
        target_idx, match_type, confidence = found
        result = evaluate_formula(price_text, target_rows[target_idx], None, rounding_rule)
        if not result["ok"]:
            unmatched.append({"source_line": source_line, "name": name, "reason": "invalid_price"})
            continue
        used.add(target_idx)
        target = target_rows[target_idx]
        old_price = _display_price(target)
        extra = {"confidence": confidence} if match_type == "fuzzy" else None
        matched.append(_make_item(target, result["value"], old_price, match_type, source_line, extra))

    if unmatched:
        warnings.append(f"{len(unmatched)} fila(s) no se pudieron emparejar con el destino.")
    changed = sum(1 for item in matched if item["delta"] != 0)
    return {
        "mode": "multi_column",
        "matched": matched,
        "unchanged_count": len(target_rows) - changed,
        "changed_count": changed,
        "unmatched": unmatched,
        "warnings": warnings,
    }


def plan_clipboard_paste(
    raw_text: str,
    target_rows: list,
    start_row: int = 0,
    rounding_rule: str = "psychological_mvc",
) -> dict:
    """Planifica un pegado desde Excel/Sheets y devuelve una vista previa.

    Detecta automáticamente entre pegado de una columna (solo precios,
    alineado secuencial desde ``start_row``) y pegado de varias columnas
    (nombre de platillo + precio, con columnas extra de costo/margen/etc.).
    La coincidencia de nombres es insensible a acentos y mayúsculas.
    """
    warnings = []
    grid = _grid_from_text(raw_text or "")
    if not grid:
        return {
            "mode": "single_column",
            "matched": [],
            "unchanged_count": len(target_rows),
            "changed_count": 0,
            "unmatched": [],
            "warnings": ["No se encontraron filas para pegar."],
        }

    header = None
    data_rows = grid
    if _is_header_row(grid[0][1]):
        header = grid[0]
        data_rows = grid[1:]

    if not data_rows:
        return {
            "mode": "single_column",
            "matched": [],
            "unchanged_count": len(target_rows),
            "changed_count": 0,
            "unmatched": [],
            "warnings": ["Solo se encontró una fila de encabezado; nada que pegar."],
        }

    num_cols = max(len(cells) for _, cells in data_rows)
    if num_cols == 1:
        return _single_column_plan(data_rows, target_rows, start_row, rounding_rule, warnings)
    return _multi_column_plan(data_rows, target_rows, header, rounding_rule, warnings)
