"""Licenciamiento offline por clave firmada (Ed25519, 0 internet, 0 admin).

Formatos de clave aceptados:

- v3 (actual, ligada a equipo)::
      AC3-<TIER>-<YYYYMMDD>-<MACH8>-<ID4>-<SIG103>
  MACH8 es el código de equipo (8 hex) o ``ANY00000`` para cualquier equipo.
  SIG103 es la firma Ed25519 en Base32 sin relleno sobre
  ``"AC3|TIER|YYYYMMDD|MACH8|ID4"``.

- v2 (Ed25519, sin ligadura de equipo)::
      AC2-<TIER>-<YYYYMMDD>-<ID4>-<SIG103>

- v1 (HMAC, heredada): rechazada por defecto; solo con ``allow_v1=True``.

TIER: EVAL (evaluación) | FULL (temporal) | PERM (permanente, vence 99991231).

Activación: se exige clave en distribuciones comerciales. La bandera de
compilación ``autocarta/_build_flags.REQUIRE_LICENSE`` (inyectada al empaquetar)
la impone de forma ineludible; en desarrollo manda la variable
``AUTOCARTA_REQUIRE_LICENSE`` y el centinela ``.license_required``.
"""
from __future__ import annotations

import base64
import ctypes
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import uuid
from pathlib import Path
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

# Claves v3 (Ed25519, ligadas a equipo): AC3-TIER-AAAAMMDD-MACH8-ID4-<103 base32>
_KEY3_RE = re.compile(
    r"^AC3-(EVAL|FULL|PERM)-(\d{8})-([0-9A-F]{8}|ANY00000)-([0-9A-F]{4})-([A-Z2-7]{103})$"
)
# Claves v2 (Ed25519, actuales): AC2-TIER-AAAAMMDD-XXXX-<103 chars base32>
_KEY2_RE = re.compile(r"^AC2-(EVAL|FULL|PERM)-(\d{8})-([0-9A-F]{4})-([A-Z2-7]{103})$")
# Claves v1 (HMAC, heredadas). Solo se aceptan con allow_v1=True explícito.
_ALLOW_V1 = False

_MACH_ANY = "ANY00000"
_MACHINE_CODE_CACHE: str | None = None

# Bandera horneada en el modulo: build_portable_psf.py la parchea a True en
# los builds comerciales ANTES de compilar; no se puede apagar por entorno.
_BAKED_REQUIRE_LICENSE = False


def _decode_sig_b32(sig_b32: str) -> bytes | None:
    try:
        pad = "=" * (-len(sig_b32) % 8)
        return base64.b32decode(sig_b32 + pad)
    except Exception:
        return None


def _sig_b32(sig_bytes: bytes) -> str:
    return base64.b32encode(sig_bytes).decode("ascii").rstrip("=")


def _verify_v2(tier: str, yyyymmdd: str, key_id: str, sig_b32: str) -> bool:
    """Verifica la firma Ed25519 de una clave v2."""
    sig = _decode_sig_b32(sig_b32)
    if sig is None or _sig_b32(sig) != sig_b32:
        return False
    mensaje = f"AC2|{tier}|{yyyymmdd}|{key_id}".encode("ascii")
    return bool(_ed25519_verify(_PUBLIC_KEY, mensaje, sig))


def _verify_v3(tier: str, yyyymmdd: str, mach8: str, key_id: str, sig_b32: str) -> bool:
    """Verifica la firma Ed25519 de una clave v3."""
    sig = _decode_sig_b32(sig_b32)
    if sig is None or _sig_b32(sig) != sig_b32:
        return False
    mensaje = f"AC3|{tier}|{yyyymmdd}|{mach8}|{key_id}".encode("ascii")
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
_CLOCK_FILENAME = ".ac_clock.dat"


def _compute_sig(tier: str, yyyymmdd: str, key_id: str) -> str:
    payload = f"AC|{tier}|{yyyymmdd}|{key_id}".encode("ascii")
    return hmac.new(_SECRET, payload, hashlib.sha256).hexdigest()[:12].upper()


