"""Corpus sintético determinista de la Auditoría (cartas A-D, dev-only).

Cada carta es autocontenida en un temporal desechable, parte del fixture
sintético de ``tools.empirical_eval.cases`` y nunca toca originales ni la
app instalada. Las cuatro funciones devuelven el mismo outcome que
``personas.py`` (``findings``/``artifacts``/``skipped_reason``) y registran
el perfil ``corpus_auditoria`` para que ``rerun_finding`` las re-ejecute.
Sin dependencias nuevas: stdlib + numpy/Pillow/openpyxl ya presentes.
"""
from __future__ import annotations

import base64
import copy
import io
import json
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

import numpy as np
from PIL import Image

try:
    from tools.bug_hunter.schema import atomic_write_text, make_bug_finding
except ImportError:  # ejecución como módulo suelto dentro del paquete
    from .schema import atomic_write_text, make_bug_finding  # type: ignore

try:
    from tools.empirical_eval.cases import build_synthetic_card_fixture
except Exception:  # pragma: no cover
    build_synthetic_card_fixture = None  # type: ignore

PERSONA_ID = "corpus_auditoria"
PERSONA_LABEL = "Corpus de auditoría (cartas A-D)"
DPI_REVIEW_THRESHOLD = 250

_DRIVE_RE = re.compile(r"[A-Za-z]:\\[^\s\"']+|\\\\[^\s\"']+")


def _clean(text, *roots) -> str:
    msg = str(text or "")
    for root in roots:
        if root:
            msg = msg.replace(str(root), ".")
    msg = _DRIVE_RE.sub("<ruta>", msg)
    return " ".join(msg.split())[:600]


def _finding(check_id, title, severity, steps, expected, actual, params,
             metrics=None, roots=()) -> dict:
    return make_bug_finding(
        bug_id="BH-%s-%s" % (PERSONA_ID.upper(), check_id.upper()),
        persona=PERSONA_ID,
        persona_label=PERSONA_LABEL,
        title=_clean(title, *roots),
        severity=severity,
        area="auditoria",
        summary=_clean(actual, *roots)[:300],
        steps_to_reproduce=[_clean(s, *roots) for s in steps],
        expected=_clean(expected, *roots),
        actual=_clean(actual, *roots),
        reproducer={"persona": PERSONA_ID, "check_id": check_id,
                    "params": dict(params or {})},
        artifacts=[],
        metrics=dict(metrics or {}),
    )


def _outcome(findings=None, skipped_reason=None) -> dict:
    return {"findings": list(findings or []), "artifacts": [],
            "skipped_reason": skipped_reason}


def _fail(check_id, title, severity, steps, expected, failures, params,
          metrics=None, roots=()) -> dict:
    return _outcome(findings=[_finding(
        check_id, title, severity, steps, expected,
        "; ".join(failures[:5]), params, metrics=metrics, roots=roots)])


