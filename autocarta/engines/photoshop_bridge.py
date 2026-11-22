"""Puente Photoshop (Hito 0.2, Prueba A): runner directo ``Photoshop.exe <script.jsx>``.

Metodo verificado en este equipo (Photoshop 2024 portable, v25.0.0):
  * NO se usa COM: el ProgID/typelib de la instalacion portable esta roto.
  * Python genera ``out/poc/ps/job_data.jsx`` (``var JOB = <json>;``) y un
    ``launcher.jsx`` que hace ``$.evalFile`` de job_data + surgical_replace.jsx
    (el JSX incluye try/catch global, escribe ``ps_result.json`` como centinela
    y sale con el evento Action Manager ``quit``).
  * Un hilo daemon llama a ``dismiss_safe_dialogs()`` cada 0.5 s para cerrar
    modales seguros ("No se pueden localizar los recursos enlazados", fuentes).
  * Timeout duro: si no aparece el centinela, o PS no sale, se mata el proceso.

Seguridad: el original JAMAS se guarda (el JSX cierra con DONOTSAVECHANGES).
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time

from autocarta.engines.ps_dialogs import dismiss_safe_dialogs, ps_pids
from autocarta.inspector.fonts_check import _norm, _strip_subset, scan_installed_fonts

logger = logging.getLogger(__name__)

_STYLE_KEYWORDS = {
    "regular", "book", "roman", "normal", "plain",
    "bold", "italic", "oblique", "it",
    "medium", "light", "extralight", "ultralight", "thin",
    "semibold", "demibold", "demi", "extrabold", "ultrabold",
    "heavy", "black", "bolditalic", "mediumitalic", "lightitalic",
    "condensed", "semicondensed", "extended", "semiextended",
}

PS_EXE = os.environ.get(
    "AUTOCARTA_PHOTOSHOP_EXE",
    r"F:\Descargas\Shit\OneDrive_2024-05-07\Adobe Photoshop 2024\Photoshop.exe")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
JSX_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jsx")
SURGICAL_JSX = os.path.join(JSX_DIR, "surgical_replace.jsx")


def fwd(p: str) -> str:
    return os.path.abspath(p).replace("\\", "/")


def _parse_style_tokens(style_str: str) -> tuple[str, bool, str]:
    """Normaliza una cadena de estilo/peso a (weight, italic, width)."""
    s = _norm(style_str or "")
    italic = (
        "italic" in s
        or "oblique" in s
        or s == "it"
        or (s.endswith("it") and not s.endswith("light"))
        or any(code in s for code in ("46", "56", "66", "76", "86", "96"))
    )

    weight = "regular"
    if any(tok in s for tok in ("ultralight", "extralight", "25", "26")):
        weight = "extralight"
    elif any(tok in s for tok in ("thin", "15", "16")):
        weight = "thin"
    elif any(tok in s for tok in ("light", "45", "46")):
        weight = "light"
    elif any(tok in s for tok in ("semibold", "demibold", "demi")):
        weight = "semibold"
    elif any(tok in s for tok in ("extrabold", "ultrabold")):
        weight = "extrabold"
    elif any(tok in s for tok in ("heavy", "85", "86")):
        weight = "heavy"
    elif any(tok in s for tok in ("black", "95", "96")):
        weight = "black"
    elif any(tok in s for tok in ("medium", "65", "66")):
        weight = "medium"
    elif any(tok in s for tok in ("bold", "75", "76")):
        weight = "bold"
    elif (
        any(tok in s for tok in ("regular", "book", "roman", "normal", "plain", "55", "56"))
        or s in ("", "italic", "oblique", "it")
    ):
        weight = "regular"

    width = ""
    if "semicondensed" in s:
        width = "semicondensed"
    elif "condensed" in s:
        width = "condensed"
    elif "semiextended" in s:
        width = "semiextended"
    elif "extended" in s:
        width = "extended"

    return weight, italic, width


def _extract_family_and_style(rec: dict) -> tuple[str | None, str | None]:
    """Extrae (family, style) limpios de un registro de fuente instalada."""
    ps = rec.get("postscript") or ""
    family = rec.get("typo_family") or rec.get("family")
    style = rec.get("style")
    if style is None:
        full = rec.get("full") or ""
        if full and family and full.lower().startswith(family.lower()):
            cand = full[len(family):].strip(" -")
            if cand:
                style = cand
        if style is None and "-" in ps:
            style = ps.split("-", 1)[1]
    return family, style


def _split_requested_font(clean_name: str) -> tuple[str, str]:
    """Separa un nombre de fuente solicitado en (familia, estilo)."""
    if "-" in clean_name:
        fam, sty = clean_name.rsplit("-", 1)
        return fam, sty
    if " " in clean_name:
        fam, sty = clean_name.rsplit(" ", 1)
        if _norm(sty) in _STYLE_KEYWORDS:
            return fam, sty
    return clean_name, ""


def build_font_map(font_names: list[str], installed_fonts: dict | None = None) -> dict[str, dict]:
    """Mapea nombres de fuente de diseno al nombre PostScript real instalado.

    Ignora ``AdobeInvisFont`` y entradas vacias. Si no existe equivalente
    instalado, omite la fuente y registra una advertencia.
    """
    if installed_fonts is None:
        installed_fonts = scan_installed_fonts()

    fonts = [f for f in (installed_fonts.get("fonts") or []) if f.get("postscript")]
    by_exact_ps = {}
    by_norm_ps = {}
    for rec in fonts:
        ps = rec["postscript"]
        by_exact_ps.setdefault(ps, rec)
        by_norm_ps.setdefault(_norm(_strip_subset(ps)), rec)

    font_map: dict[str, dict] = {}
    seen: set[str] = set()
    for raw_name in font_names:
        if not raw_name or not isinstance(raw_name, str) or raw_name in seen:
            continue
        seen.add(raw_name)
        clean = _strip_subset(raw_name).strip()
        if not clean or clean == "AdobeInvisFont":
            continue

        # 1. Match exacto por PostScript
        if clean in by_exact_ps:
            rec = by_exact_ps[clean]
            family, style = _extract_family_and_style(rec)
            font_map[raw_name] = {
                "postscript": rec["postscript"],
                "family": family,
                "style": style,
                "via": "exact",
            }
            continue

        # 2. Match PostScript normalizado (case-insensitive / sin guiones)
        clean_norm = _norm(clean)
        if clean_norm in by_norm_ps:
            rec = by_norm_ps[clean_norm]
            family, style = _extract_family_and_style(rec)
            font_map[raw_name] = {
                "postscript": rec["postscript"],
                "family": family,
                "style": style,
                "via": "postscript-normalized",
            }
            continue

        # 3. Match determinista por familia + peso/estilo normalizado
        req_fam, req_sty = _split_requested_font(clean)
        req_fam_norm = _norm(req_fam)
        req_sig = _parse_style_tokens(req_sty)

        candidates = []
        for rec in fonts:
            ps = rec["postscript"]
            typo_fam_norm = _norm(rec.get("typo_family") or "")
            fam_norm = _norm(rec.get("family") or "")
            ps_prefix = ps.split("-", 1)[0] if "-" in ps else ps
            ps_prefix_norm = _norm(ps_prefix)

            if req_fam_norm not in {n for n in (typo_fam_norm, fam_norm, ps_prefix_norm) if n}:
                continue

            _, cand_style = _extract_family_and_style(rec)
            cand_sig = _parse_style_tokens(cand_style or (ps.split("-", 1)[1] if "-" in ps else ""))
            if cand_sig != req_sig:
                continue

            score = (
                0 if typo_fam_norm == req_fam_norm else 1,
                0 if ps_prefix_norm == req_fam_norm else 1,
                ps,
            )
            candidates.append((score, rec))

        if candidates:
            candidates.sort(key=lambda item: item[0])
            best = candidates[0][1]
            family, style = _extract_family_and_style(best)
            font_map[raw_name] = {
                "postscript": best["postscript"],
                "family": family,
                "style": style,
                "via": "family+weight",
            }
        else:
            logger.warning("No se encontro fuente instalada equivalente para %r", raw_name)

    return font_map


def collect_job_fonts(job: dict) -> list[str]:
    """Extrae nombres unicos de fuentes de style_runs y font_set en job."""
    seen: set[str] = set()
    names: list[str] = []
    for layer in job.get("layers") or []:
        for sr in layer.get("style_runs") or []:
            fn = sr.get("font_name")
            if fn and fn != "AdobeInvisFont" and fn not in seen:
                seen.add(fn)
                names.append(fn)
        for fs in layer.get("font_set") or []:
            fn = fs.get("Name") if isinstance(fs, dict) else None
            if fn and fn != "AdobeInvisFont" and fn not in seen:
                seen.add(fn)
                names.append(fn)
    return names


def build_ps_job(job_path: str, out_dir: str, installed_fonts: dict | None = None) -> dict:
    """Carga job.json, normaliza rutas (barras /) e inyecta ``font_map``."""
    with open(job_path, encoding="utf-8") as f:
        job = json.load(f)
    job["source"] = fwd(job["source"])
    job["out_dir"] = fwd(out_dir)
    explicit_map = dict(job.get("font_map") or {})
    auto_map = build_font_map(collect_job_fonts(job), installed_fonts=installed_fonts)
    auto_map.update(explicit_map)
    job["font_map"] = auto_map
    return job


def write_job_data(job: dict, path: str) -> None:
    """``var JOB = <json>;`` (ensure_ascii => seguro frente a codificaciones)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="ascii") as f:
        f.write("var JOB = %s;\n" % json.dumps(job, ensure_ascii=True))


