"""Parsing helpers shared by integrations."""

import re
from datetime import datetime, tzinfo
from decimal import Decimal

import dateparser

_AMOUNT = re.compile(r"\$\s*(\d+(?:,\d{3})*(?:\.\d{1,2})?)")
_FREE = re.compile(r"\bfree\b", re.IGNORECASE)


def parse_cost(text: str) -> tuple[Decimal | None, Decimal | None]:
    """Extract (min, max) dollar amounts. "Free" counts as 0. Unknown -> (None, None).

    >>> parse_cost("$15 ($10 kids)")
    (Decimal('10'), Decimal('15'))
    """
    amounts = [Decimal(m.replace(",", "")) for m in _AMOUNT.findall(text)]
    if _FREE.search(text):
        amounts.append(Decimal(0))
    if not amounts:
        return None, None
    return min(amounts), max(amounts)


def parse_when(text: str, tz: tzinfo) -> datetime | None:
    """Parse a human-written date/time; naive results are interpreted in `tz`."""
    parsed: datetime | None = dateparser.parse(text, settings={"PREFER_DATES_FROM": "future"})
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()
