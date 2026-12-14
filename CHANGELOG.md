# Changelog — AutoCarta

Formato: `## <versión> — <fecha> · <resumen en una línea>`
El número de versión debe coincidir con el archivo `VERSION` y con el nombre del `.zip` entregado.

Este changelog **empieza hoy**. Los builds anteriores a esta fecha no tienen versión y no deben
usarse como referencia: `Autocarta.zip`, `AutoCarta_Limpio_Desde0.zip` y
`AutoCarta_Canario_DISENO2.zip` son todos anteriores al versionado.

---

## 1.25.2 — 2026-12-13 · Empaquetado portable ligero (ZIP Deflate-9 sin FFmpeg/AVIF/Haar ni ICC duplicados) y gate check_determinism verde

## 1.25.1 — 2026-12-13 · PDFs Photoshop con FOGRA39 embebido, persistencia de títulos al re-exportar, porciones textuales/sin paréntesis, velocidad ×3–10 en Excel/Hoja/pre-render y preprensa ICC+rotación 90°

## 1.25.0 — 2026-12-13 · Blindaje integral tras auditoría externa: TIFF nativo fail-closed, paridad CMYK 4 canales, cartas planas/porciones/correcciones por ID, rollback con respaldos protegidos y subcarpeta fecha/hora corta, cruce Excel con columnas/porciones/ambiguas/outliers, imprenta ICC+DPI efectivo, higiene Photoshop y QA honesto

## 1.24.2 — 2026-12-12 · Entregas atómicas sin colisión y estado persistente (Ola 2 auditoría: destinos únicos multi-plantilla, publicación reversible, cola de arte en SQLite y snapshots completos con `config.json`)

- **Publicación y entregas (`exporter/publish_plan.py`, `webview_bridge.py`):**
  - **A0 (unicidad de destinos):** lotes multi-plantilla con nombre personalizado conservan identificador estable por plantilla (`<base>_<slug>_...`) y validan unicidad canónica insensible a mayúsculas antes de tocar la carpeta destino.
  - **A1 (publicación reversible y contrato previo):** `missing_formats`, tamaños >0 y fallo de XLSX solicitado se validan en staging antes de mover; cada destino reemplazado se respalda y revierte íntegro si falla cualquier movimiento; nunca se borran `*_export_report.json` ajenos; `Entrega_Resumen.txt/.csv` solo se genera en entregas sanas y sin rutas duplicadas.
- **Consistencia de catálogo, cola de arte y versiones (`db/art_ops.py`, `db/schema.py`, `excel_sync.py`, `webview_bridge.py`, `webview_app/app.js`):**
  - **A2 (cola duradera en SQLite):** las correcciones de texto y bajas aprobadas se guardan en `pending_art_ops` dentro de la misma transacción que los precios/catálogo, sobreviven reinicios y al exportar solo una plantilla en Photoshop se marcan aplicadas únicamente las `op_id` de esa plantilla (sin borrar las pendientes de otras).
  - **A3 (snapshots y descarte completos):** guardar/restaurar versiones y descartar sesión ahora respaldan y reemplazan también el estado de proyecto en `config.json` (`global_text_edits`, `linked_complements`) preservando intactas las preferencias de máquina y UI.

## 1.24.1 — 2026-12-12 · Blindaje de sincronización Excel (Ola 1 auditoría: etiquetas paquete sin pisar base, altas con sección y 2 precios, protección ante fórmulas sin calcular y reimportación idempotente con vuelta al precio base)

- **Sincronización Excel (`excel_sync.py`, `webview_app/app.js`):**
  - **C1 (etiquetas explícitas):** una columna `PRECIO C/PQ`/`C/PQ`/`PAQUETE` ya nunca sobrescribe el precio base (`default`); si la etiqueta `paquete` no existe aún en el catálogo se propone aparte (`Nuevo → $X`) y se crea por upsert sin tocar `default`.
  - **C2 (altas completas):** las altas desde Excel conservan `section` y todas las etiquetas de precio (`excel_prices`) desde la UI hasta `product_prices`, dejando el re-diff inmediato en cero cambios.
  - **C3 (fórmulas sin calcular):** sonda `data_only=False` reporta `formula_warnings` trazables (hoja/fila/celda/platillo), bloquea bajas falsas en canales incompletos y deshabilita «Quitar todos» en la UI con aviso claro.
  - **C4 (idempotencia y reversión):** la comparación usa el mismo precio efectivo que los exportadores (`final_price` o `current_price`), conserva `current_price` original, salta no-ops en `price_history` y permite volver al precio base desde Excel.

## 1.24.0 — 2026-12-12 · PDF Revisión vs Listo para imprenta (300 DPI página por página), Hoja de entrega TXT/CSV y 4 cartas sintéticas (A/B/C/D) en bug_hunter

## 1.23.5 — 2026-12-12 · Orden visual único por columnas, secciones en español, letra fija sin encoger (`shrink_to_fit=False`), fixes Marea (export 4 formatos + sync Vista Previa), fix Excel `$$`/ortografía `rr` y laboratorios dev (`empirical_eval` y `bug_hunter`)

- **Regla del dueño (`standalone_exporter.py`, `preview_engine.py`):** el ajuste automático por falta de ancho (`fit_ratio`) queda apagado por defecto (`shrink_to_fit=False` en `ExportOptions`, `render_layer`, `_price_layer_geometry` y `render_page_preview`); un precio que crece de 2 a 3 dígitos se dibuja a su tamaño original y la caja de dibujo se expande según la alineación, con dirty-rects y máscara de paridad ampliados. Antes, `$63→$126` se encogía para caber en la caja vieja mientras `$47→$94` quedaba al 100 % (Pag 13 de Hospitales).

## 1.23.4 — 2026-12-08 · Blindaje pre-empaquetado (diminutivos estrictos, mínimo en columna Platillo, aviso de bloqueo SQLite en Excel y singular en exportación)

- **Corrector ortográfico (`spellcheck.py`):** restringida la regla de diminutivos con recorte de vocal a `-ito/-ita/-itos/-itas` (sin `-cito/-cita` ni raíces terminadas en `c`/`g`), conservando `cebollitas`/`jarochita`/`tortillitas` limpios mientras vuelve a atrapar typos reales como `Tortcita`, `Tortcitas` y `Amargitas`.
- **Hoja y Exportar (`webview_app/app.js`):** `syncSheetColgroup` respeta el ancho mínimo base de la tabla aunque haya un ancho guardado estrecho, `startColumnResize` fija mínimo de `120px` en `A · Platillo` y el resumen de exportación usa singular correcto (`1 archivo` vs `N archivos`).
- **Sincronización Excel (`excel_sync.py`):** distingue `sqlite3.OperationalError` por archivo bloqueado/ocupado con mensaje accionable («Otra ventana de AutoCarta está usando este archivo; ciérrala e inténtalo de nuevo.»).

## 1.23.3 — 2026-12-08 · Modal Exportar sin solape a media pantalla, aviso preventivo en Modo Demo, intercambio automático en Unificar y mensajes sin jerga técnica

- **UI Exportar, Modo Demo y Unificar variantes (`webview_app/styles.css`, `webview_app/app.js`, `webview_app/index.html`):**
  - Corregido el solape en `#exportModal` a `≤900px` (680×720 y 760×800): pasó de grid comprimido a columna flex desplazable para que la vista previa quede debajo y las tarjetas **JPG / PDF / TIF editable** sean siempre visibles y clicables.
  - Aviso preventivo inline en la tarjeta **TIF editable** cuando Modo Demo está activo (`expTifDemoNotice`), manteniendo el bloqueo existente al exportar.
  - Intercambio automático de variantes en `unifyVariantsModal` cuando el usuario selecciona la misma carta en Origen y Destino (evita el toast rojo intermedio).
  - Limpieza de jerga técnica y plurales en frontend (`pywebview`, nombres de métodos internos, `err.message` crudo, `Lote #N`, aviso de fallos parciales en edición masiva, `(s)` en plurales y etiqueta *Cómo se generan las imágenes*).
- **Mensajes humanos en backend (`webview_bridge.py`, `excel_sync.py`, `licensing.py`):**
  - Endurecido `_friendly_error` para traducir carpetas inválidas (`out_dir`), datos faltantes de carta, fórmulas/números inválidos, fuentes faltantes, SQLite, ZIP, `[Errno]`, `Traceback` y excepciones crudas en inglés (dejando los detalles técnicos solo en log).
  - Cerradas fugas directas de `str(exc)` en exportación, edición masiva, pegado, análisis de archivos, selectores de archivos y sincronización de Excel (`excel_sync.py`).
  - Fechas de licencia en español legible (`31 de enero de 2027`) y mensaje más amable cuando la activación guardada no coincide.
- **Pruebas y reglas (`tests/test_v1233_ui_export_unify_and_copy.py`, `tests/test_v1233_friendly_errors.py`, `AGENTS.md`):** 39 pruebas nuevas de regresión y actualización de política de modelos (`opencode/muse-ember-1.1-free` + `opencode-go/step-5`).

## 1.23.2 — 2026-12-08 · Limpieza de falsos positivos reales del Revisor de carta, diminutivos en español, corpus Excel→Revisor y singular en Globales

- **Corrector y Revisor de carta (`spellcheck.py`, `card_audit.py`):**
  - Arreglado de raíz el generador de diminutivos en `_accepted_forms` (recorta vocal final `a/o/e` antes de `-ito/-ita/-itos/-itas` para aceptar `cebollitas`, `jarochita`, `tortillitas`, `tostaditas`, etc.) y agregadas 12 palabras reales de cartas mexicanas (`refrito`, `asadero`, `morada`, `picada`, `picosita`, `chícharo`, `codillo`, `macha`, `vegetal`, `cambray`, `deshebrado`, `deshebrada`), eliminando los 11 falsos positivos detectados en cartas reales (`chícharo → chicharrón`, `macha → matcha`, `refritos → fritos`, `morada → mora`, `codillo → caldillo`, `vegetales → vegetables`, etc.).
  - `double_space` en `card_audit.py` ignora espacios invisibles al final de línea, sangría inicial y líneas solo con espacios (solo marca dobles espacios reales *dentro* de la prosa).
  - `_TRAILING_STOPWORDS` incluye posesivos (`mi`, `mis`, `tu`, `tus`, `nuestro/a/s`) para evitar falsos `missing_period` en cortes de línea de nombres propios (`"el mole de Mi \rViejo Pueblito"`).
- **UI Globales (`webview_app/app.js`):** botón de textos repetidos usa singular correcto (`Aplicar en 1 página` vs `Aplicar en N páginas`).
- **Pruebas (`tests/test_excel_to_audit_corpus.py`, `tests/test_v1231_revisor_and_halfscreen.py`):** nuevo corpus de integración Excel sucio + multisucursal + fórmulas con/sin caché → `card_audit` (8 casos) y regresiones de falsos positivos reales.

## 1.23.1 — 2026-12-08 · Correcciones del Revisor de carta (pestañas visibles, escape HTML simple, menos falsos positivos) y soporte real a media pantalla en laptops

- **Revisor de carta (`webview_app/styles.css`, `webview_app/app.js`, `spellcheck.py`):**
  - Pestañas del Revisor (`.audit-tabs` / `.audit-tab`) y encabezados/pies de modales (`.modal-head`, `.modal-tabs`, `.modal-foot`) blindados con `flex-shrink: 0` y `.modal-body` con `min-height: 0`: ya no se aplastan ni desaparecen cuando hay muchos hallazgos (incluso en 1200×800 y 1920×1080).
  - Corregido el doble escape de HTML en los avisos del Revisor (`renderAuditText` escapaba dos veces `message`, mostrando `&#39;` y `&gt;` literales al usuario).
  - Ampliado el vocabulario de prosa y hospitalidad en `spellcheck.py` (`cortesía`, `consumo`, `mesa`, `descafeinado`, `refill`, `incluye`, `acompañado`, `servido`, etc.) para eliminar falsos positivos peligrosos como `cortesía → cortes` y `consumo → consomé`.
- **Trabajo a media pantalla en laptops (`webview_app/__init__.py`, `webview_app/app.js`, `webview_app/styles.css`):**
  - Reducido `min_size` de ventana de `(1120, 700)` a `(680, 560)` para permitir acoplar AutoCarta a media pantalla (`Win + ←/→`) junto a Excel o un PDF en laptops 1366×768 y 1080p (con escala 100 %–150 %).
  - `syncSheetColgroup` fija `minWidth` real en `.sheet-table` (garantizando mínimo 220px para `A · Platillo`): la columna de nombres de platillo ya no se aplasta ni desaparece a 760px con el panel de vista previa abierto ni con múltiples sucursales.
  - Pie de Hoja (`.sheet-footer`) y barra superior (`.topbar`) adaptados a 680–1140px: oculta avisos secundarios para que los filtros y el zoom (`- 100% +`) nunca se recorten ni se truncuen.
- **Importador de Excel tolerante a formatos reales (`excel/importer.py`, `tests/test_excel_dirty_corpus.py`):**
  - `_as_price` ahora acepta formato europeo con o sin miles (`$1.250,00`, `$250,00`, `$99,50`) y monedas `MXN`/`USD`/`MN`/`M.N.` antes o después, incluso combinadas con `$` (`MXN $120`, `USD $18.50`), manteniendo el rechazo de gramajes, rangos, porcentajes y versiones (`1.23.1`).
  - Corpus nuevo de pruebas de Excels sucios (44 casos: formatos de precio, fórmulas sin valor, encabezados repetidos, totales y multi-hoja).

## 1.23.0 — 2026-12-07 · Licencia comercial v3 (Nivel A): claves Ed25519 ligadas por equipo (`AC3`), anti-bypass en código compilado, Modo Demo sandbox con marca de agua y blindaje de auditoría adversarial

- **Licenciamiento comercial v3 y código por equipo (`licensing.py`, `_build_flags.py`, `ed25519_verify.py`, `scripts/keygen_private.py`, `tests/test_v1230_licensing_v3.py`):**
  - Nuevo identificador de equipo de 8 dígitos hex (`get_machine_code()` / `XXXX-XXXX`) derivado en solo lectura de `HKLM\SOFTWARE\Microsoft\Cryptography\MachineGuid` + serial del volumen `C:\` (sin escribir al Registro).
  - Nuevo formato de claves firmadas Ed25519 **`AC3-<TIER>-<YYYYMMDD>-<MACH8>-<ID4>-<SIG103>`** ligadas a un equipo específico (con estado `wrong_machine` si se intenta usar en otra PC, soporte explícito de `ANY00000` solo cuando se pide y compatibilidad total con claves `AC2`).
  - **Anti-bypass compilado:** doble candado en compilación comercial (`_build_flags.REQUIRE_LICENSE = True` + `_BAKED_REQUIRE_LICENSE = True` parcheado en `licensing.py` antes de compilar a bytecode), con detección *fail-closed* si se borra `_build_flags.pyc` o se intenta sombrear con un `.py` suelto; ni `AUTOCARTA_REQUIRE_LICENSE=0` ni borrar `.license_required` desactivan la licencia en builds comerciales.
  - **Criptografía y reloj sombra endurecidos:** validación Base32 canónica en firmas `AC2`/`AC3`, rechazo de puntos de orden pequeño (`8·P == identidad`) y denominadores degenerados en `ed25519_verify.py`, reloj sombra monotónico duplicado en `data/.ac_clock.dat` + `%LOCALAPPDATA%\AutoCarta\.ac_clock.dat` con escrituras independientes tolerantes a fallos y persistente tras desactivar licencia.
  - `keygen_private.py` migrado a firmador Ed25519 RFC 8032 en Python puro (verificado byte a byte contra `cryptography`), con `--generate-keypair`, `--machine`, rechazo estricto de `machine_code` vacío y advertencia en bancos `ANY00000`.
- **Frontera Sandbox Demo, marca de agua y defensa en profundidad (`webview_bridge.py`, `exporter/standalone_exporter.py`, `cli_export.py`, `tests/test_v1230_license_gate_and_packaging.py`):**
  - **Modo Demo coherente (sandbox):** el prospecto puede importar su carta, editar precios, revisar y previsualizar libremente; al exportar JPG/PDF en Modo Demo el servidor aplica marca diagonal `"DEMO · AUTOCARTA"` (CMYK y RGB, separada en `_RENDERED_PAGE_CACHE`), bloquea TIFF editable y omite `Resumen_Cambios.xlsx` y compilación inline con Photoshop.
  - **13 endpoints estrictos con `@_require_license`** sin excepción Demo para toda salida de datos y acciones destructivas (`export_project_file`, `import_project_file`, `export_excel_from_catalog`, `backup_workspace_zip`, `save/restore/delete_named_snapshot`, `delete_brand/template/product/price_option/category`, `cleanup_caches`).
  - **Defensa en el motor y CLI:** `_write_page` aplica marca Demo también en TIFF plano; `standalone_exporter.export_from_manifest` fuerza `demo_watermark=True` si el workspace requiere licencia inactiva; `cli_export.py` bloquea `export-fast`, `export-photoshop` y `compile` con código de salida `2` y `license_required: true`.
- **Modal de licencia en interfaz (`webview_app/index.html`, `webview_app/app.js`, `tests/test_v1230_licensing_ui.py`):**
  - Bloque **Código de este equipo** con botón **Copiar**, placeholder `AC3-...`, insignia **Modo Demo** y botón **Probar en modo Demo**; bloqueo de editable TIF en Demo con aviso.
  - Endurecimiento de cierre de modal (`canCloseModal` respeta `state.demoMode` en ESC/clic fuera, `closeModal` impide cierre programático si está bloqueado, `escapeHtml` escapa `'`, `days_left` forzado numérico y `applyLicenseState` no falla en abierto).
- **Empaquetado comercial limpio y Cython opcional (`scripts/build_portable_psf.py`, `scripts/update_local_app.py`):**
  - `copy_app` excluye `scripts/` y `keygen_private.py`, parchea `_BAKED_REQUIRE_LICENSE` + `_build_flags.py` y ejecuta `_verify_packaged_app()` (falla si quedan `.py`, `scripts/` o secretos `*.b64`/`*keygen*`); `AutoCarta.cmd` limpia `AUTOCARTA_REQUIRE_LICENSE`; `SMOKE_PY` importa `licensing`, `webview_bridge` y `standalone_exporter`.
  - Bandera opcional `--compile-pyd` en `build_portable_psf.py` con verificación de versión ABI contra `runtime\python.exe` y mensaje claro cuando falta Cython/Build Tools. `update_local_app.py` mantiene `REQUIRE_LICENSE = False` en la copia local y filtra archivos raíz en `app/` para no arrastrar `sitecustomize.py` ni `.license_required`.

## 1.22.0 — 2026-12-07 · Paquete 4 de auditoría externa: turbo de compositor 65 MP (máscaras/ZIP lineal/caché compartida), arranque paralelo real, watchdog ctypes sin tasklist, doctor rápido y tope RAM 512 MB

