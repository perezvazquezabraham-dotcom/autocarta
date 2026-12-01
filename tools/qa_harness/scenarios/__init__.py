"""Escuadrones de la Fábrica de QA Visual (Fase 2).

El registro importa cada módulo **solo cuando se pide**, así ``--squads a,d``
no necesita que existan (ni que importen bien) los escuadrones b/c/e.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass, field


# Ruta de módulo (no objeto) = importación diferida.
SQUAD_MODULES: dict[str, str] = {
    "a": "tools.qa_harness.scenarios.squad_a_editor",
    "b": "tools.qa_harness.scenarios.squad_b_export",
    "c": "tools.qa_harness.scenarios.squad_c_ui_edge",
    "d": "tools.qa_harness.scenarios.squad_d_lifecycle",
    "e": "tools.qa_harness.scenarios.squad_e_stress",
}

# Nombres de respaldo si el módulo aún no define SQUAD_NAME.
SQUAD_NAMES: dict[str, str] = {
    "a": "Editor y hoja de precios",
    "b": "Exportación 300 DPI",
    "c": "UI en Edge y bordes",
    "d": "Ciclo de vida del proyecto",
    "e": "Estrés y concurrencia",
}


@dataclass
class OracleResult:
    """Resultado uniforme de un worker (mismo contrato que los oráculos Fase 1)."""

    name: str
    ok: bool = True
    summary: str = ""
    failures: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    # Metadatos que añade el orquestador; los escuadrones pueden ignorarlos.
    squad: str = ""
    duration_s: float = 0.0
    artifacts: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "ok": self.ok,
            "summary": self.summary,
            "failures": list(self.failures),
            "metrics": dict(self.metrics),
            "squad": self.squad,
            "duration_s": self.duration_s,
            "artifacts": list(self.artifacts),
        }


def load_squad(key: str):
    """Importa y devuelve el módulo del escuadrón ``key`` (“a”..“e”)."""
    k = str(key).strip().lower()
    if k not in SQUAD_MODULES:
        raise KeyError(
            f"Escuadrón desconocido: {key!r}. Válidos: {', '.join(SQUAD_MODULES)}"
        )
    return importlib.import_module(SQUAD_MODULES[k])
