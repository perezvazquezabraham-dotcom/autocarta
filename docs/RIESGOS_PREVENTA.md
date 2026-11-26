# Riesgos antes de vender AutoCarta

Lista de la auditoría externa (Sección 8). Ninguno bloquea la vista previa, pero **sí deben
resolverse antes de vender o distribuir**. Revisar uno por uno y marcar al cerrarlo.

## Licencias y venta

- [x] **Licencias v1 falsificables.** Cerrado en `v1.8.0` (`licensing.py`: `_ALLOW_V1 = False`, solo se aceptan claves `AC2-...` firmadas con Ed25519).

## Seguridad y datos del cliente

- [x] **Inyección de fórmulas en Excel.** Cerrado en `v1.8.0` (`onboarding.py`: `escape_excel_cell_text` escapa `=`, `+`, `-`, `@`, `\t`, `\r` como texto literal; precios siguen siendo numéricos).
- [x] **Rollback de lotes antiguos.** Cerrado en `v1.8.0` (`db/repository.py`: `RollbackConflictError` valida `after_state` dentro de `BEGIN IMMEDIATE` antes de revertir).
- [ ] **Historial de proyectos portables.** Los IDs dentro de `before_state` / `after_state`
      no se remapean completos al mover un proyecto.
- [x] **Dos instancias sobre la misma base.** Cerrado en `v1.8.0` (`safety.py` + `desktop_main.py`: bloqueo OS exclusivo `data/.autocarta.lock` por workspace con liberación automática).

## Consistencia

- [ ] **Ediciones concurrentes.** Algunas lecturas ocurren antes del `BEGIN IMMEDIATE`; el dato
      leído puede quedar viejo. Leer dentro de la transacción.
- [ ] **Respuestas antiguas de la UI.** `proofSeq` protege la imagen, pero no todas las tablas y
      contextos. Extender la misma secuencia a los demás paneles.

## Color e imprenta

- [x] **Onboarding RGB.** Cerrado en `v1.6.7`–`v1.6.8` (`onboarding.py` conserva RGB nativo con perfil embebido y `standalone_exporter.py` convierte `RGB → CMYK` vía LittleCMS2 + BPC).
- [ ] **Paridad visual con tolerancia.** El validador permite hasta 50 píxeles o 0.02 %, lo que
      contradice el invariante de cero. Ajustar a cero o documentar la excepción.
- [ ] **Residuo visual de Página 6.** 0.205 % de píxeles con diferencia fuerte en trazos y
      efectos. Aceptable para vista previa; **no** certifica imprenta.

## Empaquetado y entrega

- [x] **Builder PyInstaller prohibido.** Cerrado en `v1.7.0` (`build_portable.py` desactivado/excluido y bloqueado por `check_determinism.py`).
- [x] **Empaquetado.** Cerrado en `v1.7.0` (`build_portable_psf.py` lee `VERSION`, publica `AutoCarta_v<VERSION>_<fecha>.zip` determinista y atómico sin borrar la salida anterior).