- **Compositor nativo 65 MP (`exporter/native_compositor.py`, `onboarding.py`, `tests/test_v1220_compositor_speed.py`):**
  - Las máscaras vectoriales y raster de grupo en vista previa ahora se construyen directo a tamaño `(th, tw)` sin reservar buffers de 65 MP (~37x menos RAM y CPU).
  - Descompresión ZIP lineal $O(N)$ en modo bandas 300 DPI (`_ZipStreamPool` con anillo de 96 filas y reseteo seguro, paridad bit a bit verificada en `comp=2` y `comp=3`).
  - Caché temporal acotada (`_PreviewLayerCache`, máx. 64 entradas / 256 MB) para capas de fondo compartidas entre páginas en `render_pages_preview_parallel`, limpiada siempre al terminar.
  - Tope de hilos concurrentes en recompilación 300 DPI (`_fullres_export_workers`: 1 hilo en ≥25 MP, máx. 2 en ≥15 MP) para acotar el pico de RAM.
- **Arranque, watchdog Win32 y diagnóstico (`webview_app/__init__.py`, `desktop_main.py`, `engines/ps_dialogs.py`, `engines/illustrator_bridge.py`, `doctor.py`, `tests/test_v1220_startup_watchdog_doctor.py`, `tests/test_illustrator_bridge.py`):**
  - Paralelismo real en arranque: WebView2 se precalienta mientras se importa e inicializa `AutoCartaBridge` y `branding`.
  - `register_autocarta_association` lee HKCU antes de escribir (0 escrituras al Registro si las claves ya coinciden).
  - `ps_pids()` e `illustrator_pids()` usan `CreateToolhelp32Snapshot` vía Win32 `ctypes` (0 subprocesos `tasklist.exe` = cero ruido a antivirus); `find_illustrator_exe()` filtra solo unidades locales fijas sin `glob` recursivo `**`.
  - `doctor.py` cambia a `PRAGMA quick_check` e incorpora caché TTL de 30 s invalidada automáticamente al cambiar BD, `config.json` o `compiled/`.
- **Memoria acotada y validador rápido (`exporter/standalone_exporter.py`, `exporter/post_validator.py`, `preview_engine.py`, `exporter/template_compiler.py`, `tests/test_v1220_ram_and_validator.py`):**
  - `_RENDERED_PAGE_CACHE` ahora es un `OrderedDict` LRU con presupuesto real de 512 MB (evitando retener varios GB en sesiones largas); cachés de fuentes por hilo (`threading.local()`, máx. 256) y cachés de glifos acotados y seguros bajo concurrencia (con clave descriptiva `_font_cache_key` compartida entre hilos también en `preview_engine.py`).
  - `validate_tiff_cmyk` valida cabeceras, modo, DPI, ICC y rangos de strips/tiles contra el tamaño de archivo sin decodificar 260 MB de píxeles con `im.load()`.
  - Hallazgos atrapados por la Fábrica QA Visual: `_rescale_price_layers` ahora escala también `calibration` (`baseline_deltas`, `first_baseline_dy`, `rerender`, `drop_shadow`) al recompilar vistas previas, y `template_compiler.py` estampa `compositor_version` (compartido en `native_compositor.py` sin importar `openpyxl` en la primera vista previa, bajando el primer preview frío de 2.25 s → 0.27 s).

## 1.21.0 — 2026-12-07 · Paquete 3 de auditoría externa: Revisor de carta 2.0 con diccionario por marca, progreso real + botón Cancelar en exportación y Deshacer/Rehacer por marca en UI

- **Revisor de carta 2.0 (`card_audit.py`, `bilingual_glossary.py`, `webview_bridge.py`, `webview_app/app.js`, `tests/test_v1210_revisor_2.py`):**
  - Conectado `spellcheck.py` (diccionario gastronómico offline + Damerau-Levenshtein) dentro de `card_audit.py` para detectar errores de dedo reales más allá de los 22 typos fijos, sin generar ruido de acentos en encabezados en mayúsculas.
  - Nuevo **diccionario por marca** en SQLite (`brand_dictionary`) con botón **Aceptar siempre** en cada hallazgo del Revisor y barra de palabras aceptadas con borrado `×` (invalidando automáticamente la caché de auditoría).
  - Corregido `BUG-24`: `5G`/`4G` ya no se marca como unidad de gramos pegada, el doble espacio ahora también se revisa antes de `$` (sin falsos positivos en espacios de alineación) y `bilingual_glossary.py` normaliza `pina colada` y `hot cake`.
- **Progreso real y botón Cancelar (`webview_bridge.py`, `webview_app/index.html`, `webview_app/app.js`, `tests/test_v1210_export_progress_and_cancel.py`, `tests/test_v1210_paquete3_ui.py`):**
  - Reemplazada la barra fija al 45 % por progreso real paso a paso (`get_export_progress`) sondeado cada 350 ms durante `export_formats`.
  - Nuevo botón **Cancelar** (`cancel_export`) con 4 puntos de corte seguros que limpian `staging`/temporales sin tocar archivos previamente exportados.
- **Deshacer/Rehacer aislado por marca en UI (`webview_app/app.js`):** `Ctrl+Z` y `Ctrl+Y` ahora envían `brand_id` de la marca activa para nunca revertir cambios de otra marca.

## 1.20.0 — 2026-12-07 · Paquete 2 de auditoría externa: multihilo ICC real, sombra Multiplicar CMYK, texto condensado, blindaje 300 DPI, Txt2 en PSB y paridad de versiones

- **Multihilo real en LittleCMS2 (`exporter/icc_profiles.py`, `tests/test_v1200_icc_multithread.py`):** cada hilo del pool ahora mantiene su propia caché acotada (`threading.local()`, LRU 64) de `ImageCmsTransform`, eliminando el candado global `_CMS_APPLY_LOCK` durante la aplicación en paralelo en los 4 conversores (`CMYK↔CMYK`, `CMYK→sRGB`, `RGB→CMYK`, `RGB→sRGB`) con paridad bit a bit verificada.
- **Sombra paralela CMYK y texto condensado (`exporter/standalone_exporter.py`, `preview_engine.py`, `tests/test_v1200_shadow_and_hscale.py`):**
  - Corregida la fórmula *Multiplicar* de `DropShadow` en polaridad de tinta CMYK (`0=blanco`, `255=tinta`) para oscurecer fondos en lugar de borrarlos, leyendo y aplicando además `Dstn` y `Angl`/`uglg`/`lagl` con expansión automática de margen y escalado de `dx/dy` en vista previa.
  - Escalado horizontal real de bitmaps de glifos (`Horizontal Scale != 1.0`, LANCZOS) con caché diferenciada en exportación y vista previa, evitando dígitos encimados.
  - Los errores al cargar `portion_edits` ahora registran `logger.warning` en lugar de silenciarse.
- **Editable nativo y blindaje 300 DPI (`exporter/native_editable_writer.py`, `exporter/template_compiler.py`, `onboarding.py`, `webview_bridge.py`, `tests/test_v1200_native_and_versions.py`):**
  - `_patch_run_length_array_in_section` acota su búsqueda al bloque `<< >>` balanceado de la sección (evitando parchear `/StyleRun` dos veces).
  - La rama `.psd`/`.psb` ahora elimina el caché global `Txt2` de *Additional Layer Information* ajustando `lm_len`, y valida el temporal con `inspect_file` **antes** de `os.replace` (dejando el destino intacto si falla).
  - `compile_template_preview_native_fast` sincroniza `preview_scale`/dimensiones raíz, `export_formats` dispara recompilación 300 DPI también por `preview_only` o escala/DPI de página, `build_fullres_export_manifest` infiere metadatos de página si faltan en raíz y preserva `color_mode` real en maestros RGB.
- **Paridad de versiones dev vs portable (`scripts/build_portable_psf.py`, `tests/test_repo_invariants.py`):** alineadas las 6 dependencias core (`Pillow==12.2.0`, `numpy==2.4.6`, `opencv-python-headless==4.13.0.92`, `openpyxl==3.1.5`, `pypdf==6.13.0`, `pymupdf==1.27.2.3`) con `pyproject.toml` y blindadas en `TestDependencyLock`.

## 1.19.1 — 2026-12-07 · Paquete 1 de auditoría externa: Photoshop abierto sin bloqueo, Rehacer seguro, limpieza de caché +5 GB, reconexión .psb/.ai y blindaje de parcheador/Excel

- **Exportar editable con Photoshop abierto (`webview_bridge.py`, `tests/test_render_engine_selection.py`, `tests/test_v1191_paquete1_backend.py`):** eliminado el candado viejo que impedía usar `keep_open=True` cuando Photoshop ya estaba abierto (conservando el bloqueo seguro solo para compilación multipágina sin `keep_open`).
- **Rehacer sin errores (`db/repository.py`, `webview_bridge.py`):** al deshacer un alta de producto se guarda el snapshot de `products` para que Rehacer (`Ctrl+Y`) lo recree sin `FOREIGN KEY constraint failed`; `_friendly_error` distingue errores de llave foránea de duplicados; `rename_product` + Deshacer/Rehacer conservan `canonical_name` normalizado sin acentos ni mayúsculas.
- **Revisor de carta persistente (`webview_app/app.js`, `tests/test_v1191_paquete1_ui.py`):** exportar un JPG/PDF rápido ya no borra las correcciones de texto ni las bajas aprobadas del Revisor hasta que el backend confirme que se aplicaron.
- **Limpieza automática y botón de caché (`webview_bridge.py`, `project_archive.py`, `webview_app/index.html`, `webview_app/app.js`):** borrar plantillas/marcas o sobrescribir al importar `.autocarta` elimina `portion_edits` y carpetas huérfanas de `compiled/`; la caché `fullres_v3` aplica tope LRU de 1.5 GB; Diagnóstico muestra caché recuperable e incluye botón **Liberar caché antiguo**.
- **Utilidades y empaquetado (`workspace.py`, `excel_sync.py`, `scripts/build_patch_update.py`, `scripts/build_portable_psf.py`, `tests/test_v1191_paquete1_utils.py`):** `rebind_masters_folder` reconoce `.psb` y `.ai`; `_parse_generic` no inventa precios desde otras columnas cuando existe columna de precio; `Actualizar_AutoCarta.cmd` hace intercambio atómico `app_new -> app_old -> app` sin destruir `app\` si está bloqueada; `_scrub_sqlite_local_paths` limpia solo rutas dentro de JSON sin vaciar la columna.

## 1.19.0 — 2026-12-07 · Blindaje completo de estrés nivel 2: precios de 4 dígitos, hojas oscuras, Excel con errores, deshacer/rehacer rápido, Revisor de carta, JSX de oficina y 0 costuras en franjas 300 DPI

- **Compositor 300 DPI sin costuras en franjas de 512 filas (`exporter/native_compositor.py`, `tests/test_native_compositor_banded_ram.py`):** corregido el trazo vectorial cerrado (`vstk`) que dibujaba costuras horizontales de 8–10 px cada 512 filas en páginas oscuras con marco (`Bebidas Pag 15`), además del origen vertical en rellenos/overlays de degradado vectorial (`GrFl`) y el margen de franja para efectos internos (`IrSh`, `IrGl`, `ebbl`); verificado con `max_diff = 0` en 9 páginas reales y pico < 2.5 GB en `.psb` de 65 MP.
- **Precios de 4 dígitos y ligas en hojas oscuras (`exporter/standalone_exporter.py`, `preview_engine.py`, `tests/test_exporter_4digit_and_dark_links.py`):**
  - Las líneas base nominales ya no se arrastran cuando un precio de 4 dígitos (`$1050`) se encoge (0.0 px de desplazamiento en las líneas de abajo).
  - El ajuste al borde derecho usa `min(box_w, clip_w)` para que nunca se rebane el último dígito (`$1050`, `$1299`).
  - `_is_atomic_price_line` se acota a etiquetas de precio (`IND`, `PAQ`, `COMBO`, `HAZLO PAQUETE`) para mantener `IND $1050 / PAQ $197` en una línea sin impedir el salto en nombres largos en mayúsculas.
  - Mover filas ligadas sobre páginas negras/oscuras ahora detecta texto blanco por contraste bidireccional (`|tinta - papel| > 45`), eliminando rastros fantasma tanto en vista previa como a 300 DPI.
- **Excel tolerante a errores humanos e ida y vuelta multiprecio (`onboarding.py`, `tests/test_excel_roundtrip_and_fuzzy_fixes.py`):**
  - Eliminados falsos emparejamientos difusos entre platillos distintos (`Omelette de jamón` ≠ `Omelette de verduras`, `Panino de arrachera` ≠ `roast beef`).
  - `preview_excel_columns` prioriza la columna editable de la sucursal sobre «Actual»; `_price_value` rechaza valores corruptos (`"2 x 150"`, `"10%"`, `"=150*1.1"`, `"150-200"`).
  - `export_excel_from_catalog` conserva columnas multiprecio (`default` + `paquete` / `IND` / `PAQ` / `S/PQ` / `C/PQ` / `COMBO`) al reimportar, reporta `missing_products`/`skipped_details` y emite aviso no bloqueante ante precios sospechosos (`≥10,000` o `>5x`).
- **Deshacer/Rehacer rápido y `.autocarta` portable (`db/repository.py`, `webview_bridge.py`, `project_archive.py`, `tests/test_redo_and_archive_fixes.py`, `tests/test_office_reviewer_polish.py`):**
  - Marcas de tiempo UTC monotónicas con microsegundos + desempate por ID para que 5 Deshacer y 5 Rehacer seguidos (<1 s) funcionen siempre en orden exacto, restaurando todos los campos de precio y `products.is_active`.
  - `.autocarta` limpia rutas absolutas dentro de columnas JSON (`metadata_json`, `before_state`, `after_state`) parseando el JSON antes de serializar, sin romper escapes ni filtrar rutas locales.
  - Caché LRU acotado (`24`) en inspección de auditoría y tope de 2 hilos paralelos en archivos > 100 MB.
- **Revisor de carta, sincronización `S/PQ` + `C/PQ` y bajas por sucursal (`excel_sync.py`, `card_audit.py`, `webview_app/app.js`, `tests/test_excel_sync.py`, `tests/test_card_audit.py`):**
  - `_parse_mvp` lee ambos precios `S/PQ` (`default`) y `C/PQ` (`paquete`) y aplica cada cambio por etiqueta desde el modal del Revisor.
  - Dar de baja un platillo ahora solo apaga `active_in_variant` de la sucursal elegida (dejando intactas las demás), es reversible con Deshacer, y las altas respetan sección y reactivan productos previos sin choque `UNIQUE`.
  - Altas en cajas *Area Text* insertan antes del texto desbordado oculto con aviso `area_text_tight`; `card_audit` ignora slots ocultos y emite aviso `possible_wrong_binding`; el Revisor ya no premarca `missing_period` por defecto y avisa si un cambio de texto/baja del Revisor se omite en exportación 0-PSD o si falta una fuente de título.
- **Exportación editable en Photoshop (`engines/jsx/batch_update.jsx`, `engines/jsx/surgical_replace.jsx`, `exporter/photoshop_exporter.py`, `tests/test_office_jsx_range_and_export_fonts.py`):**
  - `verify_editable` detecta recorte post-guardado en cajas *Area Text* (`area_text_clipped`).
  - `batch_update.jsx` desambigua capas duplicadas con `expected_visible` + `layer_index` y bloquea activar capas ocultas (`assertEditableVisibility`); `surgical_replace.jsx` adopta `adjustFromTo` tolerante.

---

## 1.18.2 — 2026-12-06 · Ancla horizontal al editar calibradas (`IND/PAQ`), `baseline_shift` visual en desborde y caché de geometría de vista previa

- **Ancla horizontal conservada al editar (`exporter/standalone_exporter.py`, `tests/test_exporter_fit_and_wrap_fixes.py`):** `_calibration_after_edit` conserva `anchor`, `left_dx`, `center_dx`, `right_dx` y `line_dx/dy_offsets` al aplicar `rerender`, eliminando el corrimiento de 126 px a la izquierda en `IND $128 / PAQ $197` (Zacatlán Pares Pag 2) y el desfase de centrado en `Chilaquiles` (Pag 4).
- **Línea base visual en recorte de caja (`blueprint/matcher.py`, `onboarding.py`, `tests/test_price_extraction_traps.py`):** `line_records` ahora expone `baseline_shift` y `visual_y` (`price_visual_y`), evitando falsos descartes cuando un desplazamiento positivo sube el glifo dentro de la caja visible (y confirmando sobre el raster alfa de `Bebidas Pag 15` que Teziutlán imprime 8 precios reales y Puebla 8 con `$76` visible).
- **Caché de geometría de vista previa (`preview_engine.py`, `tests/test_preview_geom_cache.py`):** `_geom_cache_key` ahora incluye `new_text`, `shape_type`, `box_bounds`, `replacements`, `size_ratio` y ancla horizontal para nunca devolver hitboxes obsoletos tras editar texto.
- **Política de modelos (`AGENTS.md`):** actualizado a `opencode-go/subq-savant-1.4-free` (`max`) como predeterminado y `opencode-go/deepseek-v4.1-flash` (`max`) como respaldo rápido.

---

## 1.18.1 — 2026-12-06 · Estrés masivo de 33 cartas: fin al encogimiento en MVP, precios desaparecidos en `pag 18` y `MemoryError` en `.psb` de 65 MP

- **Exportador 0-PSD sin encogimiento ni desaparición (`exporter/standalone_exporter.py`, `exporter/template_compiler.py`, `blueprint/validator.py`, `tests/test_exporter_fit_and_wrap_fixes.py`):**
  - Espacios finales invisibles (`'$102' + 59 espacios` en `Bebidas pag 18`) ya se ignoran al medir ancho y calibrar `center_dx`/`right_dx` (antes `fit_ratio = 0.118` y `center_dx = +489.8 px`).
  - Capas *Area Text* (`shape_type = 1`) mantienen word-wrap aunque tengan `baseline_deltas`, y el auto-ajuste `fit_ratio` se aplica por línea editada en vez de encoger la capa entera (`Comidas Inglés Pares` y `Desayunos UP Impares` pasaron de `0.25–0.52` → `1.000`).
  - `export_from_manifest` ahora reenvía `shape_type` y `box_bounds` (evitando que textos de punto como `+$25 HAZ TU CAFÉ LECHERO` se doblaran en 2 líneas).
  - `_format_amount` cuantiza a centavos con `Decimal` para evitar ruido de flotante (`121.53999999999999`).
- **Compilación nativa por franjas para `.psb` de 65 megapíxeles (`exporter/native_compositor.py`, `exporter/template_compiler.py`, `tests/test_native_compositor_banded_ram.py`):**
  - Renderizado por franjas de 512 filas para páginas full-res > 12 MP + conversión `_to_out` in-place, ajustes/degradados/máscaras y calibración `dmax` por franjas.
  - Pico de RAM en `Carta Comidas 2027 UP (Impares)` (2.5 GB, 9750×6750, 3 grupos aislados anidados) bajó de **~8–9.5 GB (crash `MemoryError`) a 2.3 GB** con paridad byte a byte (`max_abs_diff = 0`).

---

## 1.18.0 — 2026-12-06 · Motor de extracción auditado en 52 cartas reales (0 precios perdidos, 0 recortes fantasma, 0 sin nombre) y mejoras en modal Nuevo proyecto

- **Recuperación de precios visibles y recorte real de cajas Area Text (`blueprint/matcher.py`, `onboarding.py`):** cada slot guarda su `price_y` real separado del `title_y` para `_slot_is_hidden_overflow`, recuperando los 4 precios visibles `$59` de Chilacos Pag 4 (UP/UG/Zacatlán) y ocultando limpiamente los 37 precios recortados fuera de caja *Area Text* de Photoshop en Hospitales y San Pedro (0 precios visibles perdidos y 0 precios ocultos filtrados en 52 cartas reales / 240 páginas).
- **Emparejamiento de nombres y etiquetas (`onboarding.py`, `tests/test_price_extraction_traps.py`):** corregidas columnas partidas (Desayunos 1-4 Pag 3), columna de cervezas y corrimiento de media línea (`SIN ALCOHOL`) en Zacatlán Bebidas Pag 14, tope vertical al respaldo por hermanos, filtro de leyendas (`TODOS NUESTROS…`, `INCLUYE…`) y encabezados de sección, títulos en minúscula sin descripción pegada (NONNA / `cecina de yecapixtla`), unión de títulos partidos en dos líneas, etiqueta `COMBO` → `paquete` y aviso explícito ante columnas de precio visibles encimadas con importes distintos.
- **Modal «Nuevo proyecto» y filtro de carpetas (`webview_bridge.py`, `webview_app/app.js`, `styles.css`, `index.html`, `tests/test_project_folder_and_modal_ux.py`):** botón `×` por archivo para quitar diseños individuales (con protección ante análisis en vuelo), botón «Limpiar lista» al cargar 2+ archivos, y omisión automática de subcarpetas basura (`obsoletos`, `out`, `backups`, `_respaldos`, `entregas`, `compiled`, ocultas y archivos `*_bg_cmyk.tif`) al elegir una carpeta de proyecto.

---

## 1.17.3 — 2026-12-05 · Emparejamiento exacto en columnas partidas y con `space_before` (0 `Platillo sin nombre` en Bebidas Pag 13 y +5 precios recuperados)

- **Cálculo de altura `Y` con `space_before` (`blueprint/matcher.py`):** `line_records` ahora suma el `space_before` de `paragraph_runs`, evitando desfases verticales que descartaban precios reales al final de la columna (`$84 Cerveza Premium`, `$12 Vaso Michelado`, `Tisana ixil $78`, `Citrux $86`, `Toast de huevo $163`).
- **Columnas de nombres partidas en 2+ capas y subtítulos indentados (`onboarding.py`):** `_parallel_price_name_pairs` ahora combina capas de nombres apiladas verticalmente en la misma columna (incluyendo subgrupos visibles), alinea por `Y` real con DP monótono, y `_name_like_lines` acota encabezados con `:` (`Jarra (1.75 L) de:` → `Horchata` / `Jamaica`) sin contaminar los platillos siguientes (`tests/test_onboarding_dish_pairing.py`, 4 pruebas nuevas).

---

## 1.17.2 — 2026-12-04 · Fábrica QA 21/21: mover platillos con descripción bajo precio sin barra oscura ni cola cortada, y loader de vista previa sin trabarse

- **Mover filas ligadas sin mancha ni corte (`exporter/standalone_exporter.py`, `preview_engine.py`):** al mover una fila ligada cuya descripción corre bajo la columna de precios, el bloque ahora abarca hasta el borde derecho del precio y rellena el hueco con papel real del margen izquierdo de la fila (solo sobre tinta), eliminando la barra oscura y la cola congelada (`B3_moved_links_300dpi` 5/5 OK en Squad B; regresión en `tests/test_links_export_persistence.py`).
- **Loader de vista previa (`webview_app/app.js`):** limpiado `#previewLoader` con `try/finally` y al salir de la vista previa o usar caché (`C2_double_click_and_rapid_nav` 4/4 OK en Squad C; regresión en `tests/test_ui_stale_response_guards.py`).

