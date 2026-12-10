"""The Assistant tab: ask in plain words ("add the events from this flyer and check for
duplicates"), attach images, watch the agent work, and approve anything it wants to write.

The agent runs on a worker thread with its own database connection (WAL lets the two
connections share the file). When it wants to write, the request crosses to the UI
thread, the approval dialog shows exactly what would be added, and the worker waits for
the answer.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from datetime import date
from pathlib import Path

from pydantic import BaseModel
from PySide6.QtCore import QObject, QSettings, Qt, QThreadPool, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QDragEnterEvent, QDropEvent, QShowEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from fellowship_curator import APP_NAME, db
from fellowship_curator.agent.approval import Approval, ApprovalRequest
from fellowship_curator.agent.loops import Outcome
from fellowship_curator.agent.providers.groq import GroqProvider
from fellowship_curator.agent.session import (
    AgentSession,
    AgentSettings,
    ProgressObserver,
    ProviderFactory,
    RunReport,
    llm_extractor,
)
from fellowship_curator.agent.store import RunRecord, RunStore
from fellowship_curator.agent.tools.curator import (
    IMAGE_SUFFIXES,
    CreateEventsArgs,
    describe_event,
)
from fellowship_curator.agent.tools.sources import AddFromSourceArgs
from fellowship_curator.integrations import Registry
from fellowship_curator.llm.service import LlmService
from fellowship_curator.paths import agent_traces_dir
from fellowship_curator.ui.llm_view import local_zone
from fellowship_curator.ui.workers import BackgroundTask

log = logging.getLogger(__name__)

HOSTED_KEY = "agent/allow_hosted"
APPROVAL_POLL_S = 0.2


# ---- approval -------------------------------------------------------------------------------


class ApprovalDialog(QDialog):
    """Shows exactly what the agent wants to write. Each event can be unticked, so the
    person can say yes to some and no to the rest. Events from a website show the source,
    their link, and a warning when they come from an earlier fetch."""

    def __init__(self, request: ApprovalRequest, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.request = request
        self.setWindowTitle("The assistant wants to make a change" if request.writes
                            else "The assistant wants to check a website")
        layout = QVBoxLayout(self)
        self.events: QListWidget | None = None
        self.source: QLabel | None = None
        self.warning: QLabel | None = None
        self.open_link = QPushButton("Open event page")
        rows: list[tuple[str, str]] = []
        if isinstance(request.args, CreateEventsArgs):
            rows = [(describe_event(e), "") for e in request.args.events]
        elif request.preview is not None:
            rows = [(c.label, c.url) for c in request.preview.choices]
        if rows:
            layout.addWidget(QLabel(
                "Add these events to the Review Queue? Untick any you don't want.\n"
                "You can still check and edit them there before they reach your calendar."))
            if request.preview is not None:
                self.source = _plain_label(request.preview.source)
                layout.addWidget(self.source)
                if request.preview.warning:
                    self.warning = _plain_label(f"⚠ {request.preview.warning}")
                    layout.addWidget(self.warning)
            self.events = QListWidget()
            for label, url in rows:
                item = QListWidgetItem(f"{label}\n{url}" if url else label)
                item.setData(Qt.ItemDataRole.UserRole, url)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked)
                self.events.addItem(item)
            self.events.itemChanged.connect(self._update_button)
            layout.addWidget(self.events)
            if any(url for _, url in rows):
                self.events.currentItemChanged.connect(self._update_link)
                self.open_link.clicked.connect(self._open_link)
                layout.addWidget(self.open_link, 0, Qt.AlignmentFlag.AlignLeft)
                self._update_link()
        elif not request.writes:
            layout.addWidget(_plain_label(request.summary))
        else:
            layout.addWidget(QLabel(f"The assistant wants to run {request.tool}:"))
            details = QPlainTextEdit(request.summary)
            details.setReadOnly(True)
            layout.addWidget(details)
        self.note = QLineEdit()
        self.note.setPlaceholderText("If you say no, tell the assistant why (optional)")
        layout.addWidget(self.note)
        self.buttons = QDialogButtonBox()
        self.yes = self.buttons.addButton("Add", QDialogButtonBox.ButtonRole.AcceptRole)
        self.no = self.buttons.addButton("Don't add" if request.writes else "Don't check",
                                         QDialogButtonBox.ButtonRole.RejectRole)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        if rows or request.writes:
            self.resize(640, 360)
        self._update_button()

    def _link(self) -> QUrl | None:
        """The selected event's page. Only web links: this text came from a website."""
        item = self.events.currentItem() if self.events is not None else None
        url = QUrl(item.data(Qt.ItemDataRole.UserRole) or "") if item is not None else QUrl()
        return url if url.isValid() and url.scheme() in ("http", "https") else None

    def _update_link(self) -> None:
        self.open_link.setEnabled(self._link() is not None)

    def _open_link(self) -> None:
        if (url := self._link()) is not None:
            QDesktopServices.openUrl(url)

    def _checked(self) -> list[int]:
        if self.events is None:
            return []
        return [i for i in range(self.events.count())
                if self.events.item(i).checkState() == Qt.CheckState.Checked]

    def _update_button(self) -> None:
        if self.events is not None:
            count = len(self._checked())
            self.yes.setText(f"Add {count} event{'s' if count != 1 else ''}")
            self.yes.setEnabled(count > 0)
        else:
            self.yes.setText("Allow")

    def decision(self) -> Approval:
        """What the person decided, once the dialog has closed."""
        if self.result() != QDialog.DialogCode.Accepted:
            return Approval.no(self.note.text().strip())
        if self.events is not None:
            chosen = self._checked()
            if not chosen:
                return Approval.no(self.note.text().strip())
            if len(chosen) < self.events.count():
                return Approval.yes(self._narrowed(chosen))
        return Approval.yes()

    def _narrowed(self, chosen: list[int]) -> BaseModel:
        args, preview = self.request.args, self.request.preview
        if isinstance(args, CreateEventsArgs):
            return CreateEventsArgs(events=[args.events[i] for i in chosen])
        assert isinstance(args, AddFromSourceArgs) and preview is not None
        return args.model_copy(update={"numbers": [preview.choices[i].number for i in chosen]})

    @classmethod
    def ask(cls, request: ApprovalRequest, parent: QWidget | None) -> Approval:
        dialog = cls(request, parent)
        dialog.exec()
        return dialog.decision()


