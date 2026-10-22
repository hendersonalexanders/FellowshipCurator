"""Block Club Chicago "things to do" roundups.

Discovery, cheapest and most reliable first:

1. The RSS feed for the site's `things-to-do` tag lists the newest tagged posts. Roundups
   are picked out by their slug ("...-things-to-do-in-chicago-this-weekend-..."). Other
   tagged coverage can push roundups far down: in Oct 2026 over 20 Open House Chicago
   guides posted in one day filled two whole pages. So pages are read until a roundup
   turns up, posts get older than FEED_MAX_AGE, or FEED_PAGES is reached.
2. If the feed is unavailable, the /things-to-do/ landing page: it is either an article
   itself or lists recent posts, but only a handful, so it can miss the roundup.

At most MAX_ARTICLES roundups are then fetched and parsed. If the newest posts include an
Open House Chicago guide, it is fetched too and becomes one all-day event per festival day
(see open_house.py).
"""

import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import urljoin

import httpx
from selectolax.lexbor import LexborHTMLParser

from fellowship_curator.integrations.base import Integration, RunContext
from fellowship_curator.integrations.blockclub.article import TZ, parse_article
from fellowship_curator.integrations.blockclub.open_house import is_guide, parse_guide
from fellowship_curator.models import ScrapedEvent

FEED_URL = "https://blockclubchicago.org/tag/things-to-do/feed/"
FEED_PAGES = 6  # 10 posts each; a burst of guides once filled two whole pages
FEED_MAX_AGE = timedelta(days=14)
# The tag feed can miss a roundup (Oct 22, 2026: the new one wasn't in it). When its newest
# roundup is older than this, the site-wide feed is checked for a newer one.
SITE_FEED_URL = "https://blockclubchicago.org/feed/"
SITE_FEED_PAGES = 3
STALE_ROUNDUP = timedelta(days=6)
LISTING_URL = "https://blockclubchicago.org/things-to-do/"
MAX_ARTICLES = 2
_DATED_LINK = re.compile(r"^https://blockclubchicago\.org/(\d{4})/(\d{2})/(\d{2})/[^/?#]+/?$")
_ROUNDUP_SLUG = re.compile(r"things-to-do", re.I)
_ROUNDUP_TITLE = re.compile(r"\bthings to do\b.*\bthis weekend\b", re.I)
_REFRESH_URL = re.compile(r"url\s*=\s*['\"]?([^'\"\s;]+)", re.I)

type Article = tuple[str, str]  # (url, html)


