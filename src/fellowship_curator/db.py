"""SQLite connection and schema migrations (tracked with PRAGMA user_version)."""

import sqlite3
from pathlib import Path

# Append new migrations; never edit ones that have shipped.
_MIGRATIONS: list[str] = [
    """
    CREATE TABLE events (
        id                          INTEGER PRIMARY KEY,
        source_id                   TEXT NOT NULL,
        external_id                 TEXT NOT NULL,
        uid                         TEXT NOT NULL UNIQUE,
        sequence                    INTEGER NOT NULL DEFAULT 0,
        current_accepted_version_id INTEGER REFERENCES event_versions(id),
        exported_version_id         INTEGER REFERENCES event_versions(id),
        created_at                  TEXT NOT NULL,
        last_seen_at                TEXT NOT NULL,
        UNIQUE (source_id, external_id)
    );

    CREATE TABLE event_versions (
        id           INTEGER PRIMARY KEY,
        event_id     INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
        fingerprint  TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        raw_json     TEXT NOT NULL DEFAULT '{}',
        scraped_at   TEXT NOT NULL,
        decision     TEXT NOT NULL
                     CHECK (decision IN ('pending','accepted','rejected','superseded')),
        decided_at   TEXT
    );
    CREATE INDEX idx_versions_event ON event_versions(event_id);
    CREATE INDEX idx_versions_decision ON event_versions(decision);

    CREATE TABLE integration_state (
        id          TEXT PRIMARY KEY,
        enabled     INTEGER NOT NULL,
        last_run_at TEXT,
        last_result TEXT
    );
    """,
]


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    current: int = conn.execute("PRAGMA user_version").fetchone()[0]
    for version, script in enumerate(_MIGRATIONS[current:], start=current + 1):
        conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")
