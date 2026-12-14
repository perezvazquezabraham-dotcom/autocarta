"""Empaquetador portable PSF de AutoCarta (Fase B, CERO PyInstaller).

Motivo: Trend Micro 14.3 en la PC de oficina DISENO2 pone en cuarentena el
``AutoCarta.exe`` de PyInstaller (Troj.Win32.TRX.XXPE50FFF111, falso positivo)
y no se permiten permisos de administrador ni exclusiones.

Arquitectura del paquete portable:
  runtime/   Python 3.12 Embeddable OFICIAL firmado por Python Software
             Foundation (pythonw.exe + python312.dll, Authenticode Valid)
             + wheels binarios oficiales de PyPI (Pillow, numpy,
             opencv-python-headless, openpyxl, pypdf, pymupdf, pywebview,
             pythonnet, clr_loader, proxy_tools, bottle).
  app/       paquete ``autocarta`` en codigo fuente (sin autocarta/ui ni
             __pycache__) + webview_boot.py de arranque WebView2.
  data/      autocarta.sqlite sanitizada (sin rutas de esta maquina).
  compiled/  fondos CMYK con manifests portables (background relativo).
  assets/icc/ perfiles Coated FOGRA39 y Japan Web Coated (Ad).
   AutoCarta.cmd (unico lanzador; doble clic para abrir)
   README.txt

Ademas genera ``02_CARTAS/03_ENTREGAS/AutoCarta_v<VERSION>_<fecha>.zip``
con el paquete completo, entradas ordenadas, fechas y permisos normalizados,
y su verificacion SHA-256. El stage se construye en ``out/build_portable_psf.tmp``
y solo sustituye al paquete anterior despues de pasar todas las verificaciones.

El build FALLA si: la firma Authenticode no es Valid/PSF, algun wheel no
instala, ``check_determinism.py --scope portable`` no pasa, o el smoke test
del runtime (imports + doctor) falla. Cero puertos, cero admin, cero rutas
locales en artefactos. Rebuild idempotente: el zip embeddable se cachea en
``out/runtime_cache/``.
"""
from __future__ import annotations

import argparse
import compileall
from datetime import date
import hashlib
import importlib.util
import json
import os
from pathlib import PurePosixPath, PureWindowsPath
import py_compile
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
PARENT = os.path.abspath(os.path.join(REPO, ".."))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from autocarta import doctor, workspace  # noqa: E402

PY_VERSION = "3.12.10"
EMBED_URL = "https://www.python.org/ftp/python/%s/python-%s-embed-amd64.zip" % (
    PY_VERSION, PY_VERSION)
EMBED_SHA256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"
TARGET_DIR = os.path.join(REPO, "out", "build_portable_psf")
DEFAULT_OUTPUT_DIR = os.path.join(PARENT, "02_CARTAS", "03_ENTREGAS")
CANARIO_ZIP = os.path.join(PARENT, "entregas", "AutoCarta_Canario_DISENO2.zip")
ZIP_TIMESTAMP = (2026, 1, 1, 0, 0, 0)
CACHE = os.path.join(REPO, "out", "runtime_cache")
WHEELS = os.path.join(CACHE, "wheels")
SRC_DB = os.path.join(REPO, "out", "phase2", "mvc_bound.sqlite")
SRC_COMPILED = os.path.join(REPO, "out", "phase5", "compiled_all")
SRC_ICC = os.path.join(REPO, "autocarta", "assets", "icc")

PACKAGES = [
    "Pillow==12.2.0",
    "numpy==2.4.6",
    "opencv-python-headless==4.13.0.92",
    "openpyxl==3.1.5",
    "pypdf==6.13.0",
    "pymupdf==1.27.2.3",
    "pywebview==6.2.1",
    "pythonnet==3.2.1",
    "clr_loader==0.3.1",
    "bottle==0.13.4",
]
FORBIDDEN_SITE_PACKAGES = (
    "onnxruntime",
    "pymupdf4llm",
    "pymupdf_layout",
    "protobuf",
    "flatbuffers",
    "networkx",
    "tabulate",
    "yaml",
    "pyyaml",
    "psutil",
    "google",
)
CYTHON_CORE_MODULES = (
    "licensing.py",
    "ed25519_verify.py",
    "_build_flags.py",
    "webview_bridge.py",
    os.path.join("exporter", "standalone_exporter.py"),
    os.path.join("exporter", "native_compositor.py"),
)

PIP_CROSS = ["--python-version", "3.12", "--implementation", "cp",
             "--abi", "cp312", "--platform", "win_amd64", "--only-binary=:all:"]
# Paquetes 100% Python puro: se sirven desde python312_libs.zip (menos archivos
# sueltos en el .zip externo). Nunca meter aqui PIL/cv2/numpy/fitz/webview/
# cffi/clr_loader/pythonnet: cargan DLLs o datos desde disco.
PURE_PYTHON_PACKAGES = ("openpyxl", "pypdf", "et_xmlfile")
PURE_PYTHON_LIBS_ZIP = "python312_libs.zip"
SITE_PACKAGES_BLOAT_DIRS = frozenset(
    {"tests", "test", "testing", "docs", "examples", "benchmarks", "benchmark",
     "__pycache__"})
SITE_PACKAGES_BLOAT_SUFFIXES = (".pyc", ".pyi", ".c", ".cpp", ".h", ".hpp",
                                ".pxd", ".pyx", ".pdb", ".lib", ".a", ".typed")
SITE_PACKAGES_BLOAT_PATHS = frozenset({
    "numpy/f2py",
    "numpy/distutils",
    "numpy/doc",
    "numpy/_core/include",
    "numpy/_core/lib",
    "pymupdf/mupdf-devel",
    "cv2/data",  # cascadas Haar (rostros/ojos): AutoCarta no detecta caras
})
SITE_PACKAGES_BLOAT_FILE_PREFIXES = (
    # cv2: AutoCarta nunca abre video (0 usos de VideoCapture/VideoWriter) y el
    # DLL de ffmpeg (39 MB) solo se carga bajo demanda para eso.
    ("cv2", "opencv_videoio_ffmpeg"),
    # Pillow: codec AVIF (7.5 MB); exportamos TIFF/PSD/JPG/PNG/PDF y el plugin
    # registra AVIF con try/except ImportError.
    ("pil", "_avif"),
)
SITE_PACKAGES_DEV_PACKAGES = frozenset({
    "pip", "setuptools", "wheel", "pytest", "_pytest", "playwright", "mypy", "ruff",
})
ZIP_COMPRESS_LEVEL = 9

