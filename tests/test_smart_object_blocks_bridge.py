"""Puente de bloques repetidos (Smart Objects) y humo de su panel Globales.

El módulo ``autocarta.smart_object_blocks`` se simula aquí a propósito: estas
pruebas deben pasar aunque el módulo real no exista todavía o cambie de forma
independiente del orden de ejecución de la suite.
"""
from __future__ import annotations

import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from autocarta import webview_bridge as wb
from autocarta.webview_bridge import AutoCartaBridge

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "autocarta" / "webview_app" / "app.js"
INDEX_HTML = ROOT / "autocarta" / "webview_app" / "index.html"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class _FakeSmartObjects:
    def __init__(self):
        self.calls = []
        self.groups = [{"group_key": "ext:1", "name": "Logo", "status": "linked_ok"}]
        self.page_replacements = []
        self.fail_load = False

    def detect_repeated_smart_objects(self, db_path, brand_code, category_code=None,
                                      menu_type=None, compiled_root=None,
                                      workspace_dir=None):
        self.calls.append(("detect", db_path, brand_code, category_code, menu_type,
                           compiled_root, workspace_dir))
        return {"ok": True, "groups": self.groups}

    def save_smart_object_replacement(self, workspace_dir, brand_code, group_key,
                                      source_image_path, occurrences):
        self.calls.append(("save", workspace_dir, brand_code, group_key,
                           source_image_path, occurrences))
        return {"ok": True, "group_key": group_key, "rel_path": "blocks/x.png",
                "occurrences_count": len(occurrences)}

    def restore_smart_object_replacement(self, workspace_dir, brand_code, group_key):
        self.calls.append(("restore", workspace_dir, brand_code, group_key))
        return {"ok": True, "group_key": group_key, "removed": True}

    def load_page_so_replacements(self, workspace_dir, brand_code, template_id,
                                  page_name):
        self.calls.append(("load", workspace_dir, brand_code, template_id, page_name))
        if self.fail_load:
            raise RuntimeError("módulo opt-in roto")
        return list(self.page_replacements)


class _StubBridge:
    """Solo lo que tocan los endpoints; evita depender de fixtures pesados."""

    def __init__(self, tmp_path):
        self.workspace_dir = str(tmp_path / "ws")
        self.db_path = str(tmp_path / "ws" / "data" / "autocarta.sqlite")
        self.compiled_root = str(tmp_path / "ws" / "compiled")
        self.invalidated = []
        self.dialog_calls = []
        self.dialog_result = {"ok": True, "path": str(tmp_path / "nueva.png")}
        self._session_dirty = False

    def _dialog(self, kind, file_types=None, **_kwargs):
        self.dialog_calls.append((kind, file_types))
        return dict(self.dialog_result)

    def _invalidate_so_preview_cache(self, occurrences=None):
        self.invalidated.append(occurrences)


@pytest.fixture
def fake_so(monkeypatch):
    fake = _FakeSmartObjects()
    monkeypatch.setattr(wb, "smart_object_blocks", fake)
    return fake


def test_list_blocks_normalizes_menu_and_forwards_context(tmp_path, fake_so):
    bridge = _StubBridge(tmp_path)
    res = AutoCartaBridge.list_smart_object_blocks(bridge, "MVC", "Puebla", "Todas")
    assert res["ok"] is True
    assert res["groups"] == fake_so.groups
    _, db_path, brand, category, menu, compiled, workspace = fake_so.calls[0]
    assert (db_path, brand, category, menu) == (
        bridge.db_path, "MVC", "Puebla", None)
    assert compiled == bridge.compiled_root
    assert workspace == bridge.workspace_dir


def test_pick_filter_covers_all_supported_image_types(tmp_path):
    bridge = _StubBridge(tmp_path)
    res = AutoCartaBridge.pick_smart_object_replacement_file(bridge)
    assert res["ok"] is True
    assert res["path"].endswith("nueva.png")
    kind, file_types = bridge.dialog_calls[0]
    assert kind == "file"
    joined = ";".join(file_types).lower()
    for ext in (".png", ".tif", ".tiff", ".jpg", ".jpeg", ".psd", ".webp"):
        assert ext in joined, ext


def test_replace_saves_and_invalidates_preview(tmp_path, fake_so):
    bridge = _StubBridge(tmp_path)
    image = tmp_path / "nueva.png"
    image.write_bytes(b"png")
    occurrences = [{"template_id": 7, "page_name": "Pag 1"}]
    res = AutoCartaBridge.replace_smart_object_block(
        bridge, "MVC", "ext:1", str(image), occurrences)
    assert res["ok"] is True
    assert res["occurrences_count"] == 1
    save = next(call for call in fake_so.calls if call[0] == "save")
    assert save[1] == bridge.workspace_dir
    assert save[2:5] == ("MVC", "ext:1", str(image))
    assert save[5] == occurrences
    assert bridge.invalidated == [occurrences]
    assert bridge._session_dirty is True


