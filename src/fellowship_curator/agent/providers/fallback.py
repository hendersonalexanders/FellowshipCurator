"""Try providers in order: when one fails (after its own retries), move to the next.

Once a run has switched, it stays on the fallback: flip-flopping between two models
mid-conversation makes the agent's behaviour harder to predict and to debug. Create a
new FallbackProvider for each run so every run starts on the first (local) provider.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence

from fellowship_curator.agent.providers.base import LLMProvider, ProviderError
from fellowship_curator.agent.types import ChatResult, Message, ToolSpec

log = logging.getLogger(__name__)

type SwitchListener = Callable[[LLMProvider, LLMProvider, ProviderError], None]


class FallbackProvider:
    def __init__(self, providers: Sequence[LLMProvider],
                 on_switch: SwitchListener | None = None) -> None:
        if not providers:
            raise ValueError("FallbackProvider needs at least one provider")
        self.providers = list(providers)
        self._index = 0
        self._on_switch = on_switch

    @property
    def current(self) -> LLMProvider:
        return self.providers[self._index]

    @property
    def name(self) -> str:
        return self.current.name

    @property
    def model(self) -> str:
        return self.current.model

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> ChatResult:
        errors: list[str] = []
        while True:
            provider = self.current
            try:
                return provider.chat(messages, tools)
            except ProviderError as e:
                errors.append(f"{provider.name}: {e}")
                if self._index + 1 >= len(self.providers):
                    raise ProviderError(" / ".join(errors), retryable=e.retryable) from e
                self._index += 1
                log.warning("Switching from %s to %s: %s", provider.name, self.current.name, e)
                if self._on_switch:
                    self._on_switch(provider, self.current, e)
