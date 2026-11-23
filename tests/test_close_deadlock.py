"""Pruebas de regresion para el deadlock al cerrar con cambios sin guardar (_on_closing)."""
from __future__ import annotations

import sys
import threading
import time
from types import SimpleNamespace

from autocarta import webview_app


class _FakeEvent:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self


class _FakeWindow:
    def __init__(self, ui_thread_id: int, eval_fn=None):
        self.ui_thread_id = ui_thread_id
        self.events = SimpleNamespace(closing=_FakeEvent(), loaded=_FakeEvent())
        self.eval_calls = []
        self.eval_threads = []
        self.destroyed = threading.Event()
        self._eval_fn = eval_fn

    def evaluate_js(self, code: str):
        tid = threading.get_ident()
        if tid == self.ui_thread_id:
            raise AssertionError(
                "DEADLOCK: evaluate_js fue llamado sincronamente en el hilo de UI de WinForms"
            )
        self.eval_calls.append(code)
        self.eval_threads.append(tid)
        if self._eval_fn:
            return self._eval_fn(code)
        return None

    def destroy(self):
        self.destroyed.set()


def _install_launch(monkeypatch, tmp_path, *, eval_fn=None):
    ui_tid = threading.get_ident()
    win = _FakeWindow(ui_tid, eval_fn=eval_fn)
    bridge_holder = {}

    class _FakeBridge:
        def __init__(self, **kwargs):
            self.workspace_dir = str(tmp_path)
            self.window = None
            self._allow_close = False
            self._session_dirty = False
            bridge_holder["bridge"] = self

    fake_webview = SimpleNamespace(
        create_window=lambda *a, **k: win,
        start=lambda **k: None,
    )
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr("autocarta.webview_bridge.AutoCartaBridge", _FakeBridge)
    monkeypatch.setattr("autocarta.branding.load_branding", lambda _ws: {"app_name": "AutoCarta", "client_name": "Test"})

    rc = webview_app.launch_webview_app(workspace_dir=str(tmp_path))
    assert rc == 0
    assert len(win.events.closing.handlers) == 1
    return win, bridge_holder["bridge"], win.events.closing.handlers[0]


def test_closing_dirty_session_does_not_deadlock_ui_thread(monkeypatch, tmp_path):
    called = threading.Event()

    def _on_eval(code):
        called.set()

    win, bridge, on_closing = _install_launch(monkeypatch, tmp_path, eval_fn=_on_eval)
    bridge._session_dirty = True

    t0 = time.perf_counter()
    allow = on_closing()
    elapsed = time.perf_counter() - t0

    assert allow is False
    assert elapsed < 0.2, f"_on_closing bloqueo el hilo UI ({elapsed:.3f}s)"
    assert called.wait(timeout=2.0), "No se invoco __acRequestCloseConfirm en hilo secundario"
    assert len(win.eval_calls) == 1
    assert "__acRequestCloseConfirm" in win.eval_calls[0]
    assert win.eval_threads[0] != threading.get_ident()


def test_closing_clean_or_allowed_session_closes_immediately(monkeypatch, tmp_path):
    win, bridge, on_closing = _install_launch(monkeypatch, tmp_path)

    bridge._session_dirty = False
    assert on_closing() is True
    assert not win.eval_calls

    bridge._session_dirty = True
    bridge._allow_close = True
    assert on_closing() is True
    assert not win.eval_calls


def test_closing_deduplicates_rapid_clicks_while_prompt_in_flight(monkeypatch, tmp_path):
    gate = threading.Event()
    started = threading.Event()

    def _slow_eval(_code):
        started.set()
        gate.wait(timeout=2.0)

    win, bridge, on_closing = _install_launch(monkeypatch, tmp_path, eval_fn=_slow_eval)
    bridge._session_dirty = True

    assert on_closing() is False
    assert started.wait(timeout=2.0)
    # Segundo clic mientras el primero sigue en vuelo no debe apilar otro evaluate_js
    assert on_closing() is False
    gate.set()
    time.sleep(0.05)
    assert len(win.eval_calls) == 1


def test_closing_falls_back_to_destroy_if_webview_eval_fails(monkeypatch, tmp_path):
    def _boom(_code):
        raise RuntimeError("WebView2 disposed")

    win, bridge, on_closing = _install_launch(monkeypatch, tmp_path, eval_fn=_boom)
    bridge._session_dirty = True

    assert on_closing() is False
    assert win.destroyed.wait(timeout=2.0), "Debe cerrar la ventana si evaluate_js falla"
    assert bridge._allow_close is True
