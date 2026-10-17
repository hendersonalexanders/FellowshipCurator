"""Demo integration backed by bundled HTML fixtures. It makes no network requests.

It is also a template for real integrations: select nodes with selectolax, normalise with
the helpers, and yield ScrapedEvents. Set FELLOWSHIP_SAMPLE_VARIANT=2 to serve the "changed"
fixture, which is useful for exercising the update and re-export flow.
"""

import os
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from importlib.resources import files
from zoneinfo import ZoneInfo

from selectolax.lexbor import LexborHTMLParser, LexborNode

from fellowship_curator.integrations.base import Integration, RunContext
from fellowship_curator.integrations.helpers import clean_text, parse_cost, parse_when
from fellowship_curator.models import ScrapedEvent

TZ = ZoneInfo("America/Chicago")


class SampleIntegration(Integration):
    id = "sample"
    display_name = "Sample (offline fixture)"
    description = (
        "Demo events from a bundled HTML file. Set FELLOWSHIP_SAMPLE_VARIANT=2 to change them."
    )
    min_interval = timedelta(0)
    dev_only = True

    def fetch(self, ctx: RunContext) -> Iterator[ScrapedEvent]:
        variant = "2" if os.environ.get("FELLOWSHIP_SAMPLE_VARIANT") == "2" else "1"
        html = files(__package__).joinpath(f"events_v{variant}.html").read_text("utf-8")
        ctx.progress(f"Parsing fixture v{variant}")
        for node in LexborHTMLParser(html).css("article.event"):
            ctx.check_cancelled()
            event = _parse_event(node)
            if event is None:
                ctx.log.warning("Skipping unparseable event: %s", node.attributes.get("data-id"))
                continue
            yield event


def _text(node: LexborNode, selector: str) -> str:
    found = node.css_first(selector)
    return clean_text(found.text()) if found else ""


def _when(node: LexborNode, selector: str) -> date | datetime | None:
    found = node.css_first(selector)
    if found is None:
        return None
    attr = found.attributes.get("datetime")
    if attr:
        if len(attr) == 10:
            return date.fromisoformat(attr)
        return datetime.fromisoformat(attr).replace(tzinfo=TZ)
    return parse_when(found.text(), TZ)


def _parse_event(node: LexborNode) -> ScrapedEvent | None:
    external_id = node.attributes.get("data-id")
    start = _when(node, ".start")
    title = _text(node, ".title")
    if not external_id or start is None or not title:
        return None
    link = node.css_first("a.link")
    cost_text = _text(node, ".cost")
    cost_min, cost_max = parse_cost(cost_text)
    return ScrapedEvent(
        external_id=external_id,
        title=title,
        start=start,
        end=_when(node, ".end"),
        location=_text(node, ".location"),
        cost_text=cost_text,
        cost_min=cost_min,
        cost_max=cost_max,
        url=(link.attributes.get("href") or "") if link else "",
        summary=_text(node, ".summary"),
        raw={"html": node.html},
    )
