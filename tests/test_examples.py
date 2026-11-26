"""El reporte de ejemplo versionado debe ser exactamente lo que produce el motor hoy."""

from __future__ import annotations

import hashlib
import sqlite3

from auditor.costs import DEFAULT_PRICE_TABLE, load_price_table
from auditor.fixtures import SENSITIVE_LITERALS
from auditor.ingest import ingest_file
from auditor.report import build_report, render_markdown, to_json
from conftest import MAIN, ROOT

EXAMPLES = ROOT / "examples" / "synthetic-audit"


def test_versioned_example_matches_the_engine_byte_for_byte(conn: sqlite3.Connection) -> None:
    ingest_file(conn, MAIN)
    report = build_report(conn, load_price_table(ROOT / DEFAULT_PRICE_TABLE))
    payload = to_json(report)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]

    json_file = EXAMPLES / f"audit-{digest}.json"
    md_file = EXAMPLES / f"audit-{digest}.md"
    assert sorted(p.name for p in EXAMPLES.glob("audit-*")) == [json_file.name, md_file.name]
    assert json_file.read_bytes() == payload.encode("utf-8")
    assert md_file.read_bytes() == render_markdown(report).encode("utf-8")

    text = payload + render_markdown(report)
    assert [s for s in SENSITIVE_LITERALS if s in text] == []
