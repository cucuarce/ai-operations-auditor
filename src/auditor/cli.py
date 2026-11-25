"""CLI `audit`: ingest, validate, summary y audit. Sólo lee archivos locales y una base SQLite
local; no consulta servicios externos."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from auditor import costs, report, storage
from auditor.ingest import IngestReport, ingest_file, validate_file
from auditor.summary import collect_summary

app = typer.Typer(
    help="AI Operations Auditor: auditoría offline de ejecuciones de agentes.",
    no_args_is_help=True,
    add_completion=False,
)

DbOption = Annotated[
    Path,
    typer.Option("--db", envvar="AUDIT_DB", help="Ruta de la base SQLite.", dir_okay=False),
]
FileArg = Annotated[
    Path,
    typer.Argument(exists=True, dir_okay=False, readable=True, help="Archivo JSONL de eventos."),
]
MAX_LISTED = 50


def _print_report(report: IngestReport, *, title: str) -> None:
    echo = typer.echo
    echo(f"{title}: {report.source}")
    echo(f"  sha256:              {report.sha256[:16]}...")
    echo(f"  líneas:              {report.lines_total} (vacías: {report.blank_lines})")
    echo(f"  eventos aceptados:   {report.accepted}")
    echo(f"  duplicados exactos:  {report.duplicates}")
    echo(f"  conflictos:          {len(report.conflicts)}")
    echo(f"  líneas inválidas:    {len(report.input_errors)}")
    echo(f"  campos filtrados:    {len(report.redactions)}")

    if report.input_errors:
        echo("\nLíneas inválidas:")
        for issue in report.input_errors[:MAX_LISTED]:
            echo(f"  línea {issue.line}: {issue.message}")
    if report.conflicts:
        echo("\nConflictos (no se sobrescribió nada):")
        for c in report.conflicts[:MAX_LISTED]:
            echo(f"  línea {c.line} [{c.kind}] {c.event_id}: {c.detail}")
    if report.redactions:
        echo("\nCampos filtrados por la política de datos sensibles:")
        for r in report.redactions[:MAX_LISTED]:
            echo(f"  línea {r.line} {r.event_id}: {r.field} ({r.rule})")
    hidden = max(0, len(report.input_errors) - MAX_LISTED) + max(
        0, len(report.conflicts) - MAX_LISTED
    )
    if hidden:
        echo(f"  ... y {hidden} más")


@app.command()
def ingest(
    file: FileArg,
    db: DbOption = Path("audit.db"),
    strict: Annotated[
        bool,
        typer.Option(help="Todo-o-nada: si hay líneas inválidas o conflictos no se persiste nada."),
    ] = False,
) -> None:
    """Valida e importa un JSONL de eventos en SQLite (idempotente)."""
    try:
        conn = storage.connect(db)
    except storage.SchemaVersionError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from None
    try:
        report = ingest_file(conn, file, strict=strict)
    finally:
        conn.close()
    _print_report(report, title="Ingesta")
    if not report.committed:
        typer.echo("\nModo --strict: se encontraron problemas; no se persistió ningún evento.")
    else:
        typer.echo(f"\nIngest run #{report.run_id} registrado en {db}")
    raise typer.Exit(0 if report.ok else 1)


@app.command()
def validate(file: FileArg) -> None:
    """Valida un JSONL sin escribir en ninguna base persistente."""
    report = validate_file(file)
    _print_report(report, title="Validación")
    typer.echo("\nResultado: " + ("OK" if report.ok else "con problemas"))
    raise typer.Exit(0 if report.ok else 1)


def _section(title: str, data: dict[str, int], indent: str = "  ") -> None:
    typer.echo(title)
    if not data:
        typer.echo(f"{indent}(ninguno)")
    width = max((len(k) for k in data), default=0)
    for key, value in data.items():
        typer.echo(f"{indent}{key.ljust(width)}  {value}")


@app.command()
def summary(db: DbOption = Path("audit.db")) -> None:
    """Conteos básicos de lo ingerido. Métricas, costos y hallazgos: comando `audit`."""
    if not db.exists():
        typer.echo(f"error: no existe la base {db}. Ejecutá primero 'audit ingest'.", err=True)
        raise typer.Exit(2)
    conn = storage.connect(db)
    try:
        s = collect_summary(conn)
    finally:
        conn.close()

    typer.echo(f"Base: {db}")
    typer.echo(f"Ingest runs: {s.ingest_runs}   Eventos: {s.events}")
    typer.echo(
        f"Ejecuciones: {s.executions}   Intentos: {s.attempts} (retries: {s.retry_attempts})"
    )
    typer.echo("")
    _section("Ejecuciones por status:", s.executions_by_status)
    _section("Ejecuciones por agente/workflow:", s.executions_by_subject)
    _section("Steps por tipo:", s.steps_by_kind)
    _section("Steps por status:", s.steps_by_status)
    typer.echo(
        f"llm_call cerrados con usage reportado: {s.llm_steps_with_usage} "
        f"/ sin usage: {s.llm_steps_without_usage}"
    )
    _section("Errores reportados (entidad:tipo):", s.errors_by_type)
    typer.echo("")
    typer.echo("Calidad de datos:")
    typer.echo(f"  líneas inválidas registradas: {s.input_errors}")
    _section("  conflictos registrados:", indent="    ", data=s.conflicts_by_kind)
    _section("  campos filtrados (regla):", indent="    ", data=s.redactions_by_rule)
    _section("  chequeos de integridad:", indent="    ", data=s.integrity)


@app.command("audit")
def audit_command(
    db: DbOption = Path("audit.db"),
    out_dir: Annotated[
        Path, typer.Option("--out-dir", file_okay=False, help="Directorio de reportes.")
    ] = Path("reports"),
    prices: Annotated[
        Path, typer.Option("--prices", dir_okay=False, help="Tabla local de precios (JSON).")
    ] = costs.DEFAULT_PRICE_TABLE,
    quiet: Annotated[bool, typer.Option(help="No imprimir el resumen Markdown.")] = False,
) -> None:
    """Calcula métricas, costos estimados y hallazgos; escribe un reporte JSON y uno Markdown."""
    if not db.exists():
        typer.echo(f"error: no existe la base {db}. Ejecutá primero 'audit ingest'.", err=True)
        raise typer.Exit(2)
    try:
        table = costs.load_price_table(prices)
    except FileNotFoundError:
        typer.echo(f"error: no existe la tabla de precios {prices}.", err=True)
        raise typer.Exit(2) from None
    except ValueError as exc:
        typer.echo(f"error: tabla de precios inválida ({prices}): {exc}", err=True)
        raise typer.Exit(2) from None
    try:
        conn = storage.connect(db)
    except storage.SchemaVersionError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from None
    try:
        result = report.build_report(conn, table)
    finally:
        conn.close()

    try:
        paths, created = report.write_report(result, out_dir)
    except FileExistsError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(2) from None
    if not quiet:
        typer.echo(report.render_markdown(result))
    state = "escrito" if created else "sin cambios: ya existía un reporte idéntico"
    for path in paths:
        typer.echo(f"{state}: {path.as_posix()}")


if __name__ == "__main__":
    app()
