"""A provider that plays back canned replies. Tests of the loop's control flow use it so
they're fast, free and deterministic; how good the model is gets measured by evals."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from fellowship_curator.agent.providers.base import check_inputs
from fellowship_curator.agent.types import ChatResult, Message, StopReason, ToolSpec, Usage


class ScriptedProvider:
    name = "scripted"
    model = "script"

    def __init__(self, replies: Iterable[Message | ChatResult]) -> None:
        """Each reply is a Message, or a whole ChatResult to script more than the
        message (e.g. stop_reason="length" for a cut-off reply)."""
        self._replies = list(replies)
        # What the provider was sent on each call, so tests can check the transcript.
        self.calls: list[tuple[list[Message], list[ToolSpec]]] = []

    def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> ChatResult:
        check_inputs(messages, tools)
        self.calls.append((list(messages), list(tools)))
        if not self._replies:
            raise AssertionError("ScriptedProvider ran out of replies: called too often")
        reply = self._replies.pop(0)
        if isinstance(reply, ChatResult):
            return reply
        stop: StopReason = "tool_calls" if reply.tool_calls else "stop"
        return ChatResult(reply, Usage(), self.name, self.model, 0.0, stop)
