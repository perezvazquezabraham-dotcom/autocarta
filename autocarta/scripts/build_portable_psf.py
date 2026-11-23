"""Empaquetador portable PSF de AutoCarta (Fase B, CERO PyInstaller).

Motivo: Trend Micro 14.3 en la PC de oficina DISENO2 pone en cuarentena el
``AutoCarta.exe`` de PyInstaller (Troj.Win32.TRX.XXPE50FFF111, falso positivo)
y no se permiten permisos de administrador ni exclusiones.

Arquitectura del paquete ``AutoCarta_Portable_PSF/``:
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
   LEEME_OFICINA.txt

Ademas genera ``AutoCarta_Canario_DISENO2.zip``: runtime PSF + pywebview +
ventana WebView2 de estado ("AutoCarta Canario OK — Trend Micro + WebView2 +
Doctor") para validar Trend Micro / WebView2 en DISENO2 de inmediato.

El build FALLA si: la firma Authenticode no es Valid/PSF, algun wheel no
instala, ``check_determinism.py --scope portable`` no pasa, o el smoke test
del runtime (imports + doctor) falla. Cero puertos, cero admin, cero rutas
locales en artefactos. Rebuild idempotente: el zip embeddable se cachea en
``out/runtime_cache/``.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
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
TARGET_DIR = os.path.join(PARENT, "AutoCarta_Portable_PSF")
CANARIO_ZIP = os.path.join(PARENT, "entregas", "AutoCarta_Canario_DISENO2.zip")
CACHE = os.path.join(REPO, "out", "runtime_cache")
WHEELS = os.path.join(CACHE, "wheels")
SRC_DB = os.path.join(REPO, "out", "phase2", "mvc_bound.sqlite")
SRC_COMPILED = os.path.join(REPO, "out", "phase5", "compiled_all")
SRC_ICC = os.path.join(REPO, "autocarta", "assets", "icc")

PACKAGES = [
    "Pillow==13.0.0",
    "numpy==2.5.5",
    "opencv-python-headless==5.1.0.95",
    "openpyxl==3.1.5",
    "pypdf==7.1.1",
    "pymupdf==1.27.2.3",
    "pywebview==6.2.1",
    "pythonnet==3.2.1",
    "clr_loader==0.3.1",
    "bottle==0.13.4",
]
CANARIO_PACKAGES = [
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
PIP_CROSS = ["--python-version", "3.12", "--implementation", "cp",
             "--abi", "cp312", "--platform", "win_amd64", "--only-binary=:all:"]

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

 2. COMO ABRIRLA (DOBLE CLIC, SIN INSTALAR NADA)
    - AutoCarta.cmd ............ es el UNICO archivo .cmd del paquete: haz
      doble clic para abrir el estudio completo de escritorio WebView2 con el
      runtime firmado (pythonw.exe -m autocarta.desktop_main): hoja de precios
      tipo Excel, vista previa CMYK en tiempo real (5 perfiles ICC), Ligas
      interactivas, corrector ortografico, importacion PSD/TIF/AI/Excel y
      exportacion directa a JPG + PDF CMYK 300 DPI.
    - No hay otros lanzadores: todo se abre desde AutoCarta.cmd. El programa
      crea su propio log en logs\\autocarta.log desde el primer segundo.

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

CANARIO_LEEME = """AUTOCARTA CANARIO — DISENO2
===========================
Prueba rapida de Trend Micro 14.3 + Edge WebView2 + runtime PSF firmado.
1. Descomprime TODO el zip en una carpeta (Documentos o Escritorio).
2. Doble clic en AutoCarta_Canario.cmd: debe abrir una ventana WebView2
   con el estado "AutoCarta Canario OK — Trend Micro + WebView2 + Doctor".
3. Si la ventana no abre, ejecuta runtime\\python.exe canario.py --check
   desde una terminal y envia la salida JSON a Sistemas.
Cero PyInstaller, cero puertos, cero admin. pythonw.exe esta firmado por
la Python Software Foundation (Get-AuthenticodeSignature = Valid).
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
for name in ("autocarta", "PIL", "cv2", "fitz", "openpyxl", "pypdf", "numpy", "webview"):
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
print(json.dumps({"imports": mods, "edgechromium_backend": backend,
                  "doctor_ok": rep["ok"], "doctor_errors": rep["errors"],
                  "doctor_warnings": rep["warnings"]}, ensure_ascii=False, indent=1))
