from pathlib import Path

import pytest
from icalendar import Calendar
from PySide6.QtCore import QSettings
from pytestqt.qtbot import QtBot

from fellowship_curator.integrations.sample import SampleIntegration
from fellowship_curator.llm.service import LlmService
from fellowship_curator.repository import Repository
from fellowship_curator.runner import RunService
from fellowship_curator.ui.main_window import MainWindow
from fellowship_curator.ui.queue_view import Layout


@pytest.fixture
def window(
    qtbot: QtBot, repo: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> MainWindow:
    monkeypatch.delenv("FELLOWSHIP_SAMPLE_VARIANT", raising=False)
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    llm = LlmService(tmp_path / "models", tmp_path / "llm.json", engine=None)
    win = MainWindow(repo, RunService(repo, {"sample": SampleIntegration}), settings, llm)
    win.queue_view.set_layout(Layout.TABLE)
    qtbot.addWidget(win)
    return win


def _run_sample(qtbot: QtBot, window: MainWindow) -> None:
    view = window.integrations_view
    view.table.selectRow(0)
    view.run_selected_btn.click()
    qtbot.waitUntil(lambda: not view.is_running(), timeout=10_000)


def test_run_review_export(
    qtbot: QtBot, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_sample(qtbot, window)
    assert window.queue_view.count() == 3
    assert window.tabs.tabText(window.tabs.indexOf(window.queue_view)) == "Review Queue (3)"

    window.queue_view.table.selectRow(0)
    window.queue_view.accept_btn.click()
    window.queue_view.table.selectRow(0)
    window.queue_view.reject_btn.click()
    assert window.queue_view.count() == 1
    assert window.accepted_view.count() == 1

    out = tmp_path / "out.ics"
    monkeypatch.setattr(
        "fellowship_curator.ui.accepted_view.QFileDialog.getSaveFileName",
        lambda *_a, **_k: (str(out), ""),
    )
    window.accepted_view.export_btn.click()
    [vevent] = Calendar.from_ical(out.read_bytes()).walk("VEVENT")
    assert str(vevent["SUMMARY"]) == "Fall Potluck"
    assert window.accepted_view.pending_label.text() == "0 to export"


def test_update_shows_in_queue(
    qtbot: QtBot, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_sample(qtbot, window)
    window.queue_view.table.selectAll()
    window.queue_view.accept_btn.click()
    assert window.queue_view.count() == 0

    monkeypatch.setenv("FELLOWSHIP_SAMPLE_VARIANT", "2")
    _run_sample(qtbot, window)  # sample has no cooldown, so no dialog
    kinds = sorted(item.kind.value for item in window.queue_view.items())
    assert kinds == ["new", "updated"]
