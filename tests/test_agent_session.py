"""A whole run through AgentSession (scripted model), and its trace."""

import sqlite3
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path

import pytest

from fellowship_curator import db
from fellowship_curator.agent.approval import RecordingApprover, approve_all
from fellowship_curator.agent.loops import Outcome
from fellowship_curator.agent.providers.scripted import ScriptedProvider
from fellowship_curator.agent.session import AgentSession, AgentSettings
from fellowship_curator.agent.store import RunStatus
from fellowship_curator.agent.tracing import format_trace, load_trace, redact
from fellowship_curator.agent.types import Message, ToolCall
from fellowship_curator.llm.drafts import DraftEvent
from fellowship_curator.repository import Repository
from tests.conftest import TZ

TODAY = date(2026, 12, 8)


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    conn = db.connect(":memory:")
    yield conn
    conn.close()


def asks(name: str, **args: object) -> Message:
    return Message("assistant", tool_calls=(ToolCall(name, dict(args)),))


def fake_extract(path: Path, reference: date, warn: Callable[[str], None]) -> list[DraftEvent]:
    return [DraftEvent(title="Bake Sale", start_date=date(2026, 12, 12), location="Hall"),
            DraftEvent(title="Carol Sing", start_date=date(2026, 12, 19))]


def session(conn: sqlite3.Connection, replies: list[Message], tmp_path: Path,
            approver=approve_all) -> tuple[AgentSession, ScriptedProvider]:
    provider = ScriptedProvider(replies)
    return AgentSession(conn, approver=approver, extract=fake_extract, tz=TZ,
                        today=lambda: TODAY, provider_factory=lambda s: provider,
                        trace_dir=tmp_path, settings=AgentSettings()), provider


def flyer(tmp_path: Path) -> Path:
    path = tmp_path / "flyer.png"
    path.write_bytes(b"png")
    return path


EVENTS = [{"title": "Bake Sale", "start_date": "2026-12-12", "location": "Hall"},
          {"title": "Carol Sing", "start_date": "2026-12-19"}]


def test_flyer_to_review_queue(conn: sqlite3.Connection, tmp_path: Path) -> None:
    replies = [
        asks("extract_events", image="flyer.png"),
        asks("find_duplicates", events=[{"title": e["title"], "start_date": e["start_date"]}
                                        for e in EVENTS]),
        asks("create_events", events=EVENTS),
        Message("assistant", "Added 2 events to the Review Queue."),
    ]
    agent, provider = session(conn, replies, tmp_path)

    report = agent.run("Add the events from this flyer", [flyer(tmp_path)])

    assert report.result.outcome is Outcome.ANSWERED
    assert sorted(i.version.data.title for i in Repository(conn).pending_queue()) == [
        "Bake Sale", "Carol Sing"]
    # The model was told today's date and which images are attached.
    first_request, tools = provider.calls[0]
    assert "Tuesday, 2026-12-08" in first_request[0].content
    assert first_request[1].content.endswith("Attached images:\n- flyer.png")
    assert {t.name for t in tools} == {"search_calendar", "find_duplicates", "extract_events",
                                       "create_events"}
    record = agent.store.get(report.run_id)
    assert (record.status, record.steps) == (RunStatus.SUCCEEDED, 4)

    trace = load_trace(report.trace_path)  # type: ignore[arg-type]
    kinds = [s["kind"] for s in trace["spans"]]
    assert kinds == ["run", "model_call", "tool_call", "model_call", "tool_call", "model_call",
                     "approval", "tool_call", "model_call"]
    text = format_trace(trace)
    assert "extract_events" in text and "approval    create_events" in text
    assert "answer: Added 2 events" in text


def test_declined_write_changes_nothing(conn: sqlite3.Connection, tmp_path: Path) -> None:
    approver = RecordingApprover()
    replies = [asks("create_events", events=EVENTS),
               Message("assistant", "OK, I didn't add them.")]
    agent, _ = session(conn, replies, tmp_path, approver=approver)

    report = agent.run("Add a bake sale on Dec 12 and carols on Dec 19")

    assert report.result.outcome is Outcome.ANSWERED
    assert Repository(conn).pending_queue() == []
    assert "1. Bake Sale · Sat Dec 12, 2026 · Hall" in approver.requests[0].summary


def test_resume_after_a_crash(conn: sqlite3.Connection, tmp_path: Path) -> None:
    agent, _ = session(conn, [asks("create_events", events=EVENTS)], tmp_path,
                       approver=lambda r: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        agent.run("Add a bake sale on Dec 12 and a carol sing on Dec 19")
    (run_id,) = [r.id for r in agent.store.recent()]
    # The app restarts: the run was mid-approval.
    assert agent.store.recover_interrupted() == [run_id]

    again, _ = session(conn, [Message("assistant", "Added them.")], tmp_path)
    report = again.resume(run_id)

    assert report.result.answer == "Added them."
    assert len(Repository(conn).pending_queue()) == 2
    assert again.store.get(run_id).status is RunStatus.SUCCEEDED


def test_redaction() -> None:
    text = ("Call (312) 555-0199 or mail jo.smith@example.org. "
            r"Saved at C:\Users\Alex\Pictures\private\flyer.png" + " x" * 400)
    scrubbed = redact(text)
    assert "555-0199" not in scrubbed and "[phone]" in scrubbed
    assert "jo.smith" not in scrubbed and "[email]" in scrubbed
    assert "Pictures" not in scrubbed and "flyer.png" in scrubbed
    assert scrubbed.endswith("more characters]")
    assert redact({"a": ["x@y.io"]}) == {"a": ["[email]"]}


# ---- choosing the backend -----------------------------------------------------------------


def test_engine_is_the_default_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from fellowship_curator.agent.providers.llama_server import LlamaServerProvider
    from fellowship_curator.agent.providers.retry import RetryingProvider
    from fellowship_curator.agent.session import BACKEND_ENV, build_provider
    from fellowship_curator.llm.service import LlmService

    monkeypatch.delenv(BACKEND_ENV, raising=False)
    settings = AgentSettings.from_env()
    assert settings.backend == "engine"
    service = LlmService(Path("models"), Path("llm.json"), engine=None)
    provider = build_provider(settings, service)
    assert isinstance(provider, RetryingProvider)
    assert isinstance(provider.inner, LlamaServerProvider)
    with pytest.raises(ValueError, match="LlmService"):
        build_provider(settings)  # the engine backend can't run without the app's service


@pytest.mark.parametrize(("value", "expected"), [("ollama", "ollama"), ("Engine", "engine"),
                                                 ("gpt", "engine")])
def test_backend_from_environment(monkeypatch: pytest.MonkeyPatch, value: str,
                                  expected: str) -> None:
    from fellowship_curator.agent.providers.ollama import OllamaProvider
    from fellowship_curator.agent.session import BACKEND_ENV, build_provider

    monkeypatch.setenv(BACKEND_ENV, value)
    settings = AgentSettings.from_env()
    assert settings.backend == expected
    if expected == "ollama":
        assert isinstance(build_provider(settings).inner, OllamaProvider)  # type: ignore[attr-defined]
