"""The LLM Parsing tab with a stand-in for the model."""

import threading
from collections.abc import Callable
from datetime import date, time
from pathlib import Path

import pytest
from PySide6.QtCore import QDate, QMimeData, QSettings, Qt
from PySide6.QtGui import QColor, QImage
from pytestqt.qtbot import QtBot

from fellowship_curator.llm.drafts import DraftEvent
from fellowship_curator.llm.hardware import GIB, Gpu, Hardware
from fellowship_curator.llm.service import LlmService
from fellowship_curator.llm.settings import LlmSettings
from fellowship_curator.repository import Repository
from fellowship_curator.runner import RunService
from fellowship_curator.ui.llm_preview import END, INCLUDE, START, START_TIME, TITLE
from fellowship_curator.ui.llm_view import SOURCE_ID, LlmView, ParsePage
from fellowship_curator.ui.main_window import MainWindow


class FakeLlm(LlmService):
    """Ready to parse; returns canned drafts instead of running a model."""

    def __init__(self, tmp: Path, drafts: list[DraftEvent], ready: bool = True) -> None:
        tmp.mkdir(parents=True, exist_ok=True)
        super().__init__(tmp / "models", tmp / "llm.json", engine=None)
        self.drafts = drafts
        self.is_ready = ready
        self.calls: list[tuple[str, date]] = []
        if ready:
            self.save_settings(LlmSettings(model_id="qwen3vl-4b", device="Vulkan0",
                                           device_name="Test GPU"))

    def unavailable_reason(self) -> str | None:
        return None if self.is_ready else "No model is set up yet."

    def extract_image(
        self, data: bytes, reference: date, cancel: threading.Event | None = None,
        progress: Callable[[str], None] | None = None,
        warn: Callable[[str], None] | None = None,
    ) -> list[DraftEvent]:
        self.calls.append(("image", reference))
        if progress:
            progress("Writing events… 2 found so far")
        return [d.copy() for d in self.drafts]

    def extract_text(
        self, text: str, reference: date, cancel: threading.Event | None = None,
        progress: Callable[[str], None] | None = None,
        warn: Callable[[str], None] | None = None,
    ) -> list[DraftEvent]:
        self.calls.append(("text", reference))
        return [d.copy() for d in self.drafts]


DRAFTS = [
    DraftEvent(title="Pumpkin Smash", start_date=date(2026, 11, 7), location="Guild Row",
               cost="Free"),
    DraftEvent(title="Comedy Fest", start_date=date(2026, 11, 5), end_date=date(2026, 11, 15),
               cost="Paid"),
    DraftEvent(title="", start_date=date(2026, 11, 8)),  # the model missed the title
]


def _image_bytes() -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice

    image = QImage(400, 300, QImage.Format.Format_RGB888)
    image.fill(QColor("white"))
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")  # type: ignore[call-overload]
    return bytes(buffer.data().data())


@pytest.fixture
def page(qtbot: QtBot, repo: Repository, tmp_path: Path) -> ParsePage:
    p = ParsePage(FakeLlm(tmp_path, DRAFTS), repo, today=lambda: date(2026, 11, 1))
    qtbot.addWidget(p)
    return p


def _parse(qtbot: QtBot, page: ParsePage) -> None:
    page.load_image_bytes(_image_bytes(), "nov-list.png")
    page.parse()
    qtbot.waitUntil(lambda: not page.is_busy(), timeout=5000)


def test_parse_preview_fix_and_send(qtbot: QtBot, page: ParsePage, repo: Repository) -> None:
    _parse(qtbot, page)
    assert page.source_edit.text() == "nov-list"
    assert page.model.rowCount() == 3
    assert "Found 3 events" in page.progress_label.text()
    # The untitled row blocks sending until it's fixed.
    assert not page.send_btn.isEnabled()
    assert "1 ticked event needs fixing" in page.blocked_label.text()

    model = page.model
    assert model.setData(model.index(2, TITLE), "Vintage Fest")
    assert model.setData(model.index(2, START_TIME), "7:30pm")
    assert model.draft(2).start_time == time(19, 30)
    assert not model.setData(model.index(2, START_TIME), "after lunch")  # rejected
    assert model.setData(model.index(1, END), QDate(2000, 1, 1))  # "None (one day)"
    assert model.draft(1).end_date is None
    assert page.send_btn.isEnabled() and page.send_btn.text() == "Send 3 to Review Queue"

    page.send()
    queue = repo.pending_queue()
    assert len(queue) == 3
    assert {i.event.source_id for i in queue} == {SOURCE_ID}
    vintage = next(i for i in queue if i.version.data.title == "Vintage Fest")
    assert vintage.version.data.summary == "Source: nov-list"
    assert page.model.rowCount() == 0


