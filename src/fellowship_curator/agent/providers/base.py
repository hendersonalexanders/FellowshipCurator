"""The provider interface. Anything that can turn messages + tools into an assistant
message is a provider: Ollama, Groq, the bundled llama.cpp engine, or a scripted fake."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Protocol

from fellowship_curator.agent.types import ChatResult, Message, ToolSpec

# Room kept free for the reply. qwen3 with thinking off answers in a few hundred tokens.
REPLY_RESERVE = 1024
# A deliberately low characters-per-token ratio (English prose is ~4, JSON ~3), so the
# estimate errs towards "too long".
_CHARS_PER_TOKEN = 3


class ProviderError(Exception):
    """The provider couldn't answer. `retryable` says whether trying again could help
    (the fallback logic in milestone 6 reads it)."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def estimate_tokens(body: dict[str, Any]) -> int:
    """A rough, high-side token count for the messages and tool definitions in a request
    body (either wire format). Local engines have no cheap tokenizer call, so this counts
    characters; the chat template adds a little on top, which the low ratio covers."""
    text = json.dumps(body["messages"], ensure_ascii=False)
    if "tools" in body:
        text += json.dumps(body["tools"], ensure_ascii=False)
    return len(text) // _CHARS_PER_TOKEN + 1


def check_fits(body: dict[str, Any], window: int, model: str) -> None:
    """Refuse a request that probably won't fit `window` tokens with room for the reply.
    Not retryable: the same prompt won't fit next time either. A fallback provider with
    a bigger window (Groq) can still take over."""
    estimate = estimate_tokens(body)
    if estimate + REPLY_RESERVE > window:
        raise ProviderError(
            f"The conversation is too long for {model} (about {estimate:,} tokens; its "
            f"window is {window:,}, with {REPLY_RESERVE:,} kept for the reply), so it "
            "wasn't sent."
        )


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
