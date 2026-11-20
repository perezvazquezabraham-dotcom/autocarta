"""Interfaz Web Local y API HTTP (stdlib) para AutoCarta — Fase 4."""

from .api import AutoCartaAPI, APIError, create_server, run_server

__all__ = ["AutoCartaAPI", "APIError", "create_server", "run_server"]
