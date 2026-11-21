"""Pruebas del parser binario de Artboards (artb/artd) y Onboarding Universal.

Cubre:
  1. Parser binario artb/artd en un PSD sintetico con 2 Artboards (valida
     inspected["artboards"], coordenadas, orden visual y recorte en 2 paginas
     en manifest.json).
  2. analyze_design_file detectando artboards vs pag_folders vs single_page,
     suggested_menu (postres, cenas, bebidas, desayunos), suggested_language
     (en vs es), suggested_currency y reutilizacion de inspected_cache.
  3. Multiples precios por platillo (Chico $65 / Grande $85 y $120 / $165 ->
     2 filas en product_prices con price_label distintos, 1 solo producto).
  4. extra_categories creando variantes de canal/temporada (Delivery +25%,
     Temporada Alta +10%) con precios calculados correctamente.
  5. Carta multi-idioma ES + EN con share_prices_from_template_id: 0 productos
     duplicados, slots de EN apuntan a los product_id de ES, y editar el precio
     en ES refleja el mismo precio para EN.
"""

from __future__ import annotations

import json
import os
import sqlite3
import struct

import pytest
from PIL import Image

from autocarta import onboarding
from autocarta.blueprint.store import BlueprintStore
from autocarta.blueprint.validator import plan_updates
from autocarta.db.repository import CatalogRepository
from autocarta.exporter import standalone_exporter as SE
from autocarta.inspector import tiff_psd_inspector as M


# --------------------------------------------------------------------------- #
# Helpers para construir un PSD binario sintetico con Artboards (artb/artd)   #
# --------------------------------------------------------------------------- #
def _utf16be_bom(text: str) -> bytes:
    return b"\xfe\xff" + text.encode("utf-16-be")


def _build_engine_data_bytes(text: str, font: str = "Futura-Bold",
                             size: float = 60.0) -> bytes:
    txt = _utf16be_bom(text)
    n = len(text)
    return (
        b"<< /EngineDict << /Editor << /Text (" + txt + b") >> "
        b"/StyleRun << /RunArray [ << /StyleSheet << /StyleSheetData << "
        b"/Font 0 /FontSize " + repr(size).encode("latin1") + b" "
        b"/FauxBold true /FauxItalic false /AutoLeading true "
        b"/FillColor << /Type 2 /Values [ 0.0 0.0 0.0 1.0 ] >> "
        b">> >> >> ] /RunLengthArray [ " + str(n).encode("latin1") + b" ] >> "
        b"/ParagraphRun << /RunArray [ << /ParagraphSheet << /Properties << "
        b"/Justification 0 >> >> >> ] "
        b"/RunLengthArray [ " + str(n).encode("latin1") + b" ] >> >> "
        b"/ResourceDict << /FontSet [ << /Name (" + font.encode("latin1") + b") "
        b"/Script 0 /FontType 1 /Synthetic 0 >> ] >> >>"
    )


def _pack_addinfo_block(key: str, payload: bytes, endian: str = ">",
                        rev: bool = False) -> bytes:
    sig = b"MIB8" if rev else b"8BIM"
    k = key.encode("latin1")[::-1] if rev else key.encode("latin1")
    padded = payload + (b"\x00" if len(payload) % 2 else b"")
    return sig + k + struct.pack(endian + "I", len(padded)) + padded


def _build_luni_payload(name: str, endian: str = ">") -> bytes:
    enc = "utf-16-be" if endian == ">" else "utf-16-le"
    return struct.pack(endian + "I", len(name)) + name.encode(enc)


def _build_lsct_payload(lsct_type: int, endian: str = ">") -> bytes:
    return struct.pack(endian + "I", lsct_type)


