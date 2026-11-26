# Reporte de ejemplo (dataset sintético)

Salida real del comando `audit` sobre `data/fixtures/executions.jsonl` con la tabla de precios
ficticia `data/pricing/prices.json`. **Todo es sintético**: ejecuciones, agentes, modelos,
proveedores y tarifas. El costo es **simulado** y no representa gasto real.

| Archivo | Contenido |
|---|---|
| `audit-f3afb857b7bf.json` | reporte completo y estructurado |
| `audit-f3afb857b7bf.md` | resumen legible (lo mismo que imprime la terminal) |

El nombre son los primeros 12 caracteres del SHA-256 del JSON
(`f3afb857b7bf65625e077679fc8fc2259f16819c2541bf9fd266f74f87fbab90`). El reporte no incluye
fechas de generación ni rutas locales.

Regenerarlo (debe dar el mismo nombre y los mismos bytes):

```bash
uv run python -m auditor ingest data/fixtures/executions.jsonl --db /tmp/ejemplo.db
uv run python -m auditor audit --db /tmp/ejemplo.db --out-dir examples/synthetic-audit
# -> "sin cambios: ya existía un reporte idéntico"
```

`tests/test_examples.py` verifica en cada corrida que estos archivos coinciden byte a byte con el
motor. Si el motor cambia a propósito, hay que regenerarlos y revisar el diff.
