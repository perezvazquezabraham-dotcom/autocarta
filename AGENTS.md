# AGENTS.md — Reglas de AutoCarta

Un cambio **no está terminado** si falla cualquiera de los gates automáticos:

```powershell
C:\Users\perez\AppData\Local\Python\pythoncore-3.14-64\python.exe -m pytest -q
C:\Users\perez\AppData\Local\Python\pythoncore-3.14-64\python.exe autocarta\scripts\check_determinism.py --scope all
```

*(Para cambios grandes de UI/exportación, corre además la Fábrica QA Visual solo-dev: `python tools\qa_harness\run_qa_factory.py`.)*

## Invariantes de ingeniería (Reglas 1–7, blindadas por código y tests)

Los detalles de implementación viven en el código y se validan automáticamente con `pytest` (`tests/test_determinism_checks.py`, `tests/test_repo_invariants.py`, `tests/test_visual_regression_gates.py`, benchmarks) y `autocarta/scripts/check_determinism.py`:

1. **Visibilidad (`autocarta/blueprint/visibility.py`):** ignora capas/subgrupos ocultos; solo el grupo raíz de página (`Pag N`) puede estar oculto como artboard.
2. **Bit real del PSD, nunca DOM ExtendScript:** pasa el `visible` extraído por `tiff_psd_inspector.py` e impón ese bit al exportar.
3. **Nunca activar/editar capas ocultas:** si se toca un precio en capa oculta, restaurar `visible = false` al terminar (cero flips `True->False` ni `False->True`).
4. **Cero rutas absolutas de máquina** en `data/autocarta.sqlite`, `compiled/*/manifest.json`, `config.json` ni en el paquete distribuible.
5. **Escrituras idempotentes y atómicas:** escribe a temporal y reemplaza con `os.replace`, sin saltar salidas obsoletas.
6. **Empaquetado portable PSF + Edge WebView2:** prohibido PyInstaller y prohibido abrir puertos TCP / `localhost` en el runtime de escritorio.
7. **Paridad visual y maestros intactos:** 0 píxeles alterados fuera de la zona editada + `shadow_margin`, 0 precios desaparecidos y los 9 originales de `_baseline_snapshot.json` intactos.

---

# Reglas de operación

Las reglas 1–7 protegen el producto (validadas por tests). Las 8–12 protegen el **tiempo, el dinero y la confianza** del dueño del proyecto.

## 8. Política de modelos

El dueño paga cada llamada. Elige el modelo más barato que resuelva la tarea.

| Tarea | Modelo | Motivo |
|---|---|---|
| **Primera opción general (arquitectura, binarios, render, UI, pruebas y lotes paralelos)** | **`opencode/muse-ember-1.1-free` (`max`)** | **Gratis por tiempo limitado y prácticamente ilimitado.** Muy rápido (2–5 min) y sólido en arquitectura, binarios PSD/PSB, colorimetría CMYK/ICC, UI, pruebas y auditorías |
| **Respaldo inteligente en OpenCode Go (reemplaza a `deepseek-v4.1-flash`)** | **`opencode-go/step-5`** | **Modelo muy inteligente en OpenCode Go** (un escalón debajo de Sonnet 5.5). Reemplaza por el momento a `opencode-go/deepseek-v4.1-flash` para implementaciones, arquitectura, UI, pruebas, auditorías y lotes paralelos |
| **Segundo par de ojos en arquitectura/bugs difíciles** | **`opencode-go/subq-savant-1.4-free` (`max`)** | **Gratis por tiempo limitado.** Nivel senior en arquitectura, RAM, compositor y causa raíz; **lento** (25–50 min, a veces hace cola en tareas chicas — usarlo solo como segunda opinión) |
| Alternativa gratis rápida | `opencode-go/hy4-flash-free` / `opencode-go/beam-free` | Ediciones mecánicas, renombres, formato, docs |
| Arquitectura atascada de pago | Preguntar antes | `deepseek-v4-pro`, `kimi-k3.1-pro` — solo con autorización explícita |
| Orquestar y decidir | Lo elige el dueño | No lo cambies por iniciativa propia |

**Ojo con el prefijo del proveedor.** Para los modelos de OpenCode Go escribe siempre `opencode-go/...`, nunca `opencode/...` — el proveedor `opencode` en modelos de pago factura a una cuenta sin saldo (*"Insufficient balance … billed to OpenCode Models credits"*). **Excepción gratuita verificada:** **`opencode/muse-ember-1.1-free`**, que vive en `opencode/` y es 100 % gratis por tiempo limitado.

**Prohibido sin autorización explícita:**

- **`gemini-4-argon`**: no usarlo, para nada.
- **Subagentes con Hydrogen o Neon**: consumen la cuota que el dueño necesita para orquestar.
- **`hermes-local/qwen4-max`**: devuelve 429 y tarda minutos; no está disponible hoy.

