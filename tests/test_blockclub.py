import logging
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from fellowship_curator.integrations import blockclub, discover
from fellowship_curator.integrations.base import RunContext
from fellowship_curator.integrations.blockclub import BlockClubChicago, article_links
from fellowship_curator.integrations.blockclub.article import TZ, parse_article
from fellowship_curator.integrations.blockclub.when import Occurrence, parse_when
from fellowship_curator.integrations.http import PoliteClient
from fellowship_curator.runner import fetch_events

FIXTURE = Path(__file__).parent / "fixtures" / "blockclub" / "weekend-2026-09-24.html"
PUBLISHED = date(2026, 9, 24)  # a Thursday
FRI, SAT, SUN = date(2026, 9, 25), date(2026, 9, 26), date(2026, 9, 27)


# ---- when-line grammar ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("7 p.m. Friday", [Occurrence((FRI,), time(19))]),
        ("6:30-8 p.m. Friday", [Occurrence((FRI,), time(18, 30), time(20))]),
        ("12:30-10 p.m. Saturday", [Occurrence((SAT,), time(12, 30), time(22))]),
        ("11-2 p.m. Saturday", [Occurrence((SAT,), time(11), time(14))]),
        ("11 a.m.-Noon Saturday", [Occurrence((SAT,), time(11), time(12))]),
        ("Noon-6 p.m. Saturday", [Occurrence((SAT,), time(12), time(18))]),
        ("9:30 a.m. to 1:30 p.m. Sunday", [Occurrence((SUN,), time(9, 30), time(13, 30))]),
        ("10 a.m.-5 p.m. Saturday-Sunday", [Occurrence((SAT, SUN), time(10), time(17))]),
        ("Friday-Sunday", [Occurrence((FRI, SAT, SUN))]),
        ("Friday through Sunday", [Occurrence((FRI, SAT, SUN))]),
        ("Saturday and Sunday", [Occurrence((SAT, SUN))]),
        ("8 p.m.-2 a.m. Saturday", [Occurrence((SAT,), time(20), time(2))]),
        ("Thursday", [Occurrence((PUBLISHED,))]),
        ("7 p.m. Oct. 3", [Occurrence((date(2026, 10, 3),), time(19))]),
        ("Sept. 26-Sept. 27", [Occurrence((SAT, SUN))]),
        (
            "5-10 p.m. Friday, noon-10 p.m. Saturday, noon-7 p.m. Sunday",
            [
                Occurrence((FRI,), time(17), time(22)),
                Occurrence((SAT,), time(12), time(22)),
                Occurrence((SUN,), time(12), time(19)),
            ],
        ),
    ],
)
def test_parse_when(text: str, expected: list[Occurrence]) -> None:
    assert parse_when(text, PUBLISHED) == expected


def test_overnight_flag() -> None:
    [occ] = parse_when("8 p.m.-2 a.m. Saturday", PUBLISHED)
    assert occ.ends_next_day


def test_section_day_fills_missing_day() -> None:
    assert parse_when("7 p.m.", PUBLISHED, section_day=SAT) == [Occurrence((SAT,), time(19))]


@pytest.mark.parametrize("text", ["Doors open early", "7 Friday", "Ongoing", ""])
def test_unparseable_when(text: str) -> None:
    assert parse_when(text, PUBLISHED) == []


def test_december_article_listing_january() -> None:
    [occ] = parse_when("Jan. 2", date(2026, 12, 30))
    assert occ.days == (date(2027, 1, 2),)


# ---- article fixture ------------------------------------------------------------------


@pytest.fixture(scope="module")
def events() -> dict[str, object]:
    return {e.external_id: e for e in parse_article(FIXTURE.read_text("utf-8"))}


def test_fixture_event_count(events: dict[str, object]) -> None:
    # 27 listings; 3 are one-per-day repeats of multi-day events with times (+2 +1 +1 +1 +1).
    assert len(events) == 33


def test_multi_day_different_hours(events: dict) -> None:  # type: ignore[type-arg]
    fri = events["st-alphonsus-oktoberfest:2026-09-25"]
    sun = events["st-alphonsus-oktoberfest:2026-09-27"]
    assert (fri.start, fri.end) == (
        datetime(2026, 9, 25, 17, tzinfo=TZ), datetime(2026, 9, 25, 22, tzinfo=TZ)
    )
    assert (sun.start, sun.end) == (
        datetime(2026, 9, 27, 12, tzinfo=TZ), datetime(2026, 9, 27, 19, tzinfo=TZ)
    )
    assert (fri.cost_min, fri.cost_max) == (Decimal(5), Decimal(10))
    assert fri.location == "St. Alphonsus Church, 1429 W. Wellington Ave., Lakeview, Chicago, IL"
    assert fri.url == "https://chicagoevents.com/event/oktoberfest-chicago/"
    assert fri.summary.startswith("Oktoberfest celebrations continue")
    assert "Listed by Block Club Chicago: https://blockclubchicago.org/2026/09/24/" in fri.summary


def test_all_day_span(events: dict) -> None:  # type: ignore[type-arg]
    e = events["andersonville-arts-weekend:2026-09-25"]
    assert (e.start, e.end, e.all_day) == (FRI, SUN, True)
    assert e.cost_text == ""


def test_start_time_only_has_no_end(events: dict) -> None:  # type: ignore[type-arg]
    e = events["fastlane-house-music-dance-party:2026-09-25"]
    assert e.start == datetime(2026, 9, 25, 19, tzinfo=TZ)
    assert e.end is None


