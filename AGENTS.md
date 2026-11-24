# AGENTS.md — Reglas de ingeniería de AutoCarta

Reglas obligatorias para cualquier cambio en este repositorio. Cada regla tiene
un enforcer automático en `autocarta/scripts/check_determinism.py` y/o en
`tests/`. Un cambio no está terminado si `check_determinism.py --scope all`
falla.

## 1. Dominio de capas (invariante de visibilidad)

Ignora por completo las capas ocultas y los subgrupos ocultos, EXCEPTO los
grupos raíz de página que casan `^pag\s*\d+` (case-insensitive, p. ej. `Pag 13`).

Una capa está **activa** si y solo si:

```
layer.visible == True
AND todo subgrupo ancestro DENTRO del grupo de página tiene visible == True
```

El grupo raíz `Pag X` puede estar oculto (es un artboard): no cuenta como
ancestro para esta regla.

## 2. Nunca confíes en `layer.visible` del DOM ExtendScript

Con el grupo padre `Pag X` oculto, `layer.visible` del DOM devuelve la
visibilidad **efectiva** (`false`), no el bit real. Eso corrompe la paridad.
Pasa el `visible` real del PSD, extraído por
`autocarta.inspector.tiff_psd_inspector`, al job de exportación y **impón** ese
bit en el TIFF resultante.

## 3. Nunca edites una capa oculta ni actives capas ocultas

`doc.activeLayer = ...` puede volver visible una capa oculta. Prohibido activar
capas ocultas para editarlas. Si un precio vive en una capa oculta, se
actualiza su texto sin activarla y **se restaura `visible = false` al terminar**.
Un salto `False -> True` produce capas fantasma y solapamientos.

## 4. Nunca guardes rutas absolutas de la máquina

