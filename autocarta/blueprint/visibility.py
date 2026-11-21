"""Regla unica de dominio de visibilidad (AGENTS.md, regla 1).

Una capa esta ACTIVA en su pagina si y solo si:

  * ``layer.visible == True``
  * todo subgrupo ancestro DENTRO del grupo de pagina tiene ``visible == True``.

El grupo raiz de pagina (nivel 0, p. ej. ``Pag 16`` o un raiz no-legacy que
``identify_pages`` considera pagina) puede estar oculto: las paginas viven
apiladas y ocultas en el PSD/TIFF maestro y eso NO la desactiva.

Si ``is_layer_active_in_page`` devuelve ``False`` la capa/slot se ignora por
completo: no se edita, no se oculta/activa y no se renderiza.
"""

from __future__ import annotations

import re

_PAGE_ROOT_RE = re.compile(r"^pag\s*\d+", re.IGNORECASE)
_LEGACY_RE = re.compile(r"viejo|antiguos", re.IGNORECASE)


def is_page_root(name: str) -> bool:
    """Raiz de pagina vigente: ``Pag N`` o cualquier raiz no legacy."""
    nm = (name or "").strip()
    if not nm:
        return False
    return bool(_PAGE_ROOT_RE.match(nm)) or not _LEGACY_RE.search(nm)


def _group_visibility(groups) -> dict:
    if isinstance(groups, dict):
        return {str(k): v for k, v in groups.items()}
    out = {}
    for g in groups or []:
        if isinstance(g, dict):
            path = g.get("path")
            if path:
                out[path] = g.get("visible", True)
    return out


def is_layer_active_in_page(layer: dict, groups) -> bool:
    """Verdad unica de visibilidad (ver docstring del modulo).

    ``groups`` acepta la lista ``inspect_result["groups"]`` (o un dict
    ``path -> visible``). Sin ``groups`` solo se exige ``layer.visible``.
    """
    if not isinstance(layer, dict):
        return False
    if not bool(layer.get("visible", True)):
        return False
    path = layer.get("path") or ""
    parts = path.split(" / ")
    if len(parts) == 1:
        return True
    vis = _group_visibility(groups)
    if not is_page_root(parts[0]) and not bool(vis.get(parts[0], True)):
        return False
    for k in range(2, len(parts)):
        ancestor = " / ".join(parts[:k])
        if not bool(vis.get(ancestor, True)):
            return False
    return True
