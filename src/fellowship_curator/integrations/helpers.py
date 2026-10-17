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


_STREET_TYPE = (
    r"(?:Ave(?:nue)?|St(?:reet)?|Blvd|Boulevard|Rd|Road|Dr(?:ive)?|Pkwy|Parkway|Pl(?:ace)?"
    r"|Ct|Court|Way|Ter(?:race)?|Hwy|Highway)s?\.?"
)
_STREET_RANGE = re.compile(
    rf"^(?P<street>[^,]*?\b{_STREET_TYPE})\s+(?:from|between)\s+(?:the\s+)?(?P<a>[^,]+?)"
    rf"\s+(?:to|and|through)\s+(?:the\s+)?(?P<b>[^,]+?)(?P<tail>,.*)?$",
    re.I,
)
_PLURAL_TYPES = {
    "avenues": "Avenue", "streets": "Street", "boulevards": "Boulevard", "roads": "Road",
    "drives": "Drive", "aves": "Ave.", "sts": "St.",
}
_HAS_TYPE = re.compile(rf"\b{_STREET_TYPE}$", re.I)


def pin_street_range(location: str) -> tuple[str, str | None]:
    """Turn a stretch of street into one intersection a map can find.

    "North Lincoln Avenue from Sunnyside to Lawrence Avenues, Lincoln Square"
      -> ("North Lincoln Avenue & Sunnyside Avenue, Lincoln Square", <the original>)

    The first cross street is used: festivals usually start (and have an entrance) there.
    Returns (location, None) unchanged when it isn't a street range.
    """
    m = _STREET_RANGE.match(location.strip())
    if not m or len(m["a"].split()) > 6 or len(m["b"].split()) > 6:
        return location, None
    cross = re.sub(r"\s+intersection$", "", m["a"].strip(), flags=re.I)
    if "/" in cross:  # "the North/Damen intersection" is already a corner
        pinned = " & ".join(part.strip() for part in cross.split("/"))
    else:
        plural = re.search(r"\b(\w+)\.?$", m["b"].strip())
        suffix = _PLURAL_TYPES.get(plural[1].lower()) if plural else None
        if suffix and not _HAS_TYPE.search(cross):
            cross = f"{cross} {suffix}"  # "Sunnyside to Lawrence Avenues"
        pinned = f"{m['street'].strip()} & {cross}"
    return pinned + (m["tail"] or ""), location
