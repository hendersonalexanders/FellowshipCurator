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
        # Oct 2026 roundup: "Through Oct. 25" = already running, until that day.
        ("Through Sept. 27", [Occurrence((PUBLISHED, FRI, SAT, SUN))]),
        (
            "Noon-5 p.m. through Sunday",
            [Occurrence((PUBLISHED, FRI, SAT, SUN), time(12), time(17))],
        ),
        # Oct 2026 roundup: a time with no day borrows the next segment's day.
        (
            "7:30 p.m. Friday, 3 p.m., 7 p.m. Saturday, 3 p.m. Sunday",
            [
                Occurrence((FRI,), time(19, 30)),
                Occurrence((SAT,), time(15)),
                Occurrence((SAT,), time(19)),
                Occurrence((SUN,), time(15)),
            ],
        ),
        (
            "Noon-5 p.m. Saturday, 1-4 p.m.",
            [  # nothing after: borrow from before
                Occurrence((SAT,), time(12), time(17)),
                Occurrence((SAT,), time(13), time(16)),
            ],
        ),
        ("Sept. 26-27", [Occurrence((SAT, SUN))]),  # bare day borrows the month
        ("Sept. 30-2", [Occurrence((date(2026, 9, 30), date(2026, 10, 1), date(2026, 10, 2)))]),
        ("Sept. 26 and 28", [Occurrence((SAT, date(2026, 9, 28)))]),
        ("7 p.m. Sept. 26-27", [Occurrence((SAT, SUN), time(19))]),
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
        datetime(2026, 9, 25, 17, tzinfo=TZ),
        datetime(2026, 9, 25, 22, tzinfo=TZ),
    )
    assert (sun.start, sun.end) == (
        datetime(2026, 9, 27, 12, tzinfo=TZ),
        datetime(2026, 9, 27, 19, tzinfo=TZ),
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
    # No feed in this fake site (404), so the landing page is used.
    assert requested == [
        "https://blockclubchicago.org/robots.txt",
        blockclub.FEED_URL,
        blockclub.SITE_FEED_URL,
        blockclub.LISTING_URL,
    ]
    # Friday-only events are in the past on Saturday; the Fri-Sun span is still current.
    ids = {e.external_id for e in events}
    assert "the-interview-show-with-mark-bazer:2026-09-25" not in ids
    assert "andersonville-arts-weekend:2026-09-25" in ids
    assert len(events) == 33 - 4


def test_fetch_when_page_is_a_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {blockclub.LISTING_URL: LISTING, ARTICLE_URL: FIXTURE.read_text("utf-8")}
    events, requested = _run(pages, monkeypatch)
    # Newest two roundups only; the non-roundup and the third-oldest are never requested.
    assert requested[2:] == [
        blockclub.SITE_FEED_URL,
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
    assert requested[2:] == [
        blockclub.SITE_FEED_URL,
        blockclub.LISTING_URL,
        ARTICLE_URL,
    ]  # relative link resolved
    assert len(events) == 33 - 4


def test_meta_refresh_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    refresh = f'<html><head><meta http-equiv="Refresh" content="0; url={ARTICLE_URL}"></head>'
    pages = {blockclub.LISTING_URL: refresh, ARTICLE_URL: FIXTURE.read_text("utf-8")}
    events, requested = _run(pages, monkeypatch)
    assert requested[2:] == [blockclub.SITE_FEED_URL, blockclub.LISTING_URL, ARTICLE_URL]
    assert len(events) == 33 - 4


def _feed(*links: str) -> str:
    items = "".join(f"<item><title>t</title><link>{link}</link></item>" for link in links)
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{items}</channel></rss>'


OPEN_HOUSE = [
    f"https://blockclubchicago.org/2026/09/25/open-house-guide-part-{n}/" for n in range(10)
]


def test_feed_is_preferred_over_landing_page(monkeypatch: pytest.MonkeyPatch) -> None:
    older = "https://blockclubchicago.org/2026/09/17/21-things-to-do-in-chicago-this-weekend/"
    pages = {
        blockclub.FEED_URL: _feed(OPEN_HOUSE[0], older, ARTICLE_URL),
        ARTICLE_URL: FIXTURE.read_text("utf-8"),
    }
    events, requested = _run(pages, monkeypatch)
    # Newest roundups first; the landing page is never needed.
    assert requested[1:] == [blockclub.FEED_URL, ARTICLE_URL, older]
    assert len(events) == 33 - 4


def test_feed_second_page_when_roundups_are_crowded_out(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {
        blockclub.FEED_URL: _feed(*OPEN_HOUSE),
        f"{blockclub.FEED_URL}?paged=2": _feed(ARTICLE_URL),
        ARTICLE_URL: FIXTURE.read_text("utf-8"),
    }
    events, requested = _run(pages, monkeypatch)
    assert requested[1:] == [blockclub.FEED_URL, f"{blockclub.FEED_URL}?paged=2", ARTICLE_URL]
    assert len(events) == 33 - 4


def test_feed_keeps_paging_past_a_burst_of_guides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (Oct 2026): 20+ Open House guides filled the first two feed pages."""
    page = lambda n: f"{blockclub.FEED_URL}?paged={n}"  # noqa: E731
    pages = {
        blockclub.FEED_URL: _feed(*OPEN_HOUSE),
        page(2): _feed(*OPEN_HOUSE),
        page(3): _feed(*OPEN_HOUSE),
        page(4): _feed(OPEN_HOUSE[0], ARTICLE_URL),
        ARTICLE_URL: FIXTURE.read_text("utf-8"),
    }
    events, requested = _run(pages, monkeypatch)
    assert requested[1:] == [blockclub.FEED_URL, page(2), page(3), page(4), ARTICLE_URL]
    assert len(events) == 33 - 4


def test_feed_paging_stops_at_stale_posts(monkeypatch: pytest.MonkeyPatch) -> None:
    stale = [f"https://blockclubchicago.org/2026/08/0{n}/old-story-{n}/" for n in range(1, 4)]
    pages = {
        blockclub.FEED_URL: _feed(*stale),
        blockclub.LISTING_URL: LANDING,
        ARTICLE_URL: FIXTURE.read_text("utf-8"),
    }
    _events, requested = _run(pages, monkeypatch)
    # Posts from August can't hold a current roundup: no page 2, straight to the fallback.
    assert requested[1:] == [
        blockclub.FEED_URL,
        blockclub.SITE_FEED_URL,
        blockclub.LISTING_URL,
        ARTICLE_URL,
    ]


def test_feed_paging_stops_at_the_end_of_the_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {
        blockclub.FEED_URL: _feed(*OPEN_HOUSE),  # page 2 is a 404: past the last page
        blockclub.LISTING_URL: LANDING,
        ARTICLE_URL: FIXTURE.read_text("utf-8"),
    }
    _events, requested = _run(pages, monkeypatch)
    assert requested[1:] == [
        blockclub.FEED_URL,
        f"{blockclub.FEED_URL}?paged=2",
        blockclub.SITE_FEED_URL,
        blockclub.LISTING_URL,
        ARTICLE_URL,
    ]


def test_broken_feed_falls_back_to_landing_page(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {
        blockclub.FEED_URL: "<html>not a feed",
        blockclub.LISTING_URL: LANDING,
        ARTICLE_URL: FIXTURE.read_text("utf-8"),
    }
    events, requested = _run(pages, monkeypatch)
    assert requested[1:] == [
        blockclub.FEED_URL,
        blockclub.SITE_FEED_URL,
        blockclub.LISTING_URL,
        ARTICLE_URL,
    ]
    assert len(events) == 33 - 4


def test_feed_roundup_recognised_by_title(monkeypatch: pytest.MonkeyPatch) -> None:
    odd_slug = "https://blockclubchicago.org/2026/10/08/weekend-guide-open-house-and-more/"
    feed = (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        "<item><title>Here's What To See In Austin During Open House Chicago</title>"
        f"<link>{OPEN_HOUSE[0]}</link></item>"
        "<item><title>21 Things To Do In Chicago This Weekend: Open House And More</title>"
        f"<link>{odd_slug}</link></item></channel></rss>"
    )
    pages = {blockclub.FEED_URL: feed, odd_slug: FIXTURE.read_text("utf-8")}
    _events, requested = _run(pages, monkeypatch)
    assert requested[1:] == [blockclub.FEED_URL, odd_slug]


def test_feed_links_newest_first() -> None:
    older = "https://blockclubchicago.org/2026/09/17/21-things-to-do-in-chicago-this-weekend/"
    xml = _feed(older, "https://example.com/elsewhere", ARTICLE_URL).encode()
    assert blockclub.feed_links(xml) == [ARTICLE_URL, older]


def test_article_links_newest_first() -> None:
    assert article_links(LISTING) == [
        ARTICLE_URL,
        "https://blockclubchicago.org/2026/09/17/21-things-to-do-in-chicago-this-weekend/",
        "https://blockclubchicago.org/2026/09/10/15-things-to-do-in-chicago-this-weekend/",
    ]


def test_registered() -> None:
    assert discover()["blockclub_chicago"] is BlockClubChicago


# ---- user feedback (Oct 2026): Apple Fest ---------------------------------------------------

APPLE_FEST = """<html><head>
<link rel="canonical" href="https://blockclubchicago.org/2026/10/01/24-things-to-do/">
<meta property="article:published_time" content="2026-10-01T12:00:00+00:00">
</head><body><div class="entry-content">
<h2>All Weekend</h2>
<h3>Apple Fest</h3>
<p>3-7 p.m. Friday, 9 a.m.-6 p.m. Saturday-Sunday</p>
<p>North Lincoln Avenue from Sunnyside to Lawrence Avenues, Lincoln Square</p>
<p>Lincoln Square’s Apple Fest returns this month with tents full of Midwestern produce, as
well as apple-themed festival foods, cider, local vendors, live music and kids’ activities.
Chicago’s own Jesse White Tumblers will also be performing Friday evening. There is a $5
suggested donation at the gate. See the full schedule of events and vendors
<a href="https://www.lincolnsquare.org/apple-fest">here</a>.</p>
</div></body></html>"""


def test_blurb_and_cost_in_one_paragraph_are_separated() -> None:
    """Feedback #1: the whole Apple Fest blurb ended up as its cost."""
    events = parse_article(APPLE_FEST)
    assert len(events) == 3
    event = events[0]
    assert event.cost_text == "There is a $5 suggested donation at the gate."
    assert (event.cost_min, event.cost_max) == (Decimal(5), Decimal(5))
    assert event.summary.startswith("Lincoln Square’s Apple Fest returns this month")
    assert "Jesse White Tumblers will also be performing Friday evening." in event.summary
    assert "suggested donation" not in event.summary
    assert "See the full schedule" not in event.summary
    assert event.url == "https://www.lincolnsquare.org/apple-fest"


def test_street_range_location_is_pinned_to_a_corner() -> None:
    """Feedback #2: "North Lincoln Avenue from Sunnyside to Lawrence" was too vague."""
    event = parse_article(APPLE_FEST)[0]
    assert event.location == "North Lincoln Avenue & Sunnyside Avenue, Lincoln Square, Chicago, IL"
    assert "Area: North Lincoln Avenue from Sunnyside to Lawrence Avenues, Lincoln Square" in (
        event.summary
    )


def test_fixture_street_festivals_are_pinned(events: dict) -> None:  # type: ignore[type-arg]
    assert events["armitage-county-fair:2026-09-26"].location == (
        "W. Armitage Ave. & California Avenue, Logan Square, Chicago, IL"
    )
    assert events["clark-street-live:2026-09-26"].location == (
        "N. Clark St. & Addison St., Wrigleyville, Chicago, IL"
    )
    # Real addresses are left alone.
    assert events["teeny-con:2026-09-27"].location == (
        "Idea Box Integrated Arts, 5419 N. Lincoln Ave., Lincoln Square, Chicago, IL"
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "Tickets start at $14. Learn more and purchase tickets here.",
            ("", "Tickets start at $14."),
        ),
        ("This is a free event. Learn more and RSVP h ere.", ("", "This is a free event.")),
        ("Check out all the details about this free event at the market website.", ("", "Free")),
        ("Learn more about the weekend programming here.", ("", "")),
        ("Tickets are $20 and on sale here.", ("", "Tickets are $20 and on sale here.")),
        (
            "Doors open at 7 p.m. Tickets are $10. Get tickets here.",
            ("Doors open at 7 p.m.", "Tickets are $10."),
        ),
    ],
)
def test_split_trailer(text: str, expected: tuple[str, str]) -> None:
    from fellowship_curator.integrations.blockclub.article import split_trailer

    assert split_trailer(text) == expected


def test_several_showings_on_one_day_keep_separate_ids() -> None:
    """Oct 2026: "3 p.m., 7 p.m. Saturday" must not collapse into one event."""
    html = APPLE_FEST.replace("Apple Fest", "Black Latina The Play").replace(
        "3-7 p.m. Friday, 9 a.m.-6 p.m. Saturday-Sunday",
        "7:30 p.m. Friday, 3 p.m., 7 p.m. Saturday, 3 p.m. Sunday",
    )
    ids = [e.external_id for e in parse_article(html)]
    assert ids == [
        "black-latina-the-play:2026-10-02",
        "black-latina-the-play:2026-10-03T1500",
        "black-latina-the-play:2026-10-03T1900",
        "black-latina-the-play:2026-10-04",
    ]


def test_through_date_listing_is_one_spanning_event() -> None:
    html = APPLE_FEST.replace("Apple Fest", "Chicago International Film Festival").replace(
        "3-7 p.m. Friday, 9 a.m.-6 p.m. Saturday-Sunday", "Through Oct. 25"
    )
    [event] = parse_article(html)
    assert (event.start, event.end, event.all_day) == (date(2026, 10, 1), date(2026, 10, 25), True)


# ---- Oct 22, 2026: the new roundup wasn't in the tag feed ----------------------------------

NEW_ROUNDUP = (
    "https://blockclubchicago.org/2026/10/22/"
    "29-things-to-do-in-chicago-this-weekend-arts-in-the-dark-parade-pilsen-open-studios-and-more/"
)
LAST_WEEK = (
    "https://blockclubchicago.org/2026/10/15/"
    "26-things-to-do-in-chicago-this-weekend-fall-fun-chicago-open-house-and-more/"
)


def _run_on(today: date, pages: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setattr(blockclub, "_today", lambda: today)
    requested: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\n")
        return httpx.Response(200, text=pages[url]) if url in pages else httpx.Response(404)

    client = PoliteClient(transport=httpx.MockTransport(handle), sleep=lambda _s: None)
    ctx = RunContext(client, logging.getLogger("test"), lambda: False, lambda _m: None)
    fetch_events(BlockClubChicago, ctx)
    return requested


def test_stale_tag_feed_finds_new_roundup_in_site_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {
        blockclub.FEED_URL: _feed(LAST_WEEK),
        blockclub.SITE_FEED_URL: _feed(
            "https://blockclubchicago.org/2026/10/22/some-news-story/", NEW_ROUNDUP
        ),
        NEW_ROUNDUP: FIXTURE.read_text("utf-8"),
        LAST_WEEK: FIXTURE.read_text("utf-8"),
    }
    requested = _run_on(date(2026, 10, 22), pages, monkeypatch)
    # Newest first: the roundup the tag feed missed, then last week's.
    assert requested[1:] == [blockclub.FEED_URL, blockclub.SITE_FEED_URL, NEW_ROUNDUP, LAST_WEEK]


def test_fresh_tag_feed_skips_the_site_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {blockclub.FEED_URL: _feed(NEW_ROUNDUP), NEW_ROUNDUP: FIXTURE.read_text("utf-8")}
    requested = _run_on(date(2026, 10, 23), pages, monkeypatch)
    assert blockclub.SITE_FEED_URL not in requested


def test_site_feed_paging_stops_at_known_roundup(monkeypatch: pytest.MonkeyPatch) -> None:
    older = [f"https://blockclubchicago.org/2026/10/14/story-{n}/" for n in range(3)]
    pages = {
        blockclub.FEED_URL: _feed(LAST_WEEK),
        blockclub.SITE_FEED_URL: _feed(*older),  # already older than last week's roundup
        LAST_WEEK: FIXTURE.read_text("utf-8"),
    }
    requested = _run_on(date(2026, 10, 22), pages, monkeypatch)
    assert f"{blockclub.SITE_FEED_URL}?paged=2" not in requested
    assert requested[-1] == LAST_WEEK


def test_new_roundup_url_and_title_are_recognised() -> None:
    entry = blockclub.FeedEntry(
        NEW_ROUNDUP,
        "29 Things To Do In Chicago This Weekend: Arts In The Dark Parade, Pilsen Open Studios",
        "2026-10-22",
    )
    assert entry.is_roundup
