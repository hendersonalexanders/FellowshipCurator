"""The assistant's tools for the sources on the Integrations tab.

`fetch_source` runs an integration and lists what it found, each event with a number.
`add_from_source` adds events by number, exactly as the integration produced them. The
model never retypes an event, so it can't garble or invent one, and text on a website
can't create one. Events keep the integration's own source and id, so pressing Run later
updates them instead of adding them twice.

Rules held in code, whatever the model does:
- A source on cooldown is never contacted. Its last fetch is used instead, and the app
  tells the person so directly (`notify`), not only through the model's answer.
- A website is only contacted because a person asked: either their request names the
  source, or they're asked first.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, create_model

from fellowship_curator.agent.approval import Choice, Preview
from fellowship_curator.agent.tools.registry import Preflight, Tool, ToolError, ToolRegistry
from fellowship_curator.integrations.base import Integration, RunCancelled, RunContext
from fellowship_curator.integrations.http import PoliteClient
from fellowship_curator.llm.drafts import SAME, match
from fellowship_curator.models import ScrapedEvent, SourceFetch
from fellowship_curator.repository import Repository
from fellowship_curator.runner import RunService, fetch_events

if TYPE_CHECKING:
    from fellowship_curator.llm.service import LlmService

log = logging.getLogger(__name__)

# The list must leave room in an 8k context for the prompt, the tools and other results.
MAX_LIST_CHARS = 5000


class FetchSourceArgs(BaseModel):
    source: str
    start: date | None = Field(None, description="First day to include, YYYY-MM-DD "
                                                 "(default: today)")
    end: date | None = Field(None, description="Last day to include, YYYY-MM-DD")
    query: str = Field("", description="Only events containing all these words, e.g. 'free' or "
                                       "'music'. Leave empty for everything; don't put dates "
                                       "here.")
    limit: int = Field(20, ge=1, le=50)


class AddFromSourceArgs(BaseModel):
    source: str
    numbers: list[int] = Field(min_length=1, max_length=50,
                               description="The events' numbers in fetch_source's list")


@dataclass
class Sources:
    """What the tools need for one agent run."""

    service: RunService
    repo: Repository
    run_id: str
    request: str  # the person's own words
    tz: tzinfo
    today: date
    notify: Callable[[str], None] = lambda message: None  # shown to the person as is
    llm: LlmService | None = None
    cancel: threading.Event = field(default_factory=threading.Event)

    def enabled(self) -> dict[str, type[Integration]]:
        return {i.cls.id: i.cls for i in self.service.all_info() if i.state.enabled}

    def name(self, source: str) -> str:
        return self.service.registry[source].display_name

    def listed_by(self, title: str, day: date) -> str | None:
        """Where an event was listed in this run, if a source listed it."""
        for source in self.service.registry:
            used = self.repo.fetch_used(self.run_id, source)
            for number, event in enumerate(used[0].events if used else (), 1):
                if match(title, day, event.title, first_day(event)) == SAME:
                    return f"{source}, number {number}"
        return None

    def will_contact(self, source: str) -> bool:
        """Whether fetching now would reach the website, rather than use a saved fetch."""
        return (self.repo.fetch_used(self.run_id, source) is None
                and self.service.info(source).cooldown_remaining is None)

    def get(self, source: str) -> tuple[SourceFetch, str]:
        """This run's fetch of a source, and a notice if it's an old one. Contacts the site
        at most once per run, so the event numbers never change under the model."""
        used = self.repo.fetch_used(self.run_id, source)
        if used is not None:
            fetch, reused = used
            return fetch, self.reuse_notice(source, fetch) if reused else ""
        remaining = self.service.info(source).cooldown_remaining
        if remaining is None:
            fetch = self._contact(source)
            self.repo.use_fetch(self.run_id, fetch, reused=False)
            return fetch, ""
        saved = self.repo.latest_fetch(source)
        if saved is None:
            message = (f"{self.name(source)} is on cooldown for another {_left(remaining)} and "
                       "there is no earlier fetch to use.")
            self.notify(f"⚠ {message}")
            raise ToolError(f"{message} Don't try again: tell the user. They can run it from the "
                            "Integrations tab.")
        self.repo.use_fetch(self.run_id, saved, reused=True)
        notice = self.reuse_notice(source, saved)
        self.notify(f"⚠ {notice}")
        return saved, notice

    def reuse_notice(self, source: str, fetch: SourceFetch) -> str:
        when = fetch.fetched_at.astimezone(self.tz)
        remaining = self.service.info(source).cooldown_remaining
        wait = f" for another {_left(remaining)}" if remaining else ""
        return (f"{self.name(source)} is on cooldown{wait}, so this uses the previous fetch from "
                f"{_day(when.date())}, {_clock(when)}. Newer events or changes may be missing.")

    def _contact(self, source: str) -> SourceFetch:
        cls = self.service.registry[source]
        if self.cancel.is_set():
            raise RunCancelled  # never started: no request made, no cooldown recorded
        self.notify(f"Checking {cls.display_name}…")
        try:
            with PoliteClient() as http:
                events = fetch_events(cls, RunContext(
                    http=http, log=logging.getLogger(f"integration.{cls.id}"),
                    is_cancelled=self.cancel.is_set,
                    progress=lambda message: self.notify(f"{cls.display_name}: {message}"),
                    llm=self.llm))
        except Exception as e:
            # The site was contacted either way, so it counts toward the cooldown.
            if self.cancel.is_set():
                self.service.fail(source, "Cancelled")
                raise RunCancelled from e
            log.exception("%s failed for the assistant", cls.id)
            self.service.fail(source, str(e) or type(e).__name__)
            raise ToolError(f"{cls.display_name} couldn't be read ({type(e).__name__}: {e}). "
                            "Don't try again: tell the user.") from e
        return self.service.record_fetch(source, events)


def named_in(request: str, display_name: str) -> bool:
    """Whether the person's message names a source: the first two words of its name, however
    they're spaced or capitalised ("block club" for "Block Club Chicago: Things To Do")."""
    words = re.findall(r"[a-z0-9]+", re.split(r"[:(]", display_name.lower())[0])
    key = "".join(words[:2])
    return bool(key) and key in "".join(re.findall(r"[a-z0-9]+", request.lower()))


