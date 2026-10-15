"""The review queue's grouped layout, filters, sorting and selection mapping."""

import dataclasses
from datetime import date
from pathlib import Path

import pytest
from PySide6.QtCore import QItemSelectionModel, QModelIndex, QSettings, Qt
from PySide6.QtWidgets import QMessageBox, QTableView, QTreeView
from pytestqt.qtbot import QtBot

from fellowship_curator.integrations.blockclub.article import parse_article
from fellowship_curator.models import ChangeKind, Decision
from fellowship_curator.repository import Repository
from fellowship_curator.ui.queue_model import COST, KEY_ROLE, KIND_ROLE, WHEN, NodeKind, walk
from fellowship_curator.ui.queue_view import BULK_CONFIRM_AT, Layout, QueueView

FIXTURE = Path(__file__).parent / "fixtures" / "blockclub" / "weekend-2026-09-24.html"
NAMES = {"blockclub_chicago": "Block Club Chicago"}
TODAY = date(2026, 9, 24)


@pytest.fixture
def settings(tmp_path: Path) -> QSettings:
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


@pytest.fixture
def seeded(repo: Repository) -> Repository:
    """33 Block Club events, one of which has an accepted version and a pending update."""
    events = parse_article(FIXTURE.read_text("utf-8"))
    repo.ingest("blockclub_chicago", events)
    interview = next(e for e in events if e.title.startswith("The Interview Show"))
    [item] = [i for i in repo.pending_queue() if i.version.data == interview]
    repo.accept([item.version.id])
    repo.ingest("blockclub_chicago", [dataclasses.replace(interview, cost_text="Tickets are $25.")])
    return repo


@pytest.fixture
def view(qtbot: QtBot, seeded: Repository, settings: QSettings) -> QueueView:
    queue = QueueView(seeded, NAMES, settings, today=lambda: TODAY)
    qtbot.addWidget(queue)
    queue.refresh()
    return queue


def _rows(view: QTreeView | QTableView, parent: QModelIndex = QModelIndex()) -> list[str]:  # noqa: B008
    model = view.model()
    return [model.index(r, 0, parent).data() for r in range(model.rowCount(parent))]


def _find(view: QTreeView | QTableView, text: str, kind: NodeKind | None = None) -> QModelIndex:
    for index in walk(view.model()):
        if index.data() == text and (kind is None or index.data(KIND_ROLE) == kind):
            return index
    raise AssertionError(f"no row {text!r}")


def _select(view: QTreeView | QTableView, *indexes: QModelIndex) -> None:
    selection = view.selectionModel()
    selection.clearSelection()
    for index in indexes:
        selection.select(
            index, QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows
        )


def _decisions(repo: Repository) -> dict[Decision, int]:
    counts: dict[Decision, int] = {}
    for row in repo._conn.execute("SELECT decision, COUNT(*) FROM event_versions GROUP BY 1"):
        counts[Decision(row[0])] = row[1]
    return counts


# ---- grouped layout -----------------------------------------------------------------------


def test_defaults_to_grouped_with_folders(view: QueueView) -> None:
    assert view.layout_mode is Layout.GROUPED
    assert _rows(view.tree) == ["Updated (1)", "New (32)"]
    assert view.count() == 33


def test_multi_date_events_become_one_series(view: QueueView) -> None:
    series = _find(view.tree, "St. Alphonsus Oktoberfest", NodeKind.SERIES)
    assert series.siblingAtColumn(WHEN).data() == "3 dates · Fri Sep 25 – Sun Sep 27"
    assert _rows(view.tree, series) == ["Fri Sep 25", "Sat Sep 26", "Sun Sep 27"]
    assert series.siblingAtColumn(COST).data().startswith("Tickets are $10")
    single = _find(view.tree, "Teeny Con")
    assert single.data(KIND_ROLE) == NodeKind.EVENT
    assert single.parent().data() == "New (32)"


