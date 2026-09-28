"""Block Club Chicago "things to do" roundups.

https://blockclubchicago.org/things-to-do/ is a landing page (browsers get redirected on to
the newest weekly roundup, but plain HTTP clients receive the landing page itself). From
there the newest roundup articles it links to are fetched: at most MAX_ARTICLES requests
beyond the landing page. A page counts as an article when it carries a publish date.
"""

import re
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from urllib.parse import urljoin

import httpx
from selectolax.parser import HTMLParser

from fellowship_curator.integrations.base import Integration, RunContext
from fellowship_curator.integrations.blockclub.article import TZ, parse_article
from fellowship_curator.models import ScrapedEvent

LISTING_URL = "https://blockclubchicago.org/things-to-do/"
MAX_ARTICLES = 2
_DATED_LINK = re.compile(r"^https://blockclubchicago\.org/(\d{4})/(\d{2})/(\d{2})/[^/?#]+/?$")
_ROUNDUP_SLUG = re.compile(r"things-to-do", re.I)
_REFRESH_URL = re.compile(r"url\s*=\s*['\"]?([^'\"\s;]+)", re.I)


class BlockClubChicago(Integration):
    id = "blockclub_chicago"
    display_name = "Block Club Chicago: Things To Do"
    description = "Weekly roundups from blockclubchicago.org/things-to-do/."
    min_interval = timedelta(days=3)

    def fetch(self, ctx: RunContext) -> Iterator[ScrapedEvent]:
        ctx.progress("Fetching things-to-do page")
        landing_url, html = self._get(ctx, LISTING_URL)

        if is_article(html):
            articles = [(landing_url, html)]
        else:
            urls = _refresh_target(html, landing_url) or article_links(html, landing_url)
            urls = urls[:MAX_ARTICLES]
            ctx.log.info("Roundup links chosen: %s", urls)
            if not urls:
                ctx.log.warning(
                    "No roundup links found. Dated links on the page: %s",
                    dated_links(html, landing_url)[:10],
                )
            articles = []
            for i, url in enumerate(urls, 1):
                ctx.check_cancelled()
                ctx.progress(f"Fetching article {i}/{len(urls)}")
                try:
                    articles.append(self._get(ctx, url))
                except httpx.HTTPStatusError as exc:
                    ctx.log.warning("Skipping %s: HTTP %s", url, exc.response.status_code)

        today = _today()
        seen: set[str] = set()
        for article_url, article_html in articles:
            parsed = parse_article(article_html, article_url, ctx.log)
            current = [e for e in parsed if _last_day(e) >= today]
            ctx.log.info(
                "Parsed %d event(s) from %s; %d already ended",
                len(parsed), article_url, len(parsed) - len(current),
            )
            for event in current:
                if event.external_id not in seen:
                    seen.add(event.external_id)
                    yield event

    @staticmethod
    def _get(ctx: RunContext, url: str) -> tuple[str, str]:
        response = ctx.http.get(url)
        tree = HTMLParser(response.text)
        title = tree.css_first("title")
        ctx.log.info(
            "Fetched %s -> %s (HTTP %s, %d chars, title %r, article=%s)",
            url, response.url, response.status_code, len(response.text),
            title.text(strip=True) if title else None, is_article(response.text),
        )
        return str(response.url), response.text


def is_article(html: str) -> bool:
    tree = HTMLParser(html)
    return bool(
        tree.css_first("meta[property='article:published_time']")
        and tree.css_first(".entry-content")
    )


def dated_links(html: str, base_url: str) -> list[str]:
    """Links to dated blockclubchicago.org articles, newest first."""
    found: dict[str, tuple[str, ...]] = {}
    for anchor in HTMLParser(html).css("a[href]"):
        href = urljoin(base_url, anchor.attributes.get("href") or "").split("#")[0]
        if m := _DATED_LINK.match(href):
            found[href] = m.groups()
    return sorted(found, key=lambda u: found[u], reverse=True)


def article_links(html: str, base_url: str = LISTING_URL) -> list[str]:
    """Roundup article URLs on a listing page, newest first."""
    return [url for url in dated_links(html, base_url) if _ROUNDUP_SLUG.search(url)]


def _refresh_target(html: str, base_url: str) -> list[str]:
    for meta in HTMLParser(html).css("meta[http-equiv]"):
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
