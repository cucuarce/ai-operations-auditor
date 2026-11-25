"""Motor de auditoría (Etapa 2): métricas, costos, hallazgos y reportes."""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from auditor import storage
from auditor.cli import app
from auditor.costs import DEFAULT_PRICE_TABLE, PriceTable, cost_llm_call, load_price_table
from auditor.findings import Thresholds, evaluate
from auditor.ingest import ingest_bytes, ingest_file
from auditor.metrics import (
    collect_incidents,
    latency,
    latency_stats,
    load_dataset,
    percentile,
    reliability,
)
from auditor.report import build_report, render_markdown, to_json
from conftest import MAIN, ROOT, base_event

T0 = datetime(2026, 10, 1, 8, 0, 0, tzinfo=UTC)
TABLE = load_price_table(ROOT / DEFAULT_PRICE_TABLE)


def ev(event_type: str, second: float, **fields: Any) -> dict[str, Any]:
    entity = fields.get("step_id") or fields.get("attempt_id") or fields["execution_id"]
    event = base_event(event_type, **fields)
    event["timestamp"] = (T0 + timedelta(seconds=second)).isoformat()
    event["event_id"] = f"evt-{entity}-{event_type}"
    return event


def ingest(conn: sqlite3.Connection, events: list[dict[str, Any]]) -> None:
    data = "".join(json.dumps(e) + "\n" for e in events).encode()
    report = ingest_bytes(conn, data, "test.jsonl")
    assert report.ok, (report.input_errors, report.conflicts)


def failed_llm_attempt(exe: str, n: int, start: float) -> list[dict[str, Any]]:
    att, step = f"{exe}-a{n}", f"{exe}-a{n}-s1"
    err = {"type": "rate_limit", "code": "429"}
    retry = {"retry_of_attempt_id": f"{exe}-a{n - 1}"} if n > 1 else {}
    return [
        ev("attempt.started", start, execution_id=exe, attempt_id=att, attempt_number=n, **retry),
        ev(
            "step.started",
            start,
            execution_id=exe,
            attempt_id=att,
            step_id=step,
            step_kind="llm_call",
            tool_name=None,
            provider="provider-a",
            model="model-a-small",
        ),
        ev(
            "step.finished",
            start + 1,
            execution_id=exe,
            attempt_id=att,
            step_id=step,
            step_kind="llm_call",
            status="failed",
            error=err,
        ),
        ev(
            "attempt.finished",
            start + 1,
            execution_id=exe,
            attempt_id=att,
            status="failed",
            error=err,
        ),
    ]


@pytest.fixture
def main_conn(conn: sqlite3.Connection) -> sqlite3.Connection:
    ingest_file(conn, MAIN)
    return conn


# --- confiabilidad ------------------------------------------------------------------------


def test_fixture_reliability_uses_explicit_denominators(main_conn) -> None:
    rel = reliability(load_dataset(main_conn))
    ex = rel["executions"]
    assert ex["total"] == 42
    assert ex["by_status"] == {
        "succeeded": 34,
        "failed": 4,
        "timed_out": 2,
        "cancelled": 1,
        "sin_cierre": 1,
    }
    # La ejecución sin cierre (exe-0040) no entra en el denominador de la tasa.
    assert ex["success_rate"] | {"denominator_definition": None} == {
        "numerator": 34,
        "denominator": 41,
        "value": 0.8293,
        "denominator_definition": None,
    }
    assert (ex["with_retries"], ex["recovered_by_retry"], ex["failed_after_retries"]) == (4, 2, 2)
    at = rel["attempts"]
    assert at["per_execution"]["distribution"] == {"1": 38, "2": 3, "3": 1}
    assert (at["failed"], at["failed_recovered"], at["failed_not_recovered"]) == (11, 2, 9)
    # 25 reportes de error en eventos, pero 11 incidentes: cada fallo cuenta una vez.
    assert (rel["errors"]["raw_error_reports"], rel["errors"]["incidents"]) == (25, 11)


