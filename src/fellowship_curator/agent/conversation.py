"""The transcript the model sees, and the one place messages get added to it.

Providers stay stateless (messages in, reply out), so the same transcript can be handed
to a fallback provider mid-run. This class does the bookkeeping instead, and enforces
the tool-call protocol: every result answers an open request, and the model isn't asked
again until every request has an answer.

This is what the *model* sees, not the audit log: a transcript may later be shortened
to fit the context window, an audit log never is (milestones 3 and 4).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from fellowship_curator.agent.providers.base import LLMProvider
from fellowship_curator.agent.types import ChatResult, Message, ToolCall, ToolSpec

type MessageListener = Callable[[Message], None]


class ProtocolError(Exception):
    """The transcript would break the tool-call protocol. A bug in the caller."""


class Conversation:
    def __init__(
        self, provider: LLMProvider, system: str, tools: Sequence[ToolSpec] = ()
    ) -> None:
        self.provider = provider
        self.tools = tuple(tools)  # offered on every ask() unless that call says otherwise
        self._messages: list[Message] = []
        self._open: dict[str, ToolCall] = {}  # requested by the model, not answered yet
        self._steps = 0
        # Told about every message as it's added (the run store saves them as they come).
        self.listeners: list[MessageListener] = []
        self._add(Message.system(system))

    @classmethod
    def restore(
        cls,
        provider: LLMProvider,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec] = (),
    ) -> Conversation:
        """Pick a saved transcript back up: the step count and any unanswered tool calls
        are worked out from the messages themselves."""
        if not messages or messages[0].role != "system":
            raise ProtocolError("A saved transcript must start with the system message")
        convo = cls(provider, messages[0].content, tools)
        for message in messages[1:]:
            if message.role == "assistant" and convo._open:
                raise ProtocolError("Saved transcript has unanswered tool calls mid-way")
            if message.role == "assistant":
                convo._steps += 1
                convo._open = {call.id: call for call in message.tool_calls}
            elif (message.role == "tool"
                  and convo._open.pop(message.tool_call_id or "", None) is None):
                raise ProtocolError(f"Saved tool result answers no open call: {message}")
            convo._messages.append(message)
        return convo

    @property
    def messages(self) -> tuple[Message, ...]:
        """A read-only copy: adding goes through ask() and add_tool_result()."""
        return tuple(self._messages)

    @property
    def steps(self) -> int:
        """Replies received: one per model call that answered. A call that failed
        (provider error) or was refused (unanswered tool calls) doesn't count."""
        return self._steps

    @property
    def open_calls(self) -> tuple[ToolCall, ...]:
        return tuple(self._open.values())

    def ask(
        self, question: str | None = None, tools: Sequence[ToolSpec] | None = None
    ) -> ChatResult:
        """Add `question` as a user message (leave it out to just continue, e.g. after
        tool results), send the whole transcript to the model, add its reply and return
        the result. If the provider fails, the question stays and no reply is added, so
        ask() again (without the question) retries.

        `tools` overrides the conversation's tools for this one call, e.g. `()` to make
        the model answer without calling anything."""
        offered = self.tools if tools is None else tuple(tools)
        if self._open:
            names = ", ".join(c.name for c in self._open.values())
            raise ProtocolError(f"Answer every tool call before asking again: {names}")
        if question is not None:
            self._add(Message.user(question))
        result = self.provider.chat(self._messages, offered)
        self._steps += 1
        self._add(result.message)
        self._open = {call.id: call for call in result.message.tool_calls}
        return result

    def add_tool_result(self, call: ToolCall, output: str) -> None:
        """Add the output of running `call`. A denied or failed call still needs a
        result (saying so), or the model can't be asked again."""
        if self._open.pop(call.id, None) is None:
            raise ProtocolError(f"No open request for {call.name} (id {call.id})")
        self._add(Message.tool_result(call, output))

    def _add(self, message: Message) -> None:
        self._messages.append(message)
        for listener in self.listeners:
            listener(message)