**Subagentes:** usar por defecto **`opencode/muse-ember-1.1-free`** (`variant: "max"`, gratis por tiempo limitado y muy rápido) para arquitectura, binarios/compositor/ICC, UI, pruebas, auditorías y lotes en paralelo. Respaldo principal en OpenCode Go: **`opencode-go/step-5`** (muy inteligente, reemplaza por el momento a `opencode-go/deepseek-v4.1-flash`), y **`opencode-go/subq-savant-1.4-free`** (`variant: "max"`, gratis temporal, lento 25–50 min) si hace falta segundo diagnóstico profundo. Máximo 10 en paralelo, cada uno con un encargo pequeño y cerrado, y **nunca dos subagentes tocando el mismo archivo**.

## 9. Entrega, versiones y respaldos

Hoy hay tres `.zip` distintos y dos se llaman casi igual. No vuelvas a hacer eso.

**No empaquetar `.zip` automáticamente (solo bajo aviso).**

- **Nunca** corras `build_portable_psf.py` ni generes un `.zip` de entrega por defecto al terminar un arreglo o mejora.
- El dueño **avisa explícitamente** cuándo quiere empaquetar una versión en `.zip`.
- En cambios cotidianos basta con subir `VERSION` + `autocarta/__init__.py` + `pyproject.toml` + `CHANGELOG.md`, commitear y actualizar la app local (`01_AUTOCARTA_APP` con `update_local_app.py`).

**Versionado obligatorio. Todo build y entrega lleva versión.**

- `VERSION` en la raíz del repo, con SemVer: `1.3.0` (sincronizado con `__init__.py`, `pyproject.toml` y `CHANGELOG.md`; validado por `tests/test_repo_invariants.py`).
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

## 10. Reportes y honestidad

- **Nunca digas "todo en verde" sin el número y el comando.** Escribe la línea real:
  `866 passed, 0 failed` o `855 passed, 11 failed`. Un reporte sin salida reproducible no es
  evidencia, es una opinión.
- **Distingue lo que probaste de lo que supones.** "Lo verifiqué así: …" / "No lo probé".
- **Di cuántos tests corriste.** Decir "40/40" cuando la suite tiene >2,000 es peor que no reportar.
- **Reporta los archivos que tocaste**, uno por uno.
- **Habla en español y sin tecnicismos.** El dueño del proyecto es diseñador, no programador:
  efecto antes que implementación.
- **Si algo no está claro, pregunta antes de asumir.** Una pregunta cuesta un mensaje;
  una suposición cuesta una tarde.

## 11. Límites duros

- **Nunca** modifiques los maestros originales ni los datos de un cliente *(vigilado por `check_originals_intact`)*.
- **Nunca** escribas llaves de API, contraseñas o rutas de cliente dentro del repo *(vigilado por `test_repo_invariants.py`)*.
- **Nunca** escribas en el registro de Windows fuera de la excepción documentada (`HKCU\Software\Classes\.autocarta`) *(vigilado por `test_repo_invariants.py`)*.
- **Nunca** agregues una dependencia nueva sin autorización: cambia el empaquetado y el tamaño *(vigilado por `test_repo_invariants.py`)*.
- **Nunca** cambies la arquitectura (capas, framework de UI, formato de datos) dentro de una
  tarea que no lo pide. Si crees que hace falta, propón y espera respuesta.

## 12. Eficiencia de trabajo (menos vueltas, misma calidad)

Cada llamada extra relee toda la conversación y cuesta tiempo y cuota. Recorta vueltas y ruido,
**nunca** la calidad ni las redes de seguridad:

- **Menos vueltas:** agrupa en un mismo turno las búsquedas, lecturas y ediciones independientes.
  Localiza primero (grep) y lee solo el rango necesario (archivos >300 líneas: nunca completos);
  no releas un rango ya en contexto. Haz los cambios de un archivo en una sola edición cuando sea posible.
- **Terminal corta:** usa banderas silenciosas (`-q`, `tail`, filtrar fallos) sin cortar la línea
  del error. No vuelques archivos, árboles ni logs completos.
- **Verifica una vez y detente:** tras editar, corre las pruebas del área afectada y al final la
  verificación completa una sola vez; no re-corras pruebas que ya pasaron ni retoques código que
  ya funciona. Antes de responder, revisa cada requisito contra el `diff`.
- **Respuestas breves, pero claras:** ve al grano (qué cambió, cómo se verificó y riesgos), sin
  paja ni recaps largos, pero siempre en español coloquial y claro (no telegráfico ni robótico).
- **Qué nunca se recorta:** pruebas (`pytest` / `check_determinism.py`), validaciones, paridad de
  capas/píxeles, protección de datos ni comentarios breves en lógica delicada (TIFF/PSD/JSX).

---

# Perfil del dueño y cómo trabajar juntos

- **Quién es y meta:** auxiliar de diseño en esta empresa. Está construyendo AutoCarta para
  hacer su trabajo más fácil automatizando cambios repetitivos y, al mismo tiempo, tener una
  forma extra de generar ingresos.
- **Objetivo final del producto:** una app sin bugs, rápida, intuitiva y profesional, fácil de
  entender y de trabajar con ella, que sobre todo reduzca tiempo de trabajo y errores.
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
- **Pendiente de producto:** seguir afinando el Revisor de carta previo a exportar (platillos faltantes/sobrantes y errores de dedo del Excel). *(La reconexión de maestros en 1 clic quedó resuelta en `v1.17.0`.)*

---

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
