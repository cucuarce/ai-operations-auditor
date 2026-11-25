"""Generador determinístico del dataset sintético.

Uso:  uv run python -m auditor.fixtures [directorio_salida]   (por defecto data/fixtures)

Todo es ficticio: agentes, workflows, herramientas, proveedores y modelos son nombres inventados
y los "datos personales" de los casos sensibles usan dominios reservados (example.com).
Mismo código + misma semilla => mismos bytes (lo verifica tests/test_fixtures.py).
"""

from __future__ import annotations

import json
import random
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from auditor.schema import TIMESTAMP_FORMAT

SEED = 20261001
BASE_TIME = datetime(2026, 10, 1, 8, 0, 0, tzinfo=UTC)
SLOT_MINUTES = 7
TOTAL_SLOTS = 42
DEFAULT_OUT_DIR = Path("data/fixtures")

INHERIT = object()  # el error de la ejecución hereda el del último intento


@dataclass
class StepSpec:
    kind: str  # "tool_call" | "llm_call"
    duration_ms: int
    tool_name: str | None = None
    provider: str | None = None
    model: str | None = None
    status: str = "succeeded"
    error: dict[str, Any] | None = None
    usage: dict[str, int] | None = None
    finished: bool = True


@dataclass
class AttemptSpec:
    steps: list[StepSpec]
    status: str = "succeeded"
    error: dict[str, Any] | None = None
    delay_ms: int = 0  # espera previa al intento (backoff de retry)
    finished: bool = True


@dataclass
class _Log:
    events: list[dict[str, Any]] = field(default_factory=list)

    def emit(
        self, event_type: str, at: datetime, execution_id: str, entity_id: str, **fields: Any
    ) -> None:
        phase = event_type.split(".")[1]
        event: dict[str, Any] = {
            "schema_version": "1.0",
            "event_id": f"evt-{entity_id}-{phase}",
            "event_type": event_type,
            "timestamp": at.strftime(TIMESTAMP_FORMAT),
            "execution_id": execution_id,
        }
        event.update({k: v for k, v in fields.items() if v is not None})
        self.events.append(event)


def _ms(value: int) -> timedelta:
    return timedelta(milliseconds=value)


def build_execution(
    log: _Log,
    execution_id: str,
    start: datetime,
    attempts: list[AttemptSpec],
    *,
    agent_id: str | None = None,
    workflow_id: str | None = None,
    status: str | None = None,
    error: Any = INHERIT,
    finished: bool = True,
    metadata: dict[str, Any] | None = None,
) -> None:
    log.emit(
        "execution.started",
        start,
        execution_id,
        execution_id,
        agent_id=agent_id,
        workflow_id=workflow_id,
        metadata=metadata,
    )
    t = start + _ms(15)
    previous: str | None = None
    for number, attempt in enumerate(attempts, start=1):
        t += _ms(attempt.delay_ms)
        attempt_id = f"{execution_id}-a{number}"
        log.emit(
            "attempt.started",
            t,
            execution_id,
            attempt_id,
            attempt_id=attempt_id,
            attempt_number=number,
            retry_of_attempt_id=previous,
        )
        t += _ms(5)
        for index, step in enumerate(attempt.steps, start=1):
            step_id = f"{attempt_id}-s{index}"
            log.emit(
                "step.started",
                t,
                execution_id,
                step_id,
                attempt_id=attempt_id,
                step_id=step_id,
                step_kind=step.kind,
                tool_name=step.tool_name,
                provider=step.provider,
                model=step.model,
            )
            t += _ms(step.duration_ms)
            if step.finished:
                log.emit(
                    "step.finished",
                    t,
                    execution_id,
                    step_id,
                    attempt_id=attempt_id,
                    step_id=step_id,
                    step_kind=step.kind,
                    status=step.status,
                    error=step.error,
                    usage=step.usage,
                )
            t += _ms(5)
        if attempt.finished:
            log.emit(
                "attempt.finished",
                t,
                execution_id,
                attempt_id,
                attempt_id=attempt_id,
                status=attempt.status,
                error=attempt.error,
            )
        t += _ms(5)
        previous = attempt_id
    if finished:
        last = attempts[-1]
        log.emit(
            "execution.finished",
            t + _ms(5),
            execution_id,
            execution_id,
            status=status or last.status,
            error=last.error if error is INHERIT else error,
        )


