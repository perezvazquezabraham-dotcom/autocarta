"""Fase 2: Blueprint determinista de slots de precio (0% IA).

Emparejamiento geometrico linea por linea contra el catalogo SQLite,
persistencia de blueprints y validacion de seguridad previa a la edicion.
"""

from .tokens import extract_price_tokens, is_pure_price_column, split_lines
from .matcher import build_file_blueprint, load_catalog, normalize_name
from .store import BlueprintStore
from .validator import plan_updates, validate_blueprint_against_document

__all__ = [
    "extract_price_tokens", "is_pure_price_column", "split_lines",
    "build_file_blueprint", "load_catalog", "normalize_name",
    "BlueprintStore", "plan_updates", "validate_blueprint_against_document",
]
