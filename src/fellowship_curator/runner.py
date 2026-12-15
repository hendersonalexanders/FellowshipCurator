"""Running integrations.

Fetching (network, parsing) is thread-safe and touches no database, so the UI can run it in
a worker. Bookkeeping (cooldowns, ingest, run records) goes through `RunService` on the
thread that owns the SQLite connection.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fellowship_curator.integrations import Registry
from fellowship_curator.integrations.base import Integration, RunContext
from fellowship_curator.models import ScrapedEvent, SourceFetch
from fellowship_curator.repository import IngestStats, IntegrationState, Repository


def fetch_events(integration_cls: type[Integration], ctx: RunContext) -> list[ScrapedEvent]:
    events: list[ScrapedEvent] = []
    for event in integration_cls().fetch(ctx):
        ctx.check_cancelled()
        events.append(event)
    return events


@dataclass(frozen=True, slots=True)
class IntegrationInfo:
    cls: type[Integration]
    state: IntegrationState
    cooldown_remaining: timedelta | None


class RunService:
    def __init__(
        self,
        repo: Repository,
        registry: Registry,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self.registry = registry
        self._clock = clock

    def info(self, integration_id: str) -> IntegrationInfo:
        cls = self.registry[integration_id]
        state = self._repo.integration_state(cls.id, cls.enabled_by_default)
        return IntegrationInfo(cls, state, self._cooldown(cls, state))

    def all_info(self) -> list[IntegrationInfo]:
        infos = [self.info(i) for i in self.registry]
        return sorted(infos, key=lambda i: i.cls.display_name.casefold())

    def set_enabled(self, integration_id: str, enabled: bool) -> None:
        self._repo.set_integration_enabled(integration_id, enabled)

    def blocked_by_cooldown(self, integration_ids: list[str]) -> dict[str, timedelta]:
        blocked: dict[str, timedelta] = {}
        for iid in integration_ids:
            remaining = self.info(iid).cooldown_remaining
            if remaining is not None:
                blocked[iid] = remaining
        return blocked

    def complete(self, integration_id: str, events: list[ScrapedEvent]) -> IngestStats:
        now = self._clock()
        stats = self._repo.ingest(integration_id, events, now)
        self._repo.save_fetch(integration_id, events, now)
        self._record(integration_id, now, f"OK: {stats}")
        return stats

    def record_fetch(self, integration_id: str, events: list[ScrapedEvent]) -> SourceFetch:
        """A fetch for the assistant: it counts toward the cooldown and is saved, but adds
        nothing to the Review Queue. The person picks what to add."""
        now = self._clock()
        fetch = self._repo.save_fetch(integration_id, events, now)
        self._record(integration_id, now, f"OK: {len(events)} fetched for the assistant")
        return fetch

    def fail(self, integration_id: str, error: str) -> None:
        # A failed run still counts toward the cooldown: the site was contacted either way.
        self._record(integration_id, self._clock(), f"Failed: {error}")

    def _record(self, integration_id: str, now: datetime, result: str) -> None:
        cls = self.registry[integration_id]
        enabled = self._repo.integration_state(cls.id, cls.enabled_by_default).enabled
        self._repo.record_integration_run(integration_id, enabled, now, result)

    def _cooldown(self, cls: type[Integration], state: IntegrationState) -> timedelta | None:
        if state.last_run_at is None:
            return None
        remaining = state.last_run_at + cls.min_interval - self._clock()
        return remaining if remaining > timedelta(0) else None
