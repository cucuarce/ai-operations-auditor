"""Contrato de datos v1.0: eventos de ejecución de agentes y workflows.

Conceptos (ver docs/data_contract.md):

- Evento: registro inmutable de un hecho puntual (una línea del JSONL). Es la unidad de ingesta.
- Ejecución (execution): una corrida lógica de un agente o workflow. Tiene 1..N intentos.
- Intento (attempt): una tentativa de completar la ejecución. Los retries son intentos nuevos,
  numerados y enlazados con `retry_of_attempt_id`.
- Step: unidad de trabajo dentro de un intento. `step_kind` distingue `tool_call` de `llm_call`.

Ejecuciones, intentos y steps NO se envían como registros: se reconstruyen a partir de pares de
eventos `<entidad>.started` / `<entidad>.finished`. Un `started` sin `finished` es una entidad
sin cierre observado; el auditor no completa ese dato.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_serializer,
    field_validator,
    model_validator,
)

from auditor.sanitize import safe_label

SCHEMA_VERSION = "1.0"
SUPPORTED_SCHEMA_VERSIONS = frozenset({SCHEMA_VERSION})

# Formato canónico de timestamps: ancho fijo, UTC, microsegundos. Ordenar el texto equivale a
# ordenar en el tiempo, lo que permite comparar en SQLite sin conversiones.
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

Identifier = Annotated[
    str,
    StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:\-]*$"),
]
# Nombres de modelo suelen incluir "/" (p. ej. "org/model-name").
ModelName = Annotated[
    str,
    StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/\-]*$"),
]
ErrorCode = Annotated[
    str,
    StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:\-]*$"),
]
MetadataKey = Annotated[
    str,
    StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z][A-Za-z0-9_.\-]*$"),
]
MetadataValue = Annotated[str, StringConstraints(max_length=256)] | bool | int | float | None
TokenCount = Annotated[int, Field(strict=True, ge=0)]
AttemptNumber = Annotated[int, Field(strict=True, ge=1, le=1000)]

MAX_METADATA_KEYS = 32


class Status(StrEnum):
    """Estado terminal informado por un evento `*.finished`."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class ErrorType(StrEnum):
    TIMEOUT = "timeout"
    RATE_LIMIT = "rate_limit"
    TOOL_ERROR = "tool_error"
    INVALID_RESPONSE = "invalid_response"
    PROVIDER_ERROR = "provider_error"
    NETWORK_ERROR = "network_error"
    UNKNOWN = "unknown"


class StepKind(StrEnum):
    TOOL_CALL = "tool_call"
    LLM_CALL = "llm_call"


class _Strict(BaseModel):
    # extra="forbid": un campo fuera del contrato invalida el evento. Así contenido como
    # prompts o respuestas no entra por accidente con un nombre no previsto.
    model_config = ConfigDict(extra="forbid", frozen=True)


class ErrorInfo(_Strict):
    type: ErrorType
    code: ErrorCode | None = None
    message: Annotated[str, StringConstraints(min_length=1, max_length=1000)] | None = None


class Usage(_Strict):
    """Tokens reportados por el proveedor. Cada campo es opcional de forma independiente."""

    input_tokens: TokenCount | None = None
    output_tokens: TokenCount | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Usage:
        if self.input_tokens is None and self.output_tokens is None:
            raise ValueError("usage vacío: omitir el campo si el proveedor no reporta tokens")
        return self


class _EventBase(_Strict):
    schema_version: Literal["1.0"]
    event_id: Identifier
    timestamp: AwareDatetime
    execution_id: Identifier
    metadata: Annotated[dict[MetadataKey, MetadataValue], Field(max_length=MAX_METADATA_KEYS)] = (
        Field(default_factory=dict)
    )

    @field_validator("timestamp")
    @classmethod
    def _to_utc(cls, value: datetime) -> datetime:
        return value.astimezone(UTC)

    @field_serializer("timestamp")
    def _serialize_ts(self, value: datetime) -> str:
        return value.strftime(TIMESTAMP_FORMAT)

    # --- identidad de la entidad a la que se refiere el evento -----------------------------
    @property
    def entity_type(self) -> str:
        return self.event_type.split(".")[0]  # type: ignore[attr-defined]

    @property
    def phase(self) -> str:
        return self.event_type.split(".")[1]  # type: ignore[attr-defined]

    @property
    def entity_id(self) -> str:
        raise NotImplementedError


def _check_terminal(status: Status, error: ErrorInfo | None) -> None:
    if status is Status.SUCCEEDED and error is not None:
        raise ValueError("status 'succeeded' no admite 'error'")


