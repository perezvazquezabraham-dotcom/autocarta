"""Generador PRIVADO de claves offline de AutoCarta (NO se incluye en el .zip portable).

Firma Ed25519 en Python puro (RFC 8032, solo biblioteca estándar), compatible
con ``autocarta/ed25519_verify.py``. La llave privada vive FUERA del repo.

Uso rápido:
    # Generar un par de llaves nuevo (guarda la semilla en base64 en la ruta
    # externa indicada e imprime la llave pública para pegar en licensing.py):
    python autocarta/scripts/keygen_private.py --generate-keypair "ruta/privada/seed.b64"

    # Banco completo listo para subir a Google Drive (.txt), v3 sin ligadura:
    python autocarta/scripts/keygen_private.py --privkey "ruta/privada/seed.b64" --bank "ruta/privada/claves.txt"

    # Clave v3 ligada a un equipo (el cliente dicta su código XXXX-XXXX):
    python autocarta/scripts/keygen_private.py --privkey "ruta/privada/seed.b64" --machine A4F2-9C1B --tier FULL --days 365

    # Clave v2 (sin ligadura) o sueltas:
    python autocarta/scripts/keygen_private.py --privkey "ruta/privada/seed.b64" --format v2 --tier EVAL --days 15 --count 5

La semilla también puede venir de la variable de entorno
``AUTOCARTA_ED25519_PRIVKEY_FILE`` (ruta a un archivo con 32 bytes crudos,
64 caracteres hex o 44 caracteres base64).
"""
from __future__ import annotations

import argparse
import base64
import binascii
import datetime
import hashlib
import os
import re
import secrets
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

# --- Ed25519 puro (RFC 8032): mismo campo/curva que ed25519_verify.py --------
_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)
_I = _SQRT_M1


def _inv(x: int) -> int:
    return pow(x, _P - 2, _P)


def _recover_x(y: int, sign: int) -> int | None:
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


_BY = 4 * _inv(5) % _P
_BX = _recover_x(_BY, 0)
_BASE = (_BX, _BY)


def _add(p1: tuple[int, int], p2: tuple[int, int]) -> tuple[int, int]:
    x1, y1 = p1
    x2, y2 = p2
    t = _D * x1 * x2 * y1 * y2 % _P
    x3 = (x1 * y2 + x2 * y1) * _inv(1 + t) % _P
    y3 = (y1 * y2 + x1 * x2) * _inv(1 - t) % _P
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


def _pruned_scalar(seed32: bytes) -> tuple[int, bytes]:
    h = hashlib.sha512(seed32).digest()
    a_bytes = bytearray(h[:32])
    a_bytes[0] &= 248
    a_bytes[31] &= 127
    a_bytes[31] |= 64
    return int.from_bytes(a_bytes, "little"), h[32:64]


def ed25519_public_key(seed32: bytes) -> bytes:
    """Llave pública Ed25519 (32 bytes) derivada de la semilla de 32 bytes."""
    if len(seed32) != 32:
        raise ValueError("La semilla Ed25519 debe ser de 32 bytes")
    scalar, _prefix = _pruned_scalar(seed32)
    return _encode_point(_mul(scalar, _BASE))


def ed25519_sign(seed32: bytes, message: bytes) -> bytes:
    """Firma Ed25519 (64 bytes) de ``message`` con la semilla de 32 bytes."""
    if len(seed32) != 32:
        raise ValueError("La semilla Ed25519 debe ser de 32 bytes")
    scalar, prefix = _pruned_scalar(seed32)
    public = _encode_point(_mul(scalar, _BASE))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_bytes = _encode_point(_mul(r, _BASE))
    k = int.from_bytes(
        hashlib.sha512(r_bytes + public + message).digest(), "little") % _L
    s = (r + k * scalar) % _L
    return r_bytes + s.to_bytes(32, "little")


# --- Firmado de claves v2/v3 ---------------------------------------------------

_VALID_TIERS = ("EVAL", "FULL", "PERM")
_KEY_ID_RE = re.compile(r"^[0-9A-F]{4}$")
_MACH_RE = re.compile(r"^(?:[0-9A-F]{8}|ANY00000)$")


def _normalize_machine_code(raw: str) -> str:
    return re.sub(r"[\s\-_]+", "", str(raw or "")).upper()


def _resolve_exp(
    tier: str,
    expires_yyyymmdd: str | None,
    days: int | None,
    today: datetime.date | None,
) -> str:
    if tier == "PERM":
        return "99991231"
    if expires_yyyymmdd:
        exp = str(expires_yyyymmdd).replace("-", "").strip()
        datetime.datetime.strptime(exp, "%Y%m%d")
        return exp
    base = today or datetime.date.today()
    n_days = int(days if days is not None else 15)
    if n_days < 0:
        raise ValueError("days debe ser >= 0")
    return (base + datetime.timedelta(days=n_days)).strftime("%Y%m%d")


