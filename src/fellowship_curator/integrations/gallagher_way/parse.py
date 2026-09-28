"""Turn Gallagher Way's Contentful data export into events.

The site is a JavaScript app that renders from https://www.gallagherway.com/data/backup.json,
a Contentful "entries" response. Relevant entry types:

    eventDetail  name, path, eventDate ("YYYY-MM-DD"), recurringDates (["MM-DD-YYYY", ...]),
                 eventTime (link), featuredEventAdditionalText ("Free" / "$" / "Sold Out"),
                 eventBadgeText, shortDescription, longDescription (Markdown), categories
    eventTime    startHour, startMinute, endHour, endMinute (24-hour clock, local time)

Every date an event lists becomes its own ScrapedEvent.
"""

import logging
import re
from collections.abc import Iterator, Mapping
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fellowship_curator.integrations.helpers import clean_text
from fellowship_curator.models import ScrapedEvent

TZ = ZoneInfo("America/Chicago")
SITE = "https://www.gallagherway.com"
LOCATION = "Gallagher Way, 1060 W. Addison St., Chicago, IL 60613"

_SKIP_NAME = re.compile(r"\bwill be closed\b|^closed\b", re.I)
_SKIP_BADGE = {"canceled", "cancelled"}

type Entry = Mapping[str, Any]


def parse_backup(
    data: Mapping[str, Any], today: date, log: logging.Logger | None = None
) -> list[ScrapedEvent]:
    log = log or logging.getLogger(__name__)
    entries = [*data.get("items", []), *data.get("includes", {}).get("Entry", [])]
    by_id: dict[str, Entry] = {e["sys"]["id"]: e for e in entries}
    events: list[ScrapedEvent] = []
    for entry in by_id.values():
        if _content_type(entry) == "eventDetail":
            events.extend(_occurrences(entry, by_id, today, log))
    return sorted(events, key=lambda e: (_day(e.start), e.title))


def _content_type(entry: Entry) -> str | None:
    ct: str | None = entry["sys"].get("contentType", {}).get("sys", {}).get("id")
    return ct


def _occurrences(
    entry: Entry, by_id: Mapping[str, Entry], today: date, log: logging.Logger
) -> Iterator[ScrapedEvent]:
    f = entry["fields"]
    name = clean_text(f.get("name", ""))
    if not name or _SKIP_NAME.search(name):
        return
    if (f.get("eventBadgeText") or "").strip().lower() in _SKIP_BADGE:
        return

    days = _dates(f, log, name)
    upcoming = sorted(d for d in days if d >= today)
    if not upcoming:
        return

    times = _times(f, by_id)
    cost = _cost(f)
    summary = _summary(f)
    path = f.get("path", "")
    for day in upcoming:
        start: date | datetime = day
        end: date | datetime | None = None
        if times:
            start_t, end_t = times
            start = datetime.combine(day, start_t, tzinfo=TZ)
            end_day = day + timedelta(days=1) if end_t <= start_t else day
            end = datetime.combine(end_day, end_t, tzinfo=TZ)
        yield ScrapedEvent(
            external_id=f"{entry['sys']['id']}:{day.isoformat()}",
            title=name,
            start=start,
            end=end,
            location=LOCATION,
            cost_text=cost,
            url=f"{SITE}/events/{path}/{day.isoformat()}" if path else f"{SITE}/events",
            summary=summary,
            raw={"entry_id": entry["sys"]["id"], "path": path},
        )


def _dates(fields: Mapping[str, Any], log: logging.Logger, name: str) -> set[date]:
    raw = [fields.get("eventDate"), *(fields.get("recurringDates") or [])]
    days: set[date] = set()
    for value in raw:
        if not value:
            continue
        parsed = _parse_date(str(value))
        if parsed is None:
            log.debug("Ignoring unrecognized date %r on %r", value, name)
        else:
            days.add(parsed)
    return days


def _parse_date(value: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%m-%d-%Y", "%m-%d-%y"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _times(fields: Mapping[str, Any], by_id: Mapping[str, Entry]) -> tuple[time, time] | None:
    link = fields.get("eventTime")
    target = by_id.get(link["sys"]["id"]) if link else None
    if target is None:
        return None
    t = target["fields"]
    try:
        return (
            time(int(t["startHour"]) % 24, int(t.get("startMinute", 0))),
            time(int(t["endHour"]) % 24, int(t.get("endMinute", 0))),
        )
    except (KeyError, ValueError):
        return None


def _cost(fields: Mapping[str, Any]) -> str:
    if (fields.get("eventBadgeText") or "").strip().lower() == "sold out":
        return "Sold out"
    text = (fields.get("featuredEventAdditionalText") or "").strip()
    match text.lower():
        case "":
            return ""
        case "$":
            return "Paid – see event page"  # noqa: RUF001  the site only shows a "$" badge
        case "sold out":
            return "Sold out"
        case _:
            return text


def _summary(fields: Mapping[str, Any]) -> str:
    parts = [
        clean_text(fields.get("shortDescription") or ""),
        markdown_to_text(fields.get("longDescription") or ""),
    ]
    if categories := fields.get("categories"):
        parts.append("Categories: " + ", ".join(categories))
    unique = [p for i, p in enumerate(parts) if p and p not in parts[:i]]
    return "\n\n".join(unique)


def markdown_to_text(markdown: str) -> str:
    """Contentful Markdown -> readable plain text (paragraphs kept, images dropped)."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", markdown)  # images
    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _link, text)
    text = re.sub(r"^[ \t]{0,3}#{1,6}[ \t]*", "", text, flags=re.M)  # headings
    text = re.sub(r"^[ \t]*[-*+][ \t]+", "• ", text, flags=re.M)  # bullets
    text = re.sub(r"(\*\*|__|\*|_)(\S(?:.*?\S)?)\1", r"\2", text)  # bold / italics
    text = re.sub(r"<[^>]+>", "", text)  # stray HTML
    paragraphs = [re.sub(r"[ \t]+", " ", p).strip() for p in re.split(r"\n\s*\n", text)]
    return "\n\n".join(p for p in paragraphs if p)


def _link(m: re.Match[str]) -> str:
    """[label](url) -> "label (url)"; protocol- and site-relative URLs made absolute."""
    label, url = m[1], m[2]
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = SITE + url
    return label if url in label else f"{label} ({url})"


def _day(value: date | datetime) -> date:
    return value.date() if isinstance(value, datetime) else value
