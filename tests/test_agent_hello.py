"""Milestone 1.3/1.4: round_trip() against a scripted provider."""

import json

from fellowship_curator.agent.hello import round_trip
from fellowship_curator.agent.providers.scripted import ScriptedProvider
from fellowship_curator.agent.types import Message, ToolCall


def test_tool_call_then_answer() -> None:
    call = ToolCall("get_today", {})
    provider = ScriptedProvider([
        Message("assistant", tool_calls=(call,)),
        Message("assistant", "It's a Tuesday."),
    ])

    transcript = round_trip(provider, "What day is it?")

    # The model can only call a tool it was told about.
    _, first_tools = provider.calls[0]
    assert [t.name for t in first_tools] == ["get_today"]
    assert [m.role for m in transcript] == ["system", "user", "assistant", "tool", "assistant"]
    # The tool message answers a request, so the request has to be in the transcript too.
    assert transcript[2].tool_calls == (call,)
    result = transcript[3]
    assert result.tool_calls == ()  # a result answers a request; it doesn't make one
    assert result.tool_call_id == call.id
    assert result.tool_name == "get_today"
    assert "weekday" in json.loads(result.content)
    assert transcript[-1].content == "It's a Tuesday."
    # The second call has to include the tool result, or the model never sees it.
    second_request, _ = provider.calls[1]
    assert second_request[-1] == result


def test_no_tool_call_means_one_model_call() -> None:
    provider = ScriptedProvider([Message("assistant", "Hello!")])

    transcript = round_trip(provider, "Say hello.")

    assert [m.role for m in transcript] == ["system", "user", "assistant"]
    assert len(provider.calls) == 1
