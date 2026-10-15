"""Item models behind the review queue, plus the sort/filter proxy both layouts share.

Two layouts are built from the same pending QueueItems:

    flat (table)    one row per event
    grouped (tree)  Updated / New folders
                      -> events on a single date
                      -> a "series" row for an event listed on several dates
                           -> one child row per date

Every row carries hidden data in custom roles: what kind of node it is, a stable key (to
restore expansion and selection after a refresh), a per-column sort key, and, on event
rows, the QueueItem itself. Reading data through a proxy index is mapped to the source
automatically, so views never need source row numbers.
"""

import math
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QSortFilterProxyModel, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QStandardItem, QStandardItemModel

from fellowship_curator.models import ChangeKind, QueueItem, ScrapedEvent
from fellowship_curator.ui.format import (
    format_cost,
    format_date_span,
    format_day_short,
    format_times,
    format_when,
    start_day,
)

COLUMNS = ["Title", "When", "Cost", "Source", "Status"]
TITLE, WHEN, COST, SOURCE, STATUS = range(len(COLUMNS))

ITEM_ROLE = Qt.ItemDataRole.UserRole + 1  # QueueItem (event rows only)
KIND_ROLE = Qt.ItemDataRole.UserRole + 2  # NodeKind
KEY_ROLE = Qt.ItemDataRole.UserRole + 3  # stable identity across rebuilds
SORT_ROLE = Qt.ItemDataRole.UserRole + 4  # Python value compared by QueueProxy.lessThan
MEMBERS_ROLE = Qt.ItemDataRole.UserRole + 5  # list[QueueItem] (series and group rows)

UPDATED_TINT = QColor(255, 179, 0, 55)  # translucent amber: readable in light and dark themes
_GROUP_ORDER = {ChangeKind.UPDATED: 0, ChangeKind.NEW: 1}
_STATUS_LABEL = {ChangeKind.UPDATED: "Updated", ChangeKind.NEW: "New"}

type Index = QModelIndex | QPersistentModelIndex


class NodeKind(StrEnum):
    GROUP = "group"
    SERIES = "series"
    EVENT = "event"


# ---- sort keys -------------------------------------------------------------------------


def _title_key(title: str) -> str:
    """Case-insensitive; leading quotes/punctuation ignored, so quoted titles sort by letter."""
    return re.sub(r"^\W+", "", title).casefold()


def _when_key(event: ScrapedEvent) -> tuple[int, int, str]:
    """(day, seconds into the day, title): all-day events sort before timed ones on their
    day, and the title keeps events at the same time in a stable, predictable order."""
    start = event.start
    if isinstance(start, datetime):
        seconds = start.hour * 3600 + start.minute * 60
        return start_day(event).toordinal(), seconds, _title_key(event.title)
    return start.toordinal(), -1, _title_key(event.title)


def _cost_key(event: ScrapedEvent) -> float:
    return float(event.cost_min) if event.cost_min is not None else math.inf  # unknown last


# ---- building --------------------------------------------------------------------------


def _row(
    texts: Sequence[str],
    sort_keys: Sequence[Any],
    kind: NodeKind,
    key: str,
    *,
    item: QueueItem | None = None,
    members: list[QueueItem] | None = None,
    bold: bool = False,
    tint: QColor | None = None,
) -> list[QStandardItem]:
    cells: list[QStandardItem] = []
    for text, sort_key in zip(texts, sort_keys, strict=True):
        cell = QStandardItem(text)
        cell.setEditable(False)
        cell.setToolTip(text)
        cell.setData(sort_key, SORT_ROLE)
        cell.setData(kind, KIND_ROLE)
        cell.setData(key, KEY_ROLE)
        if bold:
            font = QFont()
            font.setBold(True)
            cell.setFont(font)
        if tint is not None:
            cell.setBackground(QBrush(tint))
        cells.append(cell)
    if item is not None:
        cells[TITLE].setData(item, ITEM_ROLE)
    if members is not None:
        cells[TITLE].setData(members, MEMBERS_ROLE)
    return cells


def _event_row(
    item: QueueItem, names: dict[str, str], *, nested: bool, tint: bool
) -> list[QStandardItem]:
    data = item.version.data
    source = names.get(item.event.source_id, item.event.source_id)
    texts = [
        format_day_short(start_day(data)) if nested else data.title,
        format_times(data) if nested else format_when(data),
        format_cost(data),
        source,
        _STATUS_LABEL[item.kind],
    ]
    sort_keys = [
        (_title_key(data.title), _when_key(data)),
        _when_key(data),
        _cost_key(data),
        source.casefold(),
        _GROUP_ORDER[item.kind],
    ]
    return _row(
        texts,
        sort_keys,
        NodeKind.EVENT,
        f"e:{item.version.id}",
        item=item,
        tint=UPDATED_TINT if tint and item.kind is ChangeKind.UPDATED else None,
    )


def _series_row(
    kind: ChangeKind, members: list[QueueItem], names: dict[str, str]
) -> list[QStandardItem]:
    first = members[0]
    data = first.version.data
    source = names.get(first.event.source_id, first.event.source_id)
    costs = {format_cost(m.version.data) for m in members}
    texts = [
        data.title,
        format_date_span([start_day(m.version.data) for m in members]),
        costs.pop() if len(costs) == 1 else "Varies",
        source,
        _STATUS_LABEL[kind],
    ]
    sort_keys = [
        (_title_key(data.title), min(_when_key(m.version.data) for m in members)),
        min(_when_key(m.version.data) for m in members),
        min(_cost_key(m.version.data) for m in members),
        source.casefold(),
        _GROUP_ORDER[kind],
    ]
    return _row(texts, sort_keys, NodeKind.SERIES, series_key(kind, first), members=members)


