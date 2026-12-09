"""The agent's own message format. Providers translate to and from it; the loop, traces
and evals only ever see these types, never a vendor's wire format."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

Role = Literal["system", "user", "assistant", "tool"]

# Why the model stopped writing. "length" means it ran out of output tokens: the reply
# is cut off, even if it looks like a finished answer.
StopReason = Literal["stop", "tool_calls", "length"]


def new_call_id() -> str:
    return f"call_{uuid.uuid4().hex[:12]}"


@dataclass(frozen=True, slots=True)
class ToolCall:
    """The model asking for a tool to be run. Nothing runs until our code decides to."""

    name: str
    arguments: dict[str, Any]
    # Pairs this call with its result. OpenAI-style APIs require it; Ollama often omits
    # it, so providers make one up when it's missing.
    id: str = field(default_factory=new_call_id)


@dataclass(frozen=True, slots=True)
class Message:
    role: Role
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()  # role == "assistant" only
    tool_call_id: str | None = None  # role == "tool": the call this answers
    tool_name: str | None = None  # role == "tool": Ollama matches results by name

    @classmethod
    def system(cls, text: str) -> Message:
        return cls("system", text)

    @classmethod
    def user(cls, text: str) -> Message:
        return cls("user", text)

    @classmethod
    def tool_result(cls, call: ToolCall, content: str) -> Message:
        return cls("tool", content, tool_call_id=call.id, tool_name=call.name)


def message_to_dict(message: Message) -> dict[str, Any]:
    """JSON-safe, for saving a transcript (resume) and for traces."""
    data: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        data["tool_calls"] = [{"id": c.id, "name": c.name, "arguments": c.arguments}
                              for c in message.tool_calls]
    if message.tool_call_id:
        data["tool_call_id"] = message.tool_call_id
    if message.tool_name:
        data["tool_name"] = message.tool_name
    return data


def message_from_dict(data: dict[str, Any]) -> Message:
    return Message(
        role=data["role"],
        content=data.get("content", ""),
        tool_calls=tuple(ToolCall(c["name"], c["arguments"], c["id"])
                         for c in data.get("tool_calls", ())),
        tool_call_id=data.get("tool_call_id"),
        tool_name=data.get("tool_name"),
    )


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """What the model is told about a tool. `parameters` is a JSON Schema object."""

    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True, slots=True)
class ChatResult:
    """One model call: the assistant's reply plus what tracing and budgets need."""

    message: Message
    usage: Usage
    provider: str
    model: str
    latency_s: float
    stop_reason: StopReason = "stop"
