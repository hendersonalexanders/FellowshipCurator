"""Events as the model reads them, before a person has checked them.

A `DraftEvent` is mutable so the preview can be edited in place. `problems()` lists what
must be fixed before it can become a `ScrapedEvent` (and go to the Review Queue).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, tzinfo
from difflib import SequenceMatcher
from typing import Any

from fellowship_curator.integrations.helpers import parse_cost
from fellowship_curator.models import ScrapedEvent

# Dates further than this from the reference date are probably a misread year or month.
FAR_FROM_REFERENCE = timedelta(days=200)
_TIME = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?\s*([ap])?\.?\s*m?\.?\s*$", re.I)


@dataclass(slots=True)
class DraftEvent:
    title: str = ""
    start_date: date | None = None
    end_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    location: str = ""
    cost: str = ""
    url: str = ""
    summary: str = ""
    source_label: str = ""  # where it came from, e.g. "Chicago events IG, Nov list"
    include: bool = True
    # Set by the preview: why this looks like an event already in the app (or "").
    duplicate_of: str = field(default="", compare=False)
    # Set by the preview: which loaded image (or text) this was read from.
    origin: str = field(default="", compare=False)

    def copy(self) -> DraftEvent:
        return replace(self)

    def problems(self) -> list[str]:
        """Blocking issues: the event can't be sent until these are fixed."""
        issues = []
        if not self.title.strip():
            issues.append("Title is missing")
        if self.start_date is None:
            issues.append("Start date is missing")
        elif self.end_date is not None and self.end_date < self.start_date:
            issues.append("End date is before the start date")
        if self.end_time is not None and self.start_time is None:
            issues.append("End time without a start time")
        return issues

    def warnings(self, reference: date) -> list[str]:
        """Worth a look, but not blocking."""
        notes = []
        if self.start_date and abs(self.start_date - reference) > FAR_FROM_REFERENCE:
            notes.append(f"Date is far from {reference.isoformat()}: check the year")
        if self.duplicate_of:
            notes.append(self.duplicate_of)
        return notes


# ---- reading model output ---------------------------------------------------------------


def parse_date(value: object) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def parse_time(value: object) -> time | None:
    """"19:00", "7pm", "7:30 PM", "7" (taken as written) -> time; anything else -> None."""
    if not isinstance(value, str):
        return None
    m = _TIME.match(value)
    if not m:
        return None
    hour, minute = int(m[1]), int(m[2] or 0)
    if m[3]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if m[3].lower() == "p" else 0)
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    return "" if value.lower() in {"null", "none", "n/a", "unknown"} else value


def normalize_cost(cost: str) -> str:
    if not cost:
        return ""
    if cost.lower() == "free":
        return "Free"
    if cost.strip() in {"($)", "$"}:
        return "Paid"
    return cost


def draft_from_model(item: Mapping[str, Any]) -> DraftEvent:
    start = parse_date(item.get("start_date"))
    end = parse_date(item.get("end_date"))
    start_time = parse_time(item.get("start_time"))
    end_time = parse_time(item.get("end_time"))
    return DraftEvent(
        title=_text(item.get("title")),
        start_date=start,
        end_date=end if end != start else None,
        start_time=start_time,
        end_time=end_time if end_time != start_time else None,
        location=_text(item.get("location")),
        cost=normalize_cost(_text(item.get("cost"))),
    )


# ---- matching ---------------------------------------------------------------------------

SAME = "same"  # the same title (allowing a small misread) on the same day
SIMILAR = "similar"  # one title contains the other, same day: maybe the same event, maybe not


def norm_title(title: str) -> str:
    title = title.lower().replace("&", "and")
    return " ".join(re.findall(r"[a-z0-9]+", title))


