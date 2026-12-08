"""Pruebas del puente Illustrator: sin lanzar GUI, sin matar/cerrar Illustrator."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from autocarta import onboarding
from autocarta.engines import illustrator_bridge as IB


def _minimal_pdf(path: Path, lines: list[str]) -> None:
    """PDF 1.4 de una pagina, A4, con texto real en un unico stream."""
    content = "BT /F1 14 Tf 60 780 Td 18 TL\n"
    for line in lines:
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        content += "(" + escaped + ") Tj T*\n"
    content += "ET\n"
    stream = content.encode("ascii")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595.28 841.89] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    path.write_bytes(bytes(out))


def _strip_js(src: str) -> str:
    """Quita comentarios, cadenas y regex para validar sintaxis ES3."""
    out: list[str] = []
    i, n, prev = 0, len(src), ""
    while i < n:
        ch = src[i]
        if src.startswith("//", i):
            j = src.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if src.startswith("/*", i):
            j = src.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            while i < n:
                cur = src[i]
                if cur == "\\":
                    i += 2
                    continue
                i += 1
                if cur == quote:
                    break
            prev = quote
            continue
        if ch == "/" and prev in ("", "(", "=", ",", ":", "[", "!", "&", "|", "?", ";", "{", "}", "\n"):
            i += 1
            in_class = False
            while i < n:
                cur = src[i]
                if cur == "\\":
                    i += 2
                    continue
                if cur == "[":
                    in_class = True
                elif cur == "]":
                    in_class = False
                elif cur == "/" and not in_class:
                    i += 1
                    while i < n and src[i].isalpha():
                        i += 1
                    break
                i += 1
            prev = "/"
            continue
        out.append(ch)
        if not ch.isspace():
            prev = ch
        i += 1
    return "".join(out)


def _balanced(src: str) -> list[str]:
    opening = {"{": "}", "[": "]", "(": ")"}
    closing = {v: k for k, v in opening.items()}
    stack: list[str] = []
    for ch in src:
        if ch in opening:
            stack.append(ch)
        elif ch in closing:
            if not stack or stack[-1] != closing[ch]:
                return [f"cierre inesperado {ch!r}"]
            stack.pop()
    return [f"apertura sin cierre {ch!r}" for ch in stack]


def _fake_subprocess_run(make_result):
    """Simula PowerShell + COM leyendo el payload y escribiendo el resultado."""

    def fake(cmd, **kwargs):
        ps_file = cmd[cmd.index("-File") + 1]
        launcher = cmd[cmd.index("-Launcher") + 1]
        result = cmd[cmd.index("-Result") + 1]
        script = Path(ps_file).read_text(encoding="ascii").lower()
        assert "taskkill" not in script
        assert "stop-process" not in script
        assert ".quit(" not in script
        assert "close(" not in script
        launch_src = Path(launcher).read_text(encoding="ascii")
        match = re.search(r'AI_JOB_PAYLOAD_PATH = "([^"]+)"', launch_src)
        assert match is not None
        payload = json.loads(Path(match.group(1)).read_text(encoding="utf-8"))
        Path(result).write_text(json.dumps(make_result(payload)), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    return fake


def test_find_illustrator_exe_is_discovery_only(monkeypatch):
    monkeypatch.delenv("AUTOCARTA_ILLUSTRATOR_EXE", raising=False)
    exe = IB.find_illustrator_exe()
    assert exe is None or (
        os.path.isfile(exe) and os.path.basename(exe).lower() == "illustrator.exe"
    )


def test_illustrator_pids_uses_ctypes_and_is_read_only(monkeypatch):
    from autocarta.engines import ps_dialogs

    calls: list[str] = []

    def fail_subprocess(*_args, **_kwargs):
        raise AssertionError("illustrator_pids no debe lanzar subprocesos como tasklist")

    def fake_find(exe_name: str):
        calls.append(exe_name)
        return [1234]

    monkeypatch.setattr(IB.subprocess, "run", fail_subprocess)
    monkeypatch.setattr(ps_dialogs, "find_pids_by_exe", fake_find)
    assert IB.illustrator_pids() == [1234]
    assert calls == ["illustrator.exe"]


def test_illustrator_pids_live_never_kills():
    pids = IB.illustrator_pids()
    assert all(isinstance(pid, int) and pid > 0 for pid in pids)


def test_pdf_fallback_without_real_metrics_does_not_fabricate(tmp_path, monkeypatch):
    ai = tmp_path / "menu.ai"
    _minimal_pdf(ai, [
        "Carta - Menu", "Tacos al pastor", "$145",
        "Ribeye a la parrilla", "$189",
    ])

    def unavailable(_raw):
        raise ImportError("PyMuPDF no disponible")

    monkeypatch.setattr(IB, "_inspect_pdf_pymupdf", unavailable)
    info = IB.inspect_ai_pdf_fallback(str(ai))
    assert info["ok"] is False
    assert info["requires_illustrator"] is True
    assert info["backend"] in ("pypdf", "zlib-scan")
    assert info["page_count"] == 1
    assert info["width_pt"] == pytest.approx(595.28, abs=0.01)
    assert info["height_pt"] == pytest.approx(841.89, abs=0.01)
    assert info["width_cm"] == pytest.approx(21.0, abs=0.01)
    assert info["height_cm"] == pytest.approx(29.7, abs=0.01)
    assert "Tacos al pastor" in info["text"]
    tokens = {token["token"] for token in info["price_tokens"]}
    assert {"$145", "$189"} <= tokens
    assert info["text_frames"] == []
    assert info["layers"] == []
    assert all(page["lines"] == [] for page in info["pages"])
    assert "Adobe Illustrator" in info["error"]
    assert "PyMuPDF" in info["error"]

    analysis = onboarding.analyze_design_file(str(ai))
    assert analysis["ok"] is False
    assert analysis["_inspected"]["layers"] == []
    assert analysis["_inspected"]["text_frames"] == []
    assert "sin inventarlas" in analysis["error"]


def test_inspect_file_routes_ai_case_insensitively_and_forwards_raw_options(monkeypatch):
    calls = []

    def inspect_ai(path):
        calls.append(("ai", path))
        return {"format": "AI"}

    def inspect_raw(path, *args, **kwargs):
        calls.append(("raw", path, args, kwargs))
        return {"format": "PSD"}

    monkeypatch.setattr(onboarding, "_inspect_ai_as_design", inspect_ai)
    monkeypatch.setattr(onboarding, "_raw_inspect_file", inspect_raw)
    assert onboarding.inspect_file("MENU.AI") == {"format": "AI"}
    assert onboarding.inspect_file("menu.psd", True, flag=2) == {"format": "PSD"}
    assert calls == [
        ("ai", "MENU.AI"),
        ("raw", "menu.psd", (True,), {"flag": 2}),
    ]


def test_two_page_ai_with_pymupdf_metrics_imports_cleanly(tmp_path):
    pymupdf = pytest.importorskip("pymupdf")
    ai = tmp_path / "Menu.AI"
    with pymupdf.open() as doc:
        for text in ("Tacos al pastor $145", "Pozole $120"):
            page = doc.new_page(width=300, height=400)
            page.insert_text((30, 50), text, fontname="helv", fontsize=12)
        doc.save(ai)

    info = IB.inspect_ai_pdf_fallback(str(ai))
    assert info["ok"] is True
    assert info["backend"] == "pymupdf"
    assert info["page_count"] == 2
    assert len(info["pages"]) == 2
    assert len(info["text_frames"]) == 2
    assert {frame["page_index"] for frame in info["text_frames"]} == {0, 1}
    for frame in info["text_frames"]:
        assert "helvetica" in frame["font_name"].lower()
        assert frame["font_name"] != "ArialMT"
        assert frame["font_size"] > 0
        assert frame["bbox"]["left"] != 100
        assert frame["bbox"]["right"] > frame["bbox"]["left"]

    inspected = onboarding.inspect_file(str(ai))
    assert inspected["page_count"] == 2
    assert len(inspected["groups"]) == 2
    assert len(inspected["layers"]) == 2
    analysis = onboarding.analyze_design_file(str(ai))
    assert analysis["ok"] is True
    assert analysis["pages_count"] == 2
    assert analysis["prices_count"] == 2

    compiled_root = tmp_path / "compiled"
    result = onboarding.import_new_design_file(
        str(ai), str(tmp_path / "catalog.sqlite"),
        brand_name="Casa", category_name="General", menu_type="comidas",
        compiled_root=str(compiled_root),
    )
    assert result["ok"] is True, result
    assert result["pages_detected"] == 2
    assert result["slots_created"] == 2
    manifest = json.loads(Path(result["preview_manifest"]).read_text(encoding="utf-8"))
    assert len(manifest["pages"]) == 2
    assert all(page["price_layers"] for page in manifest["pages"])


def test_zlib_stream_fallback_extracts_prices(tmp_path):
    ai = tmp_path / "menu.ai"
    _minimal_pdf(ai, ["Tacos al pastor", "$145", "Ribeye", "$189"])
    info = IB._inspect_pdf_zlib(ai.read_bytes())
    assert info["pages"][0]["width_cm"] == pytest.approx(21.0, abs=0.01)
    tokens = {token["token"] for token in info["pages"][0]["price_tokens"]}
    assert {"$145", "$189"} <= tokens


def test_jsx_es3_syntax_and_safety():
    source = Path(IB.AI_JSX).read_text(encoding="utf-8")
    stripped = _strip_js(source)
    assert not re.search(r"\bconst\b|\blet\b", stripped)
    assert "=>" not in stripped
    assert not re.search(r",\s*[}\]]", stripped)
    assert _balanced(stripped) == []
    for symbol in (
        "function jparse", "function toJSON", "AI_DOC.close(SaveOptions.DONOTSAVECHANGES)",
        "AI_RESULT.action === 'inspect'", "AI_RESULT.action === 'update_export'",
    ):
        assert symbol in source
    assert "quit" not in stripped
    assert ".quit(" not in stripped
    assert "taskkill" not in stripped


def test_run_illustrator_jsx_inspect_roundtrip(monkeypatch):
    captured: dict = {}

    def make_result(payload):
        captured.update(payload)
        return {
            "ok": True, "action": payload["action"],
            "artboards": [{"index": 0, "width_pt": 595.28}],
            "text_frames": [{"index": 3, "contents": "$145"}],
        }

    monkeypatch.setattr(IB.subprocess, "run", _fake_subprocess_run(make_result))
    result = IB.run_illustrator_jsx(IB.AI_JSX, {"action": "inspect", "source": "C:/menu.ai"})
    assert result["ok"] is True
    assert result["action"] == "inspect"
    assert captured["action"] == "inspect"
    assert captured["result_path"].endswith("result.json")


def test_update_and_export_ai_roundtrip(monkeypatch, tmp_path):
    captured: dict = {}

    def make_result(payload):
        captured.update(payload)
        return {
            "ok": True, "action": "update_export",
            "files": {"ai": "C:/out/menu_edited.ai", "pdf": "C:/out/menu_print.pdf",
                      "jpg": ["C:/out/jpg/menu_artboard_1.jpg"]},
            "edits": [{"index": 3, "before": "$145", "after": "$189"}],
        }

    monkeypatch.setattr(IB.subprocess, "run", _fake_subprocess_run(make_result))
    result = IB.update_and_export_ai(
        "C:/menu.ai",
        [{"index": 3, "find": "$145", "new_text": "$189"}],
        str(tmp_path), export_pdf=False, export_jpg=True, save_editable_ai=True,
    )
    assert result["ok"] is True
    assert captured["action"] == "update_export"
    assert captured["export_pdf"] is False
    assert captured["export_jpg"] is True
    assert captured["save_editable_ai"] is True
    assert captured["edits"][0]["new_text"] == "$189"
    assert result["edits"][0]["after"] == "$189"


def test_inspect_ai_document_modes(tmp_path, monkeypatch):
    ai = tmp_path / "menu.ai"
    _minimal_pdf(ai, ["Tacos al pastor", "$145"])
    calls: list[dict] = []

    def fake_run(jsx, payload, timeout_s=120):
        calls.append(payload)
        return {"ok": True, "action": payload["action"]}

    monkeypatch.setattr(IB, "run_illustrator_jsx", fake_run)
    fallback = IB.inspect_ai_document(str(ai))
    assert fallback["mode"] == "pdf_fallback"
    assert calls == []
    full = IB.inspect_ai_document(str(ai), use_illustrator=True)
    assert full["action"] == "inspect"
    assert calls[0]["action"] == "inspect"


def test_missing_result_returns_error_without_touching_illustrator(monkeypatch):
    monkeypatch.setattr(
        IB.subprocess, "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    result = IB.run_illustrator_jsx(IB.AI_JSX, {"action": "inspect"})
    assert result["ok"] is False
    assert "resultado" in result["error"]