def _state_mac(
    key: str,
    activated_at: str,
    last_seen: str,
    machine_code: str | None = None,
) -> str:
    """MAC del estado guardado. Con ``machine_code`` liga el estado al equipo;
    sin él se conserva la fórmula heredada (``license.json`` antiguos)."""
    if machine_code:
        payload = f"STATE|{key}|{activated_at}|{last_seen}|{machine_code}".encode("ascii")
    else:
        payload = f"STATE|{key}|{activated_at}|{last_seen}".encode("ascii")
    return hmac.new(_SECRET, payload, hashlib.sha256).hexdigest()[:16].upper()


# ---------------------------------------------------------------------------
# Código de equipo (machine binding, solo lectura)
# ---------------------------------------------------------------------------

def normalize_machine_code(raw: str) -> str:
    """Quita guiones y espacios, y pasa a mayúsculas."""
    return re.sub(r"[\s\-_]+", "", str(raw or "")).upper()


def format_machine_code(code: str) -> str:
    """``A4F29C1B`` -> ``A4F2-9C1B`` (fácil de dictar por WhatsApp)."""
    cleaned = normalize_machine_code(code)
    if len(cleaned) == 8:
        return f"{cleaned[:4]}-{cleaned[4:]}"
    return cleaned


def _read_machine_guid() -> str | None:
    """Lee MachineGuid del Registro con permiso de solo lectura (KEY_READ)."""
    try:
        import winreg

        handle = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
            0,
            winreg.KEY_READ,
        )
        try:
            value, _kind = winreg.QueryValueEx(handle, "MachineGuid")
            return str(value) if value else None
        finally:
            winreg.CloseKey(handle)
    except Exception:
        return None


def _read_volume_serial() -> str | None:
    """Serial del volumen del sistema (SystemDrive) vía API de Windows (solo lectura)."""
    try:
        if sys.platform != "win32":
            return None
        drive = (os.environ.get("SystemDrive") or "").strip().rstrip("\\/")
        root = (drive + os.sep) if drive else ("C" + ":" + os.sep)
        serial = ctypes.c_ulong(0)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(root),
            None,
            0,
            ctypes.byref(serial),
            None,
            None,
            None,
            None,
        )
        if ok:
            return str(serial.value)
        return None
    except Exception:
        return None


def get_machine_code() -> str:
    """Código de equipo determinista: 8 hex mayúsculas. Se cachea tras el
    primer cálculo. Combina MachineGuid + serial de disco; si algo falla
    (o no es Windows) usa el nodo MAC de ``uuid`` como respaldo."""
    global _MACHINE_CODE_CACHE
    if _MACHINE_CODE_CACHE:
        return _MACHINE_CODE_CACHE
    guid = _read_machine_guid() or str(uuid.getnode())
    serial = _read_volume_serial() or str(uuid.getnode())
    digest = hashlib.sha256(f"AC3-HW|{guid}|{serial}".encode("utf-8")).hexdigest()
    _MACHINE_CODE_CACHE = digest[:8].upper()
    return _MACHINE_CODE_CACHE


# ---------------------------------------------------------------------------
# Bandera de compilación anti-bypass
# ---------------------------------------------------------------------------

def _build_requires_license() -> bool:
    """True si este build exige licencia sin remedio.

    Orden: bandera horneada -> ``_build_flags.REQUIRE_LICENSE`` (con cierre
    hermético en builds empaquetados: si ``_build_flags`` falta o llegó como
    ``.py`` suelto junto al ``.pyc``, se exige licencia igual).
    """
    if _BAKED_REQUIRE_LICENSE:
        return True
    is_packaged = str(
        getattr(sys.modules.get(__name__), "__file__", "") or __file__
    ).lower().endswith((".pyc", ".pyd"))
    try:
        try:
            from . import _build_flags
        except Exception:
            import autocarta._build_flags as _build_flags  # type: ignore
        _registered = sys.modules.get("autocarta._build_flags", _build_flags)
        if _registered is None:
            raise ImportError("_build_flags deshabilitado en sys.modules")
        _build_flags = _registered
    except Exception:
        return True if is_packaged else False
    if is_packaged and str(getattr(_build_flags, "__file__", "")).lower().endswith(".py"):
        return True
    return bool(getattr(_build_flags, "REQUIRE_LICENSE", False))


