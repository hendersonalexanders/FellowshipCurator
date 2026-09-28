import json
import logging
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from fellowship_curator.integrations import discover, gallagher_way
from fellowship_curator.integrations.base import RunContext
from fellowship_curator.integrations.gallagher_way import DATA_URL, GallagherWay
from fellowship_curator.integrations.gallagher_way.parse import (
    TZ,
    _parse_date,
    markdown_to_text,
    parse_backup,
)
from fellowship_curator.integrations.http import PoliteClient
from fellowship_curator.models import ScrapedEvent
from fellowship_curator.runner import fetch_events

FIXTURE = Path(__file__).parent / "fixtures" / "gallagher_way" / "backup-2026-09-25.json"
TODAY = date(2026, 9, 25)


@pytest.fixture(scope="module")
def data() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(FIXTURE.read_text("utf-8"))
    return loaded


@pytest.fixture(scope="module")
def events(data: dict[str, Any]) -> list[ScrapedEvent]:
    return parse_backup(data, TODAY)


def _by_title(events: list[ScrapedEvent], title: str) -> list[ScrapedEvent]:
    return [e for e in events if e.title == title]


def test_one_event_per_date(events: list[ScrapedEvent]) -> None:
    counts = Counter(e.title for e in events)
    assert counts == {
        "Christkindlmarket Wrigleyville": 41,
        "Yoga": 6,
        "WingOut Chicago": 2,
        "Toyota Movie Nights: Hocus Pocus": 1,
    }
    assert len({e.external_id for e in events}) == len(events)


def test_closures_canceled_and_past_events_skipped(events: list[ScrapedEvent]) -> None:
    titles = {e.title for e in events}
    assert not any("closed" in t.lower() or "canceled" in t.lower() for t in titles)
    assert all((e.start.date() if isinstance(e.start, datetime) else e.start) >= TODAY
               for e in events)


def test_timed_event(events: list[ScrapedEvent]) -> None:
    [movie] = _by_title(events, "Toyota Movie Nights: Hocus Pocus")
    assert movie.start == datetime(2026, 10, 21, 18, tzinfo=TZ)
    assert movie.end == datetime(2026, 10, 21, 22, tzinfo=TZ)
    assert movie.cost_text == "Free"
    assert movie.location.startswith("Gallagher Way, 1060 W. Addison St.")
    assert movie.url == (
        "https://www.gallagherway.com/events/toyota-movie-nights-hocus-pocus-2026/2026-10-21"
    )
    assert movie.summary.startswith("Outdoor Movie: Hocus Pocus\n\nExperience Outdoor Movie Magic!")
    assert "![" not in movie.summary and "ctfassets" not in movie.summary
    assert movie.summary.endswith("Categories: Community Events")


def test_recurring_dates_share_times(events: list[ScrapedEvent]) -> None:
    yoga = _by_title(events, "Yoga")
    assert all(isinstance(e.start, datetime) and e.start.hour == 7 for e in yoga)
    assert yoga[0].url.endswith("/2026-09-29")
    assert yoga[0].external_id.endswith(":2026-09-29")


def test_no_time_means_all_day_and_dollar_badge(events: list[ScrapedEvent]) -> None:
    first, second = _by_title(events, "WingOut Chicago")
    assert (first.start, first.end, first.all_day) == (date(2026, 9, 26), None, True)
    assert second.start == date(2026, 9, 27)
    assert first.cost_text == "Paid – see event page"  # noqa: RUF001


def test_today_filter(data: dict[str, Any]) -> None:
    later = parse_backup(data, date(2026, 9, 27))
    assert [e.start for e in _by_title(later, "WingOut Chicago")] == [date(2026, 9, 27)]


def _event(**fields: Any) -> dict[str, Any]:
    base = {"name": "Thing", "path": "thing", "eventDate": "2026-10-01"}
    return {
        "sys": {"id": "x1", "contentType": {"sys": {"id": "eventDetail"}}},
        "fields": base | fields,
    }


@pytest.mark.parametrize(
    ("fields", "cost"),
    [
        ({"featuredEventAdditionalText": "Sold Out"}, "Sold out"),
        ({"eventBadgeText": "SOLD OUT", "featuredEventAdditionalText": "$"}, "Sold out"),
        ({"featuredEventAdditionalText": "$25"}, "$25"),
        ({}, ""),
    ],
)
def test_cost_variants(fields: dict[str, Any], cost: str) -> None:
    [e] = parse_backup({"items": [_event(**fields)]}, TODAY)
    assert e.cost_text == cost


def test_overnight_and_missing_time_entry() -> None:
    time_entry = {
        "sys": {"id": "t1", "contentType": {"sys": {"id": "eventTime"}}},
        "fields": {"startHour": 20, "startMinute": 0, "endHour": 1, "endMinute": 30},
    }
    link = {"sys": {"type": "Link", "linkType": "Entry", "id": "t1"}}
    [e] = parse_backup({"items": [_event(eventTime=link)], "includes": {"Entry": [time_entry]}},
                       TODAY)
    assert e.end == datetime(2026, 10, 2, 1, 30, tzinfo=TZ)
    missing = {"sys": {"type": "Link", "linkType": "Entry", "id": "nope"}}
    [e] = parse_backup({"items": [_event(eventTime=missing)]}, TODAY)
    assert e.all_day


@pytest.mark.parametrize(
    ("value", "expected"),
    [("2026-10-01", date(2026, 10, 1)), ("10-01-2026", date(2026, 10, 1)),
     ("02-24-24", date(2024, 2, 24)), ("soon", None)],
)
def test_parse_date(value: str, expected: date | None) -> None:
    assert _parse_date(value) == expected


def test_markdown_to_text() -> None:
    md = (
        "![img](//images.ctfassets.net/x.png)\n\n# Big **News**\n\n"
        "Get [tickets](https://t.example/buy) or see the [FAQ](/faq).\n\n"
        "- one\n- _two_\n\n<br>"
    )
    assert markdown_to_text(md) == (
        "Big News\n\n"
        "Get tickets (https://t.example/buy) or see the FAQ (https://www.gallagherway.com/faq).\n\n"
        "• one\n• two"
    )


def test_fetch_uses_one_request(monkeypatch: pytest.MonkeyPatch) -> None:
    requested: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\n")
        return httpx.Response(200, content=FIXTURE.read_bytes())

    monkeypatch.setattr(gallagher_way, "_today", lambda: TODAY)
    client = PoliteClient(transport=httpx.MockTransport(handle), sleep=lambda _s: None)
    ctx = RunContext(client, logging.getLogger("test"), lambda: False, lambda _m: None)
    events = fetch_events(GallagherWay, ctx)
    assert requested == ["https://www.gallagherway.com/robots.txt", DATA_URL]
    assert len(events) == 50


def test_registered() -> None:
    assert discover()["gallagher_way"] is GallagherWay
