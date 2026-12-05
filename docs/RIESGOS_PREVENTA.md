# Riesgos abiertos antes de vender AutoCarta

Pendientes abiertos de la auditoría externa (los riesgos cerrados en `v1.6.7`–`v1.17.1` viven en `CHANGELOG.md` y sus pruebas en `tests/`).

## Color e imprenta

- [ ] **Paridad visual con tolerancia.** El validador permite hasta 50 píxeles o 0.02 % (`check_determinism.py`); ajustar a cero o documentar la excepción.
- [ ] **Residuo visual de Página 6.** 0.205 % de píxeles con diferencia fuerte en trazos y efectos: aceptable para vista previa, **no** certifica imprenta.