def _resolve_key_id(key_id: str | None) -> str:
    kid = str(key_id).upper() if key_id else secrets.token_hex(2).upper()
    if not _KEY_ID_RE.match(kid):
        raise ValueError("key_id debe ser 4 caracteres hexadecimales")
    return kid


def _sig_b32(sig: bytes) -> str:
    return base64.b32encode(sig).decode("ascii").rstrip("=")


def sign_key_v3(
    seed32: bytes,
    tier: str,
    machine_code: str,
    expires_yyyymmdd: str | None = None,
    days: int | None = None,
    key_id: str | None = None,
    today: datetime.date | None = None,
) -> str:
    """Clave ``AC3-TIER-AAAAMMDD-MACH8-ID4-<firma>`` ligada a un equipo."""
    t = str(tier or "").strip().upper()
    if t not in _VALID_TIERS:
        raise ValueError(f"Tier inválido: {tier!r} (usa EVAL, FULL o PERM)")
    if machine_code is None or not str(machine_code).strip():
        raise ValueError(
            "machine_code es obligatorio: pasa el código del equipo o "
            "'ANY00000' explícito para una clave universal (nunca se asume)")
    mach = _normalize_machine_code(machine_code)
    if not _MACH_RE.match(mach):
        raise ValueError("machine_code debe ser 8 hex o ANY00000")
    exp = _resolve_exp(t, expires_yyyymmdd, days, today)
    kid = _resolve_key_id(key_id)
    mensaje = f"AC3|{t}|{exp}|{mach}|{kid}".encode("ascii")
    return f"AC3-{t}-{exp}-{mach}-{kid}-{_sig_b32(ed25519_sign(seed32, mensaje))}"


def sign_key_v2(
    seed32: bytes,
    tier: str,
    expires_yyyymmdd: str | None = None,
    days: int | None = None,
    key_id: str | None = None,
    today: datetime.date | None = None,
) -> str:
    """Clave ``AC2-TIER-AAAAMMDD-ID4-<firma>`` (sin ligadura de equipo)."""
    t = str(tier or "").strip().upper()
    if t not in _VALID_TIERS:
        raise ValueError(f"Tier inválido: {tier!r} (usa EVAL, FULL o PERM)")
    exp = _resolve_exp(t, expires_yyyymmdd, days, today)
    kid = _resolve_key_id(key_id)
    mensaje = f"AC2|{t}|{exp}|{kid}".encode("ascii")
    return f"AC2-{t}-{exp}-{kid}-{_sig_b32(ed25519_sign(seed32, mensaje))}"


def _sign(
    seed32: bytes,
    fmt: str,
    tier: str,
    machine_code: str,
    expires_yyyymmdd: str | None = None,
    days: int | None = None,
    key_id: str | None = None,
    today: datetime.date | None = None,
) -> str:
    if str(fmt).lower() == "v2":
        return sign_key_v2(
            seed32, tier, expires_yyyymmdd=expires_yyyymmdd,
            days=days, key_id=key_id, today=today)
    return sign_key_v3(
        seed32, tier, machine_code, expires_yyyymmdd=expires_yyyymmdd,
        days=days, key_id=key_id, today=today)


# --- Carga de la semilla privada (fuera del repo) ------------------------------

def load_seed(path: str) -> bytes:
    """Lee la semilla desde un archivo: 32 bytes crudos, 64 hex o 44 base64."""
    with open(path, "rb") as fh:
        raw = fh.read()
    text = raw.strip()
    if len(text) == 64:
        try:
            return bytes.fromhex(text.decode("ascii"))
        except Exception:
            pass
    if len(text) == 44:
        try:
            decoded = base64.b64decode(text, validate=True)
            if len(decoded) == 32:
                return decoded
        except (binascii.Error, ValueError):
            pass
    if len(raw) == 32:
        return raw
    raise ValueError(
        "El archivo de semilla debe contener 32 bytes crudos, "
        "64 caracteres hex o 44 caracteres base64"
    )


# Alias corto usado por la CLI.
_load_seed = load_seed


def _seed_from_args(privkey_path: str | None) -> bytes:
    path = privkey_path or os.environ.get("AUTOCARTA_ED25519_PRIVKEY_FILE")
    if not path:
        raise ValueError(
            "Falta la semilla privada: pasa --privkey <ruta> o define "
            "AUTOCARTA_ED25519_PRIVKEY_FILE (o crea una con --generate-keypair)"
        )
    return load_seed(path)


