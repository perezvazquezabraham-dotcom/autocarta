"""Frontend WebView2 nativo de AutoCarta (0 puertos TCP, 100% offline).

Carga ``index.html`` directamente desde disco en Edge WebView2 mediante
``pywebview`` y expone ``AutoCartaBridge`` en ``window.pywebview.api``.
"""
from __future__ import annotations

import importlib
import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger("autocarta.webview_app")

WEBVIEW_APP_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_HTML_PATH = os.path.join(WEBVIEW_APP_DIR, "index.html")


def index_url() -> str:
    """URL local file:/// para Edge WebView2 (sin servidor HTTP)."""
    return Path(INDEX_HTML_PATH).as_uri()


def launch_webview_app(
    workspace_dir: str | None = None,
    db_path: str | None = None,
    compiled_root: str | None = None,
    exports_root: str | None = None,
    debug: bool = False,
    title: str | None = None,
    initial_archive: str | None = None,
) -> int:
    """Inicia la ventana nativa de escritorio en Edge WebView2."""
    import webview

    try:
        importlib.import_module("clr")
    except Exception:
        pass

    edge_ready = threading.Event()

    def _prewarm_edge():
        try:
            importlib.import_module("webview.platforms.edgechromium")
        except Exception:
            pass
        finally:
            edge_ready.set()

    def _prewarm_bootstrap():
        for name in ("autocarta.doctor", "autocarta.exporter.icc_profiles", "autocarta.licensing"):
            try:
                importlib.import_module(name)
            except Exception:
                pass

    def _prewarm_photoshop():
        if not getattr(webview, "__file__", None):
            return
        try:
            from autocarta import safety
            safety.detect_photoshop_installations(workspace_dir)
        except Exception:
            pass

    threading.Thread(
        target=_prewarm_edge,
        name="autocarta-startup-edge",
        daemon=True,
    ).start()
    if not edge_ready.wait(timeout=10):
        raise RuntimeError("No se pudo preparar Edge WebView2 para iniciar AutoCarta")
    from autocarta import branding
    from autocarta.webview_bridge import AutoCartaBridge

    bridge = AutoCartaBridge(
        workspace_dir=workspace_dir,
        db_path=db_path,
        compiled_root=compiled_root,
        exports_root=exports_root,
        initial_archive=initial_archive,
    )
    brand_cfg = branding.load_branding(bridge.workspace_dir)
    win_title = title or f"{brand_cfg.get('app_name', 'AutoCarta')} — {brand_cfg.get('client_name', 'Grupo Café Plaza')}"

    def _prewarm_manifests():
        try:
            bridge._manifests()
        except Exception:
            pass

    threading.Thread(
        target=_prewarm_bootstrap,
        name="autocarta-startup-bootstrap",
        daemon=True,
    ).start()
    threading.Thread(
        target=_prewarm_manifests,
        name="autocarta-startup-manifests",
        daemon=True,
    ).start()

    window = webview.create_window(
        win_title,
        url=index_url(),
        js_api=bridge,
        width=1440,
        height=900,
        min_size=(1120, 700),
        background_color="#FBFAF7",
        text_select=True,
    )
    try:
        window._serializable = False
    except Exception:
        pass
    if hasattr(bridge, "_attach_window"):
        bridge._attach_window(window)
    else:
        bridge._window = window

    _close_prompt_lock = threading.Lock()
    _close_prompt_pending = False

    def _on_closing():
        nonlocal _close_prompt_pending
        if getattr(bridge, "_allow_close", False):
            return True
        if not getattr(bridge, "_session_dirty", False):
            return True
        with _close_prompt_lock:
            if _close_prompt_pending:
                return False
            _close_prompt_pending = True

        def _trigger_confirm():
            nonlocal _close_prompt_pending
            try:
                window.evaluate_js(
                    "window.__acRequestCloseConfirm && window.__acRequestCloseConfirm()"
                )
            except Exception:
                # Si el WebView no responde al modal, permite cerrar para no atrapar al usuario
                bridge._allow_close = True
                try:
                    window.destroy()
                except Exception:
                    pass
            finally:
                with _close_prompt_lock:
                    _close_prompt_pending = False

        threading.Thread(
            target=_trigger_confirm,
            name="autocarta-close-confirm",
            daemon=True,
        ).start()
        return False

    window.events.closing += _on_closing

    def _install_native_drop_hook():
        try:
            if not (hasattr(webview, "dom") and hasattr(window, "dom")):
                return

            def _on_drop(event):
                try:
                    payload = event if isinstance(event, dict) else getattr(event, "__dict__", {})
                    transfer = payload.get("dataTransfer") or {}
                    files = transfer.get("files") or []
                    paths = []
                    for item in files:
                        path = (item.get("pywebviewFullPath") if isinstance(item, dict)
                                else getattr(item, "pywebviewFullPath", None))
                        if path:
                            paths.append(str(path))
                    if paths:
                        window.evaluate_js(
                            "window.__acNativeDropPaths && window.__acNativeDropPaths(%s)"
                            % json.dumps(paths)
                        )
                except Exception:
                    pass

            window.dom.document.on(
                "drop", webview.dom.DOMEventHandler(_on_drop, prevent_default=False))
        except Exception:
            pass

    def _on_loaded():
        logger.info("Ventana WebView2 cargada y puente listo")
        _install_native_drop_hook()

    window.events.loaded += _on_loaded
    threading.Thread(
        target=_prewarm_photoshop,
        name="autocarta-startup-photoshop",
        daemon=True,
    ).start()
    time.sleep(0.001)
    webview.start(gui="edgechromium", debug=bool(debug))
    return 0
