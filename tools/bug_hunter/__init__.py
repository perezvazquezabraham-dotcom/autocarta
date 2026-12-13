"""Cacería de Bugs Reproducibles (solo laboratorio, fuera del paquete autocarta/).

Herramienta dev-only: corre perfiles adversariales contra la app, guarda los
hallazgos como bugs numerados (BH-001, BH-002...) y puede verificarlos de
nuevo o promoverlos a tests de regresión. No entra al portable ni agrega
dependencias: solo stdlib.
"""

__all__: list[str] = []
