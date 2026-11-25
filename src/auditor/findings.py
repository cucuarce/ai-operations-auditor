"""Hallazgos operativos por reglas determinísticas.

Cada hallazgo incluye la regla aplicada, la métrica con su denominador, los IDs que lo respaldan,
la severidad con su criterio y una recomendación prudente. Las reglas describen correlaciones
observadas; no afirman causas ni ejecutan acciones. Umbrales y criterios: docs/audit_engine.md.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from typing import Any

from auditor.metrics import FAILURE_STATUSES, UNREPORTED, Dataset, collect_incidents, percentile

SEVERITY_ORDER = {"alta": 0, "media": 1, "baja": 2}


@dataclass(frozen=True)
class Thresholds:
    # Concentración de incidentes por tipo de error.
    concentration_min_incidents: int = 3
    concentration_min_share: float = 0.25
    concentration_high_share: float = 0.50
    concentration_min_executions: int = 2
    # Tasa de fallo por herramienta.
    tool_min_failures: int = 2
    tool_min_failure_rate: float = 0.10
    tool_high_failure_rate: float = 0.25
    tool_min_executions: int = 2
    # Ejecución lenta: latencia > factor * p50 de las ejecuciones con latencia medible.
    slow_factor: float = 3.0
    slow_min_baseline: int = 20
    # Consumo elevado: tokens conocidos (entrada + salida) de una ejecución.
    high_tokens_per_execution: int = 50_000


# Pista de revisión por tipo de error. Son puntos a verificar, no diagnósticos.
ERROR_HINTS = {
    "rate_limit": "comparar el ritmo de llamadas y el backoff entre reintentos con los límites "
    "de cuota del proveedor",
    "timeout": "comparar los plazos configurados con las latencias observadas de la herramienta "
    "o modelo involucrado",
    "tool_error": "revisar la disponibilidad y las respuestas del servicio detrás de la "
    "herramienta",
    "network_error": "revisar la conectividad hacia el servicio involucrado en esos intervalos",
    "invalid_response": "revisar cómo se valida y se solicita el formato de salida del modelo",
    "provider_error": "revisar el estado del proveedor y las credenciales/configuración usadas",
    "unknown": "ampliar el detalle de error que informa el sistema de origen",
}


def _finding(
    rule: str,
    key: str,
    title: str,
    severity: str,
    severity_reason: str,
    metric: dict[str, Any],
    evidence: dict[str, Any],
    recommendation: str,
) -> dict[str, Any]:
    ev = {k: sorted(set(v)) if k.endswith("_ids") else v for k, v in evidence.items()}
    return {
        "id": f"{rule}:{key}",
        "rule": rule,
        "title": title,
        "severity": severity,
        "severity_reason": severity_reason,
        "metric": metric,
        "evidence": ev,
        "recommendation": recommendation,
    }


def _metric(name: str, numerator: int, denominator: int, definition: str) -> dict[str, Any]:
    return {
        "name": name,
        "numerator": numerator,
        "denominator": denominator,
        "value": round(numerator / denominator, 4) if denominator else None,
        "denominator_definition": definition,
    }


def _ids(items: list[dict[str, Any]]) -> dict[str, list[str]]:
    return {
        f"{level}_ids": [i[f"{level}_id"] for i in items if i.get(f"{level}_id")]
        for level in ("execution", "attempt", "step")
    }


# --- reglas -------------------------------------------------------------------------------


def rule_error_concentration(ds: Dataset, t: Thresholds) -> list[dict[str, Any]]:
    incidents = collect_incidents(ds)
    total = len(incidents)
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for inc in incidents:
        if inc["error_type"] != UNREPORTED:  # lo no informado es un hallazgo de calidad de datos
            by_type[inc["error_type"]].append(inc)
    out = []
    for etype, items in sorted(by_type.items()):
        executions = {i["execution_id"] for i in items}
        share = len(items) / total
        if (
            len(items) < t.concentration_min_incidents
            or share < t.concentration_min_share
            or len(executions) < t.concentration_min_executions
        ):
            continue
        high = share >= t.concentration_high_share
        codes = sorted({i["error_code"] or "-" for i in items})
        out.append(
            _finding(
                "error_type_concentration",
                etype,
                f"Concentración de incidentes '{etype}' ({len(items)} de {total})",
                "alta" if high else "media",
                f"{'>=' if high else '<'} {t.concentration_high_share:.0%} de los incidentes "
                f"(alta si >= {t.concentration_high_share:.0%}; media si >= "
                f"{t.concentration_min_share:.0%}, con >= {t.concentration_min_incidents} "
                f"incidentes en >= {t.concentration_min_executions} ejecuciones)",
                _metric(
                    "incidentes del tipo / incidentes totales",
                    len(items),
                    total,
                    "incidentes deduplicados entre niveles (ver errors.method)",
                ),
                {
                    **_ids(items),
                    "error_codes": codes,
                    "distinct_executions": len(executions),
                },
                f"Revisar las {len(items)} ocurrencias en {len(executions)} ejecuciones para ver "
                f"si comparten origen; conviene {ERROR_HINTS.get(etype, 'revisar el detalle')}. "
                "Es una concentración observada, no una causa demostrada.",
            )
        )
    return out


def rule_tool_failure_rate(ds: Dataset, t: Thresholds) -> list[dict[str, Any]]:
    calls: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in ds.steps:
        if s["step_kind"] == "tool_call" and s["status"] is not None and s["tool_name"]:
            calls[s["tool_name"]].append(s)
    out = []
    for tool, steps in sorted(calls.items()):
        failed = [s for s in steps if s["status"] in FAILURE_STATUSES]
        executions = {s["execution_id"] for s in failed}
        rate = len(failed) / len(steps)
        if (
            len(failed) < t.tool_min_failures
            or rate < t.tool_min_failure_rate
            or len(executions) < t.tool_min_executions
        ):
            continue
        high = rate >= t.tool_high_failure_rate
        out.append(
            _finding(
                "tool_failure_rate",
                tool,
                f"Herramienta '{tool}' con {len(failed)} fallos en {len(steps)} llamadas",
                "alta" if high else "media",
                f"tasa {'>=' if high else '<'} {t.tool_high_failure_rate:.0%} (alta si >= "
                f"{t.tool_high_failure_rate:.0%}; media si >= {t.tool_min_failure_rate:.0%}, con "
                f">= {t.tool_min_failures} fallos en >= {t.tool_min_executions} ejecuciones)",
                _metric(
                    "llamadas fallidas / llamadas con cierre",
                    len(failed),
                    len(steps),
                    f"llamadas a '{tool}' con cierre observado",
                ),
                {
                    **_ids(failed),
                    "error_types": sorted({s["error_type"] or UNREPORTED for s in failed}),
                },
                f"Revisar los fallos de '{tool}' en su contexto (tipo de error y momento). La "
                "muestra es pequeña: la tasa puede variar con más datos.",
            )
        )
    return out


def rule_retries(ds: Dataset, t: Thresholds) -> list[dict[str, Any]]:
    by_execution: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in ds.attempts:
        by_execution[a["execution_id"]].append(a)
    total = len(ds.executions)
    status = {e["execution_id"]: e["status"] for e in ds.executions}
    retried = {x: atts for x, atts in by_execution.items() if len(atts) > 1}

    def details(xs: list[str]) -> list[dict[str, Any]]:
        return [
            {
                "execution_id": x,
                "final_status": status[x],
                "attempts": [
                    {
                        "attempt_id": a["attempt_id"],
                        "attempt_number": a["attempt_number"],
                        "status": a["status"],
                        "error_type": a["error_type"],
                        "error_code": a["error_code"],
                    }
                    for a in sorted(retried[x], key=lambda a: a["attempt_number"] or 0)
                ],
            }
            for x in xs
        ]

    def attempt_ids(xs: list[str]) -> list[str]:
        return [a["attempt_id"] for x in xs for a in retried[x]]

    out = []
    exhausted = sorted(x for x in retried if status[x] in FAILURE_STATUSES)
    if exhausted:
        types = sorted(
            {a["error_type"] or UNREPORTED for x in exhausted for a in retried[x] if a["status"]}
        )
        out.append(
            _finding(
                "retries_exhausted",
                "all",
                f"{len(exhausted)} ejecuciones fallaron pese a reintentar",
                "alta",
                "alta: la ejecución terminó sin éxito después de todos sus intentos",
                _metric(
                    "ejecuciones fallidas con más de un intento / ejecuciones",
                    len(exhausted),
                    total,
                    "todas las ejecuciones observadas (incluye las sin cierre y las sin "
                    "reintentos)",
                ),
                {
                    "execution_ids": exhausted,
                    "attempt_ids": attempt_ids(exhausted),
                    "details": details(exhausted),
                },
                f"Los reintentos no cambiaron el resultado (errores: {', '.join(types)}). Conviene "
                "verificar si esos tipos de error son reintentables y si el número de intentos y "
                "el backoff son adecuados: reintentar un error que persiste puede agregar latencia "
                "(y consumo, si el proveedor factura los intentos fallidos) sin recuperar la "
                "ejecución.",
            )
        )
    recovered = sorted(x for x in retried if status[x] == "succeeded")
    if recovered:
        out.append(
            _finding(
                "retries_recovered",
                "all",
                f"{len(recovered)} ejecuciones necesitaron reintentos para completarse",
                "baja",
                "baja: el resultado final fue exitoso; el costo es latencia y consumo adicional",
                _metric(
                    "ejecuciones exitosas con más de un intento / ejecuciones",
                    len(recovered),
                    total,
                    "todas las ejecuciones observadas (incluye las sin cierre y las sin "
                    "reintentos)",
                ),
                {
                    "execution_ids": recovered,
                    "attempt_ids": attempt_ids(recovered),
                    "details": details(recovered),
                },
                "Los reintentos recuperaron estas ejecuciones. Conviene seguir su frecuencia por "
                "tipo de error: un aumento puede anticipar fallos definitivos.",
            )
        )
    return out


def evaluate_slow(ds: Dataset, t: Thresholds) -> tuple[list[dict[str, Any]], str | None]:
    """Devuelve (hallazgos, motivo de no evaluación)."""
    measured = [e for e in ds.executions if e["latency_ms"] is not None]
    if len(measured) < t.slow_min_baseline:
        return [], (
            f"slow_executions: muestra insuficiente para la línea base "
            f"(n={len(measured)} < {t.slow_min_baseline})"
        )
    p50 = percentile([e["latency_ms"] for e in measured], 0.50)
    threshold = int(p50 * t.slow_factor)
    slow = [e for e in measured if e["latency_ms"] > threshold]
    if not slow:
        return [], None
    longest_step: dict[str, dict[str, Any]] = {}
    for s in ds.steps:
        if s["latency_ms"] is None:
            continue
        current = longest_step.get(s["execution_id"])
        if current is None or s["latency_ms"] > current["latency_ms"]:
            longest_step[s["execution_id"]] = s
    details = []
    for e in slow:
        step = longest_step.get(e["execution_id"])
        details.append(
            {
                "execution_id": e["execution_id"],
                "status": e["status"],
                "latency_ms": e["latency_ms"],
                "longest_step_id": step["step_id"] if step else None,
                "longest_step_ms": step["latency_ms"] if step else None,
                "longest_step": (step["tool_name"] or step["model"] or step["step_kind"])
                if step
                else None,
            }
        )
    failed = sum(1 for e in slow if e["status"] in FAILURE_STATUSES)
    finding = _finding(
        "slow_executions",
        "all",
        f"{len(slow)} ejecuciones superan {t.slow_factor:g}x la mediana de latencia",
        "media",
        "media: degrada el tiempo de respuesta; la lentitud sola no implica fallo",
        {
            **_metric(
                f"ejecuciones con latencia > {threshold} ms / ejecuciones con latencia medible",
                len(slow),
                len(measured),
                "ejecuciones con inicio y fin observados",
            ),
            "threshold_ms": threshold,
            "baseline_p50_ms": p50,
            "slow_and_failed": failed,
        },
        {
            "execution_ids": [e["execution_id"] for e in slow],
            "step_ids": [d["longest_step_id"] for d in details if d["longest_step_id"]],
            "details": details,
        },
        "Revisar el step más largo de cada ejecución (incluido en la evidencia) para ubicar "
        "dónde se concentra el tiempo. La latencia de ejecución incluye esperas entre "
        f"reintentos; {failed} de estas ejecuciones además terminaron sin éxito.",
    )
    return [finding], None


def rule_high_tokens(ds: Dataset, t: Thresholds, cost: dict[str, Any]) -> list[dict[str, Any]]:
    per_execution = {p["execution_id"]: p for p in cost["per_execution"]}
    with_usage = [p for p in per_execution.values() if p["calls_with_usage"]]
    heavy = [
        p
        for p in with_usage
        if p["input_tokens_known"] + p["output_tokens_known"] >= t.high_tokens_per_execution
    ]
    if not heavy:
        return []
    heavy_ids = {p["execution_id"] for p in heavy}
    steps = [
        s
        for s in ds.steps
        if s["execution_id"] in heavy_ids
        and (s["input_tokens"] is not None or s["output_tokens"] is not None)
    ]
    details = [
        {
            "execution_id": p["execution_id"],
            "tokens_known": p["input_tokens_known"] + p["output_tokens_known"],
            "input_tokens_known": p["input_tokens_known"],
            "output_tokens_known": p["output_tokens_known"],
            "known_cost": p["known_cost"],
            "cost_complete": p["cost_complete"],
        }
        for p in sorted(heavy, key=lambda p: p["execution_id"])
    ]
    return [
        _finding(
            "high_token_consumption",
            "all",
            f"{len(heavy)} ejecuciones con >= {t.high_tokens_per_execution:,} tokens",
            "media",
            "media: impacto en costo; no afecta el resultado de la ejecución",
            _metric(
                f"ejecuciones con >= {t.high_tokens_per_execution} tokens conocidos / ejecuciones "
                "con usage reportado",
                len(heavy),
                len(with_usage),
                "ejecuciones con al menos una llamada llm con usage reportado (entrada o "
                "salida); las demás no tienen tokens conocidos que comparar",
            ),
            {
                "execution_ids": sorted(heavy_ids),
                "step_ids": [s["step_id"] for s in steps],
                "details": details,
            },
            "Revisar si el volumen de entrada de esas llamadas es necesario para la tarea (por "
            "ejemplo, cuánto contexto se envía). El umbral es fijo y no considera el tipo de "
            "tarea: algunas pueden requerir ese consumo legítimamente.",
        )
    ]


def rule_incomplete_records(
    ds: Dataset, t: Thresholds, cost: dict[str, Any]
) -> list[dict[str, Any]]:
    out = []
    total = len(ds.executions)

    open_execs = [e["execution_id"] for e in ds.executions if e["end_time"] is None]
    if open_execs:
        ids = set(open_execs)
        out.append(
            _finding(
                "incomplete_records",
                "executions_without_end",
                f"{len(open_execs)} ejecuciones sin cierre observado",
                "media",
                "media: impide medir la ejecución completa; queda fuera de tasas y latencias",
                _metric(
                    "ejecuciones sin cierre / ejecuciones",
                    len(open_execs),
                    total,
                    "todas las ejecuciones observadas",
                ),
                {
                    "execution_ids": open_execs,
                    "attempt_ids": [
                        a["attempt_id"]
                        for a in ds.attempts
                        if a["execution_id"] in ids and a["end_time"] is None
                    ],
                    "step_ids": [
                        s["step_id"]
                        for s in ds.steps
                        if s["execution_id"] in ids and s["end_time"] is None
                    ],
                },
                "Verificar en el sistema de origen si estas ejecuciones siguen en curso, se "
                "perdieron o falta exportar su cierre. El auditor no les asigna un estado.",
            )
        )

    no_start = [e["execution_id"] for e in ds.executions if e["start_time"] is None]
    if no_start:
        out.append(
            _finding(
                "incomplete_records",
                "executions_without_start",
                f"{len(no_start)} ejecuciones sin inicio observado",
                "media",
                "media: sin inicio no hay latencia ni agente/workflow asociado",
                _metric(
                    "ejecuciones sin inicio / ejecuciones",
                    len(no_start),
                    total,
                    "todas las ejecuciones observadas",
                ),
                {"execution_ids": no_start},
                "Verificar si falta importar un archivo con los eventos de inicio.",
            )
        )

    silent: list[dict[str, Any]] = []
    for level, rows in (("execution", ds.executions), ("attempt", ds.attempts), ("step", ds.steps)):
        for r in rows:
            if r["status"] in FAILURE_STATUSES and r["error_type"] is None:
                silent.append(
                    {
                        "level": level,
                        **{k: r.get(k) for k in ("execution_id", "attempt_id", "step_id")},
                    }
                )
    if silent:
        failures = sum(
            1
            for rows in (ds.executions, ds.attempts, ds.steps)
            for r in rows
            if r["status"] in FAILURE_STATUSES
        )
        out.append(
            _finding(
                "incomplete_records",
                "failures_without_error_info",
                f"{len(silent)} registros fallidos sin tipo de error informado",
                "baja",
                "baja: el fallo se cuenta, pero no puede clasificarse por tipo",
                {
                    **_metric(
                        "registros fallidos sin error / registros fallidos (3 niveles)",
                        len(silent),
                        failures,
                        "registros con status failed/timed_out sumando los tres niveles "
                        "(executions + attempts + steps); un mismo fallo puede figurar en "
                        "varios niveles, por eso el desglose by_level",
                    ),
                    "by_level": {
                        level: {
                            "numerator": sum(1 for s in silent if s["level"] == level),
                            "denominator": sum(1 for r in rows if r["status"] in FAILURE_STATUSES),
                        }
                        for level, rows in (
                            ("execution", ds.executions),
                            ("attempt", ds.attempts),
                            ("step", ds.steps),
                        )
                    },
                },
                {
                    **_ids(silent),
                    "by_level": dict(sorted(Counter(s["level"] for s in silent).items())),
                },
                "Pedir al sistema de origen que informe al menos el tipo de error en los "
                "eventos de cierre fallidos.",
            )
        )

    calls = cost["per_call"]
    data_gaps = {
        "step_not_closed",
        "missing_provider",
        "missing_model",
        "missing_usage",
        "partial_usage",
    }
    gaps = [c for c in calls if data_gaps & set(c["not_costed_reasons"])]
    if gaps:
        reasons = Counter(r for c in gaps for r in c["not_costed_reasons"] if r in data_gaps)
        out.append(
            _finding(
                "incomplete_records",
                "llm_calls_without_cost_data",
                f"{len(gaps)} llamadas llm sin datos suficientes para estimar costo",
                "baja",
                "baja: reduce la cobertura del costo estimado; el costo calculable es una cota "
                "inferior",
                {
                    **_metric(
                        "llamadas llm con datos faltantes / llamadas llm",
                        len(gaps),
                        len(calls),
                        "steps llm_call observados",
                    ),
                    "by_reason": dict(sorted(reasons.items())),
                },
                {**_ids(gaps)},
                "Verificar que el sistema de origen informe proveedor, modelo y tokens de "
                "entrada y salida; si el proveedor no reporta usage en llamadas fallidas, "
                "documentarlo para interpretar la cobertura.",
            )
        )

    unpriced = [
        c
        for c in calls
        if {"no_price_for_model", "no_price_at_date"} & set(c["not_costed_reasons"])
    ]
    if unpriced:
        models = sorted({f"{c['provider']}/{c['model']}" for c in unpriced})
        out.append(
            _finding(
                "incomplete_records",
                "llm_calls_without_price",
                f"{len(unpriced)} llamadas llm sin tarifa vigente en la tabla",
                "baja",
                "baja: reduce la cobertura del costo estimado",
                {
                    **_metric(
                        "llamadas sin tarifa / llamadas llm",
                        len(unpriced),
                        len(calls),
                        "steps llm_call observados",
                    ),
                    "models": models,
                },
                {**_ids(unpriced)},
                "Agregar a la tabla local la tarifa verificada (con fuente y vigencia) de: "
                + ", ".join(models)
                + ". No usar tarifas estimadas.",
            )
        )
    return out


def evaluate(ds: Dataset, cost: dict[str, Any], t: Thresholds) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    findings += rule_error_concentration(ds, t)
    findings += rule_tool_failure_rate(ds, t)
    findings += rule_retries(ds, t)
    slow, not_evaluated = evaluate_slow(ds, t)
    findings += slow
    findings += rule_high_tokens(ds, t, cost)
    findings += rule_incomplete_records(ds, t, cost)
    findings.sort(key=lambda f: (SEVERITY_ORDER[f["severity"]], f["id"]))
    return {
        "thresholds": asdict(t),
        "severity_criteria": {
            "alta": "asociado a ejecuciones que terminaron sin éxito de forma repetida, o a "
            "una concentración mayoritaria de incidentes/fallos",
            "media": "degrada confiabilidad, latencia o costo, o impide medir ejecuciones enteras",
            "baja": "informativo, o limita la precisión de una métrica sin impedir la auditoría",
        },
        "not_evaluated": [not_evaluated] if not_evaluated else [],
        "items": findings,
    }
