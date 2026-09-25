"""Build a Google Calendar-importable iCalendar (.ics) file from accepted events.

Google matches imported events on UID within the target calendar, so the UID must never
change for a given event; SEQUENCE is bumped by the repository when an exported event's
accepted content changes.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from icalendar import Calendar, Event

from fellowship_curator import APP_NAME, __version__
from fellowship_curator.models import AcceptedEvent, ScrapedEvent

# Used when a source gives a start time but no end time.
DEFAULT_TIMED_DURATION = timedelta(hours=1)


def build_calendar(events: Sequence[AcceptedEvent], now: datetime | None = None) -> Calendar:
    stamp = now or datetime.now(UTC)
    cal = Calendar()
    cal.add("prodid", f"-//{APP_NAME}//{__version__}//EN")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("method", "PUBLISH")
    for accepted in events:
        cal.add_component(_build_event(accepted, stamp))
    cal.add_missing_timezones()
    return cal


def write_ics(path: Path, events: Sequence[AcceptedEvent], now: datetime | None = None) -> None:
    path.write_bytes(build_calendar(events, now).to_ical())


def _build_event(accepted: AcceptedEvent, stamp: datetime) -> Event:
    data = accepted.data
    ev = Event()
    ev.add("uid", accepted.event.uid)
    ev.add("sequence", accepted.event.sequence)
    ev.add("dtstamp", stamp)
    ev.add("last-modified", stamp)
    ev.add("summary", data.title)
    ev.add("dtstart", data.start)
    ev.add("dtend", _end(data))
    if data.location:
        ev.add("location", data.location)
    if data.url:
        ev.add("url", data.url)
    description = describe(data)
    if description:
        ev.add("description", description)
    return ev


def _end(data: ScrapedEvent) -> object:
    if data.all_day:
        # ScrapedEvent.end is the inclusive last day; iCalendar DTEND is exclusive.
        return (data.end or data.start) + timedelta(days=1)
    return data.end or data.start + DEFAULT_TIMED_DURATION


def describe(data: ScrapedEvent) -> str:
    """Cost has no standard iCalendar property, so it leads the description."""
    parts: list[str] = []
    if data.cost_text:
        parts.append(f"Cost: {data.cost_text}")
    if data.summary:
        parts.append(data.summary)
    if data.url:
        parts.append(f"Source: {data.url}")
    return "\n\n".join(parts)
