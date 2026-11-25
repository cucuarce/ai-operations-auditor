"""Ingesta de JSONL: parseo -> sanitización -> validación -> chequeos de identidad -> SQLite.

Decisiones:
- Por defecto la ingesta es tolerante por línea: las líneas válidas se persisten y las inválidas
  se registran con su número de línea. `strict=True` hace la corrida todo-o-nada.
- Todo el archivo se procesa en UNA transacción: o se registra la corrida completa o nada.
- Idempotencia por `event_id` + hash del contenido canónico (post-sanitización):
    * mismo id, mismo hash      -> duplicado, se ignora.
    * mismo id, hash distinto   -> conflicto `event_id_conflict`; se conserva el original.
    * otro id, misma entidad y fase (dos `execution.finished` para la misma ejecución)
                                -> conflicto `lifecycle_conflict`.
    * attempt/step referenciado con otro padre que el ya conocido
                                -> conflicto `parent_mismatch`.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from auditor import storage
from auditor.sanitize import Redaction, SensitiveDataError, safe_label, sanitize_event
from auditor.schema import (
    Event,
    canonical_json,
    content_hash,
    format_validation_error,
    parse_event,
)

MAX_LINE_BYTES = 256 * 1024


class LineError(ValueError):
    """Error de entrada atribuible a una línea concreta."""


@dataclass(frozen=True)
class InputIssue:
    line: int
    message: str


@dataclass(frozen=True)
class ConflictIssue:
    line: int
    event_id: str
    kind: str
    detail: str


@dataclass(frozen=True)
class AppliedRedaction:
    line: int
    event_id: str
    field: str
    rule: str


@dataclass
class IngestReport:
    source: str
    sha256: str
    lines_total: int = 0
    blank_lines: int = 0
    accepted: int = 0
    duplicates: int = 0
    input_errors: list[InputIssue] = field(default_factory=list)
    conflicts: list[ConflictIssue] = field(default_factory=list)
    redactions: list[AppliedRedaction] = field(default_factory=list)
    run_id: int | None = None
    committed: bool = False

    @property
    def ok(self) -> bool:
        return not self.input_errors and not self.conflicts


# --- parseo de líneas ---------------------------------------------------------------------


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            # json.loads se quedaría con el último valor en silencio: contenido contradictorio.
            raise LineError(f"clave JSON duplicada: '{safe_label(key)}'")
        obj[key] = value
    return obj


def _no_constants(name: str) -> Any:
    raise LineError(f"constante JSON no estándar: {name}")


def parse_line(text: str) -> tuple[Event, list[Redaction]]:
    try:
        raw = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constants)
    except LineError:
        raise
    except json.JSONDecodeError as exc:
        raise LineError(f"JSON inválido: {exc.msg} (columna {exc.colno})") from None
    if not isinstance(raw, dict):
        raise LineError("se esperaba un objeto JSON por línea")
    try:
        sanitized, redactions = sanitize_event(raw)
    except SensitiveDataError as exc:
        raise LineError(str(exc)) from None
    try:
        event = parse_event(sanitized)
    except ValidationError as exc:
        raise LineError("; ".join(format_validation_error(exc))) from None
    except ValueError as exc:
        raise LineError(str(exc)) from None
    return event, redactions


def iter_lines(data: bytes):
    """Itera (número_de_línea, texto). Acepta BOM UTF-8 y finales CRLF."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    for number, raw in enumerate(lines, start=1):
        raw = raw.rstrip(b"\r")
        if len(raw) > MAX_LINE_BYTES:
            yield number, LineError(f"línea demasiado larga (> {MAX_LINE_BYTES} bytes)")
            continue
        try:
            yield number, raw.decode("utf-8")
        except UnicodeDecodeError:
            yield number, LineError("la línea no es UTF-8 válido")


# --- persistencia -------------------------------------------------------------------------


def _event_row(event: Event, digest: str, payload: str, run_id: int, line: int) -> dict[str, Any]:
    data = event.model_dump(mode="json")
    error = data.get("error") or {}
    usage = data.get("usage") or {}
    return {
        "event_id": event.event_id,
        "schema_version": event.schema_version,
        "event_type": event.event_type,
        "ts": data["timestamp"],
        "entity_type": event.entity_type,
        "entity_id": event.entity_id,
        "phase": event.phase,
        "execution_id": event.execution_id,
        "attempt_id": data.get("attempt_id"),
        "step_id": data.get("step_id"),
        "agent_id": data.get("agent_id"),
        "workflow_id": data.get("workflow_id"),
        "status": data.get("status"),
        "attempt_number": data.get("attempt_number"),
        "retry_of_attempt_id": data.get("retry_of_attempt_id"),
        "step_kind": data.get("step_kind"),
        "tool_name": data.get("tool_name"),
        "provider": data.get("provider"),
        "model": data.get("model"),
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "error_type": error.get("type"),
        "error_code": error.get("code"),
        "error_message": error.get("message"),
        "metadata_json": json.dumps(data["metadata"], sort_keys=True, ensure_ascii=False),
        "payload_json": payload,
        "payload_sha256": digest,
        "ingest_run_id": run_id,
        "source_line": line,
    }


_INSERT_EVENT = """
INSERT INTO events (
    event_id, schema_version, event_type, ts, entity_type, entity_id, phase, execution_id,
    attempt_id, step_id, agent_id, workflow_id, status, attempt_number, retry_of_attempt_id,
    step_kind, tool_name, provider, model, input_tokens, output_tokens, error_type, error_code,
    error_message, metadata_json, payload_json, payload_sha256, ingest_run_id, source_line
) VALUES (
    :event_id, :schema_version, :event_type, :ts, :entity_type, :entity_id, :phase,
    :execution_id, :attempt_id, :step_id, :agent_id, :workflow_id, :status, :attempt_number,
    :retry_of_attempt_id, :step_kind, :tool_name, :provider, :model, :input_tokens,
    :output_tokens, :error_type, :error_code, :error_message, :metadata_json, :payload_json,
    :payload_sha256, :ingest_run_id, :source_line
)
"""


