"""Escritor binario 0% Photoshop para exportar TIFF / PSD / PSB con capas de texto editables.

Realiza parcheo quirurgico por streaming de los bloques ``TySh`` (``Txt `` +
``EngineData``) dentro de ``Layr``/``Lr16``/``Lr32``, preservando byte a byte:
  * Todas las capas de imagen, fotos, mascaras, efectos ``lfx2``, Smart Objects
    (``SoLd``/``lnk2``/``lnkE``), grupos y bits de visibilidad originales.
  * El perfil ICC CMYK, resolucion 300 DPI y todos los tags TIFF/PSD.
  * Omite el cache global ``Txt2`` para que Photoshop lea los ``TySh`` editados
    directamente al abrir el archivo y mantenga todas las capas 100% editables.

Funciona en archivos de 1+ GB con consumo minimo de RAM (copia en bloques de 16 MB).
"""
from __future__ import annotations

import os
import re
import struct
import zlib
from typing import Any

import numpy as np

from autocarta.inspector import tiff_psd_inspector as INSP

__all__ = [
    "patch_tysh_block",
    "patch_editable_file",
    "export_editable_native",
]

_CHUNK_BYTES = 16 * 1024 * 1024


# ---------------------------------------------------------------------------
# Parcheo quirurgico de TySh (Txt TEXT + EngineData /Text + RunLengthArray)
# ---------------------------------------------------------------------------

def _ps_escape_utf16be(text: str) -> bytes:
    """Codifica ``text`` como cadena PostScript UTF-16BE con BOM ``\\xfe\\xff``."""
    raw = b"\xfe\xff" + text.encode("utf-16-be")
    out = bytearray()
    for b in raw:
        if b in (0x28, 0x29, 0x5C):  # '(', ')', '\'
            out.append(0x5C)
        out.append(b)
    return bytes(out)


def _find_ps_string_span(data: bytes, open_paren_idx: int) -> tuple[int, int]:
    """Devuelve ``(open_paren_idx, close_paren_idx_inclusive + 1)`` respetando escapes."""
    n = len(data)
    i = open_paren_idx + 1
    depth = 1
    while i < n and depth > 0:
        b = data[i]
        if b == 0x5C:  # backslash escape
            i += 2
            continue
        if b == 0x28:
            depth += 1
        elif b == 0x29:
            depth -= 1
            if depth == 0:
                return open_paren_idx, i + 1
        i += 1
    raise ValueError("Cadena PostScript sin cerrar en EngineData")


def _adjust_run_lengths(lengths: list[int], edits_sorted_desc: list[tuple[int, int, str]],
                        new_total: int) -> list[int]:
    """Ajusta ``RunLengthArray`` para un conjunto de reemplazos ``(start, end, new_str)``."""
    r = [int(x) for x in lengths]
    if not r:
        return [max(1, new_total)]
    for start, end, new_sub in edits_sorted_desc:
        delta = len(new_sub) - (end - start)
        if delta == 0:
            continue
        # Localiza el run que contiene ``start``
        cum = 0
        target_idx = len(r) - 1
        for k, rl in enumerate(r):
            if start < cum + rl:
                target_idx = k
                break
            cum += rl
        r[target_idx] += delta
        # Si un borrado grande dejo el run < 1, absorbe en vecinos (o minimo 1)
        if r[target_idx] < 1:
            deficit = 1 - r[target_idx]
            r[target_idx] = 1
            for k in range(target_idx + 1, len(r)):
                if deficit <= 0:
                    break
                take = min(deficit, max(0, r[k] - 1))
                r[k] -= take
                deficit -= take
            for k in range(target_idx - 1, -1, -1):
                if deficit <= 0:
                    break
                take = min(deficit, max(0, r[k] - 1))
                r[k] -= take
                deficit -= take
    # Garantiza suma exacta == new_total (invariante obligatorio de Adobe CoolType)
    diff = new_total - sum(r)
    if diff != 0:
        r[-1] = max(1, r[-1] + diff)
        if sum(r) != new_total:
            # Ajuste final si el ultimo run quedo en 1
            rem = new_total - sum(r)
            for k in range(len(r) - 1, -1, -1):
                if rem == 0:
                    break
                if rem < 0 and r[k] > 1:
                    take = min(-rem, r[k] - 1)
                    r[k] -= take
                    rem += take
                elif rem > 0:
                    r[k] += rem
                    rem = 0
    return r


def _patch_run_length_array_in_section(eng: bytes, section_marker: bytes,
                                       edits_desc: list[tuple[int, int, str]],
                                       new_total: int) -> bytes:
    """Actualiza el ``/RunLengthArray [ ... ]`` dentro de ``/ParagraphRun`` o ``/StyleRun``."""
    sec_pos = eng.find(section_marker)
    if sec_pos < 0:
        return eng
    # Acota la busqueda al diccionario de la seccion (<< ... >> balanceado):
    # sin esto, una seccion SIN RunLengthArray parcheaba la de su hermana.
    sec_end = len(eng)
    dict_open = eng.find(b"<<", sec_pos + len(section_marker))
    if dict_open >= 0:
        depth = 0
        i = dict_open
        while i < len(eng):
            if eng[i:i + 1] == b"(":
                try:
                    _span_start, i = _find_ps_string_span(eng, i)
                    continue
                except ValueError:
                    break
            tok = eng[i:i + 2]
            if tok == b"<<":
                depth += 1
                i += 2
                continue
            if tok == b">>":
                depth -= 1
                i += 2
                if depth == 0:
                    sec_end = i
                    break
                continue
            i += 1
    arr_key = b"/RunLengthArray"
    arr_pos = eng.find(arr_key, sec_pos, sec_end)
    if arr_pos < 0:
        return eng
    lb = eng.find(b"[", arr_pos, sec_end)
    rb = eng.find(b"]", lb + 1, sec_end) if lb >= 0 else -1
    if lb < 0 or rb < 0:
        return eng
    nums = [int(x) for x in re.findall(rb"\d+", eng[lb + 1:rb])]
    if not nums:
        return eng
    new_nums = _adjust_run_lengths(nums, edits_desc, new_total)
    replacement = b"[ " + b" ".join(str(x).encode("ascii") for x in new_nums) + b" ]"
    return eng[:lb] + replacement + eng[rb + 1:]


