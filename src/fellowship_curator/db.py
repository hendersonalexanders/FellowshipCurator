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
    # The agent: one row per run, its transcript (to resume it), an audit log of what
    # happened (never shortened), and tokens used per day (for the daily budget).
    """
    CREATE TABLE agent_runs (
        id            TEXT PRIMARY KEY,
        request       TEXT NOT NULL,
        attachments   TEXT NOT NULL DEFAULT '[]',
        status        TEXT NOT NULL CHECK (status IN ('running','awaiting_approval',
                          'succeeded','failed','cancelled','interrupted')),
        outcome       TEXT,
        answer        TEXT,
        error         TEXT,
        provider      TEXT,
        model         TEXT,
        steps         INTEGER NOT NULL DEFAULT 0,
        input_tokens  INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        created_at    TEXT NOT NULL,
        updated_at    TEXT NOT NULL
    );
    CREATE INDEX idx_agent_runs_created ON agent_runs(created_at);

    CREATE TABLE agent_messages (
        run_id       TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
        seq          INTEGER NOT NULL,
        message_json TEXT NOT NULL,
        PRIMARY KEY (run_id, seq)
    );

    CREATE TABLE agent_audit (
        id         INTEGER PRIMARY KEY,
        run_id     TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
        kind       TEXT NOT NULL,
        data_json  TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX idx_agent_audit_run ON agent_audit(run_id);

    CREATE TABLE agent_token_usage (
        day           TEXT PRIMARY KEY,
        input_tokens  INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        calls         INTEGER NOT NULL DEFAULT 0
    );
    """,
    # What integrations last returned, so the assistant can answer from it while a source
    # is on cooldown, and which fetch each agent run used (its event numbers refer to it).
    """
    CREATE TABLE source_fetches (
        id          INTEGER PRIMARY KEY,
        source_id   TEXT NOT NULL,
        fetched_at  TEXT NOT NULL,
        events_json TEXT NOT NULL
    );
    CREATE INDEX idx_source_fetches_source ON source_fetches(source_id);

    CREATE TABLE agent_run_fetches (
        run_id    TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
        source_id TEXT NOT NULL,
        fetch_id  INTEGER NOT NULL REFERENCES source_fetches(id) ON DELETE CASCADE,
        reused    INTEGER NOT NULL,
        PRIMARY KEY (run_id, source_id)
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
