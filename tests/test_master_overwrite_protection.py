"""Pruebas de garantía dura contra sobrescritura de maestros originales.

Cubre:
  1. Nombre exacto (`original.tif`)
  2. Diferencias de mayúsculas/minúsculas (`ORIGINAL.TIF`)
  3. Rutas cortas 8.3 de Windows (`MAESTR~1\\ORIGIN~1.TIF`)
  4. Enlaces simbólicos (symlinks) y directory junctions de Windows
  5. Puntos/espacios finales en NTFS (`original.tif.`)

En todos los casos, el maestro original debe permanecer byte-a-byte idéntico
(mismo SHA-256 y mismo tamaño) y la operación peligrosa debe bloquearse.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import subprocess
import sys

import numpy as np
import pytest
from PIL import Image

from autocarta import safety
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import icc_profiles as IP
from autocarta.exporter import native_editable_writer as NEW
from autocarta.exporter import photoshop_exporter as PE
from autocarta.webview_bridge import AutoCartaBridge


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _win_short_path(path: str) -> str | None:
    if os.name != "nt":
        return None
    fn = ctypes.windll.kernel32.GetShortPathNameW
    buf_len = fn(str(path), None, 0)
    if buf_len <= 0:
        return None
    buf = ctypes.create_unicode_buffer(buf_len + 1)
    if fn(str(path), buf, buf_len + 1) <= 0:
        return None
    return buf.value


def _make_dir_link(link_path: str, target_dir: str) -> bool:
    try:
        os.symlink(target_dir, link_path, target_is_directory=True)
        return True
    except OSError:
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return proc.returncode == 0 and os.path.isdir(link_path)
        return False


def _setup_bridge_with_master(tmp_path):
    ws = tmp_path / "ws"
    masters_dir = tmp_path / "Carpeta De Maestros Originales"
    masters_dir.mkdir(parents=True)
    icc, _ = IP.load_icc_bytes("fogra39")
    master = masters_dir / "Carta Original Maestro.tif"
    Image.fromarray(np.full((120, 160, 4), 33, dtype=np.uint8), mode="CMYK").save(
        master, format="TIFF", dpi=(300, 300), icc_profile=icc,
    )

    comp = ws / "compiled" / "carta_m"
    comp.mkdir(parents=True)
    bg = comp / "pag_1.tif"
    Image.fromarray(np.full((120, 160, 4), 20, dtype=np.uint8), mode="CMYK").save(
        bg, format="TIFF", dpi=(300, 300), icc_profile=icc,
    )

    db = str(ws / "data" / "autocarta.sqlite")
    os.makedirs(os.path.dirname(db), exist_ok=True)
    repo = CatalogRepository(db)
    try:
        bid = repo.ensure_brand("MSTR", "Master Brand")
        vid = repo.ensure_variant(bid, "General", "General")
        cur = repo.conn.execute(
            "INSERT INTO templates(brand_id, variant_id, menu_type, name, file_path, metadata_json, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (bid, vid, "comidas", "Carta M", str(master), "{}", "2026-11-22T00:00:00Z"),
        )
        tid = int(cur.lastrowid)
        repo.conn.commit()
    finally:
        repo.close()

    manifest = {
        "slug": "carta_m",
        "dpi": 300.0,
        "template": {"id": tid, "name": "Carta M", "variant_id": vid},
        "pages": [{
            "name": "Pag 1",
            "slug": "pag_1",
            "background": "pag_1.tif",
            "width": 160,
            "height": 120,
            "dpi": 300.0,
            "price_layers": [],
        }],
    }
    (comp / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    bridge = AutoCartaBridge(
        workspace_dir=str(ws),
        db_path=db,
        compiled_root=str(ws / "compiled"),
        exports_root=str(ws / "exports"),
    )
    return bridge, tid, str(master), str(masters_dir)


def test_master_never_overwritten_exact_uppercase_short_and_symlink(tmp_path):
    bridge, tid, master, masters_dir = _setup_bridge_with_master(tmp_path)
    orig_hash = _sha256(master)
    orig_size = os.path.getsize(master)

    variants: list[tuple[str, str]] = [
        ("exacto", master),
        ("mayusculas", os.path.join(masters_dir, os.path.basename(master).upper())),
        ("ruta_relativa_dotdot", os.path.join(masters_dir, "..", os.path.basename(masters_dir), os.path.basename(master))),
    ]
    if os.name == "nt":
        variants.append(("punto_final_ntfs", master + "."))
        short_p = _win_short_path(master)
        if short_p:
            variants.append(("ruta_corta_8_3", short_p))

    link_dir = str(tmp_path / "enlace_maestros")
    if _make_dir_link(link_dir, masters_dir):
        variants.append(("symlink_o_junction_dir", os.path.join(link_dir, os.path.basename(master))))
        variants.append(("symlink_mayusculas", os.path.join(link_dir, os.path.basename(master).upper())))

    try:
        file_link = str(tmp_path / "alias_maestro.tif")
        os.symlink(master, file_link)
        variants.append(("symlink_archivo", file_link))
    except OSError:
        pass

    for label, target_path in variants:
        # 1) safety.is_same_file_or_path y assert_not_master_file detectan la colisión
        assert safety.is_same_file_or_path(target_path, master) is True, f"Falló safety en {label}: {target_path}"
        with pytest.raises(safety.SafetyViolationError):
            safety.assert_not_master_file(target_path, [master])

        # 2) native_editable_writer rechaza sobrescribir
        with pytest.raises(ValueError):
            NEW.patch_editable_file(master, target_path, {})

        # 3) photoshop_exporter rechaza sobrescribir
        with pytest.raises(ValueError):
            PE.check_output_safety(master, target_path)

        # 4) webview_bridge.export_formats (Guardar como / output_file) bloquea
        res = bridge.export_formats(
            [tid], "General",
            formats={"jpg": True, "pdf_cmyk": False, "tif_editable": False},
            output_file=target_path,
        )
        assert res["ok"] is False, f"export_formats permitió sobrescribir ({label}): {res}"
        assert _sha256(master) == orig_hash, f"Maestro alterado en {label}"
        assert os.path.getsize(master) == orig_size

    # 5) Colisión vía output_dir + custom_filename con extensión coincidente (o link dir)
    #    Simulamos un maestro .jpg para probar también la barrera justo antes de os.replace()
    master_jpg = os.path.join(masters_dir, "MaestroFoto.jpg")
    Image.new("RGB", (64, 64), (10, 20, 30)).save(master_jpg, format="JPEG")
    jpg_hash = _sha256(master_jpg)
    repo = bridge._repo()
    try:
        repo.conn.execute("UPDATE templates SET file_path=? WHERE id=?", (master_jpg, tid))
        repo.conn.commit()
    finally:
        repo.close()

    res_custom = bridge.export_formats(
        [tid], "General",
        formats={"jpg": True, "pdf_cmyk": False, "tif_editable": False,
                 "custom_filename": "MAESTROFOTO.JPG"},
        output_dir=link_dir if os.path.isdir(link_dir) else masters_dir,
    )
    assert res_custom["ok"] is False, res_custom
    assert _sha256(master_jpg) == jpg_hash

    # 6) Exportar a la misma carpeta de maestros queda bloqueado (aunque el nombre
    #    no coincida): ni el maestro ni archivos extra se escriben ahí.
    masters_listing = set(os.listdir(masters_dir))
    res_safe = bridge.export_formats(
        [tid], "General",
        formats={"jpg": True, "pdf_cmyk": False, "tif_editable": False,
                 "custom_filename": "Carta_2027_Nueva.jpg"},
        output_dir=masters_dir,
    )
    assert res_safe["ok"] is False, res_safe
    assert res_safe.get("blocked") is True, res_safe
    assert res_safe["files"] == []
    assert "maestro" in res_safe["error"].lower(), res_safe["error"]
    assert "bloquead" in res_safe["error"].lower(), res_safe["error"]
    assert _sha256(master_jpg) == jpg_hash
    assert _sha256(master) == orig_hash
    assert set(os.listdir(masters_dir)) == masters_listing

    # 7) Una carpeta hermana segura sigue exportando sin tocar los maestros
    safe_dir = tmp_path / "Salida Segura"
    safe_dir.mkdir()
    res_ok = bridge.export_formats(
        [tid], "General",
        # flat_output: sin la subcarpeta con fecha/hora que P2 crea por defecto,
        # el JPG debe quedar directo en la carpeta elegida.
        formats={"jpg": True, "pdf_cmyk": False, "tif_editable": False,
                 "flat_output": True},
        output_dir=str(safe_dir),
    )
    assert res_ok["ok"] is True, res_ok
    assert [n for n in os.listdir(safe_dir) if n.lower().endswith(".jpg")]
    assert _sha256(master_jpg) == jpg_hash
    assert set(os.listdir(masters_dir)) == masters_listing