---

## 1.17.1 — 2026-12-04 · Blindaje pre-venta: historial portable 100 % remapeado, lecturas dentro de `BEGIN IMMEDIATE` y guardas de respuestas viejas en toda la UI

- **Historial portable (`.autocarta`, `project_archive.py`):** al importar un proyecto ahora se remapean completos los IDs dentro de `price_history.before_state` / `after_state` y `change_batches.metadata_json` (y la búsqueda de marca existente ocurre dentro de `BEGIN IMMEDIATE`), garantizando que Deshacer funcione sin tocar otras marcas.
- **Concurrencia sin lecturas obsoletas (`db/repository.py`, `excel/importer.py`, `webview_bridge.py`):** movidas dentro de `BEGIN IMMEDIATE` las lecturas previas en `_bulk_adjust`, `apply_import` y los endpoints de edición/undo/redo/variantes del bridge (`tests/test_concurrent_transactions.py`, 20 pruebas).
- **UI sin respuestas viejas (`webview_app/app.js`):** extendidas las guardas de secuencia monotónica (`nextPanelSeq` / `isPanelSeqCurrent` + invalidación al cambiar de contexto) a tablas, paneles, fuentes, revisor y previsualizaciones (`tests/test_ui_stale_response_guards.py`, 8 pruebas).

---

## 1.17.0 — 2026-12-04 · Mejoras estructurales de oficina: Photoshop sin cerrar/reabrir, verificador sin falsos bloqueos, parche ligero ~2 MB, versión visible y reconexión de maestros en 1 clic

- **Verificador post-guardado inteligente (`exporter/photoshop_exporter.py`):** separa bloqueos críticos reales (precios no verificados, CMYK/ICC roto, texto distinto, flips de visibilidad o corrupción grave de tamaño >25%/color) de **avisos amarillos** no bloqueantes (`style_runs` cosmético), entregando siempre el `.tif` bien exportado con avisos claros en lugar de secuestrarlo.
- **Photoshop abierto sin cerrar ni reabrir por cada archivo (`engines/photoshop_bridge.py`, `engines/jsx/batch_update.jsx`, `webview_bridge.py`):**
  - Nueva autodetección `is_photoshop_running()` + bandera `keep_open` en el lote: si Photoshop ya está abierto, nunca lo cierra; si estaba cerrado, lo abre **1 sola vez** para todas las cartas del lote y solo lo cierra al terminar la última.
  - Protección de pestañas abiertas: si el diseñador ya tenía ese `.tif` abierto en Photoshop, el script trabaja sobre una copia temporal `_tmp_open_src.tif` y la limpia al terminar sin cerrar ni pisar su pestaña.
