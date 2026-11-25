from __future__ import annotations

import json
from pathlib import Path

from auditor.fixtures import SEED, render_all, write_all
from auditor.ingest import ingest_file, validate_file
from auditor.sanitize import find_sensitive_value
from conftest import FIXTURES, MAIN


def test_generation_is_deterministic() -> None:
    assert render_all() == render_all()


def test_committed_fixtures_match_generator() -> None:
    """Si falla: alguien editó un fixture a mano o cambió el generador sin regenerar."""
    for rel, content in render_all().items():
        assert (FIXTURES / rel).read_bytes() == content.encode("utf-8"), rel


def test_write_all_produces_identical_bytes(tmp_path: Path) -> None:
    write_all(tmp_path)
    for rel in render_all():
        assert (tmp_path / rel).read_bytes() == (FIXTURES / rel).read_bytes()
        assert b"\r\n" not in (tmp_path / rel).read_bytes()


def test_seed_changes_output() -> None:
    assert render_all(SEED + 1)["executions.jsonl"] != render_all()["executions.jsonl"]


def test_main_dataset_is_fully_valid() -> None:
    report = validate_file(MAIN)
    assert report.ok
    assert not report.redactions


def test_main_dataset_contains_no_sensitive_looking_values() -> None:
    def strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for v in value.values():
                yield from strings(v)

    for line in MAIN.read_text(encoding="utf-8").splitlines():
        for s in strings(json.loads(line)):
            assert find_sensitive_value(s) is None, s


def test_main_dataset_covers_required_scenarios(conn) -> None:
    ingest_file(conn, MAIN)

    def exists(sql: str) -> bool:
        return conn.execute(f"SELECT EXISTS ({sql})").fetchone()[0] == 1

    attempts = "(SELECT COUNT(*) FROM v_attempts a WHERE a.execution_id = e.execution_id)"
    scenarios = {
        "success": "SELECT 1 FROM v_executions WHERE status = 'succeeded'",
        "timeout": "SELECT 1 FROM v_executions WHERE status = 'timed_out'",
        "http_429": "SELECT 1 FROM events WHERE error_type = 'rate_limit' AND error_code = '429'",
        "tool_failure": "SELECT 1 FROM v_steps WHERE step_kind = 'tool_call' "
        "AND error_type = 'tool_error'",
        "invalid_response": "SELECT 1 FROM v_steps WHERE error_type = 'invalid_response'",
        "retry_succeeded": f"SELECT 1 FROM v_executions e WHERE status = 'succeeded' "
        f"AND {attempts} > 1",
        "retry_exhausted": f"SELECT 1 FROM v_executions e WHERE status IN "
        f"('failed', 'timed_out') AND {attempts} > 1",
        "slow": "SELECT 1 FROM v_executions WHERE latency_ms > 60000",
        "high_tokens": "SELECT 1 FROM v_steps WHERE input_tokens > 50000",
        "llm_without_usage": "SELECT 1 FROM v_steps WHERE step_kind = 'llm_call' "
        "AND end_time IS NOT NULL AND input_tokens IS NULL AND output_tokens IS NULL "
        "AND status = 'succeeded'",
        "partial_usage": "SELECT 1 FROM v_steps WHERE input_tokens IS NOT NULL "
        "AND output_tokens IS NULL",
        "llm_without_model": "SELECT 1 FROM v_steps WHERE step_kind = 'llm_call' AND model IS NULL",
        "no_metadata": "SELECT 1 FROM events WHERE event_type = 'execution.started' "
        "AND metadata_json = '{}'",
        "incomplete": "SELECT 1 FROM v_executions WHERE end_time IS NULL",
        "cancelled": "SELECT 1 FROM v_executions WHERE status = 'cancelled'",
        "failed_without_error_info": "SELECT 1 FROM v_executions WHERE status = 'failed' "
        "AND error_type IS NULL",
    }
    missing = [name for name, sql in scenarios.items() if not exists(sql)]
    assert not missing
