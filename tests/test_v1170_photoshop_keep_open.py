"""Pilar 2 v1.17.0: Photoshop queda abierto entre archivos .tif.

Cubre:
  * ``is_photoshop_running()`` (con y sin Photoshop.exe, y ante error).
  * ``run_batch_job(..., keep_open=True/False)``: escribe ``keep_open`` en
    ``ps/ps_batch_job.json``, con True vuelve al aparecer el centinela sin
    esperar ni matar el proceso; con False conserva la salida limpia.
  * ``batch_update.jsx``: ES3 valido, ``JOB.keep_open`` evita ``quit``, solo
    cierra el documento que abrio el job y usa copia temporal si el usuario ya
    tenia abierto ese mismo .tif.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
from unittest import mock

import pytest

from autocarta.engines import photoshop_bridge as PB

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JSX_PATH = os.path.join(ROOT, "autocarta", "engines", "jsx", "batch_update.jsx")


def _jsx_helpers():
    spec = importlib.util.spec_from_file_location(
        "jsx_font_fix_helpers", os.path.join(ROOT, "tests", "test_jsx_font_fix.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestIsPhotoshopRunning:
    def test_true_when_tasklist_lists_photoshop(self):
        proc = mock.Mock(stdout='"Photoshop.exe","1234","Console","1","500,000 K"\r\n')
        with mock.patch.object(PB.subprocess, "run", return_value=proc) as run:
            assert PB.is_photoshop_running() is True
        cmd = run.call_args.args[0]
        assert cmd[0] == "tasklist"
        assert "IMAGENAME eq Photoshop.exe" in cmd
        assert run.call_args.kwargs["timeout"] == 5
        assert "creationflags" in run.call_args.kwargs

    def test_false_when_tasklist_has_no_match(self):
        proc = mock.Mock(stdout="INFO: No tasks are running which match the "
                               "specified criteria.\r\n")
        with mock.patch.object(PB.subprocess, "run", return_value=proc):
            assert PB.is_photoshop_running() is False

    def test_false_on_any_error(self):
        with mock.patch.object(PB.subprocess, "run", side_effect=OSError("boom")):
            assert PB.is_photoshop_running() is False


class _FakeProc:
    """Proceso secundario de Photoshop: ``alive`` simula que nunca sale."""

    def __init__(self, pid, on_start, alive):
        self.pid = pid
        self._alive = alive
        on_start()

    def poll(self):
        return None if self._alive else 0


def _run_batch(tmp_path, keep_open, alive, exit_grace_s=0.05):
    """Ejecuta run_batch_job con Popen falso que escribe el centinela al nacer."""
    out_dir = str(tmp_path)
    sentinel = os.path.join(out_dir, "ps_batch_result.json")

    def on_start():
        with open(sentinel, "w", encoding="utf-8") as f:
            json.dump({"ok": True, "stages": {}}, f)

    def fake_popen(cmd, **kwargs):
        return _FakeProc(4321, on_start, alive)

    job = {"source": "C:/fake/carta.tif", "actions": {}}
    with mock.patch.object(PB.subprocess, "Popen", side_effect=fake_popen), \
            mock.patch.object(PB, "ps_pids", return_value=[]), \
            mock.patch.object(PB, "dismiss_safe_dialogs", return_value=[]), \
            mock.patch.object(PB, "_kill_tree") as kill:
        res = PB.run_batch_job(
            job, out_dir, timeout_s=5, keep_open=keep_open,
            exe="C:/fake/Photoshop.exe", exit_grace_s=exit_grace_s)
    with open(os.path.join(out_dir, "ps", "ps_batch_job.json"), encoding="utf-8") as f:
        saved = json.load(f)
    return res, job, saved, kill


class TestRunBatchJobKeepOpen:
    def test_keep_open_true_writes_flag_and_never_waits_or_kills(self, tmp_path):
        res, job, saved, kill = _run_batch(tmp_path, keep_open=True, alive=True)
        assert saved["keep_open"] is True
        assert job["keep_open"] is True
        assert res["ok"] is True
        assert res["runner"]["status"] == "ok"
        assert res["runner"]["keep_open"] is True
        kill.assert_not_called()
        job_data = os.path.join(tmp_path, "ps", "job_data.jsx")
        with open(job_data, encoding="utf-8") as f:
            assert '"keep_open": true' in f.read()

    def test_keep_open_false_writes_flag_and_keeps_clean_exit(self, tmp_path):
        res, job, saved, kill = _run_batch(tmp_path, keep_open=False, alive=False)
        assert saved["keep_open"] is False
        assert job["keep_open"] is False
        assert res["runner"]["keep_open"] is False
        assert res["runner"]["clean_exit"] is True
        kill.assert_not_called()

    def test_keep_open_false_still_kills_own_pid_on_grace_timeout(self, tmp_path):
        res, _, saved, kill = _run_batch(tmp_path, keep_open=False, alive=True,
                                         exit_grace_s=0.05)
        assert saved["keep_open"] is False
        assert res["runner"]["clean_exit"] is False
        kill.assert_called()

    def test_autodetect_uses_is_photoshop_running(self, tmp_path):
        with mock.patch.object(PB, "is_photoshop_running", return_value=True) as run:
            _, job, saved, _ = _run_batch(tmp_path, keep_open=None, alive=True)
        run.assert_called_once()
        assert saved["keep_open"] is True
        assert job["keep_open"] is True

    @pytest.mark.parametrize("stub_rc", [0, 1])
    def test_warm_handoff_stub_exit_waits_for_sentinel(self, tmp_path, stub_rc):
        """En Windows el stub de Photoshop.exe entrega el .jsx a la instancia
        ya abierta y sale al instante (con 0 o distinto de 0): el runner debe
        esperar el centinela mientras la instancia preexistente siga viva."""
        import threading
        import time as _time

        out_dir = str(tmp_path)
        sentinel = os.path.join(out_dir, "ps_batch_result.json")

        class _StubProc:
            pid = 9876
            def poll(self):
                return stub_rc  # stub sale al instante tras pasar el .jsx

        def fake_popen(cmd, **kwargs):
            def delayed_write():
                _time.sleep(0.25)
                with open(sentinel, "w", encoding="utf-8") as f:
                    json.dump({"ok": True, "stages": {"warm": True}}, f)
            threading.Thread(target=delayed_write, daemon=True).start()
            return _StubProc()

        job = {"source": "C:/fake/carta.tif", "actions": {}}
        with mock.patch.object(PB.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(PB, "ps_pids", return_value=[12432]), \
                mock.patch.object(PB, "dismiss_safe_dialogs", return_value=[]), \
                mock.patch.object(PB, "_kill_tree") as kill:
            res = PB.run_batch_job(
                job, out_dir, timeout_s=5, keep_open=True,
                exe="C:/fake/Photoshop.exe", exit_grace_s=0.05)
        assert res["ok"] is True
        assert res["runner"]["status"] == "ok"
        assert res["stages"]["warm"] is True
        kill.assert_not_called()


class TestBatchUpdateJsxKeepOpen:
    @classmethod
    def setup_class(cls):
        with open(JSX_PATH, encoding="utf-8") as f:
            cls.src = f.read()
        cls.helpers = _jsx_helpers()
        cls.stripped = cls.helpers._strip_js_comments_and_strings(cls.src)

    def test_es3_syntax_valid(self):
        errs = self.helpers._check_balanced_delimiters(self.stripped)
        assert errs == [], f"Delimitadores desbalanceados: {errs}"
        assert not re.search(r"\blet\b", self.stripped)
        assert not re.search(r"\bconst\b", self.stripped)
        assert "=>" not in self.stripped
        assert not re.search(r",\s*[}\]]", self.stripped)

    def test_node_parses_the_jsx(self, tmp_path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node no disponible")
        # node rechaza la extension .jsx: se valida una copia con extension .js
        js_copy = tmp_path / "batch_update.js"
        shutil.copyfile(JSX_PATH, js_copy)
        proc = subprocess.run([node, "--check", str(js_copy)],
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    def test_keep_open_guards_the_quit(self):
        guard = self.src.find("if (JOB.keep_open === true)")
        quit_idx = self.src.find('executeAction(charIDToTypeID("quit")')
        assert guard != -1, "falta el guard JOB.keep_open === true"
        assert quit_idx > guard, "quit debe vivir despues del guard"
        assert "else" in self.src[guard:quit_idx]
        assert self.src.count('charIDToTypeID("quit")') == 1
        assert "Photoshop queda abierto (keep_open=true)" in self.src
        # el centinela se escribe antes de decidir si se sale
        assert self.src.find("try { writeResult(); }") < quit_idx

    def test_only_closes_the_document_opened_by_the_job(self):
        guard = self.src.find("if (doc && openedByJob)")
        close_idx = self.src.find("doc.close(SaveOptions.DONOTSAVECHANGES)")
        assert guard != -1, "el cierre debe exigir doc && openedByJob"
        assert close_idx > guard
        assert self.src.count("doc.close(SaveOptions.DONOTSAVECHANGES)") == 1

    def test_already_open_master_is_worked_on_a_temp_copy(self):
        assert "app.documents" in self.src
        assert "fullName.fsName" in self.src
        assert "findOpenDocumentByPath(JOB.source)" in self.src
        assert "_tmp_open_src.tif" in self.src
        assert ".copy(tmpOpenFile)" in self.src
        assert "app.open(new File(openSrc))" in self.src
        assert "app.open(new File(JOB.source))" not in self.src
        assert "tmpCleanup.remove()" in self.src
