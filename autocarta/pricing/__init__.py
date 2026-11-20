"""Reglas de redondeo de precios (Decimal, sin errores de punto flotante).

Regla por defecto: ``psychological_mvc`` (terminaciones psicológicas 9).
"""

from .rounding import DEFAULT_RULE, RULES, round_price, to_decimal

__all__ = ["DEFAULT_RULE", "RULES", "round_price", "to_decimal"]
