"""Parse Block Club's "when" lines into concrete occurrences.

Examples seen in the wild:
    "7 p.m. Friday"
    "6:30-8 p.m. Friday"
    "11 a.m.-Noon Saturday"
    "9:30 a.m. to 1:30 p.m. Sunday"
    "10 a.m.-5 p.m. Saturday-Sunday"            same hours on each day of a range
    "5-10 p.m. Friday, noon-10 p.m. Saturday"   different hours per day
    "Friday-Sunday"                             all day, spanning days

Day names are resolved relative to the article's publish date (the first matching day on
or after it). "Sept. 27"-style dates are also understood.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_DAY = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?\.?"
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTH_DATE = r"(?:jan|feb|march|mar|april|apr|may|june|jun|july|jul|aug|sept|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}"
_DAY_OR_DATE = rf"(?:{_MONTH_DATE}|{_DAY})"
_TIME = r"(?:noon|midnight|\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)?)"
_RANGE_SEP = r"\s*(?:-|–|—|to|through|thru)\s*"

_DAY_SPEC = re.compile(
    rf"(?P<spec>{_DAY_OR_DATE}(?:(?:{_RANGE_SEP}|\s*(?:,|and|&)\s*){_DAY_OR_DATE})*)\s*$",
    re.IGNORECASE,
)
_TIME_SPEC = re.compile(rf"^(?P<start>{_TIME})(?:{_RANGE_SEP}(?P<end>{_TIME}))?$", re.IGNORECASE)
_TIME_TOKEN = re.compile(
    r"^(?:(?P<word>noon|midnight)|(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<mer>[ap])?\.?m?\.?)$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Occurrence:
    days: tuple[date, ...]  # one or more consecutive days
    start: time | None  # None = all day
    end: time | None
    ends_next_day: bool = False


def parse_when(text: str, published: date, section_day: date | None = None) -> list[Occurrence]:
    """Return occurrences, or [] if the line can't be understood."""
    occurrences: list[Occurrence] = []
    for segment in re.split(r"\s*[;,]\s*(?=[^,;]*(?:\d|noon|midnight|" + _DAY + r"))", text.strip(),
                            flags=re.IGNORECASE):
        occ = _parse_segment(segment.strip(), published, section_day)
        if occ is None:
            return []
        occurrences.append(occ)
    return occurrences


def _parse_segment(segment: str, published: date, section_day: date | None) -> Occurrence | None:
    days: list[date] = []
    time_part = segment
    if match := _DAY_SPEC.search(segment):
        days = _resolve_days(match["spec"], published)
        time_part = segment[: match.start()].strip()
    if not days:
        if section_day is None:
            return None
        days = [section_day]
    time_part = re.sub(r"^(?:from|at|starting at)\s+", "", time_part, flags=re.IGNORECASE)
    if not time_part:
        return Occurrence(tuple(days), None, None)
    match = _TIME_SPEC.match(time_part)
    if not match:
        return None
    return _build_times(tuple(days), match["start"], match["end"])


def _resolve_days(spec: str, published: date) -> list[date]:
    parts = re.split(rf"({_RANGE_SEP}|\s*(?:,|and|&)\s*)", spec, flags=re.IGNORECASE)
    days: list[date] = []
    pending_range = False
    for part in parts:
        token = part.strip().lower()
        if not token:
            continue
        if re.fullmatch(_RANGE_SEP.strip(), token) or token in {"-", "–", "—", "to", "through", "thru"}:
            pending_range = True
            continue
        if token in {",", "and", "&"}:
            continue
        day = _resolve_one(token, published)
        if day is None:
            return []
        if pending_range and days:
            start = days[-1]
            while day <= start:
                day += timedelta(days=7)
            days.extend(start + timedelta(days=i) for i in range(1, (day - start).days + 1))
        else:
            days.append(day)
        pending_range = False
    return days


def _resolve_one(token: str, published: date) -> date | None:
    token = token.rstrip(".")
    if m := re.fullmatch(r"([a-z]+)\.?\s+(\d{1,2})", token):
        month = _MONTHS.get(m[1][:3])
        if month is None:
            return None
        candidate = date(published.year, month, int(m[2]))
        if candidate < published - timedelta(days=60):  # December article listing January
            candidate = candidate.replace(year=published.year + 1)
        return candidate
    for index, name in enumerate(_DAYS):
        if name.startswith(token[:3]):
            return published + timedelta(days=(index - published.weekday()) % 7)
    return None


def _token(text: str) -> tuple[int, int, str | None] | None:
    m = _TIME_TOKEN.match(text.strip())
    if not m:
        return None
    if m["word"]:
        return (12, 0, "p") if m["word"].lower() == "noon" else (12, 0, "a")
    meridiem = m["mer"].lower() if m["mer"] else None
    return int(m["h"]), int(m["m"] or 0), meridiem


def _to_24h(hour: int, minute: int, meridiem: str) -> time:
    hour %= 12
    if meridiem == "p":
        hour += 12
    return time(hour, minute)


def _build_times(days: tuple[date, ...], start_text: str, end_text: str | None) -> Occurrence | None:
    start = _token(start_text)
    end = _token(end_text) if end_text else None
    if start is None or (end_text and end is None):
        return None
    if end is None:
        if start[2] is None:
            return None  # a bare "7" is too ambiguous
        return Occurrence(days, _to_24h(*start), None)  # type: ignore[arg-type]

    end_time = _to_24h(end[0], end[1], end[2] or "p")
    start_mer = start[2] or end[2] or "p"
    start_time = _to_24h(start[0], start[1], start_mer)
    if start[2] is None and start_time > end_time:
        # "11-2 p.m." means 11 a.m.
        start_time = _to_24h(start[0], start[1], "a")
    return Occurrence(days, start_time, end_time, ends_next_day=end_time <= start_time)


def combine(day: date, at: time, tz: object) -> datetime:
    return datetime.combine(day, at, tzinfo=tz)  # type: ignore[arg-type]
