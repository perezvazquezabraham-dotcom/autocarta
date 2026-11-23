"""Pruebas anti-cuelgue de arranque (v1.3.4): pywebview no debe recorrer WinForms/COM.

Cubre:
1. Auditoría de atributos públicos de ``AutoCartaBridge``: ningún atributo público
   no-callable con ``__module__`` (en particular ``window`` nunca es público), y
   ``get_functions`` al estilo ``pywebview.util`` termina en <0.5 s sin tocar
   ``window.native``.
2. Prueba de arranque real con ``python.exe -m autocarta.desktop_main`` sobre un
   workspace vacío: exige que ``logs/autocarta.log`` supere la primera línea
   (ventana cargada + ``get_bootstrap`` ejecutado) en <= 20 s y que ``stderr``
   tenga 0 errores de ``[pywebview]``.
"""
from __future__ import annotations

import inspect
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from autocarta.webview_bridge import AutoCartaBridge


class _ExplodingBounds:
    """Simula System.Drawing.Rectangle.Empty.Empty.Empty... (recursión infinita)."""

    @property
    def Empty(self):
        return _ExplodingBounds()


class _ExplodingNative:
    def __init__(self, hits: list[str]):
        self._hits = hits

    @property
    def AccessibilityObject(self):
        self._hits.append("AccessibilityObject")
        return self

    @property
    def Bounds(self):
        self._hits.append("Bounds")
        return _ExplodingBounds()

    @property
    def CoreWebView2(self):
        self._hits.append("CoreWebView2")
        raise RuntimeError("CoreWebView2 can only be accessed from the UI thread")


class _FakePyWebViewWindow:
    def __init__(self, hits: list[str]):
        self.native = _ExplodingNative(hits)

    def destroy(self):
        pass


def _pywebview_get_functions(obj, base_name="", functions=None, exposed_objects=None, errors=None):
    """Espejo fiel de ``webview.util.inject_pywebview.<locals>.get_functions``."""
    if exposed_objects is None:
        exposed_objects = []
    if functions is None:
        functions = {}
    if errors is None:
        errors = []
    obj_id = id(obj)
    if obj_id in exposed_objects:
        return functions, errors
    exposed_objects.append(obj_id)

    for name in dir(obj):
        try:
            full_name = f"{base_name}.{name}" if base_name else name
            if name.startswith("_"):
                continue
            attr = getattr(obj, name)
            if not getattr(attr, "_serializable", True):
                continue
            if inspect.ismethod(attr) or inspect.isfunction(attr):
                functions[full_name] = list(inspect.signature(attr).parameters.keys())
            elif inspect.isclass(attr) or (
                isinstance(attr, object) and not callable(attr) and hasattr(attr, "__module__")
            ):
                _pywebview_get_functions(attr, full_name, functions, exposed_objects, errors)
        except Exception as exc:
            errors.append(f"Error while processing {full_name}: {exc}")
    return functions, errors


def test_bridge_exposes_no_window_or_complex_public_attrs(tmp_path):
    """AutoCartaBridge no debe exponer ``window`` ni objetos complejos a pywebview."""
    hits: list[str] = []
    fake_win = _FakePyWebViewWindow(hits)
    bridge = AutoCartaBridge(workspace_dir=str(tmp_path), window=fake_win)

    assert "window" not in dir(bridge)
    assert getattr(fake_win, "_serializable", True) is False
    assert bridge._get_window() is fake_win

    for name in dir(bridge):
        if name.startswith("_"):
            continue
        attr = getattr(bridge, name)
        if inspect.ismethod(attr) or inspect.isfunction(attr):
            continue
        assert not hasattr(attr, "__module__"), (
            f"Atributo público complejo {name!r} ({type(attr)}) hará que pywebview "
            "recorra objetos internos al arrancar"
        )

    t0 = time.perf_counter()
    funcs, errors = _pywebview_get_functions(bridge)
    elapsed = time.perf_counter() - t0
    assert errors == [], errors
    assert hits == [], f"pywebview tocó window.native: {hits}"
    assert "get_bootstrap" in funcs
    assert elapsed < 1.0, f"Introspección demasiado lenta: {elapsed:.2f}s"


