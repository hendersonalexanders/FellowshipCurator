"""OllamaProvider against a fake HTTP transport: checks the translation both ways
without needing Ollama installed."""

import json
from typing import Any

import httpx
import pytest

from fellowship_curator.agent.providers import ProviderError
from fellowship_curator.agent.providers.ollama import OllamaProvider
from fellowship_curator.agent.types import Message, ToolCall, ToolSpec

TOOL = ToolSpec("get_today", "Today's date.", {"type": "object", "properties": {}})


def provider(handler: Any) -> tuple[OllamaProvider, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return handler(request)

    client = httpx.Client(base_url="http://ollama", transport=httpx.MockTransport(record))
    return OllamaProvider(client=client), sent


def reply(message: dict[str, Any], **extra: Any) -> httpx.Response:
    return httpx.Response(200, json={"message": message, "done": True, **extra})


def test_tool_call_is_parsed_and_given_an_id() -> None:
    p, sent = provider(lambda r: reply(
        {"role": "assistant", "content": "",
         "tool_calls": [{"function": {"name": "get_today", "arguments": {}}}]},
        prompt_eval_count=120, eval_count=9,
    ))

    result = p.chat([Message.user("what day is it?")], [TOOL])

    (call,) = result.message.tool_calls
    assert (call.name, call.arguments) == ("get_today", {})
    assert call.id.startswith("call_")
    assert (result.usage.input_tokens, result.usage.output_tokens) == (120, 9)
    body = sent[0]
    assert body["tools"][0]["function"]["name"] == "get_today"
    assert body["stream"] is False


@pytest.mark.parametrize(("message", "done_reason", "expected"), [
    ({"role": "assistant", "content": "Tuesday."}, "stop", "stop"),
    ({"role": "assistant", "content": "",
      "tool_calls": [{"function": {"name": "get_today", "arguments": {}}}]}, "stop", "tool_calls"),
    ({"role": "assistant", "content": "It's Tues"}, "length", "length"),
])
def test_stop_reason(message: dict[str, Any], done_reason: str, expected: str) -> None:
    p, _ = provider(lambda r: reply(message, done_reason=done_reason))

    assert p.chat([Message.user("what day is it?")]).stop_reason == expected


def test_string_arguments_are_decoded() -> None:
    p, _ = provider(lambda r: reply(
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "abc", "function": {"name": "search", "arguments": '{"query": "jazz"}'}}]},
    ))

    (call,) = p.chat([Message.user("jazz?")]).message.tool_calls

    assert (call.id, call.arguments) == ("abc", {"query": "jazz"})


def test_tool_results_are_sent_by_name() -> None:
    p, sent = provider(lambda r: reply({"role": "assistant", "content": "Tuesday."}))
    call = ToolCall("get_today", {})
    transcript = [
        Message.user("what day is it?"),
        Message("assistant", tool_calls=(call,)),
        Message.tool_result(call, '{"weekday": "Tuesday"}'),
    ]

    result = p.chat(transcript, [TOOL])

    assert result.message.content == "Tuesday."
    wire = sent[0]["messages"]
    assert wire[1]["tool_calls"] == [{"function": {"name": "get_today", "arguments": {}}}]
    assert wire[2] == {"role": "tool", "content": '{"weekday": "Tuesday"}',
                       "tool_name": "get_today"}


@pytest.mark.parametrize(("status", "retryable"), [(404, False), (400, False), (503, True)])
def test_http_errors_become_provider_errors(status: int, retryable: bool) -> None:
    p, _ = provider(lambda r: httpx.Response(status, text="nope"))

    with pytest.raises(ProviderError) as info:
        p.chat([Message.user("hi")])

    assert info.value.retryable is retryable


def test_wrong_tools_argument_is_named() -> None:
    p, sent = provider(lambda r: reply({"role": "assistant", "content": ""}))

    with pytest.raises(TypeError, match="ToolSpec"):
        p.chat([Message.user("hi")], {"get_today": lambda: ""})  # type: ignore[arg-type]

    assert sent == []  # nothing reached the server


def test_ollama_not_running() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    p, _ = provider(refuse)

    with pytest.raises(ProviderError, match="isn't running"):
        p.chat([Message.user("hi")])
