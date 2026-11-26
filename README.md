# AI Operations Auditor

Sistema de **observabilidad y auditoría offline** para ejecuciones de agentes de IA y
automatizaciones. Lee logs y trazas exportados, los valida contra un contrato de datos
versionado y los persiste de forma idempotente y trazable para analizarlos.

> **Estado: Etapa 3**. Ya incluye el modelo de datos, la ingesta y el dataset (Etapa 1) y el
> motor de auditoría (Etapa 2): métricas de confiabilidad y latencia, tokens, costos con cobertura
> explícita y hallazgos por reglas determinísticas. La Etapa 3 agrega un **dashboard Streamlit
> local y de sólo lectura** que muestra esos resultados.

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
  y se reporta como tal. Un costo sólo se estima con una tarifa explícita de la tabla local; lo
  que no se puede calcular se informa como no calculable, nunca como 0.
- No usa LLMs: los hallazgos y recomendaciones salen de reglas fijas y documentadas.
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
uv run audit audit                                     # métricas, costos y hallazgos
```

Opciones:

- `--db <ruta>` (o la variable `AUDIT_DB`).
- `ingest --strict`: todo-o-nada.
- `audit --out-dir <dir>`: por defecto `reports/`.
- `audit --prices <tabla.json>`: por defecto `data/pricing/prices.json`.
- `audit --quiet`.

> En Windows con *Smart App Control* / *Application Control* activo, el ejecutable `audit.exe`
> que genera uv puede ser bloqueado. La alternativa equivalente es `uv run python -m auditor …`.

Códigos de salida: `0` sin problemas · `1` hubo líneas inválidas o conflictos (ingest/validate) ·
`2` error de uso.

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

## Auditoría

Detalle completo, con método, umbrales y limitaciones, en
**[docs/audit_engine.md](docs/audit_engine.md)**.

| Área | Qué calcula | Cómo leerlo |
|---|---|---|
| Confiabilidad | ejecuciones por status (incluye `sin_cierre`), tasa de éxito, retries recuperados y agotados, attempts por ejecución, attempts y steps fallidos | toda tasa trae numerador y denominador; las ejecuciones sin cierre quedan fuera de la tasa y se cuentan aparte |
| Errores | incidentes por tipo y código | un fallo cuenta una vez, en el nivel más profundo donde se observó. En el dataset hay 25 reportes de error en eventos y 11 incidentes |
| Latencia | por ejecución; mín, p50, p95 y máx para todas, sin y con reintentos | sólo con inicio y fin observados; percentil por rango más cercano; p50 desde n ≥ 5 y p95 desde n ≥ 20 |
| Tokens | entrada y salida conocidas, por proveedor/modelo y por resultado del attempt (incluye attempts fallidos) | lo conocido es una cota inferior si hay llamadas sin usage o con usage parcial |
| Costo | costo por llamada con una tabla local versionada y su cobertura | **costo calculable + cobertura**, presentado como **simulado** si la tabla es ficticia; una llamada sin modelo, usage completo o tarifa vigente es "no calculable" |
| Hallazgos | concentración de errores, fallos por herramienta, retries, ejecuciones lentas, alto consumo y registros incompletos | regla, métrica con denominador, IDs de evidencia, severidad con criterio y recomendación prudente; describen correlaciones, no causas |

Resultado sobre el dataset sintético:

- Tasa de éxito: 82,9 % (34/41), más 1 ejecución sin cierre.
- 4 ejecuciones con retries: 2 recuperadas y 2 agotadas.
- p50 de latencia: 3.914 ms (n = 41).
- Costo simulado calculable: 0,391 USD, con tarifas ficticias (no es gasto real) y 87,5 % de
  cobertura (42/48 llamadas).
- 10 hallazgos: 1 alta, 6 media y 3 baja.

El reporte se escribe como `reports/audit-<hash>.json` y `.md`. Es determinístico, y el nombre
deriva del contenido, así que nunca pisa un reporte anterior.

> La tabla [`data/pricing/prices.json`](data/pricing/prices.json) tiene **tarifas ficticias**
> para los modelos ficticios del dataset. No hay precios reales ni consultas externas.

## Dashboard (opcional)

Es local y de sólo lectura. Muestra lo que calcula el motor: no redefine métricas ni reglas.

```bash
# 1. Preparación explícita, fuera del dashboard: reconstruir la base desde el JSONL versionado.
uv sync --extra dashboard
uv run python -m auditor ingest data/fixtures/executions.jsonl --db audit.db

# 2. Ejecución, desde la raíz del proyecto. Las opciones de Streamlit van antes del script;
#    las del dashboard, después de `--`.
uv run --extra dashboard streamlit run --server.address 127.0.0.1 --browser.gatherUsageStats false src/auditor/dashboard/app.py -- --db audit.db
# -> http://127.0.0.1:8501
```

Los flags `--server.address 127.0.0.1` y `--browser.gatherUsageStats false` garantizan que el
servidor escuche sólo en esta máquina y sin telemetría aunque no se lea `.streamlit/config.toml`
(Streamlit sólo lo busca en el directorio actual). Las rutas relativas (`--db audit.db`, el script)
se resuelven desde el directorio actual; la tabla de precios por defecto, desde la raíz del
proyecto. Si 8501 está ocupado, agregar `--server.port <puerto>` antes del script.

Vistas:

- **Estado operativo**: status, tasa de éxito con denominador, sin cierre separado de fallidas,
  retries, latencia con `n` y advertencias de datos.
- **Incidentes y hallazgos**: incidentes deduplicados por tipo y por herramienta o modelo, y
  hallazgos con regla, métrica, severidad y recomendación. Un botón por cada ejecución de la
  evidencia abre esa ejecución en el explorer.
- **Tokens y costos**: tokens conocidos, **costo SIMULADO** con tarifas ficticias, cobertura
  42/48 y una fila por llamada no calculable.
- **Execution Explorer**: attempts con cadena `retry_of`, steps, eventos en orden cronológico, e
  incidentes y hallazgos de la ejecución. Hay accesos directos a `exe-0007`, `exe-0016` y
  `exe-0031`.

Detalle en [docs/dashboard.md](docs/dashboard.md).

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
  metrics.py    confiabilidad, incidentes y latencia
  costs.py      tokens, tabla de precios y costo estimado
  findings.py   reglas de hallazgos y umbrales
  report.py     reporte JSON / Markdown
  cli.py        comandos ingest / validate / summary / audit
  dashboard/    dashboard Streamlit opcional (data.py: adaptación sin Streamlit; app.py: UI)
  fixtures.py   generador determinístico del dataset
data/fixtures/  dataset sintético versionado
data/pricing/   tabla local de precios (ficticia)
docs/           contrato de datos, motor de auditoría y dashboard
.streamlit/     configuración local (sólo 127.0.0.1, sin telemetría)
tests/          pytest
```

## Desarrollo

```bash
uv run --extra dashboard pytest   # sin el extra, los tests de renderizado se omiten
uv run ruff check . && uv run ruff format --check .
```

## Roadmap

- **Etapa 1**: contrato de datos, ingesta, dataset.
- **Etapa 2**: motor de auditoría, con métricas, costos con cobertura y hallazgos con evidencia.
- **Etapa 3 (actual)**: dashboard local de sólo lectura.