def test_open_execution_is_counted_apart_from_rates_and_latency(conn) -> None:
    ingest(
        conn,
        [
            ev("execution.started", 0, execution_id="exe-ok"),
            ev("execution.finished", 4, execution_id="exe-ok", status="succeeded"),
            ev("execution.started", 0, execution_id="exe-open"),
        ],
    )
    ds = load_dataset(conn)
    ex = reliability(ds)["executions"]
    assert ex["by_status"]["sin_cierre"] == 1
    assert (ex["success_rate"]["numerator"], ex["success_rate"]["denominator"]) == (1, 1)
    lat = latency(ds)["executions"]
    assert lat["all"]["n"] == 1 and lat["excluded"]["without_end"] == 1


def test_retried_failure_is_one_incident_per_attempt_not_per_level(conn) -> None:
    exe = "exe-r"
    events = [ev("execution.started", 0, execution_id=exe)]
    for n in (1, 2, 3):
        events += failed_llm_attempt(exe, n, start=n * 10)
    events.append(
        ev(
            "execution.finished",
            40,
            execution_id=exe,
            status="failed",
            error={"type": "rate_limit", "code": "429"},
        )
    )
    # Ejecución fallida sin attempts observados: su fallo cuenta en el nivel execution.
    events += [
        ev("execution.started", 0, execution_id="exe-x"),
        ev(
            "execution.finished",
            1,
            execution_id="exe-x",
            status="failed",
            error={"type": "tool_error"},
        ),
    ]
    ingest(conn, events)
    ds = load_dataset(conn)
    errors = reliability(ds)["errors"]
    # 3 steps + 3 attempts + 1 execution reportan 429, más el error de exe-x.
    assert errors["raw_error_reports"] == 8
    assert errors["incidents"] == 4
    assert [
        (g["error_type"], g["incidents"], g["executions"], g["by_level"])
        for g in errors["by_type_and_code"]
    ] == [
        ("rate_limit", 3, 1, {"step": 3}),
        ("tool_error", 1, 1, {"execution": 1}),
    ]
    assert reliability(ds)["executions"]["with_retries"] == 1

    result = evaluate(ds, {"per_execution": [], "per_call": []}, Thresholds())
    ids = {f["id"]: f for f in result["items"]}
    # 3 de 4 incidentes son rate_limit, pero todos de UNA ejecución: no es concentración.
    assert "error_type_concentration:rate_limit" not in ids
    exhausted = ids["retries_exhausted:all"]
    assert exhausted["evidence"]["execution_ids"] == ["exe-r"]
    assert exhausted["evidence"]["attempt_ids"] == ["exe-r-a1", "exe-r-a2", "exe-r-a3"]
    # Con 2 ejecuciones no hay línea base para "lenta": la regla se declara no evaluada.
    assert result["not_evaluated"] and "slow_executions" in result["not_evaluated"][0]


def test_independent_failures_are_never_merged(conn) -> None:
    """Regresión: dos fallos distintos no se fusionan por compartir attempt, tipo o código, y el
    fallo final de una ejecución no se descarta por un attempt fallido que un retry superó."""
    err = {"type": "tool_error", "code": "HTTP_500"}
    two_steps = [
        ev("execution.started", 0, execution_id="e1"),
        ev("attempt.started", 0, execution_id="e1", attempt_id="e1-a1", attempt_number=1),
    ]
    for step in ("e1-a1-s1", "e1-a1-s2"):
        common = {"execution_id": "e1", "attempt_id": "e1-a1", "step_id": step}
        two_steps += [
            ev("step.started", 1, step_kind="tool_call", **common),
            ev("step.finished", 2, step_kind="tool_call", status="failed", error=err, **common),
        ]
    two_steps += [
        ev(
            "attempt.finished", 3, execution_id="e1", attempt_id="e1-a1", status="failed", error=err
        ),
        ev("execution.finished", 4, execution_id="e1", status="failed", error=err),
    ]
    superseded = [
        ev("execution.started", 0, execution_id="e2"),
        *failed_llm_attempt("e2", 1, start=1),
        ev(
            "attempt.started",
            5,
            execution_id="e2",
            attempt_id="e2-a2",
            attempt_number=2,
            retry_of_attempt_id="e2-a1",
        ),
        ev("attempt.finished", 6, execution_id="e2", attempt_id="e2-a2", status="succeeded"),
        ev(
            "execution.finished",
            9,
            execution_id="e2",
            status="failed",
            error={"type": "unknown", "code": "POSTPROCESS"},
        ),
    ]
    ingest(conn, two_steps + superseded)
    incidents = collect_incidents(load_dataset(conn))
    assert [
        (i["level"], i["step_id"] or i["execution_id"], i["error_type"]) for i in incidents
    ] == [
        ("step", "e1-a1-s1", "tool_error"),
        ("step", "e1-a1-s2", "tool_error"),
        ("step", "e2-a1-s1", "rate_limit"),
        ("execution", "e2", "unknown"),
    ]