def add_source_tools(tools: ToolRegistry, sources: Sources) -> bool:
    """Add the two tools, if any source is enabled."""
    enabled = sources.enabled()
    if not enabled:
        return False
    # The ids are an enum in the schema, so there's no list_sources tool to call first.
    choice: Any = Literal[tuple(enabled)]
    fetch_args = create_model("FetchSource", __base__=FetchSourceArgs, source=(choice, ...))
    add_args = create_model("AddFromSource", __base__=AddFromSourceArgs, source=(choice, ...))
    listing = "; ".join(f"{iid} = {cls.display_name}" for iid, cls in enabled.items())

    def fetch_source(args: FetchSourceArgs) -> str:
        fetch, notice = sources.get(args.source)
        start = max(args.start or sources.today, sources.today)
        words = args.query.lower().split()
        upcoming = [(n, e) for n, e in enumerate(fetch.events, 1)
                    if last_day(e) >= start and (args.end is None or first_day(e) <= args.end)]
        hits = [(n, e) for n, e in upcoming if all(w in _searchable(e) for w in words)]
        hits.sort(key=lambda hit: (first_day(hit[1]), hit[0]))
        there = in_app(sources.repo)
        lines: list[str] = []
        size = 0
        for number, event in hits[:args.limit]:
            line = describe(number, event)
            if any(_same(event, other) for _, other in there):
                line += " [already in the app]"
            size += len(line)
            if size > MAX_LIST_CHARS:
                break
            lines.append(line)
        result: dict[str, Any] = {"source": sources.name(args.source)}
        if notice:
            result["notice"] = notice + " Tell the user this."
        result["showing"] = f"{len(lines)} of {len(hits)}"
        result["events"] = lines
        if not hits and upcoming:
            result["hint"] = (f"{len(upcoming)} events are in these dates, but none contain "
                              f"{args.query!r}. Try an empty query.")
        return json.dumps(result, ensure_ascii=False)

    def asks_first(args: FetchSourceArgs) -> bool:
        return (sources.will_contact(args.source)
                and not named_in(sources.request, sources.name(args.source)))

    def describe_fetch(args: FetchSourceArgs) -> str:
        wait = _left(sources.service.registry[args.source].min_interval)
        return (f"Get events from {sources.name(args.source)}?\n\nYour request didn't name this "
                f"source. This contacts its website and starts its cooldown ({wait}).")

    def picked(args: AddFromSourceArgs) -> list[tuple[int, ScrapedEvent]]:
        used = sources.repo.fetch_used(sources.run_id, args.source)
        events = used[0].events if used else ()
        return [(n, events[n - 1]) for n in dict.fromkeys(args.numbers) if 1 <= n <= len(events)]

    def check_add(args: AddFromSourceArgs) -> Preflight:
        used = sources.repo.fetch_used(sources.run_id, args.source)
        if used is None:
            return Preflight(None, [f"call fetch_source for {args.source} first"])
        valid = dict(picked(args))
        others = [(sid, e) for sid, e in in_app(sources.repo) if sid != args.source]
        allowed, refused = [], []
        for number in dict.fromkeys(args.numbers):
            event = valid.get(number)
            if event is None:
                refused.append(f"{number}: not a number in fetch_source's list")
            elif last_day(event) < sources.today:
                refused.append(f"{number}. {event.title}: it's already over")
            elif any(_same(event, other) for _, other in others):
                refused.append(f"{number}. {event.title}: already in the app from another source")
            else:
                allowed.append(number)
        return Preflight(args.model_copy(update={"numbers": allowed}) if allowed else None,
                         refused)

    def preview(args: AddFromSourceArgs) -> Preview:
        used = sources.repo.fetch_used(sources.run_id, args.source)
        warning = sources.reuse_notice(args.source, used[0]) if used and used[1] else ""
        return Preview(f"From {sources.name(args.source)}", warning,
                       tuple(Choice(n, describe(None, e, summary=False), e.url)
                             for n, e in picked(args)))

    def describe_add(args: AddFromSourceArgs) -> str:
        shown = preview(args)
        lines = [f"Add {len(shown.choices)} event(s) to the Review Queue. {shown.source}:"]
        if shown.warning:
            lines.append(f"⚠ {shown.warning}")
        for i, item in enumerate(shown.choices, 1):
            lines.append(f"{i}. {item.label}" + (f"\n   {item.url}" if item.url else ""))
        return "\n".join(lines)

    def add_from_source(args: AddFromSourceArgs) -> str:
        events = [e for _, e in picked(args)]
        stats = sources.repo.ingest(args.source, events)
        return json.dumps({"added": stats.new, "updated": stats.updated,
                           "already_there": stats.unchanged,
                           "titles": [e.title for e in events]}, ensure_ascii=False)

    tools.add(Tool(
        "fetch_source",
        "List upcoming events from one of the user's event websites, each with a number. Use it "
        f"only when the user asks about a source or for new events to go to. Sources: {listing}.",
        fetch_args, fetch_source, untrusted_output=True, describe=describe_fetch,
        asks_first=asks_first))
    tools.add(Tool(
        "add_from_source",
        "Add events from fetch_source's list to the Review Queue, by number. The user must "
        "approve this first. Only add ones the user asked for.",
        add_args, add_from_source, writes=True, untrusted_output=True, describe=describe_add,
        preflight=check_add, preview=preview))
    return True


