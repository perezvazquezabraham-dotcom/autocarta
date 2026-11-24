"""Logica pura de edicion quirurgica de texto (compartida Python/JSX).

Reglas:
  * Los reemplazos [start, end) -> new se aplican de atras hacia adelante.
  * Cada rango {from, to} de textStyleRange/paragraphStyleRange se ajusta con
    delta = len(new) - (end - start) SIN tocar ningun otro atributo.
  * Un reemplazo debe estar contenido en un unico rango (validado aqui).
"""

from __future__ import annotations


def apply_replacements(text: str, reps: list) -> str:
    """reps: [{start, end, old, new}] en coordenadas del texto ORIGINAL."""
    ordered = sorted(reps, key=lambda r: r["start"], reverse=True)
    prev_start = len(text) + 1
    out = text
    for r in ordered:
        s, e = r["start"], r["end"]
        if not (0 <= s <= e <= len(text)):
            raise ValueError("reemplazo fuera de rango: %r" % r)
        if e > prev_start:
            raise ValueError("reemplazos solapados: %r" % r)
        if out[s:e] != r["old"]:
            raise ValueError("old no coincide en [%d,%d): %r != %r"
                             % (s, e, out[s:e], r["old"]))
        out = out[:s] + r["new"] + out[e:]
        prev_start = s
    return out


def adjust_ranges(ranges: list, reps: list, *, clamp_crossings: bool = False) -> list:
    """Ajusta from/to de cada rango. ranges: [{from, to, ...}].

    Solo se modifican from/to; el resto de claves (textStyle/paragraphStyle)
    se conservan identicas. Los reps se procesan de atras hacia adelante.
    Con ``clamp_crossings=True``, si un reemplazo cruza un limite de rango
    (tipico en capas Photoshop donde un digito o ``\\r`` quedo en otro run),
    absorbe el reemplazo en el rango que contiene ``start`` sin abortar.
    """
    ordered = sorted(reps, key=lambda r: r["start"], reverse=True)
    out = [dict(r) for r in ranges]
    for rep in ordered:
        s, e = rep["start"], rep["end"]
        new_end = s + len(rep["new"])
        delta = len(rep["new"]) - (e - s)
        for r in out:
            f, t = r["from"], r["to"]
            if t <= s:
                continue
            if f >= e:
                r["from"] = f + delta
                r["to"] = t + delta
            elif f <= s and t >= e:
                r["to"] = t + delta
            elif clamp_crossings or rep["new"] == "":
                if f <= s < t < e:
                    r["to"] = new_end
                elif s < f < e <= t:
                    r["from"] = new_end
                    r["to"] = t + delta
                else:
                    r["from"] = new_end
                    r["to"] = new_end
            else:
                raise ValueError(
                    "reemplazo [%d,%d) cruza el limite del rango [%d,%d)"
                    % (s, e, f, t))
    return out


def expected_new_text(text: str, reps: list) -> str:
    return apply_replacements(text, reps)


# ---------------------------------------------------------------------------
# Especificacion de las ediciones del Hito 0.2 (1 archivo real, 2 paginas)
# ---------------------------------------------------------------------------

EDITS_SPEC = [
    {"id": "pag3_nofx", "group": "Pag 3",
     "text": "$197\r\r\r$188\r\r\r$145\r\r$183\r\r\r",
     "changes": [("$197", "$205", 0), ("$145", "$159", 0)]},
    {"id": "pag3_fx", "group": "Pag 3",
     "text": "$187\r\r$218\r\r$187\r\r$187\r",
     "changes": [("$187", "$195", 0), ("$218", "$229", 0)]},
    {"id": "pag1_inline", "group": "Pag 1",
     "text": "+$79 Convierte cualquier platillo en paquete \r",
     "changes": [("+$79", "+$85", 0)]},
    {"id": "pag1_fx", "group": "Pag 1",
     "text": "$99\r\r$245\r$173\r\r$121\r\r\r\r\r\r",
     "changes": [("$99", "$105", 0), ("$245", "$259", 0)]},
]


def build_replacements(text: str, changes: list, tokens: list) -> list:
    """changes: [(old, new, occurrence)] -> reps con start/end exactos."""
    reps = []
    for old, new, occ in changes:
        matches = [t for t in tokens if t["text"] == old]
        if len(matches) <= occ:
            raise ValueError("token %r ocurrencia %d no encontrado" % (old, occ))
        t = matches[occ]
        reps.append({"start": t["start"], "end": t["end"],
                     "old": old, "new": new})
    return reps


def build_job(inspect_result: dict, source_path: str, out_dir: str) -> dict:
    """Construye el job.json consumido por el bridge (y por el JSX)."""
    from autocarta.inspector.tiff_psd_inspector import find_price_tokens

    by_text = {}
    for r in inspect_result.get("text_layers", []):
        t = (r.get("text") or {}).get("text")
        if t:
            by_text.setdefault(t, []).append(r)
    layers = []
    for spec in EDITS_SPEC:
        cands = [r for r in by_text.get(spec["text"], [])
                 if (r.get("path") or "").split(" / ")[0] == spec["group"]]
        if len(cands) != 1:
            raise ValueError("capa no unica para %r: %d candidatas"
                             % (spec["id"], len(cands)))
        r = cands[0]
        eng = (r.get("text") or {}).get("engine") or {}
        tokens = eng.get("price_tokens") or find_price_tokens(spec["text"])
        reps = build_replacements(spec["text"], spec["changes"], tokens)
        layers.append({
            "id": spec["id"],
            "group": spec["group"],
            "name": r["name"],
            "index": r["index"],
            "visible": r["visible"],
            "match_text": spec["text"],
            "new_text": apply_replacements(spec["text"], reps),
            "replacements": reps,
            "bbox": r["bbox"],
            "transform": (r.get("text") or {}).get("transform"),
            "style_runs": eng.get("style_runs"),
            "paragraph_runs": eng.get("paragraph_runs"),
            "font_set": eng.get("font_set"),
            "effects": r.get("effects"),
        })
    return {
        "source": source_path,
        "out_dir": out_dir,
        "width": inspect_result["width"],
        "height": inspect_result["height"],
        "dpi": inspect_result["dpi"],
        "icc_profile_name": inspect_result.get("icc_profile_name"),
        "page_groups": ["Pag 1", "Pag 2", "Pag 3", "Pag 4", "Pag 5"],
        "layers": layers,
    }
