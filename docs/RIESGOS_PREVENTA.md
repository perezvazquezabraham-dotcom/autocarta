# Riesgos antes de vender AutoCarta

Lista de la auditoría externa (Sección 8). Ninguno bloquea la vista previa, pero **sí deben
resolverse antes de vender o distribuir**. Revisar uno por uno y marcar al cerrarlo.

## Licencias y venta

- [ ] **Licencias v1 falsificables.** Una clave `PERM` fabricada con el secreto incrustado se
      acepta. Migrar a firma asimétrica (clave privada solo del lado del dueño).

## Seguridad y datos del cliente

- [ ] **Inyección de fórmulas en Excel.** Nombres que empiezan por `=`, `+`, `-` o `@` pueden
      escribirse como fórmulas. Escapar como texto al exportar.
- [ ] **Rollback de lotes antiguos.** Puede borrar cambios posteriores si no verifica el estado
      actual antes de restaurar.
- [ ] **Historial de proyectos portables.** Los IDs dentro de `before_state` / `after_state`
      no se remapean completos al mover un proyecto.
- [ ] **Dos instancias sobre la misma base.** «Descartar cambios» puede restaurar un checkpoint
      completo y borrar el trabajo de otra ventana. Bloquear segunda instancia o aislar la BD.

## Consistencia

- [ ] **Ediciones concurrentes.** Algunas lecturas ocurren antes del `BEGIN IMMEDIATE`; el dato
      leído puede quedar viejo. Leer dentro de la transacción.
- [ ] **Respuestas antiguas de la UI.** `proofSeq` protege la imagen, pero no todas las tablas y
      contextos. Extender la misma secuencia a los demás paneles.

## Color e imprenta

- [ ] **Onboarding RGB.** Una ruta convierte RGB→CMYK con Pillow en vez de usar el perfil
      embebido. Usar siempre el perfil del archivo.
- [ ] **Paridad visual con tolerancia.** El validador permite hasta 50 píxeles o 0.02 %, lo que
      contradice el invariante de cero. Ajustar a cero o documentar la excepción.
- [ ] **Residuo visual de Página 6.** 0.205 % de píxeles con diferencia fuerte en trazos y
      efectos. Aceptable para vista previa; **no** certifica imprenta.

## Empaquetado y entrega

- [ ] **Builder PyInstaller prohibido.** El script antiguo sigue presente y el builder portable
      no lo excluye. Eliminarlo del paquete entregado.
- [ ] **Empaquetado.** El builder no lee `VERSION`, no genera el ZIP versionado y borra el
      paquete anterior antes de construir. Corregirlo antes de cada entrega.
