"""Groq's hosted models through its OpenAI-compatible chat API.

Differences from Ollama's native API that this file smooths over:
- tool arguments are a JSON-encoded *string*, and every tool call has an id;
- tool results are matched by `tool_call_id`, not by name;
- the stop reason is `finish_reason` ("stop", "tool_calls", "length");
- token counts are `usage.prompt_tokens` / `usage.completion_tokens`.

The API key comes from the GROQ_API_KEY environment variable and is never stored by the
app. Groq's free tier needs no card; it is rate-limited (429), which counts as retryable.
Sending a request here sends the conversation, flyer text included, off this computer:
the app only uses Groq when the person has opted in.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Sequence
from typing import Any

import httpx

from fellowship_curator.agent.providers.base import ProviderError, check_inputs
from fellowship_curator.agent.types import (
    ChatResult,
    Message,
    StopReason,
    ToolCall,
    ToolSpec,
    Usage,
    new_call_id,
)

API_URL = "https://api.groq.com/openai/v1"
KEY_ENV = "GROQ_API_KEY"
MODEL_ENV = "GROQ_MODEL"
DEFAULT_MODEL = "llama-3.3-70b-versatile"
_STOP: dict[str, StopReason] = {"stop": "stop", "tool_calls": "tool_calls", "length": "length"}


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
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [_message_to_wire(m) for m in messages],
            "temperature": 0,
        }
        if tools:
            body["tools"] = [{"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.parameters}}
                for t in tools]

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

        data = response.json()
        choice = data["choices"][0]
        message = _message_from_wire(choice["message"])
        usage = data.get("usage") or {}
        return ChatResult(
            message=message,
            usage=Usage(usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)),
            provider=self.name,
            model=self.model,
            latency_s=latency,
            stop_reason=_STOP.get(choice.get("finish_reason") or "",
                                  "tool_calls" if message.tool_calls else "stop"),
        )


def _message_to_wire(message: Message) -> dict[str, Any]:
    wire: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        wire["tool_calls"] = [{"id": c.id, "type": "function", "function": {
            "name": c.name, "arguments": json.dumps(c.arguments)}} for c in message.tool_calls]
        wire["content"] = message.content or None
    if message.role == "tool":
        wire["tool_call_id"] = message.tool_call_id
    return wire


def _message_from_wire(wire: dict[str, Any]) -> Message:
    calls = []
    for raw in wire.get("tool_calls") or []:
        function = raw["function"]
        arguments = function.get("arguments") or "{}"
        try:
            parsed = json.loads(arguments) if isinstance(arguments, str) else arguments
        except json.JSONDecodeError:
            parsed = {"_unparsed": arguments}  # dispatch reports it as invalid arguments
        calls.append(ToolCall(function["name"], parsed if isinstance(parsed, dict) else {},
                              raw.get("id") or new_call_id()))
    return Message("assistant", wire.get("content") or "", tool_calls=tuple(calls))
