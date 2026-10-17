import logging
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from fellowship_curator.integrations import discover
from fellowship_curator.integrations.base import RunCancelled, RunContext
from fellowship_curator.integrations.http import PoliteClient, RobotsDisallowed
from fellowship_curator.integrations.sample import SampleIntegration
from fellowship_curator.repository import IngestStats, Repository
from fellowship_curator.runner import RunService, fetch_events


def _ctx(cancelled: bool = False) -> RunContext:
    return RunContext(
        http=PoliteClient(),
        log=logging.getLogger("test"),
        is_cancelled=lambda: cancelled,
        progress=lambda _msg: None,
    )


def test_discover_finds_sample() -> None:
    assert discover()["sample"] is SampleIntegration


def test_sample_v1_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FELLOWSHIP_SAMPLE_VARIANT", raising=False)
    events = {e.external_id: e for e in fetch_events(SampleIntegration, _ctx())}

    assert set(events) == {"fall-potluck-2026", "harvest-fair-2026", "volunteer-breakfast-2026"}
    assert events["harvest-fair-2026"].start == date(2026, 10, 24)
    breakfast = events["volunteer-breakfast-2026"]
    assert isinstance(breakfast.start, datetime)
    assert (breakfast.start.month, breakfast.start.day, breakfast.start.hour) == (11, 7, 9)


def test_sample_v2_update_flow(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FELLOWSHIP_SAMPLE_VARIANT", raising=False)
    assert repo.ingest("sample", fetch_events(SampleIntegration, _ctx())) == IngestStats(new=3)
    monkeypatch.setenv("FELLOWSHIP_SAMPLE_VARIANT", "2")
    stats = repo.ingest("sample", fetch_events(SampleIntegration, _ctx()))
    # potluck changed, fair whitespace-only, breakfast unchanged, concert new
    assert stats == IngestStats(new=1, updated=1, unchanged=2)


def test_cancel_stops_fetch() -> None:
    with pytest.raises(RunCancelled):
        fetch_events(SampleIntegration, _ctx(cancelled=True))


def test_cooldown(repo: Repository) -> None:
    class Weekly(SampleIntegration):
        id = "weekly"
        min_interval = timedelta(days=3)

    now = datetime(2026, 9, 23, tzinfo=UTC)
    clock = [now]
    service = RunService(repo, {"weekly": Weekly}, clock=lambda: clock[0])

    assert service.blocked_by_cooldown(["weekly"]) == {}
    service.complete("weekly", [])
    clock[0] = now + timedelta(days=1)
    assert service.blocked_by_cooldown(["weekly"]) == {"weekly": timedelta(days=2)}
    clock[0] = now + timedelta(days=3)
    assert service.blocked_by_cooldown(["weekly"]) == {}


def test_failed_run_counts_toward_cooldown(repo: Repository) -> None:
    class Weekly(SampleIntegration):
        id = "weekly"
        min_interval = timedelta(days=3)

    service = RunService(repo, {"weekly": Weekly})
    service.fail("weekly", "boom")
    assert "weekly" in service.blocked_by_cooldown(["weekly"])
    assert service.info("weekly").state.last_result == "Failed: boom"


def _client(handler: httpx.MockTransport) -> PoliteClient:
    return PoliteClient(transport=handler, sleep=lambda _s: None, min_delay=0, max_delay=0)


def test_polite_client_respects_robots() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        return httpx.Response(200, text="ok")

    with _client(httpx.MockTransport(handle)) as client:
        assert client.get_text("https://example.org/events") == "ok"
        with pytest.raises(RobotsDisallowed):
            client.get("https://example.org/private/page")


def test_polite_client_retries_once_on_5xx() -> None:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(503 if calls.count("/events") == 1 else 200, text="ok")

    with _client(httpx.MockTransport(handle)) as client:
        assert client.get_text("https://example.org/events") == "ok"
    assert calls.count("/events") == 2


def test_sample_hidden_in_release_builds(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from fellowship_curator.integrations import SHOW_DEV_ENV

    monkeypatch.delenv(SHOW_DEV_ENV, raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)  # what PyInstaller sets
    registry = discover()
    assert "sample" not in registry
    assert {"blockclub_chicago", "gallagher_way"} <= set(registry)

    monkeypatch.setenv(SHOW_DEV_ENV, "1")
    assert "sample" in discover()


def test_sample_shown_when_running_from_source() -> None:
    assert "sample" in discover()


def test_app_icon_is_packaged_with_the_code() -> None:
    from importlib.resources import files

    icon = files("fellowship_curator").joinpath("resources/icon.png")
    assert icon.is_file() and icon.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
