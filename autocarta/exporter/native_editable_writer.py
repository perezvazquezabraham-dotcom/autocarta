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
from typing import Any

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
    arr_key = b"/RunLengthArray"
    arr_pos = eng.find(arr_key, sec_pos)
    if arr_pos < 0:
        return eng
    lb = eng.find(b"[", arr_pos)
    rb = eng.find(b"]", lb + 1) if lb >= 0 else -1
    if lb < 0 or rb < 0:
        return eng
    nums = [int(x) for x in re.findall(rb"\d+", eng[lb + 1:rb])]
    if not nums:
        return eng
    new_nums = _adjust_run_lengths(nums, edits_desc, new_total)
    replacement = b"[ " + b" ".join(str(x).encode("ascii") for x in new_nums) + b" ]"
    return eng[:lb] + replacement + eng[rb + 1:]


def patch_tysh_block(tysh_bytes: bytes, new_text: str,
                     span_edits: list[tuple[int, int, str]] | None = None) -> bytes:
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

    edits_desc = sorted(span_edits, key=lambda x: x[0], reverse=True)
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

def _patch_layr_header(f, layr_off: int, layr_len: int, psb: bool,
                       e: str, rev: bool,
                       edits_by_layer: dict[int, dict[str, Any]]) -> tuple[bytes, int, int]:
    """Reconstruye unicamente los registros de capa de ``Layr`` con ``TySh`` parcheados.

    Devuelve ``(new_header_bytes, old_header_end_offset, new_layr_len)``.
    Los datos binarios de canales (cientos de MB) se copian por streaming intactos.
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
    patched_count = 0

    for i in range(n):
        fixed_head = f.read(16)  # top, left, bottom, right
        nch_raw = f.read(2)
        nch = struct.unpack(e + "H", nch_raw)[0]
        ch_table = f.read(nch * (10 if psb else 6))
        blend_flags = f.read(12)  # 8BIM + blend + op + clip + flags + filler
        extra_len_raw = f.read(4)
        extra_len = struct.unpack(e + "I", extra_len_raw)[0]
        extra_start = f.tell()
        extra_end = extra_start + extra_len

        if i not in edits_by_layer:
            # Capa sin ediciones: copia byte a byte sin tocar nada!
            extra_raw = f.read(extra_len)
            out.extend(fixed_head)
            out.extend(nch_raw)
            out.extend(ch_table)
            out.extend(blend_flags)
            out.extend(extra_len_raw)
            out.extend(extra_raw)
            continue

        # Capa editada: copia mask + blend_ranges + pascal_name y parchea su bloque TySh
        edit_spec = edits_by_layer[i]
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

        while f.tell() < extra_end:
            blk_pos = f.tell()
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

            # Detecta el padding original que habia tras este sub-bloque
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
                    edit_spec["new_text"],
                    span_edits=edit_spec.get("span_edits"),
                )
                # Mantiene alineacion a 4 bytes (estandar ISD/PSD)
                pad_len = (4 - (len(new_content) % 4)) % 4
                extra_out.extend(sig_raw)
                extra_out.extend(key_raw)
                extra_out.extend(struct.pack(e + ("Q" if is_long else "I"), len(new_content)))
                extra_out.extend(new_content)
                if pad_len:
                    extra_out.extend(b"\x00" * pad_len)
                patched_count += 1
            else:
                extra_out.extend(sig_raw)
                extra_out.extend(key_raw)
                extra_out.extend(ln_raw)
                extra_out.extend(content)
                if orig_pad:
                    extra_out.extend(b"\x00" * orig_pad)

        # Garantiza extra_len par / alineado a 4 bytes
        rem4 = (4 - (len(extra_out) % 4)) % 4
        if rem4:
            extra_out.extend(b"\x00" * rem4)

        out.extend(fixed_head)
        out.extend(nch_raw)
        out.extend(ch_table)
        out.extend(blend_flags)
        out.extend(struct.pack(e + "I", len(extra_out)))
        out.extend(extra_out)

    old_hdr_end = f.tell()
    old_hdr_len = old_hdr_end - layr_off
    new_layr_len = layr_len + (len(out) - old_hdr_len)
    return bytes(out), old_hdr_end, new_layr_len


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

    ``edits_by_layer`` mapea ``layer_index -> {"new_text": str, "span_edits": [(s,e,new), ...]}``.
    """
    src_path = os.path.abspath(src_path)
    dst_path = os.path.abspath(dst_path)
    if src_path == dst_path:
        raise ValueError("Por seguridad nunca se sobreescribe el archivo original")
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    ext = os.path.splitext(src_path)[1].lower()
    tmp_path = dst_path + ".tmp"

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

            new_hdr, old_hdr_end, new_layr_len = _patch_layr_header(
                sf, layr_off, layr_len, psb, fe, rev, edits_by_layer
            )
            tag_entry_pos, _, _ = _find_ifd0_tag_entry_offset(sf, 37724)

            # Ordena los bloques de ISD por offset para reconstruir ISD por streaming
            ordered_blocks = sorted(blocks.items(), key=lambda kv: kv[1][0])
            at_eof = (fsize - isd_end) <= 16

            with open(tmp_path, "wb") as df:
                if at_eof:
                    # Copia todo lo anterior a ImageSourceData intacto
                    _stream_copy_range(sf, df, 0, isd_off)
                    new_isd_off = isd_off
                else:
                    # Si ISD no estaba al final, copia todo el archivo y agrega ISD nuevo al final
                    _stream_copy_range(sf, df, 0, fsize)
                    pad_eof = (4 - (fsize % 4)) % 4
                    if pad_eof:
                        df.write(b"\x00" * pad_eof)
                    new_isd_off = df.tell()

                # Escribe cabecera "Adobe Photoshop Document Data Block\0" + bloques 8BIM
                _stream_copy_range(sf, df, isd_off, start - isd_off)

                for bkey, (boff, blen) in ordered_blocks:
                    # Omite Txt2 para que Photoshop lea los bloques TySh actualizados!
                    if bkey == "Txt2":
                        continue
                    # Detecta exactamente si la cabecera 8BIM de este bloque es de 12 B (u32) o 16 B (u64)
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
                        chan_len = (boff + blen) - old_hdr_end
                        df.write(sig_raw)
                        df.write(key_raw)
                        df.write(struct.pack(fe + ("Q" if is_long else "I"), new_layr_len))
                        df.write(new_hdr)
                        _stream_copy_range(sf, df, old_hdr_end, chan_len)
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

                # Actualiza count y offset del tag 37724 en IFD0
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
            lm_end = lm_start + lm_len
            li_len_pos = sf.tell()
            li_len = struct.unpack(">Q" if psb else ">I", sf.read(8 if psb else 4))[0]
            li_start = sf.tell()
            li_end = li_start + li_len

            new_hdr, old_hdr_end, new_li_len = _patch_layr_header(
                sf, li_start, li_len, psb, ">", False, edits_by_layer
            )
            chan_len = li_end - old_hdr_end
            pad2 = new_li_len % 2
            new_li_padded = new_li_len + pad2
            delta_li = new_li_padded - li_len
            new_lm_len = lm_len + delta_li

            with open(tmp_path, "wb") as df:
                _stream_copy_range(sf, df, 0, lm_len_pos)
                df.write(struct.pack(">Q" if psb else ">I", new_lm_len))
                df.write(struct.pack(">Q" if psb else ">I", new_li_padded))
                df.write(new_hdr)
                _stream_copy_range(sf, df, old_hdr_end, chan_len)
                if pad2:
                    df.write(b"\x00")
                # Copia resto de Layer & Mask Info (global mask + addinfo) + Composite Image Data
                _stream_copy_range(sf, df, li_end, fsize - li_end)
    else:
        raise ValueError(f"Formato no soportado para editable nativo: {ext}")

    os.replace(tmp_path, dst_path)

    verify_info = None
    if verify:
        verify_info = INSP.inspect_file(dst_path)
        if verify_info.get("errors"):
            raise RuntimeError(f"Verificacion post-parche fallo: {verify_info['errors']}")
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
        for s in upd.get("slots") or []:
            st = s.get("token_start")
            en = s.get("token_end")
            nt = s.get("new_token")
            if st is not None and en is not None and nt is not None:
                spans.append((int(st), int(en), str(nt)))
        edits_by_layer[int(li)] = {
            "new_text": str(new_text),
            "span_edits": spans or None,
        }
    return patch_editable_file(source_file, dst_path, edits_by_layer, verify=verify)
