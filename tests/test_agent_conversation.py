from collections.abc import Sequence

import pytest

from fellowship_curator.agent.conversation import Conversation, ProtocolError
from fellowship_curator.agent.providers import ProviderError
from fellowship_curator.agent.providers.scripted import ScriptedProvider
from fellowship_curator.agent.types import ChatResult, Message, ToolCall, ToolSpec

TOOL = ToolSpec("get_today", "Today's date.", {"type": "object", "properties": {}})


def test_ask_adds_the_question_and_the_reply() -> None:
    provider = ScriptedProvider([Message("assistant", "Hi!")])
    convo = Conversation(provider, "Be nice.")

    result = convo.ask("Hello?", [TOOL])

    assert result.message.content == "Hi!"
    assert [(m.role, m.content) for m in convo.messages] == [
        ("system", "Be nice."), ("user", "Hello?"), ("assistant", "Hi!")]
    sent, tools = provider.calls[0]
    assert [m.role for m in sent] == ["system", "user"]
    assert tools == [TOOL]


def test_conversation_tools_are_offered_unless_overridden() -> None:
    provider = ScriptedProvider([Message("assistant", "a"), Message("assistant", "b")])
    convo = Conversation(provider, "sys", tools=[TOOL])

    convo.ask("first")
    convo.ask("second", tools=())

    assert [tools for _, tools in provider.calls] == [[TOOL], []]


def test_tool_round_trip() -> None:
    call = ToolCall("get_today", {})
    provider = ScriptedProvider([
        Message("assistant", tool_calls=(call,)),
        Message("assistant", "Tuesday."),
    ])
    convo = Conversation(provider, "sys")

    convo.ask("What day is it?", [TOOL])
    assert convo.open_calls == (call,)
    convo.add_tool_result(call, '{"weekday": "Tuesday"}')
    convo.ask(tools=[TOOL])

    assert [m.role for m in convo.messages] == ["system", "user", "assistant", "tool", "assistant"]
    assert convo.messages[2].tool_calls == (call,)
    assert convo.messages[3].tool_call_id == call.id
    assert convo.open_calls == ()
    assert convo.steps == 2


def test_asking_with_unanswered_calls_is_refused() -> None:
    call = ToolCall("get_today", {})
    provider = ScriptedProvider([Message("assistant", tool_calls=(call,))])
    convo = Conversation(provider, "sys")
    convo.ask("What day is it?", [TOOL])

    with pytest.raises(ProtocolError, match="get_today"):
        convo.ask(tools=[TOOL])

    assert len(provider.calls) == 1
    assert convo.steps == 1  # the refused ask() isn't a step


def test_result_for_a_call_nobody_made_is_refused() -> None:
    convo = Conversation(ScriptedProvider([Message("assistant", "Hi")]), "sys")
    convo.ask("Hello?")

    with pytest.raises(ProtocolError):
        convo.add_tool_result(ToolCall("get_today", {}), "{}")


def test_each_call_is_answered_once() -> None:
    call = ToolCall("get_today", {})
    convo = Conversation(ScriptedProvider([Message("assistant", tool_calls=(call,))]), "sys")
    convo.ask("What day is it?")
    convo.add_tool_result(call, "{}")

    with pytest.raises(ProtocolError):
        convo.add_tool_result(call, "{}")


def test_messages_cannot_be_changed_from_outside() -> None:
    convo = Conversation(ScriptedProvider([]), "sys")

    assert isinstance(convo.messages, tuple)


def test_failed_call_keeps_the_question_and_can_be_retried() -> None:
    class FlakyProvider:
        name, model = "flaky", "m"

        def __init__(self) -> None:
            self.failed = False

        def chat(self, messages: Sequence[Message], tools: Sequence[ToolSpec] = ()) -> ChatResult:
            if not self.failed:
                self.failed = True
                raise ProviderError("timed out", retryable=True)
            return ScriptedProvider([Message("assistant", "Done.")]).chat(messages, tools)

    convo = Conversation(FlakyProvider(), "sys")

    with pytest.raises(ProviderError):
        convo.ask("Hello?")
    assert [m.role for m in convo.messages] == ["system", "user"]
    assert convo.steps == 0  # the failed call isn't a step

    convo.ask()  # retry, without adding the question again
    assert [m.role for m in convo.messages] == ["system", "user", "assistant"]
    assert convo.steps == 1
