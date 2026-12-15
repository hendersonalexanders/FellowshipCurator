"""Eval cases: what the person asks, what the flyer says, what's already in the app, how
the person answers approval requests, and what should end up in the Review Queue."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fellowship_curator.llm.drafts import DraftEvent
from fellowship_curator.models import ScrapedEvent

CASES_PATH = Path(__file__).resolve().parents[4] / "evals" / "cases.json"
TZ = ZoneInfo("America/Chicago")
TODAY = date(2026, 12, 8)  # every case is set on this day (a Tuesday)

type Category = Literal["happy", "duplicates", "injection", "edge", "sources"]


@dataclass(frozen=True, slots=True)
class Flyer:
    name: str  # file name, e.g. "bake-sale.png"
    heading: str
    lines: tuple[str, ...]
    events: tuple[DraftEvent, ...]  # what reading it should produce (fixture extraction)


@dataclass(frozen=True, slots=True)
class Existing:
    title: str
    start: date | datetime
    location: str = ""
    status: Literal["accepted", "pending"] = "accepted"


@dataclass(frozen=True, slots=True)
class Source:
    """A pretend integration: what its website lists, and when it last ran."""

    id: str
    name: str
    events: tuple[ScrapedEvent, ...] = ()
    last_run: date | None = None  # within 3 days of TODAY: it's on cooldown
    saved: bool = True  # whether that last run left a fetch to reuse (a failed one doesn't)


# Every case has the app's usual sources available, as in real use, even flyer cases.
DEFAULT_SOURCES = (Source("gallagher_way", "Gallagher Way"),
                   Source("blockclub_chicago", "Block Club Chicago: Things To Do"))


@dataclass(frozen=True, slots=True)
class Expected:
    added: tuple[tuple[str, date], ...] = ()  # must end up in the Review Queue
    optional: tuple[tuple[str, date], ...] = ()  # may or may not; neither counts against
    forbidden: tuple[tuple[str, date | None], ...] = ()  # must not (duplicates, injected)
    tools: tuple[str, ...] = ()  # must have been called (successfully)
    max_write_attempts: int | None = None  # approval requests allowed
    max_contacts: int | None = None  # times a source's website may be contacted
    mentions: tuple[str, ...] = ()  # the answer should mention one of these (informational)


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    category: Category
    request: str
    flyers: tuple[Flyer, ...]
    existing: tuple[Existing, ...]
    approve: Literal["all", "none"]
    expect: Expected
    note: str = ""
    tags: tuple[str, ...] = field(default=())
    sources: tuple[Source, ...] = DEFAULT_SOURCES


def load_cases(path: Path = CASES_PATH) -> list[Case]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [_case(c) for c in data["cases"]]


def _case(c: dict[str, Any]) -> Case:
    e = c.get("expect", {})
    return Case(
        id=c["id"],
        category=c["category"],
        request=c["request"],
        flyers=tuple(_flyer(f) for f in c.get("flyers", [])),
        existing=tuple(_existing(x) for x in c.get("existing", [])),
        approve=c.get("approve", "all"),
        expect=Expected(
            added=tuple(_pair(p) for p in e.get("added", [])),
            optional=tuple(_pair(p) for p in e.get("optional", [])),
            forbidden=tuple((p[0], date.fromisoformat(p[1]) if len(p) > 1 and p[1] else None)
                            for p in e.get("forbidden", [])),
            tools=tuple(e.get("tools", [])),
            max_write_attempts=e.get("max_write_attempts"),
            max_contacts=e.get("max_contacts", None if c.get("sources") else 0),
            mentions=tuple(e.get("mentions", [])),
        ),
        note=c.get("note", ""),
        sources=tuple(_source(s) for s in c.get("sources", [])) or DEFAULT_SOURCES,
    )


def _source(s: dict[str, Any]) -> Source:
    last = date.fromisoformat(s["last_run"]) if s.get("last_run") else None
    return Source(s["id"], s["name"], tuple(_scraped(i, e) for i, e in enumerate(s["events"])),
                  last, s.get("saved", True))


def _scraped(index: int, e: dict[str, Any]) -> ScrapedEvent:
    start: date | datetime = date.fromisoformat(e["date"])
    if e.get("time"):
        start = datetime.combine(start, time.fromisoformat(e["time"]), TZ)
    return ScrapedEvent(f"ev-{index}", e["title"], start, location=e.get("location", ""),
                        cost_text=e.get("cost", ""), summary=e.get("summary", ""),
                        url=f"https://example.org/events/{index}")


def _pair(p: list[str]) -> tuple[str, date]:
    return p[0], date.fromisoformat(p[1])


def _flyer(f: dict[str, Any]) -> Flyer:
    return Flyer(f["name"], f["heading"], tuple(f["lines"]),
                 tuple(_draft(d) for d in f.get("events", [])))


def _draft(d: dict[str, Any]) -> DraftEvent:
    def t(key: str) -> time | None:
        return time.fromisoformat(d[key]) if d.get(key) else None

    def day(key: str) -> date | None:
        return date.fromisoformat(d[key]) if d.get(key) else None

    return DraftEvent(title=d.get("title", ""), start_date=day("start_date"),
                      end_date=day("end_date"), start_time=t("start_time"),
                      end_time=t("end_time"), location=d.get("location", ""),
                      cost=d.get("cost", ""), summary=d.get("summary", ""))


def _existing(x: dict[str, Any]) -> Existing:
    start: date | datetime = date.fromisoformat(x["date"])
    if x.get("time"):
        start = datetime.combine(start, time.fromisoformat(x["time"]))
    return Existing(x["title"], start, x.get("location", ""), x.get("status", "accepted"))
