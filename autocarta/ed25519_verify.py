"""Verificación Ed25519 en Python puro (sin dependencias).

Solo VERIFICA firmas; no firma ni maneja secretos. Se usa para validar claves de
licencia sin agregar `cryptography` al runtime portable del producto.

Algoritmo según RFC 8032. Se valida contra los vectores de prueba oficiales y
contra firmas producidas por `cryptography` en la herramienta del autor.
"""
from __future__ import annotations

import hashlib

_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _inv(x: int) -> int:
    return pow(x, _P - 2, _P)


def _recover_x(y: int, sign: int) -> int | None:
    """Recupera x a partir de y y del bit de signo, o None si no hay raíz."""
    if y >= _P:
        return None
    x2 = (y * y - 1) * _inv(_D * y * y + 1) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


def _decode_point(data: bytes) -> tuple[int, int] | None:
    if len(data) != 32:
        return None
    y = int.from_bytes(data, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return x, y


_BY = 4 * _inv(5) % _P
_BX = _recover_x(_BY, 0)
_BASE = (_BX, _BY)


def _add(p1: tuple[int, int], p2: tuple[int, int]) -> tuple[int, int]:
    x1, y1 = p1
    x2, y2 = p2
    t = _D * x1 * x2 * y1 * y2 % _P
    d1 = (1 + t) % _P
    d2 = (1 - t) % _P
    if d1 == 0 or d2 == 0:
        raise ValueError("degenerate point addition")
    x3 = (x1 * y2 + x2 * y1) * _inv(d1) % _P
    y3 = (y1 * y2 + x1 * x2) * _inv(d2) % _P
    return x3, y3


def _mul(scalar: int, point: tuple[int, int]) -> tuple[int, int]:
    result = (0, 1)
    addend = point
    while scalar > 0:
        if scalar & 1:
            result = _add(result, addend)
        addend = _add(addend, addend)
        scalar >>= 1
    return result


def _encode_point(point: tuple[int, int]) -> bytes:
    x, y = point
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _is_small_order(pt: tuple[int, int]) -> bool:
    return _mul(8, pt) == (0, 1)


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Devuelve True solo si la firma es válida para el mensaje y la llave pública."""
    try:
        if len(public_key) != 32 or len(signature) != 64:
            return False
        r_bytes, s_bytes = signature[:32], signature[32:]
        s = int.from_bytes(s_bytes, "little")
        if s >= _L:
            return False
        a_point = _decode_point(public_key)
        r_point = _decode_point(r_bytes)
        if a_point is None or r_point is None:
            return False
        if _is_small_order(a_point) or _is_small_order(r_point):
            return False
        h = int.from_bytes(
            hashlib.sha512(r_bytes + public_key + message).digest(), "little"
        ) % _L
        left = _encode_point(_mul(s, _BASE))
        right = _encode_point(_add(r_point, _mul(h, a_point)))
        return left == right
    except Exception:  # noqa: BLE001 — cualquier fallo es "firma inválida"
        return False
