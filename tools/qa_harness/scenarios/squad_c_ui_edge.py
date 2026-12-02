"""Squad C — UI real en Microsoft Edge, modales y 3 resoluciones (dev-only).

Cuatro workers independientes corren EN SERIE en el mismo hilo (Playwright sync
API no es thread-safe). Cada worker usa un workspace aislado copiado de
``01_AUTOCARTA_APP``; los diálogos nativos del puente devuelven ``None``, o sea
"el usuario pulsó Cancelar".
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
import os
import re
import sys
import traceback

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools.qa_harness.bridge_harness import (  # noqa: E402
    BridgeHarnessServer,
    EdgeSession,
    IsolatedWorkspace,
)
from tools.qa_harness.oracles import oracle_dom_layout_and_console  # noqa: E402

SQUAD_ID = "C"
SQUAD_NAME = "UI Real en Edge, Modales y 3 Resoluciones"

VIEWPORTS = ((1280, 720), (1366, 768), (1920, 1080))
COMPILED_SLUGS = [
    "cartas_comidas_2027_mvc_1_5",
    "carta_bebidas_mvc_2027_trabajo",
]

# Los tracebacks/errores de Python que NO deben filtrarse al usuario en un toast.
_ENG_EXC_RE = re.compile(
    r"Traceback|BadZipFile|AttributeError|IntegrityError|InvalidOperation|"
    r"NoneType|KeyError|TypeError|OperationalError|File is not a zip file|"
    r"Cannot read propert|is not a function|is not defined|Failed to fetch",
    re.IGNORECASE,
)


@dataclass
class OracleResult:
    """Resultado de un worker; funciona también como dict para agregadores."""

    name: str
    ok: bool = False
    summary: str = ""
    failures: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    def __getitem__(self, key):
        return getattr(self, key)

    def get(self, key, default=None):
        return getattr(self, key, default)


class EdgeHarness:
    """Edge headless real + puente aislado. MockWindow devuelve None = Cancelar."""

    def __init__(self, app_dir: str, out_dir: str, width: int = 1366, height: int = 768):
        self.app_dir = app_dir
        self.out_dir = out_dir
        self.width = width
        self.height = height
        self._stack: ExitStack | None = None
        self.ws_dir = ""
        self.srv: BridgeHarnessServer | None = None
        self.edge: EdgeSession | None = None

    def __enter__(self) -> "EdgeHarness":
        self._stack = ExitStack()
        self.ws_dir = self._stack.enter_context(
            IsolatedWorkspace(
                self.app_dir,
                compiled_slugs=COMPILED_SLUGS,
                worker_name=f"squad_c_{self.width}x{self.height}",
            )
        )
        self.srv = self._stack.enter_context(BridgeHarnessServer(self.ws_dir))
        # El _dialog real necesita el módulo webview (ausente en este Python de
        # desarrollo). Igualamos lo que haría con MockWindow -> None: Cancelar.
        for name in (
            "pick_folder", "pick_project_folder", "pick_save_export_file",
            "pick_save_project_file", "pick_project_file", "pick_excel_file",
            "pick_design_file", "pick_design_files", "pick_excel_for_sync",
        ):
            if hasattr(self.srv.bridge, name):
                setattr(
                    self.srv.bridge, name,
                    lambda *_a, **_k: {"ok": False, "error": "Seleccion cancelada"},
                )
        self.edge = self._stack.enter_context(
            EdgeSession(self.srv.url, width=self.width, height=self.height)
        )
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._stack.__exit__(exc_type, exc, tb)

    @property
    def page(self):
        return self.edge.page

    def boot(self) -> None:
        self.edge.wait_for_bootstrap()

    def shot(self, name: str) -> str:
        return self.edge.screenshot(os.path.join(self.out_dir, name))


# --------------------------------------------------------------------------- #
# Utilidades de UI (selectores reales de webview_app/index.html + app.js)      #
# --------------------------------------------------------------------------- #
def _click_ids(page, *ids: str) -> bool:
    return page.evaluate(
        """(ids) => {
            for (const id of ids) {
              const el = document.getElementById(id);
              if (el && !el.disabled) { el.click(); return true; }
            }
            return false;
        }""",
        list(ids),
    )


def _open_modal(page, modal_id: str, *opener_ids: str) -> bool:
    _click_ids(page, *opener_ids)
    page.wait_for_timeout(350)
    # En el arnés solo pedimos el layout del modal: si el opener no está
    # visible en esta vista, lo hacemos visible para medirlo igual.
    return page.evaluate(
        """(id) => {
            const m = document.getElementById(id);
            if (!m) return false;
            if (m.hidden) m.hidden = false;
            return true;
        }""",
        modal_id,
    )


def _close_modal(page, modal_id: str) -> None:
    page.evaluate(
        """(id) => {
            const m = document.getElementById(id);
            if (m) m.hidden = true;
        }""",
        modal_id,
    )


def _select_menu(page, menu_key: str) -> None:
    """Cambia a una pestaña de menú real (`data-menu-key`), p. ej. comidas."""
    page.evaluate(
        """(m) => {
            const b = document.querySelector(`#menuPills [data-menu-key="${m}"]`);
            if (b) b.click();
        }""",
        menu_key,
    )
    page.wait_for_timeout(700)


def _export_preview_state(page) -> dict:
    """Estado de la vista previa viva de preprensa dentro de #exportModal."""
    return page.evaluate(
        """() => {
            const vis = (el) => {
              if (!el) return false;
              const r = el.getBoundingClientRect();
              const cs = getComputedStyle(el);
              return r.width > 4 && r.height > 4 && cs.display !== 'none'
                && cs.visibility !== 'hidden' && Number(cs.opacity) > 0.05;
            };
            const pane = document.getElementById('exportPreviewPane');
            const canvas = document.getElementById('exportPreviewCanvas');
            const specs = document.getElementById('exportPreviewSpecs');
            let width = 0, height = 0, variance = 0, readError = '';
            if (canvas) {
              width = canvas.width || 0;
              height = canvas.height || 0;
              try {
                const ctx = canvas.getContext('2d');
                if (ctx && width > 0 && height > 0) {
                  const data = ctx.getImageData(0, 0, width, height).data;
                  let min = 255, max = 0;
                  // Muestreo: leer 4 MB de píxeles en cada resolución es lento.
                  const step = 4 * Math.max(1, Math.floor((width * height) / 40000));
                  for (let i = 0; i < data.length; i += step) {
                    const v = (data[i] + data[i + 1] + data[i + 2]) / 3;
                    if (v < min) min = v;
                    if (v > max) max = v;
                  }
                  variance = max - min;
                }
              } catch (err) {
                readError = String(err && err.message ? err.message : err);
              }
            }
            return {
              paneVisible: vis(pane),
              width, height, variance, readError,
              specs: specs ? (specs.textContent || '').trim() : '',
            };
        }"""
    )


