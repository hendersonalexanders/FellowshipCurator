from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from fellowship_curator import db
from fellowship_curator.models import ScrapedEvent
from fellowship_curator.repository import Repository

TZ = ZoneInfo("America/Chicago")
NOW = datetime(2026, 9, 23, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def no_modal_dialogs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A message box nobody expected would wait forever for a click: fail instead. Tests
    that expect one replace it with their own stand-in."""
    from PySide6.QtWidgets import QMessageBox

    def unexpected(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(f"Unexpected dialog: {args[1:3]}")

    for name in ("warning", "question", "information", "critical"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(unexpected))


@pytest.fixture
def repo() -> Iterator[Repository]:
    conn = db.connect(":memory:")
    yield Repository(conn)
    conn.close()


@pytest.fixture
def make_event() -> Callable[..., ScrapedEvent]:
    def _make(external_id: str = "evt-1", **overrides: Any) -> ScrapedEvent:
        fields: dict[str, Any] = {
            "external_id": external_id,
            "title": "Fall Potluck",
            "start": datetime(2026, 10, 10, 18, 0, tzinfo=TZ),
            "end": datetime(2026, 10, 10, 20, 0, tzinfo=TZ),
            "location": "Fellowship Hall",
            "cost_text": "Free",
            "url": "https://example.org/e/1",
            "summary": "Bring a dish.",
        }
        fields.update(overrides)
        return ScrapedEvent(**fields)

    return _make
