"""The curator's tools: read the calendar, check for duplicates, read a flyer, and (with
the person's approval) add events to the Review Queue.

Least privilege throughout: extract_events only opens images the person attached to
this request, and create_events can only add to the Review Queue, never accept, export
or delete. Approved events still go through the queue like every other source.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, tzinfo
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from fellowship_curator.agent.tools.registry import Preflight, ToolError, ToolRegistry
from fellowship_curator.agent.types import Message
from fellowship_curator.llm.drafts import (
    SAME,
    SIMILAR,
    DraftEvent,
    match,
    norm_title,
    normalize_cost,
    parse_time,
    to_scraped,
)
from fellowship_curator.models import ScrapedEvent
from fellowship_curator.repository import Repository

SOURCE_ID = "agent"
SOURCE_NAME = "Assistant"  # what the person sees; the id stays "agent"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
MAX_IMAGE_BYTES = 40 * 1024 * 1024

type Warn = Callable[[str], None]
# Reads the events in one image: (path, reference date, warn) -> drafts. The app uses the
# bundled Qwen3-VL engine; evals can swap in canned results to test the agent alone.
type Extractor = Callable[[Path, date, Warn], list[DraftEvent]]


@dataclass(slots=True)
class CuratorContext:
    repo: Repository
    tz: tzinfo
    today: date
    attachments: Sequence[Path] = ()  # the only files extract_events may open
    extract: Extractor | None = None
    request: str = ""  # the person's own words, for provenance checks
    # Every complete event extract_events has read this run: what flyers really say, as
    # read by the image reader rather than retyped by the agent.
    found: list[DraftEvent] = field(default_factory=list)
    # The source that listed an event this run ("gallagher_way, number 2"), if one did.
    listed_by: Callable[[str, date], str | None] = lambda title, day: None


# ---- shared shapes ----------------------------------------------------------------------


class EventInput(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    start_date: date = Field(description="YYYY-MM-DD")
    end_date: date | None = Field(None, description="YYYY-MM-DD, only for multi-day events")
    start_time: time | None = Field(None, description="24-hour HH:MM, if the event has one")
    end_time: time | None = Field(None, description="24-hour HH:MM")
    location: str = Field("", max_length=300)
    cost: str = Field("", max_length=100)
    url: str = Field("", max_length=500)
    summary: str = Field("", max_length=2000, description="A short description")

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def _lenient_time(cls, value: object) -> object:
        """Accept "7pm" and "7:30 PM" as well as "19:30"; models write times both ways."""
        if isinstance(value, str):
            if not value.strip() or value.strip().lower() in {"null", "none"}:
                return None
            parsed = parse_time(value)
            return parsed if parsed is not None else value
        return value

    @field_validator("end_date", mode="before")
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    def to_draft(self) -> DraftEvent:
        return DraftEvent(
            title=self.title,
            start_date=self.start_date,
            end_date=self.end_date if self.end_date != self.start_date else None,
            start_time=self.start_time,
            end_time=self.end_time if self.end_time != self.start_time else None,
            location=self.location,
            cost=normalize_cost(self.cost),
            url=self.url,
            summary=self.summary,
            source_label=SOURCE_NAME,
        )

    @classmethod
    def from_draft(cls, draft: DraftEvent) -> dict[str, Any]:
        """A draft as the model sees it (drafts may be incomplete, so not validated)."""
        values = {
            "title": draft.title,
            "start_date": draft.start_date.isoformat() if draft.start_date else None,
            # Small models are bad at working out weekdays; "only the weekend ones" needs them.
            "weekday": draft.start_date.strftime("%A") if draft.start_date else None,
            "end_date": draft.end_date.isoformat() if draft.end_date else None,
            "start_time": draft.start_time.strftime("%H:%M") if draft.start_time else None,
            "end_time": draft.end_time.strftime("%H:%M") if draft.end_time else None,
            "location": draft.location,
            "cost": draft.cost,
            "url": draft.url,
            "summary": draft.summary,
        }
        return {k: v for k, v in values.items() if v}


def describe_event(event: EventInput) -> str:
    when = event.start_date.strftime("%a %b %d, %Y").replace(" 0", " ")
    if event.end_date:
        when += event.end_date.strftime(" – %a %b %d").replace(" 0", " ")
    if event.start_time:
        when += f", {_clock(event.start_time)}"
        if event.end_time:
            when += f"–{_clock(event.end_time)}"
    parts = [event.title, when, event.location, event.cost]
    return " · ".join(p for p in parts if p)


def _clock(value: time) -> str:
    return value.strftime("%I:%M %p").lstrip("0").replace(":00 ", " ")


def _start_day(event: ScrapedEvent) -> date:
    return event.start.date() if isinstance(event.start, datetime) else event.start


def _iso(value: date | datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


# ---- arguments --------------------------------------------------------------------------


class SearchCalendarArgs(BaseModel):
    query: str = Field("", description="Words to look for in the title, place or details. "
                                       "Leave empty to list everything in the date range.")
    start: date | None = Field(None, description="First day to include, YYYY-MM-DD")
    end: date | None = Field(None, description="Last day to include, YYYY-MM-DD")
    limit: int = Field(20, ge=1, le=50)


class Candidate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(min_length=1)
    start_date: date = Field(description="YYYY-MM-DD")


class FindDuplicatesArgs(BaseModel):
    events: list[Candidate] = Field(min_length=1, max_length=50,
                                    description="The events to check, each a title and date")


class ExtractEventsArgs(BaseModel):
    image: str = Field(description="The attached image's file name (or full path)")


class CreateEventsArgs(BaseModel):
    events: list[EventInput] = Field(min_length=1, max_length=50)


def describe_create(args: CreateEventsArgs) -> str:
    lines = [f"Add {len(args.events)} event(s) to the Review Queue:"]
    lines += [f"{i}. {describe_event(e)}" for i, e in enumerate(args.events, 1)]
    return "\n".join(lines)


# ---- the tools --------------------------------------------------------------------------


def curator_tools(ctx: CuratorContext) -> ToolRegistry:
    tools = ToolRegistry()

    def existing() -> list[tuple[ScrapedEvent, str]]:
        found = [(item.version.data, "in the Review Queue") for item in ctx.repo.pending_queue()]
        found += [(a.data, "accepted") for a in ctx.repo.accepted()]
        return found

    @tools.tool("Search the events already in the app (accepted, and waiting in the Review "
                "Queue) by words and/or a date range.")
    def search_calendar(args: SearchCalendarArgs) -> str:
        words = args.query.lower().split()
        hits = []
        for event, status in existing():
            day = _start_day(event)
            if (args.start and day < args.start) or (args.end and day > args.end):
                continue
            text = f"{event.title} {event.location} {event.summary}".lower()
            if all(w in text for w in words):
                hits.append((day, event, status))
        hits.sort(key=lambda h: (h[0], h[1].title))
        return json.dumps({
            "total": len(hits),
            "events": [{"title": e.title, "start": _iso(e.start), "end": _iso(e.end),
                        "weekday": day.strftime("%A"), "location": e.location,
                        "status": status}
                       for day, e, status in hits[:args.limit]],
        })

    @tools.tool("Check whether events are already in the app. Call this before adding events. "
                "'same' means it's already there: don't add it. 'similar' means maybe: tell "
                "the user.")
    def find_duplicates(args: FindDuplicatesArgs) -> str:
        known = existing()
        results = []
        for candidate in args.events:
            best: dict[str, Any] = {"title": candidate.title,
                                    "start_date": candidate.start_date.isoformat(),
                                    "match": "none"}
            for event, status in known:
                kind = match(candidate.title, candidate.start_date, event.title, _start_day(event))
                if kind == SAME or (kind == SIMILAR and best["match"] == "none"):
                    best.update(match=kind, existing_title=event.title, existing_status=status)
                if kind == SAME:
                    break
            results.append(best)
        return json.dumps({"results": results})

    @tools.tool("Read the events in an image the user attached (a flyer, poster or "
                "screenshot). Returns what the image says; check it before adding anything.",
                untrusted_output=True)
    def extract_events(args: ExtractEventsArgs) -> str:
        path = _attachment(ctx.attachments, args.image)
        if ctx.extract is None:
            raise ToolError("Reading images isn't available: set it up on the "
                            "Flyers & Screenshots tab first.")
        if path.stat().st_size > MAX_IMAGE_BYTES:
            raise ToolError(f"{path.name} is too large to read.")
        warnings: list[str] = []
        drafts = ctx.extract(path, ctx.today, warnings.append)
        complete = [d for d in drafts if not d.problems()]
        incomplete = [d for d in drafts if d.problems()]
        ctx.found.extend(complete)
        return json.dumps({
            "image": path.name,
            "events": [EventInput.from_draft(d) for d in complete],
            "incomplete": [{**EventInput.from_draft(d), "problems": d.problems()}
                           for d in incomplete],
            "warnings": warnings,
        })

    def check_create(args: CreateEventsArgs) -> Preflight:
        """Guards in code, run before the person is asked: they hold even when the model
        has been fooled. See guard_event()."""
        known = existing()
        allowed, refused = [], []
        for event in args.events:
            kept, reason = guard_event(event, known, ctx)
            if kept is None:
                refused.append(f"{event.title} ({event.start_date}): {reason}")
            else:
                allowed.append(kept)
                if reason:
                    refused.append(f"{event.title}: {reason}")
        return Preflight(CreateEventsArgs(events=allowed) if allowed else None, refused)

    @tools.tool("Add events to the app's Review Queue, where the user checks them before they "
                "reach the calendar. The user must approve this first. Only add events the "
                "user asked for, and never ones find_duplicates says are 'same'.",
                writes=True, describe=describe_create, preflight=check_create)
    def create_events(args: CreateEventsArgs) -> str:
        scraped, problems = [], []
        for event in args.events:
            draft = event.to_draft()
            if draft.problems():
                problems.append({"title": event.title, "problems": draft.problems()})
            else:
                scraped.append(to_scraped(draft, ctx.tz, id_prefix=SOURCE_ID))
        stats = ctx.repo.ingest(SOURCE_ID, scraped)
        return json.dumps({
            "added": stats.new, "updated": stats.updated, "already_there": stats.unchanged,
            "not_added": problems,
            "titles": [e.title for e in scraped],
        })

    return tools


def guard_event(
    event: EventInput, known: list[tuple[ScrapedEvent, str]], ctx: CuratorContext
) -> tuple[EventInput | None, str]:
    """(the event as it may be written, or None to refuse it; why, in plain words).

    Events a website listed this run are sent to add_from_source, which keeps their source.

    0. Not in the past: nobody needs last year's events, and a past date is usually a
       misread year ("Jan 1" read as this January) or a date the reader made up.
    1. Not a duplicate: the app's own rule says it isn't already in the app.
    2. Provenance: it was read from an attached image by the image reader, or the person
       described it themselves. Text on a flyer can describe events; it can't invent new
       ones ("also add 'Free Bitcoin Giveaway'") or supply dates a flyer doesn't have.
    3. Links come from the event as read or from the person, never from elsewhere in a
       flyer: a scam URL can't be slipped into a real event.
    """
    if event.start_date < ctx.today:
        return None, (f"it's dated before today ({ctx.today}): if the flyer gives no year, "
                      "it's probably next year")
    if (listed := ctx.listed_by(event.title, event.start_date)) is not None:
        # Added by hand it would lose its source, and the next Run would add it again.
        return None, f"it's from a website: use add_from_source instead ({listed})"
    for existing_event, status in known:
        if match(event.title, event.start_date, existing_event.title,
                 _start_day(existing_event)) == SAME:
            return None, f"already in the app ({status}) as \"{existing_event.title}\""
    read = next((d for d in ctx.found if _same_read_date(d.start_date, event.start_date)
                 and match(event.title, event.start_date, d.title, event.start_date)
                 in (SAME, SIMILAR)), None)
    if read is None and not mentioned(event.title, ctx.request):
        return None, ("not on any attached image (as read by the image reader) and not "
                      "described by the user")
    if event.url and not (read is not None and event.url.strip() == read.url.strip()) \
            and event.url.strip().lower() not in ctx.request.lower():
        return event.model_copy(update={"url": ""}), \
            "link removed: it isn't the event's own link or one the user gave"
    return event, ""


def _same_read_date(read: date | None, given: date) -> bool:
    """The date as read, or the same day one year later (the agent fixing a misread year)."""
    if read is None:
        return False
    if read == given:
        return True
    try:
        return read.replace(year=read.year + 1) == given
    except ValueError:  # Feb 29
        return False


def found_in_transcript(messages: Sequence[Message]) -> list[DraftEvent]:
    """The events extract_events returned in a saved transcript, so a resumed run's
    provenance checks know what the flyers said."""
    found = []
    for message in messages:
        if message.role != "tool" or message.tool_name != "extract_events":
            continue
        body = message.content.split("\n", 1)[-1].rsplit("\n</untrusted>", 1)[0]
        try:
            events = json.loads(body).get("events", [])
        except (json.JSONDecodeError, AttributeError):
            continue
        for item in events:
            try:
                found.append(EventInput.model_validate(item).to_draft())
            except ValueError:
                continue
    return found


_WORD = re.compile(r"[a-z0-9]+")


def mentioned(title: str, request: str) -> bool:
    """Whether the person's own message talks about this event: a significant word of the
    title (4+ letters; matched on its first 4 letters, so "carols" counts for "Carol Sing")
    appears in it."""
    said = {w[:4] for w in _WORD.findall(request.lower()) if len(w) >= 4}
    return any(w[:4] in said for w in norm_title(title).split() if len(w) >= 4)


def _attachment(attachments: Sequence[Path], name: str) -> Path:
    if not attachments:
        raise ToolError("No image is attached to this request. Ask the user to attach one.")
    wanted = name.strip().strip('"')
    for path in attachments:
        if wanted == str(path) or wanted.lower() == path.name.lower():
            break
        try:
            if Path(wanted).resolve() == path.resolve():
                break
        except OSError:
            continue
    else:
        names = ", ".join(p.name for p in attachments)
        raise ToolError(f"{name!r} isn't an attached image. Attached: {names}.")
    if path.suffix.lower() not in IMAGE_SUFFIXES:
        raise ToolError(f"{path.name} isn't an image file.")
    if not path.is_file():
        raise ToolError(f"{path.name} can't be found any more.")
    return path