def _plain_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


class UiApprover(QObject):
    """Called on the agent's worker thread; asks on the UI thread and waits for the answer.
    A stopped run stops waiting and counts as a no."""

    _requested = Signal(object)

    def __init__(self, parent: QWidget, ask: Callable[[ApprovalRequest, QWidget], Approval]
                 = ApprovalDialog.ask) -> None:
        super().__init__(parent)
        self._parent, self._ask = parent, ask
        self._requested.connect(self._show, Qt.ConnectionType.QueuedConnection)
        self._answer: Approval | None = None
        self._answered = threading.Event()
        self.waiting = False

    def bind(self, cancel: threading.Event) -> Callable[[ApprovalRequest], Approval]:
        def approve(request: ApprovalRequest) -> Approval:
            self._answer = None
            self._answered.clear()
            self._requested.emit(request)
            while not self._answered.wait(APPROVAL_POLL_S):
                if cancel.is_set():
                    return Approval.no("The run was stopped.")
            return self._answer or Approval.no()

        return approve

    @Slot(object)
    def _show(self, request: ApprovalRequest) -> None:
        self.waiting = True
        try:
            self._answer = self._ask(request, self._parent)
        finally:
            self.waiting = False
            self._answered.set()


# ---- the tab --------------------------------------------------------------------------------


