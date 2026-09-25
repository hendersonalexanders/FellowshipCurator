"""Accepted events and .ics export."""

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from fellowship_curator import APP_SLUG
from fellowship_curator.export.ics import write_ics
from fellowship_curator.models import AcceptedEvent
from fellowship_curator.paths import default_export_dir
from fellowship_curator.repository import Repository
from fellowship_curator.ui.format import format_cost, format_when
from fellowship_curator.ui.style import style_table
from fellowship_curator.ui.table_model import RecordTableModel


def _status(a: AcceptedEvent) -> str:
    if a.event.exported_version_id is None:
        return "Not exported"
    return "Changed since export" if a.needs_export else "Exported"


class AcceptedView(QWidget):
    changed = Signal()
    status_message = Signal(str)

    def __init__(self, repo: Repository) -> None:
        super().__init__()
        self._repo = repo
        self._last_dir = default_export_dir()

        self.model: RecordTableModel[AcceptedEvent] = RecordTableModel(
            [
                ("When", lambda a: format_when(a.data)),
                ("Title", lambda a: a.data.title),
                ("Cost", lambda a: format_cost(a.data)),
                ("Location", lambda a: a.data.location),
                ("Export status", _status),
            ],
            bold=lambda a: a.needs_export,
        )
        self.table = QTableView()
        self.table.setModel(self.model)
        style_table(self.table)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)

        self.remove_btn = QPushButton("Remove selected")
        self.remove_btn.clicked.connect(self._remove_selected)
        self.mode = QComboBox()
        self.mode.addItem("Pending changes only", True)
        self.mode.addItem("All accepted", False)
        self.export_btn = QPushButton("Export .ics…")
        self.export_btn.setDefault(True)
        self.export_btn.clicked.connect(self.export)
        self.pending_label = QLabel()

        bar = QHBoxLayout()
        bar.addWidget(self.remove_btn)
        bar.addStretch()
        bar.addWidget(self.pending_label)
        bar.addWidget(self.mode)
        bar.addWidget(self.export_btn)

        layout = QVBoxLayout(self)
        layout.addWidget(self.table)
        layout.addLayout(bar)

    def refresh(self) -> None:
        rows = self._repo.accepted()
        self.model.set_rows(rows)
        pending = sum(a.needs_export for a in rows)
        self.pending_label.setText(f"{pending} to export")

    def count(self) -> int:
        return self.model.rowCount()

    def _remove_selected(self) -> None:
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        if not rows:
            return
        answer = QMessageBox.question(
            self, "Remove events", f"Remove {len(rows)} event(s) from the accepted list?"
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        exported = [
            a.data.title for a in (self.model.row(r) for r in rows)
            if self._repo.remove_accepted(a.event.id)
        ]
        if exported:
            QMessageBox.information(
                self,
                "Already in your calendar",
                "These were already exported and stay in Google Calendar until you delete "
                "them there:\n\n• " + "\n• ".join(exported),
            )
        self.changed.emit()

    def export(self) -> None:
        pending_only: bool = self.mode.currentData(Qt.ItemDataRole.UserRole)
        events = self._repo.accepted(needs_export_only=pending_only)
        if not events:
            QMessageBox.information(self, "Nothing to export", "No events match this export mode.")
            return
        suggested = self._last_dir / f"{APP_SLUG}-{datetime.now():%Y%m%d-%H%M}.ics"
        filename, _ = QFileDialog.getSaveFileName(
            self, "Export calendar", str(suggested), "iCalendar (*.ics)"
        )
        if not filename:
            return
        path = Path(filename)
        write_ics(path, events)
        self._repo.mark_exported(a.event.id for a in events)
        self._last_dir = path.parent
        self.status_message.emit(f"Exported {len(events)} event(s) to {path}")
        self.changed.emit()