def _normalize_replacements(items, orig_text: str = "") -> list[dict[str, Any]]:
    """Normaliza reemplazos a dicts canonicos {start, end, old, new, ...}.

    Acepta dicts completos (preserva prefix/suffix/slot_id/... intactos) y,
    en la frontera legada, tuplas (start, end, new) / (start, end, old, new).
    Si falta ``old`` se deriva de ``orig_text[start:end]``; nunca se inventa
    ni se devuelve un rep sin ``old`` (contrato de text_edit.apply_replacements).
    """
    orig_text = str(orig_text or "")
    out: list[dict[str, Any]] = []
    for item in list(items or []):
        if isinstance(item, dict):
            if "start" not in item or "end" not in item or "new" not in item:
                raise ValueError("reemplazo sin start/end/new: %r" % (item,))
            rep = dict(item)
            s, e = int(rep["start"]), int(rep["end"])
            if not (0 <= s <= e):
                raise ValueError("reemplazo fuera de rango: %r" % (item,))
            rep["start"], rep["end"], rep["new"] = s, e, str(rep["new"])
            if rep.get("old") is None:
                if e > len(orig_text):
                    raise ValueError(
                        "reemplazo [%d,%d) fuera del texto original (%d chars) "
                        "y sin 'old': %r" % (s, e, len(orig_text), item))
                rep["old"] = orig_text[s:e]
            else:
                rep["old"] = str(rep["old"])
            out.append(rep)
        elif isinstance(item, (tuple, list)):
            if len(item) == 3:
                s, e, new = int(item[0]), int(item[1]), str(item[2])
                if not (0 <= s <= e <= len(orig_text)):
                    raise ValueError(
                        "reemplazo legado [%d,%d) fuera del texto original "
                        "(%d chars): %r" % (s, e, len(orig_text), item))
                out.append({"start": s, "end": e,
                            "old": orig_text[s:e], "new": new})
            elif len(item) == 4:
                s, e = int(item[0]), int(item[1])
                if not (0 <= s <= e):
                    raise ValueError("reemplazo fuera de rango: %r" % (item,))
                out.append({"start": s, "end": e,
                            "old": str(item[2]), "new": str(item[3])})
            else:
                raise ValueError("reemplazo invalido: %r" % (item,))
        else:
            raise ValueError("reemplazo invalido: %r" % (item,))
    return out


def _replacement_tuple(item) -> tuple[int, int, str]:
    """Extrae (start, end, new) de un rep dict o tupla legada, sin perder nada mas."""
    if isinstance(item, dict):
        return int(item["start"]), int(item["end"]), str(item["new"])
    if len(item) == 3:
        return int(item[0]), int(item[1]), str(item[2])
    return int(item[0]), int(item[1]), str(item[3])