# --- latencia -----------------------------------------------------------------------------


def test_percentile_is_nearest_rank_and_needs_minimum_sample() -> None:
    assert percentile([40, 10, 30, 20], 0.50) == 20  # rango ceil(0.5*4)=2
    assert percentile(list(range(1, 21)), 0.95) == 19  # rango ceil(0.95*20)=19
    assert percentile([5], 0.95) == 5
    small = latency_stats([100, 200, 300, 400])
    assert small["p50_ms"] is None and "n=4 < 5" in small["p50_nota"]
    assert (small["min_ms"], small["max_ms"]) == (100, 400)
    full = latency_stats(list(range(1, 21)))
    assert (full["p50_ms"], full["p95_ms"]) == (10, 19)


def test_execution_latency_is_end_minus_start_not_sum_of_steps(conn) -> None:
    exe = "exe-b"
    ingest(
        conn,
        [
            ev("execution.started", 0, execution_id=exe),
            *failed_llm_attempt(exe, 1, start=1),  # 1 s de step
            *failed_llm_attempt(exe, 2, start=8),  # backoff de ~6 s, 1 s de step
            ev("execution.finished", 10, execution_id=exe, status="failed"),
        ],
    )
    lat = latency(load_dataset(conn))
    assert lat["per_execution"] == [
        {"execution_id": exe, "status": "failed", "attempts": 2, "latency_ms": 10_000}
    ]
    assert lat["executions"]["with_retries"]["n"] == 1


# --- tokens y costos ----------------------------------------------------------------------


def _call(**overrides: Any) -> dict[str, Any]:
    step = {
        "step_id": "s",
        "attempt_id": "a",
        "execution_id": "e",
        "provider": "p",
        "model": "m",
        "start_time": "2026-10-01T08:00:00.000000Z",
        "end_time": "2026-10-01T08:00:01.000000Z",
        "input_tokens": 1000,
        "output_tokens": 500,
    }
    return {**step, **overrides}


def _table(*entries: dict[str, Any]) -> PriceTable:
    return PriceTable.model_validate(
        {
            "table_version": "t",
            "currency": "USD",
            "fictitious": True,
            "notice": "test",
            "prices": list(entries),
        }
    )


def _price(frm: str, to: str | None, inp: str, out: str) -> dict[str, Any]:
    return {
        "provider": "p",
        "model": "m",
        "effective_from": frm,
        "effective_to": to,
        "input_per_million": inp,
        "output_per_million": out,
        "source": "test",
    }


def test_price_version_is_chosen_by_call_time() -> None:
    table = _table(
        _price("2026-09-01T00:00:00Z", "2026-10-01T12:00:00Z", "1.00", "2.00"),
        _price("2026-10-01T12:00:00Z", None, "2.00", "4.00"),
    )
    before = cost_llm_call(_call(), table)
    after = cost_llm_call(_call(start_time="2026-10-01T12:00:00.000000Z"), table)
    assert (before["cost"], before["price_entry"]) == (Decimal("0.002"), "p/m@2026-09-01")
    assert (after["cost"], after["price_entry"]) == (Decimal("0.004"), "p/m@2026-10-01")

    too_early = cost_llm_call(_call(start_time="2026-08-01T00:00:00.000000Z"), table)
    assert (too_early["cost"], too_early["not_costed_reasons"]) == (None, ["no_price_at_date"])
    unknown = cost_llm_call(_call(model="other"), table)
    assert unknown["not_costed_reasons"] == ["no_price_for_model"]


