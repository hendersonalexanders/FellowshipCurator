"""Local-model (LLM) parsing of event images and text. See `service.LlmService`."""

from fellowship_curator.llm.drafts import DraftEvent
from fellowship_curator.llm.service import LlmService, LlmUnavailable

__all__ = ["DraftEvent", "LlmService", "LlmUnavailable"]
