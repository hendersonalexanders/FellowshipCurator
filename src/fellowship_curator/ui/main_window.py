"""Top-level window: Integrations | Flyers & Screenshots | Review Queue | Accepted |
Assistant, plus a log panel."""

import logging
import sys

from PySide6.QtCore import QObject, QPoint, QRect, QSettings, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QDockWidget,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QTabWidget,
)

from fellowship_curator import APP_NAME, __version__
from fellowship_curator.agent.tools.curator import SOURCE_ID as AGENT_SOURCE_ID
from fellowship_curator.agent.tools.curator import SOURCE_NAME as AGENT_SOURCE_NAME
from fellowship_curator.llm.service import LlmService
from fellowship_curator.paths import data_dir, log_path
from fellowship_curator.repository import Repository
from fellowship_curator.runner import RunService
from fellowship_curator.ui.accepted_view import AcceptedView
from fellowship_curator.ui.agent_view import AgentView
from fellowship_curator.ui.integrations_view import IntegrationsView
from fellowship_curator.ui.llm_view import SOURCE_ID as LLM_SOURCE_ID
from fellowship_curator.ui.llm_view import SOURCE_NAME as LLM_SOURCE_NAME
from fellowship_curator.ui.llm_view import LlmView
from fellowship_curator.ui.queue_view import QueueView


class _LogSignal(QObject):
    record = Signal(str)


class _LogBridge(logging.Handler):
    """Forwards log records (from any thread) to the UI thread via a queued signal."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.signal = _LogSignal()
        self.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S")
        )

    def emit(self, record: logging.LogRecord) -> None:
        self.signal.record.emit(self.format(record))


# Named for what goes in, not the technique: the person using the app needn't know what
# an LLM or an agent is. "&&" shows one "&" (a single "&" marks a keyboard shortcut).
LLM_TAB = "Flyers && Screenshots"
AGENT_TAB = "Assistant"


class MainWindow(QMainWindow):
    def __init__(
        self,
        repo: Repository,
        service: RunService,
        settings: QSettings | None = None,
        llm: LlmService | None = None,
    ) -> None:
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self._set_default_geometry(1600, 900)

        names = {iid: cls.display_name for iid, cls in service.registry.items()}
        names[LLM_SOURCE_ID] = LLM_SOURCE_NAME
        names[AGENT_SOURCE_ID] = AGENT_SOURCE_NAME
        llm = llm or LlmService.for_app()
        settings = settings or QSettings(APP_NAME, APP_NAME)
        self.queue_view = QueueView(repo, names, settings)
        self.accepted_view = AcceptedView(repo)
        self.llm_view = LlmView(llm, repo)
        self.agent_view = AgentView(repo.connection, llm, settings,
                                    registry=service.registry)
        self.integrations_view = IntegrationsView(service, llm)

        # Left to right in the order events flow: where they come from, then reviewing,
        # then what was accepted. The assistant can do any of it, so it sits at the end.
        self.tabs = QTabWidget()
        self.tabs.addTab(self.integrations_view, "Integrations")
        self.tabs.addTab(self.llm_view, LLM_TAB)
        self.tabs.addTab(self.queue_view, "")
        self.tabs.addTab(self.accepted_view, "")
        self.tabs.addTab(self.agent_view, AGENT_TAB)
        self.setCentralWidget(self.tabs)

        views = (self.queue_view, self.accepted_view, self.llm_view, self.agent_view,
                 self.integrations_view)
        for view in views:
            view.changed.connect(self.refresh)
        # The assistant can fetch from a source, which changes its last run and cooldown.
        self.agent_view.changed.connect(self.integrations_view.refresh)
        for view in views[1:]:
            view.status_message.connect(self._status)

        self._build_log_dock()
        self._build_menu()
        self.refresh()
        self.integrations_view.refresh()

    def _build_log_dock(self) -> None:
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        dock = QDockWidget("Log", self)
        dock.setObjectName("log")
        dock.setWidget(self.log_view)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, dock)
        dock.hide()
        self.log_dock = dock

        self._log_bridge = _LogBridge()
        self._log_bridge.signal.record.connect(self.log_view.appendPlainText)
        logging.getLogger().addHandler(self._log_bridge)

    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu("&File")
        export = QAction("&Export .ics…", self)
        export.setShortcut(QKeySequence("Ctrl+E"))
        export.triggered.connect(self.accepted_view.export)
        open_data = QAction("Open data folder", self)
        open_data.triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(data_dir())))
        )
        quit_action = QAction("&Quit", self)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(self.close)
        file_menu.addActions([export, open_data])
        file_menu.addSeparator()
        file_menu.addAction(quit_action)

        view_menu = self.menuBar().addMenu("&View")
        view_menu.addAction(self.log_dock.toggleViewAction())

        help_menu = self.menuBar().addMenu("&Help")
        about = QAction(f"About {APP_NAME}", self)
        about.triggered.connect(self._show_about)
        help_menu.addAction(about)

    def _show_about(self) -> None:
        QMessageBox.about(
            self,
            f"About {APP_NAME}",
            f"<b>{APP_NAME}</b> version {__version__}<br><br>"
            f"Your events and settings are stored in:<br><code>{data_dir()}</code><br><br>"
            f"Log file (useful when reporting a problem):<br><code>{log_path()}</code>",
        )

    def _set_default_geometry(self, width: int, height: int) -> None:
        """Preferred size, shrunk to fit the screen (leaving a margin), centered."""
        self.resize(width, height)
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        size = QSize(
            min(width, int(available.width() * 0.95)),
            min(height, int(available.height() * 0.9)),
        )
        self.resize(size)
        frame = QRect(QPoint(0, 0), size)
        frame.moveCenter(available.center())
        self.move(frame.topLeft())

    def bring_to_front(self) -> None:
        """Surface the window once at launch without pinning it above other apps."""
        self.raise_()
        self.activateWindow()
        if sys.platform == "win32":
            # Windows focus-stealing prevention ignores raise_() for apps started from a
            # terminal, so the window can open behind others. Toggling TOPMOST on and back
            # off moves it to the top of the z-order; afterwards it stacks normally.
            import ctypes

            user32 = ctypes.windll.user32
            hwnd = int(self.winId())
            hwnd_topmost, hwnd_notopmost = -1, -2
            flags = 0x0001 | 0x0002 | 0x0040  # SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
            user32.SetWindowPos(hwnd, hwnd_topmost, 0, 0, 0, 0, flags)
            user32.SetWindowPos(hwnd, hwnd_notopmost, 0, 0, 0, 0, flags)
            user32.SetForegroundWindow(hwnd)

    def refresh(self) -> None:
        self.queue_view.refresh()
        self.accepted_view.refresh()
        self.tabs.setTabText(self.tabs.indexOf(self.queue_view),
                             f"Review Queue ({self.queue_view.count()})")
        self.tabs.setTabText(self.tabs.indexOf(self.accepted_view),
                             f"Accepted ({self.accepted_view.count()})")

    def _status(self, message: str) -> None:
        self.statusBar().showMessage(message, 10_000)
        logging.getLogger(__name__).info(message)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.integrations_view.is_running():
            self.integrations_view.cancel_and_wait()
        if self.agent_view.is_running():
            self.agent_view.cancel_and_wait()
        self.llm_view.shutdown()
        logging.getLogger().removeHandler(self._log_bridge)
        super().closeEvent(event)