# ---------------------------------------------------------------------------
# Reloj sombra anti-rollback (high-water mark)
# ---------------------------------------------------------------------------

def _clock_mac(last_seen_iso: str) -> str:
    payload = f"CLOCK|{last_seen_iso}".encode("ascii")
    return hmac.new(_SECRET, payload, hashlib.sha256).hexdigest()[:16].upper()


def _clock_file(workspace_dir: str) -> str:
    return os.path.join(
        os.path.abspath(str(workspace_dir)), "data", _CLOCK_FILENAME)


def _localappdata_clock_file() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(base, "AutoCarta", _CLOCK_FILENAME)


def _is_temp_workspace(workspace_dir: str) -> bool:
    """True si el workspace vive dentro de la carpeta temporal del sistema."""
    try:
        resolved = Path(str(workspace_dir)).resolve()
    except Exception:
        return False
    try:
        tmp = Path(tempfile.gettempdir()).resolve()
        return resolved == tmp or tmp in resolved.parents
    except Exception:
        return False


def _should_use_shadow_mirror(workspace_dir: str) -> bool:
    """True si se usa el espejo ``%LOCALAPPDATA%\\AutoCarta`` del reloj sombra.

    Solo se omite dentro de la carpeta temporal del sistema, o en desarrollo
    bajo pytest (para no ensuciar el espejo real). Un build comercial NUNCA
    omite el espejo por el nombre de una carpeta.
    """
    if _is_temp_workspace(str(workspace_dir)):
        return False
    if not _build_requires_license() and os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def _read_clock_file(path: str) -> datetime.date | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        last_seen = str(data.get("last_seen") or "")
        mac = str(data.get("mac") or "")
        if not last_seen or not hmac.compare_digest(mac, _clock_mac(last_seen)):
            return None
        return datetime.date.fromisoformat(last_seen)
    except Exception:
        return None


def _read_shadow_last_seen(workspace_dir: str) -> datetime.date | None:
    """Fecha más alta jamás vista (reloj sombra). Considera el archivo del
    workspace y, fuera de carpetas temp/de pruebas, el espejo en
    ``%LOCALAPPDATA%\\AutoCarta``. None si no hay registro válido."""
    candidates: list[datetime.date] = []
    if workspace_dir:
        found = _read_clock_file(_clock_file(str(workspace_dir)))
        if found is not None:
            candidates.append(found)
        if _should_use_shadow_mirror(str(workspace_dir)):
            found = _read_clock_file(_localappdata_clock_file())
            if found is not None:
                candidates.append(found)
    return max(candidates) if candidates else None


