# 🐛 Cacería de Bugs — Playbook

Guía práctica del **Workflow Constante de Cacería y Comprobación de Bugs**:
cazar sin piedad, revisar con tus ojos, corregir con calma y comprobar que
quedó bien blindado. Todo trabajo de cacería ocurre sobre **copias
temporales desechables**: los originales nunca se tocan.

---

## El ciclo de 4 pasos

### 1. Cazar (`hunt`) — que los perfiles rompan todo

```powershell
python -m tools.bug_hunter hunt
```

Los 6 perfiles de diseñador (abajo) usan la app como lo haría una persona
real — precios extremos, Excels sucios, clics raros — y guardan cada falla
con evidencia. Al terminar quedan, en la carpeta de salida de la corrida:

- `bugs.json` — la lista cruda de bugs (para agentes y para `verify`).
- `BUG_HUNT_REPORT.md` — el resumen en texto, para leer rápido.
- `BUG_HUNT_REVIEW.html` — el visor visual para revisar con tus ojos.

Si no hubo ningún bug, el reporte lo dice en grande (tarjeta verde
«✅ 0 bugs encontrados en esta cacería») y aun así trae la galería de
evidencias: que los checks automáticos pasen **no** garantiza que todo se
vea bien.

### 2. Revisar con tus ojos (`BUG_HUNT_REVIEW.html`) — tú mandas

Abre el visor y recórrelo como diseñador, no como técnico:

- Dos pestañas: **🐛 Bugs encontrados** y **🖼️ Evidencias visuales por perfil**.
- Flechas **← / →** del teclado para pasar de un bug/evidencia a la siguiente
  (no interfieren en las notas ni en el zoom 200 %); **Esc** cierra el zoom.
- Clic en cualquier imagen → zoom 100 % / 200 % para ver el detalle fino.
- Por cada bug o evidencia deja tu veredicto: **✅ Confirmado**,
  **❌ Falso positivo** o **🔧 Ya corregido**, más una nota libre si quieres.
  Se guarda solo en el navegador.
- Al terminar, **⬇ Exportar revisión (.json)** y guarda ese archivo en la
  carpeta `_revision` de la corrida. Es tu firma de «ya lo vi».

### 3. Corregir — con copia, sin tocar originales

Arregla cada bug **Confirmado**. Siempre sobre una copia temporal de
trabajo; los maestros originales quedan intactos (regla de oro del proyecto).
Si un bug te parece raro, reprodúcelo con los pasos del reporte antes de
tocar código: un buen bug trae pasos numerados y evidencia visual.

### 4. Comprobar (`verify`) y blindar (`promote`)

```powershell
python -m tools.bug_hunter verify
python -m tools.bug_hunter promote
python -m tools.bug_hunter list
```

- `verify` re-prueba cada bug de `bugs.json` y deja `verify.json`,
  `VERIFY_REPORT.md` y `VERIFY_REPORT.html` con una fila por `bug_id`:
  **✅ Corregido y verificado** / **❌ Sigue fallando** /
  **⚠️ Error al re-probar**, y el detalle de la comprobación.
- Si algo quedó «❌ Sigue fallando», vuelve al paso 3 y repite.
- `promote` **blinda**: convierte los casos confirmados en checks fijos
  para que el mismo bug no pueda volver en silencio.
- `list` muestra las cacerías guardadas y dónde quedó cada reporte.

> Corre los comandos desde la raíz del repo (`autocarta/`). Si un comando
> acepta opciones extra (`--help` te las lista), úsalas para elegir
> perfiles, carpeta de salida o la corrida a re-probar.

---

## Los 6 perfiles de diseñador humano

Cada perfil es una forma real de usar (y romper) AutoCarta. No son robots
de «todo bien»: cada uno busca el error que un diseñador apurado cometería.

1. **La diseñadora apurada** — Quiere su carta *ya*. Cambia precios sin mirar
   dos veces, exporta a mitad de un cambio y confía en el primer resultado.
   Suele encontrar: precios que no se aplicaron, exportaciones a medias y
   avisos que nadie leyó.
2. **El cruzador de Excel** — Vive peleando con la hoja de precios: productos
   que faltan o sobran, errores de dedo, espacios y puntos de más. Suele
   encontrar: platillos sin precio, ligas platillo↔precio equivocadas y
   precios fantasma que nadie pidió.
3. **El ojo de preprensa** — Piensa en imprenta: 300 DPI, CMYK, fuentes
   incrustadas, márgenes y cortes. Suele encontrar: texto que se corta al
   imprimir, fuentes sustituidas y colores que se ven distintos en papel.
4. **La perfeccionista visual** — Revisa píxel por píxel: alineaciones,
   desbordes de un dígito (`$110` → `$11`), espacios que bailan. Suele
   encontrar: precios desbordados, dígitos tapados y detalles que solo se
   ven con zoom del 200 %.
5. **El cliente exigente** — Pide «hazlo más grande, más centrado, pero ya».
   Cambia de opinión a mitad del camino y pide lo imposible. Suele encontrar:
   ajustes que rompen el diseño, textos que ya no caben y totales que no cuadran.
6. **El rompe-cosas de precios extremos** — Sube 18 %, baja 22 %, escribe
   $9, $1050 y $1299 en la misma carta. Suele encontrar: lo que solo falla
   con números límite — 1 dígito, 4 dígitos, decimales raros y redondeos.

---

## Protocolo para agentes exploradores

Cuando se lancen **subagentes a cazar bugs fuera de guion** (explorar sin una
lista fija de checks), aplican estas reglas. Un hallazgo sin cumplirlas no
cuenta como bug: es un comentario.

1. **Siempre sobre copia temporal.** Trabaja sobre una copia desechable de
   la app o de la carta. **Nunca modifiques los originales** ni escribas
   fuera de tu copia; si dudas, detente y pregunta.
2. **Caza, no arregles.** Tu trabajo es encontrar y reportar. No corrijas el
   código en la misma exploración (salvo que el encargo lo pida expreso):
   primero el reporte, después la corrección con calma.
3. **Reporta en el esquema de `bugs.json`.** Cada hallazgo con:
   - título corto y claro (qué se ve mal, en palabras de diseñador);
   - perfil o personaje que lo encontró y severidad
     (`Crítico` / `Alto` / `Medio` / `Bajo`);
   - **pasos reproducibles numerados**, del 1 en adelante, copiables tal cual;
   - qué se esperaba vs. qué se obtuvo;
   - **evidencia visual**: captura o archivo generado, con ruta **relativa**
     (nunca rutas absolutas de la máquina).
4. **Un bug = un defecto reproducible.** Si no lo puedes reproducir dos veces
   siguiendo tus propios pasos, dilo así («no reproducible, posible intermitencia»)
   en vez de inflar la lista.
5. **Cero bugs también es un reporte.** Si no encontraste nada, entrégalo igual:
   lista de perfiles corridos, checks pasados y las evidencias revisadas.
   «No encontré nada» sin evidencia no vale.
6. **No inventes severidades ni números.** Reporta los conteos reales de tu
   corrida (perfiles, checks, bugs por severidad) y di qué sí probaste sobre
   la copia y qué no. Nada de «todo en verde» sin el número y el comando.

---

## Reglas de oro

- Los originales no se tocan; toda cacería vive en copia temporal.
- Los checks automáticos no sustituyen tus ojos: revisa siempre
  `BUG_HUNT_REVIEW.html`, bug por bug y evidencia por evidencia.
- Un bug arreglado sin `verify` no está arreglado; y sin `promote` puede volver.
- Habla claro: cada reporte, en español de diseñador, con pasos que
  cualquiera pueda repetir.