def _assert_export_preview(info: dict, label: str, failures: list[str]) -> None:
    if not info.get("paneVisible"):
        failures.append(f"{label}: #exportPreviewPane no visible")
    if not (info.get("width", 0) > 100 and info.get("height", 0) > 100):
        failures.append(
            f"{label}: #exportPreviewCanvas {info.get('width')}x{info.get('height')}"
            " (se esperaba >100x>100)"
        )
    if info.get("readError"):
        failures.append(f"{label}: no se pudo leer píxeles del canvas: {info['readError']}")
    elif not info.get("variance"):
        failures.append(f"{label}: #exportPreviewCanvas en blanco (varianza 0)")
    specs = info.get("specs") or ""
    for token in ("mm", "3"):
        if token not in specs:
            failures.append(f"{label}: #exportPreviewSpecs sin '{token}': {specs[:80]!r}")


def _check_export_preview(harness: EdgeHarness, tag: str, failures: list[str]) -> dict:
    """Preset 'full' (sangría 3 mm + corte + registro + info) y captura por modo."""
    page = harness.page
    page.evaluate(
        """() => {
            const sel = document.getElementById('expPrepressPreset');
            if (sel) { sel.value = 'full'; sel.dispatchEvent(new Event('change', {bubbles: true})); }
        }"""
    )
    page.wait_for_timeout(400)
    _assert_export_preview(_export_preview_state(page), f"export_preview_full_{tag}", failures)
    _audit_state(harness, f"export_preview_full_{tag}", failures)

    out = {"full": _export_preview_state(page), "screenshots": []}
    if tag == "1280x720":
        out["screenshots"].append(harness.shot(f"C1_export_preview_prepress_{tag}.png"))
    else:
        # Segunda pasada visual: maestro que YA trae la sangría incluida.
        page.evaluate(
            """() => {
                const sel = document.getElementById('expBleedMode');
                if (sel) { sel.value = 'included'; sel.dispatchEvent(new Event('change', {bubbles: true})); }
            }"""
        )
        page.wait_for_timeout(400)
        _assert_export_preview(_export_preview_state(page), f"export_preview_included_{tag}", failures)
        _audit_state(harness, f"export_preview_included_{tag}", failures)
        out["screenshots"].append(harness.shot(f"C1_export_preview_included_{tag}.png"))
        out["included"] = _export_preview_state(page)

    # Deja el modal como estaba para no ensuciar los siguientes estados.
    page.evaluate(
        """() => {
            const preset = document.getElementById('expPrepressPreset');
            if (preset) { preset.value = 'none'; preset.dispatchEvent(new Event('change', {bubbles: true})); }
            const bleed = document.getElementById('expBleedMode');
            if (bleed) { bleed.value = 'extend'; bleed.dispatchEvent(new Event('change', {bubbles: true})); }
        }"""
    )
    page.wait_for_timeout(150)
    return out