def _build_artb_payload(top: float, left: float, bottom: float, right: float,
                        endian: str = ">", rev: bool = False) -> bytes:
    def fcc(s: str) -> bytes:
        b = s.encode("latin1")
        return b[::-1] if rev else b

    # ActionDescriptor de artboardRect: Top , Left, Btom, Rght (doub)
    rect_desc = bytearray()
    rect_desc += struct.pack(endian + "I", 0)              # name empty
    rect_desc += struct.pack(endian + "I", 0) + fcc("abRt")
    rect_desc += struct.pack(endian + "I", 4)              # 4 items
    for k, val in (("Top ", top), ("Left", left), ("Btom", bottom), ("Rght", right)):
        rect_desc += struct.pack(endian + "I", 0) + fcc(k)
        rect_desc += fcc("doub") + struct.pack(endian + "d", float(val))

    # ActionDescriptor raiz con clave "artboardRect" (Objc)
    root_desc = bytearray()
    root_desc += struct.pack(endian + "I", 16)             # 4-byte descriptor version
    root_desc += struct.pack(endian + "I", 0)              # name empty
    root_desc += struct.pack(endian + "I", 0) + fcc("artb")
    root_desc += struct.pack(endian + "I", 1)              # 1 item
    key_bytes = b"artboardRect"
    root_desc += struct.pack(endian + "I", len(key_bytes)) + key_bytes
    root_desc += fcc("Objc") + bytes(rect_desc)
    return bytes(root_desc)


def _build_tysh_payload(text: str, tx: float = 100.0, ty: float = 200.0) -> bytes:
    ed = _build_engine_data_bytes(text)
    buf = bytearray()
    buf += struct.pack(">H", 1)  # version
    buf += struct.pack(">6d", 1.0, 0.0, 0.0, 1.0, float(tx), float(ty))  # 48 bytes (2..50)
    buf += struct.pack(">H", 50)  # text version (50..52)
    buf += struct.pack(">I", 16)  # descriptor version at offset 52
    # Texto y EngineData para extract_tysh
    buf += b"Txt " + b"TEXT" + struct.pack(">I", len(text)) + text.encode("utf-16-be")
    buf += b"EngineData" + b"tdta" + struct.pack(">I", len(ed)) + ed
    return bytes(buf)


def _pack_layer_record(name: str, bbox: tuple[int, int, int, int],
                       addinfo_blocks: list[bytes], visible: bool = True) -> bytes:
    top, left, bottom, right = bbox
    flags = 0 if visible else 2
    rec = bytearray()
    rec += struct.pack(">iiii", top, left, bottom, right)
    rec += struct.pack(">H", 0)  # 0 canales para registro sintetico
    rec += b"8BIM" + b"norm"
    rec += struct.pack(">BBBB", 255, 0, flags, 0)

    extra = bytearray()
    extra += struct.pack(">I", 0)  # mask_len = 0
    extra += struct.pack(">I", 0)  # blend_len = 0
    # Pascal string padded to 4 bytes
    raw_name = name.encode("latin1", "replace")[:31]
    plen = len(raw_name)
    pad = (4 - ((1 + plen) % 4)) % 4
    extra += struct.pack(">B", plen) + raw_name + (b"\x00" * pad)
    for blk in addinfo_blocks:
        extra += blk

    rec += struct.pack(">I", len(extra)) + extra
    return bytes(rec)


