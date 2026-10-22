"""Parse Block Club's "when" lines into concrete occurrences.

Examples seen in the wild:
    "7 p.m. Friday"
    "6:30-8 p.m. Friday"
    "11 a.m.-Noon Saturday"
    "9:30 a.m. to 1:30 p.m. Sunday"
    "10 a.m.-5 p.m. Saturday-Sunday"            same hours on each day of a range
    "5-10 p.m. Friday, noon-10 p.m. Saturday"   different hours per day
    "Friday-Sunday"                             all day, spanning days

Day names resolve to the first matching day on or after the article's publish date.
"Sept. 27"-style dates are also understood.
"""

import re
from dataclasses import dataclass
from datetime import date, time, timedelta

_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]

_DAY = r"\b(?:mon|tue|tues|wed|wednes|thu|thur|thurs|fri|sat|satur|sun)(?:day)?\b\.?"
_DATE = r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b"
_ITEM = rf"(?:{_DATE}|{_DAY})"
_DASHES = "-–—"  # noqa: RUF001  hyphen, en dash, em dash
_RANGE = rf"\s*(?:[{_DASHES}]|\bto\b|\bthrough\b|\bthru\b)\s*"
_LIST = r"\s*(?:\band\b|&)\s*"
_TIME = r"(?:noon|midnight|\d{1,2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?)"

# After the first date, a bare day number borrows its month: "Oct. 4-5", "Oct. 30-2".
_NEXT_ITEM = rf"(?:{_ITEM}|\b\d{{1,2}}\b)"
_DAYS_AT_END = re.compile(
    rf"(?P<spec>{_ITEM}(?:(?:{_RANGE}|{_LIST}){_NEXT_ITEM})*)\s*$", re.I
)
_SPLIT_DAYS = re.compile(rf"({_RANGE}|{_LIST})", re.I)
_TIMES = re.compile(rf"^(?P<start>{_TIME})(?:{_RANGE}(?P<end>{_TIME}))?$", re.I)
_TIME_TOKEN = re.compile(
    r"^(?:(?P<word>noon|midnight)|(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?:(?P<mer>[ap])\.?m\.?)?)$",
    re.I,
)


@dataclass(frozen=True, slots=True)
class Occurrence:
    days: tuple[date, ...]
    start: time | None = None  # None = all day
    end: time | None = None

    @property
    def ends_next_day(self) -> bool:
        return self.start is not None and self.end is not None and self.end <= self.start


def parse_when(text: str, published: date, section_day: date | None = None) -> list[Occurrence]:
    """Occurrences described by `text`, or [] if any part of it can't be understood.

    A segment that names no day borrows one: from the next segment that does ("3 p.m.,
    7 p.m. Saturday" is two Saturday showings), else the previous one, else `section_day`
    (from a "Saturday" heading). "Through Oct. 25" runs from the publish date to Oct. 25.
    """
    pieces = [_split_segment(s, published) for s in re.split(r"\s*[;,]\s*", text.strip())]
    occurrences = []
    for i, (days, time_text) in enumerate(pieces):
        if not days:
            later = next((d for d, _ in pieces[i + 1 :] if d), None)
            earlier = next((d for d, _ in reversed(pieces[:i]) if d), None)
            days = later or earlier or ([section_day] if section_day else [])
        occurrence = _occurrence(days, time_text) if days else None
        if occurrence is None:
            return []
        occurrences.append(occurrence)
    return occurrences


# Stricter patterns for finding dates inside prose ("...open to the public Saturday and
# Sunday"): full month/day names only, so words like "Mark 5" or "sun" don't match.
_PROSE_MONTH = (
    r"\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+\d{1,2}\b"
)
_PROSE_DAY = r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)day\b"
_PROSE_DATES = re.compile(
    rf"{_PROSE_MONTH}(?:(?:{_RANGE}|{_LIST})(?:{_PROSE_MONTH}|\d{{1,2}}\b))*", re.I
)
_PROSE_DAYS = re.compile(rf"{_PROSE_DAY}(?:(?:{_RANGE}|{_LIST}){_PROSE_DAY})*", re.I)


