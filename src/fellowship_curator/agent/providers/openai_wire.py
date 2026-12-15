"""The OpenAI chat-completions message format, shared by every provider that speaks it:
Groq, and the app's bundled llama.cpp engine.

- tool arguments are a JSON-encoded *string*, and every tool call has an id;
- tool results are matched by `tool_call_id`, not by name;
- the stop reason is `finish_reason` ("stop", "tool_calls", "length");
- token counts are `usage.prompt_tokens` / `usage.completion_tokens`.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from fellowship_curator.agent.types import (
    ChatResult,
    Message,
    StopReason,
    ToolCall,
    ToolSpec,
    Usage,
    new_call_id,
)

_STOP: dict[str, StopReason] = {"stop": "stop", "tool_calls": "tool_calls", "length": "length"}


def request_body(messages: Sequence[Message], tools: Sequence[ToolSpec]) -> dict[str, Any]:
    body: dict[str, Any] = {
        "messages": [message_to_wire(m) for m in messages],
        "temperature": 0,
    }
    if tools:
        body["tools"] = [tool_to_wire(t) for t in tools]
    return body


def tool_to_wire(tool: ToolSpec) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": tool.name, "description": tool.description, "parameters": tool.parameters}}


def message_to_wire(message: Message) -> dict[str, Any]:
    wire: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        wire["tool_calls"] = [{"id": c.id, "type": "function", "function": {
            "name": c.name, "arguments": json.dumps(c.arguments)}} for c in message.tool_calls]
        wire["content"] = message.content or None
    if message.role == "tool":
        wire["tool_call_id"] = message.tool_call_id
    return wire


def message_from_wire(wire: dict[str, Any]) -> Message:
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


def result_from_wire(data: dict[str, Any], provider: str, model: str,
                     latency_s: float) -> ChatResult:
    choice = data["choices"][0]
    message = message_from_wire(choice["message"])
    usage = data.get("usage") or {}
    return ChatResult(
        message=message,
        usage=Usage(usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)),
        provider=provider,
        model=model,
        latency_s=latency_s,
        stop_reason=_STOP.get(choice.get("finish_reason") or "",
                              "tool_calls" if message.tool_calls else "stop"),
    )
