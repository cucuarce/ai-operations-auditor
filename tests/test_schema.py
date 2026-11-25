from __future__ import annotations

import pytest
from pydantic import ValidationError

from auditor.schema import (
    EVENT_TYPES,
    ExecutionStarted,
    canonical_json,
    content_hash,
    format_validation_error,
    parse_event,
)
from conftest import base_event


@pytest.mark.parametrize("event_type", EVENT_TYPES)
def test_minimal_event_of_each_type_is_valid(event_type: str) -> None:
    event = parse_event(base_event(event_type))
    assert event.event_type == event_type
    assert event.entity_type == event_type.split(".")[0]
    assert event.phase == event_type.split(".")[1]


# --- fechas -------------------------------------------------------------------------------


def test_timestamp_is_normalized_to_utc() -> None:
    event = parse_event(base_event(timestamp="2026-10-01T05:00:00-03:00"))
    assert event.model_dump(mode="json")["timestamp"] == "2026-10-01T08:00:00.000000Z"


@pytest.mark.parametrize("ts", ["2026-10-01T08:00:00", "yesterday", "", "2026-13-01T00:00:00Z"])
def test_naive_or_invalid_timestamps_are_rejected(ts: str) -> None:
    with pytest.raises(ValidationError):
        parse_event(base_event(timestamp=ts))


def test_equivalent_instants_have_the_same_content_hash() -> None:
    a = parse_event(base_event(timestamp="2026-10-01T08:00:00Z"))
    b = parse_event(base_event(timestamp="2026-10-01T08:00:00.000+00:00"))
    c = parse_event(base_event(timestamp="2026-10-01T05:00:00-03:00"))
    assert content_hash(a) == content_hash(b) == content_hash(c)


def test_absent_and_null_optionals_hash_identically() -> None:
    a = parse_event(base_event())
    b = parse_event(base_event(workflow_id=None, metadata={}))
    assert canonical_json(a) == canonical_json(b)


# --- estados y errores --------------------------------------------------------------------


@pytest.mark.parametrize("status", ["succeeded", "failed", "timed_out", "cancelled"])
def test_known_statuses(status: str) -> None:
    assert parse_event(base_event("execution.finished", status=status)).status == status


@pytest.mark.parametrize("status", ["ok", "SUCCEEDED", "running", None])
def test_unknown_status_rejected(status: str | None) -> None:
    with pytest.raises(ValidationError):
        parse_event(base_event("execution.finished", status=status))


@pytest.mark.parametrize("event_type", ["execution.finished", "attempt.finished", "step.finished"])
def test_succeeded_cannot_carry_error(event_type: str) -> None:
    with pytest.raises(ValidationError, match="no admite 'error'"):
        parse_event(base_event(event_type, status="succeeded", error={"type": "timeout"}))


def test_failure_without_error_info_is_accepted_and_not_invented() -> None:
    event = parse_event(base_event("execution.finished", status="failed"))
    assert event.error is None


def test_error_type_and_code() -> None:
    event = parse_event(
        base_event(
            "attempt.finished",
            status="failed",
            error={"type": "rate_limit", "code": "429", "message": "Too Many Requests"},
        )
    )
    assert event.error is not None
    assert (event.error.type, event.error.code) == ("rate_limit", "429")


def test_unknown_error_type_rejected() -> None:
    with pytest.raises(ValidationError):
        parse_event(base_event("execution.finished", status="failed", error={"type": "boom"}))


# --- invariantes estructurales -----------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [{"agent_id": None}, {"workflow_id": "wf-1"}],
    ids=["ninguno", "ambos"],
)
def test_execution_requires_exactly_one_subject(fields: dict) -> None:
    with pytest.raises(ValidationError, match="exactamente uno"):
        parse_event(base_event(**fields))


def test_workflow_subject() -> None:
    event = parse_event(base_event(agent_id=None, workflow_id="wf-1"))
    assert isinstance(event, ExecutionStarted)
    assert event.workflow_id == "wf-1"


