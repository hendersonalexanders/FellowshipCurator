"""The agent loop: ask, run whatever tools the model asks for, add the results, and
repeat until the model answers or a limit stops it.

The loop only decides *when to stop*. The conversation (model, prompt, tools on offer)
comes in ready-made; persistence, tracing and budgets plug in as observers.

    .venv\\Scripts\\python -m fellowship_curator.agent.loops "How many days until Christmas?"
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date as Date
from enum import StrEnum

from pydantic import BaseModel, Field

from fellowship_curator.agent.approval import Approver, deny_all
from fellowship_curator.agent.conversation import Conversation
from fellowship_curator.agent.dispatch import RunCancelled, ToolOutcome, dispatch
from fellowship_curator.agent.hello import SYSTEM, show
from fellowship_curator.agent.providers import ProviderError
from fellowship_curator.agent.providers.ollama import OllamaProvider
from fellowship_curator.agent.tools import NoArgs, ToolRegistry
from fellowship_curator.agent.types import ChatResult, Message


class Outcome(StrEnum):
    """How a run ended. The run store maps these onto run statuses."""

    ANSWERED = "answered"  # the model replied without asking for any tools
    MAX_STEPS = "max_steps"  # it was still asking for tools when the step limit hit
    TRUNCATED = "truncated"  # a reply was cut off (stop_reason "length")
    TIMED_OUT = "timed_out"  # the run took longer than its time limit
    OVER_BUDGET = "over_budget"  # today's token budget is used up
    PROVIDER_FAILED = "provider_failed"  # no model could be reached (after retries/fallback)
    CANCELLED = "cancelled"  # the person stopped it


@dataclass(frozen=True, slots=True)
class RunResult:
    outcome: Outcome
    answer: str | None  # the final reply's text; only set when ANSWERED
    steps: int  # model calls made
    messages: tuple[Message, ...]
    error: str | None = None  # for the person, when it didn't end with an answer


@dataclass(frozen=True, slots=True)
class Limits:
    max_steps: int = 8
    timeout_s: float | None = 15 * 60  # whole run; CPU-only machines are slow


class OverBudget(Exception):
    """Raised by an observer's before_model_call to stop the run before spending more."""


class RunObserver:
    """Hooks into a run. Subclass and override what you need; each does nothing here."""

    def before_model_call(self) -> None:
        """May raise OverBudget."""

    def model_called(self, result: ChatResult) -> None: ...

    def model_failed(self, error: ProviderError) -> None: ...

    def tool_ran(self, outcome: ToolOutcome) -> None: ...


def run_agent(
    convo: Conversation,
    question: str | None,
    tools: ToolRegistry,
    approver: Approver = deny_all,
    limits: Limits = Limits(),  # frozen, so sharing the default is safe
    *,
    observers: Sequence[RunObserver] = (),
    cancel: threading.Event | None = None,
    follow_up: Callable[[Conversation], str | None] = lambda convo: None,
    clock: Callable[[], float] = time.monotonic,
) -> RunResult:
    """Ask `question`, then keep running the tools the model asks for and asking again,
    until the model answers or a limit stops the run.

    A step is one model call. The model gets at most `limits.max_steps` calls: if it's
    still asking for tools after the last one, stop with MAX_STEPS rather than call
    again. A reply cut off by the output limit is never treated as an answer.

    `follow_up` sees each answer before it's accepted and may send the model back to work
    by returning a message for it. It must stop doing so (the step limit still applies).

    With `question=None` the run continues a restored conversation: unanswered tool
    calls are run first (they may need approval again), then the model is asked.
    """
    deadline = clock() + limits.timeout_s if limits.timeout_s is not None else None

    def stop(outcome: Outcome, answer: str | None = None, error: str | None = None) -> RunResult:
        return RunResult(outcome, answer, convo.steps, convo.messages, error)

    def interrupted() -> RunResult | None:
        if cancel is not None and cancel.is_set():
            return stop(Outcome.CANCELLED, error="Stopped.")
        if deadline is not None and clock() >= deadline:
            return stop(Outcome.TIMED_OUT, error="The run took too long and was stopped.")
        return None

    def model_step(q: str | None) -> ChatResult | RunResult:
        if (halt := interrupted()) is not None:
            return halt
        try:
            for observer in observers:
                observer.before_model_call()
            result = convo.ask(q)
        except OverBudget as e:
            return stop(Outcome.OVER_BUDGET, error=str(e))
        except ProviderError as e:
            if cancel is not None and cancel.is_set():  # a provider that can stop mid-call
                return stop(Outcome.CANCELLED, error="Stopped.")
            for observer in observers:
                observer.model_failed(e)
            return stop(Outcome.PROVIDER_FAILED, error=str(e))
        for observer in observers:
            observer.model_called(result)
        return result

    result: ChatResult | RunResult | None = None
    if question is not None or not convo.open_calls:
        result = model_step(question)

    while True:
        if isinstance(result, RunResult):
            return result
        if result is not None:
            if result.stop_reason == "length":
                return stop(Outcome.TRUNCATED, error="The model's reply was cut off.")
            if not result.message.tool_calls:
                if convo.steps < limits.max_steps and (more := follow_up(convo)) is not None:
                    result = model_step(more)
                    continue
                return stop(Outcome.ANSWERED, answer=result.message.content)
            if convo.steps >= limits.max_steps:
                return stop(Outcome.MAX_STEPS,
                            error=f"Stopped after {limits.max_steps} steps without an answer.")

        for call in convo.open_calls:
            if (halt := interrupted()) is not None:
                return halt
            try:
                outcome = dispatch(tools, call, approver, cancel)
            except RunCancelled:
                return stop(Outcome.CANCELLED, error="Stopped.")
            for observer in observers:
                observer.tool_ran(outcome)
            convo.add_tool_result(call, outcome.output)

        result = model_step(None)


# ---- demo: two tools the model has to use in order -------------------------------------

demo_tools = ToolRegistry()


@demo_tools.tool("Today's date (YYYY-MM-DD) and the day of the week.")
def get_today(args: NoArgs) -> str:
    today = Date.today()
    return json.dumps({"date": today.isoformat(), "weekday": today.strftime("%A")})


class DaysUntilArgs(BaseModel):
    date: Date = Field(description="The date, YYYY-MM-DD")


@demo_tools.tool("How many days from today until a date. Negative if it has passed.")
def days_until(args: DaysUntilArgs) -> str:
    return json.dumps({"days": (args.date - Date.today()).days})


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    question = " ".join(args) or "How many days until Christmas?"
    conversation = Conversation(OllamaProvider(), SYSTEM, demo_tools.specs())
    result = run_agent(conversation, question, demo_tools)
    for message in result.messages:
        print(show(message))
    print(f"-- {result.outcome} after {result.steps} step(s)" +
          (f": {result.error}" if result.error else ""))
    return 0 if result.outcome is Outcome.ANSWERED else 2


if __name__ == "__main__":
    raise SystemExit(main())
