"""Groq's hosted models through its OpenAI-compatible chat API (the format itself is in
openai_wire.py, shared with the bundled engine).

The API key comes from the GROQ_API_KEY environment variable and is never stored by the
app. Groq's free tier needs no card; it is rate-limited (429), which counts as retryable.
Sending a request here sends the conversation, flyer text included, off this computer:
the app only uses Groq when the person has opted in.
"""

from __future__ import annotations

import os
import time
from collections.abc import Sequence
from typing import Any

import httpx

from fellowship_curator.agent.providers.base import ProviderError, check_inputs
from fellowship_curator.agent.providers.openai_wire import request_body, result_from_wire
from fellowship_curator.agent.types import ChatResult, Message, ToolSpec

API_URL = "https://api.groq.com/openai/v1"
KEY_ENV = "GROQ_API_KEY"
MODEL_ENV = "GROQ_MODEL"
DEFAULT_MODEL = "llama-3.3-70b-versatile"


class GroqProvider:
    name = "groq"

    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        *,
        base_url: str = API_URL,
        timeout: float = 60.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.model = model or os.environ.get(MODEL_ENV) or DEFAULT_MODEL
        self._key = api_key if api_key is not None else os.environ.get(KEY_ENV, "")
        self._client = client or httpx.Client(base_url=base_url, timeout=timeout)

    @classmethod
    def configured(cls) -> bool:
        return bool(os.environ.get(KEY_ENV))

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> ChatResult:
        check_inputs(messages, tools)
        if not self._key:
            raise ProviderError(f"Groq isn't set up: no {KEY_ENV} environment variable.")
        body: dict[str, Any] = {"model": self.model, **request_body(messages, tools)}

        started = time.perf_counter()
        try:
            response = self._client.post(
                "/chat/completions", json=body, headers={"Authorization": f"Bearer {self._key}"})
        except httpx.TimeoutException as e:
            raise ProviderError("Groq took too long to answer.", retryable=True) from e
        except httpx.TransportError as e:
            raise ProviderError(f"Couldn't reach Groq: {e}", retryable=True) from e
        latency = time.perf_counter() - started

        if response.status_code in (401, 403):
            raise ProviderError("Groq refused the API key.")
        if response.status_code == 429:
            raise ProviderError("Groq's free-tier rate limit was hit.", retryable=True)
        if response.is_error:
            raise ProviderError(f"Groq returned {response.status_code}: {response.text[:300]}",
                                retryable=response.status_code >= 500)

        return result_from_wire(response.json(), self.name, self.model, latency)