class ExecutionStarted(_EventBase):
    event_type: Literal["execution.started"]
    agent_id: Identifier | None = None
    workflow_id: Identifier | None = None

    @model_validator(mode="after")
    def _exactly_one_subject(self) -> ExecutionStarted:
        if (self.agent_id is None) == (self.workflow_id is None):
            raise ValueError("se requiere exactamente uno de 'agent_id' o 'workflow_id'")
        return self

    @property
    def entity_id(self) -> str:
        return self.execution_id


class ExecutionFinished(_EventBase):
    event_type: Literal["execution.finished"]
    status: Status
    error: ErrorInfo | None = None

    @model_validator(mode="after")
    def _terminal(self) -> ExecutionFinished:
        _check_terminal(self.status, self.error)
        return self

    @property
    def entity_id(self) -> str:
        return self.execution_id


class AttemptStarted(_EventBase):
    event_type: Literal["attempt.started"]
    attempt_id: Identifier
    attempt_number: AttemptNumber
    retry_of_attempt_id: Identifier | None = None

    @model_validator(mode="after")
    def _retry_chain(self) -> AttemptStarted:
        if self.attempt_number == 1 and self.retry_of_attempt_id is not None:
            raise ValueError("attempt_number=1 no puede tener 'retry_of_attempt_id'")
        if self.retry_of_attempt_id == self.attempt_id:
            raise ValueError("un intento no puede ser retry de sí mismo")
        return self

    @property
    def entity_id(self) -> str:
        return self.attempt_id


class AttemptFinished(_EventBase):
    event_type: Literal["attempt.finished"]
    attempt_id: Identifier
    status: Status
    error: ErrorInfo | None = None

    @model_validator(mode="after")
    def _terminal(self) -> AttemptFinished:
        _check_terminal(self.status, self.error)
        return self

    @property
    def entity_id(self) -> str:
        return self.attempt_id


class StepStarted(_EventBase):
    event_type: Literal["step.started"]
    attempt_id: Identifier
    step_id: Identifier
    step_kind: StepKind
    tool_name: Identifier | None = None
    provider: Identifier | None = None
    model: ModelName | None = None

    @model_validator(mode="after")
    def _kind_fields(self) -> StepStarted:
        if self.step_kind is StepKind.TOOL_CALL:
            if self.tool_name is None:
                raise ValueError("step_kind 'tool_call' requiere 'tool_name'")
            if self.provider is not None or self.model is not None:
                raise ValueError("'provider' y 'model' sólo aplican a step_kind 'llm_call'")
        elif self.tool_name is not None:
            raise ValueError("'tool_name' sólo aplica a step_kind 'tool_call'")
        return self

    @property
    def entity_id(self) -> str:
        return self.step_id


class StepFinished(_EventBase):
    event_type: Literal["step.finished"]
    attempt_id: Identifier
    step_id: Identifier
    step_kind: StepKind
    status: Status
    error: ErrorInfo | None = None
    usage: Usage | None = None

    @model_validator(mode="after")
    def _terminal(self) -> StepFinished:
        _check_terminal(self.status, self.error)
        if self.usage is not None and self.step_kind is not StepKind.LLM_CALL:
            raise ValueError("'usage' sólo aplica a step_kind 'llm_call'")
        return self

    @property
    def entity_id(self) -> str:
        return self.step_id


Event = Annotated[
    ExecutionStarted
    | ExecutionFinished
    | AttemptStarted
    | AttemptFinished
    | StepStarted
    | StepFinished,
    Field(discriminator="event_type"),
]
EVENT_ADAPTER: TypeAdapter[Event] = TypeAdapter(Event)
EVENT_TYPES = (
    "execution.started",
    "execution.finished",
    "attempt.started",
    "attempt.finished",
    "step.started",
    "step.finished",
)


def parse_event(data: dict) -> Event:
    """Valida un dict ya sanitizado. Lanza `ValidationError` o `ValueError`."""
    version = data.get("schema_version")
    if version not in SUPPORTED_SCHEMA_VERSIONS:
        raise ValueError(
            f"schema_version no soportado; versiones aceptadas: {sorted(SUPPORTED_SCHEMA_VERSIONS)}"
        )
    return EVENT_ADAPTER.validate_python(data)


def format_validation_error(exc: ValidationError) -> list[str]:
    """Mensajes legibles SIN el valor de entrada (podría contener datos sensibles)."""
    messages = []
    for err in exc.errors(include_input=False, include_url=False, include_context=False):
        # `loc` incluye nombres de clave provistos por el usuario (campos extra, claves de
        # metadata): también se enmascaran.
        loc = ".".join(safe_label(part) for part in err["loc"]) or "<raíz>"
        messages.append(f"{loc}: {err['msg']}")
    return messages


def canonical_json(event: Event) -> str:
    """Serialización canónica: base del hash de contenido y del payload persistido."""
    return json.dumps(
        event.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def content_hash(event: Event) -> str:
    return hashlib.sha256(canonical_json(event).encode("utf-8")).hexdigest()