def write_launcher(ps_dir: str, job_data: str, script: str = SURGICAL_JSX) -> str:
    launcher = os.path.join(ps_dir, "launcher.jsx")
    with open(launcher, "w", encoding="ascii") as f:
        f.write('$.evalFile(new File("%s"));\n' % fwd(job_data))
        f.write('$.evalFile(new File("%s"));\n' % fwd(script))
    return launcher


def _kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                   capture_output=True, check=False,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _read_json_when_ready(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def run_photoshop_job(job: dict, out_dir: str, timeout_s: float = 900.0,
                      exit_grace_s: float = 90.0, exe: str = PS_EXE,
                      script_path: str | None = None,
                      sentinel_path: str | None = None) -> dict:
    """Ejecuta el JSX en Photoshop y devuelve el centinela JSON (+ metricas).

    ``script_path``/``sentinel_path`` (Fase 3, aditivos): permiten lanzar otro
    script (p. ej. ``batch_update.jsx`` con ``ps_batch_result.json``). Sin ellos
    el comportamiento de Fase 0 (surgical_replace.jsx + ps/ps_result.json) es
    identico.
    """
    ps_dir = os.path.join(out_dir, "ps")
    os.makedirs(ps_dir, exist_ok=True)
    os.makedirs(os.path.join(out_dir, "compiled"), exist_ok=True)
    sentinel = sentinel_path or os.path.join(ps_dir, "ps_result.json")
    if os.path.exists(sentinel):
        os.remove(sentinel)
    job_data = os.path.join(ps_dir, "job_data.jsx")
    write_job_data(job, job_data)
    launcher = write_launcher(ps_dir, job_data, script=script_path or SURGICAL_JSX)

    pre_existing = ps_pids()
    if pre_existing:
        raise RuntimeError("Ya hay un Photoshop.exe en ejecucion (pids %s)" % pre_existing)

    stop = threading.Event()
    dismissed: list = []

    def watchdog():
        while not stop.is_set():
            try:
                dismissed.extend(dismiss_safe_dialogs())
            except Exception:  # noqa: BLE001 - el watchdog nunca debe morir
                pass
            stop.wait(0.5)

    t0 = time.perf_counter()
    proc = subprocess.Popen([exe, launcher],
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    th = threading.Thread(target=watchdog, daemon=True)
    th.start()

    status = "ok"
    result = None
    try:
        while True:
            elapsed = time.perf_counter() - t0
            result = _read_json_when_ready(sentinel) if os.path.exists(sentinel) else None
            if result is not None:
                break
            if elapsed > timeout_s:
                status = "timeout"
                break
            if proc.poll() is not None and not os.path.exists(sentinel):
                status = "exited_without_result"
                break
            time.sleep(0.25)
        t_result = time.perf_counter() - t0
        # salida limpia (el JSX ejecuta quit); si no, forzar
        exit_deadline = time.perf_counter() + exit_grace_s
        while proc.poll() is None and time.perf_counter() < exit_deadline:
            time.sleep(0.25)
        clean_exit = proc.poll() is not None
        if not clean_exit:
            _kill_tree(proc.pid)
    finally:
        stop.set()
        th.join(timeout=2)
        if proc.poll() is None:
            _kill_tree(proc.pid)
        # cualquier Photoshop huerfano lanzado por nosotros
        for pid in ps_pids():
            _kill_tree(pid)

    out = dict(result or {})
    out["runner"] = {
        "status": status,
        "wall_to_result_s": round(t_result, 3),
        "wall_total_s": round(time.perf_counter() - t0, 3),
        "clean_exit": clean_exit,
        "dialogs_dismissed": dismissed,
        "remaining_photoshop_pids": ps_pids(),
        "exe": exe,
    }
    return out


def main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "out", "poc"))
    ap.add_argument("--timeout", type=float, default=900.0)
    args = ap.parse_args(argv)
    job = build_ps_job(os.path.join(args.out_dir, "job.json"), args.out_dir)
    res = run_photoshop_job(job, args.out_dir, timeout_s=args.timeout)
    wrapper = os.path.join(args.out_dir, "ps", "ps_run_summary.json")
    with open(wrapper, "w", encoding="utf-8") as f:
        json.dump(res.get("runner", {}), f, indent=1)
    print(json.dumps({"ok": res.get("ok"), "error": res.get("error"),
                      "stages": res.get("stages"), "runner": res.get("runner")}, indent=1))
    return 0 if res.get("ok") and res["runner"]["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