def test_price_table_rejects_ambiguous_or_imprecise_prices() -> None:
    with pytest.raises(ValidationError, match="superpuestas"):
        _table(
            _price("2026-09-01T00:00:00Z", None, "1", "1"),
            _price("2026-10-01T00:00:00Z", None, "2", "2"),
        )
    with pytest.raises(ValidationError, match="string decimal"):
        _table({**_price("2026-09-01T00:00:00Z", None, "1", "1"), "input_per_million": 0.1})


def test_incomplete_usage_is_not_costed_and_never_counted_as_zero() -> None:
    table = _table(_price("2026-09-01T00:00:00Z", None, "1.00", "2.00"))
    assert cost_llm_call(_call(output_tokens=None), table)["not_costed_reasons"] == [
        "partial_usage"
    ]
    assert cost_llm_call(_call(input_tokens=None, output_tokens=None), table)[
        "not_costed_reasons"
    ] == ["missing_usage"]
    assert cost_llm_call(_call(model=None), table)["not_costed_reasons"] == ["missing_model"]
    open_call = cost_llm_call(_call(end_time=None, input_tokens=None, output_tokens=None), table)
    assert open_call["not_costed_reasons"] == ["step_not_closed"]
    # Un 0 reportado sí es un dato: cuesta 0, no es "no calculable".
    assert cost_llm_call(_call(input_tokens=0, output_tokens=0), table)["cost"] == 0


def test_fixture_cost_separates_known_cost_from_coverage(main_conn) -> None:
    report = build_report(main_conn, TABLE)
    cost, tokens = report["cost"], report["tokens"]
    assert tokens["llm_calls"] | {} == {
        "total": 48,
        "closed": 48,
        "with_full_usage": 42,
        "with_partial_usage": 1,
        "without_usage": 5,
        "without_end": 0,
    }
    calls = cost["coverage"]["calls"]
    assert (calls["numerator"], calls["denominator"], calls["value"]) == (42, 48, 0.875)
    # Con tarifas ficticias el importe se presenta como simulado, no como gasto real.
    assert cost["basis"] == "simulado" and "no es gasto real" in cost["interpretation"]
    # Los motivos se solapan (suman 9), pero las llamadas no calculables son 6 únicas.
    cov = cost["coverage"]
    assert cov["not_costed"] == 6 == sum(1 for c in cost["per_call"] if c["cost"] is None)
    assert sum(cov["not_costed_by_reason"].values()) == 9
    by_step = {c["step_id"]: c for c in cost["per_call"]}
    assert by_step["exe-0038-a1-s2"]["not_costed_reasons"] == ["missing_model", "partial_usage"]
    assert by_step["exe-0016-a1-s1"]["not_costed_reasons"] == ["missing_usage"]  # 429
    # El total conocido es exactamente la suma de las llamadas calculables.
    assert Decimal(cost["known_cost"]) == sum(
        Decimal(c["cost"]) for c in cost["per_call"] if c["cost"] is not None
    )
    # Un grupo sin ninguna llamada calculable no muestra costo 0.
    unknown = [m for m in cost["by_provider_model"] if m["model"] == "(desconocido)"]
    assert unknown and all(m["known_cost"] is None for m in unknown)
    # Los tokens de attempts fallidos se cuentan (exe-0013: respuesta inválida con usage).
    failed = tokens["by_attempt_outcome"]["failed"]
    expected = main_conn.execute(
        "SELECT SUM(s.input_tokens) FROM v_steps s JOIN v_attempts a USING (attempt_id) "
        "WHERE a.status IN ('failed', 'timed_out')"
    ).fetchone()[0]
    assert failed["input_tokens_known"] == expected > 0


# --- hallazgos ----------------------------------------------------------------------------