def _dec(value) -> Decimal | None:
    try:
        return Decimal(str(value).strip().replace("$", "").replace(",", ""))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(
        "file:%s?mode=ro" % Path(db_path).resolve().as_posix(), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _price_map(db_path: Path, variant_id) -> dict[int, Decimal]:
    conn = _connect_ro(db_path)
    try:
        rows = conn.execute(
            "SELECT id, final_price, current_price FROM product_prices"
            " WHERE variant_id=? AND active_in_variant=1 ORDER BY id",
            (int(variant_id),)).fetchall()
    finally:
        conn.close()
    out: dict[int, Decimal] = {}
    for row in rows:
        value = _dec(row["final_price"]) or _dec(row["current_price"])
        if value is not None:
            out[int(row["id"])] = value
    return out


@contextmanager
def _bridge(ws_dir: Path):
    from autocarta.webview_bridge import AutoCartaBridge

    bridge = AutoCartaBridge(workspace_dir=str(ws_dir))
    try:
        from tools.qa_harness.bridge_harness import MockWindow
    except Exception:
        MockWindow = None  # type: ignore
    if MockWindow is not None:
        try:
            bridge._window = MockWindow()
        except Exception:
            pass
    try:
        yield bridge
    finally:
        bridge.close()


def _fixture(root: Path) -> dict:
    if build_synthetic_card_fixture is None:
        raise RuntimeError("build_synthetic_card_fixture no disponible")
    return build_synthetic_card_fixture(root)


def _render(manifest_path, db_path, variant_id, page_slug, overrides=None):
    from autocarta import preview_engine

    res = preview_engine.render_page_preview(
        str(manifest_path), str(db_path), int(variant_id), str(page_slug),
        price_overrides=overrides, use_dirty_rects=False, prewarm=False,
        shrink_to_fit=False, max_height=1000)
    arr = None
    if res.get("ok") and res.get("image_data_uri"):
        raw = base64.b64decode(res["image_data_uri"].split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as im:
            arr = np.asarray(im.convert("RGB")).astype(np.int16)
    return res, arr


def _manifest_boxes(manifest_path: Path, fx: dict) -> list[dict]:
    data = json.loads(Path(manifest_path).read_text(encoding="utf-8-sig"))
    boxes = []
    for page in data.get("pages") or []:
        pw = float(page.get("width") or fx.get("width") or 0)
        ph = float(page.get("height") or fx.get("height") or 0)
        for layer in page.get("price_layers") or []:
            bbox = layer.get("bbox") or {}
            if bbox:
                boxes.append({"top": float(bbox.get("top") or 0),
                              "left": float(bbox.get("left") or 0),
                              "bottom": float(bbox.get("bottom") or 0),
                              "right": float(bbox.get("right") or 0),
                              "page_width": pw, "page_height": ph,
                              "product_id": int(
                                  ((layer.get("slots") or [{}])[0]).get("product_id") or 0)})
    return boxes


def _scale_box(box: dict, arr: np.ndarray) -> tuple[int, int, int, int]:
    pw, ph = box.get("page_width") or 0, box.get("page_height") or 0
    sx = (arr.shape[1] / pw) if pw else 1.0
    sy = (arr.shape[0] / ph) if ph else 1.0
    return (max(0, int(round(float(box["top"]) * sy))),
            max(0, int(round(float(box["left"]) * sx))),
            min(arr.shape[0], int(round(float(box["bottom"]) * sy))),
            min(arr.shape[1], int(round(float(box["right"]) * sx))))


def _ink_box(arr: np.ndarray, box: dict) -> tuple[int, int, int] | None:
    """(ancho, alto, right) de la tinta dentro de la caja del precio."""
    top, left, bottom, right = _scale_box(box, arr)
    if bottom <= top or right <= left:
        return None
    crop = arr[top:bottom, left:right]
    corner = crop[0, 0].astype(np.int16)
    ink = np.abs(crop - corner).max(axis=2) > 40
    if not ink.any():
        return None
    ys, xs = np.nonzero(ink)
    return (int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1),
            int(left + xs.max()))


def _diff_outside(base: np.ndarray, edited: np.ndarray, boxes: list[dict],
                  margin: float = 40.0) -> int:
    if base.shape != edited.shape or base.size == 0:
        return int(max(base.size, edited.size))
    changed = np.abs(base - edited).max(axis=2) > 0
    allowed = np.zeros(changed.shape, dtype=bool)
    h, w = changed.shape
    for box in boxes:
        top, left, bottom, right = _scale_box(box, edited)
        t, l = max(0, int(top - margin)), max(0, int(left - margin))
        b, r = min(h, int(bottom + margin)), min(w, int(right + margin))
        if b > t and r > l:
            allowed[t:b, l:r] = True
    return int((changed & ~allowed).sum())


def _column_order_ok() -> tuple[bool, list[int]]:
    """Orden de dos columnas (izq. arriba↓, luego der. arriba↓) del motor."""
    def slot(idx, x, y):
        return {"id": idx, "token_start": 0,
                "bbox": {"left": float(x), "top": float(y),
                         "right": float(x + 200), "bottom": float(y + 40)}}

    shuffled = [slot(5, 2100, 550), slot(1, 900, 100), slot(4, 2100, 350),
                slot(2, 900, 300), slot(6, 2100, 150), slot(3, 900, 500)]
    try:
        from autocarta.webview_bridge import _order_page_slots
        ordered = [int(s["id"]) for s in _order_page_slots(list(shuffled))]
    except Exception:
        from autocarta.blueprint.spatial_order import compute_page_visual_order
        ordered = [int(s["id"]) for s in compute_page_visual_order(list(shuffled), 2600)]
    return ordered == [1, 2, 3, 6, 4, 5], ordered


# --------------------------------------------------------------------------- #
# Carta A — sencilla                                                          #
# --------------------------------------------------------------------------- #
def check_carta_a_sencilla(out_dir: Path, app_dir, params: dict) -> dict:
    check_id = "check_carta_a_sencilla"
    before_prices = [Decimal("9"), Decimal("63"), Decimal("999")]
    after_prices = [Decimal("19"), Decimal("126"), Decimal("1049")]
    steps = [
        "En un temporal, crea la carta sintética y deja los 3 precios en $9, $63 y $999.",
        "Cámbialos a $19, $126 y $1049 con edit_cell; verifica BD exacta, orden por columnas (izquierda arriba↓, derecha arriba↓) y shrink_to_fit=False por defecto.",
        "Renderiza antes/después con shrink_to_fit=False: la altura de la letra no cambia y hay 0 píxeles fuera de las zonas de precio expandidas (+40).",
    ]
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_corpus_a_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp,)
        fx = _fixture(tmp_path / "ws")
        db_path = Path(fx["db_path"])
        manifest_path = Path(fx["manifest_path"])
        variant_id = int(fx["variant_id"])
        products = fx["products"][:3]
        with _bridge(Path(fx["work_dir"])) as bridge:
            for prod, price in zip(products, before_prices):
                res = bridge.edit_cell(int(prod["price_id"]), str(price))
                if not res.get("ok"):
                    failures.append("no se pudo dejar $%s: %s" % (price, res.get("error", "")))
            for prod, price in zip(products, after_prices):
                res = bridge.edit_cell(int(prod["price_id"]), str(price))
                if not res.get("ok"):
                    failures.append("no se pudo pasar a $%s: %s" % (price, res.get("error", "")))
        got = _price_map(db_path, variant_id)
        for prod, price in zip(products, after_prices):
            if got.get(int(prod["price_id"])) != price:
                failures.append("precio %s quedó en %s y se esperaba %s"
                                % (prod["price_id"], got.get(int(prod["price_id"])), price))
        order_ok, ordered = _column_order_ok()
        if not order_ok:
            failures.append("orden por columnas incorrecto: %s (esperado [1, 2, 3, 6, 4, 5])" % ordered)
        try:
            from autocarta.exporter.standalone_exporter import ExportOptions
            if ExportOptions().shrink_to_fit is not False:
                failures.append("ExportOptions por defecto encendió shrink_to_fit")
        except Exception as exc:
            failures.append("no se pudo verificar shrink_to_fit por defecto: %s" % exc)
        boxes = _manifest_boxes(manifest_path, fx)
        base_over = {int(p["product_id"]): str(v) for p, v in zip(products, before_prices)}
        new_over = {int(p["product_id"]): str(v) for p, v in zip(products, after_prices)}
        _rb, arr_b = _render(manifest_path, db_path, variant_id, fx["page_slug"], base_over)
        res_e, arr_e = _render(manifest_path, db_path, variant_id, fx["page_slug"], new_over)
        outside = -1
        if arr_b is None or arr_e is None:
            failures.append("la vista previa de la Carta A no renderizó: %s" % res_e.get("error", ""))
        else:
            outside = _diff_outside(arr_b, arr_e, boxes, margin=40.0)
            if outside:
                failures.append("%d píxeles fuera de la zona expandida (+40)" % outside)
            by_product = {b["product_id"]: b for b in boxes}
            for prod in products:
                box = by_product.get(int(prod["product_id"]))
                if not box:
                    continue
                ink_b, ink_e = _ink_box(arr_b, box), _ink_box(arr_e, box)
                if ink_b and ink_e:
                    if abs(ink_e[1] - ink_b[1]) > 2:
                        failures.append("la altura de letra cambió %d→%d px en %s"
                                        % (ink_b[1], ink_e[1], prod["name"]))
                    if ink_e[2] >= arr_e.shape[1] - 4:
                        failures.append("$%s se cortó contra el borde en %s"
                                        % (new_over[int(prod["product_id"])], prod["name"]))
        if failures:
            return _fail(check_id, "Carta A: precios exactos, columnas y letra fija",
                         "high", steps,
                         "$9→$19, $63→$126, $999→$1049 exactos; izquierda↑↓ luego derecha↑↓; "
                         "shrink_to_fit=False; 0 píxeles fuera de zona+40",
                         failures, params, roots=roots,
                         metrics={"prices_after": [str(p) for p in after_prices],
                                  "column_order": ordered, "outside_px": outside})
    return _outcome()


