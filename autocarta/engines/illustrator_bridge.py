"""Puente para archivos Adobe Illustrator .ai (solo lectura + edicion segura).

Invariantes de seguridad (no negociables):
  * NUNCA se mata, termina ni cierra ``Illustrator.exe``. Solo se detiene el
    proceso de PowerShell que lanza el JSX (subprocess.run con timeout).
  * El JSX abre UNICAMENTE ``AI_JOB.source`` y cierra SOLO ese documento con
    ``SaveOptions.DONOTSAVECHANGES``. Los documentos ya abiertos por el usuario
    no se tocan. Las salidas siempre van a rutas NUEVAS (nunca sobre el .ai
    original).
  * Las pruebas no lanzan la GUI: detectan Illustrator.exe con ``tasklist``
    (igual que ``ps_dialogs.ps_pids``) y simulan el proceso externo.
"""

from __future__ import annotations

import glob
import io
import json
import logging
import os
import re
import shutil
import string
import subprocess
import tempfile
import zlib

from autocarta.blueprint.tokens import extract_price_tokens

logger = logging.getLogger(__name__)

JSX_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jsx")
AI_JSX = os.path.join(JSX_DIR, "ai_inspect_and_update.jsx")
_PT_TO_CM = 2.54 / 72.0


def fwd(p: str) -> str:
    """Ruta con barras '/' (ExtendScript/PS la prefieren)."""
    return os.path.abspath(p).replace("\\", "/")


def find_illustrator_exe() -> str | None:
    """Descubre Illustrator.exe sin lanzarlo. Prefiere 2022 / la version mayor.

    Busca (en orden): override de entorno, App Paths del registro, y los
    directorios ``Adobe Illustrator*`` bajo Program Files / Programas de
    cualquier unidad.
    """
    override = os.environ.get("AUTOCARTA_ILLUSTRATOR_EXE")
    if override and os.path.isfile(override):
        return os.path.abspath(override)

    found: list[str] = []
    try:
        import winreg

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in (
                r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Illustrator.exe",
                r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\Illustrator.exe",
            ):
                try:
                    with winreg.OpenKey(hive, sub) as key:
                        raw, _ = winreg.QueryValueEx(key, "")
                    if raw and os.path.isfile(raw.strip('"')):
                        found.append(os.path.abspath(raw.strip('"')))
                except OSError:
                    pass
    except ImportError:  # no Windows
        pass

    roots = [os.environ.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")]
    roots += [r"C:\Program Files", r"C:\Program Files (x86)"]
    for letter in string.ascii_uppercase:
        drive = letter + ":\\"
        if os.path.isdir(drive):
            roots.append(os.path.join(drive, "Programas"))
    for root in roots:
        if not root or not os.path.isdir(root):
            continue
        for pattern in (
            os.path.join(root, "Adobe", "Adobe Illustrator*", "**", "Illustrator.exe"),
            os.path.join(root, "*", "Adobe Illustrator*", "**", "Illustrator.exe"),
            os.path.join(root, "Adobe Illustrator*", "**", "Illustrator.exe"),
        ):
            found.extend(glob.glob(pattern, recursive=True))

    found = [p for p in found if os.path.isfile(p)]
    if not found:
        return None

    def rank(p: str):
        years = [int(y) for y in re.findall(r"\b(?:19|20)\d{2}\b", p)]
        return (max(years) if years else 0, p)

    return sorted(found, key=rank)[-1]


def illustrator_pids() -> list[int]:
    """PIDs de Illustrator.exe. Solo lectura: equivalente a ps_dialogs.ps_pids."""
    tl = subprocess.run(
        ["tasklist"], capture_output=True, text=True,
        encoding="cp850", errors="replace",
    ).stdout
    return [int(line.split()[1]) for line in tl.splitlines()
            if line.lower().startswith("illustrator.exe")]


def _cm(value: float) -> float:
    return round(value * _PT_TO_CM, 3)


def _page_record(index: int, width_pt: float, height_pt: float, text: str) -> dict:
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    snippets = [line.strip() for line in norm.split("\n") if line.strip()]
    return {
        "index": index,
        "page": index + 1,
        "width_pt": round(width_pt, 3),
        "height_pt": round(height_pt, 3),
        "width_cm": _cm(width_pt),
        "height_cm": _cm(height_pt),
        "text": text,
        "text_snippets": snippets[:200],
        "price_tokens": extract_price_tokens(text),
    }


def _pdf_unescape(value: str) -> str:
    simple = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f",
              "(": "(", ")": ")", "\\": "\\"}
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            esc = value[i + 1]
            if esc.isdigit():
                j, octal = i + 1, ""
                while j < len(value) and len(octal) < 3 and value[j].isdigit():
                    octal += value[j]
                    j += 1
                out.append(chr(int(octal, 8) & 0xFF))
                i = j
                continue
            out.append(simple.get(esc, esc))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _inspect_pdf_zlib(data: bytes) -> dict:
    """Fallback sin dependencias: MediaBox + cadenas Tj/TJ en streams PDF."""
    latin = data.decode("latin-1", errors="replace")
    boxes = re.findall(
        r"/MediaBox\s*\[\s*(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s*\]",
        latin,
    )
    page_count = len(re.findall(r"/Type\s*/Page\b", latin)) or len(boxes) or 1

    strings: list[str] = []
    for match in re.finditer(r"stream\r?\n", latin):
        start = match.end()
        end = latin.find("endstream", start)
        if end < 0:
            continue
        chunk = data[start:end]
        try:
            chunk = zlib.decompress(chunk)
        except zlib.error:
            pass
        stream = chunk.decode("latin-1", errors="replace")
        for tj in re.finditer(r"\(((?:\\.|[^\\()])*)\)\s*(?:Tj|')", stream):
            strings.append(_pdf_unescape(tj.group(1)))
        for array in re.finditer(r"\[([^\]]*)\]\s*TJ", stream):
            for tj in re.finditer(r"\(((?:\\.|[^\\()])*)\)", array.group(1)):
                strings.append(_pdf_unescape(tj.group(1)))
    text = "\r".join(strings)

    box_list = boxes[:page_count] or [None] * page_count
    pages, last = [], (0.0, 0.0)
    for index, box in enumerate(box_list):
        if box:
            x0, y0, x1, y1 = (float(part) for part in box)
            last = (abs(x1 - x0), abs(y1 - y0))
        pages.append(_page_record(index, last[0], last[1], text if index == 0 else ""))
    return {"pages": pages}


