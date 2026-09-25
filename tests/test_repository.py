from collections.abc import Callable
from datetime import date, datetime

import pytest

from fellowship_curator.models import ChangeKind, Decision, ScrapedEvent
from fellowship_curator.repository import IngestStats, Repository, make_uid
from tests.conftest import NOW, TZ

MakeEvent = Callable[..., ScrapedEvent]


def _pending(repo: Repository) -> list[int]:
    return [item.version.id for item in repo.pending_queue()]


def test_new_event_is_queued_as_new(repo: Repository, make_event: MakeEvent) -> None:
    stats = repo.ingest("src", [make_event()], NOW)

    assert stats == IngestStats(new=1)
    [item] = repo.pending_queue()
    assert item.kind is ChangeKind.NEW
    assert item.baseline is None
    assert item.event.uid == make_uid("src", "evt-1")
    assert item.version.data == make_event()


def test_rescrape_unchanged_is_noop(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event()], NOW)
    stats = repo.ingest("src", [make_event(title="  Fall   Potluck ")], NOW)

    assert stats == IngestStats(unchanged=1)
    assert len(repo.pending_queue()) == 1


def test_same_external_id_in_different_sources_are_distinct(
    repo: Repository, make_event: MakeEvent
) -> None:
    stats = repo.ingest("a", [make_event()], NOW) + repo.ingest("b", [make_event()], NOW)
    assert stats == IngestStats(new=2)


def test_accepted_then_unchanged_stays_accepted(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event()], NOW)
    repo.accept(_pending(repo), NOW)
    stats = repo.ingest("src", [make_event()], NOW)

    assert stats == IngestStats(unchanged=1)
    assert repo.pending_queue() == []
    assert len(repo.accepted()) == 1


def test_rejected_content_never_requeues(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event()], NOW)
    repo.reject(_pending(repo), NOW)
    repo.ingest("src", [make_event()], NOW)

    assert repo.pending_queue() == []


def test_changed_event_requeued_as_update_with_baseline(
    repo: Repository, make_event: MakeEvent
) -> None:
    repo.ingest("src", [make_event()], NOW)
    repo.accept(_pending(repo), NOW)
    stats = repo.ingest("src", [make_event(cost_text="$5")], NOW)

    assert stats == IngestStats(updated=1)
    [item] = repo.pending_queue()
    assert item.kind is ChangeKind.UPDATED
    assert item.baseline == make_event()
    assert item.version.data.cost_text == "$5"
    # Accepted list still shows the previously accepted content until the update is accepted.
    [accepted] = repo.accepted()
    assert accepted.data.cost_text == "Free"


def test_newer_change_supersedes_older_pending(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event()], NOW)
    first = _pending(repo)
    repo.ingest("src", [make_event(cost_text="$5")], NOW)

    [item] = repo.pending_queue()
    assert item.version.data.cost_text == "$5"
    assert repo.get_version(first[0]).decision is Decision.SUPERSEDED


def test_revert_to_accepted_content_drops_pending_change(
    repo: Repository, make_event: MakeEvent
) -> None:
    repo.ingest("src", [make_event()], NOW)
    repo.accept(_pending(repo), NOW)
    repo.ingest("src", [make_event(cost_text="$5")], NOW)
    stats = repo.ingest("src", [make_event()], NOW)

    assert stats == IngestStats(unchanged=1)
    assert repo.pending_queue() == []


def test_revert_to_older_accepted_content_is_an_update(
    repo: Repository, make_event: MakeEvent
) -> None:
    repo.ingest("src", [make_event()], NOW)
    repo.accept(_pending(repo), NOW)
    repo.ingest("src", [make_event(cost_text="$5")], NOW)
    repo.accept(_pending(repo), NOW)
    stats = repo.ingest("src", [make_event()], NOW)

    assert stats == IngestStats(updated=1)


def test_rejecting_update_keeps_previous_acceptance(
    repo: Repository, make_event: MakeEvent
) -> None:
    repo.ingest("src", [make_event()], NOW)
    repo.accept(_pending(repo), NOW)
    repo.ingest("src", [make_event(cost_text="$5")], NOW)
    repo.reject(_pending(repo), NOW)
    repo.ingest("src", [make_event(cost_text="$5")], NOW)

    assert repo.pending_queue() == []
    [accepted] = repo.accepted()
    assert accepted.data.cost_text == "Free"


def test_sequence_bumps_only_after_export(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event()], NOW)
    repo.accept(_pending(repo), NOW)
    [accepted] = repo.accepted()
    assert accepted.event.sequence == 0
    assert accepted.needs_export

    repo.mark_exported([accepted.event.id])
    assert repo.accepted(needs_export_only=True) == []

    repo.ingest("src", [make_event(cost_text="$5")], NOW)
    repo.accept(_pending(repo), NOW)
    [accepted] = repo.accepted(needs_export_only=True)
    assert accepted.event.sequence == 1
    assert accepted.event.uid == make_uid("src", "evt-1")


def test_sequence_not_bumped_for_changes_before_first_export(
    repo: Repository, make_event: MakeEvent
) -> None:
    repo.ingest("src", [make_event()], NOW)
    repo.accept(_pending(repo), NOW)
    repo.ingest("src", [make_event(cost_text="$5")], NOW)
    repo.accept(_pending(repo), NOW)

    [accepted] = repo.accepted()
    assert accepted.event.sequence == 0


def test_remove_accepted(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event()], NOW)
    repo.accept(_pending(repo), NOW)
    [accepted] = repo.accepted()
    repo.mark_exported([accepted.event.id])

    assert repo.remove_accepted(accepted.event.id, NOW) is True
    assert repo.accepted() == []
    # Removing counts as rejecting that content.
    repo.ingest("src", [make_event()], NOW)
    assert repo.pending_queue() == []


def test_accept_non_pending_raises(repo: Repository, make_event: MakeEvent) -> None:
    repo.ingest("src", [make_event()], NOW)
    ids = _pending(repo)
    repo.reject(ids, NOW)
    with pytest.raises(ValueError):
        repo.accept(ids, NOW)


def test_all_day_and_timezone_roundtrip(repo: Repository, make_event: MakeEvent) -> None:
    all_day = make_event("a", start=date(2026, 10, 24), end=None)
    timed = make_event("b", start=datetime(2026, 11, 7, 9, 30, tzinfo=TZ), end=None)
    repo.ingest("src", [all_day, timed], NOW)

    stored = {item.version.data.external_id: item.version.data for item in repo.pending_queue()}
    assert stored["a"] == all_day and stored["a"].all_day
    assert stored["b"] == timed
    assert stored["b"].start.tzinfo == TZ  # type: ignore[union-attr]


def test_integration_state(repo: Repository) -> None:
    assert repo.integration_state("x", default_enabled=True).enabled is True
    repo.set_integration_enabled("x", False)
    repo.record_integration_run("x", False, NOW, "OK")
    state = repo.integration_state("x", default_enabled=True)
    assert (state.enabled, state.last_run_at, state.last_result) == (False, NOW, "OK")
