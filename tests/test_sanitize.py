from __future__ import annotations

import json

import pytest

from auditor.fixtures import SENSITIVE_LITERALS
from auditor.ingest import ingest_file
from auditor.sanitize import (
    SensitiveDataError,
    find_sensitive_value,
    is_sensitive_key,
    sanitize_event,
)
from conftest import EDGE, base_event


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "db_password",
        "apiKey",
        "x-api-key",
        "API_KEY",
        "authToken",
        "access_token",
        "Authorization",
        "user_email",
        "customerName",
        "session_id",
        "prompt",
        "messages",
        "output",
        "credit_card",
        "phone_number",
    ],
)
def test_sensitive_keys(key: str) -> None:
    assert is_sensitive_key(key)


@pytest.mark.parametrize(
    "key",
    [
        "environment",
        "region",
        "max_tokens",
        "retry_policy",
        "author",
        "trigger",
        "ticket_ref",
        "output_format",
        "oauth_provider",
    ],
)
def test_non_sensitive_keys(key: str) -> None:
    assert not is_sensitive_key(key)


@pytest.mark.parametrize(
    ("value", "rule"),
    [
        ("mail: someone@example.org", "email"),
        ("Bearer abcdefgh12345678", "bearer_token"),
        ("sk-proj-ABCDEFGHIJKLMNOP1234", "api_key"),
        ("gsk_ABCDEFGHIJKLMNOP1234", "api_key"),
        ("AKIAABCDEFGHIJKLMNOP", "aws_access_key"),
        ("eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl", "jwt"),
        ("password=hunter2", "credential_assignment"),
        ("4111 1111 1111 1111", "card_number"),
        ("+54 11 5555-0000", "phone"),
    ],
)
def test_sensitive_value_patterns(value: str, rule: str) -> None:
    assert find_sensitive_value(value) == rule


@pytest.mark.parametrize(
    "value",
    [
        "HTTP 429 Too Many Requests",
        "2026-10-01T08:00:00.000000Z",
        "exe-0001-a1-s1",
        "TCK-1042",
        "model output is not valid JSON",
    ],
)
def test_benign_values(value: str) -> None:
    assert find_sensitive_value(value) is None


def test_metadata_keys_and_values_are_dropped_and_recorded() -> None:
    raw = base_event(
        metadata={"region": "r1", "user_email": "a@b.co", "note": "write to a@b.co", "n": 3}
    )
    clean, redactions = sanitize_event(raw)
    assert clean["metadata"] == {"region": "r1", "n": 3}
    assert {(r.field, r.rule) for r in redactions} == {
        ("metadata.user_email", "sensitive_key"),
        ("metadata.note", "sensitive_value:email"),
    }
    assert raw["metadata"]["user_email"] == "a@b.co"  # no muta la entrada


def test_error_message_is_masked_not_dropped() -> None:
    raw = base_event(
        "execution.finished",
        status="failed",
        error={"type": "provider_error", "message": "401 for x@y.com using Bearer abcdefghijk1"},
    )
    clean, redactions = sanitize_event(raw)
    assert clean["error"]["message"] == ("401 for [REDACTED:email] using [REDACTED:bearer_token]")
    assert [r.field for r in redactions] == ["error.message", "error.message"]


@pytest.mark.parametrize(
    "fields",
    [
        {"agent_id": "sk-live-abcdefghijklmnop1234"},
        {"execution_id": "AKIAABCDEFGHIJKLMNOP"},
    ],
)
def test_secret_in_structural_field_rejects_event(fields: dict) -> None:
    with pytest.raises(SensitiveDataError) as info:
        sanitize_event(base_event(**fields))
    assert next(iter(fields.values())) not in str(info.value)


def test_redaction_records_never_contain_original_values() -> None:
    raw = base_event(metadata={"api_key": "sk-abcdefghijklmnopqrst", "note": "ana@example.com"})
    _, redactions = sanitize_event(raw)
    dumped = repr(redactions)
    assert "sk-abcdefghijklmnopqrst" not in dumped
    assert "ana@example.com" not in dumped


def test_sensitive_fixture_leaves_no_secret_in_database(conn) -> None:
    report = ingest_file(conn, EDGE / "sensitive.jsonl")
    assert report.accepted == 3
    assert [i.line for i in report.input_errors] == [3, 4]
    assert len(report.redactions) == 8

    # Recorre TODAS las tablas y columnas de la base buscando los literales sensibles.
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    dump = []
    for table in tables:
        for row in conn.execute(f"SELECT * FROM {table}"):
            dump.extend(str(v) for v in row)
    text = "\n".join(dump)
    for literal in SENSITIVE_LITERALS:
        assert literal not in text, literal

    kept = conn.execute(
        "SELECT metadata_json FROM events WHERE event_id = 'evt-exe-7001-started'"
    ).fetchone()[0]
    assert kept == '{"environment": "synthetic", "max_tokens": 2048, "ticket_ref": "TCK-1042"}'
    message = conn.execute(
        "SELECT error_message FROM events WHERE event_id = 'evt-exe-7001-finished'"
    ).fetchone()[0]
    assert "[REDACTED:bearer_token]" in message and "[REDACTED:email]" in message
    assert conn.execute("SELECT COUNT(*) FROM redactions").fetchone()[0] == 8


def test_secret_in_key_name_is_never_persisted(conn) -> None:
    """Las claves también son entrada: un secreto como NOMBRE de clave no debe filtrarse por
    mensajes de error, redacciones ni rutas del escaneo estructural."""
    from auditor.ingest import ingest_bytes

    secret = "ana.perez@example.com"
    lines = [
        json.dumps(base_event(event_id="e1", metadata={secret: "x", "region": "r1"})),
        json.dumps({**base_event(event_id="e2"), secret: "x"}),
        json.dumps(
            base_event(
                "execution.finished",
                event_id="e3",
                status="failed",
                error={"type": "unknown", secret: 1},
            )
        ),
        json.dumps({**base_event(event_id="e4"), secret: {"x": "sk-abcdefghijklmnopqrst"}}),
        f'{{"event_id":"e5","{secret}":1,"{secret}":2}}',
    ]
    report = ingest_bytes(conn, ("\n".join(lines) + "\n").encode(), "mem")
    assert report.accepted == 1  # e1: se descarta la clave sensible, se conserva el resto
    assert [i.line for i in report.input_errors] == [2, 3, 4, 5]

    dump = []
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
        for row in conn.execute(f"SELECT * FROM {table}"):
            dump.extend(str(v) for v in row)
    assert secret not in "\n".join(dump)
    assert all("[REDACTED:email]" in i.message for i in report.input_errors)
    assert conn.execute("SELECT field FROM redactions").fetchone()[0] == (
        "metadata.[REDACTED:email]"
    )
