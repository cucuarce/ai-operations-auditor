# Contrato de datos — `schema_version: "1.0"`

Fuente de verdad ejecutable: [`src/auditor/schema.py`](../src/auditor/schema.py) (Pydantic).
Este documento la explica; si difieren, manda el código y los tests.

## 1. Conceptos

| Concepto | Qué es | Identificador | Cómo se representa |
|---|---|---|---|
| **Evento** | Hecho puntual e inmutable registrado por el sistema observado. Es la unidad de ingesta (una línea JSONL). | `event_id` | Registro en `events` |
| **Ejecución** | Una corrida lógica de un agente **o** de un workflow, de principio a fin, incluyendo todos sus retries. | `execution_id` | Vista `v_executions` |
| **Intento** | Una tentativa de completar la ejecución. Cada retry es un intento nuevo. | `attempt_id` | Vista `v_attempts` |
| **Step** | Unidad de trabajo dentro de un intento: `tool_call` (herramienta) o `llm_call` (modelo). | `step_id` | Vista `v_steps` |

Ejecuciones, intentos y steps **no se envían como registros**: se reconstruyen a partir de pares de
eventos `<entidad>.started` / `<entidad>.finished`. Esto permite representar lo que de verdad pasa
en producción: un proceso que arrancó y nunca reportó cierre aparece como entidad **sin cierre**
(`status = NULL`), en lugar de forzar un resultado que nadie observó.

```
execution exe-0007 (support-triage-agent)
├── attempt exe-0007-a1  (#1)            failed     rate_limit / 429
│   └── step exe-0007-a1-s1  llm_call    failed     rate_limit / 429
└── attempt exe-0007-a2  (#2, retry_of=exe-0007-a1)  succeeded
    ├── step exe-0007-a2-s1  llm_call    succeeded  tokens 2988 / 451
    ├── step exe-0007-a2-s2  tool_call   succeeded  kb.search
    └── step exe-0007-a2-s3  llm_call    succeeded  tokens 1014 / 242
```

## 2. Envelope común (todos los eventos)

| Campo | Tipo | Requerido | Notas |
|---|---|---|---|
| `schema_version` | `"1.0"` | sí | Otras versiones se rechazan explícitamente. |
| `event_id` | Identifier | sí | Único global. Clave de idempotencia. |
| `event_type` | enum | sí | Ver §3. Discriminador del tipo. |
| `timestamp` | datetime ISO-8601 **con zona horaria** | sí | Se normaliza a UTC. Sin zona → rechazo (no se asume ninguna). |
| `execution_id` | Identifier | sí | Todos los eventos referencian su ejecución (trazabilidad). |
| `metadata` | objeto plano | no | ≤ 32 claves; valores `string(≤256) \| int \| float \| bool \| null`. Pasa por la política de datos sensibles (§6). |

`Identifier`: `^[A-Za-z0-9][A-Za-z0-9._:-]*$`, 1–128 caracteres. `model` admite además `/`.

## 3. Tipos de evento

| `event_type` | Campos adicionales |
|---|---|
| `execution.started` | `agent_id` **xor** `workflow_id` |
| `execution.finished` | `status`, `error?` |
| `attempt.started` | `attempt_id`, `attempt_number` (≥1), `retry_of_attempt_id?` |
| `attempt.finished` | `attempt_id`, `status`, `error?` |
| `step.started` | `attempt_id`, `step_id`, `step_kind`, `tool_name?`, `provider?`, `model?` |
| `step.finished` | `attempt_id`, `step_id`, `step_kind`, `status`, `error?`, `usage?` |

- `status`: `succeeded | failed | timed_out | cancelled` (sólo en `*.finished`).
- `error`: `{type, code?, message?}`.
  `type`: `timeout | rate_limit | tool_error | invalid_response | provider_error | network_error | unknown`.
  `code`: código del sistema de origen (`"429"`, `"ECONNRESET"`, `"json_decode_error"`…).
  `message`: ≤ 1000 caracteres, enmascarado por la política de datos sensibles.
- `usage`: `{input_tokens?, output_tokens?}`, enteros estrictos ≥ 0, cada uno opcional.

## 4. Invariantes

**Por evento** (se validan al parsear; si fallan, la línea se rechaza con su número):

1. Campos fuera del contrato → rechazo, en cualquier nivel (`extra="forbid"`).
2. `timestamp` con zona horaria; se almacena como `YYYY-MM-DDTHH:MM:SS.ffffffZ`.
3. `execution.started` tiene exactamente uno de `agent_id` / `workflow_id`.
4. `status = succeeded` ⇒ sin `error`. Un fallo **sin** `error` es válido: no se inventa la causa.
5. `attempt_number = 1` ⇒ sin `retry_of_attempt_id`; un intento no puede ser retry de sí mismo.
   `attempt_number > 1` sin `retry_of_attempt_id` es válido (hay sistemas que no lo registran).
