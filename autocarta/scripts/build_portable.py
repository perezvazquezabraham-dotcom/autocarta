"""Empaquetador portable de AutoCarta para Windows (PyInstaller --onedir --windowed).

Genera ``F:\\Descargas\\Documentos\\03-Auto-Carta\\AutoCarta_Portable\\``:
  - AutoCarta.exe (ventana nativa tkinter, 0 puertos localhost, 0 instalador, 0 admin)
  - _internal/ (dependencias autocontenidas + ICC + JSX)
  - data/autocarta.sqlite (precargada con MVC Puebla/Teziutlan 2027 + 8 blueprints)
  - assets/icc/ (Coated_FOGRA39.icc y Japan_Web_Coated_Ad.icc)
  - compiled/ (fondos congelados CMYK disponibles para exportacion 0% Photoshop)
  - exports/ y backups/ (carpetas locales de trabajo)
  - LEEME_OFICINA.txt (guia rapida para la PC de la oficina con Photoshop CC 2019)
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
PARENT = os.path.abspath(os.path.join(REPO, ".."))
TARGET_DIR = os.path.join(PARENT, "AutoCarta_Portable")
BUILD_WORK = os.path.join(REPO, "out", "build_pyinstaller")
DIST_DIR = os.path.join(BUILD_WORK, "dist")
WORK_DIR = os.path.join(BUILD_WORK, "work")
SPEC_DIR = os.path.join(BUILD_WORK, "spec")

LEEME_TEXT = """================================================================================
  AUTOCARTA PORTABLE — GUIA RAPIDA PARA LA PC DE LA OFICINA
================================================================================

1. INSTALACION (CERO INSTALADOR, CERO PERMISOS DE ADMINISTRADOR)
   - Copia toda la carpeta "AutoCarta_Portable" a tu Escritorio, Documentos
     o una memoria USB.
   - NO requiere instalar Python, NO requiere permisos de administrador,
     NO escribe en el Registro de Windows y NO abre ningun puerto ni servidor
     de red (100% compatible con politicas de Sistemas).
   - Para abrirla: haz doble clic en "AutoCarta.exe".

2. SEGURIDAD GARANTIZADA
   - Tus archivos maestros (.tif / .psd / .xlsx) SIEMPRE se abren en modo
     SOLO LECTURA. AutoCarta nunca sobrescribe ni borra archivos originales
     ni archivos fuera de esta carpeta portable.
   - Antes de cada importacion de Excel o ajuste masivo guarda un respaldo
     automatico de la base de datos en "AutoCarta_Portable\\backups\\".
   - Si ya tienes Adobe Photoshop abierto trabajando en otra cosa, AutoCarta
     te avisara y NUNCA cerrara tu Photoshop abierto.

3. CONFIGURACION INICIAL EN LA OFICINA (SOLO LA PRIMERA VEZ, 30 SEGUNDOS)
   - Abre "AutoCarta.exe" y pulsa "Configuracion" (arriba a la derecha).
   - AutoCarta busca automaticamente Adobe Photoshop CC 2019 en:
       C:\\Program Files\\Adobe\\Adobe Photoshop CC 2019\\Photoshop.exe
     Si en tu oficina esta en otra carpeta, pulsa "Examinar..." y elige tu
     Photoshop.exe.
   - Perfil ICC por defecto ya viene en: Coated FOGRA39 (ISO 12647-2:2004).
   - Regla de redondeo por defecto: Psicologico MVC (.49 baja / >=.50 sube,
     terminacion en 9 nunca sube: 149.99 -> 149).

4. USO DIARIO (MENOS DE 1 MINUTO POR RONDA DE CAMBIOS)
   - Pestana "Hoja de Precios":
       Edita cualquier precio con doble clic o Enter, usa "Ajuste masivo"
       (+% o +$X) con vista previa antes de aplicar, da de alta productos
       nuevos o desactiva productos sin perder su historial. Si te equivocas,
       pulsa "Historial / Deshacer" (o Ctrl+Z) para revertir en 1 clic.
   - Pestana "Matriz de Sucursales":
       Compara Puebla vs Teziutlan (o U.G. / U.P. / Ingles / Zacatlan en MVP)
       lado a lado y activa/desactiva productos por sucursal.
   - Pestana "Importar Excel":
       Selecciona el .xlsx del chef -> "Analizar cambios" -> revisa que subio,
       bajo, entro o salio -> "Aplicar importacion".
   - Pestana "Revisar Vinculos":
       Si moviste un archivo maestro de carpeta en la oficina, usa
       "Ubicar .tif maestro...". Si editaste orden/color/textos en Photoshop,
       pulsa "Re-escanear plantilla" (conserva tus confirmaciones manuales).
   - Pestana "Exportar + Semaforo":
       * El semaforo te indica en naranja exactamente que cartas cambiaron
         desde tu ultimo exporte.
       * "Exportar Rapido (0% Photoshop)": genera JPGs de revision, JPGs con
         cambios resaltados ($anterior -> $nuevo), PDF CMYK 300 DPI en
         Coated FOGRA39 y TIFF CMYK en segundos sin abrir Photoshop.
       * "Generar .tif Editable (Photoshop)": abre Photoshop en automatico
         (cierra tu Photoshop primero), aplica los precios preservando fuente
         y estilos por caracter y guarda un .tif editable nuevo en exports\\
         listo para entregar a tu jefa.
       * "Copiar resumen de cambios": copia al portapapeles el resumen listo
         para pegar en WhatsApp o correo.

