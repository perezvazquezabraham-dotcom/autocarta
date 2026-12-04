# Fábrica de QA Visual (dev-only)

Entorno de pruebas visuales con **Microsoft Edge headless** sobre copias desechables en `%TEMP%\autocarta_qa_runs\` (nunca toca `02_CARTAS` ni `01_AUTOCARTA_APP`, y nunca se empaqueta en entregas — validado por `tests/test_repo_invariants.py`).

## Escuadrones

| Escuadrón | Foco |
|---|---|
| **A** | Edición en vivo, vista previa, guías y ligas |
| **B** | Exportación e imprenta 300 DPI / Preprensa PDF / paridad de píxeles |
| **C** | UI real en Edge (1280×720, 1366×768, 1920×1080), modales y desbordes |
| **D** | Excels sucios, onboarding y ciclo de vida de proyectos |
| **E** | Estrés, fuentes en vivo y seguridad de rutas |

## Uso

Requisitos dev: Python de desarrollo con Playwright instalado + Microsoft Edge del sistema (`channel="msedge"`). Desde `autocarta\`:

```powershell
python tools\qa_harness\run_qa_factory.py                        # 5 escuadrones en paralelo
python tools\qa_harness\run_qa_factory.py --squads b,c --sequential
python tools\qa_harness\run_phase1_qa.py                         # 8 oráculos críticos (~16 s)
```

Consulta `--help` para banderas (`--squads`, `--sequential`, `--app-dir`, `--out-dir`).

## Salida

- Reportes en `out/qa_harness/factory_<fecha>/` (`QA_FACTORY_REPORT.md`, `qa_factory_results.json`, `squad_a/`…`squad_e/`) o `out/qa_harness/phase1_<fecha>/`.
- Código de salida `0` si todo pasó, distinto de `0` si hubo fallos.