def test_free_events_and_tracking_params(events: dict) -> None:  # type: ignore[type-arg]
    e = events["rhythm-roll-open-mic:2026-09-26"]
    assert e.cost_text == "This is a free event."
    assert (e.cost_min, e.cost_max) == (Decimal(0), Decimal(0))
    assert e.url == "https://www.eventnoire.com/events/rhythm-roll-open-mic"


def test_free_mentioned_only_in_link_sentence(events: dict) -> None:  # type: ignore[type-arg]
    assert events["jefferson-park-sunday-market:2026-09-27"].cost_text == "Free"


def test_trailing_separator_ignored(events: dict) -> None:  # type: ignore[type-arg]
    e = events["avondale-harvest-heritage-festival:2026-09-27"]
    assert e.cost_text == "This is a free event."
    assert "____" not in e.summary


def test_curly_apostrophe_title_slug(events: dict) -> None:  # type: ignore[type-arg]
    assert "garden-apartment-opening-reception:2026-09-27" in events


# ---- fetch flow (fake HTTP; never touches the real site) -------------------------------

ARTICLE_URL = (
    "https://blockclubchicago.org/2026/09/24/"
    "27-things-to-do-in-chicago-this-weekend-hyde-park-jazz-festival-armitage-county-fair-and-more/"
)
LISTING = f"""<html><body>
  <a href="{ARTICLE_URL}">This weekend</a>
  <a href="https://blockclubchicago.org/2026/09/17/21-things-to-do-in-chicago-this-weekend/">Last</a>
  <a href="https://blockclubchicago.org/2026/09/10/15-things-to-do-in-chicago-this-weekend/">Old</a>
  <a href="https://blockclubchicago.org/2026/09/23/some-other-story/">Not a roundup</a>
</body></html>"""


def _run(pages: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> tuple[list, list[str]]:  # type: ignore[type-arg]
    requested: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if url.endswith("/robots.txt"):
            return httpx.Response(200, text="User-agent: ClaudeBot\nDisallow: /\n")
        return httpx.Response(200, text=pages[url]) if url in pages else httpx.Response(404)

    monkeypatch.setattr(blockclub, "_today", lambda: date(2026, 9, 26))
    client = PoliteClient(transport=httpx.MockTransport(handle), sleep=lambda _s: None)
    ctx = RunContext(client, logging.getLogger("test"), lambda: False, lambda _m: None)
    return fetch_events(BlockClubChicago, ctx), requested


def test_fetch_when_page_is_an_article(monkeypatch: pytest.MonkeyPatch) -> None:
    events, requested = _run({blockclub.LISTING_URL: FIXTURE.read_text("utf-8")}, monkeypatch)
    assert requested == ["https://blockclubchicago.org/robots.txt", blockclub.LISTING_URL]
    # Friday-only events are in the past on Saturday; the Fri-Sun span is still current.
    ids = {e.external_id for e in events}
    assert "the-interview-show-with-mark-bazer:2026-09-25" not in ids
    assert "andersonville-arts-weekend:2026-09-25" in ids
    assert len(events) == 33 - 4


def test_fetch_when_page_is_a_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {blockclub.LISTING_URL: LISTING, ARTICLE_URL: FIXTURE.read_text("utf-8")}
    events, requested = _run(pages, monkeypatch)
    # Newest two roundups only; the non-roundup and the third-oldest are never requested.
    assert requested[1:] == [
        blockclub.LISTING_URL,
        ARTICLE_URL,
        "https://blockclubchicago.org/2026/09/17/21-things-to-do-in-chicago-this-weekend/",
    ]
    assert len(events) == 33 - 4  # the 09/17 article 404s: skipped, the run still succeeds


ARTICLE_PATH = ARTICLE_URL.removeprefix("https://blockclubchicago.org")
LANDING = f"""<html><head><title>Things To Do</title></head><body>
  <div class="entry-content">
    <h3>This weekend</h3><p><a href="{ARTICLE_PATH}">27 things</a></p>
    <h3>Fall guide</h3><p><a href="/2026/09/01/fall-festival-guide/">Guide</a></p>
  </div>
</body></html>"""


def test_landing_page_with_h3s_is_not_mistaken_for_an_article(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression: the real landing page has h3s in .entry-content but no publish date.
    pages = {blockclub.LISTING_URL: LANDING, ARTICLE_URL: FIXTURE.read_text("utf-8")}
    events, requested = _run(pages, monkeypatch)
    assert requested[1:] == [blockclub.LISTING_URL, ARTICLE_URL]  # relative link resolved
    assert len(events) == 33 - 4


def test_meta_refresh_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    refresh = f'<html><head><meta http-equiv="Refresh" content="0; url={ARTICLE_URL}"></head>'
    pages = {blockclub.LISTING_URL: refresh, ARTICLE_URL: FIXTURE.read_text("utf-8")}
    events, requested = _run(pages, monkeypatch)
    assert requested[1:] == [blockclub.LISTING_URL, ARTICLE_URL]
    assert len(events) == 33 - 4


def test_article_links_newest_first() -> None:
    assert article_links(LISTING) == [
        ARTICLE_URL,
        "https://blockclubchicago.org/2026/09/17/21-things-to-do-in-chicago-this-weekend/",
        "https://blockclubchicago.org/2026/09/10/15-things-to-do-in-chicago-this-weekend/",
    ]


def test_registered() -> None:
    assert discover()["blockclub_chicago"] is BlockClubChicago
