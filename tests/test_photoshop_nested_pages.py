"""v1.3.1: paginas anidadas en Photoshop y filtrado limpio de ``identify_pages``.

Cubre:
- ``identify_pages`` descarta carpetas sueltas ("Desayunos ") cuando ya hay
  grupos ``Pag N`` en la raiz.
- ``identify_pages`` encuentra paginas un nivel abajo (Bebidas Impares/Pares).
- ``identify_pages`` mantiene el fallback Frente/Reverso.
- ``build_edit_job`` respeta ``page_folders`` de ``metadata_json``.
- ``batch_update.jsx`` es ES3 y usa ``collectPageSets`` (nivel 0 + nivel 1).
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest

from autocarta.exporter import photoshop_exporter as PE
from autocarta.exporter import template_compiler as TC

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JSX_PATH = os.path.join(ROOT, "autocarta", "engines", "jsx", "batch_update.jsx")

_spec = importlib.util.spec_from_file_location(
    "jsx_font_fix_helpers", os.path.join(ROOT, "tests", "test_jsx_font_fix.py"))
_helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helpers)


def _group(name, path, visible=False):
    return {"name": name, "path": path, "visible": visible}


def _desayunos_inspect():
    groups = [_group("Desayunos ", "Desayunos ", False)]
    groups += [_group("Pag %d" % n, "Pag %d" % n, False) for n in (1, 3, 5, 7, 9)]
    return {"file": "C:/fake/desayunos.tif", "groups": groups, "layers": []}


def _bebidas_inspect():
    groups = [
        _group("Bebidas (Impares)", "Bebidas (Impares)", False),
        _group("Bebidas (Pares)", "Bebidas (Pares)", False),
        _group("Pag 11", "Bebidas (Impares) / Pag 11", False),
        _group("Pag 13", "Bebidas (Impares) / Pag 13", False),
        _group("Pag 12", "Bebidas (Pares) / Pag 12", False),
        _group("Pag 14", "Bebidas (Pares) / Pag 14", False),
    ]
    return {"file": "C:/fake/bebidas.tif", "groups": groups, "layers": []}


def _faces_inspect():
    groups = [_group("Frente", "Frente", True), _group("Reverso", "Reverso", True)]
    return {"file": "C:/fake/faces.tif", "groups": groups, "layers": []}


def _fn_body(src, name):
    start = src.index("function %s(" % name)
    nxt = src.find("\nfunction ", start + 1)
    return src[start:nxt if nxt != -1 else len(src)]


class TestIdentifyPages(unittest.TestCase):
    def test_desayunos_drops_loose_folder(self):
        self.assertEqual(TC.identify_pages(_desayunos_inspect()),
                         ["Pag 1", "Pag 3", "Pag 5", "Pag 7", "Pag 9"])

    def test_bebidas_nested_pages(self):
        self.assertEqual(TC.identify_pages(_bebidas_inspect()),
                         ["Pag 11", "Pag 12", "Pag 13", "Pag 14"])

    def test_faces_fallback_intact(self):
        self.assertEqual(TC.identify_pages(_faces_inspect()), ["Frente", "Reverso"])


class TestBuildEditJobPageFolders(unittest.TestCase):
    def _inspect(self):
        return {
            "file": "C:/fake/carta.tif",
            "groups": [_group("Pag 1", "Pag 1", True),
                       _group("Pag 2", "Pag 2", False),
                       _group("Fondo", "Fondo", True)],
            "layers": [],
        }

    def test_metadata_page_folders_respected(self):
        bp = {"template": {"id": 1, "metadata_json": {"page_folders": ["Pag 2"]}},
              "slots": []}
        with tempfile.TemporaryDirectory() as tmp:
            job = PE.build_edit_job(self._inspect(), bp, {"ready_updates": []},
                                    tmp, os.path.join(tmp, "compiled"),
                                    installed_fonts={"fonts": []})
        self.assertEqual([p["name"] for p in job["pages"]], ["Pag 2"])

    def test_without_page_folders_drops_loose_folder(self):
        bp = {"template": {"id": 1, "metadata_json": {}}, "slots": []}
        with tempfile.TemporaryDirectory() as tmp:
            job = PE.build_edit_job(self._inspect(), bp, {"ready_updates": []},
                                    tmp, os.path.join(tmp, "compiled"),
                                    installed_fonts={"fonts": []})
        self.assertEqual([p["name"] for p in job["pages"]], ["Pag 1", "Pag 2"])


class TestBatchUpdateNestedSupport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(JSX_PATH, encoding="utf-8") as f:
            cls.src = f.read()
        cls.stripped = _helpers._strip_js_comments_and_strings(cls.src)

    def test_es3_strict(self):
        self.assertNotRegex(self.stripped, r"\blet\b")
        self.assertNotRegex(self.stripped, r"\bconst\b")
        self.assertNotIn("=>", self.stripped)
        self.assertNotRegex(self.stripped, r",\s*[}\]]")

    def test_collect_page_sets_used(self):
        self.assertIn("function collectPageSets(", self.src)
        for fn in ("showOnlyPage", "setPageVisible"):
            self.assertIn("collectPageSets(", _fn_body(self.src, fn), fn)

    def test_snapshot_restore_level_one(self):
        snap = _fn_body(self.src, "snapshotTopVisibility")
        restore = _fn_body(self.src, "restoreTopVisibility")
        self.assertIn("subs", snap)
        self.assertIn("LayerSet", snap)
        self.assertIn("isPageName", snap)
        self.assertIn("subs", restore)
        self.assertIn("LayerSet", restore)

    def test_resolve_container_and_leaf_handles_slash_in_layer_name(self):
        self.assertIn("function resolveContainerAndLeaf(", self.src)
        self.assertIn("function resolveContainersAndLeaf(", self.src)

        resolver = _fn_body(self.src, "resolveContainersAndLeaf")
        self.assertIn('String(layerPath).split(" / ")', resolver)
        self.assertIn('parts[idx] + " / " + parts[idx + 1]', resolver)
        self.assertIn('leafParts.join(" / ")', resolver)
        self.assertIn("d < direct.length", resolver)
        self.assertIn("m < merged.length", resolver)

        wrapper = _fn_body(self.src, "resolveContainerAndLeaf")
        self.assertIn("resolveContainersAndLeaf(doc, layerPath)", wrapper)
        self.assertIn(
            "resolveContainersAndLeaf(doc, layerPath)",
            _fn_body(self.src, "findLayerByPathAndText"),
        )

    def test_zero_padded_page_names_match_slots(self):
        self.assertTrue(TC._same_page_name("Pag 1", "Pag 01"))
        self.assertTrue(TC._same_page_name("Pag 09", "Pag 9"))
        self.assertFalse(TC._same_page_name("Pag 1", "Pag 10"))

    def test_ps_dialogs_handles_large_2gb_tiff_prompt(self):
        from autocarta.engines import ps_dialogs
        msg = "este documento tiene más de 2 gb (puede que algunos visores tiff no puedan leerlo)"
        self.assertTrue(any(p in msg for p in ps_dialogs.SAFE_PATTERNS))
        msg_cs6 = "este documento contiene grupos de capas anidadas que pueden cambiar su apariencia"
        self.assertTrue(any(p in msg_cs6 for p in ps_dialogs.SAFE_PATTERNS))
        self.assertIn("guardar", ps_dialogs._SAFE_OK_BUTTONS)
        self.assertIn("save", ps_dialogs._SAFE_OK_BUTTONS)


class TestDynamicPhotoshopExeResolution(unittest.TestCase):
    def test_run_photoshop_job_uses_configured_exe_dynamically(self):
        from unittest import mock
        from autocarta.engines import photoshop_bridge as PB

        orig_ps = PB.PS_EXE
        orig_init = PB._INITIAL_PS_EXE
        try:
            with tempfile.TemporaryDirectory() as tmp:
                fake_exe = os.path.join(tmp, "Photoshop.exe")
                with open(fake_exe, "wb") as f:
                    f.write(b"MZ")
                PB._INITIAL_PS_EXE = ""
                PB.set_configured_photoshop_exe(fake_exe)
                sentinel = os.path.join(tmp, "ps", "ps_result.json")
                captured = {}

                class _FakeProc:
                    pid = 999999
                    def poll(self):
                        return 0

                def _fake_popen(cmd, **kwargs):
                    captured["cmd"] = cmd
                    os.makedirs(os.path.dirname(sentinel), exist_ok=True)
                    with open(sentinel, "w", encoding="utf-8") as sf:
                        sf.write('{"ok": true}')
                    return _FakeProc()

                with mock.patch.object(PB.subprocess, "Popen", side_effect=_fake_popen), \
                     mock.patch.object(PB, "ps_pids", return_value=[]), \
                     mock.patch.object(PB, "dismiss_safe_dialogs", return_value=[]):
                    res = PB.run_photoshop_job({}, tmp, exe="")
                self.assertEqual(captured["cmd"][0], os.path.abspath(fake_exe))
                self.assertEqual(res["runner"]["exe"], os.path.abspath(fake_exe))
                self.assertTrue(res["ok"])
        finally:
            PB.PS_EXE = orig_ps
            PB._INITIAL_PS_EXE = orig_init

    def test_run_photoshop_job_missing_exe_raises_clear_error(self):
        from unittest import mock
        from autocarta.engines import photoshop_bridge as PB

        orig_ps = PB.PS_EXE
        orig_init = PB._INITIAL_PS_EXE
        try:
            with tempfile.TemporaryDirectory() as tmp:
                PB.PS_EXE = ""
                PB._INITIAL_PS_EXE = ""
                with mock.patch.object(PB, "_discover_photoshop_exe", return_value=""):
                    with self.assertRaises(FileNotFoundError):
                        PB.run_photoshop_job({}, tmp, exe="")
        finally:
            PB.PS_EXE = orig_ps
            PB._INITIAL_PS_EXE = orig_init


class TestDeliveryPageSlug(unittest.TestCase):
    def test_zero_padded_and_bare(self):
        self.assertEqual(TC.delivery_page_slug("Pag 1"), "pag01")
        self.assertEqual(TC.delivery_page_slug("Pag 01"), "pag01")
        self.assertEqual(TC.delivery_page_slug("Pag 11"), "pag11")
        self.assertEqual(TC.delivery_page_slug("Pag 14"), "pag14")

    def test_fallback_uses_page_slug(self):
        self.assertEqual(TC.delivery_page_slug("Frente"), "frente")


class TestBuildEditJobOutputSlug(unittest.TestCase):
    def test_page_carries_output_slug(self):
        inspect = {"file": "C:/fake/carta.tif",
                   "groups": [_group("Pag 1", "Pag 1", True)], "layers": []}
        bp = {"template": {"id": 1, "metadata_json": {}}, "slots": []}
        with tempfile.TemporaryDirectory() as tmp:
            job = PE.build_edit_job(inspect, bp, {"ready_updates": []},
                                    tmp, os.path.join(tmp, "compiled"),
                                    installed_fonts={"fonts": []})
        page = job["pages"][0]
        self.assertEqual(page["slug"], "pag1")
        self.assertEqual(page["output_slug"], "pag01")


class TestBatchUpdateOutputSlug(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(JSX_PATH, encoding="utf-8") as f:
            cls.src = f.read()
        cls.stripped = _helpers._strip_js_comments_and_strings(cls.src)

    def test_uses_output_slug(self):
        self.assertIn("var outSlug = pg.output_slug ? pg.output_slug : pg.slug;", self.src)

    def test_still_es3_strict(self):
        self.assertNotRegex(self.stripped, r"\blet\b")
        self.assertNotRegex(self.stripped, r"\bconst\b")
        self.assertNotIn("=>", self.stripped)
        self.assertNotRegex(self.stripped, r",\s*[}\]]")


class TestTimeoutDiagnostics(unittest.TestCase):
    def test_timeout_error_and_detail_never_none(self):
        from unittest import mock
        from autocarta.engines import photoshop_bridge as PB

        with tempfile.TemporaryDirectory() as tmp:
            exe = os.path.join(tmp, "Photoshop.exe")
            with open(exe, "wb") as f:
                f.write(b"MZ")
            with open(os.path.join(tmp, "ps_batch_log.txt"), "w",
                      encoding="utf-8") as f:
                f.write("paso 1\npaso 2\nPASO FINAL 42\n")

            class _FakeProc:
                pid = 999999

                def poll(self):
                    return None

            with mock.patch.object(PB.subprocess, "Popen", return_value=_FakeProc()), \
                 mock.patch.object(PB, "ps_pids", return_value=[]), \
                 mock.patch.object(PB, "dismiss_safe_dialogs", return_value=[]), \
                 mock.patch.object(PB, "inspect_visible_dialogs",
                                   return_value=[{"title": "Aviso",
                                                  "texts": ["no se pueden localizar"]}]), \
                 mock.patch.object(PB, "_kill_tree", return_value=None):
                res = PB.run_photoshop_job({}, tmp, timeout_s=0.05,
                                           exit_grace_s=0.05, exe=exe)

        self.assertEqual(res["runner"]["status"], "timeout")
        self.assertTrue(res.get("error"))
        self.assertIn("Photoshop excedió", res["error"])
        self.assertIn("PASO FINAL 42", res["error"])
        self.assertIsNotNone(res["runner"]["timeout_detail"])
        self.assertEqual(res["runner"]["timeout_detail"], res["error"])


class TestResolveLayerSlashInName(unittest.TestCase):
    def test_finds_renamed_layer_with_slash_in_name(self):
        new_layers = [{"path": "Pag 01 / $283 / HAZLO PAQUETE",
                       "text": {"text": "$283"}}]
        got = PE._resolve_layer(
            new_layers,
            "Pag 01 / Espagueti XEX IND $270 / HAZLO PAQUETE",
            expected_text="$283")
        self.assertIs(got, new_layers[0])


class TestCanarioZipLocation(unittest.TestCase):
    def test_canario_zip_inside_entregas(self):
        path = os.path.join(ROOT, "autocarta", "scripts", "build_portable_psf.py")
        spec = importlib.util.spec_from_file_location("build_portable_psf_t", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertIn(os.path.join("entregas"), mod.CANARIO_ZIP)
        self.assertTrue(mod.CANARIO_ZIP.endswith(
            os.path.join("entregas", "AutoCarta_Canario_DISENO2.zip")))


if __name__ == "__main__":
    unittest.main()
