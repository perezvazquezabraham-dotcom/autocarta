# AutoCarta

Aplicación de escritorio offline (Windows) para inspeccionar, editar precios y exportar cartas de menú **300 DPI CMYK** con perfiles ICC y soporte para Photoshop.

## Arquitectura

- **Escritorio (`pywebview` + Edge WebView2):** carga archivos locales sin abrir puertos TCP ni `localhost`.
- **Inspector de solo lectura:** lee TIFF por capas, PSD y PSB (grupos `Pag N`, texto, fuentes) sin modificar los maestros.
- **Catálogo SQLite:** marcas, variantes, productos, precios, blueprints e historial con rollback.
- **Exportación:** vía rápida 0% Photoshop (JPG de revisión/cambios y PDF CMYK 300 DPI con perfil ICC) y vía Photoshop para compilar fondos y `.tif` editables.
- **Empaquetado portable:** Python Embeddable oficial firmado por PSF + WebView2 (sin PyInstaller ni admin).

## Uso y desarrollo

Requisitos: Python 3.10+ en Windows (probado con 3.14) y `pip install -e ".[desktop]"`.

```powershell
# Abrir la app de escritorio
python -m autocarta.desktop_main --workspace .

# Suite rápida (configurada en pytest.ini) y completa
python -m pytest -q -p no:cacheprovider
python -m pytest -q -o "addopts=" -p no:cacheprovider

# Puerta de determinismo
python autocarta/scripts/check_determinism.py --scope all

# Empaquetado portable (solo bajo aviso de entrega)
python autocarta/scripts/build_portable_psf.py [--clean-day0]
```
