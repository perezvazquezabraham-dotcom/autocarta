"""Actualiza en sitio la carpeta ``app/`` de un paquete AutoCarta portable.

Recompila el paquete con el ``runtime/python.exe`` del propio destino (bytecode
compatible con su Python 3.12 embebido) y hace un intercambio limpio:

    app/ -> app_old/ -> app_new/ -> app/

Nunca toca ``data/``, ``compiled/``, ``config.json``, ``logs/``, ``exports/``,
``_respaldos/`` ni ``runtime/``.

Uso::

    python autocarta/scripts/update_local_app.py --target 01_AUTOCARTA_APP
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))

IGNORE = shutil.ignore_patterns(
    "__pycache__", "*.pyc", "ui", "scripts", "keygen_private.py",
    "build_portable.py", "generate_mvc_2027_delivery.py")

_COMPILE_BYTECODE_PY = '''
import compileall
import importlib.util
import os
import py_compile
import sys
root = sys.argv[1]
ok = compileall.compile_dir(root, quiet=1, force=True, stripdir=root,
                            invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
if not ok:
    raise SystemExit(2)
removed = 0
for base, dirs, files in os.walk(root, topdown=False):
    for fn in files:
        if not fn.endswith(".py"):
            continue
        source = os.path.join(base, fn)
        cached = importlib.util.cache_from_source(source)
        if os.path.isfile(cached):
            os.replace(cached, source + "c")
            os.remove(source)
            removed += 1
    if os.path.basename(base) == "__pycache__" and not os.listdir(base):
        os.rmdir(base)
print(removed)
'''


def _read_version(repo: str) -> str:
    with open(os.path.join(repo, "VERSION"), "r", encoding="utf-8") as fh:
        version = fh.read().strip()
    if not version:
        raise RuntimeError("VERSION vacio en %s" % repo)
    return version


def _python_for(target: str, python_exe: str | None) -> str:
    if python_exe:
        return python_exe
    cand = os.path.join(target, "runtime", "python.exe")
    return cand if os.path.isfile(cand) else sys.executable


def validate_target(target: str) -> None:
    """Rechaza una carpeta que no sea un paquete AutoCarta (no destruye nada)."""
    if not os.path.isdir(target):
        raise RuntimeError("target no existe o no es carpeta: %s" % target)
    for sub in ("runtime", "app"):
        if not os.path.isdir(os.path.join(target, sub)):
            raise RuntimeError("target invalido: falta %s/ en %s" % (sub, target))


def _compile_bytecode_only(py_exe: str, package_dir: str, cwd: str) -> int:
    for name in ("build_portable.py", "build_portable.pyc"):
        stale = os.path.join(package_dir, "scripts", name)
        if os.path.isfile(stale):
            os.remove(stale)
    proc = subprocess.run([py_exe, "-c", _COMPILE_BYTECODE_PY, package_dir],
                          cwd=cwd, capture_output=True, text=True, check=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return int(proc.stdout.strip().splitlines()[-1])


def _count_files(root: str) -> int:
    return sum(len(files) for _base, _dirs, files in os.walk(root))


_APP_ROOT_DENY = frozenset({"sitecustomize.py", "usercustomize.py", ".license_required"})
_APP_ROOT_ALLOW_PY = frozenset({"webview_boot.py"})


def _should_preserve_app_root(name: str, is_dir: bool) -> bool:
    """True solo para archivos legitimos de la raiz de app/ (arranque/assets)."""
    low = str(name).lower()
    if low in _APP_ROOT_DENY or low == "__pycache__":
        return False
    if is_dir:
        return True
    if low.endswith(".pyc"):
        return False
    if low.endswith(".py"):
        return low in _APP_ROOT_ALLOW_PY
    return True


def _patch_local_licensing(licensing_py: str) -> None:
    """Copia local sin activacion: _BAKED_REQUIRE_LICENSE = False (si existe)."""
    if not os.path.isfile(licensing_py):
        return
    with open(licensing_py, encoding="utf-8") as fh:
        src = fh.read()
    if "_BAKED_REQUIRE_LICENSE = True" in src:
        src = src.replace("_BAKED_REQUIRE_LICENSE = True",
                          "_BAKED_REQUIRE_LICENSE = False", 1)
    elif "_BAKED_REQUIRE_LICENSE = False" not in src:
        raise RuntimeError("Sin bandera _BAKED_REQUIRE_LICENSE en %s" % licensing_py)
    with open(licensing_py, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(src)


def update_local_app(target: str, repo_root: str | None = None,
                     python_exe: str | None = None) -> dict:
    started = time.time()
    target = os.path.abspath(str(target))
    repo = os.path.abspath(str(repo_root or REPO))
    validate_target(target)
    version = _read_version(repo)
    py_exe = _python_for(target, python_exe)

    app = os.path.join(target, "app")
    app_new = os.path.join(target, "app_new")
    app_old = os.path.join(target, "app_old")
    for stale in (app_new, app_old):
        if os.path.exists(stale):
            shutil.rmtree(stale)
    os.makedirs(app_new)

    # Conserva arranque y assets conocidos que vivan en app/ (p. ej.
    # webview_boot.py, .ico/.png); el paquete autocarta/ se reemplaza.
    # NUNCA se copia a ciegas: sitecustomize.py (sombra de arranque),
    # .license_required (fuerza modo comercial) ni .py ajenos se descartan.
    for name in os.listdir(app):
        if name == "autocarta":
            continue
        src = os.path.join(app, name)
        dst = os.path.join(app_new, name)
        if _should_preserve_app_root(name, os.path.isdir(src)):
            if os.path.isdir(src):
                shutil.copytree(src, dst,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                shutil.copy2(src, dst)
    shutil.copytree(os.path.join(repo, "autocarta"),
                    os.path.join(app_new, "autocarta"), ignore=IGNORE)
    # Copia local de desarrollo: la app del dueño abre sin activacion.
    with open(os.path.join(app_new, "autocarta", "_build_flags.py"), "w",
              encoding="utf-8", newline="\n") as fh:
        fh.write("REQUIRE_LICENSE = False\n")
    _patch_local_licensing(os.path.join(app_new, "autocarta", "licensing.py"))

    removed = _compile_bytecode_only(py_exe, os.path.join(app_new, "autocarta"), target)

    version_txt = "AutoCarta_v%s_%s (local)" % (version, date.today().isoformat())
    version_path = os.path.join(target, "VERSION.txt")
    tmp_version = version_path + ".tmp"
    with open(tmp_version, "w", encoding="utf-8") as fh:
        fh.write(version_txt + "\n")
    os.replace(tmp_version, version_path)

    os.rename(app, app_old)
    try:
        os.rename(app_new, app)
    except Exception:
        os.rename(app_old, app)
        raise
    shutil.rmtree(app_old, ignore_errors=True)

    return {
        "ok": True,
        "target": target,
        "version": version_txt,
        "python": py_exe,
        "files": _count_files(app),
        "py_removed_after_pyc": removed,
        "seconds": round(time.time() - started, 2),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Actualiza app/ de un paquete AutoCarta")
    ap.add_argument("--target", required=True,
                    help="carpeta fija del paquete (ej. 01_AUTOCARTA_APP)")
    args = ap.parse_args(argv)
    try:
        summary = update_local_app(args.target)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
