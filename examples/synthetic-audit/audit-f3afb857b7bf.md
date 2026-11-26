# Reporte de auditoría

Eventos: 407 · Ejecuciones: 42 · Attempts: 47 · Steps: 116  
Huella de eventos: `b2c44a33484f62df` · Tabla de precios: `2026-10-01.synthetic-1` · Reporte v1

## Confiabilidad

Ejecuciones por status: succeeded 34, failed 4, timed_out 2, cancelled 1, sin_cierre 1

- **Tasa de éxito: 82.9% (34/41)**. Denominador: ejecuciones con cierre observado (cualquier status terminal); las ejecuciones sin cierre se excluyen.
- Ejecuciones con reintentos: 4 (recuperadas: 2, fallidas igual: 2).
- Attempts: 47 · por ejecución: media 1.119, máx 3, distribución 1→38, 2→3, 3→1 (n=42).
- Attempts fallidos: 11 (recuperados por un intento posterior: 2; sin recuperar: 9).
- Steps fallidos: 9.6% (11/115) · por tipo: llm_call 5, tool_call 6.

### Errores (11 incidentes; 25 reportes de error en eventos)

Método: un incidente por fallo, en el nivel más profundo donde se observó (step > attempt > execution); los errores propagados a niveles superiores no se vuelven a contar.

| Tipo | Código | Incidentes | Ejecuciones | Nivel |
|---|---|---|---|---|
| rate_limit | 429 | 4 | 2 | step 4 |
| timeout | TOOL_TIMEOUT | 3 | 2 | step 3 |
| invalid_response | json_decode_error | 1 | 1 | step 1 |
| network_error | ECONNRESET | 1 | 1 | step 1 |
| no_informado | - | 1 | 1 | step 1 |
| tool_error | HTTP_500 | 1 | 1 | step 1 |

## Latencia de ejecuciones

latencia = fin - inicio de cada ejecución, sólo si existen ambos timestamps. Percentiles por rango más cercano (sin interpolación): valor de rango ceil(q*n) de la muestra ordenada; se publican con n >= 5 (p50) y n >= 20 (p95). No se suman duraciones de steps.

| Grupo | n | mín | p50 | p95 | máx |
|---|---|---|---|---|---|
| todas | 41 | 709 ms | 3,914 ms | 33,050 ms | 69,314 ms |
| sin reintentos | 37 | 709 ms | 3,860 ms | 49,235 ms | 69,314 ms |
| con reintentos | 4 | 3,815 ms | n/d | n/d | 33,050 ms |

Excluidas: 1 sin cierre, 0 sin inicio. n/d: muestra insuficiente para ese percentil.

## Tokens

Llamadas llm: 48 (con cierre 48; usage completo 42, parcial 1, sin usage 5).  
Tokens conocidos: entrada 361,512, salida 32,224, total 393,736 — suma de lo reportado; es una cota inferior del consumo real si hay llamadas sin usage o con usage parcial.

| Resultado del attempt | Llamadas | Con usage | Entrada | Salida |
|---|---|---|---|---|
| failed | 5 | 1 | 958 | 88 |
| succeeded | 43 | 42 | 360,554 | 32,136 |

## Costo simulado

> Tarifas FICTICIAS para los modelos ficticios del dataset sintético. No representan precios reales de ningún proveedor. Para datos reales, reemplazar por tarifas verificadas con su fuente y fecha de vigencia.

- **Costo simulado calculable: 0.3912614 USD** — costo SIMULADO con tarifas ficticias; no es gasto real. Sólo suma las llamadas calculables: el total con las mismas tarifas sería mayor o igual (las no calculables no se suman como 0).
- Cobertura: 87.5% (42/48) llamadas llm con costo calculable. Denominador: steps llm_call observados, con o sin cierre; cada llamada cuenta una vez.
- No calculables: 6 llamadas únicas. Motivos (pueden solaparse, suman 9):
  - missing_provider (1): no se informó el proveedor
  - missing_model (2): no se informó el modelo
  - missing_usage (5): el proveedor no reportó tokens
  - partial_usage (1): sólo se reportó una de las dos categorías de tokens

| Proveedor | Modelo | Llamadas | Con costo | Tokens entrada | Tokens salida | Costo simulado (USD) |
|---|---|---|---|---|---|---|
| (desconocido) | (desconocido) | 1 | 0 | 0 | 0 | n/d |
| provider-a | (desconocido) | 1 | 0 | 1,830 | 0 | n/d |
| provider-a | model-a-large | 20 | 19 | 38,334 | 5,792 | 0.201882 |
| provider-a | model-a-small | 15 | 13 | 300,729 | 23,858 | 0.1584644 |
| provider-b | model-b-medium | 11 | 10 | 20,619 | 2,574 | 0.030915 |

| Resultado del attempt | Llamadas | Con costo | Costo simulado (USD) |
|---|---|---|---|
| failed | 5 | 1 | 0.000524 |
| succeeded | 43 | 41 | 0.3907374 |

