"""Parse a Block Club Chicago "things to do" roundup article into events.

Each event in the article body is laid out as:

    <h2>Saturday</h2>                         optional section heading (a day or "All Weekend")
    <h3>Event title</h3>
    <p>10 a.m.-5 p.m. Saturday</p>            when
    <p>Venue, 123 N. Street Ave., Hood</p>    where
    <p>Description...</p>                     one or more
    <p>Tickets are $10. Learn more here.</p>  cost + link (sometimes link only)
"""

import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from selectolax.parser import HTMLParser, Node

from fellowship_curator.integrations.blockclub.when import Occurrence, parse_when
from fellowship_curator.integrations.helpers import clean_text, parse_cost
from fellowship_curator.models import ScrapedEvent

TZ = ZoneInfo("America/Chicago")

_COST_HINT = re.compile(r"\$|\bfree\b|\bdonation\b|\btickets?\b|\badmission\b|\bcost", re.I)
_LINK_SENTENCE = re.compile(
    r"\s*(?:Learn more|Check out|Get tickets|Buy tickets|RSVP|Register|More info)\b.*$", re.I
)
_TRACKING_PARAMS = re.compile(r"^(?:utm_.*|fbclid|gclid|aff|mc_[a-z]+|_ga)$", re.I)
_MAX_LOCATION_LENGTH = 150  # anything longer is description text, not an address


@dataclass(frozen=True, slots=True)
class _RawEvent:
    title: str
    section: str
    paragraphs: list[Node]


def parse_article(
    html: str, url: str | None = None, log: logging.Logger | None = None
) -> list[ScrapedEvent]:
    log = log or logging.getLogger(__name__)
    tree = HTMLParser(html)
    article_url = url or _canonical_url(tree) or ""
    published = _published_date(tree)
    if published is None:
        log.warning("No publish date found on %s; skipping article", article_url)
        return []
    body = tree.css_first(".entry-content")
    if body is None:
        log.warning("No article body found on %s", article_url)
        return []

    events: list[ScrapedEvent] = []
    for raw in _raw_events(body):
        parsed = list(_to_events(raw, published, article_url, log))
        if not parsed:
            first = raw.paragraphs[0].text(strip=True) if raw.paragraphs else "no details"
            log.warning("Could not parse %r (%s)", raw.title, first)
        events.extend(parsed)
    return events


def _canonical_url(tree: HTMLParser) -> str | None:
    link = tree.css_first("link[rel=canonical]")
    return link.attributes.get("href") if link else None


def _published_date(tree: HTMLParser) -> date | None:
    meta = tree.css_first("meta[property='article:published_time']")
    content = meta.attributes.get("content") if meta else None
    if not content:
        return None
    return datetime.fromisoformat(content).astimezone(TZ).date()


def _raw_events(body: Node) -> Iterator[_RawEvent]:
    section = ""
    current: _RawEvent | None = None
    for node in body.iter():
        if node.tag == "h2":
            if current:
                yield current
                current = None
            section = clean_text(node.text())
        elif node.tag == "h3":
            if current:
                yield current
            current = _RawEvent(clean_text(node.text()), section, [])
        elif node.tag == "p" and current is not None:
            if clean_text(node.text()).strip("_ "):  # skip separator lines
                current.paragraphs.append(node)
    if current:
        yield current


def _section_day(section: str, published: date) -> date | None:
    days = parse_when(section, published)
    return days[0].days[0] if len(days) == 1 and len(days[0].days) == 1 else None


def _to_events(
    raw: _RawEvent, published: date, article_url: str, log: logging.Logger
) -> Iterator[ScrapedEvent]:
    if len(raw.paragraphs) < 2:
        return
    when_text = clean_text(raw.paragraphs[0].text())
    occurrences = parse_when(when_text, published, _section_day(raw.section, published))
    if not occurrences:
        return

    rest = raw.paragraphs[1:]
    location = ""
    if len(clean_text(rest[0].text())) <= _MAX_LOCATION_LENGTH:
        location = clean_text(rest[0].text()).replace(",,", ",")
        rest = rest[1:]

    trailer = rest[-1] if rest and _is_trailer(rest[-1]) else None
    description = [clean_text(p.text()) for p in (rest[:-1] if trailer else rest)]
    cost_text = _cost(trailer) if trailer else ""
    link = _first_link([trailer] if trailer else []) or _first_link(rest)
    credit = f"Listed by Block Club Chicago: {article_url}"
    summary = "\n\n".join(filter(None, [*description, credit]))
    slug = _slug(raw.title)
    cost_min, cost_max = parse_cost(cost_text)

    for start, end in _expand(occurrences):
        start_day = start.date() if isinstance(start, datetime) else start
        yield ScrapedEvent(
            external_id=f"{slug}:{start_day.isoformat()}",
            title=raw.title,
            start=start,
            end=end,
            location=f"{location}, Chicago, IL" if location else "Chicago, IL",
            cost_text=cost_text,
            cost_min=cost_min,
            cost_max=cost_max,
            url=link or article_url,
            summary=summary,
            raw={"when": when_text, "section": raw.section, "article": article_url},
        )


def _expand(
    occurrences: list[Occurrence],
) -> Iterator[tuple[date, date | None] | tuple[datetime, datetime | None]]:
    """All-day day ranges stay one spanning event; timed ranges become one event per day."""
    for occ in occurrences:
        if occ.start is None:
            if _consecutive(occ.days):
                yield occ.days[0], occ.days[-1] if len(occ.days) > 1 else None
            else:
                for day in occ.days:
                    yield day, None
            continue
        for day in occ.days:
            start = datetime.combine(day, occ.start, tzinfo=TZ)
            if occ.end is None:
                yield start, None  # only a start time listed
            else:
                end_day = day + timedelta(days=1) if occ.ends_next_day else day
                yield start, datetime.combine(end_day, occ.end, tzinfo=TZ)


def _consecutive(days: tuple[date, ...]) -> bool:
    return all((b - a).days == 1 for a, b in pairwise(days))


def _is_trailer(p: Node) -> bool:
    """The closing cost / "learn more" paragraph."""
    text = clean_text(p.text())
    return bool(_LINK_SENTENCE.search(text) or _COST_HINT.search(text))


def _cost(trailer: Node) -> str:
    text = clean_text(trailer.text())
    cost = _LINK_SENTENCE.sub("", text).strip()
    if _COST_HINT.search(cost):
        return cost
    # e.g. "Check out all the details about this free event at the market website."
    return "Free" if re.search(r"\bfree\b", text, re.I) else ""


def _first_link(paragraphs: list[Node]) -> str:
    for p in paragraphs:
        if anchor := p.css_first("a[href]"):
            return _clean_url(anchor.attributes.get("href") or "")
    return ""


def _clean_url(url: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if not _TRACKING_PARAMS.match(k)]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _slug(title: str) -> str:
    without_apostrophes = re.sub("['’]", "", title.lower())  # noqa: RUF001  "Tis" not "t-is"
    return re.sub(r"[^a-z0-9]+", "-", without_apostrophes).strip("-")
