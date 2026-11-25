# Motor de auditoría (Etapa 2)

El motor lee las vistas derivadas de la Etapa 1 (`v_executions`, `v_attempts`, `v_steps`) y
produce métricas, costos estimados y hallazgos. No modifica la base, no consulta servicios
externos, no usa LLMs y no ejecuta acciones correctivas.

```bash
uv run python -m auditor ingest data/fixtures/executions.jsonl --db audit.db
uv run python -m auditor audit --db audit.db                # reportes en ./reports/
uv run python -m auditor audit --db audit.db --out-dir otra/carpeta --prices mi_tabla.json --quiet
```

| Módulo | Responsabilidad |
|---|---|
| `metrics.py` | confiabilidad, incidentes deduplicados, latencia y percentiles |
| `costs.py` | tokens, tabla de precios versionada, costo por llamada y cobertura |
| `findings.py` | reglas de hallazgos, umbrales y criterios de severidad |
| `report.py` | ensamblado del reporte, JSON, Markdown y escritura sin sobrescribir |

## 1. Principios

1. **Cada tasa declara su denominador** (`numerator`, `denominator`, `denominator_definition`).
2. **Lo incompleto se cuenta aparte, nunca se completa**: una ejecución sin cierre no entra en la
   tasa de éxito ni en la latencia; un `NULL` de tokens no es 0.
3. **Execution, attempt y step se miden por separado**. Un retry es un attempt nuevo de la misma
   ejecución, no una ejecución nueva.
4. **Determinismo**: mismo contenido de eventos + misma tabla de precios + mismos umbrales ⇒ el
   mismo reporte byte a byte, sin importar el orden de importación ni las re-importaciones.

## 2. Confiabilidad

| Métrica | Definición |
|---|---|
| Ejecuciones por status | `succeeded`, `failed`, `timed_out`, `cancelled` y `sin_cierre`, por separado |
| Tasa de éxito | `succeeded / ejecuciones con cierre`. El denominador incluye todos los status terminales (también `cancelled`). Excluye las ejecuciones sin cierre |
| Ejecuciones con reintentos | ejecuciones con más de un attempt observado; se separan las recuperadas (terminaron `succeeded`) de las que fallaron igual |
| Attempts por ejecución | distribución, media y máximo sobre las ejecuciones con al menos un attempt |
| Attempts fallidos / recuperados | fallido = `failed` o `timed_out`. Recuperado = la misma ejecución tiene un attempt **posterior** (`attempt_number` mayor) exitoso. Si falta `attempt_number`, no se afirma la recuperación |
| Steps fallidos | `failed` o `timed_out` sobre steps con cierre, por tipo |

`cancelled` es una interrupción, no un error: aparece en los conteos por status pero no genera
incidentes.

### Incidentes: un fallo se cuenta una vez

Un mismo HTTP 429 suele aparecer en el `step.finished`, en el `attempt.finished` y en el
`execution.finished`. Contar esos tres reportes como tres errores inflaría los números. Por eso:

- cada **step** fallido es un incidente;
- un **attempt** fallido es un incidente sólo si ninguno de sus steps falló;
- una **execution** fallida es un incidente sólo si su **último** attempt (mayor
  `attempt_number`) no falló ni tiene steps fallidos. Un attempt fallido que un retry posterior
  superó no explica el fallo final. Si ningún attempt tiene número, cualquier attempt fallido se
  toma como origen (criterio conservador).

Ejemplos:

- 429 en `a1`, `a2` exitoso, y después la ejecución falla por otra causa: son 2 incidentes. Un
  test de regresión lo cubre.
- Dos steps fallidos del mismo attempt con el mismo código: son 2 incidentes. Los incidentes se
  identifican por la entidad, nunca por la combinación de tipo y código.

Tipo y código salen del propio registro. Si no se informaron quedan como `no_informado` y no se
heredan de otro nivel. El reporte muestra ambos números: en el dataset hay **25 reportes de error
en eventos y 11 incidentes**.

Cada attempt de un retry es un incidente propio: tres 429 en tres intentos son tres ocurrencias.
Para no confundir una ejecución problemática con un patrón general, las reglas de concentración
exigen además un mínimo de ejecuciones distintas (§5).

## 3. Latencia

- Latencia de una ejecución = `fin − inicio`. Sólo se calcula si existen ambos timestamps.
- **No se suman duraciones de steps**: la latencia de ejecución incluye esperas entre reintentos
  (backoff) y tiempo fuera de los steps. Los steps podrían además ser concurrentes.
- Grupos: todas, sin reintentos y con reintentos. Cada grupo informa `n`, mínimo, p50, p95 y
  máximo, y la cantidad de ejecuciones excluidas por falta de inicio o fin.