def test_folders_stay_in_order_when_sorting_descending(view: QueueView) -> None:
    view.tree.sortByColumn(WHEN, Qt.SortOrder.DescendingOrder)
    assert _rows(view.tree) == ["Updated (1)", "New (32)"]
    new = _find(view.tree, "New (32)")
    # Latest first; two events share the latest start (Sun 2 PM), so the title breaks the tie.
    assert _rows(view.tree, new)[:2] == [
        "‘Garden Apartment’ Opening Reception",
        "Avondale Harvest & Heritage Festival",
    ]


def test_selecting_a_series_acts_on_every_date(view: QueueView, seeded: Repository) -> None:
    _select(view.tree, _find(view.tree, "Clark Street Live", NodeKind.SERIES))
    assert view.accept_btn.text() == "Accept 2 (A)"
    view.accept_btn.click()
    view.refresh()  # MainWindow does this in response to `changed`
    titles = [i.version.data.title for i in view.items()]
    assert "Clark Street Live" not in titles
    assert _decisions(seeded)[Decision.ACCEPTED] == 1 + 2  # the earlier accept + this series


@pytest.mark.parametrize(("answer", "accepted"), [("No", 1), ("Yes", 1 + 32)])
def test_bulk_decisions_ask_first(
    view: QueueView, seeded: Repository, monkeypatch: pytest.MonkeyPatch, answer: str, accepted: int
) -> None:
    asked: list[str] = []

    def fake_question(_parent: object, _title: str, text: str) -> QMessageBox.StandardButton:
        asked.append(text)
        return getattr(QMessageBox.StandardButton, answer)

    monkeypatch.setattr(QMessageBox, "question", fake_question)
    _select(view.tree, _find(view.tree, "New (32)"))
    view.accept_selected()
    assert asked == ["Accept 32 events?"]
    assert BULK_CONFIRM_AT <= 32
    assert _decisions(seeded)[Decision.ACCEPTED] == accepted


def test_series_detail_lists_each_date(view: QueueView) -> None:
    _select(view.tree, _find(view.tree, "Hyde Park Jazz Fest", NodeKind.SERIES))
    assert view.detail_title.text() == "Hyde Park Jazz Fest (2 dates)"
    html = view.detail.toPlainText()
    assert "Sat Sep 26: 12:30 PM – 10:00 PM CDT" in html
    assert "Sun Sep 27: 12:30 PM – 7:00 PM CDT" in html


# ---- filters --------------------------------------------------------------------------------


def test_folders_open_and_series_closed_by_default(view: QueueView) -> None:
    assert view.tree.isExpanded(_find(view.tree, "New (32)"))
    assert not view.tree.isExpanded(_find(view.tree, "Hyde Park Jazz Fest", NodeKind.SERIES))


def test_search_counts_matches_without_expanding_full_series(view: QueueView) -> None:
    view.search.setText("jazz")
    assert view.visible_count() == 2
    assert view.count_label.text() == "Showing 2 of 33"
    # Every date matched, so there's nothing to reveal by opening the series.
    assert not view.tree.isExpanded(_find(view.tree, "Hyde Park Jazz Fest", NodeKind.SERIES))
    view.clear_filters()
    assert view.visible_count() == 33


def test_user_closed_folder_stays_closed_until_filtering(view: QueueView) -> None:
    view.tree.collapse(_find(view.tree, "New (32)"))
    view.refresh()
    assert not view.tree.isExpanded(_find(view.tree, "New (32)"))
    view.search.setText("market")
    assert view.tree.isExpanded(_find(view.tree, "New (32)"))
    view.clear_filters()
    assert not view.tree.isExpanded(_find(view.tree, "New (32)"))


def test_search_needs_every_word(view: QueueView) -> None:
    view.search.setText("lincoln park comedy")  # location + title words
    assert view.visible_count() == 1


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        (lambda v: v.free_only.setChecked(True), 17),
        (
            lambda v: v.status_filter.setCurrentIndex(v.status_filter.findData(ChangeKind.UPDATED)),
            1,
        ),
        (lambda v: v.date_filter.setCurrentIndex(v.date_filter.findData(7)), 33),
    ],
)
def test_filters(view: QueueView, setup, expected: int) -> None:  # type: ignore[no-untyped-def]
    setup(view)
    assert view.visible_count() == expected
    assert view.clear_filters_btn.isEnabled()


