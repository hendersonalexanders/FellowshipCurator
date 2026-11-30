"""The editable preview of what the model read, shown before anything reaches the queue.

Every cell can be fixed in place: dates have a calendar, times accept "7pm" or "19:00".
Rows with blocking problems (no title, no date...) are tinted and flagged; they must be
fixed or unticked before sending. Warnings (likely duplicate, odd year) only flag.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, time
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QDate,
    QModelIndex,
    QPersistentModelIndex,
    Qt,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QPalette
from PySide6.QtWidgets import (
    QDateEdit,
    QLineEdit,
    QStyleOptionViewItem,
    QWidget,
)

from fellowship_curator.llm.drafts import DraftEvent, parse_time
from fellowship_curator.ui.style import RowTintDelegate

type Index = QModelIndex | QPersistentModelIndex

INCLUDE, FLAG, TITLE, START, END, START_TIME, END_TIME, LOCATION, COST = range(9)
HEADERS = ["Send", "", "Title", "Date", "Until", "Starts", "Ends", "Location", "Cost"]
_NO_DATE = QDate(2000, 1, 1)  # the "none" value in the end-date editor
_PROBLEM_TINT = QColor(255, 80, 80, 45)
_WARNING_TINT = QColor(255, 190, 0, 40)


def format_date(value: date | None, reference: date) -> str:
    if value is None:
        return ""
    text = f"{value:%a} {value:%b} {value.day}"
    return text if value.year == reference.year else f"{text}, {value.year}"


def format_time(value: time | None) -> str:
    if value is None:
        return ""
    hour = value.hour % 12 or 12
    minutes = f":{value.minute:02d}" if value.minute else ""
    return f"{hour}{minutes} {'am' if value.hour < 12 else 'pm'}"


class DraftTableModel(QAbstractTableModel):
    identity_edited = Signal(int)  # a row's title or date was changed by hand

    def __init__(self, reference: Callable[[], date] = date.today) -> None:
        super().__init__()
        self._rows: list[DraftEvent] = []
        self._reference = reference

    # ---- rows ---------------------------------------------------------------------------

    @property
    def drafts(self) -> list[DraftEvent]:
        return list(self._rows)

    def draft(self, row: int) -> DraftEvent:
        return self._rows[row]

    def set_drafts(self, drafts: list[DraftEvent]) -> None:
        self.beginResetModel()
        self._rows = list(drafts)
        self.endResetModel()

    def append(self, drafts: list[DraftEvent]) -> None:
        if not drafts:
            return
        start = len(self._rows)
        self.beginInsertRows(QModelIndex(), start, start + len(drafts) - 1)
        self._rows.extend(drafts)
        self.endInsertRows()

    def insert(self, row: int, draft: DraftEvent) -> None:
        self.beginInsertRows(QModelIndex(), row, row)
        self._rows.insert(row, draft)
        self.endInsertRows()

    def remove_rows(self, rows: list[int]) -> None:
        for row in sorted(set(rows), reverse=True):
            self.beginRemoveRows(QModelIndex(), row, row)
            del self._rows[row]
            self.endRemoveRows()

    def row_changed(self, row: int) -> None:
        self.dataChanged.emit(self.index(row, 0), self.index(row, len(HEADERS) - 1))

    def included(self) -> list[DraftEvent]:
        return [d for d in self._rows if d.include]

    def blocked(self) -> list[DraftEvent]:
        return [d for d in self._rows if d.include and d.problems()]

    # ---- Qt model -----------------------------------------------------------------------

    def rowCount(self, parent: Index = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: Index = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(HEADERS)

    def headerData(
        self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole
    ) -> Any:
        if orientation != Qt.Orientation.Horizontal:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            return HEADERS[section]
        if role == Qt.ItemDataRole.ToolTipRole and section == INCLUDE:
            return "Untick to leave an event out"
        return None

    def flags(self, index: Index) -> Qt.ItemFlag:
        base = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == INCLUDE:
            return base | Qt.ItemFlag.ItemIsUserCheckable
        if index.column() == FLAG:
            return base
        return base | Qt.ItemFlag.ItemIsEditable

    def data(self, index: Index, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        draft = self._rows[index.row()]
        col = index.column()
        problems = draft.problems()
        warnings = draft.warnings(self._reference())
        if role == Qt.ItemDataRole.CheckStateRole and col == INCLUDE:
            return Qt.CheckState.Checked if draft.include else Qt.CheckState.Unchecked
        if role == Qt.ItemDataRole.DisplayRole:
            return self._display(draft, col, problems, warnings)
        if role == Qt.ItemDataRole.EditRole:
            return self._edit_value(draft, col)
        if role == Qt.ItemDataRole.ToolTipRole:
            if col == FLAG:
                return "\n".join(problems + warnings) or None
            text = self._display(draft, col, problems, warnings)
            return text or None
        if role == Qt.ItemDataRole.BackgroundRole and draft.include:
            if problems:
                return QBrush(_PROBLEM_TINT)
            if warnings:
                return QBrush(_WARNING_TINT)
        if role == Qt.ItemDataRole.ForegroundRole and not draft.include:
            return QBrush(QPalette().color(QPalette.ColorRole.PlaceholderText))
        if role == Qt.ItemDataRole.TextAlignmentRole and col == FLAG:
            return Qt.AlignmentFlag.AlignCenter
        return None

    def _display(self, d: DraftEvent, col: int, problems: list[str], warnings: list[str]) -> str:
        if col == FLAG:
            return "⚠" if problems or warnings else ""
        reference = self._reference()
        texts = {
            TITLE: lambda: d.title,
            START: lambda: format_date(d.start_date, reference),
            END: lambda: format_date(d.end_date, reference),
            START_TIME: lambda: format_time(d.start_time),
            END_TIME: lambda: format_time(d.end_time),
            LOCATION: lambda: d.location,
            COST: lambda: d.cost,
        }
        return texts[col]() if col in texts else ""

    def _edit_value(self, d: DraftEvent, col: int) -> Any:
        if col == START:
            return _qdate(d.start_date or self._reference())
        if col == END:
            return _qdate(d.end_date) if d.end_date else _NO_DATE
        if col in (TITLE, START_TIME, END_TIME, LOCATION, COST):
            return self._display(d, col, [], [])
        return None

    def setData(self, index: Index, value: Any, role: int = Qt.ItemDataRole.EditRole) -> bool:
        if not index.isValid():
            return False
        draft = self._rows[index.row()]
        col = index.column()
        if role == Qt.ItemDataRole.CheckStateRole and col == INCLUDE:
            draft.include = Qt.CheckState(value) == Qt.CheckState.Checked
        elif role != Qt.ItemDataRole.EditRole:
            return False
        elif col == TITLE:
            draft.title = str(value).strip()
        elif col == START:
            draft.start_date = _to_date(value)
        elif col == END:
            end = _to_date(value)
            draft.end_date = end if end != draft.start_date else None
        elif col in (START_TIME, END_TIME):
            text = str(value or "").strip()
            parsed = parse_time(text) if text else None
            if text and parsed is None:
                return False  # not a time; keep what was there
            if col == START_TIME:
                draft.start_time = parsed
            else:
                draft.end_time = parsed
        elif col == LOCATION:
            draft.location = str(value).strip()
        elif col == COST:
            draft.cost = str(value).strip()
        else:
            return False
        self.row_changed(index.row())
        if col in (TITLE, START):
            self.identity_edited.emit(index.row())
        return True


def _qdate(d: date) -> QDate:
    return QDate(d.year, d.month, d.day)


def _to_date(value: Any) -> date | None:
    if isinstance(value, QDate):
        if not value.isValid() or value == _NO_DATE:
            return None
        return date(value.year(), value.month(), value.day())
    if isinstance(value, date):
        return value
    return None


class DraftDelegate(RowTintDelegate):
    """Calendar pickers for dates; forgiving text boxes for times."""

    def createEditor(
        self, parent: QWidget, option: QStyleOptionViewItem, index: Index
    ) -> QWidget:
        col = index.column()
        if col in (START, END):
            editor = QDateEdit(parent)
            editor.setCalendarPopup(True)
            editor.setDisplayFormat("ddd MMM d, yyyy")
            if col == END:
                editor.setMinimumDate(_NO_DATE)
                editor.setSpecialValueText("None (one day)")
            return editor
        if col in (START_TIME, END_TIME):
            line = QLineEdit(parent)
            line.setPlaceholderText("e.g. 7pm or 19:30; empty for none")
            return line
        return super().createEditor(parent, option, index)

    def setEditorData(self, editor: QWidget, index: Index) -> None:
        if isinstance(editor, QDateEdit):
            editor.setDate(index.data(Qt.ItemDataRole.EditRole))
        else:
            super().setEditorData(editor, index)

    def setModelData(self, editor: QWidget, model: Any, index: Index) -> None:
        if isinstance(editor, QDateEdit):
            model.setData(index, editor.date(), Qt.ItemDataRole.EditRole)
        else:
            super().setModelData(editor, model, index)
