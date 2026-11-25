"""Métricas de confiabilidad y latencia sobre las entidades reconstruidas (vistas de la Etapa 1).

Principios:
- Cada métrica declara su denominador. Lo que no tiene cierre o timestamps no entra en tasas ni
  latencias, y se cuenta aparte; nunca se completa.
- Los tres niveles (execution, attempt, step) se cuentan por separado.
- Un mismo fallo se reporta en step, attempt y execution: se cuenta UNA vez como incidente, en el
  nivel más profundo donde se observó (ver `collect_incidents`).
"""

from __future__ import annotations

import math
import sqlite3
from collections import Counter
from dataclasses import dataclass
from typing import Any

# Estados que cuentan como fallo. `cancelled` es una interrupción, no un error: se informa en los
# conteos por status pero no genera incidentes.
FAILURE_STATUSES = frozenset({"failed", "timed_out"})
TERMINAL_STATUSES = ("succeeded", "failed", "timed_out", "cancelled")
NO_END = "sin_cierre"
UNREPORTED = "no_informado"

# Tamaño mínimo de muestra para publicar cada percentil (ver `percentile`).
MIN_SAMPLES = {"p50": 5, "p95": 20}


@dataclass(frozen=True)
class Dataset:
    """Filas de las vistas, ordenadas por ID para que todo cálculo sea determinístico."""

    executions: list[dict[str, Any]]
    attempts: list[dict[str, Any]]
    steps: list[dict[str, Any]]

    def attempts_of(self, execution_id: str) -> list[dict[str, Any]]:
        return [a for a in self.attempts if a["execution_id"] == execution_id]


def load_dataset(conn: sqlite3.Connection) -> Dataset:
    def rows(sql: str) -> list[dict[str, Any]]:
        return [dict(r) for r in conn.execute(sql).fetchall()]

    return Dataset(
        executions=rows("SELECT * FROM v_executions ORDER BY execution_id"),
        attempts=rows("SELECT * FROM v_attempts ORDER BY execution_id, attempt_id"),
        steps=rows("SELECT * FROM v_steps ORDER BY execution_id, attempt_id, step_id"),
    )


def ratio(numerator: int, denominator: int) -> dict[str, Any]:
    """Tasa con numerador y denominador explícitos. `value` es None si no hay denominador."""
    return {
        "numerator": numerator,
        "denominator": denominator,
        "value": round(numerator / denominator, 4) if denominator else None,
    }


def percentile(values: list[int], q: float) -> int:
    """Percentil por rango más cercano (nearest-rank), sin interpolación.

    Ordena ascendente y toma el elemento de rango ceil(q * n) (1-based). Siempre devuelve un
    valor observado, y el resultado no depende del orden de entrada.
    """
    if not values:
        raise ValueError("percentil de una muestra vacía")
    ordered = sorted(values)
    rank = max(1, math.ceil(q * len(ordered)))
    return ordered[rank - 1]


def latency_stats(values: list[int]) -> dict[str, Any]:
    n = len(values)
    stats: dict[str, Any] = {
        "n": n,
        "min_ms": min(values) if values else None,
        "max_ms": max(values) if values else None,
    }
    for name, q in (("p50", 0.50), ("p95", 0.95)):
        minimum = MIN_SAMPLES[name]
        stats[f"{name}_ms"] = percentile(values, q) if n >= minimum else None
        if n < minimum:
            stats[f"{name}_nota"] = f"muestra insuficiente (n={n} < {minimum})"
    return stats