def test_untick_and_row_operations(qtbot: QtBot, page: ParsePage, repo: Repository) -> None:
    _parse(qtbot, page)
    model = page.model
    model.setData(model.index(2, INCLUDE), Qt.CheckState.Unchecked.value,
                  Qt.ItemDataRole.CheckStateRole)
    assert page.send_btn.text() == "Send 2 to Review Queue"

    page.table.selectRow(0)
    page.duplicate_btn.click()  # e.g. the same event on another date
    assert model.rowCount() == 4 and model.draft(1).title == "Pumpkin Smash"
    model.setData(model.index(1, START), QDate(2026, 11, 14))
    page.table.selectRow(3)
    page.delete_btn.click()
    assert [d.title for d in model.drafts] == ["Pumpkin Smash", "Pumpkin Smash", "Comedy Fest"]

    page.table.selectRow(0)
    page.link_edit.setText("https://example.org/smash")
    page.link_edit.textEdited.emit("https://example.org/smash")
    assert model.draft(0).url == "https://example.org/smash"

    page.send()
    assert len(repo.pending_queue()) == 3  # two dates of Pumpkin Smash + Comedy Fest


def test_duplicates_of_existing_events_start_unticked(
    qtbot: QtBot, page: ParsePage, repo: Repository, make_event: Callable[..., object]
) -> None:
    repo.ingest("blockclub", [
        make_event("bc-1", title="Pumpkin Smash", start=date(2026, 11, 7), end=None),
        make_event("bc-2", title="Comedy Fest at Laugh Factory", start=date(2026, 11, 5),
                   end=None),
    ])
    _parse(qtbot, page)
    smash, comedy = page.model.draft(0), page.model.draft(1)
    assert not smash.include  # the same event: unticked
    assert "already in the Review Queue" in smash.duplicate_of
    assert comedy.include  # only similar ("Comedy Fest" is in its title): a note, still ticked
    assert comedy.duplicate_of.startswith("Similar to")


def test_fixing_a_title_rechecks_duplicates(
    qtbot: QtBot, page: ParsePage, repo: Repository, make_event: Callable[..., object]
) -> None:
    repo.ingest("blockclub", [make_event("bc-1", title="Vintage Fest", start=date(2026, 11, 8),
                                         end=None)])
    _parse(qtbot, page)
    untitled = page.model.draft(2)
    assert untitled.duplicate_of == ""
    page.model.setData(page.model.index(2, TITLE), "Vintage Fest")
    assert untitled.duplicate_of.startswith("Looks like")
    page.model.setData(page.model.index(2, TITLE), "Skyrise Fundraiser")
    assert untitled.duplicate_of == ""  # no longer matches: the warning goes away


def test_reference_date_is_passed(qtbot: QtBot, page: ParsePage) -> None:
    page.reference_edit.setDate(QDate(2026, 10, 1))
    _parse(qtbot, page)
    assert page._service.calls == [("image", date(2026, 10, 1))]  # type: ignore[attr-defined]


def test_paste_text_parses_text(qtbot: QtBot, page: ParsePage) -> None:
    mime = QMimeData()
    mime.setText("Saturday: Pumpkin Smash at Guild Row")
    assert page.load_mime(mime)
    page.parse()
    qtbot.waitUntil(lambda: not page.is_busy(), timeout=5000)
    assert page._service.calls[0][0] == "text"  # type: ignore[attr-defined]


def test_tab_starts_on_setup_until_a_model_is_ready(
    qtbot: QtBot, repo: Repository, tmp_path: Path
) -> None:
    view = LlmView(FakeLlm(tmp_path, [], ready=False), repo)
    qtbot.addWidget(view)
    assert view.stack.currentWidget() is view.setup_page
    hw = Hardware("Test CPU", 8, 16 * GIB, 100 * GIB,
                  (Gpu("Vulkan0", "Test GPU", 8 * GIB, False),))
    view.setup_page.set_hardware(hw)
    assert "Recommended: Qwen3-VL 4B" in view.setup_page.recommend_label.text()
    assert view.setup_page.selected_model().id == "qwen3vl-4b"
    assert view.setup_page.device_combo.currentData() == "Vulkan0"
    card = view.setup_page.cards["qwen3vl-4b"]
    assert card.badge_texts() == ["★ Recommended"]
    assert "for a 30-event list on this computer" in card.expect_label.text()
    assert view.setup_page.steps["download"].state.name == "PENDING"

    ready = LlmView(FakeLlm(tmp_path / "b", []), repo)
    qtbot.addWidget(ready)
    assert ready.stack.currentWidget() is ready.parse_page
    assert ready.parse_page.model_label.text() == "Qwen3-VL 4B on Test GPU"
    ready.parse_page.setup_btn.click()
    assert ready.stack.currentWidget() is ready.setup_page


def test_main_window_tab_order(qtbot: QtBot, repo: Repository, tmp_path: Path) -> None:
    settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)
    win = MainWindow(repo, RunService(repo, {}), settings, FakeLlm(tmp_path, []))
    qtbot.addWidget(win)
    names = [win.tabs.tabText(i).split(" (")[0].replace("&&", "&")
             for i in range(win.tabs.count())]
    assert names == ["Integrations", "Flyers & Screenshots", "Review Queue", "Accepted",
                     "Assistant"]