def _write_clock_file(path: str, last_seen_iso: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {"last_seen": last_seen_iso, "mac": _clock_mac(last_seen_iso)}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _write_shadow_last_seen(workspace_dir: str, last_seen_iso: str) -> None:
    """Sube la marca de agua sin bajarla nunca. El espejo en LOCALAPPDATA
    solo se escribe fuera de temporales/de pruebas y nunca rompe la llamada."""
    try:
        new_date = datetime.date.fromisoformat(last_seen_iso)
    except (ValueError, TypeError):
        return
    existing = _read_shadow_last_seen(workspace_dir)
    effective = max(existing, new_date) if existing is not None else new_date
    effective_iso = effective.isoformat()
    try:
        _write_clock_file(_clock_file(str(workspace_dir)), effective_iso)
    except OSError:
        pass
    if _should_use_shadow_mirror(str(workspace_dir)):
        try:
            _write_clock_file(_localappdata_clock_file(), effective_iso)
        except OSError:
            pass


# Alias con el nombre usado en la auditoría defensiva.
_write_shadow_clock = _write_shadow_last_seen


# ---------------------------------------------------------------------------
# Claves: normalización, máscara, generación v1 y verificación v1/v2/v3
# ---------------------------------------------------------------------------

def normalize_key(raw: str) -> str:
    """Limpia espacios, saltos de línea y normaliza a mayúsculas."""
    cleaned = re.sub(r"[\s\u200b\ufeff]+", "", str(raw or "")).upper()
    cleaned = cleaned.replace("—", "-").replace("–", "-")
    return cleaned


def mask_key(key: str) -> str:
    """Oculta la firma para mostrar la clave en pantalla sin exponerla entera."""
    parts = normalize_key(key).split("-")
    if len(parts) == 6:
        return f"{parts[0]}-{parts[1]}-{parts[2]}-{parts[3]}-{parts[4]}-••••••••••••"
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
    machine_code: str | None = None,
) -> dict[str, Any]:
    """Valida sintaxis, firma criptográfica y fecha de vencimiento de una clave."""
    key = normalize_key(raw_key)
    use_v1 = _ALLOW_V1 if allow_v1 is None else bool(allow_v1)
    key_version = 1
    machine_bound = False
    key_machine: str | None = None

    if key.startswith("AC3-"):
        key_version = 3
        m3 = _KEY3_RE.match(key)
        if not m3:
            return {
                "ok": False,
                "status": "invalid",
                "error": (
                    "Formato de clave inválido. Debe empezar con AC3- y tener "
                    "6 bloques separados por guiones."
                ),
            }
        tier, exp_str, mach8, key_id, sig = m3.groups()
        key_machine = mach8
        machine_bound = mach8 != _MACH_ANY
        if not _verify_v3(tier, exp_str, mach8, key_id, sig):
            return {
                "ok": False,
                "status": "invalid",
                "error": (
                    "Clave de acceso incorrecta: la firma no corresponde. "
                    "Revisa que esté completa y sin espacios."
                ),
            }
        if machine_bound:
            local_mach = normalize_machine_code(machine_code or get_machine_code())
            if mach8 != local_mach:
                return {
                    "ok": False,
                    "status": "wrong_machine",
                    "machine_code": local_mach,
                    "key_machine": mach8,
                    "error": (
                        "Esta clave pertenece a otro equipo. "
                        f"Tu código de equipo es {format_machine_code(local_mach)}."
                    ),
                }
    elif key.startswith("AC2-"):
        key_version = 2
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

    extra: dict[str, Any] = {"key_version": key_version, "machine_bound": machine_bound}
    if key_version == 3:
        extra["key_machine"] = key_machine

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
            **extra,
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
        months = ("enero", "febrero", "marzo", "abril", "mayo", "junio",
                  "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre")
        expiry_label = f"{exp_date.day} de {months[exp_date.month - 1]} de {exp_date.year}"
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
                f"Esta clave venció el {expiry_label}. "
                "Solicita una nueva clave para continuar usando AutoCarta."
            ),
            **extra,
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
        **extra,
    }


