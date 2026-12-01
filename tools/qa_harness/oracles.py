"""Los 5 Oráculos Deterministas de QA Visual para AutoCarta ($0, 0% IA).

Cada oráculo devuelve un dict estandarizado:
    {"name": str, "ok": bool, "summary": str, "failures": list[str], "metrics": dict}
"""
from __future__ import annotations

import base64
import glob
import io
import os
import re
import sqlite3
import tempfile
import shutil

import numpy as np
from PIL import Image

_RAW_TECH_ERROR_RE = re.compile(
    r"Traceback|BadZipFile|AttributeError|IntegrityError|InvalidOperation|"
    r"NoneType|KeyError|TypeError|OperationalError|File is not a zip file",
    re.IGNORECASE,
)


def _decode_data_uri(uri: str) -> np.ndarray:
    raw = base64.b64decode(str(uri).split(",", 1)[1])
    return np.asarray(Image.open(io.BytesIO(raw)).convert("RGB"))


# --------------------------------------------------------------------------- #
# Oráculo 1: Auditoría DOM/CSS anti-recortes + consola JS + toasts en español #
# --------------------------------------------------------------------------- #
_DOM_AUDIT_JS = """() => {
  const issues = [];
  const vw = window.innerWidth;
  const vh = window.innerHeight;

  const isVisible = (el) => {
    if (!el || el.hidden) return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };

  // 1) Revisar recortes verticales en <details open>, .check-row, .modal-card y controles visibles
  const selectors = [
    'details[open]',
    'details[open] .export-advanced-body',
    'details[open] .check-row',
    '.modal-backdrop:not([hidden]) .modal-card',
    '.modal-backdrop:not([hidden]) .form-block',
    '.modal-backdrop:not([hidden]) button',
  ];
  for (const sel of selectors) {
    for (const el of document.querySelectorAll(sel)) {
      if (!isVisible(el)) continue;
      const st = getComputedStyle(el);
      const ovY = st.overflowY;
      if ((ovY === 'hidden' || ovY === 'clip') && el.scrollHeight > el.clientHeight + 3) {
        issues.push({
          kind: 'vertical_clip',
          selector: sel,
          id: el.id || '',
          className: el.className || '',
          text: (el.innerText || '').trim().slice(0, 80),
          scrollHeight: el.scrollHeight,
          clientHeight: el.clientHeight,
        });
      }
      // Verificar que si un hijo directo visible dentro de details[open] se sale del cuadro padre
      if (sel === 'details[open]') {
        const pr = el.getBoundingClientRect();
        for (const child of el.querySelectorAll('.check-row, select, input, label')) {
          if (!isVisible(child)) continue;
          const cr = child.getBoundingClientRect();
          if (cr.bottom > pr.bottom + 2) {
            issues.push({
              kind: 'child_overflow_details',
              id: el.id || '',
              text: (child.innerText || child.id || '').trim().slice(0, 80),
              childBottom: Math.round(cr.bottom),
              parentBottom: Math.round(pr.bottom),
            });
          }
        }
      }
    }
  }

  // 2) Verificar que el modal activo no se salga del viewport
  for (const card of document.querySelectorAll('.modal-backdrop:not([hidden]) .modal-card')) {
    if (!isVisible(card)) continue;
    const r = card.getBoundingClientRect();
    if (r.top < -2 || r.bottom > vh + 2 || r.left < -2 || r.right > vw + 2) {
      issues.push({
        kind: 'modal_outside_viewport',
        rect: {top: Math.round(r.top), bottom: Math.round(r.bottom), left: Math.round(r.left), right: Math.round(r.right)},
        viewport: {vw, vh},
      });
    }
  }

  // 3) Capturar toasts visibles
  const toasts = Array.from(document.querySelectorAll('#toastStack .toast'))
    .map((t) => ({text: (t.textContent || '').trim(), isError: t.classList.contains('is-error')}));

  return {issues, toasts, viewport: {vw, vh}};
}"""


