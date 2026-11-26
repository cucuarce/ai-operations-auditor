"""Capa de datos del dashboard: lectura de sólo lectura + adaptación de la salida del motor.

No importa Streamlit (se testea sin él) y no recalcula ninguna regla: métricas, incidentes,
costos y hallazgos salen de `report.build_report`, el mismo cálculo que el comando `audit`. Aquí
sólo se seleccionan, agrupan para mostrar y formatean valores. Un dato ausente se muestra como
"n/d", nunca como 0.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from auditor import costs, metrics, storage
from auditor.report import build_report
from auditor.schema import TIMESTAMP_FORMAT

MISSING = "n/d"

# Casos guía del dataset sintético. Sólo se ofrecen si existen en la base; un test verifica que
# la descripción coincide con lo que calcula el motor.
FEATURED = {
    "exe-0007": "HTTP 429 seguido de recuperación por retry",
    "exe-0016": "retries agotados por HTTP 429",
    "exe-0031": "consumo elevado de tokens",
}

# Columnas que el dashboard muestra de cada evento. No incluye metadata ni payload.
_EVENT_COLUMNS = (
    "event_id, ts, event_type, entity_type, entity_id, execution_id, attempt_id, step_id, "
    "status, attempt_number, retry_of_attempt_id, step_kind, tool_name, provider, model, "
    "input_tokens, output_tokens, error_type, error_code, error_message"
)


@dataclass(frozen=True)
class DashboardData:
    source: str
    report: dict[str, Any]
    dataset: metrics.Dataset
    events: list[dict[str, Any]]


def load(db_path: str | Path, prices_path: str | Path) -> DashboardData:
    """Calcula el reporte con el motor sobre una conexión de sólo lectura."""
    table = costs.load_price_table(Path(prices_path))
    conn = storage.connect_readonly(db_path)
    try:
        report = build_report(conn, table)
        dataset = metrics.load_dataset(conn)
        events = [
            dict(r) for r in conn.execute(f"SELECT {_EVENT_COLUMNS} FROM events ORDER BY ts, seq")
        ]
    finally:
        conn.close()
    return DashboardData(str(db_path), report, dataset, events)


def fmt(value: Any) -> str:
    """Formato de presentación. None -> "n/d" (dato no reportado), nunca 0."""
    if value is None:
        return MISSING
    if isinstance(value, bool):
        return "sí" if value else "no"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:.1%}" if 0 <= value <= 1 else f"{value:,.2f}"
    return str(value)


def display(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Filas listas para tabla: todo como texto, faltantes como "n/d"."""
    return [{k: fmt(v) for k, v in row.items()} for row in rows]


def rate_label(rate: dict[str, Any]) -> str:
    value = "n/d" if rate["value"] is None else f"{rate['value']:.1%}"
    return f"{value} ({rate['numerator']}/{rate['denominator']})"


# --- 1. estado operativo ------------------------------------------------------------------


def status_overview(report: dict[str, Any]) -> dict[str, Any]:
    ex = report["reliability"]["executions"]
    lat = report["latency"]["executions"]
    return {
        "total": ex["total"],
        "by_status": ex["by_status"],
        "closed": ex["closed"],
        "open": ex["by_status"]["sin_cierre"],
        "success_rate": ex["success_rate"],
        "with_retries": ex["with_retries"],
        "recovered_by_retry": ex["recovered_by_retry"],
        "failed_after_retries": ex["failed_after_retries"],
        "latency": [
            {
                "grupo": name,
                **{k: lat[key][k] for k in ("n", "min_ms", "p50_ms", "p95_ms", "max_ms")},
            }
            for name, key in (
                ("todas", "all"),
                ("sin reintentos", "without_retries"),
                ("con reintentos", "with_retries"),
            )
        ],
        "latency_excluded": lat["excluded"],
        "latency_method": report["latency"]["method"],
    }


def plural(n: int, singular: str, plural_form: str) -> str:
    """'1 ejecución', '2 ejecuciones'."""
    return f"{n} {singular if n == 1 else plural_form}"