# --------------------------------------------------------------------------- #
# Carta B — tramposa                                                          #
# --------------------------------------------------------------------------- #
def check_carta_b_tramposa(out_dir: Path, app_dir, params: dict) -> dict:
    check_id = "check_carta_b_tramposa"
    steps = [
        "Evalúa capas ocultas con is_layer_active_in_page (capa oculta, subgrupo oculto y raíz Pag N oculta como artboard): las ocultas nunca se activan y los dicts no mutan (0 flips).",
        "Ordena Pag 10/Pag 2/Pag 1/Pag 11 con natural_page_sort_key: debe dar 1, 2, 10, 11.",
        "Valida paridad visual con shadow_margin=40: un cambio dentro del margen pasa y uno lejos se detecta.",
        "Renderiza con una fuente inexistente en el manifiesto: la vista previa avisa en font_warnings (aproximada, no aprobación de imprenta); la carta limpia no avisa.",
    ]
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_corpus_b_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp,)
        fx = _fixture(tmp_path / "ws")
        db_path = Path(fx["db_path"])
        manifest_path = Path(fx["manifest_path"])

        from autocarta.blueprint.visibility import is_layer_active_in_page

        groups = [{"path": "Pag 1", "visible": False},
                  {"path": "Pag 1 / Oculto", "visible": False},
                  {"path": "Pag 1 / VisibleGrp", "visible": True},
                  {"path": "Pag 10", "visible": False},
                  {"path": "Pag 10 / Precios", "visible": True}]
        layers = [
            {"visible": True, "path": "Pag 1 / VisibleGrp / Precio"},
            {"visible": True, "path": "Pag 1 / Oculto / Precio"},
            {"visible": False, "path": "Pag 1 / VisibleGrp / Precio"},
            {"visible": True, "path": "Pag 10 / Precios / Precio"},
        ]
        snapshot = copy.deepcopy((layers, groups))
        active = [is_layer_active_in_page(layers[0], groups, "Pag 1"),
                  is_layer_active_in_page(layers[1], groups, "Pag 1"),
                  is_layer_active_in_page(layers[2], groups, "Pag 1"),
                  is_layer_active_in_page(layers[3], groups, "Pag 10")]
        if active != [True, False, False, True]:
            failures.append("visibilidad incorrecta (ok, subgrupo oculto, capa oculta, raíz Pag): %s" % active)
        if (layers, groups) != snapshot:
            failures.append("la evaluación de visibilidad mutó capas/grupos (flip de visibilidad)")

        from autocarta.blueprint.spatial_order import natural_page_sort_key

        natural = sorted(["Pag 10", "Pag 2", "Pag 1", "Pag 11"], key=natural_page_sort_key)
        if natural != ["Pag 1", "Pag 2", "Pag 10", "Pag 11"]:
            failures.append("orden natural de páginas incorrecto: %s" % natural)

        from autocarta.exporter.post_validator import validate_page_visual_parity

        bbox = {"top": 50, "left": 50, "bottom": 90, "right": 120}
        orig = np.full((200, 300), 200, dtype=np.uint8)
        orig[55:85, 55:115] = 0
        in_margin = orig.copy()
        in_margin[25:35, 55:115] = 0  # sombra dentro de bbox-40
        far = orig.copy()
        far[180:195, 250:285] = 0
        res_in = validate_page_visual_parity(orig, in_margin, [bbox], [bbox], shadow_margin=40)
        res_far = validate_page_visual_parity(orig, far, [bbox], [bbox], shadow_margin=40)
        if not res_in.get("ok"):
            failures.append("paridad con shadow_margin rechazó un cambio dentro del margen: %s" % res_in.get("failures"))
        if res_far.get("ok"):
            failures.append("paridad NO detectó un cambio lejos de la zona editada")

        res_clean, _arr = _render(manifest_path, db_path, fx["variant_id"], fx["page_slug"])
        man = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        for layer in man["pages"][0]["price_layers"]:
            for run in layer.get("style_runs") or []:
                run["font_name"] = "FuenteFantasmaInexistenteXYZ123"
        bad_manifest = manifest_path.parent / "manifest_badfont.json"
        bad_manifest.write_text(json.dumps(man), encoding="utf-8")
        res_bad, _arr2 = _render(bad_manifest, db_path, fx["variant_id"], fx["page_slug"])
        bad_warnings = res_bad.get("font_warnings") or []
        if not res_bad.get("ok"):
            failures.append("la vista previa con fuente faltante no renderizó: %s" % res_bad.get("error", ""))
        elif not any("FuenteFantasmaInexistenteXYZ123" in str(w) for w in bad_warnings):
            failures.append("sin aviso font_warnings para la fuente faltante (llegó %s)" % bad_warnings)
        if res_clean.get("font_warnings"):
            failures.append("la carta limpia también avisa de fuentes: %s" % res_clean.get("font_warnings"))
        if failures:
            return _fail(check_id, "Carta B: ocultas, orden Pag 2<Pag 10, sombra y fuente faltante",
                         "high", steps,
                         "Ocultas inactivas sin flips; Pag 1<2<10<11; sombra dentro de +40 pasa y lejos falla; "
                         "font_warnings solo con fuente faltante",
                         failures, params, roots=roots,
                         metrics={"natural_order": natural, "active": active,
                                  "font_warnings_bad": [str(w) for w in bad_warnings]})
    return _outcome()


