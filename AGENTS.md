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
