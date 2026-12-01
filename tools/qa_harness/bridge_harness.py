"""Arnés visual dev-only: conecta la UI real (webview_app/) con AutoCartaBridge en Edge headless.

Principios:
- Solo escucha en ``127.0.0.1:0`` (puerto efímero local por worker).
- Cada worker opera sobre una copia temporal aislada de ``01_AUTOCARTA_APP`` en ``%TEMP%``.
- Jamás modifica ``01_AUTOCARTA_APP``, ``02_CARTAS`` ni el repositorio.
"""
from __future__ import annotations

from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROJECT_ROOT = os.path.abspath(os.path.join(REPO_ROOT, ".."))
WEBVIEW_APP_DIR = os.path.join(REPO_ROOT, "autocarta", "webview_app")
DEFAULT_SOURCE_WS = os.path.join(PROJECT_ROOT, "01_AUTOCARTA_APP")

if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


class MockWindow:
    """Simula pywebview.Window para pruebas headless sin diálogos bloqueantes."""

    def __init__(self):
        self.dialog_queue: deque = deque()
        self.closed = False
        self.shown = True
        self.evaluated_js: list[str] = []

    def queue_dialog(self, value) -> None:
        self.dialog_queue.append(value)

    def create_file_dialog(self, _dialog_type, **_kwargs):
        if self.dialog_queue:
            return self.dialog_queue.popleft()
        return None

    def show(self):
        self.shown = True

    def hide(self):
        self.shown = False

    def destroy(self):
        self.closed = True

    def evaluate_js(self, code: str):
        self.evaluated_js.append(str(code))
        return None


class IsolatedWorkspace:
    """Copia temporal aislada de un workspace real (nunca muta el original)."""

    def __init__(
        self,
        source_ws: str = DEFAULT_SOURCE_WS,
        *,
        compiled_slugs: list[str] | None = None,
        worker_name: str = "worker",
    ):
        self.source_ws = os.path.abspath(source_ws)
        self.compiled_slugs = compiled_slugs
        self.worker_name = worker_name
        self.root: str | None = None
        self.ws_dir: str | None = None

    def __enter__(self) -> str:
        base_tmp = os.path.join(tempfile.gettempdir(), "autocarta_qa_runs")
        os.makedirs(base_tmp, exist_ok=True)
        self.root = tempfile.mkdtemp(prefix=f"{self.worker_name}_", dir=base_tmp)
        ws = os.path.join(self.root, "ws")
        os.makedirs(os.path.join(ws, "data"), exist_ok=True)
        os.makedirs(os.path.join(ws, "compiled"), exist_ok=True)
        os.makedirs(os.path.join(ws, "backups"), exist_ok=True)
        os.makedirs(os.path.join(ws, "logs"), exist_ok=True)
        os.makedirs(os.path.join(ws, "exports"), exist_ok=True)

        src_db = os.path.join(self.source_ws, "data", "autocarta.sqlite")
        if os.path.isfile(src_db):
            shutil.copy2(src_db, os.path.join(ws, "data", "autocarta.sqlite"))

        src_cfg = os.path.join(self.source_ws, "config.json")
        if os.path.isfile(src_cfg):
            shutil.copy2(src_cfg, os.path.join(ws, "config.json"))

        src_branding = os.path.join(self.source_ws, "branding")
        if os.path.isdir(src_branding):
            shutil.copytree(src_branding, os.path.join(ws, "branding"))

        src_compiled = os.path.join(self.source_ws, "compiled")
        if os.path.isdir(src_compiled):
            slugs = (
                list(self.compiled_slugs)
                if self.compiled_slugs is not None
                else [
                    d for d in os.listdir(src_compiled)
                    if os.path.isdir(os.path.join(src_compiled, d))
                ]
            )
            for slug in slugs:
                src_dir = os.path.join(src_compiled, slug)
                if os.path.isdir(src_dir):
                    shutil.copytree(src_dir, os.path.join(ws, "compiled", slug))

        self.ws_dir = ws
        return ws

    def __exit__(self, exc_type, exc, tb):
        if self.root and os.path.isdir(self.root):
            shutil.rmtree(self.root, ignore_errors=True)


def _public_bridge_methods(bridge) -> list[str]:
    names = []
    for name in dir(bridge):
        if name.startswith("_"):
            continue
        attr = getattr(bridge, name, None)
        if callable(attr):
            names.append(name)
    return sorted(names)


def _build_shim_script(methods: list[str]) -> str:
    methods_json = json.dumps(methods, ensure_ascii=True)
    return (
        "<script>\n"
        "(function(){\n"
        f"  const METHODS = {methods_json};\n"
        "  const api = {};\n"
        "  for (const name of METHODS) {\n"
        "    api[name] = async function(...args) {\n"
        "      const resp = await fetch('/__qa_api/' + encodeURIComponent(name), {\n"
        "        method: 'POST',\n"
        "        headers: {'Content-Type': 'application/json'},\n"
        "        body: JSON.stringify({args})\n"
        "      });\n"
        "      const data = await resp.json();\n"
        "      if (!resp.ok) throw new Error(data.error || ('HTTP ' + resp.status));\n"
        "      return data.result;\n"
        "    };\n"
        "  }\n"
        "  window.pywebview = { api };\n"
        "})();\n"
        "</script>\n"
    )