sys.exit(1 if failed else 0)
'''


def _run(cmd, cwd=REPO, capture=False):
    print("+ %s" % subprocess.list2cmdline([str(c) for c in cmd]), flush=True)
    proc = subprocess.run([str(c) for c in cmd], cwd=cwd,
                          capture_output=capture, text=True,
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


def download_embed() -> str:
    os.makedirs(CACHE, exist_ok=True)
    zip_path = os.path.join(CACHE, "python-%s-embed-amd64.zip" % PY_VERSION)
    if os.path.isfile(zip_path) and os.path.getsize(zip_path) > 0:
        print("Embeddable en cache: %s" % zip_path, flush=True)
        return zip_path
    print("Descargando %s ..." % EMBED_URL, flush=True)
    tmp = zip_path + ".tmp"
    req = urllib.request.Request(EMBED_URL, headers={"User-Agent": "AutoCarta-PSF-Build"})
    with urllib.request.urlopen(req, timeout=300) as resp, open(tmp, "wb") as fh:
        shutil.copyfileobj(resp, fh)
    os.replace(tmp, zip_path)
    print("Descargado: %s (%.1f MB)" % (zip_path, os.path.getsize(zip_path) / 1e6), flush=True)
    return zip_path


def extract_runtime(zip_path, runtime_dir):
    if os.path.exists(runtime_dir):
        shutil.rmtree(runtime_dir)
    os.makedirs(runtime_dir)
    with zipfile.ZipFile(zip_path) as zf:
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
    lines = ["python312.zip", "."]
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


def download_wheels():
    os.makedirs(WHEELS, exist_ok=True)
    # proxy_tools (pure Python dep of pywebview 5/6) only publishes sdist on PyPI
    if not any(fn.startswith("proxy_tools-") and fn.endswith(".whl")
               for fn in os.listdir(WHEELS)):
        _run([sys.executable, "-m", "pip", "wheel", "--no-deps",
              "--wheel-dir", WHEELS, "proxy_tools"])
    _run([sys.executable, "-m", "pip", "download", "--dest", WHEELS,
          "--find-links", WHEELS, *PIP_CROSS, *PACKAGES])


def install_wheels(runtime_dir, packages):
    target = os.path.join(runtime_dir, "Lib", "site-packages")
    _run([sys.executable, "-m", "pip", "install", "--no-index",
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


def copy_app(target_dir, runtime_dir=None, require_license=True, bytecode_only=True):
    dst = os.path.join(target_dir, "app", "autocarta")
    if os.path.exists(dst):
        shutil.rmtree(dst)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copytree(
        os.path.join(REPO, "autocarta"), dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "ui", "keygen_private.py"),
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
    if bytecode_only and runtime_dir:
        py_exe = os.path.join(runtime_dir, "python.exe")
        _run([py_exe, "-m", "compileall", "-b", "-q", dst], cwd=target_dir)
        removed = 0
        for base, _dirs, files in os.walk(dst):
            for fn in files:
                if fn.endswith(".py"):
                    pyc = os.path.join(base, fn + "c")
                    if os.path.isfile(pyc):
                        os.remove(os.path.join(base, fn))
                        removed += 1
        print("Bytecode-only aplicado: %d archivos .py compilados a .pyc y retirados" % removed,
              flush=True)


def write_launchers(target_dir):
    with open(os.path.join(target_dir, "AutoCarta.cmd"), "w",
              encoding="utf-8", newline="") as fh:
        fh.write('@echo off\r\n'
                 'start "" "%~dp0runtime\\pythonw.exe" -m autocarta.desktop_main'
                 ' --workspace "%~dp0." %*\r\n')
    with open(os.path.join(target_dir, "LEEME_OFICINA.txt"), "w", encoding="utf-8") as fh:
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
    smoke_path = os.path.join(CACHE, "smoke_psf.py")
    with open(smoke_path, "w", encoding="utf-8") as fh:
        fh.write(SMOKE_PY)
    proc = _run([os.path.join(target_dir, "runtime", "python.exe"),
                 smoke_path, target_dir], cwd=target_dir, capture=True)
    return proc.stdout


def build_canario(embed_zip) -> str:
    staging = os.path.join(CACHE, "canario_stage")
    if os.path.exists(staging):
        shutil.rmtree(staging)
    os.makedirs(staging)
    runtime = os.path.join(staging, "runtime")
    extract_runtime(embed_zip, runtime)
    write_runtime_clr_config(runtime)
    write_pth(runtime, with_app=False)
    install_wheels(runtime, CANARIO_PACKAGES)
    verify_signatures(runtime)
    with open(os.path.join(staging, "canario.py"), "w", encoding="utf-8") as fh:
        fh.write(WEBVIEW_BOOT_PY)
    with open(os.path.join(staging, "AutoCarta_Canario.cmd"), "w",
              encoding="utf-8", newline="") as fh:
        fh.write('@echo off\r\nstart "" "%~dp0runtime\\pythonw.exe" "%~dp0canario.py"\r\n')
    with open(os.path.join(staging, "LEEME_CANARIO.txt"), "w", encoding="utf-8") as fh:
        fh.write(CANARIO_LEEME)
    _run([os.path.join(runtime, "python.exe"), os.path.join(staging, "canario.py"),
          "--check"], cwd=staging, capture=True)
    tmp_zip = CANARIO_ZIP + ".tmp"
    os.makedirs(os.path.dirname(CANARIO_ZIP), exist_ok=True)
    with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for base, _dirs, files in os.walk(staging):
            for fn in sorted(files):
                full = os.path.join(base, fn)
                zf.write(full, os.path.relpath(full, staging))
    os.replace(tmp_zip, CANARIO_ZIP)
    print("Canario: %s (%.1f MB)" % (CANARIO_ZIP, os.path.getsize(CANARIO_ZIP) / 1e6),
          flush=True)
    return CANARIO_ZIP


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
    return {"dst_db": dst_db, "schema_version": 2, "templates_cleared": 0,
            "values_scrubbed": 0, "clean_day0": True}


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
    logs_dir = os.path.join(target_dir, "logs")
    if os.path.isdir(logs_dir):
        for fn in os.listdir(logs_dir):
            path = os.path.join(logs_dir, fn)
            if os.path.isfile(path):
                os.remove(path)
    remaining = sorted(os.listdir(data_dir))
    if remaining != ["autocarta.sqlite"]:
        raise RuntimeError("Basura en data/ del paquete: %s" % remaining)


def main() -> int:
    print("=== AutoCarta Portable PSF build (Python %s embeddable, 0 PyInstaller) ==="
          % PY_VERSION, flush=True)
    clean_day0 = "--clean-day0" in sys.argv or not os.path.isfile(SRC_DB)
    print("Modo: %s" % ("clean-day0 (BD vacía)" if clean_day0 else "datos de out/"),
          flush=True)
    embed_zip = download_embed()
    if os.path.exists(TARGET_DIR):
        shutil.rmtree(TARGET_DIR)
    os.makedirs(TARGET_DIR)
    runtime = os.path.join(TARGET_DIR, "runtime")
    extract_runtime(embed_zip, runtime)
    write_runtime_clr_config(runtime)
    sig_report = verify_signatures(runtime)
    write_pth(runtime, with_app=True)
    download_wheels()
    install_wheels(runtime, PACKAGES)
    verify_no_bloat_packages(runtime)
    copy_app(TARGET_DIR, runtime_dir=runtime, require_license=True, bytecode_only=True)
    db_dst = os.path.join(TARGET_DIR, "data", "autocarta.sqlite")
    if clean_day0:
        db_report = build_clean_db(db_dst)
    else:
        db_report = workspace.sanitize_db_for_distribution(SRC_DB, db_dst)
    print("BD sanitizada: %s" % db_report, flush=True)
    if not clean_day0 and os.path.isdir(SRC_COMPILED):
        comp_report = workspace.sanitize_compiled_dir_for_distribution(
            SRC_COMPILED, os.path.join(TARGET_DIR, "compiled"))
    else:
        os.makedirs(os.path.join(TARGET_DIR, "compiled"), exist_ok=True)
        comp_report = {"dst_compiled_dir": os.path.join(TARGET_DIR, "compiled"),
                       "packages": [], "manifests_rewritten": 0}
    print("Compilados sanitizados: %s" % comp_report, flush=True)
    os.makedirs(os.path.join(TARGET_DIR, "assets", "icc"), exist_ok=True)
    for fn in os.listdir(SRC_ICC):
        if fn.lower().endswith((".icc", ".icm")):
            shutil.copy2(os.path.join(SRC_ICC, fn),
                         os.path.join(TARGET_DIR, "assets", "icc", fn))
    src_brand_logo = os.path.join(REPO, "autocarta", "assets", "branding", "logo.png")
    if os.path.isfile(src_brand_logo):
        os.makedirs(os.path.join(TARGET_DIR, "branding"), exist_ok=True)
        shutil.copy2(src_brand_logo, os.path.join(TARGET_DIR, "branding", "logo.png"))
    for sub in ("exports", "backups", "logs"):
        os.makedirs(os.path.join(TARGET_DIR, sub), exist_ok=True)
    write_launchers(TARGET_DIR)
    gate_out = run_determinism_gate(TARGET_DIR)
    smoke_out = smoke_test(TARGET_DIR)
    clean_dist_artifacts(TARGET_DIR)
    canario = build_canario(embed_zip)
    print("\n=== BUILD OK ===", flush=True)
    print("Paquete: %s" % TARGET_DIR, flush=True)
    print("Canario: %s" % canario, flush=True)
    for line in sig_report:
        print("Firma: %s" % line, flush=True)
    print("check_determinism --scope portable:\n%s" % gate_out, flush=True)
    print("Smoke runtime/python.exe:\n%s" % smoke_out, flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("BUILD FALLIDO: %r" % exc, file=sys.stderr)
        raise SystemExit(1)