## Hallazgos (10)

### [ALTA] 2 ejecuciones fallaron pese a reintentar

- Regla: `retries_exhausted:all`
- Métrica: ejecuciones fallidas con más de un intento / ejecuciones = 2/42 (4.8%).
- Denominador: todas las ejecuciones observadas (incluye las sin cierre y las sin reintentos).
- Severidad: alta: la ejecución terminó sin éxito después de todos sus intentos.
- Evidencia (execution): `exe-0016`, `exe-0022`
- Evidencia (attempt): `exe-0016-a1`, `exe-0016-a2`, `exe-0016-a3`, `exe-0022-a1`, `exe-0022-a2`
- Recomendación: Los reintentos no cambiaron el resultado (errores: rate_limit, timeout). Conviene verificar si esos tipos de error son reintentables y si el número de intentos y el backoff son adecuados: reintentar un error que persiste puede agregar latencia (y consumo, si el proveedor factura los intentos fallidos) sin recuperar la ejecución.

### [MEDIA] Concentración de incidentes 'rate_limit' (4 de 11)

- Regla: `error_type_concentration:rate_limit`
- Métrica: incidentes del tipo / incidentes totales = 4/11 (36.4%).
- Denominador: incidentes deduplicados entre niveles (ver errors.method).
- Severidad: < 50% de los incidentes (alta si >= 50%; media si >= 25%, con >= 3 incidentes en >= 2 ejecuciones).
- Evidencia (execution): `exe-0007`, `exe-0016`
- Evidencia (attempt): `exe-0007-a1`, `exe-0016-a1`, `exe-0016-a2`, `exe-0016-a3`
- Evidencia (step): `exe-0007-a1-s1`, `exe-0016-a1-s1`, `exe-0016-a2-s1`, `exe-0016-a3-s1`
- Recomendación: Revisar las 4 ocurrencias en 2 ejecuciones para ver si comparten origen; conviene comparar el ritmo de llamadas y el backoff entre reintentos con los límites de cuota del proveedor. Es una concentración observada, no una causa demostrada.

### [MEDIA] Concentración de incidentes 'timeout' (3 de 11)

- Regla: `error_type_concentration:timeout`
- Métrica: incidentes del tipo / incidentes totales = 3/11 (27.3%).
- Denominador: incidentes deduplicados entre niveles (ver errors.method).
- Severidad: < 50% de los incidentes (alta si >= 50%; media si >= 25%, con >= 3 incidentes en >= 2 ejecuciones).
- Evidencia (execution): `exe-0004`, `exe-0022`
- Evidencia (attempt): `exe-0004-a1`, `exe-0022-a1`, `exe-0022-a2`
- Evidencia (step): `exe-0004-a1-s2`, `exe-0022-a1-s1`, `exe-0022-a2-s1`
- Recomendación: Revisar las 3 ocurrencias en 2 ejecuciones para ver si comparten origen; conviene comparar los plazos configurados con las latencias observadas de la herramienta o modelo involucrado. Es una concentración observada, no una causa demostrada.

### [MEDIA] 2 ejecuciones con >= 50,000 tokens

- Regla: `high_token_consumption:all`
- Métrica: ejecuciones con >= 50000 tokens conocidos / ejecuciones con usage reportado = 2/34 (5.9%).
- Denominador: ejecuciones con al menos una llamada llm con usage reportado (entrada o salida); las demás no tienen tokens conocidos que comparar.
- Severidad: media: impacto en costo; no afecta el resultado de la ejecución.
- Evidencia (execution): `exe-0031`, `exe-0034`
- Evidencia (step): `exe-0031-a1-s2`, `exe-0034-a1-s2`
- Recomendación: Revisar si el volumen de entrada de esas llamadas es necesario para la tarea (por ejemplo, cuánto contexto se envía). El umbral es fijo y no considera el tipo de tarea: algunas pueden requerir ese consumo legítimamente.

### [MEDIA] 1 ejecuciones sin cierre observado

- Regla: `incomplete_records:executions_without_end`
- Métrica: ejecuciones sin cierre / ejecuciones = 1/42 (2.4%).
- Denominador: todas las ejecuciones observadas.
- Severidad: media: impide medir la ejecución completa; queda fuera de tasas y latencias.
- Evidencia (execution): `exe-0040`
- Evidencia (attempt): `exe-0040-a1`
- Evidencia (step): `exe-0040-a1-s1`
- Recomendación: Verificar en el sistema de origen si estas ejecuciones siguen en curso, se perdieron o falta exportar su cierre. El auditor no les asigna un estado.

### [MEDIA] 5 ejecuciones superan 3x la mediana de latencia

