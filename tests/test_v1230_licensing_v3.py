"""Pruebas de Commercial Licensing v3: build flag, Ed25519 puro, ligadura de
equipo, reloj sombra anti-rollback y copia de licencia a otro equipo."""
from __future__ import annotations

import base64
import datetime
import json
import os
import re
import sys
import types

import pytest

from autocarta import _build_flags
from autocarta import licensing
from autocarta.ed25519_verify import verify as ed25519_verify
from autocarta.scripts import keygen_private

_SEED = bytes(range(1, 33))
_TODAY = datetime.date(2026, 11, 22)
_MACH = "A4F29C1B"
_OTHER_MACH = "DEADBEEF"


@pytest.fixture
def pubkey(monkeypatch):
    public = keygen_private.ed25519_public_key(_SEED)
    monkeypatch.setattr(licensing, "_PUBLIC_KEY", public)
    return public


def _sign_v3(machine=_MACH, tier="FULL", days=365, today=_TODAY, key_id="ABCD"):
    return keygen_private.sign_key_v3(
        _SEED, tier, machine, days=days, key_id=key_id, today=today)


def test_build_flag_enforces_license_even_with_env_zero_and_no_sentinel(
        monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("AUTOCARTA_REQUIRE_LICENSE", "0")
    monkeypatch.setattr(_build_flags, "REQUIRE_LICENSE", True)
    assert licensing._build_requires_license() is True
    assert licensing.is_license_required(str(ws)) is True
    # Sin sentinel y con env=0, la bandera de compilación manda igual.
    status = licensing.get_license_status(str(ws), today=_TODAY)
    assert status["required"] is True
    assert status["active"] is False
    assert status["status"] == "missing"


def test_build_flag_off_preserves_env_logic(monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(_build_flags, "REQUIRE_LICENSE", False)
    monkeypatch.setenv("AUTOCARTA_REQUIRE_LICENSE", "0")
    assert licensing.is_license_required(str(ws)) is False
    monkeypatch.setenv("AUTOCARTA_REQUIRE_LICENSE", "1")
    assert licensing.is_license_required(str(ws)) is True


def test_machine_code_format_and_helpers():
    code = licensing.get_machine_code()
    assert re.fullmatch(r"[0-9A-F]{8}", code)
    assert licensing.get_machine_code() == code  # cacheado
    formatted = licensing.format_machine_code(code)
    assert re.fullmatch(r"[0-9A-F]{4}-[0-9A-F]{4}", formatted)
    assert licensing.normalize_machine_code(formatted) == code
    assert licensing.normalize_machine_code(" a4f2-9c1b ") == "A4F29C1B"
    assert licensing.format_machine_code("a4f29c1b") == "A4F2-9C1B"
    status_keys = {"machine_code", "machine_code_display"}
    st = licensing.get_license_status("no-existe-xyz", require=True, today=_TODAY)
    assert status_keys <= set(st)
    assert st["machine_code"] == code
    assert st["machine_code_display"] == formatted


def test_ed25519_pure_python_sign_and_verify(pubkey):
    assert len(pubkey) == 32
    message = b"AC3|FULL|20271122|A4F29C1B|ABCD"
    sig = keygen_private.ed25519_sign(_SEED, message)
    assert len(sig) == 64
    assert ed25519_verify(pubkey, message, sig) is True
    assert ed25519_verify(pubkey, message + b"!", sig) is False
    bad_seed_sig = keygen_private.ed25519_sign(bytes(32), message)
    assert ed25519_verify(pubkey, message, bad_seed_sig) is False


def test_sign_v3_and_v2_verify_with_licensing(pubkey):
    key3 = _sign_v3()
    parts = key3.split("-")
    assert len(parts) == 6 and parts[0] == "AC3"
    sig_b32 = parts[5]
    assert re.fullmatch(r"[A-Z2-7]{103}", sig_b32)
    sig = base64.b32decode(sig_b32 + "=" * (-len(sig_b32) % 8))
    msg = f"AC3|{parts[1]}|{parts[2]}|{parts[3]}|{parts[4]}".encode("ascii")
    assert ed25519_verify(pubkey, msg, sig) is True

    ver3 = licensing.parse_and_verify_key(key3, today=_TODAY, machine_code=_MACH)
    assert ver3["ok"] is True
    assert ver3["key_version"] == 3
    assert ver3["machine_bound"] is True

    key2 = keygen_private.sign_key_v2(
        _SEED, "EVAL", days=10, key_id="ABCD", today=_TODAY)
    ver2 = licensing.parse_and_verify_key(key2, today=_TODAY)
    assert ver2["ok"] is True
    assert ver2["key_version"] == 2
    assert ver2["machine_bound"] is False

    assert licensing.mask_key(key3).startswith("AC3-FULL-")
    assert licensing.mask_key(key3).endswith("••••••••••••")


def test_v3_machine_binding(pubkey):
    key = _sign_v3()
    ok = licensing.parse_and_verify_key(key, today=_TODAY, machine_code=_MACH)
    assert ok["ok"] is True and ok["machine_bound"] is True

    ok_fmt = licensing.parse_and_verify_key(
        key, today=_TODAY, machine_code="a4f2-9c1b")
    assert ok_fmt["ok"] is True

    bad = licensing.parse_and_verify_key(
        key, today=_TODAY, machine_code=_OTHER_MACH)
    assert bad["ok"] is False
    assert bad["status"] == "wrong_machine"
    assert bad["machine_code"] == _OTHER_MACH
    assert bad["key_machine"] == _MACH
    assert "DEAD-BEEF" in bad["error"]

    any_key = _sign_v3(machine="ANY00000")
    for mach in (_MACH, _OTHER_MACH):
        ver = licensing.parse_and_verify_key(
            any_key, today=_TODAY, machine_code=mach)
        assert ver["ok"] is True
        assert ver["machine_bound"] is False

    # MACH8 alterado: la firma ya no corresponde (se verifica antes que el equipo)
    tampered = key.replace(f"-{_MACH}-", f"-{_OTHER_MACH}-", 1)
    res = licensing.parse_and_verify_key(
        tampered, today=_TODAY, machine_code=_OTHER_MACH)
    assert res["ok"] is False
    assert res["status"] == "invalid"


def test_v3_activation_and_wrong_machine_via_activate(pubkey, monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    key = _sign_v3()

    monkeypatch.setattr(licensing, "get_machine_code", lambda: _OTHER_MACH)
    rejected = licensing.activate_license(str(ws), key, require=True, today=_TODAY)
    assert rejected["ok"] is False
    assert rejected["status"] == "wrong_machine"
    assert not os.path.exists(licensing._license_file(str(ws)))

    monkeypatch.setattr(licensing, "get_machine_code", lambda: _MACH)
    act = licensing.activate_license(str(ws), key, require=True, today=_TODAY)
    assert act["ok"] is True
    assert act["active"] is True
    assert act["machine_code"] == _MACH
    assert act["machine_code_display"] == "A4F2-9C1B"

    raw = json.loads((ws / "data" / "license.json").read_text(encoding="utf-8"))
    assert raw["machine_code"] == _MACH


def test_shadow_clock_persists_across_deactivate_and_delete(pubkey, monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    monkeypatch.setattr(licensing, "get_machine_code", lambda: _MACH)
    key = _sign_v3(machine="ANY00000")
    d_late = datetime.date(2026, 11, 25)
    act = licensing.activate_license(str(ws), key, require=True, today=d_late)
    assert act["ok"] is True

    deact = licensing.deactivate_license(str(ws), require=True)
    assert deact["licensed"] is False
    assert not os.path.exists(licensing._license_file(str(ws)))
    # El reloj sombra sobrevive a la desactivación.
    clock_file = ws / "data" / ".ac_clock.dat"
    assert clock_file.is_file()
    assert licensing._read_shadow_last_seen(str(ws)) == d_late

    early = datetime.date(2026, 11, 24)
    st = licensing.get_license_status(str(ws), require=True, today=early)
    assert st["status"] == "clock_tampered"
    assert st["active"] is False
    assert "machine_code" in st

    again = licensing.activate_license(str(ws), key, require=True, today=early)
    assert again["ok"] is False
    assert again["status"] == "clock_tampered"
    assert not os.path.exists(licensing._license_file(str(ws)))

    # Borrar license.json a mano tampoco resucita el pasado.
    ok = licensing.activate_license(str(ws), key, require=True, today=d_late)
    assert ok["ok"] is True
    os.remove(licensing._license_file(str(ws)))
    st2 = licensing.get_license_status(str(ws), require=True, today=early)
    assert st2["status"] == "clock_tampered"


def test_copied_license_json_fails_on_other_machine(pubkey, monkeypatch, tmp_path):
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    monkeypatch.setattr(licensing, "get_machine_code", lambda: _MACH)
    key = _sign_v3(machine="ANY00000")
    act = licensing.activate_license(str(ws1), key, require=True, today=_TODAY)
    assert act["ok"] is True

    (ws2 / "data").mkdir(parents=True)
    src = ws1 / "data" / "license.json"
    (ws2 / "data" / "license.json").write_bytes(src.read_bytes())

    monkeypatch.setattr(licensing, "get_machine_code", lambda: _OTHER_MACH)
    st = licensing.get_license_status(str(ws2), require=True, today=_TODAY)
    assert st["active"] is False
    assert st["status"] == "invalid"

    # Manipular el equipo guardado rompe el MAC aunque el parche coincida.
    monkeypatch.setattr(licensing, "get_machine_code", lambda: _MACH)
    raw = json.loads((ws2 / "data" / "license.json").read_text(encoding="utf-8"))
    raw["machine_code"] = _OTHER_MACH
    (ws2 / "data" / "license.json").write_text(
        json.dumps(raw), encoding="utf-8")
    st2 = licensing.get_license_status(str(ws2), require=True, today=_TODAY)
    assert st2["active"] is False
    assert st2["status"] == "invalid"


def test_shadow_mirror_to_localappdata_when_not_temp(pubkey, monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    local = tmp_path / "localappdata"
    monkeypatch.setattr(licensing, "get_machine_code", lambda: _MACH)
    monkeypatch.setattr(licensing, "_is_temp_workspace", lambda _ws: False)
    monkeypatch.setattr(licensing, "_should_use_shadow_mirror", lambda _ws: True)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    key = _sign_v3(machine="ANY00000")
    act = licensing.activate_license(str(ws), key, require=True, today=_TODAY)
    assert act["ok"] is True
    mirror = local / "AutoCarta" / ".ac_clock.dat"
    assert mirror.is_file()
    assert licensing._read_shadow_last_seen(str(ws)) == _TODAY


def test_keygen_cli_generate_keypair_and_sign(pubkey, monkeypatch, tmp_path, capsys):
    priv = tmp_path / "seed.b64"
    rc = keygen_private.main(["--generate-keypair", str(priv)])
    assert rc == 0
    out = capsys.readouterr().out
    m = re.search(r'_PUBLIC_KEY_B64\s*=\s*"([^"]+)"', out)
    assert m, out
    generated_public = base64.b64decode(m.group(1))
    assert len(generated_public) == 32

    seed = base64.b64decode(priv.read_text(encoding="utf-8").strip())
    assert len(seed) == 32
    assert keygen_private.ed25519_public_key(seed) == generated_public

    monkeypatch.setattr(licensing, "_PUBLIC_KEY", generated_public)
    rc = keygen_private.main([
        "--privkey", str(priv), "--format", "v3", "--machine", "ANY00000",
        "--tier", "EVAL", "--days", "7", "--count", "1"])
    assert rc == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith("AC3-")
    ver = licensing.parse_and_verify_key(line, machine_code=_OTHER_MACH)
    assert ver["ok"] is True

    # Semilla en hex (64 caracteres) también se acepta.
    hex_file = tmp_path / "seed.hex"
    hex_file.write_text(seed.hex(), encoding="utf-8")
    assert keygen_private.load_seed(str(hex_file)) == seed
    rc = keygen_private.main([
        "--privkey", str(hex_file), "--format", "v2",
        "--tier", "PERM", "--count", "1"])
    assert rc == 0
    line2 = capsys.readouterr().out.strip()
    assert line2.startswith("AC2-")
    assert licensing.parse_and_verify_key(line2)["ok"] is True


# --------------------------------------------------------------------------- #
# Endurecimiento defensivo v3: anti-bypass, sombra, cripto, keygen, paquete #
# --------------------------------------------------------------------------- #

def _dev_no_license(monkeypatch):
    monkeypatch.setattr(licensing, "_BAKED_REQUIRE_LICENSE", False)
    monkeypatch.setattr(_build_flags, "REQUIRE_LICENSE", False)


def test_sentinel_cannot_be_disabled_by_env_zero(monkeypatch, tmp_path):
    _dev_no_license(monkeypatch)
    ws = tmp_path / "ws"
    (ws / "app").mkdir(parents=True)
    (ws / "app" / ".license_required").write_text("1\n", encoding="utf-8")
    monkeypatch.setenv("AUTOCARTA_REQUIRE_LICENSE", "0")
    assert licensing.is_license_required(str(ws)) is True
    # Sin centinela ni bandera, env=0 sigue apagando (modo desarrollo).
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    assert licensing.is_license_required(str(ws2)) is False


def test_baked_flag_enforces_unconditionally(monkeypatch, tmp_path):
    monkeypatch.setattr(licensing, "_BAKED_REQUIRE_LICENSE", True)
    monkeypatch.setattr(_build_flags, "REQUIRE_LICENSE", False)
    monkeypatch.setenv("AUTOCARTA_REQUIRE_LICENSE", "0")
    ws = tmp_path / "ws"
    ws.mkdir()
    assert licensing._build_requires_license() is True
    assert licensing.is_license_required(str(ws)) is True


def test_build_requires_fails_closed_when_packaged_and_flags_missing(
        monkeypatch, tmp_path):
    _dev_no_license(monkeypatch)
    monkeypatch.setattr(licensing, "__file__", str(tmp_path / "licensing.pyc"))
    monkeypatch.setitem(sys.modules, "autocarta._build_flags", None)
    assert licensing._build_requires_license() is True
    # En desarrollo (.py) sin _build_flags no se exige nada.
    monkeypatch.setattr(licensing, "__file__", str(tmp_path / "licensing.py"))
    assert licensing._build_requires_license() is False


def test_build_requires_fails_closed_when_shadowed_by_py(monkeypatch, tmp_path):
    _dev_no_license(monkeypatch)
    fake = types.ModuleType("autocarta._build_flags")
    fake.__file__ = str(tmp_path / "_build_flags.py")
    fake.REQUIRE_LICENSE = False
    monkeypatch.setitem(sys.modules, "autocarta._build_flags", fake)
    monkeypatch.setattr(licensing, "__file__", str(tmp_path / "licensing.pyc"))
    assert licensing._build_requires_license() is True
    # Mismo .py suelto pero corriendo desde fuente: manda la bandera (False).
    monkeypatch.setattr(licensing, "__file__", str(tmp_path / "licensing.py"))
    assert licensing._build_requires_license() is False


def _mutate_last_b32_char(sig_b32: str) -> str:
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
    return sig_b32[:-1] + alphabet[(alphabet.index(sig_b32[-1]) + 1) % 32]


def test_noncanonical_base32_trailing_bits_rejected(pubkey):
    key3 = _sign_v3()
    parts = key3.split("-")
    mutated = "-".join(parts[:5] + [_mutate_last_b32_char(parts[5])])
    assert mutated != key3
    # Los bytes decodificados son los mismos: solo cambian bits de relleno.
    dec = lambda s: base64.b32decode(s + "=" * (-len(s) % 8))
    assert dec(mutated.split("-")[5]) == dec(parts[5])
    res = licensing.parse_and_verify_key(mutated, today=_TODAY, machine_code=_MACH)
    assert res["ok"] is False and res["status"] == "invalid"

    key2 = keygen_private.sign_key_v2(_SEED, "EVAL", days=10, key_id="ABCD", today=_TODAY)
    p2 = key2.split("-")
    mutated2 = "-".join(p2[:4] + [_mutate_last_b32_char(p2[4])])
    assert dec(mutated2.split("-")[4]) == dec(p2[4])
    assert licensing.parse_and_verify_key(mutated2, today=_TODAY)["ok"] is False


def test_ed25519_rejects_small_order_r(pubkey):
    identity = bytes([1]) + bytes(31)  # punto identidad (0, 1) codificado
    sig = identity + (1).to_bytes(32, "little")
    assert ed25519_verify(pubkey, b"AC3|FULL|20271122|A4F29C1B|ABCD", sig) is False
    # Llave publica de orden pequeno (identidad) tambien se rechaza.
    good = keygen_private.ed25519_sign(_SEED, b"hola")
    assert ed25519_verify(identity, b"hola", good) is False


def test_sign_v3_rejects_empty_machine_code():
    for bad in ("", "   ", None):
        with pytest.raises(ValueError):
            keygen_private.sign_key_v3(_SEED, "FULL", bad, days=30, today=_TODAY)
    # ANY00000 explicito (cualquier capitalizacion) si produce universal.
    ok = keygen_private.sign_key_v3(_SEED, "FULL", "any00000", days=30, today=_TODAY)
    assert "-ANY00000-" in ok


def test_shadow_mirror_written_even_if_workspace_write_fails(
        pubkey, monkeypatch, tmp_path):
    ws = tmp_path / "ws"
    local = tmp_path / "localappdata"
    monkeypatch.setattr(licensing, "get_machine_code", lambda: _MACH)
    monkeypatch.setattr(licensing, "_should_use_shadow_mirror", lambda _ws: True)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    real_write = licensing._write_clock_file
    ws_clock = os.path.abspath(licensing._clock_file(str(ws)))

    def flaky_write(path, iso):
        if os.path.abspath(path) == ws_clock:
            raise OSError("workspace solo lectura (simulado)")
        return real_write(path, iso)

    monkeypatch.setattr(licensing, "_write_clock_file", flaky_write)
    key = _sign_v3(machine="ANY00000")
    act = licensing.activate_license(str(ws), key, require=True, today=_TODAY)
    assert (local / "AutoCarta" / ".ac_clock.dat").is_file()
    assert act["ok"] is True


def test_pytest_named_folder_does_not_skip_mirror_in_commercial(
        monkeypatch, tmp_path):
    ws = tmp_path / "pytest_fake"
    ws.mkdir()
    fake_tmp = tmp_path / "fake_system_tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(licensing.tempfile, "gettempdir", lambda: str(fake_tmp))
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_x (call)")
    # Build comercial: el nombre de la carpeta NO apaga el espejo.
    monkeypatch.setattr(licensing, "_build_requires_license", lambda: True)
    assert licensing._should_use_shadow_mirror(str(ws)) is True
    # Desarrollo bajo pytest: si se omite (no ensuciar el espejo real).
    monkeypatch.setattr(licensing, "_build_requires_license", lambda: False)
    assert licensing._should_use_shadow_mirror(str(ws)) is False


def test_copy_app_patches_baked_flag_strips_py_and_verifies(tmp_path, monkeypatch):
    from autocarta.scripts import build_portable_psf as bpsf

    repo = tmp_path / "repo"
    package = repo / "autocarta"
    (package / "scripts").mkdir(parents=True)
    (package / "scripts" / "build_portable_psf.py").write_text("raise SystemExit(1)\n",
                                                                encoding="utf-8")
    (package / "licensing.py").write_text("_BAKED_REQUIRE_LICENSE = False\nVALUE = 1\n",
                                           encoding="utf-8")
    (package / "module.py").write_text("VALUE = 2\n", encoding="utf-8")
    monkeypatch.setattr(bpsf, "REPO", str(repo))

    target = tmp_path / "package"
    bpsf.copy_app(str(target), require_license=True, bytecode_only=False)
    copied = target / "app" / "autocarta"
    src = (copied / "licensing.py").read_text(encoding="utf-8")
    assert "_BAKED_REQUIRE_LICENSE = True" in src
    assert not (copied / "scripts").exists()

    target2 = tmp_path / "package_b"
    bpsf.copy_app(str(target2), require_license=True, bytecode_only=True)
    copied2 = target2 / "app" / "autocarta"
    assert not list(copied2.rglob("*.py"))
    assert not (copied2 / "scripts").exists()
    assert (copied2 / "_build_flags.pyc").is_file() or (
        copied2 / "_build_flags.pyd").is_file()
    bpsf._verify_packaged_app(str(copied2), True, True)

    # Filtraciones detectadas por el verificador.
    (copied2 / "seed.b64").write_text("secreto", encoding="utf-8")
    with pytest.raises(RuntimeError):
        bpsf._verify_packaged_app(str(copied2), True, True)
    os.remove(copied2 / "seed.b64")
    (copied2 / "scripts").mkdir()
    with pytest.raises(RuntimeError):
        bpsf._verify_packaged_app(str(copied2), True, True)


def test_compile_core_pyd_rejects_abi_mismatch(tmp_path):
    from autocarta.scripts import build_portable_psf as bpsf

    staging = tmp_path / "staging"
    package_dir = staging / "app" / "autocarta"
    package_dir.mkdir(parents=True)
    runtime = staging / "runtime"
    runtime.mkdir(parents=True)
    (runtime / "python.exe").write_bytes(b"fake")
    (runtime / "python312.dll").write_bytes(b"fake")
    with pytest.raises(RuntimeError) as excinfo:
        bpsf._compile_core_pyd(str(package_dir), py_exe=sys.executable)
    msg = str(excinfo.value)
    assert "ABI" in msg and "3.12" in msg