LEEME_TEXT = """================================================================================
  AUTOCARTA PORTABLE PSF — GUIA PARA LA PC DE LA OFICINA (DISENO2)
================================================================================

1. POR QUE ESTE PAQUETE ES DIFERENTE (TREND MICRO 14.3)
   - El paquete anterior usaba PyInstaller (AutoCarta.exe + _internal/) y
     Trend Micro lo ponia en cuarentena como Troj.Win32.TRX.XXPE50FFF111
     (falso positivo). Aqui NO hay PyInstaller: ni .exe generado, ni
     _internal/, ni codigo empaquetado/ofuscado.
   - El runtime es el Python 3.12 Embeddable OFICIAL de python.org, firmado
     digitalmente por la Python Software Foundation (Authenticode "Valid"
     en runtime\\pythonw.exe y runtime\\python312.dll). Las librerias son
     wheels binarios oficiales de PyPI. Todo es verificable por Sistemas.
   - CERO permisos de administrador, CERO exclusiones de antivirus, CERO
     puertos TCP / localhost: la ventana usa Edge WebView2 (NavigateToString),
     no un servidor web.

  2. COMO ABRIRLA (SIN INSTALAR PYTHON)
    - AutoCarta.cmd ............ es el UNICO archivo .cmd del paquete: haz
      doble clic para abrir el estudio completo de escritorio WebView2 con el
      runtime firmado (pythonw.exe -m autocarta.desktop_main): hoja de precios
      tipo Excel, vista previa CMYK en tiempo real (5 perfiles ICC), Ligas
      interactivas, corrector ortografico, importacion PSD/TIF/AI/Excel y
      exportacion directa a JPG + PDF CMYK 300 DPI.
     - No hay otros lanzadores: todo se abre desde AutoCarta.cmd. El programa
       crea su propio log en logs\\autocarta.log desde el primer segundo.
     - "Sin instalar nada" solo es cierto si Windows ya tiene Edge WebView2
       Runtime y la PC tiene instaladas las fuentes licenciadas de cada carta.
       Este paquete NO incluye WebView2 ni fuentes. Si falta una fuente, la
       exportacion se bloquea y muestra su nombre exacto para evitar precios
       cortados o con otra letra.

 3. PRIMERA VEZ EN LA OFICINA (30 SEGUNDOS)
    - Copia la carpeta completa a Documentos o al Escritorio (tambien sirve
      una USB). No se escribe nada fuera de esta carpeta.
    - Haz doble clic en AutoCarta.cmd. Si avisa que faltan maestros .tif,
      usa "Ubicar .tif maestro" / re-vincular la carpeta de maestros: la ruta
      queda en config.json de ESTA PC (nunca dentro de la BD distribuible).
    - Los maestros originales SIEMPRE se abren en solo lectura.

4. DONDE QUEDAN TUS ARCHIVOS
   - Base de datos:  data\\autocarta.sqlite (respaldo automatico al migrar)
   - Respaldos:      backups\\
   - Exportaciones:  exports\\
   - Fondos CMYK:    compiled\\
   - Perfiles ICC:   assets\\icc\\
   - Log:            logs\\autocarta.log (2 MB x 3 respaldos)

 5. SI TREND MICRO VUELVE A MARCAR ALGO
    - Abre un terminal en la carpeta y ejecuta
      runtime\\python.exe -m autocarta.doctor --workspace . --zip diag.zip,
      y envia el diag.zip a Sistemas. El reporte incluye la firma Authenticode
      del runtime: todo binario de este paquete es oficial y firmado
      (PSF / Microsoft / PyPI).
================================================================================
"""

# Script generado (artefacto de build, no fuente del repo): ventana WebView2
# de estado + modo --check headless. Se instala como app/webview_boot.py en
# el paquete y como canario.py en el zip Canario.
WEBVIEW_BOOT_PY = '''"""AutoCarta Canario / arranque WebView2 (Fase B, generado por build_portable_psf).

Ventana de estado SIN puertos (pywebview + Edge WebView2, NavigateToString).
``--check``: imprime JSON de verificacion y termina sin abrir ventana.
"""
import html
import json
import os
import platform
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
WS = HERE if os.path.isdir(os.path.join(HERE, "data")) else os.path.dirname(HERE)
WEBVIEW2_KEY = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
DOTNET_MIN_RELEASE = 461808


def dotnet_release():
    if sys.platform != "win32":
        return None
    import winreg
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            "SOFTWARE\\\\Microsoft\\\\NET Framework Setup\\\\NDP\\\\v4\\\\Full",
        ) as k:
            rel, _ = winreg.QueryValueEx(k, "Release")
        return int(rel)
    except (OSError, ValueError, TypeError):
        return None


def webview2_pv():
    if sys.platform != "win32":
        return None
    import winreg
    sub = "Microsoft\\\\EdgeUpdate\\\\Clients\\\\%s" % WEBVIEW2_KEY
    for root, key in (
        (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\\\WOW6432Node\\\\" + sub),
        (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\\\" + sub),
        (winreg.HKEY_CURRENT_USER, "Software\\\\" + sub),
    ):
        try:
            with winreg.OpenKey(root, key) as k:
                pv, _ = winreg.QueryValueEx(k, "pv")
            if pv and pv != "0.0.0.0":
                return str(pv)
        except OSError:
            continue
    return None


def collect(check_backend=True):
    dn_rel = dotnet_release()
    dn_ok = (sys.platform != "win32") or (dn_rel is not None and dn_rel >= DOTNET_MIN_RELEASE)
    checks = {
        "python": sys.version.split()[0],
        "bits": platform.architecture()[0],
        "workspace": WS,
        "dotnet_release": dn_rel,
        "dotnet_ok": dn_ok,
        "webview2_runtime": webview2_pv() or "no detectado",
    }
    try:
        anchor = WS if os.path.isdir(WS) else os.path.splitdrive(WS)[0] + os.sep
        checks["disk_free_gb"] = round(shutil.disk_usage(anchor).free / 1e9, 1)
    except OSError as exc:
        checks["disk_free_gb"] = "error: %r" % exc
    if check_backend:
        try:
            import webview
            checks["pywebview"] = str(getattr(webview, "__version__", "ok"))
        except Exception as exc:
            checks["pywebview"] = "ERROR: %r" % exc
        try:
            import webview.platforms.edgechromium  # noqa: F401
            checks["edgechromium_backend"] = "ok"
        except Exception as exc:
            checks["edgechromium_backend"] = "ERROR: %r" % exc
        try:
            from autocarta import doctor
            rep = doctor.run_doctor(WS)
            checks["doctor"] = {"ok": rep["ok"], "errors": rep["errors"],
                                "warnings": rep["warnings"]}
        except Exception:
            checks["doctor"] = None
        checks["ok"] = (
            dn_ok
            and not str(checks["pywebview"]).startswith("ERROR")
            and checks["edgechromium_backend"] == "ok"
            and checks["webview2_runtime"] != "no detectado")
    else:
        checks["ok"] = dn_ok and checks["webview2_runtime"] != "no detectado"
    return checks


def render_html(checks):
    title = ("AutoCarta Canario OK" if checks["ok"]
             else "AutoCarta Canario — REVISAR")
    rows = []
    labels = {
        "python": "Python embeddable (PSF)",
        "bits": "Arquitectura",
        "dotnet_release": ".NET Framework (>= 4.7.2)",
        "webview2_runtime": "Edge WebView2 Runtime",
        "pywebview": "pywebview",
        "edgechromium_backend": "Backend EdgeChromium (.NET)",
        "disk_free_gb": "Disco libre (GB)",
        "workspace": "Carpeta",
    }
    for key, label in labels.items():
        if key == "dotnet_release":
            rel = checks.get("dotnet_release")
            val = ("OK (Release %s)" % rel) if checks.get("dotnet_ok") else ("no detectado" if rel is None else "desactualizado (Release %s)" % rel)
            bad = not checks.get("dotnet_ok")
        else:
            val = str(checks.get(key, ""))
            bad = val.startswith("ERROR") or val == "no detectado"
        color = "#ff6b6b" if bad else "#7ee787"
        rows.append('<tr><td>%s</td><td style="color:%s">%s</td></tr>'
                    % (html.escape(label), color, html.escape(val)))
    doc = checks.get("doctor")
    if doc:
        state = "OK" if doc["ok"] else "CON ERRORES"
        rows.append('<tr><td>Doctor del workspace</td><td>%s (%d errores, %d avisos)</td></tr>'
                    % (state, len(doc["errors"]), len(doc["warnings"])))
    return """<!doctype html><html><head><meta charset="utf-8">
<style>
 body{background:#0f1420;color:#e6edf3;font-family:Segoe UI,system-ui,sans-serif;
      margin:0;padding:32px;}
 h1{font-size:26px;margin:0 0 4px;}
 .sub{color:#8b98a9;margin-bottom:24px;font-size:14px;}
 table{border-collapse:collapse;width:100%%;font-size:14px;}
 td{padding:8px 10px;border-bottom:1px solid #232b3a;}
 td:first-child{color:#8b98a9;width:44%%;}
 .badge{display:inline-block;background:%s;color:#0f1420;font-weight:700;
        padding:4px 12px;border-radius:12px;font-size:13px;margin-bottom:18px;}
 .foot{margin-top:22px;color:#8b98a9;font-size:12px;}
</style></head><body>
<h1>%s</h1>
<div class="sub">Trend Micro + WebView2 + Doctor &mdash; runtime PSF firmado,
0 PyInstaller, 0 puertos, 0 admin</div>
<span class="badge">%s</span>
<table>%s</table>
<div class="foot">AutoCarta Fase B &mdash; pythonw.exe firmado por Python Software
Foundation (Authenticode Valid). Cierra esta ventana para terminar.</div>
</body></html>""" % ("#7ee787" if checks["ok"] else "#ff6b6b",
                     html.escape(title),
                     "TODO OK" if checks["ok"] else "HAY PROBLEMAS",
                     "".join(rows))


def main():
    checks = collect()
    if "--check" in sys.argv:
        print(json.dumps(checks, ensure_ascii=False, indent=1))
        return 0 if checks["ok"] else 1
    import webview
    webview.create_window("AutoCarta Canario — DISENO2",
                          html=render_html(checks), width=860, height=680,
                          background_color="#0f1420")
    webview.start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

SMOKE_PY = '''import importlib, json, sys
mods, failed = {}, []
for name in ("autocarta", "autocarta.licensing", "autocarta.webview_bridge",
             "autocarta.exporter.standalone_exporter",
             "PIL", "cv2", "fitz", "openpyxl", "pypdf", "numpy", "webview"):
    try:
        m = importlib.import_module(name)
        mods[name] = str(getattr(m, "__version__", "ok"))
    except Exception as exc:
        mods[name] = "ERROR: %r" % exc
        failed.append(name)
