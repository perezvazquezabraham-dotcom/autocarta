"""Ola 3B / R4: higiene e identidad de trabajos Photoshop.

1. ``batch_update.jsx`` guarda ``displayDialogs``/``rulerUnits`` del usuario
   y los restaura siempre en un ``finally`` ES3 (sin tocar el cierre del
   documento ni la sesion abierta).
2. ``photoshop_bridge`` inyecta un ``job_id`` unico por ejecucion; el JSX lo
   devuelve en el centinela y el polling rechaza un centinela tardio de otro
   job (``stale_job_id_ignored``), aceptando centinelas sin ``job_id``
   (compatibilidad con mocks/JSX viejos).
3. Timeout con ``keep_open=True``: nunca se mata el Photoshop del usuario y
   el centinela sintetico lleva el ``job_id`` actual + ``timed_out=True``.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from unittest import mock

import pytest

from autocarta.engines import photoshop_bridge as PB

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JSX_PATH = os.path.join(ROOT, "autocarta", "engines", "jsx", "batch_update.jsx")


def _jsx() -> str:
    with open(JSX_PATH, encoding="utf-8") as fh:
        return fh.read()


def _jsx_helpers():
    spec = importlib.util.spec_from_file_location(
        "jsx_font_fix_helpers", os.path.join(ROOT, "tests", "test_jsx_font_fix.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- #
# batch_update.jsx: restauracion de preferencias + eco de job_id              #
# --------------------------------------------------------------------------- #
class TestBatchJsxHygiene:
    @classmethod
    def setup_class(cls):
        cls.src = _jsx()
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
        js_copy = tmp_path / "batch_update.js"
        shutil.copyfile(JSX_PATH, js_copy)
        proc = subprocess.run([node, "--check", str(js_copy)],
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    def test_saves_previous_preferences_before_overwriting(self):
        assert self.src.index("__prevDisplayDialogs = app.displayDialogs") \
            < self.src.index("app.displayDialogs = DialogModes.NO")
        assert self.src.index("__prevRulerUnits = app.preferences.rulerUnits") \
            < self.src.index("app.preferences.rulerUnits = Units.PIXELS")

    def test_finally_restores_both_preferences_defensively(self):
        main = self.src.split("// MAIN", 1)[1]
        fin = main.index("} finally {")
        assert main.index("app.displayDialogs = __prevDisplayDialogs") > fin
        assert main.index("app.preferences.rulerUnits = __prevRulerUnits") > fin
        block = main[fin:fin + 800]
        assert block.count("try {") >= 2 and "catch" in block, \
            "cada restauracion va en su propio try/catch defensivo"
        # la restauracion no altera el cierre del documento abierto por el job
        assert main.index("if (doc && openedByJob)") > fin

    def test_finally_restores_ruler_and_close_before_display_dialogs(self):
        # PS 2024: cambiar rulerUnits con DialogModes.ALL abre el modal
        # "Preferencias" y cuelga el lote antes del centinela. El orden en
        # el finally debe ser rulerUnits -> doc.close -> displayDialogs.
        main = self.src.split("// MAIN", 1)[1]
        fin = main.index("} finally {")
        tail = main[fin:]
        assert tail.index("app.preferences.rulerUnits = __prevRulerUnits") \
            < tail.index("app.displayDialogs = __prevDisplayDialogs")
        assert tail.index("doc.close(SaveOptions.DONOTSAVECHANGES)") \
            < tail.index("app.displayDialogs = __prevDisplayDialogs")

    def test_job_id_echoed_when_writing_sentinel(self):
        result_init = self.src.split("var RESULT = {", 1)[1].split("};", 1)[0]
        assert "job_id" in result_init
        assert "RESULT.job_id = JOB.job_id" in self.src
        # el eco ocurre en writeResult, unico escritor del centinela
        assert self.src.index("RESULT.job_id = JOB.job_id") \
            < self.src.index("try { writeResult(); }")


# --------------------------------------------------------------------------- #
# _read_json_when_ready: identidad del centinela                              #
# --------------------------------------------------------------------------- #
class TestReadJsonJobId:
    def _write(self, tmp_path, payload):
        path = tmp_path / "ps_batch_result.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def test_accepts_matching_job_id(self, tmp_path):
        path = self._write(tmp_path, {"ok": True, "job_id": "job-1"})
        assert PB._read_json_when_ready(path, "job-1") == {"ok": True, "job_id": "job-1"}

    def test_rejects_stale_job_id_and_logs(self, tmp_path, caplog):
        path = self._write(tmp_path, {"ok": True, "job_id": "trabajo-viejo"})
        with caplog.at_level(logging.WARNING):
            assert PB._read_json_when_ready(path, "trabajo-nuevo") is None
        assert "stale_job_id_ignored" in caplog.text
        assert "trabajo-viejo" in caplog.text

    def test_accepts_sentinel_without_job_id_for_compatibility(self, tmp_path):
        path = self._write(tmp_path, {"ok": True})
        assert PB._read_json_when_ready(path, "job-cualquiera") == {"ok": True}

    def test_without_expected_accepts_any_job_id(self, tmp_path):
        path = self._write(tmp_path, {"ok": True, "job_id": "otro"})
        assert PB._read_json_when_ready(path)["job_id"] == "otro"


# --------------------------------------------------------------------------- #
# run_batch_job: inyeccion, rechazo de tardios y timeout con keep_open        #
# --------------------------------------------------------------------------- #
class _FakeProc:
    pid = 4321

    def __init__(self, alive):
        self._alive = alive

    def poll(self):
        return None if self._alive else 0


def _run_batch(tmp_path, job, on_start, keep_open=True, alive=True, timeout_s=5):
    out_dir = str(tmp_path)

    def fake_popen(cmd, **kwargs):
        on_start(out_dir)
        return _FakeProc(alive)

    with mock.patch.object(PB.subprocess, "Popen", side_effect=fake_popen), \
            mock.patch.object(PB, "ps_pids", return_value=[]), \
            mock.patch.object(PB, "dismiss_safe_dialogs", return_value=[]), \
            mock.patch.object(PB, "_kill_tree") as kill:
        res = PB.run_batch_job(job, out_dir, timeout_s=timeout_s,
                               keep_open=keep_open, exe="C:/fake/Photoshop.exe",
                               exit_grace_s=0.05)
    saved = json.loads((tmp_path / "ps" / "ps_batch_job.json").read_text(encoding="utf-8"))
    return res, saved, kill


def _sentinel_path(out_dir):
    return os.path.join(out_dir, "ps_batch_result.json")


def _write_sentinel(out_dir, payload):
    with open(_sentinel_path(out_dir), "w", encoding="utf-8") as f:
        json.dump(payload, f)


def _job_id_from_job_data(out_dir):
    text = (open(os.path.join(out_dir, "ps", "job_data.jsx"), encoding="utf-8")
            .read())
    return json.loads(text.split("=", 1)[1].strip().rstrip(";"))["job_id"]


class TestRunBatchJobId:
    def test_injects_unique_job_id_into_job_and_sentinel(self, tmp_path):
        def on_start(out_dir):
            _write_sentinel(out_dir, {"ok": True,
                                      "job_id": _job_id_from_job_data(out_dir),
                                      "stages": {}})

        job = {"source": "C:/fake/carta.tif", "actions": {}}
        res, saved, kill = _run_batch(tmp_path, job, on_start)
        assert res["ok"] is True
        assert job["job_id"] and len(job["job_id"]) >= 32
        assert saved["job_id"] == job["job_id"]
        assert res["job_id"] == job["job_id"]
        assert res["runner"]["job_id"] == job["job_id"]
        assert res["runner"]["stale_job_id_ignored"] is False
        kill.assert_not_called()

    def test_preserves_explicit_job_id(self, tmp_path):
        def on_start(out_dir):
            _write_sentinel(out_dir, {"ok": True, "job_id": "fijo-123", "stages": {}})

        job = {"source": "C:/fake/carta.tif", "actions": {}, "job_id": "fijo-123"}
        res, saved, _ = _run_batch(tmp_path, job, on_start)
        assert job["job_id"] == "fijo-123"
        assert saved["job_id"] == "fijo-123"
        assert res["job_id"] == "fijo-123"

    def test_rejects_late_sentinel_from_previous_job(self, tmp_path, caplog):
        def on_start(out_dir):
            _write_sentinel(out_dir, {"ok": True, "job_id": "trabajo-anterior",
                                      "stages": {"stale": True}})

            def write_real():
                time.sleep(0.35)
                _write_sentinel(out_dir, {"ok": True, "job_id": "job-actual",
                                          "stages": {"real": True}})

            threading.Thread(target=write_real, daemon=True).start()

        job = {"source": "C:/fake/carta.tif", "actions": {}, "job_id": "job-actual"}
        with caplog.at_level(logging.WARNING):
            res, _, kill = _run_batch(tmp_path, job, on_start)
        assert res["ok"] is True
        assert res["stages"] == {"real": True}, "nunca aceptar el centinela tardio"
        assert res["runner"]["stale_job_id_ignored"] is True
        assert "stale_job_id_ignored" in caplog.text
        kill.assert_not_called()

    def test_timeout_keep_open_synthetic_sentinel_never_kills(self, tmp_path):
        def on_start(out_dir):
            pass  # el JSX tardio nunca escribe durante este job

        job = {"source": "C:/fake/carta.tif", "actions": {}}
        res, saved, kill = _run_batch(tmp_path, job, on_start, timeout_s=0.3)
        assert res["runner"]["status"] == "timeout"
        assert res.get("error")
        kill.assert_not_called()  # regla de oro: no matar el Photoshop del usuario
        synth = json.loads((tmp_path / "ps_batch_result.json").read_text(encoding="utf-8"))
        assert synth["job_id"] == job["job_id"] == saved["job_id"]
        assert synth["timed_out"] is True
        assert synth["ok"] is False
        assert res["job_id"] == synth["job_id"]
