"""Regresion de plantillas comerciales trifold con precios y logo multilinea."""

import hashlib
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from autocarta import onboarding


ROOT = Path(__file__).resolve().parents[2]
TRIFOLD_PSD = (
    ROOT / "99_ARCHIVO_VIEJO" / "Test Cartas"
    / "Elegant-Trifold-Menu-Design-for-Restaurant"
    / "Elegant Trifold Menu Design for Restaurant.psd"
)


def _layer(index, path, text, *, font="Montserrat-Medium", size=24,
           top=300, left=150, width=500):
    return {
        "index": index,
        "name": path.split(" / ")[-1],
        "path": path,
        "visible": True,
        "effective_visible": True,
        "bbox": {"top": top, "left": left,
                 "bottom": top + max(size * 1.4, text.count("\r") * size * 1.2),
                 "right": left + width},
        "text": {
            "text": text,
            "transform": [1, 0, 0, 1, left, top + size],
            "engine": {
                "style_runs": [{
                    "start": 0, "end": len(text), "substring": text,
                    "font_name": font, "font_size": size,
                    "leading": size * 1.2, "auto_leading": False,
                }],
            },
        },
    }


def _groups(paths):
    out = []
    for path in paths:
        parts = path.split(" / ")
        for end in range(1, len(parts) + 1):
            group_path = " / ".join(parts[:end])
            if group_path not in {g["path"] for g in out}:
                out.append({"path": group_path, "name": parts[end - 1],
                            "visible": True, "effective_visible": True})
    return out


def _inspected(layers):
    return {
        "format": "PSD", "filename": "trifold.psd", "file": "trifold.psd",
        "layers": layers, "text_layers": layers, "groups": _groups(
            [layer["path"] for layer in layers]),
        "artboards": [], "smart_objects": [], "warnings": [], "errors": [],
    }


def _fake_psd(tmp_path, monkeypatch, inspected):
    path = tmp_path / "trifold.psd"
    path.write_bytes(b"synthetic trifold")
    monkeypatch.setattr(onboarding, "inspect_file", lambda _path: inspected)
    return path


def _import(tmp_path, monkeypatch, inspected):
    path = _fake_psd(tmp_path, monkeypatch, inspected)
    result = onboarding.import_new_design_file(
        str(path), str(tmp_path / "catalog.sqlite"), brand_name="Casa Prueba",
        category_name="General", inspected_cache=inspected,
    )
    assert result["ok"], result
    assert all(dish["price"] is not None for dish in result["dishes"])
    return {dish["name"]: dish["price"] for dish in result["dishes"]
            if dish["price"] is not None}


def test_trifold_three_columns_decimals_descriptions_and_logo(tmp_path, monkeypatch):
    layers = [
        _layer(1, "Final / Branding / STOCK FAMILY", "STOCK\rFAMILY\r",
               font="Montserrat-ExtraBold", size=54, top=200, left=2850, width=300),
    ]
    items = [
        ("Left Panel / Group 7", "Truffle Soup", "$12.50", 300, 150),
        ("Left Panel / Group 8", "Garden Salad", "9.75$", 500, 150),
        ("Middle Panel / Grupo 3", "Grilled Fish", "$ 18.25", 300, 1250),
        ("Middle Panel / Grupo 4", "Beef Burger", "16.00$", 500, 1250),
        ("Right Panel / Bloque 9", "Water", "14$", 300, 2500),
        ("Right Panel / Bloque 10", "Lemon Tea", "11.50$", 500, 2500),
    ]
    index = 2
    for group, name, price, top, left in items:
        parent = "Final / " + group
        layers.extend([
            _layer(index, parent + " / title", name + "\r", top=top, left=left),
            _layer(index + 1, parent + " / amount", price + "\r",
                   font="Montserrat-Bold", top=top, left=left + 600, width=150),
            _layer(index + 2, parent + " / description",
                   "Fresh ingredients, prepared to order\r",
                   font="Montserrat-Italic", size=14, top=top + 45, left=left),
        ])
        index += 3

    detected = _import(tmp_path, monkeypatch, _inspected(layers))

    assert detected == {
        "Truffle Soup": "12.5", "Garden Salad": "9.75",
        "Grilled Fish": "18.25", "Beef Burger": "16",
        "Water": "14", "Lemon Tea": "11.5",
    }
    assert "FAMILY" not in detected and "STOCK" not in detected


def test_multiline_dish_and_price_layer_keeps_row_matches(tmp_path, monkeypatch):
    layers = [
        _layer(1, "Pag 1 / Menu", "Truffle Soup\rGarden Salad\r",
               font="Montserrat-Bold", top=300, left=150),
        _layer(2, "Pag 1 / Prices", "$12.50\r9.75$\r",
               font="Montserrat-Bold", top=300, left=700, width=150),
    ]

    detected = _import(tmp_path, monkeypatch, _inspected(layers))

    assert detected == {"Truffle Soup": "12.5", "Garden Salad": "9.75"}


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@pytest.mark.skipif(not TRIFOLD_PSD.is_file(), reason="PSD trifold real no disponible")
def test_real_trifold_psd_import_uses_printed_names_and_prices():
    source_hash = _sha256(TRIFOLD_PSD)
    work = Path(tempfile.mkdtemp(prefix="autocarta-trifold-test-"))
    try:
        psd = work / TRIFOLD_PSD.name
        shutil.copy2(TRIFOLD_PSD, psd)
        analysis = onboarding.analyze_design_file(str(psd))
        assert analysis["ok"], analysis
        assert analysis["dishes_count"] == 15
        assert analysis["prices_count"] == 15

        db = work / "catalog.sqlite"
        result = onboarding.import_new_design_file(
            str(psd), str(db), brand_name="Casa Prueba", category_name="General",
        )
        assert result["ok"], result
        assert len(result["dishes"]) == 15
        detected = {dish["name"]: dish["price"] for dish in result["dishes"]
                    if dish["price"] is not None}
        assert detected == {
            "DELICIOUS MEAT": "14", "BEST BURGER": "10",
            "AUTHENTIC GRILL": "13", "BBQ MEAT": "12", "BEST TASTE": "11",
            "BROWNE": "14", "BEST CHEESE CAKE": "10", "CARROT CAKE": "13",
            "CHOCOLATE": "12", "APPLE PE": "11", "WATER": "14", "BEER": "10",
            "COCK TAIL": "13", "TONC": "12", "BEER 0.0": "11",
        }
        assert "FAMILY" not in detected
        assert "DRINKS" not in detected
        conn = sqlite3.connect(db)
        try:
            assert conn.execute("SELECT COUNT(*) FROM product_prices").fetchone()[0] == 15
            assert conn.execute("SELECT COUNT(*) FROM blueprint_slots").fetchone()[0] == 15
        finally:
            conn.close()
    finally:
        shutil.rmtree(work)
    assert _sha256(TRIFOLD_PSD) == source_hash