def _build_synthetic_psd_with_two_artboards(path: str) -> str:
    """Construye un PSD binario real con 2 Artboards (300x400 y 300x400 en lienzo 600x400)."""
    width, height = 600, 400
    records_bytes = []

    # Artboard 2 (derecha: left=300..600, top=0..400) puesto primero en el archivo
    # para verificar que inspect_file los ordena visualmente left-to-right.
    records_bytes.append(_pack_layer_record(
        "</Layer group>", (0, 0, 0, 0),
        [_pack_addinfo_block("lsct", _build_lsct_payload(3))],
    ))
    records_bytes.append(_pack_layer_record(
        "Platos Mesa 2", (100, 340, 260, 560),
        [
            _pack_addinfo_block("luni", _build_luni_payload("Platos Mesa 2")),
            _pack_addinfo_block("TySh", _build_tysh_payload("Tacos dorados $85\rAgua horchata $40\r", tx=340, ty=120)),
        ],
    ))
    records_bytes.append(_pack_layer_record(
        "Mesa 2", (0, 300, 400, 600),
        [
            _pack_addinfo_block("luni", _build_luni_payload("Mesa 2")),
            _pack_addinfo_block("lsct", _build_lsct_payload(1)),
            _pack_addinfo_block("artd", _build_artb_payload(0, 300, 400, 600)),
        ],
    ))

    # Artboard 1 (izquierda: left=0..300, top=0..400) con bloque 'artb'
    records_bytes.append(_pack_layer_record(
        "</Layer group>", (0, 0, 0, 0),
        [_pack_addinfo_block("lsct", _build_lsct_payload(3))],
    ))
    records_bytes.append(_pack_layer_record(
        "Platos Mesa 1", (100, 40, 260, 260),
        [
            _pack_addinfo_block("luni", _build_luni_payload("Platos Mesa 1")),
            _pack_addinfo_block("TySh", _build_tysh_payload("Chilaquiles verdes $95\rCafe de olla $45\r", tx=40, ty=120)),
        ],
    ))
    records_bytes.append(_pack_layer_record(
        "Mesa 1", (0, 0, 400, 300),
        [
            _pack_addinfo_block("luni", _build_luni_payload("Mesa 1")),
            _pack_addinfo_block("lsct", _build_lsct_payload(1)),
            _pack_addinfo_block("artb", _build_artb_payload(0, 0, 400, 300)),
        ],
    ))

    li_body = struct.pack(">h", len(records_bytes)) + b"".join(records_bytes)
    if len(li_body) % 2:
        li_body += b"\x00"
    lm_body = struct.pack(">I", len(li_body)) + li_body + struct.pack(">I", 0)

    # Header PSD (RGB, 3 canales, 600x400)
    header = (
        b"8BPS"
        + struct.pack(">H", 1)
        + (b"\x00" * 6)
        + struct.pack(">HIIHH", 3, height, width, 8, 3)
    )
    cm_section = struct.pack(">I", 0)
    ir_section = struct.pack(">I", 0)
    lm_section = struct.pack(">I", len(lm_body)) + lm_body

    # Composite Image Data (compression=0 raw planar RGB): mitad izquierda y derecha con tonos distintos
    left_w = 300
    right_w = 300
    r_row = (b"\xdc" * left_w) + (b"\x28" * right_w)
    g_row = (b"\x50" * left_w) + (b"\xb4" * right_w)
    b_row = (b"\x3c" * left_w) + (b"\xdc" * right_w)
    image_data = struct.pack(">H", 0) + (r_row * height) + (g_row * height) + (b_row * height)

    with open(path, "wb") as fh:
        fh.write(header + cm_section + ir_section + lm_section + image_data)
    return path


# --------------------------------------------------------------------------- #
# Helpers sinteticos de capas para pruebas de onboarding                      #
# --------------------------------------------------------------------------- #
B = ("Futura-Bold", 62.5, 75.0, True)
H = ("Futura-Bold", 100.0, 120.0, True)


def _seg(text, style=B):
    return (text, *style)


def mk_layer(index, path, text, segs=None, ty=400, tx=500, right=None, visible=True):
    if segs is None:
        segs = [_seg(text, B)]
    runs, pos = [], 0
    for txt, font, size, lead, auto in segs:
        runs.append({"start": pos, "end": pos + len(txt), "font_name": font,
                     "font_size": size, "leading": lead, "auto_leading": auto,
                     "substring": txt})
        pos += len(txt)
    assert pos == len(text), (pos, len(text))
    bbox = {"top": ty, "left": tx, "bottom": ty + 300,
            "right": right if right is not None else tx + 800}
    return {"index": index, "name": path.split(" / ")[-1], "path": path,
            "visible": visible, "effective_visible": visible, "bbox": bbox,
            "text": {"transform": [1, 0, 0, 1, tx, ty], "text": text,
                     "engine": {"style_runs": runs, "paragraph_runs": []}}}


