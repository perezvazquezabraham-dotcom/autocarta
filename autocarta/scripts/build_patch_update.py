"""Empaquetador de parches ligeros de AutoCarta (Pilar 3).

Genera ``AutoCarta_Parche_v<VERSION>_<fecha>.zip`` con solo el codigo
compilado y los assets que cambian. El ``Actualizar_AutoCarta.cmd`` que viaja
dentro reemplaza ``app/`` y ``VERSION.txt`` y jamas toca ``data/``,
``compiled/``, ``config.json``, ``runtime/``, ``exports/`` ni ``branding/``.

Uso::

    python autocarta/scripts/build_patch_update.py --output-dir %TEMP%\\parche
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
PARENT = os.path.abspath(os.path.join(REPO, ".."))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from autocarta.scripts import build_portable_psf as bpsf  # noqa: E402
from autocarta.scripts import check_determinism as det  # noqa: E402

DEFAULT_OUTPUT_DIR = bpsf.DEFAULT_OUTPUT_DIR
PATCH_NAME = "AutoCarta_Parche_v%s_%s"
ICC_SRC_DIR = os.path.join(REPO, "autocarta", "assets", "icc")
ICC_REFERENCE_DIRS = (
    os.path.join(REPO, "out", "build_portable_psf", "assets", "icc"),
    os.path.join(PARENT, "01_AUTOCARTA_APP", "assets", "icc"),
)
RUNTIME_CANDIDATES = (
    os.path.join(REPO, "out", "build_portable_psf", "runtime", "python.exe"),
    os.path.join(PARENT, "01_AUTOCARTA_APP", "runtime", "python.exe"),
)

_UPDATE_CMD = r'''@echo off
setlocal EnableExtensions
title AutoCarta - Parche __PATCH_VERSION__
set "PATCH_DIR=%~dp0"
set "PATCH_VERSION=__PATCH_VERSION__"
set "TARGET="
set "AUTO=0"

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="/Y" goto flag_yes
if /I "%~1"=="--yes" goto flag_yes
if /I "%~1"=="/?" goto usage
if not defined TARGET set "TARGET=%~1"
shift
goto parse_args

:flag_yes
set "AUTO=1"
shift
goto parse_args

:args_done
if defined TARGET goto normalize_target
if exist "%PATCH_DIR%..\runtime\python.exe" if exist "%PATCH_DIR%..\AutoCarta.cmd" set "TARGET=%PATCH_DIR%.."
if defined TARGET goto normalize_target
for /d %%D in ("%PATCH_DIR%..\*") do if not defined TARGET if exist "%%~fD\runtime\python.exe" if exist "%%~fD\AutoCarta.cmd" set "TARGET=%%~fD"
if defined TARGET goto normalize_target
if "%AUTO%"=="1" goto no_target
echo No encontre la carpeta de AutoCarta automaticamente.
echo Arrastra aqui la carpeta de AutoCarta (o pega su ruta) y presiona Enter.
set /p "TARGET=Ruta: "

:normalize_target
if not defined TARGET goto no_target
set "TARGET=%TARGET:"=%"
for %%I in ("%TARGET%") do set "TARGET=%%~fI"
if not defined TARGET goto no_target
if not exist "%TARGET%\runtime\python.exe" goto bad_target
if not exist "%TARGET%\AutoCarta.cmd" goto bad_target
if not exist "%TARGET%\app" goto bad_target
if not exist "%PATCH_DIR%app\autocarta" goto fail_patch

set "RUNNING="
for /f "delims=" %%P in ('tasklist /FI "IMAGENAME eq pythonw.exe" /FO CSV /NH 2^>nul ^| find /I "pythonw.exe"') do set "RUNNING=1"
if not defined RUNNING goto backup_app
if /I "%AUTO%"=="1" goto warn_running
echo AutoCarta parece estar abierta.
echo Cierra AutoCarta antes de actualizar y presiona una tecla...
pause >nul
goto backup_app
:warn_running
echo AVISO: pythonw.exe esta abierto. Cierra AutoCarta si esta en uso.

:backup_app
echo [1/4] Respaldando app\ actual en backups\app_prev\ ...
rd /s /q "%TARGET%\backups\app_prev" 2>nul
robocopy "%TARGET%\app" "%TARGET%\backups\app_prev" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 goto fail_backup

echo [2/4] Preparando AutoCarta __PATCH_VERSION__ en app_new\ ...
rd /s /q "%TARGET%\app_new" 2>nul
if exist "%TARGET%\app_new" goto fail_stage
robocopy "%PATCH_DIR%app" "%TARGET%\app_new" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 goto fail_stage

if not exist "%TARGET%\backups\app_prev\autocarta\assets\icc" goto restore_icc_done
robocopy "%TARGET%\backups\app_prev\autocarta\assets\icc" "%TARGET%\app_new\autocarta\assets\icc" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 goto fail_stage
:restore_icc_done

if not exist "%PATCH_DIR%assets\icc" goto patch_icc_done
echo Actualizando perfiles ICC ...
robocopy "%PATCH_DIR%assets\icc" "%TARGET%\assets\icc" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 goto fail_stage
robocopy "%PATCH_DIR%assets\icc" "%TARGET%\app_new\autocarta\assets\icc" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 goto fail_stage
:patch_icc_done

echo [3/4] Reemplazando app\ sin borrar la version en uso ...
rd /s /q "%TARGET%\app_old" 2>nul
ren "%TARGET%\app" app_old 2>nul
if exist "%TARGET%\app" goto fail_locked
if not exist "%TARGET%\app_old" goto fail_restore
ren "%TARGET%\app_new" app 2>nul
if not exist "%TARGET%\app" goto fail_restore
rd /s /q "%TARGET%\app_old" 2>nul

echo [4/4] Actualizando VERSION.txt ...
copy /Y "%PATCH_DIR%VERSION.txt" "%TARGET%\VERSION.txt" >nul
if errorlevel 1 goto fail_version

echo.
echo Listo: AutoCarta actualizada a %PATCH_VERSION%. Tus proyectos, precios y vinculos quedaron intactos.
echo Respaldo de la version anterior: %TARGET%\backups\app_prev
if "%AUTO%"=="1" goto done_ok
pause
:done_ok
endlocal
exit /b 0

:usage
echo Uso: Actualizar_AutoCarta.cmd ["carpeta de AutoCarta"] [/Y]
echo.
echo Doble clic actualiza la instalacion que este junto al parche o pregunta
echo la carpeta. Tambien puedes arrastrar la carpeta AutoCarta sobre este .cmd.
endlocal
exit /b 0

:no_target
echo ERROR: no se indico la carpeta de AutoCarta.
goto fail
:bad_target
echo ERROR: "%TARGET%" no parece una instalacion de AutoCarta.
echo Debe contener runtime\python.exe, AutoCarta.cmd y app\.
goto fail
:fail_patch
echo ERROR: el parche esta incompleto (falta app\autocarta).
goto fail
:fail_backup
echo ERROR: no pude respaldar app\ (puede estar abierta o sin permisos).
goto fail
:fail_locked
rd /s /q "%TARGET%\app_new" 2>nul
echo ERROR: no pude reemplazar app\. Cierra AutoCarta y vuelve a intentar.
echo Tu instalacion actual quedo intacta.
goto fail
:fail_stage
rd /s /q "%TARGET%\app_new" 2>nul
echo ERROR: no pude preparar la copia nueva. app\ quedo intacta.
goto fail
:fail_restore
if not exist "%TARGET%\app" if exist "%TARGET%\app_old" ren "%TARGET%\app_old" app 2>nul
if not exist "%TARGET%\app" robocopy "%TARGET%\backups\app_prev" "%TARGET%\app" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP >nul
rd /s /q "%TARGET%\app_new" 2>nul
echo ERROR: fallo el cambio de app\. Restaurando la version anterior...
echo La version anterior quedo restaurada.
goto fail
:fail_version
echo ADVERTENCIA: la app se copio pero no pude actualizar VERSION.txt.
goto fail
:fail
echo.
echo No se pudo completar la actualizacion. Tus datos no fueron tocados.
if not "%AUTO%"=="1" pause
endlocal
exit /b 1
'''

_LEEME = """AUTOCARTA - PARCHE LIGERO __PATCH_VERSION__
================================================================