def patch_tysh_block(tysh_bytes: bytes, new_text: str,
                     span_edits=None) -> bytes:
    """Reescribe ``Txt TEXT`` y ``EngineData`` dentro de un bloque ``TySh``."""
    raw = bytes(tysh_bytes)
    # Normaliza saltos de linea a CR (estandar Photoshop)
    clean_new = str(new_text).replace("\r\n", "\r").replace("\n", "\r")
    txt_body = clean_new.rstrip("\x00")
    # En EngineData el texto siempre termina con '\r'; en Txt TEXT termina con '\x00' (sin '\r' final extra)
    if txt_body.endswith("\r"):
        engine_text = txt_body
        txt_no_cr = txt_body[:-1]
    else:
        txt_no_cr = txt_body
        engine_text = txt_body + "\r"

    # 1) Parchea EngineData primero (para no mover offsets anteriores, o recalculamos al vuelo)
    idx_eng = raw.find(b"EngineDatatdta")
    if idx_eng < 0:
        raise ValueError("Bloque TySh sin EngineDatatdta")
    tdta_len_off = idx_eng + 14
    old_tdta_len = struct.unpack_from(">I", raw, tdta_len_off)[0]
    eng_start = tdta_len_off + 4
    eng_end = eng_start + old_tdta_len
    eng = raw[eng_start:eng_end]

    # Parchea /Text (...) dentro de /Editor
    ed_pos = eng.find(b"/Editor")
    txt_marker = b"/Text ("
    t_pos = eng.find(txt_marker, ed_pos if ed_pos >= 0 else 0)
    if t_pos < 0:
        raise ValueError("EngineData sin /Text (")
    open_p = t_pos + len(b"/Text ")
    p_start, p_end = _find_ps_string_span(eng, open_p)
    old_ps_str = eng[p_start + 1:p_end - 1]
    # Decodifica texto previo para calcular span_edits si no se pasaron explicitos
    if not span_edits:
        # Un solo reemplazo sobre el contenido completo
        old_plain = ""
        try:
            old_parsed = INSP.parse_engine_data(eng)
            old_plain = (old_parsed or {}).get("text") or ""
        except Exception:
            old_plain = ""
        old_len = len(old_plain) if old_plain else max(1, len(old_ps_str) // 2)
        span_edits = [(0, old_len, txt_no_cr)]

    edits_desc = sorted((_replacement_tuple(x) for x in span_edits),
                          key=lambda x: x[0], reverse=True)
    new_ps_bytes = b"(" + _ps_escape_utf16be(engine_text) + b")"
    eng = eng[:p_start] + new_ps_bytes + eng[p_end:]

    new_total = len(engine_text)
    eng = _patch_run_length_array_in_section(eng, b"/ParagraphRun", edits_desc, new_total)
    eng = _patch_run_length_array_in_section(eng, b"/StyleRun", edits_desc, new_total)

    new_tdta_hdr = struct.pack(">I", len(eng))
    raw = raw[:tdta_len_off] + new_tdta_hdr + eng + raw[eng_end:]

    # 2) Parchea Txt TEXT (esta antes de EngineData)
    idx_txt = raw.find(b"Txt TEXT")
    if idx_txt >= 0:
        tcnt_off = idx_txt + 8
        old_tcnt = struct.unpack_from(">I", raw, tcnt_off)[0]
        old_tstart = tcnt_off + 4
        old_tend = old_tstart + old_tcnt * 2
        old_tbytes = raw[old_tstart:old_tend]
        had_null = old_tbytes.endswith(b"\x00\x00")
        new_txt_str = (txt_no_cr + "\x00") if had_null else txt_body
        new_tbytes = new_txt_str.encode("utf-16-be")
        raw = raw[:tcnt_off] + struct.pack(">I", len(new_txt_str)) + new_tbytes + raw[old_tend:]

    return raw


# ---------------------------------------------------------------------------
# Parcheo del bloque Layr/Lr16/Lr32 (solo cabecera de registros; canales intactos)
# ---------------------------------------------------------------------------

def _render_text_layer_channels(
    layer_meta: dict[str, Any],
    new_text: str,
    span_edits: list[tuple[int, int, str]] | None,
    doc_w: int,
    doc_h: int,
    color_mode: str,
    channel_ids: list[int],
    fe: str,
) -> tuple[tuple[int, int, int, int], dict[int, bytes]] | None:
    """Re-renderiza los canales raster de una capa de texto editada (ZIP comp=2)
    para que Photoshop y Photopea muestren los precios nuevos al abrir el archivo."""
    try:
        from autocarta.exporter import standalone_exporter as SE
    except Exception as exc:
        raise RuntimeError(
            "standalone_exporter no disponible para re-renderizar la capa: %s" % exc
        ) from exc
    text_info = layer_meta.get("text") or {}
    eng = text_info.get("engine") or {}
    tr = text_info.get("transform")
    bb = layer_meta.get("bbox") or {}
    if not tr or len(tr) < 6:
        return None

    # ROI holgado alrededor del bbox original para absorber precios mas largos (p.ej. $99 -> $199)
    pad = 120
    orig_top = int(bb.get("top", 0))
    orig_left = int(bb.get("left", 0))
    orig_bottom = int(bb.get("bottom", 0))
    orig_right = int(bb.get("right", 0))
    if orig_bottom <= orig_top or orig_right <= orig_left:
        tx, ty = int(round(float(tr[4]))), int(round(float(tr[5])))
        orig_top, orig_left, orig_bottom, orig_right = ty - 80, tx - 80, ty + 200, tx + 400

    roi_top = max(0, orig_top - pad)
    roi_left = max(0, orig_left - pad)
    roi_bottom = min(doc_h, orig_bottom + pad)
    roi_right = min(doc_w, orig_right + pad)
    rh, rw = roi_bottom - roi_top, roi_right - roi_left
    if rh <= 0 or rw <= 0 or rh * rw > 12_000_000:
        return None

    # Traslada transform y bbox al sistema local del ROI
    tr_roi = list(tr)
    tr_roi[4] = float(tr[4]) - roi_left
    tr_roi[5] = float(tr[5]) - roi_top
    bb_roi = {
        "top": orig_top - roi_top,
        "left": orig_left - roi_left,
        "bottom": orig_bottom - roi_top,
        "right": orig_right - roi_left,
    }
    # Diccionarios canonicos completos (con 'old' y extras); las tuplas
    # legadas (start, end, new) derivan 'old' del texto original de la capa.
    reps = _normalize_replacements(span_edits, text_info.get("text") or "")
    layer_payload = {
        "original_text": text_info.get("text") or "",
        "new_text": str(new_text).replace("\r\n", "\r").replace("\n", "\r"),
        "replacements": reps,
        "transform": tr_roi,
        "bbox": bb_roi,
        "style_runs": eng.get("style_runs") or [],
        "paragraph_runs": eng.get("paragraph_runs") or [],
        "font_set": eng.get("font_set") or [],
        # No hornear DropShadow en los pixeles de la capa porque lfx2 lo aplica vivo en PS!
        "effects": None,
        "effects_legacy": None,
        "ancestor_group_effects": [],
    }

    # Doble render sobre fondo blanco (tinta=0) y negro (tinta=255) para extraer alpha + color exactos
    on_white = np.zeros((rh, rw, 4), dtype=np.uint8)
    on_black = np.full((rh, rw, 4), 255, dtype=np.uint8)
    prev_fb_state = getattr(SE._FONT_FALLBACK_STATE, "state", None)
    SE._FONT_FALLBACK_STATE.state = {"allowed": True, "used": set()}
    try:
        SE.render_layer(on_white, layer_payload)
        SE.render_layer(on_black, layer_payload)
    except Exception as exc:
        # Fallo cerrado: jamas devolver None y conservar el raster viejo.
        raise RuntimeError("render_layer fallo al re-renderizar la capa: %s" % exc) from exc
    finally:
        SE._FONT_FALLBACK_STATE.state = prev_fb_state

    # alpha = 1 - (on_black - on_white) / 255  (promedio en los 4 canales para precision)
    diff = np.clip(on_black.astype(np.float32) - on_white.astype(np.float32), 0.0, 255.0)
    alpha_f = np.clip(1.0 - diff.mean(axis=2) / 255.0, 0.0, 1.0)
    nz = alpha_f > (1.0 / 255.0)
    ys, xs = np.nonzero(nz)
    if ys.size == 0 or xs.size == 0:
        return None

    y0, y1 = int(ys.min()), int(ys.max()) + 1
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    a_crop = alpha_f[y0:y1, x0:x1]
    safe_a = np.where(a_crop > 1e-4, a_crop, 1.0)[..., None]
    ink_crop = np.clip(on_white[y0:y1, x0:x1].astype(np.float32) / safe_a, 0.0, 255.0).astype(np.uint8)
    alpha_u8 = np.clip(np.rint(a_crop * 255.0), 0, 255).astype(np.uint8)

    new_bbox = (roi_top + y0, roi_left + x0, roi_top + y1, roi_left + x1)

    # Convierte tinta CMYK al espacio/polaridad interna de Photoshop (CMYK: 255 - ink; RGB: convertido)
    is_cmyk = (color_mode == "CMYK")
    if is_cmyk:
        ch_planes = {
            0: (255 - ink_crop[..., 0]).astype(np.uint8),
            1: (255 - ink_crop[..., 1]).astype(np.uint8),
            2: (255 - ink_crop[..., 2]).astype(np.uint8),
            3: (255 - ink_crop[..., 3]).astype(np.uint8),
            -1: alpha_u8,
        }
    else:
        c = ink_crop[..., 0].astype(np.float32) / 255.0
        m = ink_crop[..., 1].astype(np.float32) / 255.0
        y = ink_crop[..., 2].astype(np.float32) / 255.0
        k = ink_crop[..., 3].astype(np.float32) / 255.0
        r_u8 = np.clip(np.rint((1.0 - c) * (1.0 - k) * 255.0), 0, 255).astype(np.uint8)
        g_u8 = np.clip(np.rint((1.0 - m) * (1.0 - k) * 255.0), 0, 255).astype(np.uint8)
        b_u8 = np.clip(np.rint((1.0 - y) * (1.0 - k) * 255.0), 0, 255).astype(np.uint8)
        ch_planes = {0: r_u8, 1: g_u8, 2: b_u8, -1: alpha_u8}

    comp_hdr = struct.pack(fe + "H", 2)  # ZIP sin prediccion (estandar universal PSD/TIFF)
    encoded: dict[int, bytes] = {}
    for cid in channel_ids:
        plane = ch_planes.get(cid)
        if plane is not None:
            encoded[cid] = comp_hdr + zlib.compress(plane.tobytes(), level=6)
    return new_bbox, encoded


def _patch_layr_header(f, layr_off: int, layr_len: int, psb: bool,
                       e: str, rev: bool,
                       edits_by_layer: dict[int, dict[str, Any]],
                       layer_metas: dict[int, dict[str, Any]] | None = None,
                       doc_w: int = 0, doc_h: int = 0,
                       color_mode: str = "CMYK") -> tuple[bytes, int, int, list[tuple[int, int, bytes | None]]]:
    """Reconstruye los registros de capa de ``Layr`` con ``TySh``, ``luni`` y canales re-renderizados.

    Devuelve ``(new_header_bytes, old_header_end_offset, new_layr_len, channel_plan)``
    donde ``channel_plan`` es una lista de ``(old_offset, old_length, replacement_bytes_or_None)``.
    """
    f.seek(layr_off)
    layer_count_raw = f.read(2)
    layer_count = struct.unpack(e + "h", layer_count_raw)[0]
    n = abs(layer_count)
    prefix = bytearray(layer_count_raw)
    if n == 0:
        extra4 = f.read(4)
        cand = struct.unpack(e + "h", extra4[2:4])[0]
        if cand:
            prefix.extend(extra4)
            n = abs(cand)
        else:
            f.seek(layr_off + 2)

    out = bytearray(prefix)
    enc_u16 = "utf-16-le" if e == "<" else "utf-16-be"
    per_layer_channels: list[list[tuple[int, int, bytes | None]]] = []
    delta_channels_total = 0

    for i in range(n):
        fixed_head = f.read(16)  # top, left, bottom, right
        nch_raw = f.read(2)
        nch = struct.unpack(e + "H", nch_raw)[0]
        ch_entries: list[tuple[int, int]] = []
        for _ in range(nch):
            cid = struct.unpack(e + "h", f.read(2))[0]
            clen = struct.unpack(e + ("Q" if psb else "I"), f.read(8 if psb else 4))[0]
            ch_entries.append((cid, clen))
        blend_flags = f.read(12)  # 8BIM + blend + op + clip + flags + filler
        extra_len_raw = f.read(4)
        extra_len = struct.unpack(e + "I", extra_len_raw)[0]
        extra_start = f.tell()
        extra_end = extra_start + extra_len

        if i not in edits_by_layer:
            extra_raw = f.read(extra_len)
            out.extend(fixed_head)
            out.extend(nch_raw)
            for cid, clen in ch_entries:
                out.extend(struct.pack(e + "h", cid))
                out.extend(struct.pack(e + ("Q" if psb else "I"), clen))
            out.extend(blend_flags)
            out.extend(extra_len_raw)
            out.extend(extra_raw)
            per_layer_channels.append([(cid, clen, None) for cid, clen in ch_entries])
            continue

        edit_spec = edits_by_layer[i]
        new_text_str = str(edit_spec["new_text"])
        raw_reps = edit_spec.get("span_edits") or edit_spec.get("replacements")
        meta_i = layer_metas.get(i) if layer_metas else None
        orig_text_i = (((meta_i or {}).get("text") or {}).get("text") or "")
        # Re-renderiza canales raster de esta capa para que Photoshop y Photopea muestren el nuevo precio ya!
        rendered_ch = None
        if meta_i is not None and doc_w > 0 and doc_h > 0:
            try:
                rendered_ch = _render_text_layer_channels(
                    meta_i, new_text_str, raw_reps,
                    doc_w, doc_h, color_mode, [cid for cid, _ in ch_entries], e,
                )
            except Exception as exc:
                raise RuntimeError(
                    "capa %d: re-render de canales fallo (%s); se aborta el "
                    "parche en vez de conservar los pixeles viejos" % (i, exc)
                ) from exc
        _norm_txt = lambda t: str(t).replace("\r\n", "\r").rstrip("\r")
        edit_changed = bool(raw_reps) or meta_i is None or doc_w <= 0 or doc_h <= 0 \
            or _norm_txt(new_text_str) != _norm_txt(orig_text_i)
        if edit_changed and rendered_ch is None:
            raise RuntimeError(
                "capa %d: no se pudieron re-renderizar los canales con el texto "
                "nuevo; se aborta el parche para no entregar pixeles viejos "
                "con texto nuevo" % i)

        if rendered_ch is not None:
            new_bb, enc_map = rendered_ch
            new_fixed_head = struct.pack(e + "iiii", *new_bb)
            ch_plan_i: list[tuple[int, int, bytes | None]] = []
            new_ch_table = bytearray()
            for cid, clen in ch_entries:
                rep_bytes = enc_map.get(cid)
                if rep_bytes is not None:
                    new_len = len(rep_bytes)
                    delta_channels_total += (new_len - clen)
                    ch_plan_i.append((cid, clen, rep_bytes))
                else:
                    new_len = clen
                    ch_plan_i.append((cid, clen, None))
                new_ch_table.extend(struct.pack(e + "h", cid))
                new_ch_table.extend(struct.pack(e + ("Q" if psb else "I"), new_len))
            per_layer_channels.append(ch_plan_i)
        else:
            new_fixed_head = fixed_head
            new_ch_table = bytearray()
            for cid, clen in ch_entries:
                new_ch_table.extend(struct.pack(e + "h", cid))
                new_ch_table.extend(struct.pack(e + ("Q" if psb else "I"), clen))
            per_layer_channels.append([(cid, clen, None) for cid, clen in ch_entries])

        # Copia mask + blend_ranges + pascal_name y parchea TySh + luni
        ml_raw = f.read(4)
        ml = struct.unpack(e + "I", ml_raw)[0]
        m_data = f.read(ml)
        bl_raw = f.read(4)
        bl = struct.unpack(e + "I", bl_raw)[0]
        b_data = f.read(bl)
        pname_start = f.tell()
        INSP._read_pascal(f, e, pad=4)
        pname_len = f.tell() - pname_start
        f.seek(pname_start)
        pname_raw = f.read(pname_len)

        extra_out = bytearray()
        extra_out.extend(ml_raw)
        extra_out.extend(m_data)
        extra_out.extend(bl_raw)
        extra_out.extend(b_data)
        extra_out.extend(pname_raw)

        # Nombre limpio para actualizar luni (Panel de Capas en Photoshop/Photopea)
        new_layer_label = " ".join(new_text_str.replace("\r", " ").replace("\n", " ").split())[:64]

        while f.tell() < extra_end:
            sig_raw = f.read(4)
            sig = (sig_raw[::-1] if rev else sig_raw).decode("latin1")
            if sig not in ("8BIM", "8B64"):
                extra_out.extend(sig_raw)
                extra_out.extend(f.read(extra_end - f.tell()))
                break
            key_raw = f.read(4)
            key = (key_raw[::-1] if rev else key_raw).decode("latin1")
            is_long = psb and key.encode("latin1") in INSP.PSD_LONG_KEYS
            ln_raw = f.read(8 if is_long else 4)
            ln = struct.unpack(e + ("Q" if is_long else "I"), ln_raw)[0]
            co = f.tell()
            content = f.read(ln)

            nxt = co + ln
            orig_pad = 0
            if nxt < extra_end:
                for pp in (0, 2, 4):
                    if nxt + pp > extra_end:
                        continue
                    f.seek(nxt + pp)
                    s = f.read(4)
                    s_dec = (s[::-1] if rev else s).decode("latin1")
                    if s_dec in ("8BIM", "8B64") or nxt + pp == extra_end:
                        orig_pad = pp
                        break
                f.seek(nxt + orig_pad)
            else:
                f.seek(nxt)

            if key == "TySh":
                new_content = patch_tysh_block(
                    content,
                    new_text_str,
                    span_edits=raw_reps,
                )
                pad_len = (4 - (len(new_content) % 4)) % 4
                extra_out.extend(sig_raw)
                extra_out.extend(key_raw)
                extra_out.extend(struct.pack(e + ("Q" if is_long else "I"), len(new_content)))
                extra_out.extend(new_content)
                if pad_len:
                    extra_out.extend(b"\x00" * pad_len)
            elif key == "luni" and new_layer_label:
                luni_body = struct.pack(e + "I", len(new_layer_label)) + new_layer_label.encode(enc_u16)
                pad_len = (4 - (len(luni_body) % 4)) % 4
                extra_out.extend(sig_raw)
                extra_out.extend(key_raw)
                extra_out.extend(struct.pack(e + ("Q" if is_long else "I"), len(luni_body)))
                extra_out.extend(luni_body)
                if pad_len:
                    extra_out.extend(b"\x00" * pad_len)
            else:
                extra_out.extend(sig_raw)
                extra_out.extend(key_raw)
                extra_out.extend(ln_raw)
                extra_out.extend(content)
                if orig_pad:
                    extra_out.extend(b"\x00" * orig_pad)

        rem4 = (4 - (len(extra_out) % 4)) % 4
        if rem4:
            extra_out.extend(b"\x00" * rem4)

        out.extend(new_fixed_head)
        out.extend(nch_raw)
        out.extend(new_ch_table)
        out.extend(blend_flags)
        out.extend(struct.pack(e + "I", len(extra_out)))
        out.extend(extra_out)

    old_hdr_end = f.tell()
    old_hdr_len = old_hdr_end - layr_off
    new_layr_len = layr_len + (len(out) - old_hdr_len) + delta_channels_total

    # Construye plan de streaming de canales con offsets exactos del archivo original
    channel_plan: list[tuple[int, int, bytes | None]] = []
    ch_pos = old_hdr_end
    for ch_list in per_layer_channels:
        for _cid, old_len, rep_bytes in ch_list:
            channel_plan.append((ch_pos, old_len, rep_bytes))
            ch_pos += old_len
    return bytes(out), old_hdr_end, new_layr_len, channel_plan


def _write_channels_streaming(src_f, dst_f, channel_plan: list[tuple[int, int, bytes | None]],
                              layr_end: int) -> None:
    """Copia canales originales en bloques contiguos largos y escribe los reemplazados."""
    run_start = None
    run_len = 0

    def _flush():
        nonlocal run_start, run_len
        if run_start is not None and run_len > 0:
            _stream_copy_range(src_f, dst_f, run_start, run_len)
        run_start = None
        run_len = 0

    last_end = None
    for off, old_len, rep in channel_plan:
        if rep is None:
            if run_start is None:
                run_start = off
                run_len = old_len
            elif off == run_start + run_len:
                run_len += old_len
            else:
                _flush()
                run_start = off
                run_len = old_len
        else:
            _flush()
            dst_f.write(rep)
        last_end = off + old_len

    _flush()
    if last_end is not None and last_end < layr_end:
        _stream_copy_range(src_f, dst_f, last_end, layr_end - last_end)


def _stream_copy_range(src_f, dst_f, start: int, length: int) -> None:
    src_f.seek(start)
    rem = length
    while rem > 0:
        chunk = src_f.read(min(_CHUNK_BYTES, rem))
        if not chunk:
            break
        dst_f.write(chunk)
        rem -= len(chunk)


def _find_ifd0_tag_entry_offset(f, tag_id: int) -> tuple[int, str, bool]:
    """Localiza el offset exacto de la entrada de IFD0 para ``tag_id``."""
    f.seek(0)
    hdr = f.read(16)
    e = "<" if hdr[:2] == b"II" else ">"
    magic = struct.unpack_from(e + "H", hdr, 2)[0]
    bigtiff = (magic == 43)
    if bigtiff:
        ifd_off = struct.unpack_from(e + "Q", hdr, 8)[0]
        f.seek(ifd_off)
        n = struct.unpack(e + "Q", f.read(8))[0]
        entry_sz = 20
        base = ifd_off + 8
    else:
        ifd_off = struct.unpack_from(e + "I", hdr, 4)[0]
        f.seek(ifd_off)
        n = struct.unpack(e + "H", f.read(2))[0]
        entry_sz = 12
        base = ifd_off + 2
    for idx in range(n):
        pos = base + idx * entry_sz
        f.seek(pos)
        tid = struct.unpack(e + "H", f.read(2))[0]
        if tid == tag_id:
            return pos, e, bigtiff
    raise ValueError(f"Tag TIFF {tag_id} no encontrado en IFD0")


def patch_editable_file(
    src_path: str,
    dst_path: str,
    edits_by_layer: dict[int, dict[str, Any]],
    verify: bool = True,
) -> dict[str, Any]:
    """Genera una copia editable de ``src_path`` en ``dst_path`` con textos parcheados 0% Photoshop.

    ``edits_by_layer`` mapea ``layer_index -> {"new_text": str, "span_edits": [reps]}``
    donde cada rep es un dict canonico {start, end, old, new, ...} (las tuplas
    legadas (s, e, new) se normalizan derivando ``old`` del texto original).
    """
    src_path = os.path.abspath(src_path)
    dst_path = os.path.abspath(dst_path)
    from autocarta import safety
    ext = os.path.splitext(src_path)[1].lower()
    # El temporal conserva la extension real: la verificacion post-parche
    # inspecciona por extension y rechazaba la terminacion ".tmp" a secas.
    _dst_ext = os.path.splitext(dst_path)[1]
    _real_ext = _dst_ext if _dst_ext.lower() in (".tif", ".tiff", ".psd", ".psb") else ext
    tmp_path = (dst_path[: -len(_dst_ext)] + ".tmp" + _real_ext
                if _dst_ext else dst_path + ".tmp" + _real_ext)
    if (
        safety.is_same_file_or_path(src_path, dst_path)
        or safety.is_same_file_or_path(src_path, tmp_path)
    ):
        raise ValueError("Por seguridad nunca se sobreescribe el archivo original")
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)

    insp_src = INSP.inspect_file(src_path)
    layer_metas = {int(L["index"]): L for L in (insp_src.get("layers") or [])}
    doc_w = int(insp_src.get("width") or 0)
    doc_h = int(insp_src.get("height") or 0)
    doc_color_mode = str(insp_src.get("color_mode") or "CMYK")

    verify_info = None
    try:
        if ext in (".tif", ".tiff"):
            fsize = os.path.getsize(src_path)
            with open(src_path, "rb") as sf:
                tags, e_tif, bigtiff = INSP.read_tiff_ifd0(sf)
                if 37724 not in tags:
                    raise ValueError("El TIFF no contiene ImageSourceData (tag 37724)")
                _typ, isd_cnt, isd_off = tags[37724]
                isd_end = isd_off + isd_cnt
                rev, start, wide = INSP.detect_isd_reversal(sf, isd_off, isd_cnt)
                fe = "<" if rev else ">"
                blocks = INSP.walk_8bim_blocks(sf, start, isd_end, rev, fe)
                layer_key = next((k for k in ("Layr", "Lr16", "Lr32") if k in blocks), None)
                if not layer_key:
                    raise ValueError("ImageSourceData no contiene bloque Layr/Lr16/Lr32")
                layr_off, layr_len = blocks[layer_key]
                psb = layer_key in ("Lr16", "Lr32") or bool(wide)

                new_hdr, old_hdr_end, new_layr_len, ch_plan = _patch_layr_header(
                    sf, layr_off, layr_len, psb, fe, rev, edits_by_layer,
                    layer_metas=layer_metas, doc_w=doc_w, doc_h=doc_h,
                    color_mode=doc_color_mode,
                )
                tag_entry_pos, _, _ = _find_ifd0_tag_entry_offset(sf, 37724)

                # Ordena los bloques de ISD por offset para reconstruir ISD por streaming
                ordered_blocks = sorted(blocks.items(), key=lambda kv: kv[1][0])
                at_eof = (fsize - isd_end) <= 16

                with open(tmp_path, "wb") as df:
                    if at_eof:
                        _stream_copy_range(sf, df, 0, isd_off)
                        new_isd_off = isd_off
                    else:
                        _stream_copy_range(sf, df, 0, fsize)
                        pad_eof = (4 - (fsize % 4)) % 4
                        if pad_eof:
                            df.write(b"\x00" * pad_eof)
                        new_isd_off = df.tell()

                    _stream_copy_range(sf, df, isd_off, start - isd_off)

                    for bkey, (boff, blen) in ordered_blocks:
                        if bkey == "Txt2":
                            continue
                        hdr_sz = 12
                        is_long = False
                        for cand_sz in (12, 16):
                            if boff - cand_sz < start:
                                continue
                            sf.seek(boff - cand_sz)
                            s_raw = sf.read(4)
                            k_raw = sf.read(4)
                            s_dec = (s_raw[::-1] if rev else s_raw).decode("latin1")
                            k_dec = (k_raw[::-1] if rev else k_raw).decode("latin1")
                            if s_dec in ("8BIM", "8B64") and k_dec == bkey:
                                hdr_sz = cand_sz
                                is_long = (cand_sz == 16)
                                break
                        sig_key_off = boff - hdr_sz
                        sf.seek(sig_key_off)
                        sig_raw = sf.read(4)
                        key_raw = sf.read(4)

                        if bkey == layer_key:
                            df.write(sig_raw)
                            df.write(key_raw)
                            df.write(struct.pack(fe + ("Q" if is_long else "I"), new_layr_len))
                            df.write(new_hdr)
                            _write_channels_streaming(sf, df, ch_plan, boff + blen)
                            written_len = new_layr_len
                        else:
                            df.write(sig_raw)
                            df.write(key_raw)
                            df.write(struct.pack(fe + ("Q" if is_long else "I"), blen))
                            _stream_copy_range(sf, df, boff, blen)
                            written_len = blen
                        pad4 = (4 - (written_len % 4)) % 4
                        if pad4:
                            df.write(b"\x00" * pad4)

                    new_isd_end = df.tell()
                    new_isd_cnt = new_isd_end - new_isd_off
                    if not bigtiff and new_isd_end >= 0xFFFFFFFF:
                        raise ValueError("El TIFF resultante supera 4 GB (requiere BigTIFF)")

                    if bigtiff:
                        df.seek(tag_entry_pos + 4)
                        df.write(struct.pack(e_tif + "QQ", new_isd_cnt, new_isd_off))
                    else:
                        df.seek(tag_entry_pos + 4)
                        df.write(struct.pack(e_tif + "II", new_isd_cnt, new_isd_off))

        elif ext in (".psd", ".psb"):
            psb = (ext == ".psb")
            fsize = os.path.getsize(src_path)
            with open(src_path, "rb") as sf:
                hdr = sf.read(26)
                cm_len = struct.unpack(">I", sf.read(4))[0]
                sf.seek(cm_len, 1)
                ir_len = struct.unpack(">I", sf.read(4))[0]
                sf.seek(ir_len, 1)
                lm_len_pos = sf.tell()
                lm_len = struct.unpack(">Q" if psb else ">I", sf.read(8 if psb else 4))[0]
                lm_start = sf.tell()
                li_len_pos = sf.tell()
                li_len = struct.unpack(">Q" if psb else ">I", sf.read(8 if psb else 4))[0]
                li_start = sf.tell()
                li_end = li_start + li_len

                new_hdr, old_hdr_end, new_li_len, ch_plan = _patch_layr_header(
                    sf, li_start, li_len, psb, ">", False, edits_by_layer,
                    layer_metas=layer_metas, doc_w=doc_w, doc_h=doc_h,
                    color_mode=doc_color_mode,
                )
                pad2 = new_li_len % 2
                new_li_padded = new_li_len + pad2
                delta_li = new_li_padded - li_len
                new_lm_len = lm_len + delta_li
                lm_end = lm_start + lm_len

                # Escanea (solo cabeceras) Global Layer Mask + Additional Layer
                # Information para retirar Txt2 sin tocar el resto del LMInfo.
                # Ante cualquier inconsistencia degrada a copia verbatim.
                add_start = None
                add_blocks: list[tuple[int, int, bytes]] = []
                stripped_txt2 = 0
                scan_ok = lm_end <= fsize and li_end < lm_end
                if scan_ok:
                    if li_end + 4 > lm_end:
                        scan_ok = False
                    else:
                        sf.seek(li_end)
                        glm_len = struct.unpack(">I", sf.read(4))[0]
                        glm_data_end = li_end + 4 + glm_len
                        if glm_data_end >= lm_end:
                            scan_ok = False
                        else:
                            pos = None
                            for pp in range(5):
                                cand = glm_data_end + pp
                                if cand == lm_end:
                                    pos = cand
                                    break
                                if cand + 4 <= lm_end:
                                    sf.seek(cand)
                                    if sf.read(4) in (b"8BIM", b"8B64"):
                                        pos = cand
                                        break
                            if pos is None:
                                scan_ok = False
                            else:
                                add_start = pos
                                while pos < lm_end:
                                    if pos + 12 > lm_end:
                                        scan_ok = False
                                        break
                                    sf.seek(pos)
                                    sig = sf.read(4)
                                    key = sf.read(4)
                                    if sig not in (b"8BIM", b"8B64"):
                                        scan_ok = False
                                        break
                                    is_long = psb and key in INSP.PSD_LONG_KEYS
                                    len_sz = 8 if is_long else 4
                                    if pos + 8 + len_sz > lm_end:
                                        scan_ok = False
                                        break
                                    data_len = struct.unpack(
                                        ">Q" if is_long else ">I", sf.read(len_sz))[0]
                                    data_end = pos + 8 + len_sz + data_len
                                    if data_end > lm_end:
                                        scan_ok = False
                                        break
                                    end_pos = None
                                    for pp in range(5):
                                        cand = data_end + pp
                                        if cand == lm_end:
                                            end_pos = cand
                                            break
                                        if cand + 4 <= lm_end:
                                            sf.seek(cand)
                                            if sf.read(4) in (b"8BIM", b"8B64"):
                                                end_pos = cand
                                                break
                                    if end_pos is None:
                                        scan_ok = False
                                        break
                                    add_blocks.append((pos, end_pos, key))
                                    if key == b"Txt2":
                                        stripped_txt2 += end_pos - pos
                                    pos = end_pos
                                if scan_ok and pos != lm_end:
                                    scan_ok = False
                if not scan_ok:
                    add_start = None
                    add_blocks = []
                    stripped_txt2 = 0
                new_lm_len -= stripped_txt2

                with open(tmp_path, "wb") as df:
                    _stream_copy_range(sf, df, 0, lm_len_pos)
                    df.write(struct.pack(">Q" if psb else ">I", new_lm_len))
                    df.write(struct.pack(">Q" if psb else ">I", new_li_padded))
                    df.write(new_hdr)
                    _write_channels_streaming(sf, df, ch_plan, li_end)
                    if pad2:
                        df.write(b"\x00")
                    if add_start is not None:
                        if add_start > li_end:
                            _stream_copy_range(sf, df, li_end, add_start - li_end)
                        for blk_start, blk_end, blk_key in add_blocks:
                            if blk_key == b"Txt2":
                                continue
                            _stream_copy_range(sf, df, blk_start, blk_end - blk_start)
                        if lm_end < fsize:
                            _stream_copy_range(sf, df, lm_end, fsize - lm_end)
                    else:
                        _stream_copy_range(sf, df, li_end, fsize - li_end)
        else:
            raise ValueError(f"Formato no soportado para editable nativo: {ext}")

        if verify:
            verify_info = INSP.inspect_file(tmp_path)
            if verify_info.get("errors"):
                raise RuntimeError(f"Verificacion post-parche fallo: {verify_info['errors']}")
        os.replace(tmp_path, dst_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return {
        "ok": True,
        "path": dst_path,
        "layers_patched": len(edits_by_layer),
        "size_bytes": os.path.getsize(dst_path),
        "verified_layers": verify_info.get("layer_count") if verify_info else None,
        "verified_text_layers": verify_info.get("text_layer_count") if verify_info else None,
    }


def export_editable_native(
    source_file: str,
    dst_path: str,
    planned_updates: list[dict[str, Any]],
    verify: bool = True,
) -> dict[str, Any]:
    """Puente directo desde ``validator.plan_updates`` hacia ``patch_editable_file``."""
    edits_by_layer: dict[int, dict[str, Any]] = {}
    for upd in planned_updates or []:
        li = upd.get("layer_index")
        new_text = upd.get("new_text")
        if li is None or new_text is None:
            continue
        spans = []
        for s in upd.get("replacements") or []:
            if isinstance(s, dict):
                # Esquema canonico completo: preservar old/prefix/suffix/
                # slot_id/... tal cual llega de validator.plan_updates.
                if (s.get("start") is not None and s.get("end") is not None
                        and s.get("new") is not None):
                    spans.append(dict(s))
            elif isinstance(s, (tuple, list)) and len(s) >= 3:
                spans.append({"start": int(s[0]), "end": int(s[1]),
                              "new": str(s[2])})
        if not spans:
            for s in upd.get("slots") or []:
                if not isinstance(s, dict):
                    continue
                st = s.get("token_start")
                en = s.get("token_end")
                nt = s.get("new_token")
                if st is not None and en is not None and nt is not None:
                    rep = {"start": int(st), "end": int(en), "new": str(nt)}
                    if s.get("original_token") is not None:
                        rep["old"] = s["original_token"]
                    for k in ("prefix", "suffix", "slot_id", "slot_key",
                              "product_id", "price_label", "original_amount",
                              "original_token", "amount_start", "amount_end"):
                        if k in s and k not in rep:
                            rep[k] = s[k]
                    spans.append(rep)
        edits_by_layer[int(li)] = {
            "new_text": str(new_text),
            "span_edits": spans or None,
        }
    return patch_editable_file(source_file, dst_path, edits_by_layer, verify=verify)