def oracle_dom_layout_and_console(edge_session, *, label: str = "ui") -> dict:
    """Detecta recortes CSS, modales fuera de pantalla, errores JS y tracebacks en toasts."""
    audit = edge_session.page.evaluate(_DOM_AUDIT_JS)
    failures: list[str] = []
    for err in edge_session.console_errors:
        failures.append(f"console.error: {err}")
    for err in edge_session.page_errors:
        failures.append(f"pageerror: {err}")
    for iss in audit.get("issues") or []:
        failures.append(f"layout[{label}]: {iss}")
    for toast in audit.get("toasts") or []:
        if _RAW_TECH_ERROR_RE.search(toast.get("text") or ""):
            failures.append(f"raw_tech_toast: {toast['text']}")
    return {
        "name": f"dom_layout_and_console:{label}",
        "ok": not failures,
        "summary": (
            f"0 recortes CSS, 0 errores JS ({audit['viewport']['vw']}x{audit['viewport']['vh']})"
            if not failures else f"{len(failures)} anomalía(s) UI/CSS/JS"
        ),
        "failures": failures,
        "metrics": {
            "viewport": audit.get("viewport"),
            "console_errors": len(edge_session.console_errors),
            "page_errors": len(edge_session.page_errors),
            "layout_issues": len(audit.get("issues") or []),
        },
    }


# --------------------------------------------------------------------------- #
# Oráculo 2: Paridad exacta fast_path vs render completo al editar precios    #
# --------------------------------------------------------------------------- #
def oracle_preview_fast_path_parity(
    bridge,
    manifest_path: str,
    db_path: str,
    variant_id: int,
    page_slug: str,
    edits: list[tuple[int, str]],
) -> dict:
    """Edita precios secuencialmente y verifica 0 píxeles de diferencia vs render completo."""
    from autocarta import preview_engine as PE

    PE._CACHE = PE.PreviewCache()
    r_init = PE.render_page_preview(
        manifest_path=manifest_path, db_path=db_path, variant_id=variant_id,
        page_slug=page_slug, icc_profile="Coated FOGRA39",
        highlight_changes=False, prewarm=False,
    )
    if not r_init.get("ok"):
        return {
            "name": f"preview_fast_path_parity:{page_slug}",
            "ok": False,
            "summary": f"Render inicial falló: {r_init.get('error')}",
            "failures": [str(r_init.get("error"))],
            "metrics": {},
        }

    timings = []
    fast_flags = []
    last_fast = None
    for ppid, new_val in edits:
        eres = bridge.edit_cell(ppid, str(new_val), "none", True)
        if not eres.get("ok"):
            return {
                "name": f"preview_fast_path_parity:{page_slug}",
                "ok": False,
                "summary": f"edit_cell({ppid}, {new_val}) falló: {eres.get('error')}",
                "failures": [str(eres.get("error"))],
                "metrics": {},
            }
        last_fast = PE.render_page_preview(
            manifest_path=manifest_path, db_path=db_path, variant_id=variant_id,
            page_slug=page_slug, icc_profile="Coated FOGRA39",
            highlight_changes=False, prewarm=False,
        )
        timings.append(float(last_fast.get("render_ms") or 0.0))
        fast_flags.append(bool(last_fast.get("fast_path")))

    PE._CACHE = PE.PreviewCache()
    r_full = PE.render_page_preview(
        manifest_path=manifest_path, db_path=db_path, variant_id=variant_id,
        page_slug=page_slug, icc_profile="Coated FOGRA39",
        highlight_changes=False, prewarm=False,
    )
    a_fast = _decode_data_uri(last_fast["image_data_uri"])
    a_full = _decode_data_uri(r_full["image_data_uri"])
    diff = np.abs(a_fast.astype(np.int16) - a_full.astype(np.int16)).max(axis=2)
    diff_px = int((diff > 2).sum())
    max_diff = int(diff.max())

    failures = []
    if diff_px > 0:
        failures.append(
            f"fast_path difiere del render completo en {diff_px} px (max_diff={max_diff})"
        )
    return {
        "name": f"preview_fast_path_parity:{page_slug}",
        "ok": not failures,
        "summary": (
            f"0 px de diferencia (max_diff={max_diff}), {len(edits)} ediciones "
            f"en {timings} ms (fast_path={fast_flags})"
        ),
        "failures": failures,
        "metrics": {
            "diff_px": diff_px,
            "max_diff": max_diff,
            "fast_render_ms": timings,
            "full_render_ms": float(r_full.get("render_ms") or 0.0),
            "fast_path_flags": fast_flags,
        },
        "preview_fast_rgb": a_fast,
    }


