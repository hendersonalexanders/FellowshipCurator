"""Gallagher Way (the plaza next to Wrigley Field) events.

The events page is a JavaScript app; its content comes from one static JSON export of the
site's CMS, which this integration reads directly: a single request per run.
"""

from collections.abc import Iterator
from datetime import date, datetime, timedelta

from fellowship_curator.integrations.base import Integration, RunContext
from fellowship_curator.integrations.gallagher_way.parse import TZ, parse_backup
from fellowship_curator.models import ScrapedEvent

DATA_URL = "https://www.gallagherway.com/data/backup.json"


class GallagherWay(Integration):
    id = "gallagher_way"
    display_name = "Gallagher Way"
    description = "Events at Gallagher Way (gallagherway.com/events), next to Wrigley Field."
    min_interval = timedelta(days=3)

    def fetch(self, ctx: RunContext) -> Iterator[ScrapedEvent]:
        ctx.progress("Fetching event data")
        response = ctx.http.get(DATA_URL)
        data = response.json()
        ctx.log.info(
            "Fetched %s (HTTP %s, %d bytes, %d entries)",
            DATA_URL, response.status_code, len(response.content), len(data.get("items", [])),
        )
        events = parse_backup(data, _today(), ctx.log)
        ctx.log.info("Parsed %d upcoming event date(s)", len(events))
        yield from events


def _today() -> date:
    return datetime.now(TZ).date()
