"""run_agent()'s control flow against scripted replies (no model)."""

import threading
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel

from fellowship_curator.agent.approval import Approval, RecordingApprover, approve_all
from fellowship_curator.agent.conversation import Conversation
from fellowship_curator.agent.loops import (
    Limits,
    Outcome,
    OverBudget,
    RunObserver,
    RunResult,
    run_agent,
)
from fellowship_curator.agent.providers import ProviderError
from fellowship_curator.agent.providers.scripted import ScriptedProvider
from fellowship_curator.agent.tools import NoArgs, ToolRegistry
from fellowship_curator.agent.types import ChatResult, Message, ToolCall, ToolSpec, Usage


class DaysArgs(BaseModel):
    date: str


def registry(log: list[str]) -> ToolRegistry:
    """Fake tools that record what ran, in order."""
    tools = ToolRegistry()

    @tools.tool("Today's date.")
    def get_today(args: NoArgs) -> str:
        log.append("get_today")
        return '{"date": "2026-12-08"}'

    @tools.tool("Days until a date.")
    def days_until(args: DaysArgs) -> str:
        log.append(f"days_until({args.date})")
        return '{"days": 17}'

    @tools.tool("Save a note.", writes=True)
    def save(args: DaysArgs) -> str:
        log.append(f"save({args.date})")
        return "saved"

    return tools


def asks(*calls: ToolCall) -> Message:
    return Message("assistant", tool_calls=calls)


def says(text: str) -> Message:
    return Message("assistant", text)


def run(
    replies: Sequence[Message | ChatResult], max_steps: int = 8, **kwargs: Any
) -> tuple[RunResult, ScriptedProvider, list[str]]:
    provider = ScriptedProvider(replies)
    log: list[str] = []
    tools = registry(log)
    convo = Conversation(provider, "sys", tools.specs())
    result = run_agent(convo, "Q?", tools, limits=Limits(max_steps=max_steps), **kwargs)
    return result, provider, log


def test_answer_without_tools_is_one_step() -> None:
    result, provider, log = run([says("Hi!")])

    assert (result.outcome, result.answer, result.steps) == (Outcome.ANSWERED, "Hi!", 1)
    assert log == []
    assert len(provider.calls) == 1


def test_keeps_going_until_the_model_answers() -> None:
    today = ToolCall("get_today", {})
    until = ToolCall("days_until", {"date": "2026-12-25"})

    result, provider, log = run([asks(today), asks(until), says("17 days.")])

    assert (result.outcome, result.answer, result.steps) == (Outcome.ANSWERED, "17 days.", 3)
    assert log == ["get_today", "days_until(2026-12-25)"]
    assert [m.role for m in result.messages] == [
        "system", "user", "assistant", "tool", "assistant", "tool", "assistant"]
    last_request, _ = provider.calls[-1]
    assert [m.tool_call_id for m in last_request if m.role == "tool"] == [today.id, until.id]


def test_every_call_in_one_reply_runs() -> None:
    first = ToolCall("days_until", {"date": "2026-12-25"})
    second = ToolCall("days_until", {"date": "2027-01-01"})

    result, _, log = run([asks(first, second), says("17 and 24.")])

    assert log == ["days_until(2026-12-25)", "days_until(2027-01-01)"]
    assert [m.tool_call_id for m in result.messages if m.role == "tool"] == [first.id, second.id]


def test_stops_at_max_steps() -> None:
    forever = [asks(ToolCall("get_today", {})) for _ in range(10)]

    result, provider, _ = run(forever, max_steps=3)

    assert (result.outcome, result.answer, result.steps) == (Outcome.MAX_STEPS, None, 3)
    assert len(provider.calls) == 3


def test_answer_on_the_last_allowed_step_counts() -> None:
    result, _, _ = run([asks(ToolCall("get_today", {})), says("Tuesday.")], max_steps=2)

    assert (result.outcome, result.answer, result.steps) == (Outcome.ANSWERED, "Tuesday.", 2)


def test_cut_off_reply_is_not_an_answer() -> None:
    cut_off = ChatResult(says("It's Tues"), Usage(), "scripted", "script", 0.0, "length")

    result, provider, _ = run([cut_off, says("never reached")])

    assert (result.outcome, result.answer) == (Outcome.TRUNCATED, None)
    assert len(provider.calls) == 1


