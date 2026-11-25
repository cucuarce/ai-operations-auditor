"""Reporte de auditoría: JSON estructurado + resumen Markdown.

Determinismo: el reporte depende sólo de los eventos persistidos, la tabla de precios y los
umbrales. No incluye fecha de generación, rutas ni conteos de corridas de ingesta (re-importar un
archivo no lo cambia). Todo se ordena explícitamente.

No sobrescritura: los archivos se nombran por el hash de su contenido (`audit-<hash>.json/.md`).
Un reporte distinto nunca pisa a otro; el mismo reporte no se reescribe.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from auditor import costs, findings, metrics
from auditor.summary import INTEGRITY_CHECKS

REPORT_VERSION = "1"
MAX_IDS_IN_MARKDOWN = 10


def _scalar(conn: sqlite3.Connection, sql: str) -> int:
    return int(conn.execute(sql).fetchone()[0])


def _data_quality(conn: sqlite3.Connection) -> dict[str, Any]:
    # Conteos DISTINTOS: re-importar el mismo archivo con problemas no debe cambiar el reporte.
    return {
        "integrity_checks": {name: _scalar(conn, sql) for name, sql in INTEGRITY_CHECKS.items()},
        "conflicts_distinct": _scalar(
            conn,
            "SELECT COUNT(*) FROM (SELECT DISTINCT event_id, kind, incoming_sha256 FROM conflicts)",
        ),
        "input_errors_distinct": _scalar(
            conn,
            "SELECT COUNT(*) FROM (SELECT DISTINCT r.source_sha256, e.source_line "
            "FROM input_errors e JOIN ingest_runs r ON r.run_id = e.ingest_run_id)",
        ),
        "redacted_fields": _scalar(
            conn, "SELECT COUNT(*) FROM (SELECT DISTINCT event_id, field, rule FROM redactions)"
        ),
    }


def build_report(
    conn: sqlite3.Connection,
    table: costs.PriceTable,
    thresholds: findings.Thresholds | None = None,
) -> dict[str, Any]:
    thresholds = thresholds or findings.Thresholds()
    ds = metrics.load_dataset(conn)
    usage = costs.usage_and_cost(ds, table)
    events_digest = hashlib.sha256(
        "".join(
            f"{r[0]}:{r[1]}\n"
            for r in conn.execute("SELECT event_id, payload_sha256 FROM events ORDER BY event_id")
        ).encode("utf-8")
    ).hexdigest()
    return {
        "report_version": REPORT_VERSION,
        "input": {
            "events": _scalar(conn, "SELECT COUNT(*) FROM events"),
            "events_sha256": events_digest,
            "executions": len(ds.executions),
            "attempts": len(ds.attempts),
            "steps": len(ds.steps),
        },
        "reliability": metrics.reliability(ds),
        "latency": metrics.latency(ds),
        "tokens": usage["tokens"],
        "cost": usage["cost"],
        "findings": findings.evaluate(ds, usage["cost"], thresholds),
        "data_quality": _data_quality(conn),
    }


def to_json(report: dict[str, Any]) -> str:
    return json.dumps(report, indent=2, ensure_ascii=False) + "\n"


# --- Markdown -----------------------------------------------------------------------------


def _pct(r: dict[str, Any]) -> str:
    if r["value"] is None:
        return f"n/d ({r['numerator']}/{r['denominator']})"
    return f"{r['value']:.1%} ({r['numerator']}/{r['denominator']})"


def _ms(value: int | None) -> str:
    return "n/d" if value is None else f"{value:,} ms"


def _ids(ids: list[str]) -> str:
    shown = ", ".join(f"`{i}`" for i in ids[:MAX_IDS_IN_MARKDOWN])
    extra = len(ids) - MAX_IDS_IN_MARKDOWN
    return shown + (f" y {extra} más" if extra > 0 else "")


def _table(headers: list[str], rows: list[list[Any]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return lines


def _lat_row(name: str, s: dict[str, Any]) -> list[Any]:
    return [name, s["n"], _ms(s["min_ms"]), _ms(s["p50_ms"]), _ms(s["p95_ms"]), _ms(s["max_ms"])]


def render_markdown(report: dict[str, Any]) -> str:
    rel = report["reliability"]
    ex, at, st, err = rel["executions"], rel["attempts"], rel["steps"], rel["errors"]
    lat = report["latency"]
    tok, cost = report["tokens"], report["cost"]
    fnd = report["findings"]
    inp = report["input"]
    cur = cost["currency"]

    out: list[str] = [
        "# Reporte de auditoría",
        "",
        f"Eventos: {inp['events']} · Ejecuciones: {inp['executions']} · Attempts: "
        f"{inp['attempts']} · Steps: {inp['steps']}  ",
        f"Huella de eventos: `{inp['events_sha256'][:16]}` · Tabla de precios: "
        f"`{cost['price_table']['table_version']}` · Reporte v{report['report_version']}",
        "",
        "## Confiabilidad",
        "",
        "Ejecuciones por status: " + ", ".join(f"{k} {v}" for k, v in ex["by_status"].items()),
        "",
        f"- **Tasa de éxito: {_pct(ex['success_rate'])}**. Denominador: "
        f"{ex['success_rate']['denominator_definition']}.",
        f"- Ejecuciones con reintentos: {ex['with_retries']} (recuperadas: "
        f"{ex['recovered_by_retry']}, fallidas igual: {ex['failed_after_retries']}).",
        f"- Attempts: {at['total']} · por ejecución: media {at['per_execution']['mean']}, "
        f"máx {at['per_execution']['max']}, distribución "
        + ", ".join(f"{k}→{v}" for k, v in at["per_execution"]["distribution"].items())
        + f" (n={at['per_execution']['denominator']}).",
        f"- Attempts fallidos: {at['failed']} (recuperados por un intento posterior: "
        f"{at['failed_recovered']}; sin recuperar: {at['failed_not_recovered']}).",
        f"- Steps fallidos: {_pct(st['failure_rate'])} · por tipo: "
        + (", ".join(f"{k} {v}" for k, v in st["failed_by_kind"].items()) or "ninguno")
        + ".",
        "",
        f"### Errores ({err['incidents']} incidentes; {err['raw_error_reports']} reportes de "
        "error en eventos)",
        "",
        f"Método: {err['method']}.",
        "",
    ]
    out += _table(
        ["Tipo", "Código", "Incidentes", "Ejecuciones", "Nivel"],
        [
            [
                g["error_type"],
                g["error_code"] or "-",
                g["incidents"],
                g["executions"],
                ", ".join(f"{k} {v}" for k, v in g["by_level"].items()),
            ]
            for g in err["by_type_and_code"]
        ],
    )

    lx = lat["executions"]
    out += ["", "## Latencia de ejecuciones", "", lat["method"], ""]
    out += _table(
        ["Grupo", "n", "mín", "p50", "p95", "máx"],
        [
            _lat_row("todas", lx["all"]),
            _lat_row("sin reintentos", lx["without_retries"]),
            _lat_row("con reintentos", lx["with_retries"]),
        ],
    )
    out += [
        "",
        f"Excluidas: {lx['excluded']['without_end']} sin cierre, "
        f"{lx['excluded']['without_start']} sin inicio. n/d: muestra insuficiente para ese "
        "percentil.",
    ]

    calls = tok["llm_calls"]
    known = tok["known"]
    out += [
        "",
        "## Tokens",
        "",
        f"Llamadas llm: {calls['total']} (con cierre {calls['closed']}; usage completo "
        f"{calls['with_full_usage']}, parcial {calls['with_partial_usage']}, sin usage "
        f"{calls['without_usage']}).  ",
        f"Tokens conocidos: entrada {known['input_tokens']:,}, salida "
        f"{known['output_tokens']:,}, total {known['total_tokens']:,} — {known['note']}.",
        "",
    ]
    out += _table(
        ["Resultado del attempt", "Llamadas", "Con usage", "Entrada", "Salida"],
        [
            [
                k,
                v["llm_calls"],
                v["calls_with_usage"],
                f"{v['input_tokens_known']:,}",
                f"{v['output_tokens_known']:,}",
            ]
            for k, v in tok["by_attempt_outcome"].items()
        ],
    )

    cov = cost["coverage"]
    out += [
        "",
        "## Costo " + cost["basis"],
        "",
        f"> {cost['price_table']['notice']}",
        "",
        f"- **Costo {cost['basis']} calculable: {cost['known_cost'] or 'n/d'} {cur}** — "
        f"{cost['interpretation']}.",
        f"- Cobertura: {_pct(cov['calls'])} llamadas llm con costo calculable. Denominador: "
        f"{cov['calls']['denominator_definition']}.",
        f"- No calculables: {cov['not_costed']} llamadas únicas. Motivos (pueden solaparse, "
        f"suman {sum(cov['not_costed_by_reason'].values())}):",
    ]
    for reason, n in cov["not_costed_by_reason"].items():
        out.append(f"  - {reason} ({n}): {cov['reason_descriptions'][reason]}")
    out.append("")
    out += _table(
        [
            "Proveedor",
            "Modelo",
            "Llamadas",
            "Con costo",
            "Tokens entrada",
            "Tokens salida",
            f"Costo {cost['basis']} ({cur})",
        ],
        [
            [
                m["provider"],
                m["model"],
                m["llm_calls"],
                m["costed_calls"],
                f"{m['input_tokens_known']:,}",
                f"{m['output_tokens_known']:,}",
                m["known_cost"] or "n/d",
            ]
            for m in cost["by_provider_model"]
        ],
    )
    out.append("")
    out += _table(
        ["Resultado del attempt", "Llamadas", "Con costo", f"Costo {cost['basis']} ({cur})"],
        [
            [k, v["llm_calls"], v["costed_calls"], v["known_cost"] or "n/d"]
            for k, v in cost["by_attempt_outcome"].items()
        ],
    )

    out += ["", f"## Hallazgos ({len(fnd['items'])})", ""]
    for f in fnd["items"]:
        m = f["metric"]
        value = f"{m['value']:.1%}" if m["value"] is not None else "n/d"
        out += [
            f"### [{f['severity'].upper()}] {f['title']}",
            "",
            f"- Regla: `{f['id']}`",
            f"- Métrica: {m['name']} = {m['numerator']}/{m['denominator']} ({value}).",
            f"- Denominador: {m['denominator_definition']}.",
            *(
                [
                    "- Por nivel: "
                    + ", ".join(
                        f"{lvl} {v['numerator']}/{v['denominator']}"
                        for lvl, v in m["by_level"].items()
                    )
                    + "."
                ]
                if "by_level" in m
                else []
            ),
            f"- Severidad: {f['severity_reason']}.",
        ]
        for level in ("execution", "attempt", "step"):
            ids = f["evidence"].get(f"{level}_ids")
            if ids:
                out.append(f"- Evidencia ({level}): {_ids(ids)}")
        out += [f"- Recomendación: {f['recommendation']}", ""]
    for note in fnd["not_evaluated"]:
        out.append(f"- Regla no evaluada: {note}")
    out += ["Criterios de severidad:", ""]
    out += [f"- **{k}**: {v}." for k, v in fnd["severity_criteria"].items()]

    dq = report["data_quality"]
    out += ["", "## Calidad de datos", ""]
    out += [f"- {k}: {v}" for k, v in dq["integrity_checks"].items()]
    out += [
        f"- conflictos (distintos): {dq['conflicts_distinct']}",
        f"- líneas inválidas (distintas): {dq['input_errors_distinct']}",
        f"- campos filtrados por política de datos sensibles: {dq['redacted_fields']}",
        "",
    ]
    return "\n".join(out)


# --- escritura ----------------------------------------------------------------------------


def write_report(report: dict[str, Any], out_dir: Path) -> tuple[list[Path], bool]:
    """Escribe JSON y Markdown con nombre derivado del contenido.

    Devuelve (rutas, creado). `creado=False` si ya existía un reporte idéntico. Si existe un
    archivo con ese nombre y distinto contenido (sólo posible si se editó a mano), no se toca y se
    lanza FileExistsError.
    """
    payload = {".json": to_json(report), ".md": render_markdown(report)}
    digest = hashlib.sha256(payload[".json"].encode("utf-8")).hexdigest()[:12]
    paths = {ext: Path(out_dir) / f"audit-{digest}{ext}" for ext in payload}

    existing = [p for p in paths.values() if p.exists()]
    for ext, path in paths.items():
        if path.exists() and path.read_text(encoding="utf-8") != payload[ext]:
            raise FileExistsError(f"{path} existe con contenido distinto; no se sobrescribe")
    if len(existing) == len(paths):
        return list(paths.values()), False

    Path(out_dir).mkdir(parents=True, exist_ok=True)
    for ext, path in paths.items():
        if not path.exists():
            with path.open("x", encoding="utf-8", newline="\n") as fh:  # "x": nunca pisa
                fh.write(payload[ext])
    return list(paths.values()), True
