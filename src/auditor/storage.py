"""Persistencia en SQLite.

- `events` es la única fuente de verdad: guarda cada evento aceptado con columnas tipadas, su
  payload canónico, el hash de contenido y su procedencia (ingest run + número de línea).
- `v_executions`, `v_attempts` y `v_steps` son vistas derivadas: reconstruyen las entidades a
  partir de los pares started/finished. No hay estado duplicado que pueda divergir.
- `conflicts`, `input_errors` y `redactions` registran lo que NO se aceptó tal cual.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

DB_SCHEMA_VERSION = "1"

_TABLES = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingest_runs (
    run_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path    TEXT NOT NULL,
    source_sha256  TEXT NOT NULL,
    started_at     TEXT NOT NULL,
    finished_at    TEXT,
    lines_total    INTEGER NOT NULL DEFAULT 0,
    accepted       INTEGER NOT NULL DEFAULT 0,
    duplicates     INTEGER NOT NULL DEFAULT 0,
    conflicts      INTEGER NOT NULL DEFAULT 0,
    invalid        INTEGER NOT NULL DEFAULT 0,
    redactions     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id            TEXT NOT NULL UNIQUE,
    schema_version      TEXT NOT NULL,
    event_type          TEXT NOT NULL,
    ts                  TEXT NOT NULL,
    entity_type         TEXT NOT NULL CHECK (entity_type IN ('execution', 'attempt', 'step')),
    entity_id           TEXT NOT NULL,
    phase               TEXT NOT NULL CHECK (phase IN ('started', 'finished')),
    execution_id        TEXT NOT NULL,
    attempt_id          TEXT,
    step_id             TEXT,
    agent_id            TEXT,
    workflow_id         TEXT,
    status              TEXT,
    attempt_number      INTEGER,
    retry_of_attempt_id TEXT,
    step_kind           TEXT,
    tool_name           TEXT,
    provider            TEXT,
    model               TEXT,
    input_tokens        INTEGER,
    output_tokens       INTEGER,
    error_type          TEXT,
    error_code          TEXT,
    error_message       TEXT,
    metadata_json       TEXT NOT NULL,
    payload_json        TEXT NOT NULL,
    payload_sha256      TEXT NOT NULL,
    ingest_run_id       INTEGER NOT NULL REFERENCES ingest_runs(run_id),
    source_line         INTEGER NOT NULL,
    -- Invariante de ciclo de vida: a lo sumo un started y un finished por entidad.
    UNIQUE (entity_type, entity_id, phase)
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events (ts, seq);
CREATE INDEX IF NOT EXISTS idx_events_execution ON events (execution_id);
CREATE INDEX IF NOT EXISTS idx_events_attempt ON events (attempt_id);
CREATE INDEX IF NOT EXISTS idx_events_step ON events (step_id);

CREATE TABLE IF NOT EXISTS conflicts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ingest_run_id   INTEGER NOT NULL REFERENCES ingest_runs(run_id),
    source_line     INTEGER NOT NULL,
    event_id        TEXT NOT NULL,
    kind            TEXT NOT NULL,
    detail          TEXT NOT NULL,
    incoming_sha256 TEXT NOT NULL,
    existing_event_id TEXT
);

CREATE TABLE IF NOT EXISTS input_errors (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ingest_run_id INTEGER NOT NULL REFERENCES ingest_runs(run_id),
    source_line   INTEGER NOT NULL,
    message       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS redactions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ingest_run_id INTEGER NOT NULL REFERENCES ingest_runs(run_id),
    source_line   INTEGER NOT NULL,
    event_id      TEXT NOT NULL REFERENCES events(event_id),
    field         TEXT NOT NULL,
    rule          TEXT NOT NULL
);
"""

_LATENCY_MS = (
    "CASE WHEN s.ts IS NOT NULL AND f.ts IS NOT NULL "
    "THEN CAST(ROUND((julianday(f.ts) - julianday(s.ts)) * 86400000.0) AS INTEGER) END"
)

