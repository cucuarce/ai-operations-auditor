# AI Operations Auditor

Sistema de **observabilidad y auditoría offline** para ejecuciones de agentes de IA y
automatizaciones. Lee logs y trazas exportados, los valida contra un contrato de datos
versionado y los persiste de forma idempotente y trazable para analizarlos.

> **Estado: Etapa 1** — modelo de datos, ingesta y dataset reproducible.
> El motor de métricas, la detección de patrones y las recomendaciones llegan en etapas siguientes.

## Qué analiza

- Ejecuciones de agentes y workflows, sus **intentos** (retries) y sus **steps**
  (`tool_call` / `llm_call`), reconstruidos a partir de eventos `started` / `finished`.
- Estados terminales, tipo y código de error, latencias calculables, tokens reportados,
  proveedor y modelo, cuando el sistema de origen los informa.
- Calidad de los propios datos: líneas inválidas, duplicados, conflictos, entidades sin cierre,
  campos sensibles filtrados.

## Qué NO hace

- **No actúa sobre sistemas externos**: no reintenta, no corrige, no recupera ejecuciones.
- No se conecta a cuentas, APIs ni proveedores de LLM; sólo lee archivos JSONL locales.
- No monitorea en tiempo real: trabaja sobre exports, offline.
- **No inventa datos faltantes**: si no hay tokens, tiempo de fin o causa de error, queda `NULL`
  y se reporta como tal. Tampoco estima costos (requiere una tabla de precios explícita, Etapa 2).
- No almacena contenido de conversaciones (prompts, respuestas) ni datos personales: el contrato
  no tiene campos para eso y una política explícita filtra o rechaza lo sensible.

## Instalación

Requiere Python 3.12 y [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

## Uso

```bash
uv run audit validate data/fixtures/executions.jsonl   # valida sin escribir nada
uv run audit ingest   data/fixtures/executions.jsonl   # importa a ./audit.db
uv run audit ingest   data/fixtures/executions.jsonl   # re-importar: 0 nuevos, todo duplicado
uv run audit summary                                   # conteos básicos
```

Opciones: `--db <ruta>` (o variable `AUDIT_DB`) y `ingest --strict` (todo-o-nada).

> En Windows con *Smart App Control* / *Application Control* activo, el ejecutable `audit.exe`
> que genera uv puede ser bloqueado. La alternativa equivalente es `uv run python -m auditor …`.

Códigos de salida: `0` sin problemas · `1` hubo líneas inválidas o conflictos · `2` error de uso.

Ejemplo (`ingest` de un archivo con conflictos, tras importar el dataset principal):

```text
Ingesta: data/fixtures/edge_cases/conflicts.jsonl
  líneas:              5 (vacías: 0)
  eventos aceptados:   1
  duplicados exactos:  0
  conflictos:          4
  líneas inválidas:    0
  campos filtrados:    0

Conflictos (no se sobrescribió nada):
  línea 1 [event_id_conflict] evt-exe-0001-finished: event_id ya registrado con contenido distinto; se conserva el original
  línea 2 [lifecycle_conflict] evt-exe-0002-finished-relog: execution 'exe-0002' ya tiene un evento 'finished' (evt-exe-0002-finished)
  línea 3 [parent_mismatch] evt-exe-0004-a1-s9-started: attempt 'exe-0003-a1' ya pertenece a execution 'exe-0003'
  línea 5 [event_id_conflict] evt-exe-9001-started: event_id ya registrado con contenido distinto; se conserva el original
```

## Modelo de datos

Ver **[docs/data_contract.md](docs/data_contract.md)**: conceptos, campos, invariantes, política
de datos sensibles y ejemplos. En resumen:

- **Evento** = unidad de ingesta (una línea JSONL), inmutable, con `event_id` único.
- **Ejecución** → 1..N **intentos** (retries enlazados con `retry_of_attempt_id`) → 0..N **steps**.
- En SQLite, `events` es la única fuente de verdad; `v_executions`, `v_attempts` y `v_steps` son
  vistas derivadas (latencia sólo cuando existen inicio y fin).

## Ingesta: garantías

| Situación | Resultado |
|---|---|
| Mismo archivo importado dos veces | 0 eventos nuevos; todos contados como duplicados |
| Mismo `event_id` con contenido distinto | `event_id_conflict`: se registra, no se sobrescribe |
| Segundo `finished` para una misma entidad | `lifecycle_conflict` |
| Attempt/step que cambia de padre | `parent_mismatch` |
| Línea inválida | se registra con número de línea y motivo (sin eco del valor) |
| Campo sensible en `metadata` / `error.message` | se filtra / enmascara y queda registrado |
| Secreto en un campo estructural o campo fuera del contrato | evento rechazado |

Cada evento guarda su procedencia (`ingest_run_id`, `source_line`) y su payload canónico con hash.
El orden temporal se obtiene por `timestamp` normalizado a UTC; importar el mismo contenido en
otro orden produce exactamente las mismas entidades.

## Dataset sintético

Generado de forma determinística por [`src/auditor/fixtures.py`](src/auditor/fixtures.py)
(semilla fija). Todo es ficticio.

```bash
uv run python -m auditor.fixtures      # regenera data/fixtures/
```

| Archivo | Contenido |
|---|---|
| `executions.jsonl` | 42 ejecuciones / 407 eventos: éxitos, timeouts, HTTP 429, fallos de herramienta, respuestas inválidas, retries exitosos y agotados, ejecuciones lentas, alto consumo de tokens, campos opcionales ausentes, ejecución sin cierre, cancelación, fallo sin causa informada |
| `edge_cases/duplicates.jsonl` | duplicados exactos y semánticos (mismo instante con otro offset) |
| `edge_cases/conflicts.jsonl` | los tres tipos de conflicto |
| `edge_cases/invalid.jsonl` | 17 líneas inválidas de distintos tipos, 2 válidas y 1 vacía |
| `edge_cases/sensitive.jsonl` | datos sensibles ficticios para probar la política |

Un test verifica que los archivos versionados coinciden byte a byte con el generador.

## Estructura

```
src/auditor/
  schema.py     contrato de datos (Pydantic) e invariantes por evento
  sanitize.py   política de datos sensibles
  storage.py    esquema SQLite y vistas derivadas
  ingest.py     parseo, validación, idempotencia y conflictos
  summary.py    conteos y chequeos de integridad
  cli.py        comandos ingest / validate / summary
  fixtures.py   generador determinístico del dataset
data/fixtures/  dataset sintético versionado
docs/           contrato de datos
tests/          pytest
```

## Desarrollo

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

## Roadmap

- **Etapa 1 (actual)**: contrato de datos, ingesta, dataset.
- **Etapa 2**: motor de métricas (tasas de éxito, latencias p50/p95, retries, tokens, costos con
  tabla de precios explícita) y detección de patrones de fallo.
- Etapas posteriores: recomendaciones fundamentadas en evidencia y visualización.
