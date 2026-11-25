from __future__ import annotations

import sqlite3
from pathlib import Path

from typer.testing import CliRunner

from auditor.cli import app
from conftest import EDGE, MAIN

runner = CliRunner()


def test_ingest_twice_then_summary(tmp_path: Path) -> None:
    db = tmp_path / "audit.db"
    first = runner.invoke(app, ["ingest", str(MAIN), "--db", str(db)])
    assert first.exit_code == 0, first.output
    assert "Ingest run #1" in first.output

    second = runner.invoke(app, ["ingest", str(MAIN), "--db", str(db)])
    assert second.exit_code == 0
    assert "eventos aceptados:   0" in second.output

    summary = runner.invoke(app, ["summary", "--db", str(db)])
    assert summary.exit_code == 0
    assert "Ejecuciones: 42" in summary.output
    assert "Ingest runs: 2" in summary.output


def test_ingest_with_problems_exits_1_and_lists_lines(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["ingest", str(EDGE / "invalid.jsonl"), "--db", str(tmp_path / "a.db")]
    )
    assert result.exit_code == 1
    assert "línea 2: JSON inválido" in result.output


def test_strict_ingest_persists_nothing(tmp_path: Path) -> None:
    db = tmp_path / "a.db"
    result = runner.invoke(
        app, ["ingest", str(EDGE / "invalid.jsonl"), "--db", str(db), "--strict"]
    )
    assert result.exit_code == 1
    assert "no se persistió" in result.output
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


def test_validate_has_no_side_effects(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    ok = runner.invoke(app, ["validate", str(MAIN)])
    assert ok.exit_code == 0
    assert "Resultado: OK" in ok.output
    bad = runner.invoke(app, ["validate", str(EDGE / "conflicts.jsonl")])
    assert bad.exit_code == 1
    assert not list(tmp_path.iterdir())


def test_summary_without_db_fails(tmp_path: Path) -> None:
    result = runner.invoke(app, ["summary", "--db", str(tmp_path / "missing.db")])
    assert result.exit_code == 2


def test_missing_input_file_is_usage_error(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["ingest", str(tmp_path / "nope.jsonl"), "--db", str(tmp_path / "a.db")]
    )
    assert result.exit_code == 2
