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
        self.assertIn("subs", restore)
        self.assertIn("LayerSet", restore)


if __name__ == "__main__":
    unittest.main()
