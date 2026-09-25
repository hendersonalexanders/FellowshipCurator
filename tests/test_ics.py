from collections.abc import Callable
from datetime import date, datetime, timedelta

from icalendar import Calendar

from fellowship_curator.export.ics import build_calendar
from fellowship_curator.models import ScrapedEvent
from fellowship_curator.repository import Repository
from tests.conftest import NOW, TZ

MakeEvent = Callable[..., ScrapedEvent]


def _export(repo: Repository) -> Calendar:
    accepted = repo.accepted(needs_export_only=True)
    raw = build_calendar(accepted, NOW).to_ical()
    repo.mark_exported([a.event.id for a in accepted])
    return Calendar.from_ical(raw)


def _accept_all(repo: Repository) -> None:
    repo.accept([i.version.id for i in repo.pending_queue()], NOW)


def test_timed_event_fields(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event()], NOW)
    _accept_all(repo)
    [vevent] = _export(repo).walk("VEVENT")

    assert str(vevent["SUMMARY"]) == "Fall Potluck"
    assert vevent.decoded("DTSTART") == datetime(2026, 10, 10, 18, 0, tzinfo=TZ)
    assert vevent["DTSTART"].params["TZID"] == "America/Chicago"
    assert vevent.decoded("DTEND") == datetime(2026, 10, 10, 20, 0, tzinfo=TZ)
    assert str(vevent["LOCATION"]) == "Fellowship Hall"
    assert str(vevent["DESCRIPTION"]).startswith("Cost: Free")
    assert "Source: https://example.org/e/1" in str(vevent["DESCRIPTION"])


def test_vtimezone_included(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event()], NOW)
    _accept_all(repo)
    [tz] = _export(repo).walk("VTIMEZONE")
    assert str(tz["TZID"]) == "America/Chicago"


def test_all_day_event_uses_exclusive_end(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event(start=date(2026, 10, 24), end=None)], NOW)
    _accept_all(repo)
    [vevent] = _export(repo).walk("VEVENT")

    assert vevent.decoded("DTSTART") == date(2026, 10, 24)
    assert vevent.decoded("DTEND") == date(2026, 10, 25)


def test_multi_day_all_day_end_is_inclusive(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event(start=date(2026, 10, 24), end=date(2026, 10, 25))], NOW)
    _accept_all(repo)
    [vevent] = _export(repo).walk("VEVENT")
    assert vevent.decoded("DTEND") == date(2026, 10, 26)


def test_missing_end_gets_default_duration(repo: Repository, make_event: MakeEvent) -> None:
    start = datetime(2026, 11, 7, 9, 30, tzinfo=TZ)
    repo.ingest("src", [make_event(start=start, end=None)], NOW)
    _accept_all(repo)
    [vevent] = _export(repo).walk("VEVENT")
    assert vevent.decoded("DTEND") == start + timedelta(hours=1)


def test_update_keeps_uid_and_bumps_sequence(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event()], NOW)
    _accept_all(repo)
    [first] = _export(repo).walk("VEVENT")

    repo.ingest("src", [make_event(start=datetime(2026, 10, 10, 19, 0, tzinfo=TZ))], NOW)
    _accept_all(repo)
    [second] = _export(repo).walk("VEVENT")

    assert str(first["UID"]) == str(second["UID"])
    assert int(first["SEQUENCE"]) == 0
    assert int(second["SEQUENCE"]) == 1
    assert second.decoded("DTSTART") == datetime(2026, 10, 10, 19, 0, tzinfo=TZ)


def test_pending_changes_only_export_is_empty_after_export(
    repo: Repository, make_event: MakeEvent
) -> None:
    repo.ingest("src", [make_event()], NOW)
    _accept_all(repo)
    _export(repo)
    assert list(_export(repo).walk("VEVENT")) == []
