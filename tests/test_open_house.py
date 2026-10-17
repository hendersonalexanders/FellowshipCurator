"""Open House Chicago from Block Club's annual guide."""

import logging
from datetime import date
from pathlib import Path

import httpx
import pytest

from fellowship_curator.integrations import blockclub
from fellowship_curator.integrations.base import RunContext
from fellowship_curator.integrations.blockclub import BlockClubChicago
from fellowship_curator.integrations.blockclub.open_house import is_guide, parse_guide
from fellowship_curator.integrations.blockclub.when import dates_mentioned
from fellowship_curator.integrations.http import PoliteClient
from fellowship_curator.runner import fetch_events

FIXTURES = Path(__file__).parent / "fixtures" / "blockclub"
GUIDE = FIXTURES / "open-house-guide-2026.html"
ROUNDUP = FIXTURES / "weekend-2026-09-24.html"
GUIDE_URL = (
    "https://blockclubchicago.org/2026/10/12/"
    "open-house-chicago-2026-the-ultimate-guide-to-exploring-neighborhood-gems/"
)
ROUNDUP_URL = (
    "https://blockclubchicago.org/2026/09/24/"
    "27-things-to-do-in-chicago-this-weekend-hyde-park-jazz-festival-armitage-county-fair-and-more/"
)
MONDAY = date(2026, 10, 12)


def test_guide_becomes_one_all_day_event_per_day() -> None:
    events = parse_guide(GUIDE.read_text("utf-8"))
    assert [(e.external_id, e.start, e.all_day) for e in events] == [
        ("open-house-chicago:2026-10-17", date(2026, 10, 17), True),
        ("open-house-chicago:2026-10-18", date(2026, 10, 18), True),
    ]
    event = events[0]
    assert event.title == "Open House Chicago 2026"
    assert event.cost_text == "Free"
    assert event.url == "http://openhousechicago.org/"


def test_guide_description(tmp_path: Path) -> None:
    summary = parse_guide(GUIDE.read_text("utf-8"))[0].summary
    paragraphs = summary.split("\n\n")
    assert paragraphs[0].startswith("CHICAGO — It’s October once more")
    assert "Kenwood residence. People can also visit" in summary  # <br> kept as a space
    assert "Listen" not in summary  # podcast widget, not article text
    assert "Check out sites by individual neighborhoods" not in summary  # list lead-in
    assert (
        "Neighborhood guides:\n• Albany Park/Irving Park: https://blockclubchicago.org/2026/10/12/"
        in summary
    )
    assert summary.count("\n• ") == 20
    assert summary.endswith(f"Listed by Block Club Chicago: {GUIDE_URL}")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The fest returns this weekend.", [date(2026, 10, 17), date(2026, 10, 18)]),
        ("Sites will be open Saturday and Sunday.", [date(2026, 10, 17), date(2026, 10, 18)]),
        ("Join us Oct. 17-18 at sites citywide.", [date(2026, 10, 17), date(2026, 10, 18)]),
        (
            "Open Friday through Sunday.",
            [date(2026, 10, 16), date(2026, 10, 17), date(2026, 10, 18)],
        ),
        # Explicit dates win over weekday words; history outside the window is ignored.
        (
            "First held Oct. 3. This year: Oct. 17 and 18, Saturday.",
            [date(2026, 10, 17), date(2026, 10, 18)],
        ),
        ("Mark 5 on your calendar, the sun is out.", []),
        ("Nothing about dates here.", []),
    ],
)
def test_dates_mentioned(text: str, expected: list[date]) -> None:
    assert dates_mentioned(text, MONDAY) == expected


@pytest.mark.parametrize(
    ("title", "url", "expected"),
    [
        ("Open House Chicago 2026: The Ultimate Guide", GUIDE_URL, True),
        ("Here’s What To See In Pilsen During Open House Chicago", GUIDE_URL, False),
        ("", GUIDE_URL, True),  # landing page links have no title: go by the slug
        (
            "",
            "https://blockclubchicago.org/2026/10/12/heres-what-to-see-in-austin-during-open-house-chicago/",
            False,
        ),
    ],
)
def test_is_guide(title: str, url: str, expected: bool) -> None:
    assert is_guide(title, url) is expected


# ---- in the Block Club run (fake HTTP; never touches the real site) ------------------------


def _feed(*items: tuple[str, str]) -> str:
    body = "".join(f"<item><title>{t}</title><link>{link}</link></item>" for t, link in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{body}</channel></rss>'


def _run(
    pages: dict[str, str], today: date, monkeypatch: pytest.MonkeyPatch
) -> tuple[list, list[str]]:  # type: ignore[type-arg]
    requested: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if url.endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: *\n")
        return httpx.Response(200, text=pages[url]) if url in pages else httpx.Response(404)

    monkeypatch.setattr(blockclub, "_today", lambda: today)
    client = PoliteClient(transport=httpx.MockTransport(handle), sleep=lambda _s: None)
    ctx = RunContext(client, logging.getLogger("test"), lambda: False, lambda _m: None)
    return fetch_events(BlockClubChicago, ctx), requested


def test_run_adds_open_house_after_roundup(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {
        blockclub.FEED_URL: _feed(
            ("Open House Chicago 2026: The Ultimate Guide", GUIDE_URL),
            ("27 Things To Do In Chicago This Weekend", ROUNDUP_URL),
        ),
        ROUNDUP_URL: ROUNDUP.read_text("utf-8"),
        GUIDE_URL: GUIDE.read_text("utf-8"),
    }
    events, requested = _run(pages, date(2026, 9, 26), monkeypatch)
    assert requested[1:] == [blockclub.FEED_URL, ROUNDUP_URL, GUIDE_URL]
    open_house = [e for e in events if e.external_id.startswith("open-house-chicago:")]
    assert [e.start for e in open_house] == [date(2026, 10, 17), date(2026, 10, 18)]
    assert len(events) == (33 - 4) + 2


def test_run_skips_open_house_days_that_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {
        blockclub.FEED_URL: _feed(("Open House Chicago 2026: The Ultimate Guide", GUIDE_URL)),
        GUIDE_URL: GUIDE.read_text("utf-8"),
        blockclub.LISTING_URL: "<html><title>Things To Do</title></html>",
    }
    events, _requested = _run(pages, date(2026, 10, 18), monkeypatch)  # Sunday
    assert [e.start for e in events] == [date(2026, 10, 18)]


def test_roundup_listing_wins_over_guide(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the weekend roundup lists "Open House Chicago" itself (usually with hours), the
    guide doesn't add a second copy for that day."""
    roundup = (
        ROUNDUP.read_text("utf-8")
        .replace(">Teeny Con</h3>", ">Open House Chicago</h3>")
        .replace("Noon-3 p.m. Sunday", "9 a.m.-5 p.m. Oct. 17")
    )
    assert "Open House Chicago" in roundup
    pages = {
        blockclub.FEED_URL: _feed(
            ("Open House Chicago 2026: The Ultimate Guide", GUIDE_URL),
            ("27 Things To Do In Chicago This Weekend", ROUNDUP_URL),
        ),
        ROUNDUP_URL: roundup,
        GUIDE_URL: GUIDE.read_text("utf-8"),
    }
    events, _requested = _run(pages, date(2026, 9, 26), monkeypatch)
    oct_17 = [e for e in events if e.external_id == "open-house-chicago:2026-10-17"]
    assert len(oct_17) == 1 and not oct_17[0].all_day  # the roundup's timed listing
    assert any(e.external_id == "open-house-chicago:2026-10-18" for e in events)  # guide fills in
