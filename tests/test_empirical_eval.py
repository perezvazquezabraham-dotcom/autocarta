"""Pruebas del Sistema de Evaluacion Empirica (tools/empirical_eval, solo dev).

Todo corre en ``tmp_path``: nunca se toca ``01_AUTOCARTA_APP`` ni
``02_CARTAS`` (la copia real, si la dimension visual la busca, se cortocircuita
con un monkeypatch del buscador y se evalua solo la carta sintetica).
"""
from __future__ import annotations

import copy
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.empirical_eval.cases import build_synthetic_card_fixture, resolve_real_app_targets  # noqa: E402
from tools.empirical_eval.compare import compare_runs  # noqa: E402
from tools.empirical_eval.dims import visual as visual_mod  # noqa: E402
from tools.empirical_eval.dims.excel import run_excel_eval  # noqa: E402
from tools.empirical_eval.dims.perf import run_perf_eval  # noqa: E402
from tools.empirical_eval.dims.visual import run_visual_eval  # noqa: E402
from tools.empirical_eval.report import write_comparison_reports, write_run_reports  # noqa: E402
from tools.empirical_eval.schema import (  # noqa: E402
    SCHEMA_VERSION,
    atomic_write_json,
    compute_total_score,
    rel_path,
    validate_run_payload,
)

_DRIVE_RE = re.compile(r"[A-Za-z]:\\")


def _assert_no_abs_paths(text: str) -> None:
    assert "C:\\" not in text
    assert "F:\\" not in text
    assert not _DRIVE_RE.search(text), text[:400]


def _make_run(
    run_id: str = "run_base",
    *,
    visual_score: float = 100,
    excel_score: float = 90,
    perf_score: float = 80,
    visual_metrics: dict | None = None,
    excel_metrics: dict | None = None,
    perf_metrics: dict | None = None,
    critical: list[str] | None = None,
    artifacts: list[str] | None = None,
    visual_summary: str = "ok",
) -> dict:
    """Payload canonico de corrida (el mismo contrato que valida schema)."""
    dims = {
        "visual": {
            "name": "visual", "ok": True, "score": visual_score, "summary": "",
            "critical_failures": [],
            "metrics": visual_metrics or {"diff_px_outside": 0, "corrupted_px": 0},
            "cases": [{
                "name": "synthetic_export_300dpi", "ok": True,
                "summary": visual_summary, "failures": [], "metrics": {},
                "artifacts": artifacts if artifacts is not None else ["artifacts/visual.png"],
            }],
        },
        "excel": {
            "name": "excel", "ok": True, "score": excel_score, "summary": "",
            "critical_failures": list(critical or []),
            "metrics": excel_metrics or {
                "price_errors": 0, "precision": 1.0, "recall": 1.0, "f1": 1.0,
            },
            "cases": [],
        },
        "perf": {
            "name": "perf", "ok": True, "score": perf_score, "summary": "",
            "critical_failures": [],
            "metrics": perf_metrics or {
                "startup_import_ms_median": 100.0, "peak_ws_mib_max": 500.0,
            },
            "cases": [],
        },
    }
    return {
        "schema": SCHEMA_VERSION,
        "run_id": run_id,
        "version": "1.23.4",
        "tier": "fast",
        "ok": True,
        "dims": dims,
        "scores": compute_total_score(dims),
    }


# ---------------------------------------------------------------------------
# 1. schema.py
# ---------------------------------------------------------------------------

