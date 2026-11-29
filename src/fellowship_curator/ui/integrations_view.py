"""Enable/disable integrations and run them on demand."""

from PySide6.QtCore import Qt, QThreadPool, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from fellowship_curator.llm.service import LlmService
from fellowship_curator.models import ScrapedEvent
from fellowship_curator.runner import IntegrationInfo, RunService
from fellowship_curator.ui.format import format_timedelta
from fellowship_curator.ui.style import style_table
from fellowship_curator.ui.workers import FetchWorker

_COLUMNS = ["Enabled", "Integration", "Last run", "Last result", "Cooldown"]


class IntegrationsView(QWidget):
    changed = Signal()
    status_message = Signal(str)

    def __init__(self, service: RunService, llm: LlmService | None = None) -> None:
        super().__init__()
        self._service = service
        self._llm = llm
        self._worker: FetchWorker | None = None
        self._ids: list[str] = []

        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        style_table(self.table)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.itemChanged.connect(self._on_item_changed)

        self.run_selected_btn = QPushButton("Run selected")
        self.run_enabled_btn = QPushButton("Run all enabled")
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.run_selected_btn.clicked.connect(self._run_selected)
        self.run_enabled_btn.clicked.connect(self._run_enabled)
        self.cancel_btn.clicked.connect(self._cancel)
        self.progress_label = QLabel()

        bar = QHBoxLayout()
        bar.addWidget(self.run_selected_btn)
        bar.addWidget(self.run_enabled_btn)
        bar.addWidget(self.cancel_btn)
        bar.addWidget(self.progress_label, 1)

        hint = QLabel(
            "Integrations only run when you press Run. Each one has a cooldown so a source "
            "is contacted at most every few days."
        )
        hint.setWordWrap(True)

        layout = QVBoxLayout(self)
        layout.addWidget(hint)
        layout.addWidget(self.table)
        layout.addLayout(bar)

    # ---- table --------------------------------------------------------------------------

    def refresh(self) -> None:
        infos = self._service.all_info()
        self._ids = [i.cls.id for i in infos]
        self.table.blockSignals(True)
        self.table.setRowCount(len(infos))
        for row, info in enumerate(infos):
            self._fill_row(row, info)
        self.table.blockSignals(False)

    def _fill_row(self, row: int, info: IntegrationInfo) -> None:
        enabled = QTableWidgetItem()
        enabled.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
                         | Qt.ItemFlag.ItemIsSelectable)
        enabled.setCheckState(
            Qt.CheckState.Checked if info.state.enabled else Qt.CheckState.Unchecked
        )
        name = QTableWidgetItem(info.cls.display_name)
        name.setToolTip(info.cls.description)
        last_run = info.state.last_run_at
        last_run_text = last_run.astimezone().strftime("%Y-%m-%d %H:%M") if last_run else "Never"
        cells = [
            enabled,
            name,
            QTableWidgetItem(last_run_text),
            QTableWidgetItem(info.state.last_result or ""),
            QTableWidgetItem(
                f"{format_timedelta(info.cooldown_remaining)} left"
                if info.cooldown_remaining else "Ready"
            ),
        ]
        for col, item in enumerate(cells):
            self.table.setItem(row, col, item)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() == 0:
            self._service.set_enabled(
                self._ids[item.row()], item.checkState() == Qt.CheckState.Checked
            )

    def _enabled_ids(self, rows: list[int]) -> list[str]:
        return [
            self._ids[r] for r in rows
            if (item := self.table.item(r, 0)) and item.checkState() == Qt.CheckState.Checked
        ]

    # ---- running ------------------------------------------------------------------------

    def _run_selected(self) -> None:
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            self.status_message.emit("Select one or more integrations to run.")
            return
        ids = self._enabled_ids(rows)
        if not ids:
            self.status_message.emit("The selected integrations are disabled.")
            return
        self._start(ids)

    def _run_enabled(self) -> None:
        ids = self._enabled_ids(list(range(self.table.rowCount())))
        if not ids:
            self.status_message.emit("No integrations are enabled.")
            return
        self._start(ids)

    def _start(self, ids: list[str]) -> None:
        blocked = self._service.blocked_by_cooldown(ids)
        if blocked:
            names = "\n".join(
                f"• {self._service.registry[i].display_name}: {format_timedelta(left)} left"
                for i, left in blocked.items()
            )
            answer = QMessageBox.question(
                self,
                "Cooldown active",
                f"These integrations ran recently:\n\n{names}\n\n"
                "Run them anyway? Choose No to skip them.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                return
            if answer == QMessageBox.StandardButton.No:
                ids = [i for i in ids if i not in blocked]
            if not ids:
                return

        worker = FetchWorker([self._service.registry[i] for i in ids], self._llm)
        worker.signals.progress.connect(self._on_progress)
        worker.signals.succeeded.connect(self._on_succeeded)
        worker.signals.failed.connect(self._on_failed)
        worker.signals.done.connect(self._on_done)
        self._worker = worker
        self._set_running(True)
        QThreadPool.globalInstance().start(worker)

    def _cancel(self) -> None:
        if self._worker:
            self._worker.cancel()
            self.progress_label.setText("Cancelling…")

    def _set_running(self, running: bool) -> None:
        self.run_selected_btn.setEnabled(not running)
        self.run_enabled_btn.setEnabled(not running)
        self.cancel_btn.setEnabled(running)

    def _name(self, integration_id: str) -> str:
        return self._service.registry[integration_id].display_name

    def _on_progress(self, integration_id: str, message: str) -> None:
        self.progress_label.setText(f"{self._name(integration_id)}: {message}")

    def _on_succeeded(self, integration_id: str, events: list[ScrapedEvent]) -> None:
        stats = self._service.complete(integration_id, events)
        self.status_message.emit(f"{self._name(integration_id)}: {stats}")
        self.refresh()
        self.changed.emit()

    def _on_failed(self, integration_id: str, error: str) -> None:
        self._service.fail(integration_id, error)
        self.status_message.emit(f"{self._name(integration_id)} failed: {error}")
        self.refresh()

    def _on_done(self) -> None:
        self._worker = None
        self._set_running(False)
        self.progress_label.setText("")

    def is_running(self) -> bool:
        return self._worker is not None

    def cancel_and_wait(self) -> None:
        if self._worker:
            self._worker.cancel()
            QThreadPool.globalInstance().waitForDone(10_000)