# --------------------------------------------------------------------------- #
# Carta C — dos sucursales                                                    #
# --------------------------------------------------------------------------- #
def _sur_prices(db_path: Path, sur_id: int) -> dict[int, Decimal]:
    return _price_map(db_path, sur_id)


def check_carta_c_dos_sucursales(out_dir: Path, app_dir, params: dict) -> dict:
    check_id = "check_carta_c_dos_sucursales"
    steps = [
        "En un temporal, crea Sucursal Norte (variante del fixture) y Sucursal Sur con los mismos platillos a precios distintos (+500), más un combo solo en Norte (sin precio en Sur).",
        "Arma un Excel con un platillo fantasma fuera de alcance y una coincidencia dudosa (Capuchino clasicoo): el fantasma va a altas y lo dudoso a ambiguos, nunca auto-aplicados.",
        "Aplica +10% solo a Norte con bulk_adjust, verifica 0 cambios en Sur, deshaz (undo_last_batch) y confirma restauración exacta de ambas.",
    ]
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_corpus_c_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp,)
        fx = _fixture(tmp_path / "ws")
        db_path = Path(fx["db_path"])
        variant_id = int(fx["variant_id"])  # Norte
        brand_id = int(fx["brand_id"])

        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("UPDATE variants SET name='Sucursal Norte' WHERE id=?", (variant_id,))
            sur_id = int(conn.execute(
                "INSERT INTO variants (brand_id, code, name) VALUES (?, 'sur', 'Sucursal Sur')",
                (brand_id,)).lastrowid)
            for prod in fx["products"]:
                sur_price = str(int(Decimal(str(prod["final_price"]))) + 500)
                conn.execute(
                    "INSERT INTO product_prices (product_id, variant_id, price_label,"
                    " current_price, final_price, active_in_variant, updated_at)"
                    " VALUES (?, ?, 'default', ?, ?, 1, '2026-01-01')",
                    (int(prod["product_id"]), sur_id, sur_price, sur_price))
            # Combo solo en Norte: sin fila de precio en Sur.
            from autocarta.excel.importer import canonical_name

            combo_id = int(conn.execute(
                "INSERT INTO products (brand_id, menu_type, section, canonical_name,"
                " display_name, portion, is_active, created_at, updated_at)"
                " VALUES (?, ?, 'Combos', ?, 'Combo familiar', NULL, 1,"
                " '2026-01-01', '2026-01-01')",
                (brand_id, fx["menu_type"], canonical_name("Combo familiar"))).lastrowid)
            conn.execute(
                "INSERT INTO product_prices (product_id, variant_id, price_label,"
                " current_price, final_price, active_in_variant, updated_at)"
                " VALUES (?, ?, 'default', '499', '499', 1, '2026-01-01')",
                (combo_id, variant_id))
            conn.commit()
        finally:
            conn.close()

        norte_before = _price_map(db_path, variant_id)
        sur_before = _sur_prices(db_path, sur_id)
        _conn = _connect_ro(db_path)
        try:
            sur_product_ids = {int(r[0]) for r in _conn.execute(
                "SELECT product_id FROM product_prices WHERE variant_id=? AND active_in_variant=1",
                (sur_id,))}
        finally:
            _conn.close()
        if len(sur_before) != 3 or combo_id in sur_product_ids:
            failures.append("Sur no quedó con los 3 precios base y sin combo: %s" % sur_before)

        try:
            from openpyxl import Workbook

            header = ["Cantidad", "Producto", "Precio actual", "% costo", "$ costo",
                      "% util", "$ util", "Incremento %", "$ incremento",
                      "Precio final", "Notas"]
            wb = Workbook()
            ws = wb.active
            ws.title = fx["menu_type"]
            ws.append(header)
            ws.append(["", "ANTOJITOS"])
            for name, price in [("Capuchino clasico", 999),
                                ("Platillo Fantasma Fuera Alcance", 777),
                                ("Capuchino clasicoo", 888)]:
                ws.append(["1", name, price, None, None, None, None, None, None, price, ""])
            xlsx_path = tmp_path / "carta_c.xlsx"
            wb.save(str(xlsx_path))
            wb.close()
            from autocarta.excel_sync import diff_excel_vs_catalog

            diff = diff_excel_vs_catalog(
                str(xlsx_path), str(db_path), brand_id, variant_id,
                selected_sheets=[{"sheet_name": fx["menu_type"],
                                  "menu_type": fx["menu_type"]}])
            if not diff.get("ok"):
                failures.append("diff_excel_vs_catalog no ok: %s" % diff.get("error", ""))
            else:
                to_add = {str(c.get("excel_name") or "") for c in diff.get("to_add_candidates") or []}
                ambiguous = {str(c.get("excel_name") or "") for c in diff.get("ambiguous_matches") or []}
                matched = {str(c.get("display_name") or "") for c in diff.get("matched") or []}
                if "Platillo Fantasma Fuera Alcance" not in to_add:
                    failures.append("el fantasma fuera de alcance no quedó en altas: %s" % sorted(to_add))
                if "Capuchino clasicoo" not in ambiguous:
                    failures.append("la coincidencia dudosa no quedó en ambiguos: %s" % sorted(ambiguous))
                if "Platillo Fantasma Fuera Alcance" in matched:
                    failures.append("el fantasma se emparejó como platillo real")
        except Exception as exc:
            failures.append("el cruce Excel de la Carta C tronó: %s" % _clean(exc, *roots))

        with _bridge(Path(fx["work_dir"])) as bridge:
            applied = bridge.bulk_adjust(fx["brand_code"], fx["variant_code"],
                                         "all", "percent", 10, dry_run=False)
            if not applied.get("ok"):
                failures.append("bulk_adjust solo-Norte falló: %s" % applied.get("error", ""))
            sur_after_bulk = _sur_prices(db_path, sur_id)
            if sur_after_bulk != sur_before:
                failures.append("precios de Sucursal Sur cambiaron con el ajuste de Norte: %s -> %s"
                                % (sur_before, sur_after_bulk))
            norte_after_bulk = _price_map(db_path, variant_id)
            if all(norte_after_bulk.get(pid) == v for pid, v in norte_before.items()):
                failures.append("el ajuste +10% no cambió ningún precio de Norte")
            undo = bridge.undo_last_batch()
            if not undo.get("ok"):
                failures.append("undo_last_batch falló: %s" % undo.get("error", undo.get("message", "")))
        if _price_map(db_path, variant_id) != norte_before:
            failures.append("tras undo, Norte no restauró exacto: %s -> %s"
                            % (norte_before, _price_map(db_path, variant_id)))
        if _sur_prices(db_path, sur_id) != sur_before:
            failures.append("tras undo, Sur no quedó intacto")
        if failures:
            return _fail(check_id, "Carta C: dos sucursales, Excel dudoso y undo exacto",
                         "critical", steps,
                         "Fantasma→altas y dudoso→ambiguos; +10% solo en Norte (0 cambios en Sur) "
                         "y undo restaura ambas exactas",
                         failures, params, roots=roots,
                         metrics={"norte_before": {str(k): str(v) for k, v in norte_before.items()},
                                  "sur_before": {str(k): str(v) for k, v in sur_before.items()}})
    return _outcome()