class BlockClubChicago(Integration):
    id = "blockclub_chicago"
    display_name = "Block Club Chicago: Things To Do"
    description = "Weekly roundups from blockclubchicago.org/things-to-do/."
    min_interval = timedelta(days=3)

    def fetch(self, ctx: RunContext) -> Iterator[ScrapedEvent]:
        guides: list[str] = []  # Open House Chicago guides noticed along the way
        urls = self._roundups_from_feed(ctx, guides)
        newest = max((d for u in urls if (d := published_on(u))), default=None)
        if newest is None or newest < _today() - STALE_ROUNDUP:
            # Probably a newer roundup out there that the tag feed doesn't list.
            since = newest or _today() - FEED_MAX_AGE
            newer = self._roundups_from_site_feed(ctx, since)
            urls = list(dict.fromkeys(newer + urls))[:MAX_ARTICLES]
        if urls:
            articles = self._fetch_articles(ctx, urls)
        else:
            articles = self._articles_from_landing_page(ctx, guides)

        today = _today()
        seen: set[str] = set()
        current_total = 0
        for article_url, article_html in articles:
            parsed = parse_article(article_html, article_url, ctx.log)
            current = [e for e in parsed if _last_day(e) >= today]
            current_total += len(current)
            ctx.log.info(
                "Parsed %d event(s) from %s; %d already ended",
                len(parsed), article_url, len(parsed) - len(current),
            )
            for event in current:
                if event.external_id not in seen:
                    seen.add(event.external_id)
                    yield event
        if articles and not current_total:
            ctx.log.info(
                "Every event in the newest roundup has already happened. Block Club usually "
                "posts the next weekend's roundup on Thursday."
            )
        yield from self._open_house(ctx, guides[:1], today, seen)

    def _open_house(
        self, ctx: RunContext, guides: list[str], today: date, seen: set[str]
    ) -> Iterator[ScrapedEvent]:
        """One all-day event per Open House Chicago day, unless a roundup already listed
        the festival for that day (the roundup's version usually has hours)."""
        for guide_url, html in self._fetch_articles(ctx, guides):
            parsed = parse_guide(html, guide_url, ctx.log)
            current = [e for e in parsed if _last_day(e) >= today]
            fresh = [e for e in current if e.external_id not in seen]
            ctx.log.info(
                "Open House guide %s: %d day(s), %d already ended, %d already in a roundup",
                guide_url, len(parsed), len(parsed) - len(current), len(current) - len(fresh),
            )
            for event in fresh:
                seen.add(event.external_id)
                yield event

    # ---- discovery ----------------------------------------------------------------------

    def _roundups_from_feed(self, ctx: RunContext, guides: list[str]) -> list[str]:
        """Page through the tag feed until a roundup appears, the feed ends, or posts get
        older than FEED_MAX_AGE (a roundup that old would only list past events)."""
        oldest_useful = (_today() - FEED_MAX_AGE).isoformat()
        seen: list[FeedEntry] = []
        for page in range(1, FEED_PAGES + 1):
            ctx.check_cancelled()
            url = FEED_URL if page == 1 else f"{FEED_URL}?paged={page}"
            ctx.progress(f"Reading the things-to-do feed (page {page})")
            try:
                response = ctx.http.get(url)
                entries = feed_entries(response.content)
            except httpx.HTTPStatusError as exc:
                if page > 1 and exc.response.status_code == 404:
                    break  # ran past the last page
                ctx.log.warning("Feed unavailable at %s (%s); using the landing page", url, exc)
                return []
            except (httpx.HTTPError, ET.ParseError) as exc:
                ctx.log.warning("Feed unavailable at %s (%s); using the landing page", url, exc)
                return []
            seen.extend(entries)
            guides.extend(
                e.link for e in entries if is_guide(e.title, e.link) and e.link not in guides
            )
            roundups = [e.link for e in entries if e.is_roundup]
            ctx.log.info(
                "Feed page %d: %d post(s) from %s to %s, %d roundup(s): %s",
                page, len(entries), entries[-1].published if entries else "-",
                entries[0].published if entries else "-", len(roundups), roundups[:MAX_ARTICLES],
            )
            if roundups:
                newest = max(e.published for e in entries if e.is_roundup)
                newer = [
                    f"{e.published} {e.title}" for e in entries
                    if e.published > newest and not e.is_roundup and e.link not in guides
                ]
                if newer:  # a new roundup with an unexpected title would show up here
                    ctx.log.info("Newer posts not recognised as roundups: %s", newer)
                return roundups[:MAX_ARTICLES]
            if not entries or entries[-1].published < oldest_useful:
                break
        titles = Counter(_title_shape(e.title) for e in seen)
        ctx.log.warning(
            "No current roundup in %d feed post(s); trying the landing page. Most common: %s",
            len(seen), titles.most_common(5),
        )
        return []

    def _roundups_from_site_feed(self, ctx: RunContext, since: date) -> list[str]:
        """Roundups published after `since` in the site-wide feed (every post, tagged or
        not). Stops at the first page that reaches back to `since`."""
        found: list[str] = []
        for page in range(1, SITE_FEED_PAGES + 1):
            ctx.check_cancelled()
            url = SITE_FEED_URL if page == 1 else f"{SITE_FEED_URL}?paged={page}"
            ctx.progress(f"Checking the site-wide feed for a newer roundup (page {page})")
            try:
                entries = feed_entries(ctx.http.get(url).content)
            except (httpx.HTTPError, ET.ParseError) as exc:
                ctx.log.warning("Site-wide feed unavailable at %s (%s)", url, exc)
                break
            newer = [e.link for e in entries if e.is_roundup and e.published > since.isoformat()]
            found.extend(u for u in newer if u not in found)
            ctx.log.info(
                "Site-wide feed page %d: %d post(s) from %s to %s, %d newer roundup(s): %s",
                page, len(entries), entries[-1].published if entries else "-",
                entries[0].published if entries else "-", len(newer), newer,
            )
            if found or not entries or entries[-1].published <= since.isoformat():
                break
        return found

    def _articles_from_landing_page(self, ctx: RunContext, guides: list[str]) -> list[Article]:
        ctx.progress("Fetching things-to-do page")
        landing_url, html = self._get(ctx, LISTING_URL)
        if is_article(html):
            return [(landing_url, html)]
        guides.extend(u for u in dated_links(html, landing_url) if is_guide("", u))
        urls = (_refresh_target(html, landing_url) or article_links(html, landing_url))
        ctx.log.info("Roundup links chosen from the landing page: %s", urls[:MAX_ARTICLES])
        if not urls:
            ctx.log.warning(
                "No roundup links found. Dated links on the page: %s",
                dated_links(html, landing_url)[:10],
            )
        return self._fetch_articles(ctx, urls[:MAX_ARTICLES])

    def _fetch_articles(self, ctx: RunContext, urls: list[str]) -> list[Article]:
        articles: list[Article] = []
        for i, url in enumerate(urls, 1):
            ctx.check_cancelled()
            ctx.progress(f"Fetching article {i}/{len(urls)}")
            try:
                articles.append(self._get(ctx, url))
            except httpx.HTTPStatusError as exc:
                ctx.log.warning("Skipping %s: HTTP %s", url, exc.response.status_code)
        return articles

    @staticmethod
    def _get(ctx: RunContext, url: str) -> Article:
        response = ctx.http.get(url)
        tree = LexborHTMLParser(response.text)
        title = tree.css_first("title")
        ctx.log.info(
            "Fetched %s -> %s (HTTP %s, %d chars, title %r, article=%s)",
            url, response.url, response.status_code, len(response.text),
            title.text(strip=True) if title else None, is_article(response.text),
        )
        return str(response.url), response.text


