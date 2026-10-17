"""Open House Chicago, from Block Club's annual guide article.

The guide ("Open House Chicago 2026: The Ultimate Guide To ...") has no when-line. Its
intro says the festival "returns this weekend" and sites are open "Saturday and Sunday",
so the days are worked out from the publish date (see `dates_mentioned`). Each festival
day becomes one all-day event; the description carries the intro plus the guide's list
of neighborhood guides.
"""

import logging
import re
from collections.abc import Iterator

from selectolax.lexbor import LexborHTMLParser, LexborNode

from fellowship_curator.integrations.blockclub.article import (
    _canonical_url,
    _clean_url,
    _published_date,
    node_text,
)
from fellowship_curator.integrations.blockclub.when import dates_mentioned
from fellowship_curator.models import ScrapedEvent

GUIDE_TITLE = re.compile(r"^\s*Open House Chicago\b", re.I)
GUIDE_SLUG = re.compile(r"/open-house-chicago(?:-\d{4})?[-/]", re.I)
LOCATION = "Various locations (200+ sites citywide), Chicago, IL"
_TITLE = re.compile(r"^\s*(Open House Chicago(?:\s+\d{4})?)", re.I)


def is_guide(title: str, url: str) -> bool:
    """The main guide, not the per-neighborhood "Here's What To See In ..." posts."""
    return bool(GUIDE_TITLE.search(title) or (not title and GUIDE_SLUG.search(url)))


def parse_guide(
    html: str, url: str | None = None, log: logging.Logger | None = None
) -> list[ScrapedEvent]:
    log = log or logging.getLogger(__name__)
    tree = LexborHTMLParser(html)
    guide_url = url or _canonical_url(tree) or ""
    published = _published_date(tree)
    body = tree.css_first(".entry-content")
    if published is None or body is None:
        log.warning("Open House guide %s has no publish date or body; skipping", guide_url)
        return []

    intro, neighborhoods = _intro_and_neighborhoods(body)
    days = dates_mentioned(" ".join(intro), published)
    if not days:
        log.warning("Could not find Open House dates in %s", guide_url)
        return []

    heading = tree.css_first("h1") or tree.css_first("title")
    match = _TITLE.match(heading.text() if heading else "")
    title = match[1] if match else f"Open House Chicago {published.year}"
    text = " ".join(intro)
    official = _official_site(body) or guide_url

    sections = ["\n\n".join(intro)]
    if neighborhoods:
        lines = [f"• {name}: {link}" for name, link in neighborhoods]
        sections.append("Neighborhood guides:\n" + "\n".join(lines))
    sections.append(f"Listed by Block Club Chicago: {guide_url}")
    summary = "\n\n".join(sections)

    return [
        ScrapedEvent(
            external_id=f"open-house-chicago:{day.isoformat()}",
            title=title,
            start=day,
            location=LOCATION,
            cost_text="Free" if re.search(r"\bfree\b", text, re.I) else "",
            url=official,
            summary=summary,
            raw={"guide": guide_url, "days": [d.isoformat() for d in days]},
        )
        for day in days
    ]


def _intro_and_neighborhoods(body: LexborNode) -> tuple[list[str], list[tuple[str, str]]]:
    """Paragraphs before the neighborhood list (minus its lead-in line), and the list."""
    intro: list[str] = []
    for node in _blocks(body):
        if node.tag == "ul":
            links = [
                (node_text(a), _clean_url(a.attributes.get("href") or ""))
                for a in node.css("li a[href]")
            ]
            if not links:
                continue
            if intro and re.search(r"\bneighborhoods?\b", intro[-1], re.I):
                intro.pop()  # "Check out sites by individual neighborhoods ..."
            return intro, links
        if node.tag in ("h2", "h3"):
            break
        if (text := node_text(node)).strip("_ "):
            intro.append(text)
    return intro, []


def _blocks(parent: LexborNode) -> Iterator[LexborNode]:
    """Paragraphs, lists and headings in page order, at any depth. (A CSS selector list
    like "p, ul" returns matches grouped by selector, not in page order.) WordPress group
    blocks are skipped: they hold sidebars like the "Listen 🎧" podcast box, whose own
    heading would otherwise look like the end of the article's intro."""
    for child in parent.iter():
        classes = child.attributes.get("class") or ""
        if child.tag in ("aside", "figure", "script", "style") or "wp-block-group" in classes:
            continue
        if child.tag in ("p", "ul", "h2", "h3"):
            yield child
        else:
            yield from _blocks(child)


def _official_site(body: LexborNode) -> str | None:
    for anchor in body.css("a[href]"):
        href = anchor.attributes.get("href") or ""
        if "openhousechicago.org" in href:
            return _clean_url(href)
    return None