5. DONDE QUEDAN TUS ARCHIVOS
   - Base de datos:  AutoCarta_Portable\\data\\autocarta.sqlite
   - Respaldos:      AutoCarta_Portable\\backups\\
   - Exportaciones:  AutoCarta_Portable\\exports\\
   - Perfiles ICC:   AutoCarta_Portable\\assets\\icc\\
   - Fondos listos:  AutoCarta_Portable\\compiled\\
================================================================================
"""


def sync_compiled_assets() -> int:
    src_compiled = os.path.join(REPO, "out", "phase5", "compiled_all")
    dst_compiled = os.path.join(TARGET_DIR, "compiled")
    os.makedirs(dst_compiled, exist_ok=True)
    count = 0
    if os.path.isdir(src_compiled):
        for name in sorted(os.listdir(src_compiled)):
            sdir = os.path.join(src_compiled, name)
            if os.path.isdir(sdir) and os.path.isfile(os.path.join(sdir, "manifest.json")):
                ddir = os.path.join(dst_compiled, name)
                if os.path.exists(ddir):
                    shutil.rmtree(ddir)
                shutil.copytree(sdir, ddir)
                count += 1
    return count


def main() -> int:
    os.makedirs(BUILD_WORK, exist_ok=True)
    entry = os.path.join(REPO, "autocarta", "desktop_main.py")
    icc_src = os.path.join(REPO, "autocarta", "assets", "icc")
    jsx_src = os.path.join(REPO, "autocarta", "engines", "jsx")

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--windowed",
        "--name", "AutoCarta",
        "--distpath", DIST_DIR,
        "--workpath", WORK_DIR,
        "--specpath", SPEC_DIR,
        "--paths", REPO,
        "--add-data", f"{icc_src};autocarta/assets/icc",
        "--add-data", f"{jsx_src};autocarta/engines/jsx",
        "--hidden-import", "PIL.ImageTk",
        "--hidden-import", "PIL.ImageCms",
        "--hidden-import", "openpyxl",
        "--hidden-import", "pypdf",
        "--hidden-import", "fitz",
        "--hidden-import", "cv2",
        "--hidden-import", "autocarta.blueprint.rescan",
        "--hidden-import", "autocarta.exporter.standalone_exporter",
        "--hidden-import", "autocarta.exporter.photoshop_exporter",
        "--hidden-import", "autocarta.exporter.template_compiler",
        "--hidden-import", "autocarta.exporter.post_validator",
        "--hidden-import", "autocarta.exporter.icc_profiles",
        "--exclude-module", "autocarta.ui",
        "--exclude-module", "http.server",
        entry,
    ]
    print("Running PyInstaller...")
    r = subprocess.run(cmd, cwd=REPO)
    if r.returncode != 0:
        print("PyInstaller failed with code", r.returncode)
        return r.returncode

    built_dir = os.path.join(DIST_DIR, "AutoCarta")
    if os.path.exists(TARGET_DIR):
        shutil.rmtree(TARGET_DIR)
    shutil.copytree(built_dir, TARGET_DIR)

    # Portable user directories
    for sub in ("data", "exports", "backups", "compiled", os.path.join("assets", "icc")):
        os.makedirs(os.path.join(TARGET_DIR, sub), exist_ok=True)

    # Copy ICC profiles to visible portable assets/icc
    for fn in os.listdir(icc_src):
        if fn.lower().endswith((".icc", ".icm")):
            shutil.copy2(os.path.join(icc_src, fn), os.path.join(TARGET_DIR, "assets", "icc", fn))

    # Copy preloaded MVC database
    src_db = os.path.join(REPO, "out", "phase2", "mvc_bound.sqlite")
    if os.path.isfile(src_db):
        shutil.copy2(src_db, os.path.join(TARGET_DIR, "data", "autocarta.sqlite"))

    # Copy compiled backgrounds currently ready
    n_comp = sync_compiled_assets()

    # Write LEEME_OFICINA.txt
    with open(os.path.join(TARGET_DIR, "LEEME_OFICINA.txt"), "w", encoding="utf-8") as f:
        f.write(LEEME_TEXT.strip() + "\n")

    exe_path = os.path.join(TARGET_DIR, "AutoCarta.exe")
    print(f"SUCCESS: {exe_path} (exists={os.path.isfile(exe_path)}, compiled_templates={n_comp})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