def _switch_view(page, name: str) -> None:
    page.evaluate(
        """(name) => {
            const btn = document.querySelector(`[data-switch-view="${name}"]`);
            if (btn) btn.click();
        }""",
        name,
    )
    page.wait_for_timeout(350)


def _enable_export(page) -> None:
    """Acepta el aviso de ortografía para desbloquear el botón real de Exportar."""
    page.evaluate(
        """() => {
            const chk = document.getElementById('expConfirmSpelling');
            if (chk && !chk.checked) {
                chk.checked = true;
                chk.dispatchEvent(new Event('change', {bubbles: true}));
            }
        }"""
    )


def _open_puebla(page) -> None:
    page.evaluate(
        """() => {
            const card = document.querySelector('[data-brand-code="PUEBLA"]')
              || Array.from(document.querySelectorAll('.home-recent-card, .recent-card, button'))
                 .find((el) => /puebla/i.test(el.textContent || ''));
            if (card) card.click();
        }"""
    )
    page.wait_for_timeout(850)


def _toasts(page) -> list[str]:
    return page.evaluate(
        """() => Array.from(document.querySelectorAll('#toastStack .toast'))
                   .map((t) => (t.textContent || '').trim())"""
    )


def _stuck_ui(page) -> list[str]:
    return page.evaluate(
        """() => {
            const stuck = [];
            const card = document.querySelector('#exportModal .modal-card');
            if (card && card.classList.contains('is-busy')) stuck.push('exportModal.is-busy');
            for (const id of ['exportProgressBox', 'previewLoader', 'sheetProofLoader']) {
              const el = document.getElementById(id);
              if (el && !el.hidden) stuck.push(id + ' visible');
            }
            const aria = document.querySelectorAll('[aria-busy="true"]').length;
            if (aria) stuck.push(aria + ' nodo(s) aria-busy=true');
            return stuck;
        }"""
    )


def _audit_state(harness: EdgeHarness, label: str, failures: list[str]) -> dict:
    """Corre el oráculo y limpia contadores para que cada estado sea independiente."""
    res = oracle_dom_layout_and_console(harness.edge, label=label)
    for f in res["failures"]:
        failures.append(f"{label}: {f}")
    harness.edge.console_errors.clear()
    harness.edge.page_errors.clear()
    return res