def test_date_window(
    view: QueueView, seeded: Repository, settings: QSettings, qtbot: QtBot
) -> None:
    tomorrow_only = QueueView(seeded, NAMES, settings, today=lambda: date(2026, 9, 18))
    qtbot.addWidget(tomorrow_only)
    tomorrow_only.refresh()
    tomorrow_only.date_filter.setCurrentIndex(tomorrow_only.date_filter.findData(7))
    # Sept 18 + 7 days = Sept 25: only events starting Friday qualify (4 + the Fri-Sun span).
    assert tomorrow_only.visible_count() == 5
    # Only Friday's Oktoberfest date matched, so the series opens to show which one.
    series = _find(tomorrow_only.tree, "St. Alphonsus Oktoberfest", NodeKind.SERIES)
    assert tomorrow_only.tree.isExpanded(series)
    assert _rows(tomorrow_only.tree, series) == ["Fri Sep 25"]


def test_source_filter_lists_sources_with_counts(view: QueueView) -> None:
    labels = [view.source_filter.itemText(i) for i in range(view.source_filter.count())]
    assert labels == ["All sources", "Block Club Chicago (33)"]


# ---- table layout & index mapping -------------------------------------------------------------


def test_table_selection_maps_through_sorting(view: QueueView, seeded: Repository) -> None:
    """Regression guard: after sorting, row 0 on screen is not row 0 in the model."""
    view.set_layout(Layout.TABLE)
    view.table.sortByColumn(WHEN, Qt.SortOrder.DescendingOrder)
    view.table.selectRow(0)
    expected = view.table.model().index(0, 0).data()
    source_row_0 = view.table.model().sourceModel().index(0, 0).data()
    assert expected != source_row_0
    view.accept_selected()
    [accepted] = [
        r[0]
        for r in seeded._conn.execute(
            "SELECT json_extract(payload_json, '$.title') FROM event_versions "
            "WHERE decision = 'accepted' ORDER BY decided_at DESC, id DESC LIMIT 1"
        )
    ]
    assert accepted == expected == "‘Garden Apartment’ Opening Reception"


def test_selection_moves_to_next_row_after_deciding(view: QueueView) -> None:
    view.set_layout(Layout.TABLE)
    view.table.selectRow(2)
    following = view.table.model().index(3, 0).data(KEY_ROLE)
    view.reject_selected()
    view.refresh()  # MainWindow does this in response to `changed`
    [current] = view.table.selectionModel().selectedRows()
    assert current.data(KEY_ROLE) == following


def test_expansion_survives_refresh(view: QueueView) -> None:
    series = _find(view.tree, "Randolph Street Market", NodeKind.SERIES)
    view.tree.expand(series)
    _select(view.tree, _find(view.tree, "Teeny Con"))
    view.accept_selected()
    view.refresh()
    assert view.tree.isExpanded(_find(view.tree, "Randolph Street Market", NodeKind.SERIES))


def test_layout_and_hidden_columns_are_remembered(
    view: QueueView, seeded: Repository, settings: QSettings, qtbot: QtBot
) -> None:
    view.set_layout(Layout.TABLE)
    view.set_column_hidden(view.table, COST, True)
    again = QueueView(seeded, NAMES, settings)
    qtbot.addWidget(again)
    assert again.layout_mode is Layout.TABLE
    assert again.table.isColumnHidden(COST)


def test_typing_a_in_search_does_not_accept(
    view: QueueView, seeded: Repository, qtbot: QtBot
) -> None:
    view.show()
    _select(view.tree, _find(view.tree, "Teeny Con"))
    view.search.setFocus()
    qtbot.keyClicks(view.search, "a")
    assert view.search.text() == "a"
    assert _decisions(seeded)[Decision.ACCEPTED] == 1  # just the fixture's earlier accept