class AgentView(QWidget):
    changed = Signal()
    status_message = Signal(str)

    def __init__(
        self,
        conn: sqlite3.Connection,
        llm: LlmService,
        settings: QSettings | None = None,
        *,
        db_path: Path | None = None,
        registry: Registry | None = None,
        provider_factory: ProviderFactory | None = None,  # default: build_provider
        ask: Callable[[ApprovalRequest, QWidget], Approval] = ApprovalDialog.ask,
        today: Callable[[], date] = date.today,
    ) -> None:
        super().__init__()
        self._today = today
        self._llm = llm
        self._settings = settings or QSettings(APP_NAME, APP_NAME)
        self._db_path = db_path if db_path is not None else _file_of(conn)
        self._provider_factory = provider_factory
        self._registry = registry or {}
        self._store = RunStore(conn)
        self._approver = UiApprover(self, ask)
        self._task: BackgroundTask | None = None
        self.setAcceptDrops(True)

        self.request = QPlainTextEdit()
        self.request.setPlaceholderText(
            "What should the assistant do? For example: “Add the events from this flyer and "
            "skip any I already have.”")
        self.request.setMaximumHeight(90)
        self.attachments = QListWidget()
        self.attachments.setMaximumHeight(90)
        self.attach_button = QPushButton("Attach images…")
        self.attach_button.clicked.connect(self.choose_images)
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(self.remove_selected)
        self.run_button = QPushButton("Run")
        self.run_button.setDefault(True)
        self.run_button.clicked.connect(self.run)
        self.stop_button = QPushButton("Stop")
        self.stop_button.clicked.connect(self.stop)
        self.hosted = QCheckBox("If the local model fails, use Groq instead "
                                "(sends this conversation off your computer)")
        self.hosted.setChecked(str(self._settings.value(HOSTED_KEY, "false")).lower() == "true")
        self.hosted.toggled.connect(lambda on: self._settings.setValue(HOSTED_KEY, on))
        if not GroqProvider.configured():
            self.hosted.setChecked(False)
            self.hosted.setEnabled(False)
            self.hosted.setToolTip("Set the GROQ_API_KEY environment variable to enable this.")

        self.resume_label = QLabel()
        self.resume_button = QPushButton("Resume")
        self.resume_button.clicked.connect(self.resume_interrupted)
        resume_row = QHBoxLayout()
        resume_row.addWidget(self.resume_label, 1)
        resume_row.addWidget(self.resume_button)
        self.resume_bar = QWidget()
        self.resume_bar.setLayout(resume_row)

        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.status = QLabel()

        files = QVBoxLayout()
        files.addWidget(self.attach_button)
        files.addWidget(self.remove_button)
        files.addStretch(1)
        inputs = QHBoxLayout()
        inputs.addWidget(self.request, 3)
        inputs.addWidget(self.attachments, 2)
        inputs.addLayout(files)
        self.model_label = QLabel()
        self.model_label.setToolTip("The assistant uses the model set up on the "
                                    "Flyers & Screenshots tab. Change it there.")
        buttons = QHBoxLayout()
        buttons.addWidget(self.model_label)
        buttons.addSpacing(16)
        buttons.addWidget(self.hosted, 1)
        buttons.addWidget(self.stop_button)
        buttons.addWidget(self.run_button)
        layout = QVBoxLayout(self)
        layout.addWidget(self.resume_bar)
        layout.addLayout(inputs)
        layout.addLayout(buttons)
        layout.addWidget(self.output, 1)
        layout.addWidget(self.status)

        if self._db_path is None:
            self.status.setText("The assistant needs the app's database file (not available here).")
        self._interrupted: list[RunRecord] = []
        self._store.recover_interrupted()
        self.refresh_interrupted()
        self.refresh_model_label()
        self._update_buttons()

    def refresh_model_label(self) -> None:
        """Which model runs the assistant. Refreshed whenever the tab is shown, since the
        model can be changed on the Flyers & Screenshots tab meanwhile."""
        settings = AgentSettings.from_env()
        if settings.backend == "ollama":
            self.model_label.setText(f"Model: {settings.model} (Ollama)")
        elif summary := self._llm.model_summary():
            self.model_label.setText(f"Model: {summary}")
        else:
            self.model_label.setText("No model yet: set one up on the Flyers & Screenshots tab")

    def showEvent(self, event: QShowEvent) -> None:
        self.refresh_model_label()
        super().showEvent(event)

    # ---- attachments --------------------------------------------------------------------

    def attached(self) -> list[Path]:
        return [Path(self.attachments.item(i).data(Qt.ItemDataRole.UserRole))
                for i in range(self.attachments.count())]

    def add_images(self, paths: list[Path]) -> None:
        have = set(self.attached())
        for path in paths:
            if path.suffix.lower() in IMAGE_SUFFIXES and path.is_file() and path not in have:
                item = QListWidgetItem(path.name)
                item.setData(Qt.ItemDataRole.UserRole, str(path))
                item.setToolTip(str(path))
                self.attachments.addItem(item)
        self._update_buttons()

    def choose_images(self) -> None:
        names, _ = QFileDialog.getOpenFileNames(
            self, "Attach images", "",
            "Images (" + " ".join(f"*{s}" for s in sorted(IMAGE_SUFFIXES)) + ")")
        self.add_images([Path(n) for n in names])

    def remove_selected(self) -> None:
        for item in self.attachments.selectedItems():
            self.attachments.takeItem(self.attachments.row(item))
        self._update_buttons()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        self.add_images([Path(u.toLocalFile()) for u in event.mimeData().urls()
                         if u.isLocalFile()])

    # ---- running ------------------------------------------------------------------------

    def is_running(self) -> bool:
        return self._task is not None

    def run(self) -> None:
        text = self.request.toPlainText().strip()
        if not text or self.is_running() or self._db_path is None:
            return
        attachments = self.attached()
        self.output.clear()
        self._say(f"You: {text}" + (f"  [{', '.join(p.name for p in attachments)}]"
                                    if attachments else ""))
        self._start(lambda session, cancel: session.run(text, attachments, cancel))

    def resume_interrupted(self) -> None:
        if not self._interrupted or self.is_running():
            return
        record = self._interrupted[0]
        self.output.clear()
        self._say(f"Resuming: {record.request}")
        self._start(lambda session, cancel: session.resume(record.id, cancel))

    def _start(self, job: Callable[[AgentSession, threading.Event], RunReport]) -> None:
        db_path = self._db_path
        assert db_path is not None
        settings = AgentSettings.from_env(allow_hosted=self.hosted.isChecked())
        llm, approver, factory = self._llm, self._approver, self._provider_factory
        today, registry = self._today, self._registry

        def work(cancel: threading.Event, progress: Callable[[str], None]) -> RunReport:
            conn = db.connect(db_path)
            try:
                bound = llm.bound(cancel)
                extract = llm_extractor(bound, cancel) if llm.ready else None
                session = AgentSession(
                    conn, approver=approver.bind(cancel), extract=extract, settings=settings,
                    tz=local_zone(), today=today, llm=bound, provider_factory=factory,
                    registry=registry, notify=progress,
                    trace_dir=agent_traces_dir(),
                    observers=[ProgressObserver(progress)])
                return job(session, cancel)
            finally:
                conn.close()

        task = BackgroundTask(work, name="agent run")
        task.deliver_to(self, succeeded=self._finished, progress=self._say,
                        failed=self._failed, cancelled=self._cancelled, done=self._done)
        self._task = task
        self.status.setText("Working…")
        self._update_buttons()
        QThreadPool.globalInstance().start(task)

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self.status.setText("Stopping…")

    def _finished(self, report: object) -> None:
        assert isinstance(report, RunReport)
        result = report.result
        if result.answer is not None:
            self._say(f"\nAssistant: {result.answer}")
            self.status.setText(f"Done in {result.steps} steps.")
        else:
            self._say(f"\nStopped: {result.error}")
            self.status.setText("Didn't finish." if result.outcome is not Outcome.CANCELLED
                                else "Stopped.")
        self.status_message.emit(f"Assistant run {report.run_id}: {result.outcome}")
        self.changed.emit()

    def _failed(self, error: str) -> None:
        self._say(f"\nSomething went wrong: {error}")
        self.status.setText("Failed.")
        self.changed.emit()

    def _cancelled(self) -> None:
        self._say("\nStopped.")
        self.status.setText("Stopped.")
        self.changed.emit()

    def _done(self) -> None:
        self._task = None
        self.refresh_interrupted()
        self._update_buttons()

    def _say(self, line: str) -> None:
        self.output.appendPlainText(line)

    # ---- state --------------------------------------------------------------------------

    def refresh_interrupted(self) -> None:
        self._interrupted = [r for r in self._store.recent(50) if r.resumable]
        if self._interrupted:
            first = self._interrupted[0]
            self.resume_label.setText(
                f"A run was interrupted before it finished: “{first.request[:80]}”")
        self.resume_bar.setVisible(bool(self._interrupted))

    def _update_buttons(self) -> None:
        running = self.is_running()
        usable = self._db_path is not None
        self.run_button.setEnabled(usable and not running)
        self.stop_button.setEnabled(running)
        self.resume_button.setEnabled(usable and not running)
        self.remove_button.setEnabled(self.attachments.count() > 0)

    def cancel_and_wait(self, timeout_ms: int = 5000) -> None:
        if self._task is not None:
            self._task.cancel()
            QThreadPool.globalInstance().waitForDone(timeout_ms)


def _file_of(conn: sqlite3.Connection) -> Path | None:
    """The database file behind a connection, or None for an in-memory one."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return Path(row[2]) if row[2] else None
    return None
