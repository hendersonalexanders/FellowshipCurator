"""The contract every integration implements."""

import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import ClassVar

from fellowship_curator.integrations.http import PoliteClient
from fellowship_curator.models import ScrapedEvent


class RunCancelled(Exception):
    pass


@dataclass(frozen=True, slots=True)
class RunContext:
    http: PoliteClient
    log: logging.Logger
    is_cancelled: Callable[[], bool]
    progress: Callable[[str], None]

    def check_cancelled(self) -> None:
        if self.is_cancelled():
            raise RunCancelled


class Integration(ABC):
    """A source of events. Subclass, set the class vars, and implement `fetch`.

    Integrations never run on a schedule: only when the user presses Run. `min_interval`
    is enforced between runs so a source is hit at most about once or twice a week.
    Use `ctx.http` for every request; don't create your own HTTP client.
    """

    id: ClassVar[str]
    display_name: ClassVar[str]
    description: ClassVar[str] = ""
    min_interval: ClassVar[timedelta] = timedelta(days=3)
    enabled_by_default: ClassVar[bool] = True
    # Developer tools (e.g. the offline Sample) are left out of packaged release builds.
    dev_only: ClassVar[bool] = False

    @abstractmethod
    def fetch(self, ctx: RunContext) -> Iterable[ScrapedEvent]:
        """Yield events. Call `ctx.check_cancelled()` between pages/requests."""
