# Fábrica de QA Visual (dev-only)

Herramienta de desarrollo. **Nunca** se empaqueta en el `.zip` de entrega ni se copia a
`01_AUTOCARTA_APP`.

## Qué es y por qué existe

Es un entorno autónomo de pruebas visuales: abre la app real en **Microsoft Edge headless**
y corre **5 escuadrones en paralelo**, cada uno sobre una **copia desechable del workspace en
`%TEMP%`**.

Sirve para cazar bugs que los tests normales no ven:

- UI rota o encimada en resoluciones reales (1280×720, 1366×768, 1920×1080).
- CSS que se sale de su caja, modales que no caben, textos cortados.
- Vista previa que no coincide con el precio editado.
- Exportación 300 DPI / Preprensa PDF con píxeles cambiados donde no debían.
- Excels sucios (espacios, puntos, nombres mal escritos) y errores de onboarding.
- Concurrencia: dos operaciones tocando el mismo proyecto a la vez.

Los originales de `02_CARTAS` y `01_AUTOCARTA_APP` **jamás** se tocan: todo corre sobre copias.

## Estructura (5 escuadrones)

| Escuadrón | Nombre | Qué persigue |
|---|---|---|
| **A** | Edición en vivo y Vista Previa | Editar precios, refresco de la hoja, paridad de la vista previa, guías y ligas |
| **B** | Exportación e Imprenta 300 DPI | JPG/PDF a 300 DPI, Preprensa PDF, píxeles alterados fuera de la zona editada |
| **C** | UI Real en Edge, Modales y 3 Resoluciones | Capturas reales en 1280×720 / 1366×768 / 1920×1080, modales, consola y desbordes |
| **D** | Excels Sucios, Onboarding y Ciclo de Vida | Importar Excel con errores humanos, crear/abrir/borrar proyectos, descartar cambios |
| **E** | Estrés, Fuentes en Vivo y Seguridad | Cargas repetidas, fuentes instaladas en vivo, intentos de salirse del workspace |

Cada escuadrón recibe su propia carpeta de salida (`squad_a/` … `squad_e/`) y devuelve
resultados con el mismo contrato: nombre, ok/fallo, resumen, fallos, métricas y adjuntos.

## Cómo correrla

Requisitos: el **Python de desarrollo** con Playwright instalado (el de siempre, p. ej.
`C:\Users\perez\AppData\Local\Python\pythoncore-3.14-64\python.exe`) y el **Edge del sistema**
como navegador (`channel="msedge"`, headless). No hace falta instalar nada más.

Desde la carpeta `autocarta\`:

```powershell
# Fábrica completa (los 5 escuadrones, en paralelo)
python tools\qa_harness\run_qa_factory.py

# Un subconjunto de escuadrones, uno tras otro (Export + Edge UI)
python tools\qa_harness\run_qa_factory.py --squads b,c --sequential

# Fase 1 rápida: 8 oráculos críticos en ~16 s
python tools\qa_harness\run_phase1_qa.py
```

Banderas útiles de la fábrica:

| Bandera | Para qué |
|---|---|
| `--squads a,b,c` | Elegir escuadrones (por defecto `a,b,c,d,e`) |
| `--sequential` | Uno tras otro; útil al depurar o en equipos con poca RAM |
| `--app-dir RUTA` | Probar otro workspace (por defecto `..\01_AUTOCARTA_APP`) |
| `--out-dir RUTA` | Guardar el reporte en otra carpeta |

## Dónde quedan los resultados

Fábrica (Fase 2):

```
out/qa_harness/factory_<fecha>/
├─ QA_FACTORY_REPORT.md      # reporte ejecutivo en español
├─ qa_factory_results.json   # resultados completos, listos para triaje
├─ squad_a/ … squad_e/       # capturas PNG y muestras de cada escuadrón
```

Fase 1 rápida:

```
out/qa_harness/phase1_<fecha>/
├─ QA_REPORT.md
├─ summary.json
└─ *.png                    # capturas de inicio, editor, modales y export
```

El código de salida es `0` si todo pasó y distinto de `0` si hubo fallos, así que se puede
encadenar en un script. `out/` es basura de trabajo: no se versiona.

## Reglas de oro

1. **0 dependencias extra**: `requirements.txt` no cambia. Playwright y Edge son solo del
   entorno de desarrollo.
2. **0 inclusión en entregas**: nada de esto va al `.zip` ni a `01_AUTOCARTA_APP`.
3. **100% copias desechables**: cada worker trabaja en `%TEMP%\autocarta_qa_runs\...`.
4. **Nunca edita originales**: ni maestros de `02_CARTAS` ni el workspace real.
5. **Un fallo debe ser reproducible**: el reporte trae el nombre del oráculo y la captura PNG
   para verlo con los propios ojos.

## Lectura rápida de un reporte

- `QA_FACTORY_REPORT.md`: tabla resumen por escuadrón (workers, OK, fallos, tiempo) y luego el
  detalle de cada fallo con capturas.
- `qa_factory_results.json`: el mismo contenido en crudo. Busca `"ok": false` y revisa
  `failures` + `metrics` del worker.

Si el JSON dice `"ok": true`, no lo repitas de memoria: cita la línea real
(`N passed, 0 failed`) y el comando que la produjo.