# --------------------------------------------------------------------------- #
# Carta D — imprenta y recuperación                                           #
# --------------------------------------------------------------------------- #
def _export(manifest_path, db_path, out_dir: Path):
    from autocarta.exporter.standalone_exporter import ExportOptions, export_from_manifest

    opts = ExportOptions(export_review_jpg=True, highlight_changes=False,
                         export_print_pdf=True, export_flat_tiff=False,
                         write_report_json=False, shrink_to_fit=False)
    return export_from_manifest(str(manifest_path), str(db_path), str(out_dir), opts)


def _find_export_file(report, out_dir: Path, suffix: str) -> Path | None:
    try:
        files = report.to_dict().get("files") or []
    except Exception:
        files = getattr(report, "files", []) or []
    for item in files:
        if isinstance(item, dict) and str(item.get("path") or "").lower().endswith(suffix):
            path = Path(item["path"])
            if path.is_file():
                return path
    hits = sorted(p for p in Path(out_dir).rglob("*%s" % suffix) if p.is_file())
    return hits[0] if hits else None


def _dpi_audit(path: Path) -> dict:
    """DPI real del JPG: <250 = solo revisión (review_only), no imprenta."""
    with Image.open(path) as im:
        dpi = im.info.get("dpi") or (0, 0)
    value = float(dpi[0] or 0)
    return {"dpi": value, "review_only": value < DPI_REVIEW_THRESHOLD}