# ---- several images at once -----------------------------------------------------------


class BatchLlm(FakeLlm):
    """Reads each test image's pixel color as its "content"."""

    def __init__(self, tmp: Path, by_color: dict[str, list[DraftEvent] | Exception]) -> None:
        super().__init__(tmp, [])
        self.by_color = by_color

    def extract_image(
        self, data: bytes, reference: date, cancel: threading.Event | None = None,
        progress: Callable[[str], None] | None = None,
        warn: Callable[[str], None] | None = None,
    ) -> list[DraftEvent]:
        color = QImage.fromData(data).pixelColor(0, 0).name()
        result = self.by_color[color]
        if isinstance(result, Exception):
            raise result
        return [d.copy() for d in result]


def _write_image(path: Path, color: str) -> Path:
    image = QImage(200, 100, QImage.Format.Format_RGB888)
    image.fill(QColor(color))
    image.save(str(path))
    return path


def _batch_page(qtbot: QtBot, repo: Repository, tmp_path: Path,
                by_color: dict[str, list[DraftEvent] | Exception]) -> ParsePage:
    page = ParsePage(BatchLlm(tmp_path / "llm", by_color), repo, today=lambda: date(2026, 11, 1))
    qtbot.addWidget(page)
    return page


def test_folder_parses_every_image_in_order(
    qtbot: QtBot, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "november posts"
    folder.mkdir()
    _write_image(folder / "b-part2.png", "#00ff00")
    _write_image(folder / "a-part1.bmp", "#ff0000")
    (folder / "notes.txt").write_text("not an image", encoding="utf-8")
    (folder / "broken.png").write_bytes(b"not really a png")
    smash = DraftEvent(title="Pumpkin Smash", start_date=date(2026, 11, 7))
    fest = DraftEvent(title="Comedy Fest", start_date=date(2026, 11, 5))
    page = _batch_page(qtbot, repo, tmp_path, {
        "#ff0000": [smash, fest],
        "#00ff00": [smash.copy(), DraftEvent(title="Vjosa Market", start_date=date(2026, 11, 14))],
    })

    assert page.load_folder(folder)
    assert [i.name for i in page.inputs] == ["a-part1.bmp", "b-part2.png"]  # broken one skipped
    assert page.source_edit.text() == "november posts"
    assert page.input_list.isVisibleTo(page) and page.parse_btn.text() == "Parse 2 images"

    page.parse()
    qtbot.waitUntil(lambda: not page.is_busy() and "Read 2 of 2" in page.progress_label.text(),
                    timeout=5000)
    titles = [d.title for d in page.model.drafts]
    assert titles == ["Pumpkin Smash", "Comedy Fest", "Pumpkin Smash", "Vjosa Market"]
    repeat = page.model.draft(2)  # the same event in both posts
    assert not repeat.include and "also read from november posts – a-part1" in repeat.duplicate_of
    assert page.model.draft(3).source_label == "november posts – b-part2"
    assert all(i.detail == "2 events" for i in page.inputs)

    # Selecting a row shows the image it came from.
    page.table.selectRow(3)
    assert page.input_list.currentItem().text().startswith("b-part2.png")
    page.table.selectRow(0)
    assert page.input_list.currentItem().text().startswith("a-part1.bmp")


def test_a_failing_image_doesnt_stop_the_rest(
    qtbot: QtBot, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr("fellowship_curator.ui.llm_view.QMessageBox.warning",
                        lambda _parent, _title, text: warnings.append(text))
    files = [_write_image(tmp_path / "1.png", "#ff0000"), _write_image(tmp_path / "2.png",
                                                                        "#0000ff")]
    page = _batch_page(qtbot, repo, tmp_path, {
        "#ff0000": RuntimeError("The computer ran out of memory"),
        "#0000ff": [DraftEvent(title="Vjosa Market", start_date=date(2026, 11, 14))],
    })
    assert page.load_files(files)
    page.parse()
    qtbot.waitUntil(lambda: not page.is_busy() and bool(warnings), timeout=5000)
    assert [d.title for d in page.model.drafts] == ["Vjosa Market"]
    assert "1 of 2 images couldn't be read" in warnings[0] and "1.png" in warnings[0]
    assert page.parse_btn.text() == "Parse"  # only the failed one is left to try again


def test_dropping_a_folder_loads_its_images(
    qtbot: QtBot, repo: Repository, tmp_path: Path
) -> None:
    from PySide6.QtCore import QUrl

    folder = tmp_path / "flyers"
    folder.mkdir()
    for n, color in enumerate(("#ff0000", "#00ff00", "#0000ff")):
        _write_image(folder / f"{n}.png", color)
    page = _batch_page(qtbot, repo, tmp_path, {})
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(folder))])
    assert page.load_mime(mime)
    assert len(page.inputs) == 3 and page.source_edit.text() == "flyers"
