"""Mensajes de error claros para el diseñador, sin jerga técnica."""
from __future__ import annotations

import datetime
import sqlite3
import sys
import types
from pathlib import Path
from zipfile import BadZipFile

import pytest

from autocarta import excel_sync, licensing, spreadsheet, webview_bridge
from autocarta.webview_bridge import AutoCartaBridge, _evaluate, _friendly_error


@pytest.mark.parametrize(("exc", "expected", "forbidden"), [
    (ValueError("out_dir apunta a un archivo: C:\\salida"), "carpeta de salida", ("out_dir",)),
    (ValueError("out_dir contiene un archivo maestro: C:\\maestros"), "carpeta de salida", ("out_dir",)),
    (ValueError("out_dir dentro del directorio maestro: C:\\maestros"), "carpeta de salida", ("out_dir",)),
    (ValueError("salida fuera de out_dir: C:\\otra"), "carpeta de salida", ("out_dir",)),
    (FileNotFoundError("db no existe: C:\\datos.sqlite"), "Vuelve a importarla", ("db no existe",)),
    (ValueError("manifest sin variant_id y sin plantilla en la db"), "Vuelve a importarla", ("manifest", "variant_id")),
    (ValueError("valor numerico invalido: 'abc'"), "número o la fórmula", ("valor numerico", "abc")),
    (ValueError("formula invalida"), "número o la fórmula", ("formula invalida",)),
    (FileNotFoundError("fuente no instalada: ArialMT"), "Reemplazar fuentes", ("fuente no instalada",)),
    (FileNotFoundError("ninguna fuente instalada para respaldo JPG"), "Reemplazar fuentes", ("ninguna fuente",)),
    (FileNotFoundError("ninguna fuente de la capa esta instalada"), "Reemplazar fuentes", ("ninguna fuente",)),
    (RuntimeError("FOREIGN KEY constraint failed"), "procesar la información", ("FOREIGN KEY",)),
    (RuntimeError("UNIQUE constraint failed"), "procesar la información", ("UNIQUE constraint",)),
    (RuntimeError("sqlite3.OperationalError: database is locked"), "procesar la información", ("sqlite",)),
    (RuntimeError("Traceback (most recent call last): secreto"), "procesar la información", ("Traceback", "secreto")),
    (RuntimeError("[Errno 13] Permission denied"), "procesar la información", ("[Errno", "Permission denied")),
    (RuntimeError("KeyError: 'secreto'"), "procesar la información", ("KeyError", "secreto")),
    (IndexError("list index out of range"), "procesar los datos", ("IndexError", "list index")),
    (ZeroDivisionError("division by zero"), "procesar los datos", ("ZeroDivisionError", "division by zero")),
    (BadZipFile("File is not a zip file"), "dañado", ("zip",)),
    (PermissionError(13, "Permission denied"), "abierto", ("Permission denied",)),
])
def test_friendly_error_hides_technical_details(exc, expected, forbidden):
    message = _friendly_error(exc)
    assert expected in message
    for token in forbidden:
        assert token not in message


def test_friendly_error_preserves_clean_spanish_and_sqlite_contracts():
    assert _friendly_error(ValueError("precio vacio")) == "precio vacio"
    assert _friendly_error(
        sqlite3.IntegrityError("FOREIGN KEY constraint failed")
    ) == "Referencia de datos inconsistente al guardar en la base de datos."
    assert _friendly_error(
        sqlite3.IntegrityError("UNIQUE constraint failed: products.id")
    ) == "Conflicto de datos duplicados al guardar en la base de datos."


def test_evaluate_returns_clean_number_and_formula_errors(monkeypatch):
    monkeypatch.setattr(spreadsheet, "evaluate_formula", None)
    with pytest.raises(ValueError) as caught:
        _evaluate("abc")
    assert str(caught.value) == "El número no es válido."

    monkeypatch.setattr(
        spreadsheet, "evaluate_formula",
        lambda *_args: {"ok": False, "error": "sqlite3.OperationalError: secreto"})
    with pytest.raises(ValueError) as caught:
        _evaluate("=1+")
    assert str(caught.value) == "La fórmula no es válida."