def inspect_ai_pdf_fallback(ai_path: str) -> dict:
    """Inspeccion pure-Python (sin Illustrator) de un .ai compatible con PDF."""
    with open(ai_path, "rb") as handle:
        raw = handle.read()

    backend = "pypdf"
    try:
        reader = __import__("pypdf").PdfReader(io.BytesIO(raw))
        pages = []
        for index, page in enumerate(reader.pages):
            box = page.mediabox
            try:
                text = page.extract_text() or ""
            except Exception:  # noqa: BLE001 - pagina sin texto extraible
                text = ""
            pages.append(_page_record(index, float(box.width), float(box.height), text))
    except Exception as exc:  # noqa: BLE001 - cualquier fallback
        logger.debug("pypdf no disponible/valido (%s); usando zlib-stream", exc)
        backend = "zlib-scan"
        pages = _inspect_pdf_zlib(raw)["pages"]

    first = pages[0] if pages else _page_record(0, 0.0, 0.0, "")
    return {
        "ok": True,
        "mode": "pdf_fallback",
        "backend": backend,
        "source": ai_path,
        "page_count": len(pages),
        "artboard_count": len(pages),
        "pages": pages,
        "artboards": [
            {
                "index": page["index"],
                "width_pt": page["width_pt"], "height_pt": page["height_pt"],
                "width_cm": page["width_cm"], "height_cm": page["height_cm"],
            }
            for page in pages
        ],
        "width_pt": first["width_pt"], "height_pt": first["height_pt"],
        "width_cm": first["width_cm"], "height_cm": first["height_cm"],
        "text": "\r".join(page["text"] for page in pages),
        "text_snippets": [s for page in pages for s in page["text_snippets"]][:200],
        "price_tokens": [t for page in pages for t in page["price_tokens"]],
        "error": None,
    }


