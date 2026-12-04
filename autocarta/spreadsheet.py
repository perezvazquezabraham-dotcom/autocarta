"""Motor determinista de fórmulas de hoja de cálculo y pegado inteligente.

Expose funciones puras (sin efectos secundarios, sin ``eval``) para:

* :func:`evaluate_formula` -- evaluador seguro de fórmulas/atajos de precio.
* :func:`plan_clipboard_paste` -- planificador de pegado desde Excel/Sheets.
* :func:`format_range_as_tsv` -- copiar una selección al portapapeles de Excel.
* :func:`shift_formula_references` -- desplazar referencias al rellenar hacia abajo.
* :func:`plan_fill_down` -- planificar un ``Ctrl+D`` sobre varias filas.
* :func:`preview_batch_formula` -- vista previa en vivo de la barra ``fx``.
* :func:`compute_selection_stats` -- estadísticas del pie de la hoja.

Toda la aritmética usa ``Decimal`` para evitar ruido de punto flotante. Se aceptan
alias en español e inglés, rangos ``A1:A6`` y formatos de moneda sucios.
"""

from __future__ import annotations

import ast
import difflib
import operator
import re
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP

from .pricing import round_price, to_decimal

__all__ = [
    "evaluate_formula",
    "plan_clipboard_paste",
    "format_range_as_tsv",
    "shift_formula_references",
    "plan_fill_down",
    "preview_batch_formula",
    "compute_selection_stats",
]


class _FormulaError(Exception):
    pass


_MAX_EXPR = 4000
_MAX_RANGE = 10000
_MAX_MAGNITUDE = Decimal("1e15")

_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}

_FUNC_ARITY = {
    "SUM": (1, _MAX_RANGE),
    "AVG": (1, _MAX_RANGE),
    "MAX": (1, _MAX_RANGE),
    "MIN": (1, _MAX_RANGE),
    "ROUND": (1, 2),
    "ROUNDUP": (1, 2),
    "MROUND": (2, 2),
    "CEIL": (1, 2),
    "MVC": (1, 1),
}

_FUNC_ALIASES = {
    "SUM": "SUM", "SUMA": "SUM",
    "AVG": "AVG", "AVERAGE": "AVG", "PROMEDIO": "AVG",
    "MAX": "MAX", "MAXIMO": "MAX", "MÁXIMO": "MAX",
    "MIN": "MIN", "MINIMO": "MIN", "MÍNIMO": "MIN",
    "ROUND": "ROUND", "REDONDEAR": "ROUND",
    "ROUNDUP": "ROUNDUP", "REDONDEAR.MAS": "ROUNDUP", "REDONDEAR.MÁS": "ROUNDUP",
    "MROUND": "MROUND",
    "CEIL": "CEIL",
    "MVC": "MVC",
}

_CELL_RE = re.compile(r"^([A-Z]{1,3})(\d+)$", re.IGNORECASE)
_FUNC_NAME_RE = re.compile(r"(?<![A-Za-z0-9_.])([A-Za-z][A-Za-z0-9_.]*)\s*(?=\()")
_RANGE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.])([A-Za-z]{1,3})(\d+)\s*:\s*([A-Za-z]{1,3})(\d+)(?![A-Za-z0-9_])"
)
_SHIFT_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?P<cd>\$?)(?P<col>[A-Za-z]{1,3})(?P<rd>\$?)(?P<row>\d+)"
    r"(?![A-Za-z0-9_])(?!\s*\()"
)
_PCT_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*%$")
_SIGNED_RE = re.compile(r"^([+-])(\d+(?:\.\d+)?)$")
_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_CURRENCY_SUFFIX_RE = re.compile(r"^(?P<num>[+-]?[\d,]+(?:\.\d+)?)\s*[A-Za-z]{2,12}$")

_HEADER_TOKENS = (
    "precio", "price", "final", "puebla", "teziutlan", "2027", "platillo",
    "dish", "producto", "nombre", "name", "costo", "cost", "margen",
    "margin", "categoria", "category", "concepto", "actual",
)
_PRICE_HEADER_RE = re.compile(
    r"precio|price|final|puebla|teziutlan|2027|actual", re.IGNORECASE
)
# Gramajes/porciones: "(200 g)", "355 ml", "200gr", "1.5 lt", "8 oz", "2 pzas".
_PORTION_RE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(?:g|gr|grs|gramos?|kg|ml|l|lt|lts|litros?|oz|pz|pza|pzas)\b")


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
    cur = _CURRENCY_SUFFIX_RE.match(s)
    if cur:
        s = cur.group("num")
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        raise _FormulaError(f"Precio no válido: {value!r}")


