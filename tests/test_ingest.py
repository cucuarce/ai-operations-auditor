from __future__ import annotations

import json
import random
import sqlite3
from pathlib import Path

import pytest

from auditor import storage
from auditor.fixtures import INVALID_LINE_NUMBERS
from auditor.ingest import ingest_bytes, ingest_file, validate_file
from conftest import EDGE, MAIN, base_event


def _count(conn: sqlite3.Connection, sql: str) -> int:
    return conn.execute(sql).fetchone()[0]


def _jsonl(*events: dict) -> bytes:
    return "".join(json.dumps(e) + "\n" for e in events).encode("utf-8")


def _main_lines() -> int:
    return len(MAIN.read_text(encoding="utf-8").splitlines())


# --- importación idempotente --------------------------------------------------------------


def test_main_dataset_ingests_cleanly(conn) -> None:
    report = ingest_file(conn, MAIN)
    assert report.ok and report.committed
    assert report.accepted == _main_lines()
    assert _count(conn, "SELECT COUNT(*) FROM events") == _main_lines()
    assert _count(conn, "SELECT COUNT(*) FROM v_executions") == 42


def test_reingesting_same_file_does_not_duplicate(conn) -> None:
    first = ingest_file(conn, MAIN)
    snapshot = conn.execute("SELECT * FROM events ORDER BY seq").fetchall()
    second = ingest_file(conn, MAIN)

    assert second.accepted == 0
    assert second.duplicates == first.accepted
    assert second.ok
    assert conn.execute("SELECT * FROM events ORDER BY seq").fetchall() == snapshot
    assert _count(conn, "SELECT COUNT(*) FROM ingest_runs") == 2
    assert _count(conn, "SELECT COUNT(*) FROM v_executions") == 42


def test_semantic_duplicates_are_detected(conn) -> None:
    """Mismo evento con otro offset horario: mismo instante, mismo contenido => duplicado."""
    ingest_file(conn, MAIN)
    report = ingest_file(conn, EDGE / "duplicates.jsonl")
    assert (report.accepted, report.duplicates, len(report.conflicts)) == (0, 5, 0)


def test_duplicates_within_a_single_file(conn) -> None:
    report = ingest_file(conn, EDGE / "duplicates.jsonl")
    assert (report.accepted, report.duplicates) == (2, 3)


# --- conflictos ---------------------------------------------------------------------------


def test_conflicts_are_recorded_and_never_overwrite(conn) -> None:
    ingest_file(conn, MAIN)
    before = conn.execute("SELECT * FROM events ORDER BY seq").fetchall()

    report = ingest_file(conn, EDGE / "conflicts.jsonl")

    assert [(c.line, c.kind) for c in report.conflicts] == [
        (1, "event_id_conflict"),
        (2, "lifecycle_conflict"),
        (3, "parent_mismatch"),
        (5, "event_id_conflict"),
    ]
    assert report.accepted == 1  # sólo evt-exe-9001-started (línea 4)
    after = conn.execute("SELECT * FROM events WHERE event_id != 'evt-exe-9001-started'")
    assert sorted(map(tuple, after.fetchall())) == sorted(map(tuple, before))
    status = conn.execute("SELECT status FROM v_executions WHERE execution_id = 'exe-0001'")
    assert status.fetchone()[0] == "succeeded"
    agent = conn.execute("SELECT agent_id FROM v_executions WHERE execution_id = 'exe-9001'")
    assert agent.fetchone()[0] == "support-triage-agent"
    assert _count(conn, "SELECT COUNT(*) FROM conflicts") == 4


def test_conflict_is_reported_again_on_reimport_but_data_unchanged(conn) -> None:
    ingest_file(conn, MAIN)
    ingest_file(conn, EDGE / "conflicts.jsonl")
    again = ingest_file(conn, EDGE / "conflicts.jsonl")
    assert len(again.conflicts) == 4
    assert again.duplicates == 1
    assert again.accepted == 0


def test_step_kind_mismatch_is_parent_conflict(conn) -> None:
    started = base_event("step.started")
    finished = base_event("step.finished", step_kind="llm_call")  # started dice tool_call
    report = ingest_bytes(conn, _jsonl(started, finished), "mem")
    assert [c.kind for c in report.conflicts] == ["parent_mismatch"]


# --- errores de entrada -------------------------------------------------------------------


