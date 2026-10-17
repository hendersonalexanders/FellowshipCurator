"""Review queue: filter, sort and group pending events, then accept or reject them.

Two layouts share one filter bar: a flat table, and a grouped tree (Updated / New folders,
events listed on several dates collapsed into one series row). Each layout has its own
source model and QueueProxy; only the visible one is rebuilt on refresh.
"""

from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from html import escape

from PySide6.QtCore import (
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    QPoint,
    QSettings,
    Qt,
    Signal,
)
from PySide6.QtGui import QKeySequence, QShortcut, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTableView,
    QTextBrowser,
    QToolButton,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from fellowship_curator import APP_NAME
from fellowship_curator.models import ChangeKind, QueueItem
from fellowship_curator.repository import Repository
from fellowship_curator.ui.format import detail_html, series_html
from fellowship_curator.ui.queue_model import (
    COLUMNS,
    COST,
    ITEM_ROLE,
    KEY_ROLE,
    KIND_ROLE,
    MEMBERS_ROLE,
    SOURCE,
    STATUS,
    TITLE,
    WHEN,
    NodeKind,
    QueueFilter,
    QueueProxy,
    build_flat,
    build_grouped,
    new_model,
    walk,
)
from fellowship_curator.ui.style import size_columns, style_table, style_tree

BULK_CONFIRM_AT = 10  # accepting/rejecting this many events at once asks first
_STATUSES = [
    ("New & updated", None),
    ("New only", ChangeKind.NEW),
    ("Updated only", ChangeKind.UPDATED),
]
_DATE_WINDOWS = [("Any date", None), ("Next 7 days", 7), ("Next 30 days", 30)]


def _tool_button(text: str, *, checkable: bool = False) -> QToolButton:
    button = QToolButton()
    button.setText(text)
    button.setCheckable(checkable)
    return button


class Layout(StrEnum):
    TABLE = "table"
    GROUPED = "grouped"


_DEFAULT_HIDDEN = {Layout.TABLE: set[int](), Layout.GROUPED: {STATUS}}  # folders show status


@dataclass(slots=True)
class _Pane:
    view: QTableView | QTreeView
    model: QStandardItemModel
    proxy: QueueProxy
    build: Callable[..., None]
    stale: bool = True

    @property
    def header(self) -> QHeaderView:
        view = self.view
        return view.horizontalHeader() if isinstance(view, QTableView) else view.header()