def run_illustrator_jsx(jsx_path: str, payload: dict, timeout_s: int = 120) -> dict:
    """Ejecuta el JSX por COM y devuelve el JSON de resultado. Sin kill/quit."""
    work = tempfile.mkdtemp(prefix="autocarta_ai_")
    payload_path = os.path.join(work, "payload.json")
    result_path = os.path.join(work, "result.json")
    launcher_path = os.path.join(work, "launcher.jsx")
    ps_path = os.path.join(work, "run_ai.ps1")

    data = dict(payload)
    data["result_path"] = fwd(result_path)
    with open(payload_path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    with open(launcher_path, "w", encoding="ascii") as handle:
        handle.write('var AI_JOB_PAYLOAD_PATH = "%s";\n' % fwd(payload_path))
        handle.write('$.evalFile(new File("%s"));\n' % fwd(jsx_path))

    # Sin taskkill / Stop-Process / Quit: el unico documento que se cierra es el
    # que el propio JSX abrio, con DONOTSAVECHANGES.
    ps_script = """param([string]$Launcher, [string]$Result)
$ErrorActionPreference = 'Stop'
try {
    $app = New-Object -ComObject Illustrator.Application
    $app.DoJavaScriptFile($Launcher)
} catch {
    if (-not (Test-Path -LiteralPath $Result)) {
        $obj = @{ ok = $false; error = [string]$_.Exception.Message; stage = 'powershell' }
        $obj | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $Result -Encoding UTF8
    }
}
"""
    with open(ps_path, "w", encoding="ascii") as handle:
        handle.write(ps_script)

    cmd = [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", ps_path, "-Launcher", launcher_path, "-Result", result_path,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        shutil.rmtree(work, ignore_errors=True)
        raise

    result = None
    if os.path.exists(result_path):
        try:
            with open(result_path, encoding="utf-8-sig") as handle:
                result = json.load(handle)
        except (OSError, ValueError) as exc:
            result = {"ok": False, "error": "resultado JSON invalido: %s" % exc}
    if result is None:
        result = {
            "ok": False,
            "error": "el JSX no escribio archivo de resultado",
            "returncode": proc.returncode,
            "stdout": proc.stdout[-2000:],
            "stderr": proc.stderr[-2000:],
        }
    result.setdefault("runner", {
        "status": "ok" if result.get("ok") else "error",
        "returncode": proc.returncode,
        "result_path": fwd(result_path),
    })
    shutil.rmtree(work, ignore_errors=True)
    return result


def inspect_ai_document(ai_path: str, use_illustrator: bool = False) -> dict:
    """Fallback PDF por defecto; con ``use_illustrator`` usa el JSX ``inspect``."""
    if not use_illustrator:
        return inspect_ai_pdf_fallback(ai_path)
    return run_illustrator_jsx(AI_JSX, {"action": "inspect", "source": fwd(ai_path)})


def update_and_export_ai(
    ai_path: str,
    edits: list[dict],
    out_dir: str,
    export_pdf: bool = True,
    export_jpg: bool = True,
    save_editable_ai: bool = True,
) -> dict:
    """Reemplaza texto en vivo y exporta copia .ai + PDF + JPG por artboard."""
    os.makedirs(out_dir, exist_ok=True)
    payload = {
        "action": "update_export",
        "source": fwd(ai_path),
        "out_dir": fwd(out_dir),
        "edits": edits,
        "export_pdf": export_pdf,
        "export_jpg": export_jpg,
        "save_editable_ai": save_editable_ai,
    }
    res = run_illustrator_jsx(AI_JSX, payload)
    # Garantizar JPGs nítidos y distintos por cada artboard desde el PDF vectorial
    # (en Illustrator 2022 ExportOptionsJPEG a veces ignora el recorte por artboard).
    if res.get("ok") and export_jpg:
        pdf_path = (res.get("files") or {}).get("pdf")
        if pdf_path and os.path.isfile(pdf_path):
            try:
                import pymupdf  # type: ignore
                jpg_dir = os.path.join(out_dir, "jpg")
                os.makedirs(jpg_dir, exist_ok=True)
                base = os.path.splitext(os.path.basename(pdf_path))[0].replace("_print", "")
                rendered = []
                with pymupdf.open(pdf_path) as pdf_doc:
                    for i, page in enumerate(pdf_doc, start=1):
                        pix = page.get_pixmap(dpi=150, alpha=False)
                        jp = os.path.join(jpg_dir, f"{base}_artboard_{i}.jpg")
                        pix.save(jp)
                        rendered.append(fwd(jp))
                if rendered:
                    res.setdefault("files", {})["jpg"] = rendered
            except Exception:
                pass
    return res
