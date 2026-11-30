"""Which model and device the user picked. Stored as JSON next to the database so the
UI and integrations (which run in worker threads) read the same choice."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

from fellowship_curator.llm.catalog import BY_ID, ModelSpec

log = logging.getLogger(__name__)

CPU = "none"  # the engine's device name for "don't use a graphics card"


@dataclass(slots=True)
class LlmSettings:
    model_id: str | None = None
    device: str = CPU  # "Vulkan0", ... or CPU
    device_name: str = ""  # to re-find the device if its number changes
    # From the last speed check, for time estimates: writing time per event, and reading
    # time for a typical image.
    seconds_per_event: float | None = None
    image_seconds: float | None = None

    def estimate(self, events: int) -> float | None:
        if self.seconds_per_event is None:
            return None
        return (self.image_seconds or 0) + events * self.seconds_per_event

    @property
    def model(self) -> ModelSpec | None:
        return BY_ID.get(self.model_id) if self.model_id else None

    @classmethod
    def load(cls, path: Path) -> LlmSettings:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
            return cls(**known)
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError, TypeError):
            log.exception("Ignoring unreadable LLM settings at %s", path)
            return cls()

    def save(self, path: Path) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        tmp.replace(path)