def dates_mentioned(
    text: str, published: date, within: timedelta = timedelta(days=21)
) -> list[date]:
    """Days an article says something happens, for prose without a when-line.

    Tries explicit dates ("Oct. 17-18"), then weekdays ("Saturday and Sunday"), then
    "this weekend". Only days from `published` to `published + within` count, so history
    ("first held Oct. 3, 2011") can't sneak in.
    """
    window_end = published + within
    for pattern in (_PROSE_DATES, _PROSE_DAYS):
        for match in pattern.finditer(text):
            days = sorted({d for occ in parse_when(match.group(), published) for d in occ.days})
            days = [d for d in days if published <= d <= window_end]
            if days:
                return days
    if re.search(r"\bthis weekend\b", text, re.I):
        saturday = published + timedelta(days=(5 - published.weekday()) % 7)
        return [saturday, saturday + timedelta(days=1)]
    return []


_THROUGH = re.compile(r"(?:^|\s)(?:now\s+)?(?:runs\s+)?(?:through|thru|until|till)$", re.I)


def _split_segment(segment: str, published: date) -> tuple[list[date], str]:
    """(days named in the segment, the time text before them). Days may be empty."""
    days: list[date] = []
    time_text = segment
    if match := _DAYS_AT_END.search(segment):
        days = _resolve_days(match["spec"], published)
        time_text = segment[: match.start()].strip()
        if days and (through := _THROUGH.search(time_text)):
            # "Through Oct. 25": already running, so from the publish date to that day.
            start, end = min(published, days[-1]), days[-1]
            days = [start + timedelta(days=n) for n in range((end - start).days + 1)]
            time_text = time_text[: through.start()].strip()
    return days, time_text


def _occurrence(days: list[date], time_text: str) -> Occurrence | None:
    if not time_text:
        return Occurrence(tuple(days))
    match = _TIMES.match(time_text)
    return _with_times(tuple(days), match["start"], match["end"]) if match else None


def _resolve_days(spec: str, published: date) -> list[date]:
    parts = _SPLIT_DAYS.split(spec)
    items, separators = parts[::2], parts[1::2]
    days: list[date] = []
    for i, item in enumerate(items):
        if item.strip().isdigit():
            day = _same_or_next_month(days[-1], int(item)) if days else None
        else:
            day = _resolve_one(item.strip(), published)
        if day is None:
            return []
        is_range_end = i > 0 and not re.fullmatch(_LIST, separators[i - 1], re.I)
        if is_range_end:
            start = days[-1]
            while day <= start:
                day += timedelta(days=7)
            days.extend(start + timedelta(days=n) for n in range(1, (day - start).days + 1))
        else:
            days.append(day)
    return days


def _same_or_next_month(previous: date, day_number: int) -> date | None:
    """Day `day_number` in `previous`'s month, or the next month if that would go backwards."""
    try:
        candidate = previous.replace(day=day_number)
        if candidate <= previous:
            month = previous.month % 12 + 1
            candidate = date(previous.year + (month == 1), month, day_number)
    except ValueError:  # e.g. "Feb. 28-31"
        return None
    return candidate


def _resolve_one(item: str, published: date) -> date | None:
    item = item.lower().rstrip(".")
    if m := re.fullmatch(r"([a-z]+)\.?\s+(\d{1,2})", item):
        candidate = date(published.year, _MONTHS.index(m[1][:3]) + 1, int(m[2]))
        if candidate < published - timedelta(days=60):  # a December article listing January
            candidate = candidate.replace(year=published.year + 1)
        return candidate
    if item[:3] in _WEEKDAYS:
        return published + timedelta(days=(_WEEKDAYS.index(item[:3]) - published.weekday()) % 7)
    return None


def _clock(text: str) -> tuple[int, int, str | None] | None:
    m = _TIME_TOKEN.match(text.strip())
    if not m:
        return None
    if m["word"]:
        return (12, 0, "p") if m["word"].lower() == "noon" else (12, 0, "a")
    return int(m["h"]), int(m["m"] or 0), m["mer"].lower() if m["mer"] else None


def _to_time(hour: int, minute: int, meridiem: str) -> time:
    return time(hour % 12 + (12 if meridiem == "p" else 0), minute)


def _with_times(days: tuple[date, ...], start_text: str, end_text: str | None) -> Occurrence | None:
    start = _clock(start_text)
    if start is None:
        return None
    if end_text is None:
        if start[2] is None:
            return None  # a bare "7" is too ambiguous
        return Occurrence(days, _to_time(start[0], start[1], start[2]))

    end = _clock(end_text)
    if end is None:
        return None
    end_time = _to_time(end[0], end[1], end[2] or "p")
    start_time = _to_time(start[0], start[1], start[2] or end[2] or "p")
    if start[2] is None and start_time > end_time:
        start_time = _to_time(start[0], start[1], "a")  # "11-2 p.m." means 11 a.m.
    return Occurrence(days, start_time, end_time)