# Las vistas se recrean en cada conexión: son derivadas y no guardan datos.
_VIEWS = f"""
DROP VIEW IF EXISTS v_executions;
CREATE VIEW v_executions AS
WITH ids AS (SELECT DISTINCT execution_id FROM events)
SELECT
    ids.execution_id,
    s.agent_id,
    s.workflow_id,
    s.ts            AS start_time,
    f.ts            AS end_time,
    f.status        AS status,          -- NULL: no se observó cierre
    f.error_type,
    f.error_code,
    {_LATENCY_MS}   AS latency_ms,      -- NULL si falta start o end
    (SELECT COUNT(*) FROM events a
      WHERE a.entity_type = 'attempt' AND a.phase = 'started'
        AND a.execution_id = ids.execution_id) AS attempts_observed
FROM ids
LEFT JOIN events s
    ON s.entity_type = 'execution' AND s.phase = 'started' AND s.entity_id = ids.execution_id
LEFT JOIN events f
    ON f.entity_type = 'execution' AND f.phase = 'finished' AND f.entity_id = ids.execution_id;

DROP VIEW IF EXISTS v_attempts;
CREATE VIEW v_attempts AS
WITH ids AS (
    SELECT DISTINCT attempt_id, execution_id FROM events WHERE attempt_id IS NOT NULL
)
SELECT
    ids.attempt_id,
    ids.execution_id,
    s.attempt_number,
    s.retry_of_attempt_id,
    s.ts            AS start_time,
    f.ts            AS end_time,
    f.status        AS status,
    f.error_type,
    f.error_code,
    {_LATENCY_MS}   AS latency_ms
FROM ids
LEFT JOIN events s
    ON s.entity_type = 'attempt' AND s.phase = 'started' AND s.entity_id = ids.attempt_id
LEFT JOIN events f
    ON f.entity_type = 'attempt' AND f.phase = 'finished' AND f.entity_id = ids.attempt_id;

DROP VIEW IF EXISTS v_steps;
CREATE VIEW v_steps AS
WITH ids AS (
    SELECT DISTINCT step_id, attempt_id, execution_id, step_kind
    FROM events WHERE step_id IS NOT NULL
)
SELECT
    ids.step_id,
    ids.attempt_id,
    ids.execution_id,
    ids.step_kind,
    s.tool_name,
    s.provider,
    s.model,
    s.ts            AS start_time,
    f.ts            AS end_time,
    f.status        AS status,
    f.error_type,
    f.error_code,
    f.input_tokens,                     -- NULL: el proveedor no lo reportó (no es 0)
    f.output_tokens,
    {_LATENCY_MS}   AS latency_ms
FROM ids
LEFT JOIN events s
    ON s.entity_type = 'step' AND s.phase = 'started' AND s.entity_id = ids.step_id
LEFT JOIN events f
    ON f.entity_type = 'step' AND f.phase = 'finished' AND f.entity_id = ids.step_id;
"""


class SchemaVersionError(RuntimeError):
    pass


def connect(path: str | Path) -> sqlite3.Connection:
    """Abre (o crea) la base. Autocommit a nivel driver; las transacciones son explícitas."""
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(_TABLES)
    row = conn.execute("SELECT value FROM schema_meta WHERE key = 'db_schema_version'").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO schema_meta (key, value) VALUES ('db_schema_version', ?)",
            (DB_SCHEMA_VERSION,),
        )
    elif row["value"] != DB_SCHEMA_VERSION:
        conn.close()
        raise SchemaVersionError(
            f"La base usa db_schema_version={row['value']}; esta versión espera "
            f"{DB_SCHEMA_VERSION}. No se migra automáticamente."
        )
    conn.executescript(_VIEWS)
    return conn


def connect_readonly(path: str | Path) -> sqlite3.Connection:
    """Abre una base existente en modo sólo lectura (SQLite `mode=ro`): no crea tablas ni
    vistas y cualquier escritura falla. La base debe haberse preparado antes con `ingest`."""
    file = Path(path).resolve()
    if not file.is_file():
        raise FileNotFoundError(file)
    conn = sqlite3.connect(f"{file.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'db_schema_version'"
        ).fetchone()
        views = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'")}
    except sqlite3.DatabaseError as exc:
        conn.close()
        raise SchemaVersionError(f"{file} no es una base del auditor: {exc}") from None
    if row is None or row["value"] != DB_SCHEMA_VERSION:
        conn.close()
        raise SchemaVersionError(
            f"{file}: db_schema_version={row['value'] if row else None}; se espera "
            f"{DB_SCHEMA_VERSION}."
        )
    missing = {"v_executions", "v_attempts", "v_steps"} - views
    if missing:
        conn.close()
        raise SchemaVersionError(f"{file}: faltan vistas {sorted(missing)}; re-ejecutar ingest.")
    return conn
