"""Licenciamiento offline por clave firmada (HMAC-SHA256, 0 internet, 0 admin).

Formato de clave (fácil de copiar desde WhatsApp o un .txt en Drive):
    AC-<TIER>-<YYYYMMDD>-<ID4>-<SIG12>

Donde:
    TIER     : EVAL (evaluación) | FULL (licencia temporal) | PERM (permanente)
    YYYYMMDD : fecha de vencimiento inclusiva (99991231 para PERM)
    ID4      : identificador único de 4 hex chars para rastrear a quién se dio
    SIG12    : 12 hex chars de HMAC-SHA256 sobre "AC|TIER|YYYYMMDD|ID4"

Activación:
    Se activa automáticamente en distribuciones portables que incluyen el archivo
    centinela ``.license_required`` (junto a ``app/``) o cuando se define la
    variable de entorno ``AUTOCARTA_REQUIRE_LICENSE=1``. En entorno de desarrollo
    y pruebas unitarias existentes no bloquea salvo que se active explícitamente.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
from typing import Any

try:  # verificador Ed25519 en Python puro, sin dependencias
    from .ed25519_verify import verify as _ed25519_verify
except Exception:  # pragma: no cover - carga directa del archivo
    try:
        from autocarta.ed25519_verify import verify as _ed25519_verify
    except Exception:
        import importlib.util as _ilu
        import pathlib as _pl

        _spec = _ilu.spec_from_file_location(
            "_edv", _pl.Path(__file__).with_name("ed25519_verify.py"))
        _mod = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _ed25519_verify = _mod.verify

# Llave PÚBLICA Ed25519 del autor. Con ella solo se verifica: no permite firmar.
# La llave privada se conserva fuera del repositorio.
_PUBLIC_KEY_B64 = "tGmTolL9XZIUYy+LFP2Aj/l14PveQ2w9HZIaIHgq6ZQ="
_PUBLIC_KEY = base64.b64decode(_PUBLIC_KEY_B64)

# Claves v2 (Ed25519, actuales): AC2-TIER-AAAAMMDD-XXXX-<103 chars base32>
_KEY2_RE = re.compile(r"^AC2-(EVAL|FULL|PERM)-(\d{8})-([0-9A-F]{4})-([A-Z2-7]{103})$")
# Claves v1 (HMAC, heredadas). Solo se aceptan con allow_v1=True explícito.
_ALLOW_V1 = False


def _verify_v2(tier: str, yyyymmdd: str, key_id: str, sig_b32: str) -> bool:
    """Verifica la firma Ed25519 de una clave v2."""
    try:
        pad = "=" * (-len(sig_b32) % 8)
        sig = base64.b32decode(sig_b32 + pad)
    except Exception:
        return False
    mensaje = f"AC2|{tier}|{yyyymmdd}|{key_id}".encode("ascii")
    return bool(_ed25519_verify(_PUBLIC_KEY, mensaje, sig))


# Secreto dividido en fragmentos para firma HMAC-SHA256 offline.
_K_PARTS = (
    b"ac2026-gcp-menu-",
    b"f9d4a71c3b8e502a-",
    b"offline-key-v1!",
)
_SECRET = b"".join(_K_PARTS)

_VALID_TIERS = {
    "EVAL": "Evaluación",
    "FULL": "Licencia completa",
    "PERM": "Permanente",
}
_KEY_RE = re.compile(
    r"^AC-(EVAL|FULL|PERM)-(\d{8})-([0-9A-F]{4})-([0-9A-F]{12})$"
)
_LICENSE_FILENAME = "license.json"
_SENTINEL_NAME = ".license_required"


def _compute_sig(tier: str, yyyymmdd: str, key_id: str) -> str:
    payload = f"AC|{tier}|{yyyymmdd}|{key_id}".encode("ascii")
    return hmac.new(_SECRET, payload, hashlib.sha256).hexdigest()[:12].upper()


def _state_mac(key: str, activated_at: str, last_seen: str) -> str:
    payload = f"STATE|{key}|{activated_at}|{last_seen}".encode("ascii")
    return hmac.new(_SECRET, payload, hashlib.sha256).hexdigest()[:16].upper()


def normalize_key(raw: str) -> str:
    """Limpia espacios, saltos de línea y normaliza a mayúsculas."""
    cleaned = re.sub(r"[\s\u200b\ufeff]+", "", str(raw or "")).upper()
    cleaned = cleaned.replace("—", "-").replace("–", "-")
    return cleaned


def mask_key(key: str) -> str:
    """Oculta la firma para mostrar la clave en pantalla sin exponerla entera."""
    parts = normalize_key(key).split("-")
    if len(parts) == 5:
        return f"{parts[0]}-{parts[1]}-{parts[2]}-{parts[3]}-••••••••••••"
    return "••••••••"


def generate_key(
    tier: str = "EVAL",
    expires_yyyymmdd: str | None = None,
    days: int | None = None,
    key_id: str | None = None,
    today: datetime.date | None = None,
) -> str:
    """Genera una clave offline firmada."""
    t = str(tier or "EVAL").strip().upper()
    if t not in _VALID_TIERS:
        raise ValueError(f"Tier inválido: {tier!r} (usa EVAL, FULL o PERM)")
    if t == "PERM":
        exp = "99991231"
    elif expires_yyyymmdd:
        exp = str(expires_yyyymmdd).replace("-", "").strip()
        datetime.datetime.strptime(exp, "%Y%m%d")
    else:
        base = today or datetime.date.today()
        n_days = int(days if days is not None else 15)
        if n_days < 0:
            raise ValueError("days debe ser >= 0")
        exp = (base + datetime.timedelta(days=n_days)).strftime("%Y%m%d")
    kid = (str(key_id).upper() if key_id else secrets.token_hex(2).upper())
    if not re.fullmatch(r"[0-9A-F]{4}", kid):
        raise ValueError("key_id debe ser 4 caracteres hexadecimales")
    sig = _compute_sig(t, exp, kid)
    return f"AC-{t}-{exp}-{kid}-{sig}"


def parse_and_verify_key(
    raw_key: str,
    today: datetime.date | None = None,
    allow_v1: bool | None = None,
) -> dict[str, Any]:
    """Valida sintaxis, firma criptográfica y fecha de vencimiento de una clave."""
    key = normalize_key(raw_key)
    use_v1 = _ALLOW_V1 if allow_v1 is None else bool(allow_v1)

    if key.startswith("AC2-"):
        m2 = _KEY2_RE.match(key)
        if not m2:
            return {
                "ok": False,
                "status": "invalid",
                "error": (
                    "Formato de clave inválido. Debe empezar con AC2- y tener "
                    "5 bloques separados por guiones."
                ),
            }
        tier, exp_str, key_id, sig = m2.groups()
        if not _verify_v2(tier, exp_str, key_id, sig):
            return {
                "ok": False,
                "status": "invalid",
                "error": (
                    "Clave de acceso incorrecta: la firma no corresponde. "
                    "Revisa que esté completa y sin espacios."
                ),
            }
        # fin de la rama v2
    else:
        m = _KEY_RE.match(key)
        if not m:
            return {
                "ok": False,
                "status": "invalid",
                "error": (
                    "Formato de clave inválido. Debe verse como "
                    "AC2-EVAL-AAAAMMDD-XXXX-<firma>."
                ),
            }
        if not use_v1:
            return {
                "ok": False,
                "valid": False,
                "status": "retired",
                "error": (
                    "Esta clave v1 (AC-...) ya no es aceptada. "
                    "Usa una clave oficial v2 firmada (AC2-...)."
                ),
            }
        tier, exp_str, key_id, sig = m.groups()
        expected = _compute_sig(tier, exp_str, key_id)
        if not hmac.compare_digest(sig, expected):
            return {
                "ok": False,
                "status": "invalid",
                "error": "Clave de acceso incorrecta. Revisa que no falte ningún carácter.",
            }

    if tier == "PERM" and exp_str == "99991231":
        return {
            "ok": True,
            "status": "active",
            "key": key,
            "masked_key": mask_key(key),
            "tier": tier,
            "tier_label": _VALID_TIERS[tier],
            "key_id": key_id,
            "expires_at": None,
            "days_left": None,
            "permanent": True,
        }

    try:
        exp_date = datetime.datetime.strptime(exp_str, "%Y%m%d").date()
    except ValueError:
        return {
            "ok": False,
            "status": "invalid",
            "error": "Fecha de vencimiento inválida en la clave.",
        }

    ref = today or datetime.date.today()
    days_left = (exp_date - ref).days
    exp_iso = exp_date.isoformat()
    if days_left < 0:
        return {
            "ok": False,
            "status": "expired",
            "key": key,
            "masked_key": mask_key(key),
            "tier": tier,
            "tier_label": _VALID_TIERS[tier],
            "key_id": key_id,
            "expires_at": exp_iso,
            "days_left": 0,
            "permanent": False,
            "error": (
                f"Esta clave venció el {exp_iso}. "
                "Solicita una nueva clave para continuar usando AutoCarta."
            ),
        }

    return {
        "ok": True,
        "status": "active",
        "key": key,
        "masked_key": mask_key(key),
        "tier": tier,
        "tier_label": _VALID_TIERS[tier],
        "key_id": key_id,
        "expires_at": exp_iso,
        "days_left": days_left,
        "permanent": False,
    }


def is_license_required(workspace_dir: str | None = None) -> bool:
    """Determina si esta instalación exige clave de activación."""
    env = os.environ.get("AUTOCARTA_REQUIRE_LICENSE", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = [os.path.join(pkg_parent, _SENTINEL_NAME)]
    if workspace_dir:
        ws = os.path.abspath(str(workspace_dir))
        candidates.append(os.path.join(ws, "app", _SENTINEL_NAME))
        candidates.append(os.path.join(ws, _SENTINEL_NAME))
    return any(os.path.isfile(p) for p in candidates)


def _license_file(workspace_dir: str) -> str:
    return os.path.join(os.path.abspath(str(workspace_dir)), "data", _LICENSE_FILENAME)


def _write_license_state(path: str, key: str, activated_at: str, last_seen: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "key": key,
        "activated_at": activated_at,
        "last_seen": last_seen,
        "mac": _state_mac(key, activated_at, last_seen),
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def get_license_status(
    workspace_dir: str,
    require: bool | None = None,
    today: datetime.date | None = None,
) -> dict[str, Any]:
    """Devuelve el estado actual de licencia en ``workspace_dir``."""
    required = is_license_required(workspace_dir) if require is None else bool(require)
    ref = today or datetime.date.today()
    ref_iso = ref.isoformat()
    path = _license_file(workspace_dir)

    if not os.path.isfile(path):
        return {
            "ok": True,
            "required": required,
            "active": not required,
            "licensed": False,
            "status": "missing" if required else "dev_bypass",
            "tier": None,
            "tier_label": None,
            "key_id": None,
            "masked_key": None,
            "expires_at": None,
            "days_left": None,
            "permanent": False,
            "error": "Ingresa tu clave de acceso para activar AutoCarta." if required else None,
        }

    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        key = str(data.get("key") or "")
        activated_at = str(data.get("activated_at") or "")
        last_seen = str(data.get("last_seen") or "")
        mac = str(data.get("mac") or "")
    except Exception:
        return {
            "ok": True,
            "required": required,
            "active": not required,
            "licensed": False,
            "status": "invalid",
            "tier": None,
            "tier_label": None,
            "key_id": None,
            "masked_key": None,
            "expires_at": None,
            "days_left": None,
            "permanent": False,
            "error": "Archivo de licencia dañado. Ingresa tu clave de nuevo.",
        }

    expected_mac = _state_mac(key, activated_at, last_seen)
    if not hmac.compare_digest(mac, expected_mac):
        return {
            "ok": True,
            "required": required,
            "active": not required,
            "licensed": False,
            "status": "invalid",
            "tier": None,
            "tier_label": None,
            "key_id": None,
            "masked_key": mask_key(key),
            "expires_at": None,
            "days_left": None,
            "permanent": False,
            "error": "El registro de licencia fue alterado. Ingresa una clave válida.",
        }

    # Anti-rollback básico del reloj del sistema
    if last_seen:
        try:
            last_date = datetime.date.fromisoformat(last_seen)
            if ref < last_date:
                return {
                    "ok": True,
                    "required": required,
                    "active": not required,
                    "licensed": False,
                    "status": "clock_tampered",
                    "tier": None,
                    "tier_label": None,
                    "key_id": None,
                    "masked_key": mask_key(key),
                    "expires_at": None,
                    "days_left": 0,
                    "permanent": False,
                    "error": (
                        "La fecha del sistema es anterior al último uso registrado "
                        f"({last_seen}). Corrige el reloj de Windows o ingresa una nueva clave."
                    ),
                }
        except ValueError:
            pass

    ver = parse_and_verify_key(key, today=ref)
    if not ver["ok"]:
        return {
            "ok": True,
            "required": required,
            "active": not required,
            "licensed": False,
            "status": ver["status"],
            "tier": ver.get("tier"),
            "tier_label": ver.get("tier_label"),
            "key_id": ver.get("key_id"),
            "masked_key": ver.get("masked_key"),
            "expires_at": ver.get("expires_at"),
            "days_left": ver.get("days_left"),
            "permanent": False,
            "error": ver.get("error"),
        }

    # Avanzar last_seen si cambió el día (sin fallar si el disco estuviera RO)
    if ref_iso > last_seen:
        try:
            _write_license_state(path, key, activated_at or ref_iso, ref_iso)
        except OSError:
            pass

    return {
        "ok": True,
        "required": required,
        "active": True,
        "licensed": True,
        "status": "active",
        "tier": ver["tier"],
        "tier_label": ver["tier_label"],
        "key_id": ver["key_id"],
        "masked_key": ver["masked_key"],
        "expires_at": ver["expires_at"],
        "days_left": ver["days_left"],
        "permanent": ver["permanent"],
        "activated_at": activated_at,
        "error": None,
    }


def activate_license(
    workspace_dir: str,
    raw_key: str,
    require: bool | None = None,
    today: datetime.date | None = None,
) -> dict[str, Any]:
    """Valida y guarda una clave de activación en el workspace."""
    ref = today or datetime.date.today()
    ver = parse_and_verify_key(raw_key, today=ref)
    if not ver["ok"]:
        return {
            "ok": False,
            "status": ver["status"],
            "error": ver["error"],
            "expires_at": ver.get("expires_at"),
        }
    ref_iso = ref.isoformat()
    _write_license_state(_license_file(workspace_dir), ver["key"], ref_iso, ref_iso)
    return get_license_status(workspace_dir, require=require, today=ref)


def deactivate_license(workspace_dir: str, require: bool | None = None) -> dict[str, Any]:
    """Elimina la licencia guardada en el workspace (para cambiar de clave)."""
    path = _license_file(workspace_dir)
    if os.path.isfile(path):
        os.remove(path)
    return get_license_status(workspace_dir, require=require)
