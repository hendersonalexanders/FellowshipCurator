"""OllamaProvider against a fake HTTP transport: checks the translation both ways
without needing Ollama installed."""

import json
from typing import Any

import httpx
import pytest

from fellowship_curator.agent.providers import ProviderError
from fellowship_curator.agent.providers.base import REPLY_RESERVE, estimate_tokens
from fellowship_curator.agent.providers.ollama import DEFAULT_NUM_CTX, OllamaProvider
from fellowship_curator.agent.types import Message, ToolCall, ToolSpec

TOOL = ToolSpec("get_today", "Today's date.", {"type": "object", "properties": {}})


def provider(handler: Any, **options: Any) -> tuple[OllamaProvider, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return handler(request)

    client = httpx.Client(base_url="http://ollama", transport=httpx.MockTransport(record))
    return OllamaProvider(client=client, **options), sent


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


def test_context_window_is_always_sent() -> None:
    p, sent = provider(lambda r: reply({"role": "assistant", "content": "hi"}), num_ctx=4096)

    p.chat([Message.user("hi")])

    assert sent[0]["options"]["num_ctx"] == 4096
    assert OllamaProvider().num_ctx == DEFAULT_NUM_CTX


def test_prompt_too_long_for_the_window_is_refused_before_sending() -> None:
    p, sent = provider(lambda r: reply({"role": "assistant", "content": "hi"}), num_ctx=2048)
    # ~3,000 characters is ~1,000 estimated tokens: over 2048 once the reply reserve is kept.
    long_page = "Saturday 10am: craft fair at the park. " * 80

    with pytest.raises(ProviderError, match="too long") as info:
        p.chat([Message.user(long_page)], [TOOL])

    assert info.value.retryable is False  # retrying sends the same prompt
    assert sent == []  # nothing reached Ollama, so nothing was silently cut


def test_prompt_that_fits_is_sent() -> None:
    p, sent = provider(lambda r: reply({"role": "assistant", "content": "hi"}), num_ctx=2048)

    p.chat([Message.user("Saturday 10am: craft fair at the park. " * 20)], [TOOL])

    assert len(sent) == 1


def test_estimate_counts_tools_and_errs_high() -> None:
    text = "Saturday 10am: craft fair at the park. " * 100  # ~4,000 chars ≈ 1,000 real tokens
    plain = {"messages": [{"role": "user", "content": text}]}
    with_tools = {**plain, "tools": [{"function": {"description": "x" * 300}}]}

    assert estimate_tokens(plain) > len(text) / 4
    assert estimate_tokens(with_tools) > estimate_tokens(plain) + 90


def test_window_smaller_than_the_reply_reserve_is_rejected() -> None:
    with pytest.raises(ValueError, match="num_ctx"):
        OllamaProvider(num_ctx=REPLY_RESERVE)


def test_ollama_not_running() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    p, _ = provider(refuse)

    with pytest.raises(ProviderError, match="isn't running"):
        p.chat([Message.user("hi")])