# --------------------------------------------------------------------------- #
# Oráculo 3: Paridad Export 1 pág 300 DPI (sin manchas ni sangrado de Pag N)  #
# --------------------------------------------------------------------------- #
def oracle_export_300dpi_parity(
    bridge,
    ws_dir: str,
    template_id: int,
    category_code: str,
    page_slug: str,
    *,
    dish_region_max_x: int = 2200,
    compiled_bg_path: str | None = None,
    crop_out_path: str | None = None,
) -> dict:
    """Exporta 1 página a 300 DPI y valida 0 manchas en platos/fotos y 0 sangrado de otra página."""
    out_with = tempfile.mkdtemp(prefix="qa_exp_with_")
    out_nolink = tempfile.mkdtemp(prefix="qa_exp_nolink_")
    try:
        res1 = bridge.export_formats(
            [template_id], category_code,
            {"jpg": True, "pdf": False, "tif": False, "page_slugs": [page_slug]},
            "Coated FOGRA39", out_with,
        )
        if not res1.get("ok"):
            return {
                "name": f"export_300dpi_parity:{page_slug}",
                "ok": False,
                "summary": f"export_formats falló: {res1.get('error')}",
                "failures": [str(res1.get("error"))],
                "metrics": {},
            }
        jpgs1 = sorted(glob.glob(os.path.join(out_with, "**", "*.jpg"), recursive=True))
        if not jpgs1:
            return {
                "name": f"export_300dpi_parity:{page_slug}",
                "ok": False,
                "summary": "No se generó ningún JPG",
                "failures": ["0 JPG generados"],
                "metrics": {},
            }
        im1 = Image.open(jpgs1[0]).convert("RGB")
        a1 = np.asarray(im1)
        if crop_out_path:
            os.makedirs(os.path.dirname(os.path.abspath(crop_out_path)), exist_ok=True)
            im1.crop((350, 250, min(2400, im1.width), min(2100, im1.height))).resize((820, 740)).save(crop_out_path)

        # Comparar contra copia sin price_link_groups (si no movió platillos -> 0 px distintos en zona de platos)
        db_tmp = os.path.join(ws_dir, "data", "autocarta.sqlite")
        conn = sqlite3.connect(db_tmp)
        conn.execute("DELETE FROM price_link_groups WHERE template_id=?", (template_id,))
        conn.commit()
        conn.close()

        res2 = bridge.export_formats(
            [template_id], category_code,
            {"jpg": True, "pdf": False, "tif": False, "page_slugs": [page_slug]},
            "Coated FOGRA39", out_nolink,
        )
        jpgs2 = sorted(glob.glob(os.path.join(out_nolink, "**", "*.jpg"), recursive=True))
        a2 = np.asarray(Image.open(jpgs2[0]).convert("RGB"))

        xlim = min(dish_region_max_x, a1.shape[1], a2.shape[1])
        diff = np.abs(a1[:, :xlim].astype(np.int16) - a2[:, :xlim].astype(np.int16)).max(axis=2)
        corrupted_px = int((diff > 5).sum())
        max_diff = int(diff.max())

        failures = []
        if corrupted_px > 0:
            failures.append(f"Zona de platos/fotos (x<{xlim}) alterada en {corrupted_px} px (max_diff={max_diff})")

        # Anti-sangrado entre páginas: comparar versión reducida contra el fondo compilado de ESA página
        bg_corr = None
        if compiled_bg_path and os.path.isfile(compiled_bg_path):
            with Image.open(compiled_bg_path) as bim:
                bg_small = np.asarray(bim.convert("RGB").resize((240, 340)))
            exp_small = np.asarray(im1.resize((240, 340)))
            # Correlación en el 65% izquierdo (zona de platos/fotos, excluyendo precios a la derecha)
            v1 = bg_small[:, :155].astype(np.float64).ravel()
            v2 = exp_small[:, :155].astype(np.float64).ravel()
            bg_corr = float(np.corrcoef(v1, v2)[0, 1])
            if bg_corr < 0.90:
                failures.append(
                    f"Posible sangrado de otra página: correlación con fondo compilado = {bg_corr:.3f} (<0.90)"
                )

        return {
            "name": f"export_300dpi_parity:{page_slug}",
            "ok": not failures,
            "summary": (
                f"{im1.width}x{im1.height} px, {corrupted_px} px dañados en platos/fotos, "
                f"correlación página={bg_corr:.4f}" if bg_corr is not None
                else f"{im1.width}x{im1.height} px, {corrupted_px} px dañados"
            ),
            "failures": failures,
            "metrics": {
                "width": im1.width,
                "height": im1.height,
                "corrupted_px": corrupted_px,
                "max_diff": max_diff,
                "page_bg_correlation": round(bg_corr, 4) if bg_corr is not None else None,
            },
        }
    finally:
        shutil.rmtree(out_with, ignore_errors=True)
        shutil.rmtree(out_nolink, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Oráculo 4: Borrado permanente aunque luego se descarten cambios al cerrar   #
# --------------------------------------------------------------------------- #
def oracle_delete_and_discard_persistence(ws_dir: str, brand_code: str) -> dict:
    """Borra una marca, ensucia la sesión, cierra descartando y verifica que NO resucite."""
    from autocarta.webview_bridge import AutoCartaBridge

    db_path = os.path.join(ws_dir, "data", "autocarta.sqlite")
    b = AutoCartaBridge(workspace_dir=ws_dir)
    try:
        res_del = b.delete_brand(brand_code)
        if not res_del.get("ok"):
            return {
                "name": "delete_and_discard_persistence",
                "ok": False,
                "summary": f"delete_brand({brand_code}) falló: {res_del.get('error')}",
                "failures": [str(res_del.get("error"))],
                "metrics": {},
            }
        b._session_dirty = True
        res_close = b.confirm_app_close(None, True)
        if not res_close.get("ok"):
            return {
                "name": "delete_and_discard_persistence",
                "ok": False,
                "summary": f"confirm_app_close falló: {res_close.get('error')}",
                "failures": [str(res_close.get("error"))],
                "metrics": {},
            }
    finally:
        b.close()

    conn = sqlite3.connect(db_path)
    try:
        remaining = [r[0] for r in conn.execute("SELECT code FROM brands ORDER BY id")]
    finally:
        conn.close()
    resurrected = any(str(c).upper() == str(brand_code).upper() for c in remaining)
    failures = [f"La marca '{brand_code}' resucitó tras descartar cambios al cerrar"] if resurrected else []
    return {
        "name": "delete_and_discard_persistence",
        "ok": not failures,
        "summary": (
            f"Marca '{brand_code}' eliminada permanentemente (marcas restantes: {remaining})"
            if not failures else failures[0]
        ),
        "failures": failures,
        "metrics": {"deleted_brand": brand_code, "remaining_brands": remaining},
    }


# --------------------------------------------------------------------------- #
# Oráculo 5: Fuentes variables (fvar), categorías limpias y prefijos de marca #
# --------------------------------------------------------------------------- #
def oracle_fonts_sections_and_brand_dedupe(bridge, ws_dir: str) -> dict:
    """Valida instancias fvar reales, 1 sola categoría en Pag 13 Bebidas y prefijos de marca."""
    from autocarta.inspector import fonts_check as FC
    from autocarta.onboarding import _derive_brand_code

    failures = []
    metrics = {}

    # 1) Fuentes variables reales en esta PC (si Work Sans variable está instalada)
    inst = FC.scan_installed_fonts()
    fams = FC.list_installed_font_families(inst)
    ws_styles = sorted((fams.get("WorkSans") or {}).keys())
    metrics["work_sans_variations"] = len(ws_styles)
    if ws_styles and len(ws_styles) < 10:
        failures.append(f"WorkSans solo detecta {len(ws_styles)} variaciones (esperado >=10 fvar)")

    # 2) Categorías en Pag 13 Bebidas MVC (no debe partirse en PAG 13 + NUEVO)
    sheet = bridge.list_sheet_rows("PUEBLA", "General", "bebidas")
    p13_rows = [r for r in (sheet.get("rows") or []) if r.get("page_name") == "Pag 13"]
    p13_secs = sorted(set(r.get("display_section") or r.get("section") for r in p13_rows))
    metrics["pag13_rows"] = len(p13_rows)
    metrics["pag13_sections"] = p13_secs
    if p13_rows and len(p13_secs) != 1:
        failures.append(f"Pag 13 Bebidas partida en múltiples categorías: {p13_secs}")

    # 3) Dos proyectos distintos con mismo prefijo de 8 letras no deben colisionar
    from autocarta.db.repository import CatalogRepository
    repo = CatalogRepository(os.path.join(ws_dir, "data", "autocarta.sqlite"))
    try:
        c1 = _derive_brand_code("Sin título - QA Prueba A", "a.psd", repo.conn)
        repo.ensure_brand(c1, "Sin título - QA Prueba A")
        c2 = _derive_brand_code("Sin título - QA Prueba B", "b.psd", repo.conn)
        metrics["brand_dedupe_codes"] = [c1, c2]
        if c1 == c2:
            failures.append(f"Colisión de código de marca: '{c1}' == '{c2}' para proyectos distintos")
    finally:
        repo.close()

    return {
        "name": "fonts_sections_and_brand_dedupe",
        "ok": not failures,
        "summary": (
            f"WorkSans={len(ws_styles)} var., Pag 13={p13_secs}, prefijos={metrics.get('brand_dedupe_codes')}"
        ),
        "failures": failures,
        "metrics": metrics,
    }