# --- catálogo ficticio --------------------------------------------------------------------

SUBJECTS: list[tuple[str, str]] = [
    ("agent_id", "support-triage-agent"),
    ("agent_id", "invoice-extractor-agent"),
    ("workflow_id", "lead-enrichment-workflow"),
    ("workflow_id", "weekly-report-workflow"),
]
MODELS = [
    ("provider-a", "model-a-small"),
    ("provider-a", "model-a-large"),
    ("provider-b", "model-b-medium"),
]

# Plantilla de steps por sujeto: ("tool", nombre) o ("llm", None).
TEMPLATES: dict[str, list[tuple[str, str | None]]] = {
    "support-triage-agent": [("llm", None), ("tool", "kb.search"), ("llm", None)],
    "invoice-extractor-agent": [("tool", "pdf.extract_text"), ("llm", None)],
    "lead-enrichment-workflow": [
        ("tool", "crm.lookup_contact"),
        ("tool", "web.company_profile"),
        ("llm", None),
        ("tool", "sheets.append_row"),
    ],
    "weekly-report-workflow": [
        ("tool", "sheets.read_range"),
        ("llm", None),
        ("tool", "chat.post_message"),
    ],
}


def _err(type_: str, code: str | None = None, message: str | None = None) -> dict[str, Any]:
    return {k: v for k, v in {"type": type_, "code": code, "message": message}.items() if v}


RATE_LIMIT = _err("rate_limit", "429", "HTTP 429 Too Many Requests: rate limit exceeded")


def _llm(rng: random.Random, duration: int | None = None, **overrides: Any) -> StepSpec:
    provider, model = rng.choice(MODELS)
    spec = StepSpec(
        kind="llm_call",
        duration_ms=duration if duration is not None else rng.randint(600, 4000),
        provider=provider,
        model=model,
        usage={"input_tokens": rng.randint(400, 3500), "output_tokens": rng.randint(50, 600)},
    )
    for key, value in overrides.items():
        setattr(spec, key, value)
    return spec


def _tool(rng: random.Random, name: str, duration: int | None = None, **overrides: Any) -> StepSpec:
    spec = StepSpec(
        kind="tool_call",
        duration_ms=duration if duration is not None else rng.randint(80, 900),
        tool_name=name,
    )
    for key, value in overrides.items():
        setattr(spec, key, value)
    return spec


def _template_steps(rng: random.Random, subject: str) -> list[StepSpec]:
    return [
        _llm(rng) if kind == "llm" else _tool(rng, name or "") for kind, name in TEMPLATES[subject]
    ]


def _metadata(rng: random.Random) -> dict[str, Any]:
    return {
        "environment": "synthetic",
        "trigger": rng.choice(["schedule", "webhook", "manual"]),
        "region": "region-1",
    }