def _inspected(layers, groups=None, artboards=None, smart_objects=None, fmt="PSD"):
    return {
        "file": "sintetica.psd",
        "filename": "sintetica.psd",
        "width": 1600,
        "height": 1000,
        "dpi": 300.0,
        "layers": layers,
        "text_layers": [l for l in layers if l.get("text")],
        "groups": groups or [],
        "artboards": artboards or [],
        "smart_objects": smart_objects or [],
        "warnings": [],
        "errors": [],
        "format": fmt,
    }


# --------------------------------------------------------------------------- #
# 1. Parser binario artb/artd en PSD sintetico + recorte en manifest.json     #
# --------------------------------------------------------------------------- #
def test_binary_artboard_parser_and_manifest_crop(tmp_path):
    psd_path = str(tmp_path / "menu_2_mesas.psd")
    _build_synthetic_psd_with_two_artboards(psd_path)

    # Tambien verificar endianness little-endian (TIFF reversed FourCC) y fallo seguro
    le_payload = _build_artb_payload(10, 20, 310, 220, endian="<", rev=True)
    le_rect = M.extract_artboard_rect(le_payload, e="<", rev=True)
    assert le_rect == {
        "top": 10, "left": 20, "bottom": 310, "right": 220,
        "width": 200, "height": 300,
    }
    assert M.extract_artboard_rect(b"corrupt_bytes_123", e=">", rev=False) is None

    inspected = M.inspect_file(psd_path)
    assert inspected["errors"] == []
    assert "artboards" in inspected
    artboards = inspected["artboards"]
    assert len(artboards) == 2

    # Orden visual: Mesa 1 (left=0) antes que Mesa 2 (left=300)
    assert [ab["name"] for ab in artboards] == ["Mesa 1", "Mesa 2"]
    assert artboards[0]["rect"] == {
        "top": 0, "left": 0, "bottom": 400, "right": 300,
        "width": 300, "height": 400,
    }
    assert artboards[1]["rect"] == {
        "top": 0, "left": 300, "bottom": 400, "right": 600,
        "width": 300, "height": 400,
    }
    ab_groups = [g for g in inspected["groups"] if g.get("is_artboard")]
    assert len(ab_groups) == 2
    assert all(g["artboard_rect"]["width"] == 300 and g["artboard_rect"]["height"] == 400
               for g in ab_groups)

    # Importar con compiled_root para verificar el recorte en 2 paginas en manifest.json
    db_path = str(tmp_path / "artboards.sqlite")
    compiled_root = str(tmp_path / "compiled")
    os.makedirs(compiled_root, exist_ok=True)

    res = onboarding.import_new_design_file(
        psd_path, db_path, brand_name="Casa Mesa", category_name="General",
        menu_type="desayunos", compiled_root=compiled_root,
    )
    assert res["ok"] is True, res
    assert res["structure"] == "artboards"
    assert res["pages_detected"] == 2
    assert res["preview_manifest"] and os.path.isfile(res["preview_manifest"])

    with open(res["preview_manifest"], encoding="utf-8") as fh:
        manifest = json.load(fh)
    assert len(manifest["pages"]) == 2
    p1, p2 = manifest["pages"]
    assert p1["name"] == "Mesa 1" and p1["slug"] == "pag1"
    assert p2["name"] == "Mesa 2" and p2["slug"] == "pag2"
    assert p1["background"] == "pag_01_bg.tif"
    assert p2["background"] == "pag_02_bg.tif"

    out_dir = os.path.dirname(res["preview_manifest"])
    bg1_path = os.path.join(out_dir, "pag_01_bg.tif")
    bg2_path = os.path.join(out_dir, "pag_02_bg.tif")
    assert os.path.isfile(bg1_path) and os.path.isfile(bg2_path)
    with Image.open(bg1_path) as im1, Image.open(bg2_path) as im2:
        assert im1.size == (300, 400)
        assert im2.size == (300, 400)
        assert im1.mode == "CMYK" and im2.mode == "CMYK"
        # Los dos artboards tenian colores distintos en el composite
        assert im1.getpixel((150, 200)) != im2.getpixel((150, 200))


