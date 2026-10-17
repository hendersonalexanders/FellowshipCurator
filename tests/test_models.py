from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal

import pytest

from fellowship_curator.fingerprint import fingerprint
from fellowship_curator.integrations.helpers import parse_cost
from fellowship_curator.models import ScrapedEvent

MakeEvent = Callable[..., ScrapedEvent]


def test_naive_datetime_rejected(make_event: MakeEvent) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        make_event(start=datetime(2026, 10, 10, 18, 0), end=None)


def test_mixed_date_and_datetime_rejected(make_event: MakeEvent) -> None:
    with pytest.raises(ValueError):
        make_event(start=date(2026, 10, 10))


def test_payload_roundtrip(make_event: MakeEvent) -> None:
    event = make_event(cost_min=Decimal("5.50"), cost_max=Decimal(10))
    assert ScrapedEvent.from_payload(event.to_payload()) == event


def test_fingerprint_ignores_whitespace_and_raw(make_event: MakeEvent) -> None:
    a = make_event(summary="Bring  a\n dish.", raw={"x": 1})
    b = make_event(summary="Bring a dish.")
    assert fingerprint(a) == fingerprint(b)


def test_fingerprint_detects_material_change(make_event: MakeEvent) -> None:
    assert fingerprint(make_event()) != fingerprint(make_event(location="Elsewhere"))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Free", (Decimal(0), Decimal(0))),
        ("$15", (Decimal(15), Decimal(15))),
        ("$12 ($8 kids)", (Decimal(8), Decimal(12))),
        ("$1,250.00 per table", (Decimal("1250.00"), Decimal("1250.00"))),
        ("Free (offering collected)", (Decimal(0), Decimal(0))),
        ("Call for pricing", (None, None)),
    ],
)
def test_parse_cost(text: str, expected: tuple[Decimal | None, Decimal | None]) -> None:
    assert parse_cost(text) == expected


@pytest.mark.parametrize(
    ("location", "pinned"),
    [
        (
            "North Lincoln Avenue from Sunnyside to Lawrence Avenues, Lincoln Square",
            "North Lincoln Avenue & Sunnyside Avenue, Lincoln Square",
        ),
        (
            "East 47th Street from South Wabash to South Cottage Grove avenues, Bronzeville",
            "East 47th Street & South Wabash Avenue, Bronzeville",
        ),
        (
            "North Milwaukee Avenue between the North/Damen intersection and Ashland Avenue",
            "North & Damen",
        ),
        ("St. Alphonsus Church, 1429 W. Wellington Ave., Lakeview", None),
        ("Various locations, Andersonville", None),
        ("Music from the Heart Hall, 100 Main St.", None),  # "from" but not a street range
    ],
)
def test_pin_street_range(location: str, pinned: str | None) -> None:
    from fellowship_curator.integrations.helpers import pin_street_range

    result, area = pin_street_range(location)
    if pinned is None:
        assert (result, area) == (location, None)
    else:
        assert (result, area) == (pinned, location)
