"""Retries, fallback and the Groq provider (fake HTTP; no key or network needed)."""

import json
from typing import Any

import httpx
import pytest

from fellowship_curator.agent.providers import ProviderError
from fellowship_curator.agent.providers.fallback import FallbackProvider
from fellowship_curator.agent.providers.groq import GroqProvider
from fellowship_curator.agent.providers.retry import RetryingProvider
from fellowship_curator.agent.providers.scripted import ScriptedProvider
from fellowship_curator.agent.types import ChatResult, Message, ToolCall, ToolSpec

HI = [Message.user("hi")]


class Flaky:
    name, model = "flaky", "m"

    def __init__(self, failures: list[ProviderError]) -> None:
        self.failures = failures
        self.calls = 0

    def chat(self, messages: Any, tools: Any = ()) -> ChatResult:
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return ScriptedProvider([Message("assistant", "ok")]).chat(messages, tools)


def test_retries_retryable_errors_with_backoff() -> None:
    slept: list[float] = []
    inner = Flaky([ProviderError("timeout", retryable=True)] * 2)
    provider = RetryingProvider(inner, attempts=3, base_delay=1, sleep=slept.append,
                                jitter=lambda: 1.0)

    assert provider.chat(HI).message.content == "ok"
    assert inner.calls == 3
    assert slept == [1.0, 2.0]


def test_jitter_keeps_half_the_delay() -> None:
    provider = RetryingProvider(Flaky([]), base_delay=4, jitter=lambda: 0.0)
    assert [provider.delay(n) for n in (1, 2, 3)] == [2.0, 4.0, 5.0]  # capped at max_delay=10


def test_non_retryable_errors_fail_at_once() -> None:
    inner = Flaky([ProviderError("not running")])
    with pytest.raises(ProviderError, match="not running"):
        RetryingProvider(inner, sleep=lambda s: None).chat(HI)
    assert inner.calls == 1


def test_gives_up_after_the_last_attempt() -> None:
    inner = Flaky([ProviderError("busy", retryable=True)] * 5)
    with pytest.raises(ProviderError):
        RetryingProvider(inner, attempts=3, sleep=lambda s: None).chat(HI)
    assert inner.calls == 3


def test_fallback_switches_and_stays_switched() -> None:
    local = Flaky([ProviderError("Ollama isn't running.")])
    hosted = Flaky([])
    switches: list[tuple[str, str]] = []
    provider = FallbackProvider([local, hosted],
                                on_switch=lambda a, b, e: switches.append((a.name, b.name)))
    local.name, hosted.name = "ollama", "groq"

    provider.chat(HI)
    provider.chat(HI)

    assert (local.calls, hosted.calls) == (1, 2)
    assert switches == [("ollama", "groq")]
    assert provider.name == "groq"


def test_fallback_reports_every_failure() -> None:
    provider = FallbackProvider([Flaky([ProviderError("a down")]),
                                 Flaky([ProviderError("b down")])])
    with pytest.raises(ProviderError, match="a down / flaky: b down"):
        provider.chat(HI)


# ---- Groq ---------------------------------------------------------------------------------


def groq(handler: Any, key: str = "k") -> tuple[GroqProvider, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    client = httpx.Client(base_url="http://groq", transport=httpx.MockTransport(record))
    return GroqProvider(model="m", api_key=key, client=client), sent


def completion(message: dict[str, Any], finish: str = "stop") -> httpx.Response:
    return httpx.Response(200, json={
        "choices": [{"message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 7}})


def test_groq_translates_tool_calls_both_ways() -> None:
    p, sent = groq(lambda r: completion({"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function",
         "function": {"name": "search", "arguments": '{"query": "jazz"}'}}]}, "tool_calls"))
    earlier = ToolCall("get_today", {}, "c0")
    transcript = [Message.user("q"), Message("assistant", tool_calls=(earlier,)),
                  Message.tool_result(earlier, "Tuesday")]

    result = p.chat(transcript, [ToolSpec("search", "Search.", {"type": "object"})])

    (call,) = result.message.tool_calls
    assert (call.id, call.name, call.arguments) == ("c1", "search", {"query": "jazz"})
    assert (result.stop_reason, result.usage.input_tokens) == ("tool_calls", 50)
    body = json.loads(sent[0].content)
    assert body["messages"][1]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert body["messages"][2] == {"role": "tool", "content": "Tuesday", "tool_call_id": "c0"}
    assert sent[0].headers["Authorization"] == "Bearer k"


def test_groq_cut_off_reply() -> None:
    p, _ = groq(lambda r: completion({"role": "assistant", "content": "It's Tu"}, "length"))
    assert p.chat(HI).stop_reason == "length"


@pytest.mark.parametrize(("status", "retryable"), [(401, False), (429, True), (500, True),
                                                   (400, False)])
def test_groq_errors(status: int, retryable: bool) -> None:
    p, _ = groq(lambda r: httpx.Response(status, text="nope"))
    with pytest.raises(ProviderError) as info:
        p.chat(HI)
    assert info.value.retryable is retryable


def test_groq_without_a_key_sends_nothing() -> None:
    p, sent = groq(lambda r: completion({"content": "x"}), key="")
    with pytest.raises(ProviderError, match="GROQ_API_KEY"):
        p.chat(HI)
    assert sent == []


def test_groq_bad_argument_json_reaches_dispatch() -> None:
    p, _ = groq(lambda r: completion({"tool_calls": [
        {"id": "c1", "function": {"name": "search", "arguments": "{not json"}}]}, "tool_calls"))
    (call,) = p.chat(HI).message.tool_calls
    assert call.arguments == {"_unparsed": "{not json"}