# --------------------------------------------------------------------------- #
# 2. analyze_design_file + inferencia de menu/idioma + inspected_cache        #
# --------------------------------------------------------------------------- #
def test_analyze_design_file_and_cache_reuse(tmp_path, monkeypatch):
    # 2a. Archivo .ai devuelve metadatos basicos sin lanzar Illustrator
    ai_path = tmp_path / "Breakfast_Menu_EN.ai"
    ai_path.write_bytes(b"%PDF-1.5 fake ai")
    ai_info = onboarding.analyze_design_file(str(ai_path))
    assert ai_info["ok"] is True
    assert ai_info["format"] == "AI"
    assert ai_info["structure"] == "ai_artboards"
    assert ai_info["pages_count"] == 1
    assert ai_info["suggested_menu"] == "desayunos"
    assert ai_info["suggested_language"] == "en"

    # 2b. Deteccion de structure="artboards", menu="postres", idioma="es"
    ab_layers = [
        mk_layer(0, "Mesa Postres / POSTRES", "POSTRES\r", [_seg("POSTRES\r", H)], 80),
        mk_layer(1, "Mesa Postres / items", "Pastel de chocolate $95\rDulce de leche $75\r",
                 [_seg("Pastel de chocolate $95\r", B), _seg("Dulce de leche $75\r", B)], 220),
    ]
    ab_struct = _inspected(
        ab_layers,
        groups=[{
            "name": "Mesa Postres", "path": "Mesa Postres", "visible": True,
            "effective_visible": True, "is_artboard": True,
            "artboard_rect": {"top": 0, "left": 0, "bottom": 1000, "right": 800,
                              "width": 800, "height": 1000},
        }],
        artboards=[{
            "name": "Mesa Postres", "path": "Mesa Postres", "index": 2, "visible": True,
            "rect": {"top": 0, "left": 0, "bottom": 1000, "right": 800,
                     "width": 800, "height": 1000},
        }],
    )
    f_postres = tmp_path / "carta_generica.psd"
    f_postres.write_bytes(b"fake")
    call_count = {"n": 0}

    def _counted_inspect(p):
        call_count["n"] += 1
        return ab_struct

    monkeypatch.setattr(onboarding, "inspect_file", _counted_inspect)
    info_ab = onboarding.analyze_design_file(str(f_postres))
    assert info_ab["ok"] is True
    assert info_ab["structure"] == "artboards"
    assert info_ab["pages_count"] == 1
    assert info_ab["pages"][0]["rect"]["width"] == 800
    assert info_ab["suggested_menu"] == "postres"
    assert info_ab["suggested_language"] == "es"
    assert info_ab["suggested_currency"] == "MXN"
    assert info_ab["dishes_count"] == 2
    assert info_ab["prices_count"] == 2
    assert call_count["n"] == 1

    # Reutilizar inspected_cache en import_new_design_file sin re-llamar inspect_file
    db_path = tmp_path / "cache.sqlite"
    imp = onboarding.import_new_design_file(
        str(f_postres), str(db_path), brand_name="Dulceria",
        inspected_cache=info_ab["_inspected"],
    )
    assert imp["ok"] is True
    assert call_count["n"] == 1  # No se volvio a invocar inspect_file!
    assert imp["menu_type"] == "postres"

    # 2c. Deteccion de pag_folders, cenas, bebidas, desayunos e ingles (en)
    pag_layers = [
        mk_layer(0, "Pag 1 / DINNER", "DINNER\r", [_seg("DINNER\r", H)], 80),
        mk_layer(1, "Pag 1 / items",
                 "Chicken burger $180 USD\rCaesar salad $140 USD\r",
                 [_seg("Chicken burger $180 USD\r", B),
                  _seg("Caesar salad $140 USD\r", B)], 220),
        mk_layer(2, "Pag 2 / items", "Club sandwich $160 USD\r",
                 [_seg("Club sandwich $160 USD\r", B)], 220),
    ]
    pag_struct = _inspected(
        pag_layers,
        groups=[{"path": "Pag 1", "name": "Pag 1", "visible": True},
                {"path": "Pag 2", "name": "Pag 2", "visible": True}],
    )
    monkeypatch.setattr(onboarding, "inspect_file", lambda p: pag_struct)
    f_cenas = tmp_path / "menu_night.psd"
    f_cenas.write_bytes(b"fake")
    info_pag = onboarding.analyze_design_file(str(f_cenas))
    assert info_pag["structure"] == "pag_folders"
    assert info_pag["pages_count"] == 2
    assert info_pag["suggested_menu"] == "cenas"
    assert info_pag["suggested_language"] == "en"
    assert info_pag["suggested_currency"] == "USD"

    # Bebidas por titulo de capa
    beb_struct = _inspected([
        mk_layer(0, "COCTELES Y BARRA", "COCTELES Y BARRA\r", [_seg("COCTELES Y BARRA\r", H)], 80),
        mk_layer(1, "items", "Margarita $110\r", [_seg("Margarita $110\r", B)], 220),
    ])
    monkeypatch.setattr(onboarding, "inspect_file", lambda p: beb_struct)
    f_beb = tmp_path / "archivo_sin_pista.psd"
    f_beb.write_bytes(b"fake")
    info_beb = onboarding.analyze_design_file(str(f_beb))
    assert info_beb["structure"] == "single_page"
    assert info_beb["suggested_menu"] == "bebidas"
    assert info_beb["suggested_language"] == "es"


