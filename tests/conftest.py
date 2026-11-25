from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from auditor import storage

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "data" / "fixtures"
MAIN = FIXTURES / "executions.jsonl"
EDGE = FIXTURES / "edge_cases"


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    connection = storage.connect(tmp_path / "audit.db")
    yield connection
    connection.close()


def base_event(event_type: str = "execution.started", **fields: Any) -> dict[str, Any]:
    """Evento mínimo válido por tipo; `fields` sobrescribe o agrega campos."""
    common: dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": f"evt-{event_type}",
        "event_type": event_type,
        "timestamp": "2026-10-01T08:00:00Z",
        "execution_id": "exe-1",
    }
    by_type: dict[str, dict[str, Any]] = {
        "execution.started": {"agent_id": "agent-x"},
        "execution.finished": {"status": "succeeded"},
        "attempt.started": {"attempt_id": "att-1", "attempt_number": 1},
        "attempt.finished": {"attempt_id": "att-1", "status": "succeeded"},
        "step.started": {
            "attempt_id": "att-1",
            "step_id": "stp-1",
            "step_kind": "tool_call",
            "tool_name": "kb.search",
        },
        "step.finished": {
            "attempt_id": "att-1",
            "step_id": "stp-1",
            "step_kind": "llm_call",
            "status": "succeeded",
        },
    }
    return {**common, **by_type[event_type], **fields}