Este parche actualiza AutoCarta SIN volver a descargar el runtime de Python,
OpenCV ni los perfiles. Pesa pocos MB y tarda segundos.

COMO ACTUALIZAR
  1. Cierra AutoCarta (no debe quedar pythonw.exe abierto).
  2. Descomprime este ZIP en cualquier carpeta.
  3. Doble clic en Actualizar_AutoCarta.cmd.
     - Si AutoCarta esta en la misma carpeta padre, la detecta sola.
     - Si no, arrastra la carpeta de AutoCarta sobre el .cmd
       o pega su ruta cuando te la pida.

QUE SE ACTUALIZA
  - app\\          (codigo compilado nuevo)
  - VERSION.txt   (numero de version nuevo)
  - assets\\icc\\ (solo si el parche trae perfiles corregidos)

QUE NUNCA SE TOCA
  - data\\autocarta.sqlite  (tus proyectos, precios y vinculos)
  - compiled\\              (fondos CMYK)
  - config.json             (perfiles y rutas de ESTA PC)
  - runtime\\               (Python 3.12 embebido)
  - exports\\ y branding\\

RESPALDO
  Antes de copiar, la app\\ anterior se guarda completa en
  backups\\app_prev\\. Si algo sale mal, ahi esta la version que funcionaba.

