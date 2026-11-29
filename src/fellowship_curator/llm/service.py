"""The app's one entry point for local-model parsing, used by the LLM Parsing tab and
offered to integrations as `ctx.llm`.

    drafts = ctx.llm.extract_image(png_bytes, reference=date.today())
    events = ctx.llm.to_events(drafts, tz=TZ, id_prefix="my-source")

Everything runs on this computer: the bundled engine and a model the user downloaded.
Calls block (seconds on a graphics card, minutes on a processor), so call them from a
worker thread, which integrations already run in.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import date, tzinfo
from pathlib import Path

from fellowship_curator.llm.download import is_downloaded
from fellowship_curator.llm.drafts import DraftEvent, to_scraped
from fellowship_curator.llm.engine import Engine, EngineConfig, find_engine
from fellowship_curator.llm.extract import Part, extract, prepare_image, prepare_text
from fellowship_curator.llm.settings import LlmSettings
from fellowship_curator.models import ScrapedEvent

log = logging.getLogger(__name__)

type Progress = Callable[[str], None]


class LlmUnavailable(Exception):
    """Parsing isn't set up yet (no model downloaded) or the engine is missing."""


class LlmService:
    def __init__(self, models_root: Path, settings_path: Path, engine: Engine | None) -> None:
        self.models_root = models_root
        self.settings_path = settings_path
        self.engine = engine

    @classmethod
    def for_app(cls) -> LlmService:
        from fellowship_curator import paths

        exe = find_engine()
        if exe is None:
            log.warning("LLM engine not found; LLM parsing is unavailable")
        engine = Engine(exe, paths.log_path().parent / "llm-engine.log") if exe else None
        return cls(paths.models_dir(), paths.data_dir() / "llm.json", engine)

    # ---- settings -----------------------------------------------------------------------

    def settings(self) -> LlmSettings:
        return LlmSettings.load(self.settings_path)

    def save_settings(self, settings: LlmSettings) -> None:
        settings.save(self.settings_path)

    def unavailable_reason(self) -> str | None:
        if self.engine is None:
            return ("The parsing engine is missing from this installation. Reinstall "
                    "Fellowship Curator to restore it.")
        spec = self.settings().model
        if spec is None:
            return "No model is set up yet. Open the LLM Parsing tab to download one."
        if not is_downloaded(self.models_root, spec):
            return f"{spec.display_name} isn't downloaded. Open the LLM Parsing tab to get it."
        return None

    @property
    def ready(self) -> bool:
        return self.unavailable_reason() is None

    def config(self, device: str | None = None) -> EngineConfig:
        if reason := self.unavailable_reason():
            raise LlmUnavailable(reason)
        settings = self.settings()
        assert settings.model is not None
        return EngineConfig(settings.model, self.models_root, device or settings.device)

    # ---- parsing ------------------------------------------------------------------------

    def extract_image(
        self,
        data: bytes,
        reference: date,
        cancel: threading.Event | None = None,
        progress: Progress | None = None,
    ) -> list[DraftEvent]:
        """Events in an image (any common format; tall screenshots are read in parts)."""
        return self._run(prepare_image(data), reference, cancel, progress)

    def extract_text(
        self,
        text: str,
        reference: date,
        cancel: threading.Event | None = None,
        progress: Progress | None = None,
    ) -> list[DraftEvent]:
        """Events in plain text, e.g. a page's main content that resists normal parsing."""
        return self._run(prepare_text(text), reference, cancel, progress)

    def _run(
        self,
        parts: list[Part],
        reference: date,
        cancel: threading.Event | None,
        progress: Progress | None,
        device: str | None = None,
    ) -> list[DraftEvent]:
        config = self.config(device)
        assert self.engine is not None
        engine = self.engine
        stop = cancel or threading.Event()
        report = progress or (lambda message: None)

        def generate(body: dict[str, object], on_stream: Callable[[str, int], None]) -> str:
            return engine.generate(
                config, body, stop,
                on_loading=lambda: report(
                    f"Loading {config.model.display_name} (takes a moment the first time)…"),
                on_stream=on_stream,
            ).content

        return extract(parts, reference, generate, report)

    @staticmethod
    def to_events(
        drafts: list[DraftEvent], tz: tzinfo, source_label: str = "", id_prefix: str = "llm"
    ) -> list[ScrapedEvent]:
        """Drafts that are complete enough, as events for the Review Queue. Incomplete
        ones (no title or start date) are skipped: integrations have no one to fix them."""
        events = []
        for draft in drafts:
            if not draft.problems():
                if source_label and not draft.source_label:
                    draft = replace(draft, source_label=source_label)
                events.append(to_scraped(draft, tz, id_prefix))
        return events

    def shutdown(self) -> None:
        if self.engine:
            self.engine.stop()