- Regla: `slow_executions:all`
- Métrica: ejecuciones con latencia > 11742 ms / ejecuciones con latencia medible = 5/41 (12.2%).
- Denominador: ejecuciones con inicio y fin observados.
- Severidad: media: degrada el tiempo de respuesta; la lentitud sola no implica fallo.
- Evidencia (execution): `exe-0004`, `exe-0022`, `exe-0025`, `exe-0028`, `exe-0034`
- Evidencia (step): `exe-0004-a1-s2`, `exe-0022-a1-s1`, `exe-0025-a1-s2`, `exe-0028-a1-s3`, `exe-0034-a1-s2`
- Recomendación: Revisar el step más largo de cada ejecución (incluido en la evidencia) para ubicar dónde se concentra el tiempo. La latencia de ejecución incluye esperas entre reintentos; 2 de estas ejecuciones además terminaron sin éxito.

### [MEDIA] Herramienta 'crm.lookup_contact' con 2 fallos en 12 llamadas

- Regla: `tool_failure_rate:crm.lookup_contact`
- Métrica: llamadas fallidas / llamadas con cierre = 2/12 (16.7%).
- Denominador: llamadas a 'crm.lookup_contact' con cierre observado.
- Severidad: tasa < 25% (alta si >= 25%; media si >= 10%, con >= 2 fallos en >= 2 ejecuciones).
- Evidencia (execution): `exe-0019`, `exe-0042`
- Evidencia (attempt): `exe-0019-a1`, `exe-0042-a1`
- Evidencia (step): `exe-0019-a1-s1`, `exe-0042-a1-s1`
- Recomendación: Revisar los fallos de 'crm.lookup_contact' en su contexto (tipo de error y momento). La muestra es pequeña: la tasa puede variar con más datos.

### [BAJA] 3 registros fallidos sin tipo de error informado

- Regla: `incomplete_records:failures_without_error_info`
- Métrica: registros fallidos sin error / registros fallidos (3 niveles) = 3/28 (10.7%).
- Denominador: registros con status failed/timed_out sumando los tres niveles (executions + attempts + steps); un mismo fallo puede figurar en varios niveles, por eso el desglose by_level.
- Por nivel: execution 1/6, attempt 1/11, step 1/11.
- Severidad: baja: el fallo se cuenta, pero no puede clasificarse por tipo.
- Evidencia (execution): `exe-0042`
- Evidencia (attempt): `exe-0042-a1`
- Evidencia (step): `exe-0042-a1-s1`
- Recomendación: Pedir al sistema de origen que informe al menos el tipo de error en los eventos de cierre fallidos.

### [BAJA] 6 llamadas llm sin datos suficientes para estimar costo

- Regla: `incomplete_records:llm_calls_without_cost_data`
- Métrica: llamadas llm con datos faltantes / llamadas llm = 6/48 (12.5%).
- Denominador: steps llm_call observados.
- Severidad: baja: reduce la cobertura del costo estimado; el costo calculable es una cota inferior.
- Evidencia (execution): `exe-0007`, `exe-0016`, `exe-0037`, `exe-0038`
- Evidencia (attempt): `exe-0007-a1`, `exe-0016-a1`, `exe-0016-a2`, `exe-0016-a3`, `exe-0037-a1`, `exe-0038-a1`
- Evidencia (step): `exe-0007-a1-s1`, `exe-0016-a1-s1`, `exe-0016-a2-s1`, `exe-0016-a3-s1`, `exe-0037-a1-s1`, `exe-0038-a1-s2`
- Recomendación: Verificar que el sistema de origen informe proveedor, modelo y tokens de entrada y salida; si el proveedor no reporta usage en llamadas fallidas, documentarlo para interpretar la cobertura.

### [BAJA] 2 ejecuciones necesitaron reintentos para completarse

- Regla: `retries_recovered:all`
- Métrica: ejecuciones exitosas con más de un intento / ejecuciones = 2/42 (4.8%).
- Denominador: todas las ejecuciones observadas (incluye las sin cierre y las sin reintentos).
- Severidad: baja: el resultado final fue exitoso; el costo es latencia y consumo adicional.
- Evidencia (execution): `exe-0007`, `exe-0019`
- Evidencia (attempt): `exe-0007-a1`, `exe-0007-a2`, `exe-0019-a1`, `exe-0019-a2`
- Recomendación: Los reintentos recuperaron estas ejecuciones. Conviene seguir su frecuencia por tipo de error: un aumento puede anticipar fallos definitivos.

Criterios de severidad:

- **alta**: asociado a ejecuciones que terminaron sin éxito de forma repetida, o a una concentración mayoritaria de incidentes/fallos.
- **media**: degrada confiabilidad, latencia o costo, o impide medir ejecuciones enteras.
- **baja**: informativo, o limita la precisión de una métrica sin impedir la auditoría.

## Calidad de datos

- executions_without_start: 0
- executions_without_end: 1
- attempts_without_end: 1
- steps_without_end: 1
- end_before_start: 0
- duplicate_attempt_number: 0
- retry_of_unknown_attempt: 0
- conflictos (distintos): 0
- líneas inválidas (distintas): 0
- campos filtrados por política de datos sensibles: 0