def test_fixture_findings_cite_rule_metric_and_real_evidence(main_conn) -> None:
    report = build_report(main_conn, TABLE)
    items = report["findings"]["items"]
    known = {
        level: {r[0] for r in main_conn.execute(f"SELECT {level}_id FROM v_{level}s")}
        for level in ("execution", "attempt", "step")
    }
    for f in items:
        assert f["severity"] in report["findings"]["severity_criteria"]
        assert f["severity_reason"] and f["recommendation"]
        assert f["metric"]["denominator"] > 0 and f["metric"]["denominator_definition"]
        assert f["evidence"]["execution_ids"], f["id"]
        for level in known:
            assert set(f["evidence"].get(f"{level}_ids", [])) <= known[level], f["id"]

    by_id = {f["id"]: f["evidence"]["execution_ids"] for f in items}
    assert by_id == {
        "retries_exhausted:all": ["exe-0016", "exe-0022"],
        "error_type_concentration:rate_limit": ["exe-0007", "exe-0016"],
        "error_type_concentration:timeout": ["exe-0004", "exe-0022"],
        "high_token_consumption:all": ["exe-0031", "exe-0034"],
        "incomplete_records:executions_without_end": ["exe-0040"],
        "slow_executions:all": ["exe-0004", "exe-0022", "exe-0025", "exe-0028", "exe-0034"],
        "tool_failure_rate:crm.lookup_contact": ["exe-0019", "exe-0042"],
        "incomplete_records:failures_without_error_info": ["exe-0042"],
        "incomplete_records:llm_calls_without_cost_data": [
            "exe-0007",
            "exe-0016",
            "exe-0037",
            "exe-0038",
        ],
        "retries_recovered:all": ["exe-0007", "exe-0019"],
    }
    assert [f["severity"] for f in items] == sorted(
        (f["severity"] for f in items), key=["alta", "media", "baja"].index
    )


# --- reportes -----------------------------------------------------------------------------


def test_report_is_identical_regardless_of_ingest_order_and_reimports(tmp_path: Path) -> None:
    a = storage.connect(tmp_path / "a.db")
    ingest_file(a, MAIN)

    b = storage.connect(tmp_path / "b.db")
    lines = MAIN.read_bytes().splitlines(keepends=True)
    random.Random(7).shuffle(lines)
    half = len(lines) // 2
    ingest_bytes(b, b"".join(lines[half:]), "parte-2.jsonl")
    ingest_bytes(b, b"".join(lines[:half]), "parte-1.jsonl")
    ingest_file(b, MAIN)  # re-importación: todo duplicado

    report_a, report_b = build_report(a, TABLE), build_report(b, TABLE)
    assert to_json(report_a) == to_json(report_b)
    assert render_markdown(report_a) == render_markdown(report_b)
    a.close()
    b.close()


runner = CliRunner()


def test_audit_cli_writes_once_and_never_overwrites(tmp_path: Path) -> None:
    db, out = tmp_path / "audit.db", tmp_path / "reports"
    assert runner.invoke(app, ["audit", "--db", str(db)]).exit_code == 2  # base inexistente
    runner.invoke(app, ["ingest", str(MAIN), "--db", str(db)])
    args = [
        "audit",
        "--db",
        str(db),
        "--out-dir",
        str(out),
        "--prices",
        str(ROOT / DEFAULT_PRICE_TABLE),
    ]

    first = runner.invoke(app, args)
    assert first.exit_code == 0, first.output
    assert "Tasa de éxito: 82.9% (34/41)" in first.output
    files = sorted(out.iterdir())
    assert [p.suffix for p in files] == [".json", ".md"]
    assert json.loads(files[0].read_text(encoding="utf-8"))["input"]["executions"] == 42

    second = runner.invoke(app, [*args, "--quiet"])
    assert second.exit_code == 0 and "sin cambios" in second.output
    assert sorted(out.iterdir()) == files

    files[1].write_text("editado a mano", encoding="utf-8")
    third = runner.invoke(app, [*args, "--quiet"])
    assert third.exit_code == 2
    assert files[1].read_text(encoding="utf-8") == "editado a mano"