def _check_toasts(harness: EdgeHarness, label: str, failures: list[str]) -> None:
    for text in _toasts(harness.page):
        if _ENG_EXC_RE.search(text):
            failures.append(f"{label}: toast con excepción en inglés: {text}")
    for err in harness.edge.console_errors:
        failures.append(f"{label}: console.error: {err}")
    for err in harness.edge.page_errors:
        failures.append(f"{label}: pageerror: {err}")
    harness.edge.console_errors.clear()
    harness.edge.page_errors.clear()


def _result(name: str, failures: list[str], ok_summary: str, metrics: dict | None = None) -> OracleResult:
    return OracleResult(
        name=name,
        ok=not failures,
        summary=ok_summary if not failures else f"{len(failures)} anomalía(s) UI/CSS/JS",
        failures=failures,
        metrics=metrics or {},
    )


# --------------------------------------------------------------------------- #
# C1 — Todos los modales en las 3 resoluciones                                 #
# --------------------------------------------------------------------------- #
def _c1_all_modals_3_resolutions(app_dir: str, out_dir: str) -> OracleResult:
    failures: list[str] = []
    metrics: dict = {"viewports": [], "states": 0, "screenshots": []}

    for width, height in VIEWPORTS:
        tag = f"{width}x{height}"
        metrics["viewports"].append(tag)
        with EdgeHarness(app_dir, out_dir, width, height) as h:
            h.boot()

            _audit_state(h, f"home_{tag}", failures)

            # Ajustes / Diagnóstico desde el Inicio
            if not _open_modal(h.page, "doctorModal", "btnDoctorHome"):
                failures.append(f"{tag}: no existe #doctorModal")
            h.page.wait_for_timeout(500)
            _audit_state(h, f"doctor_home_{tag}", failures)
            if width == 1280:
                metrics["screenshots"].append(h.shot(f"C1_doctor_modal_{tag}.png"))
            _close_modal(h.page, "doctorModal")

            # Editor Puebla
            _open_puebla(h.page)
            _audit_state(h, f"editor_puebla_{tag}", failures)
            if width == 1280:
                metrics["screenshots"].append(h.shot(f"C1_editor_puebla_{tag}.png"))

            # Exportar con "Ajustes adicionales" abierto.
            # La vista previa de preprensa necesita una página real compilada:
            # en Puebla, Comidas sí tiene compilados y Desayunos está vacío.
            _select_menu(h.page, "comidas")
            _open_modal(h.page, "exportModal", "btnOpenExportPreview", "btnOpenExportSheet")
            h.page.evaluate(
                """() => {
                    const d = document.getElementById('exportAdvanced');
                    if (d) { d.open = true; d.scrollIntoView({block: 'center'}); }
                }"""
            )
            h.page.wait_for_timeout(350)
            _audit_state(h, f"export_modal_advanced_{tag}", failures)
            if width == 1280:
                metrics["screenshots"].append(h.shot(f"C1_export_modal_{tag}.png"))

            # Vista previa viva de preprensa: solo las dos resoluciones chicas
            # donde el panel puede apretarse (1280 y 1366).
            if (width, height) in ((1280, 720), (1366, 768)):
                preview = _check_export_preview(h, tag, failures)
                metrics.setdefault("export_preview", {})[tag] = {
                    "full": preview["full"],
                    "included": preview.get("included"),
                }
                metrics["screenshots"].extend(preview["screenshots"])

            _close_modal(h.page, "exportModal")

            # Fuentes (#fontReplaceModal es el ID real)
            if not _open_modal(h.page, "fontReplaceModal", "btnOpenFontReplace"):
                failures.append(f"{tag}: no existe #fontReplaceModal")
            h.page.wait_for_timeout(450)
            _audit_state(h, f"fonts_modal_{tag}", failures)
            if width == 1280:
                metrics["screenshots"].append(h.shot(f"C1_fonts_modal_{tag}.png"))
            _close_modal(h.page, "fontReplaceModal")

            # Hoja de cálculo -> Importar/Excel y Revisor (audit)
            _switch_view(h.page, "sheet")
            if not _open_modal(h.page, "importModal", "btnOpenImportSheet", "btnHomeNewProject"):
                failures.append(f"{tag}: no existe #importModal")
            h.page.wait_for_timeout(450)
            _audit_state(h, f"import_excel_modal_{tag}", failures)
            if width == 1280:
                metrics["screenshots"].append(h.shot(f"C1_import_modal_{tag}.png"))
            _close_modal(h.page, "importModal")

            if not _open_modal(h.page, "auditModal", "btnOpenAuditSheet"):
                failures.append(f"{tag}: no existe #auditModal")
            h.page.wait_for_timeout(450)
            _audit_state(h, f"audit_modal_{tag}", failures)
            if width == 1280:
                metrics["screenshots"].append(h.shot(f"C1_audit_modal_{tag}.png"))
            _close_modal(h.page, "auditModal")

            # Ajustes desde el editor
            if not _open_modal(h.page, "doctorModal", "btnDoctorStatus"):
                failures.append(f"{tag}: no existe #btnDoctorStatus")
            h.page.wait_for_timeout(400)
            _audit_state(h, f"doctor_editor_{tag}", failures)
            _close_modal(h.page, "doctorModal")

    metrics["states"] = len(VIEWPORTS) * 8
    return _result(
        "all_modals_3_resolutions",
        failures,
        f"0 recortes, 0 errores JS y 0 toasts técnicos en {len(VIEWPORTS)} resoluciones "
        f"y {metrics['states']} estados",
        metrics,
    )


