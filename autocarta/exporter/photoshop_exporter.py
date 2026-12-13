"""Exportador seguro de TIFF editable con capas (Fase 3, Subtarea 3B).

Conecta ``BlueprintStore.load_blueprint`` + precios de ``CatalogRepository`` +
``tiff_psd_inspector.inspect_file`` + ``validator.plan_updates`` y ejecuta
``batch_update.jsx`` en UNA sola apertura de Photoshop (compilacion de fondos
+ edicion quirurgica + reviews + TIFF editable limpio).

Seguridad:
  * NUNCA sobrescribe el maestro: la salida se rechaza si coincide con el fuente.
  * Solo ``ready_updates`` validados entran al JOB; ``blocked``/``unconfirmed``
    se reportan (0 cambios a ciegas).
  * ``font_map`` determinista via ``photoshop_bridge.build_font_map``.
  * Re-inspeccion automatica del TIFF editable: precios 2027 en sus capas
    exactas, 0 caidas a MyriadPro-Regular, CMYK/300 DPI/ICC intactos.
  * El fuente se cierra con DONOTSAVECHANGES y Photoshop sale con ``quit``.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import shutil
import sqlite3
from decimal import Decimal

from autocarta import links_model
from autocarta.blueprint import matcher, validator
from autocarta.blueprint.store import BlueprintStore
from autocarta.blueprint.validator import plan_updates
from autocarta.blueprint.visibility import is_layer_active_in_page
from autocarta.db.repository import CatalogRepository
from autocarta.engines import photoshop_bridge as PB
from autocarta.engines.text_edit import adjust_ranges
from autocarta.inspector import fonts_check
from autocarta.inspector.tiff_psd_inspector import inspect_file

from . import template_compiler as TC

BATCH_JSX = TC.BATCH_JSX
MYRIAD = "MyriadPro-Regular"
# Regla 1: grupos raiz de pagina = "Pag N" (los artboards pueden estar ocultos).
_PAGE_ROOT_RE = re.compile(r"^pag\s*\d+", re.IGNORECASE)


def load_blueprint_readonly(db_path: str, template_id: int) -> dict:
    """``BlueprintStore.load_blueprint`` sobre una conexion estrictamente ro."""
    store = BlueprintStore.__new__(BlueprintStore)
    store.db_path = str(db_path)
    store.conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    store.conn.row_factory = sqlite3.Row
    try:
        return store.load_blueprint(template_id)
    finally:
        store.conn.close()


def load_db_prices(db_path: str, variant_id: int) -> dict:
    """{(product_id, price_label): Decimal} de precios 2027 activos (solo lectura)."""
    repo = CatalogRepository.open_readonly(db_path)
    try:
        rows = repo.conn.execute(
            "SELECT product_id, price_label, final_price, current_price "
            "FROM product_prices WHERE variant_id=? AND active_in_variant=1",
            (variant_id,)).fetchall()
    finally:
        repo.conn.close()
    prices = {}
    for r in rows:
        value = r["final_price"] or r["current_price"]
        if value is not None:
            prices[(r["product_id"], r["price_label"])] = Decimal(value)
    return prices


def check_output_safety(source_tif: str, *out_paths: str) -> None:
    """Rechaza cualquier salida que coincida con el archivo fuente original."""
    from autocarta import safety
    src = os.path.normcase(os.path.abspath(source_tif))
    for out in out_paths:
        if not out:
            continue
        dst = os.path.normcase(os.path.abspath(out))
        if (
            dst == src
            or safety.is_same_file_or_path(out, source_tif)
            or (os.path.exists(dst) and os.path.exists(src)
                and os.path.samefile(dst, src))
        ):
            raise ValueError(
                "salida rechazada: coincidiria con el maestro original %r (NUNCA se sobrescribe)"
                % source_tif)


def _norm_cr(text: str) -> str:
    text = (text or "").replace("\r\n", "\r").replace("\n", "\r")
    return text[:-1] if text.endswith("\r") else text


def _page_to_master_scale(inspect_result: dict, compiled_dir: str | None,
                          page_slug: str) -> tuple[float, float]:
    """Escala (sx, sy) de píxeles de página compilada (Ligas) a píxeles del maestro.

    ``price_link_groups`` guarda ``dx_offset/dy_offset/price_dy_offset`` en el
    espacio de ``preview_engine.page_dimensions`` (p. ej. 962x1400 en fondos
    compilados a 1400 px), mientras que Photoshop ``layer.translate`` opera en
    píxeles reales del documento maestro (p. ej. 2598x3780 a 300 DPI).
    """
    if not compiled_dir:
        return 1.0, 1.0
    manifest_path = os.path.join(str(compiled_dir), "manifest.json")
    if not os.path.isfile(manifest_path):
        return 1.0, 1.0
    doc_w = float(inspect_result.get("width") or 0.0)
    doc_h = float(inspect_result.get("height") or 0.0)
    if doc_w <= 0.0 or doc_h <= 0.0:
        return 1.0, 1.0
    try:
        from autocarta import preview_engine
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        pages = manifest.get("pages") or []
        norm_target = TC.page_slug(str(page_slug or ""))
        page = None
        for cand in pages:
            if str(cand.get("slug") or "") == str(page_slug) or (
                norm_target and TC.page_slug(str(cand.get("slug") or cand.get("name") or "")) == norm_target
            ):
                page = cand
                break
        if page is None and pages:
            page = pages[0]
        if page is None:
            return 1.0, 1.0
        page_w, page_h = preview_engine.page_dimensions(manifest, page, manifest_path)
        if page_w > 0 and page_h > 0:
            return doc_w / float(page_w), doc_h / float(page_h)
    except Exception:
        return 1.0, 1.0
    return 1.0, 1.0


def build_link_layout_moves(inspect_result: dict, blueprint: dict,
                            db_path: str | None,
                            compiled_dir: str | None = None) -> dict:
    template_id = (blueprint.get("template") or {}).get("id")
    if template_id is None or not db_path or not os.path.isfile(db_path):
        return {"layout_moves": [], "warnings": []}
    conn = None
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(db_path).replace("\\", "/"),
                               uri=True)
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='price_link_groups'"
        ).fetchone()
        if not exists:
            return {"layout_moves": [], "warnings": []}
        rows = conn.execute(
            "SELECT payload_json FROM price_link_groups WHERE template_id=? ORDER BY group_id",
            (int(template_id),),
        ).fetchall()
        groups = [links_model._group_from_dict(json.loads(row[0])) for row in rows]
    except Exception:
        return {"layout_moves": [], "warnings": []}
    finally:
        if conn is not None:
            conn.close()

    source_by_index = {int(layer["index"]): layer
                       for layer in inspect_result.get("layers") or []
                       if layer.get("index") is not None}
    source_groups = inspect_result.get("groups") or []
    moves_by_layer = {}
    conflicted = set()
    warnings = []

    def warning(page, layer):
        message = (
            "Página %s, capa %s: tiene movimientos individuales de ligas que solo se "
            "aplican en el render plano (JPG/PDF 0-PSD); el editable los conserva en "
            "la posición original." % (page, layer)
        )
        if message not in warnings:
            warnings.append(message)

    scale_cache: dict[str, tuple[float, float]] = {}

    def page_scale(slug: str) -> tuple[float, float]:
        key = str(slug or "")
        if key not in scale_cache:
            scale_cache[key] = _page_to_master_scale(inspect_result, compiled_dir, key)
        return scale_cache[key]

    def add_move(layer_index, dx, dy, fallback_page=""):
        layer_index = int(layer_index)
        layer = source_by_index.get(layer_index)
        if layer is None or not is_layer_active_in_page(layer, source_groups):
            return
        sx, sy = page_scale(fallback_page)
        dx = round(float(dx) * sx, 2)
        dy = round(float(dy) * sy, 2)
        if dx == 0.0 and dy == 0.0:
            return
        path = str(layer.get("path") or "")
        page = TC._slot_page({"layer_path": path}) or fallback_page
        key = (page, layer_index)
        if key in conflicted:
            return
        move = {
            "page_name": page,
            "layer_index": layer_index,
            "layer_path": path,
            "id": "layer_%d" % layer_index,
            "dx_px": dx,
            "dy_px": dy,
            "expected_visible": True,
        }
        previous = moves_by_layer.get(key)
        if previous is not None and (
                previous["dx_px"] != dx or previous["dy_px"] != dy):
            moves_by_layer.pop(key, None)
            conflicted.add(key)
            warning(page, path)
            return
        moves_by_layer[key] = move

    for group in groups:
        if not group.pairs:
            continue
        price_pairs = {}
        dish_pairs = {}
        for pair in group.pairs:
            price_pairs.setdefault(int(pair.price_layer_index), []).append(pair)
            dish_index = int(pair.dish_layer_index)
            if dish_index >= 0 and dish_index != int(pair.price_layer_index):
                dish_pairs.setdefault(dish_index, []).append(pair)
        for layer_index, pairs in price_pairs.items():
            dxs = {round(float(p.dx_offset) + float(p.price_dx_offset), 4) for p in pairs}
            dys = {round(float(p.dy_offset) + float(p.price_dy_offset), 4)
                   for p in pairs}
            if len(dxs) > 1 or len(dys) > 1:
                layer = source_by_index.get(layer_index) or {}
                path = str(layer.get("path") or "índice %d" % layer_index)
                page = TC._slot_page({"layer_path": path}) or group.page_slug
                warning(page, path)
                continue
            add_move(layer_index, dxs.pop(), dys.pop(), group.page_slug)
        for layer_index, pairs in dish_pairs.items():
            dxs = {round(float(p.dx_offset), 4) for p in pairs}
            dys = {round(float(p.dy_offset), 4) for p in pairs}
            if len(dxs) > 1 or len(dys) > 1:
                layer = source_by_index.get(layer_index) or {}
                path = str(layer.get("path") or "índice %d" % layer_index)
                page = TC._slot_page({"layer_path": path}) or group.page_slug
                warning(page, path)
                continue
            add_move(layer_index, dxs.pop(), dys.pop(), group.page_slug)
    return {"layout_moves": list(moves_by_layer.values()), "warnings": warnings}


def _apply_user_font_overrides(font_map: dict, font_names: list,
                               db_path: str | None) -> dict:
    """Inyecta los reemplazos de fuente guardados; mandan sobre el mapa automatico."""
    if not db_path or not os.path.isfile(db_path):
        return font_map
    try:
        overrides = fonts_check.load_font_overrides(db_path)
    except Exception:
        return font_map
    if not overrides:
        return font_map
    names = list(font_names or [])
    for source in overrides:
        if source not in names:
            names.append(source)
    for name in names:
        target = fonts_check.resolve_font_override(name, overrides)
        if target:
            font_map[name] = {"postscript": target, "via": "user_override",
                              "user_override": True}
    return font_map


# v1.25.1-A: valores que significan "sin perfil ICC destino" (el PDF conserva
# lo que Photoshop haya puesto; NO se incrusta nada). Misma semantica que el
# puente (webview_bridge: target_icc_profile=None si _norm en estos valores).
_ICC_NO_REQUEST = {"", "original", "none"}


def _norm_icc_request(icc_profile):
    """Normaliza el perfil destino pedido: None si no se pide ninguno."""
    if icc_profile is None:
        return None
    if isinstance(icc_profile, (bytes, bytearray)):
        data = bytes(icc_profile)
        return data or None
    text = str(icc_profile).strip()
    return None if text.lower() in _ICC_NO_REQUEST else text


def _ps_icc_profile_name(icc_profile) -> str | None:
    """Nombre de perfil que Photoshop entiende (para JOB en batch_update.jsx).

    Acepta id/nombre/ruta/bytes via ``icc_profiles.load_icc_bytes`` y devuelve
    la descripcion ICC real; si el paquete no lo conoce se devuelve el texto
    tal cual (PS puede tenerlo instalado aunque AutoCarta no lo resuelva).
    Nunca lanza: un nombre malo lo caza el try/catch del JSX y la defensa en
    Python (``embed_icc_in_devicecmyk_pdf``) decide el resultado final.
    """
    requested = _norm_icc_request(icc_profile)
    if requested is None:
        return None
    try:
        from . import icc_profiles
        _data, name = icc_profiles.load_icc_bytes(requested)
        return name or (str(requested) if isinstance(requested, str) else None)
    except Exception:
        return requested if isinstance(requested, str) else None


def build_edit_job(inspect_result: dict, blueprint: dict, plan: dict,
                   out_dir: str, compiled_dir: str, actions: dict | None = None,
                   installed_fonts: dict | None = None,
                   db_path: str | None = None,
                   icc_profile="Coated FOGRA39") -> dict:
    """JOB combinado: solo ``ready_updates`` validados entran como capas a editar."""
    acts = {
        "compile_backgrounds": True,
        "export_originals": False,
        "apply_edits": True,
        "export_review_jpg": True,
        "export_print_pdf": False,
        "save_editable_tiff": True,
        "clean_legacy_groups": True,
    }
    acts.update(actions or {})
    source_by_index = {l["index"]: l for l in inspect_result.get("layers") or []}
    layers = []
    edit_paths = set()
    for upd in plan.get("ready_updates") or []:
        path = upd["layer_path"]
        edit_paths.add(path)
        src = source_by_index.get(upd["layer_index"]) or {}
        layers.append({
            "id": "layer_%d" % upd["layer_index"],
            "layer_index": upd["layer_index"],
            "page_name": TC._slot_page({"layer_path": path}),
            "layer_path": path,
            "layer_name": upd.get("layer_name"),
            "match_text": upd["match_text"],
            "new_text": upd["new_text"],
            "expected_visible": bool(src.get("visible", True)),
            "replacements": [{"start": r["start"], "end": r["end"],
                              "old": r["old"], "new": r["new"]}
                             for r in upd["replacements"]],
        })
    pages = []
    price_paths = set()
    tpl = blueprint.get("template") or {}
    meta = tpl.get("metadata_json")
    if not isinstance(meta, dict):
        meta = blueprint.get("metadata") or {}
    page_folders = meta.get("page_folders")
    flat_doc = TC.is_flat_document(inspect_result)
    for name in TC.identify_pages(inspect_result, page_folders=page_folders):
        specs = TC.price_layer_specs(inspect_result, blueprint, name)
        price_paths.update(s["layer_path"] for s in specs)
        page = {"name": name, "slug": TC.page_slug(name),
                "output_slug": TC.delivery_page_slug(name),
                "price_layer_specs": specs}
        if flat_doc and TC.is_flat_page_name(name):
            page["is_flat_page"] = True
        pages.append(page)
    font_names = TC._collect_font_names(inspect_result, edit_paths | price_paths)
    font_map = _apply_user_font_overrides(
        PB.build_font_map(font_names, installed_fonts=installed_fonts),
        font_names, db_path)
    link_layout = build_link_layout_moves(
        inspect_result, blueprint, db_path, compiled_dir=compiled_dir
    )
    ps_icc_name = _ps_icc_profile_name(icc_profile)
    return {
        "source": PB.fwd(inspect_result["file"]),
        "out_dir": PB.fwd(out_dir),
        "compiled_dir": PB.fwd(compiled_dir),
        "pages": pages,
        "font_map": font_map,
        "layers": layers,
        "actions": acts,
        # v1.25.1-A: perfil ICC destino (nombre PS) para el PDF CMYK del JSX;
        # None con "original"/"none"/vacio (PS no convierte ni asigna nada).
        "icc_profile": ps_icc_name,
        "target_icc_profile": ps_icc_name,
        "layout_moves": link_layout["layout_moves"],
        "warnings": link_layout["warnings"],
    }


def _find_unique(layers: list, path: str):
    hits = [l for l in layers if l.get("path") == path]
    return hits[0] if len(hits) == 1 else None


def _parent_path(path: str) -> str:
    return path.rsplit(" / ", 1)[0] if " / " in path else ""


def _occurrence_rank(layers: list, path: str, layer_index):
    """Posicion de la capa entre las de su misma ruta (el orden relativo se conserva)."""
    rank = 0
    for l in layers:
        if l.get("path") == path:
            if l.get("index") == layer_index:
                return rank
            rank += 1
    return None


_RUN_POS = {"index", "start", "end", "substring", "font_index", "_orig_font_name"}


def _round_sig_value(val):
    if isinstance(val, float):
        return round(val, 2)
    if isinstance(val, list):
        return [_round_sig_value(v) for v in val]
    if isinstance(val, dict):
        return {k: _round_sig_value(v) for k, v in val.items()}
    return val


_RUN_IMPLICIT_DEFAULTS = {
    "tracking": 0,
    "faux_bold": False,
    "faux_italic": False,
    "horizontal_scale": 1.0,
    "vertical_scale": 1.0,
    "baseline_shift": 0.0,
    "underline": False,
    "strikethrough": False,
    "font_caps": 0,
    "auto_leading": False,
}


def _norm_run_sig(run: dict, *, include_font: bool = True) -> dict:
    skip = _RUN_POS if include_font else (_RUN_POS | {"font_name", "font_index"})
    sig = {}
    for k, v in run.items():
        if k in skip:
            continue
        if v is None and k in _RUN_IMPLICIT_DEFAULTS:
            v = _RUN_IMPLICIT_DEFAULTS[k]
        # Photoshop a veces guarda 0 vs 0.0 o 1 vs 1.0 en campos numericos.
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            v = round(float(v), 2)
        else:
            v = _round_sig_value(v)
        sig[k] = v
    for k, default_v in _RUN_IMPLICIT_DEFAULTS.items():
        if k not in sig:
            sig[k] = round(float(default_v), 2) if isinstance(default_v, (int, float)) and not isinstance(default_v, bool) else default_v
    # Con auto_leading=True Photoshop ignora el campo numerico `leading` y al
    # guardar puede arrastrar el leading del run previo sin cambiar el layout.
    if sig.get("auto_leading"):
        sig.pop("leading", None)
    return sig


def _describe_fmt_diff(old_fmt: list, new_fmt: list) -> str:
    osigs = [_fmt_sig(r) for r in old_fmt]
    nsigs = [_fmt_sig(r) for r in new_fmt]
    if len(osigs) != len(nsigs):
        return "runs %d!=%d" % (len(osigs), len(nsigs))
    for i, (a, b) in enumerate(zip(osigs, nsigs)):
        if a != b:
            diffs = [
                "%s:%r!=%r" % (k, a.get(k), b.get(k))
                for k in sorted(set(a) | set(b))
                if a.get(k) != b.get(k)
            ]
            return "run %d (%s)" % (i, ", ".join(diffs[:4]))
    return ""


def _merge_style_runs(runs: list, text: str | None = None, *,
                      skip_whitespace: bool = False,
                      include_font: bool = True) -> list:
    """Fusiona runs adyacentes con estilo identico. PS re-segmenta los espacios
    al editar texto (p. ej. 17->19 runs) sin cambiar el formato real; conservar
    font_name permite seguir validando fuentes sobre los runs fusionados.

    Con ``skip_whitespace=True`` y ``text`` se omiten runs que solo contienen
    espacios/saltos (p. ej. un espacio suelto de 41 pt entre '(160 g)' y un
    bloque de 50 pt que desaparece al limpiar dobles espacios del Revisor).
    Con ``include_font=False`` se fusionan runs adyacentes de igual formato
    aunque su fuente haya cambiado (p. ej. Futura-75Bold -> Futura-Bold).
    """
    merged = []
    for r in runs:
        if skip_whitespace and text is not None:
            rs, re_ = r.get("start"), r.get("end")
            if isinstance(rs, int) and isinstance(re_, int):
                if re_ <= rs or not text[max(0, rs):max(0, re_)].strip():
                    continue
        sig = _norm_run_sig(r, include_font=include_font)
        if merged and merged[-1][0] == sig:
            merged[-1][1]["end"] = r.get("end")
            continue
        merged.append((sig, dict(r)))
    return [m[1] for m in merged]


def _apply_font_map_to_runs(runs: list, font_map: dict) -> list:
    """Proyecta los reemplazos esperados de ``font_map`` sobre los runs fuente
    para que runs adyacentes unificados a la misma fuente se fusionen igual que
    en el TIFF guardado por Photoshop."""
    if not font_map:
        return [dict(r) for r in runs]
    out = []
    for r in runs:
        nr = dict(r)
        of = nr.get("font_name")
        mapped = None
        if of:
            entry = font_map.get(of) or font_map.get(fonts_check._strip_subset(str(of)))
            if isinstance(entry, dict):
                mapped = entry.get("postscript")
            elif isinstance(entry, str):
                mapped = entry
        if mapped:
            nr["_orig_font_name"] = of
            nr["font_name"] = mapped
        out.append(nr)
    return out


def _project_old_runs(raw_old: list, replacements: list) -> list:
    """Proyecta los rangos originales tras aplicar ``replacements`` (igual que
    ``adjustFromTo`` en ``batch_update.jsx``), descartando runs que colapsaron
    a longitud 0 al borrar texto o absorber un cruce de frontera cosmetico."""
    if not raw_old or not replacements:
        return list(raw_old or [])
    ordered = sorted(replacements, key=lambda r: int(r["start"]), reverse=True)
    out = []
    for run in raw_old:
        f = run.get("start")
        t = run.get("end")
        if not isinstance(f, int) or not isinstance(t, int):
            out.append(dict(run))
            continue
        for rep in ordered:
            s = int(rep["start"])
            e = int(rep["end"])
            new_len = len(str(rep.get("new", "")))
            delta = new_len - (e - s)
            if t <= s:
                continue
            if f >= e:
                f += delta
                t += delta
            elif f <= s and t >= e:
                t += delta
            elif f <= s and t > s and t < e:
                t = s + new_len
            elif f > s and t <= e:
                f = s + new_len
                t = s + new_len
            elif f > s and f < e and t > e:
                f = s + new_len
                t += delta
        if t > f:
            nr = dict(run)
            nr["start"] = f
            nr["end"] = t
            out.append(nr)
    return out


def _fmt_sig(run: dict) -> dict:
    """Firma de formato sin identidad de fuente (la fuente se valida aparte)."""
    return _norm_run_sig(run, include_font=False)


def _same_fill_color(a: dict, b: dict) -> bool:
    """Mismo color con la tolerancia de re-guardado de Photoshop (canales)."""
    if not a or not b:
        return True  # sin dato no se puede afirmar que el color cambio
    va, vb = a.get("Values"), b.get("Values")
    if not isinstance(va, list) or not isinstance(vb, list) or len(va) != len(vb):
        return a == b
    try:
        return all(abs(float(x) - float(y)) <= 2 for x, y in zip(va, vb))
    except (TypeError, ValueError):
        return va == vb


def _is_severe_style_corruption(old_fmt: list, new_fmt: list) -> bool:
    """True solo si un run VISIBLE perdio >25% de tamano o cambio de color.

    Photoshop re-segmenta los runs al escribir texto (Anexo C, trampa 2) y mueve
    tracking/leading sin tocar el diseno: eso es cosmetico y solo se avisa. Un
    titulo de 50 pt que queda en 12 pt, o un precio que cambio de color, SI es
    corrupcion real y bloquea el .tif.
    """
    old_sizes = [float(r["font_size"]) for r in old_fmt
                 if isinstance(r.get("font_size"), (int, float))]
    if not old_sizes:
        return False
    new_sizes = [float(r["font_size"]) for r in new_fmt
                 if isinstance(r.get("font_size"), (int, float))]
    if not new_sizes:
        return True
    pool = sorted(new_sizes)
    for size in sorted(old_sizes):
        hit = next((i for i, n in enumerate(pool) if n >= size * 0.75), None)
        if hit is None:
            return True  # algun run visible encogio mas de 25%
        pool.pop(hit)
    if any(s < 4 for s in new_sizes) and not any(s < 4 for s in old_sizes):
        return True  # texto visible ilegible
    old_colors = [r.get("fill_color") for r in old_fmt if r.get("fill_color")]
    if old_colors:
        new_colors = [r.get("fill_color") for r in new_fmt if r.get("fill_color")]
        if not new_colors:
            return True
        pool_c = list(new_colors)
        for col in old_colors:
            hit = next((i for i, nc in enumerate(pool_c) if _same_fill_color(col, nc)), None)
            if hit is None:
                return True  # un run visible cambio de color
            pool_c.pop(hit)
    return False


_LEGACY_RE = re.compile(r"viejo|antiguos", re.IGNORECASE)


def _is_legacy_path(path: str, group: bool = False) -> bool:
    parts = (path or "").split(" / ")
    ancestors = parts if group else parts[:-1]
    return any(_LEGACY_RE.search(p) for p in ancestors)


def _bbox_center(bbox: dict):
    return ((bbox.get("left", 0) + bbox.get("right", 0)) / 2.0,
            (bbox.get("top", 0) + bbox.get("bottom", 0)) / 2.0)


def _bbox_dist(a: dict | None, b: dict | None) -> float:
    if not a or not b:
        return 1e18
    ca = _bbox_center(a)
    cb = _bbox_center(b)
    return max(abs(cb[0] - ca[0]), abs(cb[1] - ca[1]))


def _pick_best_candidate(old: dict, cands: list, expected_rank: int | None):
    """Elige el candidato equivalente 1-a-1 priorizando bbox, bit visible y orden."""
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    ov = bool(old.get("visible", True))
    ob = old.get("bbox")
    best, best_key = None, None
    for idx, cand in enumerate(cands):
        dist = _bbox_dist(ob, cand.get("bbox"))
        # En capas no movidas, bbox coincide dentro de pocos pixeles; desempatamos
        # por coincidencia del bit visible (evita cruzar duplicados visible/oculto
        # con el mismo nombre/texto) y por orden relativo.
        dist_bucket = round(dist, 1) if dist <= 40 else 1e9
        vis_penalty = 0 if bool(cand.get("visible", True)) == ov else 1
        rank_diff = abs(idx - expected_rank) if expected_rank is not None else idx
        key = (dist_bucket, vis_penalty, rank_diff, idx)
        if best_key is None or key < best_key:
            best, best_key = cand, key
    return best


def _match_parity_layer(old: dict, new_layers: list, resolved: dict,
                        source_layers: list, used_new: set | None = None):
    """Capa editable equivalente a una del maestro (incluye capas editadas).

    Hace emparejamiento 1-a-1 (``used_new``) y nunca descarta coincidencias
    de ruta exacta para cruzarlas con otra capa del mismo padre/texto (p. ej.
    'Pag 6 / CLÁSICOS' oculta vs 'Pag 6 / CLÁSICOS NUEVO DORADO' visible).
    """
    li = old.get("index")
    if li in resolved:
        return resolved[li]
    avail = [l for l in new_layers if used_new is None or id(l) not in used_new]
    path = old.get("path") or ""
    want = _norm_cr(((old.get("text") or {}).get("text")) or "")
    non_legacy_src = [l for l in source_layers
                      if not _is_legacy_path(l.get("path") or "")]

    hits = [l for l in avail if (l.get("path") or "") == path]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        same_txt = [l for l in hits
                    if _norm_cr(((l.get("text") or {}).get("text")) or "") == want]
        pool = same_txt if same_txt else hits
        rank = _occurrence_rank(non_legacy_src, path, li)
        return _pick_best_candidate(old, pool, rank)

    parent = _parent_path(path)
    cands = [l for l in avail
             if _parent_path(l.get("path") or "") == parent
             and _norm_cr(((l.get("text") or {}).get("text")) or "") == want]
    if len(cands) == 1:
        return cands[0]
    if len(cands) > 1:
        same_pt_rank = None
        pos = 0
        for src in non_legacy_src:
            if (_parent_path(src.get("path") or "") == parent
                    and _norm_cr(((src.get("text") or {}).get("text")) or "") == want):
                if src.get("index") == li:
                    same_pt_rank = pos
                    break
                pos += 1
        return _pick_best_candidate(old, cands, same_pt_rank)
    return None


def _visibility_problems(source_inspect: dict, new: dict, resolved: dict,
                         expected_hidden_paths: set[str] | None = None):
    """Paridad 1:1 de bits `visible` maestro vs editable (capas y subgrupos).

    Cualquier flip (True->False o False->True) en una capa de texto no legacy
    o en un subgrupo dentro de pagina es un fallo de visibilidad. Solo se
    autoriza un True->False en las capas de ``expected_hidden_paths`` (platillos
    eliminados a proposito).
    """
    failures, flips = [], []
    allowed_hidden = expected_hidden_paths or set()
    source_layers = source_inspect.get("layers") or []
    new_layers = [l for l in new.get("layers") or []
                  if not _is_legacy_path(l.get("path") or "")]
    used_new = {id(l) for l in (resolved or {}).values() if l is not None}
    checked = 0
    for old in source_layers:
        if not old.get("text") or _is_legacy_path(old.get("path") or ""):
            continue
        checked += 1
        matched = _match_parity_layer(old, new_layers, resolved, source_layers,
                                      used_new=used_new)
        if matched is not None:
            used_new.add(id(matched))
        ov = bool(old.get("visible", True))
        nv = bool(matched.get("visible", True)) if matched is not None else False
        if matched is None:
            if ov:
                flips.append({"kind": "disappeared", "path": old.get("path"),
                              "master_visible": True, "editable_visible": False})
                failures.append(
                    "visibilidad: la capa '%s' desaparecio (True->False, no existe en el editable)"
                    % old.get("path"))
            continue
        if ov != nv:
            if ov and not nv and (old.get("path") in allowed_hidden):
                continue
            kind = "disappeared" if ov else "ghost"
            flips.append({"kind": kind, "path": old.get("path"),
                          "saved_path": matched.get("path"),
                          "master_visible": ov, "editable_visible": nv})
            failures.append(
                "visibilidad: la capa '%s' flipo %s->%s en el editable"
                % (old.get("path"), ov, nv))

    new_groups = {g.get("path"): g for g in new.get("groups") or []}
    groups_checked = 0
    for old in source_inspect.get("groups") or []:
        path = old.get("path") or ""
        if _is_legacy_path(path, group=True):
            continue
        # Subgrupos dentro de pagina + grupos raiz de pagina ("Pag N"): ambos
        # son bits reales del PSD (regla 2). Los contenedores nivel 0 que no son
        # pagina se dejan fuera: showOnlyPage los restaura igual, pero PS no
        # siempre expone su bit de forma estable.
        is_root_page = " / " not in path and _PAGE_ROOT_RE.match(path) is not None
        if " / " not in path and not is_root_page:
            continue
        new_g = new_groups.get(path)
        if new_g is None:
            continue
        groups_checked += 1
        ov = bool(old.get("visible", True))
        nv = bool(new_g.get("visible", True))
        if ov != nv:
            flips.append({"kind": "group_flip", "path": path,
                          "master_visible": ov, "editable_visible": nv})
            failures.append(
                "visibilidad: el subgrupo '%s' flipo %s->%s en el editable"
                % (path, ov, nv))
    return failures, flips, checked, groups_checked


def _resolve_layer(new_layers: list, path: str, layer_index=None, expected_text=None,
                   source_layers: list | None = None):
    """Localiza una capa en el TIFF guardado.

    PS renombra las capas de texto con nombre por defecto al nuevo contenido y
    ``clean_legacy_groups`` recorre los indices: si la ruta original ya no
    existe, se resuelve por (grupo padre, texto nuevo exacto). Con rutas
    duplicadas (p. ej. 4 capas "$125") se desempata por el orden de aparicion
    de la capa original entre las de su misma ruta.

    La ruta original puede seguir existiendo pero pertenecer a OTRA capa que PS
    renombro a ese nombre (p. ej. "$173"->"$159" ocupa la ruta de "$159"->"$142"):
    solo se acepta el hit por ruta exacta si su texto coincide con el esperado;
    si no, se cae a la resolucion por (padre, texto).
    """
    hit = _find_unique(new_layers, path)
    if hit is not None and (
            expected_text is None
            or _norm_cr(((hit.get("text") or {}).get("text")) or "") == _norm_cr(expected_text)):
        return hit
    if expected_text is None:
        return None
    parent = _parent_path(path)
    want = _norm_cr(expected_text)
    cands = [l for l in new_layers
             if _parent_path(l.get("path") or "") == parent
             and _norm_cr(((l.get("text") or {}).get("text")) or "") == want]
    if len(cands) == 1:
        return cands[0]
    if len(cands) > 1 and layer_index is not None and source_layers:
        rank = _occurrence_rank(source_layers, path, layer_index)
        if rank is not None and rank < len(cands):
            return cands[rank]
    # Fallback: el nombre de la capa contiene " / ", asi que el padre real difiere
    # del esperado. Se compara por prefijo de pagina + texto normalizado exacto.
    prefix = path.split(" / ")[0] + " / "
    prefix_cands = [l for l in new_layers
                    if (l.get("path") or "").startswith(prefix)
                    and _norm_cr(((l.get("text") or {}).get("text")) or "") == want]
    if len(prefix_cands) == 1:
        return prefix_cands[0]
    if len(prefix_cands) > 1 and layer_index is not None and source_layers:
        rank = _occurrence_rank(source_layers, path, layer_index)
        if rank is not None and rank < len(prefix_cands):
            return prefix_cands[rank]
    return None


def _text_engine(layer: dict) -> dict:
    return ((layer.get("text") or {}).get("engine") or {})


def _area_line_inside(rec: dict, bbox: dict, engine: dict,
                      transform: list | None) -> bool:
    """Misma regla que ``matcher._visible_line_limit``: baseline visual dentro
    del bbox raster y de la altura de la caja Area Text (``box_bounds``)."""
    try:
        bottom = float((bbox or {}).get("bottom"))
    except (TypeError, ValueError):
        return True
    if bottom <= 0:
        return True
    try:
        vy = float(rec.get("visual_y", rec.get("y", 0.0)))
    except (TypeError, ValueError):
        return True
    if vy > bottom + 2.0:
        return False
    box = (engine or {}).get("box_bounds")
    if isinstance(box, (list, tuple)) and len(box) == 4:
        tr = transform or [1, 0, 0, 1, 0, 0]
        try:
            sy = abs(float(tr[3] or 1.0)) or 1.0
            ty = float(tr[5] or 0.0)
            height = abs(float(box[3]) - float(box[1]))
        except (TypeError, ValueError, IndexError):
            return True
        if height > 0 and (vy - ty) / sy > height + 1.0:
            return False
    return True


def _line_at(recs: list, pos: int) -> dict | None:
    for rec in recs:
        if rec.get("s", 0) <= pos < rec.get("e", 0):
            return rec
    return recs[-1] if recs else None


def _replacement_new_spans(replacements: list) -> list:
    """``(rep, pos_original, inicio_nuevo, fin_nuevo)`` de cada reemplazo ya
    aplicado sobre el texto nuevo (mismo corrimiento que ``applyReplacements``)."""
    ordered = sorted(replacements or [], key=lambda r: int(r.get("start", 0)))
    shift = 0
    spans = []
    for rep in ordered:
        start = int(rep.get("start", 0))
        end = int(rep.get("end", start))
        new_start = start + shift
        new_end = new_start + len(str(rep.get("new", "")))
        spans.append((rep, start, new_start, new_end))
        shift += (new_end - new_start) - (end - start)
    return spans


def _area_text_clip_issues(old_layer: dict, new_layer: dict, replacements: list,
                           layer_path: str) -> tuple[bool, list, list]:
    """Precios que Photoshop recorto fuera de una caja Area Text al guardar.

    En ``shape_type == 1`` el texto puede seguir en ``EngineData`` mucho mas
    alla de la caja: existe pero NO se ve en la carta. Se compara el renglon
    del token editado ANTES de editar (dentro) contra el guardado (bbox y
    altura de caja reales). Devuelve ``(aplica, problems, warnings)``.
    """
    old_eng = _text_engine(old_layer)
    if old_eng.get("shape_type") != 1:
        return False, [], []
    new_bbox = new_layer.get("bbox") or {}
    try:
        if float(new_bbox.get("bottom")) <= 0:
            return False, [], []
    except (TypeError, ValueError):
        return False, [], []
    # shortcut: line_records separa solo por "\r" explicito (no modela el
    # auto-wrap del Area Text), medir glifos si aparecen recortes por wrap.
    old_recs = matcher.line_records(old_layer)
    new_recs = matcher.line_records(new_layer)
    if not old_recs or not new_recs:
        return False, [], []
    old_bbox = old_layer.get("bbox") or {}
    old_tr = (old_layer.get("text") or {}).get("transform")
    new_tr = (new_layer.get("text") or {}).get("transform")
    new_eng = _text_engine(new_layer)
    problems, warnings = [], []
    for rep, old_pos, new_start, new_end in _replacement_new_spans(replacements):
        if new_end <= new_start:
            continue
        old_rec = _line_at(old_recs, old_pos)
        if old_rec is None or not _area_line_inside(old_rec, old_bbox, old_eng, old_tr):
            continue  # ya estaba fuera antes: no lo causo el guardado
        new_rec = _line_at(new_recs, new_start)
        if new_rec is not None and _area_line_inside(new_rec, new_bbox, new_eng, new_tr):
            continue
        problems.append(
            "area_text_clipped: Precio recortado fuera de la caja de texto tras "
            "guardar en Photoshop en %s (token %r)" % (layer_path, rep.get("new")))
    # Renglones que antes se veian completos y tras guardar quedaron fuera de
    # la caja (aunque el token editado no se haya podido ubicar).
    old_limit = matcher._visible_line_limit(old_layer, old_recs)
    new_limit = matcher._visible_line_limit(new_layer, new_recs)
    if (old_limit is not None and old_limit >= len(old_recs)
            and new_limit is not None and new_limit < len(new_recs)):
        warnings.append(
            "area_text_clipped: %s tiene %d renglon(es) fuera de la caja Area "
            "Text tras guardar en Photoshop"
            % (layer_path, len(new_recs) - new_limit))
    return True, problems, warnings


def verify_editable(editable_path: str, source_inspect: dict, blueprint: dict,
                    plan: dict, db_prices: dict, font_map: dict | None = None,
                    expected_hidden_paths: set[str] | None = None,
                    new_inspect: dict | None = None) -> dict:
    """Re-inspeccion del TIFF editable: precios, fuentes e integridad CMYK/DPI/ICC.

    ``new_inspect`` permite reutilizar una inspeccion ya hecha (p. ej. la copia
    byte a byte del maestro en el fast-path) y evita parsear 1 GB dos veces.
    """
    font_map = font_map or {}
    new = new_inspect if new_inspect is not None else inspect_file(editable_path)
    problems = []
    warnings = []
    if new.get("errors"):
        problems.append("inspect: %s" % "; ".join(new["errors"]))

    integrity = {
        "color_mode": new.get("color_mode"),
        "dpi": new.get("dpi"),
        "icc_profile_name": new.get("icc_profile_name"),
        "icc_profile_bytes": new.get("icc_profile_bytes"),
        "width": new.get("width"),
        "height": new.get("height"),
    }
    for key in ("color_mode", "dpi", "icc_profile_name", "width", "height"):
        src_val = source_inspect.get(key)
        # Los maestros .psb pueden no exponer dpi/icc_profile_name en la
        # cabecera binaria aunque el TIFF exportado si los conserve embebidos.
        if src_val is None and key in ("dpi", "icc_profile_name"):
            continue
        if integrity[key] != src_val:
            problems.append("integridad %s: %r != fuente %r"
                            % (key, integrity[key], src_val))
    if not integrity["icc_profile_bytes"]:
        problems.append("ICC embebido perdido")

    ready_by_index = {u["layer_index"]: u for u in plan.get("ready_updates") or []}
    source_by_index = {l["index"]: l for l in source_inspect.get("layers") or []}

    # 1) capas editadas: texto exacto + runs de fuente sin fallback
    font_violations = []
    myriad_fallbacks = []
    futura75_runs = 0
    layers_checked = []
    renamed_layers = []
    resolved_by_index = {}
    area_checked = 0
    area_clipped = []
    for li, upd in sorted(ready_by_index.items()):
        old_layer = source_by_index.get(li)
        new_layer = _resolve_layer(new.get("layers") or [], upd["layer_path"],
                                   layer_index=li, expected_text=upd["new_text"],
                                   source_layers=source_inspect.get("layers") or [])
        if new_layer is None:
            problems.append("capa editada ausente: %s" % upd["layer_path"])
            continue
        resolved_by_index[li] = new_layer
        if new_layer.get("path") != upd["layer_path"]:
            renamed_layers.append({"layer_index": li, "old_path": upd["layer_path"],
                                   "new_path": new_layer.get("path")})
        if old_layer is not None:
            applies, clip_problems, clip_warnings = _area_text_clip_issues(
                old_layer, new_layer, upd.get("replacements") or [],
                upd["layer_path"])
            if applies:
                area_checked += 1
                problems.extend(clip_problems)
                warnings.extend(clip_warnings)
                area_clipped.extend(clip_problems + clip_warnings)
        new_text = ((new_layer.get("text") or {}).get("text")) or ""
        if _norm_cr(new_text) != _norm_cr(upd["new_text"]):
            problems.append("texto no coincide en %s" % upd["layer_path"])
        raw_old = (((old_layer or {}).get("text") or {}).get("engine") or {}).get("style_runs") or []
        raw_new = ((new_layer.get("text") or {}).get("engine") or {}).get("style_runs") or []
        proj_old = _project_old_runs(raw_old, upd.get("replacements") or [])
        old_fmt = _merge_style_runs(proj_old, text=new_text, skip_whitespace=True, include_font=False)
        new_fmt = _merge_style_runs(raw_new, text=new_text, skip_whitespace=True, include_font=False)
        if [_fmt_sig(r) for r in old_fmt] != [_fmt_sig(r) for r in new_fmt]:
            detail = _describe_fmt_diff(old_fmt, new_fmt)
            suffix = (" [%s]" % detail) if detail else ""
            msg = "style_runs (formato) distinto en %s%s" % (upd["layer_path"], suffix)
            if _is_severe_style_corruption(old_fmt, new_fmt):
                problems.append(msg)
            else:
                warnings.append(
                    msg + " - cambio cosmetico (texto y precios exactos): "
                    "revisa el estilo en Photoshop; el .tif NO se bloquea")
        mapped_old = _apply_font_map_to_runs(proj_old, font_map)
        old_runs = _merge_style_runs(mapped_old, text=new_text, skip_whitespace=True, include_font=True)
        new_runs = _merge_style_runs(raw_new, text=new_text, skip_whitespace=True, include_font=True)
        for i in range(max(len(old_runs), len(new_runs))):
            orun = old_runs[i] if i < len(old_runs) else {}
            of = orun.get("_orig_font_name") or orun.get("font_name")
            expected = orun.get("font_name") if orun.get("_orig_font_name") else (
                font_map.get(of, {}).get("postscript") if of else None)
            nf = new_runs[i].get("font_name") if i < len(new_runs) else None
            if nf == "Futura-75Bold":
                futura75_runs += 1
            if nf == MYRIAD and of not in (None, "", MYRIAD):
                nr = new_runs[i] if i < len(new_runs) else {}
                rs, re_ = nr.get("start"), nr.get("end")
                seg = new_text[rs:re_] if isinstance(rs, int) and isinstance(re_, int) else None
                if seg is not None and seg.strip() == "" and not font_map.get(of):
                    continue
                myriad_fallbacks.append({"layer_index": li, "run": i, "old": of, "new": nf})
                continue
            if expected and nf != expected:
                font_violations.append({"layer_index": li, "run": i,
                                        "old": of, "expected": expected, "new": nf})
        layers_checked.append({"layer_index": li, "layer_path": upd["layer_path"],
                               "saved_path": new_layer.get("path"),
                               "runs_before": len(raw_old), "runs_after": len(raw_new),
                               "is_text_fix": upd.get("is_text_fix") is True
                               or upd.get("slot_ids") == [],
                               "text_ok": _norm_cr(new_text) == _norm_cr(upd["new_text"])})
    problems.extend("fuente: %r" % v for v in font_violations)
    problems.extend("fallback MyriadPro-Regular: %r" % v for v in myriad_fallbacks)

    # 1b) paridad 1:1 de visibilidad (capas de texto + subgrupos dentro de pagina)
    vis_failures, vis_flips, vis_checked, groups_checked = _visibility_problems(
        source_inspect, new, resolved_by_index,
        expected_hidden_paths=expected_hidden_paths)
    problems.extend(vis_failures)

    # 2) TODOS los slots vinculados elegibles: precio 2027 en su capa exacta.
    # Un slot bloqueado (p. ej. STYLERUN_BOUNDARY_CROSS) NO se aplica: se verifica
    # que conserve su monto original, no el precio 2027 (0 cambios a ciegas).
    applied_ids = set()
    ready_by_slot_id = {}
    for u in plan.get("ready_updates") or []:
        for r in u.get("replacements") or []:
            if r.get("slot_id") is not None:
                applied_ids.add(r["slot_id"])
                ready_by_slot_id[r["slot_id"]] = u
    price_details = []
    verified = 0
    groups = source_inspect.get("groups") or []
    for slot in blueprint.get("slots") or []:
        if slot.get("status") not in validator.ELIGIBLE or not slot.get("product_id"):
            continue
        price = db_prices.get((slot["product_id"], slot.get("price_label", "default")))
        if price is None:
            price = db_prices.get(slot["product_id"])
        if price is None:
            continue
        # Resolver la capa ACTUAL por _find_layer (no solo por slot["layer_index"]):
        # si el disenador borro o movio capas en Photoshop sin reimportar, el indice
        # se recorre pero plan_updates ya aplico el precio sobre la capa resuelta.
        src_layer, _how = validator._find_layer(slot, source_inspect)
        upd = ready_by_slot_id.get(slot.get("id"))
        if src_layer is not None:
            li = src_layer["index"]
        elif upd is not None:
            li = upd["layer_index"]
            src_layer = source_by_index.get(li)
        else:
            li = slot["layer_index"]
            src_layer = source_by_index.get(li)
        if upd is None:
            upd = ready_by_index.get(li)
        hidden = not is_layer_active_in_page(src_layer or {}, groups)
        if hidden:
            # capa oculta: se ignoro por completo; debe conservar su monto original
            expected = slot["original_amount"]
        elif slot.get("id") in applied_ids:
            expected = validator._format_amount(price, slot["original_amount"])
        else:
            expected = slot["original_amount"]
        if upd is not None:
            text = upd["new_text"]
            adj = adjust_ranges([{"from": slot["amount_start"], "to": slot["amount_end"]}],
                                upd["replacements"])[0]
            as_, ae = adj["from"], adj["to"]
        else:
            text = ((src_layer or {}).get("text") or {}).get("text") or ""
            as_, ae = slot["amount_start"], slot["amount_end"]
        ok = text[as_:ae] == expected
        new_layer = resolved_by_index.get(li)
        if new_layer is None:
            new_layer = _resolve_layer(new.get("layers") or [], slot["layer_path"],
                                       layer_index=li, expected_text=text,
                                       source_layers=source_inspect.get("layers") or [])
        if new_layer is not None:
            real = ((new_layer.get("text") or {}).get("text")) or ""
            ok = ok and _norm_cr(real) == _norm_cr(text)
        else:
            ok = False
        verified += 1 if ok else 0
        if not ok:
            problems.append("precio no verificado slot %s (%s): esperado %r"
                            % (slot.get("id"), slot["layer_path"], expected))
        price_details.append({
            "slot_id": slot.get("id"), "page_name": slot.get("page_name"),
            "layer_index": li, "product_id": slot["product_id"],
            "original_amount": slot["original_amount"], "expected_amount": expected,
            "changed": expected != slot["original_amount"], "verified": ok,
            "hidden": hidden,
        })

    bound = len(price_details)
    changed = sum(1 for d in price_details if d["changed"])
    return {
        "ok": not problems,
        "problems": problems,
        "warnings": warnings,
        "editable_tiff": os.path.abspath(editable_path),
        "integrity": integrity,
        "prices": {"bound": bound, "verified": verified,
                   "changed": changed, "unchanged": bound - changed,
                   "details": price_details},
        "fonts": {"myriad_fallbacks": myriad_fallbacks,
                  "violations": font_violations,
                  "futura_75_bold_runs": futura75_runs,
                  "edited_layers_checked": layers_checked},
        "area_text": {"checked": area_checked, "clipped": area_clipped},
        "visibility": {"ok": not vis_failures, "layers_checked": vis_checked,
                       "groups_checked": groups_checked, "flips": vis_flips},
        "hidden_skipped": plan.get("hidden_skipped") or [],
        "renamed_layers": renamed_layers,
        "inspect_stats": new.get("stats"),
    }


def _has_legacy_content(inspect_result: dict) -> bool:
    """True si el maestro trae grupos/capas legacy ("viejo"/"antiguos")."""
    if any(_is_legacy_path(l.get("path") or "") for l in inspect_result.get("layers") or []):
        return True
    return any(_is_legacy_path(g.get("path") or "", group=True)
               for g in inspect_result.get("groups") or [])


def _copy_master_as_editable(source_tif: str, editable_path: str) -> None:
    """Copia atómica maestro -> editable cuando no hay ningun cambio real (regla 5)."""
    os.makedirs(os.path.dirname(editable_path) or ".", exist_ok=True)
    tmp = editable_path + ".tmp"
    try:
        shutil.copy2(source_tif, tmp)
        os.replace(tmp, editable_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _normalize_text_fixes(fixes) -> list:
    """Copia los fixes asegurando 'id' (desde 'op_id' si el puente solo trae eso)."""
    out = []
    for fix in fixes or []:
        fix = dict(fix or {})
        if not fix.get("id") and fix.get("op_id"):
            fix["id"] = fix["op_id"]
        out.append(fix)
    return out


def _text_fix_ids_by_id(input_fixes) -> dict:
    return {f.get("id"): f for f in (input_fixes or [])
            if isinstance(f, dict) and f.get("id")}


def _applied_text_fix_ids(plan: dict, input_fixes) -> list:
    """Fixes realmente presentes como replacements en el plan (id + op_id)."""
    by_id = _text_fix_ids_by_id(input_fixes)
    out, seen = [], set()
    for upd in plan.get("ready_updates") or []:
        for rep in upd.get("replacements") or []:
            fid = rep.get("text_fix_id")
            if fid and fid not in seen:
                seen.add(fid)
                src = by_id.get(fid) or {}
                out.append({"id": fid,
                            "op_id": src.get("op_id") or rep.get("op_id")})
    return out


def _enrich_text_fixes_skipped(skipped, input_fixes) -> list:
    """Skipped del merge con id/op_id/reason explicitos (nunca silencio)."""
    by_id = _text_fix_ids_by_id(input_fixes)
    out = []
    for entry in skipped or []:
        entry = dict(entry or {})
        src = by_id.get(entry.get("id")) or {}
        if not entry.get("op_id") and src.get("op_id"):
            entry["op_id"] = src["op_id"]
        entry.setdefault("id", None)
        entry.setdefault("op_id", None)
        entry.setdefault("kind", src.get("kind"))
        entry.setdefault("reason", "skipped")
        out.append(entry)
    return out


def _image_colorspace_counts(doc) -> tuple[list[int], int]:
    """(xrefs con /DeviceCMYK pelon, n imagenes ya /ICCBased) sin decodificar.

    Escanea TODOS los objetos imagen del PDF (incluye Form XObjects anidados),
    no solo los de la primera pagina: Photoshop puede repartir el fondo en
    varios XObjects.
    """
    total = doc.xref_length()
    total = int(total() if callable(total) else total)
    devicecmyk: list[int] = []
    iccbased = 0
    for xref in range(1, total):
        try:
            stype, sval = doc.xref_get_key(xref, "Subtype")
            if stype != "name" or sval != "/Image":
                continue
            ctype, cval = doc.xref_get_key(xref, "ColorSpace")
            value = str(cval).strip()
            if ctype == "xref":
                value = doc.xref_object(int(value.split()[0])).strip()
            if value == "/DeviceCMYK" or value == "[/DeviceCMYK]":
                devicecmyk.append(xref)
            elif value.startswith("[/ICCBased") or value.startswith("/ICCBased"):
                iccbased += 1
        except Exception:
            continue
    return devicecmyk, iccbased


def embed_icc_in_devicecmyk_pdf(pdf_path, icc_profile="Coated FOGRA39") -> dict:
    """Incrusta el ICC destino en las imagenes /DeviceCMYK pelonas de un PDF.

    Defensa en profundidad v1.25.1-A: Photoshop puede dejar /DeviceCMYK sin
    /ICCBased cuando el maestro no trae perfil embebido o el perfil destino
    no esta instalado en PS con ese nombre exacto. Aqui se crea UN stream ICC
    compartido (``<< /N 4 /Alternate /DeviceCMYK >>``) con los bytes reales
    del perfil destino del paquete y cada imagen pelona pasa a
    ``[/ICCBased <icc_xref> 0 R]`` sin tocar un solo pixel. Escritura atomica
    (tmp en el mismo directorio + ``os.replace``, regla 5); si no hay imagenes
    /DeviceCMYK el archivo ni se reescribe. Con ``icc_profile`` en
    ``"original"``/``"none"``/``""``/``None`` no se altera nada.
    """
    path = os.path.abspath(str(pdf_path))
    result = {"path": path, "embedded": False, "changed_images": 0,
              "icc_name": None, "reason": None}
    requested = _norm_icc_request(icc_profile)
    if requested is None:
        result["reason"] = "sin_perfil_destino"
        return result
    from . import icc_profiles
    icc_bytes, icc_name = icc_profiles.load_icc_bytes(requested)
    icc_bytes = bytes(icc_bytes)
    if icc_profiles.icc_color_space(icc_bytes) != "CMYK":
        raise ValueError(
            "el perfil ICC destino no es CMYK: %r" % (icc_name or requested,))
    try:
        import pymupdf as fitz
    except ImportError:  # pragma: no cover - dependencia aprobada del proyecto
        import fitz  # type: ignore[no-redef]

    doc = fitz.open(path)
    tmp_path = path + ".icc_tmp.pdf"
    targets: list[int] = []
    try:
        if getattr(doc, "needs_pass", False):
            raise ValueError(
                "PDF protegido con contrasena; no se puede incrustar el ICC: %s"
                % path)
        targets, _iccbased = _image_colorspace_counts(doc)
        if not targets:
            result["reason"] = "sin_imagenes_devicecmyk"
            result["icc_name"] = icc_name
            return result
        try:
            icc_xref = doc.get_new_xref()
        except AttributeError:
            total = doc.xref_length()
            icc_xref = int(total() if callable(total) else total)
        doc.update_object(icc_xref, "<< /N 4 /Alternate /DeviceCMYK >>")
        doc.update_stream(icc_xref, icc_bytes, compress=True)
        for xref in targets:
            doc.xref_set_key(
                xref, "ColorSpace", "[/ICCBased %d 0 R]" % icc_xref)
        doc.save(tmp_path, incremental=False)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    finally:
        doc.close()

    # Verificacion antes del reemplazo: 0 /DeviceCMYK pelones y al menos
    # tantas imagenes /ICCBased como convertidas. Si falla, el original queda
    # intacto (el tmp se borra; jamas se publica un PDF a medias).
    try:
        check = fitz.open(tmp_path)
        try:
            remaining, iccbased = _image_colorspace_counts(check)
        finally:
            check.close()
        if remaining or iccbased < len(targets):
            raise ValueError(
                "verificacion del ICC incrustado fallo en %s "
                "(DeviceCMYK restantes=%d, ICCBased=%d, esperados>=%d)"
                % (path, len(remaining), iccbased, len(targets)))
        os.replace(tmp_path, path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
    result.update({"embedded": True, "changed_images": len(targets),
                   "icc_name": icc_name})
    return result


def _embed_icc_in_photoshop_pdfs(pdf_paths, icc_profile) -> tuple[list, list]:
    """Aplica ``embed_icc_in_devicecmyk_pdf`` a cada PDF; nunca lanza.

    Un fallo queda como entrada con ``error`` + advertencia visible en el
    reporte (la QA posterior del puente rechazara el PDF sin ICC con su error
    claro si el usuario pidio un perfil): jamas se marca "con perfil" un PDF
    que no lo lleva.
    """
    entries, warnings = [], []
    for path in pdf_paths:
        try:
            entries.append(embed_icc_in_devicecmyk_pdf(path, icc_profile))
        except Exception as exc:
            entries.append({"path": os.path.abspath(str(path)),
                            "embedded": False, "changed_images": 0,
                            "icc_name": None, "error": str(exc)})
            warnings.append(
                "No se pudo incrustar el perfil ICC destino en el PDF de "
                "Photoshop %s: %s" % (os.path.basename(str(path)), exc))
    return entries, warnings


def export_updated_tiff(source_tif: str, db_path: str, template_id: int, out_dir: str,
                        compiled_dir: str | None = None, variant_id: int | None = None,
                        actions: dict | None = None, editable_name: str | None = None,
                        timeout_s: float = 900.0, inspect_result: dict | None = None,
                        text_fixes: list[dict] | None = None,
                        dish_removals: list[dict] | None = None,
                        keep_open: bool | None = None,
                        icc_profile="Coated FOGRA39") -> dict:
    """Corrida combinada real: compila + edita + reviews + TIFF editable + certifica."""
    source_tif = os.path.abspath(source_tif)
    out_dir = os.path.abspath(out_dir)
    stem = os.path.splitext(os.path.basename(source_tif))[0]
    editable_path = os.path.join(out_dir, editable_name or (stem + "_editable.tif"))
    check_output_safety(source_tif, editable_path)

    blueprint = load_blueprint_readonly(db_path, template_id)
    tpl = blueprint["template"]
    variant_id = variant_id if variant_id is not None else tpl.get("variant_id")
    if inspect_result is None:
        inspect_result = inspect_file(source_tif)
    db_prices = load_db_prices(db_path, variant_id)
    plan = plan_updates(blueprint, db_prices, inspect_result)
    text_fixes = _normalize_text_fixes(text_fixes) if text_fixes else text_fixes
    if text_fixes:
        from autocarta.card_audit import merge_text_fixes_into_plan
        plan = merge_text_fixes_into_plan(plan, inspect_result, text_fixes)

    rem_plan = None
    if dish_removals:
        from autocarta.dish_removal import plan_dish_removals
        rem_plan = plan_dish_removals(inspect_result, dish_removals)
        if rem_plan.get("text_replacements"):
            from autocarta.card_audit import merge_text_fixes_into_plan
            # El segundo merge reescribe applied/skipped: acumular ambos lotes
            # para que ningun fix del primero desaparezca del reporte.
            prev_applied = int(plan.get("text_fixes_applied", 0) or 0)
            prev_skipped = list(plan.get("text_fixes_skipped") or [])
            plan = merge_text_fixes_into_plan(plan, inspect_result,
                                              rem_plan["text_replacements"])
            plan["text_fixes_applied"] = prev_applied + int(
                plan.get("text_fixes_applied", 0) or 0)
            plan["text_fixes_skipped"] = prev_skipped + list(
                plan.get("text_fixes_skipped") or [])

    if compiled_dir is None:
        compiled_dir = os.path.join(out_dir, "compiled")
    compiled_dir = os.path.abspath(compiled_dir)
    acts = dict(actions or {})
    acts.setdefault("save_editable_tiff", True)
    job = build_edit_job(inspect_result, blueprint, plan, out_dir, compiled_dir,
                         actions=acts, db_path=db_path, icc_profile=icc_profile)
    job["editable_tiff_path"] = PB.fwd(editable_path)
    if rem_plan is not None:
        job["hide_layers"] = list(rem_plan.get("hide_layers") or [])
        job["layout_moves"] = (list(job.get("layout_moves") or [])
                               + list(rem_plan.get("layout_moves") or []))
    for page in job["pages"]:
        check_output_safety(source_tif,
                            os.path.join(compiled_dir, page["slug"] + "_bg_cmyk.tif"),
                            os.path.join(compiled_dir, page["slug"] + "_orig_cmyk.tif"))

    if job["actions"].get("compile_backgrounds") and not job["pages"]:
        # Sin paginas no hay nada que compilar: fallar sin tocar el manifiesto.
        raise RuntimeError(
            "compilacion de fondos sin paginas: no se identifico ninguna pagina "
            "en el documento; manifiesto existente intacto")

    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(compiled_dir, exist_ok=True)
    sentinel = os.path.join(out_dir, "ps_batch_result.json")

    # Fast-path determinista: sin cambios reales y solo se pide el _editable.tif
    # -> copia atomica del maestro (0.4 s en 1 GB) en vez de abrir Photoshop
    # (43-56 s). Paridad byte a byte. Si hay grupos legacy que limpiar, el
    # diseno del editable exige Photoshop: no se copia.
    actions = job["actions"]
    edits_enabled = bool(actions.get("apply_edits"))
    only_editable = bool(actions.get("save_editable_tiff")) and not any(
        actions.get(k) for k in ("compile_backgrounds", "export_originals",
                                 "export_review_jpg", "export_print_pdf",
                                 "export_flat_cmyk_tiff"))
    no_real_changes = (
        not (job["layers"] if edits_enabled else [])
        and not (job.get("layout_moves") if edits_enabled else [])
        and not (job.get("hide_layers") if edits_enabled else []))
    fast_copy = (only_editable and no_real_changes
                 and not (actions.get("clean_legacy_groups", True)
                          and _has_legacy_content(inspect_result)))
    if fast_copy:
        _copy_master_as_editable(source_tif, editable_path)
        res = {"ok": True,
               "runner": {"status": "ok", "photoshop_opened": False},
               "stages": {}, "compiled_pages": [], "edited_layers": [],
               "font_resolutions": [], "removed_groups": []}
    else:
        bridge_kwargs = {}
        try:
            accepts_keep_open = "keep_open" in inspect.signature(
                PB.run_photoshop_job).parameters
        except (TypeError, ValueError):
            accepts_keep_open = False
        if keep_open is not None and accepts_keep_open:
            bridge_kwargs["keep_open"] = keep_open
        res = PB.run_photoshop_job(job, out_dir, timeout_s=timeout_s,
                                   script_path=BATCH_JSX, sentinel_path=sentinel,
                                   **bridge_kwargs)
    runner = res.get("runner") or {}
    report = {
        "ok": False,
        "source": source_tif,
        "editable_tiff": editable_path if job["actions"].get("save_editable_tiff") else None,
        "out_dir": out_dir,
        "compiled_dir": compiled_dir,
        "template_id": template_id,
        "variant_id": variant_id,
        "photoshop_opened": not fast_copy,
        "fast_path": "copia_atomica_sin_cambios" if fast_copy else None,
        "job_layers": len(job["layers"]),
        "ready_updates": len(plan["ready_updates"]),
        "text_fixes_applied": int(plan.get("text_fixes_applied", 0)),
        "text_fixes_applied_ids": _applied_text_fix_ids(plan, text_fixes),
        "text_fixes_skipped": _enrich_text_fixes_skipped(
            plan.get("text_fixes_skipped"), text_fixes),
        "blocked": plan["blocked"],
        "unconfirmed": plan["unconfirmed"],
        "stages": res.get("stages"),
        "compiled_pages": res.get("compiled_pages"),
        "edited_layers": res.get("edited_layers"),
        "font_resolutions": res.get("font_resolutions"),
        "removed_groups": res.get("removed_groups"),
        "runner": runner,
        "ps_error": res.get("error"),
        "dish_removals_summary": (rem_plan or {}).get("summary"),
        "layout_moves": list(job.get("layout_moves") or []),
        "warnings": list(job.get("warnings") or []),
    }
    if not res.get("ok") or runner.get("status") != "ok":
        detail = (res.get("error") or runner.get("timeout_detail")
                  or runner.get("status") or "error desconocido")
        report["error"] = "Photoshop fallido: %s (runner=%s)" % (detail, runner.get("status"))
        _write_report(report, out_dir)
        raise RuntimeError(report["error"])

    # v1.25.1-A (defensa en profundidad): si Photoshop dejo el/los PDF de
    # imprenta como /DeviceCMYK sin /ICCBased (maestro sin perfil o perfil no
    # instalado en PS con ese nombre), se incrusta aqui el ICC destino real
    # del paquete sin tocar pixeles. Solo corre cuando se pidio PDF de
    # imprenta; con "original"/"none" el helper no altera nada.
    if actions.get("export_print_pdf"):
        pdf_paths = [p for p in (res.get("files") or {})
                     if str(p).lower().endswith(".pdf") and os.path.isfile(str(p))]
        if pdf_paths:
            embed_entries, embed_warnings = _embed_icc_in_photoshop_pdfs(
                pdf_paths, icc_profile)
            report["pdf_icc_embed"] = embed_entries
            if embed_warnings:
                report["warnings"] = list(dict.fromkeys(
                    report["warnings"] + embed_warnings))

    if job["actions"].get("compile_backgrounds"):
        if not (res.get("compiled_pages") or []):
            # No validar/publicar un manifiesto en vacio: el existente queda intacto.
            report["error"] = (
                "compilacion de fondos sin paginas: Photoshop no devolvio "
                "ningun fondo (compiled_pages vacio); manifiesto existente intacto")
            _write_report(report, out_dir)
            raise RuntimeError(report["error"])
        for entry in res.get("compiled_pages") or []:
            if not os.path.exists(entry["background"]):
                report["error"] = "fondo no generado: %s" % entry["background"]
                _write_report(report, out_dir)
                raise RuntimeError(report["error"])
        manifest = TC.build_manifest_from_existing_backgrounds(
            inspect_result, blueprint, compiled_dir, font_map=job.get("font_map"))
        manifest["compiled_with"] = "photoshop"
        report["manifest_path"] = TC.write_manifest(manifest, compiled_dir)

    if job["actions"].get("save_editable_tiff"):
        verification = verify_editable(editable_path, inspect_result, blueprint,
                                       plan, db_prices, font_map=job.get("font_map"),
                                       expected_hidden_paths={
                                           h["layer_path"]
                                           for h in (job.get("hide_layers") or [])
                                           if h.get("layer_path")},
                                       # copia byte a byte: mismo contenido, 0 parse extra de 1 GB
                                       new_inspect=inspect_result if fast_copy else None)
        report["verification"] = verification
        report["warnings"] = list(dict.fromkeys(
            report["warnings"] + list(verification.get("warnings") or [])))
        report["ok"] = bool(verification["ok"])
        if not verification["ok"]:
            report["error"] = "verificacion post-guardado fallida: %s" % verification["problems"]
    else:
        report["ok"] = True
    _write_report(report, out_dir)
    return report


def export_template_photoshop(source_tif: str, db_path: str, template_id: int,
                              out_dir: str, keep_open: bool | None = None,
                              **kwargs) -> dict:
    """Exporta el TIFF editable de la plantilla (alias de ``export_updated_tiff``).

    ``keep_open`` (v1.17.0): deja Photoshop abierto al terminar cuando el bridge
    lo soporta; ``None`` = lo decide el bridge (p. ej. si ya estaba abierto).
    """
    return export_updated_tiff(source_tif, db_path, template_id, out_dir,
                               keep_open=keep_open, **kwargs)


def _write_report(report: dict, out_dir: str) -> str:
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "export_report.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1, default=str)
    return path


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Exportador TIFF editable (Fase 3B)")
    ap.add_argument("--source", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--template-id", type=int, required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--compiled-dir", default=None)
    ap.add_argument("--variant-id", type=int, default=None)
    ap.add_argument("--editable-name", default=None)
    ap.add_argument("--timeout", type=float, default=900.0)
    ap.add_argument("--originals", action="store_true")
    ap.add_argument("--print-pdf", action="store_true")
    ap.add_argument("--no-compile", action="store_true")
    ap.add_argument("--no-review", action="store_true")
    args = ap.parse_args(argv)
    actions = {"export_originals": args.originals, "export_print_pdf": args.print_pdf,
               "compile_backgrounds": not args.no_compile,
               "export_review_jpg": not args.no_review}
    report = export_updated_tiff(args.source, args.db, args.template_id, args.out_dir,
                                 compiled_dir=args.compiled_dir, variant_id=args.variant_id,
                                 actions=actions, editable_name=args.editable_name,
                                 timeout_s=args.timeout)
    summary = {k: report.get(k) for k in
               ("ok", "error", "job_layers", "stages", "compiled_pages", "edited_layers",
                "removed_groups", "runner")}
    if report.get("verification"):
        v = report["verification"]
        summary["prices"] = {k: v["prices"][k] for k in ("bound", "verified", "changed", "unchanged")}
        summary["fonts"] = {"myriad_fallbacks": len(v["fonts"]["myriad_fallbacks"]),
                            "futura_75_bold_runs": v["fonts"]["futura_75_bold_runs"]}
        summary["integrity"] = v["integrity"]
        summary["problems"] = v["problems"]
    print(json.dumps(summary, ensure_ascii=False, indent=1, default=str))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