def test_inspect_excel_sheets_reports_a_clean_open_error(monkeypatch):
    def _boom(*_args, **_kwargs):
        raise BadZipFile("File is not a zip file")

    monkeypatch.setattr(excel_sync, "load_workbook", _boom)
    result = excel_sync.inspect_excel_sheets("roto.xlsx")
    assert result == {"ok": False, "error": (
        "No se pudo abrir el Excel. Revisa que sea un archivo .xlsx válido "
        "y que no esté abierto en Excel u otro programa.")}


def test_apply_excel_sync_reports_clean_atomic_error(tmp_path, monkeypatch):
    db = tmp_path / "catalogo.sqlite"
    sqlite3.connect(db).close()
    monkeypatch.setattr(excel_sync, "_apply_removals", lambda *_args: ([], []))
    monkeypatch.setattr(excel_sync, "_apply_additions", lambda *_args: [])

    def _boom(*_args, **_kwargs):
        raise sqlite3.IntegrityError("FOREIGN KEY constraint failed")

    monkeypatch.setattr(excel_sync, "_apply_price_updates", _boom)
    result = excel_sync.apply_excel_sync_decisions(str(db), 1, 2, {})
    assert result == {"ok": False, "error": (
        "No se pudieron aplicar los cambios y no quedó nada guardado. "
        "Vuelve a comparar el Excel e inténtalo de nuevo.")}


def test_unknown_variant_keeps_only_the_required_identifier(tmp_path):
    db = tmp_path / "catalogo.sqlite"
    conn = sqlite3.connect(db)
    try:
        conn.executescript(
            "CREATE TABLE brands (id INTEGER PRIMARY KEY, code TEXT);"
            "CREATE TABLE variants (id INTEGER PRIMARY KEY, brand_id INTEGER, code TEXT, name TEXT);")
    finally:
        conn.close()
    result = excel_sync.diff_excel_vs_catalog("no.xlsx", str(db), 123, 9999)
    assert result == {"ok": False, "error": "Marca o variante no encontrada (variante 9999)."}


@pytest.fixture
def bridge(tmp_path):
    instance = AutoCartaBridge(workspace_dir=str(tmp_path))
    try:
        yield instance
    finally:
        instance.close()


def test_bridge_uses_clean_engine_and_export_messages(bridge):
    assert bridge.set_render_engine("invalido")["error"] == (
        "Elige un motor válido: Automático, Photoshop o Sin Photoshop.")
    assert bridge.export_formats([], "General", formats={"jpg": True})["error"] == (
        "Selecciona al menos una carta para exportar.")


def test_file_dialog_messages_do_not_expose_webview_jargon(bridge, monkeypatch):
    message = bridge._dialog("file")["error"]
    assert "ventana disponible" in message
    assert "pywebview" not in message
    assert "WebView2" not in message

    class _Window:
        def show(self):
            pass

        def create_file_dialog(self, *_args, **_kwargs):
            return None

    fake_webview = types.ModuleType("webview")
    fake_webview.OPEN_DIALOG = "open"
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    bridge._window = _Window()
    assert bridge._dialog("file") == {"ok": False, "error": "Selección cancelada."}


def test_bridge_source_has_no_old_technical_messages():
    source = Path(webview_bridge.__file__).read_text(encoding="utf-8")
    for old_message in (
        "pywebview no disponible",
        "Sin ventana WebView2",
        "Seleccion cancelada",
        "Falta template_ids",
        "Snapshot incompleto",
        "Motor inválido",
        "render plano",
        "0% Photoshop",
        'job["items"][idx]["error"] = str(exc)',
    ):
        assert old_message not in source


def test_expired_license_uses_a_readable_spanish_date(monkeypatch):
    monkeypatch.setattr(licensing, "_verify_v2", lambda *_args: True)
    key = "AC2-FULL-20270131-ABCD-" + "A" * 103
    result = licensing.parse_and_verify_key(key, today=datetime.date(2027, 2, 1))
    assert result["status"] == "expired"
    assert result["expires_at"] == "2027-01-31"
    assert result["error"] == (
        "Esta clave venció el 31 de enero de 2027. "
        "Solicita una nueva clave para continuar usando AutoCarta.")
