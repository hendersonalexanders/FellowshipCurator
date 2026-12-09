"""The provider interface. Anything that can turn messages + tools into an assistant
message is a provider: Ollama, Groq, the bundled llama.cpp engine, or a scripted fake."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from fellowship_curator.agent.types import ChatResult, Message, ToolSpec


class ProviderError(Exception):
    """The provider couldn't answer. `retryable` says whether trying again could help
    (the fallback logic in milestone 6 reads it)."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def check_inputs(messages: Sequence[object], tools: Sequence[object]) -> None:
    """Fail clearly on the wrong kind of argument (mypy catches this too, but only if it
    runs). Every provider calls this first, the scripted fake included, so tests fail on
    the same mistakes a real run would."""
    for message in messages:
        if not isinstance(message, Message):
            raise TypeError(f"messages must be Message objects, got {message!r}")
    for tool in tools:
        if not isinstance(tool, ToolSpec):
            raise TypeError(
                f"tools must be ToolSpec objects (what the model is told about a tool), "
                f"got {tool!r}. A dict of functions is what *you* use to run tools."
            )


class LLMProvider(Protocol):
    # Read-only, so wrappers (retry, fallback) can report the provider they wrap.
    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> ChatResult:
        ...