- **Método de percentiles: rango más cercano (nearest-rank), sin interpolación.** Se ordena la
  muestra ascendente y se toma el valor en la posición `ceil(q × n)` (contando desde 1). Siempre
  devuelve una latencia realmente observada y no depende del orden de entrada.
- **Muestra mínima**: p50 se publica con `n ≥ 5` y p95 con `n ≥ 20`. Debajo de eso queda `null`
  con una nota. Con n < 20, `ceil(0,95 × n) = n`, así que el "p95" sería el máximo. Mín y máx se
  publican siempre.

## 4. Tokens y costos

### Tokens

Existen sólo en `step.finished` de tipo `llm_call`, así que no hay doble conteo entre niveles.

- Llamadas con usage completo, parcial (sólo una categoría) o sin usage, y llamadas sin cierre.
- **Tokens conocidos**: suma de lo reportado. Es una **cota inferior** del consumo real cuando hay
  llamadas sin usage o con usage parcial.
- Desglose por proveedor/modelo (`(desconocido)` si no se informó) y por resultado del attempt
  (`succeeded`, `failed`, `cancelled`, `sin_cierre`). Los tokens de attempts fallidos, incluidos
  los de retries, se cuentan.

### Tabla de precios

[`data/pricing/prices.json`](../data/pricing/prices.json) es un archivo local versionado:

- `table_version`, `currency` y `notice`.
- `fictitious`, obligatorio. Con `true`, el reporte presenta el importe como **costo simulado**
  ("no es gasto real"); con `false`, como costo estimado, que tampoco es un importe facturado.
- Una entrada por proveedor/modelo y período, con `effective_from` (inclusivo), `effective_to`
  (exclusivo, o `null`), tarifas por millón de tokens de entrada y de salida, y `source`.

Validaciones al cargarla:

- Las tarifas se escriben como **string decimal** con hasta 4 decimales; los floats JSON se
  rechazan. Se calcula con `Decimal`, así que el costo es exacto.
- No puede haber **períodos superpuestos** para un mismo proveedor/modelo: una fecha tendría dos
  precios posibles.
- `effective_to` debe ser posterior a `effective_from`.

Rige la tarifa vigente al **inicio** de la llamada. El reporte incluye la versión y el SHA-256 de
la tabla usada, y cada llamada indica qué entrada se aplicó.

> **Las tarifas incluidas son ficticias**, igual que los modelos del dataset sintético. Para datos
> reales hay que reemplazarlas por tarifas verificadas, con fuente y fecha. El auditor nunca
> consulta precios externos.

### Costo por llamada y cobertura

Una llamada tiene costo calculable sólo si se cumplen todas estas condiciones; si no, queda **no
calculable**, con todos sus motivos:

| Motivo | Condición que falla |
|---|---|
| `step_not_closed` | la llamada tiene cierre observado |
| `missing_provider` / `missing_model` | se conocen proveedor y modelo |
| `missing_usage` | se reportaron tokens |
| `partial_usage` | se reportaron entrada **y** salida |
| `no_price_for_model` | la tabla tiene ese proveedor/modelo |
| `no_price_at_date` | alguna tarifa estaba vigente en ese instante |

- **Costo calculable** = suma de las llamadas calculables. Con las mismas tarifas, el total sería
  **mayor o igual**: las no calculables nunca se suman como 0. Si un grupo no tiene ninguna llamada calculable, su costo es
  `null` y no `0`.
- **Cobertura** = llamadas calculables / steps `llm_call` observados, con o sin cierre. Se informa
  siempre junto al costo, con el desglose por motivo.
- Una llamada puede tener más de un motivo. `not_costed` cuenta llamadas únicas: en el dataset son
  6 llamadas, mientras que los motivos suman 9.
- Un `0` reportado por el proveedor sí es un dato: esa llamada cuesta 0.
- Fuera de alcance: el costo propio de herramientas (`tool_call`) y categorías de tokens que el
  contrato v1.0 no transporta (cacheados, de razonamiento). No hizo falta ampliar el contrato: con
  las categorías actuales, una tarifa de entrada/salida alcanza.

## 5. Hallazgos

Reglas determinísticas en `findings.py`. Cada hallazgo incluye:

- `rule` e `id` estable;
- `metric`, con numerador, denominador y su definición;
- `evidence`, con los IDs de execution, attempt y step y, según la regla, detalle por ejecución;
- `severity` y `severity_reason`;
- `recommendation`.

Las recomendaciones son textos fijos por regla, completados con los datos del hallazgo: no se
generan con un LLM. Describen qué revisar, no afirman causas.

### Umbrales (`Thresholds`, se copian en el reporte)

