"""The Agent tab, with scripted model replies and a stand-in for the approval dialog."""

import sqlite3
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor, QImage
from pytestqt.qtbot import QtBot

from fellowship_curator import db
from fellowship_curator.agent.approval import Approval, ApprovalRequest, Choice, Preview
from fellowship_curator.agent.providers.scripted import ScriptedProvider
from fellowship_curator.agent.store import RunStatus, RunStore
from fellowship_curator.agent.tools.curator import CreateEventsArgs, EventInput
from fellowship_curator.agent.tools.sources import AddFromSourceArgs, FetchSourceArgs
from fellowship_curator.agent.types import Message, ToolCall
from fellowship_curator.llm.drafts import DraftEvent
from fellowship_curator.repository import Repository
from fellowship_curator.ui.agent_view import AgentView, ApprovalDialog
from tests.test_llm_ui import FakeLlm

TODAY = date(2026, 12, 8)
DRAFTS = [DraftEvent(title="Bake Sale", start_date=date(2026, 12, 12)),
          DraftEvent(title="Carol Sing", start_date=date(2026, 12, 19))]
EVENTS = [{"title": "Bake Sale", "start_date": "2026-12-12"},
          {"title": "Carol Sing", "start_date": "2026-12-19"}]


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = db.connect(tmp_path / "curator.sqlite3")
    yield conn
    conn.close()


def asks(name: str, **args: object) -> Message:
    return Message("assistant", tool_calls=(ToolCall(name, dict(args)),))


def flyer(tmp_path: Path) -> Path:
    path = tmp_path / "flyer.png"
    image = QImage(40, 40, QImage.Format.Format_RGB32)
    image.fill(QColor("white"))
    image.save(str(path))
    return path


def view(qtbot: QtBot, conn: sqlite3.Connection, tmp_path: Path, replies: list[Message],
         ask=lambda request, parent: Approval.yes()) -> AgentView:
    provider = ScriptedProvider(replies)
    settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    widget = AgentView(conn, FakeLlm(tmp_path / "llm", DRAFTS), settings,
                       provider_factory=lambda s: provider, ask=ask, today=lambda: TODAY)
    qtbot.addWidget(widget)
    return widget


def run(qtbot: QtBot, widget: AgentView, text: str) -> None:
    widget.request.setPlainText(text)
    qtbot.mouseClick(widget.run_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not widget.is_running(), timeout=10_000)


def test_flyer_to_review_queue(qtbot: QtBot, conn: sqlite3.Connection, tmp_path: Path) -> None:
    asked: list[ApprovalRequest] = []
    widget = view(qtbot, conn, tmp_path, [
        asks("extract_events", image="flyer.png"),
        asks("create_events", events=EVENTS),
        Message("assistant", "Added 2 events to the Review Queue."),
    ], ask=lambda request, parent: (asked.append(request), Approval.yes())[1])
    widget.add_images([flyer(tmp_path)])

    with qtbot.waitSignal(widget.changed, timeout=10_000):
        run(qtbot, widget, "Add the events from this flyer")

    assert sorted(i.version.data.title for i in Repository(conn).pending_queue()) == [
        "Bake Sale", "Carol Sing"]
    assert [r.tool for r in asked] == ["create_events"]
    text = widget.output.toPlainText()
    assert "You: Add the events from this flyer  [flyer.png]" in text
    assert "extract_events: ok" in text
    assert "Assistant: Added 2 events to the Review Queue." in text
    assert widget.status.text() == "Done in 3 steps."


def test_declining_writes_nothing(qtbot: QtBot, conn: sqlite3.Connection,
                                  tmp_path: Path) -> None:
    widget = view(qtbot, conn, tmp_path, [
        asks("create_events", events=EVENTS), Message("assistant", "OK, nothing added.")],
        ask=lambda request, parent: Approval.no("not now"))

    run(qtbot, widget, "Add a bake sale on Dec 12 and a carol sing on Dec 19")

    assert Repository(conn).pending_queue() == []
    assert "Assistant: OK, nothing added." in widget.output.toPlainText()


def test_model_unreachable_is_explained(qtbot: QtBot, conn: sqlite3.Connection,
                                        tmp_path: Path) -> None:
    from fellowship_curator.agent.providers import ProviderError

    class Down:
        name, model = "ollama", "qwen3:8b"

        def chat(self, messages: object, tools: object = ()) -> object:
            raise ProviderError("Ollama isn't running. Start it and try again.")

    settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    widget = AgentView(conn, FakeLlm(tmp_path / "llm", []), settings,
                       provider_factory=lambda s: Down())  # type: ignore[arg-type,return-value]
    qtbot.addWidget(widget)

    run(qtbot, widget, "Hello")

    assert "Stopped: Ollama isn't running." in widget.output.toPlainText()
    assert widget.status.text() == "Didn't finish."


