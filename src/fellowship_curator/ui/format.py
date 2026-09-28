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


def format_timedelta(delta: timedelta) -> str:
    hours = int(delta.total_seconds() // 3600)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h"
    minutes = int(delta.total_seconds() // 60) % 60
    return f"{hours}h {minutes}m"
