"""The app's one entry point for local-model parsing, used by the LLM Parsing tab and
offered to integrations as `ctx.llm`.

    drafts = ctx.llm.extract_image(png_bytes, reference=date.today())
    events = ctx.llm.to_events(drafts, tz=TZ, id_prefix="my-source")

Everything runs on this computer: the bundled engine and a model the user downloaded.
Calls block (seconds on a graphics card, minutes on a processor), so call them from a
worker thread, which integrations already run in.
"""

from __future__ import annotations

import copy
import logging
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import date, tzinfo
from pathlib import Path

from fellowship_curator.llm.catalog import ModelSpec
from fellowship_curator.llm.download import is_downloaded
from fellowship_curator.llm.drafts import DraftEvent, to_scraped
from fellowship_curator.llm.engine import Engine, EngineConfig, find_engine
from fellowship_curator.llm.extract import Part, extract, prepare_image, prepare_text
from fellowship_curator.llm.hardware import list_devices
from fellowship_curator.llm.settings import CPU, LlmSettings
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
        # Used when a call passes no `cancel`: an integration run's own cancel (see bound()).
        self.default_cancel: threading.Event | None = None
        self._devices: dict[str, str] | None = None  # device name -> engine id, once looked up
        self._devices_lock = threading.Lock()

    def bound(self, cancel: threading.Event) -> LlmService:
        """This service with `cancel` as the default for every call, so an integration's
        Cancel button also stops its LLM parsing. Shares the engine and settings."""
        view = copy.copy(self)
        view.default_cancel = cancel
        return view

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
            return ("No model is set up yet. Open the Flyers & Screenshots tab to download "
                    "one.")
        if not is_downloaded(self.models_root, spec):
            return (f"{spec.display_name} isn't downloaded. Open the Flyers & Screenshots "
                    "tab to get it.")
        return None

    @property
    def ready(self) -> bool:
        return self.unavailable_reason() is None

    def model_summary(self) -> str | None:
        """The model in use and where it runs (e.g. Qwen3-VL 8B on NVIDIA GeForce RTX 4080),
        or None when no model is ready."""
        settings = self.settings()
        spec = settings.model
        if spec is None or not self.ready:
            return None
        where = settings.device_name or ("processor" if settings.device == CPU
                                         else settings.device)
        return f"{spec.display_name} on {where}"

    def config(self, device: str | None = None, model: ModelSpec | None = None) -> EngineConfig:
        """The engine setup for the saved model, or for `model` (evals compare models
        without changing what the person picked) on the saved device."""
        settings = self.settings()
        if model is None:
            if reason := self.unavailable_reason():
                raise LlmUnavailable(reason)
            assert settings.model is not None
            model = settings.model
        elif self.engine is None or not is_downloaded(self.models_root, model):
            raise LlmUnavailable(f"{model.display_name} isn't downloaded, or the engine is "
                                 "missing.")
        return EngineConfig(model, self.models_root, device or self._current_device(settings))

    def _current_device(self, settings: LlmSettings) -> str:
        """The saved graphics card's engine id now. Ids are positions ("Vulkan0") and can
        shift when drivers or hardware change, so the card is looked up by name; if it's
        gone, the processor is used until the next speed check."""
        if settings.device == CPU or not settings.device_name or self.engine is None:
            return settings.device
        with self._devices_lock:
            if self._devices is None:
                self._devices = {name: dev for dev, name, _ in list_devices(self.engine.exe)}
            devices = self._devices
        if not devices:  # couldn't ask the engine; trust the saved id
            return settings.device
        current = devices.get(settings.device_name)
        if current is None:
            log.warning("Graphics device %r not found; using the processor",
                        settings.device_name)
            return CPU
        if current != settings.device:
            log.info("%s is now %s (was %s)", settings.device_name, current, settings.device)
            settings.device = current
            self.save_settings(settings)
        return current

    # ---- parsing ------------------------------------------------------------------------

    def extract_image(
        self,
        data: bytes,
        reference: date,
        cancel: threading.Event | None = None,
        progress: Progress | None = None,
        warn: Progress | None = None,
    ) -> list[DraftEvent]:
        """Events in an image (any common format; tall screenshots are read in parts).
        `warn` hears about anything the caller should check, e.g. a list too long to
        read completely."""
        return self._run(prepare_image(data), reference, cancel, progress, warn)

    def extract_text(
        self,
        text: str,
        reference: date,
        cancel: threading.Event | None = None,
        progress: Progress | None = None,
        warn: Progress | None = None,
    ) -> list[DraftEvent]:
        """Events in plain text, e.g. a page's main content that resists normal parsing."""
        return self._run(prepare_text(text), reference, cancel, progress, warn)

    def _run(
        self,
        parts: list[Part],
        reference: date,
        cancel: threading.Event | None,
        progress: Progress | None,
        warn: Progress | None,
    ) -> list[DraftEvent]:
        config = self.config()
        assert self.engine is not None
        engine = self.engine
        stop = cancel or self.default_cancel or threading.Event()
        report = progress or (lambda message: None)

        def generate(
            body: dict[str, object], on_stream: Callable[[str, int], None]
        ) -> tuple[str, bool]:
            result = engine.generate(
                config, body, stop,
                on_loading=lambda: report(
                    f"Loading {config.model.display_name} (takes a moment the first time)…"),
                on_stream=on_stream,
            )
            return result.content, result.truncated

        return extract(parts, reference, generate, report, warn or log.warning)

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
