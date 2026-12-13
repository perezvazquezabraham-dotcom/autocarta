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

import glob
import json
import logging
import os
import subprocess
import threading
import time
import uuid

from autocarta.engines.ps_dialogs import (
    dismiss_safe_dialogs,
    inspect_visible_dialogs,
    ps_pids,
)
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

def _discover_photoshop_exe(workspace_dir: str | None = None) -> str:
    """Localiza Photoshop sin rutas hardcodeadas (env > config.json > registro > Program Files)."""
    env_exe = os.environ.get("AUTOCARTA_PHOTOSHOP_EXE")
    if env_exe and os.path.isfile(env_exe):
        return env_exe
    if workspace_dir:
        cfg_path = os.path.join(os.path.abspath(str(workspace_dir)), "config.json")
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, encoding="utf-8") as fh:
                    cfg = json.load(fh)
                cand = str((cfg or {}).get("photoshop_exe") or "").strip().strip('"')
                if cand and os.path.isfile(cand):
                    return cand
            except Exception:
                pass
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SOFTWARE\Adobe\Photoshop") as root:
                i = 0
                while True:
                    try:
                        sub = winreg.EnumKey(root, i)
                    except OSError:
                        break
                    i += 1
                    try:
                        with winreg.OpenKey(root, sub) as key:
                            for name in ("ApplicationPath", "PhotoshopPath", "Path"):
                                try:
                                    value, _ = winreg.QueryValueEx(key, name)
                                except OSError:
                                    continue
                                if value:
                                    candidate = os.path.join(
                                        str(value).rstrip("\\/"), "Photoshop.exe")
                                    if os.path.isfile(candidate):
                                        return candidate
                    except OSError:
                        continue
        except Exception:  # noqa: BLE001 - registro ausente o sin permisos
            pass
        for base in (os.environ.get("ProgramFiles"),
                     os.environ.get("ProgramFiles(x86)")):
            if not base:
                continue
            pattern = os.path.join(base, "Adobe", "Adobe Photoshop *", "Photoshop.exe")
            matches = sorted(glob.glob(pattern))
            if matches:
                return matches[-1]
    return ""


PS_EXE = _discover_photoshop_exe()
_INITIAL_PS_EXE = PS_EXE


def set_configured_photoshop_exe(exe_path: str | None) -> str:
    """Actualiza ``PS_EXE`` en caliente cuando el usuario elige Photoshop.exe."""
    global PS_EXE
    cand = str(exe_path or "").strip().strip('"')
    if cand and os.path.isfile(cand):
        PS_EXE = os.path.abspath(cand)
    else:
        PS_EXE = _discover_photoshop_exe()
    return PS_EXE

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
JSX_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jsx")
SURGICAL_JSX = os.path.join(JSX_DIR, "surgical_replace.jsx")
BATCH_JSX = os.path.join(JSX_DIR, "batch_update.jsx")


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
    """``var JOB = <json>;`` (UTF-8 + ``\\uXXXX`` seguro para ExtendScript)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("var JOB = %s;\n" % json.dumps(job, ensure_ascii=True))


def write_launcher(ps_dir: str, job_data: str, script: str = SURGICAL_JSX) -> str:
    launcher = os.path.join(ps_dir, "launcher.jsx")
    with open(launcher, "w", encoding="utf-8") as f:
        f.write("$.evalFile(new File(%s));\n" % json.dumps(fwd(job_data), ensure_ascii=True))
        f.write("$.evalFile(new File(%s));\n" % json.dumps(fwd(script), ensure_ascii=True))
    return launcher


def is_photoshop_running() -> bool:
    """True si hay algun ``Photoshop.exe`` abierto (el del usuario o uno previo)."""
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Photoshop.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, encoding="latin-1", errors="replace",
            timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return "photoshop.exe" in (out.stdout or "").lower()
    except Exception:  # noqa: BLE001 - deteccion best-effort: sin Photoshop -> False
        return False


def _kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                   capture_output=True, check=False,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


_STALE_JOB_ID_LOGGED: set = set()


def _read_json_when_ready(path: str, expected_job_id: str | None = None):
    """Lee el centinela si esta completo; None si aun no sirve.

    Con ``expected_job_id`` se rechaza un centinela de otro job (un JSX
    tardio del trabajo anterior que escribio tras expirar su timeout):
    devuelve None para seguir esperando el centinela propio. Un centinela
    sin campo ``job_id`` se acepta (compatibilidad con mocks/JSX viejos).
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if expected_job_id and isinstance(data, dict):
        found = data.get("job_id")
        if found is not None and str(found) != str(expected_job_id):
            key = (str(path), str(expected_job_id), str(found))
            if key not in _STALE_JOB_ID_LOGGED:
                _STALE_JOB_ID_LOGGED.add(key)
                logger.warning(
                    "stale_job_id_ignored path=%s expected_job_id=%s found_job_id=%s",
                    path, expected_job_id, found)
            return None
    return data


