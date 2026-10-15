"""Shared widget styling."""

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, Qt
from PySide6.QtGui import QBrush, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QTreeView,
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


_TREE_QSS = _TABLE_QSS.replace("QTableView", "QTreeView") + """
QTreeView::branch:selected { background: palette(highlight); }
"""


def size_columns(view: QTableView | QTreeView, stretch: int, widths: dict[int, int]) -> None:
    """Fit most columns to content; `stretch` takes the leftover space; `widths` columns
    start at a fixed width (user-resizable), eliding long text instead of widening the view."""
    header = view.horizontalHeader() if isinstance(view, QTableView) else view.header()
    header.setStretchLastSection(False)
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    header.setSectionResizeMode(stretch, QHeaderView.ResizeMode.Stretch)
    for column, width in widths.items():
        header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
        view.setColumnWidth(column, width)


def style_table(table: QTableView) -> None:
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setShowGrid(False)
    table.setWordWrap(False)
    table.verticalHeader().hide()
    table.setStyleSheet(_TABLE_QSS)
    table.setItemDelegate(_RowTintDelegate(table))


def style_tree(tree: QTreeView) -> None:
    tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    tree.setUniformRowHeights(True)
    tree.setAllColumnsShowFocus(True)
    tree.setWordWrap(False)
    tree.setStyleSheet(_TREE_QSS)
    tree.setItemDelegate(_RowTintDelegate(tree))