6. `step_kind = tool_call` ⇒ `tool_name` requerido, sin `provider`/`model`.
   `step_kind = llm_call` ⇒ sin `tool_name`; `provider`/`model` opcionales.
7. `usage` sólo en `llm_call`, no vacío; tokens enteros estrictos (`"12"`, `1.5`, `true` → rechazo).
   Ausencia de tokens = **no reportado**, nunca 0.
8. JSON estricto: claves duplicadas y constantes `NaN`/`Infinity` → rechazo.

**Entre eventos, verificados en la ingesta** (si fallan, el evento se registra como conflicto y NO se persiste):

9. `event_id` único. Mismo id + mismo contenido canónico ⇒ duplicado (se ignora).
   Mismo id + contenido distinto ⇒ `event_id_conflict`.
10. A lo sumo un `started` y un `finished` por entidad ⇒ si no, `lifecycle_conflict`.
11. Un `attempt_id` pertenece a una sola ejecución; un `step_id` a un solo intento y a un solo
    `step_kind` ⇒ si no, `parent_mismatch`.

**Entre eventos, reportados pero no rechazados** (los eventos de una ejecución pueden llegar en
distintos archivos y en cualquier orden; ver `audit summary` → chequeos de integridad):

12. Entidades sin `started` o sin `finished`.
13. `end_time < start_time`.
14. `retry_of_attempt_id` que no existe o pertenece a otra ejecución (se resuelve solo si el
    intento original llega en una importación posterior).
15. Dos intentos con el mismo `attempt_number` en una misma ejecución.

## 5. Valores derivados

- `latency_ms = end_time − start_time`, sólo si existen ambos; si no, `NULL`.
- `status` de la entidad = el del evento `finished`; sin `finished` → `NULL` ("sin cierre").
- **Nivel de cada dato.** Los tokens existen sólo en `step.finished` de un `llm_call`;
  `execution` y `attempt` no tienen tokens, así que agregarlos no puede duplicarlos. La latencia
  sí existe en los tres niveles y **no es aditiva entre niveles**: la de la ejecución incluye
  esperas entre retries y overhead, y los steps de un mismo intento podrían solaparse. Los
  errores también se repiten por nivel (un 429 puede figurar en step, attempt y execution).
- Los costos no se almacenan: el motor de auditoría los estima al generar el reporte, con una
  tabla de precios local versionada (ver [audit_engine.md](audit_engine.md) §4).

## 6. Política de datos sensibles

Se aplica antes de validar, hashear y persistir ([`sanitize.py`](../src/auditor/sanitize.py)):

| Dónde | Detección | Acción |
|---|---|---|
| `metadata` | nombre de clave sensible (`password`, `token`, `api_key`, `email`, `prompt`, `customer_name`…) | se descarta la clave |
| `metadata` | valor string con patrón sensible | se descarta la clave |
| `error.message` | patrón sensible | se enmascara: `[REDACTED:<patrón>]` |
| cualquier otro string (IDs, nombres, códigos) | patrón sensible | **se rechaza el evento** |
| campos no previstos (`prompt`, `output`, …) | contrato cerrado | **se rechaza el evento** |
| **nombres** de clave (cualquier nivel) | patrón sensible | se enmascaran en mensajes y registros; en `metadata` se descarta la clave |

Patrones: `email`, `bearer_token`, `jwt`, `api_key` (`sk-`, `gsk_`, …), `aws_access_key`,
`credential_assignment` (`password=…`), `card_number`, `phone` (formato internacional).

Cada filtrado se registra en `redactions(event_id, field, rule)` **sin el valor original**. Los
mensajes de error de validación tampoco incluyen valores de entrada. El test
`test_sensitive_fixture_leaves_no_secret_in_database` recorre todas las tablas buscando los
literales sensibles del fixture; `test_secret_in_key_name_is_never_persisted` cubre secretos
usados como nombre de clave.

**Metadata permitida:** objeto plano de ≤ 32 claves (`^[A-Za-z][A-Za-z0-9_.-]*$`, ≤ 64
caracteres) con valores `string(≤256) | int | float | bool | null`.

**Riesgo residual (aceptado en Etapa 1):**

- La detección es heurística. No detecta texto libre con PII sin patrón (nombres en una clave
  como `notes`), documentos nacionales, direcciones postales ni IPs; tampoco números (p. ej. una
  tarjeta almacenada como entero).
- Falsos positivos: claves inocuas que contienen `token`, `email`, `auth`… se descartan.
- Dos versiones de un mismo `event_id` que difieren **sólo** en datos filtrados producen el
  mismo hash y se cuentan como duplicado, no como conflicto: no se puede comparar lo que no se
  guarda, y guardar un hash del valor original sería un pseudo-identificador.