def run_photoshop_job(job: dict, out_dir: str, timeout_s: float = 900.0,
                      exit_grace_s: float = 90.0, exe: str = PS_EXE,
                      script_path: str | None = None,
                      sentinel_path: str | None = None,
                      ps_exe: str | None = None,
                      keep_open: bool | None = None) -> dict:
    """Ejecuta el JSX en Photoshop y devuelve el centinela JSON (+ metricas).

    ``script_path``/``sentinel_path`` (Fase 3, aditivos): permiten lanzar otro
    script (p. ej. ``batch_update.jsx`` con ``ps_batch_result.json``). Sin ellos
    el comportamiento de Fase 0 (surgical_replace.jsx + ps/ps_result.json) es
    identico. ``ps_exe`` permite pasar el ejecutable explictamente sin
    monkeypatches globales.

    ``keep_open`` (Pilar 2, v1.17.0): si es True el JSX deja Photoshop abierto y
    este runner NO espera a que el proceso salga ni lo mata jamas; el centinela
    ya confirma que el documento se cerro. None = autodetectar si Photoshop ya
    estaba abierto (solo para ``batch_update.jsx``).

    Seguridad (H4): solo se cierran los PIDs creados por esta llamada; un
    Photoshop del usuario que ya estuviera abierto NUNCA se toca.
    """
    if ps_exe:
        exe = ps_exe
    elif (not exe or exe == _INITIAL_PS_EXE) and PS_EXE and os.path.isfile(PS_EXE):
        exe = PS_EXE
    elif not exe:
        exe = _discover_photoshop_exe()
    # Solo el lote batch_update.jsx puede dejar Photoshop abierto; el JSX
    # quirurgico de Fase 0 siempre sale con quit (comportamiento intacto).
    is_batch = bool(script_path) and os.path.basename(
        str(script_path)).lower() == "batch_update.jsx"
    if keep_open is None:
        keep_open = is_photoshop_running() if is_batch else False
    keep_open = bool(keep_open)
    job["keep_open"] = keep_open
    # Identidad unica del trabajo: el JSX la devuelve en el centinela y el
    # polling rechaza centinelas tardios de trabajos anteriores.
    job_id = str(job.get("job_id") or uuid.uuid4())
    job["job_id"] = job_id
    ps_dir = os.path.join(out_dir, "ps")
    os.makedirs(ps_dir, exist_ok=True)
    os.makedirs(os.path.join(out_dir, "compiled"), exist_ok=True)
    sentinel = sentinel_path or os.path.join(ps_dir, "ps_result.json")
    if os.path.exists(sentinel):
        os.remove(sentinel)
    job_data = os.path.join(ps_dir, "job_data.jsx")
    write_job_data(job, job_data)
    if is_batch:
        # Copia legible del job (incluye keep_open) antes de invocar Photoshop.
        with open(os.path.join(ps_dir, "ps_batch_job.json"), "w",
                  encoding="utf-8") as f:
            json.dump(job, f, ensure_ascii=True)
    launcher = write_launcher(ps_dir, job_data, script=script_path or SURGICAL_JSX)

    pre_existing = set(ps_pids())
    if pre_existing:
        logger.warning("Photoshop ya abierto (pids %s): no se tocara; solo se cerrara "
                       "el proceso lanzado por AutoCarta", sorted(pre_existing))

    stop = threading.Event()
    dismissed: list = []
    status = "error"
    stale_noted = False
    timeout_detail = None
    result = None
    t_result = 0.0
    clean_exit = False
    proc = None
    th = None

    def watchdog():
        while not stop.is_set():
            try:
                dismissed.extend(dismiss_safe_dialogs())
            except Exception:  # noqa: BLE001 - el watchdog nunca debe morir
                pass
            # 1 s: cada vuelta lanza `tasklist` (ps_dialogs) y competir con
            # Photoshop durante el guardado de 1 GB cuesta mas que esperar.
            stop.wait(1.0)

    try:
        t0 = time.perf_counter()
        try:
            proc = subprocess.Popen([exe, launcher],
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            if not exe or not os.path.isfile(exe):
                raise FileNotFoundError(
                    "Photoshop.exe no encontrado (%r). Configura la ruta de Photoshop en Ajustes."
                    % (exe,)
                ) from exc
            raise
        th = threading.Thread(target=watchdog, daemon=True)
        th.start()

        status = "ok"
        last_pre_check = 0.0
        while True:
            elapsed = time.perf_counter() - t0
            result = _read_json_when_ready(sentinel, job_id) if os.path.exists(sentinel) else None
            if result is not None:
                break
            if not stale_noted and os.path.exists(sentinel):
                peek = _read_json_when_ready(sentinel)
                if isinstance(peek, dict) and peek.get("job_id") is not None \
                        and str(peek.get("job_id")) != job_id:
                    stale_noted = True
            if elapsed > timeout_s:
                status = "timeout"
                break
            if proc.poll() is not None:
                # Relectura final: el centinela pudo aparecer tras la lectura previa.
                result = _read_json_when_ready(sentinel, job_id) if os.path.exists(sentinel) else None
                if result is not None:
                    break
                # En Windows Photoshop es single-instance: cuando ya habia una
                # instancia abierta (pre_existing), el proceso stub entrega el
                # .jsx a esa instancia viva y sale al instante (con codigo 0 o
                # distinto de 0 segun la version de Photoshop). Mientras siga
                # viva alguna instancia preexistente seguimos esperando el
                # centinela en lugar de abortar prematuramente.
                if pre_existing:
                    now_t = time.perf_counter()
                    if now_t - last_pre_check >= 1.0:
                        last_pre_check = now_t
                        pre_alive = bool(pre_existing & set(ps_pids()))
                    else:
                        pre_alive = True
                    if pre_alive:
                        time.sleep(0.15)
                        continue
                status = "exited_without_result"
                break
            time.sleep(0.15)
        t_result = time.perf_counter() - t0
        if status == "timeout":
            # Diagnostico ANTES de matar Photoshop: dialogos y ultimo paso del log.
            try:
                dialogs_at_timeout = inspect_visible_dialogs() if ps_pids() else []
            except Exception:  # noqa: BLE001 - diagnostico best-effort
                dialogs_at_timeout = []
            log_tail = []
            try:
                log_path = os.path.join(out_dir, "ps_batch_log.txt")
                if os.path.exists(log_path):
                    with open(log_path, encoding="utf-8", errors="replace") as f:
                        log_tail = [l.rstrip() for l in f if l.strip()][-5:]
            except OSError:
                log_tail = []
            parts = ["Photoshop excedió el tiempo límite (%.0fs)" % timeout_s]
            if log_tail:
                parts.append("último paso del log: " + log_tail[-1])
            dialog_texts = [t for d in dialogs_at_timeout
                            for t in (d.get("texts") or []) if t]
            if dialog_texts:
                parts.append("diálogos visibles: " + " | ".join(dialog_texts))
            timeout_detail = ". ".join(parts)
        # Salida limpia (el JSX ejecuta quit); si no, forzar solo el PID propio.
        # Con keep_open el JSX NO sale de Photoshop: el centinela ya confirma que
        # termino, asi que no se espera al proceso y jamas se mata (puede ser el
        # Photoshop que el usuario ya tenia abierto).
        if not keep_open:
            exit_deadline = time.perf_counter() + exit_grace_s
            while proc.poll() is None and time.perf_counter() < exit_deadline:
                time.sleep(0.1)
            clean_exit = proc.poll() is not None
            if not clean_exit:
                _kill_tree(proc.pid)
            elif status == "ok" and is_batch and pre_existing and exit_grace_s > 0:
                # Si reutilizamos una instancia previa (stub salio con 0) y el
                # ultimo archivo del lote pidio keep_open=False, damos unos
                # segundos a que el quit del JSX cierre limpiamente, SIN matar
                # nunca un PID preexistente (H4).
                pre_deadline = time.perf_counter() + min(exit_grace_s, 15.0)
                while (pre_existing & set(ps_pids())) and time.perf_counter() < pre_deadline:
                    time.sleep(0.25)
        else:
            clean_exit = proc.poll() is not None
    finally:
        stop.set()
        if th is not None:
            th.join(timeout=2)
        if proc is not None and proc.poll() is None and not keep_open:
            _kill_tree(proc.pid)
        # El centinela siempre existe, incluso si el JSX fallo o hubo excepcion.
        # Si solo quedo un centinela tardio (job_id ajeno) o ilegible, se
        # reemplaza por el sintetico de ESTE job (nunca se acepta el ajeno).
        # Con keep_open+timeout Photoshop NO se mata: el sintetico marca
        # timed_out para que nadie confunda este resultado con uno tardio.
        if result is None:
            synth = {"ok": False, "status": status, "job_id": job_id,
                     "error": "job sin centinela (%s)" % status}
            if status == "timeout":
                synth["timed_out"] = True
            with open(sentinel, "w", encoding="utf-8") as f:
                json.dump(synth, f, ensure_ascii=True)

    out = dict(result or {})
    out.setdefault("job_id", job_id)
    out["runner"] = {
        "status": status,
        "job_id": job_id,
        "stale_job_id_ignored": stale_noted,
        "wall_to_result_s": round(t_result, 3),
        "wall_total_s": round(time.perf_counter() - t0, 3),
        "clean_exit": clean_exit,
        "keep_open": keep_open,
        "dialogs_dismissed": dismissed,
        "remaining_photoshop_pids": ps_pids(),
        "exe": exe,
        "timeout_detail": timeout_detail,
    }
    if status == "timeout" and not out.get("error"):
        out["error"] = timeout_detail
    return out


def run_batch_job(job: dict, out_dir: str, timeout_s: float = 900.0,
                  keep_open: bool | None = None, **kwargs) -> dict:
    """Ejecuta ``batch_update.jsx`` (centinela ``ps_batch_result.json``).

    Guarda ``"keep_open"`` en ``ps_batch_job.json`` antes de invocar Photoshop.
    Si ``keep_open`` es None se autodetecta si Photoshop ya estaba abierto; en
    ese caso el JSX no ejecuta ``quit`` y el runner no espera ni mata el proceso.
    """
    if keep_open is None:
        keep_open = is_photoshop_running()
    keep_open = bool(keep_open)
    job["keep_open"] = keep_open
    return run_photoshop_job(
        job, out_dir, timeout_s=timeout_s, keep_open=keep_open,
        script_path=BATCH_JSX,
        sentinel_path=os.path.join(out_dir, "ps_batch_result.json"), **kwargs)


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
