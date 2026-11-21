"""White-label branding por workspace (logo + paleta) para WebView2 offline.

``load_branding(workspace_dir)`` lee ``<workspace>/branding/branding.json`` y
``<workspace>/branding/logo.png`` y devuelve un perfil listo para la UI. El logo
se entrega como ``data:image/png;base64`` para que WebView2 lo pinte sin abrir
puertos ni servidores HTTP.
"""
from __future__ import annotations

import base64
import json
import os

DEFAULT_BRANDING = {
    "client_name": "Grupo Café Plaza",
    "app_name": "AutoCarta",
    "tagline": "Estudio de Cartas · Desde 1975",
    "colors": {"primary": "#43695b", "accent": "#beaa71", "canvas": "#ffffff"},
    "logo_data_uri": "",
}

# Logo incluido en el paquete (portable) y fallback de desarrollo.
_BUNDLED_LOGO = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "assets", "branding", "logo.png")
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_DEV_LOGO = os.path.join(_REPO_ROOT, "Frontend", "logo GRUPO PLAZA..png")


def _png_data_uri(path: str) -> str:
    with open(path, "rb") as fh:
        return "data:image/png;base64," + base64.b64encode(fh.read()).decode("ascii")


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if key == "colors" and isinstance(value, dict):
            out["colors"] = {**base.get("colors", {}), **value}
        elif value is not None:
            out[key] = value
    return out


def load_branding(workspace_dir) -> dict:
    """Perfil de marca del workspace o el default Grupo Café Plaza."""
    profile = dict(DEFAULT_BRANDING)
    profile["colors"] = dict(DEFAULT_BRANDING["colors"])
    branding_dir = os.path.join(os.path.abspath(str(workspace_dir)), "branding")
    cfg_path = os.path.join(branding_dir, "branding.json")
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                profile = _merge(profile, loaded)
        except (OSError, ValueError):
            pass

    if profile.get("logo_data_uri"):
        return profile

    logo = os.path.join(branding_dir, "logo.png")
    if not os.path.isfile(logo) and os.path.isfile(_BUNDLED_LOGO):
        logo = _BUNDLED_LOGO
    if not os.path.isfile(logo) and os.path.isfile(_DEV_LOGO):
        logo = _DEV_LOGO
    if os.path.isfile(logo):
        try:
            profile["logo_data_uri"] = _png_data_uri(logo)
        except OSError:
            profile["logo_data_uri"] = ""
    return profile