def _special_scenarios(rng: random.Random) -> dict[int, dict[str, Any]]:
    """Escenarios con fallos o particularidades, indexados por slot."""
    sup, inv, lead, rep = (s for _, s in SUBJECTS)
    return {
        # Timeout de herramienta, sin retry.
        3: dict(
            subject=lead,
            attempts=[
                AttemptSpec(
                    [
                        _tool(rng, "crm.lookup_contact"),
                        _tool(
                            rng,
                            "web.company_profile",
                            30000,
                            status="timed_out",
                            error=_err("timeout", "TOOL_TIMEOUT", "tool exceeded 30s deadline"),
                        ),
                    ],
                    status="timed_out",
                    error=_err("timeout", "TOOL_TIMEOUT"),
                )
            ],
            tags=["timeout"],
        ),
        # HTTP 429 y retry exitoso.
        6: dict(
            subject=sup,
            attempts=[
                AttemptSpec(
                    [_llm(rng, 300, status="failed", error=RATE_LIMIT, usage=None)],
                    status="failed",
                    error=RATE_LIMIT,
                ),
                AttemptSpec(_template_steps(rng, sup), delay_ms=2000),
            ],
            tags=["http_429", "retry_succeeded"],
        ),
        # Fallo de herramienta, sin retry.
        9: dict(
            subject=inv,
            attempts=[
                AttemptSpec(
                    [
                        _tool(
                            rng,
                            "pdf.extract_text",
                            status="failed",
                            error=_err("tool_error", "HTTP_500", "upstream returned 500"),
                        )
                    ],
                    status="failed",
                    error=_err("tool_error", "HTTP_500"),
                )
            ],
            tags=["tool_failure"],
        ),
        # Respuesta inválida del modelo.
        12: dict(
            subject=inv,
            attempts=[
                AttemptSpec(
                    [
                        _tool(rng, "pdf.extract_text"),
                        _llm(
                            rng,
                            status="failed",
                            error=_err(
                                "invalid_response",
                                "json_decode_error",
                                "model output is not valid JSON (expected object)",
                            ),
                        ),
                    ],
                    status="failed",
                    error=_err("invalid_response", "json_decode_error"),
                )
            ],
            tags=["invalid_response"],
        ),
        # Retries agotados por 429.
        15: dict(
            subject=sup,
            attempts=[
                AttemptSpec(
                    [_llm(rng, 250, status="failed", error=RATE_LIMIT, usage=None)],
                    status="failed",
                    error=RATE_LIMIT,
                    delay_ms=delay,
                )
                for delay in (0, 1000, 2000)
            ],
            tags=["http_429", "retry_exhausted"],
        ),
        # Error de red en herramienta y retry exitoso.
        18: dict(
            subject=lead,
            attempts=[
                AttemptSpec(
                    [
                        _tool(
                            rng,
                            "crm.lookup_contact",
                            status="failed",
                            error=_err("network_error", "ECONNRESET", "connection reset by peer"),
                        )
                    ],
                    status="failed",
                    error=_err("network_error", "ECONNRESET"),
                ),
                AttemptSpec(_template_steps(rng, lead), delay_ms=1500),
            ],
            tags=["tool_failure", "retry_succeeded"],
        ),
        # Retries agotados por timeout.
        21: dict(
            subject=rep,
            attempts=[
                AttemptSpec(
                    [
                        _tool(
                            rng,
                            "sheets.read_range",
                            15000,
                            status="timed_out",
                            error=_err("timeout", "TOOL_TIMEOUT"),
                        )
                    ],
                    status="timed_out",
                    error=_err("timeout", "TOOL_TIMEOUT"),
                    delay_ms=delay,
                )
                for delay in (0, 3000)
            ],
            tags=["timeout", "retry_exhausted"],
        ),
        # Ejecuciones lentas pero exitosas.
        24: dict(
            subject=rep,
            attempts=[
                AttemptSpec(
                    [
                        _tool(rng, "sheets.read_range", 21000),
                        _llm(rng, 48000),
                        _tool(rng, "chat.post_message"),
                    ]
                )
            ],
            tags=["slow"],
        ),
        27: dict(
            subject=sup,
            attempts=[AttemptSpec([_llm(rng), _tool(rng, "kb.search", 12000), _llm(rng, 35000)])],
            tags=["slow"],
        ),
        # Alto consumo de tokens.
        30: dict(
            subject=inv,
            attempts=[
                AttemptSpec(
                    [
                        _tool(rng, "pdf.extract_text"),
                        _llm(rng, 9000, usage={"input_tokens": 182400, "output_tokens": 7950}),
                    ]
                )
            ],
            tags=["high_tokens"],
        ),
        33: dict(
            subject=rep,
            attempts=[
                AttemptSpec(
                    [
                        _tool(rng, "sheets.read_range"),
                        _llm(rng, 14000, usage={"input_tokens": 96000, "output_tokens": 12400}),
                        _tool(rng, "chat.post_message"),
                    ]
                )
            ],
            tags=["high_tokens"],
        ),
        # Campos opcionales ausentes: sin provider/model/usage y sin metadata.
        36: dict(
            subject=sup,
            attempts=[
                AttemptSpec(
                    [
                        _llm(rng, provider=None, model=None, usage=None),
                        _tool(rng, "kb.search"),
                    ]
                )
            ],
            metadata=None,
            tags=["missing_optional"],
        ),
        # Usage parcial: sólo input_tokens; provider sin model.
        37: dict(
            subject=lead,
            attempts=[
                AttemptSpec(
                    [
                        _tool(rng, "crm.lookup_contact"),
                        _llm(rng, model=None, usage={"input_tokens": 1830}),
                    ]
                )
            ],
            tags=["missing_optional"],
        ),
        # Ejecución sin cierre observado (proceso perdido): nada termina.
        39: dict(
            subject=inv,
            attempts=[
                AttemptSpec([_tool(rng, "pdf.extract_text", finished=False)], finished=False)
            ],
            finished=False,
            tags=["incomplete"],
        ),
        # Cancelada, sin información de error.
        40: dict(
            subject=rep,
            attempts=[
                AttemptSpec([_tool(rng, "sheets.read_range")], status="cancelled", error=None)
            ],
            tags=["cancelled"],
        ),
        # Falló y el sistema de origen no informó el error: no se inventa.
        41: dict(
            subject=lead,
            attempts=[
                AttemptSpec(
                    [_tool(rng, "crm.lookup_contact", status="failed")],
                    status="failed",
                    error=None,
                )
            ],
            tags=["missing_optional"],
        ),
    }