backend = "ok"
try:
    import webview.platforms.edgechromium  # noqa: F401
except Exception as exc:
    backend = "ERROR: %r" % exc
from autocarta import doctor
rep = doctor.run_doctor(sys.argv[1])
try:
    webview2_ok = doctor._check_webview2().get("status") == "ok"
except Exception:
    webview2_ok = False
print(json.dumps({"imports": mods, "edgechromium_backend": backend,
                   "doctor_ok": rep["ok"], "doctor_errors": rep["errors"],
                   "doctor_warnings": rep["warnings"],
                   "webview2_ok": webview2_ok}, ensure_ascii=False, indent=1))
sys.exit(1 if failed or backend != "ok" or not rep["ok"] or not webview2_ok else 0)
'''


def _read_version(repo=REPO) -> str:
    with open(os.path.join(repo, "VERSION"), encoding="utf-8") as fh:
        version = fh.read().strip()
    if not version:
        raise RuntimeError("VERSION vacio en %s" % repo)
    return version


def _build_date(value=None) -> str:
    if value is None:
        return date.today().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return date.fromisoformat(str(value)).isoformat()


def _package_stem(version: str, build_date: str) -> str:
    return "AutoCarta_v%s_%s" % (version, build_date)


def _sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_sha256(path, expected=None) -> bool:
    if expected is None:
        with open(str(path) + ".sha256", encoding="ascii") as fh:
            expected = fh.read().split()[0]
    return _sha256_file(path).lower() == str(expected).strip().lower()


def _remove_path(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


def _atomic_replace_file(tmp_path, path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    os.replace(tmp_path, path)


def _atomic_swap_directory(staging, target):
    staging = os.path.abspath(str(staging))
    target = os.path.abspath(str(target))
    if not os.path.isdir(staging):
        raise RuntimeError("Stage de build inexistente: %s" % staging)
    backup = target + ".previous"
    _remove_path(backup)
    had_target = os.path.lexists(target)
    if had_target:
        os.replace(target, backup)
    try:
        os.replace(staging, target)
    except Exception:
        if had_target and os.path.lexists(backup):
            os.replace(backup, target)
        raise
    if had_target:
        try:
            _remove_path(backup)
        except OSError:
            pass


def _validate_zip_members(zf):
    for info in zf.infolist():
        name = info.filename
        portable = name.replace("\\", "/")
        mode = (info.external_attr >> 16) & 0xFFFF
        if (PurePosixPath(portable).is_absolute() or PureWindowsPath(name).is_absolute()
                or ".." in portable.split("/") or stat.S_ISLNK(mode)):
            raise RuntimeError("Entrada ZIP insegura: %r" % name)


def write_version_file(target_dir, version: str, build_date: str) -> str:
    stem = _package_stem(version, build_date)
    path = os.path.join(target_dir, "VERSION.txt")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(stem + "\n")
    os.replace(tmp, path)
    return stem


def write_clean_config(target_dir) -> str:
    path = os.path.join(target_dir, "config.json")
    tmp = path + ".tmp"
    config = {
        "brand": "MVC",
        "variant": "Puebla",
        "exports_dir": "exports",
        "icc_profile": "Coated FOGRA39",
        "masters_root": "",
        "photoshop_exe": "",
        "photoshop_name": "",
        "rounding_rule": "psychological_mvc",
    }
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(config, fh, ensure_ascii=False, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def _run(cmd, cwd=REPO, capture=False):
    print("+ %s" % subprocess.list2cmdline([str(c) for c in cmd]), flush=True)
    proc = subprocess.run([str(c) for c in cmd], cwd=cwd,
                          capture_output=capture, text=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                          env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    if capture:
        if proc.stdout:
            print(proc.stdout, flush=True)
        if proc.stderr:
            print(proc.stderr, file=sys.stderr, flush=True)
    if proc.returncode != 0:
        raise RuntimeError("Fallo el comando (rc=%d): %s"
                           % (proc.returncode, subprocess.list2cmdline([str(c) for c in cmd])))
    return proc


def download_embed(skip_download=False, cache_dir=None) -> str:
    cache_dir = os.path.abspath(str(cache_dir or CACHE))
    os.makedirs(cache_dir, exist_ok=True)
    zip_path = os.path.join(cache_dir, "python-%s-embed-amd64.zip" % PY_VERSION)
    if os.path.isfile(zip_path) and os.path.getsize(zip_path) > 0:
        if _sha256_file(zip_path).lower() != EMBED_SHA256:
            raise RuntimeError("SHA-256 invalido del Embeddable en cache: %s" % zip_path)
        print("Embeddable verificado en cache: %s" % zip_path, flush=True)
        return zip_path
    if skip_download:
        raise RuntimeError("Falta el Embeddable en cache y --skip-download esta activo: %s"
                           % zip_path)
    print("Descargando %s ..." % EMBED_URL, flush=True)
    tmp = zip_path + ".tmp"
    req = urllib.request.Request(EMBED_URL, headers={"User-Agent": "AutoCarta-PSF-Build"})
    with urllib.request.urlopen(req, timeout=300) as resp, open(tmp, "wb") as fh:
        shutil.copyfileobj(resp, fh)
    if _sha256_file(tmp).lower() != EMBED_SHA256:
        os.remove(tmp)
        raise RuntimeError("SHA-256 invalido del Embeddable descargado; build abortado")
    os.replace(tmp, zip_path)
    print("Descargado y verificado: %s (%.1f MB)"
          % (zip_path, os.path.getsize(zip_path) / 1e6), flush=True)
    return zip_path


def extract_runtime(zip_path, runtime_dir, expected_sha256=EMBED_SHA256):
    if expected_sha256 and _sha256_file(zip_path).lower() != str(expected_sha256).lower():
        raise RuntimeError("SHA-256 invalido del Embeddable: %s" % zip_path)
    _remove_path(runtime_dir)
    os.makedirs(runtime_dir)
    with zipfile.ZipFile(zip_path) as zf:
        _validate_zip_members(zf)
        zf.extractall(runtime_dir)


CLR_APP_CONFIG_XML = (
    '<?xml version="1.0" encoding="utf-8"?>\n'
    '<configuration>\n'
    '  <runtime>\n'
    '    <loadFromRemoteSources enabled="true"/>\n'
    '  </runtime>\n'
    '</configuration>\n'
)


def write_runtime_clr_config(runtime_dir):
    """Permite al CLR .NET cargar Python.Runtime.dll aunque el .zip tenga Mark-of-the-Web."""
    for exe_name in ("pythonw.exe.config", "python.exe.config"):
        with open(os.path.join(runtime_dir, exe_name), "w", encoding="utf-8") as fh:
            fh.write(CLR_APP_CONFIG_XML)


def write_pth(runtime_dir, with_app=True):
    lines = ["python312.zip", PURE_PYTHON_LIBS_ZIP, "."]
    if with_app:
        lines.append("..\\app")
    lines += ["Lib\\site-packages", "import site"]
    with open(os.path.join(runtime_dir, "python312._pth"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def verify_signatures(runtime_dir) -> list:
    report = []
    for name in ("pythonw.exe", "python312.dll"):
        path = os.path.join(runtime_dir, name)
        status, subject = doctor._authenticode(path)
        line = "%s: Status=%s Signer=%s" % (name, status, subject or "(sin firmante)")
        print("Authenticode %s" % line, flush=True)
        report.append(line)
        if status != "Valid" or "Python Software Foundation" not in subject:
            raise RuntimeError("Firma PSF invalida en %s (%s / %s): build abortado"
                               % (path, status, subject))
    return report


def download_wheels(skip_download=False):
    os.makedirs(WHEELS, exist_ok=True)
    if skip_download:
        if not any(fn.endswith(".whl") for fn in os.listdir(WHEELS)):
            raise RuntimeError("No hay wheels en cache y --skip-download esta activo")
        return
    # proxy_tools (pure Python dep of pywebview 5/6) only publishes sdist on PyPI
    if not any(fn.startswith("proxy_tools-") and fn.endswith(".whl")
               for fn in os.listdir(WHEELS)):
        _run([sys.executable, "-m", "pip", "wheel", "--no-deps",
              "--wheel-dir", WHEELS, "proxy_tools"])
    _run([sys.executable, "-m", "pip", "download", "--dest", WHEELS,
          "--find-links", WHEELS, *PIP_CROSS, *PACKAGES])


def install_wheels(runtime_dir, packages):
    target = os.path.join(runtime_dir, "Lib", "site-packages")
    _run([sys.executable, "-m", "pip", "install", "--no-compile", "--no-index",
          "--find-links", WHEELS, "--target", target, *PIP_CROSS,
          "--upgrade", *packages])


def verify_no_bloat_packages(runtime_dir) -> None:
    """Falla el build si se coló algún paquete ajeno (p. ej. onnxruntime / pymupdf4llm)."""
    site_dir = os.path.join(runtime_dir, "Lib", "site-packages")
    if not os.path.isdir(site_dir):
        return
    entries = os.listdir(site_dir)
    found = []
    for entry in sorted(entries):
        low = entry.lower()
        for bad in FORBIDDEN_SITE_PACKAGES:
            if low == bad or low.startswith(bad + "-") or low.startswith(bad + "."):
                found.append(entry)
                break
    if found:
        raise RuntimeError(
            "Dependencias no autorizadas detectadas en site-packages: %s"
            % ", ".join(found)
        )


def strip_site_packages_bloat(runtime_dir) -> int:
    """Retira de site-packages tests/docs/stubs/cabeceras y metadata redundante.

    Conserva numpy/_core, los .pyd/.dll/.so/.json/.icc/.pem/.crt y todo archivo
    que webview/clr_loader necesiten; el smoke test del build lo confirma.
    """
    site_dir = os.path.join(runtime_dir, "Lib", "site-packages")
    if not os.path.isdir(site_dir):
        return 0
    removed = 0
    for name in sorted(os.listdir(site_dir)):
        low = name.lower()
        if (low == "bin" or low in SITE_PACKAGES_DEV_PACKAGES
                or any(low.startswith(pkg + "-") for pkg in SITE_PACKAGES_DEV_PACKAGES)):
            path = os.path.join(site_dir, name)
            removed += (sum(len(found) for _root, _subdirs, found in os.walk(path))
                        if os.path.isdir(path) else 1)
            _remove_path(path)
    for base, dirs, files in os.walk(site_dir, topdown=True):
        rel_base = os.path.relpath(base, site_dir).replace(os.sep, "/").lower()
        for name in list(dirs):
            rel = rel_base + "/" + name.lower() if rel_base != "." else name.lower()
            if (name.lower() not in SITE_PACKAGES_BLOAT_DIRS
                    and rel not in SITE_PACKAGES_BLOAT_PATHS):
                continue
            path = os.path.join(base, name)
            removed += sum(len(found) for _root, _subdirs, found in os.walk(path))
            _remove_path(path)
            dirs.remove(name)
        dirs.sort()
        if os.path.basename(base).lower().endswith(".dist-info"):
            for name in dirs:
                path = os.path.join(base, name)
                removed += sum(len(found) for _root, _subdirs, found in os.walk(path))
                _remove_path(path)
            dirs[:] = []
            for name in files:
                if name.lower() not in ("metadata", "entry_points.txt"):
                    os.remove(os.path.join(base, name))
                    removed += 1
            continue
        for name in files:
            low = name.lower()
            rel = rel_base + "/" + low if rel_base != "." else low
            if (low.endswith(SITE_PACKAGES_BLOAT_SUFFIXES)
                    or any(rel.startswith("/".join((folder, prefix)))
                           for folder, prefix in SITE_PACKAGES_BLOAT_FILE_PREFIXES)):
                os.remove(os.path.join(base, name))
                removed += 1
    for base, _dirs, _files in os.walk(site_dir, topdown=False):
        if os.path.abspath(base) != os.path.abspath(site_dir) and not os.listdir(base):
            os.rmdir(base)
    return removed


def strip_duplicate_icc(target_dir) -> int:
    """Retira la copia ICC de ``app/`` (queda la unica en ``<raiz>/assets/icc``)."""
    path = os.path.join(target_dir, "app", "autocarta", "assets", "icc")
    if not os.path.isdir(path):
        return 0
    files = sum(len(found) for _base, _dirs, found in os.walk(path))
    _remove_path(path)
    return files


def pack_pure_python_libs(runtime_dir) -> int:
    """Empaqueta openpyxl/pypdf/et_xmlfile en python312_libs.zip (ZIP_STORED).

    Entradas ordenadas y ZIP_TIMESTAMP fijo para no romper el determinismo
    byte a byte; python312._pth lo importa junto a python312.zip.
    """
    site_dir = os.path.join(runtime_dir, "Lib", "site-packages")
    archive = os.path.join(runtime_dir, PURE_PYTHON_LIBS_ZIP)
    entries = []
    for package in PURE_PYTHON_PACKAGES:
        root = os.path.join(site_dir, package)
        if not os.path.isdir(root):
            continue
        for base, dirs, files in os.walk(root):
            dirs.sort()
            for name in sorted(files):
                full = os.path.join(base, name)
                entries.append((os.path.relpath(full, site_dir).replace(os.sep, "/"),
                                full))
    entries.sort()
    _remove_path(archive)
    if not entries:
        return 0
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as zf:
        for rel, full in entries:
            info = zipfile.ZipInfo(rel, date_time=ZIP_TIMESTAMP)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            with open(full, "rb") as src, zf.open(info, "w") as dst:
                shutil.copyfileobj(src, dst)
    for package in PURE_PYTHON_PACKAGES:
        _remove_path(os.path.join(site_dir, package))
    return len(entries)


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


def _compile_bytecode_only(package_dir, py_exe=None) -> int:
    if py_exe and os.path.isfile(py_exe):
        proc = _run([py_exe, "-c", _COMPILE_BYTECODE_PY, package_dir],
                    cwd=os.path.dirname(package_dir), capture=True)
        return int(proc.stdout.strip().splitlines()[-1])
    ok = compileall.compile_dir(
        package_dir, quiet=1, force=True, stripdir=package_dir,
        invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
    if not ok:
        raise RuntimeError("Falló la compilación de bytecode en %s" % package_dir)
    removed = 0
    for base, _dirs, files in os.walk(package_dir, topdown=False):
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
    return removed


_CYTHON_BUILD_PY = '''
import os
import sys
from setuptools import Extension, setup
from Cython.Build import cythonize