class BridgeHarnessServer:
    """Servidor HTTP efímero local que expone webview_app/ y el puente real."""

    def __init__(self, workspace_dir: str):
        from autocarta.webview_bridge import AutoCartaBridge

        self.workspace_dir = os.path.abspath(workspace_dir)
        self.bridge = AutoCartaBridge(workspace_dir=self.workspace_dir)
        self.mock_window = MockWindow()
        self.bridge._window = self.mock_window
        self.methods = _public_bridge_methods(self.bridge)
        self.method_set = set(self.methods)
        self.call_log: list[dict] = []
        self._log_lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url: str = ""

    def __enter__(self) -> "BridgeHarnessServer":
        harness = self
        shim_html = _build_shim_script(self.methods).encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send(self, code: int, body: bytes, content_type: str):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                rel = urllib.parse.unquote(parsed.path.lstrip("/")) or "webview_app/index.html"
                if rel == "favicon.ico":
                    self._send(204, b"", "image/x-icon")
                    return
                pkg_root = os.path.abspath(os.path.join(REPO_ROOT, "autocarta"))
                full = os.path.abspath(os.path.join(pkg_root, rel))
                allowed_roots = (
                    os.path.abspath(WEBVIEW_APP_DIR),
                    os.path.abspath(os.path.join(pkg_root, "assets")),
                )
                if not any(full.startswith(r) for r in allowed_roots) or not os.path.isfile(full):
                    self._send(404, b"Not Found", "text/plain; charset=utf-8")
                    return
                with open(full, "rb") as fh:
                    raw = fh.read()
                if rel.lower().endswith("webview_app/index.html"):
                    marker = b"</head>"
                    if marker in raw:
                        raw = raw.replace(marker, shim_html + marker, 1)
                    else:
                        raw = shim_html + raw
                    self._send(200, raw, "text/html; charset=utf-8")
                    return
                ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
                if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                    ctype += "; charset=utf-8"
                self._send(200, raw, ctype)

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                if not parsed.path.startswith("/__qa_api/"):
                    self._send(404, b'{"error":"not found"}', "application/json; charset=utf-8")
                    return
                method = urllib.parse.unquote(parsed.path[len("/__qa_api/"):])
                if method not in harness.method_set:
                    body = json.dumps({"error": f"Metodo inexistente: {method}"}).encode("utf-8")
                    self._send(404, body, "application/json; charset=utf-8")
                    return
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8"))
                    args = payload.get("args") or []
                except Exception as exc:
                    body = json.dumps({"error": f"JSON invalido: {exc}"}).encode("utf-8")
                    self._send(400, body, "application/json; charset=utf-8")
                    return
                t0 = time.perf_counter()
                try:
                    fn = getattr(harness.bridge, method)
                    result = fn(*args)
                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    with harness._log_lock:
                        harness.call_log.append({
                            "method": method,
                            "elapsed_ms": elapsed_ms,
                            "ok": result.get("ok") if isinstance(result, dict) else True,
                            "error": result.get("error") if isinstance(result, dict) else None,
                        })
                    body = json.dumps({"result": result}, ensure_ascii=False, default=str).encode("utf-8")
                    self._send(200, body, "application/json; charset=utf-8")
                except Exception as exc:
                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    with harness._log_lock:
                        harness.call_log.append({
                            "method": method,
                            "elapsed_ms": elapsed_ms,
                            "ok": False,
                            "error": repr(exc),
                        })
                    body = json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8")
                    self._send(500, body, "application/json; charset=utf-8")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{port}/webview_app/index.html"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="qa-harness-http",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
        try:
            self.bridge.close()
        except Exception:
            pass


class EdgeSession:
    """Sesión Playwright en Microsoft Edge headless con captura automática de errores."""

    def __init__(self, url: str, *, width: int = 1366, height: int = 768):
        self.url = url
        self.width = int(width)
        self.height = int(height)
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []
        self._pw = None
        self._browser = None
        self._context = None
        self.page = None

    def __enter__(self) -> "EdgeSession":
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(channel="msedge", headless=True)
        self._context = self._browser.new_context(
            viewport={"width": self.width, "height": self.height},
            device_scale_factor=1,
        )
        self.page = self._context.new_page()
        self.page.on(
            "console",
            lambda msg: self.console_errors.append(msg.text) if msg.type == "error" else None,
        )
        self.page.on("pageerror", lambda err: self.page_errors.append(str(err)))
        self.page.goto(self.url, wait_until="domcontentloaded", timeout=30000)
        return self

    def wait_for_bootstrap(self, timeout_ms: int = 20000) -> None:
        self.page.wait_for_function(
            """() => {
                const heading = document.getElementById('activePageHeading');
                const home = document.getElementById('homeScreen');
                const hasRecent = document.querySelectorAll('.home-recent-card, .project-card, [data-brand-code]').length > 0;
                const headingReady = heading && heading.textContent && !/Iniciando/i.test(heading.textContent);
                return hasRecent || (home && !home.hidden) || headingReady;
            }""",
            timeout=timeout_ms,
        )
        # Pequeña pausa para que terminen renders asíncronos iniciales
        self.page.wait_for_timeout(400)

    def screenshot(self, path: str, full_page: bool = False) -> str:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.page.screenshot(path=path, full_page=full_page)
        return path

    def __exit__(self, exc_type, exc, tb):
        for obj, method in (
            (self._context, "close"),
            (self._browser, "close"),
            (self._pw, "stop"),
        ):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
