# Riesgos abiertos antes de vender AutoCarta

Pendientes abiertos de la auditoría externa (los 7 ítems ya cerrados en `v1.6.7`–`v1.8.0` viven en `CHANGELOG.md` y sus pruebas en `tests/`).

## Datos y portabilidad

- [ ] **Historial de proyectos portables.** Los IDs dentro de `before_state` / `after_state` no se remapean completos al mover un proyecto (`project_archive.py`).

## Consistencia

- [ ] **Ediciones concurrentes.** Algunas lecturas ocurren antes del `BEGIN IMMEDIATE`; leer dentro de la transacción (`db/repository.py`).
- [ ] **Respuestas antiguas de la UI.** `proofSeq` protege la imagen, pero no todas las tablas y contextos; extender la secuencia a los demás paneles (`webview_app/app.js`).

## Color e imprenta

- [ ] **Paridad visual con tolerancia.** El validador permite hasta 50 píxeles o 0.02 % (`check_determinism.py`); ajustar a cero o documentar la excepción.
- [ ] **Residuo visual de Página 6.** 0.205 % de píxeles con diferencia fuerte en trazos y efectos: aceptable para vista previa, **no** certifica imprenta.