def test_replace_rejects_missing_image_without_touching_module(tmp_path, fake_so):
    bridge = _StubBridge(tmp_path)
    res = AutoCartaBridge.replace_smart_object_block(
        bridge, "MVC", "ext:1", str(tmp_path / "no-existe.png"), [])
    assert res["ok"] is False
    assert "no se encontró" in res["error"].lower()
    assert not any(call[0] == "save" for call in fake_so.calls)
    assert bridge.invalidated == []


def test_replace_and_restore_reject_blank_group_key(tmp_path, fake_so):
    bridge = _StubBridge(tmp_path)
    image = tmp_path / "nueva.png"
    image.write_bytes(b"png")
    replaced = AutoCartaBridge.replace_smart_object_block(
        bridge, "MVC", "   ", str(image), [])
    restored = AutoCartaBridge.restore_smart_object_block(bridge, "MVC", "")
    assert replaced["ok"] is False and restored["ok"] is False
    assert not fake_so.calls and bridge.invalidated == []


def test_restore_invalidates_preview(tmp_path, fake_so):
    bridge = _StubBridge(tmp_path)
    res = AutoCartaBridge.restore_smart_object_block(bridge, "MVC", "ext:1")
    assert res["ok"] is True
    assert res["removed"] is True
    restore = next(call for call in fake_so.calls if call[0] == "restore")
    assert restore[1:] == (bridge.workspace_dir, "MVC", "ext:1")
    assert bridge.invalidated == [None]
    assert bridge._session_dirty is True


def test_page_replacements_returns_empty_when_module_fails(tmp_path, fake_so):
    fake_so.fail_load = True
    bridge = _StubBridge(tmp_path)
    assert AutoCartaBridge._page_so_replacements(bridge, "MVC", 7, "Pag 1") == []


def test_page_replacements_returns_loader_list(tmp_path, fake_so):
    fake_so.page_replacements = [{"rel_path": "blocks/a.png"}]
    bridge = _StubBridge(tmp_path)
    assert AutoCartaBridge._page_so_replacements(bridge, "MVC", 7, "Pag 1") == [
        {"rel_path": "blocks/a.png"}]


class _FakeConn:
    def execute(self, _sql, _params):
        return SimpleNamespace(fetchone=lambda: {"code": "MVC"})


@contextmanager
def _fake_preview_connection():
    yield SimpleNamespace(conn=_FakeConn())


def test_render_preview_passes_replacements_only_when_present(monkeypatch, tmp_path):
    calls = []

    def fake_render(manifest_path, db_path, variant_id, page_slug,
                    so_replacements=None, **kwargs):
        calls.append(so_replacements)
        return {"ok": True}

    monkeypatch.setattr(wb.preview_engine, "render_page_preview", fake_render)
    bridge = AutoCartaBridge.__new__(AutoCartaBridge)
    bridge.db_path = str(tmp_path / "db.sqlite")
    bridge.workspace_dir = str(tmp_path)
    bridge._hot_connections = False
    bridge._preview_connection = _fake_preview_connection
    bridge._template_row = lambda repo, template_id: {"brand_id": 1}
    bridge._find_manifest = lambda template_id, repo=None, row=None: (
        str(tmp_path / "manifest.json"), {"pages": []})
    bridge._variant = lambda repo, brand_id, category_code: {"id": 1}
    bridge._ensure_page_preview_background = lambda *args, **kwargs: None
    replacements = [{"rel_path": "blocks/a.png", "page_name": "Pag 1"}]
    bridge._page_so_replacements = lambda brand, tid, page: list(replacements)

    assert AutoCartaBridge.render_preview(bridge, 7, "Puebla", "pag1")["ok"] is True
    assert calls[0] == replacements

    bridge._page_so_replacements = lambda brand, tid, page: []
    assert AutoCartaBridge.render_preview(bridge, 7, "Puebla", "pag1")["ok"] is True
    assert calls[1] is None


def test_app_js_syntax():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node no está disponible")
    result = subprocess.run(
        [node, "--check", str(APP_JS)],
        capture_output=True, text=True, encoding="utf-8",
        creationflags=NO_WINDOW, check=False)
    assert result.returncode == 0, result.stderr


def test_globals_modal_has_blocks_tab_and_stale_guard():
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert 'data-globals-tab="blocks"' in html
    assert 'id="globalsBlocksPanel"' in html
    assert 'id="globalsBlocksList"' in html
    assert "Vista Previa y exportación rápida (JPG/PDF 300 DPI)" in html
    js = APP_JS.read_text(encoding="utf-8")
    assert 'nextPanelSeq("soBlocks")' in js
    assert 'isPanelSeqCurrent("soBlocks", seq)' in js
    assert 'smartObjectBlocks: []' in js
    for phrase in ("Archivo enlazado faltante", "Enlazado", "Incrustado",
                   "Reemplazado", "Reemplazar imagen…", "Restaurar original"):
        assert phrase in js, phrase
