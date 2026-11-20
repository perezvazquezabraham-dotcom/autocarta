"""Configuracion portable: ``config.json`` SIEMPRE dentro de ``workspace_dir``.

Guarda la ruta de Photoshop detectada/elegida, el perfil ICC por defecto
(``Coated FOGRA39``), la regla de redondeo (``psychological_mvc``) y la
carpeta de exportaciones (forzada a vivir dentro de la carpeta portable).
"""
from __future__ import annotations

import json
import os

from .. import safety
from ..pricing import RULES

__all__ = ["DEFAULT_ICC", "DEFAULT_RULE", "CONFIG_FILENAME",
           "default_settings", "load_settings", "save_settings"]

DEFAULT_ICC = "Coated FOGRA39"
DEFAULT_RULE = "psychological_mvc"
CONFIG_FILENAME = "config.json"


def default_settings(workspace_dir) -> dict:
    ws = os.path.abspath(str(workspace_dir))
    installs = safety.detect_photoshop_installations()
    best = next((i for i in installs if i["exists"]), None)
    return {
        "photoshop_exe": best["exe_path"] if best else "",
        "photoshop_name": best["name"] if best else "",
        "icc_profile": DEFAULT_ICC,
        "rounding_rule": DEFAULT_RULE,
        "exports_dir": os.path.join(ws, "exports"),
        "brand": "MVC",
        "variant": "Puebla",
    }


def load_settings(workspace_dir) -> dict:
    """Carga ``config.json`` fusionado sobre los defaults (tolerante a errores)."""
    ws = os.path.abspath(str(workspace_dir))
    cfg = default_settings(ws)
    defaults = dict(cfg)
    path = os.path.join(ws, CONFIG_FILENAME)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                saved = json.load(fh)
            if isinstance(saved, dict):
                cfg.update({k: v for k, v in saved.items() if v is not None})
        except (OSError, ValueError):
            pass
    for key, val in defaults.items():
        if not isinstance(cfg.get(key), str):
            cfg[key] = val
    if cfg.get("rounding_rule") not in RULES:
        cfg["rounding_rule"] = DEFAULT_RULE
    exports = os.path.abspath(str(cfg.get("exports_dir") or ""))
    if not exports or not safety.is_within(exports, ws):
        cfg["exports_dir"] = os.path.join(ws, "exports")
    return cfg


def save_settings(workspace_dir, settings: dict) -> str:
    """Guarda ``config.json`` con guarda dura de escritura portable."""
    ws = os.path.abspath(str(workspace_dir))
    path = os.path.join(ws, CONFIG_FILENAME)
    safety.assert_safe_write_path(path, [ws])
    data = dict(settings or {})
    exports = os.path.abspath(str(data.get("exports_dir") or ""))
    if not exports or not safety.is_within(exports, ws):
        data["exports_dir"] = os.path.join(ws, "exports")
    os.makedirs(ws, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, default=str)
    return path