| Regla | Dispara cuando | Severidad |
|---|---|---|
| `error_type_concentration:<tipo>` | un tipo de error reúne ≥ 3 incidentes, ≥ 25 % del total y aparece en ≥ 2 ejecuciones distintas. `no_informado` no participa | alta si ≥ 50 % de los incidentes; si no, media |
| `tool_failure_rate:<tool>` | una herramienta tiene ≥ 2 fallos, en ≥ 2 ejecuciones, y una tasa de fallo ≥ 10 % sobre sus llamadas con cierre | alta si la tasa es ≥ 25 %; si no, media |
| `retries_exhausted` | ejecuciones con más de un attempt que terminaron `failed`/`timed_out` | alta |
| `retries_recovered` | ejecuciones con más de un attempt que terminaron `succeeded` | baja |
| `slow_executions` | latencia > 3 × p50 de las ejecuciones con latencia medible. Requiere una línea base de n ≥ 20; si no, la regla figura como **no evaluada** | media |
| `high_token_consumption` | ejecuciones con ≥ 50.000 tokens conocidos (entrada + salida) | media |
| `incomplete_records:executions_without_end` / `executions_without_start` | entidades sin cierre o sin inicio | media |
| `incomplete_records:failures_without_error_info` | registros fallidos sin `error.type` | baja |
| `incomplete_records:llm_calls_without_cost_data` | llamadas sin proveedor, modelo o usage completo | baja |
| `incomplete_records:llm_calls_without_price` | llamadas cuyo modelo no tiene tarifa vigente | baja |

### Criterios de severidad

- **alta**: asociado a ejecuciones que terminaron sin éxito de forma repetida, o a una
  concentración mayoritaria de incidentes o fallos.
- **media**: degrada confiabilidad, latencia o costo, o impide medir ejecuciones enteras.
- **baja**: informativo, o limita la precisión de una métrica sin impedir la auditoría.

Los umbrales son explícitos, no aprendidos. Con muestras chicas una tasa puede variar mucho, y el
umbral de tokens es fijo: no distingue tareas que legítimamente consumen más.

## 6. Reportes

`audit` genera dos archivos en `--out-dir` (por defecto `reports/`, ignorado por git):

- `audit-<hash>.json`: reporte completo y estructurado (`reliability`, `latency`, `tokens`,
  `cost`, `findings`, `data_quality`), con detalle por ejecución y por llamada.
- `audit-<hash>.md`: resumen legible; es lo mismo que se imprime en terminal (salvo `--quiet`).

**No sobrescritura**: `<hash>` son los primeros 12 caracteres hexadecimales del SHA-256 del JSON.

- Un reporte con otro contenido recibe otro nombre.
- Si el mismo reporte ya existía, no se reescribe e informa "sin cambios".
- Si un archivo con ese nombre fue editado a mano, termina con código 2 sin tocarlo.

**Determinismo**:

- El reporte no incluye fecha de generación, rutas ni el número de corridas de ingesta.
- La calidad de datos usa conteos distintos, así que re-importar un archivo no cambia el reporte.
- Identifica sus entradas con la huella de los eventos (`events_sha256`) y la de la tabla de
  precios.

Códigos de salida: `0` reporte generado o ya existente · `2` error de uso (base o tabla de precios
inexistente o inválida, o un archivo de reporte en conflicto).

## 7. Cobertura parcial y limitaciones

- **Costo**: siempre es una cota inferior acompañada de su cobertura. En el dataset faltan
  provider/model en 2 llamadas, 1 tiene usage parcial y 5 fallidas por 429 no reportan usage.
- **Latencia con reintentos**: n = 4, así que no se publican percentiles, sólo mín y máx.
- **p95 global**: con n = 41, el p95 nearest-rank es el 3.er valor más alto. Es sensible a pocos
  casos.
- **Línea base de "lenta"**: es global, no por agente o workflow. Un workflow largo por diseño
  puede marcarse como lento; separar por sujeto exigiría más muestra (~10 ejecuciones por sujeto
  en el dataset).
- **Incidentes**: dos steps fallidos en un mismo attempt cuentan como dos incidentes. Un fallo sin
  tipo informado queda `no_informado`, sin heredar el tipo de otro nivel.
- **Attempt fallido con algún step fallido**: se trata como propagación aunque informe otro tipo
  de error, porque los eventos no indican si el fallo del attempt es independiente. El criterio es
  conservador y puede subcontar; en el dataset no hay ningún caso (todos los padres repiten el
  error de su step).
- **Recuperación de attempts**: se deduce por `attempt_number`; sin ese dato no se afirma.
- **Hallazgos**: describen correlaciones observadas. Una concentración de 429 no prueba que el
  backoff sea la causa.
- **Precios**: ficticios, y sin categorías de tokens cacheados o de razonamiento (contrato v1.0).
  Tampoco hay costo de herramientas.
- **Política de datos sensibles sin versión**: sigue pendiente de la auditoría de la Etapa 1;
  afecta la idempotencia de la ingesta, no el motor.
