"""The agent's own message format. Providers translate to and from it; the loop, traces
and evals only ever see these types, never a vendor's wire format."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Literal

Role = Literal["system", "user", "assistant", "tool"]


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
