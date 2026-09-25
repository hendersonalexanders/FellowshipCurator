"""Shared widget styling."""

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, Qt
from PySide6.QtGui import QBrush, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
)

# Flat, full-row selection. Without this, the Windows 11 style draws each selected cell as
# its own rounded box with an accent bar, which reads as a column of fragments, not a row.
# Unselected items keep the model's BackgroundRole (e.g. the "Updated" tint).
_TABLE_QSS = """
QTableView { outline: 0; }
QTableView::item { border: none; padding: 0 6px; }
QTableView::item:selected {
    background: palette(highlight);
    color: palette(highlighted-text);
}
"""


class _RowTintDelegate(QStyledItemDelegate):
    """Paints the model's BackgroundRole, which the stylesheet would otherwise ignore."""

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        brush = index.data(Qt.ItemDataRole.BackgroundRole)
        selected = option.state & QStyle.StateFlag.State_Selected
        if isinstance(brush, QBrush) and not selected:
            painter.fillRect(option.rect, brush)
        super().paint(painter, option, index)


def style_table(table: QTableView) -> None:
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setShowGrid(False)
    table.setWordWrap(False)
    table.verticalHeader().hide()
    table.setStyleSheet(_TABLE_QSS)
    table.setItemDelegate(_RowTintDelegate(table))