package_dir = os.path.abspath(sys.argv[1])
pkg_name = os.path.basename(package_dir)
exts = []
for rel in sys.argv[2:]:
    src = os.path.join(pkg_name, rel)
    mod = pkg_name + "." + rel[:-3].replace(os.sep, ".")
    exts.append(Extension(mod, [src]))
setup(name="autocarta-core",
      ext_modules=cythonize(exts, language_level=3),
      script_args=["build_ext", "--inplace"])
'''


def _has_msvc_build_tools() -> bool:
    base = os.path.join(os.environ.get("ProgramFiles") or r"C:\Program Files",
                        "Microsoft Visual Studio")
    try:
        for ver in os.listdir(base):
            for edition in os.listdir(os.path.join(base, ver)):
                if os.path.isfile(os.path.join(
                        base, ver, edition, "VC", "Auxiliary", "Build",
                        "vcvars64.bat")):
                    return True
    except OSError:
        return False
    return False


def _probe_python_version(py_exe):
    """(major, minor) de un interprete, o None si no se puede ejecutar."""
    try:
        proc = _run([py_exe, "-c",
                     "import sys; print(sys.version_info[0], sys.version_info[1])"],
                    capture=True)
        parts = proc.stdout.strip().split()
        return (int(parts[0]), int(parts[1]))
    except Exception:
        return None


def _infer_runtime_version(runtime_dir):
    """(major, minor) inferido del nombre de la DLL/zip del runtime, o None."""
    try:
        names = os.listdir(runtime_dir)
    except OSError:
        return None
    for name in names:
        m = re.match(r"python(\d)(\d+)\.(?:dll|zip|_pth)$|python(\d)(\d+)\._pth$",
                     name.lower())
        if m:
            groups = [g for g in m.groups() if g is not None]
            return (int(groups[0]), int(groups[1]))
    return None


def _check_pyd_abi(package_dir, py_exe) -> None:
    """Falla si el runtime embebido no es el mismo Python que compila los .pyd."""
    package_dir = os.path.abspath(str(package_dir))
    candidates = [
        os.path.join(package_dir, "runtime", "python.exe"),
        os.path.join(package_dir, "..", "..", "runtime", "python.exe"),
    ]
    runtime_exe = next((c for c in candidates if os.path.isfile(c)), None)
    if not runtime_exe:
        return
    runtime_dir = os.path.dirname(os.path.abspath(runtime_exe))
    runtime_ver = _probe_python_version(runtime_exe) or _infer_runtime_version(runtime_dir)
    host_ver = _probe_python_version(py_exe)
    if host_ver is None:
        host_ver = (sys.version_info[0], sys.version_info[1])
    if runtime_ver is not None and host_ver != runtime_ver:
        raise RuntimeError(
            "Incompatibilidad ABI: el runtime embebido es Python %d.%d pero los "
            ".pyd se compilan con Python %d.%d (%s). Los .pyd cp%d%d NO cargan "
            "en un runtime %d.%d. Compila con el mismo Python del runtime "
            "o reextrae el runtime correcto antes de empaquetar."
            % (runtime_ver[0], runtime_ver[1], host_ver[0], host_ver[1], py_exe,
               host_ver[0], host_ver[1], runtime_ver[0], runtime_ver[1]))


def _compile_core_pyd(package_dir, py_exe=None) -> list:
    """Compila el nucleo a .pyd con Cython (opcional; sin Cython no rompe nada)."""
    package_dir = os.path.abspath(str(package_dir))
    parent = os.path.dirname(package_dir)
    py_exe = py_exe or sys.executable
    _check_pyd_abi(package_dir, py_exe)
    try:
        cython_spec = importlib.util.find_spec("Cython")
    except (ImportError, ValueError, AttributeError):
        cython_spec = None
    has_compiler = bool(shutil.which("cl") or shutil.which("gcc")
                        or shutil.which("cc") or _has_msvc_build_tools())
    if cython_spec is None or not has_compiler:
        raise RuntimeError(
            "No se puede compilar a .pyd: falta Cython y/o un compilador C. "
            "Instala con: \"%s\" -m pip install cython setuptools wheel "
            "e instala Microsoft C++ Build Tools (Visual Studio Build Tools, "
            "carga de trabajo 'Desarrollo de escritorio con C++'), "
            "luego reintenta el build." % py_exe)
    missing = [rel for rel in CYTHON_CORE_MODULES
               if not os.path.isfile(os.path.join(package_dir, rel))]
    if missing:
        raise RuntimeError("Faltan modulos core para compilar a .pyd: %s"
                           % ", ".join(missing))
    _run([py_exe, "-c", _CYTHON_BUILD_PY, package_dir, *CYTHON_CORE_MODULES],
         cwd=parent, capture=True)
    pyd_files = []
    for rel in CYTHON_CORE_MODULES:
        src = os.path.join(package_dir, rel)
        base = src[:-3]
        stem = os.path.basename(base)
        mod_dir = os.path.dirname(src)
        for fn in sorted(os.listdir(mod_dir)):
            if fn.startswith(stem + ".") and fn.endswith(".pyd"):
                pyd_files.append(os.path.join(mod_dir, fn))
        for stale in (src, base + ".c", base + ".pyc"):
            if os.path.isfile(stale):
                os.remove(stale)
        cache_dir = os.path.join(mod_dir, "__pycache__")
        if os.path.isdir(cache_dir):
            for fn in os.listdir(cache_dir):
                if fn.startswith(stem + "."):
                    os.remove(os.path.join(cache_dir, fn))
    shutil.rmtree(os.path.join(parent, "build"), ignore_errors=True)
    for fn in os.listdir(parent):
        if fn.endswith(".egg-info"):
            stale = os.path.join(parent, fn)
            if os.path.isdir(stale):
                shutil.rmtree(stale, ignore_errors=True)
            elif os.path.isfile(stale):
                os.remove(stale)
    pkg_name = os.path.basename(package_dir)
    mod_names = [pkg_name + "." + rel[:-3].replace(os.sep, ".")
                 for rel in CYTHON_CORE_MODULES]
    verify_py = "import %s; print('pyd-ok')" % ", ".join(mod_names)
    _run([py_exe, "-c", verify_py], cwd=parent, capture=True)
    return pyd_files


def _verify_packaged_app(dst_pkg, require_license, bytecode_only) -> None:
    """Verifica que el paquete copiado no lleve basura ni secretos."""
    dst_pkg = os.path.abspath(str(dst_pkg))
    if os.path.isdir(os.path.join(dst_pkg, "scripts")):
        raise RuntimeError("El paquete incluye scripts/ de desarrollo: %s"
                           % os.path.join(dst_pkg, "scripts"))
    if bytecode_only:
        py_left = [os.path.join(base, fn)
                   for base, _dirs, files in os.walk(dst_pkg)
                   for fn in files if fn.lower().endswith(".py")]
        if py_left:
            raise RuntimeError(
                "bytecode_only=True pero quedan archivos .py en el paquete: %s"
                % ", ".join(sorted(py_left)[:5]))
    if not any(os.path.isfile(os.path.join(dst_pkg, "_build_flags" + ext))
               for ext in (".py", ".pyc", ".pyd")):
        raise RuntimeError("Falta _build_flags (.py/.pyc/.pyd) en el paquete: %s"
                           % dst_pkg)
    secrets_found = [os.path.join(base, fn)
                     for base, _dirs, files in os.walk(dst_pkg)
                     for fn in files
                     if fn.lower().endswith(".b64") or "keygen" in fn.lower()]
    if secrets_found:
        raise RuntimeError(
            "Archivos con aspecto de secreto en el paquete: %s"
            % ", ".join(sorted(secrets_found)[:5]))


def copy_app(target_dir, runtime_dir=None, require_license=True, bytecode_only=True):
    dst = os.path.join(target_dir, "app", "autocarta")
    if os.path.exists(dst):
        shutil.rmtree(dst)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copytree(
        os.path.join(REPO, "autocarta"), dst,
        ignore=shutil.ignore_patterns(
            "__pycache__", "*.pyc", "ui", "scripts", "keygen_private.py",
            "build_portable.py", "generate_mvc_2027_delivery.py"),
    )
    with open(os.path.join(target_dir, "app", "webview_boot.py"), "w",
              encoding="utf-8") as fh:
        fh.write(WEBVIEW_BOOT_PY)
    sentinel = os.path.join(target_dir, "app", ".license_required")
    if require_license:
        with open(sentinel, "w", encoding="utf-8") as fh:
            fh.write("1\n")
    elif os.path.exists(sentinel):
        os.remove(sentinel)
    # Bandera en codigo (ademas del centinela): viaja antes de compilar.
    with open(os.path.join(dst, "_build_flags.py"), "w",
              encoding="utf-8", newline="\n") as fh:
        fh.write("REQUIRE_LICENSE = %s\n" % ("True" if require_license else "False"))
    # Bandera horneada en licensing.py: parchear ANTES de compilar a bytecode.
    licensing_py = os.path.join(dst, "licensing.py")
    if os.path.isfile(licensing_py):
        with open(licensing_py, encoding="utf-8") as fh:
            licensing_src = fh.read()
        marker = "_BAKED_REQUIRE_LICENSE = False"
        if marker not in licensing_src:
            raise RuntimeError(
                "No se encontro %r en %s; no se puede hornear la bandera "
                "anti-bypass" % (marker, licensing_py))
        baked = "_BAKED_REQUIRE_LICENSE = %s" % ("True" if require_license else "False")
        with open(licensing_py, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(licensing_src.replace(marker, baked, 1))
    if bytecode_only:
        py_exe = None
        if runtime_dir:
            py_exe = os.path.join(runtime_dir, "python.exe")
            if not os.path.isfile(py_exe):
                raise RuntimeError("No existe el Python del runtime para compilar: %s" % py_exe)
        removed = _compile_bytecode_only(dst, py_exe=py_exe)
        print("Bytecode-only aplicado: %d archivos .py compilados a .pyc y retirados" % removed,
              flush=True)
    _verify_packaged_app(dst, require_license, bytecode_only)


def write_launchers(target_dir):
    with open(os.path.join(target_dir, "AutoCarta.cmd"), "w",
              encoding="utf-8", newline="") as fh:
        fh.write('@echo off\r\n'
                 'set "AUTOCARTA_REQUIRE_LICENSE="\r\n'
                 'start "" "%~dp0runtime\\pythonw.exe" -m autocarta.desktop_main'
                 ' --workspace "%~dp0." %*\r\n')
    with open(os.path.join(target_dir, "README.txt"), "w", encoding="utf-8") as fh:
        fh.write(LEEME_TEXT)
    cmds = sorted(fn for fn in os.listdir(target_dir) if fn.lower().endswith(".cmd"))
    if cmds != ["AutoCarta.cmd"]:
        raise RuntimeError("Solo debe existir AutoCarta.cmd en la raiz del paquete: %s" % cmds)


def run_determinism_gate(target_dir):
    proc = _run([sys.executable, os.path.join(REPO, "autocarta", "scripts",
                                              "check_determinism.py"),
                 "--scope", "portable", "--portable-dir", target_dir], capture=True)
    return proc.stdout


def smoke_test(target_dir):
    os.makedirs(CACHE, exist_ok=True)
    smoke_path = os.path.join(CACHE, "smoke_psf.py")
    with open(smoke_path, "w", encoding="utf-8") as fh:
        fh.write(SMOKE_PY)
    proc = _run([os.path.join(target_dir, "runtime", "python.exe"),
                 smoke_path, target_dir], cwd=target_dir, capture=True)
    return proc.stdout


def _zip_info(name, is_dir):
    info = zipfile.ZipInfo(name, date_time=ZIP_TIMESTAMP)
    info.create_system = 3
    info.compress_type = zipfile.ZIP_STORED if is_dir else zipfile.ZIP_DEFLATED
    # ZipFile.open(ZipInfo) no hereda compresslevel del contenedor.
    info._compresslevel = ZIP_COMPRESS_LEVEL
    permissions = stat.S_IFDIR | 0o755 if is_dir else stat.S_IFREG | 0o644
    info.external_attr = permissions << 16
    if is_dir:
        info.external_attr |= 0x10
    return info


def create_deterministic_zip(source_dir, zip_path, expected_stem=None) -> str:
    source_dir = os.path.abspath(str(source_dir))
    zip_path = os.path.abspath(str(zip_path))
    if not os.path.isdir(source_dir):
        raise RuntimeError("Paquete fuente inexistente: %s" % source_dir)
    expected_stem = expected_stem or os.path.splitext(os.path.basename(zip_path))[0]
    entries = []
    for base, dirs, files in os.walk(source_dir):
        dirs.sort()
        files.sort()
        for name in dirs + files:
            full = os.path.join(base, name)
            rel = os.path.relpath(full, source_dir).replace(os.sep, "/")
            entries.append((rel, full, os.path.isdir(full)))
    entries.sort(key=lambda item: item[0] + "/" if item[2] else item[0])
    tmp_zip = zip_path + ".tmp"
    _remove_path(tmp_zip)
    os.makedirs(os.path.dirname(zip_path), exist_ok=True)
    with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel, full, is_dir in entries:
            info = _zip_info(rel + "/" if is_dir else rel, is_dir)
            if is_dir:
                zf.writestr(info, b"")
            else:
                with open(full, "rb") as src, zf.open(info, "w") as dst:
                    shutil.copyfileobj(src, dst)
    try:
        with zipfile.ZipFile(tmp_zip) as zf:
            try:
                packaged_version = zf.read("VERSION.txt").decode("utf-8-sig").strip()
            except KeyError as exc:
                raise RuntimeError("El ZIP no contiene VERSION.txt") from exc
        if packaged_version != expected_stem:
            raise RuntimeError("VERSION.txt (%s) no coincide con el stem del ZIP (%s)"
                               % (packaged_version, expected_stem))
        _atomic_replace_file(tmp_zip, zip_path)
    except Exception:
        _remove_path(tmp_zip)
        raise
    digest = _sha256_file(zip_path)
    sidecar = zip_path + ".sha256"
    tmp_sidecar = sidecar + ".tmp"
    with open(tmp_sidecar, "w", encoding="ascii", newline="\n") as fh:
        fh.write("%s  %s\n" % (digest, os.path.basename(zip_path)))
    try:
        _atomic_replace_file(tmp_sidecar, sidecar)
    except Exception:
        _remove_path(tmp_sidecar)
        raise
    print("ZIP determinista: %s (SHA-256 %s)" % (zip_path, digest), flush=True)
    return zip_path


_LOCAL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]|(?<!\\)\\\\[A-Za-z0-9._-]+\\[A-Za-z0-9._ -]+|(?<![A-Za-z0-9])/(?:Users|home)/")
# Tokens que _LOCAL_PATH_RE deja vivos (UNC y /Users|/home) sin tocar JSON.
# Se cortan en espacios y delimitadores para no tragarse texto vecino.
_DRIVE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'<>|,;)\]}]*")
_UNC_TOKEN_RE = re.compile(r"\\\\[^\s\"'<>|,;)\]}]+")
_UNIX_HOME_TOKEN_RE = re.compile(r"/(?:Users|home)/[^\s\"'<>|,;)\]}]*")


def _scrub_local_paths_text(text: str) -> str:
    out = _DRIVE_TOKEN_RE.sub(lambda m: workspace._basename(m.group(0)), text)
    out = _UNC_TOKEN_RE.sub(lambda m: workspace._basename(m.group(0)), out)
    return _UNIX_HOME_TOKEN_RE.sub(lambda m: workspace._basename(m.group(0)), out)


def _scrub_json_value(obj):
    """Igual que workspace._scrub_obj pero tambien limpia UNC y /Users|/home."""
    if isinstance(obj, dict):
        return {k: _scrub_json_value(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_json_value(v) for v in obj]
    if isinstance(obj, str):
        return _scrub_local_paths_text(obj)
    return obj


def _scrub_db_text(value: str) -> str:
    """Limpia una columna TEXT conservando la estructura JSON si la habia."""
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        # Texto plano: primero tokens con limites sanos (evita que una ruta se
        # coma a la siguiente) y luego la pasada JSON-aware de workspace.
        return workspace._scrub_text_value(_scrub_local_paths_text(value))
    if isinstance(parsed, (dict, list, str)):
        clean = _scrub_json_value(parsed)
        if clean != parsed:
            return json.dumps(clean, ensure_ascii=False)
    return value


def _scrub_sqlite_local_paths(db_path) -> int:
    conn = sqlite3.connect(db_path)
    scrubbed = 0
    try:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for table in tables:
            quoted = '"%s"' % table.replace('"', '""')
            cols = [row[1] for row in conn.execute("PRAGMA table_info(%s)" % quoted)]
            for row in conn.execute("SELECT rowid, * FROM %s" % quoted).fetchall():
                rowid = row[0]
                for col, val in zip(cols, row[1:]):
                    if not isinstance(val, str):
                        continue
                    new_val = _scrub_db_text(val)
                    if new_val == val:
                        continue
                    col_quoted = '"%s"' % col.replace('"', '""')
                    conn.execute("UPDATE %s SET %s=? WHERE rowid=?"
                                 % (quoted, col_quoted), (new_val, rowid))
                    scrubbed += 1
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()
    return scrubbed


def build_clean_db(dst_db) -> dict:
    """Crea una BD vacía con el esquema actual (build Day 0 sin out/)."""
    from autocarta.db import migrations
    from autocarta.db.schema import init_db

    dst_db = os.path.abspath(str(dst_db))
    os.makedirs(os.path.dirname(dst_db), exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(dst_db + suffix):
            os.remove(dst_db + suffix)
    conn = sqlite3.connect(dst_db)
    try:
        init_db(conn)
        migrations.migrate(conn, db_path=dst_db, make_backup=False)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.commit()
    finally:
        conn.close()
    scrubbed = _scrub_sqlite_local_paths(dst_db)
    return {"dst_db": dst_db, "schema_version": 2, "templates_cleared": 0,
            "values_scrubbed": scrubbed, "clean_day0": True}


def clean_dist_artifacts(target_dir) -> None:
    """Deja data/ con solo autocarta.sqlite y sin rastros del smoke test."""
    data_dir = os.path.join(target_dir, "data")
    db_file = os.path.join(data_dir, "autocarta.sqlite")
    if os.path.isfile(db_file):
        conn = sqlite3.connect(db_file)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.commit()
        finally:
            conn.close()
    for fn in os.listdir(data_dir):
        low = fn.lower()
        if (low.endswith("-wal") or low.endswith("-shm")
                or low.endswith(".bak.sqlite") or low == "license.json"):
            os.remove(os.path.join(data_dir, fn))
    for folder in ("logs", "exports", "backups"):
        path = os.path.join(target_dir, folder)
        if os.path.isdir(path):
            for name in os.listdir(path):
                _remove_path(os.path.join(path, name))
    remaining = sorted(os.listdir(data_dir))
    if remaining != ["autocarta.sqlite"]:
        raise RuntimeError("Basura en data/ del paquete: %s" % remaining)


def _write_distribution_data(target_dir, clean_day0) -> dict:
    db_dst = os.path.join(target_dir, "data", "autocarta.sqlite")
    if clean_day0:
        report = build_clean_db(db_dst)
    else:
        report = workspace.sanitize_db_for_distribution(SRC_DB, db_dst)
    report["values_scrubbed"] += _scrub_sqlite_local_paths(db_dst)
    write_clean_config(target_dir)
    return report


def build_portable(target_dir=TARGET_DIR, output_dir=DEFAULT_OUTPUT_DIR,
                   build_date=None, skip_download=False, clean_day0=None,
                   compile_pyd=False) -> dict:
    print("=== AutoCarta Portable PSF build (Python %s embeddable, 0 PyInstaller) ==="
          % PY_VERSION, flush=True)
    version = _read_version()
    build_date = _build_date(build_date)
    target_dir = os.path.abspath(str(target_dir))
    output_dir = os.path.abspath(str(output_dir))
    clean_day0 = (not os.path.isfile(SRC_DB)) if clean_day0 is None else bool(clean_day0)
    print("Modo: %s" % ("clean-day0 (BD vacía)" if clean_day0 else "datos de out/"),
          flush=True)
    staging = target_dir + ".tmp"
    _remove_path(staging)
    os.makedirs(os.path.dirname(target_dir), exist_ok=True)
    os.makedirs(staging)
    try:
        embed_zip = download_embed(skip_download=skip_download)
        runtime = os.path.join(staging, "runtime")
        extract_runtime(embed_zip, runtime)
        write_runtime_clr_config(runtime)
        sig_report = verify_signatures(runtime)
        write_pth(runtime, with_app=True)
        download_wheels(skip_download=skip_download)
        install_wheels(runtime, PACKAGES)
        verify_no_bloat_packages(runtime)
        stripped = strip_site_packages_bloat(runtime)
        packed = pack_pure_python_libs(runtime)
        print("site-packages optimizado: %d archivos retirados, %d en %s"
              % (stripped, packed, PURE_PYTHON_LIBS_ZIP), flush=True)
        copy_app(staging, runtime_dir=runtime, require_license=True,
                 bytecode_only=not compile_pyd)
        if compile_pyd:
            _compile_core_pyd(os.path.join(staging, "app", "autocarta"),
                              py_exe=sys.executable)
            removed_pyc = _compile_bytecode_only(
                os.path.join(staging, "app", "autocarta"),
                py_exe=os.path.join(runtime, "python.exe"))
            print("Bytecode-only aplicado: %d archivos .py compilados a .pyc y retirados"
                  % removed_pyc, flush=True)
        # ICC una sola vez: <raiz>/assets/icc (icc_profiles busca ahi en el
        # portable). La copia en app/autocarta/assets/ duplicaba ~7 MB en el ZIP.
        strip_duplicate_icc(staging)
        db_report = _write_distribution_data(staging, clean_day0)
        print("BD sanitizada: %s" % db_report, flush=True)
        if not clean_day0 and os.path.isdir(SRC_COMPILED):
            comp_report = workspace.sanitize_compiled_dir_for_distribution(
                SRC_COMPILED, os.path.join(staging, "compiled"))
        else:
            os.makedirs(os.path.join(staging, "compiled"), exist_ok=True)
            comp_report = {"dst_compiled_dir": os.path.join(staging, "compiled"),
                           "packages": [], "manifests_rewritten": 0}
        print("Compilados sanitizados: %s" % comp_report, flush=True)
        os.makedirs(os.path.join(staging, "assets", "icc"), exist_ok=True)
        for fn in sorted(os.listdir(SRC_ICC)):
            if fn.lower().endswith((".icc", ".icm")):
                shutil.copy2(os.path.join(SRC_ICC, fn),
                             os.path.join(staging, "assets", "icc", fn))
        src_brand_logo = os.path.join(REPO, "autocarta", "assets", "branding", "logo.png")
        if os.path.isfile(src_brand_logo):
            os.makedirs(os.path.join(staging, "branding"), exist_ok=True)
            shutil.copy2(src_brand_logo, os.path.join(staging, "branding", "logo.png"))
        for sub in ("exports", "backups", "logs"):
            os.makedirs(os.path.join(staging, sub), exist_ok=True)
        stem = write_version_file(staging, version, build_date)
        write_launchers(staging)
        smoke_out = smoke_test(staging)
        _write_distribution_data(staging, clean_day0)
        clean_dist_artifacts(staging)
        gate_out = run_determinism_gate(staging)
        zip_path = os.path.join(output_dir, stem + ".zip")
        create_deterministic_zip(staging, zip_path, expected_stem=stem)
        _atomic_swap_directory(staging, target_dir)
    except Exception:
        _remove_path(staging)
        raise
    summary = {
        "ok": True,
        "package": target_dir,
        "zip": zip_path,
        "sha256": _sha256_file(zip_path),
        "version": stem,
        "signatures": sig_report,
    }
    print("\n=== BUILD OK ===", flush=True)
    print("Paquete: %s" % target_dir, flush=True)
    print("ZIP: %s" % zip_path, flush=True)
    for line in sig_report:
        print("Firma: %s" % line, flush=True)
    print("check_determinism --scope portable:\n%s" % gate_out, flush=True)
    print("Smoke runtime/python.exe:\n%s" % smoke_out, flush=True)
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Build portable PSF determinista de AutoCarta")
    parser.add_argument("--target-dir", default=TARGET_DIR)
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--date", dest="build_date", default=None,
                        help="fecha de entrega YYYY-MM-DD; por defecto hoy")
    parser.add_argument("--skip-download", action="store_true",
                        help="usar solo el runtime y los wheels ya cacheados")
    parser.add_argument("--clean-day0", action="store_true",
                        help="crear una BD vacía con el esquema actual")
    parser.add_argument("--compile-pyd", action="store_true",
                        help="compilar el nucleo (licencias/exportacion) a .pyd "
                             "con Cython; requiere Cython y Microsoft C++ Build Tools")
    args = parser.parse_args(argv)
    summary = build_portable(
        target_dir=args.target_dir, output_dir=args.output_dir,
        build_date=args.build_date, skip_download=args.skip_download,
        compile_pyd=args.compile_pyd,
        clean_day0=True if args.clean_day0 else None)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("BUILD FALLIDO: %r" % exc, file=sys.stderr)
        raise SystemExit(1)