def test_invalid_lines_reported_with_line_numbers(conn) -> None:
    report = ingest_file(conn, EDGE / "invalid.jsonl")
    assert tuple(i.line for i in report.input_errors) == INVALID_LINE_NUMBERS
    assert report.accepted == 2
    assert report.blank_lines == 1
    stored = [r[0] for r in conn.execute("SELECT source_line FROM input_errors ORDER BY id")]
    assert tuple(stored) == INVALID_LINE_NUMBERS
    assert not any("Resumí el ticket" in i.message for i in report.input_errors)


def test_strict_mode_is_all_or_nothing(conn) -> None:
    report = ingest_file(conn, EDGE / "invalid.jsonl", strict=True)
    assert not report.committed
    assert report.run_id is None
    for table in ("events", "ingest_runs", "input_errors"):
        assert _count(conn, f"SELECT COUNT(*) FROM {table}") == 0


def test_strict_mode_commits_clean_files(conn) -> None:
    report = ingest_file(conn, MAIN, strict=True)
    assert report.committed


def test_line_handling_bom_crlf_blank_and_bad_utf8(conn) -> None:
    a = json.dumps(base_event()).encode()
    b = json.dumps(base_event("execution.finished")).encode()
    data = b"\xef\xbb\xbf" + a + b"\r\n\r\n   \r\n\xff\xfe\r\n" + b + b"\r\n"
    report = ingest_bytes(conn, data, "mem")
    assert report.accepted == 2
    assert report.blank_lines == 2
    assert [(i.line, i.message) for i in report.input_errors] == [
        (4, "la línea no es UTF-8 válido")
    ]


def test_validate_does_not_touch_persistent_db(tmp_path: Path) -> None:
    report = validate_file(EDGE / "conflicts.jsonl")
    assert [c.kind for c in report.conflicts] == ["event_id_conflict"]  # sólo el interno
    assert not list(tmp_path.iterdir())


# --- trazabilidad, orden temporal y vistas ------------------------------------------------


def test_events_keep_source_line_and_run(conn) -> None:
    report = ingest_file(conn, MAIN)
    lines = MAIN.read_text(encoding="utf-8").splitlines()
    for event_id, line, run in conn.execute(
        "SELECT event_id, source_line, ingest_run_id FROM events"
    ):
        assert json.loads(lines[line - 1])["event_id"] == event_id
        assert run == report.run_id


def test_out_of_order_input_yields_same_entities_and_timeline(tmp_path: Path) -> None:
    lines = MAIN.read_text(encoding="utf-8").splitlines()
    shuffled = lines[:]
    random.Random(7).shuffle(shuffled)
    shuffled_file = tmp_path / "shuffled.jsonl"
    shuffled_file.write_text("\n".join(shuffled) + "\n", encoding="utf-8")

    def views(path: Path) -> tuple:
        c = storage.connect(tmp_path / f"{path.stem}.db")
        ingest_file(c, path)
        result = tuple(
            c.execute(f"SELECT * FROM {v} ORDER BY 1").fetchall()
            for v in ("v_executions", "v_attempts", "v_steps")
        )
        timeline = [r[0] for r in c.execute("SELECT event_id FROM events ORDER BY ts, event_id")]
        c.close()
        return tuple(map(lambda rows: [tuple(r) for r in rows], result)), timeline

    sorted_views, sorted_timeline = views(MAIN)
    shuffled_views, shuffled_timeline = views(shuffled_file)
    assert sorted_views == shuffled_views
    assert sorted_timeline == shuffled_timeline == [json.loads(x)["event_id"] for x in lines]


def test_latency_is_computed_only_when_both_ends_exist(conn) -> None:
    events = [
        base_event(timestamp="2026-10-01T08:00:00Z"),
        base_event("attempt.started", timestamp="2026-10-01T08:00:00.250Z"),
        base_event(
            "step.started", step_kind="llm_call", tool_name=None, timestamp="2026-10-01T08:00:00.3Z"
        ),
        base_event("step.finished", timestamp="2026-10-01T08:00:01.8Z"),
        base_event("execution.finished", timestamp="2026-10-01T05:00:02.5-03:00"),
    ]
    ingest_bytes(conn, _jsonl(*events), "mem")
    execution = conn.execute("SELECT * FROM v_executions").fetchone()
    assert execution["latency_ms"] == 2500
    assert execution["status"] == "succeeded"
    attempt = conn.execute("SELECT * FROM v_attempts").fetchone()
    assert attempt["end_time"] is None
    assert attempt["status"] is None
    assert attempt["latency_ms"] is None
    step = conn.execute("SELECT * FROM v_steps").fetchone()
    assert step["latency_ms"] == 1500
    assert step["input_tokens"] is None and step["output_tokens"] is None