def _format_decimal(value: Decimal) -> str:
    s = format(value, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _guard_magnitude(value: Decimal) -> Decimal:
    if value.copy_abs() > _MAX_MAGNITUDE:
        raise _FormulaError("El número es demasiado grande.")
    return value


def _col_number(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch.upper()) - 64)
    return n


def _col_letters(number: int) -> str:
    s = ""
    while number:
        number, rem = divmod(number - 1, 26)
        s = chr(65 + rem) + s
    return s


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
    if col not in mapping:
        raise _FormulaError(f"Columna '{col}' no soportada en referencias de celda.")
    return _first_price(row, mapping[col])


def _call_func(name: str, args, kwargs, rounding_rule: str) -> Decimal:
    lo, hi = _FUNC_ARITY[name]
    if len(args) + len(kwargs) < lo or len(args) + len(kwargs) > hi:
        raise _FormulaError(f"Número de argumentos inválido para {name}().")
    if name in ("SUM", "AVG", "MAX", "MIN"):
        if not args:
            raise _FormulaError(f"{name}() requiere al menos un argumento.")
        total = sum(args, Decimal(0))
        if name == "SUM":
            return total
        if name == "AVG":
            return total / Decimal(len(args))
        if name == "MAX":
            return max(args)
        return min(args)
    if name in ("ROUND", "ROUNDUP"):
        x = args[0]
        digits = args[1] if len(args) > 1 else kwargs.get("n", 0)
        n = int(_to_decimal(digits))
        quantum = Decimal(1).scaleb(-n)
        mode = ROUND_HALF_UP if name == "ROUND" else ROUND_CEILING
        return x.quantize(quantum, rounding=mode)
    if name == "MROUND":
        x, m = args[0], args[1]
        if m == 0:
            raise _FormulaError("MROUND requiere un múltiplo distinto de cero.")
        return (_to_decimal(x) / _to_decimal(m)).quantize(Decimal(1), rounding=ROUND_HALF_UP) * _to_decimal(m)
    if name == "CEIL":
        x = args[0]
        if len(args) > 1 or "n" in kwargs:
            digits = args[1] if len(args) > 1 else kwargs["n"]
            quantum = Decimal(1).scaleb(-int(_to_decimal(digits)))
            return x.quantize(quantum, rounding=ROUND_CEILING)
        return x.to_integral_value(rounding=ROUND_CEILING)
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
        return _guard_magnitude(_BINOPS[type(node.op)](left, right))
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
        return _guard_magnitude(_call_func(node.func.id, args, kwargs, rounding_rule))
    raise _FormulaError("Expresión no soportada o potencialmente insegura.")


def _normalize_func_names(expr: str) -> str:
    def replace(match):
        name = match.group(1).upper()
        return _FUNC_ALIASES.get(name, match.group(1))

    return _FUNC_NAME_RE.sub(replace, expr)


def _expand_ranges(expr: str) -> str:
    def replace(match):
        c1, r1 = match.group(1).upper(), int(match.group(2))
        c2, r2 = match.group(3).upper(), int(match.group(4))
        lo, hi = _col_number(c1), _col_number(c2)
        rlo, rhi = min(r1, r2), max(r1, r2)
        if (rhi - rlo + 1) * (max(lo, hi) - min(lo, hi) + 1) > _MAX_RANGE:
            raise _FormulaError("El rango es demasiado grande.")
        cells = [
            f"{_col_letters(col)}{row}"
            for row in range(rlo, rhi + 1)
            for col in range(min(lo, hi), max(lo, hi) + 1)
        ]
        return ",".join(cells)

    return _RANGE_TOKEN_RE.sub(replace, expr)