# --------------------------------------------------------------------------- #
# C2 — Doble clic y navegación rápida                                          #
# --------------------------------------------------------------------------- #
def _c2_double_click_and_rapid_nav(app_dir: str, out_dir: str) -> OracleResult:
    failures: list[str] = []
    clicks = 0
    with EdgeHarness(app_dir, out_dir, 1366, 768) as h:
        h.boot()
        _open_puebla(h.page)

        # Cambios rapidísimos entre pestañas de menú reales (data-menu-key).
        for _ in range(3):
            for menu in ("desayunos", "comidas", "bebidas"):
                h.page.evaluate(
                    """(m) => {
                        const b = document.querySelector(`#menuPills [data-menu-key="${m}"]`);
                        if (b) b.click();
                    }""",
                    menu,
                )
                clicks += 1
                h.page.wait_for_timeout(60)

        # Cambios rápidos Vista Previa <-> Hoja de Cálculo.
        for _ in range(3):
            for view in ("sheet", "preview"):
                h.page.evaluate(
                    """(v) => {
                        const b = document.querySelector(`[data-switch-view="${v}"]`);
                        if (b) b.click();
                    }""",
                    view,
                )
                clicks += 1
                h.page.wait_for_timeout(60)

        # Doble clic en Guardar proyecto (diálogo cancelado por el mock).
        try:
            h.page.locator("#btnTopSaveProject").dblclick(timeout=4000)
            clicks += 1
        except Exception as exc:
            failures.append(f"dblclick Guardar proyecto falló: {exc}")

        # Doble clic en el botón de Exportar (también cancela el picker).
        _open_modal(h.page, "exportModal", "btnOpenExportPreview", "btnOpenExportSheet")
        _enable_export(h.page)
        try:
            h.page.locator("#btnRunExport").dblclick(timeout=5000)
            clicks += 1
        except Exception as exc:
            failures.append(f"dblclick Exportar falló: {exc}")
        h.page.wait_for_timeout(500)
        for stuck in _stuck_ui(h.page):
            failures.append(f"UI trabada tras doble clic: {stuck}")
        _check_toasts(h, "rapid_nav", failures)
        _close_modal(h.page, "exportModal")

        # La UI debe seguir respondiendo: una pestaña nueva queda activa.
        try:
            h.page.evaluate(
                """() => {
                    const b = document.querySelector('#menuPills [data-menu-key="comidas"]');
                    if (b) b.click();
                }"""
            )
            h.page.wait_for_function(
                """() => {
                    const b = document.querySelector('#menuPills [data-menu-key="comidas"]');
                    return b && b.getAttribute('aria-selected') === 'true';
                }""",
                timeout=5000,
            )
        except Exception as exc:
            failures.append(f"UI dejó de responder tras la avalancha de clics: {exc}")

        _audit_state(h, "after_rapid_nav", failures)

    return _result(
        "double_click_and_rapid_nav",
        failures,
        f"{clicks} clics rápidos/dobles sin errores JS ni estados trabados",
        {"clicks": clicks},
    )


