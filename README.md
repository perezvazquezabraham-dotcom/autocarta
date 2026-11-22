# AutoCarta

Aplicación de escritorio offline para inspeccionar, editar precios y exportar
cartas de menú **300 DPI CMYK** con perfiles ICC, sin depender de Photoshop
para la exportación rápida.

## Arquitectura

- **Escritorio `pywebview` + Edge WebView2**: la UI se carga con
  `NavigateToString`/archivos locales; el runtime **no abre puertos TCP** ni
  escucha en localhost.
- **Inspector de solo lectura** para TIFF por capas, PSD y PSB (endianness y
  grupos `Pag X` incluidos). Nunca modifica los maestros.
- **Catálogo SQLite** (marcas, variantes, productos, precios, blueprints y
  historial de cambios con rollback).
- **Exportación rápida 0% Photoshop**: JPG de revisión, JPG de cambios y PDF de
  imprenta CMYK 300 DPI con perfil ICC (Coated FOGRA39 por defecto); TIFF plano
  opcional. La vía Photoshop solo se usa para compilar fondos y el TIFF editable.
- **Empaquetado portable PSF**: Python Embeddable oficial firmado por la PSF +
  wheels de PyPI. Sin PyInstaller, sin admin y sin puertos.

## Uso

Requisitos: Python 3.10+ en Windows (probado con 3.14) y, para el escritorio,
`pip install -e ".[desktop]"`.

```powershell
python -m autocarta.desktop_main --workspace .
```

También existe la UI HTTP local opcional (`python -m autocarta.cli_ui --db ...`).
Solo escucha en `127.0.0.1`, exige Host/Origin loopback, `Content-Type:
application/json` y acepta el token de sesión `X-AutoCarta-Token` inyectado en
`index.html`.

## Pruebas

```powershell
# Suite rápida (excluye pruebas marcadas slow)
python -m pytest -q -p no:cacheprovider

# Suite completa (incluye maestros reales de 2.7 GB y exportaciones pesadas)
python -m pytest -q -o "addopts=" -p no:cacheprovider
```

Las pruebas que copian `out/phase2/mvc_bound.sqlite` sincronizan precios e
historial desde `out/phase1/mvc_catalog.sqlite` en una copia temporal, de modo
que editar precios en la app no contamina la suite.

## Empaquetado portable

```powershell
python autocarta/scripts/build_portable_psf.py            # usa out/ si existe
python autocarta/scripts/build_portable_psf.py --clean-day0  # build limpio
```

`--clean-day0` (o la ausencia de `out/phase2/mvc_bound.sqlite`) genera una BD
vacía con el esquema actual y no depende de artefactos gitignored de `out/`.
El build verifica firmas Authenticode PSF, ejecuta el gate de determinismo y el
smoke test del runtime embebido.

## Estructura

```
autocarta/
  autocarta/            paquete (inspector, db, excel, exporter, engines, ui)
  tests/                suite pytest
  autocarta/scripts/    build_portable_psf.py y utilidades
  out/                  artefactos locales (gitignored)
  workspace/            datos de trabajo (gitignored)
```