- El hash depende de la política vigente: si se agregan patrones, reimportar un archivo viejo
  puede dar `event_id_conflict` falsos. La política todavía no está versionada.

## 7. Ejemplos

Ejecución completa `exe-0007` tal como aparece en el dataset: HTTP 429 en el primer intento y retry exitoso.

```json
{"schema_version":"1.0","event_id":"evt-exe-0007-started","event_type":"execution.started","timestamp":"2026-10-01T08:42:29.000000Z","execution_id":"exe-0007","agent_id":"support-triage-agent","metadata":{"environment":"synthetic","trigger":"manual","region":"region-1","scenario":"http_429,retry_succeeded"}}
{"schema_version":"1.0","event_id":"evt-exe-0007-a1-started","event_type":"attempt.started","timestamp":"2026-10-01T08:42:29.015000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a1","attempt_number":1}
{"schema_version":"1.0","event_id":"evt-exe-0007-a1-s1-started","event_type":"step.started","timestamp":"2026-10-01T08:42:29.020000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a1","step_id":"exe-0007-a1-s1","step_kind":"llm_call","provider":"provider-a","model":"model-a-large"}
{"schema_version":"1.0","event_id":"evt-exe-0007-a1-s1-finished","event_type":"step.finished","timestamp":"2026-10-01T08:42:29.320000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a1","step_id":"exe-0007-a1-s1","step_kind":"llm_call","status":"failed","error":{"type":"rate_limit","code":"429","message":"HTTP 429 Too Many Requests: rate limit exceeded"}}
{"schema_version":"1.0","event_id":"evt-exe-0007-a1-finished","event_type":"attempt.finished","timestamp":"2026-10-01T08:42:29.325000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a1","status":"failed","error":{"type":"rate_limit","code":"429","message":"HTTP 429 Too Many Requests: rate limit exceeded"}}
{"schema_version":"1.0","event_id":"evt-exe-0007-a2-started","event_type":"attempt.started","timestamp":"2026-10-01T08:42:31.330000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a2","attempt_number":2,"retry_of_attempt_id":"exe-0007-a1"}
{"schema_version":"1.0","event_id":"evt-exe-0007-a2-s1-started","event_type":"step.started","timestamp":"2026-10-01T08:42:31.335000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a2","step_id":"exe-0007-a2-s1","step_kind":"llm_call","provider":"provider-b","model":"model-b-medium"}
{"schema_version":"1.0","event_id":"evt-exe-0007-a2-s1-finished","event_type":"step.finished","timestamp":"2026-10-01T08:42:34.863000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a2","step_id":"exe-0007-a2-s1","step_kind":"llm_call","status":"succeeded","usage":{"input_tokens":2988,"output_tokens":451}}
{"schema_version":"1.0","event_id":"evt-exe-0007-a2-s2-started","event_type":"step.started","timestamp":"2026-10-01T08:42:34.868000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a2","step_id":"exe-0007-a2-s2","step_kind":"tool_call","tool_name":"kb.search"}
{"schema_version":"1.0","event_id":"evt-exe-0007-a2-s2-finished","event_type":"step.finished","timestamp":"2026-10-01T08:42:35.763000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a2","step_id":"exe-0007-a2-s2","step_kind":"tool_call","status":"succeeded"}
{"schema_version":"1.0","event_id":"evt-exe-0007-a2-s3-started","event_type":"step.started","timestamp":"2026-10-01T08:42:35.768000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a2","step_id":"exe-0007-a2-s3","step_kind":"llm_call","provider":"provider-a","model":"model-a-small"}
{"schema_version":"1.0","event_id":"evt-exe-0007-a2-s3-finished","event_type":"step.finished","timestamp":"2026-10-01T08:42:38.822000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a2","step_id":"exe-0007-a2-s3","step_kind":"llm_call","status":"succeeded","usage":{"input_tokens":1014,"output_tokens":242}}
{"schema_version":"1.0","event_id":"evt-exe-0007-a2-finished","event_type":"attempt.finished","timestamp":"2026-10-01T08:42:38.827000Z","execution_id":"exe-0007","attempt_id":"exe-0007-a2","status":"succeeded"}
{"schema_version":"1.0","event_id":"evt-exe-0007-finished","event_type":"execution.finished","timestamp":"2026-10-01T08:42:38.837000Z","execution_id":"exe-0007","status":"succeeded"}
```

El dataset completo está en [`data/fixtures/executions.jsonl`](../data/fixtures/executions.jsonl).

## 8. Versionado

- `schema_version` del evento: hoy sólo `"1.0"`. Un cambio incompatible crea `"2.0"`; el parser
  rechaza versiones desconocidas en vez de interpretarlas.
- `db_schema_version` de SQLite (`schema_meta`): hoy `1`. Si la base tiene otra versión, el
  auditor se niega a abrirla; no hay migraciones automáticas todavía.