# --------------------------------------------------------------------------- #
# 3. Multiples precios por platillo (price_label)                             #
# --------------------------------------------------------------------------- #
def test_multi_price_per_dish_labels(tmp_path, monkeypatch):
    layers = [
        mk_layer(
            0, "Pag 1 / Cafeteria",
            "Cafe Latte Chico $65 / Grande $85\r"
            "Tisana Frutal $120 / $165\r"
            "Espresso Americano $50\r",
            [
                _seg("Cafe Latte Chico $65 / Grande $85\r", B),
                _seg("Tisana Frutal $120 / $165\r", B),
                _seg("Espresso Americano $50\r", B),
            ],
            300,
        ),
    ]
    structure = _inspected(
        layers,
        groups=[{"path": "Pag 1", "name": "Pag 1", "visible": True}],
    )
    f_path = tmp_path / "bebidas_tamanos.tif"
    f_path.write_bytes(b"fake")
    monkeypatch.setattr(onboarding, "inspect_file", lambda p: structure)

    analysis = onboarding.analyze_design_file(str(f_path))
    assert analysis["dishes_count"] == 3
    assert analysis["prices_count"] == 5
    assert analysis["multi_price_dishes"] == 2

    db_path = tmp_path / "multiprice.sqlite"
    res = onboarding.import_new_design_file(
        str(f_path), str(db_path), brand_name="Cafeteria",
        category_name="General", menu_type="bebidas",
        inspected_cache=analysis["_inspected"],
    )
    assert res["ok"] is True, res
    assert res["dishes_created"] == 3
    assert res["prices_created"] == 5
    assert res["slots_created"] == 5

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        prods = conn.execute("SELECT id, display_name FROM products ORDER BY id").fetchall()
        assert len(prods) == 3

        latte = next(p for p in prods if "latte" in p["display_name"].lower())
        latte_prices = conn.execute(
            "SELECT price_label, final_price FROM product_prices WHERE product_id=? ORDER BY final_price",
            (latte["id"],),
        ).fetchall()
        assert [(r["price_label"], r["final_price"]) for r in latte_prices] == [
            ("chico", "65"),
            ("grande", "85"),
        ]

        tisana = next(p for p in prods if "tisana" in p["display_name"].lower())
        tisana_prices = conn.execute(
            "SELECT price_label, final_price FROM product_prices WHERE product_id=? ORDER BY final_price",
            (tisana["id"],),
        ).fetchall()
        assert [(r["price_label"], r["final_price"]) for r in tisana_prices] == [
            ("default", "120"),
            ("opcion_2", "165"),
        ]

        espresso = next(p for p in prods if "espresso" in p["display_name"].lower())
        esp_prices = conn.execute(
            "SELECT price_label, final_price FROM product_prices WHERE product_id=?",
            (espresso["id"],),
        ).fetchall()
        assert [(r["price_label"], r["final_price"]) for r in esp_prices] == [
            ("default", "50"),
        ]

        slot_labels = {
            (r["product_id"], r["price_label"]): r["original_amount"]
            for r in conn.execute("SELECT product_id, price_label, original_amount FROM blueprint_slots")
        }
        assert slot_labels[(latte["id"], "chico")] == "65"
        assert slot_labels[(latte["id"], "grande")] == "85"
        assert slot_labels[(tisana["id"], "default")] == "120"
        assert slot_labels[(tisana["id"], "opcion_2")] == "165"
        assert slot_labels[(espresso["id"], "default")] == "50"
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 4. extra_categories creando variantes con ajuste % y redondeo               #
# --------------------------------------------------------------------------- #
def test_extra_categories_channel_and_season_variants(tmp_path, monkeypatch):
    layers = [
        mk_layer(
            0, "Pag 1 / Comidas",
            "Arrachera Norteña $200\rEnchiladas Suizas $120\r",
            [
                _seg("Arrachera Norteña $200\r", B),
                _seg("Enchiladas Suizas $120\r", B),
            ],
            300,
        ),
    ]
    structure = _inspected(
        layers,
        groups=[{"path": "Pag 1", "name": "Pag 1", "visible": True}],
    )
    f_path = tmp_path / "comidas_base.tif"
    f_path.write_bytes(b"fake")
    monkeypatch.setattr(onboarding, "inspect_file", lambda p: structure)

    db_path = tmp_path / "extra_cats.sqlite"
    res = onboarding.import_new_design_file(
        str(f_path), str(db_path),
        brand_name="Asador",
        category_name="Salon",
        menu_type="comidas",
        extra_categories=[
            {"name": "Delivery", "pct": 25, "rounding": "none"},
            {"name": "Temporada Alta", "pct": 10, "rounding": "none"},
        ],
    )
    assert res["ok"] is True, res
    assert set(res["extra_categories_created"]) == {"Delivery", "Temporada Alta"}

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        variants = {
            r["code"]: r["id"]
            for r in conn.execute("SELECT id, code FROM variants")
        }
        assert {"Salon", "Delivery", "Temporada Alta"} <= set(variants)

        def prices_for(v_code):
            rows = conn.execute(
                "SELECT p.display_name, pp.final_price "
                "FROM product_prices pp JOIN products p ON p.id=pp.product_id "
                "WHERE pp.variant_id=?",
                (variants[v_code],),
            ).fetchall()
            return {r["display_name"]: r["final_price"] for r in rows}

        assert prices_for("Salon") == {"Arrachera Norteña": "200", "Enchiladas Suizas": "120"}
        # Delivery +25%: 200 -> 250, 120 -> 150
        assert prices_for("Delivery") == {"Arrachera Norteña": "250", "Enchiladas Suizas": "150"}
        # Temporada Alta +10%: 200 -> 220, 120 -> 132
        assert prices_for("Temporada Alta") == {"Arrachera Norteña": "220", "Enchiladas Suizas": "132"}
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 5. Carta multi-idioma ES + EN con share_prices_from_template_id             #
# --------------------------------------------------------------------------- #
def test_multilanguage_es_en_shared_prices(tmp_path, monkeypatch):
    es_layers = [
        mk_layer(
            0, "Pag 1 / Desayunos",
            "Huevos Rancheros $95\rHot Cakes con Tocino $115\rJugo de Naranja $55\r",
            [
                _seg("Huevos Rancheros $95\r", B),
                _seg("Hot Cakes con Tocino $115\r", B),
                _seg("Jugo de Naranja $55\r", B),
            ],
            300,
        ),
    ]
    en_layers = [
        mk_layer(
            0, "Pag 1 / Breakfast",
            "Ranchero Eggs $95\rPancakes with Bacon $115\rOrange Juice $55\r",
            [
                _seg("Ranchero Eggs $95\r", B),
                _seg("Pancakes with Bacon $115\r", B),
                _seg("Orange Juice $55\r", B),
            ],
            300,
        ),
    ]
    es_struct = _inspected(es_layers, groups=[{"path": "Pag 1", "name": "Pag 1", "visible": True}])
    en_struct = _inspected(en_layers, groups=[{"path": "Pag 1", "name": "Pag 1", "visible": True}])

    es_file = tmp_path / "Desayunos_ES.psd"
    en_file = tmp_path / "Breakfast_EN.psd"
    es_file.write_bytes(b"fake_es")
    en_file.write_bytes(b"fake_en")

    db_path = tmp_path / "bilingual.sqlite"

    # 1. Importar carta base en Espanol
    res_es = onboarding.import_new_design_file(
        str(es_file), str(db_path),
        brand_name="Bistro", category_name="General",
        menu_type="desayunos", inspected_cache=es_struct,
        language="es", currency="MXN",
    )
    assert res_es["ok"] is True
    assert res_es["dishes_created"] == 3
    assert res_es["prices_created"] == 3
    es_tid = res_es["template_id"]

    # 2. Importar carta en Ingles compartiendo precios desde es_tid
    res_en = onboarding.import_new_design_file(
        str(en_file), str(db_path),
        brand_name="Bistro", category_name="General",
        menu_type="desayunos", inspected_cache=en_struct,
        language="en", currency="MXN",
        share_prices_from_template_id=es_tid,
    )
    assert res_en["ok"] is True
    assert res_en["dishes_created"] == 0
    assert res_en["prices_created"] == 0
    assert res_en["slots_created"] == 3
    en_tid = res_en["template_id"]

    # Verificar que existen exactamente 3 productos (0 duplicados) y que los slots de EN apuntan a los de ES
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM product_prices").fetchone()[0] == 3

        es_pids = [
            r["product_id"] for r in conn.execute(
                "SELECT product_id FROM blueprint_slots WHERE template_id=? ORDER BY id",
                (es_tid,),
            )
        ]
        en_pids = [
            r["product_id"] for r in conn.execute(
                "SELECT product_id FROM blueprint_slots WHERE template_id=? ORDER BY id",
                (en_tid,),
            )
        ]
        assert es_pids == en_pids

        en_meta = json.loads(
            conn.execute("SELECT metadata_json FROM templates WHERE id=?", (en_tid,)).fetchone()[0]
        )
        assert en_meta["language"] == "en"
        assert en_meta["shared_prices_from"] == es_tid
        assert en_meta["currency"] == "MXN"

        # 3. Editar el precio del primer platillo en ES (Huevos Rancheros: $95 -> $109)
        first_pid = es_pids[0]
        pp_id = conn.execute(
            "SELECT id FROM product_prices WHERE product_id=?", (first_pid,)
        ).fetchone()["id"]
        variant_id = conn.execute("SELECT id FROM variants LIMIT 1").fetchone()["id"]
    finally:
        conn.close()

    repo = CatalogRepository(str(db_path))
    try:
        repo.set_manual_price(pp_id, "109", rounding_rule="none")
    finally:
        repo.close()

    # Verificar que plan_updates para la plantilla EN refleja automaticamente $109 en Ranchero Eggs
    store = BlueprintStore(str(db_path))
    try:
        bp_en = store.load_blueprint(en_tid)
        bp_es = store.load_blueprint(es_tid)
    finally:
        store.close()

    db_prices = SE._load_db_prices(str(db_path), variant_id)
    plan_es = plan_updates(bp_es, db_prices, es_struct)
    plan_en = plan_updates(bp_en, db_prices, en_struct)

    assert len(plan_es["ready_updates"]) == 1
    assert "Huevos Rancheros $109" in plan_es["ready_updates"][0]["new_text"]
    assert len(plan_en["ready_updates"]) == 1
    assert "Ranchero Eggs $109" in plan_en["ready_updates"][0]["new_text"]
