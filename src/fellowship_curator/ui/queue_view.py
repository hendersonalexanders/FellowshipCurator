"""Review queue: accept or reject new and updated events."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSplitter,
    QTableView,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from fellowship_curator.models import ChangeKind, QueueItem
from fellowship_curator.repository import Repository
from fellowship_curator.ui.format import detail_html, format_cost, format_when
from fellowship_curator.ui.style import style_table
from fellowship_curator.ui.table_model import RecordTableModel

_UPDATED_BG = QColor(255, 179, 0, 55)  # translucent amber: readable in light and dark themes


class QueueView(QWidget):
    changed = Signal()

    def __init__(self, repo: Repository, source_names: dict[str, str]) -> None:
        super().__init__()
        self._repo = repo
        self._source_names = source_names

        self.model: RecordTableModel[QueueItem] = RecordTableModel(
            [
                ("", lambda i: "Updated" if i.kind is ChangeKind.UPDATED else "New"),
                ("When", lambda i: format_when(i.version.data)),
                ("Title", lambda i: i.version.data.title),
                ("Cost", lambda i: format_cost(i.version.data)),
                ("Source", lambda i: self._source_names.get(i.event.source_id, i.event.source_id)),
            ],
            highlight=lambda i: _UPDATED_BG if i.kind is ChangeKind.UPDATED else None,
        )
        self.table = QTableView()
        self.table.setModel(self.model)
        style_table(self.table)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.selectionModel().selectionChanged.connect(self._show_detail)

        self.detail = QTextBrowser()
        self.detail.setOpenExternalLinks(True)
        self.detail_title = QLabel()
        self.detail_title.setWordWrap(True)
        self.detail_title.setStyleSheet("font-size: 15px; font-weight: 600;")

        self.accept_btn = QPushButton("Accept (A)")
        self.reject_btn = QPushButton("Reject (R)")
        self.accept_btn.clicked.connect(self.accept_selected)
        self.reject_btn.clicked.connect(self.reject_selected)
        for key, slot in (("A", self.accept_selected), ("R", self.reject_selected)):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)

        buttons = QHBoxLayout()
        buttons.addWidget(self.accept_btn)
        buttons.addWidget(self.reject_btn)
        buttons.addStretch()

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(8, 0, 0, 0)
        right_layout.addWidget(self.detail_title)
        right_layout.addWidget(self.detail, 1)
        right_layout.addLayout(buttons)

        self._splitter = splitter = QSplitter()
        splitter.addWidget(self.table)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)

        self.empty_label = QLabel(
            "Nothing to review. Run integrations from the Integrations tab."
        )
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout = QVBoxLayout(self)
        layout.addWidget(splitter)
        layout.addWidget(self.empty_label)

    def refresh(self) -> None:
        current = self.table.currentIndex().row()
        self.model.set_rows(self._repo.pending_queue())
        has_rows = self.model.rowCount() > 0
        self._splitter.setVisible(has_rows)
        self.empty_label.setVisible(not has_rows)
        if has_rows:
            self.table.selectRow(min(max(current, 0), self.model.rowCount() - 1))
        self._show_detail()

    def count(self) -> int:
        return self.model.rowCount()

    def _selected(self) -> list[QueueItem]:
        rows = sorted({i.row() for i in self.table.selectionModel().selectedRows()})
        return [self.model.row(r) for r in rows]

    def _show_detail(self) -> None:
        selected = self._selected()
        enabled = bool(selected)
        self.accept_btn.setEnabled(enabled)
        self.reject_btn.setEnabled(enabled)
        if len(selected) != 1:
            self.detail_title.setText(f"{len(selected)} selected" if selected else "")
            self.detail.clear()
            return
        item = selected[0]
        label = "Updated event" if item.kind is ChangeKind.UPDATED else "New event"
        self.detail_title.setText(f"{label}: {item.version.data.title}")
        baseline = item.baseline if item.kind is ChangeKind.UPDATED else None
        self.detail.setHtml(detail_html(item.version.data, baseline))

    def accept_selected(self) -> None:
        if selected := self._selected():
            self._repo.accept([i.version.id for i in selected])
            self.changed.emit()

    def reject_selected(self) -> None:
        if selected := self._selected():
            self._repo.reject([i.version.id for i in selected])
            self.changed.emit()