def test_retry_chain_invariants() -> None:
    retry = parse_event(
        base_event(
            "attempt.started", attempt_id="att-2", attempt_number=2, retry_of_attempt_id="att-1"
        )
    )
    assert retry.retry_of_attempt_id == "att-1"
    with pytest.raises(ValidationError, match="attempt_number=1"):
        parse_event(base_event("attempt.started", retry_of_attempt_id="att-0"))
    with pytest.raises(ValidationError, match="sí mismo"):
        parse_event(base_event("attempt.started", attempt_number=2, retry_of_attempt_id="att-1"))
    with pytest.raises(ValidationError):
        parse_event(base_event("attempt.started", attempt_number=0))


def test_retry_without_link_is_allowed() -> None:
    """Algunos sistemas no registran a qué intento reintentan: no se inventa el enlace."""
    event = parse_event(base_event("attempt.started", attempt_id="att-2", attempt_number=2))
    assert event.retry_of_attempt_id is None


def test_step_kind_field_rules() -> None:
    with pytest.raises(ValidationError, match="requiere 'tool_name'"):
        parse_event(base_event("step.started", tool_name=None))
    with pytest.raises(ValidationError, match="sólo aplican a step_kind 'llm_call'"):
        parse_event(base_event("step.started", model="m-1"))
    with pytest.raises(ValidationError, match="sólo aplica a step_kind 'tool_call'"):
        parse_event(base_event("step.started", step_kind="llm_call"))
    llm = parse_event(
        base_event(
            "step.started", step_kind="llm_call", tool_name=None, provider="p", model="org/m-1"
        )
    )
    assert llm.model == "org/m-1"


def test_usage_rules() -> None:
    ok = parse_event(base_event("step.finished", usage={"input_tokens": 10}))
    assert ok.usage is not None
    assert ok.usage.output_tokens is None  # no reportado != 0
    for bad in (
        {"input_tokens": -1},
        {"input_tokens": "10"},
        {"input_tokens": 1.5},
        {"input_tokens": True},
        {},
        {"input_tokens": None, "output_tokens": None},
    ):
        with pytest.raises(ValidationError):
            parse_event(base_event("step.finished", usage=bad))
    with pytest.raises(ValidationError, match="usage"):
        parse_event(base_event("step.finished", step_kind="tool_call", usage={"input_tokens": 1}))


def test_optional_fields_absent() -> None:
    event = parse_event(base_event("step.started", step_kind="llm_call", tool_name=None))
    assert (event.provider, event.model) == (None, None)
    finished = parse_event(base_event("step.finished"))
    assert finished.usage is None
    assert finished.error is None


# --- contrato cerrado ---------------------------------------------------------------------


def test_extra_fields_rejected_at_any_level() -> None:
    with pytest.raises(ValidationError, match="Extra inputs"):
        parse_event(base_event(prompt="hola"))
    with pytest.raises(ValidationError, match="Extra inputs"):
        parse_event(
            base_event("execution.finished", status="failed", error={"type": "unknown", "x": 1})
        )


def test_unsupported_schema_version() -> None:
    with pytest.raises(ValueError, match="schema_version no soportado"):
        parse_event(base_event(schema_version="2.0"))
    with pytest.raises(ValueError, match="schema_version no soportado"):
        parse_event({k: v for k, v in base_event().items() if k != "schema_version"})


@pytest.mark.parametrize("bad_id", ["", "-starts-with-dash", "has space", "a" * 129, "x@y"])
def test_identifier_format(bad_id: str) -> None:
    with pytest.raises(ValidationError):
        parse_event(base_event(execution_id=bad_id))


def test_metadata_limits() -> None:
    ok = parse_event(base_event(metadata={"a": "x", "b": 1, "c": 1.5, "d": True, "e": None}))
    assert ok.metadata["d"] is True
    for bad in (
        {"nested": {"x": 1}},
        {"lst": [1]},
        {"k": "x" * 257},
        {f"k{i}": i for i in range(33)},
        {"1bad": 1},
    ):
        with pytest.raises(ValidationError):
            parse_event(base_event(metadata=bad))


def test_validation_messages_do_not_echo_input_values() -> None:
    secret = "valor-que-no-debe-aparecer"
    try:
        parse_event(base_event(execution_id=f"bad id {secret}", prompt=secret))
    except ValidationError as exc:
        messages = " ".join(format_validation_error(exc))
    assert secret not in messages
    assert "prompt" in messages and "execution_id" in messages