def _eval_excel(expr: str, all_rows, rounding_rule) -> Decimal:
    if len(expr) > _MAX_EXPR:
        raise _FormulaError("La fórmula es demasiado larga.")
    expr = expr.replace("$", "")
    expr = _normalize_func_names(expr)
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
    cur = _CURRENCY_SUFFIX_RE.match(cleaned)
    if cur:
        return Decimal(cur.group("num"))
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
    funciones de la lista blanca. Acepta alias en español, rangos ``C1:C6``,
    moneda sucia (``$1,250.50``, ``145 MXN``) y rechaza precios negativos.
    """
    if not isinstance(expr, str) or not expr.strip():
        return {"ok": False, "error": "La fórmula está vacía."}
    raw = expr.strip()
    try:
        if raw.startswith("="):
            value = _eval_excel(raw[1:].strip(), all_rows, rounding_rule)
        else:
            value = _eval_plain(raw, row_context, rounding_rule)
        _guard_magnitude(value)
        if value < 0:
            raise _FormulaError("No se permiten precios negativos.")
        return {"ok": True, "value": value, "formatted": _format_decimal(value), "formula": expr}
    except _FormulaError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        return {"ok": False, "error": "Fórmula inválida o no soportada."}


def format_range_as_tsv(
    rows: list[dict], columns: list[str], include_headers: bool = False
) -> str:
    """Devuelve la selección como texto TSV listo para pegar en Excel/Sheets.

    Usa ``\\t`` entre columnas y ``\\r\\n`` entre filas (formato real del
    portapapeles de Excel). ``None`` se deja vacío y los ``Decimal`` se
    formatean sin ceros sobrantes. Las celdas con tabuladores, saltos de línea
    o comillas se entrecomillan según el estándar del portapapeles.
    """
    def cell(value) -> str:
        if value is None:
            return ""
        if isinstance(value, Decimal):
            return _format_decimal(value)
        if isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        text = str(value).strip()
        if any(ch in text for ch in ('\t', '\n', '\r', '"')):
            return '"' + text.replace('"', '""') + '"'
        return text

    lines = []
    if include_headers:
        lines.append("\t".join(str(col) for col in columns))
    for row in rows or []:
        lines.append("\t".join(cell(row.get(col)) for col in columns))
    return "\r\n".join(lines)


def shift_formula_references(expr: str, row_delta: int) -> str:
    """Desplaza referencias relativas ``row_delta`` filas (Fill-Down/Ctrl+D).

    Respeta los bloqueos absolutos de Excel: ``$B$1`` no cambia, ``$B1`` mueve
    solo la fila y ``B$1`` se queda en la misma fila. Fuera de rango devuelve
    ``#REF!`` como hace Excel.
    """
    if not isinstance(expr, str) or not expr:
        return expr
    delta = int(row_delta)

    def replace(match):
        rdollar, row = match.group("rd"), int(match.group("row"))
        new_row = row if rdollar else row + delta
        if new_row < 1:
            return "#REF!"
        return f"{match.group('cd')}{match.group('col')}{rdollar}{new_row}"

    return _SHIFT_REF_RE.sub(replace, expr)


def _item_for_row(row, position, formula, new_price, old_price) -> dict:
    valid = new_price is not None
    delta = new_price - old_price if valid else None
    delta_pct = None
    formatted = None
    if valid:
        formatted = _format_decimal(new_price)
        if old_price != 0:
            try:
                delta_pct = ((new_price - old_price) / old_price * Decimal(100)).quantize(
                    Decimal("0.0001")
                )
            except (InvalidOperation, ArithmeticError):
                delta_pct = None
        elif new_price == 0:
            delta_pct = Decimal(0)
    return {
        "row_index": row.get("row_index", position) if isinstance(row, dict) else position,
        "product_price_id": row.get("product_price_id") if isinstance(row, dict) else None,
        "formula": formula,
        "old_price": old_price,
        "new_price": new_price,
        "formatted": formatted,
        "delta": delta,
        "delta_pct": delta_pct,
        "valid": valid,
        "error": None,
    }


def plan_fill_down(
    source_expr: str,
    target_rows: list[dict],
    source_row_index: int = 0,
    all_rows=None,
    rounding_rule: str = "psychological_mvc",
) -> dict:
    """Planifica un rellenar-hacia-abajo de precio, atajo o fórmula.

    Para fórmulas ``=`` desplaza las referencias relativas según
    ``posicion - source_row_index``; para valores/atajos los evalúa tal cual
    contra cada fila. Aplica ``rounding_rule`` al precio final.
    """
    rows = list(target_rows or [])
    eval_rows = all_rows if all_rows is not None else rows
    is_formula = isinstance(source_expr, str) and source_expr.strip().startswith("=")
    text = source_expr.strip() if isinstance(source_expr, str) else str(source_expr)

    items, errors = [], []
    for position, row in enumerate(rows):
        formula = shift_formula_references(text, position - source_row_index) if is_formula else text
        old_price = _display_price(row) if isinstance(row, dict) else Decimal(0)
        try:
            result = evaluate_formula(formula, row if isinstance(row, dict) else {}, eval_rows, rounding_rule)
            if not result["ok"]:
                raise _FormulaError(result["error"])
            new_price = round_price(result["value"], rounding_rule)
            item = _item_for_row(row, position, formula, new_price, old_price)
        except Exception as exc:
            message = str(exc) or "Fórmula no válida."
            item = _item_for_row(row, position, formula, None, old_price)
            item["error"] = message
            errors.append({"row_index": item["row_index"], "formula": formula, "error": message})
        items.append(item)

    return {"ok": not errors, "count": len(items), "items": items, "errors": errors}


def preview_batch_formula(
    expr: str,
    selected_contexts: list[dict],
    all_rows=None,
    rounding_rule: str = "psychological_mvc",
) -> dict:
    """Vista previa en vivo de la barra ``fx`` antes de pulsar Enter.

    Devuelve la primera celda resuelta (``preview``) más un resumen con
    ``min_new``, ``max_new``, ``avg_delta_pct``, ``valid_count`` y ``error``.
    """
    contexts = list(selected_contexts or [])
    result = {
        "ok": False, "preview": None, "first": None,
        "min_new": None, "max_new": None, "avg_delta_pct": None,
        "valid_count": 0, "count": len(contexts), "error": None,
    }
    if not isinstance(expr, str) or not expr.strip():
        result["error"] = "La fórmula está vacía."
        return result

    plan = plan_fill_down(expr, contexts, 0, all_rows, rounding_rule)
    valid = [item for item in plan["items"] if item["valid"]]
    result["preview"] = plan["items"][0] if plan["items"] else None
    result["first"] = result["preview"]
    result["valid_count"] = len(valid)
    if valid:
        news = [item["new_price"] for item in valid]
        result["min_new"] = min(news)
        result["max_new"] = max(news)
        pcts = [item["delta_pct"] for item in valid if item["delta_pct"] is not None]
        if pcts:
            try:
                result["avg_delta_pct"] = (
                    sum(pcts, Decimal(0)) / Decimal(len(pcts))
                ).quantize(Decimal("0.0001"))
            except (InvalidOperation, ArithmeticError):
                pass
        result["ok"] = True
    else:
        result["error"] = plan["errors"][0]["error"] if plan["errors"] else "No hay celdas válidas."
    return result


def compute_selection_stats(values, base_values=None) -> dict:
    """Estadísticas exactas (``Decimal``) para el pie de la hoja.

    Omite valores vacíos/no numéricos. Si se dan ``base_values`` alineados por
    índice, añade ``avg_variation_pct`` con la variación media respecto a la
    base (ignorando bases a cero).
    """
    parsed = []
    for index, value in enumerate(values or []):
        if value is None:
            continue
        try:
            parsed.append((index, _to_decimal(value)))
        except Exception:
            continue

    if not parsed:
        return {
            "count": 0, "sum": Decimal(0), "avg": None,
            "min": None, "max": None, "avg_variation_pct": None,
        }

    numbers = [value for _, value in parsed]
    total = sum(numbers, Decimal(0))
    result = {
        "count": len(numbers),
        "sum": total,
        "avg": total / Decimal(len(numbers)),
        "min": min(numbers),
        "max": max(numbers),
        "avg_variation_pct": None,
    }
    if base_values is not None:
        pcts = []
        for index, value in parsed:
            if index >= len(base_values) or base_values[index] is None:
                continue
            try:
                base = _to_decimal(base_values[index])
            except Exception:
                continue
            if base != 0:
                pcts.append((value - base) / base * Decimal(100))
        if pcts:
            try:
                result["avg_variation_pct"] = (
                    sum(pcts, Decimal(0)) / Decimal(len(pcts))
                ).quantize(Decimal("0.0001"))
            except (InvalidOperation, ArithmeticError):
                pass
    return result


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


def _strip_portion(norm: str) -> str:
    return " ".join(_PORTION_RE.sub(" ", norm).split())


def _match_name(name, targets_norm, used):
    norm = _strip_portion(_normalize(name))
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
        priced = [col for col, cell in enumerate(header[1])
                  if _PRICE_HEADER_RE.search(_normalize(cell))]

        def _header_rank(col):
            norm = _normalize(header[1][col])
            if re.search(r"\b(final|2027|nuevo)\b", norm):
                return 3
            if re.search(r"precio|price|pvp|s/pq|sin paquete", norm):
                return 2
            if re.search(r"\bactual\b", norm):
                return 1
            return 0

        if priced:
            best_rank = max(_header_rank(col) for col in priced)
            tied = [col for col in priced if _header_rank(col) == best_rank]
            with_data = [
                col for col in tied
                if any(col < len(cells) and _looks_like_price(cells[col])
                       for _, cells in data_rows)
            ]
            # En empate de encabezado gana la ultima columna con numeros.
            price_col = max(with_data or tied)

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
    Tolera CRLF/LF, líneas en blanco, ``$``, comas de millar, moneda al final
    (``MXN``) y encabezados como ``Platillo | Actual | Puebla | Teziutlán``.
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
