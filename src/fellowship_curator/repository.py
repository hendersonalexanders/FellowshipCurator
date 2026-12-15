"""All reads/writes of events, versions, and integration state.

Ingest rules for a scraped event (keyed by source_id + external_id):

1. Unknown event                        -> create it with a PENDING version (queue: NEW).
2. Same content as the pending version  -> no-op.
3. Same content as the accepted version,
   or as any version the user rejected  -> no new version; any pending version is superseded
                                           (the source now shows something already decided).
4. Anything else                        -> new PENDING version (queue: UPDATED), older
                                           pending versions are superseded.

Accepting a version of an event that has already been exported bumps its SEQUENCE so the
next .ics export replaces the calendar entry instead of duplicating it.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from fellowship_curator import APP_SLUG
from fellowship_curator.fingerprint import fingerprint
from fellowship_curator.models import (
    AcceptedEvent,
    ChangeKind,
    Decision,
    EventRecord,
    EventVersion,
    QueueItem,
    ScrapedEvent,
    SourceFetch,
)

# Fixed forever: changing it would change every UID and break in-place calendar updates.
UID_NAMESPACE = uuid.UUID("6b1f7c0e-3f0a-4f7e-9a51-2c8f6e1d9b40")


def make_uid(source_id: str, external_id: str) -> str:
    return f"{uuid.uuid5(UID_NAMESPACE, f'{source_id}:{external_id}')}@{APP_SLUG}"


def _now() -> datetime:
    return datetime.now(UTC)


def _ts(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _parse_ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


@dataclass(frozen=True, slots=True)
class IngestStats:
    new: int = 0
    updated: int = 0
    unchanged: int = 0

    def __add__(self, other: IngestStats) -> IngestStats:
        return IngestStats(
            self.new + other.new, self.updated + other.updated, self.unchanged + other.unchanged
        )

    def __str__(self) -> str:
        return f"{self.new} new, {self.updated} updated, {self.unchanged} unchanged"


@dataclass(frozen=True, slots=True)
class IntegrationState:
    id: str
    enabled: bool
    last_run_at: datetime | None
    last_result: str | None


class Repository:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    # ---- ingest -------------------------------------------------------------------------

    def ingest(
        self, source_id: str, events: Iterable[ScrapedEvent], now: datetime | None = None
    ) -> IngestStats:
        stats = IngestStats()
        with self._conn:
            for scraped in events:
                stats += self._ingest_one(source_id, scraped, now or _now())
        return stats

    def _ingest_one(self, source_id: str, scraped: ScrapedEvent, now: datetime) -> IngestStats:
        fp = fingerprint(scraped)
        row = self._conn.execute(
            "SELECT id, current_accepted_version_id FROM events"
            " WHERE source_id = ? AND external_id = ?",
            (source_id, scraped.external_id),
        ).fetchone()

        if row is None:
            cur = self._conn.execute(
                "INSERT INTO events (source_id, external_id, uid, created_at, last_seen_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (source_id, scraped.external_id, make_uid(source_id, scraped.external_id),
                 _ts(now), _ts(now)),
            )
            assert cur.lastrowid is not None
            self._insert_version(cur.lastrowid, fp, scraped, now)
            return IngestStats(new=1)

        event_id: int = row["id"]
        self._conn.execute(
            "UPDATE events SET last_seen_at = ? WHERE id = ?", (_ts(now), event_id)
        )

        pending_fps = self._fingerprints(event_id, "decision = 'pending'")
        if fp in pending_fps:
            return IngestStats(unchanged=1)

        decided_fps = self._fingerprints(event_id, "decision = 'rejected'")
        if row["current_accepted_version_id"] is not None:
            decided_fps |= self._fingerprints(
                event_id, "id = ?", (row["current_accepted_version_id"],)
            )
        if fp in decided_fps:
            self._supersede_pending(event_id, now)
            return IngestStats(unchanged=1)

        self._supersede_pending(event_id, now)
        self._insert_version(event_id, fp, scraped, now)
        return IngestStats(updated=1)

    def _fingerprints(
        self, event_id: int, where: str, params: tuple[object, ...] = ()
    ) -> set[str]:
        rows = self._conn.execute(
            f"SELECT fingerprint FROM event_versions WHERE event_id = ? AND {where}",
            (event_id, *params),
        )
        return {r["fingerprint"] for r in rows}

    def _supersede_pending(self, event_id: int, now: datetime) -> None:
        self._conn.execute(
            "UPDATE event_versions SET decision = 'superseded', decided_at = ?"
            " WHERE event_id = ? AND decision = 'pending'",
            (_ts(now), event_id),
        )

    def _insert_version(
        self, event_id: int, fp: str, scraped: ScrapedEvent, now: datetime
    ) -> None:
        self._conn.execute(
            "INSERT INTO event_versions"
            " (event_id, fingerprint, payload_json, raw_json, scraped_at, decision)"
            " VALUES (?, ?, ?, ?, ?, 'pending')",
            (event_id, fp, json.dumps(scraped.to_payload()),
             json.dumps(dict(scraped.raw), default=str), _ts(now)),
        )

    # ---- review queue -------------------------------------------------------------------

    def pending_queue(self) -> list[QueueItem]:
        rows = self._conn.execute(
            "SELECT v.* FROM event_versions v JOIN events e ON e.id = v.event_id"
            " WHERE v.decision = 'pending' ORDER BY json_extract(v.payload_json, '$.start.value')"
        ).fetchall()
        items: list[QueueItem] = []
        for row in rows:
            version = _version_from_row(row)
            event = self.get_event(version.event_id)
            baseline = self._baseline(event, version.id)
            kind = ChangeKind.NEW if baseline is None else ChangeKind.UPDATED
            items.append(QueueItem(event=event, version=version, kind=kind, baseline=baseline))
        return items

    def _baseline(self, event: EventRecord, version_id: int) -> ScrapedEvent | None:
        if event.current_accepted_version_id is not None:
            return self.get_version(event.current_accepted_version_id).data
        row = self._conn.execute(
            "SELECT * FROM event_versions WHERE event_id = ? AND id < ? ORDER BY id DESC LIMIT 1",
            (event.id, version_id),
        ).fetchone()
        return _version_from_row(row).data if row else None

    def accept(self, version_ids: Sequence[int], now: datetime | None = None) -> None:
        ts = _ts(now or _now())
        with self._conn:
            for vid in version_ids:
                version = self.get_version(vid)
                if version.decision is not Decision.PENDING:
                    raise ValueError(f"version {vid} is {version.decision}, not pending")
                event = self.get_event(version.event_id)
                bump = event.exported_version_id is not None
                self._conn.execute(
                    "UPDATE event_versions SET decision = 'accepted', decided_at = ? WHERE id = ?",
                    (ts, vid),
                )
                self._conn.execute(
                    "UPDATE events SET current_accepted_version_id = ?,"
                    " sequence = sequence + ? WHERE id = ?",
                    (vid, 1 if bump else 0, event.id),
                )

    def reject(self, version_ids: Sequence[int], now: datetime | None = None) -> None:
        ts = _ts(now or _now())
        with self._conn:
            for vid in version_ids:
                cur = self._conn.execute(
                    "UPDATE event_versions SET decision = 'rejected', decided_at = ?"
                    " WHERE id = ? AND decision = 'pending'",
                    (ts, vid),
                )
                if cur.rowcount != 1:
                    raise ValueError(f"version {vid} is not pending")

    # ---- accepted list / export ---------------------------------------------------------

    def accepted(self, needs_export_only: bool = False) -> list[AcceptedEvent]:
        sql = (
            "SELECT e.id AS event_id, v.* FROM events e"
            " JOIN event_versions v ON v.id = e.current_accepted_version_id"
        )
        if needs_export_only:
            sql += " WHERE e.exported_version_id IS NOT e.current_accepted_version_id"
        sql += " ORDER BY json_extract(v.payload_json, '$.start.value')"
        result: list[AcceptedEvent] = []
        for row in self._conn.execute(sql).fetchall():
            version = _version_from_row(row)
            result.append(
                AcceptedEvent(
                    event=self.get_event(row["event_id"]), version_id=version.id, data=version.data
                )
            )
        return result

    def remove_accepted(self, event_id: int, now: datetime | None = None) -> bool:
        """Un-accept an event. Returns True if it had already been exported to a calendar."""
        event = self.get_event(event_id)
        if event.current_accepted_version_id is None:
            return False
        with self._conn:
            self._conn.execute(
                "UPDATE event_versions SET decision = 'rejected', decided_at = ? WHERE id = ?",
                (_ts(now or _now()), event.current_accepted_version_id),
            )
            self._conn.execute(
                "UPDATE events SET current_accepted_version_id = NULL WHERE id = ?", (event_id,)
            )
        return event.exported_version_id is not None

    def mark_exported(self, event_ids: Iterable[int]) -> None:
        with self._conn:
            self._conn.executemany(
                "UPDATE events SET exported_version_id = current_accepted_version_id"
                " WHERE id = ? AND current_accepted_version_id IS NOT NULL",
                [(eid,) for eid in event_ids],
            )

    # ---- lookups ------------------------------------------------------------------------

    def get_event(self, event_id: int) -> EventRecord:
        row = self._conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        if row is None:
            raise KeyError(f"event {event_id} not found")
        return EventRecord(
            id=row["id"],
            source_id=row["source_id"],
            external_id=row["external_id"],
            uid=row["uid"],
            sequence=row["sequence"],
            current_accepted_version_id=row["current_accepted_version_id"],
            exported_version_id=row["exported_version_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            last_seen_at=datetime.fromisoformat(row["last_seen_at"]),
        )

    def get_version(self, version_id: int) -> EventVersion:
        row = self._conn.execute(
            "SELECT * FROM event_versions WHERE id = ?", (version_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"version {version_id} not found")
        return _version_from_row(row)

    # ---- integration state --------------------------------------------------------------

    def integration_state(self, integration_id: str, default_enabled: bool) -> IntegrationState:
        row = self._conn.execute(
            "SELECT * FROM integration_state WHERE id = ?", (integration_id,)
        ).fetchone()
        if row is None:
            return IntegrationState(integration_id, default_enabled, None, None)
        return IntegrationState(
            id=row["id"],
            enabled=bool(row["enabled"]),
            last_run_at=_parse_ts(row["last_run_at"]),
            last_result=row["last_result"],
        )

    def set_integration_enabled(self, integration_id: str, enabled: bool) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO integration_state (id, enabled) VALUES (?, ?)"
                " ON CONFLICT(id) DO UPDATE SET enabled = excluded.enabled",
                (integration_id, int(enabled)),
            )

    def record_integration_run(
        self, integration_id: str, enabled: bool, ran_at: datetime, result: str
    ) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO integration_state (id, enabled, last_run_at, last_result)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET last_run_at = excluded.last_run_at,"
                " last_result = excluded.last_result",
                (integration_id, int(enabled), _ts(ran_at), result),
            )

    # ---- saved fetches ------------------------------------------------------------------

    def save_fetch(
        self, source_id: str, events: Sequence[ScrapedEvent], now: datetime
    ) -> SourceFetch:
        """Keep what an integration returned. Older fetches of the source are dropped,
        except ones an unfinished agent run still refers to."""
        stored = [{"event": e.to_payload(), "raw": dict(e.raw)} for e in events]
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO source_fetches (source_id, fetched_at, events_json)"
                " VALUES (?, ?, ?)",
                (source_id, _ts(now), json.dumps(stored, default=str)),
            )
            assert cur.lastrowid is not None
            self._conn.execute(
                "DELETE FROM source_fetches WHERE source_id = ? AND id <> ? AND id NOT IN"
                " (SELECT f.fetch_id FROM agent_run_fetches f JOIN agent_runs r"
                "  ON r.id = f.run_id WHERE r.status IN"
                "  ('running', 'awaiting_approval', 'interrupted'))",
                (source_id, cur.lastrowid),
            )
        return SourceFetch(cur.lastrowid, source_id, now, tuple(events))

    def latest_fetch(self, source_id: str) -> SourceFetch | None:
        row = self._conn.execute(
            "SELECT * FROM source_fetches WHERE source_id = ? ORDER BY id DESC LIMIT 1",
            (source_id,),
        ).fetchone()
        return _fetch_from_row(row) if row else None

    def use_fetch(self, run_id: str, fetch: SourceFetch, reused: bool) -> None:
        """Remember that an agent run's event numbers for this source refer to `fetch`."""
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO agent_run_fetches (run_id, source_id, fetch_id, reused)"
                " VALUES (?, ?, ?, ?)",
                (run_id, fetch.source_id, fetch.id, int(reused)),
            )

    def fetch_used(self, run_id: str, source_id: str) -> tuple[SourceFetch, bool] | None:
        """The fetch an agent run is using for a source, and whether it was an old one."""
        row = self._conn.execute(
            "SELECT s.*, f.reused FROM agent_run_fetches f JOIN source_fetches s"
            " ON s.id = f.fetch_id WHERE f.run_id = ? AND f.source_id = ?",
            (run_id, source_id),
        ).fetchone()
        return (_fetch_from_row(row), bool(row["reused"])) if row else None


def _fetch_from_row(row: sqlite3.Row) -> SourceFetch:
    return SourceFetch(
        id=row["id"],
        source_id=row["source_id"],
        fetched_at=datetime.fromisoformat(row["fetched_at"]),
        events=tuple(ScrapedEvent.from_payload(item["event"], item["raw"])
                     for item in json.loads(row["events_json"])),
    )


def _version_from_row(row: sqlite3.Row) -> EventVersion:
    return EventVersion(
        id=row["id"],
        event_id=row["event_id"],
        fingerprint=row["fingerprint"],
        data=ScrapedEvent.from_payload(
            json.loads(row["payload_json"]), json.loads(row["raw_json"])
        ),
        scraped_at=datetime.fromisoformat(row["scraped_at"]),
        decision=Decision(row["decision"]),
        decided_at=_parse_ts(row["decided_at"]),
    )