def test_tool_errors_go_back_to_the_model() -> None:
    bad = ToolCall("days_until", {"when": "soon"})
    unknown = ToolCall("launch_rockets", {})

    result, _, log = run([asks(bad, unknown), says("Sorry.")])

    assert result.outcome is Outcome.ANSWERED
    assert log == []
    results = [m.content for m in result.messages if m.role == "tool"]
    assert "invalid arguments" in results[0] and "date" in results[0]
    assert "no tool called 'launch_rockets'" in results[1]


def test_writes_need_approval() -> None:
    approver = RecordingApprover()  # denies everything
    call = ToolCall("save", {"date": "2026-12-25"})

    result, _, log = run([asks(call), says("I couldn't save it.")], approver=approver)

    assert log == []
    assert [r.tool for r in approver.requests] == ["save"]
    assert "declined" in next(m.content for m in result.messages if m.role == "tool")


def test_approved_write_runs() -> None:
    call = ToolCall("save", {"date": "2026-12-25"})

    _, _, log = run([asks(call), says("Saved.")], approver=approve_all)

    assert log == ["save(2026-12-25)"]


def test_approver_can_narrow_the_arguments() -> None:
    call = ToolCall("save", {"date": "2026-12-25"})

    _, _, log = run([asks(call), says("Saved.")],
                    approver=lambda req: Approval.yes(DaysArgs(date="2026-12-24")))

    assert log == ["save(2026-12-24)"]


def test_provider_failure_ends_the_run_cleanly() -> None:
    class Down:
        name, model = "down", "m"

        def chat(self, messages: object, tools: object = ()) -> ChatResult:
            raise ProviderError("Ollama isn't running.")

    convo = Conversation(Down(), "sys")
    result = run_agent(convo, "Q?", ToolRegistry())

    assert (result.outcome, result.error) == (Outcome.PROVIDER_FAILED, "Ollama isn't running.")


def test_cancel_stops_before_the_next_call() -> None:
    cancel = threading.Event()
    log: list[str] = []
    tools = registry(log)

    @tools.tool("Stops the run.")
    def stopper(args: NoArgs) -> str:
        cancel.set()
        return "ok"

    provider = ScriptedProvider([asks(ToolCall("stopper", {})), says("never")])
    result = run_agent(Conversation(provider, "sys"), "Q?", tools, cancel=cancel)

    assert result.outcome is Outcome.CANCELLED
    assert len(provider.calls) == 1


def test_timeout_is_checked_between_steps() -> None:
    times = iter([0.0, 1.0, 100.0, 100.0])
    provider = ScriptedProvider([asks(ToolCall("get_today", {})), says("never")])
    tools = registry([])

    result = run_agent(Conversation(provider, "sys"), "Q?", tools,
                       limits=Limits(timeout_s=10), clock=lambda: next(times))

    assert result.outcome is Outcome.TIMED_OUT
    assert len(provider.calls) == 1


def test_budget_observer_can_stop_the_run() -> None:
    class Budget(RunObserver):
        def __init__(self) -> None:
            self.calls = 0

        def before_model_call(self) -> None:
            if self.calls >= 1:
                raise OverBudget("Today's token budget is used up.")

        def model_called(self, result: ChatResult) -> None:
            self.calls += 1

    provider = ScriptedProvider([asks(ToolCall("get_today", {})), says("never")])
    result = run_agent(Conversation(provider, "sys"), "Q?", registry([]),
                       observers=[Budget()])

    assert (result.outcome, result.error) == (Outcome.OVER_BUDGET,
                                              "Today's token budget is used up.")


def test_resume_runs_open_calls_then_asks() -> None:
    call = ToolCall("save", {"date": "2026-12-25"})
    saved = [Message.system("sys"), Message.user("Save Christmas"), asks(call)]
    log: list[str] = []
    provider = ScriptedProvider([says("Saved.")])

    convo = Conversation.restore(provider, saved, registry(log).specs())
    result = run_agent(convo, None, registry(log), approve_all)

    assert log == ["save(2026-12-25)"]
    assert (result.outcome, result.answer, result.steps) == (Outcome.ANSWERED, "Saved.", 2)


def test_tool_specs_are_offered() -> None:
    _, provider, _ = run([says("Hi")])

    _, tools = provider.calls[0]
    assert {t.name for t in tools} == {"get_today", "days_until", "save"}
    assert all(isinstance(t, ToolSpec) for t in tools)