def test_interrupted_run_can_be_resumed(qtbot: QtBot, conn: sqlite3.Connection,
                                        tmp_path: Path) -> None:
    store = RunStore(conn)
    run_id = store.start("Add a bake sale on Dec 12")
    from fellowship_curator.agent.conversation import Conversation

    convo = Conversation(ScriptedProvider([asks("create_events", events=EVENTS[:1])]), "sys")
    store.attach(run_id, convo)
    convo.ask("Add a bake sale on Dec 12")
    store.set_status(run_id, RunStatus.AWAITING_APPROVAL)  # and then the app was closed

    widget = view(qtbot, conn, tmp_path, [Message("assistant", "Added it.")])
    assert widget.resume_bar.isVisibleTo(widget)
    assert "Add a bake sale on Dec 12" in widget.resume_label.text()

    qtbot.mouseClick(widget.resume_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not widget.is_running(), timeout=10_000)

    assert [i.version.data.title for i in Repository(conn).pending_queue()] == ["Bake Sale"]
    assert store.get(run_id).status is RunStatus.SUCCEEDED
    assert not widget.resume_bar.isVisibleTo(widget)


def test_in_memory_database_disables_the_tab(qtbot: QtBot, tmp_path: Path) -> None:
    memory = db.connect(":memory:")
    settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    widget = AgentView(memory, FakeLlm(tmp_path / "llm", []), settings)
    qtbot.addWidget(widget)
    assert not widget.run_button.isEnabled()
    memory.close()


def test_approval_dialog_can_narrow(qtbot: QtBot) -> None:
    args = CreateEventsArgs(events=[EventInput(title="Bake Sale", start_date=date(2026, 12, 12)),
                                    EventInput(title="Carol Sing", start_date=date(2026, 12, 19))])
    dialog = ApprovalDialog(ApprovalRequest("create_events", args, "summary"))
    qtbot.addWidget(dialog)
    assert dialog.yes.text() == "Add 2 events"

    assert dialog.events is not None
    dialog.events.item(1).setCheckState(Qt.CheckState.Unchecked)
    assert dialog.yes.text() == "Add 1 event"
    dialog.accept()

    decision = dialog.decision()
    assert decision.approved
    assert [e.title for e in decision.args.events] == ["Bake Sale"]  # type: ignore[union-attr]


def test_approval_dialog_no_with_a_note(qtbot: QtBot) -> None:
    args = CreateEventsArgs(events=[EventInput(title="Bake Sale", start_date=date(2026, 12, 12))])
    dialog = ApprovalDialog(ApprovalRequest("create_events", args, "summary"))
    qtbot.addWidget(dialog)
    dialog.note.setText("wrong date")
    dialog.reject()

    assert dialog.decision() == Approval.no("wrong date")


def test_approval_dialog_for_a_source(qtbot: QtBot) -> None:
    preview = Preview("From Gallagher Way", "This uses the previous fetch from Mon Dec 7.", (
        Choice(2, "Sat Dec 12 · Winter Market", "https://example.org/market"),
        Choice(5, "Wed Dec 16 · Skate Night", "file:///C:/Windows/notepad.exe")))
    args = AddFromSourceArgs(source="gallagher_way", numbers=[2, 5])
    dialog = ApprovalDialog(ApprovalRequest("add_from_source", args, "summary", preview))
    qtbot.addWidget(dialog)
    assert dialog.source is not None and dialog.source.text() == "From Gallagher Way"
    assert dialog.warning is not None and "previous fetch" in dialog.warning.text()
    assert dialog.events is not None
    assert "https://example.org/market" in dialog.events.item(0).text()
    dialog.events.setCurrentRow(0)
    assert dialog.open_link.isEnabled()
    dialog.events.setCurrentRow(1)
    assert not dialog.open_link.isEnabled()  # only web links can be opened

    dialog.events.item(0).setCheckState(Qt.CheckState.Unchecked)
    dialog.accept()
    assert dialog.decision().args == AddFromSourceArgs(source="gallagher_way", numbers=[5])


def test_approval_dialog_for_checking_a_website(qtbot: QtBot) -> None:
    args = FetchSourceArgs(source="gallagher_way")
    dialog = ApprovalDialog(ApprovalRequest("fetch_source", args, "Get events from Gallagher Way?",
                                            writes=False))
    qtbot.addWidget(dialog)
    assert dialog.windowTitle() == "The assistant wants to check a website"
    assert (dialog.yes.text(), dialog.no.text()) == ("Allow", "Don't check")