class QueueView(QWidget):
    changed = Signal()

    def __init__(
        self,
        repo: Repository,
        source_names: dict[str, str],
        settings: QSettings | None = None,
        today: Callable[[], date] = date.today,
    ) -> None:
        super().__init__()
        self._repo = repo
        self._names = source_names
        self._settings = settings or QSettings(APP_NAME, APP_NAME)
        self._items: list[QueueItem] = []
        # Folders start open, series start closed; these record the user's exceptions.
        self._closed_groups: set[str] = set()
        self._opened_series: set[str] = set()
        self._filtering = False
        self._restoring = False  # expansion changes made by code, not the user

        self._build_filter_bar()
        self.table = QTableView()
        self.tree = QTreeView()
        style_table(self.table)
        style_tree(self.tree)
        self._panes = {
            Layout.TABLE: self._make_pane(self.table, build_flat, today),
            Layout.GROUPED: self._make_pane(self.tree, build_grouped, today),
        }
        self.tree.expanded.connect(lambda index: self._remember_expansion(index, True))
        self.tree.collapsed.connect(lambda index: self._remember_expansion(index, False))
        self.stack = QStackedWidget()
        self.stack.addWidget(self.table)
        self.stack.addWidget(self.tree)

        self._build_detail()
        self._splitter = splitter = QSplitter()
        splitter.addWidget(self.stack)
        splitter.addWidget(self._detail_panel)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([2000, 1000])  # proportions; Qt scales them to the real width

        self.empty_label = QLabel("Nothing to review. Run integrations from the Integrations tab.")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout = QVBoxLayout(self)
        layout.addLayout(self._filter_bar)
        layout.addWidget(splitter, 1)
        layout.addWidget(self.empty_label, 1)

        shortcuts: list[tuple[str, Callable[[], None]]] = [
            ("A", self.accept_selected),
            ("R", self.reject_selected),
            ("Ctrl+F", self.search.setFocus),
        ]
        for key, slot in shortcuts:
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)

        saved = str(self._settings.value("queue/layout", Layout.GROUPED))
        self.set_layout(Layout(saved) if saved in set(Layout) else Layout.GROUPED)

    # ---- construction -------------------------------------------------------------------

    def _build_filter_bar(self) -> None:
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search title, location, cost, source…  (Ctrl+F)")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._apply_filter)

        self.source_filter = QComboBox()
        self.source_filter.addItem("All sources", None)
        self.status_filter = QComboBox()
        for label, status in _STATUSES:
            self.status_filter.addItem(label, status)
        self.date_filter = QComboBox()
        for label, days in _DATE_WINDOWS:
            self.date_filter.addItem(label, days)
        self.free_only = QCheckBox("Free only")
        self.clear_filters_btn = QPushButton("Clear filters")
        self.clear_filters_btn.setEnabled(False)
        self.clear_filters_btn.clicked.connect(self.clear_filters)
        for combo in (self.source_filter, self.status_filter, self.date_filter):
            combo.currentIndexChanged.connect(self._apply_filter)
        self.free_only.toggled.connect(self._apply_filter)

        self.table_btn = _tool_button("Table", checkable=True)
        self.grouped_btn = _tool_button("Grouped", checkable=True)
        toggle = QButtonGroup(self)
        toggle.setExclusive(True)
        toggle.addButton(self.table_btn)
        toggle.addButton(self.grouped_btn)
        self.table_btn.clicked.connect(lambda: self.set_layout(Layout.TABLE))
        self.grouped_btn.clicked.connect(lambda: self.set_layout(Layout.GROUPED))
        self.expand_btn = _tool_button("Expand all")
        self.collapse_btn = _tool_button("Collapse all")
        self.expand_btn.clicked.connect(self.expand_all)
        self.collapse_btn.clicked.connect(self.collapse_all)
        self.count_label = QLabel()

        bar = QHBoxLayout()
        bar.addWidget(self.search, 2)
        left: list[QWidget] = [self.source_filter, self.status_filter, self.date_filter,
                               self.free_only, self.clear_filters_btn]
        right: list[QWidget] = [self.count_label, self.expand_btn, self.collapse_btn,
                                self.table_btn, self.grouped_btn]
        for widget in left:
            bar.addWidget(widget)
        bar.addStretch(1)
        for widget in right:
            bar.addWidget(widget)
        self._filter_bar = bar

    def _make_pane(
        self,
        view: QTableView | QTreeView,
        build: Callable[..., None],
        today: Callable[[], date],
    ) -> _Pane:
        model = new_model()
        proxy = QueueProxy(self._names, today)
        proxy.setSourceModel(model)
        view.setModel(proxy)
        view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        view.setSortingEnabled(True)
        view.sortByColumn(WHEN, Qt.SortOrder.AscendingOrder)
        size_columns(view, stretch=TITLE, widths={COST: 190, SOURCE: 210})
        view.selectionModel().selectionChanged.connect(self._show_detail)
        pane = _Pane(view, model, proxy, build)
        pane.header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        pane.header.customContextMenuRequested.connect(lambda pos: self._column_menu(pane, pos))
        return pane

    def _build_detail(self) -> None:
        self.detail = QTextBrowser()
        self.detail.setOpenExternalLinks(True)
        self.detail_title = QLabel()
        self.detail_title.setWordWrap(True)
        self.detail_title.setStyleSheet("font-size: 15px; font-weight: 600;")
        self.accept_btn = QPushButton("Accept (A)")
        self.reject_btn = QPushButton("Reject (R)")
        self.accept_btn.clicked.connect(self.accept_selected)
        self.reject_btn.clicked.connect(self.reject_selected)
        buttons = QHBoxLayout()
        buttons.addWidget(self.accept_btn)
        buttons.addWidget(self.reject_btn)
        buttons.addStretch()
        panel = QWidget()
        panel_layout = QVBoxLayout(panel)
        panel_layout.setContentsMargins(8, 0, 0, 0)
        panel_layout.addWidget(self.detail_title)
        panel_layout.addWidget(self.detail, 1)
        panel_layout.addLayout(buttons)
        self._detail_panel = panel

    # ---- public API ---------------------------------------------------------------------

    @property
    def layout_mode(self) -> Layout:
        return Layout.GROUPED if self.stack.currentWidget() is self.tree else Layout.TABLE

    def set_layout(self, mode: Layout) -> None:
        pane = self._panes[mode]
        self.stack.setCurrentWidget(pane.view)
        (self.grouped_btn if mode is Layout.GROUPED else self.table_btn).setChecked(True)
        self.expand_btn.setVisible(mode is Layout.GROUPED)
        self.collapse_btn.setVisible(mode is Layout.GROUPED)
        self._load_hidden_columns(mode)
        self._settings.setValue("queue/layout", str(mode))
        if pane.stale:
            self._rebuild(pane)
        self._update_counts()
        self._show_detail()

    def refresh(self) -> None:
        self._items = self._repo.pending_queue()
        self._update_source_filter()
        for pane in self._panes.values():
            pane.stale = True
        self._rebuild(self._active)
        has_rows = bool(self._items)
        self._splitter.setVisible(has_rows)
        self.empty_label.setVisible(not has_rows)
        self._update_counts()
        self._show_detail()

    def items(self) -> list[QueueItem]:
        """Every pending item, regardless of filters."""
        return list(self._items)

    def count(self) -> int:
        return len(self._items)

    def visible_count(self) -> int:
        return sum(1 for i in walk(self._active.proxy) if i.data(KIND_ROLE) == NodeKind.EVENT)

    def queue_filter(self) -> QueueFilter:
        return QueueFilter(
            text=self.search.text(),
            source=self.source_filter.currentData(),
            status=ChangeKind(status) if (status := self.status_filter.currentData()) else None,
            free_only=self.free_only.isChecked(),
            within_days=self.date_filter.currentData(),
        )

    def clear_filters(self) -> None:
        widgets = (self.search, self.source_filter, self.status_filter, self.date_filter,
                   self.free_only)
        for widget in widgets:
            widget.blockSignals(True)
        self.search.clear()
        for combo in (self.source_filter, self.status_filter, self.date_filter):
            combo.setCurrentIndex(0)
        self.free_only.setChecked(False)
        for widget in widgets:
            widget.blockSignals(False)
        self._apply_filter()

    def expand_all(self) -> None:
        proxy = self._panes[Layout.GROUPED].proxy
        self._closed_groups.clear()
        self._opened_series = {
            i.data(KEY_ROLE) for i in walk(proxy) if i.data(KIND_ROLE) == NodeKind.SERIES
        }
        self._apply_expansion()

    def collapse_all(self) -> None:
        """Close every series but keep the Updated/New folders open."""
        self._closed_groups.clear()
        self._opened_series.clear()
        self._apply_expansion()

    def accept_selected(self) -> None:
        self._decide(accept=True)

    def reject_selected(self) -> None:
        self._decide(accept=False)

    # ---- rebuilding without losing your place ------------------------------------------

    def _name(self, source_id: str) -> str:
        return self._names.get(source_id, source_id)

    @property
    def _active(self) -> _Pane:
        return self._panes[self.layout_mode]

    def _visible(self, pane: _Pane) -> Iterator[QModelIndex]:
        """Rows currently on screen, top to bottom."""
        if isinstance(pane.view, QTreeView):
            return walk(pane.proxy, descend=pane.view.isExpanded)
        return walk(pane.proxy)

    def _rebuild(self, pane: _Pane) -> None:
        order = [i.data(KEY_ROLE) for i in self._visible(pane)]
        selected = [i.data(KEY_ROLE) for i in pane.view.selectionModel().selectedRows()]
        positions = [order.index(k) for k in selected if k in order]

        self._restoring = True
        try:
            pane.build(pane.model, self._items, self._names)
            pane.stale = False
            if pane.view is self.tree:
                self._apply_expansion()
        finally:
            self._restoring = False
        self._restore_selection(pane, selected, order, min(positions, default=0))

    def _apply_expansion(self) -> None:
        """Folders open unless the user closed them; series closed unless the user opened
        them. While filtering, folders are forced open, and so is any series where only
        some dates match (opening it shows which ones; a full match stays tidy)."""
        proxy = self._panes[Layout.GROUPED].proxy
        self._restoring = True
        try:
            for index in walk(proxy):
                key, kind = index.data(KEY_ROLE), index.data(KIND_ROLE)
                if kind == NodeKind.GROUP:
                    expand = self._filtering or key not in self._closed_groups
                elif kind == NodeKind.SERIES:
                    partial = proxy.rowCount(index) < len(index.data(MEMBERS_ROLE))
                    expand = key in self._opened_series or (self._filtering and partial)
                else:
                    continue
                self.tree.setExpanded(index, expand)
        finally:
            self._restoring = False

    def _remember_expansion(self, index: QModelIndex, expanded: bool) -> None:
        if self._restoring:
            return
        key, kind = index.data(KEY_ROLE), index.data(KIND_ROLE)
        if kind == NodeKind.GROUP:
            if expanded:
                self._closed_groups.discard(key)
            else:
                self._closed_groups.add(key)
        elif kind == NodeKind.SERIES:
            if expanded:
                self._opened_series.add(key)
            else:
                self._opened_series.discard(key)

    def _restore_selection(
        self, pane: _Pane, keys: list[str], old_order: list[str], old_position: int
    ) -> None:
        by_key = {i.data(KEY_ROLE): i for i in walk(pane.proxy)}
        targets = [by_key[k] for k in keys if k in by_key]
        if not targets:
            # The selection was accepted/rejected: land on whatever came next on screen.
            visible = {i.data(KEY_ROLE) for i in self._visible(pane)}
            candidates = old_order[old_position:] + old_order[:old_position][::-1]
            targets = [by_key[k] for k in candidates if k in visible][:1]
        if not targets:
            targets = list(self._visible(pane))[:1]
        selection = QItemSelection()
        for index in targets:
            selection.select(index, index)
        flags = (QItemSelectionModel.SelectionFlag.ClearAndSelect
                 | QItemSelectionModel.SelectionFlag.Rows)
        pane.view.selectionModel().select(selection, flags)
        if targets:
            pane.view.selectionModel().setCurrentIndex(
                targets[0], QItemSelectionModel.SelectionFlag.NoUpdate
            )
            pane.view.scrollTo(targets[0])

    # ---- filtering ----------------------------------------------------------------------

    def _update_source_filter(self) -> None:
        current = self.source_filter.currentData()
        counts = Counter(i.event.source_id for i in self._items)
        self.source_filter.blockSignals(True)
        self.source_filter.clear()
        self.source_filter.addItem("All sources", None)
        for source_id in sorted(counts, key=lambda s: self._name(s).casefold()):
            name = self._name(source_id)
            self.source_filter.addItem(f"{name} ({counts[source_id]})", source_id)
        index = self.source_filter.findData(current)
        self.source_filter.setCurrentIndex(max(index, 0))
        self.source_filter.blockSignals(False)
        if index < 0 and current is not None:  # the chosen source ran out of events
            self._apply_filter()

    def _apply_filter(self) -> None:
        queue_filter = self.queue_filter()
        for pane in self._panes.values():
            pane.proxy.set_queue_filter(queue_filter)
        self._filtering = queue_filter.active
        self._apply_expansion()
        self.clear_filters_btn.setEnabled(queue_filter.active)
        self._update_counts()
        self._show_detail()

    def _update_counts(self) -> None:
        total = len(self._items)
        if self._active.proxy.queue_filter.active:
            self.count_label.setText(f"Showing {self.visible_count()} of {total}")
        else:
            self.count_label.setText(f"{total} event{'s' if total != 1 else ''}")

    # ---- columns ------------------------------------------------------------------------

    def _column_menu(self, pane: _Pane, pos: QPoint) -> None:
        menu = QMenu(self)
        for column in range(1, len(COLUMNS)):  # Title always stays
            action = menu.addAction(COLUMNS[column])
            action.setCheckable(True)
            action.setChecked(not pane.view.isColumnHidden(column))
            action.toggled.connect(
                lambda shown, c=column: self.set_column_hidden(pane.view, c, not shown)
            )
        menu.exec(pane.header.mapToGlobal(pos))

    def set_column_hidden(self, view: QTableView | QTreeView, column: int, hidden: bool) -> None:
        view.setColumnHidden(column, hidden)
        mode = Layout.GROUPED if view is self.tree else Layout.TABLE
        hidden_columns = [c for c in range(len(COLUMNS)) if view.isColumnHidden(c)]
        self._settings.setValue(f"queue/{mode}/hidden", ",".join(map(str, hidden_columns)))

    def _load_hidden_columns(self, mode: Layout) -> None:
        saved = self._settings.value(f"queue/{mode}/hidden")
        if saved is None:
            hidden = _DEFAULT_HIDDEN[mode]
        else:
            hidden = {int(c) for c in str(saved).split(",") if c.strip().isdigit()}
        view = self._panes[mode].view
        for column in range(1, len(COLUMNS)):
            view.setColumnHidden(column, column in hidden)

    # ---- selection, details and decisions -----------------------------------------------

    def _selected_items(self) -> list[QueueItem]:
        """Events behind the selection, in display order. A selected folder or series
        stands for every event inside it that the current filters show."""
        pane = self._active
        selected = {i.data(KEY_ROLE) for i in pane.view.selectionModel().selectedRows()}
        items: list[QueueItem] = []
        seen: set[str] = set()

        def visit(parent: QModelIndex, inside_selection: bool) -> None:
            for row in range(pane.proxy.rowCount(parent)):
                index = pane.proxy.index(row, TITLE, parent)
                key = index.data(KEY_ROLE)
                chosen = inside_selection or key in selected
                if chosen and index.data(KIND_ROLE) == NodeKind.EVENT and key not in seen:
                    seen.add(key)
                    items.append(index.data(ITEM_ROLE))
                visit(index, chosen)

        visit(QModelIndex(), False)
        return items

    def _show_detail(self) -> None:
        items = self._selected_items()
        count = len(items)
        self.accept_btn.setEnabled(bool(items))
        self.reject_btn.setEnabled(bool(items))
        self.accept_btn.setText(f"Accept {count} (A)" if count > 1 else "Accept (A)")
        self.reject_btn.setText(f"Reject {count} (R)" if count > 1 else "Reject (R)")

        rows = self._active.view.selectionModel().selectedRows()
        if len(rows) != 1:
            self.detail_title.setText(f"{count} events selected" if count else "")
            self.detail.clear()
            return
        index = rows[0]
        kind = index.data(KIND_ROLE)
        if kind == NodeKind.EVENT:
            item: QueueItem = index.data(ITEM_ROLE)
            updated = item.kind is ChangeKind.UPDATED
            label = "Updated" if updated else "New"
            self.detail_title.setText(f"{label} event: {item.version.data.title}")
            self.detail.setHtml(detail_html(item.version.data, item.baseline if updated else None))
        elif kind == NodeKind.SERIES:
            members: list[QueueItem] = index.data(MEMBERS_ROLE)
            self.detail_title.setText(f"{members[0].version.data.title} ({len(members)} dates)")
            self.detail.setHtml(series_html([m.version.data for m in members]))
        else:
            members = index.data(MEMBERS_ROLE)
            by_source = Counter(self._name(m.event.source_id) for m in members)
            self.detail_title.setText(index.data(Qt.ItemDataRole.DisplayRole))
            self.detail.setHtml(
                "<ul>"
                + "".join(f"<li>{escape(n)}: {c}</li>" for n, c in by_source.most_common())
                + "</ul><p>Select this folder and press Accept or Reject to act on every "
                "event in it that the filters show.</p>"
            )

    def _decide(self, *, accept: bool) -> None:
        items = self._selected_items()
        if not items:
            return
        verb = "Accept" if accept else "Reject"
        if len(items) >= BULK_CONFIRM_AT:
            answer = QMessageBox.question(self, f"{verb} events", f"{verb} {len(items)} events?")
            if answer != QMessageBox.StandardButton.Yes:
                return
        version_ids = [i.version.id for i in items]
        (self._repo.accept if accept else self._repo.reject)(version_ids)
        self.changed.emit()
