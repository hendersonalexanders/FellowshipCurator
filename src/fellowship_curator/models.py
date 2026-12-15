"""Core data types shared by integrations, storage, export, and UI."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo


class Decision(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    # The source changed again before the user decided; a newer version replaced this one.
    SUPERSEDED = "superseded"


class ChangeKind(StrEnum):
    NEW = "new"
    UPDATED = "updated"


@dataclass(frozen=True, slots=True)
class ScrapedEvent:
    """One event as an integration sees it.

    `start`/`end` are either both `date` (all-day) or both timezone-aware `datetime`.
    Prefer a `ZoneInfo` tzinfo so the export can emit a proper TZID. For all-day events
    `end` is the inclusive last day (Oct 24-25 -> start=24, end=25); None means one day.
    """

    external_id: str
    title: str
    start: date | datetime
    end: date | datetime | None = None
    location: str = ""
    cost_text: str = ""
    cost_min: Decimal | None = None
    cost_max: Decimal | None = None
    url: str = ""
    summary: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        if not self.external_id.strip():
            raise ValueError("external_id must be non-empty")
        if not self.title.strip():
            raise ValueError("title must be non-empty")
        for value in (self.start, self.end):
            if isinstance(value, datetime) and value.tzinfo is None:
                raise ValueError(f"datetime must be timezone-aware: {value!r}")
        if self.end is not None and isinstance(self.start, datetime) != isinstance(
            self.end, datetime
        ):
            raise ValueError("start and end must both be dates or both be datetimes")

    @property
    def all_day(self) -> bool:
        return not isinstance(self.start, datetime)

    def to_payload(self) -> dict[str, Any]:
        """JSON-safe representation of the material fields (excludes `raw`)."""
        return {
            "external_id": self.external_id,
            "title": self.title,
            "start": _encode_when(self.start),
            "end": _encode_when(self.end) if self.end is not None else None,
            "location": self.location,
            "cost_text": self.cost_text,
            "cost_min": str(self.cost_min) if self.cost_min is not None else None,
            "cost_max": str(self.cost_max) if self.cost_max is not None else None,
            "url": self.url,
            "summary": self.summary,
        }

    @classmethod
    def from_payload(
        cls, payload: Mapping[str, Any], raw: Mapping[str, Any] | None = None
    ) -> ScrapedEvent:
        end = payload.get("end")
        cost_min = payload.get("cost_min")
        cost_max = payload.get("cost_max")
        return cls(
            external_id=payload["external_id"],
            title=payload["title"],
            start=_decode_when(payload["start"]),
            end=_decode_when(end) if end is not None else None,
            location=payload.get("location", ""),
            cost_text=payload.get("cost_text", ""),
            cost_min=Decimal(cost_min) if cost_min is not None else None,
            cost_max=Decimal(cost_max) if cost_max is not None else None,
            url=payload.get("url", ""),
            summary=payload.get("summary", ""),
            raw=raw or {},
        )


def _encode_when(value: date | datetime) -> dict[str, str | None]:
    if isinstance(value, datetime):
        tz = value.tzinfo
        return {
            "type": "datetime",
            "value": value.isoformat(),
            "tz": tz.key if isinstance(tz, ZoneInfo) else None,
        }
    return {"type": "date", "value": value.isoformat(), "tz": None}


def _decode_when(encoded: Mapping[str, Any]) -> date | datetime:
    if encoded["type"] == "date":
        return date.fromisoformat(encoded["value"])
    parsed = datetime.fromisoformat(encoded["value"])
    tz_key = encoded.get("tz")
    return parsed.astimezone(ZoneInfo(tz_key)) if tz_key else parsed


@dataclass(frozen=True, slots=True)
class SourceFetch:
    """Everything one run of an integration returned, in order."""

    id: int
    source_id: str
    fetched_at: datetime
    events: tuple[ScrapedEvent, ...]


@dataclass(frozen=True, slots=True)
class EventRecord:
    """A logical event, stable across re-scrapes (identified by source + external id)."""

    id: int
    source_id: str
    external_id: str
    uid: str
    sequence: int
    current_accepted_version_id: int | None
    exported_version_id: int | None
    created_at: datetime
    last_seen_at: datetime


@dataclass(frozen=True, slots=True)
class EventVersion:
    """One scraped snapshot of an event and the user's decision on it."""

    id: int
    event_id: int
    fingerprint: str
    data: ScrapedEvent
    scraped_at: datetime
    decision: Decision
    decided_at: datetime | None


@dataclass(frozen=True, slots=True)
class QueueItem:
    event: EventRecord
    version: EventVersion
    kind: ChangeKind
    # What the user is comparing against for an update: the accepted version if any,
    # otherwise the most recent earlier version.
    baseline: ScrapedEvent | None


@dataclass(frozen=True, slots=True)
class AcceptedEvent:
    event: EventRecord
    version_id: int
    data: ScrapedEvent

    @property
    def needs_export(self) -> bool:
        return self.event.exported_version_id != self.version_id