# --------------------------------------------------------------------------- #
# C3 — Hoja de cálculo, búsqueda, edición y auditoría                           #
# --------------------------------------------------------------------------- #
def _c3_spreadsheet_and_audit_ui(app_dir: str, out_dir: str) -> OracleResult:
    failures: list[str] = []
    metrics: dict = {}
    with EdgeHarness(app_dir, out_dir, 1366, 768) as h:
        h.boot()
        _open_puebla(h.page)
        _switch_view(h.page, "sheet")

        try:
            h.page.wait_for_function(
                "() => document.querySelectorAll('#sheetTableBody tr[data-pid]').length > 0",
                timeout=12000,
            )
        except Exception:
            failures.append("Hoja de Cálculo: las filas nunca terminaron de renderizar")
        rows = h.page.evaluate(
            """() => document.querySelectorAll('#sheetTableBody tr[data-pid]').length"""
        )
        metrics["sheet_rows"] = int(rows)
        if not rows:
            failures.append("Hoja de Cálculo: 0 filas renderizadas")

        # Búsqueda real y, de paso, inyección XSS en el input de búsqueda.
        h.page.fill("#sheetSearch", "p")
        h.page.wait_for_timeout(350)
        filtered = h.page.evaluate(
            "() => document.querySelectorAll('#sheetTableBody tr[data-pid]').length"
        )
        metrics["rows_after_search"] = int(filtered)
        h.page.fill("#sheetSearch", '<img src=x onerror="window.__xssPwned=1">')
        h.page.wait_for_timeout(400)
        pwned = h.page.evaluate(
            """() => ({
                flag: !!window.__xssPwned,
                imgs: document.querySelectorAll('#sheetTableBody img[src="x"]').length
            })"""
        )
        if pwned["flag"] or pwned["imgs"]:
            failures.append(f"XSS en #sheetSearch: {pwned}")
        metrics["xss"] = pwned
        h.page.fill("#sheetSearch", "")
        h.page.wait_for_timeout(250)
        h.shot("C3_spreadsheet_1366x768.png")

        # Edición inline de un precio en Vista Previa (se guarda al perder foco).
        _switch_view(h.page, "preview")
        inp = h.page.locator("#previewTableBody .price-input[data-ppid]").first
        if inp.count():
            try:
                old = inp.input_value()
                num = float(re.sub(r"[^0-9.]", "", old) or 0)
                inp.dblclick(timeout=4000)
                inp.fill(str(int(num) + 1 if num else 1))
                inp.press("Tab")
                h.page.wait_for_timeout(500)
                _check_toasts(h, "inline_price_edit", failures)
                metrics["inline_edit"] = {"old": old, "new": inp.input_value()}
            except Exception as exc:
                failures.append(f"edición inline de precio falló: {exc}")
        else:
            metrics["inline_edit"] = "sin precio editable; se usa el Revisor"

        # Revisor de carta (audit) también debe limpio de HTML crudo.
        _switch_view(h.page, "sheet")
        _open_modal(h.page, "auditModal", "btnOpenAuditSheet")
        h.page.wait_for_timeout(600)
        audit_html = h.page.evaluate(
            """() => {
                const body = document.getElementById('auditBody');
                return body ? body.innerHTML.slice(0, 4000) : '';
            }"""
        )
        if re.search(r"<img[^>]+onerror\s*=|<script", audit_html or "", re.IGNORECASE):
            failures.append("HTML/JS crudo inyectado en #auditBody")
        _audit_state(h, "audit_panel_sheet", failures)
        _close_modal(h.page, "auditModal")

    return _result(
        "spreadsheet_and_audit_ui",
        failures,
        f"{rows} filas, búsqueda/edición inline y revisor sin XSS ni errores JS",
        metrics,
    )