def series_key(kind: ChangeKind, item: QueueItem) -> str:
    return f"s:{kind}:{item.event.source_id}:{item.version.data.title.casefold()}"


def build_flat(
    model: QStandardItemModel, items: Sequence[QueueItem], names: dict[str, str]
) -> None:
    model.setRowCount(0)
    for item in items:
        model.appendRow(_event_row(item, names, nested=False, tint=True))


def build_grouped(
    model: QStandardItemModel, items: Sequence[QueueItem], names: dict[str, str]
) -> None:
    """Updated / New folders; an event listed on several dates becomes one series row."""
    model.setRowCount(0)
    for kind in (ChangeKind.UPDATED, ChangeKind.NEW):
        in_group = [i for i in items if i.kind is kind]
        if not in_group:
            continue
        series: dict[tuple[str, str], list[QueueItem]] = {}
        for item in in_group:
            series.setdefault(
                (item.event.source_id, item.version.data.title.casefold()), []
            ).append(item)

        rank = _GROUP_ORDER[kind]
        group = _row(
            [f"{_STATUS_LABEL[kind]} ({len(in_group)})", "", "", "", ""],
            [rank] * len(COLUMNS),
            NodeKind.GROUP,
            f"g:{kind}",
            members=in_group,
            bold=True,
        )
        for members in series.values():
            if len(members) == 1:
                group[TITLE].appendRow(_event_row(members[0], names, nested=False, tint=False))
                continue
            members.sort(key=lambda m: _when_key(m.version.data))
            parent = _series_row(kind, members, names)
            for member in members:
                parent[TITLE].appendRow(_event_row(member, names, nested=True, tint=False))
            group[TITLE].appendRow(parent)
        model.appendRow(group)


def new_model() -> QStandardItemModel:
    model = QStandardItemModel()
    model.setHorizontalHeaderLabels(COLUMNS)
    return model


# ---- filtering & sorting ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class QueueFilter:
    text: str = ""
    source: str | None = None  # source id
    status: ChangeKind | None = None
    free_only: bool = False
    within_days: int | None = None

    @property
    def active(self) -> bool:
        return self != QueueFilter()

    def matches(self, item: QueueItem, source_name: str, today: date) -> bool:
        data = item.version.data
        if self.source is not None and item.event.source_id != self.source:
            return False
        if self.status is not None and item.kind != self.status:
            return False
        if self.free_only and data.cost_max != 0:
            return False
        if self.within_days is not None and start_day(data) > today + timedelta(
            days=self.within_days
        ):
            return False
        if needle := self.text.strip().casefold():
            haystack = " ".join((data.title, data.location, data.cost_text, source_name)).casefold()
            return all(word in haystack for word in needle.split())
        return True


class QueueProxy(QSortFilterProxyModel):
    """Filters on event rows only; folders and series stay visible while any child matches.

    Sorting happens within each level (folders, then series/events, then dates) using the
    per-column SORT_ROLE values. The Updated/New folders keep a fixed order either way.
    """

    def __init__(self, names: dict[str, str], today: Callable[[], date] = date.today) -> None:
        super().__init__()
        self._names = names
        self._today = today
        self._filter = QueueFilter()
        self.setRecursiveFilteringEnabled(True)

    @property
    def queue_filter(self) -> QueueFilter:
        return self._filter

    def set_queue_filter(self, queue_filter: QueueFilter) -> None:
        self.beginFilterChange()
        self._filter = queue_filter
        self.endFilterChange()

    def filterAcceptsRow(self, source_row: int, source_parent: Index) -> bool:
        index = self.sourceModel().index(source_row, TITLE, source_parent)
        if index.data(KIND_ROLE) != NodeKind.EVENT:
            return False  # shown by recursive filtering when a descendant matches
        item: QueueItem = index.data(ITEM_ROLE)
        name = self._names.get(item.event.source_id, item.event.source_id)
        return self._filter.matches(item, name, self._today())

    def lessThan(self, left: Index, right: Index) -> bool:
        left_value, right_value = left.data(SORT_ROLE), right.data(SORT_ROLE)
        if left.data(KIND_ROLE) == NodeKind.GROUP and right.data(KIND_ROLE) == NodeKind.GROUP:
            # Folders: Updated first whichever direction the column is sorted.
            ascending = self.sortOrder() == Qt.SortOrder.AscendingOrder
            return bool(left_value < right_value) == ascending
        return bool(left_value < right_value)


def walk(
    model: QSortFilterProxyModel | QStandardItemModel,
    parent: Index = QModelIndex(),  # noqa: B008
    descend: Callable[[QModelIndex], bool] = lambda _i: True,
) -> Iterator[QModelIndex]:
    """Depth-first, in display order: every row's column-0 index."""
    for row in range(model.rowCount(parent)):
        index = model.index(row, TITLE, parent)
        yield index
        if model.hasChildren(index) and descend(index):
            yield from walk(model, index, descend)