def generate_main(seed: int = SEED) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    log = _Log()
    specials = _special_scenarios(rng)
    kind_by_subject = {name: kind for kind, name in SUBJECTS}
    for slot in range(TOTAL_SLOTS):
        execution_id = f"exe-{slot + 1:04d}"
        start = BASE_TIME + timedelta(minutes=slot * SLOT_MINUTES, seconds=rng.randint(0, 120))
        if slot in specials:
            spec = specials[slot]
            subject = spec["subject"]
            attempts = spec["attempts"]
            metadata = spec.get("metadata", {**_metadata(rng), "scenario": ",".join(spec["tags"])})
            finished = spec.get("finished", True)
        else:
            subject = SUBJECTS[slot % len(SUBJECTS)][1]
            attempts = [AttemptSpec(_template_steps(rng, subject))]
            metadata = {**_metadata(rng), "scenario": "success"}
            finished = True
        build_execution(
            log,
            execution_id,
            start,
            attempts,
            **{kind_by_subject[subject]: subject},
            metadata=metadata,
            finished=finished,
        )
    return sorted(log.events, key=lambda e: (e["timestamp"], e["event_id"]))


# --- archivos de casos borde --------------------------------------------------------------


def _by_id(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {e["event_id"]: e for e in events}


def _with_offset(timestamp: str, offset: timezone) -> str:
    dt = datetime.strptime(timestamp, TIMESTAMP_FORMAT).replace(tzinfo=UTC).astimezone(offset)
    return dt.isoformat()


def generate_duplicates(main: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Duplicados exactos y semánticos (mismo instante expresado con otro offset)."""
    idx = _by_id(main)
    a = idx["evt-exe-0001-started"]
    b = idx["evt-exe-0002-finished"]
    plus_zero = {**a, "timestamp": _with_offset(a["timestamp"], UTC)}
    buenos_aires = {**b, "timestamp": _with_offset(b["timestamp"], timezone(timedelta(hours=-3)))}
    return [a, b, a, plus_zero, buenos_aires]


def generate_conflicts(main: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Eventos que contradicen el dataset principal o a sí mismos."""
    idx = _by_id(main)
    finished_1 = idx["evt-exe-0001-finished"]
    finished_2 = idx["evt-exe-0002-finished"]
    step_ref = idx["evt-exe-0004-a1-s1-started"]
    local = {
        "schema_version": "1.0",
        "event_id": "evt-exe-9001-started",
        "event_type": "execution.started",
        "timestamp": "2026-10-02T10:00:00.000000Z",
        "execution_id": "exe-9001",
        "agent_id": "support-triage-agent",
    }
    return [
        # 1. Mismo event_id, contenido distinto (status reescrito).
        {**finished_1, "status": "failed", "error": _err("unknown")},
        # 2. Otro event_id que pretende cerrar una ejecución ya cerrada.
        {**finished_2, "event_id": "evt-exe-0002-finished-relog", "status": "failed"},
        # 3. Step nuevo que dice pertenecer a un attempt de otra ejecución.
        {
            **step_ref,
            "event_id": "evt-exe-0004-a1-s9-started",
            "step_id": "exe-0004-a1-s9",
            "attempt_id": "exe-0003-a1",
        },
        # 4 y 5. Contradicción dentro del mismo archivo.
        local,
        {**local, "agent_id": "invoice-extractor-agent"},
    ]


INVALID_LINES: list[str] = [
    # 1 válido
    '{"schema_version":"1.0","event_id":"evt-exe-8001-started","event_type":"execution.started",'
    '"timestamp":"2026-10-03T09:00:00Z","execution_id":"exe-8001","agent_id":"support-triage-agent"}',
    # 2 JSON truncado
    '{"schema_version":"1.0","event_id":"evt-bad-json"',
    # 3 no es un objeto
    "[1, 2, 3]",
    # 4 falta event_id
    '{"schema_version":"1.0","event_type":"execution.started","timestamp":"2026-10-03T09:00:00Z",'
    '"execution_id":"exe-8002","agent_id":"support-triage-agent"}',
    # 5 timestamp sin zona horaria
    '{"schema_version":"1.0","event_id":"evt-naive","event_type":"execution.started",'
    '"timestamp":"2026-10-03T09:00:00","execution_id":"exe-8003","agent_id":"support-triage-agent"}',
    # 6 status desconocido
    '{"schema_version":"1.0","event_id":"evt-bad-status","event_type":"execution.finished",'
    '"timestamp":"2026-10-03T09:00:01Z","execution_id":"exe-8001","status":"ok"}',
    # 7 event_type desconocido
    '{"schema_version":"1.0","event_id":"evt-bad-type","event_type":"execution.paused",'
    '"timestamp":"2026-10-03T09:00:01Z","execution_id":"exe-8001"}',
    # 8 schema_version no soportado
    '{"schema_version":"2.0","event_id":"evt-v2","event_type":"execution.started",'
    '"timestamp":"2026-10-03T09:00:00Z","execution_id":"exe-8004","agent_id":"support-triage-agent"}',
    # 9 campo fuera del contrato
    '{"schema_version":"1.0","event_id":"evt-extra","event_type":"execution.started",'
    '"timestamp":"2026-10-03T09:00:00Z","execution_id":"exe-8005","agent_id":"support-triage-agent",'
    '"prompt":"Resumí el ticket del cliente"}',
    # 10 tokens negativos
    '{"schema_version":"1.0","event_id":"evt-neg-tokens","event_type":"step.finished",'
    '"timestamp":"2026-10-03T09:00:02Z","execution_id":"exe-8001","attempt_id":"exe-8001-a1",'
    '"step_id":"exe-8001-a1-s1","step_kind":"llm_call","status":"succeeded",'
    '"usage":{"input_tokens":-5}}',
    # 11 succeeded con error
    '{"schema_version":"1.0","event_id":"evt-ok-with-error","event_type":"execution.finished",'
    '"timestamp":"2026-10-03T09:00:03Z","execution_id":"exe-8001","status":"succeeded",'
    '"error":{"type":"timeout"}}',
    # 12 agent_id y workflow_id a la vez
    '{"schema_version":"1.0","event_id":"evt-two-subjects","event_type":"execution.started",'
    '"timestamp":"2026-10-03T09:00:00Z","execution_id":"exe-8006","agent_id":"support-triage-agent",'
    '"workflow_id":"weekly-report-workflow"}',
    # 13 tool_call sin tool_name
    '{"schema_version":"1.0","event_id":"evt-no-tool","event_type":"step.started",'
    '"timestamp":"2026-10-03T09:00:01Z","execution_id":"exe-8001","attempt_id":"exe-8001-a1",'
    '"step_id":"exe-8001-a1-s2","step_kind":"tool_call"}',
    # 14 clave JSON duplicada
    '{"schema_version":"1.0","event_id":"evt-dup-key","event_id":"evt-dup-key-2",'
    '"event_type":"execution.started","timestamp":"2026-10-03T09:00:00Z","execution_id":"exe-8007",'
    '"agent_id":"support-triage-agent"}',
    # 15 NaN
    '{"schema_version":"1.0","event_id":"evt-nan","event_type":"execution.started",'
    '"timestamp":"2026-10-03T09:00:00Z","execution_id":"exe-8008","agent_id":"support-triage-agent",'
    '"metadata":{"score":NaN}}',
    # 16 attempt_number=1 con retry_of_attempt_id
    '{"schema_version":"1.0","event_id":"evt-bad-retry","event_type":"attempt.started",'
    '"timestamp":"2026-10-03T09:00:00Z","execution_id":"exe-8001","attempt_id":"exe-8001-a1",'
    '"attempt_number":1,"retry_of_attempt_id":"exe-8001-a0"}',
    # 17 línea vacía (se ignora, no es error)
    "",
    # 18 válido
    '{"schema_version":"1.0","event_id":"evt-exe-8001-finished","event_type":"execution.finished",'
    '"timestamp":"2026-10-03T09:00:05Z","execution_id":"exe-8001","status":"failed"}',
    # 19 tokens como string
    '{"schema_version":"1.0","event_id":"evt-str-tokens","event_type":"step.finished",'
    '"timestamp":"2026-10-03T09:00:02Z","execution_id":"exe-8001","attempt_id":"exe-8001-a1",'
    '"step_id":"exe-8001-a1-s3","step_kind":"llm_call","status":"succeeded",'
    '"usage":{"input_tokens":"1200"}}',
    # 20 timestamp no parseable
    '{"schema_version":"1.0","event_id":"evt-bad-ts","event_type":"execution.started",'
    '"timestamp":"yesterday","execution_id":"exe-8009","agent_id":"support-triage-agent"}',
]
# Líneas (1-based) que deben fallar en la validación.
INVALID_LINE_NUMBERS = (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 19, 20)


def generate_sensitive() -> list[dict[str, Any]]:
    """Eventos con datos sensibles ficticios para probar la política de filtrado."""
    base = {"schema_version": "1.0", "timestamp": "2026-10-04T12:00:00.000000Z"}
    return [
        {
            **base,
            "event_id": "evt-exe-7001-started",
            "event_type": "execution.started",
            "execution_id": "exe-7001",
            "agent_id": "support-triage-agent",
            "metadata": {
                "environment": "synthetic",
                "user_email": "ana.perez@example.com",
                "api_key": "sk-test-0000000000000000abcd",
                "customerName": "Ana Pérez",
                "note": "contactar a ana.perez@example.com",
                "ticket_ref": "TCK-1042",
                "max_tokens": 2048,
            },
        },
        {
            **base,
            "event_id": "evt-exe-7001-finished",
            "event_type": "execution.finished",
            "timestamp": "2026-10-04T12:00:04.000000Z",
            "execution_id": "exe-7001",
            "status": "failed",
            "error": _err(
                "provider_error",
                "HTTP_401",
                "auth failed (Bearer abcdefghijklmnop1234) for ana.perez@example.com",
            ),
        },
        {
            **base,
            "event_id": "evt-exe-7002-started",
            "event_type": "execution.started",
            "execution_id": "exe-7002",
            "agent_id": "sk-live-abcdefghijklmnop1234",
        },
        {
            **base,
            "event_id": "evt-exe-7003-started",
            "event_type": "execution.started",
            "execution_id": "exe-7003",
            "agent_id": "support-triage-agent",
            "prompt": "Mi DNI es 30111222 y mi tarjeta 4111 1111 1111 1111",
        },
        {
            **base,
            "event_id": "evt-exe-7004-started",
            "event_type": "execution.started",
            "execution_id": "exe-7004",
            "workflow_id": "weekly-report-workflow",
            "metadata": {
                "db_password": "hunter2",
                "authToken": "opaque-value",
                "region": "region-1",
            },
        },
    ]


# Literales que NUNCA deben aparecer en la base tras ingerir sensitive.jsonl.
SENSITIVE_LITERALS = (
    "ana.perez@example.com",
    "sk-test-0000000000000000abcd",
    "Ana Pérez",
    "abcdefghijklmnop1234",
    "sk-live-abcdefghijklmnop1234",
    "4111 1111 1111 1111",
    "30111222",
    "hunter2",
    "opaque-value",
)


def _dump(events: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events)


def render_all(seed: int = SEED) -> dict[str, str]:
    """Contenido de cada archivo del dataset, por ruta relativa."""
    main = generate_main(seed)
    return {
        "executions.jsonl": _dump(main),
        "edge_cases/duplicates.jsonl": _dump(generate_duplicates(main)),
        "edge_cases/conflicts.jsonl": _dump(generate_conflicts(main)),
        "edge_cases/invalid.jsonl": "".join(line + "\n" for line in INVALID_LINES),
        "edge_cases/sensitive.jsonl": _dump(generate_sensitive()),
    }


def write_all(out_dir: Path = DEFAULT_OUT_DIR, seed: int = SEED) -> list[Path]:
    written = []
    for rel, content in render_all(seed).items():
        path = out_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        written.append(path)
    return written


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    out_dir = Path(args[0]) if args else DEFAULT_OUT_DIR
    for path in write_all(out_dir):
        print(f"escrito: {path.as_posix()}")


if __name__ == "__main__":
    main()
