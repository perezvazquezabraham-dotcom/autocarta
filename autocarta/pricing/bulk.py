"""Motor de edición masiva: funciones puras de ajuste de precios.

Las funciones de aquí no tocan la BD; ``CatalogRepository`` las usa para
preview (``dry_run``) y para aplicar en un ``change_batch`` reversible.
Los resultados negativos se saturan en 0 (ver ``rounding.round_price``).
"""

from __future__ import annotations

from decimal import Decimal

from .rounding import DEFAULT_RULE, round_price, to_decimal


def adjust_percent(price, percent) -> Decimal:
    """``price * (1 + percent/100)``; ``percent`` puede ser negativo."""
    base = to_decimal(price)
    pct = to_decimal(percent)
    return max(Decimal("0"), base * (Decimal(1) + pct / Decimal(100)))


def adjust_fixed(price, delta_amount) -> Decimal:
    """``price + delta``; ``delta`` puede ser negativo."""
    return max(Decimal("0"), to_decimal(price) + to_decimal(delta_amount))


def preview_adjustment(price, *, percent=None, delta=None,
                       rounding_rule: str = DEFAULT_RULE) -> dict:
    """Preview puro de un ajuste: precio base, crudo ajustado y final."""
    if (percent is None) == (delta is None):
        raise ValueError("especifica exactamente uno: percent o delta")
    base = to_decimal(price)
    raw = adjust_percent(base, percent) if percent is not None else adjust_fixed(base, delta)
    final = round_price(raw, rounding_rule)
    return {"old_price": base, "raw_adjusted": raw, "new_price": final,
            "change_type": _change_type(base, final)}


def _change_type(old: Decimal, new: Decimal) -> str:
    if new > old:
        return "increased"
    if new < old:
        return "decreased"
    return "unchanged"