class TestSchema:
    def test_compute_total_score_todas_las_dims(self):
        scores = compute_total_score({
            "visual": {"score": 100},
            "excel": {"score": 50},
            "perf": {"score": 0},
        })
        # 0.40*100 + 0.35*50 + 0.25*0 = 57.5
        assert scores == {"visual": 100.0, "excel": 50.0, "perf": 0.0, "total": 57.5}

    def test_compute_total_score_subconjunto_renormalizado(self):
        scores = compute_total_score({
            "visual": {"score": 100},
            "excel": {"score": 50},
        })
        # (0.40*100 + 0.35*50) / 0.75 = 76.67, no 57.5 (sin renormalizar bajaria)
        assert scores["total"] == 76.67
        solo_excel = compute_total_score({"excel": {"score": 80}})
        assert solo_excel == {"excel": 80.0, "total": 80.0}

    def test_compute_total_score_sin_scores(self):
        assert compute_total_score({}) == {"total": 0.0}
        assert compute_total_score(
            {"visual": {"score": None}, "excel": {}, "perf": {"score": True}}
        ) == {"total": 0.0}

    def test_validate_run_payload(self):
        assert validate_run_payload(_make_run()) == []
        errores = validate_run_payload({})
        for clave in ("schema", "run_id", "version", "dims", "scores"):
            assert any(clave in e for e in errores), errores
        mal = _make_run()
        mal["dims"] = []
        mal["scores"] = "no-es-objeto"
        errores = validate_run_payload(mal)
        assert any("dims" in e for e in errores)
        assert any("scores" in e for e in errores)
        assert validate_run_payload(["no", "es", "dict"]) == ["payload no es un objeto JSON"]

    def test_rel_path_no_filtra_unidad_ni_usuario(self, tmp_path):
        assert rel_path(Path("a/b.png")) == "a/b.png"
        assert rel_path(Path("./a/b.png")) == "a/b.png"
        dentro = rel_path(tmp_path / "sub" / "f.png", tmp_path)
        assert dentro == "sub/f.png"
        assert "\\" not in dentro
        assert not Path(dentro).is_absolute()
        assert "perez" not in dentro.lower()
        del_repo = rel_path(ROOT / "tools" / "empirical_eval" / "schema.py")
        assert del_repo == "tools/empirical_eval/schema.py"

    @pytest.mark.skipif(sys.platform != "win32", reason="rutas de otro disco: solo Windows")
    def test_rel_path_otra_unidad_queda_solo_el_nombre(self, tmp_path):
        resultado = rel_path(Path(r"Z:\Users\perez\secreto\f.png"), tmp_path)
        assert resultado == "f.png"

    def test_atomic_write_json_roundtrip_y_sobreescribe(self, tmp_path):
        destino = tmp_path / "anidado" / "run.json"
        atomic_write_json(destino, {"carta": "áéñ", "n": 1})
        assert json.loads(destino.read_text(encoding="utf-8")) == {"carta": "áéñ", "n": 1}
        atomic_write_json(destino, {"carta": "otra", "n": 2})
        assert json.loads(destino.read_text(encoding="utf-8"))["n"] == 2
        assert list(destino.parent.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# 2. cases.py
# ---------------------------------------------------------------------------

class TestCases:
    def test_build_synthetic_card_fixture_es_valido(self, tmp_path):
        fx = build_synthetic_card_fixture(tmp_path / "fx")
        manifest_path = Path(fx["manifest_path"])
        db_path = Path(fx["db_path"])
        assert manifest_path.is_file() and db_path.is_file()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest == fx["manifest"]
        # Manifest portable: cero rutas de la maquina que lo creo.
        crudo = manifest_path.read_text(encoding="utf-8")
        assert str(tmp_path) not in crudo
        _assert_no_abs_paths(crudo)

        pagina = manifest["pages"][0]
        assert len(pagina["price_layers"]) == 3
        for capa in pagina["price_layers"]:
            for slot in capa["slots"]:
                assert slot["status"] == "auto_matched"
        assert len(fx["products"]) == 3

        with Image.open(fx["background_path"]) as fondo:
            assert fondo.format == "PNG"
            assert fondo.size == (fx["width"], fx["height"])
        with Image.open(fx["background_cmyk_path"]) as fondo_tif:
            assert fondo_tif.format == "TIFF"

        conn = sqlite3.connect("file:%s?mode=ro" % db_path.resolve().as_posix(), uri=True)
        try:
            fila = conn.execute(
                "SELECT id, rel_path FROM templates WHERE id = ?", (fx["template_id"],)
            ).fetchone()
            assert fila == (fx["template_id"], "compiled/manifest.json")
            slots = conn.execute(
                "SELECT COUNT(DISTINCT product_id) FROM blueprint_slots"
                " WHERE template_id = ? AND status = 'auto_matched'",
                (fx["template_id"],),
            ).fetchone()[0]
            assert slots == 3
            precios = conn.execute("SELECT COUNT(*) FROM product_prices").fetchone()[0]
            assert precios == 3
        finally:
            conn.close()

    def test_resolve_real_app_targets_descubre_sin_ids_fijos(self, tmp_path):
        fx = build_synthetic_card_fixture(tmp_path / "ws")
        assert resolve_real_app_targets(tmp_path / "vacio") == []

        targets = resolve_real_app_targets(tmp_path / "ws")
        assert len(targets) == 1
        target = targets[0]
        # Los IDs salen de la DB recien creada, no de constantes del codigo.
        assert target["template_id"] == fx["template_id"]
        assert target["brand_id"] == fx["brand_id"]
        assert target["variant_id"] == fx["variant_id"]
        assert target["brand_code"] == fx["brand_code"]
        assert target["category_code"] == fx["menu_type"]
        assert target["page_slug"] == fx["page_slug"]
        manifest = Path(target["manifest_path"])
        assert manifest.name == "manifest.json" and manifest.parent.name == "compiled"
        assert {int(i) for i in target["sample_price_ids"]} == {
            p["price_id"] for p in fx["products"]
        }
        # Tambien descubre pasando la ruta de la DB directamente.
        por_db = resolve_real_app_targets(Path(fx["db_path"]))
        assert [t["template_id"] for t in por_db] == [fx["template_id"]]


# ---------------------------------------------------------------------------
# 3-5. dims/*
# ---------------------------------------------------------------------------

class TestVisualDim:
    def test_run_visual_eval_fast_sintetico(self, tmp_path, monkeypatch):
        # Hermetico: sin app local, solo la carta sintetica de tmp_path.
        monkeypatch.setattr(visual_mod, "_find_app_source", lambda app_dir=None: None)
        result = run_visual_eval(tmp_path, tier="fast")
        assert result["ok"] is True, result["cases"]
        assert result["metrics"]["diff_px_outside"] == 0
        assert result["metrics"]["corrupted_px"] == 0
        pngs = [
            a for caso in result["cases"] for a in caso.get("artifacts", [])
            if str(a).lower().endswith(".png")
        ]
        assert pngs, result["cases"]
        for rel in pngs:
            assert not Path(rel).is_absolute()
            _assert_no_abs_paths(str(rel))
            assert (tmp_path / rel).is_file(), rel


class TestExcelDim:
    def test_run_excel_eval_fast(self, tmp_path):
        result = run_excel_eval(tmp_path, tier="fast")
        assert result["ok"] is True, result["summary"]
        metrics = result["metrics"]
        assert metrics["price_errors"] == 0
        for clave in ("precision", "recall", "f1"):
            assert clave in metrics
            assert 0.0 <= float(metrics[clave]) <= 1.0
        p, r, f1 = (float(metrics[c]) for c in ("precision", "recall", "f1"))
        if p + r > 0:
            assert f1 == pytest.approx(2 * p * r / (p + r), abs=0.01)


class TestPerfDim:
    def test_run_perf_eval_fast_en_subproceso(self, tmp_path):
        result = run_perf_eval(tmp_path, tier="fast", repeats=1)
        assert result["ok"] is True, result["cases"]
        metrics = result["metrics"]
        assert metrics["startup_import_ms_median"] > 0
        assert metrics["peak_ws_mib_max"] > 0
        casos = {c["name"]: c for c in result["cases"]}
        # Medido en subproceso aislado: corrio workers y trajo su pico de RAM.
        assert casos["startup_import"]["metrics"]["startup_runs"] >= 1
        assert casos["peak_memory"]["metrics"]["peak_ws_mib_max"] > 0
        assert casos["peak_memory"]["metrics"]["peak_workers"] >= 1


# ---------------------------------------------------------------------------
# 6. compare.py
# ---------------------------------------------------------------------------

class TestCompare:
    def test_mismo_run_vs_mismo_run_unchanged(self):
        base = _make_run()
        comp = compare_runs(base, copy.deepcopy(base))
        assert comp["overall_verdict"] == "unchanged"
        assert comp["has_regression"] is False

    def test_nuevo_fallo_critico_regressed(self):
        comp = compare_runs(_make_run(), _make_run(
            "run_cand", critical=["fallo critico nuevo de Excel"]))
        assert comp["overall_verdict"] == "regressed"
        assert comp["has_regression"] is True

    def test_diff_px_outside_de_0_a_5_regressed(self):
        cand = _make_run("run_cand", visual_metrics={
            "diff_px_outside": 5, "corrupted_px": 0})
        comp = compare_runs(_make_run(), cand)
        assert comp["overall_verdict"] == "regressed"
        assert comp["has_regression"] is True

    def test_ruido_perf_3_porciento_unchanged(self):
        cand = _make_run("run_cand", perf_metrics={
            "startup_import_ms_median": 103.0, "peak_ws_mib_max": 485.0})
        comp = compare_runs(_make_run(), cand)
        assert comp["overall_verdict"] == "unchanged"
        assert comp["has_regression"] is False

    def test_degradacion_perf_mayor_15_porciento_regressed(self):
        cand = _make_run("run_cand", perf_metrics={
            "startup_import_ms_median": 120.0, "peak_ws_mib_max": 500.0})
        comp = compare_runs(_make_run(), cand)
        assert comp["overall_verdict"] == "regressed"
        assert comp["has_regression"] is True

    def test_perf_sobre_presupuesto_regressed(self):
        # +8.3%: dentro de la banda de ruido de 15%, pero 260 > presupuesto 250.
        base = _make_run(perf_metrics={
            "startup_import_ms_median": 240.0, "peak_ws_mib_max": 500.0})
        cand = _make_run("run_cand", perf_metrics={
            "startup_import_ms_median": 260.0, "peak_ws_mib_max": 500.0})
        comp = compare_runs(base, cand)
        assert comp["overall_verdict"] == "regressed"
        assert comp["has_regression"] is True

    def test_mejora_de_score_sin_regresiones_improved(self):
        base = _make_run(visual_score=80, excel_score=80, perf_score=80)
        cand = _make_run("run_cand", visual_score=90, excel_score=95, perf_score=90)
        comp = compare_runs(base, cand)
        assert comp["score_deltas"]["total"]["delta_abs"] > 2
        assert comp["overall_verdict"] == "improved"
        assert comp["has_regression"] is False


# ---------------------------------------------------------------------------
# 7. report.py
# ---------------------------------------------------------------------------

class TestReport:
    def test_write_reports_generan_todo_y_escapan_html(self, tmp_path):
        run_data = _make_run(
            "run<script>alert(1)</script>",
            visual_summary="detalle <script>alert(2)</script>",
        )
        comp = compare_runs(
            _make_run("run_base"),
            _make_run("run_cand", critical=["fallo <script>alert(3)</script>"]),
        )
        paths = write_run_reports(tmp_path / "run", run_data, comp)
        assert {p.name for p in paths.values()} == {
            "run.json", "EVAL_REPORT.md", "EVAL_REPORT.html"}
        cmp_paths = write_comparison_reports(tmp_path / "cmp", comp)
        assert {p.name for p in cmp_paths.values()} == {
            "comparison.json", "COMPARE_REPORT.md", "COMPARE_REPORT.html"}

        textos = {}
        for nombre in ("run.json", "EVAL_REPORT.md", "EVAL_REPORT.html"):
            textos[nombre] = (tmp_path / "run" / nombre).read_text(encoding="utf-8")
            assert textos[nombre].strip()
        for nombre in ("comparison.json", "COMPARE_REPORT.md", "COMPARE_REPORT.html"):
            textos[nombre] = (tmp_path / "cmp" / nombre).read_text(encoding="utf-8")
            assert textos[nombre].strip()
        for texto in textos.values():
            _assert_no_abs_paths(texto)

        for nombre in ("EVAL_REPORT.html", "COMPARE_REPORT.html"):
            assert "<script>alert" not in textos[nombre], nombre
            assert "&lt;script&gt;" in textos[nombre], nombre

        guardado = json.loads(textos["run.json"])
        assert validate_run_payload(guardado) == []
        comparacion = json.loads(textos["comparison.json"])
        assert comparacion["overall_verdict"] == "regressed"
        assert comparacion["has_regression"] is True

    def test_write_run_reports_quita_rutas_absolutas_de_maquina(self, tmp_path):
        run_data = _make_run(
            artifacts=[r"F:\Descargas\Documentos\03-Auto-Carta\secreto\visual.png"],
            visual_metrics={
                "diff_px_outside": 0, "corrupted_px": 0,
                "muestra": r"C:\Users\perez\secreto\secreto.png",
            },
        )
        write_run_reports(tmp_path / "run", run_data)
        for nombre in ("run.json", "EVAL_REPORT.md", "EVAL_REPORT.html"):
            texto = (tmp_path / "run" / nombre).read_text(encoding="utf-8")
            _assert_no_abs_paths(texto)
        assert "visual.png" in (tmp_path / "run" / "run.json").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 8. cli.py (subproceso real: python -m tools.empirical_eval)
# ---------------------------------------------------------------------------

def _run_cli(*args: str) -> subprocess.CompletedProcess:
    kwargs: dict = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        [sys.executable, "-m", "tools.empirical_eval", *args],
        cwd=str(ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=180, **kwargs,
    )


class TestCli:
    def test_cli_run_excel_fast_sale_0(self, tmp_path):
        run_dir = tmp_path / "corrida_excel"
        proc = _run_cli(
            "run", "--dims", "excel", "--tier", "fast", "--out-dir", str(run_dir))
        assert proc.returncode == 0, proc.stdout + proc.stderr
        payload = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        assert validate_run_payload(payload) == []
        assert payload["dims"]["excel"]["ok"] is True
        assert "total" in payload["scores"]

    def test_cli_compare_con_regresion_sale_1(self, tmp_path):
        base_path = tmp_path / "base.json"
        cand_path = tmp_path / "cand.json"
        atomic_write_json(base_path, _make_run("run_base"))
        atomic_write_json(cand_path, _make_run(
            "run_cand", visual_metrics={"diff_px_outside": 5, "corrupted_px": 0}))
        out_dir = tmp_path / "cmp"
        proc = _run_cli("compare", str(base_path), str(cand_path), "--out", str(out_dir))
        assert proc.returncode == 1, proc.stdout + proc.stderr
        comp = json.loads((out_dir / "comparison.json").read_text(encoding="utf-8"))
        assert comp["overall_verdict"] == "regressed"
        assert comp["has_regression"] is True
        assert (out_dir / "COMPARE_REPORT.html").is_file()

    def test_cli_list_muestra_las_corridas(self, tmp_path):
        run_json = tmp_path / "runs" / "run_empirica_1" / "run.json"
        payload = _make_run("run_empirica_1")
        payload["version"] = "9.9.9"
        atomic_write_json(run_json, payload)
        proc = _run_cli("list", "--root", str(run_json.parent.parent))
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "run_empirica_1" in proc.stdout
        assert "9.9.9" in proc.stdout