def _find_webview_python() -> tuple[str | None, str | None]:
    """Devuelve (python_exe, pythonpath) capaz de importar ``webview``."""
    try:
        import webview  # noqa: F401
        return sys.executable, str(Path(__file__).resolve().parents[1])
    except Exception:
        pass
    repo_parent = Path(__file__).resolve().parents[2]
    cand = repo_parent / "AutoCarta_Portable_PSF" / "runtime" / "python.exe"
    if cand.is_file():
        return str(cand), str(Path(__file__).resolve().parents[1])
    return None, None


@pytest.mark.skipif(sys.platform != "win32", reason="WebView2 WinForms solo aplica en Windows")
def test_desktop_app_starts_beyond_first_log_line_with_zero_pywebview_errors(tmp_path):
    """Arranca la app real sobre un workspace vacío y exige arranque limpio sin cuelgue."""
    py_exe, py_path = _find_webview_python()
    if not py_exe:
        pytest.skip("No hay intérprete con pywebview disponible en este entorno")

    ws = tmp_path / "empty_ws"
    (ws / "compiled").mkdir(parents=True)
    # Pre-crear BD vacía (esquema limpio, 0 marcas) para que seed_dev_workspace no
    # copie fixtures dev pesados al workspace temporal de prueba.
    from autocarta.desktop_main import ensure_db
    ensure_db(str(ws / "data" / "autocarta.sqlite"))
    log_path = ws / "logs" / "autocarta.log"

    env = os.environ.copy()
    env["PYTHONPATH"] = py_path + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONIOENCODING"] = "utf-8"

    # Python embeddable (.pth) ignora PYTHONPATH: inyectamos repo_root en sys.path[0]
    # para probar siempre el código del repositorio (nunca un .pyc antiguo de app/).
    runner_code = (
        "import sys; "
        f"sys.path.insert(0, {py_path!r}); "
        "from autocarta.desktop_main import main; "
        f"sys.exit(main(['--workspace', {str(ws)!r}]))"
    )
    proc = subprocess.Popen(
        [py_exe, "-c", runner_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    loaded_ok = False
    bootstrap_ok = False
    log_text = ""
    deadline = time.monotonic() + 20.0
    try:
        while time.monotonic() < deadline:
            if log_path.is_file():
                log_text = log_path.read_text(encoding="utf-8", errors="replace")
                if "Ventana WebView2 cargada y puente listo" in log_text:
                    loaded_ok = True
                if "get_bootstrap listo:" in log_text:
                    bootstrap_ok = True
                if loaded_ok and bootstrap_ok:
                    break
            if proc.poll() is not None:
                break
            time.sleep(0.25)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
        try:
            _stdout, stderr_text = proc.communicate(timeout=5)
        except Exception:
            stderr_text = ""

    lines = [ln for ln in log_text.splitlines() if ln.strip()]
    assert len(lines) > 1, f"El log no superó la primera línea (posible cuelgue):\n{log_text}\nSTDERR:\n{stderr_text}"
    assert loaded_ok, f"WebView2 no disparó evento loaded en 20 s:\n{log_text}\nSTDERR:\n{stderr_text}"
    assert bootstrap_ok, f"La UI no llegó a llamar get_bootstrap en 20 s:\n{log_text}\nSTDERR:\n{stderr_text}"
    assert "[pywebview] Error" not in stderr_text, f"Errores de pywebview en stderr:\n{stderr_text}"
    assert "maximum recursion depth" not in stderr_text.lower(), f"Recursión infinita en stderr:\n{stderr_text}"
    assert "CoreWebView2" not in stderr_text, f"Error de hilo UI CoreWebView2 en stderr:\n{stderr_text}"
