"""Reglas de redondeo de precios con aritmética ``Decimal`` exacta.

Regla por defecto ``psychological_mvc`` (terminaciones psicológicas en 9):

* Sea ``n = floor(x)`` y ``frac = x - n`` (normalizado a 4 decimales).
* Si ``n % 10 == 9``  -> siempre se queda en ``n`` (nunca sube a la decena).
* Si no: ``frac <= 0.49`` -> ``n``; ``frac > 0.49`` -> ``n + 1``.

Valores ``<= 0`` devuelven ``Decimal("0")`` (documentado: no hay precios
negativos en carta; un ajuste masivo que cruce por cero se satura en 0).
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP

DEFAULT_RULE = "psychological_mvc"
RULES = ("psychological_mvc", "none", "ceil", "nearest", "multiple_5")

_FRAC_Q = Decimal("0.0001")
_THRESHOLD = Decimal("0.49")


def to_decimal(x) -> Decimal:
    """Convierte a ``Decimal`` finito sin arrastrar ruido binario de ``float``."""
    if x is None or isinstance(x, bool):
        raise ValueError(f"valor numérico inválido: {x!r}")
    try:
        if isinstance(x, Decimal):
            d = x
        elif isinstance(x, float):
            d = Decimal(str(x))
        else:
            d = Decimal(x)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"valor numérico inválido: {x!r}") from exc
    if not d.is_finite():
        raise ValueError(f"valor numérico inválido: {x!r}")
    return d


def _psychological_mvc(x: Decimal) -> Decimal:
    n = int(x.to_integral_value(rounding=ROUND_FLOOR))
    frac = (x - Decimal(n)).quantize(_FRAC_Q)
    if n % 10 == 9:
        return Decimal(n)
    if frac <= _THRESHOLD:
        return Decimal(n)
    return Decimal(n + 1)


def round_price(x, rule: str = DEFAULT_RULE) -> Decimal:
    """Aplica la regla de redondeo configurada y devuelve un ``Decimal``."""
    if rule not in RULES:
        raise ValueError(f"regla de redondeo desconocida: {rule!r}")
    d = to_decimal(x)
    if d <= 0:
        return Decimal("0")
    if rule == "psychological_mvc":
        return _psychological_mvc(d)
    if rule == "none":
        return d
    if rule == "ceil":
        return d.to_integral_value(rounding=ROUND_CEILING)
    if rule == "nearest":
        return d.to_integral_value(rounding=ROUND_HALF_UP)
    if rule == "multiple_5":
        return (d / Decimal(5)).to_integral_value(rounding=ROUND_HALF_UP) * Decimal(5)
    raise ValueError(f"regla de redondeo desconocida: {rule!r}")
