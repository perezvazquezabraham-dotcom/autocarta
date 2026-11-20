"""Capa de datos local del catálogo (SQLite)."""

from .repository import CatalogRepository
from .schema import SCHEMA_SQL, init_db

__all__ = ["CatalogRepository", "SCHEMA_SQL", "init_db"]