Prohibido `F:\...`, `C:\Users\...` o cualquier `[A-Za-z]:\` / `[A-Za-z]:/`
dentro de artefactos distribuibles:

- `data/autocarta.sqlite` (todas las columnas de texto),
- `compiled/*/manifest.json` (`background_path`, `source`, `compiled_dir`,
  `template.file_path`),
- `config.json`.

Usa rutas relativas al workspace portable y resuélvelas en tiempo de ejecución.

## 5. Exportaciones y builds idempotentes

Toda operación de exportación o build escribe a una ruta temporal y hace un
reemplazo atómico. Nunca se omite sobrescribir una salida obsoleta: el resultado
debe ser idéntico byte a byte para la misma entrada.

## 6. Empaquetado portable

Prohibido PyInstaller (`AutoCarta.exe` + `_internal/`). La distribución portable
usa el **Python Embeddable oficial firmado por PSF** + **Edge WebView2**. El
runtime de escritorio no abre puertos TCP ni escucha en localhost.

## 7. Invariante de paridad visual

Además de comparar bits de capas, se compara el render: ningún slot visible
puede perder toda su tinta (precio desaparecido) y ningún pixel puede cambiar
fuera de la unión de capas editadas visibles + `shadow_margin` (capa oculta que
se volvió visible / solapamiento fantasma).

## Tabla Regla -> Enforcer

| Regla | Enforcer exacto |
|---|---|
| 1. Dominio de visibilidad (grupos `Pag X`, subgrupos) | `check_determinism.py::check_visibility_parity` (comparación de subgrupos dentro de páginas) + `tests/test_determinism_checks.py::TestLayerVisibility` |
| 2. `visible` real del PSD, no del DOM | `check_determinism.py::check_visibility_parity` (`visibility_parity`, compara bit crudo maestro vs editable) |
| 3. No editar/activar capas ocultas | `check_visibility_parity`: falla en `True->False` (desapareció) y `False->True` (fantasma) + `check_visual_parity_delivery` (confirmación en píxeles) |
| 3b. Paridad visual (tinta perdida / píxeles inesperados) | `check_determinism.py::check_page_visual_parity` + `tests/test_determinism_checks.py::TestPageVisualParity` |
| 4. Sin rutas absolutas en artefactos distribuibles | `check_determinism.py::check_portable_no_local_paths` + `TestPortablePaths` |
| 5. Idempotencia (temp + reemplazo atómico, sin saltar salidas) | `check_determinism.py::check_visual_parity_delivery` (detecta salidas obsoletas) y `codebase_hygiene` (pytest de fase 3/4) |
| 6. Portable sin PyInstaller / sin puertos | `check_determinism.py::check_portable_no_pyinstaller_no_ports` |
| 6b. Runtime PSF firmado | `check_portable_no_pyinstaller_no_ports` (`Get-AuthenticodeSignature` sobre `runtime/pythonw.exe`) |
| 7. Maestros intactos (9 originales) | `check_determinism.py::check_originals_intact` (`post_validator._check_originals` vs `_baseline_snapshot.json`) |
| 7b. Higiene del repo (AGENTS.md, sin huérfanos, pytest) | `check_determinism.py::check_codebase_hygiene` |

## Flujo mínimum antes de entregar

```powershell
C:\Users\perez\AppData\Local\Python\pythoncore-3.14-64\python.exe -m pytest -q
C:\Users\perez\AppData\Local\Python\pythoncore-3.14-64\python.exe autocarta\scripts\check_determinism.py --scope all
```

---

# Reglas de operación

Las reglas 1–7 protegen el producto. Las 8–11 protegen el **tiempo, el dinero y la confianza**
del dueño del proyecto. No se validan con tests: se validan leyendo este archivo antes de actuar.

## 8. Política de modelos

El dueño paga cada llamada. Elige el modelo más barato que resuelva la tarea.

| Tarea | Modelo | Motivo |
|---|---|---|
| **Por defecto: casi todo** | `opencode-go/hy4-flash-free` | Es gratis. Ediciones mecánicas, renombres, formato, docs, correr tests |
| Un poco más difícil | **`opencode-go/deepseek-v4.1-flash`** | Razonamiento corto, cambios en varios archivos, depurar un fallo concreto |
| Arquitectura o algo atascado | Preguntar antes | `deepseek-v4-pro`, `kimi-k3.1-pro` — solo con autorización explícita |
| Orquestar y decidir | Lo elige el dueño | No lo cambies por iniciativa propia |

**Ojo con el prefijo del proveedor.** Escribe siempre `opencode-go/...`, nunca `opencode/...`.
El proveedor interno `opencode` factura a una cuenta sin saldo y el request falla con
*"Insufficient balance … billed to OpenCode Models credits"*. Si ves ese error, es que se
cayó al proveedor equivocado, no que falte dinero.

**Prohibido sin autorización explícita:**

- **`gemini-4-argon`**: no usarlo, para nada.
- **Subagentes con Hydrogen o Neon**: consumen la cuota que el dueño necesita para orquestar.
- **`hermes-local/qwen4-max`**: devuelve 429 y tarda minutos; no está disponible hoy.

**Subagentes:** solo con `hy4-flash-free` o `deepseek-v4.1-flash`. Úsalos tanto como haga falta —
no hay límite mientras sean gratis— pero con dos condiciones: cada uno con un encargo pequeño y
cerrado, y **nunca dos subagentes tocando el mismo archivo**.

## 9. Consumo: contexto, caché y vueltas

El costo real no es el tamaño del código: es cuántas vueltas das y cuánto contexto arrastras.
Medido en este proyecto: 79% del tiempo de un turno es esperar el primer token, y el 97% del
contexto enviado suele ser caché repetido.

- **Agrupa.** Una sola llamada con 5 búsquedas vale más que 5 llamadas de una búsqueda.
- **No leas archivos completos de más de 300 líneas.** Localiza con búsqueda y lee el rango.
  `onboarding.py` (167 KB) y `webview_bridge.py` (163 KB) no se abren completos nunca.
- **Una sola verificación por vuelta:** `pytest -q` y `check_determinism.py` en el mismo comando.
- **Nada de capturas de pantalla en sesiones largas.** A partir de ~150K tokens de contexto,
  cargar una imagen multiplica por 3–7 la latencia. Van en un subagente que devuelva solo texto.
- **No repitas trabajo.** Si ya leíste un archivo o ya corriste un test en esta sesión, no lo
  vuelvas a hacer sin motivo; usa lo que ya sabes.
- **Cierra el contexto a tiempo.** Antes de ~400K tokens, resume decisiones y empieza sesión
  nueva. Un contexto de 430K cuesta el doble por turno que uno de 150K.
- **Logs y salidas largas:** lee solo el final (`tail`) o filtra por lo que buscas.

## 10. Entrega, versiones y respaldos

Hoy hay tres `.zip` distintos y dos se llaman casi igual. No vuelvas a hacer eso.

**Versionado obligatorio. Todo build lleva versión.**

- `VERSION` en la raíz del repo, con SemVer: `1.3.0`.
- Sube **minor** por función nueva, **patch** por corrección. **Nunca reutilices un número.**
- Cada versión agrega una línea en `CHANGELOG.md`:
  `## 1.3.0 — 2026-11-22 · <qué cambió, en una frase>`

**Nombre del archivo de entrega:**

```
AutoCarta_v1.3.0_2026-11-22.zip
```

Nunca `Autocarta.zip`, nunca `AutoCarta_Limpio_Desde0.zip`, nunca dos builds con el mismo nombre.
Si recompilas el mismo día, sube el patch: `v1.3.1`.

**Dentro del zip:** un `VERSION.txt` con la misma cadena que el nombre del archivo. Si no
coinciden, el build está mal etiquetado y no se entrega.

**Orden en la raíz:** conserva solo los **2 builds más recientes**; los anteriores van a
`entregas/`. Un `.zip` en la raíz con fecha vieja solo confunde.

**Respaldo antes de cambios riesgosos:** `git bundle create respaldo-autocarta-<fecha>.bundle --all`.
Un commit no es un respaldo: vive en el mismo disco.

## 11. Reportes y honestidad

- **Nunca digas "todo en verde" sin el número y el comando.** Escribe la línea real:
  `866 passed, 0 failed` o `855 passed, 11 failed`. Un reporte sin salida reproducible no es
  evidencia, es una opinión.
- **Distingue lo que probaste de lo que supones.** "Lo verifiqué así: …" / "No lo probé".
- **Di cuántos tests corriste.** Decir "40/40" cuando la suite tiene 866 es peor que no reportar.
- **Reporta los archivos que tocaste**, uno por uno.
- **Habla en español y sin tecnicismos.** El dueño del proyecto es diseñador, no programador:
  efecto antes que implementación.
- **Si algo no está claro, pregunta antes de asumir.** Una pregunta cuesta un mensaje;
  una suposición cuesta una tarde.

## 12. Límites duros

- **Nunca** modifiques los maestros originales ni los datos de un cliente.
- **Nunca** escribas llaves de API, contraseñas o rutas de cliente dentro del repo.
- **Nunca** escribas en el registro de Windows fuera de la excepción documentada
  (`HKCU\Software\Classes\.autocarta`).
- **Nunca** agregues una dependencia nueva sin autorización: cambia el empaquetado y el tamaño.
- **Nunca** cambies la arquitectura (capas, framework de UI, formato de datos) dentro de una
  tarea que no lo pide. Si crees que hace falta, propón y espera respuesta.

---

# Perfil del dueño y cómo trabajar juntos

- **Quién es y meta:** auxiliar de diseño en esta empresa. Está construyendo AutoCarta para
  hacer su trabajo más fácil automatizando cambios repetitivos y, al mismo tiempo, tener una
  forma extra de generar ingresos.
- **Nivel técnico:** no programa ni conoce lenguajes, pero le gusta la tecnología, sabe de
  hardware/software y entiende cómo funcionan las PCs "por superficie".
- **Comunicación (obligatoria):**
  - Español **coloquial, claro y resumido**. Evita textos largos o llenos de jerga.
  - **Sáltate los datos técnicos** que no cambian ninguna decisión suya.
  - Cuando algo técnico **sí sea importante**, explícalo en 3 ideas: **por qué importa**,
    **qué conviene aprender de esta situación** y **cómo mejora el resultado**.
- **Estándar profesional:** piensa y propone siempre **como lo haría un profesional** (y di
  brevemente por qué), para que él pueda aprender y tomar buenas decisiones sin saber código.
- **Honestidad ante todo y causa raíz:** dilo siempre directo (incluso si falta trabajo o si
  una idea no conviene). Prefiere arreglar la **estructura de raíz** antes que poner parches
  uno por uno.
- **Entorno y dolor real:** él y su equipo de marketing trabajan en PCs **con Photoshop**
  (el modo sin Photoshop es secundario). Lo que más tiempo le quita es cruzar Excels con
  errores humanos contra las cartas (productos que faltan/sobran, errores de dedo, espacios
  o puntos de más) y mantener un orden limpio de carpetas y versiones vigentes.
- **Material más crudo primero:** antes de ejecutar una tarea de producción o diseño, pide
  siempre el **insumo más crudo y original** posible (archivos maestros reales, Excel fuente,
  textos aprobados) para entregar la mejor calidad posible en lugar de parchar con copias.
- **Guía de aprendizaje en IA:** sigue lanzamientos, workflows y skills de IA, pero le cuesta
  filtrar qué vale la pena aprender. Cuando en el proyecto aparezca algo que sí valga la pena
  que aprenda por su cuenta, señálaselo directo (sin humo).
- **Pendiente de producto (para cuando volvamos a la app):** reporte previo a exportar que
  muestre qué platillos del Excel faltan en la carta, cuáles sobran y posibles errores de dedo
  (espacios, puntos de más, ortografía).

---

# Anexo A · Mapa del código

No explores para descubrir dónde vive algo: búscalo aquí primero.

| Si la tarea trata de… | Ve a… |
|---|---|
| Arranque de la app portable (workspace, BD) | `autocarta/desktop_main.py` |
| Lo que la UI puede pedir (endpoints) | `autocarta/webview_bridge.py` |
| La interfaz: hoja, vista previa, exportar | `autocarta/webview_app/app.js`, `index.html`, `styles.css` |
| Importar una carta (páginas, fondos, modos) | `autocarta/onboarding.py` |
| Emparejar precios de la hoja con capas del arte | `autocarta/blueprint/matcher.py` |
| Reconocer un precio dentro de un texto (`$123`, `14€`) | `autocarta/blueprint/tokens.py` |
| Decidir qué se actualiza y cuál no | `autocarta/blueprint/validator.py` |
| Redetectar tras cambiar el arte | `autocarta/blueprint/rescan.py` |
| Regla de capas visibles (regla 1) | `autocarta/blueprint/visibility.py` |
| Leer TIFF/PSD: capas, texto, fuentes | `autocarta/inspector/tiff_psd_inspector.py` |
| Exportar **sin** Photoshop (0-PSD) | `autocarta/exporter/standalone_exporter.py` |
| Exportar **con** Photoshop | `autocarta/exporter/photoshop_exporter.py` |
| Perfiles de color CMYK | `autocarta/exporter/icc_profiles.py` |
| Verificación después de exportar | `autocarta/exporter/post_validator.py` |
| Scripts ExtendScript (`.jsx`) | `autocarta/engines/jsx/`, `engines/photoshop_bridge.py` |
| Base de datos: precios, historial, migraciones | `autocarta/db/repository.py`, `status.py`, `migrations.py` |
| Leer la hoja de precios (.xlsx) | `autocarta/excel/importer.py` |
| Redondeo y precios psicológicos | `autocarta/pricing/rounding.py` |
| Fórmulas y columna Variación | `autocarta/spreadsheet.py` |
| Render de la vista previa | `autocarta/preview_engine.py` |
| Licencias y activación | `autocarta/licensing.py` |
| Proyecto portable `.autocarta` | `autocarta/workspace.py`, `project_archive.py` |
| Diagnóstico del workspace | `autocarta/doctor.py` |
| La compuerta de calidad | `autocarta/scripts/check_determinism.py` |
| Empaquetado portable | `autocarta/scripts/build_portable_psf.py` |

**Legado, no agregar funciones ahí:** `autocarta/ui/api.py` (servidor HTTP antiguo) y
`autocarta/desktop/app.py` (app de escritorio anterior). Tocar solo si la tarea lo pide.

# Anexo B · Glosario

El mismo concepto tiene que llamarse igual en el código, en los mensajes y en la UI.

| Término | Qué es |
|---|---|
| **Carta / menú** | El documento completo de un canal |
| **Canal** | Comidas · Desayunos · Bebidas |
| **Variante** | Sucursal o ciudad (Puebla, Zacatlán, Teziutlán) y también la variante de un precio |
| **Página** | Hoja física de la carta. En el arte vive en un grupo `Pag N` |
| **Lista de platillos** | La tabla de la app donde aparecen el `#`, el nombre del platillo y su cajita de precio |
| **Vista previa** | La hoja visual de la carta que se muestra a la derecha junto a la Lista de platillos |
| **Plantilla / maestro** | El TIFF, PSD o AI original. **Nunca se modifica** |
| **Slot** | El hueco de texto donde vive un precio |
| **Blueprint** | El mapa de slots detectados y a qué producto corresponde cada uno |
| **Emparejar (match)** | Asignar un producto de la hoja a un slot del arte |
| **Liga / enlazado** | Grupo de precios que se mueven juntos para no descuadrar la columna |
| **Preflight** | Verificación antes de exportar (fuentes, cambios, páginas) |
| **Compilado** | Fondos por página generados sin Photoshop |
| **Paridad** | Que el resultado conserve bits de capa y píxeles fuera de la zona editada |
| **Rescan** | Volver a detectar slots cuando el arte cambió |
| **0-PSD / 0-Photoshop** | Exportar sin abrir Photoshop |
| **`.autocarta`** | Archivo de proyecto portable (lleva workspace, BD y configuración) |
| **Tier** | Nivel de licencia: `EVAL`, `FULL`, `PERM` |
| **`IND`** | Sufijo que puede acompañar a un precio en el texto; no es parte del número |

# Anexo C · Trampas conocidas

Cada una costó tiempo real. Están resueltas: no las vuelvas a descubrir.

1. **`layer.visible` miente** cuando el grupo padre `Pag N` está oculto: devuelve la visibilidad
   efectiva, no el bit real. Usa el bit que extrae el inspector (regla 2).
2. **Escribir `textItem.contents` aplana el formato por carácter.** Hay que reaplicar los
   `textStyleRange` con `textKey` o se pierde negrita, tamaño y color de una parte del precio.
3. **Photoshop renombra la capa de texto** cuando cambia el contenido. Al comparar capas,
   normaliza `$123` → `$#` antes de emparejar.
4. **Los grupos `Pag N` están ocultos** porque son artboards. No cuentan como ancestro para la
   regla de visibilidad, pero sí contienen las páginas.
5. **TIFF de MVC**: `ImageSourceData` viene little-endian con FourCC invertidos
   (`8BIM`→`MIB8`, `Layr`→`ryaL`)… **excepto `TySh`**, que va big-endian.
6. **`EngineData` separa líneas con `\r`, no con `\n`.** Y las fuentes se comparan como
   **conjuntos**, no como listas: el orden cambia y provoca falsos negativos.
7. **Fuente faltante = precio mal impreso.** Windows sustituye por Arial, que es más ancha:
   el texto se desborda y se corta el último dígito (`$110` → `$11`).
8. **Exportar a la carpeta de los maestros**: la protección es por nombre exacto (agrega
   `_EDITABLE`), así que un cambio de ruta relativa puede saltársela. Verifica, no confíes.
9. **Subprocesos en Windows abren ventana de consola.** Usa `CREATE_NO_WINDOW`.
10. **`test_memory_bounded` mide el pico de todo el proceso.** Si antes corrió el test del maestro
    de 2.7 GB, falla siempre. Aíslalo en un subproceso; no subas el umbral.
11. **`out/phase2/mvc_bound.sqlite` se contamina** al usar la app: no es un fixture inmutable.
   Las pruebas deben copiar un fixture propio a `tmp_path`.
12. **Diálogos modales de Photoshop bloquean los lotes JSX.** `displayDialogs = NO` no alcanza.
13. **PowerShell 5.1**: `Get-Content -Raw` lee en ANSI y corrompe UTF-8 al reescribir; `$pid` es
    de solo lectura; no existe `??`. Para editar archivos usa las herramientas de edición, no
    reescrituras con `Get-Content`/`Set-Content`.

# Anexo D · Presupuestos de rendimiento

Ya están escritos como tests. Si tu cambio rompe uno, **el cambio no está terminado**, aunque
los tests funcionales pasen.

| Operación | Presupuesto |
|---|---|
| JPG 1 página, frío | **< 2.0 s** |
| JPG 1 página, tibio | **< 0.6 s** |
| PDF 1 página, frío | **< 2.5 s** |
| PDF 1 página, tibio | **< 0.8 s** |
| 5 páginas JPG+PDF, tibio | **< 3.0 s** |
| Editar un precio y refrescar (tibio) | **< 15 ms** |
| Cambiar perfil ICC (tibio) | **< 20 ms** |
| Precarga de página adyacente | **< 20 ms** |
| Listar perfiles ICC (tibio) | **< 1 ms** |
| Memoria del inspector (medida aislada) | **< 512 MB** |
| Píxeles alterados fuera de la zona editada | **0** |