LLAVE DE LICENCIA
  El parche no incluye data\\license.json ni llaves: tu activacion sigue igual.
================================================================
"""


def _runtime_python(explicit=None) -> str:
    if explicit:
        path = os.path.abspath(os.path.expanduser(str(explicit)))
        if not os.path.isfile(path):
            raise RuntimeError("No existe el Python indicado: %s" % path)
    else:
        found = [p for p in RUNTIME_CANDIDATES if os.path.isfile(p)]
        if not found:
            raise RuntimeError(
                "No encontre el Python 3.12 del runtime embebido. "
                "Pasa --runtime-python <ruta a python312 python.exe>.")
        path = found[0]
    proc = subprocess.run(
        [path, "-c", "import sys;print('%d.%d' % sys.version_info[:2])"],
        capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        raise RuntimeError("El Python indicado no arranco: %s (%s)"
                           % (path, (proc.stderr or "").strip()[:300]))
    version = proc.stdout.strip()
    if version != "3.12":
        raise RuntimeError(
            "El runtime %s es Python %s; el paquete portable usa 3.12 y los "
            ".pyc deben ser compatibles." % (path, version or "desconocido"))
    return path


def _changed_icc_files() -> dict:
    """Solo perfiles nuevos o distintos al ultimo build/instalacion local."""
    if not os.path.isdir(ICC_SRC_DIR):
        return {}
    changed = {}
    for name in sorted(os.listdir(ICC_SRC_DIR)):
        if not name.lower().endswith((".icc", ".icm")):
            continue
        src = os.path.join(ICC_SRC_DIR, name)
        digest = bpsf._sha256_file(src)
        known = False
        for ref_dir in ICC_REFERENCE_DIRS:
            ref = os.path.join(ref_dir, name)
            if os.path.isfile(ref) and bpsf._sha256_file(ref) == digest:
                known = True
                break
        if not known:
            changed[name] = src
    return changed


def _write_update_cmd(target_dir: str, version: str) -> str:
    path = os.path.join(target_dir, "Actualizar_AutoCarta.cmd")
    text = _UPDATE_CMD.replace("__PATCH_VERSION__", "v" + version)
    with open(path, "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write(text)
    return path


def _write_leeme(target_dir: str, version: str) -> str:
    path = os.path.join(target_dir, "LEEME_ACTUALIZAR.txt")
    text = _LEEME.replace("__PATCH_VERSION__", "v" + version)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return path


def _scan_entries(entries, root_prefix: str = "") -> list:
    """Rutas locales y .py sueltos, con los mismos patrones del gate."""
    problems = []
    for name, data in entries:
        rel = name[len(root_prefix):] if root_prefix and name.startswith(root_prefix) else name
        rel = rel.replace("\\", "/")
        if rel.startswith("app/autocarta/") and rel.lower().endswith(".py"):
            problems.append("PY SUELTO en el parche: %s" % rel)
        if name.lower().endswith(".pyc"):
            for kind, value in det._pyc_path_hits(rel, data):
                problems.append("RUTA LOCAL en %s (%s): %r"
                                % (rel, kind, value[:160]))
        elif det._is_text_name(name):
            text = data.decode(
                "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig",
                errors="ignore")
            for line in text.splitlines():
                if det._has_local_machine_path(line):
                    problems.append("RUTA LOCAL en %s (texto): %r"
                                    % (rel, line[:160]))
    return problems


def _dir_entries(root: str):
    for base, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            with open(full, "rb") as fh:
                yield rel, fh.read()


def _validate_patch_dir(root: str) -> None:
    problems = _scan_entries(_dir_entries(root))
    for required in ("VERSION.txt", "Actualizar_AutoCarta.cmd",
                     "LEEME_ACTUALIZAR.txt", "app/autocarta", "app/webview_boot.py"):
        if not os.path.exists(os.path.join(root, required.replace("/", os.sep))):
            problems.append("FALTA en el parche: %s" % required)
    if problems:
        raise RuntimeError("Parche invalido:\n" + "\n".join(problems))


def check_patch_zip(zip_path, root_prefix: str = "") -> list:
    """Devuelve la lista de problemas del ZIP (vacia si el parche es limpio)."""
    problems = []
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = info.filename
            if info.is_dir():
                continue
            if det._unsafe_zip_entry(name):
                problems.append("ENTRADA INSEGURA: %s" % name)
                continue
            problems.extend(_scan_entries([(name, zf.read(info))], root_prefix))
    return problems


def _create_patch_zip(staging_root: str, zip_path: str, stem: str,
                      version_txt: str) -> str:
    """ZIP determinista con la carpeta del parche como raiz."""
    entries = []
    for base, dirs, files in os.walk(staging_root):
        dirs.sort()
        files.sort()
        for name in dirs + files:
            full = os.path.join(base, name)
            rel = os.path.relpath(full, staging_root).replace(os.sep, "/")
            entries.append((rel, full, os.path.isdir(full)))
    entries.sort(key=lambda item: item[0] + "/" if item[2] else item[0])
    tmp_zip = zip_path + ".tmp"
    if os.path.exists(tmp_zip):
        os.remove(tmp_zip)
    os.makedirs(os.path.dirname(os.path.abspath(zip_path)), exist_ok=True)
    with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel, full, is_dir in entries:
            info = bpsf._zip_info(rel + "/" if is_dir else rel, is_dir)
            if is_dir:
                zf.writestr(info, b"")
            else:
                with open(full, "rb") as src, zf.open(info, "w") as dst:
                    shutil.copyfileobj(src, dst)
    try:
        with zipfile.ZipFile(tmp_zip) as zf:
            with zf.open(stem + "/VERSION.txt") as fh:
                packaged = fh.read().decode("utf-8-sig").strip()
            if packaged != version_txt:
                raise RuntimeError("VERSION.txt (%s) no coincide con %s"
                                   % (packaged, version_txt))
        bpsf._atomic_replace_file(tmp_zip, zip_path)
    except Exception:
        if os.path.exists(tmp_zip):
            os.remove(tmp_zip)
        raise
    digest = bpsf._sha256_file(zip_path)
    sidecar = zip_path + ".sha256"
    tmp_sidecar = sidecar + ".tmp"
    with open(tmp_sidecar, "w", encoding="ascii", newline="\n") as fh:
        fh.write("%s  %s\n" % (digest, os.path.basename(zip_path)))
    try:
        bpsf._atomic_replace_file(tmp_sidecar, sidecar)
    except Exception:
        if os.path.exists(tmp_sidecar):
            os.remove(tmp_sidecar)
        raise
    return digest


def build_patch_update(output_dir=DEFAULT_OUTPUT_DIR, build_date=None,
                       runtime_python=None) -> dict:
    version = bpsf._read_version(REPO)
    build_date = bpsf._build_date(build_date)
    version_txt = bpsf._package_stem(version, build_date)
    stem = PATCH_NAME % (version, build_date)
    py_exe = _runtime_python(runtime_python)
    changed_icc = _changed_icc_files()

    staging_root = tempfile.mkdtemp(prefix="autocarta_patch_")
    try:
        package_root = os.path.join(staging_root, stem)
        os.makedirs(package_root)
        bpsf.copy_app(package_root, runtime_dir=os.path.dirname(py_exe),
                      require_license=True, bytecode_only=True)
        # Los perfiles ICC no cambian entre versiones: pesan 9 MB y ya viven
        # en app/autocarta/assets/icc. Solo viajan los corregidos (ver cmd).
        shutil.rmtree(os.path.join(package_root, "app", "autocarta",
                                   "assets", "icc"), ignore_errors=True)
        for name, src in sorted(changed_icc.items()):
            dst_dir = os.path.join(package_root, "assets", "icc")
            os.makedirs(dst_dir, exist_ok=True)
            shutil.copy2(src, os.path.join(dst_dir, name))
        bpsf.write_version_file(package_root, version, build_date)
        _write_update_cmd(package_root, version)
        _write_leeme(package_root, version)
        _validate_patch_dir(package_root)

        zip_path = os.path.join(os.path.abspath(str(output_dir)), stem + ".zip")
        digest = _create_patch_zip(staging_root, zip_path, stem, version_txt)
        problems = check_patch_zip(zip_path, root_prefix=stem + "/")
        if problems:
            for path in (zip_path, zip_path + ".sha256"):
                if os.path.exists(path):
                    os.remove(path)
            raise RuntimeError("Parche invalido:\n" + "\n".join(problems))
        files = sum(len(files) for _base, _dirs, files in os.walk(package_root))
        size = os.path.getsize(zip_path)
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)

    return {
        "ok": True,
        "zip": zip_path,
        "sha256": digest,
        "version": version,
        "version_txt": version_txt,
        "patch": stem,
        "files": files,
        "size_bytes": size,
        "size_mb": round(size / 1e6, 2),
        "icc_included": sorted(changed_icc),
        "runtime_python": py_exe,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Build del parche ligero de AutoCarta")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--date", dest="build_date", default=None,
                        help="fecha del parche YYYY-MM-DD; por defecto hoy")
    parser.add_argument("--runtime-python", default=None,
                        help="python.exe 3.12 del runtime embebido")
    args = parser.parse_args(argv)
    try:
        summary = build_patch_update(
            output_dir=args.output_dir, build_date=args.build_date,
            runtime_python=args.runtime_python)
    except Exception as exc:
        print("BUILD FALLIDO: %r" % exc, file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