- **Parche ligero de actualización (`scripts/build_patch_update.py`):** genera `AutoCarta_Parche_v<VERSION>_<fecha>.zip` (`~2.2 MB`, ~92 archivos) con `Actualizar_AutoCarta.cmd` (0 admin, respaldo automático a `backups\app_prev\`, solo actualiza `app\` y `VERSION.txt` dejando `data\`, `compiled\`, `config.json` y `runtime\` intactos byte a byte).
- **Versión visible y botón 1-clic "Ubicar carpeta de maestros…" (`webview_bridge.py`, `webview_app/`):**
  - Pastilla **`v1.17.0`** siempre visible junto al logo de AutoCarta (Inicio y Editor) y en el título de ventana.
  - Nuevos endpoints `pick_masters_folder()` + `relink_template_masters()` y botón **"Ubicar carpeta de maestros…"** al abrir `.autocarta` o en Exportar cuando falte alguna ruta de maestro, reconectando todos los `.tif`/`.psd` en 1 clic.

---

## 1.16.6 — 2026-12-04 · Fusión completa de `old_runs` tras reemplazo de fuente (`font_index` y `_orig_font_name`)

- **Verificación de fuentes tras fusión de runs (`exporter/photoshop_exporter.py`):** se agregan `font_index` y `_orig_font_name` a `_RUN_POS` (y soporte subset en `_apply_font_map_to_runs`) para que dos runs contiguos que pasaron de `Futura-75Bold` + `Futura-Bold` a `Futura-Bold` se fusionen en `old_runs` exactamente igual que en el TIFF guardado por Photoshop, evitando falsos errores `fuente: {'run': N, 'new': None}` (como en `Pag 15 / Bebidas Calientes / NUEVOS1`).

---

## 1.16.5 — 2026-12-04 · Paridad de `style_runs` al unificar fuentes reemplazadas (`Futura-75Bold → Futura-Bold`) y tolerancia de decimales

- **Paridad de formato tras reemplazo de fuente (`exporter/photoshop_exporter.py`):** `verify_editable` ahora fusiona runs adyacentes de formato idéntico sin depender de `font_name` (`include_font=False`) al validar formato, proyecta `font_map` sobre los runs originales antes de verificar fuentes y redondea floats a 2 decimales en `_norm_run_sig` (p. ej. `41.02551` vs `41.02552`), eliminando falsos bloqueos *"style_runs (formato) distinto"* cuando Photoshop unifica runs contiguos de `Futura-75Bold` + `Futura-Bold`.

---

## 1.16.4 — 2026-12-04 · Verificación de `style_runs` tolerante a espacios colapsados en correcciones del Revisor

- **Paridad de formato en capas editadas (`exporter/photoshop_exporter.py`):** `verify_editable` ahora proyecta los rangos originales tras `replacements` (`_project_old_runs`) y omite runs que solo contienen espacios/saltos al comparar formato (`_merge_style_runs(..., skip_whitespace=True)`). Así, limpiar dobles espacios o corregir texto en capas con espacios sueltos de otro tamaño (como `Pag 17 / Pastel de queso fresa`) ya no dispara falsos errores *"style_runs (formato) distinto"*, mientras cualquier alteración real de formato en texto visible sigue bloqueando.

---

## 1.16.3 — 2026-12-04 · Pegar columnas acumulativo (Comidas + Desayunos + Bebidas en varios Ctrl+V)

- **Pegado acumulativo en "Pegar columnas" (`webview_app/app.js`, `index.html`):** pegar un segundo o tercer bloque desde Excel (`Ctrl+V`) ahora **agrega** las filas nuevas debajo de las que ya estaban en lugar de borrar las anteriores (ideal para pegar Comidas, luego Desayunos y luego Bebidas antes de aplicar), mantiene siempre una fila libre al final, desplaza la lista hacia abajo y muestra el conteo vivo de filas acumuladas (conservando **Borrar todo** para empezar de cero y el pegado normal de una sola celda).

---

## 1.16.2 — 2026-12-04 · Tolerancia a capas borradas/reordenadas en Photoshop (desfase de `layer_index` en validación y verificación post-guardado)

- **Validación de duplicados con índice recorrido (`blueprint/validator.py`):** `_find_layer` ahora desempata capas con ruta duplicada (p. ej. dos `Pag 7 / $196`) por SHA-256 de texto, visibilidad activa y proximidad de `bbox` cuando el diseñador borró o movió capas ocultas en Photoshop sin reimportar la carta.
- **Verificación post-guardado y compilación con índices actualizados (`exporter/photoshop_exporter.py`, `exporter/template_compiler.py`):** `verify_editable` y `price_layer_specs` ahora resuelven el `layer_index` actual de cada slot mediante `validator._find_layer` (y `ready_by_slot_id`) en lugar de depender del índice viejo guardado antes de borrar capas ocultas, evitando falsos errores *"precio no verificado slot …"* en páginas posteriores.

---

## 1.16.1 — 2026-12-04 · Reemplazo de fuente faltante con misma familia (`Futura-75Bold → Futura Bold`) y paridad 1-a-1 en títulos duplicados

- **Fuentes faltantes con mismo nombre de familia (`webview_app/app.js`):** `collectPendingFontOverrides`, `refreshFontRowStatus` y `buildFontReplaceRow` ya solo consideran "sin cambio" una selección cuando la fuente original **sí está instalada** (`font.installed`). Reemplazar una fuente faltante como `Futura-75Bold` por una instalada de la misma familia y estilo (`Futura` → `Bold · Bold`) ahora marca `"Reemplazada"` y se guarda al primer clic en lugar de decir *"Sin cambios de fuente"*.
- **Paridad de visibilidad 1-a-1 (`exporter/photoshop_exporter.py`):** `_match_parity_layer` y `_visibility_problems` ahora emparejan capas 1-a-1 (`used_new`), filtran capas legacy antes de calcular orden y nunca descartan coincidencias de ruta exacta para cruzar duplicados visible/oculto con el mismo texto (evitando falsos fallos `flipo True->False` en títulos duplicados como `Pag 6 / CLÁSICOS NUEVO DORADO`), manteniendo estricto cualquier flip real.

---

## 1.16.0 — 2026-12-04 · Mejoras de producción en oficina: JSX sin cruces de rango, Fuentes al exportar, Excel multi-sucursal, Revisor, Vista Previa en pantalla dividida, Redondeo al pegar, Tab y .zip 4× más rápido

- **Exportación Photoshop `.tif` blindada (`engines/jsx/batch_update.jsx`, `exporter/photoshop_exporter.py`):**
  - `adjustFromTo` ahora reparte de forma contigua cualquier reemplazo que cruce límites de `textStyleRange`/`paragraphStyleRange`, eliminando para siempre el error *"reemplazo cruza el limite de un rango (line 489)"*.
  - `photoshop_exporter` inyecta los `font_overrides` guardados en `JOB.font_map` y `resolveAppFont` aplica primero los reemplazos del usuario (incluso con prefijos subset `ABCDEF+` o diferencias de capitalización).
- **Fuentes más simples e inmediatas (`inspector/fonts_check.py`, `preview_engine.py`, `webview_bridge.py`, `webview_app/`):**
  - El modal de Fuentes muestra primero las **fuentes faltantes de toda la marca** en una sola tabla clara (incluyendo capas sin `style_runs`), autoselecciona el estilo más parecido, guarda en 1 clic para fuentes faltantes y refresca de inmediato Vista Previa, el banner de aviso y el preflight de Exportar sin cambiar de página.
- **Excel multi-hoja / multi-sucursal y Redondeo al pegar (`onboarding.py`, `excel_sync.py`, `spreadsheet.py`, `webview_bridge.py`, `webview_app/`):**
  - Al elegir un `.xlsx` multi-sucursal (ej. Puebla + Teziutlán en MVC), se listan todas las hojas con casillas, sucursal destino, motivo, selector de columna de precio (`C · Precio actual` / `J · Precio final`) y resumen explícito **Se aplicaron / Se ignoraron**, sin mezclar sucursales ni contar encabezados `$0` como no coincidentes.
  - Pegar columnas (`Ctrl+V` y *Pegar columnas*) e importar Excel aplican automáticamente el **Redondeo** activo (`124.32 → 124`, `88.60 → 89`, `199.50 → 199`), limpian gramajes al emparejar y detectan platillo + precio final en pegados anchos; botón renombrado a **Redondeo** con tooltip explicativo.
- **Revisor de carta, Vista Previa en pantalla dividida y `Tab` (`card_audit.py`, `webview_app/`):**
  - El Revisor cambia automáticamente de menú/variante/carta al pulsar "Ver en carta" (adiós *"No se encontró página en esta carta"*), agrega botones **Seleccionar todos / Deseleccionar todos** y muestra el **platillo/producto exacto, carta y página** en cada hallazgo.
  - En Hoja de Cálculo se quitó el auto-cierre `<1200 px` (con migración `v1→v2`): la Vista Previa sigue visible lado a lado en mitad de pantalla (`760–1199 px`), como cajón compacto en `<760 px` y regresa íntegra a pantalla completa.
  - En la lista de productos de Vista Previa, `Tab` / `Shift+Tab` salta directo al precio de abajo/arriba guardando el actual.
- **Velocidad y claridad (`onboarding.py`, `scripts/build_portable_psf.py`):**
  - Importación multipágina en paralelo (`3` hilos, `~2×` más rápido), aviso de **SmartObjects enlazados** en español claro y empaquetador portable `.zip` reducido de `2,710` a **`643` archivos** (−76%, `~4×` más rápido al descomprimir).

---

## 1.15.0 — 2026-12-04 · Blindaje universal de cartas (TIFF multipágina, PSD, PSB, AI y Excel), Escáner de salud al importar y compuerta QA automatizada

- **Fondos propios por página al importar TIFF/PSD/PSB multipágina (`onboarding.py`, `exporter/native_compositor.py`, `exporter/template_compiler.py`, `webview_bridge.py`):**
  - La compilación nativa por página se activa en importaciones multipágina (hasta 24 páginas), pasando de `5/36` fondos únicos a **`36/36`** en los 5 TIFF reales y de 5 copias a 125 DPI a **`5/5` páginas únicas a 300 DPI** en los PSB de imprenta.
  - PSDs de 1 página plana y `.psb` multipágina ahora compilan a 300 DPI reales en exportación 0-PSD; PSDs de 2 caras (`In-Side`/`Out-Side`, `Front`/`Back`, `Page N`) se separan en páginas independientes.
  - `get_guides` y `align_prices_to_dishes` aseguran el fondo real de cada página antes de medir, eliminando saltos por fondo compartido en Pag 2..N.
- **Gramajes (`g/ml`) y edición por platillo (`portion_edit.py`):**
  - Búsqueda de títulos normalizando saltos `\r`/`\n` y espacios repetidos con mapa exacto de offsets al texto original, recorte por títulos hermanos cuando el precio vive en otra capa y aislamiento de la línea activa para no mezclar gramajes de platillos vecinos (`15/15` en Hospitales Impares Pag 1 incluyendo `Americano refill`, `Matcha` y `Chai tradicional`; `4/4` en capas compartidas de PSB Comidas UP; `144/147` en todo el corpus TIFF).
- **Emparejamiento, StyleRuns, Redetectar y Desborde (`blueprint/matcher.py`, `validator.py`, `rescan.py`, `store.py`, `overflow_check.py`, `onboarding.py`):**
  - `validator.py` deja pasar StyleRuns cosméticos (misma fuente y diferencia ≤0.5 pt o tamaño heredado), desbloqueando `35/35` precios en `Menu 3 Tri-fold inside.psd` (antes `21/35` bloqueados).
  - Precios con centavos en capa separada (`$8` + `.50`) conservan la cifra física en el slot con metadato y aviso claro en vez de bloquear la exportación por desborde.
  - `Redetectar` preserva vínculos `auto_matched`, `price_label` y `slot_id` en lugar de borrar la tabla (`Free Italian` conserva `8/8` y `Tri-fold inside` `35/35`).
  - `overflow_check` compara cada slot contra su propio `price_label`, y las cartas `.ai` con textos de plantilla conservan sus posiciones de precio (`11/11` en `9800989.ai`).
- **Ligas, Al ras, Exportación, Revisor y Excel (`links_model.py`, `preview_engine.py`, `exporter/standalone_exporter.py`, `card_audit.py`, `excel/importer.py`):**
  - Eliminadas las auto-colisiones en `links_model` (`323 → 0` en TIFF y `21 → 0` en `.ai`) y las cajas pegadas a `x=0` por marcos/fotos (`49 → 0`); `Al ras` acota el salto máximo a `min(12, 0.45 * font_px)` (`$98` pasa de `-18.1 px` a `+0.8 px`).
  - El Revisor (`card_audit.py`) deja de marcar en rojo precios recién importados (`confidence=0.0`, `auto_matched`) y compara platillos multi-precio por su `price_label` (`323 → 0` falsos rojos).
  - Los JPG de revisión guardan su DPI real en encabezado y avisan claramente cuando el maestro viene debajo de 150 DPI (72 DPI).
  - La importación de Excel respeta la ciudad en el nombre del archivo (`puebla` no se duplica a `Zacatlán`: `705` vs `940`).
- **Escáner de salud al importar y compuerta de calidad (`onboarding.py`, `webview_bridge.py`, `webview_app/`, `autocarta/scripts/qa_gate.py`, `tests/test_trap_menus_synthetic.py`):**
  - El paso 1 muestra hasta 3 avisos con resumen desplegable y al terminar la importación aparece la tarjeta **"Salud de la carta importada"** (fuentes faltantes, precios sin identificar, 72 DPI, perfil ICC asumido, centavos separados) con botón **"Entendido, abrir carta"**.
  - Nueva compuerta única `autocarta/scripts/qa_gate.py` (JS + suite `pytest` completa + determinismo + 8 cartas trampa sintéticas + Edge real + Photoshop 2024 real).

---

## 1.14.3 — 2026-12-03 · Guías horizontales por columna y alineación 1-clic de precios al ras del platillo (Preview, JPG/PDF y Photoshop)

- **Guías horizontales acotadas por columna (`preview_engine.py`, `webview_app/app.js`):** `get_page_guides` devuelve `x_start_norm` y `x_end_norm` por columna para que las guías azules en Vista Previa y Hoja de Cálculo nunca crucen de una columna a otra ni generen líneas dobles.
- **Alineación automática de precios al ras del platillo (`links_model.py`, `preview_engine.py`, `webview_bridge.py`, `exporter/standalone_exporter.py`, `exporter/photoshop_exporter.py`, `webview_app/`):**
  - Nuevo `LinkPair.price_dy_offset` (desplazamiento vertical exclusivo de precios, sin mover nombres de platillos y 100% reversible con `Ctrl+Z` / `Restaurar`).
  - Nuevo medidor `measure_dish_price_baseline_deltas` que encuentra la base real de las letras sobre fondos oscuros o claros ignorando descendentes (`p`, `g`, `y`), y comando `align_prices_to_dishes` con botón de 1 clic **Al ras** (junto a `# Guías`) y **Alinear al platillo** (en Modo mover).
  - Aplicado de extremo a extremo en Vista Previa, exportación 0-PSD (JPG/PDF 300 DPI) y `TIF editable` en Photoshop (`build_link_layout_moves` ahora escala automáticamente de píxeles de página compilada a píxeles 300 DPI del maestro, trasladando solo las capas de precio con `0` flips de visibilidad).

---

## 1.14.2 — 2026-12-03 · Rectángulos consistentes (Vista Previa y Hoja), g/ml en Hoja, auto-recompilación de páginas viejas, Guías de corte y Photoshop más rápido

- **Rectángulo consistente producto + precio (`links_model.py`, `preview_engine.py`, `webview_bridge.py`):** `is_integrated_price_layer` ignora texto desbordado oculto fuera de los slots activos (columnas separadas como `Americano refill` ahora marcan producto + precio igual que `Expresso cortado`), y `_dish_ink_layout` usa la mediana local de cada banda para no desbordar al borde izquierdo `x=0` en páginas con fondo superior oscuro y foto inferior clara.
- **Vista previa de Hoja de cálculo con rectángulo y gramaje `g/ml` (`webview_app/index.html`, `styles.css`, `app.js`):** nuevo `#sheetLinksOverlay` que encuadra el producto seleccionado en vivo al hacer clic en el nombre, precio o mover con flechas (con caché por página), y botón `g/ml` en cada fila de la Hoja reutilizando el mismo editor reversible de gramaje que Vista Previa.
- **Auto-recompilación de páginas viejas (`onboarding.py`, `webview_bridge.py`):** nuevo `COMPOSITOR_VERSION = 2` en `manifest.json`; páginas compiladas por versiones viejas (como `Pag 2` con `DESAYUNOS DE LA GRANJA` sobre `BEBIDAS FRÍAS`) se recompilan automáticamente en frío la primera vez que se abren sin pedir reimportar.
- **Toggle real de Guías de corte en Exportar (`webview_app/app.js`):** marcar o desmarcar `Guías de corte` ahora muestra u oculta siempre el marco de corte + margen de seguridad de 5 mm + marcas de registro, incluso al exportar solo `TIF editable` o con `0 mm` de sangría.
- **Exportación en Photoshop más rápida (`engines/jsx/batch_update.jsx`, `engines/photoshop_bridge.py`, `exporter/photoshop_exporter.py`, `webview_bridge.py`):** búsqueda de fuentes O(1) bajo demanda (evita indexar +1,000 fuentes al arrancar), vía rápida atómica cuando una carta tiene 0 cambios reales (`2.69 s` vs `56.49 s`), sin recompilaciones redundantes de fondos al exportar `TIF editable` solo por cambios de precio (`49.81 s` en TIFF de 525 MB) y sin forzar visibilidad de `Pag 14`.

---

## 1.14.1 — 2026-12-03 · Correcciones de pruebas integrales en las 36 páginas y Photoshop real (Nonamore, Pag 8 y Pag 10)

- **Photoshop real en maestros sin ICC y páginas anidadas (`engines/jsx/batch_update.jsx`, `blueprint/visibility.py`):** protege `doc.colorProfileName` cuando el TIFF no tiene perfil embebido (Nonamore) y reconoce automáticamente páginas anidadas bajo un contenedor visible (`NONNA / PIZZA`) desde `is_layer_active_in_page` para que `validator` y `photoshop_exporter` apliquen los cambios manteniendo `NONNA FINE` y subgrupos ocultos intactos (`0` flips de visibilidad).
- **Pag 10 (Sándwiches) con espacio final en Photoshop (`blueprint/visibility.py`):** normaliza espacios finales al comparar `page_root` (`'Pag 10 '` ↔ `'Pag 10'`), recuperando los `7/7` sándwiches en Hospitales Pares y San Pedro Pares.
- **Pag 8 (Antojos de la Sierra) títulos grandes junto al precio (`blueprint/matcher.py`):** `_is_heading_layer` ya no clasifica como encabezado un título de platillo que tiene un precio alineado a su derecha en la misma fila, recuperando los `4/4` platillos.

---

## 1.14.0 — 2026-12-03 · Soporte integral para Nonamore, Hospitales y San Pedro + rediseño de Exportar, check de fuentes bajo riesgo, highlight del Revisor y página activa

- **ICC CMYK de respaldo determinista (`icc_profiles.py`, `native_compositor.py`, `preview_engine.py`, `standalone_exporter.py`, `onboarding.py`, `tiff_psd_inspector.py`):** maestros CMYK sin perfil ICC embebido (como `MENÚ NONNA PIZZA 2026.tif`) asumen `Coated FOGRA39` con aviso visible en vez de fallar en vista previa o exportación 0-PSD.
- **Páginas anidadas por sección y aislamiento de copias raíz (`onboarding.py`, `visibility.py`, `native_compositor.py`):** detecta todas las páginas hermanas dentro de contenedores visibles (las 8 páginas y 48 precios de Nonamore, ignorando `NONNA FINE` y `NONNA / 1`) y excluye capas raíz con nombre de página (como `Pag 6 copia` en Hospitales y San Pedro Pares) para que nunca contaminen Pag 2 ni Pag 4.
- **Emparejamiento en 2 columnas, recorte de overflow y rectángulos alineados (`blueprint/matcher.py`, `preview_engine.py`, `standalone_exporter.py`, `webview_bridge.py`, `fonts_check.py`):** prioriza proximidad horizontal de columna (0 duplicados en Hospitales/San Pedro Pag 1 y Pag 2), descarta precios desbordados fuera de `box_bounds`, mantiene baselines exactas de ligas aun cuando falta la fuente instalada, corrige bandas de platillo sobre fondos oscuros y escanea carpetas de fuentes de Adobe.
- **Exportar sin fuente instalada bajo riesgo (`webview_bridge.py`, `standalone_exporter.py`, `webview_app/`):** nuevo check explícito `#expConfirmMissingFonts` (`force_missing_fonts`) con clave de caché separada (`forced`) para exportar JPG, PDF 300 DPI o TIF editable asumiendo sustitución de fuente, conservando el bloqueo estricto por defecto.
- **Revisor con highlight visual y página activa en Exportar (`card_audit.py`, `webview_app/`):** cada hallazgo devuelve `box` normalizado, `page_slug` y offsets del fragmento para resaltar el error en la vista previa con zoom/centrado y `<mark>` en el banner; abrir Exportar desde Hoja de cálculo o Vista previa conserva la página activa.
- **Rediseño de la pantalla Exportar (`webview_app/index.html`, `styles.css`, `app.js`):** controles divididos en secciones claras y escaneables con descripciones en español llano y mejor aprovechamiento de pantallas anchas.

---

## 1.13.13 — 2026-12-01 · Certificación integral (1,801/1,801 pytest + 21/21 Fábrica QA) y blindaje final para cartas desconocidas

- **Excels y precios de cartas nuevas (`excel/importer.py`, `blueprint/tokens.py`):** mapea pestañas comunes de restaurante (`Postres`, `Vinos`, `Coctelería`, `Cenas`, `Infantil`, etc.) y libros de 1 sola hoja con cualquier nombre; corrige formato europeo `$1.250,00` (`1250.00`, no `1.25`) y detecta precios con `USD`/`MXN`.
- **Aislamiento de compilados y avisos claros (`onboarding.py`, `webview_bridge.py`):** evita colisiones de `compiled/<slug>` cuando dos sucursales comparten el mismo nombre de archivo (`carta.psd` → `carta_t<id>`) y emite aviso claro en español si un archivo llega sin páginas o sin capas de texto editables.
- **Firma de caché de fuentes en vivo (`inspector/fonts_check.py`):** `_fonts_dirs_signature()` ahora incluye `sha256` por archivo (`nombre|tamaño|mtime`), eliminando colisiones en discos con granularidad gruesa de `mtime` al instalar/quitar fuentes.
- **Suite completa en 0 fallos:** `1,801 passed, 0 failed` en pytest + 6 tests actualizados al blindaje estricto de carpeta de maestros y nuevos helpers JS.

---

## 1.13.12 — 2026-12-01 · Blindaje para cartas nuevas (borrar Opcion_2 con Ctrl+Z, capas encimadas, Artboard/Vuelta, fuga Arial PDF y Excels de 2 columnas)

- **Borrar solo opción duplicada con `Ctrl+Z` / `Ctrl+Y` (`webview_bridge.py`, `webview_app/app.js`):** nuevo `delete_price_option()` con respaldo completo en `change_batches`; la `×` sobre `Opcion_2` borra únicamente esa opción (sin tocar `default` ni otras sucursales) y se deshace/rehace con `Ctrl+Z` / `Ctrl+Y`.
- **Deduplicación de capas encimadas en Photoshop (`onboarding.py`):** detecta capas visibles idénticas apiladas (mismo precio y posición/texto) y las vincula al mismo `default` para evitar filas fantasma `Opcion_2`.
- **Compresión PDF clara (`webview_app/index.html`, `app.js`):** renombra "ZIP sin pérdida" a *"Sin pérdida · máxima fidelidad (PDF más pesado)"* vs *"Alta calidad · archivo ligero (PDF rápido)"*.
- **Blindaje para cartas desconocidas (`onboarding.py`, `webview_bridge.py`, `exporter/standalone_exporter.py`, `excel/importer.py`):**
  - Reconoce carpetas de página ocultas llamadas `Vuelta`, `Portada`, `Contraportada`, `Interior`, `Artboard N` y `Mesa de trabajo N`.
  - Mapea `Coctelería` a `bebidas` y excluye carpetas de respaldo/copias/entregas para no crear sucursales falsas.
  - Cierra la fuga de caché (`_LINE_LAYOUT_CACHE` y caché de página) que permitía reutilizar un render con Arial de un JPG de revisión dentro de un PDF de imprenta estricto.
  - Soporta Excels simples de 2 columnas (`Producto | Precio`, con o sin encabezado) y reporta fórmulas sin valor cacheado como `formula_sin_valor`.

---

## 1.13.11 — 2026-12-01 · Vista previa de salida en vivo (solo lectura) dentro del modal de Exportar

- **Modal de Exportar en 2 columnas (`webview_app/index.html`, `app.js`, `styles.css`):** agrega un panel derecho **Solo lectura** con vista previa en vivo de cómo sale la carta según el perfil de color ICC CMYK, lista de precios, alcance/páginas, sangría (*Extender bordes* o *Ya incluida en el arte* con zona de corte sombreada), líneas de corte, marcas de registro, info de página, guías punteadas opcionales de corte/sangrado y ficha de medidas en mm al instante.
- **Cobertura QA en Edge (`tools/qa_harness/scenarios/squad_c_ui_edge.py`, `tests/test_export_preview_v1_13_11.py`):** verifica el render del canvas y 0 recortes CSS en `1280×720`, `1366×768` y `1920×1080` en ambos modos de sangría.

---

## 1.13.10 — 2026-12-01 · Corrección de ligas movidas (escala de calibración, descripciones multilínea completas y protección de fotos)

- **Escala de calibración (`exporter/standalone_exporter.py`):** `_scale_manifest_calibration()` escala `_MANIFEST_CALIBRATION` (300 DPI) al factor real del `transform` de la capa y conserva `baseline_deltas` del grupo al mover `dx`/`dy`, evitando que los precios se disparen 3× hacia abajo en JPGs de revisión.
- **Movimiento limpio de platillos (`exporter/standalone_exporter.py`, `preview_engine.py`):** `_dish_ink_layout()` ahora engloba el bloque completo de cada platillo (título + todos sus renglones de descripción) y `_move_dish_with_price(..., safe_mode=True)` recorta por fila, transfiere solo tinta oscura y protege áreas fotográficas para no manchar ni cortar textos vecinos.
- **Oráculo `B3` endurecido (`tools/qa_harness/scenarios/squad_b_export.py`):** valida los 4 precios, su desplazamiento y espaciado exacto, conservación de tinta en platillos, cero manchas en fotos y genera recorte Antes | Después.

---

## 1.13.9 — 2026-12-01 · Opciones de preprensa PDF de imprenta (sangría, líneas de corte, marcas de registro, PDF/X OutputIntent, compresión y 1 PDF por página)

- **Motor PDF CMYK de imprenta (`exporter/standalone_exporter.py`):** soporte completo de sangría (`bleed_mm` 0–15 mm en modo *extender bordes* o *ya incluida en el maestro*), líneas de corte vectoriales (`0.25 pt` en color Registro CMYK apuntando al `TrimBox`), marcas de registro en 4 bordes, información de página/perfil, cajas estándar (`/MediaBox`, `/CropBox`, `/BleedBox`, `/TrimBox`), `/OutputIntents` (`/GTS_PDFX`) + `/Info` determinista, y compresión elegible **ZIP sin pérdida** vs **JPEG CMYK máxima calidad** (`/DCTDecode` con `/Decode` correcto verificado por PyMuPDF).
- **Conexión y UI de Exportar (`webview_bridge.py`, `webview_app/index.html`, `app.js`, `styles.css`):** bloque compacto *Preprensa PDF (imprenta)* en *Ajustes adicionales* con presets de 1 clic (*Sin marcas*, *Imprenta Offset 3 mm + líneas de corte*, *Imprenta completa*) y opción **1 PDF por página** conectada de punta a punta.

---

## 1.13.8 — 2026-12-01 · Correcciones de campo en oficina (Puebla/Teziutlán, Canilla/Original, Pag 3, guías horizontales y README.txt)

- **Importar carpeta con varias sucursales (`webview_bridge.py`, `onboarding.py`, `webview_app/app.js`):** detecta la sucursal desde la subcarpeta más profunda no-menú (p. ej. `Puebla/` y `Teziutlán/`) creando variantes separadas en vez de duplicar páginas (`1, 1, 2, 2`), normaliza acentos (`Teziutlan`/`Teziutlán`), muestra badge de sucursal en el lote y evita auto-aplicar un Excel único cuando hay varias sucursales.
- **Bug de *Canilla* al alternar `Original` (`webview_app/app.js`):** agrega revisión `sheetPriceRev` y `clearProofImageCache()` al guardar cualquier cambio de precio para que `Orig.` nunca devuelva una captura previa a editar la última fila de la página.
- **Estabilidad al editar rápido en Hoja de Cálculo (`webview_app/app.js`):** token de secuencia `sheetLoadSeq` en `loadMultiCategorySheet()`, parche de celdas por identidad (`product_price_id`) en vez de índice de fila, y desempate estable en `compareSheetRows()`.
- **Columna bloqueada (`webview_app/app.js`, `styles.css`):** encabezado renombrado de `B · Actual` a `B · Original`.
- **Guías horizontales en todos los productos (`preview_engine.py`, `webview_bridge.py`):** usa el ratio real de la página, distribuye una guía horizontal por renglón cuando falla la geometría/fuente (evitando colapsar todas al fondo) y limpia caché de guías/geometrías al recompilar.
- **Empaquetado (`scripts/build_portable_psf.py`):** renombra `LEEME_OFICINA.txt` a `README.txt` para el próximo `.zip`.

---

## 1.13.7 — 2026-12-01 · Fábrica QA Visual Fase 2 (20 workers) y 7 correcciones de blindaje, concurrencia y determinismo

- **Escudo de carpeta de maestros (`webview_bridge.py`):** `export_formats()` ahora bloquea en español no solo sobrescribir un archivo maestro, sino también exportar dentro de `masters_root` o la carpeta de cualquier archivo maestro registrado.
- **Concurrencia en vista previa (`webview_bridge.py`):** `render_preview()` mantiene el candado `_preview_connection()` alrededor del uso de `db_conn`, eliminando la carrera SQLite `bad parameter or other API misuse` bajo múltiples hilos simultáneos.
- **Errores limpios y validación (`webview_bridge.py`, `blueprint/tokens.py`):** `_friendly_error()` traduce `FileNotFoundError`, `KeyError` y errores técnicos de tipo/atributo a español sin filtrar rutas internas; `apply_cell_updates()` valida el formato completo del payload y rechaza precios negativos; `extract_price_tokens()` ignora entradas no-texto en lugar de lanzar `TypeError`.
- **UI exportación y Hoja de Cálculo (`webview_app/app.js`, `webview_app/styles.css`):** oculta `#exportProgressBox` al fallar exportación y evita el traslape entre las pestañas de menú (`#menuPills`) y la barra de herramientas de Hoja de Cálculo en pantallas `1366×768` / `1280×720`.
- **Determinismo JPG entre procesos (`exporter/icc_profiles.py`):** normaliza el `DateTimeNumber` y Profile ID del perfil sRGB generado para que el SHA-256 de los JPG exportados sea idéntico entre ejecuciones separadas.
- **Fábrica QA Visual Fase 2 (`tools/qa_harness/scenarios/` + `run_qa_factory.py`, solo desarrollo):** 5 escuadrones (20 workers en paralelo) con reporte visual consolidado y JSON.

---

## 1.13.6 — 2026-11-30 · Arnés QA Visual Fase 1 (Edge/Playwright) y corrección de escala 300 DPI en ligas guardadas

- **Escala 300 DPI en ligas (`onboarding.py`, `exporter/standalone_exporter.py`, `webview_bridge.py`):** guarda `fullres_scale_from_preview` en el manifest 300 DPI (`fullres_v3`) y escala `dx`, `dy`, `spacing`, `baseline_deltas` y `pair_offsets` de `price_link_groups` al espacio 300 DPI (evitando que los precios se aplasten y que `_move_dish_with_price` mueva/manche platillos y fotos al exportar con ligas).
- **Fábrica QA Visual Fase 1 (`tools/qa_harness/`, solo desarrollo):** arnés visual en Microsoft Edge headless (`bridge_harness.py`), 5 oráculos deterministas (`oracles.py`) y corredor con reporte + capturas PNG (`run_phase1_qa.py`).

---

## 1.13.5 — 2026-11-30 · Evitar fusión accidental de proyectos distintos con mismo prefijo de nombre

- **Onboarding (`onboarding.py`):** `_derive_brand_code()` ahora solo reutiliza una marca existente cuando coincide su código o nombre exacto; si dos proyectos distintos comparten las primeras 8 letras (p. ej. dos archivos `Sin título - ...`), genera un código único en lugar de mezclar ambas cartas en el mismo proyecto.

---

## 1.13.4 — 2026-11-30 · Soporte completo de fuentes variables (fvar), refresco en vivo de fuentes y borrado permanente de proyectos

- **Fuentes variables OpenType (`inspector/fonts_check.py`, `engines/standalone_renderer.py`, `exporter/standalone_exporter.py`):** lee la tabla `fvar` de fuentes variables (p. ej. `WorkSans-VariableFont_wght.ttf`, `Montserrat-VariableFont_wght.ttf`) para exponer todas sus variaciones (`Thin`, `ExtraLight`, `Light`, `Regular`, `Medium`, `SemiBold`, `Bold`, `ExtraBold`, `Black` + cursivas) y aplicar `set_variation_by_axes()` al renderizar en vista previa y exportación 0-PSD.
- **Detección en vivo al instalar fuentes (`fonts_check.py`, `standalone_exporter.py`, `overflow_check.py`, `preview_engine.py`, `webview_app/app.js`):** invalida cachés al cambiar directorios/registro de fuentes de Windows y re-escanea automáticamente al volver a la ventana de AutoCarta sin tener que reiniciar.
- **Borrado permanente de proyectos (`webview_bridge.py`):** `delete_brand` y `delete_template` sincronizan el checkpoint de sesión (`_session_start.sqlite`) para que un proyecto eliminado explícitamente nunca resucite si luego se elige "Descartar cambios" al cerrar.

---

## 1.13.3 — 2026-11-30 · Corrección crítica de vista previa rápida, exportación con ligas, categorías genéricas y modal Exportar

- **Vista previa en vivo (`preview_engine.py`):** al editar un precio dentro de una columna multiprecio en `fast_path`, solo se copia la banda vertical del renglón editado (ya no sobrescribe con fondo vacío los demás precios de la misma capa) y conserva el rectángulo completo en caché.
- **Exportación 0-PSD con ligas y página individual (`exporter/standalone_exporter.py`, `onboarding.py`, `webview_bridge.py`):** `_move_dish_with_price` solo borra y reestampa filas realmente desplazadas (nunca todo el bloque ni fotos de fondo cuando solo se movió un precio en X, eliminando manchas/cortes en Comidas Pág. 1); al exportar una sola página de un TIFF multipágina, se conservan todos los grupos `Pag N` del maestro en `all_page_roots` y se renueva la caché 300 DPI (`fullres_v2`) para que nunca se encime otra página visible.
- **Categorías y modal Exportar (`onboarding.py`, `webview_bridge.py`, `webview_app/app.js`, `styles.css`):** carpetas genéricas de Photoshop como `Nuevo` ya no parten una página (p. ej. Pág. 13 Bebidas) en dos categorías; `<details class="export-advanced">` usa `flex-shrink: 0` y `overflow: visible` al abrirse para que no se corte el texto.

---

## 1.13.2 — 2026-11-30 · Endurecimiento pre-presentación tras auditoría empírica con 5 subagentes

- **Importador Excel (`excel/importer.py`):** evita crash `IntegrityError` cuando un Excel repite el mismo platillo (prevalece la última fila y la duplicada queda registrada en el reporte) y reconoce precios guardados como texto con formato (`$125.50`, `14€`, `$120 IND`, `1,250`) en lugar de descartarlos silenciosamente.
- **Puente e interfaz (`webview_bridge.py`, `webview_app/app.js`):** traduce errores técnicos (`BadZipFile`, `PermissionError`, `InvalidOperation`, SQLite) a mensajes claros en español, valida `price_cents` no numérico en `apply_cell_updates`, escapa HTML en página/mensaje de auditoría y agrega guarda anti doble-clic en `runExport()`.
- **Motor de precios y matching (`blueprint/tokens.py`, `blueprint/matcher.py`, `pricing/rounding.py`):** búsqueda binaria O(log N) en `_line_of` (elimina cuello cuadrático), ignora negativos sueltos (`-50`) en columnas de precio, valida `NaN`/`Infinity`/`None` con `ValueError` limpio en `round_price` y protege `_price_signal` ante `amount=None` o numérico.

---

## 1.13.1 — 2026-11-29 · Suite de pruebas de propiedades y corrección de 9 bugs reales en exportación, geometría, seguridad y ortografía

- **Pruebas de propiedades (`tests/test_prop_*.py`):** 5 nuevas suites deterministas (más de 1,800 casos adversariales generados) que cubren cada familia de bugs corregidos desde `v1.2.0` hasta `v1.13.0`: precios/redondeo/desbordes/gramaje/Excel, unificación bilingüe/ortografía/onboarding, geometría/guías/ligas/visibilidad, manifests huérfanos/cachés/seguridad/licencias y exportación 0-PSD/PDF CMYK/contrato UI.
- **Exportación multihilo y geometría (`exporter/standalone_exporter.py`, `exporter/icc_profiles.py`):** elimina carrera de memoria en `_SEG_BBOX_CACHE` (validando identidad del array con `weakref` en lugar de solo `id()`) y protege transformadas LittleCMS concurrentes con lock dedicado (0 diferencias de píxeles entre 1 y varios hilos); corrige `_run_at()` en párrafos vacíos (`from == to`) para que `SpaceBefore` posterior nunca desplace líneas anteriores.
- **Validador PDF CMYK (`exporter/post_validator.py`):** rechaza PDFs truncados o silenciosamente reparados por PyMuPDF exigiendo `%PDF-`, `startxref`, `%%EOF` final válido y `not doc.is_repaired`.
- **Seguridad y rutas (`safety.py`, `webview_bridge.py`):** revalida `isfile` al leer la caché de Photoshop; `assert_safe_write_path()` bloquea hardlinks/symlinks hacia maestros; `_slug()` y `_sanitize_filename()` neutralizan traversal (`..`), unidades de disco, nombres reservados de Windows (`CON`, `NUL`, `COM1`…) y longitudes extremas.
- **Onboarding y ortografía (`onboarding.py`, `spellcheck.py`):** protege prefijos de lista como `COPA DE:` frente a `_strip_price_labels()` (conservando `COPA DE JAMAICA`) y filtra singulares/plurales y cognados (`CHILAQUIL` ↔ `CHILAQUILES`) en todas las rutas de sugerencias.

---

## 1.13.0 — 2026-11-29 · Aceleración masiva de arranque, auditoría, fuentes, vista previa y exportación 0-PSD

- **Inspector y Revisor de carta (`inspector/tiff_psd_inspector.py`, `globals_link.py`, `card_audit.py`, `webview_bridge.py`):** caché atómica RAM+disco para `inspect_file` (con copias profundas aisladas), modo `include_linked=False` que evita escanear objetos inteligentes en Revisor/Textos repetidos, búfer de lectura de 1 MB, parser EngineData optimizado e inspección en paralelo multi-hilo manteniendo orden determinista.
- **Fuentes y desbordes (`inspector/fonts_check.py`, `overflow_check.py`):** índice persistente de fuentes de Windows en `%LOCALAPPDATA%\AutoCarta\cache` invalidado por firma de directorios, caché por manifiesto individual y atajo temprano para precios sin cambio.
- **Exportación 0-PSD y validador PDF CMYK (`exporter/post_validator.py`, `exporter/standalone_exporter.py`, `onboarding.py`):** `validate_pdf_cmyk` inspecciona metadatos y streams XObject directamente sin recodificar páginas CMYK a PNG; `build_fullres_export_manifest` reutiliza caché válida y renderiza páginas en paralelo; `standalone_exporter` exporta páginas en paralelo con paridad byte a byte.
- **Arranque, miniaturas, vista previa e interfaz (`safety.py`, `webview_bridge.py`, `preview_engine.py`, `webview_app/app.js`):** caché persistente de escaneo Photoshop portable (6 h) y llamada única en `get_bootstrap`, caché en disco de miniaturas (`compiled/_thumbs`) y fondos de vista previa escalados (`%LOCALAPPDATA%\AutoCarta\cache\preview_bg_v1`), caché en memoria para `get_page_link_groups`, `list_sheet_rows` sin reconexión redundante y cargas concurrentes con `Promise.all` en la interfaz.

---

## 1.12.2 — 2026-11-29 · Evita colisión de manifests huérfanos en `get_bootstrap` y `_find_manifest`

- **Resolución segura de plantillas compiladas (`webview_bridge.py`):** `get_bootstrap` y `_find_manifest` ahora priorizan la ruta declarada en `metadata_json.compiled_manifest` y coincidencia por nombre antes de emparejar por `template.id`, además de sincronizar `variant_id` si cambió. Esto impide que carpetas huérfanas en `compiled/` (de marcas o plantillas borradas que compartían un `id` antiguo, como ocurría con `Carta Bebidas 2027 Zacatlán-MVP.tif`) secuestren el conteo de páginas o la vista previa de una carta recién importada.
- **Pruebas (`tests/test_ux_fixes_v1113.py`, `tests/test_unify_variants_backend.py`):** nueva prueba de regresión contra manifests huérfanos con `template.id` repetido; la prueba sobre la copia local de `MIVIEJOP comidas` ahora se omite limpiamente cuando esa base ya fue unificada.

---

## 1.12.1 — 2026-11-27 · Guías horizontales reales por renglón en Vista Previa y Hoja de Cálculo

- **Guías horizontales (`preview_engine.py`, `webview_app/app.js`, `styles.css`):** `get_page_guides` calcula la línea base tipográfica real de cada renglón en capas multilínea (incluso sin calibración guardada) y expone `y_norm` junto a `baseline_norm`; la Vista Previa y la vista previa de la Hoja de Cálculo ahora dibujan las guías horizontales en cian limpio (como las verticales) sin duplicar líneas en la misma altura.

---

## 1.12.0 — 2026-11-27 · Emparejamiento bilingüe inteligente, buscador en Unificar, textos/legales repetidos, Revisor con edición libre y recorrido en página, porcentajes desde precio inicial y cero falsos desbordes

- **Unificar idioma por palabras/traducciones + remapeo de opciones secundarias (`db/unify_variants.py`, `webview_app/index.html`, `styles.css`, `app.js`):** glosario culinario EN↔ES, normalización de raíces (`poblano`/`poblanas`, `tlayoyos`, `chalupas`, `cuetzalan`), asignación óptima 2-opt por página (evita cruces como `TLAYOYOS` ↔ `CHALUPAS`), remapeo automático de `price_label` secundario (`opcion_2` → `paquete` en `Spaghetti XEX` ↔ `Espagueti XEX`), flecha `→` centrada con el desplegable, barra de búsqueda en la lista, lupa buscadora de destino por fila y badge del menú activo.
- **Hoja de Cálculo estilo Excel (`webview_bridge.py`, `webview_app/app.js`):** los porcentajes (`+20%`, `+30%`, `+0%`) ahora se calculan sobre el precio original (`B · Actual`) sin apilarse (`+20%` seguido de `+30%` deja `+30%`, no `+56%`); al seleccionar una columna o varias celdas y empezar a teclear, el valor va directo a la barra `fx` para aplicarse a toda la selección (no solo a la 1ª celda); campos de precio bloquean letras (solo números; fórmulas con `=` siguen permitidas en la Hoja).
- **Textos repetitivos y legales (`globals_link.py`, `webview_bridge.py`, `index.html`, `styles.css`, `app.js`):** nueva pestaña **«Textos y legales»** dentro de *Precios y textos repetidos* para editar una sola vez textos repetidos en varias páginas (como `+$X hazlo paquete` o legales al pie de MVP) y aplicarlos al exportar en Photoshop respetando visibilidad de capas.
- **Revisor de carta mejorado (`webview_app/index.html`, `styles.css`, `app.js`):** botón **«Editar a mano»** en cada alerta de texto para escribir libremente la corrección deseada, y botón **«Ver en página»** con barra flotante (`← Anterior` / `Siguiente →` / `Volver al Revisor`) para revisar error por error sobre la Vista Previa sin perder la sesión ni regresar a Hoja de Cálculo.
- **Ortografía, desbordes y prefijos de lista (`spellcheck.py`, `overflow_check.py`, `onboarding.py`):** agrega vocabulario regional (`azteca`, `gordita`, etc.) y evita sugerir inflexiones/cognados del catálogo (`AZTECA` → `AZTEC`, `GORDITA` ↔ `GORDITAS`); los precios sin cambios o sin crecimiento ya no marcan falso «Desborde» (p. ej. Bebidas MVC Pag 13); líneas de introducción como `JARRA (2 L) DE:` dejan de robar precios y prefijan automáticamente sus sub-bebidas.

---

## 1.11.1 — 2026-11-27 · Secciones agrupadas por bloque/columna, cajas con flecha X-Y abajo-izquierda, selección 1 columna × 1 página, Unificar explicado y ortografía «a caballo»

- **Secciones sin intercalar (`webview_bridge.py`, `webview_app/app.js`):** `_order_page_slots` agrupa los platillos por sección respetando bandas horizontales y orden izquierda → derecha en cartas multicolumna (ej. `SPECIAL BURGER` → `SPECIAL DRINKS` → `SPECIAL DESERTS`), evitando encabezados repetidos por fila.
- **Cajas de Vista Previa + flecha de mover X-Y (`webview_app/app.js`, `styles.css`, `index.html`):** selección con borde punteado blanco de alto contraste y 4 puntos circulares en las esquinas; hacer clic sobre la caja solo selecciona, y mover en X/Y ocurre únicamente al mantener presionada la flecha circular de 4 direcciones abajo a la izquierda.
- **Modal «Emparejar platillos en otro idioma» más claro (`webview_app/index.html`, `styles.css`, `app.js`):** explicación directa en español con ejemplo visual Antes → Después, aclaración de que el diseño/texto original no se toca y etiquetas comprensibles para las dos cartas.
- **Hoja de Cálculo: 1 columna y 1 página (`webview_app/index.html`, `styles.css`, `app.js`):** cada barra separadora de página ahora tiene celdas clicables alineadas a cada columna (`selectSheetPageColumn`) para seleccionar solo esa columna en esa página, además de un selector rápido de página (`#sheetPageFilter`) junto a los filtros.
- **Ortografía sin falsos positivos multi-palabra (`spellcheck.py`):** `_catalog_key` tokeniza el catálogo en palabras sueltas (evitando que `"A CABALLO"` o `"DE MARACUYÁ"` se auto-marquen contra su propio nombre) y suma vocabulario culinario común (`caballo`, `maracuyá`, `leña`, `carbón`, `montado`, etc.).

---

## 1.11.0 — 2026-11-26 · Fluidez a 60 FPS en Hoja y Vista Previa, caché granular <2 ms y 12/12 cartas PSD externas sin fantasmas

- **Detección universal en 12/12 cartas PSD externas (`blueprint/tokens.py`, `blueprint/matcher.py`, `onboarding.py`):** fusiona precios con centavos en capas separadas (`$8` + `.50`), reconoce platillos sin negrita (`WorkSans-Regular`), respeta tarjetas/bloques para evitar desfases, detecta secciones por tipografía relativa (`37/37`), elimina `70 → 0` platillos fantasma (logos, horarios, contacto, cargos mínimos y relleno) y deja de mutilar `DOUBLE` en nombres como `DOUBLE CHEESE / DOUBLE BURGER`; logra `169/169` precios y `137/137` platillos en el corpus externo sin regresiones en MVC/MVP.
- **Exportación Photoshop compatible con PSDs de Canva (`engines/jsx/batch_update.jsx`):** `resolveContainersAndLeaf` recorre todos los grupos hermanos con el mismo nombre (p. ej. múltiples carpetas `"Group"`) en orden determinista bottom-to-top; verificado en Adobe Photoshop 2024 real (`verification.ok=true`, `0` cambios de visibilidad, `0` caídas a `MyriadPro-Regular`).
- **Backend rápido y caché granular de Vista Previa (`db/schema.py`, `db/repository.py`, `webview_bridge.py`, `preview_engine.py`):** esquema SQLite memoizado por proceso, `edit_cell(..., light=True)` en `0.46–3.25 ms`, `apply_cell_updates` para fórmulas en 1 sola transacción reversible con 1 `Ctrl+Z`, caché de imagen JPEG final (`1.5–2.0 ms` en hit sin cambios), `Orig.` inmutable (`1.16–1.43 ms`) e invalidación por página/variante con recomposición local (`15.7–19.9 ms` editar + refrescar).
- **Hoja de Cálculo, resize, animaciones y Vista Previa a 60 FPS (`webview_app/index.html`, `styles.css`, `app.js`):** edición optimista in-place en Hoja (`~10 ms` sin reconstruir la tabla ni 2º rebuild por desbordamientos), `<colgroup>` + `requestAnimationFrame` en resize de columnas/filas/divisores (persistiendo `localStorage` solo al soltar), adiós al filtro SVG Goo y `backdrop-filter: blur` sobre el canvas, zoom al cursor GPU (`translate3d`) con `Ctrl+Rueda`/pinza y `Alt+Rueda`, swap atómico con `img.decode()`, caché cliente de `Orig.` y encuadre estable en Modo Mover.

---

## 1.10.0 — 2026-11-26 · Botón «Unificar idioma» en Hoja de Cálculo + detección exacta de trípticos PSD sin nombres de logo

- **«Unificar idioma» en Hoja de Cálculo (`db/unify_variants.py`, `webview_bridge.py`, `index.html`, `styles.css`, `app.js`):** nuevo botón y modal limpio para unir en una sola fila platillos de cartas en otro idioma (p. ej. `Inglés` ↔ `U.G`/`U.P`/`Zacatlán`) mediante emparejamiento geométrico offline por página, posición vertical, columna, gramaje, precio base y palabras cognadas, con ajuste manual en 1 clic, protección contra destinos repetidos y preservando intacto el texto en inglés de la carta original.
- **Reconocimiento exacto de plantillas PSD externas / trípticos (`onboarding.py`):** excluye logos y marcas (como `GRAPHICS FAMILY`) de los nombres de platillos y valida fila/columna en capas multilínea de otros grupos (respetando columnas solapadas de MVC/MVP); el tríptico `Elegant-Trifold-Menu-Design-for-Restaurant` ahora reconoce `16/16` platillos y precios reales sin nombres fantasma.
- **Robustez de metadatos en `_find_manifest` (`webview_bridge.py`):** lectura segura de `variant_id` en diccionarios sintéticos y filas SQLite.

---

## 1.9.2 — 2026-11-26 · Selección rápida por página/columna, botón % directo, Espacio sin fugas a fx y Ctrl+Z fiable en Hoja de Cálculo

- **Selección tipo Excel en Hoja de Cálculo (`app.js`, `styles.css`):** clic en cualquier separador **`Pag X`** selecciona toda la página (Shift+clic amplía); clic en cualquier encabezado de variante (**`C · U.G`**, **`D · U.P`**, **`E · Inglés`**, **`F · Zacatlán`**) selecciona toda esa columna (Shift+clic selecciona varias columnas).
- **Botón `% Porcentaje` (y `+` / `-`) sin estorbos (`app.js`):** al pulsar `%` inserta `+%` con el cursor justo en medio para escribir el número directo (`15` → `+15%`, `-8` → `-8%`); igual para `+` y `-`.
- **Espacio en Vista Previa de Hoja sin ensuciar `fx` (`app.js`):** al mantener Espacio sobre el panel de vista previa se quita el foco de `fx` y se mueve el lienzo sin meter espacios en la barra de fórmulas.
- **`Ctrl+Z` / `Ctrl+Y` en Hoja de Cálculo (`app.js`):** tras aplicar una fórmula o lote se libera el foco de `fx` y `Ctrl+Z` / `Ctrl+Y` revierten/rehacen el lote inmediatamente incluso si el foco seguía en la barra de fórmulas sin texto pendiente.

---

## 1.9.1 — 2026-11-26 · Blindaje definitivo de manifiestos en disco (precios en lote en U.G), limpieza de duplicados y zoom/pan/paginador en la Vista Previa de la Hoja

- **Blindaje estructural de `manifest.json` en disco (`webview_bridge.py`, `preview_engine.py`, `standalone_exporter.py`):** al detectar un manifiesto huérfano o con `template.id` / `variant_id` desfasado tras restaurar un respaldo, ahora se reescribe atómicamente en disco (`os.replace`) al iniciar (`get_bootstrap`) y al abrir (`_find_manifest`), y tanto Vista Previa como Exportación 0-PSD siempre usan los IDs reales de SQLite como fuente de verdad. Con esto los cambios de precios en lote en `U.G` se reflejan al instante en vista previa y exportación.
- **Deduplicación segura de platillos con secciones basura (`autocarta/db/dedupe.py`):** fusiona de forma transaccional e idempotente los 6 duplicados heredados (`Muffin tradicional`, `Hot cakes`, `Muffin de chocolate`, `Panadería tradicional`, `Panadería gourmet` y `Espagueti XEX`) conservando todos los precios, slots e historial en una sola fila con las 4 variantes.
- **Columna `U.G` sin saltos a `Zacatlán` + botón «Aplicar» en barra de fórmulas (`index.html`, `app.js`):** cuando seleccionas una columna de variante (`U.G`), la vista previa nunca salta a otra variante si una fila no tiene vínculo en `U.G`; además la barra de fórmulas suma un botón claro **Aplicar** y garantiza refresco inmediato tras cualquier cambio en lote.
- **Vista Previa completa dentro de la Hoja de Cálculo (`index.html`, `styles.css`, `app.js`):** ahora incluye zoom (`Alt+Rueda`, `-`/`100%`/`+`), pan arrastrando en GPU, paginador `< Pag N >`, botón `Orig.`, `Guías` y divisor vertical arrastrable persistente.

---

## 1.9.0 — 2026-11-26 · Arranque < 1 s, Hoja de Cálculo ordenada con Vista Previa en vivo, Enlazados en popup por variante y modo mover fluido con Ctrl+Z real

- **Hoja de Cálculo ordenada por página real (`onboarding.py`, `webview_bridge.py`, `app.js`):** rechaza grupos de capas con precios como nombre de sección, ordena siempre numéricamente (`Pag 1 → Pag 2 → ... → Pag 10` + `visual_order`) y agrupa por página real.
- **«Enlazados» filtrado a la variante activa en popup limpio (`globals_link.py`, `index.html`, `styles.css`, `app.js`):** deja de mezclar variantes distintas y muestra un modal compacto sin muros de nombres `.tif`/`.psb`.
- **DPI real del archivo maestro (`webview_bridge.py`, `app.js`):** muestra el DPI real del maestro (`300 DPI`) y modo de color reales en `#pageSpecsLabel` en lugar del `109 DPI` de la miniatura de vista previa.
- **Modo edición/mover precios en Vista Previa arreglado y fluido a 60 FPS (`links_model.py`, `preview_engine.py`, `webview_bridge.py`, `photoshop_exporter.py`, `standalone_exporter.py`, `app.js`, `index.html`, `styles.css`):** historial `Ctrl+Z` / `Ctrl+Y` propio para posiciones (con botones Deshacer/Rehacer en el HUD), arrastre GPU con `translate3d` + `requestAnimationFrame`, caché de página en `preview_engine` (-37% a -46% por render), selección compuesta `(group_id, slot_id)`, flechas en modo «Bloque completo», «Restaurar bloque» ante cualquier cambio, exclusión de capas ocultas, espaciado esparso unificado, guías calibradas y `layout_moves` conectados a Photoshop editable.
- **Vista Previa en vivo acoplable dentro de la Hoja de Cálculo (`index.html`, `styles.css`, `app.js`):** panel lateral derecho colapsable (`#btnToggleSheetPreview`) que sigue la celda y variante enfocadas, se actualiza al instante tras editar con debounce y sin parpadeos, y consume 0 renders cuando está oculto.
- **Optimización de arranque en 2 rondas (`desktop_main.py`, `webview_app/__init__.py`, `webview_bridge.py`, `doctor.py`, `safety.py`):** imports perezosos en el puente (`192.7 → 9.8 ms`), cachés de manifiestos/miniaturas y Doctor sin WMI (`get_bootstrap`: `528.0 → 57.2 ms`), precarga en paralelo de Edge y fingerprint MOTW; `Crear → bootstrap` bajó de `1,824.4 ms` a **`971.2 ms`** (-46.8%).

---

## 1.8.3 — 2026-11-26 · Corrige bloqueo en «Iniciando AutoCarta…» al abrir proyectos con platillos

- **Arreglo en `renderPreviewTable()` (`app.js`):** corrige reasignación ilegal sobre `const pageRows` (`TypeError: Assignment to constant variable`) que rompía `openProjectFromHome()` antes de reemplazar el encabezado «Iniciando AutoCarta…» y renderizar la vista previa al abrir proyectos con páginas compiladas.
- **Protección contra cuelgues silenciosos al iniciar (`app.js`):** añade guardia de arranque único (`startInitialBootstrap()`), captura de errores en `openProjectFromHome()` y listeners globales `error` / `unhandledrejection` para mostrar un aviso claro en español y quitar el estado de carga si ocurre un fallo inesperado.

---

## 1.8.2 — 2026-11-25 · Recuperación automática de vistas compiladas tras restaurar checkpoint / reimportar (sin perder cartas U.G)

- **Revinculación segura de manifiestos huérfanos (`webview_bridge.py`):** si un `manifest.json` en `compiled/` quedó con un `template.id` huérfano tras borrar/reimportar y luego restaurar un checkpoint de SQLite (como ocurrió con las 4 cartas `U.G` de Mi Viejo Pueblito), `get_bootstrap()` y `_find_manifest()` ahora lo revinculan de forma segura por nombre de archivo exacto siempre que el ID viejo no pertenezca a otra plantilla activa, restaurando las 4 cartas de `U.G` al instante sin recompilar.

---

## 1.8.1 — 2026-11-25 · Vista previa estable tras importar y modales recuperables sin desenfoque en WebView2

- **Carga de vista previa a prueba de respuestas viejas (`app.js`):** descarta páginas y contexto obsoletos para que una importación o cambio rápido no borre la carta recién cargada; selecciona automáticamente la variante y el menú que sí tienen plantilla.
- **Modales sin congelamiento (`app.js`, `styles.css`):** elimina el desenfoque y la animación de entrada de los fondos modales, permite cerrar con clic fuera o Escape cuando no hay escritura, y recupera el cierre si falla el armado del asistente.
- **Selectores nativos seguros (`app.js`, `webview_bridge.py`):** oculta el modal antes de abrir el selector, lo restaura al terminar, muestra la ventana y serializa los diálogos para evitar que queden detrás del fondo borroso.

---

## 1.8.0 — 2026-11-25 · Blindaje comercial pre-venta: licencias Ed25519 v2 obligatorias, candado de instancia única, escape Excel y rollback seguro + prueba en blanco del ZIP

- **Licencias Ed25519 v2 obligatorias (`licensing.py`):** desactiva por defecto las claves heredadas v1 (`_ALLOW_V1 = False`), rechazando claves HMAC falsificables (`AC-PERM-...`) y exigiendo firma asimétrica Ed25519 (`AC2-...`).
- **Candado de instancia única por carpeta (`safety.py`, `desktop_main.py`):** bloqueo a nivel de sistema operativo (`data/.autocarta.lock` con `msvcrt.locking`, liberación automática incluso si se cierra de golpe) que impide abrir dos ventanas simultáneas sobre la misma base de datos y muestra aviso claro en español.
- **Protección contra inyección de fórmulas en Excel (`onboarding.py`):** escapa automáticamente textos que empiecen con `=`, `+`, `-`, `@`, `\t` o `\r` al exportar hojas `.xlsx`, manteniendo los precios como números reales.
- **Rollback seguro sin pisar cambios posteriores (`db/repository.py`):** `rollback_batch` ahora valida dentro de `BEGIN IMMEDIATE` que cada precio siga en el estado `after_state` del lote antes de revertirlo; si existen cambios más nuevos lanza `RollbackConflictError` sin tocar la base (salvo `force=True` explícito).
- **Prueba en blanco tipo PC nueva y barrido MVP:** validado `AutoCarta_v1.8.0_2026-11-25.zip` descomprimido en carpeta limpia (runtime PSF firmado → importar carta → editar precio/gramaje → exportar JPG + PDF CMYK) y barrido integral de las 17 cartas de Mi Viejo Pueblito.

---

## 1.7.1 — 2026-11-25 · Correcciones en vivo: variantes separadas sin 4× Pag 1, rectángulos de vista previa alineados, ortografía sin falsos positivos y botón `Pag N` en Hoja de cálculo

- **Variantes separadas en la barra superior (`app.js`, `webview_bridge.py`):** `pickTemplatesForContext` y `_page_map` ahora filtran siempre por `variant_id` activo (`U.G`, `U.P`, `Inglés`, `Zacatlán`) en lugar de mezclar las 4 variantes en 4 botones `Pag 1` ni filtrar `Bebidas Zacatlán` (`Pag 11` vacía) dentro de `U.G`. Al cambiar de variante arriba, la vista previa salta de inmediato a las cartas de esa variante (conservando la página equivalente si existe) o muestra un aviso claro si esa variante no tiene carta importada para ese menú.
- **Rectángulos de vista previa alineados (`webview_bridge.py`, `preview_engine.py`, `links_model.py`, `app.js`):** `_serialize_link_payload` ahora normaliza contra las dimensiones reales de la página compilada (`background_info`, p. ej. `969×1400`) en vez de un `manifest` desfasado (`1107×1600`), y en capas integradas de MVP (*Plato de fruta*, *Bowl de fruta*, *Jugos naturales*) mantiene cada caja dentro de su columna real sin estirarla hasta el borde izquierdo (`x=0`).
- **Ortografía sin falsos positivos (`spellcheck.py`):** agrega `fruta`, `huerto`, vocabulario gastronómico regional (`chilacos`, `tlayoyos`, `tortita`, `clara`, `mezcalina`, `jocotepec`, `sinfonía`, `paraíso`, `súper`, `francés`) y menú en inglés (`cheese`, `cream`, `salad`, `special`, etc.), retira typos infiltrados en el diccionario (`sinfoniq`, `strudell`, `obeja`, `macciato`) y corrige la preferencia de acentos (0 falsos positivos en los 453 platillos reales; conserva los 4 errores reales).
- **Salto directo desde Hoja de cálculo (`app.js`, `styles.css`):** agrega un botón clickeable **`Pag N`** a la izquierda del platillo en la columna A que cambia a la vista previa en la carta, variante y página exactas de ese platillo y lo deja seleccionado automáticamente.

---

## 1.7.0 — 2026-11-25 · Bloque A+B de auditoría: Excel multicanal, gramaje preciso, precios ajustados a caja, candado de fuentes, .ai/1-página y ZIP portable comercial determinista

- **Sincronizar Excel multicanal y 1-a-1 global (`excel_sync.py`, `blueprint/matcher.py`):** filtra por variante/sucursal sin cruzar ciudades ni U.G/U.P, busca equivalentes únicos en otros canales de la misma sucursal (elimina los 51 falsos "Nuevos" y 24 falsos "Sobran"), resuelve emparejamientos 1-a-1 por mejor puntaje global enviando empates a revisión, guarda respaldo bilingüe controlado y abre `diff_excel_vs_catalog` en SQLite solo lectura (`mode=ro`).
- **Gramaje editable más fino y aislado (`portion_edit.py`):** detecta paréntesis compuestos (`(1 pza. / 220 ml)`, `(200 ml / 45 ml de alcohol)`, `(2 pzas. de huevo)`), fracciones (`1/2 lt`, `1 1/2 l`, `½`), unidades pegadas (`250ml`), rangos compartidos (`250-350 ml`) y unidades reales (`Pcs`, `guests`, `orden`), aísla estrictamente bloques multi-platillo (*Club sándwich/Montecristo*, *Jugos/Paraíso*), marca contextos ambiguos y exige visibilidad real (Regla 1).
- **Precios que se ajustan sin salirse de su caja + bloqueo por desborde (`standalone_exporter.py`, `overflow_check.py`, `webview_bridge.py`):** calcula `fit_ratio` compartido entre `render_layer` y `_price_layer_geometry` cuando un precio editado crece más allá de su caja (sin tocar precios cortos o sin cambios) y bloquea la exportación si tras el ajuste sigue sin caber de forma legible.
- **Candado fail-closed de fuentes (`webview_bridge.py`):** si falla el detector de fuentes instaladas, `_collect_missing_fonts` ahora registra el error y marca las fuentes requeridas como faltantes (`blocked=True`, `can_export=False`) en vez de dejar pasar a ciegas.
- **Inspector `.ai` unificado + compilado nativo inicial de 1 página (`onboarding.py`, `illustrator_bridge.py`):** `onboarding.inspect_file` enruta `.ai` al motor de Illustrator sin fabricar `ArialMT` ni cajas `100..900` falsas cuando faltan métricas reales; los PSD/PSB de una sola página compilan nativo automáticamente desde la importación inicial con fallback seguro.
- **Paquete `.zip` portable comercial limpio, determinista y compuerta actualizada (`build_portable_psf.py`, `build_portable.py`, `update_local_app.py`, `check_determinism.py`, `post_validator.py`, `_baseline_snapshot.json`):** retira PyInstaller del paquete, compila `.pyc` con `stripdir` y `CHECKED_HASH` sin rutas locales, publica `AutoCarta_v<VERSION>_<fecha>.zip` atómicamente con `VERSION.txt` exacto, exige runtime PSF firmado + `python3*.dll` + Edge WebView2 y actualiza `_baseline_snapshot.json` y rutas a `01_AUTOCARTA_APP` / `02_CARTAS`.

---

## 1.6.8 — 2026-11-25 · Conversión profesional RGB → CMYK (LittleCMS2 + BPC) al exportar PDF/TIFF de imprenta

- **Exportación CMYK real desde cualquier carta RGB (`standalone_exporter.py`):** al exportar PDF de imprenta (`_imprenta_CMYK.pdf`), TIFF plano CMYK o JPG de revisión desde maestros RGB (`Adobe RGB (1998)` / `sRGB` como MVP Comidas U.G o *Free Italian*), el motor convierte ahora automáticamente en un solo paso vía `icc_profiles.rgb_to_cmyk` (**LittleCMS2 + Black Point Compensation**) al perfil de imprenta elegido (`Coated FOGRA39`, `US Web Coated (SWOP) v2`, `Japan Web Coated`), usando caché separada para no alterar el RGB vivo de la **Vista previa**.

---

## 1.6.7 — 2026-11-25 · RGB nativo desde la importación inicial + compilado nativo en cartas de 1 sola página (`Página 1`)

- **Cero lavado RGB en el respaldo inicial (`onboarding.py`):** `_load_preview_composite`, `_psd_embedded_thumbnail`, `_native_render_fallback_composite` y `_save_preview_cmyk_tif` conservan ahora el modo `RGB` nativo con su perfil ICC original en lugar de convertir con Pillow a `CMYK/FOGRA39`, y escriben el `color_mode` real en el `manifest.json` inicial.
- **Compilado nativo en cartas de 1 sola página (`template_compiler.py`, `native_compositor.py`):** soporta documentos sin carpetas `Pag 1 / Pag 2` (modo `single_page` y portadas con `0` precios, como *Menu 3 A4 01.psd*, *Free Italian* y *Elegant Trifold*) sin lanzar `ValueError: pagina no encontrada: Página 1`, preservando color vivo y ocultando limpiamente capas de precio.

---

## 1.6.6 — 2026-11-24 · Exportación PDF/JPG con gramaje editable, verificación `.psb` en Photoshop 2024 y suite completa al 100%

- **Gramaje editable también en PDF/JPG rápido (`standalone_exporter.py`):** `export_from_manifest` ahora fusiona los cambios guardados en `portion_edits` antes de renderizar, de modo que la exportación rápida 0% Photoshop refleja exactamente los mismos gramajes principales y de ingredientes que la **Vista previa** y Photoshop.
- **Exportación Photoshop `.psb` certificada (`photoshop_exporter.py`):** `verify_editable` ahora ignora el campo `leading` inactivo cuando `auto_leading=True` (evita falsos positivos por normalización de Photoshop en bloques multi-estilo `Carlingford` + `Montserrat-Medium`) y tolera cabeceras `.psb` sin `dpi`/`icc_profile_name` explícito. Verificado en vivo en Photoshop 2024 sobre **MVC `.tif`** (*Chalupas poblanas*) y **MVP `.psb`** de 1.9 GB (*Caldo Tlalpeño*).
- **Etiquetas de ingredientes más claras (`portion_edit.py`) y suite completa reparada (`tests/`):** `_context_for` evita cortar etiquetas empezando por preposición (`carne de cerdo deshebrada` en lugar de `de cerdo deshebrada`); actualizadas las rutas heredadas en `test_phase1_catalog.py`, `test_phase3_standalone_exporter.py`, `test_phase4_ui_api.py`, `test_poc_phase0.py` y el chequeo de fuente exacta en `test_jsx_font_fix.py`.

---

## 1.6.5 — 2026-11-24 · Montserrat con kerning y bearingX reales en Vista previa + Gramaje editable (principal e ingredientes)

- **Montserrat limpio en Vista previa (`standalone_exporter.py`):** corrige el desplazamiento horizontal de glifos con `bearingX` negativo (`+ off[0]` en `_line_masks`, elimina el hueco/encime en la `j` de *jitomate*, *ejote*, *rajas*), mezcla glifos con `np.maximum` para nunca borrar píxeles vecinos y añade kerning por pares nativo en `_line_layout`.
- **Gramaje editable reversible (`portion_edit.py`, `preview_engine.py`, `webview_bridge.py`, `webview_app/app.js`, `webview_app/styles.css`):** en la **Lista de platillos** ahora puedes dar clic en el chip de gramaje (o botón `g / ml`) para editar tanto el **gramaje principal** (`(250 ml)`, `(5 pzas.)`, `[350 ml]`, `(Para 2 pax - 500 g)`) como los **gramajes de ingredientes dentro de la descripción** (`pollo (30 g)`, `carne de cerdo (40 g)`), con botón **Restaurar** sin tocar los maestros. En capas con descripción integrada (MVP) se refleja en vivo en **Vista previa**; en todas las cartas (MVP y MVC) se aplica quirúrgicamente al exportar a Photoshop.

---

## 1.6.4 — 2026-11-24 · Color RGB vivo sin pasar por CMYK, contorno `FrFX` liso 2× sin dientes de sierra y caja/interlineado exactos en Comidas Pág. 1

- **Color fiel en maestros RGB (`native_compositor.py`, `icc_profiles.py`, `preview_engine.py`, `standalone_exporter.py`):** los maestros RGB (`Adobe RGB (1998)` / `sRGB`, como MVP Comidas Impares U.G `.psb` y Bebidas Zacatlán) ahora se guardan en TIFF RGB nativo con su ICC y se convierten directo `RGB → sRGB` por LittleCMS2 sin aplastar saturación por CMYK (`FOGRA39`). El soft-proofing CMYK sigue funcionando bajo demanda.
- **Contorno `Stroke / FrFX` liso tipo Photoshop (`standalone_exporter.py`):** reemplaza la dilatación pixelada (`MORPH_ELLIPSE`) por distancia euclidiana exacta con supersampling 2× (`cv2.distanceTransform`, `DIST_MASK_PRECISE`) y escala `Sz` con `size_ratio` (cero dientes de sierra en *Chilacos*).
- **Ajuste de caja e interlineado multi-run en Comidas Pág. 1 (`standalone_exporter.py`):** corrige la escala de `box_bounds` multiplicando por `scale * size_ratio` (las descripciones ya nunca se salen sobre las barras verticales laterales) y `_line_step` ahora usa el máximo de todos los `style_runs` de cada línea visual (evita encimar líneas terminadas en gramajes como `(30 g)`).

---

## 1.6.3 — 2026-11-24 · Soporte completo validado para Mi Viejo Pueblito (Point/Area Text, precios `$ NNN`, contorno `Stroke/FrFX` y alineación derecha desde alfa)

- **Cero precios partidos (`$ 103`, `$ 77`, `$ 229`) ni saltos falsos (`tiff_psd_inspector.py`, `standalone_exporter.py`, `onboarding.py`, `template_compiler.py`, `preview_engine.py`):** ahora se extraen `shape_type` (Point vs Area Text) y `box_bounds` reales de Photoshop; Point Text nunca hace word-wrap (corrige `+$25 HAZ TU CAFÉ LECHERO` en Desayunos Pág. 4 y Bebidas Pág. 12), Area Text usa el ancho real de caja y los tokens `$ NNN` son atómicos (corrige MVP Bebidas Pág. 11–14 al 100%).
- **Efecto Contorno (`Stroke / FrFX`) en texto + interlineado manual apretado (`standalone_exporter.py`):** renderiza contornos habilitados (ej. letras azules con borde blanco en MVP Desayunos Pág. 4 *Chilacos*) y respeta `leading` manual menor al cuerpo cuando `auto_leading=False`.
- **Alineación derecha real desde Photoshop + tokens sin cruzar saltos de línea (`template_compiler.py`, `preview_engine.py`, `tokens.py`):** `_infer_raster_anchor` detecta columnas alineadas a la derecha o centradas directamente del canal alfa de Photoshop (corrige MVP Desayunos Pág. 2 *En Pan Piensa*), `_scale_calibration` conserva `anchor`, y `tokens.py` usa `[ \t]` en lugar de `\s` para que `$37` nunca se trague `\r\r\rIND` de la línea siguiente.

---

## 1.6.2 — 2026-11-24 · Precios siempre visibles en fondos nativos limpios + recompilación con máscaras de capa en Comidas y Desayunos

- **Blindaje de precios en fondos compilados (`preview_engine.py`, `template_compiler.py`):** en cualquier página compilada por `native_compositor` (`shared_background=False`), `render_page_preview` ahora pinta siempre las capas de precio aunque el `manifest.json` arrastrara una bandera `composite_inpaint=True` de una versión anterior; `compile_template_preview_native_fast` añade `force=True` y sanea `composite_inpaint=False` en páginas ya compiladas.
- **Recompilación limpia de Puebla (`01_AUTOCARTA_APP\compiled`):** se recompilaron las 25 páginas de Comidas (1-5, 6-10, 11-12) y Desayunos (1-4, 5-7, 8-10, 11-12) con el compositor actual, restaurando las máscaras de capa en `Rectángulo 3` (Comidas Pág. 1 y Pág. 2) y los precios alineados en todas las hojas.

---

## 1.6.1 — 2026-11-24 · Cero crashes de sombras/RGB, 100% de precios visibles en 17 cartas (Bebidas Pág. 15 + MVP) y alineación `\r` inicial

- **Render determinista sin crashes (`standalone_exporter.py`, `tiff_psd_inspector.py`):** `_fx_num()` elimina los 28 crashes de `DropShadow` con `blur`/`Opct` numérico; `_adapt_color_for_arr()` soporta lienzos RGB de 3 canales (elimina los 9 crashes de `Bebidas Zacatlán-MVP`); `_fallback_first_dy` ancla correctamente capas con `\r` inicial (corrige el desfase vertical de `-39 px` en las 3 capas `$86` de Desayunos Pág. 2 Jugos); `_assign_baselines` ahora respeta `SpaceBefore` y `SpaceAfter` de `ParagraphRun` de Photoshop (alineación sub-píxel en 26 capas reales de Puebla, incluyendo los 8 precios de Bebidas Pág. 15 y el `$76` de *Tisana paso de oveja*); `_line_layout` respeta `font_caps == 2` y `horizontal_scale`, y `_wrap_piece_offsets` evita cortar el último renglón en 54 de 56 bloques multi-línea `Carlingford`.
- **Importación limpia al 100% (`onboarding.py`):** omite los 3 precios sobrantes ocultos bajo la caja de **Bebidas Pág. 15** (adiós filas basura `#09–#11` con todo el texto de la página), detecta los 22 precios visibles que faltaban en MVP Pág. 1 y Pág. 2 (`547/547`, 100% en las 17 cartas reales), recorta descripciones tras el gramaje (`Bebidas Pág. 18`) y filtra notas generales (`Acompañados de...`, `TODOS LOS... INCLUYEN`).
- **Equivalencias seguras contra Excel (`matcher.py`, `card_audit.py`):** normaliza typos frecuentes del Excel (`enchildas`, `lasagana`, `peroleros`, `macciato`, `capuccino`) y prefijos de sección (`Suizas`↔`Enchiladas suizas`, `Empapelado`↔`Pescado empapelado`, `Irlandés`↔`Café irlandés`) con guardias verificadas contra falsos positivos.

---

## 1.6.0 — 2026-11-24 · Sincronizador de Carta desde Excel multi-hoja (Quitar / Mantener / Agregar) + mejoras estructurales de motor y fidelidad

- **Sincronizar Excel multi-hoja con última decisión del usuario (`excel_sync.py`, `webview_bridge.py`, `webview_app/`):** nueva pestaña **Sincronizar Excel** dentro del **Revisor de carta**. Lee libros `.xlsx`/`.xlsm` de varias hojas (MVC, MVP y genéricos) en solo lectura, permite elegir qué hojas comparar por canal y presenta tres bloques claros: **Sobran en la carta** (`Mantener` / `Quitar`, por defecto *Mantener*), **Nuevos en el Excel** (`Ignorar` / `Agregar` con selector de página destino y descripción opcional, por defecto *Ignorar*) y **Precios distintos** (actualización opcional). Al confirmar, aplica los cambios en SQLite dentro de `BEGIN IMMEDIATE` y encola bajas (`dish_removals`) y altas quirúrgicas (`text_fixes`) para Photoshop sin romper estilos ni tipografía.
- **Fidelidad de color y motor nativo (`native_compositor.py`, `preview_engine.py`, `template_compiler.py`, `standalone_exporter.py`):**
  - Curva moderna de Brillo/Contraste de Photoshop en CMYK con LUT 256 (error en Pág. 6 reducido a < 1 nivel CMYK) y doble pasada preservando orden de grupos y clipping.
  - Geometría unificada (`preview_engine.price_layer_geometry()` delega en `standalone_exporter._price_layer_geometry()`) y caché con `style_runs`/`paragraph_runs` + DPI/ICC.
  - Filtro de visibilidad real (`is_layer_active_in_page`) en `_build_price_layers_for_page` para eliminar precios fantasma de capas ocultas (como `CLASICOS MVC` en Pág. 5).
  - Prewarm ligero sin renderizar/descartar JPEGs completos, escritura atómica de `manifest.json`, botón «Compilar vistas» siempre en `native_fast` con bloqueo por plantilla, y `photoshop_bridge.py` cerrando solo el proceso lanzado por AutoCarta.
- **Seguridad y pre-venta (`project_archive.py`, `dish_removal.py`, `docs/RIESGOS_PREVENTA.md`):** rechazo de rutas relativas por unidad (`C:algo`) en `.autocarta`, transacción `BEGIN IMMEDIATE` al sobrescribir marca, eliminación de fallback frágil por ordinal, bloqueo de entrega si falla la verificación de Photoshop, y checklist de riesgos pre-venta documentado.

---

## 1.5.8 — 2026-11-24 · Aislamiento determinista de Ligas (Pág. 11) y trazos vectoriales abiertos sin cierre falso (Pág. 9 y Pág. 10)

- **Ligas aisladas por plantilla y espacio de coordenadas (`webview_bridge.py`):** `_link_slot_info` ahora filtra siempre por `template_id` (evitando que índices locales `0..3` de un manifest recién importado roben coordenadas 300 DPI de la plantilla 1) y `_enrich_link_group` usa la geometría real en el espacio del manifest.
- **Movimiento seguro de platillos (`preview_engine.py`):** `_move_dish_with_price` sale sin tocar el fondo cuando no hay desplazamiento y solo borra las franjas de filas que realmente se movieron, conservando intactos los platillos quietos y las descripciones intermedias.
- **Trazos vectoriales abiertos y líneas de 2 puntos (`native_compositor.py`):** nueva `rasterize_vector_stroke_paths` con polilíneas anti-aliased `2×` que respeta `closed=False` (elimina la diagonal dentada que cerraba `Forma 3` en Pág. 10 y hace visibles las líneas de 2 puntos `Forma 1`, `Forma 2` y `Forma 4` en Pág. 9 y 10).

---

## 1.5.7 — 2026-11-23 · Auto-leading real de Photoshop en columnas multi-línea (Pág. 1, Pág. 2 Jugos, Comidas Pág. 17) y sin gramaje duplicado en la lista

- **Auto-leading, `baseline_shift` y espacios finales en columnas de precios (`standalone_exporter.py`):** `_line_step` ahora usa `1.20 * font_size` cuando `auto_leading=True` (ignorando valores viejos de `leading=125` en TySh que expulsaban precios fuera de la caja en Desayunos Pág. 1 y Pág. 2 Jugos), `_assign_baselines` aplica `baseline_shift` por línea en capas sin calibrar, y `_visual_lines` ignora espacios finales sobrantes (arreglando Comidas Pág. 17).
- **Sin doble gramaje en la lista de platillos (`webview_app/app.js`):** `portionBadgeHtml` normaliza barras `/`, comas y `pzas`/`pz` para no repetir `(1pza.220ml)` junto a `Gelatina (1 pza. / 220 ml)` ni `(2pz.dehuevo)` junto a `(2 pzas. de huevo)`.
- **Regresión ampliada (`test_multiline_price_alignment.py` y `test_onboarding_dish_pairing.py`):** cubre Pág. 1, Pág. 2 Jugos, Comidas Pág. 17 y barrido de todas las páginas de Desayunos (Pág. 1–12, incluida Pág. 8).

---

## 1.5.6 — 2026-11-23 · Sin degradados fantasma de formas vectoriales vacías (Pág. 10) y sombras DropShadow con color y escala reales (Pág. 12)

- **Formas vectoriales vacías/abiertas (`native_compositor.py`):** cuando una capa con `gradient_fill`/`solid_color` tiene una máscara vectorial activa (`vector_mask`) cuya rasterización da área cero (p. ej. `Forma 3`/`Forma 4` en Desayunos Pág. 10), ahora retorna `None` en lugar de caer al relleno a pantalla completa que tapaba toda la fotografía.
- **Color y escala real de DropShadow (`standalone_exporter.py`):** `_shadow_params` ahora lee `params["color"]` (`CMYK`/`RGB`/`GRAY` del inspector) en lugar de caer al gris claro por defecto `[59, 60, 83, 0]`, y escala `blur`/`spread_px`/`sigma_px` proporcionalmente a la escala de vista previa (eliminando el halo blanco gigante sobre fondo negro en Pág. 12).

---

## 1.5.5 — 2026-11-23 · Alineación vertical Y exacta en columnas de precios y emparejamiento limpio de títulos de platillos (Pág. 4, 5 y 6)

- **Alineación vertical Y en columnas multi-línea (`standalone_exporter.py`):** `_assign_baselines` ahora avanza por cada renglón vacío (`\r`) intermedio usando su propio `leading`/`font_size` de `EngineData` y ajusta la altura total al `bbox` real de Photoshop cuando la capa no está calibrada (corrigiendo precios apelotonados arriba y precios faltantes al final en Pág. 4 y Pág. 6).
- **Títulos de platillos limpios y emparejamiento 1 a 1 (`onboarding.py`):** `_name_like_lines` distingue títulos en negrita/tamaño mayor frente a descripciones regulares (elimina descripciones como `"o roja. Acompañados..."` en Pág. 4), y `_parallel_price_name_pairs` agrupa capas sueltas de 1 precio en orden vertical contra su lista de nombres vecina (corrige los 6 *Omelettes* en Pág. 5 que antes se llamaban todos *Capricho del chef*).
- **Checks deterministas agregados a `check_determinism.py`:** `test_multiline_price_alignment.py` y `test_onboarding_dish_pairing.py` quedan fijados junto a `test_visual_regression_gates.py`.

---

## 1.5.4 — 2026-11-23 · Pinta todos los precios (incluso sin cambios o sin emparejar) sobre fondos limpios compilados

- **Precios siempre visibles en Vista Previa (`preview_engine.py`):** cuando una página tiene su fondo limpio compilado (capas de precio ocultas), las capas de precio que aún no tienen cambios ni están en `ready_updates` ahora se dibujan con su texto original en lugar de quedar invisibles.

---

## 1.5.3 — 2026-11-23 · Máscara de capa respetada en formas vectoriales con trazo y precios visibles en fondos recién compilados

- **Máscara de capa sobre trazos vectoriales (`native_compositor.py`):** cuando una forma vectorial tiene solo trazo (`fillEnabled=False`, `strokeEnabled=True`, como el marco `Rectángulo 3` de Desayunos Pág. 5) y además lleva una máscara de capa de Photoshop (`-2`), ahora la máscara recorta el trazo final igual que en Photoshop (sin atravesar el vaso ni los recuadros).
- **Precios visibles tras compilar fondo limpio (`template_compiler.py`):** al compilar fondos individuales sin precios, `_rescale_price_layers` limpia `composite_inpaint=False` para que todos los precios se pinten inmediatamente sobre el fondo real de cada página.

---

## 1.5.2 — 2026-11-23 · Elimina el popup falso de fondo compartido al abrir páginas recién compiladas

- **Sin aviso falso ni popup intrusivo (`preview_engine.py`, `webview_app/app.js`):** cuando la página activa ya tiene su fondo individual compilado (`shared_background=False`), no hereda la nota `preview_note` del manifest mientras las demás páginas terminan en segundo plano, pinta los precios sobre el fondo limpio al instante y deja de abrir automáticamente el popup *«¿Por qué varias páginas muestran el mismo fondo?»*.

---

## 1.5.1 — 2026-11-23 · Vista previa multipágina real automática y ultrarrápida (7x–8x más rápida)

- **Motor nativo turbo (`native_compositor.py`):** fast paths en `float32` puro para `composite_over` (fuente opaca, lienzo opaco in-place y lienzo vacío), decodificación/escalado `uint8` previo a `float32`, recorte PackBits para capas gigantes, trazos vectoriales a escala de preview y nueva compilación paralela por hilos (`render_pages_preview_parallel`). En pruebas reales sobre 5 páginas (`max_dim=1400`): MVC 462 MB baja de **12.81 s → 1.52–1.85 s** (1 pág en **0.57 s**) y MVP 1 GB baja de **14.05 s → 2.22 s** (1 pág en **0.81 s**).
- **Fondos reales por página en automático (`template_compiler.py`, `onboarding.py`, `webview_bridge.py`, `webview_app/app.js`):** al abrir Vista Previa de una carta multipágina con fondo compartido, AutoCarta compila al instante el fondo real de la página que estás viendo y prepara el resto de hojas en paralelo en segundo plano (funciona incluso con Photoshop abierto y queda guardado en disco para futuras sesiones).

---

## 1.5.0 — 2026-11-23 · Eliminar platillos desde AutoCarta en listas MVC y bloques MVP con reacomodo automático de columna en Photoshop

- **Motor de eliminación de platillos (`dish_removal.py`):** detecta automáticamente platillos en listas corridas (**MVC**, emparejando cada platillo con su renglón en la columna de precios) y en bloques independientes (**MVP**, ocultando la capa de forma no destructiva y calculando el desplazamiento vertical `dy_px` exacto para subir el resto de la columna sin tocar columnas vecinas, encabezados ni textos legales).
- **Soporte quirúrgico en Photoshop (`batch_update.jsx`, `photoshop_exporter.py`, `text_edit.py`):** permite borrados puros multi-rango sin romper runs de negrita/regular en listas MVC, ejecuta `JOB.hide_layers` y `JOB.layout_moves` en el mismo lote de Photoshop y autoriza únicamente las ocultaciones solicitadas en `verify_editable` manteniendo intactas las reglas 1–3 contra capas fantasma.
- **Pestaña «Quitar platillos» en el Revisor (`webview_bridge.py`, `webview_app/`):** nueva 4.ª pestaña dentro de *Revisar carta* con buscador, casilla para activar/desactivar el reacomodo automático de columna en MVP y envío conjunto de correcciones de texto + platillos a quitar al exportar en Photoshop.

---

## 1.4.0 — 2026-11-23 · Revisor de carta previo a exportar, corrección quirúrgica de textos en Photoshop y actualizador local sin zips

- **Revisor de carta (`card_audit.py`, `webview_bridge.py`, `webview_app/`):** nuevo botón **Revisar carta** con 3 pestañas claras antes de exportar: (1) **Textos y ortografía** (unidades pegadas como `100g` → `100 g`, dobles espacios, espacio antes de puntuación, errores de dedo como `d ela` / `acompañdos` / `Omellete`, faltas de punto final y alerta de `Lorem Ipsum`), (2) **Faltan / Sobran** cruzando todas las plantillas de la marca (resuelve categorías desordenadas como Postres en Bebidas vs Comidas y tolera errores de dedo del Excel del chef marcando coincidencias probables), y (3) **Precios por revisar** (baja confianza o saltos > 50 % entre carta y catálogo).
- **Corrección de textos en Photoshop sin romper estilos (`photoshop_exporter.py`):** las correcciones aprobadas en el Revisor se fusionan de forma segura con las ediciones de precios en el mismo lote Action Manager (`textKey`), protegiendo contra solapamientos, capas ocultas y textos modificados.
- **Actualizador directo para carpeta fija (`scripts/update_local_app.py`):** actualiza `01_AUTOCARTA_APP` en segundos compilando `.pyc` con el runtime embebido local sin generar ni descomprimir `.zip` y preservando `data/`, `compiled/`, `config.json` y `logs/`.

---

## 1.3.5 — 2026-11-23 · Vista previa con gestión de color real para maestros RGB (como Carta Bebidas con Adobe RGB 1998)

- **Conversión RGB → CMYK coherente en vista previa (`icc_profiles.py`, `preview_engine.py`):** al abrir fondos compilados cuyo maestro es RGB (p. ej. `Adobe RGB (1998)`), ahora se convierten primero con LittleCMS2 (`RGB → Coated FOGRA39` con compensación de punto negro) asignando el perfil CMYK correspondiente, en lugar de convertir píxeles con Pillow manteniendo el perfil RGB original (lo que causaba `PyCMSError: cannot build transform`).
- **Tolerancia a perfiles no CMYK en vista previa y mensaje fiel en la UI (`preview_engine.py`, `webview_app/app.js`):** pasar `Original`, `sRGB`, `Adobe RGB (1998)` o cualquier perfil CMYK ahora renderiza correctamente la vista previa; además, ante cualquier error real de vista previa la interfaz muestra el error concreto en lugar de afirmar «Sin paquete compilado».
- **Pruebas dedicadas para maestros RGB (`test_rgb_master_preview.py`):** cubre maestros RGB con perfil ICC embebido, RGB sin perfil ICC, todos los valores de `icc_profile` y la carta real de Bebidas Zacatlán.

---

## 1.3.4 — 2026-11-23 · Corrección crítica de arranque en blanco / "(No responde)" por introspección recursiva de pywebview sobre `bridge.window`

- **Arranque rápido y sin cuelgues (`webview_bridge.py`, `webview_app/__init__.py`):** la referencia a la ventana `pywebview` dejó de ser un atributo público (`self.window` → `self._window` mediante `_attach_window`, además de `window._serializable = False`). Así `pywebview.util.get_functions()` ya no recorre recursivamente el árbol WinForms/CoreWebView2 COM (`window.native`) desde el hilo secundario, eliminando los errores de recursión infinita, las excepciones entre hilos de `CoreWebView2` y la pantalla en blanco `(No responde)`.
- **Trazabilidad de arranque y prueba anti-cuelgue (`test_startup_no_hang.py`):** se registran en `logs/autocarta.log` la carga lista de WebView2 y el cierre de `get_bootstrap`, con prueba automatizada que verifica cero atributos públicos complejos en el puente y arranque real sin errores `[pywebview] Error` en `stderr`.

---

## 1.3.3 — 2026-11-23 · Exportación atómica todo-o-nada, diagnóstico concreto de timeout, páginas uniformes (`pag01`–`pag14`), preflight de fuentes requeridas y canario fuera de raíz

- **Exportación atómica (`webview_bridge.py`):** si una carta falla o no pasa QA, `export_formats` descarta `staging` y devuelve `ok: false`, `files: []` y `out_dir: null` (nunca deja entregas parciales en disco ni `error: null`).
- **Diagnóstico concreto en timeout (`ps_dialogs.py`, `photoshop_bridge.py`, `photoshop_exporter.py`):** ante un timeout captura los diálogos visibles de Photoshop y las últimas 5 líneas de `ps_batch_log.txt`, devolviendo la causa exacta en español (nunca `Photoshop fallido: None`).
- **Nombres uniformes de página (`template_compiler.py`, `photoshop_exporter.py`, `batch_update.jsx`, `onboarding.py`):** los archivos de entrega JPG/PDF usan numeración uniforme con cero a la izquierda (`pag01`–`pag14`) y `Resumen_Cambios.xlsx` normaliza a `Pag 01`–`Pag 14`. `_resolve_layer` en `verify_editable` localiza capas renombradas con `" / "`.
- **Preflight de fuentes antes de exportar (`webview_bridge.py`):** `get_export_preflight` reporta `required_fonts`, `missing_fonts` y avisa si alguna fuente solo está instalada en la carpeta del usuario (`%LOCALAPPDATA%\Microsoft\Windows\Fonts`).
- **Canario ordenado (`build_portable_psf.py`):** `AutoCarta_Canario_DISENO2.zip` se genera directamente dentro de `entregas\` para no volver a aparecer en la raíz.

---

## 1.3.2 — 2026-11-23 · Endurecimiento validado en producción real con Adobe Photoshop 2024 portátil (5 cartas Zacatlán, 24 páginas, hasta 2.70 GB)

- **Ejecutable dinámico de Photoshop portátil (`photoshop_bridge.py`):** corregido el enlace en tiempo de importación (`exe=PS_EXE`) que fallaba con `[WinError 87]` al usar Photoshop portátil sin variable de entorno; ahora resuelve en caliente `set_configured_photoshop_exe` y entrega un mensaje claro si falta el ejecutable.
- **Nombres de capa con `" / "` y fuentes en saltos vacíos (`batch_update.jsx` / `photoshop_exporter.py`):** `resolveContainerAndLeaf` localiza capas cuyo nombre contiene `" / "` (p. ej. `IND $270 / HAZLO PAQUETE`), y la verificación post-edición compara por rango de caracteres tolerando saltos `\r` vacíos cuya fuente no esté instalada sin relajar el bloqueo en texto visible.
- **Confirmación automática de avisos seguros de guardado (`ps_dialogs.py`):** se atienden automáticamente los avisos de Photoshop para TIFF mayores a 2 GB (`&Guardar` / `&Save`) y de grupos de capas anidadas anteriores a CS6 (`OK`), evitando pausas indefinidas al exportar archivos grandes.
- **Compilación de páginas con cero a la izquierda y disco ocupado (`template_compiler.py` / `safety.py`):** `Pag 1` ahora empareja con `Pag 01` al ocultar capas de precio en fondos compilados, y el escaneo de Photoshop portátil tolera discos ocupados (`1.2 s`, caché vacía de solo `3 s`).

---

## 1.3.1 — 2026-11-23 · Soporte de páginas anidadas en Photoshop, filtrado limpio de páginas y preflight de fuentes sin falsos positivos

- **Páginas anidadas en Photoshop (`batch_update.jsx`):** `showOnlyPage`, `setPageVisible` y el respaldo/restauración de visibilidad ahora soportan carpetas de página un nivel abajo (p. ej. `Bebidas (Impares) / Pag 11`), aislando cada página al exportar fondos, JPG y PDF sin tocar subgrupos internos de páginas ocultas.
- **Identificación limpia de páginas (`identify_pages` / `photoshop_exporter`):** cuando una carta ya tiene carpetas `Pag N` en raíz, se omiten carpetas sueltas o vacías (como `Desayunos` o `Fondo`) para no exportar páginas extra en blanco; `build_edit_job` respeta `page_folders` y marca `compiled_with = "photoshop"`.
- **Preflight de fuentes inteligente y reporte completo de archivos:** se ignoran saltos de línea vacíos (`\r`) al validar fuentes faltantes, se reconocen las fuentes incluidas dentro de la carpeta de Photoshop cuando Photoshop renderiza (sin relajar el bloqueo en modo sin Photoshop), y `export_formats` incluye los JPG y PDF generados por Photoshop en la lista final de archivos.

---

## 1.3.0 — 2026-11-23 · Photoshop como motor principal (instalado o portátil), selector de motor, cero fallback silencioso y fix de cierre colgado

- **Photoshop por defecto (instalado o portátil):** el motor de renderizado ahora es seleccionable en Ajustes (`Automático — Photoshop si está disponible`, `Solo Photoshop`, `Sin Photoshop`). Se amplió la detección automática para encontrar Photoshop portátil en unidades secundarias, Descargas y OneDrive sin rutas fijas, y el botón *"Ubicar Photoshop.exe"* guarda `photoshop_exe` de forma persistente en `config.json`.
- **Importación instantánea nuevamente:** al importar cartas multipágina ya no se fuerza el compositor nativo; los fondos de imprenta se compilan con Photoshop (o con el respaldo nativo si no existe Photoshop).
- **Cero fallback silencioso y trazabilidad completa:** si el motor elegido es Photoshop y no está disponible o está abierto, se detiene con un aviso claro en español en lugar de cambiar en silencio al nativo. Cada exportación registra `engine_used`, `engines_used`, `photoshop_exe` en la respuesta, en `logs/autocarta.log` y en `export_metadata.json` / `manifest.json` (`compiled_with`).
- **Corrección de artefactos en respaldo nativo:** eliminado el parche gris (`composite_inpaint`) sobre fondos limpios y corregido el emparejamiento de carpetas de página anidadas (p. ej. `Bebidas (Impares) / Pag 11`).
- **Cierre sin congelarse:** corregido el bloqueo (deadlock en el hilo UI de WinForms) al cerrar la ventana con cambios sin guardar.

---

## 1.2.2 — 2026-11-22 · Corrección de congelamiento y fuga de RAM al importar, log activo desde arranque, BD limpia y un solo AutoCarta.cmd

- **Importación rápida y sin colapsar RAM**: el compositor nativo ahora recorta cada capa al tamaño visible antes de leerla en streaming, redimensiona cada canal `uint8` al vuelo en vista previa (<= 1600 px), procesa fusiones grandes por franjas y aplana grupos `norm` equivalentes. Al exportar a imprenta se renderizan a 300 DPI solo las páginas elegidas. En pruebas reales con cartas de 230 MB–2.7 GB, el consumo bajó de > 5.1 GB / 4+ min (OOM) a ~310–500 MB pico y 9–26 s.
- **Progreso visible al importar**: muestra qué carta se está procesando en lugar de quedarse inmóvil.
- **Log siempre activo**: `logs/autocarta.log` se crea e inicializa desde el arranque de `desktop_main.py`, registrando inicio, importación y cualquier error fatal.
- **Empaquetado limpio**: el `.zip` ahora entrega únicamente `AutoCarta.cmd` (un solo lanzador) y `data/autocarta.sqlite` limpia en versión de esquema 2, sin archivos `-wal`, `-shm` ni `.bak.sqlite`.

---

## 1.2.1 — 2026-11-22 · Dependencias fijadas en el build portable (sin onnxruntime ni extras LLM)

- **Dependencias fijadas con versión exacta** en `build_portable_psf.py` (incluyendo `pymupdf==1.27.2.3`, sin extras). Se eliminan del paquete portable `onnxruntime`, `pymupdf4llm`, `pymupdf_layout`, `protobuf`, `flatbuffers`, `networkx`, `tabulate`, `yaml`, `psutil` y `google-*`.
- **Guardia anti-inflado en build**: `build_portable_psf.py` aborta automáticamente si cualquiera de esos paquetes vuelve a entrar en `runtime/Lib/site-packages/`.

---

## 1.2.0 — 2026-11-22 · Arranque protegido (.NET/WebView2 y desbloqueo de zip), bloqueo por fuentes faltantes y blindaje de maestros

- **Arranque sin error críptico (`Python.Runtime.Loader.Initialize`)**:
  - Antes de abrir la ventana, AutoCarta desbloquea automáticamente la marca de descarga de Windows (`:Zone.Identifier`) en los archivos internos del runtime y agrega `pythonw.exe.config` / `python.exe.config` con `loadFromRemoteSources="true"`.
  - Verifica `.NET Framework >= 4.7.2` y `Microsoft Edge WebView2` reutilizando `app/webview_boot.py` (`collect()`). Si falta alguno, muestra un aviso claro en español con qué instalar y los enlaces oficiales de Microsoft, en lugar del error técnico.
- **Preflight de fuentes faltantes**: antes de exportar, detecta todas las fuentes sin instalar (sin recortar la lista) y bloquea la exportación indicando el nombre exacto de cada fuente para evitar sustituciones por Arial y recortes de precios (`$110` → `$11`). Respeta los reemplazos guardados en "Reemplazar fuentes...".
- **Protección blindada contra sobrescritura de maestros**: aunque se exporte en la misma carpeta de los maestros, se bloquea cualquier intento de sobrescribir un archivo maestro original con nombre exacto, mayúsculas/minúsculas, rutas cortas 8.3 de Windows, enlaces simbólicos/junctions o puntos finales NTFS.

---

## 1.1.0 — 2026-11-22 · Licencias con firma asimétrica (Ed25519)

- **Claves `AC2`**: `AC2-<TIER>-<AAAAMMDD>-<ID4>-<firma base32>`, firmadas con Ed25519.
  La app lleva **solo la llave pública** en `licensing.py`: puede verificar, no emitir.
  La llave privada vive fuera del repositorio, en `AutoCarta-Llaves\clave_privada.txt`.
- **Verificador sin dependencias**: `autocarta/ed25519_verify.py` (Python puro, solo verifica).
  Validado contra los vectores oficiales del RFC 8032 y contra firmas de `cryptography`.
  El runtime portable no gana paquetes nuevos.
- **Compatibilidad**: las claves `AC` (HMAC) siguen aceptándose para no romper las ya
  entregadas. Se pueden retirar poniendo `_ALLOW_V1 = False` cuando convenga.
- **Herramienta de emisión**: `AutoCarta-Llaves\generar_llaves.py` (GUI y consola),
  con registro en `LLAVES.csv` y exportación a `.txt` para entregar.

### Pendiente conocido

- El build `AutoCarta_v1.0.0` **no reconoce** claves `AC2`: hay que recompilar el `.pyc`
  para publicar 1.1.0.
- Con fuentes faltantes, Windows sustituye por Arial, el texto se desborda y se corta el último
  dígito (`$110` → `$11`).
- El portable no incluye .NET Framework: en equipos sin 4.7.2+ falla al iniciar
  (`Failed to resolve Python.Runtime.Loader.Initialize`).

---

## 1.0.0 — 2026-11-22 · Punto de partida del versionado

Estado que se congela como primera versión con número:

- **Compositor nativo sin Photoshop**: el arte se compone en Python, sin depender de Photoshop
  para exportar. Incluye efectos, máscaras y ajustes.
- **Entrega portable `.pyc`**: el código propio viaja compilado; el runtime es el Python
  embeddable firmado por la Python Software Foundation.
- **Licenciamiento offline**: claves `AC-<TIER>-<fecha>-<id>-<firma>`, centinela
  `.license_required` y pantalla de activación.
- **Hoja de cálculo**: columna `Variación` sincronizada con la columna activa, `%` con vista
  previa en vivo, `Enter` baja a la fila siguiente, doble clic restaura tamaño de fila/columna.
- **Exportación**: sin restricción de carpeta; la protección es por nombre exacto de archivo
  (agrega `_EDITABLE` antes que sobrescribir un maestro).
- **TIFF editables sin Photoshop**: se regeneran también los píxeles y el nombre de cada capa
  de texto, para que el precio nuevo se vea al abrir el archivo.

### Pendiente conocido

- El secreto de firma de licencias viaja dentro del `.pyc`: cualquiera puede extraerlo y generar
  claves. Debe migrarse a firma asimétrica (Ed25519).
- Con fuentes faltantes, Windows sustituye por Arial, el texto se desborda y se corta el último
  dígito (`$110` → `$11`).
- El portable no incluye .NET Framework: en equipos sin 4.7.2+ falla al iniciar
  (`Failed to resolve Python.Runtime.Loader.Initialize`).
