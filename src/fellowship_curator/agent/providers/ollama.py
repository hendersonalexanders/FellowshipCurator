"""Ollama's native chat API (/api/chat), not its OpenAI-compatible endpoint: Groq will
use the OpenAI format, so the two providers exercise the abstraction from both sides.

Differences from the OpenAI format this file smooths over:
- tool arguments arrive as a JSON object, not a JSON-encoded string;
- tool calls may have no id, and tool results are matched by `tool_name`;
- token counts are `prompt_eval_count` / `eval_count`.
"""

from __future__ import annotations

import json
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

DEFAULT_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen3:8b"

# Ollama cuts a prompt that doesn't fit its context window without any error, so a long
# conversation would lose its start (instructions, the request, earlier tool results).
# We set the window explicitly instead of relying on Ollama's default (which has changed
# between versions), and refuse prompts that probably won't fit.
# 8192 tokens of qwen3:8b KV cache is about 1.2 GB of RAM: affordable on a CPU-only PC.
DEFAULT_NUM_CTX = 8192
# Room kept free for the reply. qwen3 with thinking off answers in a few hundred tokens.
REPLY_RESERVE = 1024
# A deliberately low characters-per-token ratio (English prose is ~4, JSON ~3), so the
# estimate errs towards "too long".
_CHARS_PER_TOKEN = 3


class OllamaProvider:
    name = "ollama"

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_URL,
        *,
        timeout: float = 300.0,  # the first call loads the model; CPU-only machines are slow
        think: bool | None = False,  # qwen3 "thinking": better reasoning, much slower
        num_ctx: int = DEFAULT_NUM_CTX,
        client: httpx.Client | None = None,
    ) -> None:
        if num_ctx <= REPLY_RESERVE:
            raise ValueError(f"num_ctx must be more than {REPLY_RESERVE}, got {num_ctx}")
        self.model = model
        self.think = think
        self.num_ctx = num_ctx
        self._client = client or httpx.Client(base_url=base_url, timeout=timeout)

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> ChatResult:
        check_inputs(messages, tools)
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [_message_to_wire(m) for m in messages],
            "stream": False,
            "options": {"temperature": 0, "num_ctx": self.num_ctx},
        }
        if tools:
            body["tools"] = [_tool_to_wire(t) for t in tools]
        if self.think is not None:
            body["think"] = self.think

        estimate = estimate_tokens(body)
        if estimate + REPLY_RESERVE > self.num_ctx:
            # Not retryable: the same prompt won't fit next time either. A fallback
            # provider with a bigger window (Groq) can still take over.
            raise ProviderError(
                f"The conversation is too long for the local model (about {estimate:,} "
                f"tokens; its window is {self.num_ctx:,}, with {REPLY_RESERVE:,} kept "
                f"for the reply). Ollama would silently drop part of it, so it wasn't sent."
            )

        started = time.perf_counter()
        try:
            response = self._client.post("/api/chat", json=body)
        except httpx.ConnectError as e:
            raise ProviderError(
                "Ollama isn't running. Start it (the Ollama app, or `ollama serve`) and try again."
            ) from e
        except httpx.TimeoutException as e:
            raise ProviderError("Ollama took too long to answer.", retryable=True) from e
        latency = time.perf_counter() - started

        if response.status_code == 404:
            raise ProviderError(
                f"Model {self.model!r} isn't installed: `ollama pull {self.model}`."
            )
        if response.is_error:
            raise ProviderError(
                f"Ollama returned {response.status_code}: {response.text[:300]}",
                retryable=response.status_code >= 500,
            )

        data = response.json()
        message = _message_from_wire(data["message"])
        stop: StopReason = "tool_calls" if message.tool_calls else "stop"
        if data.get("done_reason") == "length":
            stop = "length"
        return ChatResult(
            message=message,
            usage=Usage(data.get("prompt_eval_count", 0), data.get("eval_count", 0)),
            provider=self.name,
            model=self.model,
            latency_s=latency,
            stop_reason=stop,
        )


def estimate_tokens(body: dict[str, Any]) -> int:
    """A rough, high-side token count for the messages and tool definitions in a request.
    Ollama has no tokenizer endpoint, so this counts characters; the chat template adds a
    little on top, which the low characters-per-token ratio covers."""
    text = json.dumps(body["messages"], ensure_ascii=False)
    if "tools" in body:
        text += json.dumps(body["tools"], ensure_ascii=False)
    return len(text) // _CHARS_PER_TOKEN + 1


def _tool_to_wire(tool: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        },
    }


def _message_to_wire(message: Message) -> dict[str, Any]:
    wire: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        wire["tool_calls"] = [
            {"function": {"name": c.name, "arguments": c.arguments}} for c in message.tool_calls
        ]
    if message.role == "tool" and message.tool_name:
        wire["tool_name"] = message.tool_name
    return wire


def _message_from_wire(wire: dict[str, Any]) -> Message:
    calls = []
    for raw in wire.get("tool_calls") or []:
        function = raw["function"]
        arguments = function.get("arguments") or {}
        if isinstance(arguments, str):  # some models/versions send a JSON string anyway
            arguments = json.loads(arguments)
        calls.append(ToolCall(function["name"], arguments, raw.get("id") or new_call_id()))
    return Message("assistant", wire.get("content") or "", tool_calls=tuple(calls))
