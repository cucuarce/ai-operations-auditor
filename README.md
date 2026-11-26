# AI Operations Auditor

[![CI](https://github.com/cucuarce/ai-operations-auditor/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/cucuarce/ai-operations-auditor/actions/workflows/ci.yml)

**Auditoría offline y trazable de ejecuciones de agentes de IA y automatizaciones.** Convierte
logs exportados en métricas de confiabilidad, latencia, tokens y costo, con un denominador
explícito en cada tasa, incidentes sin doble conteo y hallazgos que llevan hasta los eventos que
los originaron.

> [!IMPORTANT]
> **Todo lo que se muestra en este repositorio es sintético.** Las 42 ejecuciones, los agentes,
> los proveedores (`provider-a`, `provider-b`) y los modelos (`model-a-small`…) son inventados.
> Las tarifas de [`data/pricing/prices.json`](data/pricing/prices.json) son **ficticias**, así
> que todo costo es **simulado**: no es gasto real ni refleja precios de ningún proveedor. El
> auditor no se conecta a ningún sistema real.

## El problema

Cuando un agente o un workflow falla, los logs suelen decir *qué* pasó, pero responder
preguntas operativas simples es sorprendentemente fácil de hacer mal:

- Un mismo HTTP 429 aparece en el step, en el intento y en la ejecución: ¿es 1 error o 3?
- Una ejecución que nunca reportó cierre, ¿cuenta como fallida?
- Si 5 llamadas no reportaron tokens, ¿el costo total es "lo sumado" o una cota inferior?
- Un retry, ¿es una ejecución nueva o un intento más de la misma?

El auditor responde con reglas explícitas: cada tasa declara numerador y denominador, lo
incompleto se cuenta aparte y nunca se completa con 0, y cada hallazgo enumera los IDs de su
evidencia.

## Capacidades

| Capacidad | Qué hace |
|---|---|
| **Ingesta** | Valida JSONL contra un [contrato versionado](docs/data_contract.md) (Pydantic), es idempotente, detecta conflictos sin sobrescribir y filtra datos sensibles antes de persistir. |
| **Métricas** | Ejecuciones por status, tasa de éxito, retries recuperados y agotados, latencia con percentiles nearest-rank y muestra mínima. |
| **Incidentes** | Un fallo se cuenta una vez, en el nivel más profundo donde se observó (25 reportes de error → 11 incidentes). |
| **Costos simulados** | Costo por llamada con una tabla local versionada y `Decimal`, siempre con **cobertura** y motivos de lo no calculable. |
| **Hallazgos** | Reglas determinísticas con métrica, denominador, severidad con criterio y recomendación fija (sin LLM). |
| **Trazabilidad** | Cada evento guarda archivo, línea y hash; cada hallazgo lista IDs de execution, attempt y step. |
| **Dashboard** | Streamlit local y de sólo lectura sobre los resultados del motor (opcional). |

## Arquitectura y flujo de datos

```
data/fixtures/*.jsonl ──► ingest ──► SQLite (events = única fuente de verdad)
   (contrato v1.0)        │              │  vistas derivadas: v_executions, v_attempts, v_steps
                          │              ▼
       validación,        │      motor de auditoría ◄── data/pricing/prices.json (ficticia)
       idempotencia,      │   metrics · costs · findings
       conflictos,        │              │
       datos sensibles    │              ├──► reports/audit-<sha12>.json / .md  (determinístico)
                          │              └──► dashboard Streamlit (mode=ro, 127.0.0.1)
```

- Ejecución → 1..N **intentos** (retries enlazados con `retry_of_attempt_id`) → 0..N **steps**
  (`tool_call` / `llm_call`), reconstruidos a partir de eventos `started` / `finished`.
- El motor no escribe en la base, no consulta servicios externos y no ejecuta acciones.
- Mismos eventos + misma tabla de precios ⇒ el mismo reporte byte a byte, sin importar el
  orden de importación.

Detalle: [contrato de datos](docs/data_contract.md) · [motor de auditoría](docs/audit_engine.md)
· [dashboard](docs/dashboard.md).

## Resultados sobre el dataset sintético

Salida real, versionada en [`examples/synthetic-audit/`](examples/synthetic-audit/) y verificada
por un test en cada corrida.

| Métrica | Valor | Denominador / límite |
|---|---|---|
| Ejecuciones | 42 (407 eventos) | 34 `succeeded`, 4 `failed`, 2 `timed_out`, 1 `cancelled`, 1 sin cierre |
| Tasa de éxito | 82,9 % (34/41) | sobre ejecuciones con cierre; la ejecución sin cierre queda fuera y no cuenta como fallida |
| Retries | 4 ejecuciones | 2 recuperadas y 2 agotadas |
| Latencia | p50 3.914 ms · p95 33.050 ms | n = 41; el p95 nearest-rank con n = 41 es sensible a pocos casos; con reintentos n = 4, sin percentiles |
| Incidentes | 11 | a partir de 25 reportes de error en eventos; 4 son `rate_limit`/429 |
| Tokens conocidos | 361.512 entrada · 32.224 salida | **cota inferior**: 5 llamadas sin usage y 1 con usage parcial |
| Costo **simulado** | 0,3912614 USD | cobertura 87,5 % (42/48 llamadas); las 6 no calculables no se suman como 0 |
| Hallazgos | 10 | 1 alta, 6 media, 3 baja |

Los hallazgos describen correlaciones observadas, no causas: una concentración de 429 no prueba
que el backoff sea el problema.

### Tres casos para recorrer

| Ejecución | Qué muestra |
|---|---|
| `exe-0007` | **429 y recuperación.** El intento 1 falla con `rate_limit`/429 en un `llm_call`; el intento 2 (`retry_of = exe-0007-a1`) termina bien. Es 1 incidente, no 3. La llamada fallida no reportó tokens, así que su costo queda no calculable (`missing_usage`). Aparece en `retries_recovered` y en la concentración de `rate_limit`. |
| `exe-0016` | **Retries agotados.** Tres intentos encadenados, los tres con 429; la ejecución termina `failed`. Son 3 incidentes, uno por intento. Es la evidencia del único hallazgo de severidad alta (`retries_exhausted`, 2/42). |
| `exe-0031` | **Consumo elevado.** Un intento exitoso cuyo `llm_call` reporta 182.400 tokens de entrada y 7.950 de salida (costo simulado 0,08568 USD). Dispara `high_token_consumption` (umbral fijo: ≥ 50.000 tokens por ejecución). |

## Inicio rápido

Requiere Python 3.12 y [uv](https://docs.astral.sh/uv/). No hace falta ninguna clave, API ni base
previa: la base SQLite se reconstruye desde el JSONL versionado.

```bash
# 1. Instalar (el extra "dashboard" es opcional)
uv sync --extra dashboard

# 2. Validar e ingerir el dataset sintético
uv run python -m auditor validate data/fixtures/executions.jsonl
uv run python -m auditor ingest   data/fixtures/executions.jsonl --db audit.db

# 3. Auditar: imprime el resumen y escribe reports/audit-<hash>.json y .md
uv run python -m auditor audit --db audit.db

# 4. Dashboard local, desde la raíz del proyecto
uv run --extra dashboard streamlit run --server.address 127.0.0.1 --browser.gatherUsageStats false src/auditor/dashboard/app.py -- --db audit.db
# -> http://127.0.0.1:8501
```

- `uv run audit …` es un alias equivalente. En Windows con *Smart App Control* el ejecutable
  `audit.exe` puede quedar bloqueado; `python -m auditor` funciona siempre.
- Otros comandos y opciones: `summary`, `--db` (o `AUDIT_DB`), `ingest --strict`,
  `audit --out-dir`, `audit --prices`, `audit --quiet`.
- Códigos de salida: `0` sin problemas · `1` líneas inválidas o conflictos en
  `ingest`/`validate` · `2` error de uso.
- Los flags de Streamlit van antes del script y garantizan escucha sólo en `127.0.0.1` y sin
  telemetría aunque no se lea `.streamlit/config.toml`. Ver [docs/dashboard.md](docs/dashboard.md).

### Garantías de la ingesta

| Situación | Resultado |
|---|---|
| Mismo archivo importado dos veces | 0 eventos nuevos; todos contados como duplicados |
| Mismo `event_id` con contenido distinto | `event_id_conflict`: se registra, no se sobrescribe |
| Segundo `finished` para una misma entidad | `lifecycle_conflict` |
| Attempt o step que cambia de padre | `parent_mismatch` |
| Línea inválida | se registra con número de línea y motivo, sin eco del valor |
| Dato sensible en `metadata` o `error.message` | se filtra o enmascara y queda registrado |
| Secreto en un campo estructural o campo fuera del contrato | evento rechazado |

## Capturas del dashboard

Capturas reales del dashboard local sobre el **dataset sintético** (las cifras son las de la
tabla de resultados).

**Estado operativo**: métricas de confiabilidad y estados.

![Vista Estado operativo: 42 ejecuciones, tasa de éxito 82,9 %, retries recuperados y agotados, y ejecuciones por status](docs/img/dashboard_overview.png)

**Incidentes y hallazgos**: diagnóstico y evidencia.

![Vista Incidentes y hallazgos: hallazgos ordenados por severidad, con regla, métrica, denominador, recomendación y enlaces a las ejecuciones de evidencia](docs/img/dashboard_findings.png)

**Execution Explorer**: `exe-0016`, tres intentos fallidos por HTTP 429.

![Vista Execution Explorer de exe-0016: status failed, tres attempts encadenados por retry, todos con rate_limit 429](docs/img/dashboard_explorer.png)

## Tests

```bash
uv run --extra dashboard python -m pytest    # sin el extra, los tests de AppTest se omiten
uv run ruff check . && uv run ruff format --check .
```

- Cubren contrato, política de datos sensibles, ingesta, motor, CLI, dashboard (AppTest:
  renderizado, navegación, sólo lectura y privacidad) y el reporte de ejemplo byte a byte.
- Un test verifica que el dataset versionado coincide byte a byte con su generador.
- [GitHub Actions](.github/workflows/ci.yml) corre Ruff y pytest con el extra del dashboard en
  Python 3.12 y falla si algún test queda omitido.

## Limitaciones

- **Offline y por lotes**: trabaja sobre exports; no monitorea en tiempo real ni actúa sobre
  sistemas (no reintenta, no corrige, no recupera).
- **Sin datos reales**: el dataset es sintético y las tarifas son ficticias. Para usarlo con datos
  reales hay que adaptar los logs al contrato v1.0 y reemplazar la tabla por tarifas verificadas
  con fuente y fecha.
- **Muestras chicas**: con 42 ejecuciones las tasas varían mucho; p50 sólo se publica con n ≥ 5
  y p95 con n ≥ 20.
- **Umbrales fijos**: no aprendidos y globales (no por agente o workflow).
- **Costo**: siempre parcial y acompañado de su cobertura; sin tokens cacheados ni de
  razonamiento, ni costo de herramientas.
- **Dashboard**: local, sin autenticación; la protección es escuchar sólo en `127.0.0.1`.

Más detalle en [docs/audit_engine.md §7](docs/audit_engine.md#7-cobertura-parcial-y-limitaciones)
y [docs/dashboard.md](docs/dashboard.md#limitaciones-y-decisiones-pendientes).

## Privacidad

- El contrato no tiene campos para prompts, respuestas ni datos personales, y rechaza campos no
  previstos.
- Una política explícita filtra claves sensibles de `metadata`, enmascara patrones en mensajes de
  error y rechaza eventos con secretos en campos estructurales. Cada filtrado se registra sin el
  valor original.
- La detección es **heurística**: no garantiza anonimización total (por ejemplo, no detecta
  nombres en texto libre). Ver [riesgo residual](docs/data_contract.md#6-política-de-datos-sensibles).
- Los "datos sensibles" de `data/fixtures/edge_cases/sensitive.jsonl` y de los tests son
  ficticios (dominios `example.com`, tarjeta de prueba `4111…`, claves `sk-test`) y existen para
  probar que nunca llegan a la base ni al dashboard.
- Sin LLMs, sin llamadas de red y sin telemetría del dashboard.

## Procedencia y licencia

- **Código**: licencia [MIT](LICENSE).
- **Dataset**: generado de forma determinística por
  [`src/auditor/fixtures.py`](src/auditor/fixtures.py) (semilla fija); se regenera con
  `uv run python -m auditor.fixtures`. No proviene de logs reales.
- **Tarifas**: inventadas para los modelos ficticios; no son precios de ningún proveedor.
- **Dependencias** (versiones exactas en `uv.lock`): pydantic y typer (MIT); streamlit
  (Apache-2.0), pandas (BSD-3-Clause) y altair (BSD), sólo con el extra `dashboard`; pytest y
  ruff (MIT) para desarrollo. Todas son compatibles con MIT.

## Estructura

```
src/auditor/
  schema.py     contrato de datos (Pydantic) e invariantes por evento
  sanitize.py   política de datos sensibles
  storage.py    esquema SQLite, vistas derivadas y conexión de sólo lectura
  ingest.py     parseo, validación, idempotencia y conflictos
  summary.py    conteos y chequeos de integridad
  metrics.py    confiabilidad, incidentes y latencia
  costs.py      tokens, tabla de precios y costo estimado
  findings.py   reglas de hallazgos y umbrales
  report.py     reporte JSON / Markdown
  cli.py        comandos ingest / validate / summary / audit
  dashboard/    dashboard Streamlit (data.py: adaptación sin Streamlit; app.py: UI)
  fixtures.py   generador determinístico del dataset
data/fixtures/  dataset sintético versionado (principal y casos borde)
data/pricing/   tabla local de precios ficticia
examples/       reporte de ejemplo generado del dataset sintético
docs/           contrato de datos, motor de auditoría, dashboard y capturas (img/)
tests/          pytest
```
