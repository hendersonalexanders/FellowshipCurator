"""Human-readable formatting shared by the views."""

import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from html import escape

from fellowship_curator.models import ScrapedEvent

_URL = re.compile(r"https?://[^\s<>\"']+[^\s<>\"'.,;:!?)]")


def rich_text(text: str) -> str:
    """Escape for HTML, turn URLs into links, and keep line breaks."""
    parts: list[str] = []
    last = 0
    for m in _URL.finditer(text):
        parts.append(escape(text[last : m.start()]))
        url = escape(m.group())
        parts.append(f"<a href='{url}'>{url}</a>")
        last = m.end()
    parts.append(escape(text[last:]))
    return "".join(parts).replace("\n", "<br>")


def _time(dt: datetime) -> str:
    return f"{dt.hour % 12 or 12}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def _day(d: date) -> str:
    return f"{d:%a %b} {d.day}, {d.year}"


def format_when(event: ScrapedEvent) -> str:
    start, end = event.start, event.end
    if not isinstance(start, datetime):
        if end is None or end == start:
            return f"{_day(start)} (all day)"
        return f"{_day(start)} – {_day(end)} (all day)"
    text = f"{_day(start)} {_time(start)}"
    if isinstance(end, datetime):
        text += f" – {_time(end)}" if end.date() == start.date() else f" – {_day(end)} {_time(end)}"
    tz = start.tzname()
    return f"{text} {tz}" if tz else text


def format_cost(event: ScrapedEvent) -> str:
    return event.cost_text or "—"


def start_day(event: ScrapedEvent) -> date:
    start = event.start
    return start.date() if isinstance(start, datetime) else start


def format_day_short(d: date) -> str:
    return f"{d:%a %b} {d.day}"


def format_times(event: ScrapedEvent) -> str:
    """Just the time part ("6:00 PM - 10:00 PM CDT" / "All day"), for rows under a date."""
    start, end = event.start, event.end
    if not isinstance(start, datetime):
        return "All day" if end is None or end == start else f"All day, until {_day(end)}"
    text = _time(start)
    if isinstance(end, datetime):
        text += f" – {_time(end)}" if end.date() == start.date() else f" – {_day(end)} {_time(end)}"
    tz = start.tzname()
    return f"{text} {tz}" if tz else text


def format_date_span(days: list[date]) -> str:
    """'41 dates · Nov 20 - Dec 31' for a series of occurrences."""
    first, last = min(days), max(days)
    span = format_day_short(first) if first == last else (
        f"{format_day_short(first)} – {format_day_short(last)}"
    )
    return f"{len(days)} dates · {span}"


FIELDS: list[tuple[str, Callable[[ScrapedEvent], str]]] = [
    ("Title", lambda e: e.title),
    ("When", format_when),
    ("Location", lambda e: e.location),
    ("Cost", lambda e: e.cost_text),
    ("Link", lambda e: e.url),
    ("Summary", lambda e: e.summary),
]


def detail_html(event: ScrapedEvent, baseline: ScrapedEvent | None = None) -> str:
    """Field table; when `baseline` is given, changed fields show old -> new."""
    rows: list[str] = []
    for label, get in FIELDS:
        new = get(event)
        if baseline is not None and (old := get(baseline)) != new:
            cell = (
                f"<span style='color:#d9534f;text-decoration:line-through'>{escape(old) or '∅'}"
                f"</span><br><span style='color:#3fa34d'><b>{rich_text(new) or '∅'}</b></span>"
            )
            label_html = f"<b>{label}</b> <small>(changed)</small>"
        else:
            cell = rich_text(new) or "<i>—</i>"
            label_html = label
        rows.append(
            f"<tr><td valign='top' style='padding:4px 12px 4px 0;white-space:nowrap'>"
            f"{label_html}</td><td style='padding:4px 0'>{cell}</td></tr>"
        )
    return f"<table>{''.join(rows)}</table>"


def series_html(events: list[ScrapedEvent]) -> str:
    """Summary of one event listed on several dates: shared fields once, then each date."""

    def shared(get: Callable[[ScrapedEvent], str]) -> str:
        values = {get(e) for e in events}
        return rich_text(values.pop()) if len(values) == 1 else "<i>Varies by date</i>"

    rows = [
        ("Dates", escape(format_date_span([start_day(e) for e in events]))),
        ("Location", shared(lambda e: e.location)),
        ("Cost", shared(lambda e: e.cost_text)),
        ("Summary", shared(lambda e: e.summary)),
    ]
    table = "".join(
        f"<tr><td valign='top' style='padding:4px 12px 4px 0;white-space:nowrap'>{label}</td>"
        f"<td style='padding:4px 0'>{value or '<i>—</i>'}</td></tr>"
        for label, value in rows
    )
    dates = "".join(
        f"<li>{escape(format_day_short(start_day(e)))}: {escape(format_times(e))}"
        + (f" (<a href='{escape(e.url)}'>link</a>)" if e.url else "") + "</li>"
        for e in events
    )
    return f"<table>{table}</table><p><b>Each date</b></p><ul>{dates}</ul>"


def format_timedelta(delta: timedelta) -> str:
    hours = int(delta.total_seconds() // 3600)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h"
    minutes = int(delta.total_seconds() // 60) % 60
    return f"{hours}h {minutes}m"