def write_default_bank(
    out_path: str,
    seed32: bytes | None = None,
    fmt: str = "v3",
    machine_code: str = "ANY00000",
    privkey_path: str | None = None,
) -> str:
    if seed32 is None:
        seed32 = _seed_from_args(privkey_path)
    today = datetime.date.today()
    sections = [
        ("PRUEBA RÁPIDA — 7 DÍAS (para demos o amigos)", "EVAL", 7, 10),
        ("PRUEBA EXTENDIDA — 15 DÍAS", "EVAL", 15, 10),
        ("EVALUACIÓN / MES — 30 DÍAS", "FULL", 30, 10),
        ("TRIMESTRAL — 90 DÍAS", "FULL", 90, 5),
        ("ANUAL — 365 DÍAS", "FULL", 365, 5),
        ("PERMANENTE — SIN VENCIMIENTO (uso interno / confianza)", "PERM", None, 3),
    ]
    lines = [
        "======================================================================",
        "  AUTOCARTA — BANCO PRIVADO DE CLAVES DE ACTIVACIÓN (OFFLINE)",
        f"  Generado el: {today.isoformat()}",
        "  CONFIDENCIAL: sube este .txt a tu Drive privado; NO lo incluyas en el .zip",
        "======================================================================",
        "",
        "Cómo entregar una clave desde tu celular / Drive:",
        "  1. Copia una clave sin marcar [ ] de la vigencia que quieras.",
        "  2. Mándasela por WhatsApp junto con el .zip versionado (AutoCarta_v<VERSION>_<fecha>.zip).",
        "  3. Marca [x] con el nombre de la persona y fecha para llevar control.",
        "",
    ]
    if str(fmt).lower() != "v2" and _normalize_machine_code(machine_code) == "ANY00000":
        lines += [
            "  ADVERTENCIA: claves UNIVERSALES (ANY00000). Sirven en CUALQUIER equipo;",
            "  trata este banco como dinero en efectivo y no lo compartas.",
            "",
        ]
    seen: set[str] = set()
    for title, tier, days, count in sections:
        if tier == "PERM":
            exp_note = "Sin fecha de vencimiento"
        else:
            exp_date = (today + datetime.timedelta(days=days)).isoformat()
            exp_note = f"Vence el {exp_date}"
        lines.append(f"--- {title} ({exp_note}) ---")
        for i in range(1, count + 1):
            while True:
                k = _sign(seed32, fmt, tier, machine_code, days=days, today=today)
                if k not in seen:
                    seen.add(k)
                    break
            lines.append(f"  [ ] {i:02d}. {k}   | Asignada a: ")
        lines.append("")

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    return out_path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Generador privado de claves offline AutoCarta")
    ap.add_argument("--bank", default=None, help="Ruta del .txt para generar el banco completo de claves")
    ap.add_argument("--tier", choices=("EVAL", "FULL", "PERM"), default="EVAL")
    ap.add_argument("--days", type=int, default=15)
    ap.add_argument("--count", type=int, default=5)
    ap.add_argument("--generate-keypair", default=None, metavar="RUTA",
                    help="Crea una semilla nueva (base64) en la ruta externa indicada")
    ap.add_argument("--privkey", default=None, metavar="RUTA",
                    help="Archivo con la semilla (32 bytes, 64 hex o 44 base64)")
    ap.add_argument("--machine", default="ANY00000",
                    help="Código de equipo XXXX-XXXX / XXXXXXXX o ANY00000 (v3)")
    ap.add_argument("--format", choices=("v3", "v2"), default="v3",
                    help="Formato de clave a firmar (default v3)")
    args = ap.parse_args(argv)

    if args.generate_keypair:
        seed = secrets.token_bytes(32)
        parent = os.path.dirname(os.path.abspath(args.generate_keypair))
        os.makedirs(parent, exist_ok=True)
        with open(args.generate_keypair, "w", encoding="utf-8") as fh:
            fh.write(base64.b64encode(seed).decode("ascii") + "\n")
        public_b64 = base64.b64encode(ed25519_public_key(seed)).decode("ascii")
        print(f'_PUBLIC_KEY_B64 = "{public_b64}"')
        return 0

    try:
        seed = _seed_from_args(args.privkey)
    except (OSError, ValueError) as exc:
        ap.error(str(exc))

    if args.bank:
        p = write_default_bank(
            args.bank, seed32=seed, fmt=args.format, machine_code=args.machine)
        print(f"Banco generado: {p}")
        return 0

    for _ in range(max(1, args.count)):
        print(_sign(seed, args.format, args.tier, args.machine, days=args.days))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