def _by_status(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts = Counter(r["status"] or NO_END for r in rows)
    order = [*TERMINAL_STATUSES, NO_END]
    return {s: counts.get(s, 0) for s in order}


def _attempt_count(ds: Dataset) -> dict[str, int]:
    counts = Counter(a["execution_id"] for a in ds.attempts)
    return {e["execution_id"]: counts.get(e["execution_id"], 0) for e in ds.executions}


def _recovered_attempt_ids(ds: Dataset) -> set[str]:
    """Intentos fallidos seguidos, en la misma ejecución, por un intento exitoso posterior.

    "Posterior" se decide por `attempt_number`; si falta (no se observó `attempt.started`), no
    se puede afirmar la recuperación y el intento no se cuenta como recuperado.
    """
    recovered: set[str] = set()
    for e in ds.executions:
        attempts = ds.attempts_of(e["execution_id"])
        succeeded = [a["attempt_number"] for a in attempts if a["status"] == "succeeded"]
        for a in attempts:
            if (
                a["status"] in FAILURE_STATUSES
                and a["attempt_number"] is not None
                and any(n is not None and n > a["attempt_number"] for n in succeeded)
            ):
                recovered.add(a["attempt_id"])
    return recovered


def collect_incidents(ds: Dataset) -> list[dict[str, Any]]:
    """Un incidente por fallo observado, sin doble conteo entre niveles.

    - Cada step con status de fallo es un incidente.
    - Un attempt con status de fallo es un incidente sólo si ninguno de sus steps falló (si no,
      su error es la propagación del error del step).
    - Una execution con status de fallo es un incidente sólo si su ÚLTIMO attempt (mayor
      `attempt_number`) no falló ni contiene un step fallido. Un attempt fallido que un retry
      posterior superó no explica el fallo final de la ejecución, que entonces es independiente.
      Sin `attempt_number` no se puede saber cuál fue el último: cualquier attempt fallido se
      toma como origen (criterio conservador).
    El tipo y código vienen del propio registro; si no se informaron quedan `no_informado`
    (no se heredan de otro nivel).
    """
    incidents: list[dict[str, Any]] = []

    def add(level: str, row: dict[str, Any], **ids: str | None) -> None:
        incidents.append(
            {
                "level": level,
                "execution_id": row["execution_id"],
                "attempt_id": ids.get("attempt_id"),
                "step_id": ids.get("step_id"),
                "status": row["status"],
                "error_type": row["error_type"] or UNREPORTED,
                "error_code": row["error_code"],
                "tool_name": row.get("tool_name"),
                "model": row.get("model"),
                "step_kind": row.get("step_kind"),
            }
        )

    failed_steps = [s for s in ds.steps if s["status"] in FAILURE_STATUSES]
    for s in failed_steps:
        add("step", s, attempt_id=s["attempt_id"], step_id=s["step_id"])

    attempts_with_failed_step = {s["attempt_id"] for s in failed_steps}
    failed_attempts = [a for a in ds.attempts if a["status"] in FAILURE_STATUSES]
    for a in failed_attempts:
        if a["attempt_id"] not in attempts_with_failed_step:
            add("attempt", a, attempt_id=a["attempt_id"])

    failing_attempts = attempts_with_failed_step | {a["attempt_id"] for a in failed_attempts}
    for e in ds.executions:
        if e["status"] not in FAILURE_STATUSES:
            continue
        attempts = ds.attempts_of(e["execution_id"])
        numbered = [a for a in attempts if a["attempt_number"] is not None]
        if numbered:
            last = max(numbered, key=lambda a: (a["attempt_number"], a["attempt_id"]))
            propagated = last["attempt_id"] in failing_attempts
        else:
            propagated = any(a["attempt_id"] in failing_attempts for a in attempts)
        if not propagated:
            add("execution", e)
    return incidents


def reliability(ds: Dataset) -> dict[str, Any]:
    executions = ds.executions
    closed = [e for e in executions if e["status"] is not None]
    attempt_count = _attempt_count(ds)
    with_retries = sorted(x for x, n in attempt_count.items() if n > 1)
    status_of = {e["execution_id"]: e["status"] for e in executions}
    recovered_executions = [x for x in with_retries if status_of[x] == "succeeded"]
    exhausted_executions = [x for x in with_retries if status_of[x] in FAILURE_STATUSES]

    with_attempts = [n for n in attempt_count.values() if n > 0]
    distribution = Counter(with_attempts)

    failed_attempts = [a for a in ds.attempts if a["status"] in FAILURE_STATUSES]
    recovered_attempts = _recovered_attempt_ids(ds)

    closed_steps = [s for s in ds.steps if s["status"] is not None]
    failed_steps = [s for s in closed_steps if s["status"] in FAILURE_STATUSES]

    incidents = collect_incidents(ds)
    groups: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
    for inc in incidents:
        groups.setdefault((inc["error_type"], inc["error_code"]), []).append(inc)
    by_error = [
        {
            "error_type": etype,
            "error_code": code,
            "incidents": len(items),
            "executions": len({i["execution_id"] for i in items}),
            "by_level": dict(sorted(Counter(i["level"] for i in items).items())),
        }
        for (etype, code), items in sorted(
            groups.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1] or "")
        )
    ]
    # Cuántas veces aparece un error en los eventos, sumando los tres niveles: muestra cuánto
    # inflaría el conteo ingenuo frente a los incidentes deduplicados.
    raw_reports = sum(
        1 for rows in (executions, ds.attempts, ds.steps) for r in rows if r["error_type"]
    )

    return {
        "executions": {
            "total": len(executions),
            "by_status": _by_status(executions),
            "closed": len(closed),
            "without_start": sum(1 for e in executions if e["start_time"] is None),
            "success_rate": {
                **ratio(sum(1 for e in closed if e["status"] == "succeeded"), len(closed)),
                "denominator_definition": "ejecuciones con cierre observado (cualquier status "
                "terminal); las ejecuciones sin cierre se excluyen",
            },
            "with_retries": len(with_retries),
            "recovered_by_retry": len(recovered_executions),
            "failed_after_retries": len(exhausted_executions),
        },
        "attempts": {
            "total": len(ds.attempts),
            "by_status": _by_status(ds.attempts),
            "per_execution": {
                "distribution": {str(k): distribution[k] for k in sorted(distribution)},
                "mean": round(sum(with_attempts) / len(with_attempts), 4)
                if with_attempts
                else None,
                "max": max(with_attempts, default=None),
                "denominator": len(with_attempts),
                "denominator_definition": "ejecuciones con al menos un attempt observado",
            },
            "failed": len(failed_attempts),
            "failed_recovered": len(recovered_attempts),
            "failed_not_recovered": len(failed_attempts) - len(recovered_attempts),
        },
        "steps": {
            "total": len(ds.steps),
            "closed": len(closed_steps),
            "by_status": _by_status(ds.steps),
            "failed": len(failed_steps),
            "failed_by_kind": dict(sorted(Counter(s["step_kind"] for s in failed_steps).items())),
            "failure_rate": {
                **ratio(len(failed_steps), len(closed_steps)),
                "denominator_definition": "steps con cierre observado",
            },
        },
        "errors": {
            "incidents": len(incidents),
            "raw_error_reports": raw_reports,
            "method": "un incidente por fallo, en el nivel más profundo donde se observó "
            "(step > attempt > execution); los errores propagados a niveles superiores no se "
            "vuelven a contar",
            "by_type_and_code": by_error,
            "items": incidents,
        },
    }


