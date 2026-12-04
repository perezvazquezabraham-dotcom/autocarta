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
_FACE_ROOT_RE = re.compile(
    r"^(?:portada|contraportada|frente|vuelta|reverso|interior)\b",
    re.IGNORECASE,
)
_LEGACY_RE = re.compile(r"viejo|antiguos", re.IGNORECASE)


def _has_nested_page_siblings(parent_name: str, vis: dict) -> bool:
    """True si ``parent_name`` (nivel 0 visible) envuelve páginas en nivel 1.

    Solo aplica cuando NO existe ningún grupo raíz ``Pag N`` en nivel 0 y
    ``parent_name`` contiene al menos un hijo directo que casa ``Pag N`` o una
    cara de carta (``PORTADA`` / ``CONTRAPORTADA`` / ``Frente`` / ``Vuelta``).
    """
    parent_norm = (parent_name or "").strip().casefold()
    if not parent_norm or _LEGACY_RE.search(parent_norm):
        return False
    # Si ya hay grupos Pag N en nivel 0, las páginas viven en nivel 0 (no anidadas).
    for gpath in vis:
        segs = [s.strip() for s in str(gpath).split(" / ")]
        if len(segs) == 1 and _PAGE_ROOT_RE.match(segs[0]):
            return False
    # El contenedor padre debe ser visible (excluye borradores ocultos como NONNA FINE).
    parent_vis = True
    for gpath, v in vis.items():
        if " / " not in str(gpath) and str(gpath).strip().casefold() == parent_norm:
            parent_vis = bool(v)
            break
    if not parent_vis:
        return False
    for gpath in vis:
        segs = [s.strip() for s in str(gpath).split(" / ")]
        if len(segs) == 2 and segs[0].casefold() == parent_norm:
            child = segs[1]
            if not _LEGACY_RE.search(child) and (
                _PAGE_ROOT_RE.match(child) or _FACE_ROOT_RE.match(child)
            ):
                return True
    return False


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


def is_layer_active_in_page(layer: dict, groups, page_root: str | None = None) -> bool:
    """Verdad unica de visibilidad (ver docstring del modulo).

    ``groups`` acepta la lista ``inspect_result["groups"]`` (o un dict
    ``path -> visible``). ``page_root`` es la frontera de pagina completa
    (``Pag 13`` o ``NONNA / PIZZA``): ese grupo y sus contenedores pueden estar
    ocultos porque son artboards; los subgrupos DENTRO de la pagina siguen
    sujetos a la regla (un ``NONNA / PIZZA / Grupo 1`` oculto desactiva).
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
    parts_norm = [p.strip().casefold() for p in parts]
    root_parts = [p.strip().casefold() for p in (page_root or "").split(" / ") if p.strip()]
    if root_parts and parts_norm[:len(root_parts)] == root_parts:
        # Frontera de pagina: exenta junto con sus contenedores (tolera espacios finales
        # en nombres de grupo de Photoshop como 'Pag 10 ').
        first = len(root_parts)
    elif not root_parts and len(parts) >= 3 and _has_nested_page_siblings(parts[0], vis):
        # Paginas anidadas bajo un contenedor visible (p. ej. NONNA / PIZZA):
        # el grupo de pagina (nivel 1) puede estar oculto estilo artboard, pero
        # cualquier subgrupo interno (nivel 2+, p. ej. NONNA / PIZZA / Grupo 1)
        # y cualquier borrador raiz oculto (NONNA FINE) siguen estrictos.
        if _LEGACY_RE.search(parts[1]):
            return False
        first = 2
    else:
        first = 1
        if root_parts:
            # Con pagina explicita, cualquier OTRO root oculto (p. ej. el
            # borrador `NONNA FINE`) se respeta estrictamente.
            if not bool(vis.get(parts[0], True)):
                return False
        elif not is_page_root(parts[0]) and not bool(vis.get(parts[0], True)):
            return False
        elif not _PAGE_ROOT_RE.match(parts[0].strip()) and not bool(vis.get(parts[0], True)):
            # Si existen contenedores visibles con paginas anidadas (como NONNA),
            # un contenedor hermano oculto (NONNA FINE) NO es pagina activa.
            if any(_has_nested_page_siblings(str(gp), vis)
                   for gp in vis if " / " not in str(gp)):
                return False
    for k in range(first + 1, len(parts)):
        ancestor = " / ".join(parts[:k])
        if not bool(vis.get(ancestor, True)):
            return False
    return True
