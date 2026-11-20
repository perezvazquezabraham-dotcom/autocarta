# AutoCarta — Fase 0 (Hito 0.1)

Inspector de **solo lectura**, determinista y rápido para cartas Layered TIFF
(`.tif`/`.tiff`), PSD (v1) y PSB (v2). Nunca modifica los archivos originales.

## Diseño de memoria / rendimiento

- **No se cargan los canales de píxeles en RAM.** Se hace `seek` sobre los datos
  de imagen de cada capa usando `channel_data_length`, y sobre los datos
  embebidos de Smart Objects (`lnk2`) usando la longitud de cada entrada.
- Solo se leen encabezados TIFF/IFD, `ImageSourceData` (tag 37724), registros de
  capa, metadatos (`luni`/`lsct`), texto (`TySh`/`EngineData`), efectos
  (`lfx2`/`lmfx`/`lrFX`) y enlaces (`SoLd`/`SoLE`/`PlLd`/`lnk2`/`lnkE`).
- Los 8 TIFF reales de MVC (~4.84 GB) se analizan en ~1 s con un pico de memoria
  de ~98 MB.

## Quirk de byte-order (verificado empíricamente)

Los TIFF de MVC (Photoshop CC 2019) guardan `ImageSourceData` con:

- framing **little-endian** y FourCC **invertidos** (`8BIM`→`MIB8`, `Layr`→`ryaL`,
  `norm`→`mron`), longitudes LE de 4 bytes;
- registros de capa LE; `luni` = contador LE + UTF-16LE; `lsct` = tipo LE;
- descriptores `lfx2`/`SoLd`/`lnk2`/`lnkE` en LE con FourCC invertidos y UTF-16LE;
- **excepción**: el descriptor de texto `TySh` (`Txt `/`EngineData`) va en
  **big-endian** con FourCC normales y UTF-16BE.

El inspector detecta el modo (`isd_reversed_fourcc`) y parsea cada región en su
endian correcto. En `.psd`/`.psb` normales todo es big-endian.

## Uso

```bash
cd F:\Descargas\Documentos\03-Auto-Carta\autocarta
python -m autocarta.cli_inspect "F:\Descargas\Documentos\03-Auto-Carta" --out-dir out
```

Genera en `--out-dir`:

- `phase0_inventory.json` — detalle estructurado completo por archivo.
- `phase0_summary.md` — resumen en español (métricas, páginas visibles/ocultas,
  fuentes instaladas/faltantes, efectos, Smart Objects/enlazados, ejemplos de
  texto con precios y múltiples StyleRuns, anomalías).

## Pruebas

```bash
python -m unittest discover -s tests -v
```

24 pruebas: parser `EngineData`, reconstrucción de grupos `lsct`, tokens de
precio, lector de descriptores, helpers de fuentes e integración sobre un `.tif`
real (DPI=300, CMYK, ICC Coated FOGRA39, texto visible/oculto, tiempo, memoria).

## Estructura

```
autocarta/
  __init__.py
  cli_inspect.py
  inspector/
    __init__.py
    tiff_psd_inspector.py
    fonts_check.py
tests/
  test_inspector.py
out/
  phase0_inventory.json
  phase0_summary.md
```

Sin dependencias externas: Python 3.14 estándar (stdlib + `ctypes`/`winreg`).