def _find_conflict(conn: sqlite3.Connection, event: Event) -> tuple[str, str, str] | None:
    """Devuelve (kind, detail, existing_event_id) si el evento contradice lo ya persistido."""
    lifecycle = conn.execute(
        "SELECT event_id FROM events WHERE entity_type = ? AND entity_id = ? AND phase = ?",
        (event.entity_type, event.entity_id, event.phase),
    ).fetchone()
    if lifecycle is not None:
        return (
            "lifecycle_conflict",
            f"{event.entity_type} '{event.entity_id}' ya tiene un evento '{event.phase}' "
            f"({lifecycle['event_id']})",
            lifecycle["event_id"],
        )

    attempt_id = getattr(event, "attempt_id", None)
    if attempt_id is not None:
        known = conn.execute(
            "SELECT event_id, execution_id FROM events WHERE attempt_id = ? LIMIT 1",
            (attempt_id,),
        ).fetchone()
        if known is not None and known["execution_id"] != event.execution_id:
            return (
                "parent_mismatch",
                f"attempt '{attempt_id}' ya pertenece a execution '{known['execution_id']}'",
                known["event_id"],
            )

    step_id = getattr(event, "step_id", None)
    if step_id is not None:
        known = conn.execute(
            "SELECT event_id, attempt_id, step_kind FROM events WHERE step_id = ? LIMIT 1",
            (step_id,),
        ).fetchone()
        if known is not None and (
            known["attempt_id"] != attempt_id or known["step_kind"] != event.step_kind
        ):
            return (
                "parent_mismatch",
                f"step '{step_id}' ya registrado con attempt '{known['attempt_id']}' "
                f"y step_kind '{known['step_kind']}'",
                known["event_id"],
            )
    return None


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def ingest_bytes(
    conn: sqlite3.Connection, data: bytes, source: str, *, strict: bool = False
) -> IngestReport:
    report = IngestReport(source=source, sha256=hashlib.sha256(data).hexdigest())
    conn.execute("BEGIN IMMEDIATE")
    try:
        run_id = conn.execute(
            "INSERT INTO ingest_runs (source_path, source_sha256, started_at) VALUES (?, ?, ?)",
            (source, report.sha256, _now()),
        ).lastrowid
        assert run_id is not None
        report.run_id = run_id

        for line, text in iter_lines(data):
            report.lines_total += 1
            if isinstance(text, str) and not text.strip():
                report.blank_lines += 1
                continue
            try:
                if isinstance(text, LineError):
                    raise text
                event, redactions = parse_line(text)
            except LineError as exc:
                report.input_errors.append(InputIssue(line, str(exc)))
                conn.execute(
                    "INSERT INTO input_errors (ingest_run_id, source_line, message) "
                    "VALUES (?, ?, ?)",
                    (run_id, line, str(exc)),
                )
                continue

            report.redactions.extend(
                AppliedRedaction(line, event.event_id, r.field, r.rule) for r in redactions
            )
            digest = content_hash(event)
            existing = conn.execute(
                "SELECT payload_sha256 FROM events WHERE event_id = ?", (event.event_id,)
            ).fetchone()
            if existing is not None and existing["payload_sha256"] == digest:
                report.duplicates += 1
                continue

            if existing is not None:
                conflict: tuple[str, str, str] | None = (
                    "event_id_conflict",
                    "event_id ya registrado con contenido distinto; se conserva el original",
                    event.event_id,
                )
            else:
                conflict = _find_conflict(conn, event)
            if conflict is not None:
                kind, detail, existing_event_id = conflict
                report.conflicts.append(ConflictIssue(line, event.event_id, kind, detail))
                conn.execute(
                    "INSERT INTO conflicts (ingest_run_id, source_line, event_id, kind, detail, "
                    "incoming_sha256, existing_event_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (run_id, line, event.event_id, kind, detail, digest, existing_event_id),
                )
                continue

            conn.execute(
                _INSERT_EVENT, _event_row(event, digest, canonical_json(event), run_id, line)
            )
            conn.executemany(
                "INSERT INTO redactions (ingest_run_id, source_line, event_id, field, rule) "
                "VALUES (?, ?, ?, ?, ?)",
                [(run_id, line, event.event_id, r.field, r.rule) for r in redactions],
            )
            report.accepted += 1

        conn.execute(
            "UPDATE ingest_runs SET finished_at = ?, lines_total = ?, accepted = ?, "
            "duplicates = ?, conflicts = ?, invalid = ?, redactions = ? WHERE run_id = ?",
            (
                _now(),
                report.lines_total,
                report.accepted,
                report.duplicates,
                len(report.conflicts),
                len(report.input_errors),
                len(report.redactions),
                run_id,
            ),
        )
        if strict and not report.ok:
            conn.execute("ROLLBACK")
            report.run_id = None
            return report
        conn.execute("COMMIT")
        report.committed = True
        return report
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def ingest_file(conn: sqlite3.Connection, path: Path, *, strict: bool = False) -> IngestReport:
    return ingest_bytes(conn, Path(path).read_bytes(), str(path), strict=strict)


def validate_file(path: Path) -> IngestReport:
    """Valida un archivo contra una base en memoria: detecta errores de entrada, duplicados y
    conflictos internos del archivo sin tocar ninguna base persistente."""
    conn = storage.connect(":memory:")
    try:
        return ingest_file(conn, path)
    finally:
        conn.close()
