# Sistema de Evaluación Empírica (solo laboratorio)

Herramienta para responder, con números, una pregunta sencilla antes de
entregar una versión: **¿la versión nueva mejoró, quedó igual o empeoró
que la anterior?**

Es solo para pruebas internas. Vive en `tools/`, **nunca entra al `.zip`
final** de AutoCarta y **nunca toca las cartas originales**: siempre
trabaja con copias y guarda sus resultados en su propia carpeta de salida.

## Qué mide cada pilar

El puntaje total (0 a 100) se calcula con tres pilares. Si un pilar no
aplicó en una corrida, no se inventa: simplemente no aparece.

| Pilar | Peso | Qué revisa, en palabras simples |
|---|---|---|
| **Visual** | 40 % | Que al cambiar un precio no se dañe nada más de la carta: píxeles alterados fuera de la zona editada (deben ser 0), píxeles corruptos (deben ser 0) y que la página se vea igual que el maestro. |
| **Excel / Revisor** | 35 % | Que el Excel y la carta coincidan: precios encontrados, precios con error (deben ser 0), productos que faltan o sobran y errores de dedo que el Revisor debería cazar antes de exportar. |
| **Velocidad y RAM** | 25 % | Que exportar no se vuelva lento ni hambriento de memoria: tiempo de corrida y memoria máxima contra un presupuesto. Mejoras o empeoras dentro de ±5 % se consideran ruido normal de la máquina y no cuentan. |
| **Controles automáticos (gates, opcional)** | — | Las verificaciones que ya existen en el repo (pruebas automáticas y control de determinismo), cuando se piden con `--with-gates`. Son un extra, no cambian el puntaje. |

## Cómo leer el puntaje

- **0 a 100, más alto es mejor.** No es una nota escolar: sirve para
  comparar, no para aprobar o reprobar en abstracto.
- **100** sería una corrida perfecta: carta intacta fuera de la zona
  editada, cero errores de precios y dentro del presupuesto de tiempo y
  memoria.
- Las tarjetas del reporte muestran el total y cada pilar con su barra.

## Cómo leer el veredicto de una comparación

- **✅ Mejoró**: el puntaje subió más de 2 puntos sin que apareciera
  ningún problema nuevo, o una métrica de velocidad mejoró más de 5 %.
- **➖ Igual**: el cambio es chico (2 puntos o menos, o dentro del ruido
  de ±5 % en velocidad/RAM). En la práctica: no vale la pena preocuparse.
- **❌ Empeoró**: el puntaje bajó más de 2 puntos, apareció un fallo
  crítico nuevo, una métrica que debe dar exactamente 0 (píxeles fuera de
  la zona, píxeles corruptos, errores de precio) dejó de dar 0, o
  velocidad/RAM empeoró más de 5 % **y** se pasó del presupuesto (o más
  de 15 % aunque siga bajo el presupuesto).

## Comandos principales

Desde la raíz del repo (`autocarta\`), con el Python de desarrollo:

```powershell
# Corrida rápida: lo esencial, para checar seguido
python -m tools.empirical_eval run --tier fast

# Corrida completa, con los controles automáticos extra
python -m tools.empirical_eval run --tier full --with-gates

# Corrida nueva, comparada contra el run.json de la anterior
python -m tools.empirical_eval run --tier full --baseline <ruta-a-run.json-anterior>

# Comparar dos corridas ya guardadas (antes vs. después)
python -m tools.empirical_eval compare <antes/run.json> <despues/run.json>

# Ver qué corridas hay guardadas
python -m tools.empirical_eval list
```

## Qué archivos deja cada corrida

En la carpeta de resultados que elijas (nunca encima de una carta):

| Archivo | Qué es |
|---|---|
| `run.json` | Los números crudos de la corrida, para comparar después. |
| `EVAL_REPORT.md` | El reporte para leer en GitHub o imprimir, en texto simple. |
| `EVAL_REPORT.html` | El mismo reporte bonito para abrir en el navegador (tarjetas, barras, tabla de casos y, si hay, galería de imágenes). |
| `comparison.json` | Los números de la comparación antes vs. después, si se comparó contra una base. |
| `COMPARE_REPORT.md` / `COMPARE_REPORT.html` | La comparación legible: qué mejoró, qué empeoró y en cuánto. |

## Reglas de la casa

- Solo laboratorio: si algo de aquí se quisiera usar en la entrega final,
  hay que moverlo y probarlo aparte. Hoy no.
- Nunca se toca `02_CARTAS` ni ningún maestro original.
- Cero rutas absolutas de máquina en los reportes: las imágenes y rutas
  se guardan relativas, para que la carpeta se pueda mover o copiar sin
  romperse.
- Sin dependencias nuevas: solo biblioteca estándar de Python.