def match(title_a: str, day_a: date | None, title_b: str, day_b: date | None) -> str | None:
    """SAME, SIMILAR, or None. Containment alone is only SIMILAR: "Farmers Market" and
    "Uptown Farmers Market" on the same day are usually two different events."""
    if day_a is None or day_a != day_b:
        return None
    a, b = norm_title(title_a), norm_title(title_b)
    if not a or not b:
        return None
    if a == b:
        return SAME
    # A small misread is still the same event, but numbers have to agree: "Jazz Night 1"
    # and "Jazz Night 2" are different nights.
    same_numbers = re.findall(r"\d+", a) == re.findall(r"\d+", b)
    if same_numbers and SequenceMatcher(None, a, b).ratio() >= 0.9:
        return SAME
    if a in b or b in a:
        return SIMILAR
    return None


def same_event(title_a: str, day_a: date | None, title_b: str, day_b: date | None) -> bool:
    return match(title_a, day_a, title_b, day_b) == SAME


def _same_place(a: str, b: str) -> bool:
    a, b = norm_title(a), norm_title(b)
    return not a or not b or a == b


def join_parts(parts: list[list[DraftEvent]]) -> list[DraftEvent]:
    """The events read from the parts of one tall image, in order. Where two parts
    overlap, the same lines are read twice, so an event that an earlier part already
    read (same title, day, time and place) is dropped. Events within one part are never
    dropped: a listing can really have two similar events on the same day."""
    kept: list[DraftEvent] = []
    for part in parts:
        earlier = list(kept)
        for draft in part:
            if not any(
                same_event(draft.title, draft.start_date, k.title, k.start_date)
                and draft.start_time == k.start_time and _same_place(draft.location, k.location)
                for k in earlier
            ):
                kept.append(draft)
    return kept


# ---- to the Review Queue ----------------------------------------------------------------


def external_id(draft: DraftEvent, prefix: str = "llm") -> str:
    """Stable for the same event, so parsing the same flyer again updates rather than
    duplicates what's already in the queue. The place is part of it: two "Open House"
    events at different venues on the same day are different events."""
    key = (f"{norm_title(draft.title)}|{draft.start_date}|{draft.start_time or ''}"
           f"|{norm_title(draft.location)}")
    return f"{prefix}-{hashlib.sha1(key.encode()).hexdigest()[:16]}"
def to_scraped(draft: DraftEvent, tz: tzinfo, id_prefix: str = "llm") -> ScrapedEvent:
    if draft.problems():
        raise ValueError(f"{draft.title or 'Event'}: {'; '.join(draft.problems())}")
    assert draft.start_date is not None
    summary_lines = []
    if draft.source_label.strip():
        summary_lines.append(f"Source: {draft.source_label.strip()}")
    start: date | datetime
    end: date | datetime | None
    if draft.start_time is None:
        start, end = draft.start_date, draft.end_date
    elif draft.end_date is not None and draft.end_time is None:
        # "Nov 7-8, from 10am": a multi-day span reads better in a calendar as all-day
        # days than as one 2-day block, so keep the time as a note.
        start, end = draft.start_date, draft.end_date
        summary_lines.append(f"Starts {draft.start_time:%H:%M}")
    else:
        start = datetime.combine(draft.start_date, draft.start_time, tz)
        end = None
        if draft.end_time is not None:
            end = datetime.combine(draft.end_date or draft.start_date, draft.end_time, tz)
            if end <= start:
                end += timedelta(days=1)  # "9pm-1am"
    if draft.summary.strip():
        summary_lines.append(draft.summary.strip())
    cost_min, cost_max = parse_cost(draft.cost)
    return ScrapedEvent(
        external_id=external_id(draft, id_prefix),
        title=draft.title.strip(),
        start=start,
        end=end,
        location=draft.location.strip(),
        cost_text=draft.cost.strip(),
        cost_min=cost_min,
        cost_max=cost_max,
        url=draft.url.strip(),
        summary="\n".join(summary_lines),
        raw={"parsed_by": "llm", "source_label": draft.source_label},
    )