def latency(ds: Dataset) -> dict[str, Any]:
    attempt_count = _attempt_count(ds)
    measured = [e for e in ds.executions if e["latency_ms"] is not None]
    without_retries = [e["latency_ms"] for e in measured if attempt_count[e["execution_id"]] <= 1]
    with_retries = [e["latency_ms"] for e in measured if attempt_count[e["execution_id"]] > 1]
    return {
        "method": "latencia = fin - inicio de cada ejecución, sólo si existen ambos timestamps. "
        "Percentiles por rango más cercano (sin interpolación): valor de rango ceil(q*n) de la "
        f"muestra ordenada; se publican con n >= {MIN_SAMPLES['p50']} (p50) y "
        f"n >= {MIN_SAMPLES['p95']} (p95). No se suman duraciones de steps.",
        "executions": {
            "all": latency_stats([e["latency_ms"] for e in measured]),
            "without_retries": latency_stats(without_retries),
            "with_retries": latency_stats(with_retries),
            "excluded": {
                "without_end": sum(1 for e in ds.executions if e["end_time"] is None),
                "without_start": sum(1 for e in ds.executions if e["start_time"] is None),
            },
        },
        "per_execution": [
            {
                "execution_id": e["execution_id"],
                "status": e["status"],
                "attempts": attempt_count[e["execution_id"]],
                "latency_ms": e["latency_ms"],
            }
            for e in measured
        ],
    }