def is_license_required(workspace_dir: str | None = None) -> bool:
    """Determina si esta instalación exige clave de activación.

    Prioridad: (1) bandera de build comercial — ineludible; (2) centinela
    ``.license_required`` — NO lo apaga ``AUTOCARTA_REQUIRE_LICENSE=0``;
    (3) variable ``AUTOCARTA_REQUIRE_LICENSE``; (4) sin exigencia.
    """
    if _build_requires_license():
        return True
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = [os.path.join(pkg_parent, _SENTINEL_NAME)]
    if workspace_dir:
        ws = os.path.abspath(str(workspace_dir))
        candidates.append(os.path.join(ws, "app", _SENTINEL_NAME))
        candidates.append(os.path.join(ws, _SENTINEL_NAME))
    if any(os.path.isfile(p) for p in candidates):
        return True
    env = os.environ.get("AUTOCARTA_REQUIRE_LICENSE", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    return False


def _license_file(workspace_dir: str) -> str:
    return os.path.join(os.path.abspath(str(workspace_dir)), "data", _LICENSE_FILENAME)


def _write_license_state(
    path: str,
    key: str,
    activated_at: str,
    last_seen: str,
    machine_code: str | None = None,
) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload: dict[str, Any] = {
        "key": key,
        "activated_at": activated_at,
        "last_seen": last_seen,
        "mac": _state_mac(key, activated_at, last_seen, machine_code),
    }
    if machine_code:
        payload["machine_code"] = normalize_machine_code(machine_code)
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
    local_mach = normalize_machine_code(get_machine_code())
    machine_extra = {
        "machine_code": local_mach,
        "machine_code_display": format_machine_code(local_mach),
    }
    shadow_last_seen = _read_shadow_last_seen(workspace_dir)

    if not os.path.isfile(path):
        if shadow_last_seen is not None and ref < shadow_last_seen:
            return {
                "ok": True,
                "required": required,
                "active": False,
                "licensed": False,
                "status": "clock_tampered",
                "tier": None,
                "tier_label": None,
                "key_id": None,
                "masked_key": None,
                "expires_at": None,
                "days_left": 0,
                "permanent": False,
                "error": (
                    "La fecha del sistema es anterior al último uso registrado "
                    f"({shadow_last_seen.isoformat()}). Corrige el reloj de "
                    "Windows o ingresa una nueva clave."
                ),
                **machine_extra,
            }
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
            **machine_extra,
        }

    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        key = str(data.get("key") or "")
        activated_at = str(data.get("activated_at") or "")
        last_seen = str(data.get("last_seen") or "")
        mac = str(data.get("mac") or "")
        stored_mach_raw = str(data.get("machine_code") or "")
        stored_mach = normalize_machine_code(stored_mach_raw) if stored_mach_raw else None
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
            **machine_extra,
        }

    expected_mac = _state_mac(key, activated_at, last_seen, stored_mach)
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
            "error": "No pudimos verificar el registro de licencia. Ingresa tu clave de nuevo.",
            **machine_extra,
        }

    # Copiar license.json a otro equipo: el equipo guardado ya no coincide.
    if stored_mach and stored_mach != local_mach:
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
            "error": "No pudimos verificar el registro de licencia. Ingresa tu clave de nuevo.",
            **machine_extra,
        }

    # Anti-rollback básico del reloj, reforzado con el reloj sombra.
    high_water: datetime.date | None = None
    if last_seen:
        try:
            high_water = datetime.date.fromisoformat(last_seen)
        except ValueError:
            high_water = None
    if shadow_last_seen is not None:
        high_water = (
            max(high_water, shadow_last_seen) if high_water is not None else shadow_last_seen
        )
    if high_water is not None and ref < high_water:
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
                f"({high_water.isoformat()}). Corrige el reloj de Windows o "
                "ingresa una nueva clave."
            ),
            **machine_extra,
        }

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
            **machine_extra,
        }

    # Avanzar last_seen si cambió el día (sin fallar si el disco estuviera RO)
    if ref_iso > last_seen:
        try:
            _write_license_state(
                path, key, activated_at or ref_iso, ref_iso, machine_code=stored_mach)
        except OSError:
            pass
    try:
        _write_shadow_last_seen(str(workspace_dir), ref_iso)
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
        **machine_extra,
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
    shadow_last_seen = _read_shadow_last_seen(str(workspace_dir))
    if shadow_last_seen is not None and ref < shadow_last_seen:
        return {
            "ok": False,
            "status": "clock_tampered",
            "error": (
                "La fecha del sistema es anterior al último uso registrado "
                f"({shadow_last_seen.isoformat()}). Corrige el reloj de "
                "Windows o ingresa una nueva clave."
            ),
            "expires_at": ver.get("expires_at"),
        }
    ref_iso = ref.isoformat()
    _write_license_state(
        _license_file(workspace_dir), ver["key"], ref_iso, ref_iso,
        machine_code=get_machine_code())
    try:
        _write_shadow_last_seen(str(workspace_dir), ref_iso)
    except OSError:
        pass
    return get_license_status(workspace_dir, require=require, today=ref)


def deactivate_license(workspace_dir: str, require: bool | None = None) -> dict[str, Any]:
    """Elimina la licencia guardada en el workspace (para cambiar de clave).

    Solo borra ``license.json``; el reloj sombra ``.ac_clock.dat`` se conserva
    a propósito para que retroceder el reloj no resucite licencias viejas.
    """
    path = _license_file(workspace_dir)
    if os.path.isfile(path):
        os.remove(path)
    return get_license_status(workspace_dir, require=require)