def test_orphan_events_still_create_entity_rows(conn) -> None:
    """Un finished sin started: la entidad existe, pero start_time y latencia quedan NULL."""
    ingest_bytes(conn, _jsonl(base_event("execution.finished", status="failed")), "mem")
    row = conn.execute("SELECT * FROM v_executions").fetchone()
    assert row["start_time"] is None and row["latency_ms"] is None
    assert row["status"] == "failed"


def test_db_schema_version_mismatch_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    storage.connect(path).close()
    raw = sqlite3.connect(path)
    raw.execute("UPDATE schema_meta SET value = '0' WHERE key = 'db_schema_version'")
    raw.commit()
    raw.close()
    with pytest.raises(storage.SchemaVersionError):
        storage.connect(path)


def test_conflicts_reference_the_event_they_collide_with(conn) -> None:
    ingest_file(conn, MAIN)
    ingest_file(conn, EDGE / "conflicts.jsonl")
    rows = conn.execute("SELECT kind, existing_event_id FROM conflicts ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [
        ("event_id_conflict", "evt-exe-0001-finished"),
        ("lifecycle_conflict", "evt-exe-0002-finished"),
        ("parent_mismatch", "evt-exe-0003-a1-started"),
        ("event_id_conflict", "evt-exe-9001-started"),
    ]


# --- ejecuciones, intentos y retries ------------------------------------------------------


def test_retry_keeps_one_execution_and_the_failure_history(conn) -> None:
    """exe-0007: 429 en el intento 1, éxito en el 2. Base para métricas de retries (Etapa 2)."""
    ingest_file(conn, MAIN)
    executions = conn.execute(
        "SELECT status, error_type, attempts_observed FROM v_executions "
        "WHERE execution_id = 'exe-0007'"
    ).fetchall()
    assert [tuple(r) for r in executions] == [("succeeded", None, 2)]
    attempts = conn.execute(
        "SELECT attempt_number, retry_of_attempt_id, status, error_type, error_code "
        "FROM v_attempts WHERE execution_id = 'exe-0007' ORDER BY attempt_number"
    ).fetchall()
    assert [tuple(r) for r in attempts] == [
        (1, None, "failed", "rate_limit", "429"),
        (2, "exe-0007-a1", "succeeded", None, None),
    ]


def test_tokens_exist_only_at_step_level(conn) -> None:
    """Sumar tokens de distintos niveles no puede duplicar: sólo los step.finished los llevan."""
    ingest_file(conn, MAIN)
    levels = conn.execute(
        "SELECT DISTINCT event_type, step_kind FROM events "
        "WHERE input_tokens IS NOT NULL OR output_tokens IS NOT NULL"
    ).fetchall()
    assert [tuple(r) for r in levels] == [("step.finished", "llm_call")]


def test_integrity_checks_detect_and_resolve_across_files(conn) -> None:
    from auditor.summary import collect_summary

    retry = base_event(
        "attempt.started",
        event_id="e-a2",
        attempt_id="att-2",
        attempt_number=2,
        retry_of_attempt_id="att-1",
    )
    ingest_bytes(conn, _jsonl(retry), "f1")
    assert collect_summary(conn).integrity["retry_of_unknown_attempt"] == 1

    original = base_event("attempt.started", event_id="e-a1")  # att-1, llega después
    ingest_bytes(conn, _jsonl(original), "f2")
    integrity = collect_summary(conn).integrity
    assert integrity["retry_of_unknown_attempt"] == 0
    assert integrity["duplicate_attempt_number"] == 0

    same_number = base_event("attempt.started", event_id="e-a1b", attempt_id="att-1b")
    backwards = base_event(
        "attempt.finished", event_id="e-a1-end", timestamp="2026-10-01T07:59:59Z"
    )
    ingest_bytes(conn, _jsonl(same_number, backwards), "f3")
    integrity = collect_summary(conn).integrity
    assert integrity["duplicate_attempt_number"] == 1
    assert integrity["end_before_start"] == 1
    assert integrity["executions_without_start"] == 1
