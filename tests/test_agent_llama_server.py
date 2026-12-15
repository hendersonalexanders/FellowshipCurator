"""LlamaServerProvider against a fake engine: the OpenAI-format translation, the context
check, and how engine failures become provider errors."""

import threading
from pathlib import Path
from typing import Any

import pytest

from fellowship_curator.agent.conversation import Conversation
from fellowship_curator.agent.loops import Outcome, run_agent
from fellowship_curator.agent.providers import ProviderError
from fellowship_curator.agent.providers.llama_server import LlamaServerProvider
from fellowship_curator.agent.tools import ToolRegistry
from fellowship_curator.agent.types import Message, ToolCall, ToolSpec
from fellowship_curator.llm.catalog import BY_ID, ModelSpec
from fellowship_curator.llm.engine import (
    Cancelled,
    EngineConfig,
    EngineError,
    EngineRefused,
    OutOfMemory,
)
from fellowship_curator.llm.service import LlmUnavailable
from fellowship_curator.llm.settings import LlmSettings

TOOL = ToolSpec("get_today", "Today's date.", {"type": "object", "properties": {}})
SAVED = BY_ID["qwen3vl-4b"]


def completion(message: dict[str, Any], finish: str = "stop") -> dict[str, Any]:
    return {"choices": [{"message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 140, "completion_tokens": 12}}


class FakeEngine:
    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.calls: list[tuple[EngineConfig, dict[str, Any], threading.Event]] = []

    def complete(self, config: EngineConfig, body: dict[str, Any],
                 cancel: threading.Event) -> dict[str, Any]:
        self.calls.append((config, body, cancel))
        if isinstance(self.reply, Exception):
            raise self.reply
        if callable(self.reply):
            result: dict[str, Any] = self.reply(cancel)
            return result
        return dict(self.reply)


class FakeService:
    def __init__(self, engine: FakeEngine, unavailable: str | None = None) -> None:
        self.engine = engine
        self.default_cancel: threading.Event | None = None
        self._unavailable = unavailable

    def settings(self) -> LlmSettings:
        return LlmSettings(model_id=SAVED.id)

    def config(self, device: str | None = None, model: ModelSpec | None = None) -> EngineConfig:
        if self._unavailable:
            raise LlmUnavailable(self._unavailable)
        return EngineConfig(model or SAVED, Path("models"), "Vulkan0")


def provider(reply: Any, **options: Any) -> tuple[LlamaServerProvider, FakeEngine]:
    engine = FakeEngine(reply)
    return LlamaServerProvider(FakeService(engine), **options), engine  # type: ignore[arg-type]


def test_tool_call_round_trip_uses_the_saved_model() -> None:
    p, engine = provider(completion(
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "get_today", "arguments": "{}"}}]}, "tool_calls"))

    result = p.chat([Message.user("what day is it?")], [TOOL])

    (call,) = result.message.tool_calls
    assert (call.name, call.arguments, call.id) == ("get_today", {}, "c1")
    assert result.stop_reason == "tool_calls"
    assert (result.provider, result.model, p.model) == ("engine", SAVED.id, SAVED.id)
    assert (result.usage.input_tokens, result.usage.output_tokens) == (140, 12)
    config, body, _ = engine.calls[0]
    assert config.model is SAVED
    assert body["tools"][0]["function"]["name"] == "get_today"
    assert body["temperature"] == 0


def test_tool_results_are_sent_by_call_id() -> None:
    p, engine = provider(completion({"role": "assistant", "content": "Tuesday."}))
    call = ToolCall("get_today", {}, "c1")

    p.chat([Message.user("day?"), Message("assistant", tool_calls=(call,)),
            Message.tool_result(call, '{"weekday": "Tuesday"}')], [TOOL])

    wire = engine.calls[0][1]["messages"]
    assert wire[1]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert wire[2] == {"role": "tool", "content": '{"weekday": "Tuesday"}',
                       "tool_call_id": "c1"}


def test_model_override_is_used_for_evals() -> None:
    p, engine = provider(completion({"role": "assistant", "content": "hi"}),
                         model=BY_ID["qwen3vl-2b"])

    result = p.chat([Message.user("hi")])

    assert engine.calls[0][0].model.id == "qwen3vl-2b"
    assert result.model == p.model == "qwen3vl-2b"


def test_too_long_is_refused_before_the_engine_is_asked() -> None:
    p, engine = provider(completion({"role": "assistant", "content": "hi"}))

    with pytest.raises(ProviderError, match="too long") as info:
        p.chat([Message.user("craft fair at the park. " * 2000)])

    assert info.value.retryable is False
    assert engine.calls == []


def test_parsing_not_set_up_is_a_plain_error() -> None:
    engine = FakeEngine(completion({"role": "assistant", "content": "hi"}))
    p = LlamaServerProvider(FakeService(engine, "No model is set up yet."))  # type: ignore[arg-type]

    with pytest.raises(ProviderError, match="No model is set up") as info:
        p.chat([Message.user("hi")])

    assert info.value.retryable is False


@pytest.mark.parametrize(("error", "retryable", "match"), [
    (OutOfMemory("ran out of memory"), False, "memory"),
    (EngineRefused(400, '{"error": "the request exceeds the available context size"}'),
     False, "too long"),
    (EngineRefused(400, "bad tools"), False, "refused"),
    (EngineRefused(503, "loading"), True, "refused"),
    (EngineError("Lost the connection"), True, "connection"),
])
def test_engine_failures_become_provider_errors(error: Exception, retryable: bool,
                                                 match: str) -> None:
    p, _ = provider(error)

    with pytest.raises(ProviderError, match=match) as info:
        p.chat([Message.user("hi")])

    assert info.value.retryable is retryable


def test_cancel_reaches_the_engine_and_the_run_is_cancelled() -> None:
    cancel = threading.Event()

    def stopped_mid_call(passed: threading.Event) -> dict[str, Any]:
        assert passed is cancel
        cancel.set()  # the person pressed Stop while the model was thinking
        raise Cancelled

    p, _ = provider(stopped_mid_call, cancel=cancel)
    result = run_agent(Conversation(p, "system", [TOOL]), "hi", ToolRegistry(), cancel=cancel)

    assert result.outcome is Outcome.CANCELLED