def _load_rgb(path: Path) -> np.ndarray:
    with Image.open(path) as im:
        return np.asarray(im.convert("RGB")).astype(np.int16)


def _tmp_orphans(out_dir: Path) -> list[str]:
    if not Path(out_dir).is_dir():
        return []
    return sorted(p.name for p in Path(out_dir).rglob("*")
                  if p.is_file() and p.name.endswith(".tmp"))


def check_carta_d_imprenta_y_recuperacion(out_dir: Path, app_dir, params: dict) -> dict:
    check_id = "check_carta_d_imprenta_y_recuperacion"
    steps = [
        "Exporta la carta sintética a JPG+PDF de imprenta (300 DPI); una copia a 120 DPI debe marcarse review_only (DPI < 250).",
        "Simula una cancelación durante una escritura atómica: no debe quedar ningún .tmp huérfano.",
        "Repite la exportación dos veces: mismos nombres de archivo, JPG pixel-idéntico, PDF válido (%PDF) y 0 .tmp huérfanos.",
    ]
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bh_corpus_d_") as tmp:
        tmp_path = Path(tmp)
        roots = (tmp,)
        fx = _fixture(tmp_path / "ws")
        db_path = Path(fx["db_path"])
        manifest_path = Path(fx["manifest_path"])

        out1 = tmp_path / "exp1"
        report1 = _export(manifest_path, db_path, out1)
        jpg1 = _find_export_file(report1, out1, ".jpg")
        pdf1 = _find_export_file(report1, out1, ".pdf")
        if jpg1 is None:
            failures.append("la primera exportación no generó JPG")
        if pdf1 is None or pdf1.read_bytes()[:4] != b"%PDF":
            failures.append("la primera exportación no generó PDF válido")

        audit_good = _dpi_audit(jpg1) if jpg1 is not None else {"dpi": 0, "review_only": True}
        if audit_good["review_only"]:
            failures.append("el JPG de imprenta quedó review_only (dpi=%s, umbral %d)"
                            % (audit_good["dpi"], DPI_REVIEW_THRESHOLD))
        if jpg1 is not None:
            lowres = tmp_path / "pag_baja_120.jpg"
            with Image.open(jpg1) as im:
                im.convert("RGB").save(lowres, dpi=(120, 120))
            audit_low = _dpi_audit(lowres)
            if not audit_low["review_only"] or audit_low["dpi"] >= DPI_REVIEW_THRESHOLD:
                failures.append("la página a 120 DPI no se marcó review_only: %s" % audit_low)
        else:
            audit_low = {"dpi": 0, "review_only": False}

        # Cancelación simulada: escritura atómica que truena a la mitad.
        cancel_dir = tmp_path / "cancelada"
        try:
            atomic_write_text(cancel_dir / "salida.json", b"boom")  # type: ignore[arg-type]
            failures.append("la escritura cancelada debió tronar y no tronó")
        except Exception:
            pass
        if _tmp_orphans(cancel_dir):
            failures.append(".tmp huérfanos tras la cancelación: %s" % _tmp_orphans(cancel_dir))

        out2 = tmp_path / "exp2"
        report2 = _export(manifest_path, db_path, out1)  # repite sobre la misma carpeta
        report3 = _export(manifest_path, db_path, out2)
        jpg1b = _find_export_file(report2, out1, ".jpg")
        jpg2 = _find_export_file(report3, out2, ".jpg")
        pdf2 = _find_export_file(report3, out2, ".pdf")
        if pdf2 is None or pdf2.read_bytes()[:4] != b"%PDF":
            failures.append("la repetición no generó PDF válido")
        if jpg1 is not None and jpg1b is not None and jpg2 is not None:
            arr1, arr1b, arr2 = _load_rgb(jpg1), _load_rgb(jpg1b), _load_rgb(jpg2)
            if arr1.shape != arr1b.shape or int(np.abs(arr1 - arr1b).max(initial=0)) != 0:
                failures.append("repetir sobre la misma carpeta cambió el JPG")
            if arr1.shape != arr2.shape or int(np.abs(arr1 - arr2).max(initial=0)) != 0:
                failures.append("la segunda carpeta no produjo un JPG idéntico")
        else:
            failures.append("faltan JPG en alguna de las exportaciones repetidas")
        orphans = _tmp_orphans(out1) + _tmp_orphans(out2)
        if orphans:
            failures.append(".tmp huérfanos en la salida tras repetir: %s" % orphans)
        if failures:
            return _fail(check_id, "Carta D: DPI, cancelación sin .tmp y repetición consistente",
                         "high", steps,
                         "300 DPI pasa, 120 DPI review_only; cancelación sin .tmp; "
                         "repetición pixel-idéntica con PDF válido y 0 .tmp",
                         failures, params, roots=roots,
                         metrics={"dpi_good": audit_good["dpi"], "dpi_low": audit_low["dpi"],
                                  "review_only_low": bool(audit_low["review_only"])})
    return _outcome()


CORPUS_CHECKS = {
    "check_carta_a_sencilla": check_carta_a_sencilla,
    "check_carta_b_tramposa": check_carta_b_tramposa,
    "check_carta_c_dos_sucursales": check_carta_c_dos_sucursales,
    "check_carta_d_imprenta_y_recuperacion": check_carta_d_imprenta_y_recuperacion,
}

CHECK_IDS = tuple(CORPUS_CHECKS)

__all__ = [
    "PERSONA_ID", "PERSONA_LABEL", "DPI_REVIEW_THRESHOLD",
    "CHECK_IDS", "CORPUS_CHECKS",
    "check_carta_a_sencilla", "check_carta_b_tramposa",
    "check_carta_c_dos_sucursales", "check_carta_d_imprenta_y_recuperacion",
]
