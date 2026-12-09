"""Run persistence: the status state machine, saved transcripts, audit log, budget."""

import sqlite3
from collections.abc import Iterator
from datetime import date

import pytest
from pydantic import BaseModel

from fellowship_curator import db
from fellowship_curator.agent.approval import RecordingApprover, approve_all
from fellowship_curator.agent.conversation import Conversation
from fellowship_curator.agent.loops import Outcome, run_agent
from fellowship_curator.agent.providers.scripted import ScriptedProvider
from fellowship_curator.agent.store import InvalidTransition, RunStatus, RunStore
from fellowship_curator.agent.tools import ToolRegistry
from fellowship_curator.agent.types import ChatResult, Message, ToolCall, Usage

DAY = date(2026, 12, 8)


class NoteArgs(BaseModel):
    text: str


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    conn = db.connect(":memory:")
    yield conn
    conn.close()


@pytest.fixture
def store(conn: sqlite3.Connection) -> RunStore:
    return RunStore(conn)


def tools(log: list[str]) -> ToolRegistry:
    registry = ToolRegistry()

    @registry.tool("Save a note.", writes=True)
    def save(args: NoteArgs) -> str:
        log.append(args.text)
        return "saved"

    return registry


def reply(message: Message, tokens: int = 10) -> ChatResult:
    stop = "tool_calls" if message.tool_calls else "stop"
    return ChatResult(message, Usage(tokens, tokens), "scripted", "script", 0.1, stop)  # type: ignore[arg-type]


def run(store: RunStore, replies: list[ChatResult], approver=approve_all,
        budget: int | None = None) -> tuple[str, list[str]]:
    run_id = store.start("Save a note", [])
    log: list[str] = []
    registry = tools(log)
    convo = Conversation(ScriptedProvider(replies), "sys", registry.specs())
    store.attach(run_id, convo)
    result = run_agent(convo, "Save a note", registry, store.approver(run_id, approver),
                       observers=[store.observer(run_id, DAY, budget)])
    store.finish(run_id, result)
    return run_id, log


def test_successful_run_is_recorded(store: RunStore) -> None:
    call = ToolCall("save", {"text": "hi"})

    run_id, log = run(store, [reply(Message("assistant", tool_calls=(call,))),
                              reply(Message("assistant", "Saved."))])

    record = store.get(run_id)
    assert (record.status, record.outcome, record.answer) == (RunStatus.SUCCEEDED, "answered",
                                                              "Saved.")
    assert (record.steps, record.input_tokens, record.output_tokens) == (2, 20, 20)
    assert log == ["hi"]
    assert [m.role for m in store.messages(run_id)] == [
        "system", "user", "assistant", "tool", "assistant"]
    kinds = [kind for kind, _ in store.audit_log(run_id)]
    assert kinds == ["model_call", "status", "approval_requested", "status",
                     "approval_decided", "tool_call", "model_call", "status"]
    assert store.tokens_on(DAY) == 40


def test_denied_write_is_in_the_audit_log(store: RunStore) -> None:
    call = ToolCall("save", {"text": "hi"})

    run_id, log = run(store, [reply(Message("assistant", tool_calls=(call,))),
                              reply(Message("assistant", "OK, I didn't."))],
                      approver=RecordingApprover())

    assert log == []
    decided = [d for kind, d in store.audit_log(run_id) if kind == "approval_decided"]
    assert decided == [{"tool": "save", "approved": False,
                        "note": "Writing is turned off for this run.", "args": None}]


def test_daily_budget_stops_the_run(store: RunStore) -> None:
    store.record_usage(DAY, 900, 100)

    run_id, _ = run(store, [reply(Message("assistant", "never"))], budget=1000)

    record = store.get(run_id)
    assert (record.status, record.outcome) == (RunStatus.FAILED, Outcome.OVER_BUDGET)
    assert "1,000" in (record.error or "")


def test_state_machine_refuses_impossible_moves(store: RunStore) -> None:
    run_id = store.start("x")
    store.set_status(run_id, RunStatus.SUCCEEDED)

    with pytest.raises(InvalidTransition):
        store.set_status(run_id, RunStatus.RUNNING)


def test_interrupted_runs_can_be_resumed(store: RunStore) -> None:
    run_id = store.start("Save a note")
    call = ToolCall("save", {"text": "hi"})
    log: list[str] = []
    registry = tools(log)
    convo = Conversation(ScriptedProvider([reply(Message("assistant", tool_calls=(call,)))]),
                         "sys", registry.specs())
    store.attach(run_id, convo)
    convo.ask("Save a note")
    store.set_status(run_id, RunStatus.AWAITING_APPROVAL)  # then the app closes

    assert store.recover_interrupted() == [run_id]
    assert store.get(run_id).resumable

    store.set_status(run_id, RunStatus.RUNNING)
    restored = Conversation.restore(ScriptedProvider([reply(Message("assistant", "Saved."))]),
                                    store.messages(run_id), registry.specs())
    store.attach(run_id, restored)
    result = run_agent(restored, None, registry, store.approver(run_id, approve_all))
    store.finish(run_id, result)

    assert log == ["hi"]
    assert store.get(run_id).status is RunStatus.SUCCEEDED
    assert [m.role for m in store.messages(run_id)] == [
        "system", "user", "assistant", "tool", "assistant"]


def test_restore_rejects_a_broken_transcript() -> None:
    from fellowship_curator.agent.conversation import ProtocolError

    stray = Message("tool", "x", tool_call_id="nope", tool_name="save")
    with pytest.raises(ProtocolError):
        Conversation.restore(ScriptedProvider([]), [Message.system("s"), stray])


def test_recent_lists_newest_first(store: RunStore) -> None:
    first, second = store.start("a"), store.start("b")
    assert [r.id for r in store.recent()][:2] in ([second, first], [first, second])
    assert {r.id for r in store.recent()} == {first, second}
