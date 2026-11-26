"""Dashboard (Etapa 3): capa de datos sin Streamlit + renderizado con AppTest si está instalado."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from auditor import storage
from auditor.costs import DEFAULT_PRICE_TABLE, load_price_table
from auditor.dashboard import data as D
from auditor.fixtures import SENSITIVE_LITERALS
from auditor.ingest import ingest_file
from auditor.report import build_report
from conftest import EDGE, MAIN, ROOT

PRICES = ROOT / DEFAULT_PRICE_TABLE
APP = ROOT / "src" / "auditor" / "dashboard" / "app.py"
SECTIONS = ("Estado operativo", "Incidentes y hallazgos", "Tokens y costos", "Execution Explorer")


def _db(tmp_path: Path, *files: Path) -> Path:
    path = tmp_path / "audit.db"
    conn = storage.connect(path)
    for f in files:
        ingest_file(conn, f)
    conn.close()
    return path


def _snapshot(directory: Path) -> dict[str, str]:
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(directory.iterdir())
        if p.is_file()
    }


@pytest.fixture
def main_db(tmp_path: Path) -> Path:
    return _db(tmp_path, MAIN)


@pytest.fixture
def data(main_db: Path) -> D.DashboardData:
    return D.load(main_db, PRICES)


# --- capa de datos ------------------------------------------------------------------------


def test_dashboard_report_is_exactly_the_engine_report(main_db: Path, data) -> None:
    conn = storage.connect(main_db)
    try:
        assert data.report == build_report(conn, load_price_table(PRICES))
    finally:
        conn.close()


def test_readonly_connection_refuses_writes_and_missing_files(main_db: Path, tmp_path) -> None:
    before = _snapshot(main_db.parent)
    conn = storage.connect_readonly(main_db)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("DELETE FROM events")
    conn.close()
    D.load(main_db, PRICES)
    assert _snapshot(main_db.parent) == before  # ni la base ni archivos nuevos (-journal, -wal)
    with pytest.raises(FileNotFoundError):
        storage.connect_readonly(tmp_path / "no-existe.db")
    assert not (tmp_path / "no-existe.db").exists()


def test_views_show_engine_values_with_denominators(data) -> None:
    report = data.report
    ov = D.status_overview(report)
    assert (ov["total"], ov["closed"], ov["open"]) == (42, 41, 1)
    assert D.rate_label(ov["success_rate"]) == "82.9% (34/41)"
    assert [r["n"] for r in ov["latency"]] == [41, 37, 4]
    assert ov["latency"][2]["p50_ms"] is None  # muestra chica: no se publica

    co = D.cost_overview(report)
    assert co["simulated"] and co["known_cost"] == report["cost"]["known_cost"] == "0.3912614"
    assert D.rate_label(co["coverage"]) == "87.5% (42/48)"
    # Una fila por llamada no calculable aunque tenga varios motivos.
    ids = [c["step_id"] for c in co["not_costed_list"]]
    assert len(ids) == len(set(ids)) == co["not_costed_calls"] == 6
    assert sum(r["llamadas"] for r in co["reasons"]) == 9

    assert sum(g["incidentes"] for g in D.incidents_by_type(report)) == 11
    assert sum(g["incidentes"] for g in D.incidents_by_component(report)) == 11
    assert any("sin cierre" in w for w in D.warnings(report))


def test_presentation_helpers_keep_engine_values(data) -> None:
    items = D.warning_items(data.report)
    assert len(items) == len(D.warnings(data.report)) == 8
    assert sum(n for _, n in D.warning_summary(items)) == 8
    texts = "\n".join(D.warnings(data.report))
    assert "1 ejecución sin cierre observado: queda fuera" in texts
    assert "5 llamadas LLM sin uso reportado y 1 llamada con uso parcial" in texts
    assert D.cost_label("0.3912614", "USD") == "USD 0,3913"
    assert D.cost_label(None, "USD") == D.MISSING
    by_sev = D.findings_by_severity(data.report)
    assert sorted(f["id"] for f in by_sev) == sorted(f["id"] for f in D.findings(data.report))


def test_missing_values_are_shown_as_nd_not_zero(data) -> None:
    co = D.cost_overview(data.report)
    unknown = [m for m in co["by_provider_model"] if m["model"] == "(desconocido)"]
    shown = D.display([{"costo": m["known_cost"]} for m in unknown])
    assert shown and all(r["costo"] == D.MISSING for r in shown)
    assert D.display([{"tokens": 0, "otro": None}]) == [{"tokens": "0", "otro": "n/d"}]

    open_exe = D.execution_detail(data, "exe-0040")
    assert open_exe["execution"]["status"] is None
    assert open_exe["execution"]["latency_ms"] is None
    assert all(e["event_type"].endswith("started") for e in open_exe["events"])  # nada inventado
    assert [s["status"] for s in open_exe["steps"]] == [None]


def test_featured_cases_match_the_engine(data) -> None:
    assert D.featured(data) == D.FEATURED
    by_rule = {f["id"]: f["evidence"]["execution_ids"] for f in D.findings(data.report)}

    exe7 = D.execution_detail(data, "exe-0007")
    assert exe7["execution"]["status"] == "succeeded"
    assert exe7["retry_edges"] == [("exe-0007-a1", "exe-0007-a2")]
    assert [(i["step_id"], i["error_code"]) for i in exe7["incidents"]] == [
        ("exe-0007-a1-s1", "429")
    ]
    assert "exe-0007" in by_rule["retries_recovered:all"]

    exe16 = D.execution_detail(data, "exe-0016")
    assert len(exe16["retry_edges"]) == 2 and len(exe16["incidents"]) == 3
    assert "exe-0016" in by_rule["retries_exhausted:all"]

    exe31 = D.execution_detail(data, "exe-0031")
    assert "exe-0031" in by_rule["high_token_consumption:all"]
    assert [s["input_tokens"] for s in exe31["steps"] if s["step_kind"] == "llm_call"] == [182400]


def test_every_finding_navigates_to_existing_executions_and_back(data) -> None:
    options = set(D.execution_options(data))
    for finding in D.findings(data.report):
        for exe in D.evidence_ids(finding)["execution"]:
            assert exe in options
            assert finding in D.findings_for_execution(data.report, exe)


# --- renderizado (AppTest) ----------------------------------------------------------------


def _app(db: Path, monkeypatch):
    testing = pytest.importorskip("streamlit.testing.v1", reason="extra 'dashboard' no instalado")
    monkeypatch.setenv("AUDIT_DB", str(db))
    return testing.AppTest.from_file(str(APP), default_timeout=60).run()


def _visible_text(at) -> str:
    parts = []
    for kind in (
        "markdown",
        "caption",
        "header",
        "subheader",
        "info",
        "warning",
        "error",
        "button",
        "metric",
        "selectbox",
    ):
        for el in getattr(at, kind):
            parts.append(str(getattr(el, "label", "") or ""))
            parts.append(str(getattr(el, "value", "") or ""))
    parts += [df.value.to_string() for df in at.dataframe]
    return "\n".join(parts)


def _visit_all(at) -> str:
    text = []
    for section in SECTIONS:
        at.sidebar.radio[0].set_value(section).run()
        assert not at.exception, [e.value for e in at.exception]
        text.append(_visible_text(at))
    return "\n".join(text)


def test_app_renders_engine_values_and_writes_nothing(main_db: Path, monkeypatch) -> None:
    before = _snapshot(main_db.parent)
    at = _app(main_db, monkeypatch)
    assert not at.exception
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Ejecuciones"] == "42"
    assert metrics["Tasa de éxito"] == "82.9%"
    assert "34/41" in _visible_text(at)

    text = _visit_all(at)
    assert "COSTO SIMULADO" in text and "0.3912614" in text and "42/48" in text
    assert _snapshot(main_db.parent) == before


def test_each_view_renders_the_exact_engine_figures(main_db: Path, monkeypatch) -> None:
    report = D.load(main_db, PRICES).report
    ex, cost = report["reliability"]["executions"], report["cost"]
    at = _app(main_db, monkeypatch)

    def show(section: str) -> tuple[dict[str, str], set[str]]:
        at.sidebar.radio[0].set_value(section).run()
        assert not at.exception
        return {m.label: m.value for m in at.metric}, {h.value for h in at.subheader}

    metrics, _ = show("Estado operativo")
    assert metrics["Ejecuciones"] == str(ex["total"]) == "42"
    assert metrics["Retries recuperados"] == str(ex["recovered_by_retry"])
    assert metrics["Retries agotados"] == str(ex["failed_after_retries"])

    _, subheaders = show("Incidentes y hallazgos")
    assert report["reliability"]["errors"]["incidents"] == 11
    assert len(report["findings"]["items"]) == 10
    assert {"Incidentes deduplicados: 11", "Hallazgos (10)"} <= subheaders
    # Un expander por hallazgo, alta → media → baja, sólo el primero abierto.
    findings = [e for e in at.expander if " — " in e.label]
    assert len(findings) == 10
    order = [D.SEVERITY_ORDER.index(f["severity"]) for f in D.findings_by_severity(report)]
    assert order == sorted(order) and findings[0].label.startswith("🔴 ALTA")
    at.multiselect(key="severity_filter").set_value(["baja"]).run()
    assert len([e for e in at.expander if " — " in e.label]) == 3
    at.multiselect(key="severity_filter").set_value(list(D.SEVERITY_ORDER)).run()

    metrics, subheaders = show("Tokens y costos")
    known = report["tokens"]["known"]
    assert metrics["Tokens de entrada conocidos"] == D.fmt(known["input_tokens"])
    assert metrics["Tokens de salida conocidos"] == D.fmt(known["output_tokens"])
    # Tarjeta redondeada sólo para lectura; el valor exacto del motor sigue visible.
    assert cost["known_cost"] == "0.3912614"
    assert metrics["Costo SIMULADO calculable"] == "USD 0,3913"
    assert any("0.3912614 USD" in c.value for c in at.caption)
    assert metrics["Cobertura del cálculo"] == "87.5%"
    assert "Llamadas sin costo calculable: 6" in subheaders

    at.sidebar.radio[0].set_value("Execution Explorer").run()
    at.selectbox(key="execution_id").set_value("exe-0016").run()
    detail = D.execution_detail(D.load(main_db, PRICES), "exe-0016")
    metrics = {m.label: m.value for m in at.metric}
    subheaders = {h.value for h in at.subheader}
    assert metrics["Status"] == detail["execution"]["status"]
    assert metrics["Attempts"] == str(len(detail["attempts"])) == "3"
    assert f"Incidentes ({len(detail['incidents'])})" in subheaders
    assert f"Hallazgos asociados ({len(detail['findings'])})" in subheaders


def test_finding_button_opens_execution_in_explorer(main_db: Path, monkeypatch) -> None:
    at = _app(main_db, monkeypatch)
    at.sidebar.radio[0].set_value("Incidentes y hallazgos").run()
    at.button(key="open:retries_exhausted:all:exe-0016").click().run()
    assert at.session_state["section"] == "Execution Explorer"
    assert at.selectbox(key="execution_id").value == "exe-0016"
    assert any("retries_exhausted:all" in m.value for m in at.markdown)

    # También desde un hallazgo que empieza contraído (severidad baja).
    at.sidebar.radio[0].set_value("Incidentes y hallazgos").run()
    at.button(key="open:retries_recovered:all:exe-0007").click().run()
    assert at.session_state["section"] == "Execution Explorer"
    assert at.selectbox(key="execution_id").value == "exe-0007"


def test_app_without_database_explains_preparation(tmp_path: Path, monkeypatch) -> None:
    at = _app(tmp_path / "falta.db", monkeypatch)
    assert at.error and "auditor ingest" in at.error[0].value
    assert not (tmp_path / "falta.db").exists()


def test_app_never_shows_sensitive_values(tmp_path: Path, monkeypatch) -> None:
    db = _db(tmp_path, MAIN, *sorted(EDGE.glob("*.jsonl")))
    at = _app(db, monkeypatch)
    text = _visit_all(at)
    at.selectbox(key="execution_id").set_value("exe-7001").run()
    text += _visible_text(at)
    assert "REDACTED" in text  # el mensaje sanitizado sí se muestra
    leaked = [s for s in SENSITIVE_LITERALS if s in text]
    assert leaked == []
