# Changelog — AutoCarta

Formato: `## <versión> — <fecha> · <resumen en una línea>`
El número de versión debe coincidir con el archivo `VERSION` y con el nombre del `.zip` entregado.

Este changelog **empieza hoy**. Los builds anteriores a esta fecha no tienen versión y no deben
usarse como referencia: `Autocarta.zip`, `AutoCarta_Limpio_Desde0.zip` y
`AutoCarta_Canario_DISENO2.zip` son todos anteriores al versionado.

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
