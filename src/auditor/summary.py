"""Conteos básicos y chequeos de integridad referencial.

Sólo cuenta lo observado. Tasas, percentiles, costos y hallazgos están en `metrics`, `costs`
y `findings` (comando `audit`).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

# Integridad entre eventos que NO se rechaza en la ingesta, porque los eventos de una misma
# ejecución pueden llegar en archivos distintos y en cualquier orden.
INTEGRITY_CHECKS: dict[str, str] = {
    "executions_without_start": "SELECT COUNT(*) FROM v_executions WHERE start_time IS NULL",
    "executions_without_end": "SELECT COUNT(*) FROM v_executions WHERE end_time IS NULL",
    "attempts_without_end": "SELECT COUNT(*) FROM v_attempts WHERE end_time IS NULL",
    "steps_without_end": "SELECT COUNT(*) FROM v_steps WHERE end_time IS NULL",
    "end_before_start": """
        SELECT (SELECT COUNT(*) FROM v_executions WHERE end_time < start_time)
             + (SELECT COUNT(*) FROM v_attempts WHERE end_time < start_time)
             + (SELECT COUNT(*) FROM v_steps WHERE end_time < start_time)
    """,
    # Dos intentos con el mismo número en una ejecución: el conteo de retries sería ambiguo.
    "duplicate_attempt_number": """
        SELECT COUNT(*) FROM (
            SELECT 1 FROM v_attempts WHERE attempt_number IS NOT NULL
            GROUP BY execution_id, attempt_number HAVING COUNT(*) > 1
        )
    """,
    "retry_of_unknown_attempt": """
        SELECT COUNT(*) FROM v_attempts a
        WHERE a.retry_of_attempt_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM v_attempts p
                          WHERE p.attempt_id = a.retry_of_attempt_id
                            AND p.execution_id = a.execution_id)
    """,
}


@dataclass
class Summary:
    ingest_runs: int
    events: int
    events_by_type: dict[str, int]
    executions: int
    executions_by_status: dict[str, int]
    executions_by_subject: dict[str, int]
    attempts: int
    retry_attempts: int
    steps_by_kind: dict[str, int]
    steps_by_status: dict[str, int]
    llm_steps_with_usage: int
    llm_steps_without_usage: int
    errors_by_type: dict[str, int]
    conflicts_by_kind: dict[str, int]
    input_errors: int
    redactions_by_rule: dict[str, int]
    integrity: dict[str, int] = field(default_factory=dict)


def _pairs(conn: sqlite3.Connection, sql: str) -> dict[str, int]:
    return {str(k): int(v) for k, v in conn.execute(sql).fetchall()}


def _scalar(conn: sqlite3.Connection, sql: str) -> int:
    return int(conn.execute(sql).fetchone()[0])


def collect_summary(conn: sqlite3.Connection) -> Summary:
    no_end = "'(sin cierre)'"
    return Summary(
        ingest_runs=_scalar(conn, "SELECT COUNT(*) FROM ingest_runs"),
        events=_scalar(conn, "SELECT COUNT(*) FROM events"),
        events_by_type=_pairs(
            conn, "SELECT event_type, COUNT(*) FROM events GROUP BY 1 ORDER BY 1"
        ),
        executions=_scalar(conn, "SELECT COUNT(*) FROM v_executions"),
        executions_by_status=_pairs(
            conn,
            f"SELECT COALESCE(status, {no_end}), COUNT(*) FROM v_executions "
            "GROUP BY 1 ORDER BY 2 DESC, 1",
        ),
        executions_by_subject=_pairs(
            conn,
            "SELECT COALESCE('agent:' || agent_id, 'workflow:' || workflow_id, '(desconocido)'), "
            "COUNT(*) FROM v_executions GROUP BY 1 ORDER BY 1",
        ),
        attempts=_scalar(conn, "SELECT COUNT(*) FROM v_attempts"),
        retry_attempts=_scalar(conn, "SELECT COUNT(*) FROM v_attempts WHERE attempt_number > 1"),
        steps_by_kind=_pairs(conn, "SELECT step_kind, COUNT(*) FROM v_steps GROUP BY 1 ORDER BY 1"),
        steps_by_status=_pairs(
            conn,
            f"SELECT COALESCE(status, {no_end}), COUNT(*) FROM v_steps "
            "GROUP BY 1 ORDER BY 2 DESC, 1",
        ),
        llm_steps_with_usage=_scalar(
            conn,
            "SELECT COUNT(*) FROM v_steps WHERE step_kind = 'llm_call' AND end_time IS NOT NULL "
            "AND (input_tokens IS NOT NULL OR output_tokens IS NOT NULL)",
        ),
        llm_steps_without_usage=_scalar(
            conn,
            "SELECT COUNT(*) FROM v_steps WHERE step_kind = 'llm_call' AND end_time IS NOT NULL "
            "AND input_tokens IS NULL AND output_tokens IS NULL",
        ),
        errors_by_type=_pairs(
            conn,
            "SELECT entity_type || ':' || error_type, COUNT(*) FROM events "
            "WHERE error_type IS NOT NULL GROUP BY 1 ORDER BY 1",
        ),
        conflicts_by_kind=_pairs(
            conn, "SELECT kind, COUNT(*) FROM conflicts GROUP BY 1 ORDER BY 1"
        ),
        input_errors=_scalar(conn, "SELECT COUNT(*) FROM input_errors"),
        redactions_by_rule=_pairs(
            conn, "SELECT rule, COUNT(*) FROM redactions GROUP BY 1 ORDER BY 1"
        ),
        integrity={name: _scalar(conn, sql) for name, sql in INTEGRITY_CHECKS.items()},
    )