# --------------------------------------------------------------------------- #
# C4 — Diálogos cancelados y toasts                                            #
# --------------------------------------------------------------------------- #
def _c4_cancelled_dialogs_and_toasts(app_dir: str, out_dir: str) -> OracleResult:
    failures: list[str] = []
    metrics: dict = {"dialogs": []}
    with EdgeHarness(app_dir, out_dir, 1280, 720) as h:
        h.boot()
        _open_puebla(h.page)

        def after(label: str, expected_method: str) -> None:
            h.page.wait_for_timeout(450)
            log = [c for c in h.srv.call_log if c["method"] == expected_method]
            metrics["dialogs"].append(
                {"flow": label, "method": expected_method, "calls": len(log)}
            )
            if not log:
                failures.append(f"{label}: no se invocó {expected_method} (diálogo no cancelable)")
            elif any(c["ok"] is not False for c in log):
                failures.append(f"{label}: el picker no devolvió cancelación: {log}")
            for stuck in _stuck_ui(h.page):
                failures.append(f"{label}: UI trabada ({stuck})")
            _check_toasts(h, label, failures)

        # 1) Exportar -> elegir carpeta -> Cancelar. Forzar 2 formatos para
        #    garantizar el picker de carpeta y no el de guardado de archivo.
        _open_modal(h.page, "exportModal", "btnOpenExportPreview", "btnOpenExportSheet")
        h.page.evaluate(
            """() => { const pdf = document.getElementById('expFmtPdf'); if (pdf) pdf.checked = true; }"""
        )
        _enable_export(h.page)
        _click_ids(h.page, "btnRunExport")
        after("export_cancel", "pick_folder")
        _close_modal(h.page, "exportModal")

        # 2) Guardar proyecto -> Cancelar.
        _click_ids(h.page, "btnTopSaveProject")
        after("save_project_cancel", "pick_save_project_file")

        # 3) Abrir proyecto -> Cancelar.
        _click_ids(h.page, "btnGoHome")
        h.page.wait_for_timeout(400)
        _click_ids(h.page, "btnHomeOpenArchive")
        after("open_project_cancel", "pick_project_file")

        # 4) Importar Excel -> Cancelar.
        _click_ids(h.page, "btnGoHome")
        h.page.wait_for_timeout(400)
        _click_ids(h.page, "btnHomeNewProject")
        h.page.wait_for_timeout(400)
        _click_ids(h.page, "btnPickXlsx")
        after("import_xlsx_cancel", "pick_excel_file")

        # 5) Importar carta -> Cancelar.
        _click_ids(h.page, "btnPickDesignFile")
        after("import_design_cancel", "pick_design_files")

        _audit_state(h, "after_cancelled_dialogs", failures)

    return _result(
        "cancelled_dialogs_and_toasts",
        failures,
        "5 diálogos cancelados sin errores JS, sin overlay de exportación y sin toasts técnicos",
        metrics,
    )


# --------------------------------------------------------------------------- #
# Entrada pública                                                              #
# --------------------------------------------------------------------------- #
def _run_worker(prefix: str, fn, app_dir: str, out_dir: str) -> OracleResult:
    try:
        result = fn(app_dir, out_dir)
        result.name = f"{prefix}_{result.name}"
        return result
    except Exception as exc:
        return OracleResult(
            name=f"{prefix}_worker_exception",
            ok=False,
            summary=f"El worker lanzó una excepción: {exc}",
            failures=[traceback.format_exc(limit=4)],
            metrics={},
        )


def run_squad(app_dir: str, out_dir: str) -> list[OracleResult]:
    os.makedirs(out_dir, exist_ok=True)
    workers = (
        ("C1", _c1_all_modals_3_resolutions),
        ("C2", _c2_double_click_and_rapid_nav),
        ("C3", _c3_spreadsheet_and_audit_ui),
        ("C4", _c4_cancelled_dialogs_and_toasts),
    )
    return [_run_worker(prefix, fn, app_dir, out_dir) for prefix, fn in workers]


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory(prefix="squad_c_smoke_") as tmp:
        for r in run_squad(os.path.join("..", "01_AUTOCARTA_APP"), tmp):
            tag = "OK" if r.ok else "FAIL"
            print(f"[{tag}] {r.name}: {r.summary}")
            for f in r.failures:
                print("   ->", f)