def cost_label(value: str | None, currency: str, places: int = 4) -> str:
    """Importe redondeado sólo para lectura ('USD 0,3913'); el valor exacto no se modifica."""
    if value is None:
        return MISSING
    rounded = Decimal(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    return f"{currency} {str(rounded).replace('.', ',')}"


# Categorías de advertencias, en el orden en que se resumen.
INCOMPLETE = "registros incompletos"
SMALL_SAMPLE = "muestra insuficiente"
PARTIAL_USAGE = "uso de tokens incompleto"
PARTIAL_COST = "costo parcial"
NOT_EVALUATED = "regla no evaluada"

_INTEGRITY_NOUNS = {
    "executions_without_end": ("ejecución", "ejecuciones"),
    "attempts_without_end": ("attempt", "attempts"),
    "steps_without_end": ("step", "steps"),
}


def warning_items(report: dict[str, Any]) -> list[dict[str, str]]:
    """Advertencias de datos faltantes y muestras chicas, derivadas del reporte, con categoría."""
    out: list[dict[str, str]] = []

    def add(category: str, text: str) -> None:
        out.append({"categoria": category, "texto": text})

    ex = report["reliability"]["executions"]
    if n := ex["by_status"]["sin_cierre"]:
        add(
            INCOMPLETE,
            f"{plural(n, 'ejecución', 'ejecuciones')} sin cierre observado: "
            f"{'queda' if n == 1 else 'quedan'} fuera de la tasa de éxito y de la latencia "
            "(no se cuenta como fallo).",
        )
    if n := ex["without_start"]:
        executions = plural(n, "ejecución", "ejecuciones")
        add(INCOMPLETE, f"{executions} sin inicio observado: sin latencia.")
    for check, count in report["data_quality"]["integrity_checks"].items():
        if count:
            nouns = _INTEGRITY_NOUNS.get(check)
            what = f"{plural(count, *nouns)} sin evento de cierre" if nouns else str(count)
            add(INCOMPLETE, f"Chequeo de integridad `{check}`: {what}.")
    lat = report["latency"]["executions"]
    for name, key in (
        ("todas", "all"),
        ("sin reintentos", "without_retries"),
        ("con reintentos", "with_retries"),
    ):
        for note in ("p50_nota", "p95_nota"):
            if note in lat[key]:
                add(SMALL_SAMPLE, f"Latencia ({name}): {note[:3]} no publicado, {lat[key][note]}.")
    calls = report["tokens"]["llm_calls"]
    if calls["with_partial_usage"] or calls["without_usage"]:
        add(
            PARTIAL_USAGE,
            f"{plural(calls['without_usage'], 'llamada LLM', 'llamadas LLM')} sin uso reportado y "
            f"{plural(calls['with_partial_usage'], 'llamada', 'llamadas')} con uso parcial: "
            "los tokens conocidos son una cota inferior.",
        )
    cov = report["cost"]["coverage"]
    if cov["not_costed"]:
        add(
            PARTIAL_COST,
            f"Costo calculable para {rate_label(cov['calls'])} de las llamadas LLM: "
            "es un total parcial.",
        )
    for rule in report["findings"]["not_evaluated"]:
        add(NOT_EVALUATED, f"Regla no evaluada: {rule}.")
    return out


def warnings(report: dict[str, Any]) -> list[str]:
    return [w["texto"] for w in warning_items(report)]


def warning_summary(items: list[dict[str, str]]) -> list[tuple[str, int]]:
    counts: dict[str, int] = defaultdict(int)
    for w in items:
        counts[w["categoria"]] += 1
    return list(counts.items())


# --- 2. incidentes y hallazgos ------------------------------------------------------------


def incidents(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Incidentes deduplicados del motor (uno por fallo, en su nivel de origen)."""
    return report["reliability"]["errors"]["items"]


def incidents_by_type(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "error_type": g["error_type"],
            "error_code": g["error_code"],
            "incidentes": g["incidents"],
            "ejecuciones": g["executions"],
            "nivel": ", ".join(f"{k} {v}" for k, v in g["by_level"].items()),
        }
        for g in report["reliability"]["errors"]["by_type_and_code"]
    ]


def incidents_by_component(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Agrupa los mismos incidentes por la herramienta o el modelo del step de origen."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for inc in incidents(report):
        if inc["level"] != "step":
            key = (inc["level"], "(sin step de origen)")
        elif inc["step_kind"] == "tool_call":
            key = ("tool_call", inc["tool_name"] or MISSING)
        else:
            key = ("llm_call", inc["model"] or "(modelo no informado)")
        groups[key].append(inc)
    return [
        {
            "tipo": kind,
            "componente": name,
            "incidentes": len(items),
            "ejecuciones": len({i["execution_id"] for i in items}),
            "error_types": ", ".join(sorted({i["error_type"] for i in items})),
        }
        for (kind, name), items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]


SEVERITY_ORDER = ("alta", "media", "baja")


def findings(report: dict[str, Any]) -> list[dict[str, Any]]:
    return report["findings"]["items"]


def findings_by_severity(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Los mismos hallazgos del motor, alta → media → baja (orden estable dentro de cada nivel)."""
    return sorted(findings(report), key=lambda f: SEVERITY_ORDER.index(f["severity"]))


def evidence_ids(finding: dict[str, Any]) -> dict[str, list[str]]:
    return {
        level: finding["evidence"].get(f"{level}_ids", [])
        for level in ("execution", "attempt", "step")
    }


def findings_for_execution(report: dict[str, Any], execution_id: str) -> list[dict[str, Any]]:
    return [f for f in findings(report) if execution_id in f["evidence"].get("execution_ids", [])]


def incidents_for_execution(report: dict[str, Any], execution_id: str) -> list[dict[str, Any]]:
    return [i for i in incidents(report) if i["execution_id"] == execution_id]


# --- 3. tokens y costos -------------------------------------------------------------------


def cost_overview(report: dict[str, Any]) -> dict[str, Any]:
    cost, tokens = report["cost"], report["tokens"]
    cov = cost["coverage"]
    not_costed = [c for c in cost["per_call"] if c["cost"] is None]
    return {
        "simulated": cost["basis"] == "simulado",
        "basis": cost["basis"],
        "known_cost": cost["known_cost"],
        "currency": cost["currency"],
        "interpretation": cost["interpretation"],
        "notice": cost["price_table"]["notice"],
        "table_version": cost["price_table"]["table_version"],
        "coverage": cov["calls"],
        "not_costed_calls": cov["not_costed"],
        "reasons": [
            {"motivo": r, "llamadas": n, "descripción": cov["reason_descriptions"][r]}
            for r, n in cov["not_costed_by_reason"].items()
        ],
        # Una fila por llamada no calculable, con todos sus motivos: nada se cuenta dos veces.
        "not_costed_list": [
            {
                "step_id": c["step_id"],
                "execution_id": c["execution_id"],
                "provider": c["provider"],
                "model": c["model"],
                "input_tokens": c["input_tokens"],
                "output_tokens": c["output_tokens"],
                "motivos": ", ".join(c["not_costed_reasons"]),
            }
            for c in not_costed
        ],
        "tokens_known": tokens["known"],
        "llm_calls": tokens["llm_calls"],
        "by_provider_model": cost["by_provider_model"],
        "by_attempt_outcome": [
            {"resultado del attempt": k, **v} for k, v in cost["by_attempt_outcome"].items()
        ],
    }


# --- 4. execution explorer ----------------------------------------------------------------


def execution_options(data: DashboardData) -> list[str]:
    return [e["execution_id"] for e in data.dataset.executions]


def featured(data: DashboardData) -> dict[str, str]:
    present = set(execution_options(data))
    return {x: label for x, label in FEATURED.items() if x in present}


def _parse(ts: str | None) -> datetime | None:
    return datetime.strptime(ts, TIMESTAMP_FORMAT).replace(tzinfo=UTC) if ts else None


def execution_detail(data: DashboardData, execution_id: str) -> dict[str, Any]:
    ds = data.dataset
    execution = next(e for e in ds.executions if e["execution_id"] == execution_id)
    attempts = sorted(
        ds.attempts_of(execution_id),
        key=lambda a: (a["attempt_number"] is None, a["attempt_number"] or 0, a["attempt_id"]),
    )
    steps = [s for s in ds.steps if s["execution_id"] == execution_id]
    steps.sort(key=lambda s: (s["start_time"] is None, s["start_time"] or "", s["step_id"]))
    costs_by_step = {
        c["step_id"]: c
        for c in data.report["cost"]["per_call"]
        if c["execution_id"] == execution_id
    }
    start = _parse(execution["start_time"])
    events = []
    for ev in (e for e in data.events if e["execution_id"] == execution_id):
        ts = _parse(ev["ts"])
        events.append(
            {
                **ev,
                # Desplazamiento respecto del inicio observado; sin inicio no se calcula.
                "offset_ms": round((ts - start).total_seconds() * 1000) if start and ts else None,
            }
        )
    return {
        "execution": execution,
        "attempts": attempts,
        "retry_edges": [
            (a["retry_of_attempt_id"], a["attempt_id"])
            for a in attempts
            if a["retry_of_attempt_id"] is not None
        ],
        "steps": [
            {
                **s,
                "cost": costs_by_step[s["step_id"]]["cost"]
                if s["step_id"] in costs_by_step
                else None,
                "not_costed_reasons": costs_by_step[s["step_id"]]["not_costed_reasons"]
                if s["step_id"] in costs_by_step
                else [],
            }
            for s in steps
        ],
        "events": events,
        "incidents": incidents_for_execution(data.report, execution_id),
        "findings": findings_for_execution(data.report, execution_id),
    }