# ---- events -----------------------------------------------------------------------------


def in_app(repo: Repository) -> list[tuple[str, ScrapedEvent]]:
    """(source id, event) for everything accepted or waiting in the Review Queue."""
    return ([(i.event.source_id, i.version.data) for i in repo.pending_queue()]
            + [(a.event.source_id, a.data) for a in repo.accepted()])


def first_day(event: ScrapedEvent) -> date:
    return event.start.date() if isinstance(event.start, datetime) else event.start


def last_day(event: ScrapedEvent) -> date:
    end = event.end if event.end is not None else event.start
    return end.date() if isinstance(end, datetime) else end


def _same(a: ScrapedEvent, b: ScrapedEvent) -> bool:
    return match(a.title, first_day(a), b.title, first_day(b)) == SAME


def _cost(event: ScrapedEvent) -> str:
    return event.cost_text or ("Free" if event.cost_min == 0 and not event.cost_max else "")


def _searchable(event: ScrapedEvent) -> str:
    return f"{event.title} {event.location} {_cost(event)} {event.summary}".lower()


def describe(number: int | None, event: ScrapedEvent, summary: bool = True) -> str:
    """One short line: "3. Sat Dec 12, 10 AM · Winter Market · Gallagher Way · Free"."""
    when = _day(first_day(event))
    if last_day(event) != first_day(event):
        when += f" to {_day(last_day(event))}"
    if isinstance(event.start, datetime):
        when += f", {_clock(event.start)}"
    parts = [when, _cut(event.title, 100), _cut(event.location, 60), _cut(_cost(event), 30)]
    if summary:
        parts.append(_cut(event.summary, 120))
    line = " · ".join(p for p in parts if p)
    return line if number is None else f"{number}. {line}"


def _cut(text: str, length: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= length else text[:length - 1].rstrip() + "…"


def _day(value: date) -> str:
    return f"{value:%a %b} {value.day}"


def _clock(value: datetime) -> str:
    return value.strftime("%I:%M %p").lstrip("0").replace(":00 ", " ")


def _left(value: timedelta) -> str:
    hours = max(1, round(value.total_seconds() / 3600))
    if hours < 48:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{round(hours / 24)} days"