@dataclass(frozen=True, slots=True)
class FeedEntry:
    link: str
    title: str
    published: str  # YYYY-MM-DD, from the article URL

    @property
    def is_roundup(self) -> bool:
        return bool(_ROUNDUP_SLUG.search(self.link) or _ROUNDUP_TITLE.search(self.title))


def feed_entries(xml: bytes) -> list[FeedEntry]:
    """Dated articles in an RSS feed, newest first."""
    entries: dict[str, FeedEntry] = {}
    for item in ET.fromstring(xml).iter("item"):
        link = (item.findtext("link") or "").strip().split("#")[0]
        if m := _DATED_LINK.match(link):
            title = " ".join((item.findtext("title") or "").split())
            entries[link] = FeedEntry(link, title, "-".join(m.groups()))
    return sorted(entries.values(), key=lambda e: e.published, reverse=True)


def published_on(url: str) -> date | None:
    """The date in a Block Club article URL (/2026/10/22/...)."""
    m = _DATED_LINK.match(url)
    return date(int(m[1]), int(m[2]), int(m[3])) if m else None


def _title_shape(title: str) -> str:
    """Collapse "Here's What To See In <place> During Open House Chicago" style series."""
    return re.sub(r"\b(?:In|On)\b.*\bDuring\b", "In … During", title)


def feed_links(xml: bytes) -> list[str]:
    """Dated article links from an RSS feed, newest first."""
    return [e.link for e in feed_entries(xml)]


def is_article(html: str) -> bool:
    tree = LexborHTMLParser(html)
    return bool(
        tree.css_first("meta[property='article:published_time']")
        and tree.css_first(".entry-content")
    )


def dated_links(html: str, base_url: str) -> list[str]:
    """Links to dated blockclubchicago.org articles on an HTML page, newest first."""
    hrefs = [
        urljoin(base_url, anchor.attributes.get("href") or "")
        for anchor in LexborHTMLParser(html).css("a[href]")
    ]
    return _newest_first(hrefs)


def _newest_first(urls: list[str]) -> list[str]:
    found: dict[str, tuple[str, ...]] = {}
    for url in urls:
        url = url.split("#")[0]
        if m := _DATED_LINK.match(url):
            found[url] = m.groups()
    return sorted(found, key=lambda u: found[u], reverse=True)


def article_links(html: str, base_url: str = LISTING_URL) -> list[str]:
    """Roundup article URLs on a listing page, newest first."""
    return [url for url in dated_links(html, base_url) if _ROUNDUP_SLUG.search(url)]


def _refresh_target(html: str, base_url: str) -> list[str]:
    for meta in LexborHTMLParser(html).css("meta[http-equiv]"):
        if (meta.attributes.get("http-equiv") or "").lower() != "refresh":
            continue
        if m := _REFRESH_URL.search(meta.attributes.get("content") or ""):
            return [urljoin(base_url, m[1])]
    return []


def _today() -> date:
    return datetime.now(TZ).date()


def _last_day(event: ScrapedEvent) -> date:
    last = event.end or event.start
    return last.date() if isinstance(last, datetime) else last
