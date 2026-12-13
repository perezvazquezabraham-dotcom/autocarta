"""Candados estaticos de invariantes del repositorio AutoCarta.

Convierte reglas de ingenieria y limites duros en chequeos ejecutables (<1 s)
que corren siempre dentro de ``pytest`` sin depender de construir el portable.

Ejecutar:
    python -m pytest tests/test_repo_invariants.py -q
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sys
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
PKG_ROOT = ROOT / "autocarta"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(PKG_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PKG_ROOT / "scripts"))

import autocarta  # noqa: E402
import check_determinism as CD  # noqa: E402


_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
_CHANGELOG_HEADING_RE = re.compile(
    r"^##\s+(\d+\.\d+\.\d+)\s+[—-]\s+(\d{4}-\d{2}-\d{2})\s+·\s+\S+",
    re.MULTILINE,
)

# Dependencias aprobadas para AutoCarta (Regla 11 + QA Regla 1).
# Agregar una libreria nueva exige autorizacion explicita y actualizar este candado.
APPROVED_RUNTIME_DEPS = frozenset({
    "Pillow==12.2.0",
    "numpy==2.4.6",
    "opencv-python==4.13.0.92",
    "openpyxl==3.1.5",
    "pypdf==6.13.0",
    "PyMuPDF==1.27.2.3",
})
APPROVED_DESKTOP_DEPS = frozenset({
    "pywebview>=5.0",
    "pythonnet>=3.0",
    "clr-loader>=0.2",
    "bottle>=0.12",
    "proxy-tools>=0.1",
})
APPROVED_DEV_DEPS = frozenset({
    "pytest==9.2.0",
})
FORBIDDEN_DIST_DEPS = frozenset({
    "playwright",
    "pytest-playwright",
    "selenium",
    "pyinstaller",
})

# Operaciones de escritura en el Registro de Windows.
_WINREG_WRITE_CALLS = frozenset({
    "CreateKey",
    "CreateKeyEx",
    "SetValue",
    "SetValueEx",
    "DeleteKey",
    "DeleteKeyEx",
    "DeleteValue",
    "SaveKey",
})
_REGISTRY_SHELL_WRITE_RE = re.compile(
    r"\breg(?:\.exe)?\s+(?:add|delete|import)\b|\b(?:New|Set|Remove)-ItemProperty\b[^\n]*HK(?:CU|LM|CR):",
    re.IGNORECASE,
)
_ALLOWED_REGISTRY_PREFIXES = (
    r"Software\Classes\.autocarta",
    r"Software\Classes\AutoCarta.Project",
)

# Secretos, rutas privadas de la maquina del desarrollador y nombres prohibidos de ZIP.
_SECRET_PATTERNS = (
    ("clave privada PEM", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("API key tipo sk-", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("archivo privado de claves", re.compile(r"CLAVES_AUTOCARTA_PRIVADO", re.IGNORECASE)),
)
_LOCAL_MACHINE_PATH_RE = re.compile(
    r"[A-Za-z]:[\\/]+(?:Users[\\/]+perez|Descargas[\\/]+Documentos[\\/]+03-Auto-Carta)",
    re.IGNORECASE,
)
_FORBIDDEN_ZIP_NAMES_RE = re.compile(
    r"\b(?:Autocarta\.zip|AutoCarta_Limpio_Desde0\.zip)\b"
)

_SOURCE_TEXT_EXTS = frozenset({".py", ".js", ".jsx", ".html", ".css", ".json"})

# Subprocesos en codigo productivo que solo corren en macOS/Linux (nunca en Windows).
_NON_WINDOWS_SUBPROCESS_ALLOWLIST = frozenset({
    ("webview_bridge.py", "_open_dir_in_os"),
})


def _iter_pkg_files(exts: frozenset[str] = _SOURCE_TEXT_EXTS):
    for path in sorted(PKG_ROOT.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts:
            continue
        if path.suffix.lower() in exts:
            yield path


def _parse_requirements_txt(path: Path) -> set[str]:
    reqs: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            reqs.add(line)
    return reqs


def _pkg_name(spec: str) -> str:
    return re.split(r"[<>=!~;\[\s]", spec.strip(), maxsplit=1)[0].strip().lower()


class TestVersionConsistency(unittest.TestCase):
    """Regla 9 (parte mecanica): VERSION, __init__.py, pyproject.toml y CHANGELOG sincronizados."""

    def test_version_files_and_changelog_match(self):
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertRegex(
            version,
            _SEMVER_RE,
            f"VERSION debe usar SemVer X.Y.Z; encontrado: {version!r}",
        )
        self.assertEqual(
            autocarta.__version__,
            version,
            f"autocarta/__init__.py ({autocarta.__version__!r}) != VERSION ({version!r})",
        )

        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        py_ver = pyproject["project"]["version"]
        self.assertEqual(
            py_ver,
            version,
            f"pyproject.toml version ({py_ver!r}) != VERSION ({version!r})",
        )

        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        match = _CHANGELOG_HEADING_RE.search(changelog)
        self.assertIsNotNone(
            match,
            "CHANGELOG.md debe iniciar con '## X.Y.Z — YYYY-MM-DD · <resumen>'",
        )
        self.assertEqual(
            match.group(1),
            version,
            f"La entrada superior de CHANGELOG.md ({match.group(1)!r}) != VERSION ({version!r})",
        )


class TestWindowsRegistryGuard(unittest.TestCase):
    """Regla 11: prohibido escribir en el Registro fuera de HKCU\\Software\\Classes\\.autocarta."""

    def test_only_desktop_main_writes_allowed_hkcu_keys(self):
        violations: list[str] = []
        for path in _iter_pkg_files(frozenset({".py"})):
            rel = path.relative_to(PKG_ROOT).as_posix()
            text = path.read_text(encoding="utf-8")
            for match in _REGISTRY_SHELL_WRITE_RE.finditer(text):
                lineno = text[:match.start()].count("\n") + 1
                violations.append(f"{rel}:{lineno} escritura de registro via shell: {match.group(0)!r}")

            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                attr = func.attr if isinstance(func, ast.Attribute) else None
                if attr not in _WINREG_WRITE_CALLS:
                    continue
                if rel != "desktop_main.py":
                    violations.append(
                        f"{rel}:{node.lineno} llama winreg.{attr} fuera de desktop_main.py"
                    )
                    continue
                if attr in {"CreateKey", "CreateKeyEx", "DeleteKey", "DeleteKeyEx"}:
                    if len(node.args) < 2:
                        violations.append(f"{rel}:{node.lineno} winreg.{attr} sin subkey explicita")
                        continue
                    hive, subkey = node.args[0], node.args[1]
                    if not (isinstance(hive, ast.Attribute) and hive.attr == "HKEY_CURRENT_USER"):
                        violations.append(f"{rel}:{node.lineno} winreg.{attr} fuera de HKEY_CURRENT_USER")
                    if not (
                        isinstance(subkey, ast.Constant)
                        and isinstance(subkey.value, str)
                        and any(subkey.value.startswith(p) for p in _ALLOWED_REGISTRY_PREFIXES)
                    ):
                        violations.append(
                            f"{rel}:{node.lineno} winreg.{attr} sobre subclave no permitida: "
                            f"{ast.unparse(subkey)!r}"
                        )
        self.assertEqual(violations, [], "\n".join(violations))


class TestNoSecretsOrMachinePaths(unittest.TestCase):
    """Reglas 4, 9 y 11: cero secretos, cero rutas de la maquina y cero nombres de ZIP prohibidos."""

    def test_no_secrets_local_paths_or_forbidden_zip_names_in_package(self):
        violations: list[str] = []
        for path in _iter_pkg_files():
            rel = path.relative_to(PKG_ROOT).as_posix()
            text = path.read_text(encoding="utf-8", errors="ignore")
            for label, rx in _SECRET_PATTERNS:
                for m in rx.finditer(text):
                    lineno = text[:m.start()].count("\n") + 1
                    violations.append(f"{rel}:{lineno} contiene {label}: {m.group(0)!r}")
            for m in _LOCAL_MACHINE_PATH_RE.finditer(text):
                lineno = text[:m.start()].count("\n") + 1
                violations.append(f"{rel}:{lineno} contiene ruta local de maquina: {m.group(0)!r}")
            for m in _FORBIDDEN_ZIP_NAMES_RE.finditer(text):
                lineno = text[:m.start()].count("\n") + 1
                violations.append(f"{rel}:{lineno} menciona nombre de ZIP prohibido: {m.group(0)!r}")
        self.assertEqual(violations, [], "\n".join(violations))


class TestDependencyLock(unittest.TestCase):
    """Regla 11 + QA Regla 1: lista cerrada de dependencias sincronizada entre requirements y pyproject."""

    def test_requirements_and_pyproject_match_approved_allowlist(self):
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        proj = pyproject["project"]
        opt = proj.get("optional-dependencies", {})

        py_runtime = set(proj.get("dependencies", []))
        py_desktop = set(opt.get("desktop", []))
        py_dev = set(opt.get("dev", []))

        self.assertEqual(
            py_runtime,
            set(APPROVED_RUNTIME_DEPS),
            "Dependencias runtime en pyproject.toml cambiaron sin actualizar el candado.",
        )
        self.assertEqual(
            py_desktop,
            set(APPROVED_DESKTOP_DEPS),
            "Dependencias desktop en pyproject.toml cambiaron sin actualizar el candado.",
        )
        self.assertEqual(
            py_dev,
            set(APPROVED_DEV_DEPS),
            "Dependencias dev en pyproject.toml cambiaron sin actualizar el candado.",
        )

        reqs = _parse_requirements_txt(ROOT / "requirements.txt")
        expected_reqs = set(APPROVED_RUNTIME_DEPS | APPROVED_DESKTOP_DEPS | APPROVED_DEV_DEPS)
        self.assertEqual(
            reqs,
            expected_reqs,
            "requirements.txt esta desincronizado con pyproject.toml / lista aprobada.",
        )

        all_names = {_pkg_name(s) for s in (reqs | py_runtime | py_desktop | py_dev)}
        forbidden_found = sorted(all_names & FORBIDDEN_DIST_DEPS)
        self.assertEqual(
            forbidden_found,
            [],
            f"Dependencias prohibidas en entrega/requirements: {forbidden_found}",
        )

    def test_build_portable_psf_core_packages_match_pyproject(self):
        """BUG-11: el portable PSF clava las mismas versiones core que pyproject.toml."""
        tree = ast.parse(
            (PKG_ROOT / "scripts" / "build_portable_psf.py").read_text(encoding="utf-8"))
        packages = None
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "PACKAGES" for t in node.targets):
                packages = ast.literal_eval(node.value)
                break
        self.assertIsNotNone(packages, "build_portable_psf.py no define PACKAGES")

        def _name_version(spec: str) -> tuple[str, str]:
            name, _, ver = spec.partition("==")
            return name.strip().lower(), ver.strip()

        portable = {_name_version(s) for s in packages}
        portable_by_name = dict(portable)
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        expected = {_name_version(s) for s in pyproject["project"]["dependencies"]}
        # El portable usa la variante headless de opencv-python; PyMuPDF <-> pymupdf
        # ya coinciden tras normalizar el nombre a minusculas.
        expected_by_name = {}
        for name, ver in expected:
            expected_by_name["opencv-python-headless" if name == "opencv-python" else name] = ver
        self.assertEqual(len(expected_by_name), 6, "se esperaban 6 dependencias core")
        for name, ver in sorted(expected_by_name.items()):
            self.assertEqual(
                portable_by_name.get(name), ver,
                f"build_portable_psf.py PACKAGES: {name}=={portable_by_name.get(name)!r} "
                f"!= pyproject.toml {name}=={ver!r}",
            )


_FORBIDDEN_PORT_MODULES = frozenset({
    "socket",
    "socketserver",
    "http.server",
    "wsgiref",
    "bottle",
    "flask",
    "uvicorn",
})
_FORBIDDEN_PYINSTALLER_MODULES = frozenset({"PyInstaller", "pyinstaller"})
_FORBIDDEN_SERVER_ATTRS = frozenset({"serve_forever", "HTTPServer", "ThreadingHTTPServer"})
_LOCALHOST_URL_RE = re.compile(r"https?://(?:127\.0\.0\.1|localhost)\b|\b127\.0\.0\.1\b", re.IGNORECASE)


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                ids.add(id(node.body[0].value))
    return ids


class TestNoPyInstallerOrPortsInSource(unittest.TestCase):
    """Regla 6: cero PyInstaller y cero puertos TCP en el codigo fuente del runtime de escritorio."""

    def test_source_tree_has_no_pyinstaller_or_tcp_ports(self):
        violations: list[str] = []
        for path in _iter_pkg_files(frozenset({".py", ".js"})):
            rel = path.relative_to(PKG_ROOT).as_posix()
            low = rel.lower()
            if path.name.lower() == "build_portable.py":
                continue
            if low in CD.PORT_SCAN_LEGACY_ALLOWLIST:
                continue
            if low.startswith("webview_app/vendor/"):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if path.suffix.lower() == ".js":
                for m in CD._JS_PORT_RE.finditer(text):
                    lineno = text[:m.start()].count("\n") + 1
                    violations.append(f"PUERTO/SOCKET {rel}:{lineno} -> {m.group(0)!r}")
                continue

            tree = ast.parse(text, filename=str(path))
            doc_ids = _docstring_node_ids(tree)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        if alias.name in _FORBIDDEN_PORT_MODULES or top in _FORBIDDEN_PORT_MODULES:
                            violations.append(f"PUERTO/SOCKET {rel}:{node.lineno} import {alias.name}")
                        if top in _FORBIDDEN_PYINSTALLER_MODULES:
                            violations.append(f"PYINSTALLER {rel}:{node.lineno} import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    top = mod.split(".", 1)[0]
                    if mod in _FORBIDDEN_PORT_MODULES or top in _FORBIDDEN_PORT_MODULES:
                        violations.append(f"PUERTO/SOCKET {rel}:{node.lineno} from {mod} import ...")
                    if top in _FORBIDDEN_PYINSTALLER_MODULES:
                        violations.append(f"PYINSTALLER {rel}:{node.lineno} from {mod} import ...")
                elif isinstance(node, ast.Attribute) and node.attr in _FORBIDDEN_SERVER_ATTRS:
                    violations.append(f"PUERTO/SOCKET {rel}:{node.lineno} .{node.attr}")
                elif isinstance(node, ast.Name) and node.id in _FORBIDDEN_SERVER_ATTRS:
                    violations.append(f"PUERTO/SOCKET {rel}:{node.lineno} {node.id}")
                elif (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in doc_ids
                ):
                    if _LOCALHOST_URL_RE.search(node.value):
                        violations.append(f"PUERTO/SOCKET {rel}:{node.lineno} literal {node.value[:80]!r}")
                    if CD._PYINSTALLER_RE.search(node.value):
                        violations.append(f"PYINSTALLER {rel}:{node.lineno} literal {node.value[:80]!r}")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_retired_build_portable_stub_never_invokes_pyinstaller(self):
        stub = PKG_ROOT / "scripts" / "build_portable.py"
        text = stub.read_text(encoding="utf-8")
        self.assertIsNone(CD._PYINSTALLER_RE.search(text))
        self.assertIn("return 1", text)


class TestWindowsSubprocessNoWindow(unittest.TestCase):
    """Anexo C #9: todo subprocess en Windows debe pasar creationflags (CREATE_NO_WINDOW)."""

    def test_all_windows_subprocesses_pass_creationflags(self):
        violations: list[str] = []
        target_methods = {"run", "Popen", "check_output", "check_call", "call"}

        for path in _iter_pkg_files(frozenset({".py"})):
            rel = path.relative_to(PKG_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

            class _Visitor(ast.NodeVisitor):
                def __init__(self) -> None:
                    self._fn_stack: list[str] = []

                def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                    self._fn_stack.append(node.name)
                    self.generic_visit(node)
                    self._fn_stack.pop()

                visit_AsyncFunctionDef = visit_FunctionDef

                def visit_Call(self, node: ast.Call) -> None:
                    if (
                        isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "subprocess"
                        and node.func.attr in target_methods
                    ):
                        fn = self._fn_stack[-1] if self._fn_stack else ""
                        if (rel, fn) not in _NON_WINDOWS_SUBPROCESS_ALLOWLIST:
                            kw_names = {k.arg for k in node.keywords}
                            if "creationflags" not in kw_names and None not in kw_names:
                                violations.append(
                                    f"{rel}:{node.lineno} subprocess.{node.func.attr} sin creationflags (CREATE_NO_WINDOW)"
                                )
                    self.generic_visit(node)

            _Visitor().visit(tree)

        self.assertEqual(violations, [], "\n".join(violations))


class TestQaHarnessExcludedFromDistribution(unittest.TestCase):
    """QA Regla 2: tools/qa_harness es solo dev y nunca entra al paquete ni al .zip."""

    def test_qa_harness_is_not_inside_package_or_packaging_configs(self):
        self.assertFalse(
            (PKG_ROOT / "qa_harness").exists(),
            "tools/qa_harness no debe existir dentro del paquete autocarta/",
        )
        self.assertFalse(
            (PKG_ROOT / "empirical_eval").exists(),
            "tools/empirical_eval no debe existir dentro del paquete autocarta/",
        )
        self.assertFalse(
            (PKG_ROOT / "bug_hunter").exists(),
            "tools/bug_hunter no debe existir dentro del paquete autocarta/",
        )
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        includes = pyproject.get("tool", {}).get("setuptools", {}).get("packages", {}).get("find", {}).get("include", [])
        for entry in includes:
            self.assertNotIn("tools", entry.lower())
            self.assertNotIn("qa_harness", entry.lower())
            self.assertNotIn("empirical_eval", entry.lower())
            self.assertNotIn("bug_hunter", entry.lower())
        self.assertNotIn(
            "empirical_eval",
            (ROOT / "pyproject.toml").read_text(encoding="utf-8").lower(),
            "pyproject.toml no debe referenciar tools/empirical_eval",
        )
        self.assertNotIn(
            "bug_hunter",
            (ROOT / "pyproject.toml").read_text(encoding="utf-8").lower(),
            "pyproject.toml no debe referenciar tools/bug_hunter",
        )

        for script_name in ("build_portable_psf.py", "update_local_app.py", "build_patch_update.py"):
            text = (PKG_ROOT / "scripts" / script_name).read_text(encoding="utf-8")
            self.assertNotRegex(
                text,
                r"qa_harness|tools[\\/]qa_harness",
                f"{script_name} no debe referenciar ni empaquetar tools/qa_harness",
            )
            self.assertNotRegex(
                text,
                r"empirical_eval|tools[\\/]empirical_eval",
                f"{script_name} no debe referenciar ni empaquetar tools/empirical_eval",
            )
            self.assertNotRegex(
                text,
                r"bug_hunter|tools[\\/]bug_hunter",
                f"{script_name} no debe referenciar ni empaquetar tools/bug_hunter",
            )


if __name__ == "__main__":
    unittest.main()
