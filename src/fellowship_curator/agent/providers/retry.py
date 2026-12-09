"""Retries with exponential backoff and jitter, as a provider that wraps another.

Only errors marked `retryable` are retried: timeouts, rate limits (429) and server
errors (5xx). "Ollama isn't running", a missing model or a bad API key fail at once:
waiting won't fix them, though a fallback provider might.

Jitter spreads retries out so many clients that failed together don't all retry at the
same instant and knock the server over again.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Sequence

from fellowship_curator.agent.providers.base import LLMProvider, ProviderError
from fellowship_curator.agent.types import ChatResult, Message, ToolSpec

log = logging.getLogger(__name__)


class RetryingProvider:
    def __init__(
        self,
        inner: LLMProvider,
        attempts: int = 3,
        base_delay: float = 1.0,
        max_delay: float = 10.0,
        *,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self.inner = inner
        self.attempts = attempts
        self.base_delay, self.max_delay = base_delay, max_delay
        self._sleep, self._jitter = sleep, jitter

    @property
    def name(self) -> str:
        return self.inner.name

    @property
    def model(self) -> str:
        return self.inner.model

    def delay(self, attempt: int) -> float:
        """Before retry number `attempt` (1, 2, ...): half fixed, half random ("equal
        jitter"), doubling each time up to max_delay."""
        ceiling = min(self.max_delay, self.base_delay * 2.0 ** (attempt - 1))
        return ceiling / 2 + ceiling / 2 * self._jitter()

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> ChatResult:
        for attempt in range(1, self.attempts + 1):
            try:
                return self.inner.chat(messages, tools)
            except ProviderError as e:
                if not e.retryable or attempt == self.attempts:
                    raise
                wait = self.delay(attempt)
                log.warning("%s failed (%s); retrying in %.1fs", self.name, e, wait)
                self._sleep(wait)
        raise AssertionError("unreachable")
