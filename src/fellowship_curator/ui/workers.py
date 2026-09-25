"""Background fetching so network/parsing never blocks the UI thread.

The worker only fetches; results are delivered by signal to the UI thread, which owns the
SQLite connection and does the ingest.
"""

import logging
import threading

from PySide6.QtCore import QObject, QRunnable, Signal

from fellowship_curator.integrations.base import Integration, RunCancelled, RunContext
from fellowship_curator.integrations.http import PoliteClient
from fellowship_curator.runner import fetch_events

log = logging.getLogger(__name__)


class FetchSignals(QObject):
    progress = Signal(str, str)  # integration id, message
    succeeded = Signal(str, list)  # integration id, list[ScrapedEvent]
    failed = Signal(str, str)  # integration id, error
    done = Signal()


class FetchWorker(QRunnable):
    def __init__(self, integrations: list[type[Integration]]) -> None:
        super().__init__()
        self.signals = FetchSignals()
        self._integrations = integrations
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            with PoliteClient() as http:
                for cls in self._integrations:
                    if self._cancel.is_set():
                        break  # never started: no request made, no cooldown recorded
                    self._run_one(cls, http)
        finally:
            self.signals.done.emit()

    def _run_one(self, cls: type[Integration], http: PoliteClient) -> None:
        ctx = RunContext(
            http=http,
            log=logging.getLogger(f"integration.{cls.id}"),
            is_cancelled=self._cancel.is_set,
            progress=lambda message: self.signals.progress.emit(cls.id, message),
        )
        self.signals.progress.emit(cls.id, "Starting")
        try:
            events = fetch_events(cls, ctx)
        except RunCancelled:
            self.signals.failed.emit(cls.id, "Cancelled")
        except Exception as exc:
            log.exception("Integration %s failed", cls.id)
            self.signals.failed.emit(cls.id, f"{type(exc).__name__}: {exc}")
        else:
            self.signals.succeeded.emit(cls.id, events)
