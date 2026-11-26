"""Dashboard Streamlit del AI Operations Auditor (local, sólo lectura).

Ejecución (desde la raíz del proyecto, ver README):
    uv run python -m auditor ingest data/fixtures/executions.jsonl --db audit.db
    uv run --extra dashboard streamlit run --server.address 127.0.0.1
        --browser.gatherUsageStats false src/auditor/dashboard/app.py -- --db audit.db
(una sola línea; los flags de Streamlit van antes del script y `--db` después de `--`).

Todo lo que se muestra sale del motor de auditoría (`auditor.report.build_report`) sobre una
conexión SQLite de sólo lectura. El dashboard no escribe archivos ni la base.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

from auditor import storage
from auditor.costs import DEFAULT_PRICE_TABLE
from auditor.dashboard import data as D

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SECTIONS = ("Estado operativo", "Incidentes y hallazgos", "Tokens y costos", "Execution Explorer")
EXPLORER = SECTIONS[3]
SEVERITY_LABEL = {"alta": "🔴 ALTA", "media": "🟠 MEDIA", "baja": "🔵 BAJA"}


def _paths() -> tuple[Path, Path]:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--db", default=os.environ.get("AUDIT_DB", "audit.db"))
    parser.add_argument("--prices", default=str(PROJECT_ROOT / DEFAULT_PRICE_TABLE))
    args, _ = parser.parse_known_args(sys.argv[1:])
    return Path(args.db), Path(args.prices)


@st.cache_data(show_spinner="Calculando con el motor de auditoría…")
def _load(db: str, prices: str, db_mtime: float, prices_mtime: float) -> D.DashboardData:
    # Las fechas de modificación sólo invalidan la caché si la base o la tabla cambian.
    return D.load(db, prices)


def _frame(rows: list[dict]) -> pd.DataFrame:
    """Columnas completamente enteras quedan numéricas (ordenan como números); el resto pasa a
    texto con `D.fmt`, para que un faltante se vea como "n/d" y nunca como 0."""
    frame = pd.DataFrame(rows)
    for col in frame.columns:
        values = [r[col] for r in rows]
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in values):
            frame[col] = [D.fmt(v) for v in values]
    return frame


def _table(rows: list[dict], wide: tuple[str, ...] = (), pin: tuple[str, ...] = ()) -> None:
    """Tabla a todo el ancho. `wide`: columnas de texto largo; `pin`: columnas fijas al
    desplazarse horizontalmente. Ninguna columna se elimina."""
    config = {c: st.column_config.Column(width="large") for c in wide}
    config |= {c: st.column_config.Column(pinned=True) for c in pin}
    st.dataframe(_frame(rows), hide_index=True, width="stretch", column_config=config)


def _open_execution(execution_id: str) -> None:
    st.session_state["section"] = EXPLORER
    st.session_state["execution_id"] = execution_id


# --- 1. estado operativo ------------------------------------------------------------------


def view_status(data: D.DashboardData) -> None:
    ov = D.status_overview(data.report)
    rate = ov["success_rate"]
    st.header("Estado operativo")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Ejecuciones", D.fmt(ov["total"]), border=True)
    c1.caption(f"{ov['closed']} con cierre · {ov['open']} sin cierre")
    c2.metric("Tasa de éxito", D.rate_label(rate).split(" ")[0], border=True)
    c2.caption(f"{rate['numerator']}/{rate['denominator']}: {rate['denominator_definition']}")
    c3.metric("Retries recuperados", D.fmt(ov["recovered_by_retry"]), border=True)
    with_retries = D.plural(ov["with_retries"], "ejecución", "ejecuciones")
    c3.caption(f"de {with_retries} con reintentos")
    c4.metric("Retries agotados", D.fmt(ov["failed_after_retries"]), border=True)
    c4.caption(f"de {with_retries} con reintentos")

    left, right = st.columns([1, 1])
    with left:
        st.subheader("Ejecuciones por status")
        st.caption("`sin_cierre` no es un fallo: la ejecución no tiene cierre observado.")
        _table([{"status": k, "ejecuciones": v} for k, v in ov["by_status"].items()])
    with right:
        st.subheader("Distribución")
        chart = pd.DataFrame(
            {"ejecuciones": list(ov["by_status"].values())}, index=list(ov["by_status"].keys())
        )
        st.bar_chart(chart, horizontal=True, height=230)

    st.subheader("Latencia de ejecuciones")
    _table(ov["latency"])
    exc = ov["latency_excluded"]
    st.caption(
        f"Excluidas por falta de timestamps: {exc['without_end']} sin cierre, "
        f"{exc['without_start']} sin inicio. {ov['latency_method']}"
    )

    st.subheader("Calidad de datos")
    items = D.warning_items(data.report)
    if not items:
        st.success("Sin advertencias de calidad de datos.")
        return
    st.info(
        f"**{D.plural(len(items), 'advertencia', 'advertencias')}** · "
        + " · ".join(f"{cat}: {n}" for cat, n in D.warning_summary(items))
        + "  \nLos registros incompletos son datos faltantes, no fallos confirmados."
    )
    with st.expander(f"Ver las {len(items)} advertencias completas"):
        for w in items:
            st.warning(f"**{w['categoria']}** — {w['texto']}")


# --- 2. incidentes y hallazgos ------------------------------------------------------------


def view_findings(data: D.DashboardData) -> None:
    report = data.report
    errors = report["reliability"]["errors"]
    st.header("Incidentes y hallazgos")
    st.caption(
        "Los hallazgos describen patrones observados y su evidencia; **no demuestran causas**. "
        "Las recomendaciones son textos fijos por regla (sin LLM) y no se ejecuta ninguna acción."
    )

    st.subheader(f"Incidentes deduplicados: {errors['incidents']}")
    st.caption(
        f"{errors['raw_error_reports']} reportes de error en eventos se reducen a "
        f"{errors['incidents']} incidentes. Método: {errors['method']}."
    )
    left, right = st.columns(2)
    with left:
        st.markdown("**Por tipo y código de error**")
        _table(D.incidents_by_type(report))
    with right:
        st.markdown("**Por herramienta o modelo del step de origen**")
        _table(D.incidents_by_component(report))
    st.markdown("**Detalle (un registro por incidente)**")
    _table(
        [
            {
                k: i[k]
                for k in (
                    "level",
                    "execution_id",
                    "attempt_id",
                    "step_id",
                    "status",
                    "error_type",
                    "error_code",
                    "tool_name",
                    "model",
                )
            }
            for i in D.incidents(report)
        ]
    )

    items = D.findings_by_severity(report)
    st.subheader(f"Hallazgos ({len(items)})")
    with st.expander("Criterios de severidad"):
        criteria = report["findings"]["severity_criteria"]
        st.markdown("\n".join(f"- **{k}**: {v}" for k, v in criteria.items()))
    for note in report["findings"]["not_evaluated"]:
        st.warning(f"Regla no evaluada: {note}")
    selected = st.multiselect(
        "Severidad", D.SEVERITY_ORDER, default=D.SEVERITY_ORDER, key="severity_filter"
    )
    visible = [f for f in items if f["severity"] in selected]
    st.caption(f"Mostrando {len(visible)} de {len(items)} hallazgos, de mayor a menor severidad.")
    for n, f in enumerate(visible):
        m = f["metric"]
        value = "n/d" if m["value"] is None else f"{m['value']:.1%}"
        label = (
            f"{SEVERITY_LABEL[f['severity']]} · {f['title']} — "
            f"{m['numerator']}/{m['denominator']} ({value})"
        )
        # Los botones dentro de un expander contraído existen igual: la navegación funciona.
        with st.expander(label, expanded=n == 0):
            st.markdown(f"Regla: `{f['id']}`")
            st.markdown(
                f"**Métrica:** {m['name']} = **{m['numerator']}/{m['denominator']}** ({value})  \n"
                f"**Denominador:** {m['denominator_definition']}"
            )
            if "by_level" in m:
                st.markdown(
                    "**Por nivel:** "
                    + ", ".join(
                        f"{k} {v['numerator']}/{v['denominator']}" for k, v in m["by_level"].items()
                    )
                )
            st.markdown(f"**Severidad:** {f['severity_reason']}")
            st.markdown(f"**Recomendación:** {f['recommendation']}")
            ids = D.evidence_ids(f)
            st.markdown("**Evidencia — abrir ejecución en el explorer:**")
            cols = st.columns(min(len(ids["execution"]), 6) or 1)
            for n, exe in enumerate(ids["execution"]):
                cols[n % len(cols)].button(
                    exe, key=f"open:{f['id']}:{exe}", on_click=_open_execution, args=(exe,)
                )
            for level in ("attempt", "step"):
                if ids[level]:
                    st.caption(f"{level}: " + ", ".join(f"`{i}`" for i in ids[level]))


# --- 3. tokens y costos -------------------------------------------------------------------


def view_costs(data: D.DashboardData) -> None:
    co = D.cost_overview(data.report)
    st.header("Tokens y costos")
    if co["simulated"]:
        st.warning(
            "**COSTO SIMULADO** con tarifas ficticias: no es gasto real, no es una factura y no "
            f"es un total completo. {co['notice']}"
        )
    else:
        st.info(f"Costo estimado con la tabla local; no es un importe facturado. {co['notice']}")

    known, calls, cov = co["tokens_known"], co["llm_calls"], co["coverage"]
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Tokens de entrada conocidos", D.fmt(known["input_tokens"]), border=True)
    c2.metric("Tokens de salida conocidos", D.fmt(known["output_tokens"]), border=True)
    exact = f"{co['known_cost']} {co['currency']}" if co["known_cost"] else D.MISSING
    c3.metric(
        f"Costo {co['basis'].upper()} calculable",
        D.cost_label(co["known_cost"], co["currency"]),
        help=f"Valor exacto: {exact}. Redondeado a 4 decimales sólo para lectura.",
        border=True,
    )
    c4.metric("Cobertura del cálculo", D.rate_label(cov).split(" ")[0], border=True)
    c1.caption(
        f"{D.plural(calls['with_full_usage'], 'llamada', 'llamadas')} con uso completo, "
        f"{calls['with_partial_usage']} con uso parcial y {calls['without_usage']} sin uso: "
        "cota inferior."
    )
    c3.caption(f"Exacto: `{exact}`. {co['interpretation']}")
    c4.caption(f"{cov['numerator']}/{cov['denominator']}: {cov['denominator_definition']}")

    st.subheader(f"Llamadas sin costo calculable: {co['not_costed_calls']}")
    st.caption(
        f"Una fila por llamada. Una llamada puede tener varios motivos: los conteos por motivo "
        f"suman {sum(r['llamadas'] for r in co['reasons'])} sobre {co['not_costed_calls']} "
        "llamadas únicas. Estas llamadas no se suman como 0."
    )
    _table(co["reasons"], wide=("descripción",))
    _table(co["not_costed_list"], wide=("motivos",), pin=("step_id",))

    zero_note = (
        "Los tokens son sumas de lo **reportado**: en un grupo con `con usage` = 0 (sin "
        "telemetría) la suma 0 significa *sin dato*, no consumo real cero."
    )
    st.subheader("Por proveedor y modelo")
    st.caption(
        "`(desconocido)` = no informado en los eventos. `n/d` = sin dato, no cero. " + zero_note
    )
    _table(
        [
            {
                "provider": m["provider"],
                "model": m["model"],
                "llamadas": m["llm_calls"],
                "con usage": m["calls_with_usage"],
                "tokens entrada": m["input_tokens_known"],
                "tokens salida": m["output_tokens_known"],
                "con costo": m["costed_calls"],
                f"costo {co['basis']}": m["known_cost"],
                "costo completo": m["cost_complete"],
            }
            for m in co["by_provider_model"]
        ]
    )
    st.subheader("Por resultado del attempt")
    st.caption("Incluye los tokens de attempts fallidos (también los de retries). " + zero_note)
    _table(
        [
            {
                "resultado": r["resultado del attempt"],
                "llamadas": r["llm_calls"],
                "con usage": r["calls_with_usage"],
                "tokens entrada": r["input_tokens_known"],
                "tokens salida": r["output_tokens_known"],
                "con costo": r["costed_calls"],
                f"costo {co['basis']}": r["known_cost"],
            }
            for r in co["by_attempt_outcome"]
        ]
    )
    st.caption(f"Tabla de precios: `{co['table_version']}`.")


# --- 4. execution explorer ----------------------------------------------------------------


def view_explorer(data: D.DashboardData) -> None:
    st.header("Execution Explorer")
    options = D.execution_options(data)
    featured = D.featured(data)
    if featured:
        st.markdown("**Casos destacados**")
        cols = st.columns(len(featured))
        for col, (exe, label) in zip(cols, featured.items(), strict=True):
            col.button(
                f"{exe} · {label}",
                key=f"featured:{exe}",
                on_click=_open_execution,
                args=(exe,),
                width="stretch",
            )
    if st.session_state.get("execution_id") not in options:
        st.session_state["execution_id"] = next(iter(featured), options[0])
    status = {e["execution_id"]: e["status"] or "sin_cierre" for e in data.dataset.executions}
    execution_id = st.selectbox(
        "execution_id", options, key="execution_id", format_func=lambda x: f"{x} · {status[x]}"
    )
    detail = D.execution_detail(data, execution_id)
    ex = detail["execution"]

    c1, c2, c3 = st.columns(3)
    c1.metric("Status", ex["status"] or "sin cierre", border=True)
    c2.metric(
        "Latencia",
        D.MISSING if ex["latency_ms"] is None else f"{ex['latency_ms']:,} ms",
        border=True,
    )
    c3.metric("Attempts", len(detail["attempts"]), border=True)
    # Identificadores completos fuera de las tarjetas, para que no se corten.
    st.markdown(
        f"**Agente:** `{D.fmt(ex['agent_id'])}` · **Workflow:** `{D.fmt(ex['workflow_id'])}`  \n"
        f"**Inicio:** `{D.fmt(ex['start_time'])}` · **Fin:** `{D.fmt(ex['end_time'])}`"
    )
    if ex["status"] is None:
        st.warning("Sin cierre observado: no se asigna status ni latencia.")

    st.subheader("Attempts y retries")
    if detail["retry_edges"]:
        st.markdown("  \n".join(f"`{src}` → retry → `{dst}`" for src, dst in detail["retry_edges"]))
    _table(
        [
            {
                k: a[k]
                for k in (
                    "attempt_id",
                    "attempt_number",
                    "retry_of_attempt_id",
                    "status",
                    "error_type",
                    "error_code",
                    "start_time",
                    "end_time",
                    "latency_ms",
                )
            }
            for a in detail["attempts"]
        ],
        pin=("attempt_id",),
    )

    st.subheader("Steps")
    _table(
        [
            {
                "attempt_id": s["attempt_id"],
                "step_id": s["step_id"],
                "kind": s["step_kind"],
                "tool / model": s["tool_name"] or s["model"],
                "provider": s["provider"],
                "status": s["status"],
                "error": s["error_type"],
                "code": s["error_code"],
                "latency_ms": s["latency_ms"],
                "input_tokens": s["input_tokens"],
                "output_tokens": s["output_tokens"],
                "costo": s["cost"],
                "sin costo por": ", ".join(s["not_costed_reasons"]) or None,
            }
            for s in detail["steps"]
        ],
        wide=("sin costo por",),
        pin=("step_id",),
    )
    st.caption("`n/d` = dato no reportado por el sistema de origen (no es 0).")

    st.subheader("Eventos (orden cronológico)")
    _table(
        [
            {
                "ts": e["ts"],
                "+ms desde inicio": e["offset_ms"],
                "event_type": e["event_type"],
                "entity_id": e["entity_id"],
                "status": e["status"],
                "error": e["error_type"],
                "code": e["error_code"],
                "mensaje (sanitizado)": e["error_message"],
                "input_tokens": e["input_tokens"],
                "output_tokens": e["output_tokens"],
            }
            for e in detail["events"]
        ],
        wide=("mensaje (sanitizado)",),
        pin=("ts",),
    )
    st.caption("Tablas anchas: desplazar horizontalmente o usar pantalla completa (⛶).")

    left, right = st.columns(2)
    with left:
        st.subheader(f"Incidentes ({len(detail['incidents'])})")
        _table(
            [
                {k: i[k] for k in ("level", "attempt_id", "step_id", "error_type", "error_code")}
                for i in detail["incidents"]
            ]
        )
    with right:
        st.subheader(f"Hallazgos asociados ({len(detail['findings'])})")
        for f in detail["findings"]:
            st.markdown(f"- {SEVERITY_LABEL[f['severity']]} · {f['title']} (`{f['id']}`)")


# --- main ---------------------------------------------------------------------------------


def main() -> None:
    st.set_page_config(page_title="AI Operations Auditor", page_icon="🔎", layout="wide")
    db, prices = _paths()
    try:
        data = _load(str(db), str(prices), db.stat().st_mtime, prices.stat().st_mtime)
    except FileNotFoundError as exc:
        st.error(
            f"No se encontró `{exc.filename or exc}`. Prepará la base primero (paso explícito, "
            "fuera del dashboard):\n\n"
            "`uv run python -m auditor ingest data/fixtures/executions.jsonl --db audit.db`"
        )
        st.stop()
    except (storage.SchemaVersionError, ValueError) as exc:
        st.error(f"No se pudo cargar: {exc}")
        st.stop()

    report = data.report
    with st.sidebar:
        st.title("AI Operations Auditor")
        st.radio("Sección", SECTIONS, key="section")
        st.divider()
        st.caption(
            f"Base (sólo lectura): `{db.name}`  \n"
            f"Eventos: {report['input']['events']} · huella "
            f"`{report['input']['events_sha256'][:12]}`  \n"
            f"Precios: `{report['cost']['price_table']['table_version']}`  \n"
            f"Reporte del motor v{report['report_version']}"
        )
        st.caption(
            "Datos de eventos ≠ métricas calculadas ≠ recomendaciones: las métricas y hallazgos "
            "los calcula el motor de auditoría; las recomendaciones son textos fijos por regla."
        )

    views = {
        SECTIONS[0]: view_status,
        SECTIONS[1]: view_findings,
        SECTIONS[2]: view_costs,
        SECTIONS[3]: view_explorer,
    }
    views[st.session_state.get("section", SECTIONS[0])](data)


main()
